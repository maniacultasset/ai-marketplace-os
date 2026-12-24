# PTD refresh (Amazon Product Type Definitions)

DW2 (T53). Staff run these from the migrate job's image (`APP_ROLE=migrate` or `shell`), never
from the api or the worker: those refuse to boot with `AMAZON_PLATFORM_REFRESH_TOKEN` set outside
local. The fetch uses the platform-owned SP-API authorization, or (ADR-0033, `--via-tenant`) the
stored connection of an allow-listed tenant. Output names the product type, version and digest
prefix only.

## Refresh, check, promote

1. Fetch and store: `python -m app.cli templates refresh --product-type KURTA --staff-email
   <you> --reason "<why>"`. Needs `AMAZON_CLIENT_ID`, `AMAZON_CLIENT_SECRET`,
   `AMAZON_PLATFORM_REFRESH_TOKEN` and `ALEMBIC_DATABASE_URL`. The first version of a product
   type goes in current (`stored_current`); the same schema again is `unchanged`; a changed one is
   `stored`, not current. `--stage` stores even a first version as not current; use it for every
   first load (see "First load of a product type").
2. Check the believed wire names: `python -m app.cli templates diff --product-type KURTA` (the
   stored current definition, read-only on `DATABASE_URL`). Exit 0 no drift, 1 drift (one line
   each), 2 missing `--from-file`, 3 could not compare.
3. Promote a stored version after review: `python -m app.cli templates promote-definition
   --product-type KURTA --version <v> [--digest <prefix from step 1>] --staff-email <you> --reason
   "<why>"`. Exit 4 when no single row matches (add `--digest`).

From then on a preview and a first publish of an Amazon KURTA listing are checked against the
current definition; an update publish is not blocked by it.

`--dry-run [--save-schema PATH]` fetches without a database and saves the verified schema to a new
0600 file, for `templates diff --from-file PATH`.

## In production (deploy toolkit)

1. Once: authorise the Kuinn app on the company's own seller account (Solution Provider Portal ->
   the app -> Authorize, a self-authorization) and add the refresh token it shows as
   `AMAZON_PLATFORM_REFRESH_TOKEN` with the `read -s` command `templates` prints. Never paste it
   in a chat or a file.
2. `scripts/deploy/gcp/deploy.sh prod templates refresh --product-type KURTA --staff-email <you>
   --reason "<why>" --stage`, then steps 2 to 6 of "First load of a product type". Without
   `--stage` a first version takes effect at once. The job `aimos-ptd` is the only place the
   platform token is mounted.

## Through the owner's seller connection (ADR-0033)

While `AMAZON_PLATFORM_REFRESH_TOKEN` is empty, fetch through an allow-listed tenant's stored
Amazon connection instead: add `--via-tenant SLUG` to `templates refresh`. SLUG must be on
`AMAZON_PTD_TENANT_SLUGS` (`prod.env`: `test`, the owner's own brand; blank refuses every tenant),
the staff email must be an active platform admin, and the tenant must be in trial or active with
exactly one Amazon account, `active` with a stored token. Only `getDefinitionsProductType` and the schema download are sent (GET only), the
account row is not changed, and the audit rows name the staff email and `(via tenant SLUG)`. The
platform token is never read, mounted or asked for.

Locally (needs `DATABASE_URL`, `ALEMBIC_DATABASE_URL`, the Amazon app and the token key):
`python -m app.cli templates refresh --product-type SHIRT --staff-email <platform admin> --reason
"<why>" --via-tenant test [--dry-run [--save-schema shirt.json]]`. `--dry-run` stores nothing but
still checks the platform admin, so it needs `ALEMBIC_DATABASE_URL` too.

In production it runs as `scripts/deploy/gcp/deploy.sh prod templates refresh ... --via-tenant test`,
one job run per product type (job and identity `aimos-ptd-tenant`; it never gets the platform token,
and `aimos-ptd` never gets the token key). The steps are in "First load of a product type".

The first run creates the identity `aimos-ptd-tenant` and its grants seconds before the job
starts. If that first run fails with `the stored Amazon token did not open` or a secret-mount
error, wait 1-2 minutes for the new access to take effect and run it again; a later run failing
that way is a real fault (the token key or the connection), not propagation.

`deploy.sh` cannot pass the CLI's own `--dry-run` (its `--dry-run` only prints the gcloud
commands), and a `--save-schema` file in a Cloud Run job is lost when the job ends: use those
locally.

| exit | meaning |
|---|---|
| 0 | fetched (dry run), stored, stored_current or unchanged |
| 1 | a missing setting, the token did not open or refresh, an Amazon or database failure |
| 3 | refused: SLUG not on `AMAZON_PTD_TENANT_SLUGS`, not an active platform admin, the tenant suspended or offboarded, or not exactly one active Amazon account with a stored token |
| 4 | no such tenant |

## First load of a product type (stage, align, fix, promote)

A current definition takes effect at once, for every brand:

- SHIRT, KURTA and LAMP (`send: unguarded` in `category_registry.json`): previews and first
  publishes start to be checked against it, so a required name we do not feed can block listings
  that go out today.
- PANTS, SHORTS and SKIRT (`send: cleared`): check and publish to Amazon open. No registry change
  is needed after that, and none stands in between.

So store it staged, align and check it, fix the templates, and only then promote it. None of these
steps publishes anything.

Open before the first run:

| what | who | state |
|---|---|---|
| The email of an active platform admin, for `--staff-email` (Q20) | owner | open |
| Creating the job and identity `aimos-ptd-read` in production (Q21); the first `align`, `check` or `diff` run, or the first `categories requests` or `ops` report, creates both. The yes covers all of them: the definitions, the category request list, the release counts and the AI cost report of every brand by slug and SKU | owner | open |
| A value for the `AMAZON_PLATFORM_REFRESH_TOKEN` secret: `deploy.sh` asks for it on every `promote-definition`, so while it is empty a staged version cannot be promoted that way | owner | open |
| The go for each `promote-definition` of PANTS, SHORTS and SKIRT, as it opens Amazon for every brand | owner | open |

Run every command in your own terminal, from the repo root.

1. **Stage**, once per type (SHIRT, KURTA, PANTS, SHORTS, SKIRT):

   ```
   scripts/deploy/gcp/deploy.sh prod templates refresh --product-type SHIRT --staff-email <platform admin> --reason "first load" --via-tenant test --stage
   ```

   The job log prints `templates refresh: stored <TYPE> version <v> digest <prefix> ...`. Note both
   values. If it prints `stored_current`, `--stage` was left out and the definition is already in
   effect. Until a type is promoted, keep `--stage` on every refresh of it: without it, a changed
   definition goes in current.
2. **Align and check** that version. `align` looks at the names the definition requires, `check` at
   the names and allowed values we send and at the browse nodes the definition lists:

   ```
   scripts/deploy/gcp/deploy.sh prod templates align --product-type SHIRT --version <v> --digest <prefix>
   scripts/deploy/gcp/deploy.sh prod templates check --product-type SHIRT --version <v> --digest <prefix> --list-browse-nodes
   ```

   Without `--version` both read the current definition, and a staged first version is not current
   (exit 3). The templates compared are the ones in the image: `HEAD`'s, or `--sha`'s. The job log
   of `align` has one line per category template, with its drift under it:

   ```
   jeans -> PANTS: 4 required, 2 drift(s)
     seller_optional finish_type
     unfed item_type_keyword (only under a condition)
   ```

   | class | meaning | drift |
   |---|---|---|
   | `seller_field` | a field the template requires | no |
   | `derived` | on every listing whatever the template (title, bullets, description, main photo, brand, model and part number), or the template's browse node | no |
   | `seller_fixable` | a seller fact the check asks for before anything is sent (price, manufacturer, country, gender for apparel) | no |
   | `seller_optional` | sent only when the listing has it, so it can be blank: an optional or conditional field, the package size and weight, the sizes and measurements, keywords, extra photos, the variation names, and the barcode or its exemption (one of the two is sent) | yes |
   | `unfed` | nothing here sends it | yes |

   Only drift is listed. A name marked `(only under a condition)` is required by one branch of the
   definition: read the condition first, as it may never apply to our listings. The drift lines of
   `check` name an attribute the definition does not declare or a value it does not allow.

   | exit | meaning |
   |---|---|
   | 0 | no drift |
   | 1 | drift |
   | 3 | could not compare: nothing stored, no template of the type, no required name (`align`), a failure |
   | 4 | the version is stored with more than one digest: add `--digest` |

   Any exit but 0 ends the job as failed and `deploy.sh` prints `job aimos-ptd-read failed`. That is
   expected on drift: read the job log with the command it prints.
3. **Fix** each drift that applies and release it. `unfed`, and a template field that is optional:
   a new template version (feed the name, or make the field required). Any other `seller_optional`
   name is already sent when the seller gives it, so do not add a template field: decide whether
   every listing of the type must have it, and if so ask for it before the promote. A name or
   value from `check`: correct the template, or the name in `app/adapters/amazon/constants.py`.
   Align and check again with the released image until what is left is understood.
4. **Promote**, only after step 3 is live. For PANTS, SHORTS and SKIRT this opens Amazon for every
   brand (recorded in `category_support.py`: no bottomwear publish guard), so it waits for the
   owner's go:

   ```
   scripts/deploy/gcp/deploy.sh prod templates promote-definition --product-type SHIRT --version <v> --digest <prefix> --staff-email <platform admin> --reason "aligned"
   ```

   Then run `scripts/deploy/gcp/deploy.sh prod templates check --product-type SHIRT`: it should give
   the result of step 2 for the version now in effect. `amazon-check` (read-only) should
   show the type as `in sync with the stored definition`.
5. **Dry run** one `KTEST-` listing of the type with `amazon-preview`, run by the owner as
   `AMAZON-PREVIEW-ONEOFF.md` says. It saves nothing on Amazon. Use test SKUs only, never a real
   listing, and never publish as part of this runbook. A `cleared` type is refused here until its
   definition is current, so the dry run comes right after the promote, not before it. No
   registry change follows.
6. **Update the support cells** when a bottomwear definition is current: the step is in
   `V2-RELEASE.md` ("Not in R-W4").

`deploy.sh prod templates align | check | diff` run in the job `aimos-ptd-read` under its own
identity, which reads `DATABASE_URL` and nothing else: no Amazon secret, no token key and no
migrator URL. They send nothing to Amazon and change no row. If the very first run fails on a secret
mount, wait 1-2 minutes for the new access to take effect and run it again.

## DW2-S (sandbox) and DW2-P (production)

- DW2-S: `scripts/smoke/amazon_ptd_sandbox.sh` (manual, never CI) fetches KURTA from the sandbox
  as a dry run, diffs it and scans the output for secrets. Afterwards narrow
  `AMAZON_PTD_LINK_HOSTS` from `.amazonaws.com` to the exact schema host it used.
- DW2-P (trigger: SP-API production app approval): follow "First load of a product type" in
  production for KURTA, SHIRT and LAMP. Its step 3 corrects the believed names in
  `app/adapters/amazon/constants.py` and the seed templates (through a new template version)
  before the promote; confirm the shape of `item_dimensions` there too.

## Check every category template (client feedback item 5)

`python -m app.cli templates check [--product-type T [--version V [--digest PREFIX]]]
[--list-browse-nodes]` (read-only, on `DATABASE_URL`) checks each Amazon category template against
the stored current definition of its own product type (or the stored version `V`, current or not),
and prints one line per template:

```
ethnic_wear_kurta_sets -> KURTA: definition <version>, 0 drift(s); browse node not set
home_decor_lamps -> LAMP: no stored definition for LAMP, not checked; browse node not set
tshirts -> SHIRT: no stored definition for SHIRT, not checked; browse node not set
templates check: 3 template(s), 1 checked, 2 without a stored definition, 0 drift(s), 3 without a browse node
```

Exit 0: all checked, no drift. Exit 1: drift (the drift lines are indented under the template).
Exit 3: a template was not checked because no definition is stored (follow "First load of a product
type"; a plain `templates refresh` would put it in effect at once), or the check could not run.
Exit 4: `V` is stored with more than one digest, add `--digest`. Without a stored
definition a preview or publish is not checked against Amazon's schema either (AC10, the
`ptd.missing` log line).

## Browse nodes

Each Amazon template's browse node is its `external_category_id`. When it is set (digits only),
every item of a listing in that category sends it as `recommended_browse_nodes`
(`[{value, marketplace_id}]`), and `templates diff` / `check` verify it against the stored
definition (declared, and in its enum when the definition lists one). When it is NULL nothing is
sent.

No Amazon.in (`A21TJRUUN4KGV`) node id is in the repo: the trimmed fixtures in
`tests/fixtures/amazon_ptd` are hand-written and carry none, and no real definition has been
stored yet. Every seeded template keeps NULL, and none is guessed:

| category | Amazon product type | browse node |
|---|---|---|
| `ethnic_wear_kurta_sets` | `KURTA` | needed |
| `tshirts` | `SHIRT` | needed |
| `home_decor_lamps` | `LAMP` | needed |

To fill them: store the real definitions staged ("First load of a product type"), run
`templates check --product-type T --version V --list-browse-nodes` to see the nodes each lists (or
read them in Seller Central's browse tree guide for amazon.in), then set `external_category_id` in
`app/db/seed_templates.py` as a new template version, regenerate
`app/db/seed_data/platform_templates.json`, and load it (`templates load`). `templates check`
should then print `browse node set` with 0 drift.
