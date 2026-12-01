from copy import deepcopy
from pathlib import Path
import tomllib
import unittest

from deployment.check_release_resources import HOSTS, MACHINE, VOLUME, validate
from hiwd_company.public_web import PublicWeb, Reader
from hiwd_company.publication import build
from hiwd_company.store import Store
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[2]


class PublicReleaseTests(unittest.TestCase):
    def test_release_changes_only_the_allowed_hosts_in_fly_config(self):
        original = tomllib.loads((ROOT / 'fly.toml').read_text())
        release = tomllib.loads((ROOT / 'fly.release.toml').read_text())
        self.assertEqual(set(release['env']['HIWD_PUBLIC_HOSTS'].split(',')), HOSTS)
        release['env']['HIWD_PUBLIC_HOSTS'] = original['env']['HIWD_PUBLIC_HOSTS']
        self.assertEqual(release, original)
        self.assertTrue(release['http_service']['auto_start_machines'])
        self.assertEqual(release['http_service']['min_machines_running'], 0)

    def test_deployed_host_config_allows_reader_but_rejects_admin_and_foreign_origin(self):
        config = tomllib.loads((ROOT / 'fly.release.toml').read_text())
        with TemporaryDirectory() as directory:
            app = PublicWeb(Reader(build(), Store(Path(directory) / 'public.sqlite')),
                            config['env']['HIWD_PUBLIC_HOSTS'].split(','))
            for host in HOSTS:
                for path, origin, expected in (
                    ('/api/reader', 'https://' + host, 200),
                    ('/api/research', 'https://' + host, 404),
                    ('/admin', 'https://' + host, 404),
                    ('/api/reader', 'https://foreign.invalid', 403),
                ):
                    status = []
                    b''.join(app({'PATH_INFO': path, 'REQUEST_METHOD': 'GET', 'QUERY_STRING': '',
                                 'HTTP_HOST': host, 'HTTP_ORIGIN': origin, 'REMOTE_ADDR': '192.0.2.1'},
                                lambda code, headers: status.append(int(code.split()[0]))))
                    self.assertEqual(status, [expected], (host, path, origin))

    def inventory(self):
        return [{'id': MACHINE, 'region': 'nrt', 'state': 'stopped', 'config': {
            'guest': {'cpu_kind': 'shared', 'cpus': 1, 'memory_mb': 1024},
            'mounts': [{'volume': VOLUME, 'path': '/data', 'size_gb': 2, 'encrypted': True}],
            'env': {'HIWD_SEC_MAINTENANCE': '0', 'HIWD_PUBLIC_RESEARCH_ENABLED': '0',
                    'HIWD_PUBLIC_HOSTS': ','.join(sorted(HOSTS))},
            'services': [{'autostop': True, 'autostart': True, 'min_machines_running': 0,
                          'internal_port': 8080, 'ports': [{'port': 80}, {'port': 443}]}],
        }}]

    def test_resource_guard_accepts_closed_original_and_published_instance(self):
        original = self.inventory()
        original[0]['config']['services'] = []
        validate(original)
        validate(self.inventory(), published=True)

    def test_resource_guard_blocks_replacement_expansion_sec_and_always_on(self):
        changes = [
            lambda m: m.append(deepcopy(m[0])),
            lambda m: m.clear(),
            lambda m: m[0].update(id='different'),
            lambda m: m[0].update(region='sin'),
            lambda m: m[0]['config']['guest'].update(memory_mb=2048),
            lambda m: m[0]['config']['mounts'][0].update(volume='vol_other'),
            lambda m: m[0]['config']['mounts'][0].update(size_gb=3),
            lambda m: m[0]['config']['env'].update(HIWD_SEC_MAINTENANCE='1'),
            lambda m: m[0]['config']['env'].update(HIWD_PUBLIC_RESEARCH_ENABLED='1'),
            lambda m: m[0]['config']['services'][0].update(min_machines_running=1),
            lambda m: m[0]['config']['services'][0].update(autostart=False),
        ]
        for change in changes:
            with self.subTest(change=change):
                inventory = self.inventory()
                change(inventory)
                with self.assertRaises(ValueError):
                    validate(inventory, published=True)

    def test_release_uncordons_the_guarded_machine_before_public_health_check(self):
        workflow = (ROOT / '.github/workflows/deploy-public-release.yml').read_text()
        resource_guard = workflow.index('python deployment/check_release_resources.py /tmp/company-machines.json --published')
        uncordon = workflow.index('flyctl machine uncordon 891165dc674048 --app hiwd-company-alpha')
        public_check = workflow.index('python deployment/verify_public_release.py /tmp/company-ips.json')
        self.assertLess(resource_guard, uncordon)
        self.assertLess(uncordon, public_check)

    def test_public_research_release_requires_matching_mode_and_keeps_maintenance_off(self):
        inventory = self.inventory()
        validate(inventory, research_mode='either')
        with self.assertRaisesRegex(ValueError, 'match'):
            validate(inventory, published=True, research_mode='1')
        inventory[0]['config']['env']['HIWD_PUBLIC_RESEARCH_ENABLED'] = '1'
        validate(inventory, research_mode='either')  # Preflight for a rollback to SEC-off.
        validate(inventory, published=True, research_mode='1')
        validate(inventory, published=True, research_mode='1', research_authorization='single')
        with self.assertRaisesRegex(ValueError, 'authorization mode'):
            validate(inventory, published=True, research_mode='1', research_authorization='continuous')
        inventory[0]['config']['env']['HIWD_PUBLIC_SEC_RESEARCH_MODE'] = 'continuous'
        validate(inventory, published=True, research_mode='1', research_authorization='continuous')
        with self.assertRaisesRegex(ValueError, 'exact SEC'):
            validate(inventory, published=True, research_mode='either')
        inventory[0]['config']['env']['HIWD_SEC_MAINTENANCE'] = '1'
        with self.assertRaisesRegex(ValueError, 'maintenance'):
            validate(inventory, published=True, research_mode='1')
