"""Peak resident memory of one XLSX conversion, measured in a fresh interpreter (v2-2 T5; B15).

`ru_maxrss` is a high-water mark for the whole process, so a pytest worker that has already built
large fixtures cannot measure one conversion. `peak_rss(data)` writes the upload to a temporary
file, runs `xlsx_to_csv` on it in a new Python process, and returns the growth of that process's
peak RSS over its own baseline (the interpreter, the app modules and the upload already in
memory), plus the absolute peak and the outcome. `ru_maxrss` is bytes on macOS and KiB on Linux. On Linux the child resets its peak through
`/proc/self/clear_refs` and reads `VmHWM`, so the app's own import peak never masks the
conversion (it did on CI, where the growth read as 0).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

API_ROOT = Path(__file__).resolve().parents[2]  # apps/api: the child imports `app` from here
_CHILD = r"""
import gc, json, resource, sys
from pathlib import Path
from app.services.imports.csv_file import ImportFileError
from app.services.imports.xlsx_reader import xlsx_to_csv

scale = 1 if sys.platform == "darwin" else 1024
data = Path(sys.argv[1]).read_bytes()
sheet = sys.argv[2] or None
gc.collect()


def _proc(field):
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(field + ":"):
            return int(line.split()[1]) * 1024  # kB
    return None


linux_hwm = False
if sys.platform.startswith("linux"):
    try:  # reset the peak (VmHWM) so loading the app does not hide the conversion's own peak
        Path("/proc/self/clear_refs").write_text("5")
        linux_hwm = _proc("VmHWM") is not None
    except OSError:
        linux_hwm = False
before = _proc("VmRSS") if linux_hwm else resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale
try:
    xlsx_to_csv(data, sheet)
    outcome = "accepted"
except ImportFileError as error:
    outcome = error.report.errors[0].message
after = _proc("VmHWM") if linux_hwm else resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale
print(json.dumps({"baseline": before, "peak": after, "outcome": outcome}))
"""


@dataclass(frozen=True)
class Rss:
    growth: int  # peak RSS bytes above the baseline: what the conversion itself cost
    peak: int  # the absolute peak RSS bytes of the process
    outcome: str  # "accepted", or the refusal message


def peak_rss(data: bytes, sheet: str | None = None, timeout: float = 120) -> Rss:
    with tempfile.TemporaryDirectory() as folder:
        upload = Path(folder) / "upload.xlsx"
        upload.write_bytes(data)
        env = {**os.environ, "PYTHONPATH": str(API_ROOT)}
        done = subprocess.run(
            [sys.executable, "-c", _CHILD, str(upload), sheet or ""],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=str(API_ROOT),
            check=False,
        )
    if done.returncode != 0:
        raise AssertionError(f"the RSS probe failed: {done.stderr[-2000:]}")
    result = json.loads(done.stdout.strip().splitlines()[-1])
    return Rss(
        growth=result["peak"] - result["baseline"], peak=result["peak"], outcome=result["outcome"]
    )
