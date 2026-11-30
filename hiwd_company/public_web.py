"""Anonymous read-only endpoints over a release-reviewed, fixed corpus."""
from collections import OrderedDict
from functools import lru_cache
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path
import re
from threading import Lock
from time import monotonic
from urllib.parse import parse_qs

from .catalog import CIK, ROOT, normalize, search
from .domain import ACCESSION, SHA
from .market_navigation import search_market
from .reader import read_model
from .server import ASSETS
from .store import Store, validate_dataset

QUERY_KEYS = {'/api/search': {'q'}, '/api/navigation': {'issuer'}, '/api/reports': {'cik'},
              '/api/reader': {'cik', 'accession', 'version', 'unit'}}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
       "manifest-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")


class Limit:
    """Per-source plus process-wide token budgets with bounded memory."""
    def __init__(self, clock=monotonic, max_sources=2048):
        self.clock, self.max_sources = clock, max_sources
        self.sources = OrderedDict()
        self.overall = (30, clock())
        self.overflow = (14, clock())
        self.lock = Lock()

    @staticmethod
    def refill(bucket, current, burst, per_second):
        return min(burst, bucket[0] + (current - bucket[1]) * per_second)

    def take(self, source):
        current = self.clock()
        with self.lock:
            while self.sources and current - next(iter(self.sources.values()))[1] > 120:
                self.sources.popitem(last=False)
            overflow = source not in self.sources and len(self.sources) >= self.max_sources
            bucket = self.overflow if overflow else self.sources.get(source, (14, current))
            remaining = self.refill(bucket, current, 14, 0.6)
            global_remaining = self.refill(self.overall, current, 30, 2)
            if remaining < 1 or global_remaining < 1:
                return False
            self.overall = (global_remaining - 1, current)
            if overflow:
                self.overflow = (remaining - 1, current)
            else:
                self.sources[source] = (remaining - 1, current)
                self.sources.move_to_end(source)
            return True


def source_bucket(env, trust_fly_proxy):
    # Only the approved Fly proxy path may set Fly-Client-IP. Generic
    # X-Forwarded-* headers and caller-supplied identity are never used.
    value = (env.get('HTTP_FLY_CLIENT_IP') if trust_fly_proxy and
             env.get('HTTP_FLY_FORWARDED_PORT') == '443' else None)
    try:
        addr = ipaddress.ip_address(value or env.get('REMOTE_ADDR'))
        addr = getattr(addr, 'ipv4_mapped', None) or addr
        if addr.version == 6:
            return str(ipaddress.ip_network((addr, 64), strict=False))
        return str(addr)
    except ValueError:
        return 'unknown'


class Reader:
    def __init__(self, catalogue, store):
        self.issuers = catalogue['issuers']
        self.navigation = catalogue['navigation']
        allowed = {row['cik'] for row in self.issuers}
        self.reports = {cik: {} for cik in allowed}
        for data in catalogue['reports']:
            validate_dataset(data)
            doc = data['document']
            store.put(data)
            key = (data['issuer']['cik'], doc['accession'], doc['original_sha256'])
            verified = store.read(*key)
            if verified != data:
                raise ValueError('public database integrity mismatch')
            self.reports[key[0]][key[1]] = verified
        self.default = '0000320193' if '0000320193' in self.reports else sorted(allowed)[0]

    @lru_cache(maxsize=96)
    def output(self, path, params):
        q = dict(params)
        if path == '/api/search':
            text = q.get('q', '')
            market = search_market(text, self.navigation)
            entries = market or search(text, self.issuers)
            return 200, {'status': 'ok' if entries else 'unsupported',
                         'scope': 'reviewed_market_navigation' if market else 'reviewed_sample_catalog',
                         'candidates': entries}
        if path == '/api/navigation':
            for row in self.navigation:
                if row['issuer_id'] == q.get('issuer'):
                    return 200, row
            return 404, {'status': 'not_found'}
        cik, accession, version = q.get('cik'), q.get('accession'), q.get('version')
        unit = q.get('unit', 'hundred_millions')
        if ((cik is not None and not CIK.fullmatch(cik)) or (path == '/api/reports' and not cik)
                or (accession is not None and (not cik or not ACCESSION.fullmatch(accession)))
                or (version is not None and (not accession or not SHA.fullmatch(version)))
                or unit not in ('hundred_millions', 'millions')):
            return 400, {'status': 'invalid_query'}
        reports = self.reports.get(cik or self.default, {})
        ordered = sorted(reports.values(), key=lambda x: (x['document']['form'] != '6-K',
                                                          x['document']['report_end'],
                                                          x['document']['published_on']), reverse=True)
        if path == '/api/reports':
            return 200, {'reports': [Store.report_record(row) for row in ordered]}
        data = reports.get(accession) if accession else (ordered[0] if ordered else None)
        if data is None or (version and data['document']['original_sha256'] != version):
            return 404, {'status': 'not_found'}
        return 200, read_model(data, '1000000' if unit == 'millions' else '100000000')


def response(start, status, body, mime='application/json', cache=False, head=False):
    if not isinstance(body, bytes):
        body = json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode()
    reasons = {200: 'OK', 400: 'Bad Request', 403: 'Forbidden', 404: 'Not Found',
               405: 'Method Not Allowed', 429: 'Too Many Requests'}
    headers = [('Content-Type', mime), ('Content-Length', str(len(body))),
               ('Cache-Control', 'public, max-age=60' if cache else 'no-store'),
               ('X-Robots-Tag', 'noindex, nofollow'), ('X-Content-Type-Options', 'nosniff'),
               ('Referrer-Policy', 'no-referrer'), ('Content-Security-Policy', CSP)]
    if status == 429:
        headers.append(('Retry-After', '2'))
    if status == 405:
        headers.append(('Allow', 'GET, HEAD'))
    start(f'{status} {reasons[status]}', headers)
    return [b'' if head else body]


class PublicWeb:
    def __init__(self, reader, hosts, *, trust_fly_proxy=False, limit=None):
        self.reader, self.hosts, self.trust_fly_proxy = reader, frozenset(hosts), trust_fly_proxy
        self.limit = limit or Limit()
        self.assets = {path: ((ROOT / file).read_bytes(), mime) for path, (file, mime) in ASSETS.items()}
        homepage, mime = self.assets['/']
        self.assets['/'] = (homepage.replace(b'<html lang="zh-CN">', b'<html lang="zh-CN" data-runtime="public">', 1), mime)

    def __call__(self, env, start):
        send = lambda status, body, **kw: response(start, status, body, head=env.get('REQUEST_METHOD') == 'HEAD', **kw)
        host = env.get('HTTP_HOST')
        if host not in self.hosts or env.get('HTTP_ORIGIN') not in (None, 'https://' + host):
            return send(403, {'status': 'access_denied'})
        path, method = env['PATH_INFO'], env['REQUEST_METHOD']
        if path == '/healthz' and method in ('GET', 'HEAD'):
            return send(200, {'status': 'ready'})
        if not self.limit.take(source_bucket(env, self.trust_fly_proxy)):
            return send(429, {'status': 'rate_limited'})
        if path not in self.assets and path not in QUERY_KEYS and path != '/healthz':
            return send(404, {'status': 'not_found'})
        if method not in ('GET', 'HEAD'):
            return send(405, {'status': 'read_only'})
        query = env.get('QUERY_STRING', '')
        if len(query) > 1200:
            return send(400, {'status': 'invalid_query'})
        if path in self.assets:
            body, mime = self.assets[path]
            return send(200, body, mime=mime, cache=path != '/')
        try:
            raw = parse_qs(query, keep_blank_values=True, max_num_fields=4, errors='strict')
        except (ValueError, UnicodeError):
            return send(400, {'status': 'invalid_query'})
        if set(raw) - QUERY_KEYS[path] or any(len(v) != 1 for v in raw.values()):
            return send(400, {'status': 'invalid_query'})
        if 'q' in raw:
            if len(raw['q'][0]) > 100:
                return send(400, {'status': 'invalid_query'})
            raw['q'][0] = normalize(raw['q'][0])
        params = tuple(sorted((key, value[0]) for key, value in raw.items()))
        status, data = self.reader.output(path, params)
        return send(status, data, cache=(status == 200 and path != '/api/search'))


def create_app():
    directory = Path(os.environ['HIWD_PUBLIC_DATA'])
    artifact = Path(os.environ['HIWD_PUBLICATION'])
    flags = os.environ.get('HIWD_FLY_PROXY', '0')
    if flags not in ('0', '1'):
        raise ValueError('invalid Fly proxy setting')
    if flags == '1':
        mounts = Path('/proc/self/mountinfo').read_text().splitlines()
        if not any(line.split()[4] == str(directory) for line in mounts):
            raise RuntimeError('a persistent volume is required')
    hosts = os.environ['HIWD_PUBLIC_HOSTS'].split(',')
    if not all(re.fullmatch(r'(?:[a-z0-9-]+\.)+[a-z0-9-]+|127\.0\.0\.1:\d{2,5}', h) for h in hosts):
        raise ValueError('invalid public host list')
    blob = artifact.read_bytes()
    store = Store(directory / ('published-' + sha256(blob).hexdigest() + '.sqlite'))
    return PublicWeb(Reader(json.loads(blob), store), hosts, trust_fly_proxy=flags == '1')
