from datetime import datetime, timedelta, timezone
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from hiwd_company.maintenance import REQUESTS_PER_DAY, TASKS_PER_DAY, BudgetedSEC, Ledger, Paused, connect_public, exclusive
from hiwd_company.sec import DIRECTORY_URL


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = datetime(2026, 11, 30, tzinfo=timezone.utc)
        self.ledger = Ledger(self.root / 'budget.sqlite', lambda: self.now)

    def test_daily_caps_cooldowns_and_persistence(self):
        self.ledger.reserve(cik='0000320193')
        self.ledger.succeeded('0000320193')
        with self.assertRaisesRegex(Paused, 'same_issuer'):
            self.ledger.reserve(cik='0000320193')
        self.now += timedelta(hours=3)
        with self.assertRaisesRegex(Paused, 'same_issuer'):
            self.ledger.reserve(cik='0000320193')
        for i in range(1, TASKS_PER_DAY):
            self.ledger.reserve(cik=str(i).zfill(10))
        with self.assertRaisesRegex(Paused, 'daily_task_budget'):
            self.ledger.reserve(cik='0000000099')
        for _ in range(REQUESTS_PER_DAY):
            self.ledger.reserve()
        reopened = Ledger(self.ledger.path, lambda: self.now)
        with self.assertRaisesRegex(Paused, 'daily_request_budget'):
            reopened.reserve()
        self.now += timedelta(days=1)
        reopened.reserve(cik='0000320193')
        reopened.reserve()

    def test_concurrent_maintenance_has_no_queue(self):
        with exclusive(self.root / 'active'):
            with self.assertRaisesRegex(Paused, 'maintenance_worker_busy'):
                with exclusive(self.root / 'active'):
                    self.fail('second worker entered')

    def test_http_denial_stops_the_transport_and_survives_restart(self):
        upstream = Mock()
        upstream.open.side_effect = HTTPError(DIRECTORY_URL, 429, 'test', {}, None)
        project = 'hiwd company test ops@example.invalid'
        client = BudgetedSEC(project, self.ledger, transport=upstream)
        self.assertEqual(client.get(DIRECTORY_URL).status, 'rate_limited')
        again = BudgetedSEC(project, Ledger(self.ledger.path), transport=upstream)
        with self.assertRaisesRegex(Paused, 'upstream_stopped'):
            again.get(DIRECTORY_URL)
        upstream.open.assert_called_once()

    def test_connection_uses_the_checked_numeric_destination(self):
        def entry(addr):
            return (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (addr, 443))

        with patch('socket.getaddrinfo', return_value=[entry('8.8.8.8'), entry('127.0.0.1')]), patch('socket.create_connection') as connect:
            with self.assertRaises(OSError):
                connect_public(('data.sec.gov', 443), 2, None)
            connect.assert_not_called()
        with patch('socket.getaddrinfo', return_value=[entry('8.8.8.8')]), patch('socket.create_connection') as connect:
            connect_public(('data.sec.gov', 443), 2, None)
            connect.assert_called_once_with(('8.8.8.8', 443), 2, None)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux isolation required')
    def test_parser_has_working_kernel_file_and_network_isolation(self):
        program = '''import socket
from hiwd_company.parser_confinement import isolate
isolate()
for operation in [lambda: open('/etc/hosts'), socket.socket]:
    try:
        operation()
    except PermissionError:
        continue
    raise AssertionError('policy did not reject')
print('isolated')
'''
        result = subprocess.run([sys.executable, '-c', program], capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'isolated')


if __name__ == '__main__':
    unittest.main()
