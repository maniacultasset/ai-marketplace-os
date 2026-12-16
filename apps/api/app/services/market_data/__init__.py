"""v2-6 market data (keywords in Week 2; competitors and profit in later steps).

- `views`: the reads of a listing's keyword sets (the latest with its coverage map, and the
  history), each `stale` once the listing's current version moved on.
- `keywords`: the route transactions, and the apply of chosen terms through the V1 seller edit.

Nothing here reaches a marketplace, a worker or the AI pipeline (`.importlinter`
`market-data-pure`).
"""
