"""Copy the engine's released category packs into the backend, with their lock (W3C-13, Q16).

Usage: scripts/ci/vendor_category_packs.py --engine <checkout> --ref <commit sha> [--out <dir>] [--check]

The engine keeps its packs as Python data (`mkos_pipeline.health.knowledge.registry.RAW_PACKS`).
The backend reads `<category>.v<version>.json` files and `category_packs.lock.json`
(`app.services.category_pack_index`). This command makes the second from the first:

- it reads the packs of one commit (`git archive`), never the checkout's working files, so what is
  vendored is what `PIPELINE_REF` pins. The packs are evaluated in a child process that imports the
  registry alone, not the engine;
- only `released` packs are written, each validated by the backend's own `CategoryPack`;
- a released version never changes: a pack already in the lock must hold the same content (its file
  is left as it is), and a locked pack the commit does not carry is an error, because the engine
  would answer `no_data` for the version a scan names;
- everything is checked before the first write, and `load_index` reads the result back.

`--check` writes nothing and exits 1 when the folder is not what the commit would give.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from app.services.category_pack_index import (
    LOCK_NAME,
    LOCK_VERSION,
    PACKS_DIR,
    PackLockError,
    file_digest,
    load_index,
)
from app.services.category_packs import RELEASED
from mkos_schemas.marketplace_config import CategoryPack

KNOWLEDGE = "src/mkos_pipeline/health/knowledge"
SHA = re.compile(r"[0-9a-f]{40}")

# Run in a child: `mkos_pipeline` and `mkos_pipeline.health` are empty shells with a path, so only
# the pack modules and their registry run (the engine's own `__init__` needs its dependencies).
EXPORT = """
import json, sys, types
root = sys.argv[1]
for name in ("mkos_pipeline", "mkos_pipeline.health", "mkos_pipeline.health.knowledge"):
    shell = types.ModuleType(name)
    shell.__path__ = [root + "/" + name.replace(".", "/")]
    sys.modules[name] = shell
from mkos_pipeline.health.knowledge.registry import RAW_PACKS
json.dump([dict(pack) for pack in RAW_PACKS], sys.stdout)
"""


class VendorError(Exception):
    """The packs cannot be vendored (the message says why); nothing was written."""


def engine_packs(engine: Path, ref: str) -> list[dict[str, Any]]:
    """The raw packs the engine registers at commit `ref`."""
    if not SHA.fullmatch(ref):
        raise VendorError("--ref must be the full 40-character commit sha that PIPELINE_REF pins")
    archive = subprocess.run(
        ["git", "-C", str(engine), "archive", "--format=tar", ref, KNOWLEDGE], capture_output=True
    )
    if archive.returncode != 0:
        raise VendorError(f"{engine} has no {KNOWLEDGE} at {ref}: {_tail(archive.stderr)}")
    with tempfile.TemporaryDirectory() as folder:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            tar.extractall(folder, filter="data")
        child = subprocess.run(
            [sys.executable, "-I", "-B", "-c", EXPORT, f"{folder}/src"],
            capture_output=True,
            cwd=folder,
        )
    if child.returncode != 0:
        raise VendorError(f"the engine's packs at {ref} do not load: {_tail(child.stderr)}")
    packs: list[dict[str, Any]] = json.loads(child.stdout)
    return packs


def _tail(stderr: bytes) -> str:
    lines = stderr.decode("utf-8", "replace").strip().splitlines()
    return lines[-1] if lines else "no message"


def released_files(raw_packs: list[dict[str, Any]]) -> dict[str, bytes]:
    """File name -> bytes of every released pack. Only the fields the engine set are written, so
    a field the contract adds later does not change the bytes."""
    out: dict[str, bytes] = {}
    for raw in raw_packs:
        name = f"{raw.get('category')}.v{raw.get('version')}.json"
        try:
            pack = CategoryPack.model_validate_json(json.dumps(raw))
        except ValueError as exc:
            raise VendorError(f"{name} does not fit this backend's CategoryPack: {exc}") from None
        if pack.status != RELEASED:
            continue
        if name in out:
            raise VendorError(f"{name} is registered twice")
        body = pack.model_dump(mode="json", exclude_unset=True)
        out[name] = (json.dumps(body, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    return out


def _locked(out: Path) -> dict[str, str]:
    """The lock entries of `out`, whose files `load_index` has just checked against them."""
    path = out / LOCK_NAME
    packs: dict[str, str] = json.loads(path.read_text("utf-8"))["packs"] if path.is_file() else {}
    return packs


def plan(files: dict[str, bytes], out: Path) -> dict[str, bytes]:
    """The files to add to `out`; refuses a change or a removal of a locked version."""
    try:
        load_index(out)
    except PackLockError as exc:
        raise VendorError(f"{out} is already broken: {exc}") from None
    locked = _locked(out)
    gone = sorted(set(locked) - set(files))
    if gone:
        raise VendorError(f"the engine does not carry released versions the backend has: {gone}")
    for name in locked:
        stored = CategoryPack.model_validate_json((out / name).read_bytes())
        if stored != CategoryPack.model_validate_json(files[name]):
            raise VendorError(f"{name} changed after its release; the engine needs a new version")
    return {name: data for name, data in sorted(files.items()) if name not in locked}


def write(new: dict[str, bytes], out: Path) -> None:
    """`new` and its lock entries into `out`, read back through the loader."""
    out.mkdir(parents=True, exist_ok=True)
    lock = {**_locked(out), **{name: file_digest(data) for name, data in new.items()}}
    for name, data in new.items():
        (out / name).write_bytes(data)
    body = {"version": LOCK_VERSION, "packs": dict(sorted(lock.items()))}
    (out / LOCK_NAME).write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    load_index(out)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Vendor the engine's released category packs.")
    parser.add_argument("--engine", type=Path, required=True, help="a checkout of the engine")
    parser.add_argument("--ref", required=True, help="the commit sha PIPELINE_REF pins")
    parser.add_argument("--out", type=Path, default=PACKS_DIR)
    parser.add_argument(
        "--check", action="store_true", help="write nothing; exit 1 on a difference"
    )
    args = parser.parse_args(argv)
    try:
        files = released_files(engine_packs(args.engine, args.ref))
        new = plan(files, args.out)
    except VendorError as exc:
        print(f"category packs: {exc}", file=sys.stderr)
        return 1
    if args.check:
        if new:
            print(f"category packs: not vendored from {args.ref}: {sorted(new)}", file=sys.stderr)
            return 1
        print(f"category packs: {len(files)} released, same as the engine at {args.ref}")
        return 0
    if new:
        write(new, args.out)
    print(f"category packs: {len(new)} added, {len(files) - len(new)} kept, from {args.ref}")
    for name in sorted(new):
        print(f"  {name} {file_digest(new[name])}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
