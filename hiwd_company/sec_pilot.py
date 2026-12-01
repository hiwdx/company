"""One-shot, operator-run SEC research pilot. Never mounted as a public endpoint."""
import argparse
import getpass
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from .catalog import CIK
from .discovery import Research
from .maintenance import BudgetedSEC, Ledger, Paused, exclusive
from .sec import SECClient
from .store import Store


RUN_ID = 'issue23-adbe-once'
TICKER = 'ADBE'
REQUEST_LIMIT = 5
WALL_SECONDS = 120
READ_DB = Path('/data/maintenance/adbe-pilot/sources.sqlite')
LEDGER_DB = Path('/data/maintenance/budget.sqlite')
LOCK_PATH = Path('/data/maintenance/adbe-pilot.lock')


class PilotFailure(RuntimeError):
    pass


def _write_result(data_dir, payload):
    directory = Path(data_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / 'pilot-result.json'
    temporary = directory / 'pilot-result.json.tmp'
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n')
    temporary.replace(path)
    return path


def read_verified_report(data_dir, cik, accession, sha256):
    """Read one immutable verified report; deliberately has no network client."""
    report_store = Store(str(Path(data_dir) / 'sources.sqlite') + '.reports.sqlite')
    report = report_store.read(cik, accession, sha256)
    if not report or report['document']['original_sha256'] != sha256:
        raise PilotFailure('persisted_report_missing_or_changed')
    if report['document'].get('verification_status') != 'financials_verified':
        raise PilotFailure('persisted_report_not_financially_verified')
    return report


def perform_research(data_dir, ledger, contact, *, run_id=RUN_ID, ticker=TICKER, transport=None):
    """Run one dynamically resolved issuer using the existing generic Research pipeline."""
    client = BudgetedSEC(contact, ledger, transport=transport, pilot_id=run_id, pilot_limit=REQUEST_LIMIT)
    client.set_deadline(time.monotonic() + WALL_SECONDS)
    research = Research(Path(data_dir) / 'sources.sqlite', client=client,
                        cache_db_bytes=64 * 1024 * 1024, report_db_bytes=64 * 1024 * 1024)
    try:
        found = research.search(ticker)
        candidates = [item for item in found.get('candidates', [])
                      if ticker in item.get('matched_tickers', [])]
        if len(candidates) != 1:
            raise PilotFailure('issuer_not_unique_in_official_directory')
        issuer = candidates[0]
        cik = str(issuer.get('cik', '')).zfill(10)
        if not CIK.fullmatch(cik):
            raise PilotFailure('invalid_directory_cik')
        ledger.set_pilot_issuer(run_id, cik)

        result = research.run(cik, max_history_pages=1, fail_on_incomplete_history=True)
        accession = result.get('selected_accession')
        report_status = result.get('report', {}).get('status')
        if (result.get('verification') != 'financials_verified' or not accession
                or report_status != 'verified'):
            raise PilotFailure('filing_not_financially_verified')
        record = next((item for item in research.store.reports(cik) if item['accession'] == accession), None)
        if not record or record['status'] != 'financials_verified':
            raise PilotFailure('verified_report_not_persisted')
        durable = research.store.read(cik, accession, record['sha256'])
        if not durable or durable['document']['form'] not in ('10-K', '10-Q'):
            raise PilotFailure('persisted_filing_identity_mismatch')
        if not durable.get('facts'):
            raise PilotFailure('verified_report_has_no_facts')
        return {
            'issuer': {'name': issuer['name'], 'cik': cik, 'ticker': ticker,
                       'exchange': issuer['securities'][0]['exchange']},
            'filing': {'accession': accession, 'form': durable['document']['form'],
                       'report_end': durable['document']['report_end'],
                       'filed_on': durable['document']['published_on'],
                       'currency': durable['document'].get('currency'),
                       'original_url': durable['document']['original_url'],
                       'original_sha256': durable['document']['original_sha256'],
                       'verification': durable['document']['verification_status']},
            'facts': durable['facts'],
            'metric_outcomes': result.get('metric_outcomes', []),
            'receipts': result.get('receipts', {}),
        }
    finally:
        research.close()


def _kill_process_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        process.communicate(timeout=2)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        process.communicate(timeout=1)
        raise PilotFailure('pilot_worker_shutdown_timeout') from exc


def _run_child(arguments, *, input_bytes=b'', deadline, env=None, pass_fds=()):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('pilot_deadline')
    process = subprocess.Popen(arguments, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, start_new_session=True,
                               cwd=Path(__file__).resolve().parents[1], env=env, pass_fds=pass_fds)
    try:
        output, _ = process.communicate(input=input_bytes, timeout=remaining)
    except subprocess.TimeoutExpired as exc:
        _kill_process_group(process)
        raise TimeoutError('pilot_deadline') from exc
    if process.returncode:
        detail = output.decode('utf-8', 'replace')[:2048]
        raise PilotFailure('pilot_worker_failed:' + detail)
    if len(output) > 2 * 1024 * 1024:
        raise PilotFailure('pilot_worker_output_limit')
    return output


def _worker():
    contact = sys.stdin.readline(512).strip()
    SECClient(contact)  # Validate the PO-supplied contact before opening any source.
    data_dir = READ_DB.parent
    ledger = Ledger(LEDGER_DB)
    os.environ['HIWD_REQUIRE_PARSER_SANDBOX'] = '1'
    try:
        evidence = perform_research(data_dir, ledger, contact)
        print(json.dumps(evidence, ensure_ascii=False, separators=(',', ':')))
        return 0
    except Exception as exc:
        print(json.dumps({'status': 'failed', 'reason': type(exc).__name__,
                          'detail': str(exc).replace('\n', ' ')[:200]}), flush=True)
        return 2


def _readback_worker():
    payload = json.loads(sys.stdin.readline(4096))
    report = read_verified_report(READ_DB.parent, payload['cik'], payload['accession'], payload['sha256'])
    print(json.dumps({'status': 'read', 'accession': report['document']['accession'],
                      'sha256': report['document']['original_sha256'], 'network_calls': 0},
                     separators=(',', ':')))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--execute', action='store_true', help='explicitly start the approved one-shot pilot')
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--readback-worker', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.worker:
        return _worker()
    if args.readback_worker:
        return _readback_worker()
    if not args.execute:
        parser.error('live SEC access requires --execute and a separate PO approval')
    if (os.environ.get('HIWD_PUBLIC_RESEARCH_ENABLED', '0') != '0'
            or os.environ.get('HIWD_SEC_MAINTENANCE', '0') != '0'):
        parser.error('public research and SEC maintenance must both remain disabled')
    if not sys.stdin.isatty() or not Path('/data').is_mount():
        parser.error('interactive approval terminal and existing /data volume are required')
    contact = getpass.getpass('PO-authorized SEC User-Agent contact: ')
    SECClient(f'hiwd company/0.1 (+https://company.hiwd.com; contact: {contact})')

    os.umask(0o077)
    started = time.monotonic()
    deadline = started + WALL_SECONDS
    LOCK_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with exclusive(LOCK_PATH):
            ledger = Ledger(LEDGER_DB)
            ledger.start_pilot(RUN_ID, max_requests=REQUEST_LIMIT)
            env = {**os.environ, 'HIWD_REQUIRE_PARSER_SANDBOX': '1'}
            try:
                output = _run_child([sys.executable, '-m', 'hiwd_company.sec_pilot', '--worker'],
                                    input_bytes=(f'hiwd company/0.1 (+https://company.hiwd.com; contact: {contact})\n').encode(),
                                    deadline=deadline, env=env)
                evidence = json.loads(output)
                cik, accession, sha = (evidence['issuer']['cik'], evidence['filing']['accession'],
                                       evidence['filing']['original_sha256'])
                readback_input = json.dumps({'cik': cik, 'accession': accession, 'sha256': sha}).encode()
                readbacks = []
                for _ in range(2):
                    readbacks.append(json.loads(_run_child(
                        [sys.executable, '-m', 'hiwd_company.sec_pilot', '--readback-worker'],
                        input_bytes=readback_input, deadline=deadline, env=env)))
                if any(item['network_calls'] != 0 or item['sha256'] != sha for item in readbacks):
                    raise PilotFailure('readback_validation_failed')
                ledger.finish_pilot(RUN_ID, 'awaiting_review')
                evidence['readbacks'] = readbacks
                evidence['pilot_ledger'] = ledger.pilot_state(RUN_ID)
                path = _write_result(READ_DB.parent, evidence)
                print(json.dumps({'status': 'awaiting_review', 'run_id': RUN_ID,
                                  'filing': evidence['filing'], 'requests': len(evidence['pilot_ledger']['attempts']),
                                  'report_path': str(path)}, ensure_ascii=False))
                return 0
            except TimeoutError:
                ledger.finish_pilot(RUN_ID, 'interrupted')
                _write_result(READ_DB.parent, {'status': 'interrupted', 'run_id': RUN_ID,
                                               'reason': 'pilot_deadline',
                                               'pilot_ledger': ledger.pilot_state(RUN_ID)})
                print('pilot_deadline; worker process group stopped', file=sys.stderr)
                return 2
            except Exception as exc:
                ledger.finish_pilot(RUN_ID, 'failed')
                detail = str(exc).replace('\n', ' ')[:240]
                _write_result(READ_DB.parent, {'status': 'failed', 'run_id': RUN_ID,
                                               'reason': type(exc).__name__, 'detail': detail,
                                               'pilot_ledger': ledger.pilot_state(RUN_ID)})
                print('pilot_failed; inspect isolated ledger and source cache; no retry is permitted', file=sys.stderr)
                return 2
    except Paused as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
