#!/usr/bin/env python3
"""Backend checks use fake registries and processes; no containers are changed."""
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

SPEC = importlib.util.spec_from_file_location("dashboard", Path(__file__).resolve().parents[1] / "ui/server.py")
ui = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ui)


class VersionTests(unittest.TestCase):
    def test_supported_stable_versions_and_features(self):
        for version in ["4.0.0", "4.15.0", "5.1.0"]:
            self.assertTrue(ui.compatible(version, ["stack", "datagen"]))
            self.assertEqual(ui.image_repositories(version, ["stack", "edge"]), {"cribl/cribl"})
        for version in ["3.9.0", "10.0.0", "4.100.0", "4.15.0-beta", "latest", "4.15.0;touch /tmp/no"]:
            self.assertFalse(ui.compatible(version, ["stack"]))
        self.assertFalse(ui.compatible("4.15.0", ["fleet"]))
        self.assertFalse(ui.compatible("4.15.0", ["edge"], "minimal"))
        self.assertTrue(ui.compatible("4.15.0", ["edge"], "hybrid"))

    def test_registry_pagination_filters_stable_tags(self):
        url = "https://hub.docker.com/v2/repositories/cribl/cribl/tags?page=2"
        first = {"results": [{"name": tag} for tag in ["4.15.0", "4.15.0-amd64", "4.16.0-beta", "3.9.0"]], "next": url}
        second = {"results": [{"name": tag} for tag in ["4.14.0", "5.0.0"]], "next": None}
        with patch.object(ui, "read_catalog", side_effect=map(json.dumps, [first, second])) as read:
            self.assertEqual(ui.fetch_tags("cribl/cribl"), {"4.15.0", "4.14.0", "5.0.0"})
            self.assertEqual(read.call_args_list[1].args[0], url)
            self.assertEqual(read.call_count, 2)

    def test_registry_rejects_invalid_pagination_and_missing_tags(self):
        for payload in [{"results": []}, {"results": [{"name": "latest"}]}, [], {},
                        {"results": [{"name": 12}]},
                        {"results": [{"name": "4.15.0"}], "next": "https://evil.example/tags"},
                        {"results": [{"name": "4.15.0"}], "next": "http://hub.docker.com/v2/repositories/cribl/cribl/tags"},
                        {"results": [{"name": "4.15.0"}], "next": "https://hub.docker.com/v2/repositories/other/image/tags"}]:
            with self.subTest(payload=payload), patch.object(ui, "read_catalog", return_value=json.dumps(payload)), self.assertRaises(ValueError):
                ui.fetch_tags("cribl/cribl")
        with patch.object(ui, "read_catalog", return_value="<html>Unavailable</html>"), self.assertRaises(ValueError):
            ui.fetch_tags("cribl/cribl")

    def test_explicit_cached_fallback_and_no_invented_versions(self):
        versions = {"4.15.0", "4.14.0", "4.0.0"}
        worker_daemons = []
        def tags(repo):
            self.assertEqual(repo, "cribl/cribl")
            worker_daemons.append(threading.current_thread().daemon)
            return versions
        registry = ui.Registry()
        with patch.object(ui, "fetch_tags", side_effect=tags):
            result = registry.versions(["stack", "edge"])
        self.assertEqual(result["versions"], ["4.15.0", "4.14.0", "4.0.0"])
        self.assertFalse(result["stale"])
        self.assertTrue(worker_daemons)
        self.assertTrue(all(worker_daemons))
        with patch.object(ui, "fetch_tags", side_effect=OSError("offline")):
            fallback = registry.versions(["stack", "edge"], refresh=True)
            empty = ui.Registry().versions(["stack"])
        self.assertEqual(fallback["versions"], result["versions"])
        self.assertTrue(fallback["stale"])
        self.assertIn("cached", fallback["error"])
        self.assertEqual(empty["versions"], [])
        self.assertIn("No complete", empty["error"])

    def test_presets_share_the_official_cribl_image(self):
        with patch.object(ui, "fetch_tags", return_value={"4.0.0", "4.15.0", "3.0.0"}) as fetch:
            for setup in ui.SETUPS:
                with self.subTest(setup=setup["id"]):
                    result = ui.Registry().versions(["stack"], setup=setup["id"])
                    self.assertEqual(result["versions"], ["4.15.0", "4.0.0"])
            self.assertTrue(all(call.args == ("cribl/cribl",) for call in fetch.call_args_list))


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dashboard = ui.Dashboard(Path(self.temp.name) / "cribl-lab")
        self.dashboard.registry.versions = MagicMock(return_value={"versions": ["4.14.0", "4.12.0"]})
        available = patch("deployments.ports_available", return_value=True)
        available.start()
        self.addCleanup(available.stop)

    def existing(self, version="4.14.0", features=("stack",)):
        self.dashboard.workdir.mkdir()
        (self.dashboard.workdir / "PRODUCT").write_text("cribl\n")
        (self.dashboard.workdir / "VERSION").write_text(version)
        saved = self.dashboard.catalog.get(self.dashboard.workdir)
        if saved and saved["project"]:
            (self.dashboard.workdir / ".env").write_text(f'COMPOSE_PROJECT_NAME={saved["project"]}\nPORT_OFFSET={saved["port_offset"]}\n')
        for feature in features:
            (self.dashboard.workdir / (feature + "-compose.yml")).touch()

    def test_deploy_order_and_existing_addons(self):
        with patch.object(self.dashboard, "start_job", return_value={}) as job:
            self.dashboard.deploy({"version": "4.14.0", "features": ["datagen", "edge"]})
            self.assertEqual([feature for feature, _ in job.call_args.args[0]], ["stack", "edge", "datagen"])
            self.assertEqual(job.call_args.args[0][0][1], ["bash", str(ui.ROOT / "script.sh"), "stack", "4.14.0"])
            self.existing(features=("stack", "edge"))
            self.dashboard.deploy({"version": "4.14.0", "features": ["stack", "edge", "datagen"]})
            self.assertEqual([feature for feature, _ in job.call_args.args[0]], ["datagen"])

    def test_deploy_validation_and_conflicts(self):
        for payload in [{"version": "4.14.0", "features": ["unknown"]}, {"version": "4.14.0", "features": "edge"}, {"version": "9.0.1", "features": ["stack"]}, {"version": "4.14.0 && id", "features": []}]:
            with self.assertRaises(ValueError):
                self.dashboard.deploy(payload)
        with self.assertRaisesRegex(ValueError, "distributed Stream"):
            self.dashboard.deploy({"version": "4.14.0", "setup": "minimal", "features": ["edge"]})
        self.existing(version="4.12.0", features=("stack",))
        with self.assertRaisesRegex(ValueError, "different"):
            self.dashboard.deploy({"version": "4.14.0", "features": ["edge"]})
        self.dashboard.job = {"status": "running"}
        with self.assertRaisesRegex(ValueError, "already running"):
            self.dashboard.deploy({"version": "4.12.0", "features": ["stack"]})

    def test_presets_are_configured_and_deploy_the_selected_topology(self):
        self.assertEqual([setup["label"] for setup in self.dashboard.config()["setups"][:6]], [
            "Minimal lab", "Distributed Stream lab", "Scaled Stream lab", "Standalone Edge lab", "Stream + Edge lab", "Multi-instance lab",
        ])
        self.assertEqual({setup["id"] for setup in self.dashboard.config()["setups"][6:]}, set(ui.SCENARIOS))
        with patch.object(self.dashboard, "start_job", return_value={}) as job:
            for setup in ui.SETUPS:
                with self.subTest(setup=setup["id"]):
                    self.dashboard.deploy({"version": "4.14.0", "setup": setup["id"], "features": []})
                    commands = job.call_args.args[0]
                    command = ["bash", str(ui.ROOT / "script.sh"), "stack", "4.14.0"]
                    if setup["id"] != "cluster":
                        command.append(setup["id"])
                    self.assertEqual(commands[0], ("stack", command))
                    self.assertEqual([feature for feature, _ in commands], ["stack", *setup["features"]])
                    self.assertEqual(self.dashboard.registry.versions.call_args.args[0], ["stack", *setup["features"]])

    def test_scenario_types_keep_their_guides_and_use_base_preset_ports_and_components(self):
        self.existing()
        for identifier, scenario in ui.SCENARIOS.items():
            with self.subTest(scenario=identifier):
                setup = ui.selected_setup(identifier)
                self.assertEqual(setup["scenario"], scenario)
                self.assertTrue(scenario["steps"])
                self.assertTrue(scenario["success"])
                features = ui.selected_features([], identifier)
                self.assertEqual(ui.deployment_ports(1000, identifier, features),
                                 ui.deployment_ports(1000, scenario["preset"], features))
                self.assertEqual(ui.compatible("4.19.2", ["stack", "edge"], identifier),
                                 scenario["preset"] in {"cluster", "scaled", "hybrid"})
                (self.dashboard.workdir / "SETUP").write_text(identifier + "\n")
                self.assertEqual(self.dashboard.deployment()["setup"], identifier)
        for identifier in ("worker-recovery", "leader-outage"):
            self.assertIn("datagen", ui.selected_features([], identifier))

    def test_presets_validate_input_versions_and_keep_existing_topology(self):
        with patch.object(self.dashboard, "start_job") as job:
            for setup in [None, True, [], {}, "", "unknown", "minimal;id"]:
                with self.subTest(setup=setup), self.assertRaisesRegex(ValueError, "supported deployment setup"):
                    self.dashboard.deploy({"version": "4.14.0", "setup": setup, "features": []})
            for setup in ui.SETUPS:
                with self.subTest(setup=setup["id"]), self.assertRaisesRegex(ValueError, "not compatible"):
                    self.dashboard.deploy({"version": "3.0.0", "setup": setup["id"], "features": []})
            job.assert_not_called()
            self.dashboard.registry.versions.assert_not_called()
            self.existing()
            self.assertEqual(self.dashboard.deployment()["setup"], "cluster")
            with self.assertRaisesRegex(ValueError, "different setup"):
                self.dashboard.deploy({"version": "4.14.0", "setup": "minimal", "features": []})
            (self.dashboard.workdir / "SETUP").write_text("minimal\n")
            self.assertEqual(self.dashboard.deployment()["setup"], "minimal")
            with self.assertRaisesRegex(ValueError, "different setup"):
                self.dashboard.deploy({"version": "4.14.0", "features": ["datagen"]})
            self.dashboard.deploy({"version": "4.14.0", "setup": "minimal", "features": ["datagen"]})
            self.assertEqual(job.call_args.args[0], [("datagen", ["bash", str(ui.ROOT / "script.sh"), "datagen", "4.14.0"])])

    def test_invalid_persisted_setup_blocks_deploy_without_reinterpreting_it(self):
        self.existing()
        for value in ["", "unknown", "minimal;id"]:
            with self.subTest(value=value):
                (self.dashboard.workdir / "SETUP").write_text(value)
                deployment = self.dashboard.deployment()
                self.assertIsNone(deployment["setup"])
                self.assertIn("setup", deployment["incomplete"])
                with self.assertRaisesRegex(ValueError, "setup"):
                    self.dashboard.deploy({"version": "4.14.0", "features": ["datagen"]})
        self.dashboard.registry.versions.assert_not_called()

    def test_actions_scoped_skip_one_shots_and_reject_unsupported_actions(self):
        containers = [{"id": "a" * 12, "service": "setup", "state": "exited"}, {"id": "b" * 12, "service": "worker1", "state": "running"}]
        with patch.object(self.dashboard, "containers", return_value=({"available": True}, containers)), patch.object(self.dashboard, "start_job") as job:
            self.dashboard.action({"action": "start"})
            self.assertEqual(job.call_args.args[0], [("start", ["docker", "start", "b" * 12])])
            self.dashboard.action({"action": "stop"})
            self.assertEqual(job.call_args.args[0][0][1], ["docker", "stop", "--time", "10", "a" * 12, "b" * 12])
            job.reset_mock()
            for payload in [{"action": "cleanup"}, {"action": "cleanup", "confirmation": "DELETE"}, {"action": "exec"}, {"action": []}]:
                with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, "supported"):
                    self.dashboard.action(payload)
            job.assert_not_called()

    def test_individual_actions_target_only_the_selected_container(self):
        containers = [
            {"id": "a" * 12, "service": "setup", "state": "exited"},
            {"id": "b" * 12, "service": "worker1", "state": "running"},
            {"id": "c" * 64, "service": "worker2", "state": "exited"},
        ]
        with patch.object(self.dashboard, "containers", return_value=({"available": True}, containers)), patch.object(self.dashboard, "start_job") as job:
            for action in ["start", "stop", "restart"]:
                for target in containers[1:]:
                    with self.subTest(action=action, target=target["id"]):
                        self.dashboard.action({"action": action, "containerId": target["id"]})
                        command = ["docker", action] + (["--time", "10"] if action == "stop" else []) + [target["id"]]
                        self.assertEqual(job.call_args.args[0], [(action, command)])
            containers[1]["state"] = "paused"
            self.dashboard.action({"action": "stop", "containerId": "b" * 12})
            self.assertEqual(job.call_args.args[0], [
                ("unpause", ["docker", "unpause", "b" * 12]),
                ("stop", ["docker", "stop", "--time", "10", "b" * 12]),
            ])

    def test_individual_actions_reject_invalid_or_unavailable_identifiers(self):
        with patch.object(self.dashboard, "containers") as containers, patch.object(self.dashboard, "start_job") as job:
            for target in [None, "", " ", True, 12, [], {}, "--all", "a" * 11, "a" * 65, "A" * 12, "a" * 12 + "\n"]:
                with self.subTest(target=target), self.assertRaisesRegex(ValueError, "valid container identifier"):
                    self.dashboard.action({"action": "start", "containerId": target})
            containers.assert_not_called()
            containers.return_value = ({"available": True}, [{"id": "a" * 64, "service": "worker1", "state": "running"}])
            for target in ["b" * 12, "a" * 12]:
                for action in ["start", "stop", "restart"]:
                    with self.subTest(target=target, action=action), self.assertRaisesRegex(ValueError, "no longer available in this deployment"):
                        self.dashboard.action({"action": action, "containerId": target})
            job.assert_not_called()

    def test_individual_actions_cannot_trigger_deployment_cleanup(self):
        with patch.object(self.dashboard, "containers") as containers, patch.object(self.dashboard, "start_job") as job:
            for action in ["delete", "delete-images"]:
                with self.subTest(action=action), self.assertRaisesRegex(ValueError, "only start, stop and restart"):
                    self.dashboard.action({"action": action, "containerId": "a" * 12, "confirmation": "DELETE"})
            containers.assert_not_called()
            job.assert_not_called()

    def test_individual_start_and_restart_reject_one_shot_setup_containers(self):
        with patch.object(self.dashboard, "containers") as containers, patch.object(self.dashboard, "start_job") as job:
            for service in ui.ONE_SHOT_SERVICES:
                containers.return_value = ({"available": True}, [{"id": "a" * 12, "service": service, "state": "exited"}])
                for action in ["start", "restart"]:
                    with self.subTest(service=service, action=action), self.assertRaisesRegex(ValueError, "One-shot"):
                        self.dashboard.action({"action": action, "containerId": "a" * 12})
            job.assert_not_called()
            self.dashboard.action({"action": "stop", "containerId": "a" * 12})
            self.assertEqual(job.call_args.args[0], [("stop", ["docker", "stop", "--time", "10", "a" * 12])])

    def test_individual_actions_preserve_busy_shutdown_and_docker_failure_guards(self):
        with patch.object(self.dashboard, "containers") as containers, patch.object(self.dashboard, "start_job") as job:
            for action in ["start", "stop", "restart"]:
                payload = {"action": action, "containerId": "a" * 12}
                self.dashboard.job = {"status": "running"}
                with self.subTest(action=action), self.assertRaisesRegex(ValueError, "already running"):
                    self.dashboard.action(payload)
                self.dashboard.job = None
                self.dashboard.stopping.set()
                with self.assertRaisesRegex(ValueError, "shutting down"):
                    self.dashboard.action(payload)
                self.dashboard.stopping.clear()
            containers.assert_not_called()
            containers.return_value = ({"available": False, "error": "Docker is unavailable."}, [])
            for action in ["start", "stop", "restart"]:
                with self.subTest(action=action), self.assertRaisesRegex(ValueError, "Docker is unavailable"):
                    self.dashboard.action({"action": action, "containerId": "a" * 12})
            job.assert_not_called()

    def test_individual_action_process_failures_are_reported_without_touching_other_containers(self):
        containers = [
            {"id": "a" * 12, "service": "worker1", "state": "exited"},
            {"id": "b" * 12, "service": "worker2", "state": "running"},
        ]
        for action in ["start", "stop", "restart"]:
            with self.subTest(action=action):
                process = MagicMock()
                process.__enter__.return_value = process
                process.stdout = io.StringIO("Docker action failed\n")
                process.wait.return_value = 1
                process.returncode = 1
                with patch.object(self.dashboard, "containers", return_value=({"available": True}, containers)), patch.object(ui.subprocess, "Popen", return_value=process) as popen:
                    self.dashboard.action({"action": action, "containerId": "a" * 12})
                    self.dashboard.worker.join(timeout=2)
                self.assertFalse(self.dashboard.worker.is_alive())
                self.assertEqual(self.dashboard.job["status"], "failed")
                self.assertIn(f"{action} failed (exit 1)", self.dashboard.job["error"])
                command = ["docker", action] + (["--time", "10"] if action == "stop" else []) + ["a" * 12]
                self.assertEqual(popen.call_args.args[0], command)
                popen.assert_called_once()
                self.assertIsNone(self.dashboard.process)

    def test_immediate_cleanup_requires_confirmation_before_any_deployment_action(self):
        with patch.object(self.dashboard, "containers") as containers, patch.object(self.dashboard, "start_job") as job:
            for action in ["delete", "delete-images"]:
                for confirmation in [None, "delete", True, []]:
                    with self.subTest(action=action, confirmation=confirmation), self.assertRaisesRegex(ValueError, "DELETE"):
                        self.dashboard.action({"action": action, "confirmation": confirmation})
            containers.assert_not_called()
            job.assert_not_called()
        self.assertEqual(self.dashboard.exit_mode, "keep")
        self.assertFalse(self.dashboard.stopping.is_set())

    def test_immediate_actions_unpause_and_stop_before_deleting_only_this_deployment(self):
        containers = [
            {"id": "a" * 12, "state": "running"},
            {"id": "b" * 12, "state": "paused"},
            {"id": "c" * 12, "state": "exited"},
        ]
        with patch.object(self.dashboard, "containers", return_value=({"available": True}, containers)), patch.object(self.dashboard, "start_job") as job:
            for action in ["stop", "delete", "delete-images"]:
                with self.subTest(action=action):
                    self.dashboard.action({"action": action, "confirmation": "DELETE"})
                    targets = ["a" * 12, "b" * 12] + (["c" * 12] if action == "stop" else [])
                    expected = [("unpause", ["docker", "unpause", "b" * 12]), ("stop", ["docker", "stop", "--time", "10", *targets])]
                    if action != "stop":
                        expected.append((action, ["bash", str(ui.ROOT / "script.sh"), "cleanup"] + (["--images"] if action == "delete-images" else [])))
                    self.assertEqual(job.call_args.args[0], expected)
        self.assertEqual(self.dashboard.exit_mode, "keep")
        self.assertFalse(self.dashboard.stopping.is_set())

    def test_immediate_cleanup_handles_no_containers_and_rejects_busy_or_invalid_targets(self):
        with patch.object(self.dashboard, "containers", return_value=({"available": True}, [])), patch.object(self.dashboard, "start_job") as job:
            self.dashboard.action({"action": "delete", "confirmation": "DELETE"})
            self.assertEqual(job.call_args.args[0], [("delete", ["bash", str(ui.ROOT / "script.sh"), "cleanup"])])
            job.reset_mock()
            self.dashboard.job = {"status": "running"}
            with self.assertRaisesRegex(ValueError, "already running"):
                self.dashboard.action({"action": "delete", "confirmation": "DELETE"})
            job.assert_not_called()
        self.dashboard.job = None
        with patch.object(self.dashboard, "containers", return_value=({"available": True}, [{"id": "--all", "state": "paused"}])), patch.object(self.dashboard, "start_job") as job:
            with self.assertRaisesRegex(ValueError, "invalid container"):
                self.dashboard.action({"action": "delete", "confirmation": "DELETE"})
            job.assert_not_called()

    def test_docker_status_and_unavailable(self):
        row = {"ID": "a" * 12, "Names": "worker1", "Image": "cribl/cribl:4.14.0", "State": "running", "Status": "Up 3 minutes (healthy)", "Ports": "127.0.0.1:9010->9000/tcp", "Labels": "com.docker.compose.project=cribl_test,com.docker.compose.service=worker1"}
        record = {"container": row, "project": self.dashboard.project(), "workdir": str(self.dashboard.workdir), "service": "worker1"}
        with patch.object(ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(record), "")) as run:
            status = self.dashboard.status()
            self.assertTrue(status["docker"]["available"])
            self.assertEqual(status["exitMode"], "keep")
            self.assertEqual(status["containers"][0]["health"], "healthy")
            self.assertEqual(status["containers"][0]["ports"], row["Ports"])
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][:-1], ["docker", "ps", "-a", "--filter", "label=com.docker.compose.project", "--format"])
            self.assertIn('"workdir":{{json (.Label "com.docker.compose.project.working_dir")}}', run.call_args.args[0][-1])
        with patch.object(ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(row), "")) as run:
            docker, containers = self.dashboard.containers()
            self.assertTrue(docker["available"])
            self.assertEqual(containers[0]["service"], "worker1")
            self.assertEqual(run.call_args.args[0], ["docker", "ps", "-a", "--filter", "label=com.docker.compose.project=" + self.dashboard.project(),
                                                   "--filter", "label=com.docker.compose.project.working_dir=" + str(self.dashboard.workdir), "--format", "{{json .}}"])
        with patch.object(ui.subprocess, "run", side_effect=FileNotFoundError("docker not installed")):
            self.assertFalse(self.dashboard.status()["docker"]["available"])

    def test_exit_setting_validates_modes_and_requires_confirmation_before_deletion(self):
        self.assertEqual(self.dashboard.config()["exitMode"], "keep")
        for value in [None, "false", "unknown", 0, 1, True, [], {}]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.dashboard.settings({"exitMode": value})
        with self.assertRaises(ValueError):
            self.dashboard.settings({})
        for mode in ["delete", "delete-images"]:
            for confirmation in [None, "delete", True, []]:
                with self.subTest(mode=mode, confirmation=confirmation), self.assertRaisesRegex(ValueError, "DELETE"):
                    self.dashboard.settings({"exitMode": mode, "confirmation": confirmation})
                self.assertEqual(self.dashboard.config()["exitMode"], "keep")
        for mode in ["stop", "delete", "delete-images", "keep"]:
            self.assertEqual(self.dashboard.settings({"exitMode": mode, "confirmation": "DELETE"}), {"exitMode": mode})
            self.assertEqual(self.dashboard.config()["exitMode"], mode)

    def test_exit_policy_runs_once_and_keep_and_stop_preserve_deployment_files(self):
        self.existing()
        for mode in ["keep", "stop", "delete", "delete-images"]:
            with self.subTest(mode=mode):
                dashboard = ui.Dashboard(self.dashboard.workdir)
                dashboard.settings({"exitMode": mode, "confirmation": "DELETE"})
                with patch.object(dashboard, "stop_containers") as stop_containers, patch.object(dashboard, "cleanup_deployment") as cleanup:
                    dashboard.shutdown()
                    dashboard.shutdown()
                self.assertEqual(stop_containers.call_count, int(mode != "keep"))
                if mode in {"delete", "delete-images"}:
                    cleanup.assert_called_once_with(remove_images=mode == "delete-images")
                else:
                    cleanup.assert_not_called()
                    self.assertTrue((dashboard.workdir / "VERSION").exists())
                    self.assertTrue((dashboard.workdir / "stack-compose.yml").exists())

    def test_exit_does_not_delete_if_owned_process_cannot_stop(self):
        for mode in ["delete", "delete-images"]:
            with self.subTest(mode=mode):
                dashboard = ui.Dashboard(self.dashboard.workdir)
                dashboard.settings({"exitMode": mode, "confirmation": "DELETE"})
                dashboard.process = MagicMock(pid=12345)
                dashboard.worker = MagicMock()
                dashboard.worker.is_alive.return_value = True
                with patch.object(ui.os, "killpg"), patch.object(dashboard, "cleanup_deployment") as cleanup, patch("sys.stderr", new=io.StringIO()):
                    self.assertFalse(dashboard.shutdown())
                cleanup.assert_not_called()

    def test_destructive_exit_propagates_failure_and_skips_cleanup_when_stop_fails(self):
        self.existing()
        for failure in ["stop_containers", "cleanup_deployment"]:
            with self.subTest(failure=failure):
                dashboard = ui.Dashboard(self.dashboard.workdir)
                dashboard.settings({"exitMode": "delete-images", "confirmation": "DELETE"})
                with patch.object(dashboard, "stop_containers") as stop, patch.object(dashboard, "cleanup_deployment") as cleanup, patch("sys.stderr", new=io.StringIO()):
                    (stop if failure == "stop_containers" else cleanup).side_effect = RuntimeError("Docker unavailable")
                    self.assertFalse(dashboard.shutdown())
                if failure == "stop_containers":
                    cleanup.assert_not_called()
                self.assertTrue((dashboard.workdir / "VERSION").exists())

    def test_cleanup_command_propagates_failure_and_requests_images_only_when_selected(self):
        for remove_images in [False, True]:
            process = MagicMock()
            process.__enter__.return_value = process
            process.communicate.return_value = ("", "Docker failed")
            process.returncode = 1
            with self.subTest(remove_images=remove_images), patch.object(ui.subprocess, "Popen", return_value=process) as popen, patch("sys.stdout", new=io.StringIO()):
                with self.assertRaisesRegex(RuntimeError, "cleanup failed"):
                    self.dashboard.cleanup_deployment(remove_images=remove_images)
                self.assertEqual(popen.call_args.args[0], ["bash", str(ui.ROOT / "script.sh"), "cleanup"] + (["--images"] if remove_images else []))
                self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_cleanup_timeout_kills_owned_process_group(self):
        process = MagicMock(pid=12345)
        process.__enter__.return_value = process
        process.communicate.side_effect = [subprocess.TimeoutExpired("cleanup", 120), ("", "")]
        with patch.object(ui.subprocess, "Popen", return_value=process), patch.object(ui.os, "killpg") as killpg:
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                self.dashboard.cleanup_deployment(remove_images=True)
        killpg.assert_called_once_with(12345, signal.SIGKILL)
        self.assertEqual(process.communicate.call_count, 2)

    def test_exit_stops_active_containers_and_unpauses_paused_containers(self):
        containers = [
            {"id": "a" * 12, "state": "running"},
            {"id": "b" * 12, "state": "restarting"},
            {"id": "c" * 12, "state": "paused"},
            {"id": "d" * 12, "state": "exited", "service": "setup"},
            {"id": "e" * 12, "state": "created"},
        ]
        with patch.object(self.dashboard, "containers", return_value=({"available": True}, containers)), patch.object(ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            self.dashboard.stop_containers()
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ["docker", "unpause", "c" * 12],
            ["docker", "stop", "--time", "10", "a" * 12, "b" * 12, "c" * 12],
        ])

    def test_exit_rejects_invalid_container_identifiers(self):
        with patch.object(self.dashboard, "containers", return_value=({"available": True}, [{"id": "--all", "state": "running"}])), patch.object(ui.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "invalid container"):
                self.dashboard.stop_containers()
        run.assert_not_called()

    def test_exit_interrupts_only_owned_process_group_and_rejects_new_actions(self):
        self.dashboard.process = MagicMock(pid=12345)
        self.dashboard.worker = MagicMock()
        self.dashboard.worker.is_alive.return_value = False
        with patch.object(ui.os, "killpg") as killpg, patch.object(self.dashboard, "stop_containers") as stop_containers:
            self.dashboard.shutdown()
        self.assertEqual([call.args for call in killpg.call_args_list], [(12345, signal.SIGTERM), (12345, signal.SIGKILL)])
        self.dashboard.worker.join.assert_called_once_with(timeout=5)
        stop_containers.assert_not_called()
        with self.assertRaisesRegex(ValueError, "shutting down"):
            self.dashboard.settings({"exitMode": "stop"})
        with self.assertRaisesRegex(ValueError, "shutting down"):
            self.dashboard.action({"action": "start"})

    def test_restarted_dashboard_rediscovers_existing_deployment_and_live_containers(self):
        self.existing(features=("stack", "edge"))
        row = {"ID": "a" * 12, "Names": "cribl-worker1-1", "Image": "cribl/cribl:4.14.0", "State": "running", "Status": "Up 1 hour (healthy)", "Ports": "127.0.0.1:9010->9000/tcp", "Labels": "com.docker.compose.project=cribl_test,com.docker.compose.service=worker1"}
        self.dashboard.shutdown()
        reloaded = ui.Dashboard(self.dashboard.workdir)
        record = {"container": row, "project": reloaded.project(), "workdir": str(reloaded.workdir), "service": "worker1"}
        with patch.object(ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(record), "")) as run:
            status = reloaded.status()
        self.assertEqual(status["deployment"]["features"], ["stack", "edge"])
        self.assertEqual(status["deployment"]["version"], "4.14.0")
        self.assertEqual(status["containers"][0]["name"], "cribl-worker1-1")
        self.assertEqual(status["containers"][0]["ports"], row["Ports"])
        self.assertIsNone(status["job"])
        self.assertNotEqual(reloaded.config()["instanceId"], self.dashboard.config()["instanceId"])
        self.assertEqual(status["instanceId"], reloaded.config()["instanceId"])
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][:-1], ["docker", "ps", "-a", "--filter", "label=com.docker.compose.project", "--format"])

    def test_base_stack_failure_stops_next_command_and_hides_credentials(self):
        self.dashboard.job = {"status": "running", "logs": []}
        process = MagicMock()
        process.__enter__.return_value = process
        process.stdout = io.StringIO("\x1b[31mPulling image\x1b[0m\nSetting password as hidden-value\nFailure\n")
        process.wait.return_value = 1
        process.returncode = 1
        with patch.object(ui.subprocess, "Popen", return_value=process) as popen:
            self.dashboard.run_job([("stack", ["bash", "script.sh", "stack", "4.14.0"]), ("edge", ["bash", "script.sh", "edge", "4.14.0"])])
        self.assertEqual(popen.call_count, 1)
        self.assertEqual(self.dashboard.job["status"], "failed")
        self.assertNotIn("hidden-value", "\n".join(self.dashboard.job["logs"]))
        self.assertNotIn("\x1b", "\n".join(self.dashboard.job["logs"]))
        self.assertEqual(popen.call_args.kwargs["env"]["TERM"], "dumb")
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        for number in range(300):
            self.dashboard.append_log(str(number))
        self.assertEqual(len(self.dashboard.job["logs"]), 200)

    def test_addon_failures_continue_queue_and_remain_reported_after_success(self):
        self.existing()
        for outcomes in [
            [("stack", 0), ("edge", 1), ("datagen", 0)],
            [("edge", 1), ("datagen", 0)],
            [("edge", 1)],
            [("edge", 1), ("datagen", 2)],
            [("edge", 0), ("datagen", 1)],
            [("edge", 0), ("datagen", 0)],
        ]:
            with self.subTest(outcomes=outcomes):
                self.dashboard.job = {"status": "running", "logs": []}
                processes = []
                failures = [feature for feature, code in outcomes if code]
                commands = [(feature, ["bash", "script.sh", feature, "4.14.0"]) for feature, _ in outcomes]
                for feature, code in outcomes:
                    process = MagicMock()
                    process.__enter__.return_value = process
                    process.stdout = io.StringIO(f"Deploying {feature}\n")
                    process.wait.return_value = code
                    process.returncode = code
                    processes.append(process)
                with patch.object(ui.subprocess, "Popen", side_effect=processes) as popen:
                    self.dashboard.run_job(commands)
                self.assertEqual([call.args[0] for call in popen.call_args_list], [command for _, command in commands])
                self.assertEqual(self.dashboard.job["status"], "failed" if failures else "succeeded")
                self.assertEqual(self.dashboard.job["phase"], "failed" if failures else "completed")
                self.assertIsNotNone(self.dashboard.job["finishedAt"])
                self.assertIsNone(self.dashboard.process)
                incomplete = ui.Dashboard(self.dashboard.workdir).deployment()["incomplete"]
                if failures:
                    self.assertIn(f"failed components: {', '.join(failures)}.", self.dashboard.job["error"])
                    self.assertIn(self.dashboard.job["error"], self.dashboard.job["logs"])
                    self.assertIn(f"Setup for {', '.join(failures)} is unfinished.", incomplete)
                    for feature, code in outcomes:
                        if code:
                            self.assertTrue(any(f"{feature} failed (exit {code})" in line and "Continuing" in line for line in self.dashboard.job["logs"]))
                else:
                    self.assertIsNone(self.dashboard.job["error"])
                    self.assertIsNone(incomplete)

    def test_shutdown_during_later_addon_preserves_prior_failures_and_stops_queue(self):
        self.existing()
        self.dashboard.job = {"status": "running", "logs": []}

        def start(command, **kwargs):
            self.assertEqual(self.dashboard.job["status"], "running")
            process = MagicMock()
            process.__enter__.return_value = process
            process.stdout = io.StringIO("")
            process.wait.return_value = process.returncode = 1
            if command[2] == "datagen":
                self.assertIn("edge, datagen", self.dashboard.deployment()["incomplete"])
                self.dashboard.stopping.set()
            return process

        commands = [(feature, ["bash", "script.sh", feature, "4.15.0"]) for feature in ["edge", "datagen", "edge"]]
        with patch.object(ui.subprocess, "Popen", side_effect=start) as popen:
            self.dashboard.run_job(commands)
        self.assertEqual(popen.call_count, 2)
        self.assertEqual(self.dashboard.job["status"], "failed")
        self.assertEqual(self.dashboard.job["phase"], "interrupted")
        self.assertIn("interrupted", self.dashboard.job["error"])
        self.assertIn("edge, datagen", self.dashboard.deployment()["incomplete"])
        self.assertIsNone(self.dashboard.process)

    def test_immediate_cleanup_tracks_processes_and_reports_stop_or_cleanup_errors(self):
        unpause = ("unpause", ["docker", "unpause", "a" * 12])
        stop = ("stop", ["docker", "stop", "--time", "10", "a" * 12])
        cleanup = ("delete", ["bash", str(ui.ROOT / "script.sh"), "cleanup"])
        for commands, return_codes, expected in [
            ([unpause, stop, cleanup], [1, 0, 0], "succeeded"),
            ([stop, cleanup], [1], "failed"),
            ([cleanup], [1], "failed"),
        ]:
            with self.subTest(commands=commands, return_codes=return_codes):
                self.dashboard.job = {"status": "running", "logs": []}
                processes = []
                for return_code in return_codes:
                    process = MagicMock()
                    process.__enter__.return_value = process
                    process.stdout = io.StringIO("Cleanup progress\n")
                    process.wait.return_value = return_code
                    process.returncode = return_code
                    processes.append(process)
                with patch.object(ui.subprocess, "Popen", side_effect=processes) as popen:
                    self.dashboard.run_job(commands)
                self.assertEqual(self.dashboard.job["status"], expected)
                self.assertEqual(popen.call_count, len(return_codes))
                self.assertTrue(all(call.kwargs["start_new_session"] for call in popen.call_args_list))
                self.assertIsNone(self.dashboard.process)
                self.assertFalse(self.dashboard.stopping.is_set())
                if expected == "failed":
                    self.assertIn("failed (exit 1)", self.dashboard.job["error"])
                else:
                    self.assertEqual(self.dashboard.job["phase"], "completed")

    def test_linked_marker_is_reported_as_unreadable_and_replaced_privately(self):
        self.existing()
        target = Path(self.temp.name) / "fixture.txt"
        target.write_text("original fixture contents")
        marker = self.dashboard.workdir / ".dashboard-incomplete"
        marker.symlink_to(target)
        self.assertIn("could not be read", self.dashboard.deployment()["incomplete"])

        self.dashboard.mark_incomplete("edge")
        self.assertEqual(target.read_text(), "original fixture contents")
        self.assertFalse(marker.is_symlink())
        self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        self.assertIn("Setup for edge is unfinished.", self.dashboard.deployment()["incomplete"])

    def test_failed_setup_persists_marker_blocks_retry_and_success_clears_it(self):
        self.existing()
        self.dashboard.job = {"status": "running", "logs": []}
        process = MagicMock()
        process.__enter__.return_value = process
        process.stdout = io.StringIO("")
        process.wait.return_value = 1
        process.returncode = 1
        with patch.object(ui.subprocess, "Popen", return_value=process):
            self.dashboard.run_job([("edge", ["bash", "script.sh", "edge", "4.14.0"])])
        (self.dashboard.workdir / "edge-compose.yml").touch()
        reloaded = ui.Dashboard(self.dashboard.workdir)
        self.assertIn("edge", reloaded.deployment()["incomplete"])
        self.assertRegex(reloaded.deployment()["incomplete"], "Stop and delete in Monitor.*wait for cleanup")
        self.assertNotIn("Delete deployment", reloaded.deployment()["incomplete"])
        with self.assertRaisesRegex(ValueError, "unfinished"):
            reloaded.deploy({"version": "4.14.0", "features": ["edge"]})
        # Lifecycle actions must not erase evidence of failed setup.
        process.wait.return_value = 0
        process.returncode = 0
        with patch.object(ui.subprocess, "Popen", return_value=process):
            self.dashboard.run_job([("stop", ["docker", "stop", "abc"])])
        self.assertIsNotNone(reloaded.deployment()["incomplete"])
        with patch.object(ui.subprocess, "Popen", return_value=process):
            self.dashboard.run_job([("edge", ["bash", "script.sh", "edge", "4.14.0"])])
        self.assertIsNone(reloaded.deployment()["incomplete"])


class PasswordTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dashboard = ui.Dashboard(Path(self.temp.name) / "cribl-lab")
        self.dashboard.workdir.mkdir()
        (self.dashboard.workdir / "PRODUCT").write_text("cribl\n")
        self.payload = {"workdir": str(self.dashboard.workdir)}

    def write_env(self, content):
        (self.dashboard.workdir / ".env").write_text("COMPOSE_PROJECT_NAME=cribl_test\nPORT_OFFSET=0\n" + content)

    def test_generated_passwords_come_from_env_for_all_supported_versions(self):
        for version in ["4.0.0", "4.15.0", "5.0.0"]:
            with self.subTest(version=version):
                (self.dashboard.workdir / "VERSION").write_text(version)
                self.write_env("OTHER_PASSWORD=unrelated\nCRIBL_ADMIN_PASSWORD=test=value\n")
                self.assertEqual(self.dashboard.password(self.payload), {"password": "test=value"})
                self.assertNotIn("test=value", json.dumps(self.dashboard.config()))
                self.assertNotIn("test=value", json.dumps(self.dashboard.deployment()))

    def test_foreign_product_credentials_are_never_read(self):
        self.write_env("CRIBL_ADMIN_PASSWORD=private-value\n")
        (self.dashboard.workdir / "PRODUCT").write_text("other-product\n")
        with self.assertRaisesRegex(ValueError, "not a Cribl lab") as error:
            self.dashboard.password(self.payload)
        self.assertNotIn("private-value", str(error.exception))

    def test_missing_ambiguous_and_unreadable_credentials_fail_without_leaking_values(self):
        (self.dashboard.workdir / "VERSION").write_text("4.15.0")
        for content in ["OTHER_PASSWORD=secret\n", "CRIBL_ADMIN_PASSWORD=\n", "CRIBL_ADMIN_PASSWORD=secret\nCRIBL_ADMIN_PASSWORD=other\n"]:
            self.write_env(content)
            with self.subTest(content=content), self.assertRaisesRegex(ValueError, "not available"):
                self.dashboard.password(self.payload)
        (self.dashboard.workdir / ".env").write_bytes(b"CRIBL_ADMIN_PASSWORD=secret\xff")
        with self.assertRaisesRegex(ValueError, "Could not read.*credentials") as error:
            self.dashboard.password(self.payload)
        self.assertNotIn("secret", str(error.exception))

    def test_stale_missing_and_symlink_targets_are_rejected(self):
        for payload in [{}, {"workdir": "/tmp/another-lab"}, {"workdir": None}]:
            with self.assertRaisesRegex(ValueError, "directory changed"):
                self.dashboard.password(payload)
        (self.dashboard.workdir / "VERSION").write_text("4.15.0")
        outside = Path(self.temp.name) / "other.env"
        outside.write_text("CRIBL_ADMIN_PASSWORD=outside\n")
        (self.dashboard.workdir / ".env").symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            self.dashboard.password(self.payload)


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.server = ui.Server(0, ui.Dashboard(Path(cls.temp.name) / "cribl-lab"))
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.temp.cleanup()

    def request(self, path, method="GET", body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()
        result = (response.status, response.read(), dict(response.getheaders()))
        connection.close()
        return result

    def test_api_host_origin_csrf_and_body_protection(self):
        status, data, headers = self.request("/api/config")
        self.assertEqual(status, 200)
        token = json.loads(data)["csrfToken"]
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertEqual(self.request("/api/config", headers={"Host": "attacker.example"})[0], 403)
        self.assertEqual(self.request("/api/config", headers={"Origin": "https://attacker.example"})[0], 403)
        self.assertEqual(self.request("/api/config", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.request("/api/action", "POST", "{}")[0], 403)
        valid = {"Content-Type": "application/json", "X-CSRF-Token": token}
        self.assertEqual(self.request("/api/action", "POST", "{" , valid)[0], 400)
        self.assertEqual(self.request("/api/action", "POST", "[]", valid)[0], 400)
        self.assertEqual(self.request("/api/action", "POST", " " * 8193, valid)[0], 400)
        with patch.object(self.server.dashboard, "action", return_value={"job": {"id": "test"}}) as action:
            self.assertEqual(self.request("/api/action", "POST", '{"action":"stop"}', valid)[0], 202)
            action.assert_called_once_with({"action": "stop"})

    def test_static_allowlist(self):
        for path in ["/../script.sh", "/server.py", "/.env", "/%2e%2e/script.sh", "/icons/../server.py", "/icons/SOURCES.txt", "/icons/unknown.svg"]:
            self.assertEqual(self.request(path)[0], 404)

    def test_workspace_pages_support_direct_navigation_and_reload(self):
        for path in ["/", "/index.html", "/ports", "/activity"]:
            with self.subTest(path=path):
                status, page, headers = self.request(path)
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
                self.assertEqual(page, (ui.UI / "index.html").read_bytes())
        self.assertEqual(self.request("/unknown-page")[0], 404)

    def test_password_requires_same_origin_and_csrf_and_is_never_cached(self):
        config = json.loads(self.request("/api/config")[1])
        body = json.dumps({"workdir": config["workdir"]})
        headers = {"Content-Type": "application/json", "X-CSRF-Token": config["csrfToken"]}
        with patch.object(self.server.dashboard, "password", return_value={"password": "test-secret"}) as password:
            self.assertEqual(self.request("/api/password")[0], 404)
            self.assertEqual(self.request("/api/password", "POST", body)[0], 403)
            self.assertEqual(self.request("/api/password", "POST", body, {**headers, "Origin": "https://attacker.example"})[0], 403)
            self.assertEqual(self.request("/api/password", "POST", body, {**headers, "Sec-Fetch-Site": "cross-site"})[0], 403)
            password.assert_not_called()
            status, data, response_headers = self.request("/api/password", "POST", body, headers)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(data), {"password": "test-secret"})
            self.assertEqual(response_headers["Cache-Control"], "no-store")
            password.assert_called_once_with({"workdir": config["workdir"]})

    def test_product_logos_are_served_locally(self):
        for path in ui.PRODUCT_LOGOS:
            with self.subTest(path=path):
                status, data, headers = self.request(path)
                self.assertEqual(status, 200)
                self.assertEqual(data, (ui.UI / path[1:]).read_bytes())
                self.assertEqual(headers["Content-Type"], "image/png" if path.endswith(".png") else "image/svg+xml")

    def test_architecture_images_are_served_locally_for_every_setup(self):
        for setup in ui.SETUPS:
            with self.subTest(setup=setup["id"]):
                status, data, headers = self.request(f"/architectures/{setup['id']}.png")
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], "image/png")
                self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertEqual(data, (ui.ROOT / "docs/assets/imagegen/architectures" / f"{setup['id']}.png").read_bytes())

    def test_architecture_images_keep_the_static_allowlist_and_request_protection(self):
        for path in ["/architectures/unknown.png", "/architectures/../server.py",
                     "/architectures/%2e%2e/server.py", "/architectures/minimal.png/../prompts.json",
                     "/architectures/prompts.json", "/architectures/scenario-prompts.json",
                     "/architectures/cribl-deployment-architectures.zip", "/architectures/cribl-scenario-architectures.zip"]:
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 404)
        for headers in [{"Host": "attacker.example"}, {"Origin": "https://attacker.example"},
                        {"Sec-Fetch-Site": "cross-site"}]:
            with self.subTest(headers=headers):
                self.assertEqual(self.request("/architectures/minimal.png", headers=headers)[0], 403)

    def test_deployment_selection_endpoint_requires_csrf_and_returns_selected_config(self):
        config = json.loads(self.request("/api/config")[1])
        headers = {"Content-Type": "application/json", "X-CSRF-Token": config["csrfToken"]}
        payload = {"workdir": str(Path(self.temp.name) / "comparison_4150"), "currentWorkdir": config["workdir"]}
        with patch.object(self.server.dashboard, "select", return_value={**config, "workdir": payload["workdir"]}) as select:
            self.assertEqual(self.request("/api/select", "POST", json.dumps(payload))[0], 403)
            select.assert_not_called()
            status, body, _ = self.request("/api/select", "POST", json.dumps(payload), headers)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["workdir"], payload["workdir"])
            select.assert_called_once_with(payload)

    def test_stale_selected_deployment_cannot_shutdown_the_dashboard(self):
        config = json.loads(self.request("/api/config")[1])
        headers = {"Content-Type": "application/json", "X-CSRF-Token": config["csrfToken"]}
        with patch.object(self.server, "request_shutdown") as shutdown:
            status, body, _ = self.request("/api/shutdown", "POST", json.dumps({"exitMode": config["exitMode"], "workdir": "/tmp/stale-lab_4150"}), headers)
            self.assertEqual(status, 400)
            self.assertIn("directory changed", json.loads(body)["error"])
            self.assertFalse(self.server.dashboard.stopping.is_set())
            shutdown.assert_not_called()

    def test_header_and_cribl_product_logos_are_served(self):
        for filename in ("cribl.svg", "cribl-stream.svg", "cribl-edge.svg"):
            with self.subTest(filename=filename):
                status, data, headers = self.request("/icons/" + filename)
                self.assertEqual(status, 200)
                self.assertEqual(headers["Content-Type"], "image/svg+xml")
                self.assertIn(b"<svg", data)
        status, page, headers = self.request("/")
        self.assertEqual(status, 200)
        status, data, headers = self.request("/icons/cribl-deployment-lab.png")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertIn(b'src="/icons/cribl-deployment-lab.png"', page)
        self.assertIn(b'aria-label="Cribl deployment lab home"', page)

    def test_individual_action_endpoint_targets_one_container_and_rejects_stale_targets(self):
        token = json.loads(self.request("/api/config")[1])["csrfToken"]
        headers = {"Content-Type": "application/json", "X-CSRF-Token": token}
        containers = [{"id": "a" * 12, "service": "worker1", "state": "exited"}]
        with patch.object(self.server.dashboard, "containers", return_value=({"available": True}, containers)), patch.object(self.server.dashboard, "start_job", return_value={"job": {"id": "individual"}}) as job:
            for action in ["start", "stop", "restart"]:
                payload = {"action": action, "containerId": "a" * 12}
                status, body, _ = self.request("/api/container-action", "POST", json.dumps(payload), headers)
                self.assertEqual(status, 202)
                self.assertEqual(json.loads(body), {"job": {"id": "individual"}})
                self.assertEqual(job.call_args.args[0][0][1][-1], "a" * 12)
            job.reset_mock()
            status, body, _ = self.request("/api/container-action", "POST", json.dumps({"action": "start", "containerId": "b" * 12}), headers)
            self.assertEqual(status, 400)
            self.assertIn("no longer available", json.loads(body)["error"])
            job.assert_not_called()

    def test_individual_action_endpoint_requires_a_target_before_delegating(self):
        token = json.loads(self.request("/api/config")[1])["csrfToken"]
        headers = {"Content-Type": "application/json", "X-CSRF-Token": token}
        with patch.object(self.server.dashboard, "action") as action, patch.object(self.server.dashboard, "start_job") as job:
            for value in ["start", "stop", "restart"]:
                status, body, _ = self.request("/api/container-action", "POST", json.dumps({"action": value}), headers)
                self.assertEqual(status, 400)
                self.assertIn("Choose a container", json.loads(body)["error"])
            action.assert_not_called()
            job.assert_not_called()

    def test_versions_validate_setup_and_enforce_required_components(self):
        registry = self.server.dashboard.registry
        with patch.object(registry, "versions", return_value={"versions": ["4.14.0"]}) as versions:
            for setup in ["", "unknown", "minimal%3Bid"]:
                self.assertEqual(self.request("/api/versions?setup=" + setup)[0], 400)
            versions.assert_not_called()
            status, body, _ = self.request("/api/versions?setup=hybrid&features=stack&refresh=1")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["versions"], ["4.14.0"])
            versions.assert_called_once_with(["stack", "edge"], True, setup="hybrid")

    def test_immediate_cleanup_requires_csrf_and_server_confirmation(self):
        token = json.loads(self.request("/api/config")[1])["csrfToken"]
        headers = {"Content-Type": "application/json", "X-CSRF-Token": token}
        payload = {"action": "delete", "confirmation": "DELETE"}
        self.assertEqual(self.request("/api/action", "POST", json.dumps(payload))[0], 403)
        with patch.object(self.server.dashboard, "containers", return_value=({"available": True}, [])), patch.object(self.server.dashboard, "start_job", return_value={"job": {"id": "cleanup"}}) as job:
            for action in ["delete", "delete-images"]:
                self.assertEqual(self.request("/api/action", "POST", json.dumps({"action": action}), headers)[0], 400)
            job.assert_not_called()
            status, body, _ = self.request("/api/action", "POST", json.dumps(payload), headers)
            self.assertEqual(status, 202)
            self.assertEqual(json.loads(body), {"job": {"id": "cleanup"}})

    def test_exit_settings_and_shutdown_require_csrf_and_deletion_confirmation(self):
        token = json.loads(self.request("/api/config")[1])["csrfToken"]
        headers = {"Content-Type": "application/json", "X-CSRF-Token": token}
        for endpoint in ["/api/settings", "/api/shutdown"]:
            self.assertEqual(self.request(endpoint, "POST", "{}")[0], 403)
        for payload in [{}, {"exitMode": True}, {"exitMode": []}, {"exitMode": "delete"}, {"exitMode": "delete-images", "confirmation": "no"}]:
            self.assertEqual(self.request("/api/settings", "POST", json.dumps(payload), headers)[0], 400)
        try:
            self.assertEqual(self.request("/api/settings", "POST", '{"exitMode":"delete-images","confirmation":"DELETE"}', headers)[0], 200)
            self.assertEqual(json.loads(self.request("/api/config")[1])["exitMode"], "delete-images")
            with patch.object(self.server, "request_shutdown") as shutdown:
                for stale in [{}, {"exitMode": "keep"}, {"exitMode": []}]:
                    self.assertEqual(self.request("/api/shutdown", "POST", json.dumps(stale), headers)[0], 400)
                shutdown.assert_not_called()
                self.assertFalse(self.server.dashboard.stopping.is_set())
                status, body, _ = self.request("/api/shutdown", "POST", '{"exitMode":"delete-images"}', headers)
                self.assertEqual(status, 202)
                self.assertEqual(json.loads(body), {"stopping": True, "exitMode": "delete-images"})
                shutdown.assert_called_once()
            self.assertEqual(self.request("/api/settings", "POST", '{"exitMode":"keep"}', headers)[0], 400)
            self.assertEqual(json.loads(self.request("/api/config")[1])["exitMode"], "delete-images")
        finally:
            self.server.dashboard.exit_mode = "keep"
            self.server.dashboard.stopping.clear()


class ShutdownIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.calls = self.directory / "docker-calls.jsonl"
        docker = self.directory / "docker"
        docker.write_text(f"#!{sys.executable}\n" + '''import json, os, sys, time
args = sys.argv[1:]
with open(os.environ["DASHBOARD_TEST_DOCKER_CALLS"], "a") as output:
    output.write(json.dumps(args) + "\\n")
workdir = os.environ.get("DASHBOARD_TEST_WORKDIR", os.path.join(os.environ["HOME"], "cribl-lab"))
rows = [
    {"ID": "a" * 12, "Names": "worker1_4140", "State": "running", "Status": "Up 3 minutes", "Labels": "com.docker.compose.project=cribl_test,com.docker.compose.service=worker1"},
    {"ID": "b" * 12, "Names": "setup_4140", "State": "exited", "Status": "Exited (0) 3 minutes ago", "Labels": "com.docker.compose.project=cribl_test,com.docker.compose.service=setup"},
]
if args == ["ps", "-a", "--filter", "label=com.docker.compose.project=cribl_test", "--filter", "label=com.docker.compose.project.working_dir=" + workdir, "--format", "{{json .}}"]:
    for row in rows:
        print(json.dumps(row))
elif len(args) == 6 and args[:5] == ["ps", "-a", "--filter", "label=com.docker.compose.project", "--format"]:
    for row, service in zip(rows, ["worker1", "setup"]):
        print(json.dumps({"container": row, "project": "cribl_test", "workdir": workdir, "service": service}))
elif args == ["ps", "-aq", "--filter", "label=com.docker.compose.project=cribl_test"]:
    print("a" * 12 + "\\n" + "b" * 12)
elif args == ["network", "ls", "-q", "--filter", "label=com.docker.compose.project=cribl_test"]:
    print("owned-network")
elif args == ["volume", "ls", "-q", "--filter", "label=com.docker.compose.project=cribl_test"]:
    print("owned-volume")
elif args == ["stop", "--time", "10", "a" * 12]:
    while os.path.exists(os.environ.get("DASHBOARD_TEST_STOP_GATE", "")):
        time.sleep(0.02)
elif args == ["inspect", "--format", "{{.Image}}", "a" * 12, "b" * 12]:
    print("sha256:" + "c" * 64)
    print("sha256:" + "c" * 64)
elif args == ["inspect", "--format", '{{index .Config.Labels "com.docker.compose.project.working_dir"}}', "a" * 12, "b" * 12]:
    print(os.environ["DASHBOARD_TEST_WORKDIR"] + "\\n" + os.environ["DASHBOARD_TEST_WORKDIR"])
elif args == ["image", "ls", "-a", "-q", "--no-trunc"]:
    print("sha256:" + "c" * 64)
elif args == ["ps", "-aq", "--filter", "ancestor=sha256:" + "c" * 64]:
    pass
elif args not in [["stop", "--time", "30", "a" * 12, "b" * 12], ["rm", "a" * 12, "b" * 12], ["network", "rm", "owned-network"], ["volume", "rm", "owned-volume"], ["image", "rm", "sha256:" + "c" * 64]]:
    print("Unexpected fake Docker operation: " + repr(args), file=sys.stderr)
    sys.exit(91)
''')
        docker.chmod(0o700)
        home = self.directory / "home"
        home.mkdir()
        self.workdir = home / "cribl-lab"
        self.environment = dict(os.environ, HOME=str(home), PATH=str(self.directory) + os.pathsep + os.environ.get("PATH", os.defpath),
                                DASHBOARD_TEST_DOCKER_CALLS=str(self.calls), TERM="dumb")

    def request(self, port, path, data=None, token=None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
        try:
            connection.request("GET" if data is None else "POST", path, None if data is None else json.dumps(data),
                               {} if token is None else {"Content-Type": "application/json", "X-CSRF-Token": token})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def start_server(self):
        self.workdir.mkdir(exist_ok=True)
        self.environment["DASHBOARD_TEST_WORKDIR"] = str(self.workdir)
        (self.workdir / "PRODUCT").write_text("cribl\n")
        (self.workdir / ".env").write_text("COMPOSE_PROJECT_NAME=cribl_test\nPORT_OFFSET=0\n")
        (self.workdir / "VERSION").write_text("4.14.0")
        (self.workdir / "stack-compose.yml").write_text("services:\n  worker1:\n    image: cribl/cribl:4.14.0\n")
        (self.workdir / ".deployment-images").write_text("cribl/cribl:4.14.0\n")
        with socket.socket() as reserved:
            reserved.bind(("127.0.0.1", 0))
            port = reserved.getsockname()[1]
        process = subprocess.Popen([sys.executable, str(ui.UI / "server.py"), "--port", str(port)], env=self.environment,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(self.stop_process, process)
        deadline = time.monotonic() + 5
        while process.poll() is None and time.monotonic() < deadline:
            try:
                status, config = self.request(port, "/api/config")
                if status == 200:
                    return process, port, config["csrfToken"]
            except OSError:
                pass
            time.sleep(0.02)
        self.fail("Dashboard failed to start: " + process.communicate(timeout=1)[0])

    @staticmethod
    def stop_process(process):
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=5)

    def assert_exited_and_port_released(self, process, port, mode):
        output, _ = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, output)
        self.assertNotIn("Traceback", output)
        calls = [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []
        expected_stops = [["stop", "--time", "10", "a" * 12]] if mode != "keep" else []
        if mode in {"delete", "delete-images"}:
            expected_stops.append(["stop", "--time", "30", "a" * 12, "b" * 12])
        self.assertEqual([call for call in calls if call[0] == "stop"], expected_stops)
        removals = [call for call in calls if call[0] == "rm" or call[:2] in [["network", "rm"], ["volume", "rm"], ["image", "rm"]]]
        expected = [] if mode in {"keep", "stop"} else [["rm", "a" * 12, "b" * 12], ["network", "rm", "owned-network"], ["volume", "rm", "owned-volume"]]
        if mode == "delete-images":
            expected.append(["image", "rm", "sha256:" + "c" * 64])
        self.assertEqual(removals, expected, output)
        self.assertEqual(self.workdir.exists(), mode in {"keep", "stop"})
        with ui.Server(port, ui.Dashboard(self.directory / "unused")):
            pass
        self.calls.unlink(missing_ok=True)

    def test_terminal_signals_release_port_and_apply_all_exit_modes(self):
        for terminal_signal in [signal.SIGINT, signal.SIGTERM, signal.SIGHUP]:
            for mode in ["keep", "stop", "delete", "delete-images"]:
                with self.subTest(terminal_signal=terminal_signal, mode=mode):
                    process, port, token = self.start_server()
                    self.assertEqual(self.request(port, "/api/settings", {"exitMode": mode, "confirmation": "DELETE"}, token)[0], 200)
                    process.send_signal(terminal_signal)
                    self.assert_exited_and_port_released(process, port, mode)

    def test_browser_exit_releases_port_and_applies_all_exit_modes(self):
        for mode in ["keep", "stop", "delete", "delete-images"]:
            with self.subTest(mode=mode):
                process, port, token = self.start_server()
                self.assertEqual(self.request(port, "/api/settings", {"exitMode": mode, "confirmation": "DELETE"}, token)[0], 200)
                status, result = self.request(port, "/api/shutdown", {"exitMode": mode}, token)
                self.assertEqual(status, 202)
                self.assertEqual(result, {"stopping": True, "exitMode": mode})
                self.assert_exited_and_port_released(process, port, mode)

    def test_immediate_cleanup_keeps_dashboard_open_and_ready_for_a_new_deployment(self):
        for action in ["delete", "delete-images"]:
            with self.subTest(action=action):
                process, port, token = self.start_server()
                status, result = self.request(port, "/api/action", {"action": action, "confirmation": "DELETE"}, token)
                self.assertEqual(status, 202)
                self.assertEqual(result["job"]["status"], "running")
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    status, result = self.request(port, "/api/status")
                    if result["job"]["status"] != "running":
                        break
                    time.sleep(0.02)
                self.assertEqual(status, 200)
                self.assertEqual(result["job"]["status"], "succeeded", result["job"])
                self.assertFalse(result["deployment"]["exists"])
                self.assertFalse(result["deployment"]["incomplete"])
                self.assertEqual(result["deployment"]["features"], [])
                self.assertEqual(result["exitMode"], "keep")
                self.assertEqual(self.request(port, "/api/config")[1]["csrfToken"], token)
                self.assertIsNone(process.poll())
                self.assertEqual(self.request(port, "/api/shutdown", {"exitMode": "keep"}, token)[0], 202)
                self.assert_exited_and_port_released(process, port, action)

    def test_custom_versioned_directory_is_restored_and_deleted_without_touching_siblings(self):
        legacy = self.workdir
        legacy.mkdir()
        (legacy / "keep").touch()
        sibling = self.directory / "custom lab_4160"
        sibling.mkdir()
        (sibling / "keep").touch()
        self.workdir = self.directory / "custom lab_4150"
        catalog = ui.Catalog(legacy.parent / ".config/cribl-deployment-lab/deployments.sqlite3")
        for immediate in [False, True]:
            for mode in ["delete", "delete-images"]:
                with self.subTest(immediate=immediate, mode=mode):
                    catalog.select(str(self.workdir), str(self.directory / "custom lab"))
                    process, port, token = self.start_server()
                    self.assertEqual(self.request(port, "/api/config")[1]["workdir"], str(self.workdir))
                    if immediate:
                        self.assertEqual(self.request(port, "/api/action", {"action": mode, "confirmation": "DELETE"}, token)[0], 202)
                        deadline = time.monotonic() + 5
                        while time.monotonic() < deadline:
                            result = self.request(port, "/api/status")[1]
                            if result["job"]["status"] != "running":
                                break
                            time.sleep(0.02)
                        self.assertEqual(result["job"]["status"], "succeeded", result["job"])
                    else:
                        self.assertEqual(self.request(port, "/api/settings", {"exitMode": mode, "confirmation": "DELETE"}, token)[0], 200)
                    self.assertEqual(self.request(port, "/api/shutdown", {"exitMode": "keep" if immediate else mode}, token)[0], 202)
                    self.assert_exited_and_port_released(process, port, mode)
                    self.assertTrue((legacy / "keep").exists())
                    self.assertTrue((sibling / "keep").exists())

    def test_port_is_released_before_slow_container_shutdown_finishes(self):
        gate = self.directory / "hold-docker-stop"
        gate.touch()
        self.environment["DASHBOARD_TEST_STOP_GATE"] = str(gate)
        process, port, token = self.start_server()
        self.assertEqual(self.request(port, "/api/settings", {"exitMode": "stop"}, token)[0], 200)
        try:
            process.send_signal(signal.SIGTERM)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                calls = self.calls.read_text() if self.calls.exists() else ""
                if '["stop",' in calls:
                    break
                time.sleep(0.02)
            self.assertIn('["stop",', calls)
            self.assertIsNone(process.poll())
            with ui.Server(port, ui.Dashboard(self.directory / "unused")):
                pass
        finally:
            gate.unlink(missing_ok=True)
        self.assert_exited_and_port_released(process, port, "stop")

    def test_occupied_port_reports_problem_without_stopping_existing_server(self):
        process, port, _ = self.start_server()
        duplicate = subprocess.run([sys.executable, str(ui.UI / "server.py"), "--port", str(port)], env=self.environment,
                                   capture_output=True, text=True, timeout=5)
        self.assertNotEqual(duplicate.returncode, 0)
        output = duplicate.stdout + duplicate.stderr
        self.assertIn("already in use", output.lower())
        self.assertNotIn("Traceback", output)
        self.assertIsNone(process.poll())
        self.assertEqual(self.request(port, "/api/config")[0], 200)
        self.assertFalse(self.calls.exists())


if __name__ == "__main__":
    unittest.main()
