"""Run an admitted SEC research task in a process group with a hard deadline."""
import json
from dataclasses import asdict
import os
from pathlib import Path
import signal
import sys
from time import monotonic

from .catalog import CIK
from .discovery import MAX_REPORT_DB_BYTES, MAX_SOURCE_DB_BYTES, Research, SourceUnavailable
from .domain import ACCESSION
from .maintenance import BudgetedSEC, Ledger, PUBLIC_WINDOW_REQUESTS
from .offline_directory import load
from .public_window import PUBLIC_TASK_SECONDS, PublicWindow
from .sec_pilot import PilotFailure, _run_child
from .store import Store

WALL_SECONDS = PUBLIC_TASK_SECONDS
UPSTREAM_REQUESTS = PUBLIC_WINDOW_REQUESTS


def run_public_task(cache_path, budget_path, published_path, snapshot_path, snapshot_sha,
                    user_agent, cik, accession, worker_lock_fd, window):
    remaining = min(WALL_SECONDS, window.seconds_left())
    if remaining <= 0:
        return {'status': 'failed', 'reason': 'public_research_window_closed'}
    task = {'cache': str(cache_path), 'budget': str(budget_path), 'published': str(published_path),
            'directory': str(snapshot_path), 'directory_sha256': snapshot_sha,
            'contact': user_agent, 'cik': cik, 'accession': accession, 'window': asdict(window)}
    try:
        raw = _run_child([sys.executable, '-B', '-m', 'hiwd_company.public_research_worker'],
                         input_bytes=json.dumps(task).encode(), deadline=monotonic() + remaining,
                         env={'LANG': 'C.UTF-8', 'HIWD_REQUIRE_PARSER_SANDBOX': '1'},
                         pass_fds=(worker_lock_fd,))
    except TimeoutError:
        reason = 'public_research_window_closed' if window.seconds_left() <= 0 else 'task_deadline'
        return {'status': 'failed', 'reason': reason}
    except PilotFailure:
        return {'status': 'failed', 'reason': 'research_worker_failed'}
    return json.loads(raw)


def run(task):
    cik, accession = task['cik'], task['accession']
    if not CIK.fullmatch(cik) or (accession and not ACCESSION.fullmatch(accession)):
        raise ValueError('invalid_research_target')
    snapshot, error = load(Path(task['directory']))
    if (error or snapshot.receipt['sha256'] != task['directory_sha256']
            or cik not in snapshot.catalogue):
        return {'status': 'failed', 'reason': 'directory_cache_invalid'}
    ledger = Ledger(task['budget'])
    window = PublicWindow(**task['window'])
    if not window.matches(cik, accession) or not window.active_at(ledger.clock()) or not ledger.window_admitted(window):
        return {'status': 'failed', 'reason': 'interrupted_before_start'}
    client = BudgetedSEC(task['contact'], ledger, soft_fail=True, task_request_limit=UPSTREAM_REQUESTS,
                         public_window=window)
    # The parent independently stops the whole process group at the wall limit.
    client.set_deadline(monotonic() + WALL_SECONDS - 10)
    research = Research(task['cache'], client=client, cache_db_bytes=MAX_SOURCE_DB_BYTES,
                        report_db_bytes=MAX_REPORT_DB_BYTES, directory_snapshot=snapshot, public_window=window,
                        public_guard=lambda: ledger.window_admitted(window))
    # Read the same published evidence that the public reader uses.
    research.seed_store = Store(task['published'], read_only=True)
    try:
        return research.run(cik, accession, max_history_pages=1)
    except SourceUnavailable as exc:
        return {'status': 'failed', 'reason': str(exc)}
    finally:
        research.close()


def main():
    if os.getpid() != os.getpgrp():
        raise SystemExit('public research requires a supervised process group')

    def stop_group(_signal, _frame):
        # Covers a detached worker if the supervising web process is lost.
        os.killpg(os.getpgrp(), signal.SIGKILL)

    signal.signal(signal.SIGALRM, stop_group)
    signal.alarm(WALL_SECONDS)
    task = json.loads(sys.stdin.buffer.read(8192))
    print(json.dumps(run(task), ensure_ascii=False))


if __name__ == '__main__':
    main()
