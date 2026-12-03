import json
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from hiwd_company.public_web import Limit, PublicWeb, Reader, source_bucket
from hiwd_company.publication import build
from hiwd_company.store import Store

HOST = 'hiwd-company-alpha.fly.dev'


class PublicReaderTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.catalogue = build()
        self.store = Store(self.root / 'public.sqlite')
        self.app = PublicWeb(Reader(self.catalogue, self.store), (HOST, 'company.hiwd.com'))

    def request(self, path, method='GET', query=None, body=None, **headers):
        result = []
        payload = b''.join(self.app({
            'PATH_INFO': path, 'REQUEST_METHOD': method, 'QUERY_STRING': urlencode(query or {}),
            'HTTP_HOST': HOST, 'REMOTE_ADDR': '192.0.2.1',
            'CONTENT_TYPE': 'application/json' if body is not None else '',
            'CONTENT_LENGTH': str(len(body)) if body is not None else '0',
            'wsgi.input': BytesIO(body or b''), **headers,
        }, lambda status, attrs: result.extend((int(status.split()[0]), dict(attrs)))))
        return result[0], result[1], payload

    def test_anonymous_read_and_scope(self):
        for path in ('/', '/app.js', '/style.css', '/manifest.webmanifest', '/healthz'):
            status, headers, _ = self.request(path)
            self.assertEqual(status, 200, path)
            self.assertEqual(headers['X-Robots-Tag'], 'noindex, nofollow')
        _, headers, data = self.request('/api/reader')
        decoded = json.loads(data)
        self.assertTrue(decoded['rows'])
        self.assertEqual(decoded['narrative'], [])
        self.assertEqual(len(decoded['segment_groups']), 1)
        self.assertEqual(len(decoded['segments']), 2)
        self.assertTrue(all(item['fact']['anchor'] for item in decoded['segments']))
        self.assertIn('public', headers['Cache-Control'])
        _, _, data = self.request('/api/search', query={'q': 'missing-sample'})
        self.assertEqual(json.loads(data)['candidates'], [])
        self.assertEqual(self.request('/api/reader', 'HEAD')[2], b'')
        _, _, data = self.request('/api/search', query={'q': '600519'})
        self.assertEqual({s['url'] for s in json.loads(data)['candidates'][0]['sources']},
                         {'https://www.sse.com.cn/'})

    def test_admin_absent_on_both_hosts_even_with_claimed_privilege(self):
        for index, host in enumerate((HOST, 'company.hiwd.com'), 11):
            for path in ('/api/research', '/admin', '/api/admin', '/data/reader.sqlite', '/.env'):
                for method in ('GET', 'POST'):
                    self.assertEqual(self.request(path, method, HTTP_HOST=host,
                                                  HTTP_CF_ACCESS_AUTHENTICATED_USER_EMAIL='somebody@example.invalid',
                                                  HTTP_X_FORWARDED_USER='admin',
                                                  REMOTE_ADDR=f'192.0.2.{index}')[0], 404)
        self.assertEqual(self.request('/api/search', 'POST', REMOTE_ADDR='192.0.2.9')[0], 405)
        self.assertEqual(self.request('/api/research', 'POST', body=b'{"cik":"0000001001"}',
                                      HTTP_ORIGIN='https://' + HOST)[0], 404)
        self.assertEqual(self.request('/api/research', query={'cik': '0000001001'})[0], 404)
        self.assertEqual(self.request('/api/reader', HTTP_HOST='foreign.invalid')[0], 403)
        self.assertEqual(self.request('/api/reader', HTTP_ORIGIN='https://foreign.invalid')[0], 403)

    def test_opted_in_public_search_and_research_are_same_origin_and_bounded(self):
        class FakeResearch:
            def __init__(self, root):
                self.store = Store(root / 'research.sqlite')
                self.calls = []
            def search(self, query):
                return {'status': 'ok', 'scope': 'sec_directory', 'directory': {'date': '2026-11-27', 'cache': 'fresh'},
                        'candidates': [{'cik': '0000001001', 'name': 'Previously Unknown Inc', 'label': 'Previously Unknown Inc',
                                        'securities': [{'ticker': 'ZZQQ', 'exchange': 'Nasdaq', 'type': 'SEC 挂牌证券'}],
                                        'matched_tickers': ['ZZQQ']} ]}
            def submit(self, cik, accession=None):
                self.calls.append((cik, accession))
                return {'status': 'pending'}
            def status(self, cik):
                return {'status': 'pending'}

        fake = FakeResearch(self.root)
        app = PublicWeb(Reader(self.catalogue, self.store, fake), (HOST,), research=fake)
        def request_app(path, method='GET', query=None, body=None, **headers):
            result = []
            payload = b''.join(app({'PATH_INFO': path, 'REQUEST_METHOD': method,
                                    'QUERY_STRING': urlencode(query or {}), 'HTTP_HOST': HOST,
                                    'REMOTE_ADDR': '192.0.2.3', 'CONTENT_TYPE': 'application/json' if body else '',
                                    'CONTENT_LENGTH': str(len(body)) if body else '0',
                                    'wsgi.input': BytesIO(body or b''), **headers},
                                   lambda code, attrs: result.extend((int(code.split()[0]), dict(attrs)))))
            return result[0], result[1], payload
        search = request_app('/api/search', query={'q': 'ZZQQ'})
        self.assertEqual(search[0], 200)
        result = json.loads(search[2])
        self.assertEqual(result['scope'], 'sec_directory')
        self.assertFalse(result['candidates'][0]['has_reviewed_snapshot'])
        payload = b'{"cik":"0000001001"}'
        status = []
        body = b''.join(app({'PATH_INFO': '/api/research', 'REQUEST_METHOD': 'POST', 'QUERY_STRING': '',
                             'HTTP_HOST': HOST, 'HTTP_ORIGIN': 'https://' + HOST, 'REMOTE_ADDR': '192.0.2.2',
                             'CONTENT_TYPE': 'application/json', 'CONTENT_LENGTH': str(len(payload)),
                             'wsgi.input': BytesIO(payload)},
                            lambda code, headers: status.append(int(code.split()[0]))))
        self.assertEqual(status, [202])
        self.assertEqual(json.loads(body), {'status': 'pending'})
        self.assertEqual(fake.calls, [('0000001001', None)])

        wrong_origin = request_app('/api/research', 'POST', body=payload, HTTP_ORIGIN='https://outside.invalid')
        self.assertEqual(wrong_origin[0], 403)
        arbitrary = request_app('/api/research', 'POST', body=b'{"cik":"0000001001","url":"https://outside.invalid"}',
                                HTTP_ORIGIN='https://' + HOST)
        self.assertEqual(arbitrary[0], 400)

    def test_validation_exact_versions_and_shared_cache(self):
        _, _, raw = self.request('/api/reports', query={'cik': '0001046179'})
        reports = json.loads(raw)['reports']
        record = next(r for r in reports if r['form'] == '6-K')
        link = {'cik': '0001046179', 'accession': record['accession'], 'version': record['sha256']}
        _, _, raw = self.request('/api/reader', query=link)
        model = json.loads(raw)
        self.assertEqual(model['rows'], [])
        self.assertTrue(model['document']['attachments'])
        self.assertEqual(self.request('/api/reader', query={**link, 'version': 'f' * 64})[0], 404)
        self.assertEqual(self.request('/api/search', query={'q': 'x', 'url': 'https://foreign.invalid'})[0], 400)
        hit = self.app.reader.output.cache_info().hits
        self.request('/api/reader', query=link, REMOTE_ADDR='192.0.2.22')
        self.assertEqual(self.app.reader.output.cache_info().hits, hit + 1)

    def test_restart_and_sqlite_backup_restore(self):
        backup = self.root / 'restored.sqlite'
        with sqlite3.connect(self.store.path) as original, sqlite3.connect(backup) as restored:
            original.backup(restored)
            self.assertEqual(restored.execute('PRAGMA quick_check').fetchone(), ('ok',))
        rebuilt = PublicWeb(Reader(self.catalogue, Store(backup)), (HOST,))
        with patch.object(self, 'app', rebuilt):
            _, _, data = self.request('/api/reader')
            self.assertEqual(json.loads(data)['issuer']['cik'], '0000320193')

    def test_changed_report_file_fails_publication(self):
        from hiwd_company.catalog import ROOT
        (self.root / 'deployment').mkdir()
        shutil.copy(ROOT / 'deployment/revenue-whitelist.json', self.root / 'deployment/revenue-whitelist.json')
        manifest = json.loads((ROOT / 'deployment/publication.json').read_bytes())
        entry = manifest['reports'][0]
        (self.root / 'deployment/publication.json').write_text(json.dumps({**manifest, 'reports': [entry]}))
        (self.root / 'data/reports').mkdir(parents=True)
        (self.root / ('data/reports/' + entry['accession'] + '.json')).write_text('{}')
        with self.assertRaisesRegex(ValueError, 'publication_hash_mismatch'):
            build(self.root)

    def test_adobe_publication_approval_is_bound_to_exact_report_bytes(self):
        from hiwd_company.catalog import ROOT
        shutil.copytree(ROOT / 'data/reports', self.root / 'data/reports')
        shutil.copytree(ROOT / 'docs/evidence', self.root / 'docs/evidence')
        (self.root / 'deployment').mkdir()
        shutil.copy(ROOT / 'deployment/revenue-whitelist.json', self.root / 'deployment/revenue-whitelist.json')
        manifest = json.loads((ROOT / 'deployment/publication.json').read_bytes())
        (self.root / 'deployment/publication.json').write_text(json.dumps(manifest))
        entry = next(row for row in manifest['reports'] if row['accession'] == '0000796343-26-000156')
        approval_path = self.root / entry['publication_approval']['path']
        approval = json.loads(approval_path.read_bytes())
        approval['report']['file_sha256'] = '0' * 64
        approval_path.write_text(json.dumps(approval))
        entry['publication_approval']['sha256'] = sha256(approval_path.read_bytes()).hexdigest()
        (self.root / 'deployment/publication.json').write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError, 'publication_basis_not_approved_for_evidence'):
            build(self.root)


class TrafficTests(unittest.TestCase):
    def test_bounded_buckets_and_global_limit(self):
        clock = [0]
        local = Limit(lambda: clock[0], max_sources=2)
        self.assertTrue(all(local.take('first') for _ in range(14)))
        self.assertFalse(local.take('first'))
        self.assertTrue(all(local.take('second') for _ in range(14)))
        self.assertTrue(local.take('third'))
        self.assertTrue(local.take('another'))
        self.assertFalse(local.take('a-new-source'))
        self.assertEqual(len(local.sources), 2)
        clock[0] = 150
        self.assertTrue(local.take('new-for-next-window'))
        self.assertEqual(len(local.sources), 1)

    def test_forwarded_headers_have_no_identity_or_source_authority_outside_proxy(self):
        base = {'REMOTE_ADDR': '192.0.2.1', 'HTTP_X_FORWARDED_FOR': '203.0.113.2',
                'HTTP_FLY_CLIENT_IP': '2001:db8::ff', 'HTTP_FLY_FORWARDED_PORT': '443'}
        self.assertEqual(source_bucket(base, False), '192.0.2.1')
        self.assertEqual(source_bucket(base, True), '2001:db8::/64')
