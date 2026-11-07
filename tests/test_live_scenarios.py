"""The opt-in runner must preserve cleanup receipts when Docker removal fails."""
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

SPEC = importlib.util.spec_from_file_location('live_scenarios', Path(__file__).with_name('live_scenarios.py'))
live = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(live)


class LiveRunnerTests(unittest.TestCase):
    def test_capture_retries_while_worker_reloads_configuration(self):
        deployment = MagicMock(password='test-password')
        deployment.ports.return_value = {'worker1': 9010}
        response = MagicMock()
        response.__enter__.return_value = [b'{"_raw":"synthetic"}\n']
        unavailable = live.urllib.error.HTTPError('http://local', 503, 'Reloading', {}, io.BytesIO(b'Reloading'))
        with patch.object(live, 'authenticate', return_value='test-token'), \
             patch.object(live.HTTP, 'open', side_effect=[unavailable, response]), patch.object(live.time, 'sleep'):
            self.assertEqual(live.capture(deployment, 'worker1'), [{'_raw': 'synthetic'}])

    def test_cleanup_failure_keeps_files_and_reports_recovery_directory(self):
        self.check_cleanup(RuntimeError('Docker unavailable'))

    def test_successful_cleanup_removes_temporary_directory(self):
        self.check_cleanup(None)

    def check_cleanup(self, error):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = root / 'labs'
            base.mkdir()
            (base / 'catalog.sqlite3').write_text('receipt')
            deployment = MagicMock()
            deployment.cleanup.side_effect = error
            with patch.object(live, 'ROOT', root), patch.object(live.tempfile, 'mkdtemp', return_value=str(base)), \
                 patch.object(live, 'Catalog'), patch.object(live, 'Deployment', return_value=deployment), \
                 patch.object(live, 'verify', return_value={'checked': True}), \
                 patch.object(live.sys, 'argv', ['live_scenarios.py', 'noise-reduction']), patch('builtins.print'):
                result = live.main()
            self.assertEqual(result, int(error is not None))
            self.assertEqual(base.exists(), error is not None)
            report = json.loads((root / 'docs/assets/scenario-validation.json').read_text())[0]
            if error:
                self.assertEqual(report['retainedDirectory'], str(base))
                self.assertEqual((base / 'catalog.sqlite3').read_text(), 'receipt')
            else:
                self.assertEqual(report['status'], 'passed')
