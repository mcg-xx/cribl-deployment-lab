import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("topologies", ROOT / "ui/topologies.py")
topologies = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(topologies)
PASSWORD = "LabA1_012345678901234567890123"
TOKEN = "abcdef0123456789abcdef0123456789"


class TopologyTests(unittest.TestCase):
    def build(self, setup="cluster", offset=10000, **kwargs):
        return topologies.build_compose("4.19.2", setup, offset, PASSWORD, TOKEN, **kwargs)

    def test_presets_have_correct_modes_independent_storage_and_references(self):
        for setup, modes in topologies.PRESETS.items():
            with self.subTest(setup=setup):
                config = self.build(setup)
                self.assertEqual(set(config["services"]), set(modes))
                self.assertEqual(set(config["volumes"]), {name + "-data" for name in modes})
                for name, node in config["services"].items():
                    self.assertEqual(node["environment"]["CRIBL_DIST_MODE"], modes[name])
                    self.assertEqual(node["image"], "cribl/cribl:4.19.2")
                    self.assertNotIn("container_name", node)
                    self.assertEqual(node["volumes"][0]["source"], name + "-data")
                    self.assertEqual(node["volumes"][0]["target"], node["environment"]["CRIBL_VOLUME_DIR"])
                    self.assertTrue(set(node.get("depends_on", {})).issubset(config["services"]))
                    self.assertEqual(node["healthcheck"]["test"][:4], ["CMD", "/opt/cribl/bin/cribl", "node", "-e"])

    def test_ui_and_data_ports_are_loopback_and_offset(self):
        for setup in topologies.PRESETS:
            config = self.build(setup)
            published = []
            for name, node in config["services"].items():
                for port in node["ports"]:
                    self.assertEqual(port["host_ip"], "127.0.0.1")
                    self.assertEqual(port["protocol"], "tcp")
                    published.append(port["published"])
                self.assertEqual(int(node["ports"][0]["published"]), topologies.UI_PORTS[name] + 10000)
            self.assertEqual(len(published), len(set(published)))
            self.assertIn("19514", published)
            self.assertIn("18088", published)

    def test_management_token_stays_inside_network(self):
        config = self.build("hybrid")
        for name, node in config["services"].items():
            url = node["environment"]["CRIBL_DIST_LEADER_URL"]
            self.assertIn(TOKEN, url)
            self.assertIn("@0.0.0.0:4200" if name == "leader" else "@leader:4200", url)
            self.assertNotIn(4200, [port["target"] for port in node["ports"]])
            self.assertNotIn("privileged", node)
            self.assertTrue(all(mount["type"] == "volume" for mount in node["volumes"]))
        self.assertIn("?group=default_fleet", config["services"]["edge1"]["environment"]["CRIBL_DIST_LEADER_URL"])

    def test_edge_addon_only_has_two_managed_nodes(self):
        for setup in topologies.DISTRIBUTED:
            config = self.build(setup, edge_only=True)
            self.assertEqual(set(config["services"]), {"edge1", "edge2"})
            self.assertEqual(sum(len(node["ports"]) for node in config["services"].values()), 2)
        for setup in ("minimal", "edge", "multi-instance"):
            with self.assertRaises(ValueError):
                self.build(setup, edge_only=True)

    def test_bootstrap_sets_private_password_once_and_preserves_later_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            command = topologies.bootstrap_command("leader", PASSWORD).replace("$$", "$")
            environment = {"CRIBL_VOLUME_DIR": temporary}
            subprocess.run(["sh", "-c", command], env=environment, check=True)
            base = Path(temporary)
            for directory in ("local/cribl", "groups/default/local/cribl", "groups/default_fleet/local/cribl"):
                user_file = base / directory / "auth/users.json"
                self.assertEqual(json.loads(user_file.read_text())["password"], PASSWORD)
                self.assertEqual(user_file.stat().st_mode & 0o777, 0o600)
            config_file = base / "local/cribl/cribl.yml"
            self.assertEqual(json.loads(config_file.read_text())["workers"]["count"], 1)
            self.assertEqual(json.loads((base / "groups/default_fleet/local/cribl/cribl.yml").read_text())["api"]["port"], 9420)
            config_file.write_text("user configuration")
            subprocess.run(["sh", "-c", command], env=environment, check=True)
            self.assertEqual(config_file.read_text(), "user configuration")

    def test_invalid_inputs_rejected_before_interpolation(self):
        for version in ("latest", "3.9.0", "4.20.0;bad", "4.1", "10.0.0"):
            with self.assertRaises(ValueError):
                topologies.build_compose(version, "minimal", 0, PASSWORD, TOKEN)
        for setup, offset, password, token in (("unknown", 0, PASSWORD, TOKEN), ("minimal", True, PASSWORD, TOKEN),
                                               ("minimal", 56100, PASSWORD, TOKEN), ("minimal", 1, PASSWORD, TOKEN),
                                               ("minimal", 0, "unsafe$secret'", TOKEN), ("minimal", 0, PASSWORD, "bad@token")):
            with self.assertRaises(ValueError):
                topologies.build_compose("4.19.2", setup, offset, password, token)


@unittest.skipUnless(shutil.which("docker"), "Docker Compose is unavailable")
class ComposeTests(unittest.TestCase):
    def test_real_compose_normalizes_all_presets_and_addons(self):
        if subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
            self.skipTest("Docker Compose is unavailable")
        with tempfile.TemporaryDirectory() as temporary:
            for setup in topologies.PRESETS:
                with self.subTest(setup=setup):
                    path = Path(temporary) / "stack-compose.yml"
                    path.write_text(json.dumps(topologies.build_compose("4.19.2", setup, 10000, PASSWORD, TOKEN)))
                    command = ["docker", "compose", "-p", "cribl_unit_test", "-f", str(path)]
                    if setup in topologies.DISTRIBUTED:
                        addon = Path(temporary) / "edge-compose.yml"
                        addon.write_text(json.dumps(topologies.build_compose("4.19.2", setup, 10000, PASSWORD, TOKEN, edge_only=True)))
                        command += ["-f", str(addon)]
                    result = subprocess.run([*command, "config", "--format", "json"], capture_output=True, text=True, check=True)
                    normalized = json.loads(result.stdout)
                    for node in normalized["services"].values():
                        self.assertIn('$CRIBL_VOLUME_DIR', node["environment"]["CRIBL_BEFORE_START_CMD_1"])


if __name__ == "__main__":
    unittest.main()
