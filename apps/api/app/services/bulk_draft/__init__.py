"""Bulk draft (v2-2): one call drafts every product of an import, or a selection, on one or two
marketplaces, and keeps going after the page closes.

- `items`: the pure item rules (expand to styles, classify a listing, chunk).
- `request`: the two accepting routes' service (`imports_draft`, `listings_generate_batch`).
- `budget`: how many items the brand's and the platform's AI budget can still take.
- `driver`: the `bulk_import` job body that sends the items in chunks of 100.
- `read`: `batches_get`.
"""
