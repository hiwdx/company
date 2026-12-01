"""Fail closed if a release would target anything but the approved Company resources."""
import argparse
import json
from pathlib import Path


MACHINE = '891165dc674048'
VOLUME = 'vol_40oyy26ggn7zlon4'
HOSTS = {'company.hiwd.com', 'hiwd-company-alpha.fly.dev'}


def validate(inventory, published=False, research_mode='0', research_authorization=None):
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
    require(config['env'].get('HIWD_SEC_MAINTENANCE') == '0', 'Operator SEC maintenance must remain disabled')
    require(research_mode in ('0', '1', 'either') and (not published or research_mode != 'either'),
            'Published resource verification requires an exact SEC research mode')
    allowed_modes = {'0', '1'} if research_mode == 'either' else {research_mode}
    require(config['env'].get('HIWD_PUBLIC_RESEARCH_ENABLED', '0') in allowed_modes,
            'The public SEC research setting does not match the approved release')
    if research_mode == '1' and research_authorization is not None:
        require(config['env'].get('HIWD_PUBLIC_SEC_RESEARCH_MODE', 'single') == research_authorization,
                'The SEC authorization mode does not match the approved release')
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('inventory', type=Path)
    parser.add_argument('--published', action='store_true')
    parser.add_argument('--research-mode', choices=('0', '1', 'either'), default='0')
    parser.add_argument('--research-authorization', choices=('single', 'continuous'))
    args = parser.parse_args()
    validate(json.loads(args.inventory.read_text()), published=args.published, research_mode=args.research_mode,
             research_authorization=args.research_authorization)
    print('Approved Company Machine, size and original encrypted volume verified.')
