"""Fail closed if a release would target anything but the approved Company resources."""
import json
from pathlib import Path
import sys


MACHINE = '891165dc674048'
VOLUME = 'vol_40oyy26ggn7zlon4'
HOSTS = {'company.hiwd.com', 'hiwd-company-alpha.fly.dev'}


def validate(inventory, published=False):
    def require(ok, message):
        if not ok:
            raise ValueError(message)

    live = [m for m in inventory if m.get('state') != 'destroyed']
    require(len(live) == 1, 'Expected exactly one existing Company Machine')
    machine = live[0]
    require(machine['id'] == MACHINE and machine['region'] == 'nrt', 'Machine identity/region changed')
    require(machine['state'] in ('started', 'stopped'), 'Machine is not ready for release')
    config = machine['config']
    require(config['guest'] == {'cpu_kind': 'shared', 'cpus': 1, 'memory_mb': 1024}, 'Compute size changed')
    mounts = config.get('mounts', [])
    require(len(mounts) == 1, 'Expected the original single volume')
    mount = mounts[0]
    require(mount.get('volume') == VOLUME and mount.get('path') == '/data'
            and mount.get('size_gb') == 2 and mount.get('encrypted') is True, 'Volume identity/size changed')
    require(config['env'].get('HIWD_SEC_MAINTENANCE') == '0', 'SEC must remain disabled')
    require(config['env'].get('HIWD_PUBLIC_RESEARCH_ENABLED', '0') == '0',
            'Public SEC research requires a separate explicit release decision')
    if published:
        require(set(config['env'].get('HIWD_PUBLIC_HOSTS', '').split(',')) == HOSTS, 'Public hosts changed')
        services = config.get('services', [])
        require(len(services) == 1, 'Expected exactly one public service')
        service = services[0]
        require(service.get('autostop') is True and service.get('autostart') is True
                and service.get('min_machines_running') == 0, 'On-demand running mode changed')
        require(service.get('internal_port') == 8080
                and {p['port'] for p in service.get('ports', [])} == {80, 443}, 'Public ports changed')


if __name__ == '__main__':
    validate(json.loads(Path(sys.argv[1]).read_text()), published='--published' in sys.argv[2:])
    print('Approved Company Machine, size and original encrypted volume verified.')
