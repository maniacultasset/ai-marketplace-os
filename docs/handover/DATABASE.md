# Database architecture (handover)

This page explains how the AI Marketplace OS backend stores its data. It is written for the
frontend team and the AI team, who call the API but do not work in this codebase.

You never connect to the database yourself. Everything goes through the HTTP API under
`/api/v1` (local `http://localhost:8000`, staging `https://api.staging.<DOMAIN>`, production
`https://api.<DOMAIN>`). This page helps you understand what the API returns, why some requests
are refused, and which words mean what.

How this page is built:

- The first part (up to "Schema reference") is written by hand. It explains the ideas.
- The second part is **generated from the code** by `scripts/docs/gen_db_er.py`: every table,
  column, key, index, CHECK constraint, RLS policy and trigger. It cannot drift from the real
  schema. To refresh it, run `.venv/bin/python scripts/docs/gen_db_er.py` from the repo root.
  `--check` fails when the page is out of date.
- When this page and an older design document disagree, the code (and so this page) is right.
  `docs/architecture/DATABASE.md` is the original design proposal; parts of it describe plans
  that changed during the build.

## 1. Words we use

| Word | Meaning |
|---|---|
| **Tenant** | One brand (one seller business) using the product. Each tenant's data is kept apart from every other tenant's. Table `tenants`. |
| **User** and **membership** | A user is one person with one global login (`users`). A membership (`tenant_memberships`) gives that person a role in one tenant: `owner`, `operator`, `reviewer` or `admin`. One person can belong to several tenants. |
| **Product** | A seller item in the catalog (`products`). It holds the facts: title, category, price, tax, legal parties, identifiers, dimensions. |
| **Family / variant** | A product family is a **style** (the parent, with a `variation_theme` such as `size`, `color` or `size_color`) plus its **variants** (child products, each one size and/or colour, with `parent_product_id` set). A product with no family is **standalone**. Colourways (`product_colourways`) and the size x colour grid (`variant_matrix_cells`) describe which variants exist. |
| **Marketplace** | Amazon or Flipkart. The listing, account and publish columns allow exactly `amazon` and `flipkart`. The AI runs and a few V2 tables (snapshots, checks, capabilities, fee tables) also allow `myntra`, `meesho` and `nykaa`, which have no adapter yet. |
| **Marketplace account** | A tenant's connected seller account on a marketplace (`marketplace_accounts`). Its OAuth token is stored encrypted. |
| **Listing** | One product on one marketplace (`listings`). It has a workflow status (`created`, `generating`, `validated`, `needs_review`, `approved`, `publishing`, `published`, `blocked`, `failed`) and a marketplace-side state (`not_submitted`, `processing`, `live`, ...). |
| **Listing version** | An immutable snapshot of a listing's content (`listing_versions.content_json`). Every AI generation, regeneration and human edit makes a new version. The listing points at its `current`, `approved`, `published` and `live` versions. |
| **Listing item** | One sellable SKU inside a listing (`listing_items`): the standalone product, or the family parent and each child variant. |
| **Maker-checker** | The rule that the person who made a version (generated or edited it) cannot approve it. A different reviewer or owner must approve. The database enforces this, not only the API. |
| **Review decision** | One approve / reject / regenerate decision on an exact version (`review_decisions`). |
| **Submission** | One attempt to send an approved version to a marketplace (`listing_submissions`). At most 3 attempts per approved version. |
| **Job run** | One background job (`job_runs`): generate, publish, status sync, CSV import, image check, brand embed. The API answers `202` with a job id; you poll the job. |
| **Issue** | A problem on a listing (`listing_issues`), found by validation or returned by the marketplace, with an error code, a class and a suggested fix. |
| **Human task** | A question the system asks a person when it cannot continue alone (`human_tasks`), for example a missing compliance fact. Answering it resumes the paused work. |
| **Fact / provenance** | A product value plus where it came from (`provenance`: source, confidence, evidence). Critical facts may never come from an AI source. |
| **Facts digest** | A sha256 of the product's resolved facts at one moment (`facts_digest` on validation runs, review decisions and submissions). An approval records it; a submission whose digest differs is refused with `FACTS_CHANGED_SINCE_APPROVAL`, so nothing is published on facts the reviewer never saw. |
| **ErrorReport** | The shared JSON shape for a result and its list of problems (`status`, `error_code`, `retryable`, attempts, and `errors[]` items with `field`, `error_code`, `severity`, `message`, `source`, ...), defined in `packages/schemas` (`mkos_schemas/errors.py`). The `error_report_json` columns (validation runs, AI call records, jobs, imports, submissions, ...) hold it. |
| **Platform data** | Data shared by all tenants (category templates, the error map, the attribute dictionary, the listing status transitions, platform rules). It belongs to no tenant: the platform tables have no `tenant_id` column, and a platform rule is a `rules` row with `tenant_id` NULL. The app can only read it. |
| **RLS** | PostgreSQL Row Level Security: the database itself filters rows by tenant. |

## 2. What is stored where

There is one database: **PostgreSQL 17 with the pgvector extension** (Cloud SQL in production,
the `pgvector/pgvector:0.8.5-pg17` image locally). It holds every record, the job queue and the
brand-voice vectors. There is no Redis and no separate vector database.

Files are **not** stored in the database. They live in **object storage** (MinIO locally, Google
Cloud Storage in staging and production). A table keeps only the object **key** (never a URL),
and the API hands out short-lived signed URLs when you need to upload or download.

```mermaid
flowchart LR
  FE["Frontend / AI service"] -->|"HTTPS /api/v1"| API["API service - FastAPI"]
  API -->|"rows + job, one transaction"| PG[("PostgreSQL 17 + pgvector")]
  W["Worker - background jobs"] -->|"short transactions"| PG
  PG -->|"queue entry carries only job_run_id"| W
  API -->|"signed upload and download URLs"| OBJ[("Object storage - MinIO or GCS")]
  W -->|"read and write files by key"| OBJ
  W -->|"publish, status sync, token refresh"| MKT["Amazon and Flipkart APIs"]
  API -->|"OAuth connect - code exchange"| MKT
```

How to read it: boxes are running services, cylinders are data stores, arrows show who talks to
whom. The API and the worker (plus the migration job at deploy time) are the only programs that
touch the database. The frontend never talks to the database or the marketplaces directly.

| Kept in object storage | Bucket setting (default name) | Key layout | Pointed to by |
|---|---|---|---|
| Product images | `GCS_BUCKET_IMAGES` (`marketplace-images`) | `<tenant_id>/<product_id>/images/<image_id>` | `images.storage_key` |
| CSV import files | `GCS_BUCKET_CSV` (`marketplace-csv`) | `<tenant_id>/imports/<import_id>.csv` | `imports.storage_key` |
| Brand documents | `GCS_BUCKET_CSV` (`marketplace-csv`) | `<tenant_id>/brand-documents/<document_id>` | `brand_documents.storage_key` |
| Submission payload sent to a marketplace | `GCS_BUCKET_SUBMISSIONS` (`marketplace-submissions`) | `<tenant_id>/submissions/<submission_id>/payload.json` | `listing_submissions.payload_storage_key` + `payload_sha256` |
| Raw marketplace response | `GCS_BUCKET_SUBMISSIONS` | `<tenant_id>/submissions/<submission_id>/raw.jsonl` | `listing_submissions.raw_response_storage_key` + `raw_response_sha256` |

Every key starts with the tenant id, so one tenant's files can be listed and deleted together.
A daily job deletes image objects older than 24 hours that no `images` row points to.

Everything else is in Postgres: tenants and people, products and facts, listings and every
version, approvals, the submission ledger, issues and tasks, the audit trail, job runs, the job
queue, rate-limit counters, OAuth state, and the brand-voice vectors.

## 3. Multi-tenancy: how one brand never sees another brand's rows

Every table that holds tenant data has a `tenant_id` column (`tenants` itself is scoped on its
`id`). Four separate layers keep tenants apart. Each one catches a different kind of bug, so a
mistake in one layer is stopped by the next.

```mermaid
flowchart TB
  REQ["Request with a Bearer access token"] --> L0["Identity - the token's tid claim names the active tenant"]
  L0 --> L1["Layer 1 - repositories add WHERE tenant_id = the active tenant"]
  L1 --> L2["Layer 2 - an ORM guard refuses any query on a tenant table that skipped layer 1"]
  L2 --> L3["Layer 3 - Row Level Security - the database returns only rows whose tenant_id matches app.tenant_id"]
  L3 --> L4["Layer 4 - composite foreign keys - a child row can only point at a parent of the same tenant"]
```

How to read it: a request passes the layers from top to bottom. Layers 1 and 2 live in the
application code; layers 3 and 4 live in the database and hold even if the code has a bug.

**Where the tenant comes from.** The API never takes a tenant id from the request body or query.
It uses only the `tid` claim of the verified access token. A person who belongs to several
tenants switches with `POST /api/v1/auth/switch-tenant`, which issues a new token. Background
jobs take the tenant from their `job_runs` row.

**Row Level Security (RLS).** RLS is **enabled and forced** on every table with a `tenant_id`
(including `rules` and `audit_log`, where `tenant_id` may be NULL for platform rows), plus
`tenants` (scoped on its own `id`) and `users` (no `tenant_id`; it has its own policies).
"Forced" means the rules apply even to the table's owner. At the start of every transaction the
app sets a transaction-local setting `app.tenant_id` with `set_config(...)`. The standard
policies are:

- `t_tenant`: the app role (`app_rw`) sees and writes only rows where
  `tenant_id = app.tenant_id`. If the setting is missing, it sees **zero rows** (it never errors
  open).
- `t_platform`: the read-only roles may SELECT across tenants (see roles below).
- `t_migrator`: the schema owner may do everything (needed because RLS is forced).

A few named extra policies cover requests that have no tenant yet, or that are about one
person rather than one tenant. They match on another transaction-local setting
(`app.login_email`, `app.user_id`, `app.job_id` or a token hash), never on request input:

- Read-only (SELECT): login by email (`users_login`), refresh by token hash
  (`refresh_tokens_hash`), the user's own refresh tokens (`refresh_tokens_own`), invitation
  accept by token hash (`invitations_hash`), the OAuth callback by state hash
  (`oauth_states_hash_select`), the tenant switcher (`tenants_switcher`), "my memberships"
  (`memberships_own`), teammates in the current tenant (`users_teammates`), and the worker
  reading its job by id (`jr_by_id`).
- Writes: sign-up inserts a user (`users_signup`), a user reads and updates their own row
  (`users_self`), and the OAuth callback deletes the used state row (`oauth_states_hash_delete`).
- `rules` and `audit_log` have their own policies instead of `t_tenant`: `rules_read` shows
  platform rules plus the brand's own, `rules_write` / `rules_toggle` touch only the brand's own;
  `audit_read` shows the tenant's audit rows and `audit_insert` also allows platform rows.

The table catalog below lists each table's policies.

**Composite foreign keys.** A child row references its parent by `(tenant_id, parent_id)`, not
just `parent_id`. Actor columns (who generated, edited, approved, decided) reference
`tenant_memberships (tenant_id, user_id)`. So a row can never point at another tenant's row, and
every actor is a member of the same tenant.

### Database roles

The application never connects as a superuser, and **no role has BYPASSRLS**.

| Role | Logs in? | Used by | What it may do |
|---|---|---|---|
| `migrator` | yes | The migration job and operator commands (`python -m app.cli ...`) | Owns every table and function. Runs Alembic, loads platform data (attribute dictionary, category templates, error map), and is the only role that may run `purge_tenant`, `redact_user` and the `prune_*` functions. `lock_timeout` 5 s. |
| `app_rw` | yes | The API service and the worker | Reads and writes tenant rows under the `t_tenant` policy. Only INSERT and SELECT on append-only tables. SELECT only on platform tables (it may add and toggle a brand's own `rules`). Cannot delete tenants, truncate, or change audit rows. Idle-in-transaction timeout 60 s. |
| `app_ro` | yes | Developers, read-only debugging | SELECT across tenants through `app_platform_ro`. Every transaction is read-only by default. |
| `app_platform_ro` | no (NOLOGIN) | Entered with `SET LOCAL ROLE` by `app_rw` inside `platform_scope` | SELECT across tenants under `t_platform`. Has no grant on secret or personal columns (`token_enc`, password and token hashes, PKCE verifier, party contact data, `gstin`, raw import rows, task answers, the audit log's `actor_email` and `ip`). |

**`platform_scope` (cross-tenant reads).** Some work has to look across tenants: the scheduler
that finds listings due for a status sync, the reaper that finds jobs whose worker died, the
retention job, the token-refresh pass, the staff admin pages. They open `platform_scope()`, which
starts every transaction with `SET TRANSACTION READ ONLY` and `SET LOCAL ROLE app_platform_ro`
and never commits. So a cross-tenant read can never write. Any write that follows is done tenant
by tenant, in a normal tenant transaction with `app.tenant_id` set.

## 4. Rules the database enforces

Many business rules are enforced **inside the database**, by CHECK constraints, unique indexes
and triggers. Even a bug in the API cannot break them. When one fires, the API turns it into a
normal error response with a stable error code (the API reference lists each code's HTTP
status). Why both the API and the database check: the API checks first so it can return a
specific, friendly code; the database check is the backstop that still holds if the API has a
bug or a second request races the first. These are the ones you are most likely to meet:

| Rule | Enforced by | Table | Error code you get |
|---|---|---|---|
| **Maker-checker:** whoever generated or edited a version cannot approve it; the approver needs an active `reviewer` or `owner` membership; only the listing's current version can be approved; a version's content never changes after insert | trigger `lv_guard` (SQLSTATE `MKC01`) | `listing_versions` | `MAKER_CHECKER_VIOLATION` (HTTP 403) |
| A listing's status moves only along the allowed transitions (see "Listing status machine" below); `approved` and `publishing` need a human-approved current version | triggers `listings_status_guard`, `listings_status_guard_events` | `listings` | `INVALID_STATUS_TRANSITION` (SQLSTATE `LST01`); `LISTING_PAUSED` / `LISTING_ARCHIVED` (`LST02`) for a paused or archived listing |
| A multi-item (bulk) approve only accepts `validated` listings | trigger `review_bulk_backstop` | `review_decisions` | `BULK_APPROVE_REQUIRES_VALIDATED` |
| **Publish gate:** a publish job can only be created for an approved current version of a listing in `approved`, `failed` (retry) or `blocked` with reason `marketplace_action_required` (resume), not paused or archived, with an active marketplace account, by an active `owner` or `operator`, with fewer than 3 submissions for that version, and with no open `error` issue that needs a user action and has no answered task | trigger `publish_gate` | `job_runs` | the API checks the same conditions first and returns a specific code; if only the trigger catches it, the API answers `INVALID_STATUS_TRANSITION` (HTTP 409) |
| **Submission ledger:** a submission needs the listing in `publishing` and the approved version; the facts must be unchanged since approval; at most 3 attempts; a retry must change something (different input, a retryable error, a marketplace change, or a human fix) | trigger `ls_guard` | `listing_submissions` | `FACTS_CHANGED_SINCE_APPROVAL`, `SUBMISSION_ATTEMPTS_EXHAUSTED`, `DUPLICATE_SUBMISSION_BLOCKED` |
| At most one open (in-flight) submission per listing | partial unique index `ux_ls_open` | `listing_submissions` | `SUBMISSION_IN_FLIGHT` |
| At most one queued or running job per listing and job kind | partial unique index `ux_job_runs_live` | `job_runs` | `LISTING_BUSY` |
| A SKU is unique inside a tenant | unique index `products_tenant_sku_idx` | `products` | `SKU_CONFLICT` |
| At most one **open** issue per listing and dedupe key; a closed issue never changes; an `error` issue can never be dismissed | partial unique index `li_one_open`, trigger `listing_issues_guard` | `listing_issues` | not user-facing: the issue sync updates the open issue instead of adding a second one |
| A task moves only `open -> answered -> applied` (or `cancelled`) and its answer is set once | trigger `human_tasks_guard` | `human_tasks` | `INTERNAL_ERROR` (generic guard refusal, see below) |
| Listing items: the right product for each role (standalone, parent, child), seller SKU frozen after the first submission | trigger `li_guard` | `listing_items` | `SELLER_SKU_CONFLICT` |
| **Facts guard:** a fact key must be known to the attribute dictionary, owned at the right level, and set by an allowed source; a critical fact can never come from an `ai` source | trigger `facts_guard` | `products`, `product_colourways`, `brand_profiles` | `FACT_SOURCE_FORBIDDEN`, `UNKNOWN_FACT_KEY`, `FACT_LEVEL_INVALID` (HTTP 422) |
| Variants follow their style's theme (one level deep, the theme's axes only); a style with live variants cannot be deleted; the size x colour matrix stays complete | triggers `variant_guard` (generic guard refusal), `variant_matrix_guard` (SQLSTATE `VAR01`), `variant_matrix_complete` (`VAR02`, checked at commit) | `products`, `variant_matrix_cells` | `VARIATION_INVALID` (matrix cell; also a CSV import row refused by `variant_guard`), `VARIANT_MATRIX_INCOMPLETE` (commit check) |
| A tenant always keeps at least one active owner | trigger `last_owner_guard` (checked at commit) | `tenant_memberships` | `LAST_OWNER_REQUIRED` |
| Job status moves only along the job state edges (section 8); a finished job is never changed (a staff requeue of a finished job is a new row with `parent_job_id`) | trigger `job_runs_guard` | `job_runs` | `INTERNAL_ERROR` (generic guard refusal) |
| Audit rows, AI call records, validation runs and review decisions are append-only | trigger `append_only_guard` + revoked UPDATE/DELETE | `audit_log`, `agent_runs`, `validation_runs`, `review_decisions` | `INTERNAL_ERROR` (generic guard refusal) |
| Platform tables are read-only to the app (only the migrator loads them); a rule's content never changes, only `enabled` (new content is a new `version` row, each change takes a new `revision`); a template's content is immutable, only `is_current` moves; platform rows are never deleted, and a brand's own rules only by a tenant purge | triggers `rules_guard`, `category_templates_guard`, `error_map_guard`, `dictionary_guard` | platform tables, `rules` | `INTERNAL_ERROR` (generic guard refusal) |
| `auto_publish` is always false in v1, so nothing reaches a marketplace without a human approval | CHECKs `ck_tenants_auto_publish`, `ck_job_runs_no_auto_publish` | `tenants`, `job_runs` | not reachable through the API |

A **SQLSTATE** is the five-character error code PostgreSQL attaches to an error; the guards use
their own (`MKC01`, `LST01`, `SUB02`, ...) so the API can map each one to an error code without
reading the message text (see `apps/api/app/db/integrity.py`). Every other guard refusal has the
generic SQLSTATE `GRD01` and comes back as HTTP 500 `INTERNAL_ERROR`: it means the API let
through something it should have refused first, so please report it with the response's
request id.

## 5. Soft delete, archive and deactivation

Rows that other rows depend on are rarely deleted, because history (versions, approvals,
submissions, audit rows) must keep pointing at what it referred to. Instead:

- `deleted_at` (soft delete) on `products`, `product_colourways`, `images`, `business_parties`
  and `brand_documents`. Normal reads skip soft-deleted rows. A style with live variants
  cannot be soft-deleted.
- `listings` are **paused** (`paused_at`) or **archived** (`archived_at`). A paused or archived
  listing cannot change status until it is unpaused or unarchived.
- `is_active` on `users` (a disabled login), on `tenant_memberships` (deactivate a member, keep
  their history) and on `brand_chunks` (an old embedding set is switched off when a document is
  re-embedded).
- `enabled` on `rules`, `marketplace_error_map`, `attribute_definitions` and
  `category_attributes`, and `is_current` on `category_templates`: rows are switched off or
  superseded, never deleted, because old validation runs pin the exact version they used.
- Tenants are **offboarded** (`status = 'offboarded'`), and only after `purge_after` has passed
  does the migrator-only `purge_tenant` remove their data (its final step, which also removes the
  audit rows, waits for the 24-month audit retention). A user's personal data is removed with
  `redact_user`.

Retention runs as scheduled worker jobs (`apps/api/app/workers/periodic.py`): expired
idempotency keys hourly, rate-limit counters every 5 minutes, OAuth states hourly, and a daily
pass at 03:00 that deletes, tenant by tenant, imports and their rows after 90 days, finished
job-run chains after 90 days (180 for `failed` / `dead_letter`; publish jobs are kept), refresh
tokens 7 days after they expire, invitations 30 days after they closed, inactive brand chunks
after 30 days, old procrastinate queue rows, and orphaned image objects.

## 6. Audit trail

`audit_log` records who did what: actor type and user, action, entity type and id, an
allow-listed `before` / `after` (personal fields are filtered out by the `audit()` function),
the request id, the job id and the time. It is **append-only**: the app may only INSERT and
SELECT, and a trigger refuses any UPDATE, DELETE or TRUNCATE, even by a superuser. The only
exceptions are three migrator-only maintenance functions: `purge_tenant` (a tenant's offboarding
purge: it first clears `actor_email` and `ip` on that tenant's audit rows and, in its final step,
deletes them), `redact_user` (clears `actor_email` and `ip` on one person's audit rows) and the
`prune_*` functions (delete old rows). An allowed update may only set those two columns to NULL,
so no one can rewrite an audit row. A row with a NULL `tenant_id` is a platform event (staff or
system).

## 7. Vectors (pgvector)

`brand_chunks.embedding` is a `vector(1536)`. Brand documents and the brand profile are cut into
chunks, embedded by the worker (`brand_embed` jobs) and stored with the embedding model name.
Search filters first (this tenant, active chunks, the configured embedding model, optional chunk
types) and then orders by exact cosine distance. That is exact and fast at year-one sizes. An
HNSW index (`brand_chunks_embedding_idx`, cosine, `m=16`, `ef_construction=64`) is already built
for when a tenant grows past tens of thousands of chunks. Chunk text is treated as untrusted
prompt input.

## 8. Background jobs: `job_runs` and the procrastinate queue

Jobs use **procrastinate**, a job queue that lives in the same Postgres database (tables
`procrastinate_jobs`, `procrastinate_events`, `procrastinate_periodic_defers`,
`procrastinate_workers`). That gives one important property: the API writes the domain rows,
the `job_runs` row and the queue entry **in one transaction**, so a job can never be lost or
created for a change that was rolled back.

- `job_runs` is the **source of truth**. The API reads job state only from it. A queue entry
  carries nothing but `{"job_run_id": "<uuid>"}`, which is why the procrastinate tables need no
  tenant column or RLS.
- Job kinds: `listing_generate`, `listing_publish`, `listing_status_sync`, `bulk_import`,
  `image_compliance`, `brand_embed`. Two queues: `publish` (for `listing_publish` and
  `listing_status_sync`) and `default` (everything else). A trigger sets the queue from the kind,
  and the worker runs the two with separate concurrency, so publishing is never starved by
  long generation jobs.
- Job states: `queued`, `running`, then one of `succeeded`, `partial`, `failed`, `cancelled`,
  `dead_letter` (gave up after its last attempt; kept for staff to inspect). A worker holds a
  lease (`lease_expires_at`) while it runs a job; the reaper (every minute) finds a job whose
  worker died (lease expired) and cancels it if its tenant is no longer `trial` or `active`,
  puts it back to `queued` if it has attempts left, or else dead-letters it.
- An automatic retry (a retryable failure with attempts left) moves the **same row** back to
  `queued`, keeping its `attempt` count. A staff requeue of a `failed` or `dead_letter` job
  (the operator command `python -m app.cli jobs requeue <job_id> --staff-email ... --reason ...`)
  makes a **new row** linked by `parent_job_id`; the old row stays as it was.

```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> running : worker claims it
  running --> succeeded
  running --> partial
  running --> failed
  running --> queued : retry with attempts left, or reaper after lease expiry
  running --> dead_letter : attempts exhausted
  queued --> cancelled
  running --> cancelled
  succeeded --> [*]
  partial --> [*]
  failed --> [*]
  cancelled --> [*]
  dead_letter --> [*]
```

How to read it: a box is a `job_runs.status` value and an arrow is a move the `job_runs_guard`
trigger allows. The five end states are final; the row never changes again. Poll
`GET /api/v1/jobs/{job_id}` until the status is one of them (`POST /api/v1/jobs/{job_id}/cancel`
asks for a cancel).

## 9. Migrations

- Schema changes are **Alembic** revisions in `apps/api/alembic/versions/`, written by hand
  (never autogenerated). The current head is shown at the top of the generated part below.
  CHECK constraints, triggers, RLS and grants live only in the migrations; the SQLAlchemy models
  mirror the tables, and the integration tests (run in CI) use `alembic check` to prove the two
  match.
- Revisions so far: `0001` tenancy and catalog, `0002` listing pipeline, `0002b` the HNSW index,
  `0003` operations tables, `0003b` the procrastinate schema, `0004` integrity (guards,
  privileges, display views, purge), `0005` RLS, `0006` OAuth pending tokens, `0007` facts
  guard, `0008` publish retry condition, `0009` analytics indexes and job trace context.
- Before any migration, `scripts/db/0000_bootstrap.sql` runs once per environment as the
  database admin: it creates the extensions (`vector`, `pgcrypto`, `pg_trgm`) and the roles.
- **Production and staging run migrations as a Cloud Run job**, before each deploy, never at
  container start. The same image runs with `APP_ROLE=migrate`: it executes
  `python -m app.cli db migrate` (`alembic upgrade head` as `migrator`, under an advisory lock
  with a 5 s lock timeout, refusing a database that is newer than the image), then
  `python -m app.cli dictionary sync` (the attribute dictionary the facts guard reads).
  Category templates and the error map are loaded with `app.cli templates load` and
  `app.cli errors load`. The job definition itself is created during the GCP rollout.
- Every change is **expand / contract**: release N must still work with release N-1's code, so
  a rollback is "redeploy the previous image", never a downgrade in production. New columns are
  nullable, indexes are built concurrently, new constraints start `NOT VALID`.
- Locally, `make dev` does it all: it runs `make bootstrap-db`, then
  `alembic -c apps/api/alembic.ini upgrade head` and `app.cli dictionary sync`, then starts the
  API (see `ONBOARDING.md`).

## 10. Backups and restore

- Production uses Cloud SQL automated backups with point-in-time recovery (7 days), set up
  during the GCP rollout.
- The restore is rehearsed with **`make drill-restore`** (`scripts/drill/restore.sh`). It runs
  the acceptance flow on a fresh stack, takes a `pg_dump`, restores it into a throwaway
  Postgres (roles first, then `pg_restore`), and checks the Alembic head, row counts, the
  procrastinate queue, forced RLS, the CHECK helper functions under an empty `search_path`, an
  `app_rw` login with tenant scoping, and that a sealed marketplace token still decrypts. It
  fails if it takes more than 900 seconds.

## 11. How to read an erDiagram

The schema diagrams below are Mermaid `erDiagram`s. GitHub renders them in place.

- A **box** is a table. Inside it, each line is `type column_name KEYS "note"`.
  `PK` = primary key, `FK` = foreign key, `UK` = unique key. `"nullable"` means the column may
  be NULL.
- A **line** between two boxes is a foreign key. The text on the line names the FK column(s) in
  the child table.
- The **symbols at each end** say how many rows can be on that side (crow's foot notation):

| Symbol | Meaning |
|---|---|
| `\|\|` | exactly one |
| `\|o` or `o\|` | zero or one |
| `o{` or `}o` | zero or more |
| `\|{` or `}\|` | one or more |

Example: `listings ||--o{ listing_versions : "listing_id"` reads "one listing has zero or more
versions; each version belongs to exactly one listing, through `listing_id`". A `|o` on the
parent side means the FK column is nullable, so a child may have no parent.

# Schema reference (generated)

<!-- BEGIN GENERATED -->

_This block is generated by `scripts/docs/gen_db_er.py` from the SQLAlchemy models and the Alembic migrations. Do not edit it by hand: change the code, then run `.venv/bin/python scripts/docs/gen_db_er.py`._

**Schema at Alembic head `0054_v2_product_research`.** 70 application tables in 14 domains, plus 4 job-queue tables owned by procrastinate (not in the models).

## Domains at a glance

| Domain | Model module | Tables |
|---|---|---|
| Tenancy and identity | `app/db/models/tenancy.py` | [`invitations`](#invitations), [`login_flows`](#login_flows), [`mfa_challenges`](#mfa_challenges), [`password_reset_links`](#password_reset_links), [`signup_requests`](#signup_requests), [`tenant_memberships`](#tenant_memberships), [`tenants`](#tenants), [`trusted_devices`](#trusted_devices), [`user_mfa_factors`](#user_mfa_factors), [`user_password_history`](#user_password_history), [`user_recovery_codes`](#user_recovery_codes), [`users`](#users) |
| Catalog: products and variants | `app/db/models/catalog.py` | [`category_requests`](#category_requests), [`product_colourways`](#product_colourways), [`products`](#products), [`sku_counters`](#sku_counters), [`variant_matrix_cells`](#variant_matrix_cells) |
| Catalog assets: images, marketplace accounts, batches | `app/db/models/catalog_assets.py` | [`batch_items`](#batch_items), [`batches`](#batches), [`image_candidates`](#image_candidates), [`images`](#images), [`marketplace_accounts`](#marketplace_accounts), [`photo_links`](#photo_links) |
| Fact owners: brand profile and business parties | `app/db/models/facts.py` | [`brand_profiles`](#brand_profiles), [`business_parties`](#business_parties) |
| Listings, versions, reviews and items | `app/db/models/listings.py` | [`listing_items`](#listing_items), [`listing_versions`](#listing_versions), [`listings`](#listings), [`review_decisions`](#review_decisions) |
| Rules (Rules Engine) | `app/db/models/rules.py` | [`rules`](#rules) |
| Runs: validation, AI calls, performance | `app/db/models/runs.py` | [`agent_runs`](#agent_runs), [`performance`](#performance), [`validation_runs`](#validation_runs) |
| Issues and human tasks | `app/db/models/issues.py` | [`human_tasks`](#human_tasks), [`listing_issues`](#listing_issues) |
| Autonomous resolution: listing repairs | `app/db/models/resolution.py` | [`listing_repairs`](#listing_repairs) |
| Listing Health (V2): checks, scans, issues and fixes | `app/db/models/listing_health.py` | [`evaluation_checks`](#evaluation_checks), [`evaluation_dimensions`](#evaluation_dimensions), [`fix_events`](#fix_events), [`health_check_results`](#health_check_results), [`health_issues`](#health_issues), [`health_scans`](#health_scans), [`listing_snapshots`](#listing_snapshots), [`marketplace_capabilities`](#marketplace_capabilities), [`optimization_versions`](#optimization_versions) |
| Market data (V2): keywords, comparable products and fee tables | `app/db/models/market.py` | [`comparables`](#comparables), [`fee_tables`](#fee_tables), [`listing_keyword_sets`](#listing_keyword_sets) |
| Operations: jobs, imports, auth, publishing ledger | `app/db/models/ops.py` | [`idempotency_keys`](#idempotency_keys), [`import_column_maps`](#import_column_maps), [`import_rows`](#import_rows), [`imports`](#imports), [`job_runs`](#job_runs), [`listing_submissions`](#listing_submissions), [`oauth_states`](#oauth_states), [`publish_field_results`](#publish_field_results), [`rate_limit_counters`](#rate_limit_counters), [`refresh_tokens`](#refresh_tokens) |
| Audit trail and brand voice | `app/db/models/audit_brand.py` | [`audit_log`](#audit_log), [`brand_chunks`](#brand_chunks), [`brand_documents`](#brand_documents) |
| Platform-global reference data | `app/db/models/platform.py` | [`ai_credit_state`](#ai_credit_state), [`attribute_columns`](#attribute_columns), [`attribute_definitions`](#attribute_definitions), [`category_attributes`](#category_attributes), [`category_templates`](#category_templates), [`listing_status_transitions`](#listing_status_transitions), [`marketplace_error_map`](#marketplace_error_map), [`marketplace_error_proposals`](#marketplace_error_proposals), [`product_type_definitions`](#product_type_definitions) |

## Big picture: how the domains connect

First the domains alone. An arrow means tables in one domain hold foreign keys to tables in the other.

```mermaid
flowchart LR
    tenancy["Tenancy and identity"]
    catalog["Catalog: products and variants"]
    catalog_assets["Catalog assets: images, marketplace accounts, batches"]
    facts["Fact owners: brand profile and business parties"]
    listings["Listings, versions, reviews and items"]
    rules["Rules (Rules Engine)"]
    runs["Runs: validation, AI calls, performance"]
    issues["Issues and human tasks"]
    resolution["Autonomous resolution: listing repairs"]
    listing_health["Listing Health (V2): checks, scans, issues and fixes"]
    market["Market data (V2): keywords, comparable products and fee tables"]
    ops["Operations: jobs, imports, auth, publishing ledger"]
    audit_brand["Audit trail and brand voice"]
    platform["Platform-global reference data"]
    catalog -->|"5 FK"| facts
    catalog_assets -->|"10 FK"| catalog
    catalog_assets -->|"1 FK"| listings
    listings -->|"2 FK"| catalog
    listings -->|"3 FK"| catalog_assets
    listings -->|"1 FK"| platform
    runs -->|"1 FK"| catalog
    runs -->|"6 FK"| listings
    runs -->|"1 FK"| platform
    issues -->|"2 FK"| catalog
    issues -->|"3 FK"| catalog_assets
    issues -->|"4 FK"| listings
    issues -->|"1 FK"| rules
    issues -->|"1 FK"| platform
    resolution -->|"3 FK"| listings
    listing_health -->|"2 FK"| catalog_assets
    listing_health -->|"12 FK"| listings
    listing_health -->|"1 FK"| issues
    listing_health -->|"1 FK"| ops
    market -->|"1 FK"| catalog
    market -->|"1 FK"| catalog_assets
    market -->|"4 FK"| listings
    market -->|"2 FK"| listing_health
    market -->|"1 FK"| ops
    ops -->|"1 FK"| catalog
    ops -->|"3 FK"| catalog_assets
    ops -->|"5 FK"| listings
    catalog -.-> tenancy
    catalog_assets -.-> tenancy
    facts -.-> tenancy
    listings -.-> tenancy
    rules -.-> tenancy
    runs -.-> tenancy
    issues -.-> tenancy
    resolution -.-> tenancy
    listing_health -.-> tenancy
    market -.-> tenancy
    ops -.-> tenancy
    audit_brand -.-> tenancy
    platform -.-> tenancy
```

How to read it: each box is one domain (one model module). The arrow points from the domain that holds the foreign key to the domain it references; the label counts those foreign keys. A dotted arrow into Tenancy means the domain's rows carry `tenant_id` and actor columns (`tenants`, `tenant_memberships`); nearly every domain has them, so they are not counted.

Then the 24 central tables and the foreign keys between them. Columns are left out; each domain diagram below shows them.

```mermaid
erDiagram
    batches |o--o{ human_tasks : "resume_batch_id"
    batches |o--o{ job_runs : "batch_id"
    batches |o--o{ review_decisions : "batch_id"
    business_parties |o--o| brand_profiles : "consumer_care_party_id +5 more"
    business_parties |o--o{ products : "consumer_care_party_id +4 more"
    category_templates |o--o{ listing_versions : "category_template_id"
    category_templates |o--o{ validation_runs : "category_template_id"
    images |o--o{ human_tasks : "image_id"
    job_runs ||--o{ listing_submissions : "job_id"
    listing_items |o--o{ listing_issues : "listing_item_id"
    listing_versions |o--o{ listing_issues : "listing_version_id"
    listing_versions |o--o{ listing_items : "live_version_id"
    listing_versions ||--o{ listing_submissions : "listing_version_id"
    listing_versions |o--o| listings : "approved_version_id +4 more"
    listing_versions |o--o{ review_decisions : "listing_version_id"
    listing_versions |o--o{ validation_runs : "listing_version_id"
    listings |o--o{ job_runs : "listing_id"
    listings ||--o{ listing_issues : "listing_id"
    listings ||--o{ listing_items : "listing_id"
    listings ||--o{ listing_submissions : "listing_id"
    listings ||--o{ listing_versions : "listing_id"
    listings ||--o{ review_decisions : "listing_id"
    listings ||--o{ validation_runs : "listing_id"
    marketplace_accounts |o--o{ human_tasks : "marketplace_account_id"
    marketplace_accounts ||--o{ listing_submissions : "marketplace_account_id"
    marketplace_accounts |o--o{ listings : "marketplace_account_id"
    product_colourways |o--o{ human_tasks : "colourway_id"
    product_colourways |o--o{ images : "colourway_id"
    products |o--o{ human_tasks : "product_id"
    products ||--o{ images : "product_id"
    products ||--o{ listing_items : "product_id"
    products ||--o{ listings : "product_id"
    products ||--o{ product_colourways : "style_product_id"
    rules |o--o{ listing_issues : "rule_id"
    tenants |o--o{ audit_log : "tenant_id"
    tenants ||--o{ brand_chunks : "tenant_id"
    tenants ||--o{ brand_documents : "tenant_id"
    users ||--o{ tenant_memberships : "user_id"
```

How to read it:
- Each box is a table. A line is a foreign key; the label names the child's FK column(s), and `+N more` means several FKs join the same pair.
- The `||` / `|o` end sits on the parent (the referenced table); `o{` on the child means one parent row has zero or more child rows.
- Almost every table also has `tenant_id -> tenants`. That line is drawn only for a table with no other line here. Actor columns (who generated, approved, decided) point at `tenant_memberships` and are drawn in the domain diagrams instead.
- `category_templates` is platform data with no `tenant_id`; `rules` mixes platform rows (`tenant_id` NULL) and a brand's own rows. Tenant rows point at both.

## Domain diagrams

One diagram per model module. A box with columns belongs to the domain; a box without columns is a table from another domain that this domain points to. Shown columns: primary key (PK), foreign key columns (FK), single-column unique keys (UK), `tenant_id`, and status-like columns. Every column is in the [table catalog](#table-catalog).

### Tenancy and identity

Who the brands (tenants) are, who the people are, and which role each person has in each brand. A person has one global login (`users`) and one membership per brand.

```mermaid
erDiagram
    invitations {
        uuid id PK
        uuid tenant_id FK
        text role
        bytea token_hash UK
        uuid invited_by_user_id FK "nullable"
        uuid accepted_user_id FK "nullable"
    }
    login_flows {
        uuid id PK
        bytea flow_hash UK
    }
    mfa_challenges {
        uuid id PK
        bytea challenge_hash UK
        uuid user_id FK
    }
    password_reset_links {
        uuid id PK
        uuid tenant_id FK
        uuid user_id FK
        bytea token_hash UK
        uuid issued_by_user_id FK
    }
    signup_requests {
        uuid id PK
        uuid user_id FK
        text status
        uuid decided_by_user_id FK "nullable"
        uuid created_tenant_id FK "nullable"
    }
    tenant_memberships {
        uuid id PK
        uuid tenant_id FK
        uuid user_id FK
        text role
        boolean is_active
        uuid invited_by_user_id FK "nullable"
    }
    tenants {
        uuid id PK
        text slug UK
        text status
    }
    trusted_devices {
        uuid id PK
        uuid user_id FK
        bytea token_hash UK
    }
    user_mfa_factors {
        uuid id PK
        uuid user_id FK
        text kind
        text status
    }
    user_password_history {
        uuid id PK
        uuid user_id FK
    }
    user_recovery_codes {
        uuid id PK
        uuid user_id FK
        bytea code_hash UK
    }
    users {
        uuid id PK
        boolean is_active
        boolean is_platform_admin
    }
    tenant_memberships |o--o{ invitations : "invited_by_user_id"
    tenant_memberships ||--o{ password_reset_links : "issued_by_user_id, user_id"
    tenant_memberships |o--o{ tenant_memberships : "invited_by_user_id"
    tenants ||--o{ invitations : "tenant_id"
    tenants ||--o{ password_reset_links : "tenant_id"
    tenants |o--o{ signup_requests : "created_tenant_id"
    tenants ||--o{ tenant_memberships : "tenant_id"
    users |o--o{ invitations : "accepted_user_id"
    users ||--o{ mfa_challenges : "user_id"
    users ||--o{ signup_requests : "user_id"
    users |o--o{ signup_requests : "decided_by_user_id"
    users ||--o{ tenant_memberships : "user_id"
    users ||--o{ trusted_devices : "user_id"
    users ||--o{ user_mfa_factors : "user_id"
    users ||--o{ user_password_history : "user_id"
    users ||--o{ user_recovery_codes : "user_id"
```

- 12 tables in this domain; 16 relationship lines. `"nullable"` after a column means it may be NULL.
- Here the `tenant_id -> tenants` lines are drawn. In the other domains they are left out, since every tenant table has one.
- A label lists the child's FK columns. Composite FKs also carry `tenant_id`, so a row can only point at a row of the same tenant.

### Catalog: products and variants

The seller's products. A product is a standalone item, a style (the family parent) or a variant (one size or colour of a style). Colourways and the size x colour matrix describe which variants of a style exist.

```mermaid
erDiagram
    category_requests {
        uuid id PK
        uuid tenant_id FK
        uuid product_id FK "nullable"
        uuid created_by FK
    }
    product_colourways {
        uuid id PK
        uuid tenant_id FK
        uuid style_product_id FK
        timestamptz deleted_at "nullable"
    }
    products {
        uuid id PK
        uuid tenant_id FK
        text status
        uuid parent_product_id FK "nullable"
        text country_of_origin "nullable"
        uuid manufacturer_party_id FK "nullable"
        uuid marketer_party_id FK "nullable"
        uuid packer_party_id FK "nullable"
        uuid importer_party_id FK "nullable"
        uuid consumer_care_party_id FK "nullable"
        text identifier_status "nullable"
        uuid created_by FK "nullable"
        timestamptz deleted_at "nullable"
        timestamptz archived_at "nullable"
    }
    sku_counters {
        uuid id PK
        uuid tenant_id FK
    }
    variant_matrix_cells {
        uuid id PK
        uuid tenant_id FK
        uuid style_product_id FK
        uuid colourway_id FK "nullable"
        text availability
        uuid variant_product_id FK "nullable"
    }
    business_parties |o--o{ products : "consumer_care_party_id, importer_party_id, manufacturer_party_id +2 more"
    product_colourways |o--o{ variant_matrix_cells : "colourway_id"
    products |o--o{ category_requests : "product_id"
    products ||--o{ product_colourways : "style_product_id"
    products |o--o{ products : "parent_product_id"
    products ||--o{ variant_matrix_cells : "style_product_id"
    products |o--o| variant_matrix_cells : "variant_product_id"
    tenant_memberships ||--o{ category_requests : "created_by"
    tenant_memberships |o--o{ products : "created_by"
```

- 5 tables in this domain, 2 from other domains (boxes without columns); 9 relationship lines. `"nullable"` after a column means it may be NULL.
- The `tenant_id -> tenants` line every tenant table has is left out. It is drawn only where it says more: a nullable `tenant_id` (platform rows) or a `tenant_id` primary key (one row per tenant).
- A label lists the child's FK columns. Composite FKs also carry `tenant_id`, so a row can only point at a row of the same tenant.

### Catalog assets: images, marketplace accounts, batches

Product images (the file itself is in object storage), the brand's connected marketplace seller accounts, and batches that group a bulk action.

```mermaid
erDiagram
    batch_items {
        uuid id PK
        uuid tenant_id FK
        uuid batch_id FK
        uuid product_id FK
        text marketplace
        text state
        uuid listing_id FK "nullable"
    }
    batches {
        uuid id PK
        uuid tenant_id FK
        text kind
        uuid created_by_user_id FK
    }
    image_candidates {
        uuid id PK
        uuid tenant_id FK
        uuid product_id FK
        uuid colourway_id FK "nullable"
        uuid source_image_id FK "nullable"
        text kind
        text status
        uuid accepted_image_id FK "nullable"
        uuid created_by FK "nullable"
        uuid decided_by FK "nullable"
    }
    images {
        uuid id PK
        uuid tenant_id FK
        uuid product_id FK
        uuid colourway_id FK "nullable"
        text status
        text compliance_status
        timestamptz deleted_at "nullable"
        text origin
        uuid parent_image_id FK "nullable"
        text role "nullable"
    }
    marketplace_accounts {
        uuid id PK
        uuid tenant_id FK
        text marketplace
        uuid connected_by_user_id FK
        text status
        uuid settings_updated_by FK "nullable"
    }
    photo_links {
        uuid id PK
        uuid tenant_id FK
        uuid product_id FK
        uuid colourway_id FK "nullable"
        text status
        smallint http_status "nullable"
        uuid image_id FK "nullable"
        uuid requested_by FK "nullable"
    }
    batches ||--o{ batch_items : "batch_id"
    images |o--o{ image_candidates : "accepted_image_id, source_image_id"
    images |o--o{ images : "parent_image_id"
    images |o--o{ photo_links : "image_id"
    listings |o--o{ batch_items : "listing_id"
    product_colourways |o--o{ image_candidates : "colourway_id"
    product_colourways |o--o{ images : "colourway_id"
    product_colourways |o--o{ photo_links : "colourway_id"
    products ||--o{ batch_items : "product_id"
    products ||--o{ image_candidates : "product_id"
    products ||--o{ images : "product_id"
    products ||--o{ photo_links : "product_id"
    tenant_memberships ||--o{ batches : "created_by_user_id"
    tenant_memberships |o--o{ image_candidates : "created_by, decided_by"
    tenant_memberships ||--o{ marketplace_accounts : "connected_by_user_id"
    tenant_memberships |o--o{ marketplace_accounts : "settings_updated_by"
    tenant_memberships |o--o{ photo_links : "requested_by"
```

- 6 tables in this domain, 4 from other domains (boxes without columns); 17 relationship lines. `"nullable"` after a column means it may be NULL.
- The `tenant_id -> tenants` line every tenant table has is left out. It is drawn only where it says more: a nullable `tenant_id` (platform rows) or a `tenant_id` primary key (one row per tenant).
- A label lists the child's FK columns. Composite FKs also carry `tenant_id`, so a row can only point at a row of the same tenant.

### Fact owners: brand profile and business parties

The brand-level facts (one profile per tenant) and the address book of legal parties (manufacturer, packer, importer, consumer care) that products point to.

```mermaid
erDiagram
    brand_profiles {
        uuid tenant_id PK, FK
        uuid legal_entity_party_id FK "nullable"
        uuid default_manufacturer_party_id FK "nullable"
        uuid default_marketer_party_id FK "nullable"
        uuid default_packer_party_id FK "nullable"
        uuid default_importer_party_id FK "nullable"
        uuid consumer_care_party_id FK "nullable"
        text default_country_of_origin "nullable"
    }
    business_parties {
        uuid id PK
        uuid tenant_id FK
        timestamptz deleted_at "nullable"
    }
    business_parties |o--o| brand_profiles : "consumer_care_party_id, default_importer_party_id, default_manufacturer_party_id +3 more"
    tenants ||--o| brand_profiles : "tenant_id"
```

- 2 tables in this domain, 1 from other domains (boxes without columns); 2 relationship lines. `"nullable"` after a column means it may be NULL.
- The `tenant_id -> tenants` line every tenant table has is left out. It is drawn only where it says more: a nullable `tenant_id` (platform rows) or a `tenant_id` primary key (one row per tenant).
- A label lists the child's FK columns. Composite FKs also carry `tenant_id`, so a row can only point at a row of the same tenant.

### Listings, versions, reviews and items

A listing is one product on one marketplace. Its content lives in immutable versions; reviews approve or reject an exact version; items are the sellable SKUs inside it.

```mermaid
erDiagram
    listing_items {
        uuid id PK
        uuid tenant_id FK
        uuid listing_id FK
        text marketplace
        uuid product_id FK
        text item_role
        text marketplace_state
        uuid live_version_id FK "nullable"
    }
    listing_versions {
        uuid id PK
        uuid tenant_id FK
        uuid listing_id FK
        uuid generated_by_user_id FK
        uuid edited_by_user_id FK "nullable"
        uuid approved_by_user_id FK "nullable"
        text origin
        uuid parent_version_id FK "nullable"
        uuid category_template_id FK "nullable"
    }
    listings {
        uuid id PK
        uuid tenant_id FK
        uuid product_id FK
        text marketplace
        text status
        uuid current_version_id FK "nullable"
        uuid approved_version_id FK "nullable"
        uuid published_version_id FK "nullable"
        uuid live_version_id FK "nullable"
        text marketplace_state
        uuid remote_check_version_id FK "nullable"
        text remote_check_status "nullable"
        uuid marketplace_account_id FK "nullable"
        timestamptz paused_at "nullable"
        uuid paused_by_user_id FK "nullable"
        timestamptz archived_at "nullable"
        uuid archived_by_user_id FK "nullable"
    }
    review_decisions {
        uuid id PK
        uuid tenant_id FK
        uuid listing_id FK
        uuid listing_version_id FK "nullable"
        text decision
        uuid decided_by_user_id FK
        uuid batch_id FK "nullable"
    }
    batches |o--o{ review_decisions : "batch_id"
    category_templates |o--o{ listing_versions : "category_template_id"
    listing_versions |o--o{ listing_items : "live_version_id"
    listing_versions |o--o{ listing_versions : "parent_version_id"
    listing_versions |o--o| listings : "approved_version_id, current_version_id, live_version_id +2 more"
    listing_versions |o--o{ review_decisions : "listing_version_id"
    listings ||--o{ listing_items : "listing_id"
    listings ||--o{ listing_versions : "listing_id"
    listings ||--o{ review_decisions : "listing_id"
    marketplace_accounts |o--o{ listings : "marketplace_account_id"
    products ||--o{ listing_items : "product_id"
    products ||--o{ listings : "product_id"
    tenant_memberships ||--o{ listing_versions : "generated_by_user_id"
    tenant_memberships |o--o{ listing_versions : "approved_by_user_id, edited_by_user_id"
    tenant_memberships |o--o{ listings : "archived_by_user_id, paused_by_user_id"
    tenant_memberships ||--o{ review_decisions : "decided_by_user_id"
```

- 4 tables in this domain, 5 from other domains (boxes without columns); 16 relationship lines. `"nullable"` after a column means it may be NULL.
- The `tenant_id -> tenants` line every tenant table has is left out. It is drawn only where it says more: a nullable `tenant_id` (platform rows) or a `tenant_id` primary key (one row per tenant).
- A label lists the child's FK columns. Composite FKs also carry `tenant_id`, so a row can only point at a row of the same tenant.

### Rules (Rules Engine)

The Rules Engine's rules: platform rules (no tenant) and a brand's own rules.

```mermaid
erDiagram
    rules {
        uuid id PK
        uuid tenant_id FK "nullable"
        text marketplace
        text severity
        boolean enabled
    }
    tenants |o--o{ rules : "tenant_id"
```

- 1 table in this domain, 1 from other domains (boxes without columns); 1 relationship line. `"nullable"` after a column means it may be NULL.
- The `tenant_id -> tenants` line every tenant table has is left out. It is drawn only where it says more: a nullable `tenant_id` (platform rows) or a `tenant_id` primary key (one row per tenant).
- A label lists the child's FK columns. Composite FKs also carry `tenant_id`, so a row can only point at a row of the same tenant.

### Runs: validation, AI calls, performance

Append-only records of each validation pass and each AI model call, and the daily marketplace performance numbers per listing.

```mermaid
erDiagram
    agent_runs {
        uuid id PK
        uuid tenant_id FK
        uuid product_id FK "nullable"
        uuid listing_id FK "nullable"
        uuid listing_version_id FK "nullable"
        text status
        text marketplace "nullable"
    }
    performance {
        uuid id PK
        uuid tenant_id FK
        uuid listing_id FK
        text marketplace
    }
    validation_runs {
        uuid id PK
        uuid tenant_id FK
        uuid listing_id FK
        uuid listing_version_id FK "nullable"
        text marketplace
        uuid category_template_id FK "nullable"
    }
    category_templates |o--o{ validation_runs : "category_template_id"
    listing_versions |o--o{ agent_runs : "listing_version_id"
    listing_versions |o--o{ validation_runs : "listing_version_id"
    listings |o--o{ agent_runs : "listing_id"
    listings ||--o{ performance : "listing_id"
    listings ||--o{ validation_runs : "listing_id"
    products |o--o{ agent_runs : "product_id"
```

- 3 tables in this domain, 4 from other domains (boxes without columns); 7 relationship lines. `"nullable"` after a column means it may be NULL.
- The `tenant_id -> tenants` line every tenant table has is left out. It is drawn only where it says more: a nullable `tenant_id` (platform rows) or a `tenant_id` primary key (one row per tenant).
- A label lists the child's FK columns. Composite FKs also carry `tenant_id`, so a row can only point at a row of the same tenant.

### Issues and human tasks

Problems found on a listing (by validation or by the marketplace) and the questions the system asks a person when it cannot fix a problem alone.

```mermaid
erDiagram
    human_tasks {
        uuid id PK
        uuid tenant_id FK
        text kind
        uuid product_id FK "nullable"
        uuid colourway_id FK "nullable"
        uuid marketplace_account_id FK "nullable"
        uuid image_id FK "nullable"
        text status
        uuid answered_by_user_id FK "nullable"
        uuid resume_batch_id FK "nullable"
    }
    listing_issues {
        uuid id PK
        uuid tenant_id FK
        uuid listing_id FK
        text marketplace
        uuid listing_item_id FK "nullable"
        uuid listing_version_id FK "nullable"
        text severity
        uuid rule_id FK "nullable"
        uuid error_map_id FK "nullable"
        text status
        uuid resolved_by_user_id FK "nullable"
        uuid acknowledged_by_user_id FK "nullable"
    }
    batches |o--o{ human_tasks : "resume_batch_id"
    images |o--o{ human_tasks : "image_id"
    listing_items |o--o{ listing_issues : "listing_item_id"
    listing_versions |o--o{ listing_issues : "listing_version_id"
    listings ||--o{ listing_issues : "listing_id"
    marketplace_accounts |o--o{ human_tasks : "marketplace_account_id"
    marketplace_error_map |o--o{ listing_issues : "error_map_id"
    product_colourways |o--o{ human_tasks : "colourway_id"
    products |o--o{ human_tasks : "product_id"
    rules |o--o{ listing_issues : "rule_id"
    tenant_memberships |o--o{ human_tasks : "answered_by_user_id"
    tenant_memberships |o--o{ listing_issues : "acknowledged_by_user_id, resolved_by_user_id"
```

- 2 tables in this domain, 11 from other domains (boxes without columns); 12 relationship lines. `"nullable"` after a column means it may be NULL.
- The `tenant_id -> tenants` line every tenant table has is left out. It is drawn only where it says more: a nullable `tenant_id` (platform rows) or a `tenant_id` primary key (one row per tenant).
- A label lists the child's FK columns. Composite FKs also carry `tenant_id`, so a row can only point at a row of the same tenant.

### Autonomous resolution: listing repairs

Adapter-side repairs of one marketplace attribute. A repair applies only while the seller's source value still hashes to the stored digest; it never changes listing content.

```mermaid
erDiagram
    listing_repairs {
        uuid id PK
        uuid tenant_id FK
        uuid listing_id FK
        text marketplace
        uuid listing_item_id FK "nullable"
    }
    listing_items |o--o{ listing_repairs : "listing_item_id"
    listings ||--o{ listing_repairs : "listing_id"
```

- 1 table in this domain, 2 from other domains (boxes without columns); 2 relationship lines. `"nullable"` after a column means it may be NULL.
- The `tenant_id -> tenants` line every tenant table has is left out. It is drawn only where it says more: a nullable `tenant_id` (platform rows) or a `tenant_id` primary key (one row per tenant).
- A label lists the child's FK columns. Composite FKs also carry `tenant_id`, so a row can only point at a row of the same tenant.

### Listing Health (V2): checks, scans, issues and fixes

The check registry (dimensions and checks per marketplace and category), the marketplace capabilities, the listing snapshots a scan reads, the scans with their per-check results and issues, and the optimization versions and fix events of the fix flow.

```mermaid
erDiagram
    evaluation_checks {
        uuid id PK
        text marketplace FK
        text category FK
        integer checks_version FK
        text dimension FK
        boolean is_current
    }
    evaluation_dimensions {
        uuid id PK
        text marketplace
        boolean is_current
    }
    fix_events {
        uuid id PK
        uuid tenant_id FK
        uuid fix_id FK
        uuid listing_id FK
        text kind
        text from_state "nullable"
        text to_state "nullable"
        text prior_status "nullable"
        uuid prior_approved_version_id FK "nullable"
        uuid version_id FK "nullable"
    }
    health_check_results {
        uuid id PK
        uuid tenant_id FK
        uuid scan_id FK
        text status "nullable"
    }
    health_issues {
        uuid id PK
        uuid tenant_id FK
        uuid scan_id FK
        text severity
        text status
        uuid listing_issue_id FK "nullable"
    }
    health_scans {
        uuid id PK
        uuid tenant_id FK
        uuid listing_id FK "nullable"
        uuid listing_version_id FK "nullable"
        uuid snapshot_id FK "nullable"
        text status
        uuid job_run_id FK "nullable"
        uuid previous_scan_id FK "nullable"
        text compliance_state "nullable"
    }
    listing_snapshots {
        uuid id PK
        uuid tenant_id FK
        uuid marketplace_account_id FK
        text marketplace
        uuid listing_id FK "nullable"
        text origin
    }
    marketplace_capabilities {
        uuid id PK
        text marketplace
        text status
        boolean is_current
    }
    optimization_versions {
        uuid id PK
        uuid tenant_id FK
        uuid listing_id FK
        uuid before_version_id FK
        uuid after_version_id FK "nullable"
        uuid before_scan_id FK
        uuid after_scan_id FK "nullable"
        uuid verify_scan_id FK "nullable"
        text state
    }
    evaluation_dimensions ||--o{ evaluation_checks : "marketplace, category, checks_version, dimension"
    health_scans ||--o{ health_check_results : "scan_id"
    health_scans ||--o{ health_issues : "scan_id"
    health_scans |o--o{ health_scans : "previous_scan_id"
    health_scans ||--o{ optimization_versions : "before_scan_id"
    health_scans |o--o{ optimization_versions : "after_scan_id, verify_scan_id"
    job_runs |o--o| health_scans : "job_run_id"
    listing_issues |o--o{ health_issues : "listing_issue_id"
    listing_snapshots |o--o{ health_scans : "snapshot_id"
    listing_versions |o--o{ fix_events : "prior_approved_version_id, version_id"
    listing_versions |o--o{ health_scans : "listing_version_id"
    listing_versions ||--o{ optimization_versions : "before_version_id"
    listing_versions |o--o{ optimization_versions : "after_version_id"
    listings ||--o{ fix_events : "listing_id"
    listings |o--o{ health_scans : "listing_id"
    listings |o--o{ listing_snapshots : "listing_id"
    listings ||--o{ optimization_versions : "listing_id"
    marketplace_accounts ||--o{ listing_snapshots : "marketplace_account_id"
    optimization_versions ||--o{ fix_events : "fix_id"
```

- 9 tables in this domain, 5 from other domains (boxes without columns); 19 relationship lines. `"nullable"` after a column means it may be NULL.
- The `tenant_id -> tenants` line every tenant table has is left out. It is drawn only where it says more: a nullable `tenant_id` (platform rows) or a `tenant_id` primary key (one row per tenant).
- A label lists the child's FK columns. Composite FKs also carry `tenant_id`, so a row can only point at a row of the same tenant.

### Market data (V2): keywords, comparable products and fee tables

The keyword sets a scan stored, the stored competitor refreshes of a listing, and a brand's own marketplace fee tables. Each feature has its own switch.

```mermaid
erDiagram
    comparables {
        uuid id PK
        uuid tenant_id FK
        uuid listing_id FK "nullable"
        uuid product_id FK "nullable"
        uuid marketplace_account_id FK
        uuid job_run_id FK "nullable"
    }
    fee_tables {
        uuid id PK
        uuid tenant_id FK
        text marketplace
        uuid updated_by FK
    }
    listing_keyword_sets {
        uuid id PK
        uuid tenant_id FK
        uuid listing_id FK
        uuid scan_id FK
        uuid listing_version_id FK
        uuid snapshot_id FK "nullable"
    }
    health_scans ||--o| listing_keyword_sets : "scan_id"
    job_runs |o--o| comparables : "job_run_id"
    listing_snapshots |o--o{ listing_keyword_sets : "snapshot_id"
    listing_versions ||--o{ listing_keyword_sets : "listing_version_id"
    listings |o--o{ comparables : "listing_id"
    listings ||--o{ listing_keyword_sets : "listing_id"
    marketplace_accounts ||--o{ comparables : "marketplace_account_id"
    products |o--o{ comparables : "product_id"
    tenant_memberships ||--o{ fee_tables : "updated_by"
```

- 3 tables in this domain, 8 from other domains (boxes without columns); 9 relationship lines. `"nullable"` after a column means it may be NULL.
- The `tenant_id -> tenants` line every tenant table has is left out. It is drawn only where it says more: a nullable `tenant_id` (platform rows) or a `tenant_id` primary key (one row per tenant).
- A label lists the child's FK columns. Composite FKs also carry `tenant_id`, so a row can only point at a row of the same tenant.

### Operations: jobs, imports, auth, publishing ledger

Background job runs, CSV imports, login and OAuth tokens, idempotency keys, rate-limit counters, and the ledger of every submission sent to a marketplace.

```mermaid
erDiagram
    idempotency_keys {
        uuid tenant_id PK, FK
        text key PK
        integer response_status "nullable"
        uuid user_id FK
    }
    import_column_maps {
        uuid id PK
        uuid tenant_id FK
        text status
        uuid created_by_user_id FK
    }
    import_rows {
        uuid id PK
        uuid tenant_id FK
        uuid import_id FK
        text status
        uuid product_id FK "nullable"
    }
    imports {
        uuid id PK
        uuid tenant_id FK
        text status
        uuid job_id FK
        uuid created_by FK
    }
    job_runs {
        uuid id PK
        uuid tenant_id FK
        text kind
        text status
        uuid listing_id FK "nullable"
        uuid parent_job_id FK, UK "nullable"
        uuid created_by FK "nullable"
        uuid batch_id FK "nullable"
    }
    listing_submissions {
        uuid id PK
        uuid tenant_id FK
        uuid listing_id FK
        uuid listing_version_id FK
        text marketplace
        uuid marketplace_account_id FK
        uuid job_id FK
        text outcome
        uuid previous_submission_id FK "nullable"
        uuid requested_by_user_id FK
        text actor_type
    }
    oauth_states {
        uuid id PK
        uuid tenant_id FK
        bytea state_hash UK
        uuid user_id FK
        text marketplace
    }
    publish_field_results {
        uuid id PK
        uuid tenant_id FK
        uuid submission_id FK
        uuid listing_item_id FK
        text status
    }
    rate_limit_counters {
        text bucket_key PK
        timestamptz window_start PK
    }
    refresh_tokens {
        uuid id PK
        uuid tenant_id FK
        uuid user_id FK
        bytea token_hash UK
        uuid replaced_by FK "nullable"
    }
    batches |o--o{ job_runs : "batch_id"
    imports ||--o{ import_rows : "import_id"
    job_runs ||--o{ imports : "job_id"
    job_runs |o--o| job_runs : "parent_job_id"
    job_runs ||--o{ listing_submissions : "job_id"
    listing_items ||--o{ publish_field_results : "listing_item_id"
    listing_submissions |o--o{ listing_submissions : "previous_submission_id"
    listing_submissions ||--o{ publish_field_results : "submission_id"
    listing_versions ||--o{ listing_submissions : "listing_version_id"
    listings |o--o{ job_runs : "listing_id"
    listings ||--o{ listing_submissions : "listing_id"
    marketplace_accounts ||--o{ listing_submissions : "marketplace_account_id"
    products |o--o{ import_rows : "product_id"
    refresh_tokens |o--o{ refresh_tokens : "replaced_by"
    tenant_memberships ||--o{ idempotency_keys : "user_id"
    tenant_memberships ||--o{ import_column_maps : "created_by_user_id"
    tenant_memberships ||--o{ imports : "created_by"
    tenant_memberships |o--o{ job_runs : "created_by"
    tenant_memberships ||--o{ listing_submissions : "requested_by_user_id"
    tenant_memberships ||--o{ oauth_states : "user_id"
    tenant_memberships ||--o{ refresh_tokens : "user_id"
```

- 10 tables in this domain, 7 from other domains (boxes without columns); 21 relationship lines. `"nullable"` after a column means it may be NULL.
- The `tenant_id -> tenants` line every tenant table has is left out. It is drawn only where it says more: a nullable `tenant_id` (platform rows) or a `tenant_id` primary key (one row per tenant).
- A label lists the child's FK columns. Composite FKs also carry `tenant_id`, so a row can only point at a row of the same tenant.

### Audit trail and brand voice

The append-only audit log, and the brand documents whose text is cut into chunks and embedded as vectors for brand-voice search.

```mermaid
erDiagram
    audit_log {
        uuid id PK
        uuid tenant_id FK "nullable"
        text actor_type
        uuid actor_user_id FK "nullable"
    }
    brand_chunks {
        uuid id PK
        uuid tenant_id FK
        boolean is_active
    }
    brand_documents {
        uuid id PK
        uuid tenant_id FK
        text status
        uuid created_by FK
        timestamptz deleted_at "nullable"
    }
    tenant_memberships |o--o{ audit_log : "actor_user_id"
    tenant_memberships ||--o{ brand_documents : "created_by"
    tenants |o--o{ audit_log : "tenant_id"
```

- 3 tables in this domain, 2 from other domains (boxes without columns); 3 relationship lines. `"nullable"` after a column means it may be NULL.
- The `tenant_id -> tenants` line every tenant table has is left out. It is drawn only where it says more: a nullable `tenant_id` (platform rows) or a `tenant_id` primary key (one row per tenant).
- A label lists the child's FK columns. Composite FKs also carry `tenant_id`, so a row can only point at a row of the same tenant.

### Platform-global reference data

Data shared by every tenant and changed only by migrations or operator commands: marketplace category templates, the marketplace error map, the attribute dictionary and the listing status transition table. No `tenant_id`, no RLS, read-only for the app.

```mermaid
erDiagram
    ai_credit_state {
        smallint id PK
        timestamptz paused_at "nullable"
        uuid resumed_by_user_id FK "nullable"
    }
    attribute_columns {
        text table_name PK
        text column_name PK
        text attribute_key FK
    }
    attribute_definitions {
        text key PK
        boolean is_critical
        boolean enabled
    }
    category_attributes {
        text category PK
        text attribute_key PK, FK
        boolean enabled
    }
    category_templates {
        uuid id PK
        text marketplace
        boolean is_current
    }
    listing_status_transitions {
        text from_status PK
        text to_status PK
        text event PK
    }
    marketplace_error_map {
        uuid id PK
        text marketplace
        text severity
        boolean enabled
    }
    marketplace_error_proposals {
        uuid id PK
        text marketplace
        text status
    }
    product_type_definitions {
        uuid id PK
        text marketplace
        boolean is_current
    }
    attribute_definitions ||--o{ attribute_columns : "attribute_key"
    attribute_definitions ||--o{ category_attributes : "attribute_key"
    users |o--o{ ai_credit_state : "resumed_by_user_id"
```

- 9 tables in this domain, 1 from other domains (boxes without columns); 3 relationship lines. `"nullable"` after a column means it may be NULL.
- These tables have no `tenant_id`. Tenant tables point at them (for example `listing_versions.category_template_id`); those lines are in the other domains' diagrams.

## Listing status machine

`listings.status` can only move along the 76 rows of `listing_status_transitions`. The `listings_status_guard` trigger refuses any other move (`INVALID_STATUS_TRANSITION`). This diagram is drawn from those rows.

```mermaid
stateDiagram-v2
    [*] --> created
    approved --> generating : auto_fix, regenerate
    approved --> publishing : publish
    blocked --> generating : auto_fix, regenerate, task_answered
    blocked --> needs_review : task_answered
    blocked --> publishing : resume_publish
    blocked --> validated : task_answered
    created --> generating : generate
    failed --> blocked : corrections_exhausted, fix_not_applied
    failed --> failed : fix_not_applied
    failed --> generating : auto_fix, regenerate
    failed --> publishing : auto_resubmit, retry_publish
    generating --> blocked : corrections_exhausted, fix_not_applied
    generating --> failed : fix_not_applied, generation_failed
    generating --> needs_review : generation_warnings
    generating --> validated : generation_clean
    needs_review --> approved : approve
    needs_review --> blocked : corrections_exhausted, reject
    needs_review --> generating : auto_fix, regenerate, reject_regenerate
    published --> blocked : marketplace_action_required, sync_exhausted
    published --> failed : marketplace_rejected
    published --> generating : auto_fix, regenerate
    publishing --> blocked : marketplace_action_required, submission_attempts_exhausted
    publishing --> failed : submission_failed
    publishing --> published : submission_accepted
    validated --> approved : approve
    validated --> blocked : corrections_exhausted, reject
    validated --> generating : auto_fix, regenerate, reject_regenerate
```

How to read it: a box is a status, an arrow is an allowed move, and the label is the event (`listings.last_event`) that makes it. Three events are left out of the picture to keep it readable; they are listed below.

| Event | From status | To status |
|---|---|---|
| `edit` | `approved` | `blocked`, `needs_review`, `validated` |
| `edit` | `blocked` | `needs_review`, `validated` |
| `edit` | `failed` | `blocked`, `needs_review`, `validated` |
| `edit` | `needs_review` | `blocked`, `validated` |
| `edit` | `published` | `blocked`, `needs_review`, `validated` |
| `edit` | `validated` | `blocked`, `needs_review` |
| `revalidate` | `approved` | `blocked`, `needs_review` |
| `revalidate` | `blocked` | `needs_review`, `validated` |
| `revalidate` | `needs_review` | `blocked`, `validated` |
| `revalidate` | `publishing` | `blocked`, `needs_review` |
| `revalidate` | `validated` | `blocked`, `needs_review` |
| `human_task_opened` | `approved` | `blocked` |
| `human_task_opened` | `blocked` | `blocked` |
| `human_task_opened` | `failed` | `blocked` |
| `human_task_opened` | `generating` | `blocked` |
| `human_task_opened` | `needs_review` | `blocked` |
| `human_task_opened` | `published` | `blocked` |
| `human_task_opened` | `validated` | `blocked` |

Who may fire an event (`actor`): `any`: human_task_opened, revalidate, submission_failed; `user`: approve, edit, generate, publish, regenerate, reject, reject_regenerate, resume_publish, retry_publish, task_answered; `worker`: auto_fix, auto_resubmit, corrections_exhausted, fix_not_applied, generation_clean, generation_failed, generation_warnings, human_task_opened, marketplace_action_required, marketplace_rejected, submission_accepted, submission_attempts_exhausted, sync_exhausted. `user` needs a signed-in person, `worker` a background job, `any` either.

An event under two actors has a different actor on different rows: `human_task_opened` is `any` from `approved`, `blocked`, `failed`, `needs_review`, `published`, `validated` and `worker` from `generating`.

## Table catalog

Every table, alphabetically inside its domain. **Tenant-scoped** means the table has a `tenant_id` column and row-level security (RLS) is enabled and forced, so the app role sees only the current tenant's rows. CHECK names come from the migrations; an "allowed values" note is read from a `col IN (...)` CHECK.

### Tenancy and identity tables

#### `invitations`

A pending invite of an email address to a brand with a role. Only the sha256 of the invite token is stored.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `invitations_hash`, `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `email` | text | no |  |  |
| `role` | text | no |  | allowed: `owner`, `operator`, `reviewer`, `admin` |
| `token_hash` | bytea | no |  | unique; sha256 of the raw token; never granted to the read-only roles. |
| `invited_by_user_id` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `expires_at` | timestamptz | no |  |  |
| `accepted_at` | timestamptz | yes |  |  |
| `accepted_user_id` | uuid | yes |  | FK -> `users.id` |
| `revoked_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_invitations`: (id)
- Unique `uq_invitations_tenant_id_id`: (tenant_id, id)
- Unique `uq_invitations_token_hash`: (token_hash)
- Unique index `uq_invitations_pending`: (tenant_id, email) WHERE accepted_at IS NULL AND revoked_at IS NULL

Composite foreign keys:

- `fk_invitations_invited_by_user_id`: (tenant_id, invited_by_user_id) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_invitations_accepted_revoked`, `ck_invitations_email`, `ck_invitations_role`, `ck_invitations_token_hash`.

Triggers: `set_updated_at` (before update).

#### `login_flows`

One Google sign-in between the browser's redirects (0012; ADR-0020). A platform table: no tenant_id and not TenantScoped; FORCE RLS lets app_rw read and delete only the row whose flow_hash is app.token_hash. Hashes, the verifier and the identity are never granted to the read-only roles.

**Tenant-scoped:** no `tenant_id`, but RLS is enabled and forced. **RLS policies:** `lf_hash_delete`, `lf_hash_select`, `lf_insert`, `t_migrator`, `t_platform`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `phase` | text | no |  | allowed: `authorize`, `handle`, `details`, `link` |
| `flow_hash` | bytea | no |  | unique |
| `binding_hash` | bytea | no |  |  |
| `code_verifier` | text | yes |  |  |
| `nonce_hash` | bytea | yes |  |  |
| `sub` | text | yes |  |  |
| `email` | text | yes |  |  |
| `hd` | text | yes |  |  |
| `display_name` | text | yes |  |  |
| `given_name` | text | yes |  |  |
| `family_name` | text | yes |  |  |
| `expires_at` | timestamptz | no |  |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_login_flows`: (id)
- Unique `uq_login_flows_flow_hash`: (flow_hash)
- Index `ix_login_flows_expires_at`: (expires_at)

CHECK constraints: `ck_login_flows_bounds`, `ck_login_flows_hashes`, `ck_login_flows_phase`, `ck_login_flows_phase_columns`.

#### `mfa_challenges`

A sign-in second step, found by the sha256 of its opaque token.

**Tenant-scoped:** no `tenant_id`, but RLS is enabled and forced. **RLS policies:** `mc_hash`, `mc_self`, `t_migrator`, `t_platform`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `challenge_hash` | bytea | no |  | unique |
| `user_id` | uuid | no |  | FK -> `users.id`, ON DELETE CASCADE |
| `purpose` | text | no |  | allowed: `login`, `enroll`, `password_change` |
| `amr` | text[] | no |  |  |
| `attempts` | smallint | no | `0` |  |
| `expires_at` | timestamptz | no |  |  |
| `consumed_at` | timestamptz | yes |  |  |
| `mfa_at` | timestamptz | yes |  |  |
| `ip` | inet | yes |  |  |
| `user_agent` | text | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `link_google_sub` | text | yes |  | 0012 (ADR-0020): a Google account to link once this password sign-in finishes |
| `trust_device` | boolean | yes |  | 0013 (ADR-0023): "trust this browser", chosen at the code step (NULL = false) |

Keys and indexes:

- Primary key `pk_mfa_challenges`: (id)
- Unique `uq_mfa_challenges_challenge_hash`: (challenge_hash)
- Index `ix_mfa_challenges_user_id`: (user_id)

CHECK constraints: `ck_mfa_challenges_amr`, `ck_mfa_challenges_attempts`, `ck_mfa_challenges_challenge_hash`, `ck_mfa_challenges_link_google_sub`, `ck_mfa_challenges_mfa_at`, `ck_mfa_challenges_purpose`, `ck_mfa_challenges_trust_device`, `ck_mfa_challenges_user_agent`.

#### `password_reset_links`

A copied password reset link (0017; ADR-0029): one live link per member, 24 hours, used or revoked once. The CHECKs live only in the revision.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `password_reset_links_hash`, `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `user_id` | uuid | no |  | FK -> `tenant_memberships.user_id` |
| `token_hash` | bytea | no |  | unique; sha256 of the raw token; never granted to the read-only roles. |
| `issued_by_user_id` | uuid | no |  | FK -> `tenant_memberships.user_id` |
| `expires_at` | timestamptz | no |  |  |
| `used_at` | timestamptz | yes |  |  |
| `revoked_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_password_reset_links`: (id)
- Unique `uq_password_reset_links_tenant_id_id`: (tenant_id, id)
- Unique `uq_password_reset_links_token_hash`: (token_hash)
- Unique index `uq_password_reset_links_live`: (tenant_id, user_id) WHERE used_at IS NULL AND revoked_at IS NULL

Composite foreign keys:

- `fk_password_reset_links_issued_by_user_id`: (tenant_id, issued_by_user_id) -> `tenant_memberships` (tenant_id, user_id)
- `fk_password_reset_links_user_id`: (tenant_id, user_id) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_password_reset_links_token_hash`, `ck_password_reset_links_ttl`, `ck_password_reset_links_used_revoked`.

#### `signup_requests`

A self-serve brand sign-up awaiting a platform admin (0010; ADR-0019). A platform table: no tenant_id and not TenantScoped; created_tenant_id is set on approve.

**Tenant-scoped:** no `tenant_id`, but RLS is enabled and forced. **RLS policies:** `sr_admin`, `sr_handle_select`, `sr_self_insert`, `sr_self_select`, `t_migrator`, `t_platform`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `user_id` | uuid | no |  | FK -> `users.id`, ON DELETE CASCADE |
| `brand_name` | text | no |  |  |
| `owner_name` | text | no |  |  |
| `phone` | text | yes |  |  |
| `website` | text | yes |  |  |
| `status` | text | no | `'pending'` | allowed: `pending`, `approved`, `rejected` |
| `reason` | text | yes |  |  |
| `decided_by_user_id` | uuid | yes |  | FK -> `users.id` |
| `decided_at` | timestamptz | yes |  |  |
| `created_tenant_id` | uuid | yes |  | FK -> `tenants.id`, ON DELETE SET NULL |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |
| `verified_via` | text | yes |  | 0012 (ADR-0020): google when Google verified the applicant's email; set at insert only |
| `status_handle_hash` | bytea | yes |  | 0030 (ADR-0019 amendment): the sha256 of the applicant's status handle and its expiry, written only by app_set_signup_status_handle; never granted to the read-only roles |
| `status_handle_expires_at` | timestamptz | yes |  |  |
| `info_question` | text | yes |  | 0033 (ADR-0019 amendment, client item 2): one question a platform admin asks while the request stays pending, and the applicant's one reply (written only by app_reply_signup_info); never granted to the read-only roles |
| `info_asked_at` | timestamptz | yes |  |  |
| `info_reply` | text | yes |  |  |
| `info_replied_at` | timestamptz | yes |  |  |

Keys and indexes:

- Primary key `pk_signup_requests`: (id)
- Index `ix_signup_requests_status_created_at`: (status, created_at, id)
- Index `ix_signup_requests_user_id`: (user_id, created_at)
- Unique index `uq_signup_requests_pending`: (user_id) WHERE status = 'pending'
- Unique index `uq_signup_requests_status_handle_hash`: (status_handle_hash) WHERE status_handle_hash IS NOT NULL - 0030 (ADR-0019 amendment): the poll finds the one request by its handle's hash

CHECK constraints: `ck_signup_requests_bounds`, `ck_signup_requests_decided`, `ck_signup_requests_info`, `ck_signup_requests_status`, `ck_signup_requests_status_handle`, `ck_signup_requests_verified_via`.

Triggers: `set_updated_at` (before update), `signup_requests_info_guard` (before insert or update of info_question, info_asked_at), `signup_requests_status_handle_guard` (before insert), `signup_requests_verified_via_guard` (before insert or update of verified_via).

#### `tenant_memberships`

A person's role in one brand (owner, operator, reviewer, admin). Actor columns elsewhere (who generated, approved, decided) point here, so an actor is always a member of the same tenant.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `memberships_own`, `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `user_id` | uuid | no |  | FK -> `users.id`, ON DELETE RESTRICT |
| `role` | text | no |  | allowed: `owner`, `operator`, `reviewer`, `admin` |
| `is_active` | boolean | no | `true` |  |
| `deactivated_at` | timestamptz | yes |  |  |
| `invited_by_user_id` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `last_used_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_tenant_memberships`: (id)
- Unique `uq_tenant_memberships_tenant_id_id`: (tenant_id, id)
- Unique `uq_tenant_memberships_tenant_id_user_id`: (tenant_id, user_id)
- Index `ix_tenant_memberships_user_id_active`: (user_id) WHERE is_active

Composite foreign keys:

- `fk_tenant_memberships_invited_by_user_id`: (tenant_id, invited_by_user_id) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_tenant_memberships_role`.

Triggers: `last_owner_guard` (after update or delete, checked at commit), `set_updated_at` (before update).

#### `tenants`

One row per brand (tenant). Holds the brand's lifecycle status (trial, active, suspended, offboarded), plan, brand voice basics and the purge dates. Every tenant row in every other table points here.

**Tenant-scoped:** yes, on its own `id` (RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`, `tenants_platform_admin`, `tenants_switcher`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `name` | text | no |  |  |
| `slug` | text | no |  | unique |
| `tone` | text | yes |  |  |
| `guidelines` | jsonb | yes |  |  |
| `glossary` | jsonb | yes |  |  |
| `status` | text | no |  | allowed: `trial`, `active`, `suspended`, `offboarded` |
| `plan` | text | yes |  |  |
| `trial_ends_at` | timestamptz | yes |  |  |
| `auto_publish` | boolean | no | `false` |  |
| `owner_self_approval` | boolean | no | `false` | 0030 (ADR-0031): an owner may approve its own listings; off by default |
| `auto_fix_enabled` | boolean | no | `true` | 0038 (client item 20): Kuinn applies safe listing fixes by itself; on by default |
| `llm_daily_budget_usd` | numeric(10,2) | yes |  |  |
| `offboarded_at` | timestamptz | yes |  |  |
| `purge_after` | timestamptz | yes |  |  |
| `data_purged_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_tenants`: (id)
- Unique `uq_tenants_slug`: (slug)

CHECK constraints: `ck_tenants_auto_publish`, `ck_tenants_glossary`, `ck_tenants_guidelines`, `ck_tenants_llm_daily_budget_usd`, `ck_tenants_offboarded`, `ck_tenants_slug`, `ck_tenants_status`, `ck_tenants_trial`.

Triggers: `set_updated_at` (before update).

#### `trusted_devices`

A trusted browser (0013; ADR-0023): one per browser and user, found by the sha256 of its random token, which changes on every use (the previous hash catches a replayed one). A platform table under FORCE RLS (td_self); the hashes are never loaded unless asked for and never granted to the read-only roles.

**Tenant-scoped:** no `tenant_id`, but RLS is enabled and forced. **RLS policies:** `t_migrator`, `t_platform`, `td_self`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `user_id` | uuid | no |  | FK -> `users.id`, ON DELETE CASCADE |
| `token_hash` | bytea | no |  | unique |
| `prev_token_hash` | bytea | yes |  |  |
| `method` | text | no |  |  |
| `label` | text | no |  |  |
| `trusted_at` | timestamptz | no |  |  |
| `expires_at` | timestamptz | no |  |  |
| `last_used_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_trusted_devices`: (id)
- Unique `uq_trusted_devices_token_hash`: (token_hash)
- Index `ix_trusted_devices_expires_at`: (expires_at)
- Index `ix_trusted_devices_user_id_created_at`: (user_id, created_at)

CHECK constraints: `ck_trusted_devices_expiry`, `ck_trusted_devices_hashes`, `ck_trusted_devices_label`, `ck_trusted_devices_method`.

Triggers: `trusted_devices_guard` (before insert or update).

#### `user_mfa_factors`

A TOTP factor: one pending and one active per user. The secret is one sealed envelope blob (app.core.crypto.seal_bytes), never loaded unless asked for.

**Tenant-scoped:** no `tenant_id`, but RLS is enabled and forced. **RLS policies:** `t_migrator`, `t_platform`, `umf_self`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `user_id` | uuid | no |  | FK -> `users.id`, ON DELETE CASCADE |
| `kind` | text | no | `'totp'` |  |
| `status` | text | no | `'pending'` | allowed: `pending`, `active` |
| `secret_blob` | bytea | no |  |  |
| `key_version` | text | no |  |  |
| `last_used_step` | bigint | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `confirmed_at` | timestamptz | yes |  |  |
| `last_used_at` | timestamptz | yes |  |  |

Keys and indexes:

- Primary key `pk_user_mfa_factors`: (id)
- Unique index `uq_user_mfa_factors_active`: (user_id, kind) WHERE status = 'active'
- Unique index `uq_user_mfa_factors_pending`: (user_id, kind) WHERE status = 'pending'

CHECK constraints: `ck_user_mfa_factors_key_version`, `ck_user_mfa_factors_kind`, `ck_user_mfa_factors_secret_blob`, `ck_user_mfa_factors_status`.

Triggers: `user_mfa_factors_guard` (before insert or update).

#### `user_password_history`

A previous password hash: the 9 before the current one are kept.

**Tenant-scoped:** no `tenant_id`, but RLS is enabled and forced. **RLS policies:** `t_migrator`, `t_platform`, `uph_self`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `user_id` | uuid | no |  | FK -> `users.id`, ON DELETE CASCADE |
| `hashed_password` | text | no |  |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_user_password_history`: (id)
- Index `ix_user_password_history_user_id_created_at`: (user_id, created_at DESC)

CHECK constraints: none.

#### `user_recovery_codes`

One recovery code: sha256(user_id || code) only, used once.

**Tenant-scoped:** no `tenant_id`, but RLS is enabled and forced. **RLS policies:** `t_migrator`, `t_platform`, `urc_self`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `user_id` | uuid | no |  | FK -> `users.id`, ON DELETE CASCADE |
| `code_hash` | bytea | no |  | unique |
| `used_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_user_recovery_codes`: (id)
- Unique `uq_user_recovery_codes_code_hash`: (code_hash)
- Index `ix_user_recovery_codes_user_id`: (user_id) WHERE used_at IS NULL

CHECK constraints: `ck_user_recovery_codes_code_hash`.

#### `users`

One global login per person (email + password hash). Not tenant-scoped: a person reaches a brand only through a membership.

**Tenant-scoped:** no `tenant_id`, but RLS is enabled and forced. **RLS policies:** `t_migrator`, `t_platform`, `users_login`, `users_platform_admin`, `users_self`, `users_signup`, `users_teammates`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `email` | text | no |  |  |
| `hashed_password` | text | yes |  | argon2id; never loaded unless asked for, never granted to the read-only roles. |
| `auth_provider` | text | yes |  |  |
| `is_active` | boolean | no | `true` |  |
| `display_name` | text | yes |  |  |
| `email_verified_at` | timestamptz | yes |  |  |
| `last_login_at` | timestamptz | yes |  |  |
| `erased_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |
| `is_platform_admin` | boolean | no | `false` | 0010: set only by staff (user make-admin); a trigger refuses any other writer. |
| `failed_auth_count` | integer | no | `0` | 0011 (DPP-1): the lockout counter and lock move only through the definer functions. |
| `locked_until` | timestamptz | yes |  |  |
| `mfa_last_changed_at` | timestamptz | yes |  |  |
| `password_changed_at` | timestamptz | no | `now()` |  |
| `password_must_change` | boolean | no | `false` |  |
| `google_sub` | text | yes |  | 0012 (ADR-0020): the linked Google account's sub; written only by the definer functions (users_credential_guard), never granted to the read-only roles. |
| `email_unverified` | boolean | no | `false` | 0026 (V1 hardening #12): an account made from a copied invite link with a password; a Google sign-in with the same verified email clears it. Such an account cannot approve. |

Keys and indexes:

- Primary key `pk_users`: (id)
- Unique index `uq_users_email_lower`: (lower(email))
- Unique index `uq_users_google_sub`: (google_sub) WHERE google_sub IS NOT NULL - 0012 (Google sign-in, ADR-0020): one Google account per user, one user per account

CHECK constraints: `ck_users_credential`, `ck_users_email`, `ck_users_failed_auth_count`, `ck_users_google_sub`.

Triggers: `set_updated_at` (before update), `users_auth_state_guard` (before insert or update of failed_auth_count, locked_until), `users_credential_guard` (before insert or update of google_sub, auth_provider, email_verified_at), `users_platform_admin_guard` (before insert or update of is_platform_admin).

### Catalog: products and variants tables

#### `category_requests`

The seller's own words for a category Kuinn does not offer (v2-7 P4), at most one row per product (the partial unique; the repository's upsert replaces the words in place) and any number without a product. words and words_key are never granted to the read roles.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `product_id` | uuid | yes |  | FK -> `products.id` |
| `words` | text | no |  | the seller's text (1..120, trimmed, NFC) and its casefolded key (1..360) |
| `words_key` | text | no |  |  |
| `created_by` | uuid | no |  | FK -> `tenant_memberships.user_id` |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_category_requests`: (id)
- Unique `uq_category_requests_tenant_id_id`: (tenant_id, id)
- Index `ix_category_requests_created`: (tenant_id, created_at)
- Index `ix_category_requests_created_by`: (tenant_id, created_by)
- Unique index `uq_category_requests_product`: (tenant_id, product_id) WHERE product_id IS NOT NULL

Composite foreign keys:

- `fk_category_requests_product_id`: (tenant_id, product_id) -> `products` (tenant_id, id)
- `fk_category_requests_created_by`: (tenant_id, created_by) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_category_requests_words`, `ck_category_requests_words_key`.

Triggers: `set_updated_at` (before update).

#### `product_colourways`

One colour of a style. Variants, images and matrix cells of that colour point to it.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `style_product_id` | uuid | no |  | FK -> `products.id`, ON DELETE RESTRICT |
| `attributes` | jsonb | no |  |  |
| `colour_key` | text | no | generated (stored) |  |
| `colour_sku` | text | yes |  |  |
| `position` | smallint | no |  |  |
| `deleted_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_product_colourways`: (id)
- Unique `uq_product_colourways_id_style_product_id`: (id, style_product_id) - the target of the same-style composite foreign keys from variant_matrix_cells and images
- Unique `uq_product_colourways_tenant_id_id`: (tenant_id, id)
- Index `ix_product_colourways_tenant_id_style_product_id`: (tenant_id, style_product_id)
- Unique index `uq_product_colourways_tenant_id_colour_sku`: (tenant_id, colour_sku) WHERE colour_sku IS NOT NULL AND deleted_at IS NULL
- Unique index `uq_product_colourways_tenant_id_style_product_id_colour_key`: (tenant_id, style_product_id, colour_key) WHERE deleted_at IS NULL

Composite foreign keys:

- `fk_product_colourways_style_product_id`: (tenant_id, style_product_id) -> `products` (tenant_id, id) ON DELETE RESTRICT

CHECK constraints: `ck_product_colourways_attributes`, `ck_product_colourways_colour_key`, `ck_product_colourways_colour_sku`.

Triggers: `facts_guard` (before insert or update of attributes), `set_updated_at` (before update).

#### `products`

A seller product: a standalone product, a style (family parent, has a `variation_theme`) or a variant (has `parent_product_id`). Also holds the typed product facts (price, tax, origin, legal parties, identifiers, dimensions) and their provenance.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `sku` | text | no |  |  |
| `title` | text | no |  |  |
| `status` | text | no | `'draft'` | allowed: `draft`, `active` |
| `category` | text | yes |  | NULL until the seller confirms one |
| `brand_name` | text | yes |  |  |
| `style_number` | text | yes |  |  |
| `sub_category` | text | yes |  |  |
| `product_type` | text | yes |  |  |
| `gender` | text | yes |  | allowed: `men`, `women`, `unisex`, `boys`, `girls`, `baby` |
| `stock_ref` | text | yes |  |  |
| `description` | text | yes |  | Seller text: untrusted prompt data. |
| `source_image_urls` | jsonb | no | `'[]'::jsonb` |  |
| `parent_product_id` | uuid | yes |  | FK -> `products.id`, ON DELETE RESTRICT |
| `variation_theme` | text | yes |  | allowed: `size`, `color`, `size_color` |
| `size_run` | text[] | yes |  |  |
| `variant_attributes` | jsonb | no | `'{}'::jsonb` |  |
| `variant_key` | text | yes |  |  |
| `category_suggestion` | jsonb | yes |  | the classifier's suggestion: model text, never granted to app_platform_ro |
| `mrp` | numeric(12,2) | yes |  | fact columns; each non-null one has its provenance key |
| `selling_price` | numeric(12,2) | yes |  |  |
| `currency` | text | no | `'INR'` |  |
| `tax_rate` | numeric(5,2) | yes |  |  |
| `hsn_code` | text | yes |  |  |
| `country_of_origin` | text | yes |  |  |
| `generic_name` | text | yes |  |  |
| `net_quantity` | numeric(10,3) | yes |  |  |
| `net_quantity_unit` | text | yes |  | allowed: `N`, `U`, `pair`, `set`, `g`, `kg`, `m`, `cm` |
| `manufacturer_party_id` | uuid | yes |  | FK -> `business_parties.id`, ON DELETE RESTRICT |
| `marketer_party_id` | uuid | yes |  | FK -> `business_parties.id`, ON DELETE RESTRICT |
| `packer_party_id` | uuid | yes |  | FK -> `business_parties.id`, ON DELETE RESTRICT |
| `importer_party_id` | uuid | yes |  | FK -> `business_parties.id`, ON DELETE RESTRICT |
| `consumer_care_party_id` | uuid | yes |  | FK -> `business_parties.id`, ON DELETE RESTRICT |
| `identifier_type` | text | yes |  | allowed: `gtin`, `ean`, `upc` |
| `identifier_value` | text | yes |  |  |
| `identifier_status` | text | yes |  | allowed: `provided`, `exempt`, `not_applicable` |
| `package_length_cm` | numeric(7,2) | yes |  |  |
| `package_breadth_cm` | numeric(7,2) | yes |  |  |
| `package_height_cm` | numeric(7,2) | yes |  |  |
| `package_weight_g` | integer | yes |  |  |
| `product_weight_g` | integer | yes |  |  |
| `attributes` | jsonb | no | `'{}'::jsonb` |  |
| `provenance` | jsonb | no | `'{}'::jsonb` |  |
| `photo_rejections` | jsonb | no | `'{}'::jsonb` | 0020 (SI9): {V1 photo key: the rejected value}; never part of ProductFacts or the digest |
| `created_by` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `deleted_at` | timestamptz | yes |  |  |
| `archived_at` | timestamptz | yes |  | 0039: "Archive product" (Chrome pass 2): out of the list, listings archived, reversible |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_products`: (id)
- Unique `products_tenant_sku_idx`: (tenant_id, sku)
- Unique `uq_products_tenant_id_id`: (tenant_id, id)
- Index `ix_products_keyset`: (tenant_id, created_at DESC, id DESC) WHERE deleted_at IS NULL
- Index `ix_products_tenant_id_parent_product_id`: (tenant_id, parent_product_id)
- Unique index `products_identifier_uq`: (tenant_id, lpad(identifier_value, 14, '0')) WHERE identifier_value IS NOT NULL AND deleted_at IS NULL
- Unique index `uq_products_tenant_id_parent_product_id_variant_key`: (tenant_id, parent_product_id, variant_key) WHERE parent_product_id IS NOT NULL AND deleted_at IS NULL

Composite foreign keys:

- `fk_products_consumer_care_party_id`: (tenant_id, consumer_care_party_id) -> `business_parties` (tenant_id, id) ON DELETE RESTRICT
- `fk_products_importer_party_id`: (tenant_id, importer_party_id) -> `business_parties` (tenant_id, id) ON DELETE RESTRICT
- `fk_products_manufacturer_party_id`: (tenant_id, manufacturer_party_id) -> `business_parties` (tenant_id, id) ON DELETE RESTRICT
- `fk_products_marketer_party_id`: (tenant_id, marketer_party_id) -> `business_parties` (tenant_id, id) ON DELETE RESTRICT
- `fk_products_packer_party_id`: (tenant_id, packer_party_id) -> `business_parties` (tenant_id, id) ON DELETE RESTRICT
- `fk_products_parent_product_id`: (tenant_id, parent_product_id) -> `products` (tenant_id, id) ON DELETE RESTRICT
- `fk_products_created_by`: (tenant_id, created_by) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_price_le_mrp`, `ck_products_attributes`, `ck_products_attributes_iff_parent`, `ck_products_brand_name`, `ck_products_category`, `ck_products_category_suggestion`, `ck_products_country_of_origin`, `ck_products_currency`, `ck_products_dims_all_or_none`, `ck_products_gender`, `ck_products_generic_name`, `ck_products_hsn_code`, `ck_products_identifier_not_on_style`, `ck_products_identifier_pair`, `ck_products_identifier_provided`, `ck_products_identifier_status`, `ck_products_identifier_type`, `ck_products_identifier_valid`, `ck_products_mrp`, `ck_products_net_quantity`, `ck_products_net_quantity_pair`, `ck_products_net_quantity_unit`, `ck_products_not_own_parent`, `ck_products_package_breadth_cm`, `ck_products_package_height_cm`, `ck_products_package_length_cm`, `ck_products_package_weight_g`, `ck_products_photo_rejections`, `ck_products_product_type`, `ck_products_product_weight_g`, `ck_products_provenance`, `ck_products_selling_price`, `ck_products_size_run`, `ck_products_sku`, `ck_products_source_image_urls`, `ck_products_status`, `ck_products_stock_ref`, `ck_products_style_number`, `ck_products_style_owned`, `ck_products_sub_category`, `ck_products_tax_rate`, `ck_products_theme_on_style`, `ck_products_title`, `ck_products_typed_facts_sourced`, `ck_products_variant_attributes`, `ck_products_variation_theme`.

Triggers: `facts_guard` (before insert or update of attributes, provenance, title and 30 more columns), `set_updated_at` (before update), `variant_guard` (before insert or update), `variant_matrix_complete` (after insert or update, checked at commit).

#### `sku_counters`

The last number handed out per SKU code (0029, client feedback 11 Nov): code is <BRAND>-<CATEGORY> and last_value only grows, so a made SKU is never offered twice.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `code` | text | no |  |  |
| `last_value` | bigint | no |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_sku_counters`: (id)
- Unique `uq_sku_counters_tenant_id_code`: (tenant_id, code)
- Unique `uq_sku_counters_tenant_id_id`: (tenant_id, id)

CHECK constraints: `ck_sku_counters_code`, `ck_sku_counters_last_value`.

Triggers: `set_updated_at` (before update).

#### `variant_matrix_cells`

One cell of a style's size x colour grid: is that combination available, and which variant product sells it. A trigger keeps the matrix complete.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `style_product_id` | uuid | no |  | FK -> `products.id`, ON DELETE RESTRICT |
| `colourway_id` | uuid | yes |  | FK -> `product_colourways.id`, ON DELETE RESTRICT |
| `size_key` | text | yes |  |  |
| `availability` | text | no |  | allowed: `available`, `unavailable` |
| `variant_product_id` | uuid | yes |  | FK -> `products.id`, ON DELETE RESTRICT |
| `unavailable_reason` | text | yes |  |  |
| `source` | text | no |  | allowed: `seller`, `pim`, `marketplace`, `derived` |
| `evidence_ref` | text | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_variant_matrix_cells`: (id)
- Unique `uq_variant_matrix_cells_tenant_id_id`: (tenant_id, id)
- Unique `uq_variant_matrix_cells_tenant_id_variant_product_id`: (tenant_id, variant_product_id)
- Unique `vmc_cell_uq`: (tenant_id, style_product_id, colourway_id, size_key)
- Index `ix_variant_matrix_cells_tenant_id_style_product_id`: (tenant_id, style_product_id)

Composite foreign keys:

- `fk_variant_matrix_cells_colourway_id_style_product_id`: (colourway_id, style_product_id) -> `product_colourways` (id, style_product_id) ON DELETE RESTRICT
- `fk_variant_matrix_cells_style_product_id`: (tenant_id, style_product_id) -> `products` (tenant_id, id) ON DELETE RESTRICT
- `fk_variant_matrix_cells_variant_product_id`: (tenant_id, variant_product_id) -> `products` (tenant_id, id) ON DELETE RESTRICT

CHECK constraints: `ck_variant_matrix_cells_availability`, `ck_variant_matrix_cells_available_variant`, `ck_variant_matrix_cells_derived_not_provided`, `ck_variant_matrix_cells_one_axis`, `ck_variant_matrix_cells_size_key`, `ck_variant_matrix_cells_source`, `ck_variant_matrix_cells_unavailable_reason`.

Triggers: `set_updated_at` (before update), `variant_matrix_complete` (after insert or update or delete, checked at commit), `variant_matrix_guard` (before insert or update).

### Catalog assets: images, marketplace accounts, batches tables

#### `batch_items`

One bulk-draft item of a generate batch (0046; DOC:302-305): a product on a marketplace, its state, skip reason, error (temporary or permanent), tries, backoff time and cost. Kept with its batch after job_runs is pruned (job_run_id is a soft reference); deleting the listing clears only listing_id. app_rw updates the progress columns only; only the purges delete.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `batch_id` | uuid | no |  | FK -> `batches.id` |
| `position` | integer | no |  |  |
| `product_id` | uuid | no |  | FK -> `products.id` |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart` |
| `state` | text | no | `'queued'` | allowed: `queued`, `drafting`, `drafted`, `failed`, `skipped` |
| `skip_reason` | text | yes |  |  |
| `error_code` | text | yes |  |  |
| `retryable` | boolean | yes |  |  |
| `message` | text | yes |  | the seller-facing reason: never granted to the read roles |
| `listing_id` | uuid | yes |  | FK -> `listings.id`, ON DELETE SET NULL (listing_id) |
| `job_run_id` | uuid | yes |  |  |
| `attempts` | smallint | no | `0` |  |
| `next_attempt_at` | timestamptz | yes |  |  |
| `cost_usd` | numeric(12,6) | no | `0` |  |
| `finished_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_batch_items`: (id)
- Unique `uq_batch_items_item`: (tenant_id, batch_id, product_id, marketplace)
- Unique `uq_batch_items_position`: (tenant_id, batch_id, position)
- Unique `uq_batch_items_tenant_id_id`: (tenant_id, id)
- Index `ix_batch_items_job`: (tenant_id, job_run_id) WHERE job_run_id IS NOT NULL
- Index `ix_batch_items_listing`: (tenant_id, listing_id) WHERE listing_id IS NOT NULL
- Index `ix_batch_items_retry`: (tenant_id, next_attempt_at) WHERE state = 'queued' AND next_attempt_at IS NOT NULL
- Index `ix_batch_items_state`: (tenant_id, batch_id, state, position)

Composite foreign keys:

- `fk_batch_items_batch_id`: (tenant_id, batch_id) -> `batches` (tenant_id, id)
- `fk_batch_items_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id) ON DELETE SET NULL (listing_id)
- `fk_batch_items_product_id`: (tenant_id, product_id) -> `products` (tenant_id, id)

CHECK constraints: `ck_batch_items_attempts`, `ck_batch_items_cost_usd`, `ck_batch_items_drafting`, `ck_batch_items_error_code`, `ck_batch_items_failed`, `ck_batch_items_finished_at`, `ck_batch_items_marketplace`, `ck_batch_items_message`, `ck_batch_items_next_attempt_at`, `ck_batch_items_position`, `ck_batch_items_retryable`, `ck_batch_items_skip_reason`, `ck_batch_items_skipped`, `ck_batch_items_state`.

Triggers: `set_updated_at` (before update).

#### `batches`

Groups the items of one bulk action (generate, regenerate, approve, reject, publish, status refresh) so results can be reported together.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `kind` | text | no |  | allowed: `generate`, `regenerate`, `approve`, `reject`, `publish`, `status_refresh` |
| `item_count` | integer | no |  |  |
| `created_by_user_id` | uuid | no |  | FK -> `tenant_memberships.user_id` |
| `import_id` | uuid | yes |  | soft reference to `imports.id` (no foreign key); set only on a generate batch |
| `request_id` | text | yes | set by the app on insert |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_batches`: (id)
- Unique `uq_batches_tenant_id_id`: (tenant_id, id)
- Index `ix_batches_tenant_id_created_at`: (tenant_id, created_at DESC, id DESC)

Composite foreign keys:

- `fk_batches_created_by_user_id`: (tenant_id, created_by_user_id) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_batches_import_id`, `ck_batches_item_count`, `ck_batches_kind`.

#### `image_candidates`

A proposed product image (SI7). Never read by the images readers: it becomes an image only when the seller accepts it.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `product_id` | uuid | no |  | FK -> `products.id` |
| `colourway_id` | uuid | yes |  | FK -> `product_colourways.id`, ON DELETE RESTRICT |
| `source_image_id` | uuid | yes |  | FK -> `images.id` |
| `kind` | text | no |  | allowed: `white_background`, `fix`, `size_chart` |
| `status` | text | no | `'queued'` | allowed: `queued`, `ready`, `failed`, `accepted`, `rejected` |
| `failure_reason` | text | yes |  | allowed: `fidelity`, `not_white`, `too_small`, `source_unusable`, `no_size_chart`, `model_failed`, `credit_used_up`, `budget`, `source_changed` |
| `source_hash` | text | no |  | sha256 of the source's clean copy (or of the size chart); never granted to the read roles |
| `generator_key` | text | no |  |  |
| `storage_key` | text | yes |  |  |
| `mime_type` | text | yes |  |  |
| `width_px` | integer | yes |  |  |
| `height_px` | integer | yes |  |  |
| `fidelity_json` | jsonb | yes |  |  |
| `served_provider` | text | yes |  |  |
| `agent_run_id` | uuid | yes |  | soft reference, no FK: agent_runs is pruned at 13 months, a candidate lives with its product |
| `cost_usd` | numeric(12,6) | no | `0` |  |
| `job_id` | uuid | yes |  |  |
| `accepted_image_id` | uuid | yes |  | FK -> `images.id` |
| `created_by` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `decided_by` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `decided_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_image_candidates`: (id)
- Unique `uq_image_candidates_tenant_id_id`: (tenant_id, id)
- Index `ix_image_candidates_product`: (tenant_id, product_id, created_at DESC)
- Index `ix_image_candidates_tenant_id_created_at`: (tenant_id, created_at)
- Unique index `uq_image_candidates_cache`: (tenant_id, product_id, kind, source_hash, generator_key) WHERE status <> 'accepted' AND NOT (status = 'failed' AND failure_reason IN ('model_failed', 'credit_used_up', 'budget', 'source_changed'))

Composite foreign keys:

- `fk_image_candidates_accepted_image_id`: (tenant_id, accepted_image_id) -> `images` (tenant_id, id)
- `fk_image_candidates_source_image_id`: (tenant_id, source_image_id) -> `images` (tenant_id, id)
- `fk_image_candidates_colourway_id_product_id`: (colourway_id, product_id) -> `product_colourways` (id, style_product_id) ON DELETE RESTRICT
- `fk_image_candidates_colourway_id`: (tenant_id, colourway_id) -> `product_colourways` (tenant_id, id) ON DELETE RESTRICT
- `fk_image_candidates_product_id`: (tenant_id, product_id) -> `products` (tenant_id, id)
- `fk_image_candidates_created_by`: (tenant_id, created_by) -> `tenant_memberships` (tenant_id, user_id)
- `fk_image_candidates_decided_by`: (tenant_id, decided_by) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_image_candidates_accepted`, `ck_image_candidates_cost_usd`, `ck_image_candidates_dimensions`, `ck_image_candidates_failed`, `ck_image_candidates_failure_reason`, `ck_image_candidates_fidelity_json`, `ck_image_candidates_generator_key`, `ck_image_candidates_kind`, `ck_image_candidates_mime_type`, `ck_image_candidates_served_provider`, `ck_image_candidates_source`, `ck_image_candidates_source_hash`, `ck_image_candidates_status`, `ck_image_candidates_stored`.

Triggers: `set_updated_at` (before update).

#### `images`

One product image. The bytes are in object storage; the row keeps the object key, slot, compliance status and the image check report.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `product_id` | uuid | no |  | FK -> `products.id` |
| `colourway_id` | uuid | yes |  | FK -> `product_colourways.id`, ON DELETE RESTRICT |
| `storage_key` | text | no |  | an object key, never a URL; signed at read time |
| `slot` | text | no |  | allowed: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `status` | text | no | `'uploaded'` | allowed: `pending`, `uploaded`, `failed` |
| `metadata` | jsonb | no | `'{}'::jsonb` |  |
| `compliance_status` | text | no | `'pending'` | allowed: `pending`, `passed`, `failed` |
| `image_report_json` | jsonb | yes |  |  |
| `position` | integer | no | `0` |  |
| `source_url` | text | yes |  |  |
| `content_hash` | text | yes |  |  |
| `mime_type` | text | yes |  |  |
| `width_px` | integer | yes |  |  |
| `height_px` | integer | yes |  |  |
| `bytes` | bigint | yes |  |  |
| `deleted_at` | timestamptz | yes |  |  |
| `clean_content_hash` | text | yes |  | 0015 (ADR-0026): the EXIF-free copy in the private bucket, and the public copy's name. A deleted row keeps public_id as a tombstone (CP16). |
| `clean_mime_type` | text | yes |  | allowed: `image/jpeg`, `image/png` |
| `public_id` | text | yes |  |  |
| `public_written_at` | timestamptz | yes |  |  |
| `origin` | text | no | `'seller'` | allowed: `seller`, `generated`, `rendered`; 0018 (SI7, ADR-0030): write-once provenance. candidate_id has no FK. |
| `parent_image_id` | uuid | yes |  | FK -> `images.id`, ON DELETE SET NULL (parent_image_id) |
| `candidate_id` | uuid | yes |  |  |
| `role` | text | yes |  | 0023 (SI12): back \| close_up on a secondary image (ck_images_role); null otherwise |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_images`: (id)
- Unique `uq_images_tenant_id_id`: (tenant_id, id)
- Unique `uq_images_tenant_id_storage_key`: (tenant_id, storage_key)
- Unique index `images_one_main`: (product_id, colourway_id) WHERE slot = 'main' AND deleted_at IS NULL
- Unique index `images_one_role`: (product_id, colourway_id, role) WHERE role IS NOT NULL AND deleted_at IS NULL - 0023 (SI12): one live Back and one live Close-up per product and colourway
- Unique index `images_public_id_uq`: (public_id) WHERE public_id IS NOT NULL - 0015 (ADR-0026): one public name across tenants
- Index `ix_images_product_id`: (product_id) WHERE deleted_at IS NULL
- Index `ix_images_tenant_id_colourway_id`: (tenant_id, colourway_id) WHERE colourway_id IS NOT NULL
- Index `ix_images_tenant_id_status`: (tenant_id, status)

Composite foreign keys:

- `fk_images_parent_image_id`: (tenant_id, parent_image_id) -> `images` (tenant_id, id) ON DELETE SET NULL (parent_image_id)
- `fk_images_colourway_id_product_id`: (colourway_id, product_id) -> `product_colourways` (id, style_product_id) ON DELETE RESTRICT - product_id is the colourway's style (MATCH SIMPLE: no colourway, no check)
- `fk_images_colourway_id`: (tenant_id, colourway_id) -> `product_colourways` (tenant_id, id) ON DELETE RESTRICT
- `fk_images_product_id`: (tenant_id, product_id) -> `products` (tenant_id, id)

CHECK constraints: `ck_images_bytes`, `ck_images_clean_content_hash`, `ck_images_clean_mime_type`, `ck_images_clean_pair`, `ck_images_compliance_status`, `ck_images_dimensions`, `ck_images_image_report_json`, `ck_images_metadata`, `ck_images_origin`, `ck_images_origin_candidate`, `ck_images_position`, `ck_images_public_id`, `ck_images_public_needs_clean`, `ck_images_public_written`, `ck_images_role`, `ck_images_slot`, `ck_images_source_url`, `ck_images_status`, `ck_images_storage_key`.

Triggers: `image_slot_guard` (before insert or update), `images_provenance_guard` (before update), `images_public_delete_guard` (before delete), `set_updated_at` (before update).

#### `marketplace_accounts`

A brand's connected seller account on Amazon or Flipkart. The OAuth token is stored envelope-encrypted (`token_enc`) and is decrypted only inside a marketplace adapter call.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart` |
| `seller_id` | text | no |  |  |
| `region` | text | yes |  |  |
| `scopes` | text[] | no | `'{}'::text[]` |  |
| `token_enc` | bytea | yes |  | KMS-wrapped AES-256-GCM token: never loaded unless asked for, never granted to the read-only roles, decrypted only inside an adapter call. |
| `kms_key_version` | text | yes |  |  |
| `expires_at` | timestamptz | yes |  |  |
| `last_refresh_at` | timestamptz | yes |  |  |
| `connected_by_user_id` | uuid | no |  | FK -> `tenant_memberships.user_id` |
| `status` | text | no | `'active'` | allowed: `active`, `needs_reconnect`, `revoked` |
| `status_changed_at` | timestamptz | no | `now()` |  |
| `needs_reconnect_since` | timestamptz | yes |  |  |
| `last_refresh_error_code` | text | yes |  |  |
| `revoked_at` | timestamptz | yes |  |  |
| `settings` | jsonb | no | `'{}'::jsonb` |  |
| `settings_updated_at` | timestamptz | yes |  |  |
| `settings_updated_by` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_marketplace_accounts`: (id)
- Unique `uq_ma_id_marketplace`: (id, marketplace) - the (marketplace_account_id, marketplace) target on listings
- Unique `uq_marketplace_accounts_tenant_id_id`: (tenant_id, id)
- Unique index `uq_marketplace_accounts_marketplace_seller_id`: (marketplace, seller_id) WHERE status <> 'revoked'
- Unique index `uq_marketplace_accounts_tenant_id_marketplace`: (tenant_id, marketplace) WHERE status <> 'revoked'

Composite foreign keys:

- `fk_marketplace_accounts_connected_by_user_id`: (tenant_id, connected_by_user_id) -> `tenant_memberships` (tenant_id, user_id)
- `fk_marketplace_accounts_settings_updated_by`: (tenant_id, settings_updated_by) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_ma_revoked_shredded`, `ck_marketplace_accounts_marketplace`, `ck_marketplace_accounts_settings`, `ck_marketplace_accounts_status`, `ck_marketplace_accounts_token_required`, `ma_reconnect`.

Triggers: `set_updated_at` (before update).

#### `photo_links`

A photo link a bulk import named for a product (G2): downloaded in the background and stored through the upload path. url and url_hash are never granted to the read roles.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `product_id` | uuid | no |  | FK -> `products.id` |
| `colourway_id` | uuid | yes |  | FK -> `product_colourways.id`, ON DELETE RESTRICT |
| `url` | text | no |  | the seller's link as typed (it may carry a signed token: never logged) |
| `url_hash` | text | no |  | sha256 of the direct-download link the fetcher opens; never granted to the read roles |
| `source_column` | text | no |  | allowed: `main_image`, `additional_images` |
| `position` | smallint | no |  |  |
| `status` | text | no | `'queued'` | allowed: `queued`, `fetching`, `saved`, `failed`, `skipped`, `dismissed` |
| `problem` | text | yes |  | allowed: `not_found`, `not_public`, `not_image`, `unsupported_type`, `too_large`, `too_many_pixels`, `corrupt`, `timeout`, `unreachable`, `blocked_address`, `too_many_redirects`, `server_error`, `photo_limit`, `import_cap`, `removed_by_seller`, `product_gone` |
| `http_status` | smallint | yes |  |  |
| `file_type` | text | yes |  | allowed: `gif`, `webp`, `tiff`, `heic`, `bmp` |
| `image_id` | uuid | yes |  | FK -> `images.id` |
| `import_id` | uuid | yes |  | soft references, no FK: imports and job rows are pruned sooner than a link |
| `row_number` | integer | yes |  |  |
| `requested_by` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `job_id` | uuid | yes |  |  |
| `attempts` | smallint | no | `0` |  |
| `fetched_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_photo_links`: (id)
- Unique `uq_photo_links_tenant_id_id`: (tenant_id, id)
- Index `ix_photo_links_import_rows`: (tenant_id, import_id, row_number)
- Index `ix_photo_links_waiting`: (tenant_id, product_id) WHERE status IN ('queued', 'fetching')
- Unique index `uq_photo_links_dedupe`: (tenant_id, product_id, colourway_id, url_hash)

Composite foreign keys:

- `fk_photo_links_image_id`: (tenant_id, image_id) -> `images` (tenant_id, id)
- `fk_photo_links_colourway_id_product_id`: (colourway_id, product_id) -> `product_colourways` (id, style_product_id) ON DELETE RESTRICT
- `fk_photo_links_colourway_id`: (tenant_id, colourway_id) -> `product_colourways` (tenant_id, id) ON DELETE RESTRICT
- `fk_photo_links_product_id`: (tenant_id, product_id) -> `products` (tenant_id, id)
- `fk_photo_links_requested_by`: (tenant_id, requested_by) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_photo_links_attempts`, `ck_photo_links_file_type`, `ck_photo_links_http_status`, `ck_photo_links_position`, `ck_photo_links_problem`, `ck_photo_links_problem_needed`, `ck_photo_links_problem_none`, `ck_photo_links_row_number`, `ck_photo_links_saved`, `ck_photo_links_source_column`, `ck_photo_links_status`, `ck_photo_links_url`, `ck_photo_links_url_hash`.

Triggers: `set_updated_at` (before update).

### Fact owners: brand profile and business parties tables

#### `brand_profiles`

The brand-level facts, one row per tenant (`tenant_id` is the primary key): brand names, owner type, default legal parties, default country of origin, locale.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `tenant_id` | uuid | no |  | PK; FK -> `tenants.id` |
| `brand_names` | text[] | no | `'{}'` |  |
| `brand_owner_type` | text | yes |  | allowed: `brand_owner`, `manufacturer`, `reseller`, `distributor`, `trader` |
| `website_url` | text | yes |  |  |
| `brand_description` | text | yes |  |  |
| `brand_voice` | jsonb | yes |  | 0030: the seller's brand voice answers (services.brand_voice.BrandVoice), never a fact |
| `logo_storage_key` | text | yes |  |  |
| `legal_entity_party_id` | uuid | yes |  | FK -> `business_parties.id`, ON DELETE RESTRICT |
| `default_manufacturer_party_id` | uuid | yes |  | FK -> `business_parties.id`, ON DELETE RESTRICT |
| `default_marketer_party_id` | uuid | yes |  | FK -> `business_parties.id`, ON DELETE RESTRICT |
| `default_packer_party_id` | uuid | yes |  | FK -> `business_parties.id`, ON DELETE RESTRICT |
| `default_importer_party_id` | uuid | yes |  | FK -> `business_parties.id`, ON DELETE RESTRICT |
| `consumer_care_party_id` | uuid | yes |  | FK -> `business_parties.id`, ON DELETE RESTRICT |
| `default_country_of_origin` | text | yes |  |  |
| `content_locale` | text | no | `'en-IN'` |  |
| `provenance` | jsonb | no | `'{}'` |  |
| `onboarding_completed_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_brand_profiles`: (tenant_id)

Composite foreign keys:

- `fk_brand_profiles_consumer_care_party_id`: (tenant_id, consumer_care_party_id) -> `business_parties` (tenant_id, id) ON DELETE RESTRICT
- `fk_brand_profiles_default_importer_party_id`: (tenant_id, default_importer_party_id) -> `business_parties` (tenant_id, id) ON DELETE RESTRICT
- `fk_brand_profiles_default_manufacturer_party_id`: (tenant_id, default_manufacturer_party_id) -> `business_parties` (tenant_id, id) ON DELETE RESTRICT
- `fk_brand_profiles_default_marketer_party_id`: (tenant_id, default_marketer_party_id) -> `business_parties` (tenant_id, id) ON DELETE RESTRICT
- `fk_brand_profiles_default_packer_party_id`: (tenant_id, default_packer_party_id) -> `business_parties` (tenant_id, id) ON DELETE RESTRICT
- `fk_brand_profiles_legal_entity_party_id`: (tenant_id, legal_entity_party_id) -> `business_parties` (tenant_id, id) ON DELETE RESTRICT

CHECK constraints: `ck_brand_profiles_brand_description`, `ck_brand_profiles_brand_names`, `ck_brand_profiles_brand_owner_type`, `ck_brand_profiles_brand_voice`, `ck_brand_profiles_content_locale`, `ck_brand_profiles_default_country_of_origin`, `ck_brand_profiles_logo_storage_key`, `ck_brand_profiles_provenance`, `ck_brand_profiles_website_url`.

Triggers: `facts_guard` (before insert or update of provenance, brand_names, brand_owner_type and 11 more columns), `set_updated_at` (before update).

#### `business_parties`

The tenant's address book of legal entities (manufacturer, marketer, packer, importer, consumer care). Contact columns are personal data and are hidden from the read-only roles.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `roles` | text[] | no |  |  |
| `legal_name` | text | yes |  |  |
| `address_line1` | text | yes |  | Personal data under the DPDP Act: never granted to the read-only roles, never in a prompt. |
| `address_line2` | text | yes |  |  |
| `city` | text | yes |  |  |
| `state_code` | text | yes |  |  |
| `postal_code` | text | yes |  |  |
| `country_code` | text | no | `'IN'` |  |
| `email` | text | yes |  |  |
| `phone` | text | yes |  |  |
| `gstin` | text | yes |  |  |
| `source` | text | no |  |  |
| `evidence_ref` | text | yes |  |  |
| `dedupe_key` | text | no | generated (stored) |  |
| `deleted_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_business_parties`: (id)
- Unique `uq_business_parties_tenant_id_id`: (tenant_id, id)
- Unique index `bp_dedupe_uq`: (tenant_id, dedupe_key) WHERE deleted_at IS NULL

CHECK constraints: `bp_named`, `ck_business_parties_address_line1`, `ck_business_parties_address_line2`, `ck_business_parties_city`, `ck_business_parties_consumer_care`, `ck_business_parties_country_code`, `ck_business_parties_email`, `ck_business_parties_evidence_ref`, `ck_business_parties_gstin`, `ck_business_parties_legal_name`, `ck_business_parties_phone`, `ck_business_parties_postal_code`, `ck_business_parties_roles`, `ck_business_parties_source`, `ck_business_parties_state_code`.

Triggers: `set_updated_at` (before update).

### Listings, versions, reviews and items tables

#### `listing_items`

One sellable marketplace SKU inside a listing: the standalone product, the family parent, or one child variant. Tracks per-SKU marketplace state.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `listing_id` | uuid | no |  | FK -> `listings.id` |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart` |
| `product_id` | uuid | no |  | FK -> `products.id` |
| `item_role` | text | no |  | allowed: `standalone`, `parent`, `child` |
| `seller_sku` | text | no |  |  |
| `external_id` | text | yes |  |  |
| `live_url` | text | yes |  |  |
| `marketplace_state` | text | no | `'not_submitted'` | allowed: `not_submitted`, `processing`, `pending_review`, `live`, `inactive`, `rejected`, `removed` |
| `live_version_id` | uuid | yes |  | FK -> `listing_versions.id` |
| `first_submitted_at` | timestamptz | yes |  |  |
| `live_confirmed_at` | timestamptz | yes |  |  |
| `last_synced_at` | timestamptz | yes |  |  |
| `state_changed_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_listing_items`: (id)
- Unique `uq_listing_items_id_listing_id`: (id, listing_id) - the target of listing_issues' (listing_item_id, listing_id) FK
- Unique `uq_listing_items_listing_id_product_id`: (listing_id, product_id)
- Unique `uq_listing_items_tenant_id_id`: (tenant_id, id)
- Unique `uq_listing_items_tenant_id_marketplace_seller_sku`: (tenant_id, marketplace, seller_sku)
- Index `ix_listing_items_tenant_id_listing_id_item_role`: (tenant_id, listing_id, item_role)
- Index `ix_listing_items_tenant_id_marketplace_external_id`: (tenant_id, marketplace, external_id) WHERE external_id IS NOT NULL
- Unique index `uq_listing_items_one_root`: (listing_id) WHERE item_role IN ('standalone', 'parent')

Composite foreign keys:

- `fk_listing_items_live_version_id`: (listing_id, live_version_id) -> `listing_versions` (listing_id, id) DEFERRABLE INITIALLY IMMEDIATE
- `fk_listing_items_listing_id_marketplace`: (listing_id, marketplace) -> `listings` (id, marketplace)
- `fk_listing_items_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id)
- `fk_listing_items_product_id`: (tenant_id, product_id) -> `products` (tenant_id, id)

CHECK constraints: `ck_item_live_minimum`, `ck_listing_items_item_role`, `ck_listing_items_live_url`, `ck_listing_items_marketplace`, `ck_listing_items_marketplace_state`.

Triggers: `li_guard` (before insert or update), `set_updated_at` (before update).

#### `listing_versions`

An immutable snapshot of a listing's content (`content_json`). A new version is written for every generation, regeneration and human edit. The only allowed change is the one-time approval stamp (enforced by the `lv_guard` trigger).

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `listing_id` | uuid | no |  | FK -> `listings.id` |
| `version` | integer | no |  |  |
| `content_json` | jsonb | no |  |  |
| `image_reports_json` | jsonb | no | `'[]'::jsonb` |  |
| `generated_by_user_id` | uuid | no |  | FK -> `tenant_memberships.user_id` |
| `edited_by_user_id` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `approved_by_user_id` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `approved_at` | timestamptz | yes |  |  |
| `self_approved` | boolean | no | `false` | 0030 (ADR-0031): set by lv_guard alone, with the approval: the approver was in the chain |
| `origin` | text | no |  | allowed: `generation`, `regeneration`, `edit`, `import` |
| `parent_version_id` | uuid | yes |  | FK -> `listing_versions.id` |
| `changed_paths` | text[] | yes |  |  |
| `locale` | text | no | `'en-IN'` |  |
| `rules_version` | integer | yes |  |  |
| `category_template_id` | uuid | yes |  | FK -> `category_templates.id`;  |
| `job_id` | uuid | yes |  | soft reference (no FK): job_runs are pruned sooner |
| `attempts_used` | integer | no | `0` |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_listing_versions`: (id)
- Unique `listing_versions_listing_version_idx`: (listing_id, version)
- Unique `uq_listing_versions_listing_id_id`: (listing_id, id) - the target of every (listing_id, version id) foreign key
- Unique `uq_listing_versions_tenant_id_id`: (tenant_id, id)
- Index `ix_listing_versions_job_id`: (job_id) WHERE job_id IS NOT NULL
- Index `ix_listing_versions_tenant_id_created_at_generated`: (tenant_id, created_at) WHERE origin IN ('generation', 'regeneration') - added in revision 0009: generation volume for analytics

Composite foreign keys:

- `fk_listing_versions_parent_version_id`: (listing_id, parent_version_id) -> `listing_versions` (listing_id, id)
- `fk_listing_versions_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id)
- `fk_listing_versions_approved_by_user_id`: (tenant_id, approved_by_user_id) -> `tenant_memberships` (tenant_id, user_id)
- `fk_listing_versions_edited_by_user_id`: (tenant_id, edited_by_user_id) -> `tenant_memberships` (tenant_id, user_id)
- `fk_listing_versions_generated_by_user_id`: (tenant_id, generated_by_user_id) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_approval_ts`, `ck_listing_versions_attempts_used`, `ck_listing_versions_changed_paths`, `ck_listing_versions_content_json`, `ck_listing_versions_locale`, `ck_listing_versions_origin`, `ck_listing_versions_self_approved`, `ck_listing_versions_version`, `ck_maker_checker`.

Triggers: `lv_guard` (before insert or update).

#### `listings`

One product on one marketplace. Holds the workflow status, pointers to the current / approved / published / live versions, and the marketplace-side state and sync schedule.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `product_id` | uuid | no |  | FK -> `products.id` |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart` |
| `status` | text | no | `'created'` | allowed: `created`, `generating`, `validated`, `needs_review`, `approved`, `publishing`, `published`, `blocked`, `failed` |
| `status_reason` | text | yes |  |  |
| `last_event` | text | no | `'create'` | allowed: `generate`, `generation_clean`, `generation_warnings`, `corrections_exhausted`, `human_task_opened`, `generation_failed`, `approve`, `reject`, `reject_regenerate`, `regenerate`, `edit`, `revalidate`, `task_answered`, `publish`, `submission_accepted`, `submission_failed`, `submission_attempts_exhausted`, `marketplace_action_required`, `marketplace_rejected`, `sync_exhausted`, `retry_publish`, `auto_resubmit`, `resume_publish`, `create`, `sync`, `refresh_requested`, `pause`, `unpause`, `archive`, `unarchive`, `auto_fix`, `fix_not_applied` |
| `last_event_at` | timestamptz | no | `now()` |  |
| `category` | text | no |  |  |
| `status_changed_at` | timestamptz | no | `now()` |  |
| `current_version_id` | uuid | yes |  | FK -> `listing_versions.id` |
| `approved_version_id` | uuid | yes |  | FK -> `listing_versions.id` |
| `published_version_id` | uuid | yes |  | FK -> `listing_versions.id` |
| `live_version_id` | uuid | yes |  | FK -> `listing_versions.id` |
| `first_published_at` | timestamptz | yes |  |  |
| `last_published_at` | timestamptz | yes |  |  |
| `external_id` | text | yes |  |  |
| `marketplace_sku` | text | yes |  |  |
| `marketplace_state` | text | no | `'not_submitted'` | allowed: `not_submitted`, `processing`, `pending_review`, `live`, `partially_live`, `inactive`, `rejected`, `removed` |
| `marketplace_state_changed_at` | timestamptz | yes |  |  |
| `live_url` | text | yes |  | built by the adapter, never user input |
| `live_confirmed_at` | timestamptz | yes |  |  |
| `last_synced_at` | timestamptz | yes |  |  |
| `next_sync_at` | timestamptz | yes |  |  |
| `sync_poll_count` | smallint | no | `0` |  |
| `remote_check_version_id` | uuid | yes |  | FK -> `listing_versions.id`; 0022 (SI11): the marketplace dry-run verdict (pending, clean, issues, failed) on one version |
| `remote_check_status` | text | yes |  |  |
| `remote_check_at` | timestamptz | yes |  |  |
| `marketplace_account_id` | uuid | yes |  | FK -> `marketplace_accounts.id` |
| `paused_at` | timestamptz | yes |  |  |
| `paused_by_user_id` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `archived_at` | timestamptz | yes |  |  |
| `archived_by_user_id` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `locked_paths` | text[] | no | `'{}'::text[]` | 0033 (client feedback 14): the paths the seller edited; no regenerate changes them |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_listings`: (id)
- Unique `uq_listings_id_marketplace`: (id, marketplace) - the (listing_id, marketplace) foreign key target
- Unique `uq_listings_product_id_marketplace`: (product_id, marketplace)
- Unique `uq_listings_tenant_id_id`: (tenant_id, id)
- Index `ix_listings_human_action`: (tenant_id, status_reason, status_changed_at DESC) WHERE status IN ('blocked', 'failed')
- Index `ix_listings_last_activity`: (tenant_id, last_event_at DESC, id DESC)
- Index `ix_listings_ops_queue`: (status, status_changed_at) WHERE status IN ('blocked', 'failed', 'publishing')
- Index `ix_listings_review_queue`: (tenant_id, status_changed_at, id) WHERE status IN ('validated', 'needs_review') AND paused_at IS NULL AND archived_at IS NULL
- Index `ix_listings_sync_due`: (next_sync_at) WHERE next_sync_at IS NOT NULL AND paused_at IS NULL AND archived_at IS NULL
- Index `ix_listings_tenant_id_marketplace_external_id`: (tenant_id, marketplace, external_id) WHERE external_id IS NOT NULL
- Index `ix_listings_tenant_id_marketplace_marketplace_state`: (tenant_id, marketplace, marketplace_state)
- Index `ix_listings_tenant_id_status_marketplace`: (tenant_id, status, marketplace)

Composite foreign keys:

- `fk_listings_approved_version_id`: (id, approved_version_id) -> `listing_versions` (listing_id, id) DEFERRABLE INITIALLY IMMEDIATE
- `fk_listings_current_version_id`: (id, current_version_id) -> `listing_versions` (listing_id, id) DEFERRABLE INITIALLY IMMEDIATE
- `fk_listings_live_version_id`: (id, live_version_id) -> `listing_versions` (listing_id, id) DEFERRABLE INITIALLY IMMEDIATE
- `fk_listings_published_version_id`: (id, published_version_id) -> `listing_versions` (listing_id, id) DEFERRABLE INITIALLY IMMEDIATE
- `fk_listings_remote_check_version_id`: (id, remote_check_version_id) -> `listing_versions` (listing_id, id) DEFERRABLE INITIALLY IMMEDIATE
- `fk_listings_marketplace_account_id_marketplace`: (marketplace_account_id, marketplace) -> `marketplace_accounts` (id, marketplace)
- `fk_listings_marketplace_account_id`: (tenant_id, marketplace_account_id) -> `marketplace_accounts` (tenant_id, id)
- `fk_listings_product_id`: (tenant_id, product_id) -> `products` (tenant_id, id)
- `fk_listings_archived_by_user_id`: (tenant_id, archived_by_user_id) -> `tenant_memberships` (tenant_id, user_id)
- `fk_listings_paused_by_user_id`: (tenant_id, paused_by_user_id) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_listings_last_event`, `ck_listings_live_url`, `ck_listings_locked_paths`, `ck_listings_marketplace`, `ck_listings_marketplace_state`, `ck_listings_pause_archive`, `ck_listings_published_at`, `ck_listings_remote_check`, `ck_listings_status`, `ck_listings_sync_poll_count`, `ck_live_minimum`, `ck_published`, `ck_status_reason`.

Triggers: `listings_status_guard` (before insert or update), `listings_status_guard_events` (before update), `set_updated_at` (before update).

#### `review_decisions`

One review decision (approve, reject, regenerate request) on an exact listing version, with the reviewer and the facts digest at that moment. Append-only.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `listing_id` | uuid | no |  | FK -> `listings.id` |
| `listing_version_id` | uuid | yes |  | FK -> `listing_versions.id` |
| `decision` | text | no |  | allowed: `approve`, `reject`, `regenerate_requested` |
| `reason_code` | text | yes |  | allowed: `inaccurate_fact`, `off_brand_voice`, `policy_violation`, `poor_quality`, `wrong_category`, `image_issue`, `other` |
| `feedback` | text | yes |  | untrusted text, inside the prompt-injection boundary |
| `field_paths` | text[] | no | `'{}'::text[]` |  |
| `instructions` | text | yes |  |  |
| `facts_digest` | bytea | yes |  |  |
| `decided_by_user_id` | uuid | no |  | FK -> `tenant_memberships.user_id` |
| `decided_at` | timestamptz | no | `now()` |  |
| `batch_id` | uuid | yes |  | FK -> `batches.id` |
| `regeneration_job_id` | uuid | yes |  | soft reference (no FK): job_runs are pruned sooner |
| `request_id` | text | yes | set by the app on insert |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_review_decisions`: (id)
- Unique `uq_review_decisions_tenant_id_id`: (tenant_id, id)
- Index `ix_review_decisions_regeneration_job_id`: (regeneration_job_id) WHERE regeneration_job_id IS NOT NULL
- Index `ix_review_decisions_tenant_id_batch_id`: (tenant_id, batch_id)
- Index `ix_review_decisions_tenant_id_decided_at`: (tenant_id, decided_at) INCLUDE (decision) - added in revision 0009: approval rate for analytics
- Index `ix_review_decisions_tenant_id_listing_id_decided_at`: (tenant_id, listing_id, decided_at DESC)
- Unique index `uq_review_decisions_listing_version_id`: (listing_version_id) WHERE decision = 'approve'

Composite foreign keys:

- `fk_review_decisions_batch_id`: (tenant_id, batch_id) -> `batches` (tenant_id, id)
- `fk_review_decisions_listing_version_id`: (listing_id, listing_version_id) -> `listing_versions` (listing_id, id)
- `fk_review_decisions_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id)
- `fk_review_decisions_decided_by_user_id`: (tenant_id, decided_by_user_id) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_review_decisions_decision`, `ck_review_decisions_facts_digest`, `ck_review_decisions_feedback`, `ck_review_decisions_instructions`, `ck_review_decisions_listing_version`, `ck_review_decisions_reason_code`, `ck_review_decisions_regeneration_job`, `ck_review_decisions_reject_reason`.

Triggers: `append_only_guard` (before update or delete), `append_only_truncate` (before truncate), `review_bulk_backstop` (before insert).

### Rules (Rules Engine) tables

#### `rules`

A Rules Engine rule. `tenant_id` NULL means a platform rule that every brand sees; otherwise it is the brand's own rule. A rule's content never changes: new content is a new row with a higher `version`. Only `enabled` may be switched on an existing row, and each switch takes a new `revision` number (the `rules_guard` trigger enforces both).

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced); `tenant_id` may be NULL for platform rows. **RLS policies:** `rules_read`, `rules_toggle`, `rules_write`, `t_migrator`, `t_platform`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | yes |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart` |
| `category` | text | yes |  |  |
| `field` | text | no |  |  |
| `rule_type` | text | no |  | allowed: `max_length`, `min_length`, `banned_terms`, `required_attribute`, `max_items`, `min_items`, `allowed_values`, `conditional_required`, `cross_field`, `claim_requires_attribute`, `image_requirement`, `pattern`, `fact_source`, `fact_backed_attribute` |
| `subject` | text | no | `''` |  |
| `pack` | text | no | `'core'` |  |
| `severity` | text | no | `'error'` | allowed: `error`, `warning` |
| `version` | integer | no | `1` |  |
| `enabled` | boolean | no | `true` |  |
| `revision` | integer | no | `nextval('rules_revision_seq')` |  |
| `rule_def` | jsonb | no |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_rules`: (id)
- Index `rules_lookup_idx`: (marketplace, category) WHERE enabled
- Unique index `rules_scope_key`: (marketplace, coalesce(category, ''), field, rule_type, subject, pack, version, coalesce(tenant_id, '00000000-0000-0000-0000-000000000000'::uuid))
- Index `rules_tenant_idx`: (tenant_id, marketplace) WHERE tenant_id IS NOT NULL

CHECK constraints: `ck_rules_marketplace`, `ck_rules_rule_def`, `ck_rules_rule_type`, `ck_rules_severity`, `ck_rules_version`, `rules_images_field`, `rules_pack_matches`, `rules_platform_cited`, `rules_platform_only_regex`, `rules_subject_matches`, `rules_tenant_types`, `rules_type_matches`.

Triggers: `rules_guard` (before update or delete), `set_updated_at` (before update).

### Runs: validation, AI calls, performance tables

#### `agent_runs`

One AI model call made for a product or listing: model, tokens, cost, timing, status. Written only by the backend worker. Append-only.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `product_id` | uuid | yes |  | FK -> `products.id` |
| `listing_id` | uuid | yes |  | FK -> `listings.id` |
| `listing_version_id` | uuid | yes |  | FK -> `listing_versions.id` |
| `job_id` | uuid | yes |  | soft reference (no FK): agent_runs outlive job_runs |
| `trigger` | text | no |  | allowed: `generate`, `correct`, `embed`, `vision`, `evaluate` |
| `model_used` | text | yes |  |  |
| `tokens_in` | integer | no | `0` |  |
| `tokens_out` | integer | no | `0` |  |
| `tokens_cached_in` | integer | no | `0` |  |
| `duration_ms` | integer | no | `0` |  |
| `status` | text | no |  | allowed: `running`, `completed`, `failed`, `timeout` |
| `error_report_json` | jsonb | yes |  |  |
| `cost_usd` | numeric(12,6) | no | `0` |  |
| `request_id` | text | no | set by the app on insert |  |
| `agent_name` | text | no |  | allowed: `content`, `keyword`, `attribute`, `image`, `correction`, `embedding`, `quality`, `health` |
| `attempt` | integer | no | `1` |  |
| `prompt_version` | text | yes |  |  |
| `started_at` | timestamptz | no |  |  |
| `finished_at` | timestamptz | yes |  |  |
| `input_digest` | text | yes |  |  |
| `run_reason` | text | yes |  | allowed: `generate`, `regenerate`, `section_regenerate`, `answers_applied`, `resolution`, `health_fix`; 0033 (client feedback 14): why a generation job's call ran and the paths it could change |
| `run_scope` | text[] | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `marketplace` | text | yes |  | allowed: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa`; 0046 (V2 v1.1, DOC:412, 462): the cost-report tags; NULL on rows written before 0046 (the brand is tenant_id; sku is the product's SKU or the snapshot's seller SKU) |
| `feature` | text | yes |  |  |
| `sku` | text | yes |  |  |

Keys and indexes:

- Primary key `pk_agent_runs`: (id)
- Unique `uq_agent_runs_tenant_id_id`: (tenant_id, id)
- Index `agent_runs_errors_gin`: USING gin (error_report_json jsonb_path_ops) WHERE error_report_json IS NOT NULL
- Index `agent_runs_product_created_idx`: (product_id, created_at) INCLUDE (cost_usd, tokens_in, tokens_out, duration_ms) WHERE product_id IS NOT NULL
- Index `ix_agent_runs_job_id`: (job_id)
- Index `ix_agent_runs_started_at`: (started_at) INCLUDE (cost_usd)
- Index `ix_agent_runs_tenant_id_started_at`: (tenant_id, started_at) INCLUDE (cost_usd)

Composite foreign keys:

- `fk_agent_runs_listing_version_id`: (listing_id, listing_version_id) -> `listing_versions` (listing_id, id)
- `fk_agent_runs_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id)
- `fk_agent_runs_product_id`: (tenant_id, product_id) -> `products` (tenant_id, id)

CHECK constraints: `ck_agent_runs_agent_name`, `ck_agent_runs_attempt`, `ck_agent_runs_cost_usd`, `ck_agent_runs_duration_ms`, `ck_agent_runs_error_report_json`, `ck_agent_runs_feature`, `ck_agent_runs_finished_at`, `ck_agent_runs_listing_version`, `ck_agent_runs_marketplace`, `ck_agent_runs_model_used`, `ck_agent_runs_run_reason`, `ck_agent_runs_run_scope`, `ck_agent_runs_sku`, `ck_agent_runs_status`, `ck_agent_runs_tokens`, `ck_agent_runs_trigger`.

Triggers: `append_only_guard` (before update or delete), `append_only_truncate` (before truncate).

#### `performance`

Daily marketplace numbers for a listing (impressions, clicks, orders, returns, revenue).

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `listing_id` | uuid | no |  | FK -> `listings.id` |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart` |
| `date` | date | no |  |  |
| `impressions` | integer | no | `0` |  |
| `clicks` | integer | no | `0` |  |
| `orders` | integer | no | `0` |  |
| `returns` | integer | no | `0` |  |
| `ranking_position` | integer | yes |  |  |
| `revenue` | numeric(14,2) | yes |  |  |
| `currency` | text | no | `'INR'` |  |
| `metrics` | jsonb | no | `'{}'::jsonb` |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_performance`: (id)
- Unique `performance_listing_date_key`: (listing_id, date)
- Unique `uq_performance_tenant_id_id`: (tenant_id, id)

Composite foreign keys:

- `fk_performance_listing_id_marketplace`: (listing_id, marketplace) -> `listings` (id, marketplace)
- `fk_performance_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id)

CHECK constraints: `ck_performance_counts`, `ck_performance_currency`, `ck_performance_marketplace`, `ck_performance_metrics`, `ck_performance_ranking_position`, `ck_performance_revenue`.

Triggers: `set_updated_at` (before update).

#### `validation_runs`

One validation pass over one listing version: one checker (`source`, for example `rules_engine` or `schema`) on one generation `attempt`. Findings are stored in the shared ErrorReport shape. Append-only.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `listing_id` | uuid | no |  | FK -> `listings.id` |
| `listing_version_id` | uuid | yes |  | FK -> `listing_versions.id` |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart` |
| `source` | text | no |  | allowed: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `passed` | boolean | no |  |  |
| `error_report_json` | jsonb | no |  |  |
| `attempt` | integer | no |  |  |
| `rules_version` | integer | yes |  |  |
| `duration_ms` | integer | yes |  |  |
| `request_id` | text | yes | set by the app on insert |  |
| `category_template_id` | uuid | yes |  | FK -> `category_templates.id`;  |
| `template_version` | integer | yes |  |  |
| `facts_digest` | bytea | yes |  |  |
| `blocking_count` | integer | no | `0` |  |
| `warning_count` | integer | no | `0` |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_validation_runs`: (id)
- Unique `uq_validation_runs_tenant_id_id`: (tenant_id, id)
- Index `ix_validation_runs_failed`: (tenant_id, source, created_at DESC) WHERE NOT passed
- Index `ix_validation_runs_listing_id_created_at`: (listing_id, created_at DESC)
- Index `ix_validation_runs_listing_version_id`: (listing_version_id)
- Index `ix_validation_runs_tenant_id_created_at_first_pass`: (tenant_id, created_at) INCLUDE (passed, marketplace) WHERE source = 'rules_engine' AND attempt = 1 - added in revision 0009: first-pass validation rate for analytics
- Index `validation_runs_errors_gin`: USING gin (error_report_json jsonb_path_ops) WHERE NOT passed

Composite foreign keys:

- `fk_validation_runs_category_template_id_category_templates`: (category_template_id, template_version) -> `category_templates` (id, version) - added by 0003 (NOT VALID + VALIDATE): the template pin, on ct_id_version
- `fk_validation_runs_listing_version_id`: (listing_id, listing_version_id) -> `listing_versions` (listing_id, id)
- `fk_validation_runs_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id)

CHECK constraints: `ck_validation_runs_attempt`, `ck_validation_runs_counts`, `ck_validation_runs_duration_ms`, `ck_validation_runs_error_report_json`, `ck_validation_runs_facts_digest`, `ck_validation_runs_marketplace`, `ck_validation_runs_passed`, `ck_validation_runs_source`, `ck_validation_runs_template_pin`, `vr_rules_pins`.

Triggers: `append_only_guard` (before update or delete), `append_only_truncate` (before truncate).

### Issues and human tasks tables

#### `human_tasks`

A question the system asks a person (for example a missing fact). It moves open -> answered -> applied (or cancelled), and the answer resumes the paused work.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `kind` | text | no |  | allowed: `missing_fact`, `conflicting_facts`, `unverified_declaration`, `approval_or_evidence`, `permission_decision`, `reconnect_account`, `marketplace_error_review`, `image_replacement`, `category_review` |
| `product_id` | uuid | yes |  | FK -> `products.id` |
| `colourway_id` | uuid | yes |  | FK -> `product_colourways.id` |
| `target_path` | text | yes |  |  |
| `marketplace_account_id` | uuid | yes |  | FK -> `marketplace_accounts.id` |
| `image_id` | uuid | yes |  | FK -> `images.id` |
| `question` | text | no |  |  |
| `reason` | text | no |  |  |
| `expected_answer` | jsonb | no |  |  |
| `suggestions` | jsonb | no | `'[]'::jsonb` | suggestions, evidence and answer may hold contact data: no read-only-role grant |
| `evidence` | jsonb | no | `'[]'::jsonb` |  |
| `status` | text | no | `'open'` | allowed: `open`, `answered`, `applied`, `cancelled` |
| `answer` | jsonb | yes |  |  |
| `answered_by_user_id` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `answered_at` | timestamptz | yes |  |  |
| `resume_from` | text | no |  | allowed: `generate`, `validate`, `publish` |
| `applied_at` | timestamptz | yes |  |  |
| `resume_batch_id` | uuid | yes |  | FK -> `batches.id` |
| `cancelled_reason` | text | yes |  | allowed: `issues_closed`, `listing_archived`, `product_deleted`, `superseded` |
| `request_id` | text | yes | set by the app on insert |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_human_tasks`: (id)
- Unique `uq_human_tasks_tenant_id_id`: (tenant_id, id)
- Unique index `ht_one_live_account`: (tenant_id, marketplace_account_id, kind, target_path) WHERE status IN ('open', 'answered') AND marketplace_account_id IS NOT NULL
- Unique index `ht_one_live_fact`: (tenant_id, product_id, colourway_id, target_path) WHERE status IN ('open', 'answered') AND target_path IS NOT NULL AND marketplace_account_id IS NULL - one question per fact across both marketplaces and every variant
- Unique index `human_tasks_one_category_review`: (tenant_id, product_id) WHERE kind = 'category_review' AND status IN ('open', 'answered') - one live category review per product (0027, SI14)
- Index `ix_human_tasks_inbox`: (tenant_id, status, created_at DESC, id DESC)
- Index `ix_human_tasks_tenant_id_product_id`: (tenant_id, product_id)
- Index `ix_human_tasks_tenant_id_resume_batch_id`: (tenant_id, resume_batch_id) WHERE resume_batch_id IS NOT NULL

Composite foreign keys:

- `fk_human_tasks_resume_batch_id`: (tenant_id, resume_batch_id) -> `batches` (tenant_id, id)
- `fk_human_tasks_image_id`: (tenant_id, image_id) -> `images` (tenant_id, id)
- `fk_human_tasks_marketplace_account_id`: (tenant_id, marketplace_account_id) -> `marketplace_accounts` (tenant_id, id)
- `fk_human_tasks_colourway_id`: (tenant_id, colourway_id) -> `product_colourways` (tenant_id, id)
- `fk_human_tasks_product_id`: (tenant_id, product_id) -> `products` (tenant_id, id)
- `fk_human_tasks_answered_by_user_id`: (tenant_id, answered_by_user_id) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_human_tasks_account_target`, `ck_human_tasks_answered`, `ck_human_tasks_applied`, `ck_human_tasks_cancelled`, `ck_human_tasks_cancelled_reason`, `ck_human_tasks_category_review`, `ck_human_tasks_colourway`, `ck_human_tasks_evidence`, `ck_human_tasks_expected_answer`, `ck_human_tasks_fact_target`, `ck_human_tasks_image`, `ck_human_tasks_kind`, `ck_human_tasks_open_unanswered`, `ck_human_tasks_question`, `ck_human_tasks_reason`, `ck_human_tasks_resume_from`, `ck_human_tasks_status`, `ck_human_tasks_suggestions`, `ck_human_tasks_target_path`.

Triggers: `human_tasks_guard` (before update or delete), `set_updated_at` (before update).

#### `listing_issues`

One problem on a listing, found by validation or returned by the marketplace, normalised to an error code, class and fix action. At most one open issue per listing and dedupe key.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `listing_id` | uuid | no |  | FK -> `listings.id` |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart` |
| `listing_item_id` | uuid | yes |  | FK -> `listing_items.id` |
| `listing_version_id` | uuid | yes |  | FK -> `listing_versions.id` |
| `validation_run_id` | uuid | yes |  |  |
| `last_validation_run_id` | uuid | yes |  |  |
| `job_id` | uuid | yes |  |  |
| `source` | text | no |  | allowed: `schema`, `rules_engine`, `vision_model`, `amazon_adapter`, `flipkart_adapter`, `health`, `monitor` |
| `field_path` | text | no |  |  |
| `error_code` | text | no |  |  |
| `error_class` | text | no |  | allowed: `missing_data`, `invalid_value`, `category_mismatch`, `variation_error`, `media_error`, `content_error`, `identifier_error`, `compliance_error`, `account_permission`, `marketplace_technical`, `unknown` |
| `retry_class` | text | no |  | allowed: `auto_retry`, `ai_correct`, `user_action`, `system_failure` |
| `severity` | text | no |  | allowed: `error`, `warning` |
| `auto_fixable` | boolean | no | `false` |  |
| `fix_action` | text | yes |  | allowed: `remap_value`, `reformat`, `derive_field`, `rebuild_variation` |
| `rule_id` | uuid | yes |  | FK -> `rules.id` |
| `error_map_id` | uuid | yes |  | FK -> `marketplace_error_map.id`;  |
| `marketplace_code` | text | yes |  |  |
| `raw_message` | text | yes |  | exactly as the marketplace returned it: untrusted |
| `message` | text | no |  |  |
| `plain_message` | text | yes |  |  |
| `suggestion` | text | yes |  |  |
| `value_submitted` | text | yes |  |  |
| `dedupe_key` | text | no |  |  |
| `occurrences` | integer | no | `1` |  |
| `first_seen_at` | timestamptz | no | `now()` |  |
| `last_seen_at` | timestamptz | no | `now()` |  |
| `status` | text | no | `'open'` | allowed: `open`, `auto_fixed`, `resolved`, `dismissed` |
| `resolution` | text | yes |  | allowed: `deterministic_fix`, `ai_correction`, `human_answer`, `human_edit`, `regenerated`, `revalidated_clean`, `marketplace_cleared`, `accepted_warning` |
| `action_taken` | text | yes |  |  |
| `resolved_at` | timestamptz | yes |  |  |
| `resolved_by_user_id` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `acknowledged_at` | timestamptz | yes |  | 0047 (v2-4): the alert was seen; the status stays open (both set or neither) |
| `acknowledged_by_user_id` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `human_task_id` | uuid | yes |  | soft references: closed issues and terminal tasks are pruned at 13 months |
| `recurrence_of_id` | uuid | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_listing_issues`: (id)
- Unique `uq_listing_issues_tenant_id_id`: (tenant_id, id)
- Index `ix_listing_issues_human_task_id`: (human_task_id) WHERE human_task_id IS NOT NULL
- Index `ix_listing_issues_inbox`: (tenant_id, created_at DESC, id DESC)
- Index `ix_listing_issues_job_id`: (job_id) WHERE job_id IS NOT NULL
- Index `ix_listing_issues_open_by_listing`: (tenant_id, listing_id) WHERE status = 'open'
- Index `ix_listing_issues_open_inbox`: (tenant_id, created_at DESC, id DESC) WHERE status = 'open'
- Index `ix_listing_issues_recurrence`: (listing_id, dedupe_key, resolved_at DESC)
- Index `ix_listing_issues_recurrence_of_id`: (recurrence_of_id) WHERE recurrence_of_id IS NOT NULL
- Index `ix_listing_issues_tenant_id_error_code`: (tenant_id, error_code, created_at DESC)
- Unique index `li_one_open`: (listing_id, dedupe_key) WHERE status = 'open' - the issue sync's ON CONFLICT target
- Index `li_unknown_codes`: (marketplace, marketplace_code) WHERE error_class = 'unknown' AND status = 'open'

Composite foreign keys:

- `fk_listing_issues_listing_item_id_listing_id`: (listing_item_id, listing_id) -> `listing_items` (id, listing_id)
- `fk_listing_issues_listing_version_id`: (listing_id, listing_version_id) -> `listing_versions` (listing_id, id)
- `fk_listing_issues_listing_id_marketplace`: (listing_id, marketplace) -> `listings` (id, marketplace)
- `fk_listing_issues_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id)
- `fk_listing_issues_acknowledged_by_user_id`: (tenant_id, acknowledged_by_user_id) -> `tenant_memberships` (tenant_id, user_id)
- `fk_listing_issues_resolved_by_user_id`: (tenant_id, resolved_by_user_id) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_listing_issues_acknowledged`, `ck_listing_issues_auto_fixed`, `ck_listing_issues_dismissed`, `ck_listing_issues_error_class`, `ck_listing_issues_field_path`, `ck_listing_issues_fix_action`, `ck_listing_issues_marketplace`, `ck_listing_issues_marketplace_code`, `ck_listing_issues_message`, `ck_listing_issues_occurrences`, `ck_listing_issues_open`, `ck_listing_issues_raw_message`, `ck_listing_issues_resolution`, `ck_listing_issues_resolved`, `ck_listing_issues_retry_class`, `ck_listing_issues_seen`, `ck_listing_issues_severity`, `ck_listing_issues_source`, `ck_listing_issues_status`, `ck_listing_issues_value_submitted`, `li_fix`, `li_key_prefix`.

Triggers: `listing_issues_guard` (before insert or update or delete), `set_updated_at` (before update).

### Autonomous resolution: listing repairs tables

#### `listing_repairs`

One adapter-side repair of one attribute of one listing. It applies only while the seller's source value still hashes to `source_digest`, and it is retired once; it is adapter data, never listing content.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `listing_id` | uuid | no |  | FK -> `listings.id`, ON DELETE CASCADE |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart` |
| `listing_item_id` | uuid | yes |  | FK -> `listing_items.id`, ON DELETE CASCADE |
| `field_path` | text | no |  |  |
| `attribute` | text | no |  |  |
| `rule` | text | no |  | allowed: `enum_fold`, `unit_format`, `identifier_normalize`, `exemption_flag`, `fill_from_facts`, `drop_locked`, `image_slot`, `fill_variant_axis` |
| `issue_key` | text | no |  |  |
| `source_issue_id` | uuid | yes |  | soft references, no FK: job rows are pruned at 90 days, a repair lives with its listing |
| `job_id` | uuid | yes |  |  |
| `source_digest` | bytea | no |  |  |
| `to_digest` | bytea | no |  |  |
| `value_json` | jsonb | yes |  | the attribute's marketplace value list; NULL for drop_locked (never granted to the read roles) |
| `alias_version` | smallint | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `retired_at` | timestamptz | yes |  |  |
| `retired_reason` | text | yes |  |  |
| `held` | boolean | no | `false` | 0038 (client item 20): a suggested fix found while auto-fix is off; never applied until the seller releases it (true -> false once, listing_repairs_guard) |

Keys and indexes:

- Primary key `pk_listing_repairs`: (id)
- Unique `uq_listing_repairs_tenant_id_id`: (tenant_id, id)
- Index `ix_listing_repairs_listing`: (tenant_id, listing_id, created_at DESC)
- Unique index `uq_listing_repairs_live`: (listing_id, listing_item_id, attribute) WHERE retired_at IS NULL
- Unique index `uq_listing_repairs_once`: (listing_id, issue_key, rule)

Composite foreign keys:

- `fk_listing_repairs_listing_item_id_listing_id`: (listing_item_id, listing_id) -> `listing_items` (id, listing_id) ON DELETE CASCADE
- `fk_listing_repairs_listing_id_marketplace`: (listing_id, marketplace) -> `listings` (id, marketplace) ON DELETE CASCADE
- `fk_listing_repairs_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id) ON DELETE CASCADE

CHECK constraints: `ck_listing_repairs_alias_version`, `ck_listing_repairs_attribute`, `ck_listing_repairs_digests`, `ck_listing_repairs_field_path`, `ck_listing_repairs_issue_key`, `ck_listing_repairs_marketplace`, `ck_listing_repairs_retired`, `ck_listing_repairs_rule`, `ck_listing_repairs_value_json`.

Triggers: `listing_repairs_guard` (before update).

### Listing Health (V2): checks, scans, issues and fixes tables

#### `evaluation_checks`

One listing-health check (TL:453 fields) for one marketplace, category and version.

**Tenant-scoped:** no (platform-global or tenant-less; no RLS).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `marketplace` | text | no |  | FK -> `evaluation_dimensions.marketplace`; allowed: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `category` | text | no |  | FK -> `evaluation_dimensions.category` |
| `checks_version` | integer | no |  | FK -> `evaluation_dimensions.checks_version` |
| `check_id` | text | no |  |  |
| `dimension` | text | no |  | FK -> `evaluation_dimensions.dimension`; allowed: `T`, `S`, `A`, `K`, `C` |
| `name` | text | no |  |  |
| `weight` | numeric(6,3) | no |  |  |
| `check_type` | text | no |  | allowed: `code`, `judge`, `code_judge` |
| `required_inputs` | text[] | no | `'{}'::text[]` |  |
| `severity_rule` | jsonb | yes |  |  |
| `hard_gate` | boolean | no |  |  |
| `owner_check_id` | text | yes |  |  |
| `evidence_required` | boolean | no | `true` |  |
| `remediation_route` | text | yes |  |  |
| `applicability` | jsonb | yes |  |  |
| `effective_from` | timestamptz | no |  |  |
| `is_current` | boolean | no |  |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_evaluation_checks`: (id)
- Unique `uq_evaluation_checks_key`: (marketplace, category, checks_version, check_id)
- Unique index `uq_evaluation_checks_current`: (marketplace, category, check_id) WHERE is_current

Composite foreign keys:

- `fk_evaluation_checks_dimension`: (marketplace, category, checks_version, dimension) -> `evaluation_dimensions` (marketplace, category, checks_version, dimension)

CHECK constraints: `ck_evaluation_checks_applicability`, `ck_evaluation_checks_category`, `ck_evaluation_checks_check_id`, `ck_evaluation_checks_check_type`, `ck_evaluation_checks_checks_version`, `ck_evaluation_checks_dimension`, `ck_evaluation_checks_letter`, `ck_evaluation_checks_marketplace`, `ck_evaluation_checks_name`, `ck_evaluation_checks_owner_check_id`, `ck_evaluation_checks_remediation_route`, `ck_evaluation_checks_required_inputs`, `ck_evaluation_checks_severity_rule`, `ck_evaluation_checks_weight`.

Triggers: `evaluation_defs_guard` (before update or delete).

#### `evaluation_dimensions`

A listing-health dimension weight for one marketplace, category and checks_version.

**Tenant-scoped:** no (platform-global or tenant-less; no RLS).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `category` | text | no |  |  |
| `checks_version` | integer | no |  |  |
| `dimension` | text | no |  | allowed: `T`, `S`, `A`, `K`, `C` |
| `name` | text | no |  |  |
| `weight` | numeric(6,3) | no |  |  |
| `effective_from` | timestamptz | no |  |  |
| `is_current` | boolean | no |  |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_evaluation_dimensions`: (id)
- Unique `uq_evaluation_dimensions_key`: (marketplace, category, checks_version, dimension)
- Unique index `uq_evaluation_dimensions_current`: (marketplace, category, dimension) WHERE is_current

CHECK constraints: `ck_evaluation_dimensions_category`, `ck_evaluation_dimensions_checks_version`, `ck_evaluation_dimensions_dimension`, `ck_evaluation_dimensions_marketplace`, `ck_evaluation_dimensions_name`, `ck_evaluation_dimensions_weight`.

Triggers: `evaluation_defs_guard` (before update or delete).

#### `fix_events`

One thing that happened to a fix (0046; DOC:283, 379, 389, 411): a state move (written by the log trigger), the request (the listing's prior status, reason and approval pointer, recorded only), a validation round, a seller_edit or feedback. Append-only (the 0042/07 guard); seq is the replay order; actor_user_id and job_run_id are soft references.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `fix_id` | uuid | no |  | FK -> `optimization_versions.id` |
| `listing_id` | uuid | no |  | FK -> `listings.id` |
| `seq` | bigint | no | set by trigger |  |
| `kind` | text | no |  | allowed: `state`, `request`, `validation`, `seller_edit`, `feedback` |
| `from_state` | text | yes |  | allowed: `proposed`, `validated`, `approved`, `rejected`, `published`, `verified_live`, `verify_failed` |
| `to_state` | text | yes |  | allowed: `proposed`, `validated`, `approved`, `rejected`, `published`, `verified_live`, `verify_failed` |
| `round` | smallint | yes |  |  |
| `prior_status` | text | yes |  |  |
| `prior_status_reason` | text | yes |  |  |
| `prior_approved_version_id` | uuid | yes |  | FK -> `listing_versions.id` |
| `issue_keys` | text[] | yes |  |  |
| `target_fields` | text[] | yes |  |  |
| `version_id` | uuid | yes |  | FK -> `listing_versions.id` |
| `validation` | jsonb | yes |  | listing text and the seller's words: never granted to the read roles |
| `passed` | boolean | yes |  |  |
| `changes` | jsonb | yes |  |  |
| `report` | jsonb | yes |  |  |
| `changed_paths` | text[] | yes |  |  |
| `reason_code` | text | yes |  |  |
| `note` | text | yes |  |  |
| `cost_usd` | numeric(12,6) | no | `0` |  |
| `actor_user_id` | uuid | yes |  |  |
| `job_run_id` | uuid | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_fix_events`: (id)
- Unique `uq_fix_events_tenant_id_id`: (tenant_id, id)
- Index `ix_fix_events_fix`: (tenant_id, fix_id, seq)
- Index `ix_fix_events_listing`: (tenant_id, listing_id, created_at DESC)

Composite foreign keys:

- `fk_fix_events_listing_id_prior_approved_version_id`: (listing_id, prior_approved_version_id) -> `listing_versions` (listing_id, id)
- `fk_fix_events_listing_id_version_id`: (listing_id, version_id) -> `listing_versions` (listing_id, id)
- `fk_fix_events_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id)
- `fk_fix_events_fix_id`: (tenant_id, fix_id, listing_id) -> `optimization_versions` (tenant_id, id, listing_id) - the fix, on its own listing

CHECK constraints: `ck_fix_events_changed_paths`, `ck_fix_events_changes`, `ck_fix_events_cost_usd`, `ck_fix_events_feedback`, `ck_fix_events_from_state`, `ck_fix_events_issue_keys`, `ck_fix_events_kind`, `ck_fix_events_note`, `ck_fix_events_passed`, `ck_fix_events_prior_status`, `ck_fix_events_prior_status_reason`, `ck_fix_events_reason_code`, `ck_fix_events_report`, `ck_fix_events_request`, `ck_fix_events_round`, `ck_fix_events_seller_edit`, `ck_fix_events_state`, `ck_fix_events_target_fields`, `ck_fix_events_to_state`, `ck_fix_events_validation`, `ck_fix_events_validation_kind`, `ck_fix_events_validation_round`.

Triggers: `listing_health_append_only` (before update or delete), `listing_health_append_only_truncate` (before truncate).

#### `health_check_results`

One check's result in one scan (TL:458-459); append-only, inserted with its scan row.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `scan_id` | uuid | no |  | FK -> `health_scans.id` |
| `check_id` | text | no |  |  |
| `dimension` | text | no |  | allowed: `T`, `S`, `A`, `K`, `C` |
| `result` | text | no |  | allowed: `score`, `not_applicable`, `no_data` |
| `score` | smallint | yes |  |  |
| `status` | text | yes |  |  |
| `evidence` | jsonb | no | `'[]'::jsonb` | the EvidenceItem list; never granted to the read roles |
| `source` | text | no |  | allowed: `code`, `judge`, `code_judge` |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_health_check_results`: (id)
- Unique `uq_health_check_results_scan_check`: (tenant_id, scan_id, check_id)
- Unique `uq_health_check_results_tenant_id_id`: (tenant_id, id)

Composite foreign keys:

- `fk_health_check_results_scan_id`: (tenant_id, scan_id) -> `health_scans` (tenant_id, id)

CHECK constraints: `ck_health_check_results_check_id`, `ck_health_check_results_dimension`, `ck_health_check_results_evidence`, `ck_health_check_results_letter`, `ck_health_check_results_result`, `ck_health_check_results_score_range`, `ck_health_check_results_scored`, `ck_health_check_results_source`.

Triggers: `listing_health_append_only` (before update or delete), `listing_health_append_only_truncate` (before truncate).

#### `health_issues`

One issue a scan reported (TL:461). approval_required is always true; app_rw changes only status and the Inbox link; recommendation and fix are never granted to the read roles.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `scan_id` | uuid | no |  | FK -> `health_scans.id` |
| `issue_key` | text | no |  |  |
| `check_ids` | text[] | no |  |  |
| `severity` | text | no |  | allowed: `critical`, `high`, `medium`, `low` |
| `impact` | numeric(4,3) | no |  |  |
| `confidence` | numeric(4,3) | no |  |  |
| `effort` | smallint | no |  |  |
| `priority` | numeric(4,3) | no |  |  |
| `root_cause` | text | yes |  | allowed: `keyword_mapping_incomplete`, `facts_incomplete`, `wrong_fact`, `required_attribute_missing`, `wrong_product_type` |
| `label` | text | no |  | allowed: `confirmed_violation`, `suspected_policy`, `content_quality`, `technical`, `unknown` |
| `recommendation` | text | no |  |  |
| `approval_required` | boolean | no | `true` |  |
| `status` | text | no | `'open'` | allowed: `open`, `resolved`, `dismissed` |
| `fix` | jsonb | yes |  |  |
| `listing_issue_id` | uuid | yes |  | FK -> `listing_issues.id`, ON DELETE SET NULL (listing_issue_id); the Inbox mirror (v2-3), cleared when that Inbox row is deleted |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_health_issues`: (id)
- Unique `uq_health_issues_scan_issue`: (tenant_id, scan_id, issue_key)
- Unique `uq_health_issues_tenant_id_id`: (tenant_id, id)

Composite foreign keys:

- `fk_health_issues_scan_id`: (tenant_id, scan_id) -> `health_scans` (tenant_id, id)
- `fk_health_issues_listing_issue_id`: (tenant_id, listing_issue_id) -> `listing_issues` (tenant_id, id) ON DELETE SET NULL (listing_issue_id)

CHECK constraints: `ck_health_issues_approval_required`, `ck_health_issues_check_ids`, `ck_health_issues_confidence`, `ck_health_issues_effort`, `ck_health_issues_fix`, `ck_health_issues_impact`, `ck_health_issues_issue_key`, `ck_health_issues_label`, `ck_health_issues_priority`, `ck_health_issues_recommendation`, `ck_health_issues_root_cause`, `ck_health_issues_severity`, `ck_health_issues_status`.

Triggers: `set_updated_at` (before update).

#### `health_scans`

One finished listing-health scan (TL:456-457), of a draft version or of a snapshot. Append-only: inserted once when the scan ends (created_at), never updated; the only change the guard lets through is the job-retention job_run_id SET NULL.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `listing_id` | uuid | yes |  | FK -> `listings.id` |
| `listing_version_id` | uuid | yes |  | FK -> `listing_versions.id` |
| `snapshot_id` | uuid | yes |  | FK -> `listing_snapshots.id` |
| `reason` | text | no |  | allowed: `creation_gate`, `manual`, `bulk`, `monitor`, `fix_verify` |
| `status` | text | no |  | allowed: `succeeded`, `unavailable`, `failed` |
| `job_run_id` | uuid | yes |  | FK -> `job_runs.id`, ON DELETE SET NULL (job_run_id) |
| `previous_scan_id` | uuid | yes |  | FK -> `health_scans.id` |
| `engine_version` | text | yes |  |  |
| `checks_version` | integer | yes |  |  |
| `model_versions` | jsonb | yes |  |  |
| `score` | numeric(5,2) | yes |  |  |
| `band` | text | yes |  | allowed: `healthy`, `needs_work`, `at_risk`, `critical`, `insufficient_data` |
| `coverage` | numeric(5,4) | yes |  |  |
| `confidence` | text | yes |  | allowed: `high`, `medium`, `low` |
| `hard_gates` | text[] | no | `'{}'::text[]` |  |
| `not_measured` | text[] | no | `'{}'::text[]` |  |
| `data_as_of` | timestamptz | yes |  |  |
| `report` | jsonb | yes |  | the HealthReport document; never granted to the read roles |
| `input_digest` | bytea | yes |  |  |
| `cost_usd` | numeric(10,4) | no | `0` |  |
| `created_at` | timestamptz | no | `now()` |  |
| `content_band` | text | yes |  | allowed: `healthy`, `needs_work`, `at_risk`, `critical`; 0046 (v1.1 report split): Content Quality's band and the compliance section; NULL on rows written before 0046 or by an engine without the split |
| `compliance_score` | numeric(5,2) | yes |  |  |
| `compliance_state` | text | yes |  | allowed: `clear`, `issues`, `blocked`, `unknown` |
| `compliance_coverage` | numeric(5,4) | yes |  |  |
| `category_pack_version` | integer | yes |  |  |

Keys and indexes:

- Primary key `pk_health_scans`: (id)
- Unique `uq_health_scans_job_run_id`: (tenant_id, job_run_id)
- Unique `uq_health_scans_tenant_id_id`: (tenant_id, id)
- Index `ix_health_scans_listing`: (tenant_id, listing_id, created_at DESC)
- Index `ix_health_scans_snapshot`: (tenant_id, snapshot_id, created_at DESC)

Composite foreign keys:

- `fk_health_scans_previous_scan_id`: (tenant_id, previous_scan_id) -> `health_scans` (tenant_id, id)
- `fk_health_scans_job_run_id`: (tenant_id, job_run_id) -> `job_runs` (tenant_id, id) ON DELETE SET NULL (job_run_id)
- `fk_health_scans_snapshot_id`: (tenant_id, snapshot_id) -> `listing_snapshots` (tenant_id, id)
- `fk_health_scans_listing_id_listing_version_id`: (listing_id, listing_version_id) -> `listing_versions` (listing_id, id)
- `fk_health_scans_listing_version_id`: (tenant_id, listing_version_id) -> `listing_versions` (tenant_id, id)
- `fk_health_scans_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id)

CHECK constraints: `ck_health_scans_band`, `ck_health_scans_category_pack_version`, `ck_health_scans_checks_version`, `ck_health_scans_compliance`, `ck_health_scans_compliance_coverage`, `ck_health_scans_compliance_score`, `ck_health_scans_compliance_state`, `ck_health_scans_confidence`, `ck_health_scans_content_band`, `ck_health_scans_cost_usd`, `ck_health_scans_coverage`, `ck_health_scans_critical`, `ck_health_scans_engine_version`, `ck_health_scans_hard_gates`, `ck_health_scans_input_digest`, `ck_health_scans_listing`, `ck_health_scans_model_versions`, `ck_health_scans_not_measured`, `ck_health_scans_reason`, `ck_health_scans_report`, `ck_health_scans_score`, `ck_health_scans_status`, `ck_health_scans_succeeded`, `ck_health_scans_target`.

Triggers: `listing_health_append_only` (before update or delete), `listing_health_append_only_truncate` (before truncate).

#### `listing_snapshots`

What a marketplace showed for one seller SKU at fetched_at (TL:455). Append-only by grant; the five jsonb columns are never granted to the read roles.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `marketplace_account_id` | uuid | no |  | FK -> `marketplace_accounts.id` |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `seller_sku` | text | no |  |  |
| `asin` | text | yes |  |  |
| `listing_id` | uuid | yes |  | FK -> `listings.id`, ON DELETE SET NULL (listing_id); NULL: the SKU is not a Kuinn listing (cleared when the listing is deleted) |
| `origin` | text | no |  | allowed: `status_sync`, `catalog_import`, `monitor`, `fix_verify`, `scan_refresh` |
| `product_type` | text | yes |  |  |
| `statuses` | text[] | no | `'{}'::text[]` |  |
| `suppressed` | boolean | no | `false` |  |
| `suppressed_signal` | text | yes |  | allowed: `search_suppressed`, `listing_suppressed`, `buyable_not_discoverable` |
| `attributes` | jsonb | no | `'{}'::jsonb` |  |
| `issues` | jsonb | no | `'[]'::jsonb` |  |
| `offers` | jsonb | no | `'[]'::jsonb` |  |
| `content` | jsonb | no | `'{}'::jsonb` |  |
| `content_digest` | bytea | no |  |  |
| `changes` | jsonb | yes |  |  |
| `fetched_at` | timestamptz | no |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `field_digests` | jsonb | yes |  | 0046 (DOC:398, 402): field path -> hex sha256, and the NormalisedError items; NULL on rows written before 0046 (not recorded); never granted to the read roles |
| `normalised_errors` | jsonb | yes |  |  |

Keys and indexes:

- Primary key `pk_listing_snapshots`: (id)
- Unique `uq_listing_snapshots_tenant_id_id`: (tenant_id, id)
- Index `ix_listing_snapshots_account_created`: (tenant_id, marketplace_account_id, created_at) - 0047 (built CONCURRENTLY): the monitor's daily event window per account (created_at)
- Index `ix_listing_snapshots_digest`: (tenant_id, content_digest)
- Index `ix_listing_snapshots_listing`: (tenant_id, listing_id, fetched_at DESC)
- Index `ix_listing_snapshots_sku`: (tenant_id, marketplace_account_id, seller_sku, fetched_at DESC)

Composite foreign keys:

- `fk_listing_snapshots_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id) ON DELETE SET NULL (listing_id)
- `fk_listing_snapshots_marketplace_account_id_marketplace`: (marketplace_account_id, marketplace) -> `marketplace_accounts` (id, marketplace)
- `fk_listing_snapshots_marketplace_account_id`: (tenant_id, marketplace_account_id) -> `marketplace_accounts` (tenant_id, id)

CHECK constraints: `ck_listing_snapshots_attributes`, `ck_listing_snapshots_changes`, `ck_listing_snapshots_content`, `ck_listing_snapshots_content_digest`, `ck_listing_snapshots_field_digests`, `ck_listing_snapshots_issues`, `ck_listing_snapshots_marketplace`, `ck_listing_snapshots_normalised_errors`, `ck_listing_snapshots_offers`, `ck_listing_snapshots_origin`, `ck_listing_snapshots_seller_sku`, `ck_listing_snapshots_suppressed`, `ck_listing_snapshots_suppressed_signal`.

#### `marketplace_capabilities`

One cell of the API capability matrix (0046; DOC:335): what marketplace lets Kuinn do for capability, versioned per pair (content immutable, only is_current moves, never deleted). Platform data: no tenant, no RLS, written only by the capabilities load CLI.

**Tenant-scoped:** no (platform-global or tenant-less; no RLS).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `capability` | text | no |  | allowed: `read_listing`, `read_issues`, `read_offer`, `write`, `validate_dry_run`, `schema_source`, `search_terms_field`, `catalog_search`, `reports` |
| `version` | integer | no |  |  |
| `access` | text | no |  | allowed: `yes`, `no`, `role_pending` |
| `status` | text | no |  | allowed: `unsupported`, `limited`, `api_validated`, `schema_validated`, `sandbox_tested`, `live_tested` |
| `fields` | text[] | no | `'{}'::text[]` |  |
| `restrictions` | text | yes |  |  |
| `rate_limit` | text | yes |  |  |
| `effective_from` | timestamptz | no |  |  |
| `is_current` | boolean | no |  |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_marketplace_capabilities`: (id)
- Unique `uq_marketplace_capabilities_key`: (marketplace, capability, version)
- Unique index `uq_marketplace_capabilities_current`: (marketplace, capability) WHERE is_current

CHECK constraints: `ck_marketplace_capabilities_access`, `ck_marketplace_capabilities_capability`, `ck_marketplace_capabilities_fields`, `ck_marketplace_capabilities_marketplace`, `ck_marketplace_capabilities_no_access`, `ck_marketplace_capabilities_rate_limit`, `ck_marketplace_capabilities_restrictions`, `ck_marketplace_capabilities_status`, `ck_marketplace_capabilities_version`.

Triggers: `marketplace_capabilities_guard` (before update or delete).

#### `optimization_versions`

One proposed fix of a listing (TL:463), from its before-version to its after-version; the state moves forward only, and approved needs an approved after-version.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `listing_id` | uuid | no |  | FK -> `listings.id` |
| `before_version_id` | uuid | no |  | FK -> `listing_versions.id` |
| `after_version_id` | uuid | yes |  | FK -> `listing_versions.id` |
| `before_digest` | bytea | no |  |  |
| `after_digest` | bytea | yes |  |  |
| `before_scan_id` | uuid | no |  | FK -> `health_scans.id` |
| `after_scan_id` | uuid | yes |  | FK -> `health_scans.id` |
| `verify_scan_id` | uuid | yes |  | FK -> `health_scans.id` |
| `state` | text | no | `'proposed'` | allowed: `proposed`, `validated`, `approved`, `rejected`, `published`, `verified_live`, `verify_failed` |
| `proposed_at` | timestamptz | no | `now()` |  |
| `approved_at` | timestamptz | yes |  |  |
| `published_at` | timestamptz | yes |  |  |
| `verified_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |
| `validated_at` | timestamptz | yes |  | 0046: when the fix passed its safety checks (state validated); frozen after proposed |

Keys and indexes:

- Primary key `pk_optimization_versions`: (id)
- Unique `uq_optimization_versions_tenant_id_id`: (tenant_id, id)
- Unique `uq_optimization_versions_tenant_id_id_listing_id`: (tenant_id, id, listing_id) - 0046: the key fix_events references, so an event names its fix's own listing
- Unique index `uq_optimization_versions_open`: (tenant_id, listing_id) WHERE state IN ('proposed', 'validated', 'approved', 'published')

Composite foreign keys:

- `fk_optimization_versions_after_scan_id`: (tenant_id, after_scan_id) -> `health_scans` (tenant_id, id)
- `fk_optimization_versions_before_scan_id`: (tenant_id, before_scan_id) -> `health_scans` (tenant_id, id)
- `fk_optimization_versions_verify_scan_id`: (tenant_id, verify_scan_id) -> `health_scans` (tenant_id, id)
- `fk_optimization_versions_listing_id_after_version_id`: (listing_id, after_version_id) -> `listing_versions` (listing_id, id)
- `fk_optimization_versions_listing_id_before_version_id`: (listing_id, before_version_id) -> `listing_versions` (listing_id, id)
- `fk_optimization_versions_after_version_id`: (tenant_id, after_version_id) -> `listing_versions` (tenant_id, id)
- `fk_optimization_versions_before_version_id`: (tenant_id, before_version_id) -> `listing_versions` (tenant_id, id)
- `fk_optimization_versions_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id)

CHECK constraints: `ck_optimization_versions_after`, `ck_optimization_versions_after_digest`, `ck_optimization_versions_approved_at`, `ck_optimization_versions_before_digest`, `ck_optimization_versions_published_at`, `ck_optimization_versions_state`, `ck_optimization_versions_validated`, `ck_optimization_versions_verified_at`.

Triggers: `optimization_versions_guard` (before insert or update), `optimization_versions_log_insert` (after insert), `optimization_versions_log_state` (after update of state), `set_updated_at` (before update).

### Market data (V2): keywords, comparable products and fee tables tables

#### `comparables`

One stored competitor refresh of its one owner, a Kuinn listing or a product that may have no listing: exactly one of listing_id and product_id is set (ck_comparables_owner). At most 10 other sellers' products of the same product type, the seller's own item and the search terms, each in the frozen competitor model's JSON (api/v1/schemas/competitors.py), prices as given (amount text plus currency). One row per refresh job; the newest 10 per owner are kept. own_price is the own price that was used, with its source and time (services/market_data/own_price.py).

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `listing_id` | uuid | yes |  | FK -> `listings.id`, ON DELETE CASCADE |
| `product_id` | uuid | yes |  | FK -> `products.id`, ON DELETE CASCADE |
| `marketplace_account_id` | uuid | no |  | FK -> `marketplace_accounts.id` |
| `job_run_id` | uuid | yes |  | FK -> `job_runs.id`, ON DELETE SET NULL (job_run_id) |
| `anchor_sku` | text | no |  |  |
| `anchor_asin` | text | yes |  |  |
| `query` | jsonb | no | `'[]'::jsonb` |  |
| `own` | jsonb | yes |  |  |
| `own_price` | jsonb | yes |  |  |
| `items` | jsonb | no | `'[]'::jsonb` |  |
| `pricing` | text | no |  | allowed: `ok`, `partial`, `role_missing` |
| `cannot_measure` | text[] | no | `'{}'::text[]` |  |
| `partial` | boolean | no | `false` |  |
| `fetched_at` | timestamptz | no |  |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_comparables`: (id)
- Unique `uq_comparables_job_run_id`: (tenant_id, job_run_id)
- Unique `uq_comparables_tenant_id_id`: (tenant_id, id)
- Index `ix_comparables_listing`: (tenant_id, listing_id, fetched_at DESC)
- Index `ix_comparables_marketplace_account`: (tenant_id, marketplace_account_id)
- Index `ix_comparables_product`: (tenant_id, product_id, fetched_at DESC) WHERE product_id IS NOT NULL

Composite foreign keys:

- `fk_comparables_job_run_id`: (tenant_id, job_run_id) -> `job_runs` (tenant_id, id) ON DELETE SET NULL (job_run_id)
- `fk_comparables_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id) ON DELETE CASCADE
- `fk_comparables_marketplace_account_id`: (tenant_id, marketplace_account_id) -> `marketplace_accounts` (tenant_id, id)
- `fk_comparables_product_id`: (tenant_id, product_id) -> `products` (tenant_id, id) ON DELETE CASCADE

CHECK constraints: `ck_comparables_anchor_asin`, `ck_comparables_anchor_sku`, `ck_comparables_cannot_measure`, `ck_comparables_items`, `ck_comparables_own`, `ck_comparables_own_price`, `ck_comparables_owner`, `ck_comparables_pricing`, `ck_comparables_query`.

#### `fee_tables`

A brand's own fee table for one marketplace and category (Q37: tenant-owned, nothing seeded; a missing pair reads not_set). id has no server default: the service derives it (uuid5). rules is opaque here (the API's FeeRules checks it) and never granted to the read roles. version starts at 1 and goes up by one per saved change.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no |  | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `category` | text | no |  |  |
| `rules` | jsonb | no |  |  |
| `version` | integer | no |  |  |
| `updated_by` | uuid | no |  | FK -> `tenant_memberships.user_id` |
| `updated_at` | timestamptz | no | `now()` |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_fee_tables`: (id)
- Unique `uq_fee_tables_pair`: (tenant_id, marketplace, category)
- Unique `uq_fee_tables_tenant_id_id`: (tenant_id, id)
- Index `ix_fee_tables_updated_by`: (tenant_id, updated_by)

Composite foreign keys:

- `fk_fee_tables_updated_by`: (tenant_id, updated_by) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_fee_tables_category`, `ck_fee_tables_marketplace`, `ck_fee_tables_rules`, `ck_fee_tables_version`.

Triggers: `set_updated_at` (before update).

#### `listing_keyword_sets`

The trusted keyword clusters of one scan of a Kuinn listing, with the listing version captured when the scan inputs were built (stale once the listing's current version moves) and, for a snapshot target, the snapshot. Insert-only: app_rw holds no UPDATE or DELETE.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `listing_id` | uuid | no |  | FK -> `listings.id` |
| `scan_id` | uuid | no |  | FK -> `health_scans.id` |
| `listing_version_id` | uuid | no |  | FK -> `listing_versions.id` |
| `snapshot_id` | uuid | yes |  | FK -> `listing_snapshots.id` |
| `engine_version` | text | no |  |  |
| `clusters` | jsonb | no | `'[]'::jsonb` |  |
| `coverage` | jsonb | no | `'[]'::jsonb` |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_listing_keyword_sets`: (id)
- Unique `uq_listing_keyword_sets_scan_id`: (tenant_id, scan_id)
- Unique `uq_listing_keyword_sets_tenant_id_id`: (tenant_id, id)
- Index `ix_listing_keyword_sets_listing`: (tenant_id, listing_id, created_at DESC)
- Index `ix_listing_keyword_sets_snapshot`: (tenant_id, snapshot_id) WHERE snapshot_id IS NOT NULL
- Index `ix_listing_keyword_sets_version`: (listing_version_id)

Composite foreign keys:

- `fk_listing_keyword_sets_scan_id`: (tenant_id, scan_id) -> `health_scans` (tenant_id, id)
- `fk_listing_keyword_sets_snapshot_id`: (tenant_id, snapshot_id) -> `listing_snapshots` (tenant_id, id)
- `fk_listing_keyword_sets_listing_id_listing_version_id`: (listing_id, listing_version_id) -> `listing_versions` (listing_id, id)
- `fk_listing_keyword_sets_listing_version_id`: (tenant_id, listing_version_id) -> `listing_versions` (tenant_id, id)
- `fk_listing_keyword_sets_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id)

CHECK constraints: `ck_listing_keyword_sets_clusters`, `ck_listing_keyword_sets_coverage`, `ck_listing_keyword_sets_engine_version`.

Triggers: `listing_health_append_only` (before update or delete), `listing_health_append_only_truncate` (before truncate).

### Operations: jobs, imports, auth, publishing ledger tables

#### `idempotency_keys`

Stored responses for requests sent with an `Idempotency-Key` header, so a retried request returns the first response instead of acting twice.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `tenant_id` | uuid | no |  | PK; FK -> `tenants.id`, ON DELETE CASCADE |
| `key` | text | no |  | PK |
| `endpoint` | text | no |  |  |
| `request_hash` | bytea | no |  | sha256 of endpoint + body; never granted to the read-only roles |
| `response_status` | integer | yes |  |  |
| `response_json` | jsonb | yes |  |  |
| `user_id` | uuid | no |  | FK -> `tenant_memberships.user_id` |
| `expires_at` | timestamptz | no |  |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_idempotency_keys`: (tenant_id, key)
- Index `ix_idempotency_keys_expires_at`: (expires_at)

Composite foreign keys:

- `fk_idempotency_keys_user_id`: (tenant_id, user_id) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_idempotency_keys_request_hash`.

#### `import_column_maps`

A seller header mapped onto the importer's accepted names (0027, SI14). samples are seller cells for the seller's own review: never sent to a model, never on the read-only roles, cleared at confirm or after 7 days.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_app_ro`, `t_migrator`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `status` | text | no |  | allowed: `mapping`, `ready`, `confirmed`, `failed` |
| `headers` | text[] | no |  |  |
| `headers_digest` | text | no |  |  |
| `mappings` | jsonb | no |  |  |
| `samples` | jsonb | yes |  | SQL NULL, never a JSON null (the samples CHECK refuses one) |
| `job_id` | uuid | yes |  |  |
| `created_by_user_id` | uuid | no |  | FK -> `tenant_memberships.user_id` |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |
| `confirmed_at` | timestamptz | yes |  |  |

Keys and indexes:

- Primary key `pk_import_column_maps`: (id)
- Unique `uq_import_column_maps_tenant_id_id`: (tenant_id, id)
- Index `ix_import_column_maps_tenant_id_created_at`: (tenant_id, created_at DESC)

Composite foreign keys:

- `fk_import_column_maps_created_by_user_id`: (tenant_id, created_by_user_id) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_import_column_maps_confirmed`, `ck_import_column_maps_headers`, `ck_import_column_maps_headers_digest`, `ck_import_column_maps_mappings`, `ck_import_column_maps_samples`, `ck_import_column_maps_status`.

Triggers: `set_updated_at` (before update).

#### `import_rows`

One row of an import file, its parse status and the product it created or updated.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `import_id` | uuid | no |  | FK -> `imports.id`, ON DELETE CASCADE |
| `row_number` | integer | no |  |  |
| `sku` | text | yes |  |  |
| `parent_sku` | text | yes |  |  |
| `raw_row` | jsonb | no |  | cells as uploaded: untrusted, may hold party contact data; no read-only grant |
| `status` | text | no |  | allowed: `pending`, `imported`, `failed` |
| `product_id` | uuid | yes |  | FK -> `products.id`, ON DELETE SET NULL (product_id) |
| `error_report_json` | jsonb | yes |  |  |
| `job_id` | uuid | yes |  | soft reference |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_import_rows`: (id)
- Unique `uq_import_rows_tenant_id_id`: (tenant_id, id)
- Unique `uq_import_rows_tenant_id_import_id_row_number`: (tenant_id, import_id, row_number)
- Index `ix_import_rows_tenant_id_import_id_status`: (tenant_id, import_id, status, row_number)

Composite foreign keys:

- `fk_import_rows_import_id`: (tenant_id, import_id) -> `imports` (tenant_id, id) ON DELETE CASCADE
- `fk_import_rows_product_id`: (tenant_id, product_id) -> `products` (tenant_id, id) ON DELETE SET NULL (product_id)

CHECK constraints: `ck_import_rows_row_number`, `ck_import_rows_status`.

#### `imports`

One uploaded CSV file and its progress counters. The file is in object storage.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `storage_key` | text | no |  |  |
| `filename` | text | no |  |  |
| `status` | text | no |  | allowed: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled` |
| `total_rows` | integer | yes |  |  |
| `imported_rows` | integer | no |  |  |
| `failed_rows` | integer | no |  |  |
| `job_id` | uuid | no |  | FK -> `job_runs.id` |
| `created_by` | uuid | no |  | FK -> `tenant_memberships.user_id` |
| `finished_at` | timestamptz | yes |  |  |
| `error_report_json` | jsonb | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `column_map_id` | uuid | yes |  | the confirmed column map the upload used (0027; soft reference) |

Keys and indexes:

- Primary key `pk_imports`: (id)
- Unique `uq_imports_tenant_id_id`: (tenant_id, id)
- Index `ix_imports_job_id`: (job_id)

Composite foreign keys:

- `fk_imports_job_id`: (tenant_id, job_id) -> `job_runs` (tenant_id, id)
- `fk_imports_created_by`: (tenant_id, created_by) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_imports_status`.

#### `job_runs`

The source of truth for every background job (generate, publish, status sync, import, image check, brand embed): status, attempts, lease, result. The queue entry only carries this row's id.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `jr_by_id`, `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `kind` | text | no |  | allowed: `listing_generate`, `listing_publish`, `listing_status_sync`, `bulk_import`, `image_compliance`, `brand_embed`, `health_scan`, `monitor_pass` |
| `queue` | text | no | set by trigger | allowed: `default`, `publish`, `scan`; set by the BEFORE INSERT trigger job_runs_set_queue(), whatever the caller sends |
| `status` | text | no | `'queued'` | allowed: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled`, `dead_letter` |
| `node` | text | yes |  |  |
| `attempt` | integer | no | `0` |  |
| `max_attempts` | integer | no | `3` |  |
| `queue_job_id` | text | yes |  |  |
| `listing_id` | uuid | yes |  | FK -> `listings.id` |
| `entity_type` | text | no |  | allowed: `listing`, `import`, `image`, `brand_document`, `image_candidate`, `size_chart_read`, `error_proposal`, `category_suggestion`, `column_map`, `photo_facts_read`, `photo_match`, `photo_links`, `health_scan`, `optimization_version`, `monitor_pass`, `catalog_import`, `import_draft`, `competitor_refresh`, `fee_estimate` |
| `entity_id` | uuid | no |  |  |
| `idempotency_key` | text | yes |  |  |
| `payload_json` | jsonb | no |  |  |
| `result_json` | jsonb | yes |  |  |
| `error_report_json` | jsonb | yes |  |  |
| `correlation_id` | uuid | no |  |  |
| `request_id` | text | yes | set by the app on insert |  |
| `parent_job_id` | uuid | yes |  | FK -> `job_runs.id`; unique |
| `created_by` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `batch_id` | uuid | yes |  | FK -> `batches.id` |
| `error_code` | text | yes |  |  |
| `cost_reserved_usd` | numeric(12,6) | no | `0` |  |
| `queued_at` | timestamptz | no | `now()` |  |
| `started_at` | timestamptz | yes |  |  |
| `lease_expires_at` | timestamptz | yes |  |  |
| `finished_at` | timestamptz | yes |  |  |
| `traceparent` | text | yes | set by the app on insert | added in revision 0009: the enqueuing request's W3C trace context (CHECK ck_job_runs_traceparent_format) |

Keys and indexes:

- Primary key `pk_job_runs`: (id)
- Unique `uq_job_runs_parent_job_id`: (parent_job_id) - one requeue per job
- Unique `uq_job_runs_tenant_id_id`: (tenant_id, id)
- Index `ix_job_runs_batch`: (tenant_id, batch_id) WHERE batch_id IS NOT NULL
- Index `ix_job_runs_budget_started_at`: (started_at) INCLUDE (tenant_id, cost_reserved_usd) WHERE kind IN ('listing_generate', 'brand_embed', 'image_compliance', 'health_scan') - 0025 (V1 hardening #10), rebuilt by 0042: the budget admission's sums over the reserving kinds
- Index `ix_job_runs_budget_tenant_started_at`: (tenant_id, started_at) INCLUDE (cost_reserved_usd) WHERE kind IN ('listing_generate', 'brand_embed', 'image_compliance', 'health_scan')
- Index `ix_job_runs_dead_letter`: (finished_at DESC) WHERE status = 'dead_letter'
- Index `ix_job_runs_dead_letter_tenant`: (tenant_id, finished_at DESC) WHERE status = 'dead_letter'
- Index `ix_job_runs_entity`: (tenant_id, entity_type, entity_id)
- Index `ix_job_runs_lease`: (lease_expires_at) WHERE status = 'running'
- Index `ix_job_runs_recent`: (tenant_id, queued_at DESC, id DESC)
- Index `ix_job_runs_waiting_generate`: (tenant_id, queued_at, id) WHERE kind = 'listing_generate' AND status = 'queued' AND queue_job_id IS NULL - 0045 (v2-2): the waiting generations the per-tenant backlog promotes in order
- Unique index `ux_job_runs_idempotency_key`: (tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL
- Unique index `ux_job_runs_live`: (tenant_id, listing_id, kind) WHERE status IN ('queued', 'running')

Composite foreign keys:

- `fk_job_runs_batch_id`: (tenant_id, batch_id) -> `batches` (tenant_id, id)
- `fk_job_runs_parent_job_id`: (tenant_id, parent_job_id) -> `job_runs` (tenant_id, id)
- `fk_job_runs_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id)
- `fk_job_runs_created_by`: (tenant_id, created_by) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_job_runs_attempt`, `ck_job_runs_entity_type`, `ck_job_runs_failure_report`, `ck_job_runs_finished`, `ck_job_runs_kind`, `ck_job_runs_lease`, `ck_job_runs_listing_kinds`, `ck_job_runs_max_attempts`, `ck_job_runs_no_auto_publish`, `ck_job_runs_node`, `ck_job_runs_queue`, `ck_job_runs_status`, `ck_job_runs_traceparent_format`.

Triggers: `job_runs_guard` (before update), `job_runs_set_queue` (before insert), `publish_gate` (before insert).

#### `listing_submissions`

The write-ahead ledger of every submission sent to a marketplace: one row per attempt, written before the call, then updated with the outcome. Payload and raw response are in object storage, referenced by key and sha256.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `listing_id` | uuid | no |  | FK -> `listings.id` |
| `listing_version_id` | uuid | no |  | FK -> `listing_versions.id` |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart` |
| `marketplace_account_id` | uuid | no |  | FK -> `marketplace_accounts.id` |
| `job_id` | uuid | no |  | FK -> `job_runs.id` |
| `attempt` | smallint | no |  |  |
| `operation` | text | no |  | allowed: `create`, `update`, `patch` |
| `field_paths` | text[] | yes |  |  |
| `payload_sha256` | bytea | no |  |  |
| `payload_storage_key` | text | no |  |  |
| `facts_digest` | bytea | no |  |  |
| `idempotency_key` | text | no |  |  |
| `submission_ref` | text | yes |  |  |
| `outcome` | text | no | `'pending'` | allowed: `pending`, `accepted`, `partially_accepted`, `rejected`, `error`, `live`, `superseded` |
| `error_code` | text | yes |  |  |
| `retry_justification` | text | yes |  | allowed: `changed_input`, `retryable_condition`, `marketplace_transition`, `human_resolution` |
| `previous_submission_id` | uuid | yes |  | FK -> `listing_submissions.id` |
| `corrections_json` | jsonb | yes |  |  |
| `requested_by_user_id` | uuid | no |  | FK -> `tenant_memberships.user_id` |
| `actor_type` | text | no |  | allowed: `user`, `system` |
| `error_report_json` | jsonb | yes |  |  |
| `raw_response_sha256` | bytea | yes |  |  |
| `raw_response_storage_key` | text | yes |  |  |
| `sent_at` | timestamptz | yes |  |  |
| `responded_at` | timestamptz | yes |  |  |
| `resolved_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_listing_submissions`: (id)
- Unique `uq_listing_submissions_id_listing_id_listing_version_id`: (id, listing_id, listing_version_id) - the previous-attempt and per-field target
- Unique `uq_listing_submissions_listing_id_listing_version_id_attempt`: (listing_id, listing_version_id, attempt)
- Unique `uq_listing_submissions_tenant_id_id`: (tenant_id, id)
- Unique `uq_listing_submissions_tenant_id_marketplace_idempotency_key`: (tenant_id, marketplace, idempotency_key)
- Index `ix_listing_submissions_attempts`: (tenant_id, listing_id, created_at DESC, id DESC)
- Index `ix_listing_submissions_job_id`: (job_id)
- Index `ix_listing_submissions_submission_ref`: (tenant_id, marketplace, submission_ref) WHERE submission_ref IS NOT NULL
- Index `ix_listing_submissions_tenant_id_responded_at`: (tenant_id, responded_at) INCLUDE (outcome, marketplace) WHERE responded_at IS NOT NULL - added in revision 0009: publish success rate for analytics
- Unique index `ux_ls_open`: (listing_id) WHERE outcome IN ('pending', 'accepted') - at most one open submission per listing

Composite foreign keys:

- `fk_listing_submissions_job_id`: (tenant_id, job_id) -> `job_runs` (tenant_id, id)
- `fk_listing_submissions_previous_submission_id`: (previous_submission_id, listing_id, listing_version_id) -> `listing_submissions` (id, listing_id, listing_version_id)
- `fk_listing_submissions_listing_version_id`: (listing_id, listing_version_id) -> `listing_versions` (listing_id, id)
- `fk_listing_submissions_listing_id_marketplace`: (listing_id, marketplace) -> `listings` (id, marketplace)
- `fk_listing_submissions_listing_id`: (tenant_id, listing_id) -> `listings` (tenant_id, id)
- `fk_listing_submissions_marketplace_account_id_marketplace`: (marketplace_account_id, marketplace) -> `marketplace_accounts` (id, marketplace)
- `fk_listing_submissions_marketplace_account_id`: (tenant_id, marketplace_account_id) -> `marketplace_accounts` (tenant_id, id)
- `fk_listing_submissions_requested_by_user_id`: (tenant_id, requested_by_user_id) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_listing_submissions_actor_type`, `ck_listing_submissions_attempt`, `ck_listing_submissions_error_code`, `ck_listing_submissions_error_report`, `ck_listing_submissions_facts_digest`, `ck_listing_submissions_field_paths`, `ck_listing_submissions_marketplace`, `ck_listing_submissions_operation`, `ck_listing_submissions_outcome`, `ck_listing_submissions_payload_sha256`, `ck_listing_submissions_payload_storage_key`, `ck_listing_submissions_raw_response_sha256`, `ck_listing_submissions_raw_response_storage_key`, `ck_listing_submissions_resolved`, `ck_listing_submissions_responded`, `ck_listing_submissions_retry_justification`, `ck_listing_submissions_retry_pair`, `ck_listing_submissions_system_changed_input`.

Triggers: `ls_guard` (before insert or update).

#### `oauth_states`

Short-lived state of a marketplace OAuth connect flow (state hash, PKCE verifier) and, between callback and confirm, the sealed token pair.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `oauth_states_hash_delete`, `oauth_states_hash_select`, `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `state_hash` | bytea | no |  | unique; sha256 of the raw state; never granted to the read-only roles |
| `user_id` | uuid | no |  | FK -> `tenant_memberships.user_id` |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart` |
| `code_verifier` | text | yes |  | the PKCE verifier; never granted to the read-only roles |
| `expires_at` | timestamptz | no |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `token_enc` | bytea | yes |  | added in revision 0006: a pending row holds the sealed token pair between the callback and the confirm; a state row leaves all six NULL. Never granted to the read-only roles. |
| `kms_key_version` | text | yes |  |  |
| `seller_id` | text | yes |  |  |
| `region` | text | yes |  |  |
| `scopes` | text[] | yes |  |  |
| `token_expires_at` | timestamptz | yes |  |  |

Keys and indexes:

- Primary key `pk_oauth_states`: (id)
- Unique `uq_oauth_states_state_hash`: (state_hash) - the callback carries no JWT: the row is found by hash, the tenant comes from it
- Unique `uq_oauth_states_tenant_id_id`: (tenant_id, id)

Composite foreign keys:

- `fk_oauth_states_user_id`: (tenant_id, user_id) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_oauth_states_marketplace`, `ck_oauth_states_pending_bounds`, `ck_oauth_states_pending_complete`, `ck_oauth_states_pending_no_verifier`, `ck_oauth_states_state_hash`.

#### `publish_field_results`

Per-field result of a submission for each listing item (child SKU). Append-only.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `submission_id` | uuid | no |  | FK -> `listing_submissions.id` |
| `listing_id` | uuid | no |  |  |
| `listing_version_id` | uuid | no |  |  |
| `listing_item_id` | uuid | no |  | FK -> `listing_items.id` |
| `field` | text | no |  | a mkos_schemas.paths field path (the revision's CHECK mirrors FIELD_PATH_PATTERNS) |
| `status` | text | no |  | allowed: `succeeded`, `failed`, `skipped` |
| `error_json` | jsonb | yes |  |  |
| `marketplace_code` | text | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_publish_field_results`: (id)
- Unique `uq_publish_field_results_submission_id_listing_item_id_field`: (submission_id, listing_item_id, field)
- Unique `uq_publish_field_results_tenant_id_id`: (tenant_id, id)
- Index `ix_publish_field_results_retry`: (tenant_id, listing_id, listing_version_id, listing_item_id, field, created_at DESC)

Composite foreign keys:

- `fk_publish_field_results_listing_item_id`: (listing_item_id, listing_id) -> `listing_items` (id, listing_id)
- `fk_publish_field_results_submission_id_listing_id`: (submission_id, listing_id, listing_version_id) -> `listing_submissions` (id, listing_id, listing_version_id)
- `fk_publish_field_results_submission_id`: (tenant_id, submission_id) -> `listing_submissions` (tenant_id, id)

CHECK constraints: `ck_publish_field_results_error_json`, `ck_publish_field_results_field`, `ck_publish_field_results_status`.

#### `rate_limit_counters`

Per-minute request counters for the rate limiter. No tenant, no RLS, UNLOGGED (emptied after a crash, which is fine for counters).

**Tenant-scoped:** no (platform-global or tenant-less; no RLS). **UNLOGGED** table.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `bucket_key` | text | no |  | PK |
| `window_start` | timestamptz | no |  | PK |
| `n` | integer | no |  |  |

Keys and indexes:

- Primary key `pk_rate_limit_counters`: (bucket_key, window_start)

CHECK constraints: none.

#### `refresh_tokens`

Login refresh tokens (sha256 only), with rotation family and revocation. The source of truth for logout.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `refresh_tokens_hash`, `refresh_tokens_own`, `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `user_id` | uuid | no |  | FK -> `tenant_memberships.user_id`, ON DELETE CASCADE |
| `token_hash` | bytea | no |  | unique; sha256 of the raw token; never granted to the read-only roles |
| `expires_at` | timestamptz | no |  |  |
| `revoked_at` | timestamptz | yes |  |  |
| `replaced_by` | uuid | yes |  | FK -> `refresh_tokens.id`, ON DELETE SET NULL (replaced_by) |
| `user_agent` | text | yes |  |  |
| `ip` | inet | yes |  |  |
| `family_id` | uuid | no |  |  |
| `revoked_reason` | text | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `amr` | text[] | yes |  | 0011 (DPP-1): how the family was proven, copied on every rotation |
| `mfa_at` | timestamptz | yes |  |  |
| `device_id` | uuid | yes |  | 0013 (ADR-0023): the trusted browser that began the family and when (no foreign key: a removed browser must not turn its sessions into ordinary ones) |
| `device_auth_at` | timestamptz | yes |  |  |

Keys and indexes:

- Primary key `pk_refresh_tokens`: (id)
- Unique `uq_refresh_tokens_tenant_id_id`: (tenant_id, id)
- Unique `uq_refresh_tokens_token_hash`: (token_hash) - looked up by hash before any tenant is known

Composite foreign keys:

- `fk_refresh_tokens_replaced_by`: (tenant_id, replaced_by) -> `refresh_tokens` (tenant_id, id) ON DELETE SET NULL (replaced_by)
- `fk_refresh_tokens_user_id`: (tenant_id, user_id) -> `tenant_memberships` (tenant_id, user_id) ON DELETE CASCADE

CHECK constraints: `ck_refresh_tokens_amr`, `ck_refresh_tokens_device`, `ck_refresh_tokens_token_hash`.

### Audit trail and brand voice tables

#### `audit_log`

The append-only audit trail: who did what to which entity, with an allow-listed before/after. `tenant_id` is NULL only for platform events.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced); `tenant_id` may be NULL for platform rows. **RLS policies:** `audit_insert`, `audit_read`, `t_migrator`, `t_platform`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | yes |  | FK -> `tenants.id` |
| `actor_type` | text | no |  | allowed: `user`, `system`, `staff` |
| `actor_user_id` | uuid | yes |  | FK -> `tenant_memberships.user_id` |
| `actor_email` | text | yes |  | personal data: a snapshot, redacted with the actor |
| `action` | text | no |  |  |
| `entity_type` | text | no |  |  |
| `entity_id` | uuid | yes |  |  |
| `before` | jsonb | yes |  |  |
| `after` | jsonb | yes |  |  |
| `request_id` | text | yes | set by the app on insert |  |
| `reason` | text | yes |  | untrusted text, never a prompt input |
| `job_id` | uuid | yes |  | soft reference (no FK): job_runs are pruned sooner |
| `ip` | inet | yes |  |  |
| `occurred_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_audit_log`: (id)
- Index `ix_audit_log_job_id`: (job_id) WHERE job_id IS NOT NULL
- Index `ix_audit_log_platform`: (occurred_at DESC) WHERE tenant_id IS NULL
- Index `ix_audit_log_tenant_id_actor`: (tenant_id, actor_user_id, occurred_at DESC)
- Index `ix_audit_log_tenant_id_entity`: (tenant_id, entity_type, entity_id, occurred_at DESC)
- Index `ix_audit_log_tenant_id_occurred_at`: (tenant_id, occurred_at DESC, id DESC)

Composite foreign keys:

- `fk_audit_log_actor_user_id`: (tenant_id, actor_user_id) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_audit_log_actor_type`, `ck_audit_log_platform_actor`, `ck_audit_log_reason`, `ck_audit_log_staff_actor`, `ck_audit_log_user_actor`.

Triggers: `append_only_guard` (before update or delete), `append_only_truncate` (before truncate).

#### `brand_chunks`

A chunk of brand text with its 1536-dimension embedding (pgvector), used to retrieve brand voice for generation. The text is untrusted prompt data.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `type` | text | no |  | allowed: `tone_rule`, `glossary`, `compliance`, `example` |
| `text` | text | no |  |  |
| `embedding` | vector(1536) | no |  |  |
| `embedding_model` | text | no |  |  |
| `content_hash` | text | no |  |  |
| `source_type` | text | no |  | allowed: `brand_document`, `brand_profile`, `listing_version`; polymorphic, no FK: brand_document, brand_profile or listing_version |
| `source_id` | uuid | no |  |  |
| `chunk_index` | integer | no | `0` |  |
| `token_count` | integer | yes |  |  |
| `is_active` | boolean | no | `true` |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_brand_chunks`: (id)
- Unique `uq_brand_chunks_tenant_id_id`: (tenant_id, id)
- Index `brand_chunks_embedding_idx`: USING hnsw (embedding vector_cosine_ops) WITH (ef_construction = 64, m = 16) - cosine HNSW index for brand-voice search, built CONCURRENTLY in revision 0002b
- Index `brand_chunks_tenant_type_idx`: (tenant_id, type) WHERE is_active
- Unique index `uq_brand_chunks_active_source`: (tenant_id, source_type, source_id, chunk_index, embedding_model) WHERE is_active

CHECK constraints: `ck_brand_chunks_chunk_index`, `ck_brand_chunks_source_type`, `ck_brand_chunks_token_count`, `ck_brand_chunks_type`.

Triggers: `set_updated_at` (before update).

#### `brand_documents`

An uploaded brand guideline document. The file is in object storage; the row tracks its processing status and chunk count.

**Tenant-scoped:** yes (`tenant_id` + RLS enabled and forced). **RLS policies:** `t_migrator`, `t_platform`, `t_tenant`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `tenant_id` | uuid | no |  | FK -> `tenants.id`, ON DELETE CASCADE |
| `filename` | text | no |  |  |
| `storage_key` | text | no |  | an object key, never a URL |
| `status` | text | no | `'uploaded'` | allowed: `uploaded`, `processing`, `ready`, `failed` |
| `job_id` | uuid | yes |  | soft reference (no FK): job_runs are pruned sooner |
| `chunk_count` | integer | no | `0` |  |
| `created_by` | uuid | no |  | FK -> `tenant_memberships.user_id` |
| `content_type` | text | no |  |  |
| `bytes` | bigint | no |  |  |
| `content_hash` | text | no |  |  |
| `error_report_json` | jsonb | yes |  |  |
| `deleted_at` | timestamptz | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_brand_documents`: (id)
- Unique `uq_brand_documents_tenant_id_id`: (tenant_id, id)
- Unique `uq_brand_documents_tenant_id_storage_key`: (tenant_id, storage_key)
- Index `ix_brand_documents_job_id`: (job_id) WHERE job_id IS NOT NULL
- Unique index `uq_brand_documents_tenant_id_content_hash`: (tenant_id, content_hash) WHERE deleted_at IS NULL

Composite foreign keys:

- `fk_brand_documents_created_by`: (tenant_id, created_by) -> `tenant_memberships` (tenant_id, user_id)

CHECK constraints: `ck_brand_documents_bytes`, `ck_brand_documents_chunk_count`, `ck_brand_documents_error_report_json`, `ck_brand_documents_filename`, `ck_brand_documents_status`, `ck_brand_documents_storage_key`.

Triggers: `set_updated_at` (before update).

### Platform-global reference data tables

#### `ai_credit_state`

ai_credit_state: the one platform row that holds the AI provider pause and the last OpenRouter /key check. app_rw reads it and records checks and pauses; ai_credit_state_guard lets only staff (or the migrator-owned app_ai_credit_auto_clear) clear a pause. CHECKs live in the revision.

**Tenant-scoped:** no `tenant_id`, but RLS is enabled and forced. **RLS policies:** `acs_read`, `acs_write`, `t_migrator`, `t_platform`.

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | smallint | no |  | PK |
| `paused_reason` | text | yes |  | allowed: `credit_exhausted`, `key_invalid` |
| `paused_at` | timestamptz | yes |  |  |
| `limit_usd` | numeric(12,6) | yes |  |  |
| `usage_usd` | numeric(12,6) | yes |  |  |
| `remaining_usd` | numeric(12,6) | yes |  |  |
| `checked_at` | timestamptz | yes |  |  |
| `resumed_at` | timestamptz | yes |  |  |
| `resumed_by_user_id` | uuid | yes |  | FK -> `users.id`, ON DELETE SET NULL |
| `updated_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_ai_credit_state`: (id)

CHECK constraints: `ck_ai_credit_state_one_row`, `ck_ai_credit_state_paused`, `ck_ai_credit_state_reason`.

Triggers: `ai_credit_state_guard` (before update), `set_updated_at` (before update).

#### `attribute_columns`

Maps typed fact columns (for example `products.mrp`) to their dictionary key.

**Tenant-scoped:** no (platform-global or tenant-less; no RLS).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `table_name` | text | no |  | PK; allowed: `products`, `brand_profiles` |
| `column_name` | text | no |  | PK |
| `attribute_key` | text | no |  | FK -> `attribute_definitions.key`, ON DELETE RESTRICT |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_attribute_columns`: (table_name, column_name)

CHECK constraints: `ck_attribute_columns_table_name`.

#### `attribute_definitions`

The attribute dictionary: every product fact key, where it is stored, who may own it, its type and which sources may set it.

**Tenant-scoped:** no (platform-global or tenant-less; no RLS).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `key` | text | no |  | PK |
| `section` | text | no |  | allowed: `identity`, `classification`, `attributes`, `care`, `compliance`, `commercial`, `dimensions` |
| `storage` | text | no |  | allowed: `column`, `attributes` |
| `owner_levels` | text[] | no |  |  |
| `value_type` | text | no |  | allowed: `text`, `text_list`, `enum`, `enum_list`, `number`, `integer`, `boolean`, `money`, `measure`, `composition`, `object`, `party` |
| `unit` | text | yes |  |  |
| `vocabulary` | text[] | yes |  |  |
| `input_aliases` | text[] | no |  |  |
| `is_critical` | boolean | no |  |  |
| `allowed_sources` | text[] | no |  |  |
| `min_confidence` | numeric(3,2) | yes |  |  |
| `confirm_agent_captures` | boolean | no |  |  |
| `brd_ref` | text | yes |  |  |
| `enabled` | boolean | no |  |  |
| `revision` | integer | no | `nextval('rules_revision_seq')` |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_attribute_definitions`: (key)

CHECK constraints: `ck_ad_critical_confirms`, `ck_ad_critical_never_ai`, `ck_attribute_definitions_key`, `ck_attribute_definitions_min_confidence`, `ck_attribute_definitions_owner_levels`, `ck_attribute_definitions_section`, `ck_attribute_definitions_storage`, `ck_attribute_definitions_value_type`.

Triggers: `dictionary_guard` (before update or delete).

#### `category_attributes`

Which dictionary attributes matter for a category, and whether the category makes one critical.

**Tenant-scoped:** no (platform-global or tenant-less; no RLS).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `category` | text | no |  | PK |
| `attribute_key` | text | no |  | PK; FK -> `attribute_definitions.key`, ON DELETE RESTRICT |
| `relevance` | text | no |  | allowed: `core`, `common`, `optional` |
| `critical_override` | boolean | yes |  | NULL or true: a category may only tighten criticality |
| `display_order` | integer | no |  |  |
| `enabled` | boolean | no |  |  |
| `revision` | integer | no | `nextval('rules_revision_seq')` |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_category_attributes`: (category, attribute_key)

CHECK constraints: `ck_category_attributes_critical_override`, `ck_category_attributes_relevance`.

Triggers: `dictionary_guard` (before update or delete).

#### `category_templates`

A marketplace category's attribute template, versioned. At most one version per marketplace and category is current (`ct_one_current`); validation runs pin the version they used.

**Tenant-scoped:** no (platform-global or tenant-less; no RLS).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart` |
| `category` | text | no |  |  |
| `version` | integer | no |  |  |
| `is_current` | boolean | no |  |  |
| `product_type` | text | no |  |  |
| `external_category_id` | text | yes |  | adapter-only |
| `source` | text | no |  | allowed: `ptd`, `fk_vertical`, `manual` |
| `source_version` | text | yes |  |  |
| `source_digest` | bytea | yes |  |  |
| `raw_schema_key` | text | yes |  |  |
| `fetched_at` | timestamptz | yes |  |  |
| `attributes` | jsonb | no |  |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_category_templates`: (id)
- Unique `ct_id_version`: (id, version) - the (category_template_id, template_version) target on validation_runs
- Unique `ct_version_key`: (marketplace, category, version)
- Unique index `ct_one_current`: (marketplace, category) WHERE is_current

CHECK constraints: `ck_category_templates_attributes`, `ck_category_templates_marketplace`, `ck_category_templates_raw_schema_key`, `ck_category_templates_source`, `ck_category_templates_source_digest`, `ck_category_templates_version`, `ct_fetched`.

Triggers: `category_templates_guard` (before update or delete).

#### `listing_status_transitions`

The allowed listing status moves: (from, to, event) plus who may make them. The status guard trigger reads this table on every status change.

**Tenant-scoped:** no (platform-global or tenant-less; no RLS).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `from_status` | text | no |  | PK; allowed: `created`, `generating`, `validated`, `needs_review`, `approved`, `publishing`, `published`, `blocked`, `failed` |
| `to_status` | text | no |  | PK; allowed: `created`, `generating`, `validated`, `needs_review`, `approved`, `publishing`, `published`, `blocked`, `failed` |
| `event` | text | no |  | PK; allowed: `generate`, `generation_clean`, `generation_warnings`, `corrections_exhausted`, `human_task_opened`, `generation_failed`, `approve`, `reject`, `reject_regenerate`, `regenerate`, `edit`, `revalidate`, `task_answered`, `publish`, `submission_accepted`, `submission_failed`, `submission_attempts_exhausted`, `marketplace_action_required`, `marketplace_rejected`, `sync_exhausted`, `retry_publish`, `auto_resubmit`, `resume_publish`, `create`, `sync`, `refresh_requested`, `pause`, `unpause`, `archive`, `unarchive`, `auto_fix`, `fix_not_applied` |
| `actor` | text | no |  | allowed: `user`, `worker`, `any` |
| `requires_current_approval` | boolean | no | `false` |  |
| `voids_approval` | boolean | no | `false` |  |
| `allowed_reasons` | text[] | yes |  |  |
| `requires_from_reason` | text[] | yes |  |  |

Keys and indexes:

- Primary key `pk_listing_status_transitions`: (from_status, to_status, event)

CHECK constraints: `ck_listing_status_transitions_actor`, `ck_listing_status_transitions_event`, `ck_listing_status_transitions_from_status`, `ck_listing_status_transitions_moves`, `ck_listing_status_transitions_reasons`, `ck_listing_status_transitions_to_status`.

#### `marketplace_error_map`

Maps a raw marketplace error to our error code, class, retry class and the plain-language message and seller action.

**Tenant-scoped:** no (platform-global or tenant-less; no RLS).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart` |
| `match_on` | text | no |  | allowed: `code`, `category` |
| `raw_value` | text | no |  |  |
| `version` | integer | no |  |  |
| `error_code` | text | no |  |  |
| `error_class` | text | no |  | allowed: `missing_data`, `invalid_value`, `category_mismatch`, `variation_error`, `media_error`, `content_error`, `identifier_error`, `compliance_error`, `account_permission`, `marketplace_technical` |
| `retry_class` | text | no |  | allowed: `auto_retry`, `ai_correct`, `user_action`, `system_failure` |
| `severity` | text | no |  | allowed: `error`, `warning` |
| `auto_fixable` | boolean | no |  |  |
| `fix_action` | text | yes |  | allowed: `remap_value`, `reformat`, `derive_field`, `rebuild_variation` |
| `field_hint` | text | yes |  |  |
| `plain_text` | text | no |  |  |
| `seller_action` | text | yes |  |  |
| `policy_ref` | jsonb | yes |  |  |
| `enabled` | boolean | no |  |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_marketplace_error_map`: (id)
- Unique `mem_key`: (marketplace, match_on, raw_value, version)
- Index `ix_marketplace_error_map_lookup`: (marketplace, match_on, raw_value, version DESC) WHERE enabled

CHECK constraints: `ck_marketplace_error_map_error_class`, `ck_marketplace_error_map_marketplace`, `ck_marketplace_error_map_match_on`, `ck_marketplace_error_map_plain_text`, `ck_marketplace_error_map_retry_class`, `ck_marketplace_error_map_severity`, `ck_marketplace_error_map_version`, `mem_fix`, `mem_fix_action`.

Triggers: `error_map_guard` (before update or delete).

#### `marketplace_error_proposals`

marketplace_error_proposals: an AI-drafted error-map row for a marketplace code with no row. Platform-global (no tenant_id); the worker drafts it, only the migrator's errors proposals approve|reject reviews it, and nothing on the issue, planner, task or seller path reads it. The ids are soft references. CHECKs and the drafting guard live in the revision.

**Tenant-scoped:** no (platform-global or tenant-less; no RLS).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `marketplace` | text | no |  | allowed: `amazon`, `flipkart` |
| `match_on` | text | no |  |  |
| `raw_value` | text | no |  |  |
| `status` | text | no |  | allowed: `pending`, `proposed`, `approved`, `rejected`, `invalid`, `failed` |
| `tries` | smallint | no | `0` |  |
| `next_try_at` | timestamptz | yes |  |  |
| `failure_reason` | text | yes |  | allowed: `not_available`, `model_failed`, `budget`, `invalid_output` |
| `plain_cause` | text | yes |  |  |
| `suggested_fix` | text | yes |  |  |
| `lane_class` | text | yes |  | allowed: `auto`, `seller`, `marketplace` |
| `error_code` | text | yes |  |  |
| `error_class` | text | yes |  |  |
| `field_hint` | text | yes |  |  |
| `model_used` | text | yes |  |  |
| `prompt_version` | text | yes |  |  |
| `agent_run_id` | uuid | yes |  |  |
| `sample_issue_id` | uuid | yes |  |  |
| `job_id` | uuid | yes |  |  |
| `created_at` | timestamptz | no | `now()` |  |
| `updated_at` | timestamptz | no | `now()` |  |
| `reviewed_by` | uuid | yes |  |  |
| `reviewed_at` | timestamptz | yes |  |  |
| `review_note` | text | yes |  |  |
| `error_map_version` | integer | yes |  |  |

Keys and indexes:

- Primary key `pk_marketplace_error_proposals`: (id)
- Unique `uq_marketplace_error_proposals_key`: (marketplace, match_on, raw_value)
- Index `ix_marketplace_error_proposals_status`: (status, next_try_at)

CHECK constraints: `ck_marketplace_error_proposals_error_class`, `ck_marketplace_error_proposals_error_code`, `ck_marketplace_error_proposals_failure_reason`, `ck_marketplace_error_proposals_field_hint`, `ck_marketplace_error_proposals_lane_class`, `ck_marketplace_error_proposals_marketplace`, `ck_marketplace_error_proposals_match_on`, `ck_marketplace_error_proposals_model_used`, `ck_marketplace_error_proposals_no_text`, `ck_marketplace_error_proposals_plain_cause`, `ck_marketplace_error_proposals_prompt_version`, `ck_marketplace_error_proposals_raw_value`, `ck_marketplace_error_proposals_review`, `ck_marketplace_error_proposals_review_note`, `ck_marketplace_error_proposals_status`, `ck_marketplace_error_proposals_suggested_fix`, `ck_marketplace_error_proposals_text`, `ck_marketplace_error_proposals_tries`.

Triggers: `marketplace_error_proposals_guard` (before insert or update), `set_updated_at` (before update).

#### `product_type_definitions`

product_type_definitions: an Amazon Product Type Definition as fetched by app.cli templates refresh. Platform-global, SELECT-only for the app roles; the guard keeps content immutable (only is_current moves). CHECKs live in the revision. No personal column: the actor is in the audit row.

**Tenant-scoped:** no (platform-global or tenant-less; no RLS).

| Column | Type | Null | Default | Notes |
|---|---|---|---|---|
| `id` | uuid | no | `gen_random_uuid()` | PK |
| `marketplace` | text | no |  |  |
| `marketplace_id` | text | no |  |  |
| `product_type` | text | no |  |  |
| `requirements` | text | no |  | allowed: `LISTING`, `LISTING_PRODUCT_ONLY`, `LISTING_OFFER_ONLY` |
| `locale` | text | no |  |  |
| `product_type_version` | text | no |  |  |
| `requirements_enforced` | text | no |  | allowed: `ENFORCED`, `NOT_ENFORCED` |
| `display_name` | text | yes |  |  |
| `property_groups` | jsonb | no |  |  |
| `schema_json` | jsonb | no |  |  |
| `meta_schema_id` | text | yes |  |  |
| `schema_digest` | bytea | no |  |  |
| `fetched_at` | timestamptz | no |  |  |
| `is_current` | boolean | no | `false` |  |
| `created_at` | timestamptz | no | `now()` |  |

Keys and indexes:

- Primary key `pk_product_type_definitions`: (id)
- Unique `ptd_version_key`: (marketplace_id, product_type, requirements, locale, product_type_version, schema_digest)
- Unique index `ptd_one_current`: (marketplace_id, product_type, requirements, locale) WHERE is_current

CHECK constraints: `ck_product_type_definitions_display_name`, `ck_product_type_definitions_enforced`, `ck_product_type_definitions_locale`, `ck_product_type_definitions_marketplace`, `ck_product_type_definitions_marketplace_id`, `ck_product_type_definitions_meta_schema_id`, `ck_product_type_definitions_product_type`, `ck_product_type_definitions_requirements`, `ck_product_type_definitions_schema_digest`, `ck_product_type_definitions_schema_json`, `ck_product_type_definitions_version`.

Triggers: `product_type_definitions_guard` (before update or delete).

## Other database objects

Tables created by migrations that are not ORM models: `procrastinate_events`, `procrastinate_jobs`, `procrastinate_periodic_defers`, `procrastinate_workers` (procrastinate's job queue; no tenant data, no RLS).

Views: `listing_status_display` (security_invoker: RLS applies to the caller), `marketplace_error_catalog` (security_invoker: RLS applies to the caller), `product_status_display` (security_invoker: RLS applies to the caller). Both are read-only display projections of listing and product status.

Trigger functions and the tables they guard:

| Function | Tables |
|---|---|
| `ai_credit_state_guard()` | `ai_credit_state` |
| `append_only_guard()` | `agent_runs`, `audit_log`, `review_decisions`, `validation_runs` |
| `category_templates_guard()` | `category_templates` |
| `dictionary_guard()` | `attribute_definitions`, `category_attributes` |
| `error_map_guard()` | `marketplace_error_map` |
| `evaluation_defs_guard()` | `evaluation_checks`, `evaluation_dimensions`, `marketplace_capabilities` |
| `facts_guard()` | `brand_profiles`, `product_colourways`, `products` |
| `human_tasks_guard()` | `human_tasks` |
| `image_slot_guard()` | `images` |
| `images_provenance_guard()` | `images` |
| `images_refuse_public_delete()` | `images` |
| `job_runs_guard()` | `job_runs` |
| `job_runs_set_queue()` | `job_runs` |
| `last_owner_guard()` | `tenant_memberships` |
| `li_guard()` | `listing_items` |
| `listing_health_append_only()` | `fix_events`, `health_check_results`, `health_scans`, `listing_keyword_sets` |
| `listing_issues_guard()` | `listing_issues` |
| `listing_repairs_guard()` | `listing_repairs` |
| `listings_status_events()` | `listings` |
| `listings_status_guard()` | `listings` |
| `ls_guard()` | `listing_submissions` |
| `lv_guard()` | `listing_versions` |
| `marketplace_error_proposals_guard()` | `marketplace_error_proposals` |
| `optimization_versions_guard()` | `optimization_versions` |
| `optimization_versions_log()` | `optimization_versions` |
| `product_type_definitions_guard()` | `product_type_definitions` |
| `publish_gate()` | `job_runs` |
| `review_bulk_backstop()` | `review_decisions` |
| `rules_guard()` | `rules` |
| `set_updated_at()` | `ai_credit_state`, `batch_items`, `brand_chunks`, `brand_documents`, `brand_profiles`, `business_parties`, `category_requests`, `fee_tables`, `health_issues`, `human_tasks`, `image_candidates`, `images`, `import_column_maps`, `invitations`, `listing_issues`, `listing_items`, `listings`, `marketplace_accounts`, `marketplace_error_proposals`, `optimization_versions`, `performance`, `photo_links`, `product_colourways`, `products`, `rules`, `signup_requests`, `sku_counters`, `tenant_memberships`, `tenants`, `users`, `variant_matrix_cells` |
| `signup_requests_info_guard()` | `signup_requests` |
| `signup_requests_status_handle_guard()` | `signup_requests` |
| `signup_requests_verified_via_guard()` | `signup_requests` |
| `trusted_devices_guard()` | `trusted_devices` |
| `user_mfa_factors_guard()` | `user_mfa_factors` |
| `users_auth_state_guard()` | `users` |
| `users_credential_guard()` | `users` |
| `users_platform_admin_guard()` | `users` |
| `variant_guard()` | `products` |
| `variant_matrix_complete()` | `products`, `variant_matrix_cells` |
| `variant_matrix_guard()` | `variant_matrix_cells` |

<!-- END GENERATED -->
