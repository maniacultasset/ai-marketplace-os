"""The add-only rule on the category pack lock (W3C-13), run by `make contracts`.

Usage: scripts/ci/pack_lock_check.py <base-ref>

`app.services.category_pack_index.load_index` checks the pack files against the lock, so it only
catches a change made to one side. This check compares the working tree's lock with
<base-ref>'s copy: every released version in the base lock must still be there with the same
digest. New entries are fine. A base without the lock (the PR that first adds it) is a logged
pass; a base ref that does not resolve is an error, never a skip. The lock's own format is
checked by `load_index` (tests/unit/test_category_pack_lock.py). Stdlib only.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

LOCK = "apps/api/app/core/data/category_packs/category_packs.lock.json"


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=False)


def _packs(text: str, where: str) -> dict[str, str]:
    try:
        data = json.loads(text)
        packs = data["packs"]
    except (ValueError, TypeError, KeyError):
        packs = None
    if not isinstance(packs, dict) or not all(isinstance(v, str) for v in packs.values()):
        raise SystemExit(f"pack lock: {where} is not a pack lock")
    return packs


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: pack_lock_check.py <base-ref>", file=sys.stderr)
        return 2
    base_ref = argv[0]
    if _git("rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}").returncode != 0:
        print(
            f"pack lock: base ref {base_ref} not found (fetch it, or set CONTRACTS_BASE_REF)",
            file=sys.stderr,
        )
        return 1
    shown = _git("show", f"{base_ref}:{LOCK}")
    if shown.returncode != 0:
        print("pack lock: base has no pack lock, skipped")
        return 0
    try:
        base = _packs(shown.stdout, f"{base_ref}:{LOCK}")
        head_path = Path(LOCK)
        if not head_path.is_file():
            print(f"pack lock: {LOCK} was removed", file=sys.stderr)
            return 1
        head = _packs(head_path.read_text(encoding="utf-8"), LOCK)
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 1
    removed = sorted(set(base) - set(head))
    changed = sorted(name for name in set(base) & set(head) if base[name] != head[name])
    if removed:
        print(
            f"pack lock: released versions were removed from the lock: {removed}", file=sys.stderr
        )
    if changed:
        print(f"pack lock: released versions changed digest: {changed}", file=sys.stderr)
    if removed or changed:
        print("pack lock: a released version never changes; add a new version", file=sys.stderr)
        return 1
    print(
        f"pack lock: add-only against {base_ref} ({len(base)} released, {len(head) - len(base)} new)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
