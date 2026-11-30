import socket
import unittest
from urllib.error import URLError

from deployment.verify_public_release import HOST, verify


def record(address):
    return (socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, 443))


class PublicReleaseVerificationTests(unittest.TestCase):
    def test_waits_for_dns_and_https_then_succeeds(self):
        clocks = iter([0, 0, 10, 10, 20])
        dns = iter([socket.gaierror('negative cache'), [record('66.241.124.40')]])
        opened = []
        pauses = []

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return None

        def resolve(*args, **kwargs):
            value = next(dns)
            if isinstance(value, Exception):
                raise value
            return value

        def open_url(url, timeout):
            opened.append((url, timeout))
            return Response()

        verify({'66.241.124.40'}, timeout=300, interval=10, resolve=resolve,
               open_url=open_url, clock=lambda: next(clocks), pause=pauses.append,
               log=lambda _: None)
        self.assertEqual(pauses, [10])
        self.assertEqual(opened, [(f'https://{HOST}/healthz', 10)])

    def test_stale_dns_is_retried_without_https_request(self):
        clocks = iter([0, 0, 5, 5])
        pauses = []
        attempts = []

        def resolve(*args, **kwargs):
            attempts.append(True)
            return [record('66.241.124.99')]

        def open_url(*args, **kwargs):
            self.fail('Do not send HTTPS to a stale/non-Company IP')

        with self.assertRaisesRegex(RuntimeError, 'within 5s'):
            verify({'66.241.124.40'}, timeout=5, interval=5, resolve=resolve,
                   open_url=open_url, clock=lambda: next(clocks), pause=pauses.append,
                   log=lambda _: None)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(pauses, [5])

    def test_https_error_is_retried_until_bounded_deadline(self):
        clocks = iter([0, 0, 5, 5])
        requests = []

        def open_url(url, timeout):
            requests.append(url)
            raise URLError('certificate/transport not ready')

        with self.assertRaisesRegex(RuntimeError, 'certificate/transport not ready'):
            verify({'66.241.124.40'}, timeout=5, interval=5,
                   resolve=lambda *args, **kwargs: [record('66.241.124.40')],
                   open_url=open_url, clock=lambda: next(clocks), pause=lambda _: None,
                   log=lambda _: None)
        self.assertEqual(requests, [f'https://{HOST}/healthz'] * 2)


if __name__ == '__main__':
    unittest.main()
