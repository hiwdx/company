from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from hiwd_company.discovery import Cache
from hiwd_company.offline_directory import FILENAME, export_snapshot, load
from hiwd_company.public_web import create_app
from hiwd_company.publication import build
from hiwd_company.sec import DIRECTORY_URL


class OfflineDirectoryTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.data = root / 'public'
        self.data.mkdir()
        self.snapshot = self.data / FILENAME
        self.artifact = root / 'approved.json'
        self.artifact.write_text(json.dumps(build()))
        cache = Cache(root / 'private' / 'sources.sqlite')
        self.origin = cache.path
        self.observed = datetime.now(timezone.utc) - timedelta(minutes=2)
        raw = json.dumps({
            'fields': ['cik', 'name', 'ticker', 'exchange'],
            'data': [[796343, 'Adobe Inc.', 'ADBE', 'Nasdaq'],
                     [1234, 'Directory Only Inc.', 'ZZZZ', 'NYSE']],
        }).encode()
        self.digest = sha256(raw).hexdigest()
        cache.remember(raw, {'url': DIRECTORY_URL, 'observed_at': self.observed.isoformat(),
                            'server_date': self.observed.strftime('%a, %d %b %Y %H:%M:%S GMT'),
                            'status': 'ok', 'http_status': 200, 'mime': 'application/json; charset=UTF-8',
                            'bytes': len(raw), 'sha256': self.digest, 'private_note': 'excluded receipt field'})
        self.env = {'HIWD_PUBLIC_DATA': str(self.data), 'HIWD_PUBLICATION': str(self.artifact),
                    'HIWD_FLY_PROXY': '0', 'HIWD_PUBLIC_HOSTS': 'company.hiwd.com',
                    'HIWD_PUBLIC_RESEARCH_ENABLED': '0', 'HIWD_SEC_MAINTENANCE': '0'}

    def request(self, app, path, *, method='GET', **query):
        status = []
        raw = b''.join(app({'PATH_INFO': path, 'QUERY_STRING': urlencode(query), 'REQUEST_METHOD': method,
                            'REMOTE_ADDR': '192.0.2.42', 'HTTP_HOST': 'company.hiwd.com',
                            'wsgi.input': BytesIO()}, lambda line, _: status.append(int(line.split()[0]))))
        return status[0], json.loads(raw)

    def test_cache_only_search_reads_published_report_and_never_starts_research(self):
        with (patch('hiwd_company.public_web.BudgetedSEC') as client,
              patch('socket.create_connection') as connect,
              patch.dict(os.environ, self.env)):
            export_snapshot(self.origin, self.digest, self.snapshot)
            self.assertNotIn('excluded receipt field', self.snapshot.read_text())
            self.origin.unlink()
            app = create_app()
            for query in ('ADBE', 'Adobe Inc.'):
                status, reply = self.request(app, '/api/search', q=query)
                self.assertEqual((status, reply['scope'], reply['directory']['cache']),
                                 (200, 'sec_directory_cache', 'fresh'))
                self.assertTrue(reply['candidates'][0]['has_reviewed_snapshot'])
            status, report = self.request(app, '/api/reader', cik='0000796343')
            self.assertEqual((status, report['document']['accession']), (200, '0000796343-26-000156'))
            _, reply = self.request(app, '/api/search', q='Directory Only')
            match = reply['candidates'][0]
            self.assertFalse(match['has_reviewed_snapshot'])
            self.assertEqual(self.request(app, '/api/reports', cik=match['cik']), (200, {'reports': []}))
            self.assertEqual(self.request(app, '/api/research', method='POST')[0], 404)
            self.assertEqual(self.request(app, '/api/research', cik=match['cik'])[0], 404)
            self.assertEqual(self.request(app, '/' + FILENAME)[0], 404)
            client.assert_not_called()
            connect.assert_not_called()

    def test_missing_invalid_and_stale_have_distinct_results_and_keep_seed_search(self):
        with patch.dict(os.environ, self.env):
            app = create_app()
            self.assertEqual(self.request(app, '/api/search', q='ZZZZ')[1]['reason'], 'directory_cache_missing')
            self.assertEqual(self.request(app, '/api/search', q='AAPL')[1]['candidates'][0]['cik'], '0000320193')

            export_snapshot(self.origin, self.digest, self.snapshot)
            clock = lambda: self.observed + timedelta(days=2)
            with patch('hiwd_company.public_web.load_directory_snapshot', side_effect=lambda path: load(path, clock=clock)):
                app = create_app()
            status, reply = self.request(app, '/api/search', q='ZZZZ')
            self.assertEqual((status, reply['directory']['cache']), (200, 'stale'))
            payload = json.loads(self.snapshot.read_text())
            payload['receipt']['sha256'] = '0' * 64
            self.snapshot.write_text(json.dumps(payload))
            app = create_app()
            self.assertEqual(self.request(app, '/api/search', q='ZZZZ')[1]['reason'], 'directory_cache_invalid')

    def test_export_requires_the_reviewed_hash_and_preserves_previous_file_on_failure(self):
        export_snapshot(self.origin, self.digest, self.snapshot)
        before = self.snapshot.read_bytes()
        with self.assertRaisesRegex(ValueError, 'reviewed_hash'):
            export_snapshot(self.origin, 'f' * 64, self.snapshot)
        self.assertEqual(self.snapshot.read_bytes(), before)
