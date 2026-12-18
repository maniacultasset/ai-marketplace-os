# Error-map seed files: format and evidence rule

Week 3 task MKT-06. How a `marketplace_error_map` seed file is written, what each row must cite,
and how it is checked. The loader is `python -m app.cli errors load` (`apps/api/app/cli.py`); the
models are in `apps/api/app/db/platform_loads.py`.

## Files

| File | Marketplace | Loaded by |
|---|---|---|
| `apps/api/app/db/seed_data/error_map.amazon.json` | Amazon | the migrate job, every deploy |
| `apps/api/app/db/seed_data/error_map.flipkart.json` | Flipkart | the migrate job (`--marketplace flipkart`) |
| `apps/api/app/db/seed_data/error_map.fake.json` | the local fake marketplace (`FAKE-` codes) | local and e2e only |

A staged marketplace (Myntra, Meesho, Nykaa) has no file. Its rows would pass the shape check
but the load refuses them (below) until it has an adapter and a migration
(`docs/v2/STAGED-MARKETPLACES.md`).

## Row format

A file is a JSON list of rows. Every key below is checked by `ErrorMapShape`; unknown keys are
refused.

| Key | Required | Rule |
|---|---|---|
| `marketplace` | yes | a contract `Marketplace` value |
| `match_on` | yes | `code` (the marketplace's error code) or `category` (an issue category or a documented node) |
| `raw_value` | yes | 1-128 characters, no surrounding spaces |
| `version` | yes | 1 or more. A stored key with other content refuses the file: bump the version |
| `error_code`, `error_class`, `retry_class`, `severity` | yes | contract values |
| `auto_fixable`, `fix_action` | yes / no | `auto_fixable` is true exactly when `fix_action` is set |
| `field_hint` | no | a legal listing field path |
| `plain_text` | yes | at most 500 characters; only the placeholders `{value}`, `{field}`, `{marketplace}` |
| `seller_action` | no | at most 1,000 characters |
| `policy_ref` | see below | the evidence for the row |
| `enabled` | no | default true; the one field a reload may flip |

## Evidence rule (`policy_ref`)

Rows are copied from published documentation or from observed answers, never invented.

- **Copied from a public page:** `source` names the kind of page and ends in `-docs`
  (`sp-api-docs`, `amazon-seller-docs`, `public-integrator-docs`, `flipkart-api-docs`), `doc` is
  the page's https URL, and `observed` is false.
- **Observed in a real answer:** `observed` is true and `note` says where it was seen. Observed
  rows replace documented ones as a new version.
- **Integrator pages** (`public-integrator-docs`, used when the marketplace's own help needs a
  login) also carry a `note`.
- **Fake marketplace rows** (`raw_value` starting `FAKE-` or `FAKE_`) cite nothing.
- Staff-approved AI proposals are written by `errors proposals approve` with their own
  `policy_ref`, never by a seed file.

Extra keys in `policy_ref` (`kuinn_repair`, `handled_outside`, `also`) are allowed and read by
the code that needs them.

## Checks

- **Shape and evidence (test only):** `error_map_seed_problems(rows)` returns one line per
  problem (`row <i> (<marketplace>/<match_on>/<raw_value>): <problem>`), never echoing a value.
  `apps/api/tests/unit/test_error_map_seed_shape.py` runs it over every committed seed.
- **Load gate:** `ErrorMapIn` is the shape plus the adapter gate; `errors load` refuses a row
  whose marketplace has no adapter ("marketplace myntra has no adapter yet") before any write.

## Example row (illustrative, not a seed)

This row is an example of the format only. Its code, text and URL are placeholders, not a real
marketplace error, and it must never be copied into a seed file.

```json
{
  "marketplace": "myntra",
  "match_on": "code",
  "raw_value": "EXAMPLE-1",
  "version": 1,
  "error_code": "MISSING_ATTRIBUTE",
  "error_class": "missing_data",
  "retry_class": "user_action",
  "severity": "error",
  "auto_fixable": false,
  "plain_text": "{field} is required on {marketplace}.",
  "policy_ref": {"source": "myntra-api-docs", "doc": "https://example.com/doc", "observed": false}
}
```
