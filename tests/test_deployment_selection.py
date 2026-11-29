#!/usr/bin/env python3
"""Multiple deployment selection checks use temporary files and mocked Docker."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from test_ui import ui
from deployments import BASE_PORTS


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.dashboard = ui.Dashboard(self.directory / "cribl-lab")
        self.dashboard.registry.versions = MagicMock(return_value={"versions": ["4.15.2", "4.16.0"]})
        self.dashboard.containers = MagicMock(return_value=({"available": True}, []))
        self.dashboard.start_job = MagicMock(return_value={"job": {"status": "running"}})
        available = patch("deployments.ports_available", return_value=True)
        available.start()
        self.addCleanup(available.stop)

    def saved_lab(self, base="cribl-lab", version="4.15.2"):
        base = self.directory / base
        workdir = Path(str(base) + "_" + version.replace(".", ""))
        with patch("deployments.ports_available", return_value=True), patch("deployments.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            project, offset = self.dashboard.catalog.reserve(str(workdir), version)
        workdir.mkdir()
        (workdir / "VERSION").write_text(version)
        (workdir / "stack-compose.yml").touch()
        (workdir / "PRODUCT").write_text("cribl\n")
        (workdir / ".env").write_text(f"COMPOSE_PROJECT_NAME={project}\nPORT_OFFSET={offset}\n")
        self.dashboard.catalog.remember(str(workdir), str(base))
        return workdir

    def test_create_keeps_existing_versions_and_supports_same_version_with_another_base(self):
        first = self.saved_lab()
        self.dashboard.select({"workdir": str(first)})
        self.dashboard.exit_mode = "delete"
        self.dashboard.containers.return_value = ({"available": True}, [{"id": "a" * 12}])
        self.dashboard.deploy({"create": True, "currentWorkdir": str(first), "version": "4.16.0", "features": ["stack"]})
        second = self.dashboard.workdir
        self.assertEqual(second, self.directory / "cribl-lab_4160")
        self.assertTrue((first / "stack-compose.yml").is_file())
        self.assertEqual(self.dashboard.exit_mode, "keep")
        self.assertEqual(self.dashboard.start_job.call_args.args[0][0][1][-1], "4.16.0")
        self.saved_lab(version="4.16.0")
        self.dashboard.deploy({"create": True, "currentWorkdir": str(second), "workdir": str(self.directory / "comparison"), "version": "4.16.0", "features": ["stack"]})
        self.assertEqual(self.dashboard.workdir, self.directory / "comparison_4160")
        self.assertEqual({row["workdir"] for row in self.dashboard.deployments()}, {str(first), str(second), str(self.dashboard.workdir)})
        self.assertTrue((second / "stack-compose.yml").is_file())

    def test_new_mode_is_explicit_and_cannot_overwrite_an_existing_lab(self):
        first = self.saved_lab()
        self.dashboard.select({"workdir": str(first)})
        for payload, error in [
            ({"version": "4.16.0"}, "different"),
            ({"version": "4.15.2", "create": True}, "already exists"),
            ({"version": "4.16.0", "create": "true"}, "whether to create"),
        ]:
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, error):
                self.dashboard.deploy({"features": ["stack"], **payload})
        self.assertEqual(self.dashboard.workdir, first)
        self.dashboard.start_job.assert_not_called()

    def test_new_deployment_cannot_be_nested_inside_an_existing_lab(self):
        first = self.saved_lab()
        self.dashboard.select({"workdir": str(first)})
        with self.assertRaisesRegex(ValueError, "must not contain one another"):
            self.dashboard.deploy({"create": True, "version": "4.16.0", "features": ["stack"],
                                   "workdir": str(first / "nested")})
        self.assertEqual(self.dashboard.workdir, first)
        self.assertTrue((first / "VERSION").exists())
        self.dashboard.start_job.assert_not_called()

    def test_switch_same_version_is_guarded_and_resets_exit_mode_and_activity(self):
        first = self.saved_lab()
        second = self.saved_lab("comparison")
        self.dashboard.select({"workdir": str(first)})
        with self.assertRaisesRegex(ValueError, "directory changed"):
            self.dashboard.select({"workdir": str(second), "currentWorkdir": str(second)})
        self.dashboard.job = {"status": "running"}
        with self.assertRaisesRegex(ValueError, "already running"):
            self.dashboard.select({"workdir": str(second)})
        self.dashboard.job = {"status": "succeeded"}
        with self.assertRaisesRegex(ValueError, "saved deployment"):
            self.dashboard.select({"workdir": str(self.directory / "unknown_4152")})
        self.dashboard.exit_mode = "delete-images"
        result = self.dashboard.select({"workdir": str(second), "currentWorkdir": str(first)})
        self.assertEqual(result["workdir"], str(second))
        self.assertEqual(result["exitMode"], "keep")
        self.assertIsNone(self.dashboard.job)
        self.assertEqual(len(self.dashboard.status()["deployments"]), 2)

    def test_status_keeps_all_saved_ports_offline_without_changing_selection_or_activity(self):
        first = self.saved_lab()
        second = self.saved_lab("comparison")
        self.dashboard.select({"workdir": str(first)})
        self.dashboard.exit_mode = "delete-images"
        self.dashboard.job = {"status": "running", "log": "Keep this activity"}
        selected = self.dashboard.catalog.get_selected()
        assignments = {str(workdir): {port + self.dashboard.catalog.get(str(workdir))["port_offset"] for port in BASE_PORTS}
                       for workdir in (first, second)}
        for available, runtime_status in [(True, "STOPPED"), (False, "UNKNOWN")]:
            with self.subTest(docker_available=available):
                self.dashboard.containers.return_value = ({"available": available}, [])
                result = self.dashboard.status()
                self.assertEqual({entry["workdir"]: {port["hostPort"] for port in entry["ports"]}
                                  for entry in result["deployments"]}, assignments)
                self.assertTrue(all(entry["runtimeStatus"] == runtime_status for entry in result["deployments"]))
                self.assertEqual(result["deployment"]["workdir"], str(first))
                self.assertEqual(result["exitMode"], "delete-images")
                self.assertEqual(result["job"], {"status": "running", "log": "Keep this activity"})
                self.assertEqual(self.dashboard.catalog.get_selected(), selected)
                self.assertEqual(self.dashboard.workdir, first)

    def test_stale_tabs_cannot_deploy_or_change_non_destructive_actions_and_exit_settings(self):
        first = self.saved_lab()
        self.dashboard.select({"workdir": str(first)})
        stale = str(self.directory / "another_4152")
        for action in ["start", "stop", "restart"]:
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "directory changed"):
                self.dashboard.action({"action": action, "workdir": stale})
        for exit_mode in ["keep", "stop"]:
            with self.subTest(exit_mode=exit_mode), self.assertRaisesRegex(ValueError, "directory changed"):
                self.dashboard.settings({"exitMode": exit_mode, "workdir": stale})
        with self.assertRaisesRegex(ValueError, "directory changed"):
            self.dashboard.deploy({"version": "4.16.0", "features": ["stack"], "create": True, "currentWorkdir": stale})
        self.dashboard.containers.assert_not_called()
        self.dashboard.start_job.assert_not_called()
        self.assertEqual(self.dashboard.workdir, first)

    def test_docker_queries_follow_selected_project_and_exact_working_directory(self):
        first = self.saved_lab()
        second = self.saved_lab("comparison")
        del self.dashboard.containers
        commands = []
        with patch.object(ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            for workdir in [first, second]:
                self.dashboard.select({"workdir": str(workdir)})
                self.assertTrue(self.dashboard.containers()[0]["available"])
                command = run.call_args.args[0]
                self.assertIn("label=com.docker.compose.project=" + self.dashboard.project(), command)
                self.assertIn("label=com.docker.compose.project.working_dir=" + str(workdir), command)
                commands.append(command)
        self.assertNotEqual(commands[0][4], commands[1][4])

    def test_uninitialized_reservation_does_not_stop_containers_before_cleanup(self):
        self.dashboard.catalog.reserve(str(self.dashboard.workdir), "4.15.2")
        del self.dashboard.containers
        with patch.object(ui.subprocess, "run") as docker:
            self.dashboard.action({"action": "delete", "confirmation": "DELETE"})
            self.dashboard.stop_containers()
            docker.assert_not_called()
        commands = self.dashboard.start_job.call_args.args[0]
        self.assertEqual([action for action, _ in commands], ["delete"])

    def test_legacy_selection_migrates_once_and_saved_list_survives_restart(self):
        legacy = self.directory / "legacy_4152"
        legacy.mkdir()
        (legacy / "VERSION").write_text("4.15.2")
        (legacy / "stack-compose.yml").touch()
        (legacy / "PRODUCT").write_text("cribl\n")
        saved = self.directory / ".config/cribl-deployment-lab/workdir.json"
        saved.parent.mkdir(parents=True)
        saved.write_text(json.dumps({"workdir": str(legacy), "workdirBase": str(self.directory / "legacy")}))
        environment = dict(os.environ, HOME=str(self.directory))
        environment.pop("WORKDIR", None)
        with patch.dict(os.environ, environment, clear=True):
            self.dashboard = ui.Dashboard()
            self.assertEqual(self.dashboard.workdir, legacy)
            self.assertFalse(saved.exists())
            self.assertTrue(saved.with_suffix(".json.migrated").exists())
            second = self.saved_lab("comparison", "4.16.0")
            self.dashboard.select({"workdir": str(second)})
            restarted = ui.Dashboard()
            self.assertEqual(restarted.workdir, second)
            self.assertEqual({row["workdir"] for row in restarted.deployments()}, {str(legacy), str(second)})
            restarted.catalog.forget(str(legacy))
            restarted = ui.Dashboard()
            self.assertEqual([row["workdir"] for row in restarted.deployments()], [str(second)])


if __name__ == "__main__":
    unittest.main()
