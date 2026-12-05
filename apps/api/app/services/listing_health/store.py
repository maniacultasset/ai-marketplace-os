"""Store a scan's outcome (v2-3 T11, T17; AC4, AC6; B5; D11, CD6).

- `input_digest(request)`: sha256 of the request's canonical JSON (sorted keys, no whitespace)
  without `request_id`, so a re-scan of an unchanged target with unchanged definitions gives the
  same digest and reuses the stored scan for `DIGEST_REUSE_S` (D11: the ref ids are included, so
  reuse hits only a re-scan of the same target).
"""

from __future__ import annotations

import hashlib
import json
from typing import Final

from mkos_schemas.health import EvaluateRequest

__all__ = ["DIGEST_REUSE_S", "input_digest"]

DIGEST_REUSE_S: Final = 86_400


def input_digest(request: EvaluateRequest) -> bytes:
    """32 bytes: the sha256 of the request without its `request_id` (module docstring)."""
    body = request.model_dump(mode="json", exclude={"request_id"})
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).digest()
