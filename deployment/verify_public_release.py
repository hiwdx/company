"""Verify that DNS points at this Fly app and its HTTPS health check is valid."""
import json
from pathlib import Path
import socket
import sys
import time
from urllib.request import urlopen


HOST = 'company.hiwd.com'


def verify(expected_ips, timeout=300, interval=10, resolve=socket.getaddrinfo,
           open_url=urlopen, clock=time.monotonic, pause=time.sleep, log=print):
    deadline = clock() + timeout
    attempt = 0
    last_error = 'DNS has not resolved to a current Company IP'
    while True:
        attempt += 1
        try:
            resolved = {record[4][0].split('%')[0] for record in resolve(HOST, 443,
                         type=socket.SOCK_STREAM)}
            matches = resolved & expected_ips
            if not matches:
                last_error = f'DNS resolved to {sorted(resolved)}, expected one of {sorted(expected_ips)}'
            else:
                with open_url(f'https://{HOST}/healthz', timeout=10) as response:
                    if response.status == 200:
                        log(f'HTTPS health check passed on attempt {attempt}; resolved IPs: {sorted(matches)}')
                        return
                    last_error = f'HTTPS health check returned HTTP {response.status}'
        except Exception as error:
            last_error = f'{type(error).__name__}: {error}'

        remaining = deadline - clock()
        if remaining <= 0:
            raise RuntimeError(f'{HOST} did not pass DNS and verified HTTPS within {timeout}s: {last_error}')
        log(f'Waiting for DNS/HTTPS propagation ({attempt}; {int(remaining)}s left): {last_error}')
        pause(min(interval, remaining))


def current_public_ips(path):
    inventory = json.loads(Path(path).read_text())
    return {record['Address'] for record in inventory
            if record.get('Type') in {'shared_v4', 'v6'}}


if __name__ == '__main__':
    addresses = current_public_ips(sys.argv[1])
    if not addresses:
        raise SystemExit('Company has no shared public IPv4 or standard IPv6 address')
    verify(addresses)
