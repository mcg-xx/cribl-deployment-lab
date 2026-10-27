#!/usr/bin/env python3
"""Local image inventory checks use fake Docker output; no images are changed."""
import http.client
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("images_dashboard", Path(__file__).resolve().parents[1] / "ui/server.py")
ui = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ui)


class ImageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dashboard = ui.Dashboard(Path(self.temp.name) / "cribl-lab")

    def result(self, stdout="", stderr="", returncode=0):
        return subprocess.CompletedProcess([], returncode, stdout, stderr)

    def test_inventory_keeps_all_lab_versions_and_deduplicates_tags(self):
        rows = [
            {"Repository": "cribl/cribl", "Tag": "4.15.0", "ID": "b" * 12, "Size": "32.1MB"},
            {"Repository": "cribl/cribl", "Tag": "4.13.0", "ID": "a" * 12, "Size": "30MB"},
            {"Repository": "docker.io/cribl/cribl", "Tag": "<none>", "ID": "c" * 12, "Size": "12kB"},
            {"Repository": "cribl/cribl", "Tag": "latest", "ID": "b" * 12, "Size": "32.1MB"},
        ]
        output = "\n".join(json.dumps(row) for row in [*rows, rows[0]]) + "\n\n"
        with patch.object(ui.subprocess, "run", return_value=self.result(output)) as run:
            inventory = self.dashboard.images()
        self.assertEqual(inventory, {
            "docker": {"available": True, "error": None},
            "images": [{"repository": row["Repository"], "tag": row["Tag"], "id": row["ID"], "size": row["Size"]}
                       for row in [rows[1], rows[0], rows[3], rows[2]]],
        })
        run.assert_called_once_with(["docker", "image", "ls", "--format", "{{json .}}"],
                                    capture_output=True, text=True, timeout=10, check=False)

    def test_inventory_includes_lab_dependencies_and_excludes_unrelated_images(self):
        included = ["cribl/cribl", "docker.io/cribl/cribl"]
        excluded = ["portainer/portainer-docker-extension", "cyber-range-lab", "cgr.dev/chainguard/nginx",
                    "registry.local:5000/cribl/cribl", "unrelated/cribl", "<none>"]
        rows = [{"Repository": repository, "Tag": "latest", "ID": "a" * 12, "Size": "10MB"}
                for repository in [*excluded, *included]]
        with patch.object(ui.subprocess, "run", return_value=self.result("\n".join(map(json.dumps, rows)))):
            inventory = self.dashboard.images()
        self.assertEqual(inventory["docker"], {"available": True, "error": None})
        self.assertEqual([image["repository"] for image in inventory["images"]], sorted(included))
        with patch.object(ui.subprocess, "run", return_value=self.result(json.dumps(rows[0]))):
            self.assertEqual(self.dashboard.images()["images"], [])

    def test_empty_inventory_is_available(self):
        with patch.object(ui.subprocess, "run", return_value=self.result("\n  \n")):
            self.assertEqual(self.dashboard.images(), {"docker": {"available": True, "error": None}, "images": []})

    def test_docker_failure_missing_command_and_timeout_are_reported(self):
        for result, message in [(self.result(stderr="Cannot connect to Docker", returncode=1), "Cannot connect"),
                                (self.result(returncode=1), "Docker is unavailable")]:
            with self.subTest(message=message), patch.object(ui.subprocess, "run", return_value=result):
                inventory = self.dashboard.images()
                self.assertFalse(inventory["docker"]["available"])
                self.assertIn(message, inventory["docker"]["error"])
                self.assertEqual(inventory["images"], [])
        for error in [FileNotFoundError("docker not found"), subprocess.TimeoutExpired("docker", 10)]:
            with self.subTest(error=error), patch.object(ui.subprocess, "run", side_effect=error):
                inventory = self.dashboard.images()
                self.assertFalse(inventory["docker"]["available"])
                self.assertTrue(inventory["docker"]["error"])
                self.assertEqual(inventory["images"], [])
        with patch.object(ui.subprocess, "run", return_value=self.result(stderr="token=private-value", returncode=1)):
            self.assertNotIn("private-value", self.dashboard.images()["docker"]["error"])

    def test_malformed_output_rejects_partial_inventory_and_non_string_fields(self):
        row = {"Repository": "cribl/cribl", "Tag": "4.15.0", "ID": "a" * 12, "Size": "10MB"}
        malformed = ["not json", "null", "[]", json.dumps({key: value for key, value in row.items() if key != "Tag"})]
        malformed.extend(json.dumps({**row, key: value}) for key in row for value in [None, 1, [], {}])
        for output in malformed:
            with self.subTest(output=output), patch.object(ui.subprocess, "run", return_value=self.result(json.dumps(row) + "\n" + output)):
                inventory = self.dashboard.images()
                self.assertFalse(inventory["docker"]["available"])
                self.assertTrue(inventory["docker"]["error"])
                self.assertEqual(inventory["images"], [])


class ImageHttpTests(unittest.TestCase):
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

    def request(self, path, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        connection.request("GET", path, headers=headers or {})
        response = connection.getresponse()
        result = response.status, response.read(), dict(response.getheaders())
        connection.close()
        return result

    def test_api_returns_inventory_and_protects_local_access(self):
        inventory = {"docker": {"available": True, "error": None},
                     "images": [{"repository": "app", "tag": "1.0", "id": "a" * 12, "size": "10MB"}]}
        with patch.object(self.server.dashboard, "images", return_value=inventory) as images:
            for headers in [{"Host": "attacker.example"}, {"Origin": "https://attacker.example"}, {"Sec-Fetch-Site": "cross-site"}]:
                self.assertEqual(self.request("/api/images", headers)[0], 403)
            images.assert_not_called()
            status, body, headers = self.request("/api/images")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), inventory)
            self.assertEqual(headers["Cache-Control"], "no-store")
            images.assert_called_once_with()

    def test_images_page_supports_direct_navigation_and_reload(self):
        status, body, headers = self.request("/images")
        self.assertEqual(status, 200)
        self.assertEqual(body, (ui.UI / "index.html").read_bytes())
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")


if __name__ == "__main__":
    unittest.main()
