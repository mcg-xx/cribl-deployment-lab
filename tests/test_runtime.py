import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))
import runtime
from deployments import Catalog
WAIT_ENROLLED = runtime.wait_enrolled

VERSION = "4.19.2"
CONTAINER = "a" * 12
IMAGE = "sha256:" + "a" * 64


def creation_docker(command, **kwargs):
    if command[:4] == ["docker", "ps", "-aq", "--filter"] and command[-1].startswith("label=com.docker.compose.project.working_dir="):
        return CONTAINER
    if command == ["docker", "inspect", "--format", "{{.Image}}", CONTAINER]:
        return IMAGE
    return ""


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.workdir = self.base / "lab with spaces_4192"
        self.catalog = Catalog(self.base / "catalog.sqlite3")
        self.deployment = runtime.Deployment(self.workdir, self.catalog)
        ports = patch("deployments.ports_available", return_value=True)
        ports.start()
        self.addCleanup(ports.stop)
        enrollment = patch.object(runtime, "wait_enrolled")
        enrollment.start()
        self.addCleanup(enrollment.stop)

    def create(self, setup="minimal"):
        with patch.object(runtime, "run", side_effect=creation_docker), patch.object(runtime, "compose_command", return_value=["docker", "compose"]), patch.object(runtime, "wait_ready"), patch.object(runtime, "api", return_value={"token": "test-token", "items": [{"commit": "abcd1234"}]}):
            self.deployment.create(VERSION, setup)
        return self.deployment

    def test_creation_is_private_and_marks_identity(self):
        self.create()
        self.assertEqual(self.workdir.stat().st_mode & 0o777, 0o700)
        for path in self.workdir.iterdir():
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.workdir / "PRODUCT").read_text(), "cribl\n")
        self.assertEqual((self.workdir / "VERSION").read_text(), VERSION + "\n")
        self.assertEqual((self.workdir / ".deployment-images").read_text().splitlines(), [IMAGE])
        self.assertTrue(self.deployment.project.startswith("cribl_"))
        self.assertFalse((self.workdir / ".dashboard-incomplete").exists())
        self.assertIsNotNone(self.catalog.get(str(self.workdir)))
        self.assertEqual(self.deployment.ports(), {"stream": self.deployment.offset + 9000})

    def test_creation_does_not_overwrite_existing_data(self):
        self.workdir.mkdir()
        keep = self.workdir / "keep.txt"
        keep.write_text("original")
        with patch.object(runtime, "run") as calls:
            with self.assertRaisesRegex(ValueError, "already exists"):
                self.deployment.create(VERSION, "minimal")
        calls.assert_not_called()
        self.assertEqual(keep.read_text(), "original")

    def test_failed_start_preserves_files_and_failure_marker(self):
        with patch.object(runtime, "run", return_value=""), patch.object(runtime, "compose_command", return_value=["docker", "compose"]), patch.object(runtime.Deployment, "compose", side_effect=["", "", RuntimeError("startup failed")]):
            with self.assertRaisesRegex(RuntimeError, "startup failed"):
                self.deployment.create(VERSION, "minimal")
        self.assertTrue((self.workdir / "stack-compose.yml").is_file())
        self.assertTrue((self.workdir / ".dashboard-incomplete").is_file())
        self.assertFalse((self.workdir / ".deployment-images").exists())
        self.assertIsNotNone(self.catalog.get(str(self.workdir)))

    def test_conflicting_project_resources_prevent_creation(self):
        with patch.object(runtime, "run", side_effect=["", CONTAINER]), patch.object(runtime, "compose_command", return_value=["docker", "compose"]):
            with self.assertRaisesRegex(ValueError, "already exist"):
                self.deployment.create(VERSION, "minimal")
        self.assertFalse(self.workdir.exists())

    def test_cleanup_after_conflicting_volume_only_releases_reservation(self):
        self.catalog.select(self.workdir, self.workdir)
        self.catalog.reserve(self.workdir, VERSION)
        with patch.object(runtime, "run", side_effect=["", "", "", "preexisting-volume"]), patch.object(runtime, "compose_command", return_value=["docker", "compose"]):
            with self.assertRaisesRegex(ValueError, "already exist"):
                self.deployment.create(VERSION, "minimal")
        self.assertEqual(self.catalog.get(self.workdir)["initialized"], 0)
        with patch.object(runtime, "run") as docker:
            self.deployment.cleanup(images=True)
        docker.assert_not_called()
        self.assertIsNone(self.catalog.get(self.workdir))

    def test_matching_version_required_for_addons(self):
        self.create()
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.deployment.add_edge("4.18.0")

    def test_loading_env_never_executes_content(self):
        self.create()
        marker = self.base / "executed"
        with (self.workdir / ".env").open("a") as output:
            output.write(f"IGNORED=$(touch {marker})\n")
        self.deployment.load(VERSION)
        self.assertFalse(marker.exists())

    def test_duplicate_and_invalid_credentials_rejected(self):
        self.create()
        with (self.workdir / ".env").open("a") as output:
            output.write("CRIBL_ADMIN_PASSWORD=extra\n")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.deployment.load(VERSION)

    def test_edge_addon_requires_leader_and_creates_two_nodes(self):
        self.create("cluster")
        with patch.object(self.deployment, "compose") as compose, patch.object(runtime, "wait_ready") as ready:
            self.deployment.add_edge(VERSION)
        config = json.loads((self.workdir / "edge-compose.yml").read_text())
        self.assertEqual(set(config["services"]), {"edge1", "edge2"})
        compose.assert_any_call("up", "-d", "edge1", "edge2")
        self.assertEqual(set(ready.call_args.args[0]), {"leader", "worker1", "worker2", "edge1", "edge2"})

    def test_edge_addon_incompatible_setup_leaves_no_marker(self):
        self.create()
        with self.assertRaisesRegex(ValueError, "require"):
            self.deployment.add_edge(VERSION)
        self.assertFalse((self.workdir / "edge-compose.yml").exists())

    def test_edge_retry_starts_missing_nodes_after_failed_up(self):
        self.create("cluster")
        with patch.object(self.deployment, "compose", side_effect=["", RuntimeError("start failed")]):
            with self.assertRaisesRegex(RuntimeError, "start failed"):
                self.deployment.add_edge(VERSION)
        self.assertTrue((self.workdir / "edge-compose.yml").exists())
        with patch.object(self.deployment, "compose") as compose, patch.object(runtime, "wait_ready"):
            self.deployment.add_edge(VERSION)
        compose.assert_any_call("up", "-d", "edge1", "edge2")

    def test_embedded_edge_feature_receipt_and_repeated_action(self):
        self.create("hybrid")
        self.assertTrue((self.workdir / "edge-compose.yml").is_file())
        with patch.object(runtime, "wait_ready"), patch.object(self.deployment, "compose") as compose:
            self.deployment.add_edge(VERSION)
        compose.assert_not_called()

    def fake_api(self, calls, *, fail_commit=False, invalid_token=False, conflicting=False):
        def response(port, path, **kwargs):
            calls.append((port, path, kwargs))
            if path == "auth/login":
                return {"token": None if invalid_token else "test-token"}
            if path.endswith("system/samples"):
                return {"items": [{"id": "weblog", "sampleName": "weblog.log", "isTemplate": True}]}
            if path == "version/status":
                return {"items": [{"files": []}]}
            if path.endswith("system/inputs") and kwargs.get("method", "GET") == "GET":
                return {"items": [{"id": "lab_datagen", "type": "syslog"}] if conflicting else []}
            if path == "version/commit":
                if fail_commit:
                    raise RuntimeError("commit failed")
                return {"items": [{"commit": "abcd1234"}]}
            return {"items": []}
        return response

    def test_datagen_scopes_api_and_deploys_distributed_revision(self):
        self.create("cluster")
        calls = []
        with patch.object(runtime, "api", side_effect=self.fake_api(calls)), patch.object(runtime, "wait_ready"):
            self.deployment.add_datagen(VERSION)
        source = next(kwargs["data"] for _, path, kwargs in calls if path == "m/default/system/inputs" and kwargs.get("method") == "POST")
        self.assertEqual(source["connections"], [{"output": "devnull"}])
        self.assertFalse(source["sendToRoutes"])
        self.assertEqual(source["samples"], [{"sample": "weblog", "eventsPerSec": 10}])
        path, deploy = next((path, kwargs) for _, path, kwargs in calls if path.endswith("/deploy"))
        self.assertEqual(path, "master/groups/default/deploy")
        self.assertEqual(deploy["method"], "PATCH")
        self.assertEqual(deploy["data"], {"version": "abcd1234"})
        self.assertTrue((self.workdir / "datagen-compose.yml").is_file())

    def test_datagen_both_standalone_instances_and_edge(self):
        for setup, expected_ports in (("multi-instance", [9000, 9001]), ("edge", [9420])):
            with self.subTest(setup=setup):
                self.workdir = self.base / setup
                self.deployment = runtime.Deployment(self.workdir, self.catalog)
                self.create(setup)
                calls = []
                with patch.object(runtime, "api", side_effect=self.fake_api(calls)), patch.object(runtime, "wait_ready"):
                    self.deployment.add_datagen(VERSION)
                self.assertEqual([port - self.deployment.offset for port, path, _ in calls if path == "auth/login"], expected_ports)
                self.assertFalse(any("m/default" in path or "/deploy" in path for _, path, _ in calls))
                commit_paths = [kwargs["data"]["files"] for _, path, kwargs in calls if path == "version/commit"]
                self.assertTrue(all(paths == ["local/edge/inputs.yml" if setup == "edge" else "local/cribl/inputs.yml"] for paths in commit_paths))

    def test_datagen_failures_never_mark_success(self):
        self.create()
        for failure in ("fail_commit", "invalid_token", "conflicting"):
            with self.subTest(failure=failure):
                calls = []
                with patch.object(runtime, "api", side_effect=self.fake_api(calls, **{failure: True})), patch.object(runtime, "wait_ready"):
                    with self.assertRaises((ValueError, RuntimeError)):
                        self.deployment.add_datagen(VERSION)
                self.assertFalse((self.workdir / "datagen-compose.yml").exists())
                if failure != "invalid_token":
                    self.assertTrue((self.workdir / ".dashboard-incomplete").exists())
                self.assertFalse(any(path.endswith("/deploy") for _, path, _ in calls))

    def test_datagen_refuses_pending_user_edits_before_any_mutation(self):
        self.create("multi-instance")
        responses = [{"token": "first"}, {"items": [{"files": []}]}, {"token": "second"},
                     {"items": [{"files": [{"path": "local/cribl/inputs.yml", "working_dir": "M"}]}]}]
        with patch.object(runtime, "api", side_effect=responses) as api, patch.object(runtime, "wait_ready"):
            with self.assertRaisesRegex(ValueError, "pending configuration"):
                self.deployment.add_datagen(VERSION)
        self.assertFalse((self.workdir / ".dashboard-incomplete").exists())
        self.assertFalse((self.workdir / "datagen-compose.yml").exists())
        self.assertTrue(all(call.args[1] in {"auth/login", "version/status"} for call in api.call_args_list))

    def test_datagen_retry_accepts_cribl_normalized_extra_fields(self):
        self.create()
        calls = []
        default = self.fake_api(calls)
        def response(port, path, **kwargs):
            if path == "system/inputs" and kwargs.get("method", "GET") == "GET":
                return {"items": [{"id": "lab_datagen", "type": "datagen", "disabled": False, "sendToRoutes": False,
                                   "samples": [{"sample": "weblog", "eventsPerSec": 10, "additionalDefault": True}],
                                   "connections": [{"output": "devnull", "pipeline": "passthru"}]}]}
            return default(port, path, **kwargs)
        with patch.object(runtime, "api", side_effect=response), patch.object(runtime, "wait_ready"):
            self.deployment.add_datagen(VERSION)
        self.assertFalse(any(path == "system/inputs" and kwargs.get("method") == "POST" for _, path, kwargs in calls))
        self.assertTrue((self.workdir / "datagen-compose.yml").exists())

    def test_completed_datagen_repeat_does_not_make_an_empty_commit(self):
        self.create("cluster")
        (self.workdir / "datagen-compose.yml").write_text('{"services":{}}')
        calls = []
        default = self.fake_api(calls, fail_commit=True)
        def response(port, path, **kwargs):
            if path == "m/default/system/inputs" and kwargs.get("method", "GET") == "GET":
                return {"items": [{"id": "lab_datagen", "type": "datagen", "disabled": False, "sendToRoutes": False,
                                   "samples": [{"sample": "weblog", "eventsPerSec": 10}],
                                   "connections": [{"output": "devnull"}]}]}
            return default(port, path, **kwargs)
        with patch.object(runtime, "api", side_effect=response), patch.object(runtime, "wait_ready"):
            self.deployment.add_datagen(VERSION)
        self.assertFalse(any(path == "version/commit" or path.endswith("/deploy") for _, path, _ in calls))
        self.assertFalse((self.workdir / ".dashboard-incomplete").exists())

    def cleanup_commands(self, *, owner=None, shared=True, fail_remove=False, bad_container=False,
                         containers=CONTAINER, local_images=IMAGE):
        calls = []
        def docker(command, **kwargs):
            calls.append(command)
            if command[:3] == ["docker", "ps", "-aq"]:
                return ("other-container" if shared else "") if command[-1].startswith("ancestor=") else ("--all" if bad_container else containers)
            if command[:3] == ["docker", "inspect", "--format"]:
                return IMAGE if command[3] == "{{.Image}}" else str(self.workdir if owner is None else owner)
            if command[:3] == ["docker", "network", "ls"]:
                return "owned-network"
            if command[:3] == ["docker", "volume", "ls"]:
                return "owned-volume"
            if command == ["docker", "image", "ls", "-a", "-q", "--no-trunc"]:
                return local_images
            if command[:3] == ["docker", "image", "ls"]:
                self.fail(f"Unexpected image lookup: {command}")
            if fail_remove and command[:3] == ["docker", "volume", "rm"]:
                raise RuntimeError("volume busy")
            return ""
        return calls, docker

    def test_cleanup_scopes_resources_and_keeps_shared_images(self):
        self.create()
        calls, docker = self.cleanup_commands()
        with patch.object(runtime, "run", side_effect=docker):
            self.deployment.cleanup(VERSION, images=True)
        self.assertIn(["docker", "stop", "--time", "30", CONTAINER], calls)
        self.assertIn(["docker", "rm", CONTAINER], calls)
        self.assertIn(["docker", "network", "rm", "owned-network"], calls)
        self.assertIn(["docker", "volume", "rm", "owned-volume"], calls)
        self.assertFalse(any(command[:3] == ["docker", "image", "rm"] for command in calls))
        self.assertFalse(self.workdir.exists())
        self.assertIsNone(self.catalog.get(str(self.workdir)))

    def test_cleanup_removes_only_recorded_image_after_tag_moves_and_containers_are_gone(self):
        self.create()
        replacement = "sha256:" + "b" * 64
        calls, docker = self.cleanup_commands(shared=False, containers="", local_images=IMAGE + "\n" + replacement)
        with patch.object(runtime, "run", side_effect=docker):
            self.deployment.cleanup(images=True)
        self.assertEqual([command for command in calls if command[:3] == ["docker", "image", "rm"]],
                         [["docker", "image", "rm", IMAGE]])

    def test_tag_only_receipt_without_containers_keeps_replacement_image(self):
        self.create()
        (self.workdir / ".deployment-images").write_text(f"cribl/cribl:{VERSION}\n")
        calls, docker = self.cleanup_commands(shared=False, containers="")
        with patch.object(runtime, "run", side_effect=docker):
            self.deployment.cleanup(images=True)
        self.assertFalse(any(command[:3] == ["docker", "image", "rm"] for command in calls))
        self.assertFalse(self.workdir.exists())

    def test_linked_image_receipt_cannot_authorize_removal(self):
        self.create()
        receipt = self.workdir / ".deployment-images"
        receipt.rename(self.base / "unrelated-receipt")
        receipt.symlink_to(self.base / "unrelated-receipt")
        calls, docker = self.cleanup_commands(shared=False, containers="")
        with patch.object(runtime, "run", side_effect=docker), self.assertRaises((ValueError, OSError)):
            self.deployment.cleanup(images=True)
        self.assertFalse(any("rm" in command or "stop" in command for command in calls))

    def test_cleanup_refuses_foreign_product_or_container_owner(self):
        self.create()
        (self.workdir / "PRODUCT").write_text("other-product\n")
        with patch.object(runtime, "run") as calls:
            with self.assertRaisesRegex(ValueError, "not a Cribl"):
                self.deployment.cleanup()
        calls.assert_not_called()
        (self.workdir / "PRODUCT").write_text("cribl\n")
        calls, docker = self.cleanup_commands(owner=self.base / "other")
        with patch.object(runtime, "run", side_effect=docker):
            with self.assertRaisesRegex(ValueError, "another directory"):
                self.deployment.cleanup()
        self.assertTrue(self.workdir.exists())
        self.assertFalse(any("rm" in command or "stop" in command for command in calls))

    def test_copied_directory_cannot_control_original_project(self):
        self.create("cluster")
        copied = self.base / "copied"
        shutil.copytree(self.workdir, copied)
        clone = runtime.Deployment(copied, self.catalog)
        for action in (clone.cleanup, lambda: clone.add_edge(VERSION)):
            with patch.object(runtime, "run") as calls:
                with self.assertRaisesRegex(ValueError, "conflict"):
                    action()
            calls.assert_not_called()
        self.assertTrue(self.workdir.exists())
        self.assertTrue(copied.exists())

    def test_cleanup_rejects_option_like_ids(self):
        self.create()
        calls, docker = self.cleanup_commands(bad_container=True)
        with patch.object(runtime, "run", side_effect=docker):
            with self.assertRaisesRegex(ValueError, "invalid container"):
                self.deployment.cleanup()
        self.assertFalse(any("rm" in command or "stop" in command for command in calls))

    def test_cleanup_failure_retains_directory_and_catalog(self):
        self.create()
        calls, docker = self.cleanup_commands(fail_remove=True)
        with patch.object(runtime, "run", side_effect=docker):
            with self.assertRaisesRegex(RuntimeError, "volume busy"):
                self.deployment.cleanup()
        self.assertTrue(self.workdir.exists())
        self.assertIsNotNone(self.catalog.get(str(self.workdir)))

    def test_image_removal_failure_retains_receipt_and_catalog_for_retry(self):
        self.create()
        receipt = self.workdir / ".deployment-images"
        receipt.write_text(f"cribl/cribl:{VERSION}\n")
        calls, docker = self.cleanup_commands(shared=False)
        def fail_image(command, **kwargs):
            if command[:3] == ["docker", "image", "rm"]:
                raise RuntimeError("image has another tag")
            return docker(command, **kwargs)
        with patch.object(runtime, "run", side_effect=fail_image):
            with self.assertRaisesRegex(RuntimeError, "another tag"):
                self.deployment.cleanup(images=True)
        self.assertEqual(receipt.read_text().splitlines(), [IMAGE])
        self.assertIsNotNone(self.catalog.get(str(self.workdir)))
        calls, docker = self.cleanup_commands(shared=False, containers="", local_images="")
        with patch.object(runtime, "run", side_effect=docker):
            self.deployment.cleanup(images=True)
        self.assertFalse(any(command[:3] == ["docker", "image", "rm"] for command in calls))
        self.assertIsNone(self.catalog.get(str(self.workdir)))

    def test_cleanup_uses_catalog_when_directory_was_removed(self):
        self.create()
        shutil.rmtree(self.workdir)
        calls, docker = self.cleanup_commands()
        with patch.object(runtime, "run", side_effect=docker):
            self.deployment.cleanup()
        self.assertIn(["docker", "rm", CONTAINER], calls)
        self.assertIsNone(self.catalog.get(str(self.workdir)))

    def test_legacy_missing_directory_requires_container_ownership_and_preserves_it_for_retry(self):
        self.catalog.reserve(self.workdir, VERSION)
        with self.catalog.connection() as database:
            database.execute("UPDATE deployments SET initialized = NULL")
        with patch.object(runtime, "run", side_effect=["", "", "existing-volume"]) as docker:
            with self.assertRaisesRegex(ValueError, "cannot establish ownership"):
                self.deployment.cleanup(images=True)
        self.assertFalse(any("rm" in call.args[0] or "stop" in call.args[0] for call in docker.call_args_list))
        self.assertIsNone(self.catalog.get(self.workdir)["initialized"])
        _, docker = self.cleanup_commands(fail_remove=True)
        with patch.object(runtime, "run", side_effect=docker):
            with self.assertRaisesRegex(RuntimeError, "volume busy"):
                self.deployment.cleanup()
        self.assertEqual(self.catalog.get(self.workdir)["initialized"], 1)
        with patch.object(runtime, "run", side_effect=["", "", "owned-volume", ""]) as docker:
            self.deployment.cleanup()
        docker.assert_called_with(["docker", "volume", "rm", "owned-volume"])
        self.assertIsNone(self.catalog.get(self.workdir))

    def test_cleanup_does_not_cross_nested_catalog_deployments(self):
        self.create()
        with self.catalog.connection() as connection:
            connection.execute("INSERT INTO deployments(workdir, workdirBase) VALUES (?, ?)", (str(self.workdir / "nested"), str(self.workdir / "nested")))
        with patch.object(runtime, "run") as calls:
            with self.assertRaisesRegex(ValueError, "contains another"):
                self.deployment.cleanup()
        calls.assert_not_called()

    def test_paths_reject_home_parent_and_symlink(self):
        for path in ("/", str(Path.home()), str(Path.home().parent), "relative", str(self.base / "../bad")):
            with self.subTest(path=path), patch.dict(os.environ, {"WORKDIR": path}):
                with self.assertRaises(ValueError):
                    runtime.deployment_path(VERSION)
        target = self.base / "target"
        target.mkdir()
        link = self.base / "link"
        link.symlink_to(target)
        with patch.dict(os.environ, {"WORKDIR": str(link)}):
            with self.assertRaises(ValueError):
                runtime.deployment_path(VERSION)

    def test_exact_workdir_and_default_version_path(self):
        with patch.dict(os.environ, {"WORKDIR": str(self.workdir)}):
            self.assertEqual(runtime.deployment_path(VERSION), self.workdir)
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, "home", return_value=self.base):
            self.assertEqual(runtime.deployment_path(VERSION), self.base / "cribl-lab_4192")
            with self.assertRaisesRegex(ValueError, "Provide a version"):
                runtime.deployment_path()

    def test_readiness_retries_unhealthy_and_network_errors(self):
        with patch.object(runtime, "api", side_effect=[RuntimeError("not listening"), {"status": "unhealthy"}, {"status": "healthy"}]) as api, patch.object(runtime.time, "sleep"):
            runtime.wait_ready({"stream": 9000}, timeout=1)
        self.assertEqual(api.call_count, 3)
        self.assertLessEqual(api.call_args.kwargs["timeout"], 1)

    def test_readiness_has_global_deadline_and_does_not_accept_wrong_json(self):
        with patch.object(runtime, "api", return_value={}), patch.object(runtime.time, "monotonic", side_effect=[0, 0, 1, 2]), patch.object(runtime.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "Timed out.*stream"):
                runtime.wait_ready({"stream": 9000}, timeout=1)

    def test_enrollment_requires_expected_healthy_group_members(self):
        def member(hostname, group="default", disconnected=False):
            return {"status": "healthy", "disconnected": disconnected, "group": group, "info": {"hostname": hostname}}
        responses = [{"token": "token"}, {"items": [member("worker1", disconnected=True)]},
                     {"items": [member("worker1")]}, {"items": [member("worker1"), member("worker2")]}]
        with patch.object(runtime, "api", side_effect=responses) as api, patch.object(runtime.time, "sleep"):
            WAIT_ENROLLED(9000, "secret", {"stream": {"worker1", "worker2"}}, timeout=2)
        self.assertEqual(api.call_count, 4)

    def test_enrollment_accepts_legacy_combined_node_list_without_disconnected(self):
        members = [{"status": "healthy", "group": group, "info": {"hostname": name}}
                   for group, names in (("default", ("worker1", "worker2")),
                                        ("default_fleet", ("edge1", "edge2"))) for name in names]
        def response(port, path, **kwargs):
            if path == "auth/login":
                return {"token": "token"}
            self.assertEqual(path, "master/workers")
            self.assertEqual(kwargs["token"], "token")
            return {"items": members, "count": 4}
        with patch.object(runtime, "api", side_effect=response), patch.object(runtime.time, "monotonic", side_effect=[0, 0, 0, 1, 2]), patch.object(runtime.time, "sleep") as sleep:
            WAIT_ENROLLED(9000, "secret", {"stream": {"worker1", "worker2"}, "edge": {"edge1", "edge2"}}, timeout=1)
        sleep.assert_not_called()

    def test_enrollment_timeout_includes_last_api_or_authentication_error(self):
        for path, method, code in (("auth/login", "POST", 401), ("master/workers", "GET", 404)):
            with self.subTest(path=path):
                message = f"Cribl {method} {path} returned HTTP {code}."
                responses = [RuntimeError(message)] if path == "auth/login" else [{"token": "token"}, RuntimeError(message)]
                with patch.object(runtime, "api", side_effect=responses), patch.object(runtime.time, "monotonic", side_effect=[0, 0, 1, 2]), patch.object(runtime.time, "sleep"):
                    with self.assertRaisesRegex(RuntimeError, "Timed out.*worker1.*" + message):
                        WAIT_ENROLLED(9000, "secret", {"stream": {"worker1"}}, timeout=1)

    def test_enrollment_deadline_rejects_wrong_group(self):
        response = {"items": [{"status": "healthy", "disconnected": False, "group": "other", "info": {"hostname": "edge1"}}]}
        with patch.object(runtime, "api", side_effect=[{"token": "token"}, response]), patch.object(runtime.time, "monotonic", side_effect=[0, 0, 1, 2]), patch.object(runtime.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "Timed out.*edge1"):
                WAIT_ENROLLED(9000, "secret", {"edge": {"edge1"}}, timeout=1)

    def test_enrollment_waits_for_workers_to_apply_datagen_revision(self):
        def member(revision):
            return {"status": "healthy", "disconnected": False, "group": "default", "info": {
                "hostname": "worker1", "cribl": {"config": {"version": revision}}}}
        with patch.object(runtime, "api", side_effect=[{"token": "token"}, {"items": [member("old")]},
                                                       {"items": [member("new")]}]) as api, patch.object(runtime.time, "sleep"):
            WAIT_ENROLLED(9000, "secret", {"stream": {"worker1"}}, revision="new")
        self.assertEqual(api.call_count, 3)

    def test_read_api_retries_safe_get_during_configuration_restart(self):
        with patch.object(runtime, "api", side_effect=[RuntimeError("HTTP 500"), {"items": []}]) as api, patch.object(runtime.time, "sleep"):
            self.assertEqual(runtime.read_api(9000, "system/inputs", "secret"), {"items": []})
        self.assertEqual(api.call_count, 2)
        self.assertTrue(all(call.kwargs.get("method", "GET") == "GET" for call in api.call_args_list))

    def test_enrollment_waits_for_both_edge_nodes_to_apply_fleet_revision(self):
        def member(name, revision):
            return {"status": "healthy", "group": "default_fleet", "info": {
                "hostname": name, "cribl": {"config": {"version": revision}}}}
        responses = [{"token": "token"}, {"items": [member("edge1", "new"), member("edge2", "old")]},
                     {"items": [member("edge1", "new"), member("edge2", "new")]}]
        with patch.object(runtime, "api", side_effect=responses) as api, patch.object(runtime.time, "sleep"):
            WAIT_ENROLLED(9000, "secret", {"edge": {"edge1", "edge2"}}, edge_revision="new")
        self.assertEqual(api.call_count, 3)

    def test_read_api_retry_is_bounded(self):
        with patch.object(runtime, "api", side_effect=RuntimeError("HTTP 500")), patch.object(runtime.time, "monotonic", side_effect=[0, 0, 1, 2]), patch.object(runtime.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "Timed out"):
                runtime.read_api(9000, "system/inputs", "secret", timeout=1)

    def test_compose_plugin_fallback_and_missing_error(self):
        failed = subprocess.CompletedProcess([], 1)
        success = subprocess.CompletedProcess([], 0)
        with patch.object(runtime.subprocess, "run", side_effect=[failed, success]):
            self.assertEqual(runtime.compose_command(), ["docker-compose"])
        with patch.object(runtime.subprocess, "run", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(RuntimeError, "Compose is unavailable"):
                runtime.compose_command()

    def test_cli_rejects_unsupported_commands_and_invalid_versions_before_docker(self):
        for args in (["unknown-action", "4.19.2"], ["stack", "3.9.0"], ["stack", "4.19.2", "dedicated"]):
            result = subprocess.run(["bash", str(ROOT / "script.sh"), *args], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("Docker", result.stderr)


if __name__ == "__main__":
    unittest.main()
