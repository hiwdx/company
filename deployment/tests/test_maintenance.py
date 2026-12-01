from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from hiwd_company import maintenance
from hiwd_company.maintenance import REQUESTS_PER_DAY, TASKS_PER_DAY, BudgetedSEC, Ledger, Paused, connect_public, exclusive
from hiwd_company.sec import DIRECTORY_URL
from hiwd_company.public_window import PublicOperation, PublicWindow


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = datetime(2026, 11, 30, tzinfo=timezone.utc)
        self.ledger = Ledger(self.root / 'budget.sqlite', lambda: self.now)

    def test_public_window_is_atomically_consumed_and_survives_recovery_and_utc_rollover(self):
        self.now = datetime(2026, 12, 1, 23, 59, 40, tzinfo=timezone.utc)
        window = PublicWindow('window-1', 'b' * 40, '0001018724', None,
                              int(self.now.timestamp()) + 5, int(self.now.timestamp()) + 120)

        def attempt(cik=window.cik, accession=None, grant=window):
            ledger = Ledger(self.ledger.path, lambda: self.now)
            try:
                ledger.reserve(cik=cik, public=True, public_window=grant, accession=accession)
                return 'admitted'
            except Paused as error:
                return str(error)

        self.assertEqual(attempt(), 'public_research_window_closed')
        self.now += timedelta(seconds=6)
        self.assertEqual(attempt(cik='0000796343'), 'outside_public_research_scope')
        self.assertEqual(attempt(accession='0001018724-26-000001'), 'outside_public_research_scope')
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = [future.result() for future in (pool.submit(attempt), pool.submit(attempt))]
        self.assertCountEqual(outcomes, ['admitted', 'public_research_task_consumed'])
        self.assertTrue(self.ledger.window_admitted(window))
        for _ in range(4):
            restarted_client = Ledger(self.ledger.path, lambda: self.now)
            restarted_client.reserve(public_window=window)
        with self.assertRaisesRegex(Paused, 'task_request_budget'):
            self.ledger.reserve(public_window=window)
        self.now += timedelta(seconds=30)
        self.assertEqual(self.now.day, 2)
        self.ledger.recover_interrupted(self.root / 'worker.lock')
        self.assertFalse(self.ledger.window_admitted(window))
        self.assertEqual(attempt(), 'public_research_task_consumed')
        self.assertEqual(attempt(grant=replace(window, release_sha='c' * 40)), 'public_research_task_consumed')
        self.now += timedelta(minutes=2)
        self.assertEqual(attempt(), 'public_research_window_closed')
        with self.assertRaisesRegex(Paused, 'public_research_window_closed'):
            self.ledger.reserve(public_window=window)
        with self.ledger.connection() as db:
            self.assertEqual(db.execute('SELECT day,tasks,requests FROM spend').fetchall(),
                             [('2026-12-01', 1, 4)])
            self.assertEqual(db.execute('SELECT authorization_id,release_sha,requests FROM consumed_public_windows').fetchall(),
                             [('window-1', 'b' * 40, 4)])

    def test_expiration_during_an_active_task_blocks_transport_without_a_charge(self):
        moment = int(self.now.timestamp())
        accession = '0001018724-26-000001'
        window = PublicWindow('window-2', 'a' * 40, '0001018724', accession, moment - 1, moment + 5)
        self.ledger.reserve(cik=window.cik, public=True, public_window=window, accession=accession)
        upstream = Mock()
        client = BudgetedSEC('hiwd company test ops@example.invalid', self.ledger, public_window=window,
                             transport=upstream, soft_fail=True)
        self.now += timedelta(seconds=5)
        self.assertEqual(client.get(DIRECTORY_URL).status, 'public_research_window_closed')
        upstream.open.assert_not_called()
        with self.ledger.connection() as db:
            self.assertEqual(db.execute('SELECT tasks,requests FROM spend').fetchone(), (1, 0))

    def test_window_configuration_binds_reviewed_sha_to_exact_utc_scope(self):
        config = {'authorization_id': 'trial-1', 'release_sha': 'a' * 40, 'cik': '0001018724',
                  'accession': None, 'starts_at': '2026-12-01T23:00:00Z',
                  'expires_at': '2026-12-02T00:00:00Z'}
        window = PublicWindow.parse(json.dumps(config), config['release_sha'])
        self.assertTrue(window.matches(config['cik'], None))
        for changes in ({'release_sha': 'b' * 40}, {'expires_at': '2026-12-02T08:00:00+08:00'},
                        {'expires_at': config['starts_at']}, {'cik': 'AMZN'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                PublicWindow.parse(json.dumps({**config, **changes}), config['release_sha'])

    def test_continuous_operation_binds_each_task_and_keeps_caps_across_restart(self):
        config = {'authorization_id': 'po-continuous', 'release_sha': 'a' * 40, 'scope': 'sec_10k_10q'}
        operation = PublicOperation.parse(json.dumps(config), config['release_sha'])
        for change in ({'release_sha': 'b' * 40}, {'scope': 'all_forms'}, {'cik': '0001018724'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                PublicOperation.parse(json.dumps({**config, **change}), config['release_sha'])

        def admit(task):
            ledger = Ledger(self.ledger.path, lambda: self.now)
            try:
                ledger.reserve(cik=task.cik, accession=task.accession, public=True, public_window=task)
                return task
            except Paused as exc:
                return str(exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [operation.task(cik, None, self.now) for cik in ('0001018724', '0000796343')]
            admitted = list(pool.map(admit, tasks))
        self.assertIn('maintenance_worker_busy', admitted)
        task = next(item for item in tasks if item in admitted)
        self.assertFalse(self.ledger.window_admitted(replace(task, operation_id='wrong-operation')))
        for _ in range(4):
            Ledger(self.ledger.path, lambda: self.now).reserve(public_window=task)
        transport = Mock()
        client = BudgetedSEC('hiwd company test ops@example.invalid', self.ledger, transport=transport,
                             public_window=task, soft_fail=True)
        self.assertEqual(client.get(DIRECTORY_URL).status, 'task_request_budget')
        transport.open.assert_not_called()
        resumed = Ledger(self.ledger.path, lambda: self.now)
        self.assertEqual(resumed.recover_interrupted(self.root / 'lock', keep_cooldown=True), [task.cik])
        self.assertEqual(resumed.research_reason(task.cik), 'same_issuer_already_checked_or_cooling_down')
        self.assertFalse(resumed.window_admitted(task))
        self.now += timedelta(days=1)
        with resumed.connection() as db:
            self.assertEqual(db.execute('SELECT tasks,requests FROM spend').fetchall(), [(1, 4)])
            self.assertEqual(db.execute('SELECT task_id,operation_id FROM public_operation_tasks').fetchall(),
                             [(task.authorization_id, operation.authorization_id)])
        next_task = operation.task(task.cik, task.cik + '-26-000001', self.now)
        self.assertEqual(admit(next_task), next_task)
        self.assertNotEqual(task.authorization_id, next_task.authorization_id)

    def test_operator_stop_blocks_live_egress_and_survives_restart(self):
        operation = PublicOperation('po-continuous', 'a' * 40)
        task = operation.task('0001018724', None, self.now)
        self.ledger.reserve(cik=task.cik, public=True, public_window=task)
        transport = Mock()
        client = BudgetedSEC('hiwd company test ops@example.invalid', self.ledger, transport=transport,
                             public_window=task, soft_fail=True)

        def operator(*args):
            with patch('sys.argv', ['maintenance', *args]), patch('pathlib.Path.is_mount', return_value=True), \
                 patch('hiwd_company.maintenance.os.geteuid', return_value=0), \
                 patch('hiwd_company.maintenance.os.setgroups'), patch('hiwd_company.maintenance.os.setgid'), \
                 patch('hiwd_company.maintenance.os.setuid'), \
                 patch('hiwd_company.maintenance.shared_budget', return_value=self.ledger.path):
                self.assertEqual(maintenance.main(), 0)

        operator('--stop-public-research')
        self.assertEqual(client.get(DIRECTORY_URL).status, 'research_operator_stopped')
        transport.open.assert_not_called()
        restarted = Ledger(self.ledger.path, lambda: self.now)
        self.assertEqual(restarted.research_reason('0000796343'), 'research_operator_stopped')
        with restarted.connection() as db:
            self.assertEqual(db.execute('SELECT tasks,requests FROM spend').fetchall(), [(1, 0)])
        restarted.halt('rate_limited')
        operator('--resume-public-research', 'issue-approval-123')
        self.assertEqual(restarted.research_reason('0000796343'), 'upstream_stopped')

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
