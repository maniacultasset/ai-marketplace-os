"""The three `api-tests` CI shards (S26; KNOWN-ISSUES §E "CI api-tests duration").

`make api-tests` runs shard 1, `make api-tests-integration` shard 2 and
`make api-tests-integration-2` shard 3, so each required job stays well inside its timeout. `API_TEST_SHARD` unset runs everything (a local full run).

Shard 1 holds every test outside the database-heavy folders (`unit`, `meta`, `adapters`, the
packages' tests, the top-level modules) plus the database-heavy files whose stable bucket is
below `SPLIT`; shards 2 and 3 hold the other database-heavy files, parted at `SPLIT_SECOND`. The bucket is a CRC-32 of the
file's repo-relative path, so a file never moves between runs or machines, a new file lands in
exactly one shard, and the shards are disjoint and complete by construction.
"""

from __future__ import annotations

import zlib
from pathlib import PurePosixPath
from typing import Final

SHARDS: Final = (1, 2, 3)
# Database-heavy folders, split between the shards by bucket.
SPLIT_DIRS: Final = ("apps/api/tests/integration/", "apps/api/tests/security/")
# The share (in percent) of the split folders' files that shard 1 also runs, beside the fast
# suites, and the bucket where shard 3 starts. With two shards at 50 each took 50 to 75 min.
SPLIT: Final = 18
SPLIT_SECOND: Final = 62


def bucket(relpath: str) -> int:
    """A stable 0..99 bucket for a repo-relative POSIX path."""
    return zlib.crc32(PurePosixPath(relpath).as_posix().encode("utf-8")) % 100


def shard_of(relpath: str) -> int:
    """The shard (1, 2 or 3) that runs the test file at `relpath` (repo-relative, POSIX)."""
    path = PurePosixPath(relpath).as_posix()
    if not path.startswith(SPLIT_DIRS):
        return 1
    if bucket(path) < SPLIT:
        return 1
    return 2 if bucket(path) < SPLIT_SECOND else 3


def parse(raw: str | None) -> int | None:
    """`API_TEST_SHARD` → 1, 2, 3 or None (unset or empty: every test). Anything else is refused."""
    if raw is None or raw.strip() == "":
        return None
    value = raw.strip()
    if value not in {str(s) for s in SHARDS}:
        raise ValueError(f"API_TEST_SHARD must be 1, 2 or 3, got {value!r}")
    return int(value)
