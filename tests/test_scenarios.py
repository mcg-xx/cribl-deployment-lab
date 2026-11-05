import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ui"))
from scenarios import SCENARIOS, SAMPLE_EVENTS, config_for, preset_for


class ScenarioTests(unittest.TestCase):
    def test_all_eight_scenarios_have_instructions_and_existing_architectures(self):
        expected = {"security-onboarding": "minimal", "sensitive-data": "minimal", "noise-reduction": "minimal",
                    "processing-comparison": "multi-instance", "configuration-rollout": "scaled",
                    "worker-recovery": "cluster", "leader-outage": "cluster", "edge-to-stream": "hybrid"}
        self.assertEqual({key: preset_for(key) for key in SCENARIOS}, expected)
        self.assertEqual(preset_for("minimal"), "minimal")
        for scenario in SCENARIOS.values():
            self.assertTrue(scenario["title"] and scenario["description"] and scenario["success"])
            self.assertGreaterEqual(len(scenario["steps"]), 3)
        for key in ("worker-recovery", "leader-outage"):
            self.assertIn("datagen", SCENARIOS[key]["features"])
            self.assertFalse(any(config_for(key).values()))

    def test_custom_sources_route_through_their_pipelines_and_do_not_change_managed_datagen(self):
        for scenario in SAMPLE_EVENTS:
            variants = (0, 1) if scenario == "processing-comparison" else (0,)
            for variant in variants:
                for edge in (False, True) if scenario == "edge-to-stream" else (False,):
                    with self.subTest(scenario=scenario, variant=variant, edge=edge):
                        config = config_for(scenario, variant, edge=edge)
                        json.dumps(config)
                        pipelines = {item["id"] for item in config["pipelines"]}
                        outputs = {item["id"] for item in config["outputs"]} | {"devnull"}
                        for route in config["routes"]:
                            self.assertIn(route["pipeline"], pipelines)
                            self.assertIn(route["output"], outputs)
                            self.assertTrue(route["final"])
                        samples = {item["id"] for item in config["samples"]}
                        for source in config["inputs"]:
                            self.assertNotEqual(source["id"], "lab_datagen")
                            self.assertTrue(source["sendToRoutes"])
                            self.assertFalse(source["disabled"])
                            for sample in source.get("samples", []):
                                self.assertIn(sample["sample"], samples)
                        for sample in config["samples"]:
                            self.assertTrue(sample["isTemplate"])
                            self.assertEqual(sample["context"]["events"], SAMPLE_EVENTS[scenario])

    def test_configs_and_comparison_inputs_are_independent(self):
        first = config_for("processing-comparison", 0)
        second = config_for("processing-comparison", 1)
        self.assertEqual(first["samples"], second["samples"])
        first["samples"][0]["context"]["events"][0]["_raw"] = "changed"
        self.assertNotEqual(first["samples"], second["samples"])
        self.assertNotEqual(first["pipelines"], second["pipelines"])
        self.assertEqual(second["samples"], config_for("processing-comparison", 1)["samples"])

    def test_listener_and_edge_destination_match_without_host_paths_or_public_hosts(self):
        security = config_for("security-onboarding")
        self.assertEqual(next(item for item in security["inputs"] if item["type"] == "syslog")["tcpPort"], 9514)
        stream = config_for("edge-to-stream")
        edge = config_for("edge-to-stream", edge=True)
        self.assertEqual(stream["inputs"][0]["port"], edge["outputs"][0]["port"])
        self.assertEqual(edge["outputs"][0]["host"], "worker1")
        self.assertEqual(stream["routes"][0]["output"], "devnull")
        self.assertFalse(stream["outputs"])

    def test_unknown_scenario_and_untrusted_revision_or_variant_are_rejected(self):
        for args, kwargs in [(("unknown",), {}), (("minimal",), {}),
                             (("configuration-rollout",), {"revision": "v1;bad()"}),
                             (("noise-reduction",), {"edge": True}),
                             (("processing-comparison",), {"variant": True}),
                             (("processing-comparison",), {"variant": 2})]:
            with self.subTest(args=args, kwargs=kwargs), self.assertRaises(ValueError):
                config_for(*args, **kwargs)


if __name__ == "__main__":
    unittest.main()
