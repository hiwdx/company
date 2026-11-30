import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from textwrap import dedent
import unittest


ROOT = Path(__file__).resolve().parents[2]


class StopFlyAlphaTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('jq'), 'shutdown script requires jq')
    def test_headless_update_applies_json_to_the_stopped_company_machine(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            flyctl = root / 'flyctl'
            flyctl.write_text(dedent('''\
                #!/usr/bin/env python3
                import json
                from pathlib import Path
                import sys

                args = sys.argv[1:]
                assert args[0] == 'machine'
                assert args[args.index('--app') + 1] == 'hiwd-company-alpha'
                action = args[1]
                state = Path('applied.json')
                config = {'image': 'registry.fly.io/hiwd-company-alpha:fixture',
                          'mounts': [{'path': '/data', 'volume': 'vol_fixture'}],
                          'services': [{'internal_port': 8080}]}
                if action == 'list':
                    print(json.dumps([{'id': 'abcdef', 'region': 'nrt', 'state': 'stopped'}]))
                else:
                    assert args[2] == 'abcdef'
                    if action == 'status':
                        print(state.read_text() if state.exists() else json.dumps(config))
                    elif action == 'update':
                        path = Path(args[args.index('--machine-config') + 1])
                        assert path.suffix == '.json' and '--yes' in args and '--skip-start' in args
                        updated = json.loads(path.read_text())
                        assert updated == {**config, 'services': []}
                        state.write_text(json.dumps(updated))
                    else:
                        assert action == 'cordon'
                '''))
            flyctl.chmod(0o700)
            run = subprocess.run(
                ['sh', ROOT / 'deployment/stop-fly-alpha.sh'],
                cwd=root,
                env={**os.environ, 'PATH': str(root) + os.pathsep + os.environ['PATH']},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertIn('is stopped and has no public services', run.stdout)
