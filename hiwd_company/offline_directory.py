"""Read one verified SEC directory snapshot without opening a network client."""
import argparse
from base64 import b64decode, b64encode
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile

from .discovery import DIRECTORY_TTL, directory, now, observed_cutoff, query_directory
from .sec import DIRECTORY_URL

FILENAME = 'sec-directory.snapshot.json'
MAX_BODY = 8 * 1024 * 1024
MAX_RECEIPT = 4096
MAX_SNAPSHOT = 4 * ((MAX_BODY + 2) // 3) + MAX_RECEIPT
RECEIPT_FIELDS = ('url', 'observed_at', 'server_date', 'status', 'http_status', 'mime', 'bytes', 'sha256')


class Snapshot:
    def __init__(self, raw, receipt, *, clock=now):
        if (not isinstance(receipt, dict) or set(receipt) != set(RECEIPT_FIELDS)
                or receipt['url'] != DIRECTORY_URL or receipt['status'] != 'ok'
                or receipt['http_status'] != 200
                or not isinstance(receipt['mime'], str)
                or receipt['mime'].split(';', 1)[0].strip().lower() != 'application/json'
                or not isinstance(receipt['server_date'], str) or not receipt['server_date']
                or not 0 < len(raw) <= MAX_BODY or receipt['bytes'] != len(raw)
                or receipt['sha256'] != sha256(raw).hexdigest()):
            raise ValueError('invalid_sec_directory_receipt')
        self.date = observed_cutoff(receipt).isoformat()
        self.observed_at = datetime.fromisoformat(receipt['observed_at'])
        if self.observed_at > clock() + timedelta(minutes=15):
            raise ValueError('sec_directory_observation_in_future')
        payload = json.loads(raw)
        if not isinstance(payload, dict) or set(payload) != {'fields', 'data'}:
            raise ValueError('invalid_sec_directory_scope')
        self.catalogue = directory(payload)
        self.clock = clock
        self.receipt = dict(receipt)

    def source_receipt(self):
        return {**self.receipt, 'cache': 'stale' if self.clock() - self.observed_at >= DIRECTORY_TTL else 'fresh'}

    def search(self, query):
        return query_directory(self.catalogue, query), {
            'date': self.date,
            'cache': self.source_receipt()['cache'],
        }


def load(path, *, clock=now):
    """Return an optional snapshot and a public status code for fallback."""
    try:
        with path.open('rb') as stream:
            encoded = stream.read(MAX_SNAPSHOT + 1)
        if len(encoded) > MAX_SNAPSHOT:
            raise ValueError('directory_snapshot_too_large')
        payload = json.loads(encoded)
        if not isinstance(payload, dict) or set(payload) != {'schema', 'receipt', 'body'} or payload['schema'] != 1:
            raise ValueError('invalid_directory_snapshot')
        raw = b64decode(payload['body'], validate=True)
        return Snapshot(raw, payload['receipt'], clock=clock), None
    except FileNotFoundError:
        return None, 'directory_cache_missing'
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return None, 'directory_cache_invalid'


def export_snapshot(database, expected_sha, output):
    """Copy just the approved response and sanitized receipt from the pilot cache."""
    uri = database.resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        row = db.execute('''
            SELECT body, receipt FROM source_cache
            WHERE url=? AND length(body) BETWEEN 1 AND ? AND length(receipt)<=?
        ''', (DIRECTORY_URL, MAX_BODY, MAX_RECEIPT)).fetchone()
    if row is None:
        raise ValueError('no_eligible_cached_sec_directory')
    raw, saved_receipt = row
    saved = json.loads(saved_receipt)
    receipt = {key: saved[key] for key in RECEIPT_FIELDS}
    if receipt['sha256'] != expected_sha:
        raise ValueError('directory_does_not_match_reviewed_hash')
    Snapshot(raw, receipt)
    envelope = {'schema': 1, 'receipt': receipt, 'body': b64encode(raw).decode('ascii')}
    # Leave the previous snapshot in place until the replacement is complete.
    temporary = None
    try:
        with NamedTemporaryFile(dir=output.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(envelope, separators=(',', ':')).encode())
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(output)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--expected-sha256', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    export_snapshot(args.database, args.expected_sha256, args.output)


if __name__ == '__main__':
    main()
