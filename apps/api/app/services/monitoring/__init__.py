"""Continuous monitoring (v2-4; V2-W2 design 5, 6.4): pure rules over stored rows.

- `gate.monitoring_gate(tenant_id, settings)`: the one gate every caller asks (scheduler, pass,
  routes, score-drop hook): on only when `MONITORING_ENABLED` **and** `LISTING_HEALTH_ENABLED`
  are on for the tenant, each read through `v2_feature_on`.
- `compare`: `compare_snapshots()` over `field_digests` (NULL is unknown, never changed),
  `CONTENT_PATHS` by exclusion, new marketplace errors by `(raw_code, field_hint)`.
- `events`: event kinds, severities, the `MONITOR_*` constants and the pure `classify`.
- `inbox`: the open / dedupe / close plan of `monitor` Inbox rows (closes need a fresh row).
- `rescore`: the rescan selection and the scan-budget headroom.
- `score_drop`: the score-drop open and close rules.
- `lifecycle`: the derived `open | acknowledged | resolved | dismissed` of an alert.

Nothing here imports an adapter, a worker or the pipeline (`.importlinter` `monitoring-pure`).
"""
