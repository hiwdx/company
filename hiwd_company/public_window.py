"""PO-authorized scope for a single public research task."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import re

from .domain import ACCESSION


def utc_timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z', value, re.ASCII):
        raise ValueError('research_window_requires_utc')
    return int(datetime.fromisoformat(value[:-1] + '+00:00').timestamp())


@dataclass(frozen=True)
class PublicWindow:
    authorization_id: str
    release_sha: str
    cik: str
    accession: str | None
    starts_at: int
    expires_at: int

    @classmethod
    def parse(cls, encoded, release_sha):
        config = json.loads(encoded)
        if not isinstance(config, dict) or set(config) != {
                'authorization_id', 'release_sha', 'cik', 'accession', 'starts_at', 'expires_at'}:
            raise ValueError('invalid_public_research_window')
        target = config['accession']
        if (not isinstance(config['authorization_id'], str)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', config['authorization_id'])
                or not isinstance(release_sha, str) or not re.fullmatch(r'[a-f0-9]{40}', release_sha)
                or config['release_sha'] != release_sha
                or not isinstance(config['cik'], str) or not re.fullmatch(r'[0-9]{10}', config['cik'])
                or (target is not None and (not isinstance(target, str) or not ACCESSION.fullmatch(target)))):
            raise ValueError('invalid_public_research_window_identity')
        start, end = utc_timestamp(config['starts_at']), utc_timestamp(config['expires_at'])
        if start >= end:
            raise ValueError('invalid_public_research_window_dates')
        return cls(config['authorization_id'], release_sha, config['cik'], target, start, end)

    def active_at(self, instant):
        return self.starts_at <= instant.timestamp() < self.expires_at

    def matches(self, cik, accession):
        return (cik, accession) == (self.cik, self.accession)

    def identity(self):
        return (self.authorization_id, self.release_sha, self.cik, self.accession, self.starts_at, self.expires_at)

    def seconds_left(self):
        return self.expires_at - datetime.now(timezone.utc).timestamp()
