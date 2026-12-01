import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from hiwd_company.domain import EvidenceError
from hiwd_company.maintenance import BudgetedSEC, Ledger, Paused
from hiwd_company.sec import DIRECTORY_URL
from hiwd_company.sec_pilot import (
    _run_child, main, perform_research, read_verified_report,
)
from tests.test_on_demand import CIK, ACC, PublicSECResearchE2ETests


CONTACT = 'hiwd company test ops@example.invalid'


class Response:
    status = 200

    def __init__(self, body=b'{"ok":true}', mime='application/json'):
        self.body = body
        self.headers = {'Date': 'Mon, 30 Nov 2026 08:00:00 GMT', 'Content-Type': mime}

    def read(self, _size=-1):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class PilotLedgerTests(unittest.TestCase):
    def test_entry_requires_explicit_execution_and_both_sec_switches_off(self):
        with self.assertRaises(SystemExit):
            main([])
        with patch.dict(os.environ, {'HIWD_PUBLIC_RESEARCH_ENABLED': '1', 'HIWD_SEC_MAINTENANCE': '0'}), \
                patch('sys.stdin.isatty', return_value=True):
            with self.assertRaises(SystemExit):
                main(['--execute'])

    def test_budget_preflight_requires_all_five_requests_and_one_task(self):
        with tempfile.TemporaryDirectory() as root:
            ledger = Ledger(Path(root) / 'budget.sqlite')
            for _ in range(12):
                ledger.reserve()
            with self.assertRaisesRegex(Paused, 'pilot_request_budget_insufficient'):
                ledger.start_pilot('budget-low', max_requests=5)
            state = ledger.pilot_state('budget-low')
            self.assertIsNone(state)
            with ledger.connection() as db:
                self.assertEqual(db.execute('SELECT tasks,requests FROM spend').fetchone(), (0, 12))

        with tempfile.TemporaryDirectory() as root:
            ledger = Ledger(Path(root) / 'budget.sqlite')
            for cik in ('1001', '1002', '1003'):
                ledger.reserve(cik=cik)
            with self.assertRaisesRegex(Paused, 'daily_task_budget'):
                ledger.start_pilot('task-limit', max_requests=5)
            self.assertIsNone(ledger.pilot_state('task-limit'))

    def test_five_attempts_persist_and_restart_cannot_reset_run(self):
        class Transport:
            def __init__(self):
                self.calls = []

            def open(self, request, timeout):
                self.calls.append(request.full_url)
                return Response()

        with tempfile.TemporaryDirectory() as root, patch('hiwd_company.sec.time.sleep'):
            path = Path(root) / 'budget.sqlite'
            ledger = Ledger(path)
            ledger.start_pilot('single', max_requests=5)
            transport = Transport()
            client = BudgetedSEC(CONTACT, ledger, transport=transport,
                                 pilot_id='single', pilot_limit=5)
            for _ in range(5):
                self.assertEqual(client.get(DIRECTORY_URL).status, 'ok')
            self.assertEqual(len(transport.calls), 5)
            self.assertEqual(ledger.pilot_state('single')['requests'], 5)

            restarted_ledger = Ledger(path)
            restarted = BudgetedSEC(CONTACT, restarted_ledger, transport=transport,
                                    pilot_id='single', pilot_limit=5)
            with self.assertRaisesRegex(Paused, 'pilot_request_budget'):
                restarted.get(DIRECTORY_URL)
            with self.assertRaisesRegex(Paused, 'pilot_already_started'):
                restarted_ledger.start_pilot('single', max_requests=5)
            self.assertEqual(len(transport.calls), 5)
            self.assertEqual(restarted_ledger.pilot_state('single')['requests'], 5)
            self.assertEqual(restarted_ledger.pilot_state('single')['state'], 'running')

    def test_http_failures_and_timeout_stop_before_any_followup_request(self):
        failures = [
            (403, HTTPError(DIRECTORY_URL, 403, 'forbidden', {'Content-Type': 'text/html'}, None),
             'authorization_blocked'),
            (429, HTTPError(DIRECTORY_URL, 429, 'rate limited', {'Content-Type': 'text/html'}, None),
             'rate_limited'),
            (500, HTTPError(DIRECTORY_URL, 500, 'server error', {'Content-Type': 'text/html'}, None),
             'fetch_failed'),
            ('timeout', URLError(socket.timeout('slow')), 'fetch_failed'),
        ]
        for suffix, failure, expected in failures:
            with self.subTest(failure=suffix), tempfile.TemporaryDirectory() as root, \
                    patch('hiwd_company.sec.time.sleep'):
                class FailingTransport:
                    def __init__(self):
                        self.calls = []

                    def open(self, request, timeout):
                        self.calls.append(request.full_url)
                        raise failure

                path = Path(root) / 'budget.sqlite'
                ledger = Ledger(path)
                run_id = f'fail-{suffix}'
                ledger.start_pilot(run_id, max_requests=5)
                transport = FailingTransport()
                client = BudgetedSEC(CONTACT, ledger, transport=transport,
                                     pilot_id=run_id, pilot_limit=5)
                self.assertEqual(client.get(DIRECTORY_URL).status, expected)
                self.assertEqual(ledger.pilot_state(run_id)['state'], 'failed')
                self.assertEqual(ledger.pilot_state(run_id)['requests'], 1)
                self.assertEqual(ledger.pilot_state(run_id)['attempts'][0]['status'], expected)
                if suffix in (403, 429):
                    self.assertNotEqual(client.get(DIRECTORY_URL).status, 'ok')
                else:
                    with self.assertRaises(Paused):
                        client.get(DIRECTORY_URL)
                self.assertEqual(len(transport.calls), 1)

    def test_time_limit_kills_entire_worker_process_group(self):
        program = ('import subprocess,sys,time; '
                   'subprocess.Popen([sys.executable,"-c","import time;time.sleep(30)"]); '
                   'print("worker-started",flush=True); time.sleep(30)')
        with patch('hiwd_company.sec_pilot.os.killpg', wraps=os.killpg) as killpg:
            with self.assertRaisesRegex(TimeoutError, 'pilot_deadline'):
                _run_child([sys.executable, '-c', program], deadline=time.monotonic() + 0.2)
        killpg.assert_called_once()
        self.assertEqual(killpg.call_args.args[1], signal.SIGKILL)


class PilotResearchTests(unittest.TestCase):
    def test_unknown_directory_issuer_is_verified_persisted_and_read_after_restart(self):
        with tempfile.TemporaryDirectory() as root, patch('hiwd_company.sec.time.sleep'):
            root = Path(root)
            data_dir = root / 'adbe-pilot'
            ledger = Ledger(root / 'budget.sqlite')
            ledger.start_pilot('offline-unknown', max_requests=5)
            transport = PublicSECResearchE2ETests().offline_transport(ticker='ZZQQ')
            evidence = perform_research(data_dir, ledger, CONTACT, run_id='offline-unknown',
                                        ticker='ZZQQ', transport=transport)
            self.assertEqual(evidence['issuer']['cik'], CIK)
            self.assertEqual(evidence['filing']['accession'], ACC)
            self.assertEqual(evidence['filing']['form'], '10-K')
            self.assertEqual(evidence['filing']['verification'], 'financials_verified')
            self.assertEqual([call.split('/')[-1] for call in transport.calls], [
                'company_tickers_exchange.json', f'CIK{CIK}.json', f'CIK{CIK}.json',
                'new-20260930.htm'])
            original_calls = list(transport.calls)
            sha = evidence['filing']['original_sha256']
            first = read_verified_report(data_dir, CIK, ACC, sha)
            second = read_verified_report(data_dir, CIK, ACC, sha)
            self.assertEqual(first, second)
            program = ('import json,sys; from hiwd_company.sec_pilot import read_verified_report; '
                       'r=read_verified_report(sys.argv[1],sys.argv[2],sys.argv[3],sys.argv[4]); '
                       'print(json.dumps({"accession":r["document"]["accession"],'
                       '"sha256":r["document"]["original_sha256"]}))')
            restarted = subprocess.run(
                [sys.executable, '-c', program, str(data_dir), CIK, ACC, sha],
                cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(restarted.stdout), {'accession': ACC, 'sha256': sha})
            self.assertEqual(transport.calls, original_calls)
            ledger.finish_pilot('offline-unknown', 'awaiting_review')
            self.assertEqual(ledger.pilot_state('offline-unknown')['requests'], 4)
            self.assertEqual(ledger.pilot_state('offline-unknown')['state'], 'awaiting_review')

    def test_history_page_cap_fails_closed_before_companyfacts_or_original(self):
        # The production path permits only one archive-history page for this pilot.
        # A second needed page produces an incomplete-history failure before facts or filing GETs.
        with tempfile.TemporaryDirectory() as root, patch('hiwd_company.sec.time.sleep'):
            root = Path(root)
            ledger = Ledger(root / 'budget.sqlite')
            ledger.start_pilot('history-cap', max_requests=5)
            transport = PublicSECResearchE2ETests().offline_transport(ticker='ZZQQ', history_page_count=2)
            with self.assertRaisesRegex(EvidenceError, 'pilot_history_incomplete'):
                perform_research(root / 'adbe-pilot', ledger, CONTACT, run_id='history-cap',
                                 ticker='ZZQQ', transport=transport)
            ledger.finish_pilot('history-cap', 'failed')
            self.assertEqual(len(transport.calls), 3)
            self.assertTrue(transport.calls[0].endswith('company_tickers_exchange.json'))
            self.assertTrue(transport.calls[1].endswith(f'submissions/CIK{CIK}.json'))
            self.assertTrue(transport.calls[2].endswith(f'submissions/CIK{CIK}-submissions-001.json'))
            self.assertFalse(any('companyfacts' in url or '/Archives/' in url for url in transport.calls))


if __name__ == '__main__':
    unittest.main()
