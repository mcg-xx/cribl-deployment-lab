#!/usr/bin/env python3
"""Directory selection and cleanup checks; Docker and deployments are mocked."""
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from test_ui import ui


class WorkdirTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.dashboard = ui.Dashboard(self.directory / "cribl-lab")
        self.dashboard.containers = MagicMock(return_value=({"available": True}, []))
        self.dashboard.registry.versions = MagicMock(return_value={"versions": ["4.15.2", "4.16.0", "4.1.12", "4.11.2"]})
        self.dashboard.start_job = MagicMock(return_value={"job": {}})
        available = patch("deployments.ports_available", return_value=True)
        available.start()
        self.addCleanup(available.stop)

    def deploy(self, **data):
        return self.dashboard.deploy({"version": "4.15.2", "features": ["stack"], **data})

    def existing(self, path=None, version="4.15.2"):
        path = path or self.dashboard.workdir
        path.mkdir(parents=True)
        (path / "VERSION").write_text(version)
        (path / "stack-compose.yml").touch()
        (path / "PRODUCT").write_text("cribl\n")
        saved = self.dashboard.catalog.get(path)
        if saved and saved["project"]:
            (path / ".env").write_text(f'COMPOSE_PROJECT_NAME={saved["project"]}\nPORT_OFFSET={saved["port_offset"]}\n')

    def test_default_and_custom_paths_suffix_once_and_follow_version_changes(self):
        self.deploy()
        self.assertEqual(self.dashboard.workdir, self.directory / "cribl-lab_4152")
        self.deploy(version="4.16.0")
        self.assertEqual(self.dashboard.workdir, self.directory / "cribl-lab_4160")
        for base in [str(self.directory / "my lab"), str(self.directory / "my lab_4152") + "/"]:
            with self.subTest(base=base):
                self.deploy(workdir=base)
                self.assertEqual(self.dashboard.workdir, self.directory / "my lab_4152")
                self.assertEqual(self.dashboard.config()["envPath"], str(self.directory / "my lab_4152/.env"))
                self.assertEqual(self.dashboard.deployment()["workdir"], str(self.dashboard.workdir))
        with patch.dict(os.environ, {"HOME": str(self.directory)}):
            self.deploy(workdir="~/another lab")
        self.assertEqual(self.dashboard.workdir, self.directory / "another lab_4152")

    def test_legacy_and_versioned_deployments_keep_exact_path_for_addons(self):
        self.existing()
        self.deploy(features=["datagen"])
        self.assertEqual(self.dashboard.workdir, self.directory / "cribl-lab")
        self.assertEqual(self.dashboard.start_job.call_args.args[0][0][0], "datagen")
        with self.assertRaisesRegex(ValueError, "keeps its directory"):
            self.deploy(workdir=str(self.directory / "moved"), features=["datagen"])
        self.dashboard.workdir = self.directory / "my lab_4152"
        self.dashboard.workdir_base = self.directory / "my lab"
        self.existing()
        (self.dashboard.workdir / ".env").write_text("COMPOSE_PROJECT_NAME=cribl_second\nPORT_OFFSET=300\n")
        self.deploy(workdir=str(self.dashboard.workdir_base), features=["datagen"])
        self.assertEqual(self.dashboard.workdir.name, "my lab_4152")

    def test_exact_versioned_path_preserves_base_for_the_next_version(self):
        self.deploy(workdir=str(self.directory / "my lab_4152"))
        self.assertEqual(self.dashboard.workdir_base, self.directory / "my lab")
        self.existing()
        restored = ui.Dashboard(self.dashboard.workdir)
        self.assertEqual(restored.workdir_base, self.directory / "my lab")
        self.deploy(version="4.16.0", create=True)
        self.assertEqual(self.dashboard.workdir, self.directory / "my lab_4160")

    def test_unrelated_existing_target_and_version_collision_are_not_adopted(self):
        original = self.dashboard.workdir
        target = self.directory / "unrelated_4152"
        target.mkdir()
        sentinel = target / "notes"
        sentinel.write_text("keep")
        with self.assertRaisesRegex(ValueError, "already exists and is incomplete"):
            self.deploy(workdir=str(self.directory / "unrelated"))
        self.assertEqual(self.dashboard.workdir, original)
        self.assertEqual(sentinel.read_text(), "keep")
        self.existing(self.directory / "cribl-lab_4112", "4.1.12")
        with self.assertRaisesRegex(ValueError, "different"):
            self.deploy(version="4.11.2")
        self.assertEqual(self.dashboard.workdir, original)
        self.dashboard.start_job.assert_not_called()

    def test_invalid_paths_busy_jobs_and_existing_containers_cannot_switch_target(self):
        original = self.dashboard.workdir
        for value in [None, True, [], {}, "", " ", "/", "//", ".", "../lab", "relative", str(Path.home()), str(ui.ROOT), str(ui.ROOT.parent), "/tmp/lab\nwrong", "/tmp/lab\0wrong"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.deploy(workdir=value)
        alias = self.directory / "home-alias"
        alias.symlink_to(Path.home(), target_is_directory=True)
        with self.assertRaises(ValueError):
            self.deploy(workdir=str(alias))
        self.dashboard.job = {"status": "running"}
        with self.assertRaisesRegex(ValueError, "already running"):
            self.deploy(workdir=str(self.directory / "changed"))
        self.dashboard.job = None
        self.dashboard.containers.return_value = ({"available": True}, [{"id": "a" * 12}])
        with self.assertRaisesRegex(ValueError, "containers already exist"):
            self.deploy(workdir=str(self.directory / "changed"))
        self.assertEqual(self.dashboard.workdir, original)
        self.dashboard.start_job.assert_not_called()

    def test_selection_is_saved_before_launch_and_restored_after_restart_even_if_partial(self):
        self.dashboard.catalog = ui.Catalog(self.directory / ".config/cribl-deployment-lab/deployments.sqlite3")
        base = self.directory / "custom lab"
        self.deploy(workdir=str(base))
        saved = self.dashboard.catalog.get_selected()
        self.assertEqual(saved["workdir"], str(base) + "_4152")
        self.assertEqual(saved["workdirBase"], str(base))
        self.assertTrue(saved["project"].startswith("cribl_4152_"))
        self.assertIsInstance(saved["port_offset"], int)
        self.assertEqual(self.dashboard.catalog.path.stat().st_mode & 0o777, 0o600)
        self.dashboard.workdir.mkdir()
        (self.dashboard.workdir / "notes").write_text("partial setup")
        environment = dict(os.environ)
        environment.pop("WORKDIR", None)
        with patch.dict(os.environ, environment, clear=True), patch.object(ui.Path, "home", return_value=self.directory):
            restarted = ui.Dashboard()
        self.assertEqual(restarted.workdir, self.dashboard.workdir)
        self.assertEqual(restarted.workdir_base, base)
        self.assertTrue(restarted.deployment()["incomplete"])
        self.assertEqual(restarted.exit_mode, "keep")
        with patch.dict(os.environ, {"WORKDIR": str(base)}), patch.object(ui.Path, "home", return_value=self.directory):
            restarted = ui.Dashboard()
        self.assertEqual(restarted.workdir, self.dashboard.workdir)
        with patch.dict(os.environ, {"WORKDIR": str(self.directory / "explicit_4160")}), patch.object(ui.Path, "home", return_value=self.directory):
            explicit = ui.Dashboard()
        self.assertEqual(explicit.workdir.name, "explicit_4160")

    def test_save_failure_and_registry_failure_do_not_switch_cleanup_target_or_launch(self):
        original = self.dashboard.workdir
        self.dashboard.catalog = ui.Catalog(self.directory / "not-a-directory/deployments.sqlite3")
        self.dashboard.catalog.path.parent.write_text("keep")
        with self.assertRaisesRegex(ValueError, "Could not save"):
            self.deploy(workdir=str(self.directory / "custom"))
        self.assertEqual(self.dashboard.workdir, original)
        self.dashboard.registry.versions.return_value = {"versions": []}
        with self.assertRaisesRegex(ValueError, "not available"):
            self.deploy(workdir=str(self.directory / "custom"))
        self.assertEqual(self.dashboard.workdir, original)
        self.dashboard.start_job.assert_not_called()

    def test_cli_deployment_is_discovered_from_compose_working_directory(self):
        target = self.directory / "cribl-lab_4152"
        self.existing(target)
        with patch.object(ui.Path, "home", return_value=self.directory):
            ui.Catalog().select(str(target), str(self.directory / "cribl-lab"))
        environment = dict(os.environ, HOME=str(self.directory))
        environment.pop("WORKDIR", None)
        with patch.dict(os.environ, environment, clear=True), patch.object(ui.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, str(target) + "\n", "")):
            dashboard = ui.Dashboard()
        self.assertEqual(dashboard.workdir, target)
        self.assertEqual(dashboard.workdir_base, self.directory / "cribl-lab")
        self.assertEqual(dashboard.deployment()["version"], "4.15.2")

    def test_replaced_directory_symlinks_are_rejected_on_restart_and_cleanup(self):
        self.dashboard.catalog = ui.Catalog(self.directory / ".config/cribl-deployment-lab/deployments.sqlite3")
        self.deploy(workdir=str(self.directory / "lab"))
        unrelated = self.directory / "important"
        unrelated.mkdir()
        (unrelated / "keep").touch()
        self.dashboard.workdir.symlink_to(unrelated, target_is_directory=True)
        environment = dict(os.environ, HOME=str(self.directory))
        environment.pop("WORKDIR", None)
        with patch.dict(os.environ, environment, clear=True), self.assertRaisesRegex(ValueError, "Cannot restore"):
            ui.Dashboard()
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            self.dashboard.action({"action": "delete", "confirmation": "DELETE"})
        with self.assertRaisesRegex(RuntimeError, "Refusing"):
            self.dashboard.cleanup_deployment()
        self.assertTrue((unrelated / "keep").exists())

    def test_job_and_both_cleanup_routes_pass_exact_workdir_to_script(self):
        self.deploy(workdir=str(self.directory / "custom lab"))
        exact = str(self.directory / "custom lab_4152")
        for action in ["stack", "delete", "delete-images"]:
            with self.subTest(action=action):
                process = MagicMock()
                process.__enter__.return_value = process
                process.stdout = io.StringIO("")
                process.wait.return_value = 0
                self.dashboard.job = {"status": "running", "logs": []}
                if action == "stack":
                    commands = [("stack", ["bash", str(ui.ROOT / "script.sh"), "stack", "4.15.2"])]
                else:
                    self.dashboard.job = None
                    self.dashboard.action({"action": action, "confirmation": "DELETE"})
                    commands = self.dashboard.start_job.call_args.args[0]
                    self.dashboard.job = {"status": "running", "logs": []}
                with patch.object(ui.subprocess, "Popen", return_value=process) as popen:
                    self.dashboard.run_job(commands)
                self.assertEqual(popen.call_args.kwargs["env"]["WORKDIR"], exact)
                self.assertEqual(self.dashboard.job["status"], "succeeded")
        for images in [False, True]:
            process.communicate.return_value = ("", "")
            process.returncode = 0
            with patch.object(ui.subprocess, "Popen", return_value=process) as popen:
                self.dashboard.cleanup_deployment(images)
            self.assertEqual(popen.call_args.kwargs["env"]["WORKDIR"], exact)

    def test_stale_deletion_confirmation_cannot_target_a_different_directory(self):
        self.deploy(workdir=str(self.directory / "current"))
        self.dashboard.start_job.reset_mock()
        for mode in ["delete", "delete-images"]:
            stale = {"confirmation": "DELETE", "workdir": str(self.directory / "previous_4152")}
            with self.assertRaisesRegex(ValueError, "directory changed"):
                self.dashboard.action({"action": mode, **stale})
            with self.assertRaisesRegex(ValueError, "directory changed"):
                self.dashboard.settings({"exitMode": mode, **stale})
        self.assertEqual(self.dashboard.exit_mode, "keep")
        self.dashboard.start_job.assert_not_called()


if __name__ == "__main__":
    unittest.main()
