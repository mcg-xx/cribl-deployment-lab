"""Scenario installation checks run against fake Cribl APIs, never real containers."""
import copy
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))
import runtime
from deployments import Catalog
from test_runtime import creation_docker

VERSION = "4.19.2"


class ScenarioRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.catalog = Catalog(self.base / "catalog.sqlite3")
        self.calls = []
        self.commit = 0
        for target, replacement in (
            ("deployments.ports_available", {"return_value": True}),
            ("runtime.run", {"side_effect": creation_docker}),
            ("runtime.compose_command", {"return_value": ["docker", "compose"]}),
            ("runtime.wait_ready", {}),
            ("runtime.wait_enrolled", {}),
            ("runtime.api", {"side_effect": self.api}),
            ("sys.stdout", {"new": io.StringIO()}),
        ):
            patcher = patch(target, **replacement)
            mocked = patcher.start()
            self.addCleanup(patcher.stop)
            if target == "runtime.wait_enrolled":
                self.enrolled = mocked
        self.config = patch.object(runtime, "config_for", side_effect=self.config_for)
        self.configured = self.config.start()
        self.addCleanup(self.config.stop)

    def api(self, port, path, **kwargs):
        self.calls.append((port, path, copy.deepcopy(kwargs)))
        if path == "auth/login":
            return {"token": f"session-{port}"}
        if path == "version/commit":
            self.commit += 1
            return {"items": [{"commit": f"revision-{self.commit}"}]}
        if path == "version/status":
            return {"items": [{"files": []}]}
        if path.endswith("system/samples") and kwargs.get("method", "GET") == "GET":
            return {"items": [{"id": "weblog", "sampleName": "weblog.log", "isTemplate": True}]}
        if path.endswith("routes") and kwargs.get("method", "GET") == "GET":
            return {"items": [{"id": "default", "routes": [{"id": "existing", "filter": "true"}]}]}
        return {"items": []}

    @staticmethod
    def config_for(scenario, *, variant, edge):
        suffix = f"{variant}-{'edge' if edge else 'stream'}"
        return {
            "samples": [{"id": f"sample-{suffix}", "content": "synthetic"}],
            "outputs": [{"id": f"output-{suffix}", "type": "devnull"}],
            "pipelines": [{"id": f"pipeline-{suffix}", "functions": []}],
            "inputs": [{"id": f"input-{suffix}", "type": "datagen", "sendToRoutes": True}],
            "routes": [{"id": f"route-{suffix}", "filter": "true", "output": f"output-{suffix}"}],
        }

    def create(self, scenario):
        deployment = runtime.Deployment(self.base / scenario, self.catalog)
        deployment.create(VERSION, scenario)
        return deployment

    def test_scenario_waits_for_pipeline_handler_after_health_is_green(self):
        attempts = 0
        def warming_api(port, path, **kwargs):
            nonlocal attempts
            if path == "pipelines" and kwargs.get("method", "GET") == "GET":
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("No pipeline handler yet")
            return self.api(port, path, **kwargs)
        with patch.object(runtime, "api", side_effect=warming_api), patch.object(runtime.time, "sleep"):
            deployment = self.create("noise-reduction")
        self.assertEqual(attempts, 2)
        self.assertFalse((deployment.workdir / ".dashboard-incomplete").exists())

    def test_invalid_route_response_keeps_scenario_incomplete(self):
        def broken_api(port, path, **kwargs):
            return {"items": []} if path == "routes" else self.api(port, path, **kwargs)
        with patch.object(runtime, "api", side_effect=broken_api):
            with self.assertRaisesRegex(RuntimeError, "invalid default route table"):
                self.create("noise-reduction")
        self.assertTrue((self.base / "noise-reduction/.dashboard-incomplete").exists())

    def test_missing_commit_revision_does_not_deploy(self):
        def broken_api(port, path, **kwargs):
            if path == "version/commit" and kwargs.get("data", {}).get("message", "").startswith("Prepare "):
                return {"items": [{}]}
            return self.api(port, path, **kwargs)
        with patch.object(runtime, "api", side_effect=broken_api):
            with self.assertRaisesRegex(RuntimeError, "scenario commit revision"):
                self.create("configuration-rollout")
        self.assertFalse(any(path.endswith("/deploy") for _, path, _ in self.calls))
        self.assertTrue((self.base / "configuration-rollout/.dashboard-incomplete").exists())

    def test_each_scenario_persists_its_id_and_loads_its_base_topology(self):
        self.assertEqual(set(runtime.SCENARIOS), {
            "security-onboarding", "sensitive-data", "noise-reduction", "processing-comparison",
            "configuration-rollout", "worker-recovery", "leader-outage", "edge-to-stream",
        })
        for identifier, scenario in runtime.SCENARIOS.items():
            with self.subTest(scenario=identifier):
                deployment = self.create(identifier)
                self.assertEqual((deployment.workdir / "SETUP").read_text().strip(), identifier)
                self.assertEqual(deployment.setup, scenario["preset"])
                self.assertEqual(deployment.scenario, identifier)
                loaded = runtime.Deployment(deployment.workdir, self.catalog)
                loaded.load(VERSION)
                self.assertEqual((loaded.setup, loaded.scenario), (scenario["preset"], identifier))
                self.assertEqual(loaded.ports(), deployment.ports())
                self.assertFalse((deployment.workdir / ".dashboard-incomplete").exists())
                receipt = deployment.workdir / "SCENARIO.json"
                self.assertEqual(json.loads(receipt.read_text()), scenario)
                self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)

    def test_configuration_installs_in_dependency_order_and_preserves_existing_routes(self):
        deployment = self.create("security-onboarding")
        mutations = [(path, kwargs) for _, path, kwargs in self.calls
                     if kwargs.get("method") in {"POST", "PATCH"} and path != "auth/login"]
        self.assertEqual([path for path, _ in mutations], [
            "version/commit", "system/samples", "system/outputs", "pipelines", "system/inputs",
            "routes/default", "version/commit",
        ])
        routes = next(kwargs["data"]["routes"] for path, kwargs in mutations if path == "routes/default")
        self.assertEqual([route["id"] for route in routes], ["route-0-stream", "existing"])
        self.assertTrue(all(kwargs["token"] == f"session-{9000 + deployment.offset}" for _, kwargs in mutations))
        self.assertFalse(any("lab_datagen" == kwargs.get("data", {}).get("id") for _, kwargs in mutations))

    def test_comparison_configures_both_instances_independently(self):
        deployment = self.create("processing-comparison")
        self.assertEqual(self.configured.call_args_list[0].kwargs, {"variant": 0, "edge": False})
        self.assertEqual(self.configured.call_args_list[1].kwargs, {"variant": 1, "edge": False})
        for base_port, suffix in ((9000, "0-stream"), (9001, "1-stream")):
            port = base_port + deployment.offset
            installed = [kwargs["data"]["id"] for actual_port, path, kwargs in self.calls
                         if actual_port == port and path == "pipelines" and kwargs.get("method") == "POST"]
            self.assertEqual(installed, [f"pipeline-{suffix}"])
        self.assertFalse(any("/deploy" in path or path.startswith("m/") for _, path, _ in self.calls))

    def test_scaled_configuration_commits_and_deploys_to_all_four_workers(self):
        deployment = self.create("configuration-rollout")
        deploys = [(path, kwargs) for _, path, kwargs in self.calls if path.endswith("/deploy")]
        self.assertEqual(len(deploys), 1)
        self.assertEqual(deploys[0], ("master/groups/default/deploy", {
            "method": "PATCH", "data": {"version": "revision-2"},
            "token": f"session-{9000 + deployment.offset}",
        }))
        self.assertEqual(self.enrolled.call_args.kwargs, {"revision": "revision-2"})
        self.assertEqual(self.enrolled.call_args.args[2], {"stream": {f"worker{i}" for i in range(1, 5)}})

    def test_hybrid_installs_and_deploys_stream_and_edge_groups(self):
        deployment = self.create("edge-to-stream")
        self.assertEqual([call.kwargs for call in self.configured.call_args_list], [
            {"variant": 0, "edge": False}, {"variant": 0, "edge": True},
        ])
        posts = [path for _, path, kwargs in self.calls if kwargs.get("method") == "POST"]
        self.assertIn("m/default/pipelines", posts)
        self.assertIn("m/default_fleet/pipelines", posts)
        deploys = [(path, kwargs["data"]["version"]) for _, path, kwargs in self.calls if path.endswith("/deploy")]
        self.assertEqual(deploys, [("master/groups/default/deploy", "revision-2"),
                                  ("master/groups/default_fleet/deploy", "revision-4")])
        self.assertEqual(self.enrolled.call_args.kwargs, {"revision": None, "edge_revision": "revision-4"})
        self.assertEqual(set(deployment.ports()), {"leader", "worker1", "worker2", "edge1", "edge2"})

    def test_operational_scenarios_enable_existing_sample_data_without_custom_configuration(self):
        for identifier in ("worker-recovery", "leader-outage"):
            with self.subTest(scenario=identifier):
                self.calls.clear()
                deployment = self.create(identifier)
                self.assertTrue((deployment.workdir / "datagen-compose.yml").is_file())
                inputs = [kwargs["data"] for _, path, kwargs in self.calls
                          if path == "m/default/system/inputs" and kwargs.get("method") == "POST"]
                self.assertEqual([source["id"] for source in inputs], ["lab_datagen"])
                self.assertEqual(inputs[0]["connections"], [{"output": "devnull"}])
        self.configured.assert_not_called()

    def test_failed_installation_keeps_files_and_incomplete_marker(self):
        self.configured.side_effect = RuntimeError("scenario payload failed")
        deployment = runtime.Deployment(self.base / "failed-scenario", self.catalog)
        with self.assertRaisesRegex(RuntimeError, "scenario payload failed"):
            deployment.create(VERSION, "sensitive-data")
        self.assertTrue((deployment.workdir / "stack-compose.yml").is_file())
        self.assertTrue((deployment.workdir / ".env").is_file())
        self.assertIn("scenario", (deployment.workdir / ".dashboard-incomplete").read_text())
        self.assertFalse((deployment.workdir / "SCENARIO.json").exists())

    def test_failed_edge_install_after_successful_stream_deployment_stays_incomplete(self):
        def fail_fleet(scenario, *, variant, edge):
            if edge:
                raise RuntimeError("fleet installation failed")
            return self.config_for(scenario, variant=variant, edge=edge)
        self.configured.side_effect = fail_fleet
        deployment = runtime.Deployment(self.base / "failed-hybrid", self.catalog)
        with self.assertRaisesRegex(RuntimeError, "fleet installation failed"):
            deployment.create(VERSION, "edge-to-stream")
        self.assertTrue(any(path == "master/groups/default/deploy" for _, path, _ in self.calls))
        self.assertTrue((deployment.workdir / ".dashboard-incomplete").is_file())
        self.assertFalse((deployment.workdir / "SCENARIO.json").exists())

    def test_base_presets_do_not_install_scenario_configuration(self):
        for setup in ("minimal", "cluster", "scaled", "edge", "hybrid", "multi-instance"):
            with self.subTest(setup=setup):
                deployment = self.create(setup)
                self.assertEqual(deployment.setup, setup)
                self.assertIsNone(deployment.scenario)
                self.assertFalse((deployment.workdir / "SCENARIO.json").exists())
                self.assertFalse((deployment.workdir / "datagen-compose.yml").exists())
        self.configured.assert_not_called()


if __name__ == "__main__":
    unittest.main()
