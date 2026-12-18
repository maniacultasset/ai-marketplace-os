"""The brand's AI spend view limits (W3 SPEND; `GET /analytics/ai-spend`, `AI_SPEND_VIEW_ENABLED`).

One place for the numbers the wire models, the repository reads and the service share, so the
three can never disagree. Plain constants: no settings, no I/O.

- `MAX_SPEND_DAYS`: the longest range the view reads, in UTC days (inclusive).
- `DEFAULT_SPEND_DAYS`: the range when the request names none, ending today.
- `SPEND_SKU_LIMIT`: how many SKUs `by_sku` lists by spend before the rest fold into one `other`
  line (owner question Q30, default 50). The untagged line (no SKU) is listed on its own and does
  not count toward the limit.
"""

from __future__ import annotations

from typing import Final

__all__ = ["DEFAULT_SPEND_DAYS", "MAX_SPEND_DAYS", "SPEND_SKU_LIMIT"]

MAX_SPEND_DAYS: Final = 31
DEFAULT_SPEND_DAYS: Final = 7
SPEND_SKU_LIMIT: Final = 50
