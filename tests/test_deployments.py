"""Catalog checks use temporary databases and mocked free ports; no Docker needed."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("deployments", ROOT / "ui/deployments.py")
deployments = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deployments)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.catalog = deployments.Catalog(self.directory / "config/deployments.sqlite3")
        self.available = patch.object(deployments, "ports_available", return_value=True).start()
        self.addCleanup(patch.stopall)

    def workdir(self, name="cribl-lab_4152"):
        return self.directory / name

    def existing(self, name="cribl-lab_4152", metadata="COMPOSE_PROJECT_NAME=cribl\nPORT_OFFSET=0\n"):
        path = self.workdir(name)
        path.mkdir()
        (path / "VERSION").write_text("4.15.2\n")
        (path / "stack-compose.yml").touch()
        (path / "PRODUCT").write_text("cribl\n")
        if metadata is not None:
            (path / ".env").write_text(metadata)
        return path

    def default_catalog(self):
        with patch.object(deployments.Path, "home", return_value=self.directory):
            return deployments.Catalog()

    def test_reservations_are_stable_and_different_versions_and_paths_do_not_overlap(self):
        first, second, same_version = self.workdir(), self.workdir("cribl-lab_4160"), self.workdir("other_4152")
        projects, ports = set(), set()
        for path, version in [(first, "4.15.2"), (second, "4.16.0"), (same_version, "4.15.2")]:
            project, offset = self.catalog.reserve(path, version)
            self.assertEqual(project, f"cribl_{version.replace('.', '')}_{hashlib.sha256(str(path).encode()).hexdigest()[:12]}")
            self.assertNotIn(project, projects)
            actual = {port + offset for port in deployments.BASE_PORTS}
            self.assertFalse(ports.intersection(actual))
            projects.add(project)
            ports.update(actual)
            self.assertEqual(self.catalog.reserve(path, version), (project, offset))
        self.assertEqual(self.available.call_count, 6)
        self.assertEqual(self.catalog.list()[0]["workdirBase"], str(self.workdir("cribl-lab")))
        self.assertEqual(len(deployments.Catalog(self.catalog.path).list()), 3)

    def test_candidates_skip_actual_port_collisions_and_busy_host_ports(self):
        self.available.side_effect = [False, True, True]
        self.assertEqual(self.catalog.reserve(self.workdir(), "4.15.2")[1], 100)
        self.assertEqual(self.catalog.reserve(self.workdir("other_4152"), "4.15.2")[1], 0)
        self.assertEqual(self.available.call_count, 3)

    def test_no_free_ports_does_not_leave_a_partial_reservation(self):
        self.available.return_value = False
        with self.assertRaisesRegex(ValueError, "No free port"):
            self.catalog.reserve(self.workdir(), "4.15.2")
        self.assertEqual(self.catalog.list(), [])

    def test_selection_remembers_all_paths_and_preserves_custom_base(self):
        first, second, custom_base = self.workdir(), self.workdir("other_4160"), self.workdir("custom")
        self.assertIsNone(self.catalog.get_selected())
        self.catalog.select(first, custom_base)
        self.catalog.reserve(first, "4.15.2")
        self.assertEqual(self.catalog.get_selected()["workdirBase"], str(custom_base))
        self.catalog.select(second, self.workdir("other"))
        self.assertEqual(self.catalog.get_selected()["workdir"], str(second))
        self.assertEqual(len(self.catalog.list()), 2)
        self.assertIsNone(self.catalog.get_selected()["project"])
        self.assertEqual(self.catalog.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.catalog.path.parent.stat().st_mode & 0o777, 0o700)

    def test_legacy_identity_is_imported_without_credentials_or_live_metadata(self):
        path = self.existing(metadata="CRIBL_ADMIN_PASSWORD=never-store-this\nCOMPOSE_PROJECT_NAME=cribl\nPORT_OFFSET=0\n")
        row = self.catalog.remember(path, self.workdir("cribl-lab"))
        self.assertEqual((row["project"], row["port_offset"]), ("cribl", 0))
        self.assertEqual(self.catalog.reserve(path, "4.15.2"), ("cribl", 0))
        self.available.assert_not_called()
        self.assertNotIn(b"never-store-this", self.catalog.path.read_bytes())
        self.assertEqual(set(row), {"workdir", "workdirBase", "project", "port_offset"})
        another = self.existing("other_4152", None)
        self.assertIsNone(deployments.read_identity(another))
        self.assertEqual(len(self.catalog.list()), 1)

    def test_old_catalog_keeps_selection_and_checks_initialization_against_disk(self):
        existing = self.existing()
        missing = self.workdir("absent")
        self.catalog.path.parent.mkdir()
        with closing(sqlite3.connect(self.catalog.path)) as database:
            database.execute("""CREATE TABLE deployments (workdir TEXT PRIMARY KEY, workdirBase TEXT NOT NULL,
                                project TEXT UNIQUE, port_offset INTEGER, selected INTEGER NOT NULL DEFAULT 0)""")
            database.executemany("INSERT INTO deployments VALUES (?, ?, ?, ?, ?)",
                                 [(str(existing), str(existing), "cribl", 0, 1),
                                  (str(missing), str(missing), "cribl_other", 100, 0)])
            database.commit()
        with ThreadPoolExecutor(max_workers=4) as workers:
            selected = list(workers.map(lambda _: self.catalog.get_selected(), range(4)))
        self.assertTrue(all(row["workdir"] == str(existing) for row in selected))
        self.catalog.remember(existing, existing)
        self.catalog.remember(missing, missing)
        self.assertEqual(self.catalog.get(existing)["initialized"], 1)
        self.assertIsNone(self.catalog.get(missing)["initialized"])

    def test_changed_identity_cannot_redirect_an_existing_reservation_or_selection(self):
        first = self.workdir()
        self.catalog.select(first, first)
        self.catalog.reserve(first, "4.15.2")
        first.mkdir()
        (first / "PRODUCT").write_text("cribl\n")
        (first / ".env").write_text("COMPOSE_PROJECT_NAME=changed\nPORT_OFFSET=0\n")
        with self.assertRaisesRegex(ValueError, "differs"):
            self.catalog.select(first, self.workdir("changed"))
        self.assertEqual(self.catalog.get_selected()["workdirBase"], str(first))
        with self.assertRaisesRegex(ValueError, "differs"):
            self.catalog.reserve(first, "4.15.2")

    def test_imported_offsets_cannot_overlap_other_deployments(self):
        first = self.existing(metadata="COMPOSE_PROJECT_NAME=first\nPORT_OFFSET=0\n")
        self.catalog.remember(first, first)
        second = self.existing("other_4152", "COMPOSE_PROJECT_NAME=second\nPORT_OFFSET=0\n")
        with self.assertRaisesRegex(ValueError, "conflict"):
            self.catalog.remember(second, second)
        self.assertEqual(len(self.catalog.list()), 1)

    def test_metadata_and_paths_are_validated_without_evaluation(self):
        path = self.existing()
        for metadata in ["COMPOSE_PROJECT_NAME=es;id\n", "PORT_OFFSET=12\n", "PORT_OFFSET=56100\n", "PORT_OFFSET=-100\n", "COMPOSE_PROJECT_NAME=cribl\nCOMPOSE_PROJECT_NAME=other\n"]:
            with self.subTest(metadata=metadata), self.assertRaises(ValueError):
                (path / ".env").write_text(metadata)
                deployments.read_identity(path)
        for version in [None, "4.15.2;id", "9.1", "3.0.0"]:
            with self.subTest(version=version), self.assertRaises(ValueError):
                self.catalog.reserve(self.workdir("new"), version)
        for value in ["relative", "/tmp/lab\nwrong", ""]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.catalog.remember(value, self.directory)
        alias = self.workdir("alias")
        alias.symlink_to(path, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            self.catalog.remember(alias, self.directory)

    def test_concurrent_creation_serializes_reservations_across_connections(self):
        paths = [self.workdir(f"lab{number}_4152") for number in range(8)]
        def reserve(path):
            return deployments.Catalog(self.catalog.path).reserve(path, "4.15.2")
        with ThreadPoolExecutor(max_workers=8) as workers:
            results = list(workers.map(reserve, paths))
        self.assertEqual(len({project for project, _ in results}), 8)
        ports = [port + offset for _, offset in results for port in deployments.BASE_PORTS]
        self.assertEqual(len(ports), len(set(ports)))
        with ThreadPoolExecutor(max_workers=8) as workers:
            repeated = list(workers.map(reserve, [paths[0]] * 8))
        self.assertEqual(len(set(repeated)), 1)
        self.assertEqual(len(self.catalog.list()), 8)

    def test_forget_is_idempotent_and_releases_only_its_reservation(self):
        self.catalog.forget(self.workdir())
        self.assertFalse(self.catalog.path.exists())
        self.catalog.select(self.workdir(), self.workdir())
        self.catalog.reserve(self.workdir(), "4.15.2")
        self.catalog.reserve(self.workdir("other"), "4.16.0")
        self.catalog.forget(self.workdir())
        self.catalog.forget(self.workdir())
        self.assertIsNone(self.catalog.get_selected())
        self.assertEqual(len(self.catalog.list()), 1)
        self.assertEqual(self.catalog.reserve(self.workdir("replacement"), "4.15.2")[1], 0)

    def test_cli_output_is_only_identity_and_remove_does_not_create_catalog(self):
        environment = dict(os.environ, HOME=str(self.directory))
        command = ["python3", str(ROOT / "ui/deployments.py")]
        removed = subprocess.run([*command, "remove", str(self.workdir())], env=environment, capture_output=True, text=True)
        self.assertEqual(removed.returncode, 0, removed.stderr)
        database = self.directory / ".config/cribl-deployment-lab/deployments.sqlite3"
        self.assertFalse(database.exists())
        path = self.existing(metadata="COMPOSE_PROJECT_NAME=cribl\nPORT_OFFSET=0\n")
        created = subprocess.run([*command, "create-config", str(path), "4.15.2"], env=environment, capture_output=True, text=True)
        self.assertEqual(created.returncode, 0, created.stderr)
        self.assertEqual(created.stdout, "cribl 0\n")
        self.assertEqual(created.stderr, "")
        self.assertEqual(len(deployments.Catalog(database).list()), 1)
        looked_up = subprocess.run([*command, "lookup", str(path)], env=environment, capture_output=True, text=True)
        self.assertEqual(looked_up.stdout, "cribl 0\n")

    def test_lookup_does_not_create_catalog(self):
        self.assertIsNone(self.catalog.get(self.workdir()))
        self.assertFalse(self.catalog.path.exists())

    def test_remember_select_and_reserve_reject_nested_deployments_in_both_directions(self):
        parent, child = self.workdir("parent"), self.workdir("parent/child")
        for first, second in [(parent, child), (child, parent)]:
            for operation in ["remember", "select", "reserve"]:
                with self.subTest(first=first, operation=operation):
                    catalog = deployments.Catalog(self.directory / f"{first.name}-{operation}.sqlite3")
                    catalog.select(first, first)
                    with self.assertRaisesRegex(ValueError, "must not contain one another"):
                        getattr(catalog, operation)(second, "4.15.2" if operation == "reserve" else second)
                    self.assertEqual(len(catalog.list()), 1)
                    self.assertEqual(catalog.get_selected()["workdir"], str(first))

    def test_cleanup_rejects_legacy_parent_with_registered_child(self):
        parent, child = self.workdir("parent"), self.workdir("parent/child")
        self.catalog.remember(child, child)
        with self.assertRaisesRegex(ValueError, "contains another saved deployment"):
            self.catalog.check_cleanup(parent)
        self.catalog.check_cleanup(child)
        self.catalog.check_cleanup(self.workdir("unregistered"))

    def test_catalog_cannot_be_inside_a_deployment_or_cleanup_target(self):
        for operation in ["remember", "select", "reserve", "check_cleanup"]:
            with self.subTest(operation=operation), self.assertRaisesRegex(ValueError, "must not contain the deployment catalog"):
                args = [self.directory]
                if operation != "check_cleanup":
                    args.append("4.15.2" if operation == "reserve" else self.directory)
                getattr(self.catalog, operation)(*args)
        self.assertEqual(self.catalog.list(), [])

    def test_cli_rejects_creation_and_cleanup_enclosing_registered_child(self):
        environment = dict(os.environ, HOME=str(self.directory))
        catalog = self.default_catalog()
        parent, child = self.workdir("parent"), self.workdir("parent/child")
        catalog.remember(child, child)
        command = ["python3", str(ROOT / "ui/deployments.py")]
        for arguments in [["create-config", str(parent), "4.15.2"], ["check-cleanup", str(parent)]]:
            with self.subTest(arguments=arguments):
                result = subprocess.run([*command, *arguments], env=environment, capture_output=True, text=True)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn("contain", result.stderr)
        self.assertEqual(len(catalog.list()), 1)

    def test_foreign_product_directories_are_never_adopted(self):
        legacy = self.directory / "legacy-product"
        legacy.mkdir()
        (legacy / "VERSION").write_text("9.1.2")
        (legacy / "stack-compose.yml").touch()
        (legacy / ".env").write_text("COMPOSE_PROJECT_NAME=legacy_app\nPORT_OFFSET=0\n")
        with self.assertRaisesRegex(ValueError, "not a Cribl lab"):
            self.catalog.remember(legacy, legacy)
        self.assertEqual(self.catalog.list(), [])
        self.assertEqual((legacy / "VERSION").read_text(), "9.1.2")

    def test_marker_and_credentials_symlinks_are_rejected(self):
        path = self.existing()
        for name in ("PRODUCT", ".env"):
            original = (path / name).read_text()
            target = self.directory / (name + "-outside")
            target.write_text(original)
            (path / name).unlink()
            (path / name).symlink_to(target)
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                deployments.read_identity(path)
            (path / name).unlink()
            (path / name).write_text(original)

    def test_default_allocator_discovers_stopped_legacy_cli_deployment_from_docker(self):
        legacy, catalog = self.existing("custom_4152"), self.default_catalog()
        labels = {"com.docker.compose.project": "cribl_existing", "com.docker.compose.project.working_dir": str(legacy)}
        listed = subprocess.CompletedProcess([], 0, "abc123\n", "")
        inspected = subprocess.CompletedProcess([], 0, "{}\t{}\t" + json.dumps(labels) + "\n", "")
        with patch.object(deployments.subprocess, "run", side_effect=[listed, inspected]) as docker:
            _, offset = catalog.reserve(self.workdir("other_4160"), "4.16.0")
        self.assertEqual(offset, 100)
        self.assertEqual(catalog.get(legacy)["project"], "cribl")
        self.assertEqual(catalog.get(legacy)["workdirBase"], str(self.workdir("custom")))
        self.assertEqual(docker.call_args_list[0].args[0], ["docker", "ps", "-a", "--format", "{{.ID}}"])
        self.assertIn("abc123", docker.call_args.args[0])

    def test_default_allocator_skips_stopped_unrelated_and_dynamic_docker_forwarding(self):
        catalog = self.default_catalog()
        configured = {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "9000"}], "81/tcp": [{"HostPort": "0"}]}
        active = {"80/tcp": [{"HostIp": "::", "HostPort": "9100"}]}
        listed = subprocess.CompletedProcess([], 0, "stopped\nrunning\n", "")
        inspected = subprocess.CompletedProcess([], 0, json.dumps(configured) + "\t{}\t{}\n{}\t" + json.dumps(active) + "\t{}\n", "")
        with patch.object(deployments.subprocess, "run", side_effect=[listed, inspected]):
            _, offset = catalog.reserve(self.workdir(), "4.15.2")
        self.assertEqual(offset, 200)
        self.assertEqual(self.available.call_count, 1)

    def test_preview_keeps_selection_and_does_not_save_drafts(self):
        catalog = self.default_catalog()
        selected = self.workdir("selected")
        catalog.select(selected, selected)
        before = catalog.list()
        with patch.object(deployments.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            project, offset = catalog.preview(self.workdir(), "4.15.2")
            self.assertEqual(offset, 0)
            self.assertEqual(catalog.list(), before)
            self.assertEqual(catalog.get_selected()["workdir"], str(selected))
            self.assertEqual(catalog.reserve(self.workdir(), "4.15.2", expected_offset=offset), (project, offset))

    def test_preview_uses_host_probe_and_reservation_requires_reviewed_ports(self):
        self.available.side_effect = [False, True]
        project, offset = self.catalog.preview(self.workdir(), "4.15.2")
        self.assertEqual(offset, 100)
        self.assertEqual(self.catalog.list(), [])
        self.available.side_effect = None
        self.available.return_value = True
        self.assertEqual(self.catalog.reserve(self.workdir(), "4.15.2", expected_offset=offset), (project, offset))

    def test_reviewed_ports_cannot_silently_change_when_another_deployment_claims_them(self):
        _, offset = self.catalog.preview(self.workdir(), "4.15.2")
        self.catalog.reserve(self.workdir("other"), "4.16.0")
        with self.assertRaisesRegex(ValueError, "no longer available"):
            self.catalog.reserve(self.workdir(), "4.15.2", expected_offset=offset)
        self.assertIsNone(self.catalog.get(self.workdir()))
        self.assertEqual(len(self.catalog.list()), 1)

    def test_reviewed_ports_are_rechecked_against_new_host_listeners(self):
        _, offset = self.catalog.preview(self.workdir(), "4.15.2")
        self.available.return_value = False
        with self.assertRaisesRegex(ValueError, "no longer available"):
            self.catalog.reserve(self.workdir(), "4.15.2", expected_offset=offset)
        self.assertEqual(self.catalog.list(), [])

    def test_uncreated_reservations_are_rechecked_without_changing_their_ports(self):
        identity = self.catalog.reserve(self.workdir(), "4.15.2")
        self.available.return_value = False
        for operation in (self.catalog.reserve, self.catalog.preview):
            with self.subTest(operation=operation), self.assertRaisesRegex(ValueError, "no longer available"):
                operation(self.workdir(), "4.15.2")
        self.assertEqual(self.catalog.get(self.workdir())["port_offset"], identity[1])
        self.available.return_value = True
        self.assertEqual(self.catalog.reserve(self.workdir(), "4.15.2"), identity)

    def test_uncreated_reservations_are_rechecked_against_docker_forwarding(self):
        catalog = self.default_catalog()
        with patch.object(deployments, "docker_reservations", return_value=(set(), set())):
            catalog.reserve(self.workdir(), "4.15.2")
        with patch.object(deployments, "docker_reservations", return_value=({9000}, set())):
            with self.assertRaisesRegex(ValueError, "no longer available"):
                catalog.reserve(self.workdir(), "4.15.2")

    def test_invalid_or_changed_reviewed_offset_cannot_replace_reservation(self):
        self.catalog.reserve(self.workdir(), "4.15.2")
        for offset in (False, "0", -100, 56100):
            with self.subTest(offset=offset), self.assertRaisesRegex(ValueError, "Check deployment ports again"):
                self.catalog.reserve(self.workdir(), "4.15.2", expected_offset=offset)
        with self.assertRaisesRegex(ValueError, "ports have changed"):
            self.catalog.reserve(self.workdir(), "4.15.2", expected_offset=300)
        self.assertEqual(self.catalog.get(self.workdir())["port_offset"], 0)

    def test_default_allocator_does_not_allocate_when_docker_discovery_fails(self):
        catalog = self.default_catalog()
        for result in [subprocess.CompletedProcess([], 1, "", "unavailable"), FileNotFoundError("docker")]:
            with self.subTest(result=result):
                options = {"side_effect": result} if isinstance(result, Exception) else {"return_value": result}
                with patch.object(deployments.subprocess, "run", **options), self.assertRaisesRegex(ValueError, "Docker could not list"):
                    catalog.reserve(self.workdir("other_4160"), "4.16.0")
                self.assertEqual(catalog.list(), [])

    def test_docker_inspection_failure_or_incomplete_result_prevents_reservation(self):
        catalog = self.default_catalog()
        listed = subprocess.CompletedProcess([], 0, "abc123\n", "")
        for inspected in [subprocess.CompletedProcess([], 1, "", "unavailable"),
                          subprocess.CompletedProcess([], 0, "", ""),
                          subprocess.CompletedProcess([], 0, "{}\t{}\tnot-json\n", "")]:
            with self.subTest(inspected=inspected):
                with patch.object(deployments.subprocess, "run", side_effect=[listed, inspected]):
                    with self.assertRaisesRegex(ValueError, "Docker"):
                        catalog.reserve(self.workdir(), "4.15.2")
                self.assertEqual(catalog.list(), [])


class PortProbeTests(unittest.TestCase):
    def test_bound_host_port_is_unavailable(self):
        try:
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                self.assertFalse(deployments.ports_available({listener.getsockname()[1]}))
        except PermissionError:
            self.skipTest("Local socket binding is unavailable in this sandbox.")


if __name__ == "__main__":
    unittest.main()
