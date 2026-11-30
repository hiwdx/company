#!/bin/sh
set -eu
umask 077
awk '$5 == "/data" { seen=1 } END { exit !seen }' /proc/self/mountinfo
chown 10001:10001 /data
chmod 0700 /data
exec setpriv --reuid=10001 --regid=10001 --clear-groups --no-new-privs \
  python -m gunicorn --bind 0.0.0.0:8080 --workers 1 --threads 4 --worker-connections 12 \
  --backlog 24 --timeout 15 --graceful-timeout 10 --keep-alive 2 \
  --limit-request-line 2048 --limit-request-fields 32 --limit-request-field_size 4096 \
  --forwarded-allow-ips '' --log-level warning 'hiwd_company.public_web:create_app()'
