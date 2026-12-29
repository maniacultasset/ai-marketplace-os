# Database Architecture — AI Marketplace OS

_Design proposal · 2026-09-27 (Day 7, pre-S1) · rev 3: review fixes on rev 2 (site alignment: product facts, publishing ledger, issues and tasks, rules and templates, site DDL mapping); changes listed in §11.3 · Owner: backend lead (the user) · Readers: backend lead, contributors · Nothing here is built yet._

**Summary.** Everything durable lives in one database, **PostgreSQL 17 with pgvector** (ADR-0003), on Cloud SQL in asia-south1 (ADR-0001): brands (tenants) and their people, product facts with their sources, AI-written listings with every version, approvals, the marketplace submission ledger, issues and human questions, the audit trail, background jobs, brand-voice vectors and (ADR-0004) the job queue, so there is no Redis (pending the spike). We chose it because the database itself **refuses unsafe actions**: a trigger blocks self-approval, another refuses an AI-sourced value for a critical compliance fact, privileges keep the audit log append-only, row-level security (RLS) hides one brand's rows from another even when app code has a bug, and composite foreign keys stop rows from linking across brands (job references are the documented soft exceptions). Every brand row carries `tenant_id`; a person has one global login and a **membership** (role) per brand; nothing reaches a marketplace until someone who did not write it approves it, and nothing counts as live until the marketplace confirms it; every schema change is backward-compatible, so rollback is always "redeploy the previous tag". **Rev 2** aligns the schema with the client spec site, which is the source of truth (`docs/PROCESS.md` §2). Where the site contradicts itself or we depart from it, §11.4 names the TEAM-QUESTIONS row (`Tn`); its Default is what we build until the team answers.

## 1. About this document

| Tag | Meaning | Changed by |
|---|---|---|
| **[Site]** | Required by the client spec site (`L####` = line in `docs/source/system-arch-llms-full.txt`; `[nn]` = spec page). It wins over the Canon and our ADRs (`docs/PROCESS.md` §2). Names and CHECK details under a [Site] item may still be [Proposed] | the client, via TEAM-QUESTIONS |
| **[Canon]** | A row in `docs/canon/CANON.md` / `CANON-ADDENDUM.md` (`A§n` = Addendum §n), or a base-spec column the Canon ledger extends with "+ …". **[Canon ADR-000N]** = an accepted "Amendments by ADR" row (ADR-0001 to ADR-0005). **[Canon inv. n]** = invariant n in `docs/RULES.md` §1 | PR to CANON.md |
| **[Decided 2026-09-27]** | A user decision in `docs/STATE.md`, recorded as **proposed** ADR-0006 (identity), ADR-0007 (variants) and ADR-0008 (approval); CANON.md lists their row as "proposed, not yet in force". Written **[Decided, ADR-000N proposed]**. Provisional wherever it departs from the site (ADR-0006 until T23 is answered). Only the columns the decision names carry this tag; constraints on them are [Proposed] | the user |
| **[Proposed]** | **Pending approval.** A catalogus move (`#n`, `docs/research/catalogus.md`) or a design detail from this doc. Nothing is built before approval and an ADR. In diagrams, Proposed items say "Proposed" | the user |
| **[Fix KI-x]** / **[Fix]** | **Proposed fix, pending approval,** for a defect in `docs/review/KNOWN-ISSUES.md` A/B/C, or (plain [Fix]) in rev 1 of this doc. Listed in §11.2 | Tech Lead (ADR + Canon PR) |
| **[Pending]** | Waits on a gate: the ADR-0004 queue spike | gate owner |

**How to read it.** For the picture, read §2–§4 and the diagrams. To write a migration, use the §5 tables, then §8 (ledger, expand/contract) and §11 (Canon PRs and team questions first). Appendix A maps every site table, column and BRD record to ours.

**Conventions** (unless a table says otherwise):
- Every table has `id uuid PK DEFAULT gen_random_uuid()` and `created_at timestamptz NOT NULL DEFAULT now()`. Mutable tables add `updated_at` via the `set_updated_at()` trigger [Canon].
- **"std tenant"** = `tenant_id uuid NOT NULL REFERENCES tenants(id) ON DELETE CASCADE` + anchor `UNIQUE (tenant_id, id)` [Canon].
- `→ t` = `(tenant_id, col) REFERENCES t (tenant_id, id)`; `→ m` = the same pair referencing `tenant_memberships (tenant_id, user_id)`; `→ lv` = `(listing_id, col) REFERENCES listing_versions (listing_id, id)`, which pins a version to its own listing (used with `(tenant_id, listing_id) → listings`); `→ l/mkt` = `(listing_id, marketplace) REFERENCES listings (id, marketplace)`.
- Internal FKs default to `NO ACTION`. `tenants(id)` cascades, so the final purge is one `DELETE`. Exceptions are listed on their tables: `tenant_memberships.user_id` RESTRICT, `refresh_tokens` CASCADE, `import_rows` CASCADE, two `SET NULL (col)`, the DEFERRABLE listing version pointers (§9), `brand_profiles.tenant_id` NO ACTION, and RESTRICT on the fact and family FKs (§5.2, §5.6).
- **Job references are soft** on immutable or longer-lived tables (`listing_versions`, `agent_runs`, `review_decisions`, `brand_documents`, `audit_log`, `listing_issues`, `human_tasks`): an indexed `job_id` with no FK, so 90-day `job_runs` pruning never hits an FK (§9). **The same rule covers any reference from a row kept longer to a row pruned sooner** (`listing_issues.human_task_id` and `recurrence_of_id`, §5.7); a catalog assertion refuses a hard FK in that direction (§8.2).
- Vocabularies are `TEXT + CHECK`, never ENUM [Canon]. Timestamps are `timestamptz` (UTC). A type ending in `?` is nullable. Every `marketplace` column has `CHECK (marketplace IN ('amazon','flipkart'))` [Proposed; T9].
- **Digests:** every sha256 column (`*_sha256`, `*_digest`, `token_hash`, `state_hash`, `request_hash`) is `bytea` with `CHECK (octet_length(col) = 32)`; PostgreSQL has no `bytea(n)`.

## 2. Which database and why

**Verdict [Canon, reaffirmed]: PostgreSQL + pgvector as the single database.** It is the only option that meets all four hard requirements: (1) invariants enforced inside the commit (CHECKs, triggers, FKs); (2) an RLS tenant backstop; (3) vector search in the same transaction, under the same tenant filter; (4) managed on every cloud, and identical in local Docker.

| Option | Maker-checker + audit in DB | RLS | Vectors in txn | Queue in txn | Managed + local | Verdict |
|---|---|---|---|---|---|---|
| **PostgreSQL 17 + pgvector** | CHECK, triggers, composite FKs, grants | native + FORCE | HNSW | procrastinate | yes | **chosen** |
| MySQL 8/9 | partial | no | no ANN (community) | no | yes | fails RLS, vectors |
| MongoDB Atlas | no FKs; triggers after commit | no | eventually consistent | no | Atlas only | fails invariants |
| DynamoDB / Firestore | no joins, no FKs | no | none/limited | no | single cloud | fails integrity |
| + separate vector DB | — | namespaces | dual writes | — | extra vendor | **named non-goal** |

**Year 1 is small:** 5–30 tenants, ~50k products, 1k-row imports, 20 concurrent generations [Decided 2026-09-27 #6]. That is ≈10 GB and ~60k vectors: one modest instance, no sharding.

**PostgreSQL major: [Canon ADR-0003] 17** (site says 16: T2). Supported to Nov 2029, faster VACUUM for the queue, pgvector 0.8.5 on every host. 18 adds `uuidv7()`, async I/O and skip scan, but not every host offers it yet. **Minimums:** PG ≥ 16 (for `GRANT … WITH INHERIT FALSE, SET TRUE`) and pgvector ≥ 0.8.2 (0002b checks this, CVE-2026-3172). **IDs:** `gen_random_uuid()` (v4); UUIDv7 is open decision 14.

**Host: [Canon ADR-0001] Cloud SQL for PostgreSQL 17, Enterprise edition, asia-south1.**
- **Prod:** `db-custom-1-3840`, zonal, 30 GB SSD autoresize, automated backups + **PITR 7 days**, `max_connections = 100`, pgvector 0.8.5. Connection ledger **78 of 100** (API 30, worker 30, migration job 5, proxy/admin 10, reserved 3).
- **Staging:** shared-core `db-f1-micro` (or `db-g1-small`), stopped off-hours; its pool budget is in §10.
- **Access:** Cloud Run's built-in Cloud SQL connection (T5); laptops use the Cloud SQL Auth Proxy.
- **Still to verify on Cloud SQL** (open decision 3): `GRANT … WITH INHERIT FALSE, SET TRUE` and the non-superuser bootstrap (§8.1).

**Job queue: [Canon ADR-0004] procrastinate on Postgres (T3), [Pending] its 1-day spike.**

| | procrastinate (Canon ADR-0004) | Redis + ARQ (fallback if the spike fails) |
|---|---|---|
| Enqueue | same txn as domain rows + `job_runs`; can't be lost | after COMMIT; the gap needs a 60 s sweeper |
| Durability, parts | WAL + PITR; one datastore (rate limits, OAuth state too) | Redis Basic isn't durable; +1 service; ARQ is maintenance-only |
| Costs | LISTEN connections, UPDATE churn (fillfactor 80) | dual-write bug class |

`job_runs` fits **either** queue. It is the source of truth, the claim is a compare-and-set, the payload is just `job_run_id`, `queue_job_id` is text, and a lease plus a periodic **reaper** [Proposed] recovers jobs whose worker died (§5.4).

## 3. The big picture

```mermaid
flowchart TB
  FE["apps/web - Next.js"]
  subgraph RT["GCP Cloud Run asia-south1 - API service + worker pool, ADR-0001"]
    API["API service - FastAPI /api/v1 - role app_rw"]
    W["Worker pool - queues default, publish, scan and periodic, separate concurrency - role app_rw"]
    MJ["Cloud Run job - Alembic, purge, prune, dictionary and template loads as migrator"]
    subgraph AIP["packages/pipeline, inside the worker"]
      AI["run_listing_pipeline - NO DB session, NO credentials"]
    end
  end
  subgraph PG["Cloud SQL PostgreSQL 17 + pgvector - the only datastore"]
    DOM[("Domain tables - tenant_id + RLS")]
    VEC[("brand_chunks - vectors")]
    QT[("job_runs + procrastinate tables")]
  end
  OBJ[("GCS object storage - only keys in Postgres")]
  KMS["Cloud KMS - wraps token keys"]
  LLM["LLM and embeddings"]
  MKT["Amazon SP-API, Flipkart Seller API"]
  FE -->|"HTTPS + JWT tid"| API
  API -->|"one txn - rows + job_runs + defer"| PG
  QT -->|"NOTIFY on commit"| W
  W -->|"short txns"| PG
  W -->|"GenerationContext with PromptProductFacts"| AI
  AI -->|"5 PipelineDeps ports"| W
  AI -->|"prompts, never credentials or party contacts"| LLM
  W -->|"unwrap per call, adapters only"| KMS
  W -->|"publish and read-only status sync, adapters only"| MKT
  API -->|"signed URLs"| OBJ
  MJ -->|"DDL, purge, prune, platform data"| PG
```

- **The AI package has no DB access** [Canon]. It gets a pushed `GenerationContext` and 5 `PipelineDeps` ports. The backend worker is the only writer of `agent_runs`.
- **Blobs never go in Postgres.** The only in-row secret is the envelope-encrypted `token_enc`; submission payloads and raw marketplace responses live in object storage, referenced by key and hash.
- **No transaction stays open across an LLM, KMS, storage or marketplace call.** Pattern: short read → release → work → one short write. The one exception by design is the write-ahead submission row, which is committed *before* the marketplace call (§5.3).

## 4. Tenant isolation in four layers

```mermaid
flowchart TB
  REQ["Request with Bearer JWT"] --> L0
  subgraph L0["Identity"]
    J1["verify HS256, iss, aud, exp"] --> J2["sub = users.id, tid = active tenant"] --> J3["Proposed - membership active, tenant trial or active"]
  end
  L0 --> L1
  subgraph L1["Layer 1 - TenantScopedRepository"]
    R1["WHERE tenant_id = principal.tenant_id"] --> R2["stamps SCOPE_OK"]
  end
  L1 --> L2
  subgraph L2["Layer 2 - do_orm_execute guard"]
    G1{"TenantScoped mapper without SCOPE_OK?"}
    G1 -- yes --> G2["raise CrossTenantQueryError"]
    G1 -- no --> G3["execute"]
  end
  L2 --> L3
  subgraph L3["Layer 3 - RLS as app_rw"]
    S1["set_config app.tenant_id, txn-local"] --> S2["tenant_id = app_tenant_id"] --> S3["FORCE RLS - unset GUC gives zero rows"]
  end
  L3 --> L4
  subgraph L4["Layer 4 - composite FKs"]
    F1["child tenant_id + parent_id REFERENCES parent"] --> F2["actor columns REFERENCE tenant_memberships"]
  end
  PS["platform_scope: SCOPE_OK + READ ONLY + SET LOCAL ROLE app_platform_ro"] -. "lifts 1-2, SELECT-only branch" .-> L3
```

**Each layer catches a different bug.** The CI isolation job runs **as `app_rw`** and asserts `rolsuper = rolbypassrls = false` [Fix KI-B]. It proves each layer on its own: no repository filter → the guard raises; a hand-stamped `SCOPE_OK` → RLS returns 0 rows; a tenant-B approver on a tenant-A version → the FK rejects it. `tenant_id` sits on every tenant row, including the site's join-only tables (T59), because a policy can't enforce a join.

**GUC contract [Fix KI-B, KI-C].** Only `SELECT set_config(name, :value, true)` sets GUCs, because `SET LOCAL … = :tid` can't bind a parameter (KI-C). Helpers wrap reads in `nullif(…, '')`: pooled connections reset a setting to `''`, and the Canon's `current_setting(…)::uuid` would then raise instead of returning 0 rows.
- **Every transaction, not every session [Proposed].** A SQLAlchemy `after_begin` event re-applies `app.tenant_id` and `app.user_id` from `session.info`, because the worker uses several transactions per job.
- **No silent zero-row writes [Proposed].** A forgotten GUC makes RLS return 0 rows with no error, so state-changing repository UPDATEs (terminal write, status transition, approval, fact merge) assert `rowcount == 1`. Only the claim treats 0 rows as "drop" (§5.4).
- **Helper grants [Proposed].** 0000 revokes EXECUTE from PUBLIC by default and policy expressions run with the caller's privileges, so 0001 grants EXECUTE on the helpers, `fact_map_valid()` and `gtin_valid()` explicitly; `audit()` and its grant arrive with `0004_integrity` [S6].
- **Restorable CHECK helpers [Proposed].** Functions used in a CHECK or a GENERATED column (`fact_map_valid`, `gtin_valid`) are `LANGUAGE sql … BEGIN ATOMIC` bodies (PG14+, parsed at creation) with every reference schema-qualified, because `pg_restore` runs with `search_path = ''` and would otherwise fail on the first CHECK. The restore drill (§9) and a CI job do a `pg_dump` → `pg_restore` round trip.

```sql
CREATE FUNCTION app_tenant_id() RETURNS uuid LANGUAGE sql STABLE PARALLEL SAFE
  AS $$ SELECT nullif(current_setting('app.tenant_id', true), '')::uuid $$;
-- likewise app_user_id(), app_login_email(), app_job_id(), app_purge_tenant(), app_token_hash() (bytea)
GRANT EXECUTE ON FUNCTION app_tenant_id(), app_user_id(), app_login_email(), app_job_id(),
  app_token_hash(), fact_map_valid(jsonb, boolean), gtin_valid(text) TO app_rw, app_platform_ro, app_ro;
GRANT EXECUTE ON FUNCTION audit TO app_rw;   -- name is unique, so no argument list is needed
-- purge_tenant, redact_user, prune_* : no grant at all (migrator only, §8.1)
-- 0005 template, every tenant-owned table:
ALTER TABLE t ENABLE ROW LEVEL SECURITY;  ALTER TABLE t FORCE ROW LEVEL SECURITY;
CREATE POLICY t_tenant   ON t TO app_rw USING (tenant_id = (SELECT app_tenant_id()))
                                        WITH CHECK (tenant_id = (SELECT app_tenant_id()));
CREATE POLICY t_platform ON t FOR SELECT TO app_platform_ro, app_ro
                         USING (current_user IN ('app_platform_ro','app_ro'));
CREATE POLICY t_migrator ON t TO migrator USING (true) WITH CHECK (true);
```

**Platform reads [Fix KI-B "RLS vs platform_scope"]** use a role branch, not BYPASSRLS, which is host-dependent and would also bypass writes.
- `app_platform_ro` is NOLOGIN and SELECT-only, with no grant on secret or personal columns (§8.1). `app_rw` is a member of it `WITH INHERIT FALSE, SET TRUE`.
- `platform_scope()` (A§6) adds `SET TRANSACTION READ ONLY` and `SET LOCAL ROLE app_platform_ro`. The `current_user` guard keeps the branch shut for plain `app_rw`.
- Cross-tenant writes (seed, DLQ requeue, the reaper, the status-sync scheduler, backfills) read through `platform_scope`, then write per tenant with `set_config`. This **replaces the A§6 `readonly=False` carve-out** (§11.2 row 17).
- **Platform-global tables** (`category_templates`, `marketplace_error_map`, `attribute_definitions`, `attribute_columns`, `category_attributes`, `listing_status_transitions`) have no RLS, are SELECT-only for the app roles, and are written only by migrator-run `app.cli` commands in the Cloud Run job, audited with a NULL tenant. **`rules` is mixed** (platform rows with a NULL tenant, brand rows with one): it has RLS ENABLE + FORCE with its own policies (§5.2), and its platform rows follow the same write path.

**Limit.** RLS stops bugs, not a compromised `app_rw`, which can set its own GUCs. Secret handling, import-linter and CI greps cover that.

## 5. Domains

| § | Domain | Tables |
|---|---|---|
| 5.1 | Identity & tenancy | `tenants`, `users`, `tenant_memberships`, `invitations`, `refresh_tokens`, `audit_log` |
| 5.2 | Catalog, rules & templates | `products` (identity, family), `product_colourways`, `variant_matrix_cells`, `images`, `rules`, `category_templates`, `marketplace_error_map` |
| 5.3 | Listings, approval & publishing | `listings`, `listing_versions`, `review_decisions`, `validation_runs`, `batches`, `listing_items`, `listing_submissions`, `publish_field_results`, `listing_status_transitions` |
| 5.4 | Operations & execution | `job_runs`, `imports`/`import_rows`, `idempotency_keys`, `agent_runs`, `marketplace_accounts`, `oauth_states`, `performance`, `rate_limit_counters` |
| 5.5 | Brand voice vectors | `brand_documents`, `brand_chunks` |
| 5.6 | Product facts & compliance | `brand_profiles`, `business_parties`, the `products` fact columns, `attribute_definitions`, `attribute_columns`, `category_attributes` |
| 5.7 | Issues & human tasks | `listing_issues`, `human_tasks`, error taxonomy contracts |

### 5.1 Identity & tenancy

**Plain English.** Each brand is a **tenant**: one brand workspace with one voice and one legal business (T31); its business and compliance profile is a 1:1 `brand_profiles` row (§5.6). A person has **one global login** and a **membership** per brand carrying the role (`owner`, `operator`, `reviewer` or `admin`). The token names **one active brand**; switching brands issues a new token. v1 is **invite-only**. Important actions go to an **append-only audit log**. Brands can be suspended or offboarded, and are erased only by a controlled purge. **Auto-publish is reserved, and locked off in v1** (ADR-0008 proposed, T10).

```mermaid
erDiagram
  tenants ||--o{ tenant_memberships : "has members"
  users ||--o{ tenant_memberships : "holds"
  tenant_memberships |o--o{ tenant_memberships : "invited by - Proposed"
  tenants ||--o{ invitations : "issues"
  tenant_memberships |o--o{ invitations : "sent by - Proposed"
  users |o--o{ invitations : "accepted by - Proposed"
  tenant_memberships ||--o{ refresh_tokens : "session of"
  refresh_tokens |o--o| refresh_tokens : "replaced by, same tenant"
  tenants |o--o{ audit_log : "scopes - NULL for platform"
  tenant_memberships |o--o{ audit_log : "actor"
  tenants ||--|| brand_profiles : "extended by - Site BRD Brand record"
  tenants {
    uuid id PK "the scope itself"
    text status "trial active suspended offboarded"
    jsonb glossary "Site - map avoid to preferred"
    bool auto_publish "false in v1"
  }
  users {
    uuid id PK "JWT sub"
    text email UK "lower email"
  }
  tenant_memberships {
    uuid tenant_id FK "UK with user_id"
    uuid user_id FK
    text role "owner operator reviewer admin"
  }
  audit_log {
    uuid tenant_id FK "NULL only system or staff"
    text actor_type "user system staff"
  }
  brand_profiles {
    uuid tenant_id PK "also FK - see 5.6"
  }
```

#### `tenants` — [Site] [87]/[88] + [Canon 0001/0002] + [Decided 2026-09-27] + [Proposed #6] + [Fix KI-B]
The root table: `id`, `created_at`, `updated_at`, and **no `tenant_id`** (its `id` is the scope). [87] "primary entity representing a brand".

| Column | Type | Tag | Notes |
|---|---|---|---|
| name / slug | text | Site / Canon A§5 | slug UNIQUE; Proposed CHECK `^[a-z0-9][a-z0-9-]{1,39}$` |
| tone | text? | Site | brand voice |
| guidelines / glossary | jsonb? | Site [88] + Fix | `CHECK (jsonb_typeof(guidelines) = 'array')` of rule strings / `CHECK (jsonb_typeof(glossary) = 'object')`, a map `{term_to_avoid: preferred_term}`, e.g. [61] `{"kurta outfit": "kurta set"}` (rev 1 had `[{term, preferred}]`; T38). The JSONB is the source of truth the Rules Engine checks; `brand_embed` derives the `glossary` chunks from it. [87]/[88] `embedding_refs` is not a column: it is `brand_chunks.tenant_id` (T64) |
| status | text | Decided | `trial\|active\|suspended\|offboarded`; no default |
| plan / trial_ends_at | text? / timestamptz? | Decided | plan vocabulary open; `trial_ends_at` required while `trial` |
| auto_publish | boolean | Decided, ADR-0008 proposed | DEFAULT false; `CHECK (auto_publish = false)` in v1 |
| owner_self_approval | boolean NOT NULL DEFAULT false | 0030, ADR-0031 accepted | "Owners may approve their own listings": while true, an active `owner` may approve a version it generated or edited (API and `lv_guard`); changed only by an owner after a step-up, audited `tenant.owner_self_approval_changed`; `app_rw` UPDATE on this column |
| auto_fix_enabled | boolean NOT NULL DEFAULT true | 0038, client item 20 | "Let Kuinn fix safe listing errors automatically": while false, the resolution executor stores each repair `held` (a suggested fix) and starts no fix, re-check or resend job until the seller applies it (`POST /listings/{id}/fixes/apply`); changed only by an owner after a step-up, audited `tenant.auto_fix_enabled_changed`; `app_rw` UPDATE on this column |
| llm_daily_budget_usd | numeric(10,2)? | Proposed #6 | overrides `LLM_TENANT_DAILY_BUDGET_USD` |
| offboarded_at, purge_after, data_purged_at | timestamptz? | Proposed #6 | `(status='offboarded') = (offboarded_at IS NOT NULL)` (§9) |

- **Privileges [Proposed].** `app_rw` has no DELETE and can UPDATE only `name`, `tone`, `guidelines`, `glossary`. Lifecycle columns change only through two migrator-owned SECURITY DEFINER functions, both audited, with a pinned `search_path` (§8.1): `set_tenant_lifecycle(p_tenant, …)` (EXECUTE for `app_rw`, staff via `app.cli`; asserts `p_tenant = app_tenant_id()`; revokes tokens on suspend) and the argument-free `expire_trials()` (periodic; only `trial → suspended` where `trial_ends_at < now()`).
- **RLS:** `id = app_tenant_id()`, plus a switcher SELECT via the caller's active membership.
- `GenerationContext.brand_profile` carries tone, guidelines, glossary and the prompt-safe `brand_profiles` fields (`brand_names`, `brand_owner_type`, `content_locale`).

#### `users` — [Decided, ADR-0006 proposed; provisional until T23] replaces the site's per-tenant users; [Fix KI-A login ambiguity]
One global identity. No `tenant_id`, no role.

| Column | Type | Tag | Notes |
|---|---|---|---|
| email | text | Site / ADR-0006 | `UNIQUE (lower(email))` (site: `UNIQUE (tenant_id, email)`) |
| hashed_password / auth_provider | text? | Site / Canon | argon2id, ORM `deferred()`, never granted to read-only roles; `auth_provider` NULL in v1 |
| is_active | boolean | Canon | global login switch |
| display_name / email_verified_at, last_login_at, erased_at | text? / timestamptz? | Proposed | `erased_at` = user erasure (§9) |
| email_unverified | boolean NOT NULL DEFAULT false | 0026 | V1 hardening #12: an account an invite accept made with a password; cleared by a Google sign-in with the same verified email; such an account is not an approver |

- **Credential CHECK:** Canon's `hashed_password OR auth_provider` becomes `… OR erased_at IS NOT NULL` [Proposed] (§11.2 row 16). Canon's `UNIQUE (tenant_id, lower(email))` and its anchor are removed.
- **RLS:** self (`id = app_user_id()`); login and signup on `lower(email) = app_login_email()`; teammates via membership. No DELETE for `app_rw`.
- **[DPP-1, 0011] Lockout and password age** (ADR-0021): `failed_auth_count integer NOT NULL DEFAULT 0` (CHECK 0..10), `locked_until timestamptz`, `mfa_last_changed_at timestamptz`, `password_changed_at timestamptz NOT NULL DEFAULT now()`, `password_must_change boolean NOT NULL DEFAULT false`; read-only roles read all five. `users_auth_state_guard` raises GRD01 when anyone but migrator or a superuser sets a non-default counter or lock on INSERT, or changes either on UPDATE (the public sign-up insert passes). The counter moves only through the SECURITY DEFINER functions `app_begin_auth_attempt(u)` (the row FOR UPDATE, 5 s lock timeout), `app_note_auth_failure(u)` (10 failures lock for 900 s and reset the count) and `app_clear_auth_failures(u)` (only for `app_user_id()`), EXECUTE for `app_rw`.

#### `user_mfa_factors`, `user_recovery_codes`, `mfa_challenges`, `user_password_history` — [DPP-1, 0011; ADR-0021]
Per-user platform tables (no `tenant_id`), each `user_id → users ON DELETE CASCADE`, ENABLE + FORCE RLS with a `*_self` policy (`user_id = app_user_id()`), `t_platform` and `t_migrator`; `app_rw` has no TRUNCATE.

| Table | Columns | Notes |
|---|---|---|
| `user_mfa_factors` | kind `totp`, status `pending\|active`, `secret_blob bytea` (1..2048 bytes, the `MFA1` envelope under `mfa-secret-key`), `key_version`, `last_used_step bigint`, `created_at`, `confirmed_at`, `last_used_at` | one active and one pending per user (partial unique indexes); `user_mfa_factors_guard`: `app_rw` inserts only an unused pending factor, never rewrites the secret, key version, owner or kind, and `last_used_step` never decreases |
| `user_recovery_codes` | `code_hash bytea` UNIQUE (sha256 of user id and code, 32 bytes), `used_at`, `created_at` | 10 per set; used once (`UPDATE … WHERE used_at IS NULL RETURNING`) |
| `mfa_challenges` | `challenge_hash bytea` UNIQUE (32 bytes), purpose `login\|enroll\|password_change`, `amr text[]` (within pwd, otp, rc), `attempts` 0..5, `expires_at`, `consumed_at`, `mfa_at` (set exactly when `amr` holds otp or rc), `ip`, `user_agent`, `created_at` | extra policy `mc_hash` (`challenge_hash = app_challenge_hash()`, GUC `app.challenge_hash`); expired or consumed rows of the user are deleted on insert |
| `user_password_history` | `hashed_password text`, `created_at` | the 9 hashes before the current one (current + 9 = the last 10); no UPDATE for `app_rw` |

Read-only roles never see `secret_blob`, `code_hash`, `challenge_hash`, the challenge `ip` and `user_agent`, or any history column.

**[Google sign-in, 0012; ADR-0020]** `mfa_challenges.link_google_sub text` holds a Google account that waits to be linked until that password sign-in finishes (CHECK: 1..255 characters, only with `pwd` in `amr`), and `amr` may also hold `fed` (Google began the sign-in; never copied to a token or `refresh_tokens.amr`). `users.google_sub text` (CHECK 1..255; `uq_users_google_sub` WHERE NOT NULL; not readable by the read-only roles) is the linked Google account; `users_credential_guard` lets only migrator or a superuser write `google_sub`, `auth_provider` or `email_verified_at`, so app writes go through the SECURITY DEFINER functions `app_google_user(sub)`, `app_create_google_applicant(...)` (a password-less user with `auth_provider 'google'`, `email_verified_at now()` and the `sub`, plus a pending sign-up request `verified_via 'google'`; only for `app.login_email`), `app_link_google_sub(u, sub)` and `app_unlink_google_sub(u)` (only for `app.user_id`, only for a user with a password). `signup_requests.verified_via` (NULL or `google`) is set once, by that function.

#### `login_flows` — [Google sign-in, 0012; ADR-0020]
A platform table (no `tenant_id`; a named invariant-5 exception) holding one Google sign-in between the browser's redirects. Every row is found only by the sha256 of its single-use value (`flow_hash` UNIQUE, 32 bytes) and is bound to one browser (`binding_hash`, 32 bytes). ENABLE + FORCE RLS: `lf_hash_select` and `lf_hash_delete` (`flow_hash = app_token_hash()`), `lf_insert` (rows that expire within 15 minutes), `t_platform`, `t_migrator`; `app_rw` has no UPDATE or TRUNCATE, and each use is one `DELETE … RETURNING`. Read-only roles read `id, phase, expires_at, created_at` only. The daily maintenance run deletes expired rows (`app_prune_login_flows()`).

| Column | Notes |
|---|---|
| `phase` | `authorize` (10 minutes; `code_verifier` and `nonce_hash` set), `handle` (60 seconds), `details` (15 minutes, a new user's sign-up), `link` (15 minutes, an existing user's password step); the identity columns are set exactly when the phase is not `authorize` |
| `sub`, `email`, `hd`, `display_name`, `given_name`, `family_name` | the verified Google identity (bounded lengths) |
| `expires_at`, `created_at` | the TTL is checked on every read |


#### `trusted_devices` — [Trusted browsers, 0013; ADR-0023]
A per-user platform table (no `tenant_id`; a named invariant-5 exception like `user_mfa_factors`): one row per browser and user, created after a correct TOTP code. `token_hash` (UNIQUE) is the sha256 of the browser's 256-bit random token and `prev_token_hash` the one before it (a rotated token presented again forgets the browser); `method` = `otp`; `label` (1..64, a coarse "Chrome on macOS"); `trusted_at` (the code's time), `expires_at` (fixed, at most 30 days later; the guard caps a platform admin at 7), `last_used_at`. ENABLE + FORCE RLS: `td_self` (app_rw, own rows through `app.user_id`), `t_platform`, `t_migrator`; app_rw may UPDATE only the two hashes and `last_used_at`, and `trusted_devices_guard` keeps the old token as `prev_token_hash` on each rotation. Read-only roles never read a hash. The daily retention run deletes expired rows (`app_prune_trusted_devices()`); erasure deletes the user's rows. `mfa_challenges.trust_device` carries "trust this browser" to the forced password change (only with `otp` in `amr`); `refresh_tokens.device_id` and `device_auth_at` record the trusted browser that began a family and when (no FK; when the session is kept while its browser's trust is dropped, `device_id` is cleared and `device_auth_at` capped at the browser's expiry less 7 days, so the session never outlives the browser).
#### `tenant_memberships` — [Decided, ADR-0006 proposed; T23] new in 0001; roles [Site `users.role` L5890] [Canon A§5]
Every actor FK targets this table, so "the approver is in the same brand" is enforced by the schema. Std tenant + `updated_at`.

| Column | Type | Tag | Notes |
|---|---|---|---|
| user_id | uuid | ADR-0006 | → `users(id)` ON DELETE RESTRICT |
| role | text | Site / Canon A§5 | `owner\|operator\|reviewer\|admin` (the site's 4 values); one per membership, so `roles[]` has length 1 |
| is_active / deactivated_at | boolean / timestamptz? | ADR-0006 / Proposed | deactivate, never delete |
| invited_by_user_id / last_used_at | uuid? / timestamptz? | Proposed | → m (self) / default `tid` at login |

- **Keys:** `UNIQUE (tenant_id, user_id)` (the FK target); index on `(user_id) WHERE is_active`.
- **Last-owner trigger [Proposed]:** deferred; refuses to leave an active tenant with no active owner. It takes `pg_advisory_xact_lock(hashtext('owners:' || tenant_id))` before counting, so two owners demoting each other can't both commit (write skew); `SELECT … FOR UPDATE` on `tenants` would block every FK check against it.
- **RLS:** standard, plus own rows. These policies read GUCs only, so they never recurse.

#### `invitations` — [Decided, ADR-0006 proposed] new; placed in 0001 [Proposed]
The only way a membership is created in v1. Std tenant + `updated_at`. Reliable email delivery is open decision 18.

| Column | Type | Tag | Notes |
|---|---|---|---|
| email / role | text | Proposed / ADR-0006 | email lowercased and trimmed; one of the 4 roles |
| token_hash | bytea | ADR-0006 | sha256 of 32 random bytes; UNIQUE; the raw token exists only in the copied link (v1, ADR-0029) or the email (later) |
| invited_by_user_id / expires_at | uuid? / timestamptz | Proposed / ADR-0006 | → m (NULL = staff); 7 days (ADR-0029, open decision 6 for v1) |
| accepted_at, accepted_user_id, revoked_at | timestamptz?, uuid? | Proposed | `accepted_user_id` → `users(id)`; accepted and revoked are exclusive |

- **Status is derived,** not stored. **One pending invite per email:** partial `UNIQUE (tenant_id, email)` while pending; re-inviting revokes the old row.
- **RLS:** standard, plus a SELECT on `token_hash = app_token_hash()` for the pre-login accept step.
- **SI5 (ADR-0029):** an owner or admin creates one (only an owner invites an owner) and copies the link
  `<dashboard>/invite#token=<token>`; accept creates the account (a password, or Google when the verified email matches)
  and the membership in one transaction with the row locked; a signed-in person with the email joins. Every refusal is
  one generic 404. Audit `invitation.created|revoked|accepted` keeps `role` only.

#### `password_reset_links` — [Decided, ADR-0029 proposed] new; placed in 0017
A copied, single-use password reset link for a member (SI5). Std tenant table, no `updated_at`.

| Column | Type | Tag | Notes |
|---|---|---|---|
| user_id / issued_by_user_id | uuid / uuid | ADR-0029 | each → m (`(tenant_id, user_id)` → `tenant_memberships`) |
| token_hash | bytea | ADR-0029 | sha256 of 32 random bytes; UNIQUE, 32 bytes; the raw token exists only in the copied link |
| expires_at | timestamptz | ADR-0029 | at most `created_at + 24 hours` (CHECK) |
| used_at, revoked_at | timestamptz? | ADR-0029 | exclusive (CHECK); a new link revokes the open one |

- **One live link per member:** partial `UNIQUE (tenant_id, user_id) WHERE used_at IS NULL AND revoked_at IS NULL`.
- **RLS:** standard, plus `password_reset_links_hash` (SELECT on `token_hash = app_token_hash()`) for the public redeem.
- **Privileges:** app_rw has no TRUNCATE, UPDATE only `used_at, revoked_at`, and DELETE for the retention prune; the
  read-only roles never read `token_hash`.
- **Eligibility (enforced in the service):** a member of this tenant only, active, with a password and a confirmed TOTP,
  not a platform admin, not the issuer, an owner only by an owner, and only under `MFA_ENFORCEMENT=all`; redemption
  re-checks it and that the issuer still holds the role. Retention: 30 days after it closed. `redact_user` deletes the
  user's links; `purge_tenant` covers the table.

#### `refresh_tokens` — [Canon 0003] + [Proposed, follows ADR-0006] membership FK + [Proposed] family
Std tenant.

| Column | Type | Tag | Notes |
|---|---|---|---|
| user_id | uuid | Canon / Proposed FK | `(tenant_id, user_id)` → m ON DELETE CASCADE (exception); mints only that `tid` |
| token_hash / expires_at / revoked_at | bytea / timestamptz / timestamptz? | Canon | sha256, UNIQUE; TTL 14 days |
| replaced_by / user_agent / ip | uuid? / text? / inet? | Canon | `(tenant_id, replaced_by)` → `refresh_tokens (tenant_id, id)` ON DELETE SET NULL (replaced_by), so rotation never links across tenants; a tenant switch starts a new family |
| family_id / revoked_reason | uuid / text? | Proposed | reuse revokes the family in one UPDATE; reason `rotated\|logout\|reuse_detected\|…_deactivated\|tenant_suspended\|password_changed` (no CHECK: `password_changed` is S16's) |
| amr / mfa_at | text[]? / timestamptz? | DPP-1 (0011) | the session's proof (`pwd`, `otp`, `rc`) and when a code was entered; copied on rotation; CHECK `ck_refresh_tokens_amr` (NOT VALID, then validated); under `MFA_ENFORCEMENT=all` a refresh is refused once `mfa_at` is missing or 7 days old (ADR-0021) |

**RLS:** standard, plus a token-hash branch, plus own rows for "log out everywhere".

#### `audit_log` — [Site] [97] + [Canon 0002/0004] + [Fix KI-B ×2] + [Proposed] actor FK + [Proposed #6]
Not partitioned [Canon] (BUILD-SEQUENCE S7's monthly partitioning is superseded).

| Column | Type | Tag | Notes |
|---|---|---|---|
| id | uuid | Site | |
| tenant_id | uuid? | Fix KI-B | NULL only for platform events; FK **NO ACTION** (the Canon had CASCADE) |
| actor_type / actor_user_id / actor_email | text / uuid? / text? | Canon (site `actor` split, T65) / Proposed FK | `user\|system\|staff`; user → m (MATCH SIMPLE); email is a snapshot, required for staff, redactable |
| action, entity_type / entity_id | text / uuid? | Site [97] | e.g. `listing.approved`, `product.fact_updated` |
| before, after / request_id | jsonb? / text? | Site / Canon | changed fields only (rule below) |
| reason | text? | Site (BRD Audit Event, L929) | ≤ 1000; the human's stated reason (reject feedback, dismissal note, pause/archive reason, staff action note) or a system reason code; untrusted text, never a prompt input |
| job_id / ip | uuid? / inet? | Proposed | soft `job_id`; `ip` is personal data, redacted with the actor |
| occurred_at | timestamptz | Canon (site `timestamp`, T65) | |

- **Checks [Fix KI-B].** `tenant_id IS NOT NULL OR actor_type IN ('system','staff')`; a user actor needs `actor_user_id`, a staff actor needs `actor_email`.
- **What `before`/`after` may hold [Proposed, amended in rev 3].** `audit()` applies a **per-entity allow-list of non-personal columns**, not a blanket deny-list, because the BRD Audit Event needs old value, new value, actor and reason (L927-931) and the dashboard promises a "complete record of who/what modified any field" (L1268) [Site]. Allow-listed changes carry their old and new values: fact writes (`product.fact_updated`, `brand_profile.updated`: the changed keys' Fact envelopes, §5.6); listing `status`, `status_reason`, pause/archive; `rules.enabled`; membership `role` and `is_active`; tenant `name`, `tone`, `guidelines`, `glossary`; marketplace account `status` and the changed `settings` sections; template promotions; business-party `roles` and `source`. Every personal field (email, person or party name, phone, IP, party contact fields, addresses, GSTIN, human-task answers) stays **ids only**; an invitee is an `invitation_id`. So erasure only has to null `actor_email` and `ip` (§9). A test scans `audit_log.after` for `@` and for phone-shaped strings after the demo seed; a CI test checks every audited entity has an allow-list entry. **[S10] Built** as `audit_allowlist(entity_type) RETURNS text[]` (top-level keys of `before`/`after`; an unknown entity raises `GRD01`): `product` {`attributes`, `provenance`} (the changed keys' envelopes), `brand_profile` {`provenance`}, `listing` {`status`, `status_reason`, `paused_at`, `archived_at`}, `rules` {`enabled`}, `membership` {`role`, `is_active`}, `tenant` {`name`, `tone`, `guidelines`, `glossary`}, `marketplace_account` {`status`, `settings`}, `business_party` {`roles`, `source`}, `category_template` {`marketplace`, `category`}, `job_run` {`kind`, `status`, `parent_job_id`}, `image` {`slot`, `status`, `deleted_at`} (**[SI1]** `image.deleted` on `DELETE /images/{id}`), `listing_issue` {`status`, `resolution`}, `marketplace_error_map` {`enabled`}, `brand_document` {} and `user` {} (ids only; every `auth.*` event uses `user`); **[DW2]** 0014 adds `product_type_definition` {`marketplace_id`, `product_type`, `requirements`, `locale`, `product_type_version`} (the schema link is never one of them). The code's one registry of audited entities is `app/repositories/audit.py::AUDITED_ENTITIES`, and each member must answer `audit_allowlist`.
- **Append-only [Canon 0004].** `REVOKE UPDATE, DELETE, TRUNCATE FROM app_rw` explicitly (default privileges grant them). A trigger raises unless `session_user = 'migrator'` and a matching purge/redact/prune GUC is set (§9); it checks `session_user` because inside a SECURITY DEFINER function `current_user` is always the owner.
- **Inserts** go through `audit()` without `RETURNING` (RETURNING must also pass the SELECT policy).
- **Indexes** on `tenant_id`: `(…, occurred_at DESC, id DESC)`, `(…, entity_type, entity_id, occurred_at DESC)`, `(…, actor_user_id, occurred_at DESC)`, plus `(occurred_at DESC) WHERE tenant_id IS NULL`.
- **RLS.** SELECT own tenant only. INSERT `WITH CHECK (tenant_id = app_tenant_id() OR tenant_id IS NULL)`, so failed logins still get logged. No UPDATE.

**Identity notes.**
- **JWT claims are unchanged** [Canon D6]: `{sub, tid, roles[], email, typ, jti, iss, aud, iat, exp}`, with `sub = users.id`. Login also returns `memberships[]`; `JWTClaims` goes into `mkos_schemas/auth.py` [Fix KI-B]. FastAPI issues the token (T7).
- **Login:** set `app.login_email` → verify argon2id → set `app.user_id` → list active memberships → pick the `tid` by `last_used_at`. Reusing a refresh token revokes its whole family.
- **Tenant switch** mints a new token pair and a new refresh family. It is the only **carve-out** from `docs/RULES.md` §3: the requested tenant is read from the request and validated against the caller's own active memberships (ADR + `docs/RULES.md` edit, §11.2 row 18).
- **Identity RLS branches** (login email, token hashes, `jr_by_id`, the tenant switcher) are named invariant-5 exceptions, each with its own isolation test (§11.2 row 19).
- **Per-request membership probe [Proposed]:** one index lookup. It rejects inactive members and suspended tenants, and RBAC uses the row's role instead of JWT roles that can be up to 30 min stale.
- **Staff** have no `users` row in v1. They act through `app.cli` as `actor_type='staff'`. Who may clear `blocked` and failed-publish listings and requeue DLQ rows (the KI-A ops role) is open decision 17.

### 5.2 Catalog, rules & templates

**Plain English.** **Products** hold the seller's facts, marketplace-neutral. **Apparel** is a style → colour → size family, and the **complete size × colour matrix** is stored, including combinations that don't exist, so no variant is ever invented (BRD §7). **Images** are object keys in fixed slots, optionally tied to a colour. **Category templates** are versioned copies of each marketplace's schema; **rules** are versioned policy rows, never code; the **error map** turns raw marketplace codes into our taxonomy. All three are data, so we can always show which rulebook and schema judged a listing.

```mermaid
erDiagram
  tenants ||--|| brand_profiles : "extended by"
  tenants ||--o{ business_parties : "address book"
  brand_profiles }o--o| business_parties : "default parties"
  tenants ||--o{ products : "owns"
  products |o--o{ products : "style of variant"
  products }o--o| business_parties : "party overrides"
  products ||--o{ product_colourways : "colour level"
  products ||--o{ variant_matrix_cells : "matrix of style"
  product_colourways |o--o{ variant_matrix_cells : "colour axis"
  variant_matrix_cells |o--o| products : "sellable child"
  products ||--o{ images : "has"
  product_colourways |o--o{ images : "colour keyed"
  attribute_definitions ||--o{ category_attributes : "per category"
  attribute_definitions ||--o{ attribute_columns : "typed columns - Proposed"
  attribute_definitions ||..o{ products : "keys of attributes"
  products ||--o{ listings : "one per style or standalone and marketplace"
  tenants {
    uuid id PK "the scope"
    jsonb glossary "map avoid to preferred - Fix"
  }
  brand_profiles {
    uuid tenant_id PK "also FK tenants - one to one"
    text brand_names "text array"
    uuid legal_entity_party_id FK "legal name address GSTIN"
    text content_locale "en-IN"
  }
  business_parties {
    uuid id PK
    text roles "seller manufacturer marketer packer importer consumer_care"
    text legal_name
    text source "never derived or ai"
  }
  products {
    uuid id PK
    text sku UK "with tenant_id"
    uuid parent_product_id FK "style of this variant"
    text variation_theme "size color size_color"
    numeric mrp "Site - 12 2"
    numeric selling_price "not above mrp"
    text identifier_value "GTIN check digit"
    jsonb attributes "Site column - Fact per key"
    jsonb provenance "Proposed - Fact per typed column"
  }
  product_colourways {
    uuid id PK
    uuid style_product_id FK
    text colour_key "generated from color value"
    text colour_sku "optional seller code"
  }
  variant_matrix_cells {
    uuid id PK
    uuid colourway_id FK
    text size_key "normalized size"
    text availability "available unavailable"
    uuid variant_product_id FK "set only when available"
  }
  images {
    uuid id PK
    uuid colourway_id FK "Site - colour keyed"
    text slot "main secondary lifestyle size_chart packaging_label"
  }
  attribute_definitions {
    text key PK
    bool is_critical "never ai when true"
    int revision "rules_revision_seq"
  }
  attribute_columns {
    text table_name PK
    text column_name PK
    text attribute_key FK
  }
  category_attributes {
    text category PK
    text attribute_key PK, FK
    bool critical_override "tighten only"
  }
  listings {
    uuid id PK
    uuid product_id FK
  }
```

#### `products` — [Site] [06]/[85]/[89] + [Canon 0001] + [Decided, ADR-0007 proposed] family + [Proposed]
Std tenant + `updated_at`. One row per **style** (family parent), sellable **variant** (child) or **standalone** product. The fact columns (commercial, compliance, identifier, dimensions, `attributes`, `provenance`) are in §5.6.

| Column | Type | Tag | Notes |
|---|---|---|---|
| sku | text | Site / Canon | `CONSTRAINT products_tenant_sku_idx UNIQUE (tenant_id, sku)` (site `products_brand_sku_idx`, T58), full not partial; a re-import revives soft-deleted rows; stable, never changed (L637). [Proposed] `ck_products_sku CHECK (sku ~ '^[^]\s]{1,64}$')`, the charset `paths.py` can address in `variants[<sku>]`; marketplace SKU length limits: T72 |
| title | text | Site | NOT NULL, 1..500. The BRD `product_name`: the seller's factual name, not the marketplace title (VISION C4) |
| status | text | Site | DEFAULT `'draft'` ([06] L5916); Proposed vocabulary `draft\|active` (the product, not the listing); [104] returns `"created"` (L11328), so the vocabulary is T69 |
| category / deleted_at | text? / timestamptz? | Canon | internal slug `^[a-z0-9_]{2,64}$`, NULL until the seller sets one (**[SI14] 0027**, D3: a product may wait for the classifier and the seller; a listing refuses a NULL category; `ck_products_typed_facts_sourced` asks for `provenance.category` only when it is set); soft delete |
| archived_at | timestamptz? | Canon | **[0039]** "Archive product" (Chrome pass 2, 12 Nov 2026): set by `POST /products/{id}/archive` on the style and its live variants, cleared by `/unarchive`. An archived product leaves `GET /products` (`?archived=true` lists them), its listings are archived with it and generate refuses it (409 `LISTING_ARCHIVED`); its photos, facts and history stay. Not a delete: `deleted_at` stays NULL |
| category_suggestion | jsonb? | [SI14] 0027 | the classifier's suggestion, never the category: `{status suggested\|unavailable\|failed\|confirmed\|overridden, candidates <= 3 {category, confidence 0..1, rationale <= 300, evidence_refs <= 12}, input_digest, calibration_version, job_id, at}` behind `category_suggestion_valid()`; model text; `confirmed`/`overridden` once the seller writes a category |
| brand_name, style_number, sub_category, product_type, gender | text? | Site (BRD §6.1 L393-465; gender §6.2 L473-475 and §20 L1638) | style-level; `brand_name` ≤ 100 and ∈ the tenant's brand names: a non-blank `brand_profiles.brand_names` entry or `tenants.name` (case-insensitive after trim, stored in that name's spelling; Identity gate, enforced in the API and CSV import services since SI8; rev 1 `brand`); NULL means the brand default (first non-blank `brand_names`, else `tenants.name`, resolved in `ProductFacts`); `style_number` ≤ 64; slugs `^[a-z0-9_]{2,64}$`; gender `men\|women\|unisex\|boys\|girls\|baby` (`baby` since 0019). Taxonomy confidence = `provenance.category.confidence` (L781) |
| stock_ref | text? | Site (L873-875) | ≤ 128; a reference only, inventory is a non-goal |
| description | text? | Proposed | seller's source description, untrusted prompt data |
| source_image_urls | jsonb | Proposed (site `images`, T62) | raw seller URLs from import only; the `images` table is authoritative |
| parent_product_id | uuid? | ADR-0007 | → products (self, composite) = this variant's style; CSV `parent_style_id` (L1582; `parent_sku` alias) |
| variation_theme | text? | ADR-0007 + Proposed vocabulary | style only; `size\|color\|size_color`, neutral (adapters map) |
| size_run | text[]? | Proposed | style only, theme contains size: ordered normalized sizes (`{s,m,l,xl}`), 1..40, no NULLs, filled by the import in `size_system` order |
| variant_attributes / variant_key | jsonb / text? | ADR-0007 / Proposed | child: `{"size":"m","color":"jet black"}` = its matrix cell's axes; `variant_key` written by the guard (keys sorted, trimmed, lowercased), e.g. `color=jet black\|size=m` |
| created_by | uuid? | Proposed | → m |

- **Checks:** not its own parent; only styles carry a theme; `(parent_product_id IS NULL) = (variant_attributes = '{}')`; `ck_products_style_owned`: a child carries no `brand_name`, `style_number`, `sub_category`, `product_type` or `gender` (it inherits them). On import, a child value equal to the style's is dropped and a different one is an import error (L959), never a silent overwrite.
- **Where the colour fact lives:** a colourway row when the theme contains `color`; the style row for theme `size`; the product row for a standalone product.
- **Variant guard [Proposed, 0004]:** the parent is a live style in the same category, read `FOR SHARE` (a concurrent soft-delete or category change waits); one level deep; no deleting a style with live children; the child's `variant_attributes` keys equal the theme's axes; the guard writes `variant_key`; every live child is referenced by one available matrix cell (deferred check, below).
- **Indexes:** `(tenant_id, created_at DESC, id DESC) WHERE deleted_at IS NULL` (keyset); `(tenant_id, parent_product_id)`; [Proposed] `UNIQUE (tenant_id, parent_product_id, variant_key) WHERE parent_product_id IS NOT NULL AND deleted_at IS NULL`, so `M/Navy` and `m/navy` collide at import, not at the marketplace; [S6]: `tenant_id` leads, because `products.id` is global and a key without it would answer 23505 for another tenant's row before the composite FK answers 23503 (a unique check runs at index insertion, before the statement-end FK check, and RLS does not hide it).

#### `product_colourways` — [Site] BRD colour level (L609-627) + [Proposed] shape; 0001
Std tenant + `updated_at`; anchors `UNIQUE (tenant_id, id)` and [Proposed] `UNIQUE (id, style_product_id)` (the target of the same-style composite FKs on cells and images).

| Column | Type | Notes |
|---|---|---|
| style_product_id | uuid | → products ON DELETE RESTRICT, built `→ t` (`(tenant_id, style_product_id)`, S6); a live style whose theme contains `color` (guard, `FOR SHARE`) |
| attributes | jsonb | `CHECK (fact_map_valid(attributes, true) AND attributes ? 'color' AND jsonb_typeof(attributes->'color'->'value') = 'string')`: colour-level facts (`color`: seller name as value, colour family as normalized; `secondary_color`; colour overrides of pattern, print, fiber_composition). A JSON-null value fails the `jsonb_typeof` test |
| colour_key | text GENERATED STORED **NOT NULL** | `lower(btrim(attributes->'color'->>'value'))`, CHECK 1..64: the structural axis value; "Jet Black" and "Onyx" stay distinct even if both normalize to black. NOT NULL, so a missing value can't slip past `UNIQUE (tenant_id, style_product_id, colour_key)` |
| colour_sku | text? | the seller's colour code, e.g. `TSHIRT-001-BLK` (L615); never synthesized |
| position / deleted_at | smallint / timestamptz? | soft delete only |

- **Keys:** `UNIQUE (tenant_id, style_product_id, colour_key) WHERE deleted_at IS NULL` [S6]: `tenant_id` leads, because `products.id` is global and a key without it would answer 23505 for another tenant's row before the composite FK answers 23503 (a unique check runs at index insertion, before the statement-end FK check, and RLS does not hide it); `UNIQUE (tenant_id, colour_sku) WHERE colour_sku IS NOT NULL AND deleted_at IS NULL`; index `(tenant_id, style_product_id)`.
- Created only from seller input (import rows, form, PIM); the AI package has no DB session. Not a listing in v1: adapters use `colour_key`/`colour_sku` for Flipkart grouping and fan colour-keyed images out to each size child. Privileges: SELECT, INSERT, UPDATE.

#### `variant_matrix_cells` — [Site] complete size × colour matrix (L635-638, Variants gate L1406-1408) + [Proposed] shape; 0001
Std tenant + `updated_at`; anchor `UNIQUE (tenant_id, id)`.

| Column | Type | Notes |
|---|---|---|
| style_product_id / colourway_id | uuid / uuid? | → products (built `→ t`, S6) / → product_colourways, both RESTRICT; [Proposed] `(colourway_id, style_product_id) → product_colourways (id, style_product_id)` MATCH SIMPLE, so "the colourway belongs to this style" is a key, not a trigger check |
| size_key | text? | normalized size `^[a-z0-9][a-z0-9 ./+-]{0,31}$` (`s`, `xl`, `32`, `free`) |
| availability / variant_product_id | text / uuid? | `available\|unavailable`; the child → products (built `→ t`, S6), set iff available; `UNIQUE (tenant_id, variant_product_id)` [S6]: the same one cell per variant (`products.id` is global and the composite FK pins the tenant), and a cell in another tenant naming the variant fails at the FK (23503), never at the key (23505), which would reveal the row |
| unavailable_reason | text? | `not_produced\|discontinued\|not_provided`, set iff unavailable |
| source / evidence_ref | text / text? | `seller\|pim\|marketplace\|derived`; `derived` only for a `not_provided` gap, so an available cell (a sellable variant) is never derived |

- **Keys:** `vmc_cell_uq UNIQUE NULLS NOT DISTINCT (tenant_id, style_product_id, colourway_id, size_key)` (PG15+) [S6]: `tenant_id` leads, because `products.id` is global and a key without it would answer 23505 for another tenant's row before the composite FK answers 23503 (a unique check runs at index insertion, before the statement-end FK check, and RLS does not hide it); CHECK at least one axis; index `(tenant_id, style_product_id)`.
- **`variant_matrix_guard` [0004]:** the style is live with a theme (`FOR SHARE`); the colourway belongs to it (now enforced by the composite FK above); axes follow the theme (`size_color` both, `size` only `size_key`, `color` only `colourway_id`); `size_key ∈ size_run` when set; an available cell's child has `parent_product_id = style_product_id`, `variant_attributes = jsonb_strip_nulls(jsonb_build_object('size', size_key, 'color', colour_key))` and `attributes.size.normalized = size_key`, else `VAR01`. A DEFERRABLE INITIALLY DEFERRED constraint trigger on `products` checks at commit that every live child is in exactly one available cell, and that soft-deleting a child flipped its cell to `unavailable/discontinued` in the same transaction (`VAR02`).
- **Import rule (T17):** available cells from seller rows, then one `unavailable/not_provided` cell (`source='derived'`, `evidence_ref 'import:<id>'`) per missing colour × size, so the matrix is complete after every import. The ref is a soft pointer that may dangle once the import is pruned (90 days, §9): `derived` + `not_provided` is self-explanatory. Privileges: no DELETE (availability changes instead).

```mermaid
flowchart TB
  S["style FSH-TEE-001 - theme size_color - size_run s m l xl"]
  CB["colourway jet black - value Jet Black - normalized black"]
  CW["colourway white - illustrative"]
  S --> CB
  S --> CW
  CB --> B1["cell s - available - FSH-TEE-001-BLK-S"]
  CB --> B2["cell m - available - FSH-TEE-001-BLK-M"]
  CB --> B3["cell l - available - FSH-TEE-001-BLK-L"]
  CB --> B4["cell xl - available - FSH-TEE-001-BLK-XL"]
  CW --> W1["cell s - available - FSH-TEE-001-WHT-S"]
  CW --> W2["cell m - unavailable - not_produced - seller"]
  CW --> W3["cell l - unavailable - not_provided - derived"]
  CW --> W4["cell xl - unavailable - not_provided - derived"]
  S --> LA["Amazon listing of the style - item rows: parent plus one child per available cell"]
  S --> LF["Flipkart listing of the style - child item rows only, grouped by colour_key"]
```

#### `images` — [Site] [06]/[99] + [Canon 0002] + [Proposed] ingest fields
Std tenant + `updated_at`. URLs are signed at read time; the site's `s3_url` ([99]) is not stored (T63). **[SI1, ADR-0026 proposed]** Marketplace image links are the exception: at publish each image of the approved version gets a stable public URL `IMAGE_PUBLIC_BASE_URL/<public_id>.<ext>` on an EXIF-free copy in a separate public bucket (never a signed URL); see the 0015 columns below.

| Column | Type | Tag | Notes |
|---|---|---|---|
| product_id / storage_key | uuid / text | Site [06] | → products; object key, never a URL. Key shape (S17b D1, spec L10193, T109): `<tenant_id>/<product_id>/images/<image_id>` (lowercase canonical UUIDs, no extension), checked by exact parse before any read |
| colourway_id | uuid? | Site (L663-667) | → product_colourways RESTRICT; [Proposed] `(colourway_id, product_id) → product_colourways (id, style_product_id)` MATCH SIMPLE, so `product_id` = the colourway's style is a key; guard: `slot='size_chart'` only on a style or standalone row |
| slot | text | Site [99] + Canon + Proposed | `main\|secondary\|lifestyle\|size_chart\|packaging_label` (size_chart and packaging_label: T28), **no default**. `packaging_label` [Site L681-685 "use for compliance evidence"] is **never publishable**: it can back a Fact (`image:<id>`), `ImageRef` refuses it in `CanonicalListing.images`, and every adapter maps only the slots in its own publishable map and refuses any other slot (test). Detail, back and side shots are publishable additional images (L657-659, L675-679) and use `secondary` |
| status | text | Site [06] + Fix | `pending\|uploaded\|failed` DEFAULT `'uploaded'` (rev 1 `stored`); `pending` = URL import not fetched yet |
| metadata | jsonb | Site [06] | NOT NULL DEFAULT `'{}'`, object; untyped extras only (original_filename, seller_ref, EXIF subset); never URLs or secrets |
| compliance_status / image_report_json | text / jsonb | Site [99] + Proposed | `pending\|passed\|failed` DEFAULT pending = worst-of rollup across marketplaces, written in the same UPDATE as the report; report = object keyed `amazon`/`flipkart` (`CHECK ((image_report_json - ARRAY['amazon','flipkart']) = '{}')`), each the latest ImageReport. Per-version evidence stays in `listing_versions.image_reports_json` (G12 alternative: T63) |
| deleted_at | timestamptz? | Canon | |
| clean_content_hash?, clean_mime_type? | text / text | SI1 (0015) | the EXIF-free derivative in the private bucket (`<tenant>/<product>/derived/<image>/clean.<jpg\|png>`, plus `vision.jpg` for the model; `metadata.vision = {w, h}`); sha256 hex and `image/jpeg\|image/png`, set together (`ck_images_clean_pair`) |
| public_id?, public_written_at? | text / timestamptz | SI1 (0015) | the public copy's name, 26 lowercase base32 characters, partial UNIQUE `images_public_id_uq` across tenants; needs the clean pair unless the row is deleted (a tombstone, CP16); `public_written_at` needs `public_id`. `images_public_delete_guard` (BEFORE DELETE, GRD01) refuses a row delete while `public_id` is set, so a tenant purge runs only after `images unpublish --tenant` |
| position, source_url?, content_hash?, mime_type?, width_px?, height_px?, bytes? | mixed | Proposed | typed columns are authoritative over `metadata`; `source_url` makes re-imports idempotent |
| origin, parent_image_id?, candidate_id? | text / uuid / uuid | SI7 (0018) | write-once provenance (`images_provenance_guard`, GRD01; only the parent FK's SET NULL passes): `origin` `seller\|generated\|rendered` DEFAULT `'seller'` (`generated` = an accepted AI white-background candidate, `rendered` = an accepted fix or size-chart candidate); `parent_image_id` → images `(tenant_id, parent_image_id)` ON DELETE SET NULL (parent_image_id), the photo it was made from; `candidate_id` names the accepted `image_candidates` row, **no FK** (CP-D3: an FK both ways leaves no purge order); `ck_images_origin_candidate` `(origin = 'seller') = (candidate_id IS NULL)`. `metadata.border` `{uniform, near_white, colour}` is written with the clean copy (the product read's `fixes`) |
| role? | text | SI12 (0023) | the seller's Back or Close-up photo: `back\|close_up`, only on a `secondary` image (`ck_images_role`); null on every other image. A new holder takes the role and the old one stays a plain live `secondary` (`image.role_cleared`, after `{slot}` only; no allow-list change). V1.1 (feedback 7): `PATCH /images/{image_id}` moves a live photo to another view; a taken Front or role swaps with its holder, a changed slot clears `image_report_json` and sets `compliance_status = pending` until a new `image_compliance` job writes the report (`image.view_changed`, before and after `{slot}`, the views in `reason`; no allow-list change). `metadata.size_chart_read` on a `size_chart` image: `{status: read\|unreadable\|failed\|unavailable, chart?, confidence?, source_hash, job_id, read_at}`, the read the seller asked for, a suggestion only (it counts for the clean copy whose hash it names, and is never a fact) |

**Indexes:** `(product_id) WHERE deleted_at IS NULL`; `(tenant_id, status)`; `(tenant_id, colourway_id) WHERE colourway_id IS NOT NULL`; [Fix] `images_one_main UNIQUE (product_id, colourway_id) NULLS NOT DISTINCT WHERE slot='main' AND deleted_at IS NULL` (rev 1's `UNIQUE (product_id)` allowed a 3-colour style only one main image); [SI12] `images_one_role UNIQUE (product_id, colourway_id, role) NULLS NOT DISTINCT WHERE role IS NOT NULL AND deleted_at IS NULL` (one live Back and one live Close-up); [Proposed] `UNIQUE (tenant_id, storage_key)`, so two rows never own one object. Finer publishable roles (detail vs back vs side as distinct values) stay G12 (open decision 25); SI12's `role` covers Back and Close-up only.

#### `image_candidates` — [SI7, ADR-0030 proposed] (0018)
Std tenant + `updated_at`. A proposed product image, never read by the `images` readers: it becomes an `images` row only when the seller accepts it (a new listing version another user approves is then the only way it reaches a marketplace). ENABLE + FORCE RLS with the 0005 template; app_rw updates only the outcome columns (`kind`, `source_hash`, the key and the source are write-once); the read-only roles read every column but `source_hash` (§8.2 secret pattern). Purged first in `purge_tenant_order()`; rows older than 30 days that were never accepted are deleted with their objects by the daily retention.

| Column | Type | Notes |
|---|---|---|
| product_id / colourway_id? / source_image_id? | uuid | → products, product_colourways (as `images`), images; `ck_image_candidates_source` `(kind = 'size_chart') = (source_image_id IS NULL)` |
| kind / status / failure_reason? | text | `white_background\|fix\|size_chart`; `queued\|ready\|failed\|accepted\|rejected` DEFAULT `queued`; `fidelity\|not_white\|too_small\|source_unusable\|no_size_chart\|model_failed\|credit_used_up\|budget\|source_changed`, set if and only if `failed` (`source_changed`: the source was replaced, deleted or edited before the candidate could be made or accepted) |
| source_hash / generator_key | text | sha256 hex of the source's clean copy (or of the size chart and fabric); what made it (`fix/v1`, `size_chart/v1`, `white_background\|<model>\|<prompt version>`), 1-200 |
| storage_key? / mime_type? / width_px? / height_px? | text / text / int / int | `<tenant>/<product>/candidates/<candidate_id>.jpg`, `image/jpeg`; set for `ready`, `accepted`, `rejected` (`ck_image_candidates_stored`) |
| fidelity_json? / served_provider? | jsonb / text | `{mask_iou, colour_distance, agreement, hole_share}`; the provider the gateway reports (1-64) |
| agent_run_id? / cost_usd / job_id? | uuid / numeric(12,6) / uuid | the model run, soft reference, **no FK** (`agent_runs` is pruned at 13 months); ≥ 0 DEFAULT 0; the job that owns the row, **no FK** (job rows are pruned) |
| accepted_image_id? / created_by? / decided_by? / decided_at? | uuid / uuid / uuid / timestamptz | → images, set if and only if `accepted`; → tenant_memberships |

**Indexes:** `uq_image_candidates_cache UNIQUE (tenant_id, product_id, kind, source_hash, generator_key) WHERE status <> 'accepted' AND NOT (status = 'failed' AND failure_reason IN ('model_failed','credit_used_up','budget','source_changed'))` (the cache: one paid call per source; the retryable failures stay outside it, and a create retires an open cached row made from another image with the same pixels; since 0030 accepted rows stay outside it too: they are provenance, and answer a create only while their image is still the asking colourway's live main); `(tenant_id, product_id, created_at DESC)`; `(tenant_id, created_at)` (the daily AI count and the retention scan).

#### `photo_links` — [G2] (0040)
One photo link a bulk import named (`main_image`, `additional_images`) for one target: a standalone or style product, or a style's colourway (a variant row's links go to its style, and to its colourway when the family is split by colour). The import writes the row and never opens the link; an `image_compliance` job about `photo_links` (entity = the product, the one platform-wide lock `photo_link`: at most one download job runs at a time) downloads it through `app/adapters/photo_fetch/` and stores the photo through the upload path (`images` + its check job), then marks it `saved`.

| Column | Type | Notes |
|---|---|---|
| tenant_id / product_id / colourway_id? | uuid | → products, product_colourways (as `images`: the composite `(colourway_id, product_id)` → `(id, style_product_id)`) |
| url / url_hash | text / text | the seller's link as typed (`https://`, ≤ 2048) and sha256 hex of its direct-download form (a Drive or Dropbox share link rewritten, `app/services/share_links.py`); write-once; **never granted to the read roles** (a link can carry a signed token) and never copied to `images.source_url` |
| source_column / position | text / smallint | `main_image\|additional_images`; 1..9, "Photo N" of the row |
| status / problem? / http_status? / file_type? | text / text / smallint / text | `queued\|fetching\|saved\|failed\|skipped\|dismissed` DEFAULT `queued`; `problem` a closed list (`not_found`, `not_public`, `not_image`, `unsupported_type`, `too_large`, `too_many_pixels`, `corrupt`, `timeout`, `unreachable`, `blocked_address`, `too_many_redirects`, `server_error`, `photo_limit`, `import_cap`, `removed_by_seller`, `product_gone`), set exactly for `failed`/`skipped` (and kept on `dismissed`); `file_type` `gif\|webp\|tiff\|heic\|bmp` for `unsupported_type` |
| image_id? | uuid | → images (NO ACTION: images are soft-deleted; the purge removes `photo_links` first); set for `saved` (`ck_photo_links_saved`) |
| import_id? / row_number? / requested_by? | uuid / int / uuid | the import row that owns the link (**no FK**: imports are pruned at 90 days); → tenant_memberships, the importer (the audit actor of the stored photo) |
| job_id? / attempts / fetched_at? | uuid / smallint / timestamptz | the claiming download job, **no FK** (job rows are pruned); every outcome write is fenced on it |

**Indexes:** `uq_photo_links_dedupe UNIQUE (tenant_id, product_id, colourway_id, url_hash) NULLS NOT DISTINCT` (S/M/L rows of one colour that share a link fetch it once; the first row of the file owns it); `ix_photo_links_import_rows (tenant_id, import_id, row_number)` (the import report's rows page); `ix_photo_links_waiting (tenant_id, product_id) WHERE status IN ('queued','fetching')` (the sweeper and the product's pending flag). app_rw UPDATEs only status, problem, http_status, file_type, image_id, import_id, row_number, position, source_column, requested_by, job_id, attempts, fetched_at and updated_at. A re-import requeues `failed` and capped links, keeps `saved` ones, and marks a saved link whose photo the seller deleted `skipped/removed_by_seller`. A product delete marks its waiting links `skipped/product_gone`.

#### `rules` — [Site] [06]/[70]/[93] + [Canon A§4] + [Fix KI-B key, versions] + [Proposed #4]
Created in 0002 together with `CREATE SEQUENCE rules_revision_seq AS integer` (shared with the dictionary, §5.6).

| Column | Type | Tag | Notes |
|---|---|---|---|
| tenant_id | uuid? | Site ERD [84]/[86] + [62] | NULL = platform; set = a brand compliance rule (v1: 2 types, T48); FK now **CASCADE** (A§4 had NO ACTION) so the purge stays one DELETE; a composite `(tenant_id, rule_id)` FK can't reach a platform row (NULL tenant), so `listing_issues.rule_id` is a documented plain-FK exception whose guard checks "platform rule or same tenant" (§5.7) |
| marketplace / category | text / text? | Site | category slug; NULL = all categories |
| field | text | Site [06] | `paths.py` path, `'*'`, `'content.bullets[*]'`, or `'images'` (image rules only: `rules_images_field`) |
| rule_type / subject / pack | text | Fix KI-B + Proposed #4 | promoted from `rule_def`, each tied by a CHECK: `rules_type_matches` (`rule_type IS NOT DISTINCT FROM rule_def->>'type'`), `rules_subject_matches` (attribute, claim, name or `slot:check` per type, COALESCE `''`; subject `^[a-z0-9_:*]{0,96}$`), `rules_pack_matches` (DEFAULT `core`) |
| severity / version / enabled | text / int / boolean | Site / Site / Canon | `error\|warning` DEFAULT error; version ≥ 1 DEFAULT 1 |
| revision | int | Fix KI-B | `nextval('rules_revision_seq')`, bumped on every UPDATE |
| rule_def | jsonb | Site | a RuleDef (14 types, below) |

- **Key [Fix].** `rules_scope_key UNIQUE (marketplace, COALESCE(category,''), field, rule_type, subject, pack, version, COALESCE(tenant_id, zero-uuid))`. Rev 1's expression key read `rule_def->>'attribute'`, so two image rules (slot + check) or two claim rules on one attribute collided; a plain `=` against a missing JSON key yields NULL and passes a CHECK, hence `IS NOT DISTINCT FROM`/`COALESCE`.
- **Brand-rule CHECKs [Proposed].** `rules_tenant_types`: tenant rows only `banned_terms` and `claim_requires_attribute`; `rules_platform_only_regex`: tenant rows have no `pattern` and no `banned_terms match='regex'` (ReDoS); `rules_platform_cited`: platform rows carry a `policy_ref` object.
- **Indexes:** `(marketplace, category) WHERE enabled`; `rules_tenant_idx (tenant_id, marketplace) WHERE tenant_id IS NOT NULL` (the [101] tenant index).
- **Guard.** Only `enabled` may change; each UPDATE bumps `revision`; new content = a new version row; DELETE only under the purge GUC.
- **Resolution [Fix KI-B, backend `RuleSetResolver`, pure Python].** Fetch rows for `(marketplace, category OR NULL, tenant OR NULL)`; group by shadow key `(tenant_id, field, rule_type, subject, pack)`; in each group use the category rows if any is enabled, else the `category IS NULL` rows; the highest enabled version wins; none enabled = rule off. So disabling the newest version rolls back to the previous one. Tenant rows never shadow platform rows (the tenant is in the key): both run and any failure fails, so brand rules only tighten (invariant 2). `rules_version = max(revision)` over **every** fetched row, disabled ones included, plus **all** `attribute_definitions` rows (a global criticality flip on a key not listed for the category must still move it) and the `category_attributes` rows for the category (§5.6). T55.
- **Privileges and RLS.** Platform rows: migrator-only, via `app.cli rules import <object>` run as a Cloud Run job against a versioned rules pack in object storage: a job run, not an image deploy ([93] "no deployment", T29). Brand rows [Site [62], T48]: `app_rw` gets column INSERT and `UPDATE (enabled)`, plus `GRANT USAGE ON SEQUENCE rules_revision_seq TO app_rw` (the INSERT default and the toggle's revision bump call `nextval`). `rules` has **ENABLE + FORCE RLS** with five policies: `rules_read FOR SELECT TO app_rw USING (tenant_id IS NULL OR tenant_id = app_tenant_id())`, `rules_write FOR INSERT TO app_rw WITH CHECK (tenant_id = app_tenant_id())`, `rules_toggle FOR UPDATE TO app_rw USING/WITH CHECK (tenant_id = app_tenant_id())`, `t_platform` (SELECT for `app_ro`, `app_platform_ro`) and `t_migrator` (the platform import and the purge). Owner-only `POST /api/v1/brand/rules` writes one row per marketplace, pack forced to `brand`, audited; the same text is still chunked into `brand_chunks` type `compliance`.

**RuleDef (`mkos_schemas/rules.py`, MINOR before schemas-v1.0.0; three leads).** All extend `_RuleBase {message, suggestion?, error_code, pack='core', policy_ref?, error_class?, retry_class?}`; `PolicyRef {source: amazon_policy|flipkart_policy|legal_metrology|platform|brand, title, url?, section?, retrieved_on?}`. Message placeholders documented: `{value} {limit} {term} {attribute} {allowed_values} {slot} {threshold}` (closes KI-C).

| Type | Tag | Shape (error_code) |
|---|---|---|
| `max_length`, `min_length`, `banned_terms`, `required_attribute`, `max_items` | Canon | unchanged; `required_attribute.allowed_values` kept for compatibility |
| `min_items` | Site [42] | `limit` (FIELD_TOO_SHORT); e.g. Amazon bullets min 5, warning |
| `allowed_values` | Site L1005, [40] | `attribute`, `source inline\|template`, `values` iff inline, `normalize casefold_trim` (VALUE_NOT_ALLOWED); `template` passes when the canonical value is in the template spec's allowed values or `value_map` keys |
| `conditional_required` | Site L221, L1524 | `attribute`, `when: Condition[1..4]` AND; `Condition {path, op eq\|ne\|in\|not_in\|present\|absent, value?, values?}`; paths: listing, `product.<fact>`, `account.<settings path>` (MISSING_ATTRIBUTE) |
| `cross_field` | Site L1005, L1424 | `name`, `left`, `op lte\|lt\|eq\|ne\|gte\|gt\|contains_value_of\|not_contains_value_of`, `right` (CROSS_FIELD_MISMATCH); e.g. `price_lte_mrp` |
| `claim_requires_attribute` | Site [62], L765 | `claim`, `terms[1..50]`, `match word\|substring`, `requires {attribute, any_of?}` (UNSUPPORTED_CLAIM); e.g. `organic` → certifications any_of `gots`; pack `golden_rule`. With the product's facts given, the attribute must also be among them (a model-written listing attribute alone backs nothing) |
| `image_requirement` | Site [44]-[51] | `slot main\|secondary\|lifestyle\|size_chart\|any`, `check min_resolution\|recommended_resolution\|aspect_ratio\|background\|fill_ratio\|text_overlay\|watermark\|logo\|format\|max_bytes`, `params`, `issue_code` (IMAGE_NON_COMPLIANT); one row per threshold |
| `pattern` | Proposed #4 | `name`, `regex` ≤ 256 in RE2 (google-re2, linear time), `must match\|not_match`, `flags ['i']` (PATTERN_MISMATCH); platform-only |
| `fact_source` | Site L941 | `attribute: key\|'*critical'`, `forbidden_sources`, `min_confidence?`, `require_confirmation_if_agent_captured` over ProductFacts (CRITICAL_FACT_MISSING, FACT_SOURCE_FORBIDDEN, FACT_NEEDS_CONFIRMATION); field `'*'` |
| `fact_backed_attribute` | Site L763-765, [23] | `attribute: key\|'*critical'`, `compare normalized`: a listing attribute that differs from, or is absent in, the facts (FACT_MISMATCH) |

- **Keyword seed** ([42] L9840-9842, L9224, L9774): each Amazon platform RuleSet (kurta sets, tshirts, lamps) has one `keywords.hidden_terms` `max_length` row, `limit` 250, `unit` bytes, error `BYTE_BUDGET_EXCEEDED`. The engine counts the UTF-8 bytes of the one value the adapter sends (`submitted_keywords`: the search terms, then the hidden terms, a repeat once, joined by one space), so both lists and the joining spaces count. Flipkart has no backend keywords, so it has no such row.
- **Image seed** ([46]-[51], plan L5184-5186): Amazon main min 1000 px error, 1:1, pure white, fill 0.85 warning, text prohibited; Flipkart main min 500 error + recommended 1000 warning, 1:1 or 3:4, white or light, text **restricted = warning** (T52); watermark prohibited and logo product-only on both; every secondary and lifestyle photo (Back, Close-up, More photos) min 500 px error + recommended 1000 px warning on both, with no aspect rule; formats jpeg/png/tiff; ≤ 10 MB. The backend evaluates Pillow checks and the vision model's structured findings against these rows ([47] L10007); the vision agent holds no thresholds.
- **Template checks** are derived from `category_templates` (below), not stored as rows: required/conditional → MISSING_ATTRIBUTE; enum not mappable → VALUE_NOT_ALLOWED (dedupe suffix `template:<key>`, `rule_id` NULL); unsupported → dropped by the adapter.
- `GenerationContext` carries the pinned RuleSet and template; `PipelineDeps.validate_rules(listing)` keeps its frozen signature, and the backend implementation closes over the RuleSet, template, ProductFacts and account settings (G9, open decision 26).

#### `category_templates` — [Site] BRD Marketplace Schema record (L855-859) + [71] category mapping (L10621) + [Canon 0003] + [Fix KI-C] + [Proposed]
**Platform-global:** no `tenant_id`, no RLS, SELECT-only for app roles. It is also the site's [71] "mapping table: internal category → Amazon browse node → Flipkart category ID": the current row per `(marketplace, category)` gives `external_category_id` and `product_type`. The marketplace category is therefore a function of the product's internal category, with no per-product override or marketplace-side confidence in v1 (T68); the classification confidence is `provenance.category.confidence`, and each version pins the template it used (`listing_versions.category_template_id`).

| Column | Type | Tag | Notes |
|---|---|---|---|
| marketplace / category | text | Canon | internal slug |
| version / is_current | int / boolean | Site ("current + historical", L2215, L2253) | `ct_version_key UNIQUE (marketplace, category, version)`; `ct_one_current UNIQUE (marketplace, category) WHERE is_current` |
| product_type / external_category_id | text / text? | Site (PTD type or Flipkart vertical) / Canon | external id is adapter-only |
| source / source_version / source_digest / raw_schema_key | text / text? / bytea? / text? | Proposed | `ptd\|fk_vertical\|manual`; digest sha256 (refresh skips unchanged); key `^platform/templates/…`, never a URL; `ct_fetched` (non-manual ⇒ fetched_at + digest) |
| fetched_at | timestamptz? | Site ("last updated") | |
| attributes | jsonb | Canon + Site | must hold `required_attributes`, `optional_attributes`, `specs`; also `conditional_attributes`, `unsupported_attributes`, `variation_themes` (ADR-0007) |

- **`specs`** = `{<canonical key>: AttributeSpec}`, `AttributeSpec {requirement required|conditional|optional|unsupported, marketplace_field (adapter-only), value_type text|enum|number|boolean|measurement, allowed_values?, value_map {normalized canonical → marketplace value} (adapter-only), max_length?, unit?, when: Condition[]}`. Keys are **canonical** (the §5.6 dictionary; a CI test checks each exists), never marketplace field names. Site BRD L2153 "required, conditional, optional, unsupported".
- **`CategoryTemplate`** wire model (MINOR, three leads, §11.2 row 23) + `for_generation()`, which strips `marketplace_field` and `value_map` so the AI emits canonical values only; adapters apply `value_map` (inv. 4, T49).
- **Guard [0004]:** content immutable, only `is_current` changes, no DELETE (validation runs pin rows forever). Promotion = two ordered UPDATEs in one transaction (a partial unique index can't be deferred). Writes: migrator `app.cli templates load|refresh|promote`, audited with a NULL tenant; refresh policy is T53.
- **Seed [Fix KI-C; apparel per the BRD scope]:** `tshirts` (the BRD §21 walkthrough product, L2092-2144, and a `category_attributes` group) and `ethnic_wear_kurta_sets` (the site's own example, L8380, L9647), for both marketplaces, `source='manual'`, version 1, current. Rev 2's `home_decor_lamps` was left out of this first seed (no site page mentions it and the BRD scope is apparel); A2 adds it by user decision (PLAN decision 6, lamps at launch with believed names), see **[A2] Lamp mappings** below. Q7 still names the launch pair. **[S20] Amazon mappings:** `seed` (through `app.cli platform load`) adds Amazon `ethnic_wear_kurta_sets` **version 2** (product type `KURTA`, `marketplace_field` and `value_map` per spec, the three variation themes) and promotes it with the two ordered UPDATEs after the demo listing is written, so KURTA-001 stays pinned to version 1; Amazon `tshirts` (`SHIRT`) is version 1, current. Version 1 rows carry no `marketplace_field`, so the adapter reads them as unmapped (CATEGORY_NOT_MAPPED). Field names and values are believed until DW1/DW2 (sandbox, PTD); checkable by `templates diff` since DW2, corrected at DW2-P. **[S22] Flipkart mappings:** the same path adds Flipkart `ethnic_wear_kurta_sets` **version 2** (vertical `kurta`, `marketplace_field` per spec, e.g. `color` → `Colour` with `navy blue` → `Navy Blue`, the three variation themes), promoted the same way, and Flipkart `tshirts` (`t_shirt`) version 1, current; Flipkart names are believed until DW1/DW2 (T127); checkable by `templates diff` since DW2, corrected at DW2-P. The demo seed pins acme's Flipkart KURTA-001 and KURTA-FAM-01 listings to it. Without them every CSV row fails with `CATEGORY_NOT_MAPPED`. **[A2] Lamp mappings:** the same path adds `home_decor_lamps` **version 2** on both marketplaces (Amazon `LAMP`, Flipkart vertical `table_lamp`), promoted over S9's empty version 1, or over nothing where version 1 was never loaded (prod). Both require `color` and `product_dimensions`, as the lamp RuleSets do; the variation theme is colour only; the lamp keys are the dictionary's `lamp_type`, `lamp_material`, `shade_material` and `light_source_type` (`lamp_material`, not `material`, which is `fabric_type`'s input alias). Names are believed until DW1/DW2; checkable by `templates diff` since DW2, corrected at DW2-P. `product_dimensions` goes out as one text value (`item_dimensions` on Amazon, `Dimensions` on Flipkart) although the dictionary declares it a measure in cm; Amazon's dimension attributes are likely structured (length, width and height, each with a value and a unit), so DW2 must confirm the shape as well as the name, and a structured shape needs a multi-part measurement in the adapter first. Replaces rev 1's `version, enabled, UNIQUE … WHERE enabled`.
- **SI2 seed versions:** Amazon `ethnic_wear_kurta_sets` v3 and `tshirts` v2, Flipkart kurta v3 and `t_shirt` v2 (promoted over the earlier versions, which stay as they are). They widen the colour and fabric lists and value maps, send the canonical `fabric_type` as Amazon `material`, and add three optional seller-fact specs the adapter feeds from the product's facts at `facts.<key>`, never from AI attributes: `fiber_composition` (Amazon `fabric_type`, Flipkart `Fabric Composition`), `manufacturer` (Amazon `manufacturer`, Flipkart `Manufacturer Details`) and an enum `country_of_origin` (Amazon ISO codes, Flipkart English names). Price and MRP are adapter constants (the Amazon offer, the Flipkart `price` block), not specs.

#### `product_type_definitions` — [DW2] Amazon Product Type Definitions (T53); 0014
Platform-global like `category_templates` (no `tenant_id`, no RLS); SELECT for `app_rw`, `app_ro` and `app_platform_ro`, and `REVOKE INSERT, UPDATE, DELETE, TRUNCATE FROM app_rw`. Written only by the migrator's `app.cli templates refresh` and `templates promote-definition` (`app/db/ptd_loads.py`), under the migration lock, audited `product_type_definition.stored|promoted` as `staff` with a NULL tenant. The fetch runs under the platform-owned SP-API authorization (`AMAZON_PLATFORM_REFRESH_TOKEN`, CLI job only), never a tenant token.

| Column | Type | Notes |
|---|---|---|
| id | uuid | PK |
| marketplace / marketplace_id | text / text | `= 'amazon'` / `^[A-Z0-9]{1,32}$` |
| product_type | text | `^[A-Z0-9_]{1,64}$` (the PTD type; `category_templates.product_type` names it) |
| requirements / locale | text / text | `LISTING\|LISTING_PRODUCT_ONLY\|LISTING_OFFER_ONLY` (stored and checked: `LISTING_PRODUCT_ONLY`, decision 2) / `^[a-z]{2}_[A-Z]{2}$` |
| product_type_version / requirements_enforced | text / text | 1..128 / `ENFORCED\|NOT_ENFORCED` (a missing required attribute is a warning when not enforced) |
| display_name / property_groups | text? / jsonb | <= 256 / as fetched |
| schema_json | jsonb | the verified JSON Schema (an object); read only on a validator cache miss |
| meta_schema_id | text? | <= 512, never `?` or `#`: an id, never a pre-signed link |
| schema_digest | bytea | sha256 of the canonical JSON, 32 bytes |
| fetched_at / is_current / created_at | timestamptz / boolean / timestamptz | `is_current` default false |

- **Keys.** `ptd_version_key UNIQUE (marketplace_id, product_type, requirements, locale, product_type_version, schema_digest)`; `ptd_one_current UNIQUE (marketplace_id, product_type, requirements, locale) WHERE is_current`.
- **Guard [0014]:** `product_type_definitions_guard`: content immutable for every role (the migrator included), only `is_current` changes, no DELETE (GRD01). Promotion = two ordered UPDATEs in one transaction.
- **Writes.** `templates refresh`: the same key and digest again is a no-op (`unchanged`); a new digest is a new row, current only when the key has none (`stored_current`), else `stored` for staff to `templates diff` and then `templates promote-definition`. `templates refresh --stage` stores even a first version as not current (`stored`); `templates align --version V` and `templates check --version V` read a stored version without changing it. The pre-signed schema link is never stored, logged or audited; no column names a person (the actor is in the audit row).
- **Reads.** Preview and first publish (`create_listing`) of an Amazon listing check each item's attributes against the current definition of the pinned template's product type (`app/adapters/amazon/schema_check.py`); no current definition, no check. An update publish keeps today's rule (errors show in the preview; the PATCH is not blocked).

#### `marketplace_error_map` — [Site] BRD error library (L2257-2259, L1270-1342), [73] + [Proposed] shape; 0003
Platform-global like `rules`; SELECT-only for app roles; written by migrator `app.cli errors load`. Seeds come from observed responses, from Amazon's published SP-API material, or **[SI13, CP-D20]** from a staff-approved AI proposal (`policy_ref {source: "staff-approved-ai-proposal", proposal_id, approved_by: <user id>, observed: false}`, no doc and no email; written by `app.cli errors proposals approve`), never invented; **[SI9 D4]** `policy_ref.observed` says which (`app/db/seed_data/error_map.amazon.json`: codes 90220 and 18027 plus the eight `Issue.categories` rows, `observed false`; observed prod codes replace them as version 2 rows); unknown codes are harvested from `li_unknown_codes` (§5.7).

| Column | Type | Notes |
|---|---|---|
| marketplace / match_on / raw_value / version | text / text / text / int | `match_on code\|category` (SP-API issue categories: **[SI9]** confirmed against the public Listings Items 2021-08-01 model, `Issue.categories`); `mem_key UNIQUE (marketplace, match_on, raw_value, version)` |
| error_code / error_class / retry_class / severity | text | a codes.py member (CI test); one of the 10 classes (`unknown` = no row); `auto_retry\|ai_correct\|user_action\|system_failure`; error\|warning |
| auto_fixable / fix_action / field_hint | bool / text? / text? | `mem_fix` CHECK [S8]: `(auto_fixable AND fix_action IS NOT NULL) OR (NOT auto_fixable AND fix_action IS NULL)`, plus `mem_fix_action` CHECK `fix_action IS NULL OR fix_action IN` the 4 FixAction values; field_hint = a paths.py path when the raw error names no attribute |
| plain_text / seller_action / policy_ref | text / text? / jsonb? | plain language ≤ 500 with `{value} {field} {marketplace}` (L1065, L1342); "exact remaining action" (L1354) |
| enabled | bool | the only mutable column; no DELETE |

Lookup: code, then category, highest enabled version (index `(marketplace, match_on, raw_value, version DESC) WHERE enabled`). No row → class `unknown`, `MARKETPLACE_UNKNOWN_ERROR`, `user_action`: stop unsafe automation, show the raw message plus a plain summary, open a `marketplace_error_review` task (L1338-1342). An auto-fixable row tries its `fix_action` once, then `retry_class` applies. Plain text is templated, no LLM in v1 (T54).

```mermaid
erDiagram
  tenants |o--o{ rules : "brand compliance rules - tenant_id set"
  rules ||--o{ listing_issues : "raised - rule_id"
  marketplace_error_map ||--o{ listing_issues : "classified - error_map_id"
  category_templates ||--o{ validation_runs : "judged against - Proposed"
  category_templates ||--o{ listing_versions : "generated against - Proposed"
  listing_versions ||--o{ validation_runs : "judged by"
  validation_runs |o..o{ listing_issues : "feeds - soft ref"
  rules {
    uuid id PK
    uuid tenant_id FK "NULL = platform"
    text marketplace UK "amazon flipkart"
    text category UK "NULL = all categories"
    text field UK "paths.py path, star or images"
    text rule_type UK "Fix - equals rule_def type"
    text subject UK "Fix - attribute, claim, name or slot check"
    text pack UK "Proposed - core, legal_metrology, brand"
    int version UK "highest enabled wins"
    bool enabled "only mutable column"
    int revision "Fix KI-B - rules_version source"
    jsonb rule_def "RuleDef, 14 types"
  }
  category_templates {
    uuid id PK
    text marketplace UK
    text category UK "internal slug"
    int version UK "Site - BRD L857"
    text product_type "Site - PTD type or FK vertical"
    bytea source_digest "Proposed - skip unchanged"
    timestamptz fetched_at "Site - last updated"
    bool is_current "Site - one current per key"
    jsonb attributes "specs with marketplace_field and value_map"
  }
  product_type_definitions {
    uuid id PK
    text marketplace_id UK "DW2 - A21TJRUUN4KGV"
    text product_type UK "PTD type"
    text product_type_version UK
    bytea schema_digest UK "sha256 canonical JSON"
    jsonb schema_json "verified JSON Schema"
    bool is_current "one current per key"
  }
  marketplace_error_map {
    uuid id PK
    text marketplace UK
    text match_on UK "code or category"
    text raw_value UK "raw marketplace code"
    int version UK
    text error_code "codes.py ErrorCode"
    text error_class "Site - BRD classes"
    text retry_class "Site - 4 classes"
    bool auto_fixable "Site - BRD L917"
    text plain_text "Site - plain language"
  }
  validation_runs {
    uuid id PK
    int rules_version "Canon"
    uuid category_template_id FK "Proposed - G7"
    int template_version FK "Proposed - beside rules_version"
  }
  listing_versions {
    uuid id PK
    int rules_version "Proposed - RuleSet shown to AI"
    uuid category_template_id FK "Proposed"
  }
  listing_issues {
    uuid id PK
    uuid rule_id FK
    uuid error_map_id FK
  }
  tenants {
    uuid id PK
  }
```

### 5.3 Listings, approval & publishing

**Plain English.** **One listing per style (or standalone product) per marketplace**; each sellable SKU is a **listing item** with its own marketplace state (T45). **Every text change is a new, frozen version**, so we can always show exactly what was approved. **9 fixed statuses** [Site L5937]; the BRD's 14 names are a display projection over them plus four orthogonal columns (§6.3, T12). The AI self-corrects at most 3 times, then the listing is `blocked` for a human. **Self-approval is refused three times:** in the API, by a CHECK and by a trigger. Every submission is a **write-ahead ledger row** committed before the marketplace call, at most 3 per approved version, and a retry needs a reason the BRD accepts (L1358). `published` means **the marketplace accepted it**; **LIVE** comes only from the marketplace's confirmation (T13).

```mermaid
erDiagram
  products ||--o{ listings : "one per marketplace"
  products ||--o{ listing_items : "sellable SKU - child or self"
  listings ||--o{ listing_versions : "versioned as"
  listings ||--o{ listing_items : "sells as - Proposed"
  listings ||--o{ listing_submissions : "submitted as - Site"
  listing_versions ||--o{ listing_submissions : "exact version sent"
  listing_versions ||--o{ review_decisions : "decided in"
  listing_submissions ||--o{ publish_field_results : "per field per item"
  listing_items ||--o{ publish_field_results : "keyed by child SKU"
  job_runs ||--o{ listing_submissions : "sent by publish job"
  batches |o--o{ job_runs : "groups - Proposed"
  batches |o--o{ review_decisions : "groups - Proposed"
  marketplace_accounts ||--o{ listing_submissions : "sent via"
  marketplace_accounts |o--o{ listings : "targets - nullable, Proposed"
  tenant_memberships ||--o{ review_decisions : "decides"
  tenant_memberships ||--o{ listing_submissions : "requested_by"
  listing_status_transitions ||..o{ listings : "guard edges - no FK"
  listings {
    uuid id PK
    text status "9 persisted values - Site"
    text status_reason "Proposed - set only when blocked or failed"
    text last_event "Proposed - guard key and BRD last activity"
    text marketplace_state "Site BRD marketplace_status - aggregate"
    text external_id "Site DDL - ASIN or FSN or parent id"
    text marketplace_sku "Site BRD - seller SKU as sent, NULL for a Flipkart family"
    text live_url "Site BRD - https only"
    timestamptz live_confirmed_at "Site BRD"
    timestamptz last_synced_at "Site BRD"
    timestamptz next_sync_at "Proposed - bounded poll schedule"
    uuid published_version_id FK "Proposed - latest accepted submission"
    uuid live_version_id FK "Proposed - confirmed live"
    uuid marketplace_account_id FK "Proposed - nullable"
    timestamptz paused_at "Proposed - BRD PAUSED"
    timestamptz archived_at "Proposed - BRD ARCHIVED"
  }
  listing_items {
    uuid id PK
    uuid listing_id FK
    uuid product_id FK "child variant, or the listing product"
    text item_role "standalone parent child"
    text seller_sku UK "unique per tenant and marketplace, immutable once sent"
    text external_id "ASIN or FSN of this SKU"
    text marketplace_state "not_submitted to removed"
    timestamptz live_confirmed_at
  }
  listing_submissions {
    uuid id PK
    uuid listing_version_id FK "must equal approved and current"
    int attempt "1 to 3 per version"
    text operation "create update patch"
    bytea payload_sha256 "anti-loop key"
    bytea facts_digest "Proposed - equals the approval digest"
    text payload_storage_key "snapshot, no credentials"
    text idempotency_key UK "sent with the mutation"
    text submission_ref "marketplace reference"
    text outcome "pending accepted partially_accepted rejected error live superseded"
    text retry_justification "BRD anti-loop reason"
    jsonb error_report_json "the one ErrorReport"
  }
  publish_field_results {
    uuid id PK
    uuid submission_id FK
    uuid listing_item_id FK
    text field "paths.py path"
    text status "succeeded failed skipped"
  }
  review_decisions {
    uuid id PK
    uuid listing_version_id FK
    text decision "approve reject regenerate_requested"
    text reason_code "Proposed vocabulary"
    text instructions "Site - regenerate instructions"
    uuid batch_id FK "Proposed"
  }
  batches {
    uuid id PK
    text kind "generate regenerate approve reject publish status_refresh"
    int item_count "1 to 200, generate 1 to 20000"
  }
  job_runs {
    uuid id PK
    text kind "Proposed plus listing_status_sync"
    uuid batch_id FK "Proposed"
  }
  listing_status_transitions {
    text from_status PK
    text to_status PK
    text event PK
    text actor "user worker any"
  }
  listing_versions {
    uuid id PK
    text origin "generation regeneration edit import"
    text changed_paths "text array - Site edited fields"
  }
  marketplace_accounts {
    uuid id PK
    text marketplace UK "Proposed anchor with id"
  }
  products {
    uuid id PK
    uuid parent_product_id FK
  }
  tenant_memberships {
    uuid tenant_id UK "unique with user_id - the FK target"
    uuid user_id UK
  }
```

#### `marketplace_error_proposals` — [SI13] AI drafts of error-map rows for unmapped codes; 0024
Platform-global (no `tenant_id`, no RLS), one row per `(marketplace, match_on = code, raw_value)`. The worker drafts it: a `brand_embed` job with `entity_type 'error_proposal'` (JobKind stays closed) sends the backend's fixed diagnosis prompt over the pipeline's `complete_json` (`app/workers/error_diagnosis.py`), through the SI10 budget, persisting every `AgentRun`. `status` `pending|proposed|approved|rejected|invalid|failed`; `tries` 0..3 with `next_try_at` (a model failure adds a try and backs off `tries` hours; a budget refusal adds none); `failure_reason` `not_available|model_failed|budget|invalid_output`; the drafted `plain_cause`/`suggested_fix` (10..300), `lane_class` `auto|seller|marketplace`, `error_code`, `error_class`, `field_hint` exist exactly on `proposed` (kept once reviewed) and pass `services/resolution/diagnosis.check` (no URL, markup, placeholder, secret or formula start; closed vocabularies; a field-index path; never `auto` on price, MRP, critical, identifier or image paths). Soft ids `sample_issue_id`, `agent_run_id`, `job_id` (DATABASE.md "soft references"). `reviewed_by`/`reviewed_at` exactly on approved or rejected; `error_map_version` on approved. **Guard** `marketplace_error_proposals_guard` (GRD01, keyed on `current_user`): a non-migrator inserts only `pending` with no tries and moves only `pending -> pending|proposed|invalid|failed` and `failed -> pending|failed`; the migrator (the staff CLI) moves only `proposed -> approved|rejected`; reviewed rows never change. **Privileges:** app_rw SELECT, INSERT and UPDATE of the drafting columns only (no DELETE, never the review columns); `app_platform_ro` SELECT. **Proposals never act:** nothing on the issue, planner, task or seller path reads the table (`tests/meta/test_proposals_never_act.py`); a row changes routing only once approved into `marketplace_error_map`.

#### `listings` — [Site] [06]/[85]/[91] + BRD Listing record (L903-907) + [Canon 0002] + [Proposed]
Std tenant + `updated_at` (tenant_id is on the row though the site DDL has none: T59). All new columns are nullable or constant-default (expand-safe).

| Column | Type | Tag | Notes |
|---|---|---|---|
| product_id / marketplace | uuid / text | Site | → products: a style or standalone product (the guard refuses a variant child under the family grain, T45); `UNIQUE (product_id, marketplace)` [Canon]; **`UNIQUE (id, marketplace)`** [Proposed, now unconditional] = the `→ l/mkt` target |
| status | text | Site | DEFAULT `created`; `created\|generating\|validated\|needs_review\|approved\|publishing\|published\|blocked\|failed` |
| status_reason | text? | Proposed | `ck_status_reason`: blocked ⇒ `corrections_exhausted\|validation_errors\|rejected\|human_task_open\|marketplace_action_required\|publish_attempts_exhausted`; failed ⇒ `generation_failed\|publish_failed\|publish_partial\|marketplace_rejected`; otherwise NULL |
| last_event / last_event_at | text / timestamptz | Proposed | NOT NULL DEFAULT `create` / `now()`; one of 30 events (§6.1), the key into `listing_status_transitions` and the BRD "Last activity" (L1251-1253); stamped by the guard |
| category / status_changed_at | text / timestamptz | Proposed | RuleSet key snapshot / stamped by the guard |
| current_version_id / approved_version_id | uuid? | Proposed | → lv **DEFERRABLE INITIALLY IMMEDIATE** (the purge defers them, §9); approval clears when current changes |
| published_version_id / live_version_id | uuid? | Proposed | latest **accepted** submission's version / version last confirmed live on ≥ 1 SKU; same deferrable FK. Derived: *live with a draft* = `live_version_id IS NOT NULL AND live_version_id <> current_version_id` |
| first_published_at / last_published_at | timestamptz? | Proposed | first / latest accepted submission; `last ≥ first` |
| external_id | text? | Site ([06] L5938, [85], [91]) | standalone ASIN/FSN/LID or the Amazon parent ASIN; NULL for a Flipkart family; written only from a ListingResult or a sync snapshot (retagged from Proposed #1) |
| marketplace_sku | text? | Site (L905) | seller SKU as sent (standalone or Amazon family parent); **NULL for a Flipkart family**, which sends no parent row (T45); immutable once `first_published_at` is set. The per-SKU mapping is `listing_items.seller_sku` |
| marketplace_state / marketplace_state_changed_at | text / timestamptz? | Site (BRD `marketplace_status`) | DEFAULT `not_submitted`; `not_submitted\|processing\|pending_review\|live\|partially_live\|inactive\|rejected\|removed`; aggregate of the non-parent items, same transaction: all live → live; ≥ 1 live → partially_live; else first of processing, pending_review, rejected, inactive; all removed → removed; else not_submitted. `processing` = BRD PROCESSING (L1147), labelled "Submitted" |
| live_url | text? | Site | `^https://`, ≤ 2048; built by the adapter, never user input |
| live_confirmed_at / last_synced_at | timestamptz? | Site (L1085) | first confirmation of `live_version_id` / last **successful** marketplace read |
| next_sync_at / sync_poll_count | timestamptz? / smallint | Proposed | bounded status sync (below); count 0..9 |
| marketplace_account_id | uuid? | Proposed (site ER mandatory: T44) | `(tenant_id, col)` → marketplace_accounts and `(col, marketplace)` → `marketplace_accounts (id, marketplace)`; set at the first submission; re-pointed only to the tenant's active account for the same marketplace. **[Audit fix 2026-10-10]** the re-point happens when a connect creates a new account for the marketplace (`marketplaces.confirm`): every listing pinned to one of the tenant's revoked accounts for it **with the same `seller_id`** moves to the new one, so a listing published before a revoke + reconnect publishes again; a connect of a different seller adopts nothing (the old seller's SKUs stay on its revoked account, unsynced and unpublishable). No backfill: a listing stranded by a revoke + reconnect made before this fix stays on its revoked account until the next revoke + connect of that seller (KNOWN-ISSUES §E) |
| paused_at, paused_by_user_id / archived_at, archived_by_user_id | timestamptz?, uuid? | Proposed (BRD PAUSED/ARCHIVED L1183-1193, T43) | → m (NULL = system); exclusive; by-user ⇒ at; neither while `generating`/`publishing` (409 LISTING_BUSY) |

- **Checks.** `ck_published`: `published` ⇒ `published_version_id`, `first_published_at` and `marketplace_state IN (processing, pending_review, live, partially_live)`. **`ck_live_minimum` [Site L1081-1087]:** `marketplace_state IN (live, partially_live)` ⇒ `live_version_id`, `live_confirmed_at` and `last_synced_at` are set. "Seller SKU mapped; variant status captured; marketplace ID captured" is per SKU, so it lives in the item twin `ck_item_live_minimum` (`seller_sku` NOT NULL, `external_id`); rev 2 also required `listings.marketplace_sku`, which made LIVE unreachable for a Flipkart family. Together they are BRD step 13 literally (ADD as NOT VALID + VALIDATE once data exists; free now).
- **Sync mapping onto `published` [Proposed].** The sync writes the new `marketplace_state` and the event in the same UPDATE, so `ck_published` always holds: aggregate `rejected` → `marketplace_rejected` (published → failed); aggregate `inactive` or `removed` (e.g. Amazon search suppression, delisting) → `marketplace_action_required` (published → blocked); an item not yet visible stays `processing` until `sync_exhausted`, so a published listing never aggregates to `not_submitted`. **[SI9 B3]** except the not-buyable case: every non-parent item `inactive` and read not buyable by the adapter (Amazon: a summary with an ASIN, no BUYABLE, no ERROR issue) stays `published` with `marketplace_state = inactive` (0020 widens `ck_published`), the submission stays `accepted`, and items and listing get `live_url` and `external_id` (never `live_version_id`/`live_confirmed_at`); a later BUYABLE read takes the live branch. **[V2 Week 2]** The same holds for an item the marketplace does not sell because a field has an ERROR issue (Amazon: an ERROR naming attributes and no BUYABLE, with or without an ASIN; no ASIN, no `live_url`); in a family it holds unless a child is live or still waiting. On `failed/publish_partial` such an item stays `processing`. **[V2 Week 2, the second look]** One not-found read never stops a published listing: when a SKU that was live is missing and the mapping above would end in `blocked` or `failed`, only the item is written (`removed`, `state_changed_at` = the first miss) and `next_sync_at` is 6 h after that miss; the listing's `marketplace_state`, event and submission stay. A not-found read 5 h or more after the first miss, with no found one between, gets the mapping above. The display golden test (§6.3) covers every `(status, marketplace_state)` pair the CHECKs allow.
- **Guard `listings_status_guard` [Proposed, 0004]:** table-driven (§6.1). Also: the listing's product is not a variant child; `marketplace_sku` and `external_id`, once set, change only with `app_job_id()` set; while paused or archived no status changes (`LST02` → 409 LISTING_PAUSED / LISTING_ARCHIVED). It keeps the invariant-1/3 backstops: `approved`/`publishing` need `approved_version_id = current_version_id` carrying a human approval, and the tenant `trial`/`active`.
- **Indexes:** [Canon] `(tenant_id, status, marketplace)`; review queue `(tenant_id, status_changed_at, id) WHERE status IN ('validated','needs_review') AND paused_at IS NULL AND archived_at IS NULL`; human-action tab `(tenant_id, status_reason, status_changed_at DESC) WHERE status IN ('blocked','failed')`; dashboard `(tenant_id, marketplace, marketplace_state)`; last activity `(tenant_id, last_event_at DESC, id DESC)`; `(tenant_id, marketplace, external_id) WHERE external_id IS NOT NULL`; `ix_listings_sync_due (next_sync_at) WHERE next_sync_at IS NOT NULL AND paused_at IS NULL AND archived_at IS NULL`; ops queue `(status, status_changed_at) WHERE status IN ('blocked','failed','publishing')`.

**Pause and archive [Proposed, T43].** Workflow-only overlays: they freeze status changes, and the generate/publish job gates and the sync scheduler skip the listing; the marketplace listing is untouched (deactivation is Phase 2). pause/unpause: owner or operator; the system pauses on account revoke or tenant suspend (**not built in v1**, KNOWN-ISSUES §E: a revoke pauses nothing; the publish request refuses a listing on a non-active account with 409 AUTH_EXPIRED, and the status sync skips it, below). archive/unarchive: owner; soft-deleting a product archives its listings (**[PD1] Built** for the archive on `DELETE /products/{id}` and `POST /products/bulk-delete`, owner or admin, refused while a listing is or was with a marketplace; no archive or unarchive route yet, and an archived listing is in no list or inbox; a CSV import that revives the product unarchives its listings). Every change is audited; unpause/unarchive of a submitted listing sets `next_sync_at = now()`.

**Bounded status sync [Proposed, T18; Site L1051-1057].** After each accepted submission (`sync_poll_count` reset to 0), polls at +2 m, +10 m, +30 m, +1 h, +3 h, +6 h, +12 h, +24 h, +72 h. Only polls while `processing`/`pending_review` count; a dead-lettered sync job counts. After the 9th with no terminal state: event `sync_exhausted` (published → blocked, `marketplace_action_required`), `next_sync_at = NULL`, and **in the same transaction the open submission moves `accepted → error`** with `error_code MARKETPLACE_UNCONFIRMED` (retryable), so `ux_ls_open` is released and `resume_publish` can insert the next attempt under `retryable_condition` (§5.3 `ls_guard`). Live or partially live: a daily reconciliation poll, uncounted. **[SI9 B3, D3; V2 Week 2]** Not buyable, or not sold for a field error (`published/inactive`): the counted gaps, then after the 9th a daily poll, uncounted, never `sync_exhausted` (a dead-lettered sync counts the same way). `POST …/refresh-status` resets the schedule (1 per 5 min per listing). Never scheduled while paused, archived, `publishing`, or the tenant is not `trial`/`active`; **[Audit fix 2026-10-10]** nor while the listing's account is not `active` (revoked or `needs_reconnect`): the slot stays due, a sync job that finds such an account skips it and puts the slot back, and an auth refusal when the reader opens fails the job with AUTH_EXPIRED (never INTERNAL_ERROR). A procrastinate periodic task `schedule_status_sync` (every minute) scans `ix_listings_sync_due` via `platform_scope` and enqueues per tenant; **the enqueue transaction sets `next_sync_at = NULL`** (the job sets the next slot), so a slow job is never enqueued twice. **Write economy [Proposed]:** a sync that changes no state writes only `last_synced_at`, `next_sync_at` and `sync_poll_count`; `last_event`/`last_event_at` are stamped (event `sync`) only when a marketplace state changes, which keeps the daily reconciliation off the last-activity index. Moving the schedule columns to a narrow 1:1 table is a stage-2 option (§10) if HOT-update loss shows up. Sync uses only `get_listing` (read-only, below). Webhooks are later (SP-API notifications need AWS SQS/EventBridge: verify, open decision 27). **[S21]** The slots are stored as gaps from the previous poll (`next_sync_at = now() + gap[sync_poll_count]`, gaps 2 m, 8 m, 20 m, 30 m, 2 h, 3 h, 6 h, 12 h, 48 h: the schedule above, cumulative). D7: a `failed/publish_partial` listing whose latest submission is `partially_accepted` is synced too, items and `marketplace_state` only (its submission is terminal). `refresh-status` is allowed on `published` (any `marketplace_state`) and on that partial case; `publishing` is 409 LISTING_BUSY, anything else (never submitted, `blocked/*`, other `failed/*`) is 409 INVALID_STATUS_TRANSITION, because the sync has no listing or submission edge there (recovery is a publish). The 5-minute limit is a member-requested sync job of the listing queued in the last 300 s (a live sync job is returned instead). A sync read that no longer finds a SKU reads it `removed` if it was live, else still `processing` (a listing stops for it only at the second look, see the sync mapping above); a write never confirms `live` (only this read does).

#### `listing_versions` — [Site] [06] + [Canon 0002/0004] + [Decided, ADR-0006 proposed] membership FKs + [Proposed #2]
Std tenant. Immutable except the one-time approval. Proposed anchor `UNIQUE (listing_id, id)`, the target of every `→ lv`.

| Column | Type | Tag | Notes |
|---|---|---|---|
| listing_id / version | uuid / int | Site | `(tenant_id, listing_id)` → listings; `CONSTRAINT listing_versions_listing_version_idx UNIQUE (listing_id, version)` (site name) |
| content_json / image_reports_json | jsonb | Site | CanonicalListing (no URLs, secrets or marketplace fields) / immutable evidence |
| generated_by_user_id | uuid | Site / ADR-0006 | the **human** who triggered generation; → m (site FK → users: T23) |
| edited_by_user_id / approved_by_user_id / approved_at | uuid? / uuid? / timestamptz? | Site / Canon | → m; approval set once; `approved_at` stamped by the trigger |
| self_approved | boolean NOT NULL DEFAULT false | 0030, ADR-0031 | part of the set-once approval, written only by `lv_guard`: the approver was in the contributor chain (an owner under `tenants.owner_self_approval`); `app_rw` holds no INSERT or UPDATE on it; `ck_listing_versions_self_approved` (only with an approver) |
| origin / parent_version_id | text / uuid? | Proposed #2 | `generation\|regeneration\|edit\|import` / → lv (same listing) |
| changed_paths | text[]? | Site (L8117 "edited fields") / Proposed | renamed from rev 1 `regenerated_paths`: `origin='edit'` ⇒ `cardinality > 0`; only edit/regeneration may set it; regeneration NULL = full |
| locale | text | Site (L2245-2247, G15) | NOT NULL DEFAULT `'en-IN'`, `^[a-z]{2,3}-[A-Z]{2}$` |
| rules_version / category_template_id | int? / uuid? | Proposed (G7) | the RuleSet and template the AI was shown; template FK added in 0003 |
| job_id / attempts_used | uuid? / int | Proposed | soft reference (indexed, no FK) / 0..3 |

- **Checks [Site `ck_maker_checker` L5949-5950, Canon]:** the approver ≠ `generated_by` and IS DISTINCT FROM `edited_by`, unless `self_approved` (0030, ADR-0031); `ck_approval_ts`.
- **`lv_guard` [Canon 0004 + ADR-0006 proposed]:** immutable columns (incl. `locale`, `rules_version`, `category_template_id`) can't change, and the approval is set only once; the approver needs an **active `reviewer`/`owner` membership**, read `FOR SHARE`, and must not be the maker or editor; [Proposed] the version must be current; [Proposed] **contributor chain:** nobody who generated or edited any version since the last `generation` or full `regeneration` may approve (a partial regeneration carries human edits forward, so the guard walks `parent_version_id` back); a violation raises `MKC01` → 403 `MAKER_CHECKER_VIOLATION` (T15). **[0030, ADR-0031]** the one exception: an active `owner` approver while `tenants.owner_self_approval` is on passes the maker and chain checks (the setting read `FOR SHARE`, so a toggle and an approval serialize), and the guard sets `self_approved` to whether it was in the chain; the API writes `listing.self_approved` from that mark.
- **Privileges [Proposed]:** `app_rw` may UPDATE only the approval columns; no DELETE. **Index:** `(job_id) WHERE job_id IS NOT NULL`.

#### `review_decisions` — [Proposed #2] + [Fix KI-A "rejected has no state"]; BRD approval and regenerate records [Site L8111-8127, L11788]
Std tenant, append-only, kept for the life of the tenant.

| Column | Type | Notes |
|---|---|---|
| listing_id / listing_version_id | uuid / uuid? | the exact version decided on; → listings and → lv; NULL only for `regenerate_requested` on a listing with no current version (a `failed/generation_failed` listing) |
| decision | text | `approve\|reject\|regenerate_requested` |
| reason_code / feedback / field_paths | text? / text? / text[] | reason `inaccurate_fact\|off_brand_voice\|policy_violation\|poor_quality\|wrong_category\|image_issue\|other`; feedback ≤ 2000; **reject needs both** ([12] L8111 stores "rejection reason, feedback text"; [108] L11405 calls feedback optional: T40); paths drive partial retries |
| instructions | text? | [Site L8121-8123 "Regenerate … with optional instructions — data stored: regeneration trigger, user instructions", L11788] ≤ 2000, untrusted; only on `regenerate_requested` |
| facts_digest | bytea? | [Proposed] on `approve` rows: the `facts_digest` of the passed `rules_engine` run the approval relied on (below, and `ls_guard`) |
| decided_by_user_id / decided_at | uuid / timestamptz | → m; `decided_at` DEFAULT `now()` (the transaction timestamp) |
| batch_id / regeneration_job_id / request_id | uuid? / uuid? / text? | `(tenant_id, batch_id)` → batches; soft job ref, **required** for `regenerate_requested`, allowed on a reject (`reject_regenerate`) |

- **Bulk backstop [Proposed, 0004]:** an `approve` row whose batch has `item_count > 1` requires `listings.status = 'validated'` (409 BULK_APPROVE_REQUIRES_VALIDATED; T42).
- **Order** in one transaction: the decision row, then the listings UPDATE; the guard checks the row exists for `current_version_id` on approve, reject, reject_regenerate **and every user `regenerate`** (a `regenerate_requested` row). "In this transaction" is tested as `decided_at = now() AND decided_by_user_id = app_user_id()` (`now()` is fixed for the whole transaction, including the per-item SAVEPOINTs of §7.1), never with `xmin`, which a subtransaction changes.
- **Feedback loop:** the latest ≤ 5 reject rows feed `GenerationContext.review_feedback`; the `instructions` of the `regenerate_requested` row that started the job (or the feedback of a `reject_regenerate`) feed the new `GenerationContext.user_instructions` [Site L8004 "… and user instructions"]. Both are untrusted text inside the prompt-injection boundary (L8127); contract change in §11.1 row 23.
- **Indexes:** `UNIQUE (listing_version_id) WHERE decision='approve'`; `(tenant_id, listing_id, decided_at DESC)`; `(tenant_id, batch_id)`; `(regeneration_job_id) WHERE regeneration_job_id IS NOT NULL`.

#### `validation_runs` — [Site] [06]/[94] + [Canon 0002, A§19] + [Proposed]
Std tenant, append-only. One row per stage per attempt, in the single ErrorReport shape (invariant 8).

| Column | Type | Tag | Notes |
|---|---|---|---|
| listing_id / listing_version_id | uuid / uuid? | Site / Canon | → listings; version → lv (MATCH SIMPLE), NULL when no draft was produced |
| marketplace / source | text | Canon A§19 | source ∈ the 7 ErrorSource values (site: 3 values, T60) |
| passed / error_report_json | boolean / jsonb | Site | passed = no `severity=error` item |
| attempt / rules_version / duration_ms / request_id | int / int? / int? / text? | Canon | CHECK attempt 1..4 (decision 11) |
| category_template_id / template_version | uuid? / int? | Proposed (G7) | `→ category_templates (id, version)` (anchor `ct_id_version UNIQUE (id, version)`), added in 0003 NOT VALID + VALIDATE; `vr_rules_pins`: a `rules_engine` row needs `rules_version`, both pins and `facts_digest` |
| facts_digest | bytea? | Proposed | sha256 of the canonical JSON of the resolved `ProductFacts` the run validated, family and full parties included (exactly the facts an adapter would send) |
| blocking_count, warning_count | int | Proposed | `passed = (blocking_count = 0)` |

- **Indexes:** `(listing_id, created_at DESC)`; `(listing_version_id)`; `(tenant_id, source, created_at DESC) WHERE NOT passed`; [Proposed, Site [100] L11187] `validation_runs_errors_gin USING gin (error_report_json jsonb_path_ops) WHERE NOT passed`, queried as `error_report_json @> '{"errors":[{"error_code":…,"marketplace":…}]}'`, BitmapAnd with the tenant B-tree.
- **Approve/publish precondition (G9):** a passed `rules_engine` run for `current_version_id` whose `(rules_version, category_template_id, facts_digest)` equal the currently resolved ones; a promoted template or changed rule forces a cheap deterministic revalidation (event `revalidate`), not a regeneration.
- **Facts pinned at approval [Proposed; lifecycle ADR, open decision 22].** Invariants 1 and 3 cover the facts the adapter sends, not only the text. (1) The approve API recomputes the digest and refuses a stale run; the `approve` decision row records it. (2) The FactWriter, in the transaction that changes a fact, enqueues `revalidate` for every listing whose resolved facts use it (the product's family; for a brand-profile or party write, every listing that inherits it), which voids an approval (`approved → needs_review|blocked`). (3) The publish job recomputes the digest before the write-ahead INSERT; on a mismatch it sends nothing and moves the listing `publishing → needs_review|blocked` (event `revalidate`, voids approval). (4) The database backstop: `listing_submissions.facts_digest` must equal the approve row's digest (`ls_guard`, SQLSTATE `SUB04` → 409 `FACTS_CHANGED_SINCE_APPROVAL`). The database can't resolve facts itself, so (4) compares stored digests; (1)–(3) keep them honest. How a fact-only change reaches a `published` listing (no text change, so no new version) is open decision 30.

**Listing notes [Fix].**
- **`terminal_state` mapping [Fix KI-B].** The backend first re-runs the deterministic checks, then: null or failed → `failed/generation_failed`; any error → `blocked/corrections_exhausted` (or `blocked/human_task_open`, event `human_task_opened`, when a task was opened); warnings or a failed block → `needs_review`; otherwise `validated`, the only status a multi-item approve accepts.
- **Rev 1's derived labels are replaced** by stored columns: *rejected* = `status_reason 'rejected'` (backed by the decision row); *partially published* = `failed/publish_partial` plus the items' states (rev 1's "failed with `external_id`" also matched a failed update of a live listing); *publish vs generation failure* = `status_reason` (rev 1's "`approved_version_id` set" broke after a regeneration cleared the approval); *live with a draft* uses `live_version_id`.
- **Regenerating makes the requester the maker** (D13; open decision 10); only a full regeneration resets the contributor chain.

#### `batches` — [Proposed] anchor for batch approve / publish / generate (G10, T42); 0002
Std tenant, insert-only, kept for the life of the tenant. `kind generate|regenerate|approve|reject|publish|status_refresh`; `item_count` 1..200, or 1..20,000 for `generate` (0045, v2-2: a bulk draft of an import or a selection, one item per product and marketplace); `created_by_user_id` → m; `import_id uuid?` (soft ref, `generate` only: a batch picked from an import, T67); `request_id text?`. Index `(tenant_id, created_at DESC, id DESC)`. `GET /api/v1/batches/{batch_id}` (`batches_get`, v2-2, built) aggregates the batch's `job_runs` by state (a waiting generation as `waiting`) and reports the bulk draft driver's counts. The site asks for a per-row approval UI after bulk import (L7427, L7922) and single-item APIs (L11405, L11419); a single action is a batch of one. **The site also says an import fans each valid row out to generation** (L7806, L7929, L11345, L12075); v1 does not: see §5.4 imports and T67.

#### `listing_items` — [Site] per-variant status (L905, L1085, L2219) + [Proposed] shape; 0002
One row per sellable marketplace SKU. Std tenant + `updated_at`; anchors `UNIQUE (tenant_id, id)`, `UNIQUE (id, listing_id)`.

| Column | Type | Notes |
|---|---|---|
| listing_id / marketplace | uuid / text | → listings and → l/mkt |
| product_id / item_role | uuid / text | → products; `standalone\|parent\|child`; `UNIQUE (listing_id, product_id)`; `UNIQUE (listing_id) WHERE item_role IN ('standalone','parent')` |
| seller_sku | text | = `products.sku` at insert (L637, "keep the same seller SKU"); **`UNIQUE (tenant_id, marketplace, seller_sku)`**: one identity per SKU per marketplace (L2224) |
| external_id / live_url | text? | ASIN/FSN/LID of this SKU; https ≤ 2048 |
| marketplace_state | text | DEFAULT `not_submitted`; the listing vocabulary minus `partially_live` |
| live_version_id | uuid? | → lv, DEFERRABLE INITIALLY IMMEDIATE |
| first_submitted_at, live_confirmed_at, last_synced_at, state_changed_at | timestamptz? | `ck_item_live_minimum`: live ⇒ external_id, live_confirmed_at, last_synced_at, live_version_id; not_submitted or `first_submitted_at` set |

- **`li_guard` [0004]:** role vs product (standalone = the listing's product, with no live children; parent = the listing's product with a theme; child = a live product whose `parent_product_id` is the listing's product; both read `FOR SHARE`); `seller_sku = products.sku` on INSERT; sku, product, role and listing immutable once submitted; `live` only in a transaction that resolves a submission or in a sync write (`app.job_id` of a publish or sync job). Violations → `LIT01` → 409 SELLER_SKU_CONFLICT / INVALID_ITEM.
- Upserted by the publish job in the same transaction as the pending submission. Works for either grain (T45): per family = one child row per available cell plus a parent row where the marketplace has one (Amazon); per child = one standalone row per listing. Removing a child from a live family is out of v1. Privileges: SELECT, INSERT, UPDATE; no DELETE. Indexes `(tenant_id, listing_id, item_role)`, `(tenant_id, marketplace, external_id) WHERE external_id IS NOT NULL`.

#### `listing_submissions` — [Site] BRD "marketplace submission record" (L1041-1049, L1077, L1344-1358) + [Proposed] shape; 0003
One row per logical submission. Std tenant; anchors `UNIQUE (tenant_id, id)`, `UNIQUE (id, listing_id, listing_version_id)`.

| Column | Type | Notes |
|---|---|---|
| listing_id / listing_version_id / marketplace | uuid / uuid / text | → listings, → lv (the exact version sent, L1045), → l/mkt |
| marketplace_account_id | uuid | NOT NULL; → t and `(col, marketplace)` → `marketplace_accounts (id, marketplace)` |
| job_id | uuid | → job_runs (t): publish jobs are kept for the life of the listing |
| attempt | smallint | 1..3 per (listing, version) (inv. 9, T19); `UNIQUE (listing_id, listing_version_id, attempt)` |
| operation / field_paths | text / text[]? | `create\|update\|patch`; patch ⇔ paths set (≥ 1): the failed paths being resent (inv. 10) |
| payload_sha256 / payload_storage_key | bytea / text | digest CHECK `octet_length = 32` (§1); snapshot in object storage under the tenant prefix; never a URL or credentials |
| facts_digest | bytea | NOT NULL [Proposed]: the digest of the `ProductFacts` in the adapter input; must equal the approve row's (§5.3 validation_runs, `ls_guard`) |
| idempotency_key | text | hex sha256(tenant, listing, version, marketplace, attempt, payload_sha256), sent with the mutation; `UNIQUE (tenant_id, marketplace, idempotency_key)` |
| submission_ref | text? | SP-API submissionId / Flipkart request id |
| outcome / error_code | text / text? | DEFAULT `pending`; `pending\|accepted\|partially_accepted\|rejected\|error\|live\|superseded` (§6.4) / codes.py member copied from the report, required for `error` |
| retry_justification / previous_submission_id | text? / uuid? | `changed_input\|retryable_condition\|marketplace_transition\|human_resolution` (L1358; `human_resolution` is T71); previous → (id, listing, version) of the same table; both NULL iff attempt 1 |
| corrections_json | jsonb? | `[{field, listing_item_id, from_digest, to_digest, source adapter_remap\|human_edit\|regeneration\|human_task}]`: BRD "record correction made"; `from_digest` = the value digest sent by the previous attempt |
| requested_by_user_id / actor_type | uuid / text | → m, the human this traces to (copied on `auto_resubmit`) / `user\|system`; system ⇒ `changed_input` |
| error_report_json / raw_response_sha256 / raw_response_storage_key | jsonb? / bytea? / text? | the one ErrorReport (source `amazon_adapter`/`flipkart_adapter`), required for partially_accepted, rejected, error |
| sent_at / responded_at / resolved_at | timestamptz? | terminal ⇔ `resolved_at`; non-pending ⇒ `responded_at`; `sent_at` is stamped just before the mutation leaves the worker |

- **Write-ahead protocol.** The `pending` row is COMMITTED before the marketplace call. **Only a definitive failure moves `pending → error` directly:** a response that proves nothing was applied (HTTP 429, an auth rejection of the mutation, a request refused before sending). **An ambiguous failure keeps the row `pending`** (a timeout, a connection reset after the request was written, a 5xx after `sent_at`): the job's transport retries reuse the row and its key, and if they run out the row stays `pending`. A crash leaves `pending` too. The next job must **read before retry** (`adapter.get_listing`) and resolve it to accepted, live, rejected, or `error` with `SUBMISSION_NOT_APPLIED` (retryable) before inserting attempt n+1, so a new idempotency key is never used while the old mutation may have landed. We never rely on marketplace dedupe (L12015-12017). **[S21 D8, CP1]** The read rule: a `create` whose every SKU is found is `accepted`; otherwise (and always for `update`/`patch`, whose PUT/PATCH are idempotent) a row of the same job is resent on the same row and key, uncounted, and a row of an ended job becomes `error SUBMISSION_NOT_APPLIED` before attempt n+1, which keeps the row's operation (a `patch` resends the retry payload). A connect error before anything was sent (`MARKETPLACE_UNAVAILABLE`) keeps the row `pending` too. After a dead letter the listing is `failed/publish_failed` with the row `pending`; the next publish skips the cap and justification pre-checks and the job resolves the row first.
- **`ux_ls_open UNIQUE (listing_id) WHERE outcome IN ('pending','accepted')`:** at most one open submission per listing, so two jobs can never double-submit. **A newer approved version's attempt 1** first moves an open `accepted` row of an older version to `superseded` in the same transaction (the index refuses the INSERT otherwise: 409 SUBMISSION_IN_FLIGHT). Other indexes: `(tenant_id, listing_id, created_at DESC, id DESC)` (BRD "Submission attempts" panel), `(job_id)`, `(tenant_id, marketplace, submission_ref) WHERE submission_ref IS NOT NULL`.
- **`ls_guard` [0004].** BEFORE INSERT, locking the listing: status `publishing`; `listing_version_id = approved_version_id = current_version_id` with a human approval (inv. 1, 3); `facts_digest` = the approve row's digest (`SUB04` → 409 FACTS_CHANGED_SINCE_APPROVAL); not paused/archived; tenant `trial`/`active`; `attempt = 1 + count` for the version (a 4th fails → 409 SUBMISSION_ATTEMPTS_EXHAUSTED, `SUB02`); for attempt > 1 the previous row is attempt − 1, terminal and in (partially_accepted, rejected, error), and the BRD anti-loop rule holds:
  - `changed_input` ⇒ a different `payload_sha256` **and** `corrections_json` names ≥ 1 field with `to_digest <> from_digest`, which must be one of the previous attempt's failed fields when it has any (a patch that resends the same failed values hashes differently from a full attempt 1, so the payload hash alone can't prove a change);
  - `retryable_condition` ⇒ previous `error` with `retryable = true` (e.g. `SUBMISSION_NOT_APPLIED`, `MARKETPLACE_UNCONFIRMED`); **[S21 D1, `0008_publish_retry_condition`]** also a previous `partially_accepted` or `rejected` row whose report has `retryable = true` **and** whose every `severity = error` item is retryable (a transient field failure such as a throttled child; the top-level flag alone is not enough);
  - `marketplace_transition` ⇒ `marketplace_state_changed_at > previous.resolved_at`;
  - `human_resolution` (T71) ⇒ a human task linked to an issue raised by the previous attempt (`listing_issues.job_id = previous.job_id`) reached `applied` after `previous.resolved_at` (a `reconnect_account` or `permission_decision` task, the kinds that resume a publish under T51);
  - else `SUB01` → 409 DUPLICATE_SUBMISSION_BLOCKED; `system` ⇒ same `requested_by_user_id` as the previous row.
  
  BEFORE UPDATE: only outcome columns change, along `pending → {accepted, partially_accepted, rejected, error, live}` and `accepted → {live, partially_accepted, rejected, error, superseded}`; `accepted → error` only with `MARKETPLACE_UNCONFIRMED` (`sync_exhausted`); `superseded` only in the transaction that inserts attempt 1 of a newer version; an `error` row with `sent_at` set needs `SUBMISSION_NOT_APPLIED` (a resolving read), `MARKETPLACE_UNCONFIRMED` or a code on the definitive-failure list (RATE_LIMITED, AUTH_EXPIRED, ACCOUNT_PERMISSION_DENIED); terminal rows are immutable (`SUB03`).
- **Privileges:** INSERT and SELECT, plus column UPDATE on the outcome columns; no DELETE except the migrator purge.

#### `publish_field_results` — [Proposed #1, re-parented in rev 2] per-field ledger keyed by child SKU; 0003
Std tenant, append-only (INSERT, SELECT). `job_id`, `attempt`, `marketplace`, `marketplace_account_id`, `idempotency_key`, `submission_ref`, the raw-response digest and the `submitted` status moved to `listing_submissions`.
- **Columns:** `submission_id` → listing_submissions (t) and `(submission_id, listing_id, listing_version_id)` → its anchor; `listing_item_id` → `listing_items (id, listing_id)`; `field` (a paths.py path, CHECK mirrors FIELD_PATH_RE; [S8] the FIELD_PATH_PATTERNS frozen into 0003 joined by `|`, `char_length ≤ 192`, with Python's `\s` in the two `variants[…]` brackets spelled out as its 29 code points, since PostgreSQL's `\s` follows LC_CTYPE and differs); `status succeeded|failed|skipped`; `error_json?` (an ErrorItem; failed ⇔ set); `marketplace_code?` (raw, input to the error map). `UNIQUE (submission_id, listing_item_id, field)`.
- Written once the verdict is known: from the synchronous response, or by the sync job when an accepted submission resolves.
- **Retry payload (inv. 10)** = `DISTINCT ON (listing_item_id, field) … ORDER BY listing_item_id, field, created_at DESC` over the rows for `approved_version_id`, **then** filtered to `status = 'failed'` (filtering first would resend a field that failed once and later succeeded), sent as operation `patch`. Index `(tenant_id, listing_id, listing_version_id, listing_item_id, field, created_at DESC)`.
- **[Proposed #7] Adapter `publish_mode` (`api|file_export`)** lives in adapter code: no column in v1. A `file_export` adapter would record a `pending` submission and put the file in object storage.

**Adapter usage [Site ABC L6505-6533].** `publish_listing`/`update_listing` take `idempotency_key` and `field_paths` (None = full) and return a `ListingResult` with per-item, per-field results. `get_listing(sku)` is the **only** method the sync task may call: it receives a `MarketplaceReader` Protocol exposing just that, checked by a test and an import-linter contract. Adapters route marketplace error classes: account permission, brand approval, SKU_CONFLICT, unknown → `marketplace_action_required`; deterministic auto-fixable (enum, format, derived, parent-child) → `auto_resubmit` (T41); RATE_LIMITED, 5xx, AUTH_EXPIRED → a job transport retry. Whether SP-API "ACCEPTED" means live, and which read shows BUYABLE, is verified in the adapter step, never assumed. **[S20]** the Amazon adapter is built against the fake SP-API only: ACCEPTED is read as applied (not live), a GET summary with BUYABLE as `live`, else `processing`; nothing is verified against Amazon yet (DW1: sandbox credentials, real responses, quotas and the first observed error-map rows). **[S21]** `get_listing` reads BUYABLE → `live`, an ERROR issue without BUYABLE → `rejected`, neither BUYABLE nor DISCOVERABLE → `inactive`, else `processing` (CP6). The sync holds a `ReaderView` exposing only `get_listing` (`app.workers.readers`), and the import contract `status-sync-reader-only` keeps the sync modules away from the mutating adapter (CP14). **D11 (TEAM-QUESTIONS T125):** a 429 or an auth rejection of the mutation is a definitive `pending → error` (as :871/:880 say), counted against the 3 attempts, not the uncounted transport retry this paragraph names; RATE_LIMITED retries the job (attempt n+1 under `retryable_condition`), AUTH_EXPIRED blocks the listing (`marketplace_action_required`) with its issue linked to the account's `reconnect_account` task, so the resume after reconnect is `human_resolution`; a 5xx or timeout after send stays `pending` (ambiguous).

### 5.4 Operations & execution

**Plain English.** **Every background task the dashboard shows is a row in `job_runs`,** polled by the dashboard, never the queue (the site keeps job state in Redis: T3, T24). **The queue entry is written in the same transaction** (ADR-0004), so a job can't be lost; **[Proposed]** a reaper recovers jobs whose worker died. **Imports keep one row per CSV line.** **Every AI call logs its USD cost,** and those rows enforce the budgets. **Marketplace logins are encrypted** and bound to their brand, with the BRD account profile beside them.

```mermaid
erDiagram
  tenant_memberships |o--o{ job_runs : "created_by"
  job_runs |o--o| job_runs : "requeued_as"
  job_runs ||--o| imports : "starts"
  imports ||--o{ import_rows : "contains"
  listings |o--o{ job_runs : "target_of"
  batches |o--o{ job_runs : "groups - Proposed"
  job_runs |o..o{ agent_runs : "records - soft ref, no FK"
  tenant_memberships |o..o{ idempotency_keys : "sent_by - Proposed"
  tenant_memberships ||--o{ marketplace_accounts : "connected_by"
  tenant_memberships ||--o{ oauth_states : "started - Proposed shape"
  job_runs ||--o{ listing_submissions : "sends - Proposed"
  listings ||--o{ performance : "measured_by"
  job_runs {
    text kind "6 kinds incl listing_status_sync"
    text status "7 JobState values"
    timestamptz lease_expires_at "Proposed - reaper acts after it"
  }
  marketplace_accounts {
    text status "active needs_reconnect revoked"
    bytea token_enc "envelope AES-256-GCM, NULL once revoked"
    jsonb settings "Site - BRD account profile"
  }
  oauth_states {
    bytea state_hash UK "Proposed - consumed once"
  }
  performance {
    date date UK "Proposed - unique with listing_id"
  }
```

#### `job_runs` — [Canon 0003] + [Canon ADR-0004] + [Proposed] + [Pending spike]
Std tenant. Timestamps are `queued_at`, `started_at?`, `lease_expires_at?` and `finished_at?`, with no `created_at`/`updated_at`. Proposed `fillfactor = 80`.

| Column | Type | Tag | Notes |
|---|---|---|---|
| kind | text | Canon / Proposed vocabulary | `listing_generate\|listing_publish\|listing_status_sync\|bulk_import\|image_compliance\|brand_embed\|health_scan\|monitor_pass`; `listing_status_sync` is required by BRD L1057 (not a reservation); `health_scan` and `monitor_pass` are V2 (0042, contract 3.0.0) |
| queue | text | Proposed | `default\|publish\|scan`, set by a BEFORE INSERT trigger; `publish` for `listing_publish` **and** `listing_status_sync` (they share the per-account limiter, G17); `scan` for the V2 `health_scan` and `monitor_pass` (0042). A plain column, not GENERATED |
| status | text | Canon | DEFAULT `queued`; `queued\|running\|succeeded\|partial\|failed\|cancelled\|dead_letter` |
| node | text? | Canon | the 12 PipelineStage values, generate only |
| attempt / max_attempts | int | Canon | 0 / 3; CHECK `0 <= attempt <= max_attempts`, `max_attempts` 1..3; generation = 1; sync = 3 (transport only), timeout 120 s, lease 180 s |
| queue_job_id | text? | Canon ADR-0004 | was `arq_job_id`; replaced whenever re-deferred. B19: NULL on a `queued` `listing_generate` row that waits for its tenant's free slot (past `GENERATION_LIVE_JOBS_PER_TENANT`); set, and `queued_at` restarted, when it is promoted |
| listing_id / entity_type / entity_id | uuid? / text / uuid | Canon | → listings; required for the 3 listing kinds; vocabulary `listing\|import\|image\|brand_document` (+ `image_candidate` SI7, `size_chart_read` SI12: an `image_compliance` job about a size-chart photo) |
| idempotency_key | text? | Canon | `UNIQUE (tenant_id, idempotency_key) WHERE NOT NULL`; derivation `hex(sha256(http_key ':' kind ':' listing_id))`, one key per batch item; when the HTTP key is stored, `':' <its idempotency_keys.created_at, ISO-8601 UTC µs>` is appended, so the job key lives as long as the HTTP key and an expired key reused later queues a new job (audit CONCURRENCY-1/2) |
| payload_json / result_json / error_report_json | jsonb / jsonb? / jsonb? | Canon | ids only, ≤ 64 KiB; error required on failure; timeout = `JOB_TIMEOUT` |
| correlation_id / request_id / parent_job_id / created_by | uuid / text? / uuid? / uuid? | Canon | parent → self, NO ACTION, [S8] as `(tenant_id, parent_job_id) → job_runs (tenant_id, id)` on the row's own anchor, so a requeue stays in its tenant; `created_by` → m (NULL allowed for system sync jobs); a requeue copies `created_by` |
| batch_id / error_code | uuid? / text? | Proposed | `(tenant_id, batch_id)` → batches (MATCH SIMPLE; batches outlive jobs); `error_code` copied from the report |
| lease_expires_at / cost_reserved_usd | timestamptz? / numeric(12,6) | Proposed | start + timeout (300/600/1800 s) + 60 s / the LLM budget reservation, DEFAULT 0 |
| traceparent | text? | [S23] `0009_analytics_trace` | the enqueuing request's W3C trace context (`00-<32 hex>-<16 hex>-0[01]`, CHECK `ck_job_runs_traceparent_format`); the worker's job span is its child. NULL for jobs enqueued outside a request span (periodic slots, staff requeue). Ids only, no baggage |

- **Checks.** Attempt bounds; terminal ⇔ `finished_at`; `running` needs a lease; failure needs a report. **No auto-publish** [ADR-0008 (proposed) backstop]: `kind <> 'listing_publish' OR created_by IS NOT NULL`; an `auto_resubmit` job copies the original publisher (T41).
- **Triggers [Proposed, 0004].** Terminal rows immutable (the pruner may DELETE); edges follow §6.2. **Publish gate** (BEFORE INSERT of a `listing_publish` row): the listing has `approved_version_id = current_version_id` and status `approved`, `failed` (retry) or `blocked` with reason `marketplace_action_required` (resume); not paused/archived; fewer than 3 submissions for the approved version; the marketplace account is `active`; no open `error` issue with `retry_class = 'user_action'` that was **first seen on the approved version** and is **not linked to an `answered` or `applied` task** (anti-loop, L1358; older-version issues and issues a human has already answered no longer block, T71); the `created_by` membership is an active `owner` or `operator`, read `FOR SHARE`.
- **Statement order for a publish-family event [Proposed].** The gate needs the listing still in its pre-publish status and the status guard needs a queued `listing_publish` job, so every publish writes, in one transaction: **INSERT `job_runs`** (the gate sees `approved`/`failed`/`blocked`) → **UPDATE `listings`** (the guard sees the queued job) → `defer`. An `auto_resubmit` from a running publish job first writes that job's terminal status, then inserts the new job, because `UNIQUE (tenant_id, listing_id, kind) WHERE status IN ('queued','running')` allows one live publish job per listing. Tests cover both orders (the wrong one must fail).
- **Indexes [Proposed].** `UNIQUE (tenant_id, listing_id, kind) WHERE status IN ('queued','running')` (dedupes sync and publish per listing); `UNIQUE (parent_job_id)`; `(lease_expires_at) WHERE status='running'`; `(tenant_id, finished_at DESC) WHERE status='dead_letter'` + `(finished_at DESC) WHERE status='dead_letter'`; `(tenant_id, batch_id) WHERE batch_id IS NOT NULL`; `(tenant_id, queued_at DESC, id DESC)`; `(tenant_id, entity_type, entity_id)`; `ix_job_runs_waiting_generate (tenant_id, queued_at, id) WHERE kind='listing_generate' AND status='queued' AND queue_job_id IS NULL` (0045, v2-2: the waiting generations the per-brand backlog promotes).
- **RLS.** Standard, plus `jr_by_id` (SELECT `id = app_job_id()`) [Proposed]: payloads carry only `job_run_id`, so the worker reads `tenant_id` before any tenant GUC exists (named invariant-5 exception, §11.2 row 19).

**procrastinate tables** [Canon ADR-0004; placement Proposed]. Shipped by the pinned 3.10 release, created by `migrator` in `0003b`. They hold only `{job_run_id}`, so they have **no RLS** and are allowlisted in the isolation test. `app_rw` gets explicit `EXECUTE` on their functions. Periodic tasks: the reaper, `schedule_status_sync`, `expire_trials`, pruning.

#### `import_column_maps` — [SI14] 0027 (AC7-AC8)
Std tenant + `updated_at`, FORCE RLS. A seller header row mapped onto the importer's accepted header names before an upload; a person confirms it.

| Column | Type | Notes |
|---|---|---|
| status | text | `mapping\|ready\|confirmed\|failed`; `confirmed_at` exactly when confirmed |
| headers / headers_digest | text[] / text | the normalised header names, 1..200, no NULLs / sha256 hex |
| mappings | jsonb | array <= 200 `{position, key, method exact\|alias\|fuzzy\|ai\|none, confidence, needs_review}`; a key is an accepted header name |
| samples | jsonb? | up to 3 cells per header for the seller's own review: never sent to a model, never granted to `app_ro`/`app_platform_ro`, cleared at confirm or by retention after 7 days |
| job_id / created_by_user_id | uuid? / uuid | the AI step's `image_compliance` job (soft, entity `column_map`) / → m |

- **Privileges:** app_rw SELECT, INSERT, UPDATE (no DELETE: the map lives until the tenant purge, which lists it); app_ro every column but `samples`; nothing to app_platform_ro.

#### `imports` / `import_rows` — [Canon 0003] + [Decided, ADR-0007 proposed] + [Proposed]
Both std tenant. `imports` backs `ImportReport` (rename `ImportReport.batch_id` → `import_id`, open decision 13; the site's bulk-import "batch ID", L11345, is this `import_id`: T67). Columns come from the BUILD-SEQUENCE S8 draft and are Proposed.

**Import → generate policy [T67 default; departs from Site L7806, L7929, L11345, L12075].** The site fans every valid row out to generation. v1 does not: `bulk_import` creates or updates products, facts, parties, colourways and matrix cells, then ends with its `ImportReport` (created product ids included). The user then picks rows and marketplaces in the per-row review UI, which sends one `generate` batch (`batches.kind='generate'`, `import_id` set, ≤ 200 items, one `listing_generate` job per item). Reasons: the LLM budget (a 1k-row file would start ~2k generations at once) and choosing marketplaces per product. If the team picks the site's behaviour, `bulk_import` enqueues that same `generate` batch itself at the end of pass 2, for the marketplaces named in the upload request; the tables don't change. **v2-2 (built, still started by the user; T67 kept):** the server-side path is one call, `POST /api/v1/imports/{import_id}/draft` (`imports_draft`) or `POST /api/v1/listings/generate/batch` (`listings_generate_batch`), which writes one `generate` batch (up to 20,000 items) and one driver job (`bulk_import` on entity `import_draft`); the driver sends the items in chunks of 100 through the per-brand generation backlog, within the brand's daily AI budget, and keeps going after the page closes.

| Column | Type | Tag | Notes |
|---|---|---|---|
| imports.storage_key / filename / status | text | Proposed | CSV object key (draft `gcs_uri`); status = JobState minus `dead_letter` |
| imports.total_rows / imported_rows, failed_rows | int? / int | Proposed | recomputed from `import_rows` at the end |
| imports.job_id / created_by / finished_at | uuid / uuid / timestamptz? | Proposed | → job_runs (same 90-day retention) / → m |
| imports.error_report_json | jsonb? | Canon A§20 | file-level `HEADER_*` errors (`file.header`) |
| imports.column_map_id | uuid? | [SI14] 0027 | the confirmed `import_column_maps` row the upload used (soft); the import job renames each row by it, `raw_row` keeps the seller's keys |
| import_rows.import_id / row_number | uuid / int | Proposed | → imports ON DELETE CASCADE (exception); row ≥ 2; `UNIQUE (tenant_id, import_id, row_number)` |
| import_rows.sku / parent_sku | text? | Proposed / ADR-0007 | header `seller_sku` / `parent_style_id` (alias `parent_sku`) → the style row |
| import_rows.raw_row / status | jsonb / text | Proposed | cells as uploaded (untrusted; unmapped columns stay here with a warning; holds party contact cells, so no SELECT for `app_ro`/`app_platform_ro`, §8.1); `pending\|imported\|failed` |
| import_rows.product_id / error_report_json / job_id | uuid? / jsonb? / uuid? | Proposed | product → SET NULL (product_id) (exception); source `schema` or `rules_engine` |

- **Headers** are the BRD master names verbatim (Appendix A.6); ADR-0007's `parent_sku` and the scaffold's `mrp_inr`, `price_inr`, `weight_grams` are aliases (`attribute_definitions.input_aliases`). SI5 (ADR-0029 context, PLAN D15) adds one barcode column instead of the `product_identifier_type` / `product_identifier` pair: `ean`, `upc` or `gtin` (the header names the type) or `barcode` (the type from the length: 12 upc, 8 or 13 ean, 14 gtin), and `identifier_exemption` (`yes`/`no`, `true`/`false`, `y`/`n`, `1`/`0`); a style row's exemption reaches its children that give neither. Two barcode columns, a pair plus an alias, or a barcode plus `yes` is `CROSS_FIELD_MISMATCH`; the type's length applies to every barcode column (`IDENTIFIER_INVALID`).
- **Pass 1** upserts style rows (their title, brand and classification must agree across child rows), matches or creates `business_parties` on `dedupe_key`, creates colourways; **pass 2** writes children, facts through the FactWriter (§5.6) and matrix cells (T17). "Failed rows re-runnable" (L5036).
- **Cells that don't map 1:1 [Proposed; nothing is invented, L765, L941]:**
  - `manufacturer_name` + `manufacturer_address` (one free-text cell, L1614): the raw address goes into `address_line1` unchanged and into `provenance.manufacturer.value`; `postal_code`, `state_code` and `city` are filled only when parsing is unambiguous (e.g. exactly one trailing 6-digit PIN). The party is matched on `dedupe_key`.
  - `consumer_care_email` / `consumer_care_phone` (no name column, L1878-1890): equal to the brand default consumer-care party's contact → that party (inherited, no product override); otherwise match or create a **nameless consumer-care party** (`legal_name` NULL, `roles = {consumer_care}`, §5.6), never a made-up name. Whether a nameless contact satisfies the Legal Metrology declaration is a `legal_metrology` rule (T36).
  - `package_weight` (no unit given, L1918-1922): the cell needs a unit suffix (`450 g`, `0.45 kg`), converted to grams; a bare number is ambiguous and is a row error (source `schema`) naming the expected format. The alias header `package_weight_g` takes a bare number of grams.
- **Indexes:** `import_rows (tenant_id, import_id, status, row_number)`; `imports (job_id)`. Rows commit in batches of ~100, so a re-claimed job resumes where it stopped. The per-row `facts_guard` cost is measured in the S13 import test (open decision 28).

#### `idempotency_keys` — [Canon 0003] + [Proposed]
**PK `(tenant_id, key)`**, no `id`. [Canon] `endpoint`, `request_hash bytea` (sha256 of endpoint + body), `response_status?`, `response_json?`; [Proposed] `user_id` → m (another member gets 409), `expires_at` = now() + 24 h, indexed for pruning.
- **Protocol:** `INSERT … ON CONFLICT DO NOTHING`, then the job rows, then the response, then COMMIT, in one transaction. A concurrent duplicate waits, then replays; a different hash gets 409.
- **Batches [Proposed #3]:** each item runs in its own SAVEPOINT, so one item's `MKC01` or unique violation becomes that item's result while the outer transaction still stores the response (§7.1). Item keys are derived per item.

#### `agent_runs` — [Site] [06]/[85]/[95] + [Canon 0002] + [Canon inv. 7] + [Proposed] from `AgentRunRecord`
Std tenant, append-only. **One row per model call** (invariant 7), written only by the backend.

| Column | Type | Tag | Notes |
|---|---|---|---|
| product_id / listing_id, listing_version_id | uuid? | Site / Canon | → products / → listings and → lv; NO ACTION (only the purge hard-deletes parents, and it deletes `agent_runs` first) |
| job_id | uuid? | Canon | soft reference: `agent_runs` outlive `job_runs` (13 months vs 90 days) |
| trigger | text | Site | `CHECK (trigger IN ('generate','correct','embed','vision'))` [Proposed CHECK, site vocabulary]; agent → trigger: content/keyword/attribute/quality → generate, correction → correct, embedding → embed, image → vision |
| model_used, tokens_in, tokens_out, duration_ms, status, error_report_json? | mixed | Site + inv. 7 | spec names kept; `TokenUsage.input/output` → `tokens_in/out`; status `running\|completed\|failed\|timeout`; CHECK `status = 'running' OR model_used IS NOT NULL` |
| cost_usd | numeric(12,6) | Canon (site `cost DECIMAL(10,6)`, T25) | USD only; budget day = UTC day of `started_at` |
| request_id / agent_name / attempt / prompt_version / started_at / finished_at | mixed | Canon | agent `content\|keyword\|attribute\|image\|correction\|embedding\|quality` |
| tokens_cached_in, input_digest? | int / text? | Proposed | from `AgentRunRecord` |

- **Indexes:** `(tenant_id, started_at) INCLUDE (cost_usd)` (tenant kill switch, index-only); `(started_at) INCLUDE (cost_usd)` (global budget via `platform_scope`); `(job_id)`; [Site L6042, L11203] `agent_runs_product_created_idx (product_id, created_at) INCLUDE (cost_usd, tokens_in, tokens_out, duration_ms) WHERE product_id IS NOT NULL`; [Proposed, [100]] `agent_runs_errors_gin USING gin (error_report_json jsonb_path_ops) WHERE error_report_json IS NOT NULL`.
- **Inserts** use `ON CONFLICT (id) DO NOTHING`.
- **Budget reservation [Proposed].** The claim takes `pg_advisory_xact_lock(hashtext('budget:' || tenant_id))`, then checks today's `SUM(agent_runs.cost_usd)` + `SUM(job_runs.cost_reserved_usd)` against the tenant budget. The reservation is a per-kind ceiling (max tokens × price × attempts); the terminal write zeroes it in the transaction that inserts the real rows, and also when the generation failed before any model stage (only the context load and the brand retrieval started; the query embeds write their own `agent_runs`), so a failure that spent nothing never holds budget. [SI10, 2026-11-07] Every terminal path zeroes it too: the wrapper's job deadline (`JOB_TIMEOUT`), a pipeline-raised `TimeoutError`, a pipeline or body exception after a model stage, and a credit or key refusal. The per-claim ceiling is USD 0.02 (about 10x the real cost). A crash before the terminal write keeps the hold until the reaper settles the row. The OpenRouter key's own credit limit is the backstop for the few model calls whose records a timeout loses (decision 19 closed for v1). A `brand_embed` job takes the same two locks before each paid embedding call (a document batch, or the profile's missing set), reserves that call's upper-bound cost (one token per UTF-8 byte at the model's list price) on its attempt, and settles it to zero once the call's `agent_runs` row is written; over the tenant or platform cap the job fails `BUDGET_EXCEEDED` with no call. Both kinds' reservations count in every sum (the claim check, the API pre-check and the kill-switch rollup).

#### `marketplace_accounts` — [Site] [06]/[85]/[90] + BRD §5.2 profile + [Canon 0002] + [Proposed]
Std tenant + `updated_at`; anchor `uq_ma_id_marketplace UNIQUE (id, marketplace)`. Only adapters decrypt, and only inside a call (invariant 6).

| Column | Type | Tag | Notes |
|---|---|---|---|
| marketplace / seller_id / region / scopes | text / text / text / text[] | Site / Canon | `region` is adapter-owned |
| token_enc / kms_key_version | bytea? / text? | Site (`NOT NULL` relaxed, T27) / Canon | per-write AES-256-GCM key wrapped by KMS; AAD = `tenant_id`; both NULL once revoked (crypto-shred); CHECK `status = 'revoked' OR token_enc IS NOT NULL`, and [S7] `ck_ma_revoked_shredded` CHECK `status <> 'revoked' OR (token_enc IS NULL AND kms_key_version IS NULL)` |
| expires_at, last_refresh_at / connected_by_user_id | timestamptz? / uuid | Canon | → m |
| status / status_changed_at / needs_reconnect_since / last_refresh_error_code | text / timestamptz / timestamptz? / text? | Site DEFAULT `'active'` (L5928) + Fix ([132] L11943-11947) | `active\|needs_reconnect\|revoked`; `ma_reconnect`: needs_reconnect ⇔ since set. The adapter refreshes **once** on AUTH_EXPIRED; an auth rejection of the refresh (e.g. `invalid_grant`) → `needs_reconnect` in the transaction that opens a `reconnect_account` task; a transient failure is `marketplace_technical/auto_retry` and doesn't count. Rev 1's `refresh_failures` (3) and `reauth_required` are dropped |
| revoked_at | timestamptz? | Proposed | |
| settings / settings_updated_at / settings_updated_by | jsonb / timestamptz? / uuid? | Site (BRD §5.2 L335-371, L293-297) | NOT NULL DEFAULT `'{}'`, object ≤ 32 KiB; updated_by → m. Shape below |

- **`MarketplaceAccountSettings`** (an `apps/api` Pydantic model in OpenAPI for the FE; not a seam type, the AI never sees accounts): `seller_display_name`; `locations[≤20] {code, name, pincode ^[1-9][0-9]{5}$, is_default}`; `fulfilment {channel merchant|marketplace, handling_days 0..30, procurement_type, shipping_template}`; `listing_permissions {brand_registry {status approved|pending|not_enrolled|unknown, brand_names, proof_storage_keys, source seller|marketplace, checked_at}, category_approvals[{category, product_type?, status approved|pending|denied|not_required|unknown, source, checked_at}]}`; `identifier_status {policy gtin|exempt|mixed|unknown, exemption_ref, exempt_categories}` (the approved GTIN exemption, T39); `commercial_defaults {default_hsn, gst_rate_pct numeric 0..100, default_handling_days}`. No GST slab list: the site gives none (L329-331, L1910 "seller-provided/verified"), and rev 2's `0|5|12|18|28` looks out of date after India's September 2025 GST rationalisation (verify against an official source). Plausibility is a Rules Engine check, not a CHECK, matching `products.tax_rate`.
- **Trust (T57):** each section records `source` and `checked_at`; v1 stores seller declarations, adapters overwrite with marketplace-verified values where an API exists. `commercial_defaults` only ever becomes a **suggestion** in a human task; MRP, HSN and tax rate are never filled from account defaults (critical, seller-declared; T37).
- **No secrets in settings** (a test rejects keys ending `token|secret|password|key`). Owner-only `PATCH /api/v1/marketplaces/{marketplace}/settings`, audited. A marketplace permission denial sets the approval `denied` and opens a `permission_decision` task. `conditional_required` rules read `account.*` through the validation context.
- **Index:** `UNIQUE (tenant_id, marketplace) WHERE status <> 'revoked'`: one live account per brand per marketplace; and global `uq_marketplace_accounts_marketplace_seller_id UNIQUE (marketplace, seller_id) WHERE status <> 'revoked'`, so a v1 seller account connects to exactly one tenant (T31). `seller_id` comes from the OAuth callback, never from the brand, so the global key is no tenant-chosen probe. **`token_enc` stays hidden:** no column grant to the read-only roles, excluded from SQLAdmin and logs.

#### `oauth_states` — [Canon ADR-0004] table required; name and shape [Proposed]
Std tenant; replaces the Redis OAuth state. `state_hash bytea UNIQUE`, `user_id` → m, `marketplace`, `code_verifier text?` (PKCE; NULL for Amazon), `expires_at` (+ `OAUTH_STATE_TTL_SECONDS` = 600). **[S15] Pending rows** (revision `0006_oauth_pending`): `token_enc bytea?`, `kms_key_version text?`, `seller_id text?`, `region text?`, `scopes text[]?`, `token_expires_at timestamptz?`, all NULL on a state row; the callback writes a pending row (the sha256 of a fresh opaque handle in `state_hash`, the sealed token pair) for the confirm. CHECKs: `ck_oauth_states_pending_complete` (`token_enc`, `kms_key_version` and `seller_id` NULL together), `ck_oauth_states_pending_no_verifier` (a pending row has no verifier), `ck_oauth_states_pending_bounds` (`octet_length(token_enc) <= 16384`, `seller_id ~ '^[A-Za-z0-9]{1,64}$'`, key version ≤ 512, region ≤ 32, ≤ 64 scopes). The read-only roles get no grant on the new columns. **Consumed once:** a state row by the callback, `DELETE … WHERE state_hash=:h AND marketplace=:m AND token_enc IS NULL AND expires_at > now() RETURNING tenant_id, user_id, marketplace, code_verifier`; a pending row by the confirm under the tenant policy, `DELETE … WHERE tenant_id=:t AND state_hash=:h AND user_id=:u AND token_enc IS NOT NULL AND expires_at > now() RETURNING …`. **RLS:** a SELECT branch and a DELETE branch, both `USING (state_hash = app_token_hash() AND token_enc IS NULL)`, so the public path never sees or deletes a pending row (`oauth_states_hash_select`, `oauth_states_hash_delete`; no UPDATE or INSERT branch), because the callback (`GET /api/v1/marketplaces/{marketplace}/callback`) carries no JWT; the tenant comes from the row (`docs/RULES.md` §3; named invariant-5 exception, §11.2 row 19).

#### `performance` — [Site] [06]/[96]/[101] + [Canon 0002] + [Proposed]
Std tenant + `updated_at`. Site: `listing_id`, `date date`, `impressions`, `clicks`, `orders`, `returns` (int NOT NULL DEFAULT 0), [96] `marketplace`, `ranking_position int?`. **[Proposed; the index is Site L11205]** `performance_listing_date_key UNIQUE (listing_id, date)` replaces the Canon `UNIQUE (listing_id, marketplace, date)` (a listing has one marketplace, so uniqueness is unchanged, and the index serves the site's "listing_id + date" time-series path; the site asks only for the index, the uniqueness is ours); upserts `ON CONFLICT (listing_id, date)`; FK → l/mkt, and [S7] `(tenant_id, listing_id)` → listings, so a row can't name another tenant's listing (→ l/mkt alone does not check the tenant). Under the family grain (T45) a row is **family-level**: per-SKU numbers (ranking and sessions are per child ASIN/FSN) need an additive nullable `listing_item_id` with `UNIQUE NULLS NOT DISTINCT (listing_id, listing_item_id, date)` when T14 brings performance in. Proposed: `revenue numeric(14,2)`, `currency` (DEFAULT `'INR'`), `metrics jsonb`. Whether v1 fills it: T14; report sources: open decision 16.

#### `ai_credit_state` — [SI10, 0021; Tech Lead 2026-11-07] one platform row, app-written
The AI provider pause and the last OpenRouter `/key` check. One row (`id smallint PRIMARY KEY CHECK (id = 1)`, seeded by the migration): `paused_reason text NULL` CHECK IN (`credit_exhausted`, `key_invalid`), `paused_at timestamptz NULL` (CHECK: set together with the reason), `limit_usd`, `usage_usd`, `remaining_usd numeric(12,6) NULL` (NULL when never checked or the key is unlimited), `checked_at`, `resumed_at timestamptz NULL`, `resumed_by_user_id uuid NULL` FK `users` ON DELETE SET NULL, `updated_at` (`set_updated_at`). No tenant data.
- **Departure from the platform-table rule (§4, "SELECT-only for the app roles"; SI10 decision 19).** The worker pauses AI on a refused model call, so app_rw holds SELECT and column UPDATE (never INSERT, DELETE or TRUNCATE). RLS is ENABLE + FORCE: `acs_read` and `acs_write` for app_rw (USING true), `t_platform` for app_ro and app_platform_ro, `t_migrator`.
- **The clear is guarded in the database.** `ai_credit_state_guard` (BEFORE UPDATE) raises GRD01 when an update clears or changes a set `paused_reason` or changes `resumed_*`, unless the session is migrator, a superuser or a platform admin (`app_is_platform_admin()`), and an admin's `resumed_by_user_id` must be `app_user_id()`. The worker's automatic clear is the SECURITY DEFINER `app_ai_credit_auto_clear(new_remaining)` (owner migrator): `key_invalid` clears on any successful check; `credit_exhausted` clears only when `new_remaining` >= 0.50 and rose above the stored value (an unlimited key needs staff Resume). It runs before the check is recorded, in one transaction.

#### `rate_limit_counters` — [Canon ADR-0005] UNLOGGED; name and shape [Proposed]
Counters only, so no `tenant_id` and no RLS. PK `(bucket_key, window_start)` plus `n int`; bucket `t:<tenant_id>`, `ip:<sha256>` or `login:<sha256>`. **Tenant bucket after the probe (audit AUTH-2, TENANCY-2):** `t:<tenant_id>` is counted only once the per-request membership probe passes; a verified access token whose probe fails (a deactivated member, a suspended tenant) is counted in `u:<tenant_id>:<user_id>` at the same 120/min instead, so a removed member's refused requests throttle only that member. **[S23] Alert dedupe:** buckets `alert:<kind>:<key>` (window = the alert's dedupe window), `alert:job_dead_lettered:cap:<job_kind>` (15-minute storm cap, 20 events) and `alert:job_dead_lettered:summary:<job_kind>`; kept 25 h by the prune (limiter rows still 5 min). **[S23] Analytics in-flight cap:** bucket `an:<tenant_id>` on the minute window, cap 2 (counted up on entry, back down on exit, never below 0; a request straddling a minute releases its own row). **[S20] Outbound marketplace calls** share the table: bucket `mkt:<marketplace>:<account_id>:<operation>` with 1-second windows (`app/workers/outbound_limiter.py`, the adapter's limiter port; rates are an adapter constant, 1 call/s per Listings Items operation until DW1 reads the published quotas). An increment over the rate sleeps to the next window and tries again, at most 30 times, then `RATE_LIMITED`. Calls within one adapter session are sequential, so the in-flight bound per account and operation is rate × the longest call (at most 10 at 1/s with the client's 10 s read timeout). `INSERT … ON CONFLICT DO UPDATE SET n = n + 1 RETURNING n` enforces per-minute limits of 120 per tenant, 60 per IP and 5 per login. **Outside the business transaction [Proposed]:** the increment autocommits before the business transaction begins; inside it, the row lock on `t:<tenant_id>` would serialize a tenant's requests (a 200-item approve) until COMMIT. Test: two concurrent requests for one tenant, one held open, don't block each other. UNLOGGED empties after a crash (fine for counters); rows older than 5 minutes are deleted every minute (§9).

**Ops notes.**
- **Claim is a compare-and-set:** `UPDATE job_runs SET status='running', attempt=attempt+1, started_at=now(), lease_expires_at=…, cost_reserved_usd=… WHERE id=:id AND status='queued' AND attempt < max_attempts RETURNING …`. 0 rows = duplicate or stale delivery: drop it. Recovering a stuck `running` row is the reaper's job alone.
- **Reaper [Proposed; ADR-0004 spike criterion 8].** A lease reaper (not the removed commit-gap sweeper), a periodic task every minute: reads `WHERE status='running' AND lease_expires_at < now()` through `platform_scope`; then per tenant, one transaction per job: attempts left → `queued`, lease cleared, re-deferred (new `queue_job_id`); exhausted → `dead_letter` + `JOB_TIMEOUT`, and the listing moves `generating → failed/generation_failed` or `publishing → failed/publish_failed` (event `submission_failed`), **leaving any `pending` submission unresolved** so the retry must read before retry. procrastinate's own stalled-job retry is off, or above the longest lease (1,860 s). Spike and CI test: `kill -9` during generate and during publish. **[Audit JOBS-2/JOBS-4, built]** Each pass then reconciles the queue with `job_runs`: a `doing` `procrastinate_jobs` entry whose row ended over 60 s earlier (or is gone) lost its `finish_job` and is retired (`failed`), so it never holds a kind's lock (`image_compliance`); a `queued` row whose entry is `doing` with no worker, or for longer than the kind's lease, is re-deferred; a `queued` row whose entry is final or gone (past `INFRA_RETRY_CAP`) is taken (`queued → running`, no attempt counted) and dead-lettered (`running → dead_letter`) with `INTERNAL_ERROR` in one transaction, or `cancelled` for a stopped tenant. **[B19, built]** Last, every tenant holding a waiting generation (`queued`, `queue_job_id` NULL) has its free slots filled, oldest first, under its generate lock (`generation_backlog.promote_tenant`). The `doing` entries are read on an `app_rw` engine connection (the queue tables have no tenant and `app_platform_ro` no grant on them); the rows through `platform_scope`, then per tenant.
- **Retries:** a retryable failure with attempts left → `queued`, redelivered after backoff (ADR-0004 §6). **Timeouts:** `asyncio.timeout` → `failed` + `JOB_TIMEOUT` [Canon ADR-0004]. **Requeue** always inserts a new row [Canon], copying `created_by`.
- **Idempotency:** HTTP keys, `job_runs.idempotency_key`, and the per-submission marketplace key (attempt + payload hash, so a corrected resubmission never shares a key with the failed one).
- **Cross-tenant scans** read via `platform_scope`, then act per tenant; the rollup module joins the import-linter allowlist [Fix KI-B].

### 5.5 Brand voice vectors

**Plain English.** Brands upload voice guides, glossaries and compliance documents. We split them into one chunk per meaningful unit (a rule, a glossary pair, a paragraph or bullet; at most ~200 words, T90) and store each chunk's 1,536-number "meaning fingerprint" in the same Postgres. At generation time the AI receives the 8 most relevant snippets; it never queries the table.

```mermaid
erDiagram
  tenants ||--o{ brand_documents : "uploads"
  tenant_memberships ||--o{ brand_documents : "created_by"
  brand_documents |o..o{ brand_chunks : "chunked into - polymorphic source_id, no FK"
  job_runs |o..o{ brand_documents : "embed job - soft ref, no FK"
  brand_documents {
    text status "uploaded processing ready failed"
  }
  brand_chunks {
    text type "Site - tone_rule glossary compliance example"
    vector embedding "1536 dims - HNSW cosine"
    bool is_active
    timestamptz updated_at "Site - was missing"
  }
```

#### `brand_documents` — [Canon 0002] + [Proposed, follows ADR-0006] FK + [Proposed]
Std tenant + `updated_at`. [Canon] `filename`, `storage_key` (built in S7 in place of the Canon `gcs_uri`, open decision 13: an object key with the `images` rule, the S6 key-shape CHECK and `UNIQUE (tenant_id, storage_key)`; the tenant prefix waits on T109), `status` (Proposed `uploaded|processing|ready|failed`), `job_id?` (soft reference), `chunk_count`, `created_by` → m. [Proposed] `content_type`, `bytes` (≤ 10 MiB), `content_hash` with `UNIQUE (tenant_id, content_hash) WHERE deleted_at IS NULL`, `error_report_json?` (required when `failed`), `deleted_at?`.

#### `brand_chunks` — [Site] [06]/[85]/[98] + [Canon 0002 + 0002b] + [Proposed]
**Std tenant + `updated_at`** [Site L5903; rev 1 lacked it] with the `set_updated_at` trigger (the row changes when `is_active` flips on a re-chunk). Maps 1:1 to `BrandChunkDTO`. The site's `brand_id` is `tenant_id` (T58).

| Column | Type | Tag | Notes |
|---|---|---|---|
| type / text | text | Site | `CONSTRAINT ck_brand_chunks_type CHECK (type IN ('tone_rule','glossary','compliance','example'))` ([06], [85], [98] agree); text ~200 words, untrusted |
| embedding / embedding_model / content_hash | vector(1536) / text / text | Site / Canon | embedding **NOT NULL** (a chunk without one can't be retrieved); text-embedding-3-small ([84] L10861), cosine; every query filters on the model |
| source_type / source_id | text / uuid | Canon | Proposed `brand_document\|brand_profile\|listing_version`; `brand_profile` = glossary chunks derived from `tenants.glossary`; polymorphic, no FK |
| chunk_index / token_count / is_active | int / int? / boolean | Canon | a re-chunk deactivates the old rows first |

- **Indexes [Site L6039 + Canon 0002b].** `brand_chunks_embedding_idx` HNSW `vector_cosine_ops` (m=16, ef_construction=64, built in AUTOCOMMIT); `(tenant_id, type) WHERE is_active`; [Proposed] `UNIQUE (tenant_id, source_type, source_id, chunk_index, embedding_model) WHERE is_active`.
- **Search in year 1 [Proposed, T66]: exact, not HNSW.** One global HNSW index serves small tenants badly: ~20 chunks of a type among ~60k rows is ~0.03% selective, so the iterative scan hits `hnsw.max_scan_tuples` (20,000) and returns fewer than 8 hits, sometimes 0; a prepared statement's generic plan can also pin the HNSW path for every tenant. So the query filters first, then sorts a few thousand rows exactly:
  ```sql
  WITH c AS MATERIALIZED (
    SELECT id, text, embedding FROM brand_chunks
    WHERE tenant_id = :t AND is_active AND embedding_model = :m AND type = :ty)
  SELECT id, text, embedding <=> :q AS distance FROM c ORDER BY distance LIMIT 8;
  ```
- **HNSW stays** for when a tenant passes ~20k chunks: `hnsw.ef_search = 64`, `hnsw.iterative_scan = 'relaxed_order'`, a higher `hnsw.max_scan_tuples`, and an outer re-sort (relaxed order can return rows out of order). BUILD-SEQUENCE S7's done-when ("EXPLAIN shows HNSW") must test both paths.
- **Recall test [Proposed, CI].** A tiny tenant beside a large one gets `min(8, its chunk count)` hits. **Cap** `example` chunks at about 200 per tenant and category.

### 5.6 Product facts & compliance

**Plain English.** Every product fact records **who said it, how sure we are and what proves it** (BRD §11, L933-941). The **Golden Rule** (L763-765): the AI never invents fabric composition, measurements, certifications, care, origin, tax or other factual attributes. So a **dictionary** marks each attribute critical or not, the database **refuses an AI-sourced value for a critical fact**, and the Rules Engine reports critical facts that are missing or unconfirmed. Legal Metrology data (L1430-1508) lives in typed columns and a party address book. The AI sees a **prompt-safe projection** with no contact data; adapters get everything the marketplace must display.

**Fact envelope [Proposed contract; the record is Site L867-871].** The BRD "Product Attribute" record (name, value, normalized value, source, confidence, evidence, last updated), stored as JSON paths (L829 leaves storage to us): `{value, normalized, unit?, source, confidence?, normalized_by?, evidence_ref?, evidence_snapshot?, captured_via, agent_run_id?, confirmed_by?, confirmed_at?, updated_at}`.

| Field | Rule |
|---|---|
| source | `seller\|document\|pim\|marketplace\|derived\|ai` (the §11.1 trust order, T33) |
| captured_via / normalized_by | `form\|import\|api\|agent\|human_task\|system` / `vocabulary\|rule\|ai\|human` |
| confidence | 0..1; required when source is `derived`/`ai` or `normalized_by = 'ai'` |
| evidence_ref | `^[a-z_]{2,32}:[A-Za-z0-9._:-]{1,128}(#…)?$`, kinds `image, import_row, human_task, listing, agent_run, rule, brand_profile`; required unless source = seller. No `url` kind: URL intake is deferred (SSRF); no non-image document kind in v1 (T70) |
| evidence_snapshot | [Proposed, rev 3] object ≤ 2 KiB, **required when the ref's kind is prunable** (`import_row` 90 days, `human_task` and `agent_run` 13 months, §9): `import_row` → `{import_id, row_number, header, cell}`; `human_task` → `{question, answer}`; `agent_run` → `{agent_name, model_used, prompt_version, started_at}`. Written once, with the fact. The ref may then dangle after pruning, but the proof stays with the fact for the life of the product (L867-871, L2216 "critical facts should have confidence/evidence"). An answer to a party key snapshots the party id, never contact values |
| agent_run_id | required when `captured_via = 'agent'` (links invariant 7) |
| confirmed_by, confirmed_at | set together |

- **Contract:** new module `mkos_schemas/facts.py` (a Canon module-layout row): `Fact`, `FactSource`, `CapturedVia`, `NormalizedBy`, `FactLevel` (`brand|style|colour|variant|standalone`), `FactValue` (scalar, `list[str]`, flat dict or list of flat dicts).
- **SQL twin** `fact_map_valid(m jsonb, require_value boolean)`, IMMUTABLE PARALLEL SAFE: an object ≤ 128 KiB; keys `^[a-z][a-z0-9_]{1,63}$`; each value an object passing the rules above (`require_value` ⇒ `value` or `normalized` present; a prunable evidence kind ⇒ `evidence_snapshot` present), in one ordered CASE so every cast is guarded; a `BEGIN ATOMIC` body with schema-qualified references (§4). A Hypothesis golden test proves Pydantic and SQL accept and reject the same documents. **A rule change = a new function name + `ADD CONSTRAINT … NOT VALID` + `VALIDATE`**, because CHECKs aren't re-run when a function is replaced (§8.3).
- **Seller text in facts is still untrusted prompt data:** provenance says who asserted a fact, not that it is safe to follow.

**Where facts live.**
- **`products.attributes`** [Site column; meaning Proposed]: `jsonb NOT NULL DEFAULT '{}' CHECK (fact_map_valid(attributes, true))`, one Fact per dictionary key with `storage='attributes'`. The API measures the built map as PostgreSQL prints it (`product_facts.jsonb_text_bytes`) and refuses one over 128 KiB with 422 `VALIDATION_FAILED` on `attributes` before the insert, so a schema-valid body of multi-byte values never reaches the CHECK as a 500 (audit DB-1). Rev 1 called it "raw source, untrusted"; raw input now stays in `import_rows.raw_row`. A separate attribute table was rejected: it would duplicate the site's column and need a polymorphic owner.
- **`provenance`** on `products` and `brand_profiles` [Proposed]: `jsonb NOT NULL DEFAULT '{}' CHECK (fact_map_valid(provenance, false))`, one Fact per typed column (key = dictionary key, e.g. `mrp`, `manufacturer`), without `normalized` (the column holds it); `provenance.<key>.value` keeps raw seller input when it differs (`Made in India` vs `IN`).
- **`product_colourways.attributes`**: colour-level facts (§5.2).
- **`products.photo_rejections` [SI9 B5, 0020].** `jsonb NOT NULL DEFAULT '{}'`, `{V1 photo key: the rejected value}` (CHECK `photo_rejections_valid()`: an object, the 9 SI3 keys, string values of 1-40). A reject (`attributes {key: null}` on an unconfirmed photo value) records the value; a seller value or a confirmation for the key clears it. Never part of `ProductFacts` or the facts digest; the photo screen drops a read equal to it (`rejected_before`), and the Rules re-check flags a listing that still uses it (`FACT_MISMATCH`).
- **Write rule (inv. 10) [Proposed].** The FactWriter merges server-side, per key: `SET attributes = attributes || jsonb_build_object(:key, :fact)` or `SET <col> = :v, provenance = provenance || …`, never a whole-map rewrite from Python, so two task answers on one product can't lose each other's keys. A re-run with the same value, normalized value and source is a no-op that doesn't bump `updated_at`. No GIN index in v1.

#### `products` fact columns — [Site] BRD §6/§18 (L1430-1530, L1862-1946) + [Proposed] constraints; 0001

| Group | Columns (nullable) | Constraints |
|---|---|---|
| Commercial [Site]; `currency` [Proposed] | `mrp`, `selling_price` numeric(12,2); `currency` text NOT NULL DEFAULT `'INR'` (no site line defines it; INR is implied by L1476 "MRP inclusive of taxes"); `tax_rate` numeric(5,2); `hsn_code` text | > 0; `ck_price_le_mrp` on the row (a child vs the style's MRP is the Commercial gate); `currency = 'INR'` in v1; tax 0..100 (GST %, seller-given); HSN `^([0-9]{4}\|[0-9]{6}\|[0-9]{8})$`. Rev 1's `price` → `selling_price` (one per variant for all marketplaces, T37) |
| Compliance [Site] | `country_of_origin`, `generic_name`, `net_quantity` numeric(10,3), `net_quantity_unit` | ISO alpha-2; 1..100; > 0; unit `N\|U\|pair\|set\|g\|kg\|m\|cm`, both or neither |
| Parties [Site L1508; FK shape Proposed] | `manufacturer_party_id`, `marketer_party_id`, `packer_party_id`, `importer_party_id`, `consumer_care_party_id` uuid | each → business_parties ON DELETE RESTRICT; override the brand default |
| Identifier [Site L453-459] | `identifier_type` (`gtin\|ean\|upc`), `identifier_value`, `identifier_status` (`provided\|exempt\|not_applicable`) | replaces rev 1's `gtin`; below |
| Dimensions [Site L785-799] | `package_length_cm`, `package_breadth_cm`, `package_height_cm` numeric(7,2); `package_weight_g`, `product_weight_g` int | > 0; the three dims all-or-none; `product_weight_g` replaces `weight_grams` (the BRD separates product and package weight, L791) |

- **Levels:** any of these may sit on a style, variant or standalone row; the resolver takes variant → colourway → style → brand default. MRP per colour sits on each variant row (the template has one row per SKU).
- **Brand and audience (SI8):** `brand_name` and `gender` are style-owned (`ck_products_style_owned`). `ProductFacts.identity.brand_name` resolves own → style → the first non-blank `brand_profiles.brand_names` entry → the stripped `tenants.name`, so the approval `facts_digest` pins the effective brand; `ProductOut.brand_name_inherited` is computed in the read model, never stored. The Amazon adapter sends `brand` on every item and maps `gender` to `target_gender`, `department` and `age_range_description` for apparel.
- **`ck_products_typed_facts_sourced` [Site L2216 "every field should have a source"]:** `provenance ? 'title'` and `? 'category'`, and for every non-null typed fact the matching key (the same pairs `attribute_columns` holds, checked by a CI test): `mrp`, `selling_price`, `tax_rate`, `hsn_code`, `country_of_origin`, `generic_name`, `net_quantity`, `identifier` (on `identifier_status`), `package_dimensions` (on `package_length_cm`), `package_weight`, `product_weight`, the five party keys, `brand_name`, `sub_category`, `product_type`, `gender`.
- **Identifier [Proposed].** `gtin_valid(v text)` (SQL, IMMUTABLE): GS1 check digit over GTIN-8/12/13/14, left-padded to 14, with a CASE guard before the cast. CHECKs: a value is valid; type and value both or neither; value ⇒ status `provided`; `provided` ⇒ value; a style row carries no identifier (like an Amazon parent). `products_identifier_uq UNIQUE (tenant_id, lpad(identifier_value, 14, '0')) WHERE identifier_value IS NOT NULL AND deleted_at IS NULL`, so EAN-13 and GTIN-14 spellings can't name two SKUs. The approved exemption (brand × category) is `marketplace_accounts.settings.identifier_status`; a rule checks `exempt` against it (T39).

#### `brand_profiles` — [Site] BRD §5.1 (L245-333) + Brand record (L837-839) + [Proposed] shape; 0001
1:1 with tenants: **`tenant_id uuid PRIMARY KEY REFERENCES tenants(id)` (NO ACTION)**, inserted with the tenant by `app.cli create-tenant`; `created_at`, `updated_at`. The BRD "Brand" record = tenants + brand_profiles + business_parties (T31). [88]'s "extends tenant" (L11019) covers the voice fields, which stay on `tenants`; it is not the basis of this table.

| Column | Type | Notes |
|---|---|---|
| brand_names | text[] NOT NULL DEFAULT `'{}'` | BRD "Brand name(s)" (L263): consumer brands sharing one voice; ≤ 20, no NULLs |
| brand_owner_type | text? | `brand_owner\|manufacturer\|reseller\|distributor\|trader` |
| website_url / brand_description / logo_storage_key | text? | `^https?://…` ≤ 2000 / ≤ 2000 / object key under the tenant prefix, never a URL |
| legal_entity_party_id | uuid? | legal name, registered address and GSTIN live on this party (roles contain `seller`) |
| default_manufacturer_party_id, default_marketer_party_id, default_packer_party_id, default_importer_party_id, consumer_care_party_id | uuid? | Legal Metrology defaults; all six party columns → business_parties RESTRICT (MATCH SIMPLE) |
| default_country_of_origin | text? | ISO alpha-2; inherited only under T35 |
| content_locale | text NOT NULL DEFAULT `'en-IN'` | `^[a-z]{2,3}-[A-Z]{2}$` (G15, L2245-2247) → `GenerationContext.locale` |
| provenance / onboarding_completed_at | jsonb / timestamptz? | one Fact per typed column |

- **Why a 1:1 table, not more tenant columns:** `tenants` already has lifecycle columns behind a column grant and SECURITY DEFINER functions (§5.1); PK = tenant_id keeps every read tenant-keyed. Voice stays on `tenants`, as the plan DDL has it (L5874-5881).
- The BRD §5.2 account items (seller display name, locations, shipping, permissions, brand registry, GTIN exemption, commercial conventions) are `marketplace_accounts.settings` (§5.4).
- **Privileges:** SELECT, INSERT, UPDATE (owner/admin in the API); no DELETE. **RLS:** the standard template (tenant_id is the PK). API: `GET`/`PUT /api/v1/brand-profile` (singleton for the JWT `tid`; Day-15 brand-profile API, L5068-5075). **[SI1] Built** as `GET` and `PATCH /api/v1/brand-profile` (`PATCH`, not `PUT`: the edge method allow-lists refuse PUT, and the body has merge semantics), ETag + `If-Match`, v1 body `{default_manufacturer}` only; the row is created on the first write.

#### `business_parties` — [Site] Legal Metrology parties (L299-321, L1508, L1606-1614, L1878-1890) + [Proposed] shape; 0001
A tenant address book: many products share one manufacturer, and one legal entity can be seller + manufacturer + marketer. Std tenant + `updated_at`; anchor `UNIQUE (tenant_id, id)`.

| Column | Type | Notes |
|---|---|---|
| roles | text[] | 1..6 of `seller\|manufacturer\|marketer\|packer\|importer\|consumer_care` |
| legal_name | text? | 1..300; **NULL only for a consumer-care-only contact** (`bp_named CHECK (legal_name IS NOT NULL OR (roles = '{consumer_care}' AND (email IS NOT NULL OR phone IS NOT NULL)))`): the BRD template gives only `consumer_care_email`/`_phone` (L1878-1890), and a made-up name would be a fabricated compliance fact (L765) |
| address_line1, address_line2, city, state_code, postal_code, country_code | text? | ≤ 300 / ≤ 300 / ≤ 100; state `^[A-Z]{2}$`; country NOT NULL DEFAULT `'IN'`; an Indian postcode is `^[1-9][0-9]{5}$`. An imported single-cell address stays whole in `address_line1` (§5.4) |
| email / phone / gstin | text? | ≤ 254 + pattern; `^[+]?[0-9][0-9 -]{5,19}$`; the 15-char GSTIN pattern |
| source / evidence_ref | text / text? | `seller\|document\|pim\|marketplace`, never derived or ai (L765, L941); evidence required unless seller, and only non-prunable kinds (`image`, `brand_profile`) |
| dedupe_key | text GENERATED STORED **NOT NULL** | named party: `lower(btrim(legal_name)) \|\| '\|' \|\| coalesce(lower(regexp_replace(address_line1, '\s+', ' ', 'g')), '') \|\| '\|' \|\| coalesce(postal_code, '') \|\| '\|' \|\| country_code`; nameless consumer-care contact: `'cc\|' \|\| coalesce(lower(email), '') \|\| '\|' \|\| coalesce(regexp_replace(phone, '[^0-9]', '', 'g'), '')`. Every nullable part is wrapped in `coalesce` (a bare `\|\|` with a NULL gives a NULL key, which the unique index ignores, so each import row would add a duplicate); `concat_ws`/`format` can't be used because they are STABLE, not IMMUTABLE. `bp_dedupe_uq UNIQUE (tenant_id, dedupe_key) WHERE deleted_at IS NULL` = the import's match-or-create |
| deleted_at | timestamptz? | soft delete only |

- A `consumer_care` party needs email or phone (CHECK). A missing address on a manufacturer, packer or importer is a Compliance-gate error, not a CHECK: imports arrive partially. CI test: two import rows with the same `legal_name` and no address produce one party.
- **Privileges:** SELECT, INSERT, UPDATE; no DELETE (only the purge). The five `*_party_id` FK columns on `products` and the six on `brand_profiles` have no index: only the purge deletes parties, and the purge CI test measures it. **Personal data:** `app_ro`/`app_platform_ro` get no grant on `email`, `phone`, `address_line1/2`, `postal_code`, `gstin`, nor on `dedupe_key`, which is built from them [S6] (a sole proprietor's contact data is personal data under the DPDP Act, and a GSTIN embeds the holder's PAN). Never in an LLM prompt; adapters do send them, because Legal Metrology requires them on the marketplace (L1508). API: `/api/v1/business-parties` list/create/update/soft-delete.

#### `attribute_definitions` — [Proposed] platform dictionary; 0003
The canonical key names are part of the shared contract (FE forms, AI prompts, rules, adapters), key names per T32. Source file `packages/schemas/src/mkos_schemas/data/attribute_dictionary.json`, loaded by the migrator `app.cli dictionary sync` (idempotent; CI runs it after the downgrade/upgrade cycle and before pytest, and the deploy job runs it after every `upgrade`, §8.2). No tenant_id, no RLS; SELECT-only for app roles; a guard bumps `revision` on UPDATE; no DELETE (disable instead). **[S10]** The guard takes a new `revision` only when the row minus `revision` changed, so a no-op `dictionary sync` upsert keeps `rules_version`; the same guard runs on `category_attributes`.

| Column | Type | Notes |
|---|---|---|
| key | text PK | `^[a-z][a-z0-9_]{1,63}$` |
| section | text | `identity\|classification\|attributes\|care\|compliance\|commercial\|dimensions` (BRD §6) |
| storage | text | `column\|attributes`; a `column` key has ≥ 1 row in `attribute_columns` (below; checked by the loader and a CI test). Rev 2's single `column_name` couldn't hold multi-column facts or the same fact under two column names |
| owner_levels | text[] | ≥ 1 of brand, style, colour, variant, standalone |
| value_type / unit / vocabulary | text / text? / text[]? | `text\|text_list\|enum\|enum_list\|number\|integer\|boolean\|money\|measure\|composition\|object\|party`; vocabulary = allowed normalized values or object keys |
| input_aliases | text[] | import headers and API keys, e.g. `material` → `fabric_type` |
| is_critical / allowed_sources / min_confidence / confirm_agent_captures | bool / text[] / numeric(3,2)? / bool | `ck_ad_critical_never_ai` (critical ⇒ `ai` not allowed); `ck_ad_critical_confirms` (critical ⇒ an agent-captured value needs human confirmation) |
| brd_ref / enabled / revision | text? / bool / int | revision `nextval('rules_revision_seq')`, so a criticality change moves `rules_version` |

**Seed v1** (from BRD §6.1-6.3, §9, §18, §20; the critical set is the T34 default):
- **Column-backed:** `title`, `brand_name`, `style_number`, `stock_ref` (identity, never ai); `category`, `sub_category`, `product_type`, `gender` (all sources, min 0.80); critical: `mrp`, `selling_price`, `tax_rate`, `hsn_code` (seller/document/pim, + marketplace for prices), `country_of_origin` (never derived, L1462; levels include brand), `generic_name` and `net_quantity` (derived allowed), `identifier`, `package_dimensions`, `package_weight`, `product_weight`, and the party keys `manufacturer`, `marketer`, `packer`, `importer`, `consumer_care` (levels include brand).
- **Column-backed, brand level only** (the `brand_profiles` typed columns, so a brand-profile write never raises `PRV02`): `brand_names`, `brand_owner_type`, `website_url`, `brand_description`, `logo`, `legal_entity`, `content_locale` (seller only, not critical).
- **Attributes-backed, critical:** `size`, `size_measurements` (object: chest/waist/hip/length/shoulder/sleeve/inseam in cm, basis; **[SI1]** on a style or standalone row the size chart table `{unit: cm\|in, basis: garment\|body, rows: [{size, <measure>...}]}`, 1..40 rows, a Fact with only `normalized`), `fabric_type` (alias `material`), `fiber_composition` (`[{fibre, percent}]`, summing to 100 by rule), `lining` (`{lined, material}`), `gsm`, `wash_care`, `iron_care`, `certifications` and `performance_claims` (seller/document only; the evidence backs [62] "no organic without GOTS"), `set_composition`, `number_of_pieces`, `product_dimensions`.
- **Attributes-backed, not critical** (ai allowed, min 0.70): `color`, `secondary_color` (colour level), `size_system` (derived allowed), `body_type`, `age_group`, `construction`, `weave_finish`, `transparency`, `stretch`, `fit`, `pattern`, `silhouette`, `neckline`, `collar_type`, `sleeve_type`, `sleeve_length`, `cuff_type`, `garment_length`, `rise`, `waist_style`, `leg_style`, `closure`, `pocket_type` (`{present, type, count}`), `hem`, `placket`, `print_type`, `embroidery`, `occasion`, `season`, `kurta_type`, `dress_type`, `side_slits`, `wash`, `distressed`, `pleat`, `insulation`, `hood`, `fleece`.

#### `attribute_columns` — [Proposed] platform-global map from typed columns to dictionary keys; 0003
PK `(table_name, column_name)`; `attribute_key` → attribute_definitions RESTRICT; `table_name IN ('products','brand_profiles')`. Written by the migrator's `app.cli dictionary sync` from the same JSON file; read by `facts_guard` (steps 3-4) and the loader. Seed examples: `products.mrp → mrp`; `products.package_length_cm`, `package_breadth_cm`, `package_height_cm → package_dimensions`; `products.identifier_type`, `identifier_value`, `identifier_status → identifier`; `products.net_quantity`, `net_quantity_unit → net_quantity`; `products.manufacturer_party_id` and `brand_profiles.default_manufacturer_party_id → manufacturer`; `products.country_of_origin` and `brand_profiles.default_country_of_origin → country_of_origin`; `brand_profiles.brand_names → brand_names`. **CI test:** every typed fact column on `products` and `brand_profiles` maps to exactly one key, and the pairs agree with `ck_products_typed_facts_sourced`.

#### `category_attributes` — [Proposed] platform-global; 0003
PK `(category, attribute_key)`; `attribute_key` → attribute_definitions RESTRICT; `relevance core|common|optional`; `critical_override boolean?` CHECK NULL or true (tighten only); `display_order`, `enabled`, `revision` (same sequence). It is BRD §6.3 "common additional fields" per sub-category as data, and L1562 "hide fields that are not relevant to the category" (the FE renders forms from it). Seed: the 12 BRD groups (tshirts, shirts, tops_blouses, dresses, jeans, trousers_pants, shorts, skirts, kurtas, ethnic_sets_coords, jackets_outerwear, sweatshirts_hoodies) plus the launch categories once Q7 names them. Marketplace-side requirements stay in `category_templates`.

#### `facts_guard()` — [Site L941] DB backstop + [Proposed] mechanics; `0007_facts_guard` (S13b; steps 1-3, PRV04/PRV05 open)
BEFORE INSERT OR UPDATE OF `attributes`, `provenance`, `category`, `parent_product_id`, `variation_theme` and every typed fact column, on `products`, `product_colourways` and `brand_profiles`; SECURITY INVOKER, pinned `search_path`. The same pattern as `lv_guard` for invariant 3.
1. **Row level:** brand (`brand_profiles`); colour (colourways, category read from the style `FOR SHARE`); variant, style or standalone (`products`).
2. **Each `attributes` key whose envelope changed** (OLD vs NEW per key; untouched keys are not re-checked): known, `storage='attributes'` and enabled (`PRV02` → 422 UNKNOWN_FACT_KEY); level ∈ `owner_levels` (`PRV03` → 422 FACT_LEVEL_INVALID); source ∈ `allowed_sources`, and never `ai` for a key that is critical or has `critical_override` for the row's category (`PRV01` → 422 FACT_SOURCE_FORBIDDEN).
3. The same for changed `provenance` keys against `storage='column'`.
4. A changed non-null typed column needs a changed `provenance.<key>.updated_at` for the key `attribute_columns` maps it to (`PRV04` → 500, a programming error): a value can't outlive its source.
5. A party used as manufacturer … consumer_care must list that role and be live (`PRV05`).

**Only changed keys are checked**, so a dictionary change can't block unrelated writes: after a key turns critical, a product that still holds an old `ai` value for it can still take a task answer for another key. Existing rows that violate the new dictionary are reported by the Rules Engine's `fact_source` rule and fixed by a backfill, never by the guard (§8.3 lists dictionary narrowing as a two-release change). The Rules Engine stays the arbiter (inv. 2): it reports missing or unconfirmed critical facts (RuleDef `fact_source`), which the DB doesn't block because imports may be partial. The migrator backfill sets a GUC exemption, like the purge. SQLSTATE → ErrorReport source `schema`, retryable false.

#### ProductFacts — the resolved read model [Proposed contract, `mkos_schemas/facts.py`]
- **`ResolvedFact(Fact)`** adds `key`, `inherited_from: FactLevel | None`, `is_critical`. **`ProductFacts`** (`schema_version '1.0.0'`): `product_id`, `sku`, `level standalone|style|variant`, `style_product_id`, `colour_key`, `size_key`, identity and classification, `commercial {mrp, selling_price, currency, tax_rate, hsn_code}` (Decimals as strings on the wire), `identifier {type, value, status}`, `package {…}`, `product_weight_g`, `compliance {country_of_origin, generic_name, net_quantity, unit, manufacturer, marketer, packer, importer, consumer_care: PartyFacts?}`, `attributes`/`provenance: dict[str, ResolvedFact]`, `family: FamilySummary?` (`theme`, colours, `size_run`, cells), `dictionary_version`.
- Built by `ProductFactsRepository.resolve(product_id)` in Python, deterministically (variant → colourway → style → brand default for keys whose levels include brand), with Hypothesis property tests. Source priority vs recovery order: T33.
- **`for_prompt()` → `PromptProductFacts`** drops every `PartyFacts` field except `legal_name` (a nameless consumer-care contact contributes nothing), and drops `gstin` (DPDP data minimization).
- **`facts_digest(ProductFacts)`** = sha256 of the canonical JSON (sorted keys, Decimals as strings, `updated_at` excluded) of the full resolved facts, family and parties included; it pins facts at approval (§5.3). A family context carries only **available** cells, so copy like "Available in S to XL" never lists an unavailable size.
- **Consumers:** (1) `GenerationContext.product` becomes `PromptProductFacts` instead of the untyped dict `{sku, title, attributes, image_ids}` (AI-seam change; the AI team must be told), plus `GenerationContext.locale`; (2) `validate()` receives ProductFacts (G9), so the BRD quality gates (Identity, Classification, Attributes, Variants, Commercial, Compliance; L1388-1428) can run; (3) the adapter publish input gets the full `product_facts` plus the family's children, so Flipkart gets MRP, price, package and HSN and Amazon gets origin and the Legal Metrology parties (L1520-1530). `CanonicalListing` still carries no marketplace fields (inv. 4).
- **`CanonicalListing.attribute_sources: dict[str, AttributeSourceRef {fact_key?, source, inherited_from?}]`** and **`locale: Locale = 'en-IN'`** (additive): the backend fills `attribute_sources` after `merge_outputs` by matching each listing attribute to a resolved fact (none → `{fact_key: null, source: 'ai'}`); the AI never writes it.
- **paths.py** gains `^facts\.[a-z][a-z0-9_]{1,63}$`, `^variants$`, `^variants\[[^\]\s]{1,64}\]$`, `^variants\[…\]\.facts\.<key>$` (addressed by the stable seller SKU, e.g. `variants[FSH-TEE-001-BLK-XL].facts.mrp`) and `brand.<key>`; a task answer targets the same path and re-runs only the affected checks (inv. 10). `enums.Locale = Literal['en-IN']` (widening is MINOR).

**API [Site [104] L11303-11332].** `POST /api/v1/products` keeps the site body `{sku, title, images, attributes: {color: 'navy blue', material: 'organic cotton'}}`: the server wraps each flat value as `Fact{value, source: 'seller', captured_via: 'api'|'form', updated_at}` and resolves keys through `input_aliases` (unknown → 422 UNKNOWN_FACT_KEY). Additive: typed commercial/compliance fields, party ids, and `facts: {key: FactIn}` for explicit envelopes with document evidence (`FactIn` omits `captured_via` and `agent_run_id`, which only the server sets). `PATCH /api/v1/products/{id}/facts` merges per key with `If-Match` on `updated_at`. `ProductOut` adds `facts`, the typed blocks and `family {colourways, cells}`, so the FE can show a source badge per field. `images` stays storage keys or upload ids, not URLs.

```mermaid
flowchart LR
  subgraph WR["Writers - backend only"]
    F["Form or API - flat values wrapped as seller facts"]
    CSV["CSV import - BRD 64 headers"]
    HT["Human task answer"]
    AG["Agent extraction - agent_run_id recorded"]
  end
  FW["FactWriter - per key merge, never a whole map rewrite"]
  F --> FW
  CSV --> FW
  HT --> FW
  AG --> FW
  FW --> CK["CHECK fact_map_valid - envelope shape"]
  CK --> GD["facts_guard - changed keys only: known, level allowed, source allowed, critical never ai"]
  GD --> TB[("products, product_colourways, brand_profiles, business_parties")]
  TB --> RS["ProductFacts resolver - variant then colour then style then brand default"]
  RS --> VA["validate - quality gates incl. fact_source and fact_backed_attribute"]
  RS --> PP["PromptProductFacts - no party contacts, no GSTIN"]
  RS --> AD["Adapter input - full facts incl. Legal Metrology parties"]
  PP --> AI["run_listing_pipeline - no DB session"]
```

**Audit of facts.** Fact writes emit `product.fact_updated` (or `brand_profile.updated`) with only the changed keys' envelopes in `before`/`after`, plus `entity_type`/`entity_id` and the job or human-task id (§5.1 allow-list; BRD L927-931, L2225).

**Seed and E2E fixture: the BRD §21 walkthrough (L2084-2164) [Proposed].** `--profile demo` adds, for one apparel tenant: `brand_profiles` (brand_names `{Acme}`, `brand_owner`, `en-IN`); a legal-entity party with roles `{seller, manufacturer, marketer}` and a separate consumer-care party; the style `FSH-TEE-001` in category **`tshirts`** (the seeded template for both marketplaces, §5.2) (women, relaxed fit, `size_color`, size_run `{s,m,l,xl}`, 100% cotton and wash care from the seller); one colourway `Jet Black` → black (normalized_by vocabulary); four available cells with children `FSH-TEE-001-BLK-S/M/L/XL`, each with mrp, selling_price, hsn_code, tax_rate and size_measurements; and `lining` deliberately missing, so the "ask one targeted question" step runs. It keeps the three shared isolation SKUs (A§5) and is the automated stand-in for launch gate 9 (ADR-0010, T8).

### 5.7 Issues & human tasks

**Plain English.** Every problem a seller must see is an **issue row** with a class, a plain-language message and a resolution state (BRD Issue record L915-919, L2220); the immutable ErrorReport JSON stays as evidence, so invariant 8 is untouched. When only a human can answer, the system asks **one clear question per missing fact**, whatever the number of variants, marketplaces or issues it affects (L1029-1037). The answer updates the fact and re-runs only what it affects.

```mermaid
erDiagram
  products ||--o{ listings : "one per marketplace"
  listings ||--o{ listing_issues : "has - Site BRD L915"
  listing_versions |o--o{ listing_issues : "first seen on"
  listing_issues |o..o{ listing_issues : "recurrence of - soft ref, Proposed"
  human_tasks |o..o{ listing_issues : "asks about - soft ref, 1 to many"
  listing_items |o--o{ listing_issues : "affected SKU - Proposed"
  product_colourways |o--o{ human_tasks : "colour-level fact"
  products |o--o{ human_tasks : "fact owner"
  marketplace_accounts |o--o{ human_tasks : "account action"
  images |o--o{ human_tasks : "replace image"
  tenant_memberships |o--o{ human_tasks : "answered by"
  tenant_memberships |o--o{ listing_issues : "resolved or dismissed by"
  listing_issues {
    uuid id PK
    uuid listing_id FK "with marketplace"
    uuid listing_item_id FK "affected SKU, optional"
    text source "5 ErrorSource values"
    text field_path "paths.py"
    text error_code "codes.py"
    text error_class "Site - BRD classes"
    text retry_class "Site - spec 123"
    bool auto_fixable "Site"
    text raw_message "Site - exactly as returned"
    text plain_message "Site - plain language"
    text dedupe_key UK "open only"
    text status "open auto_fixed resolved dismissed"
    uuid human_task_id "soft ref, no FK"
  }
  human_tasks {
    uuid id PK
    text kind "Site - BRD L1368-1384"
    uuid product_id FK "NULL for brand paths"
    uuid colourway_id FK "colour-level facts"
    text target_path UK "facts, brand or account path - open only"
    text question "Site"
    text reason "Site - why required"
    jsonb expected_answer "Site - exact expected answer"
    jsonb suggestions "Site - safe suggestions"
    text status "open answered applied cancelled"
    uuid answered_by_user_id FK "answerer"
    text resume_from "Proposed - generate validate publish"
    uuid resume_batch_id FK "Proposed - one job per listing"
  }
  marketplace_accounts {
    uuid id PK
    text status "active needs_reconnect revoked"
  }
  listings {
    uuid id PK
    text marketplace UK "with id - FK target"
  }
  products {
    uuid id PK
  }
  listing_versions {
    uuid id PK
  }
  images {
    uuid id PK
  }
  listing_items {
    uuid id PK
  }
  product_colourways {
    uuid id PK
  }
  tenant_memberships {
    uuid tenant_id UK "unique with user_id - the FK target"
    uuid user_id UK
  }
```

#### `listing_issues` — [Site] BRD Issue + Validation Result "resolution state" (L909-919, L2220, [114]) + [Proposed]; 0002
Std tenant + `updated_at`. Both first-class rows and the JSONB evidence (T50).

| Column | Type | Tag | Notes |
|---|---|---|---|
| listing_id / marketplace | uuid / text | Site | → listings and → l/mkt |
| listing_item_id | uuid? | Site (BRD "identify affected SKU", L1350) + Proposed | `(listing_item_id, listing_id)` → `listing_items (id, listing_id)`; set for adapter items that name a SKU |
| listing_version_id / validation_run_id, last_validation_run_id / job_id | uuid? | Site ("listing/job ID") | version → lv (first seen on: a repeat never moves it. An open row of our own checks, `rules_engine`, `vision_model` or `schema`, still counts for the current version, as each version's check closes what it no longer finds; an adapter row counts on its own version only); run and job ids are soft (runs are pruned at 13 months) |
| source | text | Proposed | `schema\|rules_engine\|vision_model\|amazon_adapter\|flipkart_adapter`; internal `ai_model`/`system` failures are not seller issues (T56) |
| field_path / error_code | text | Site | paths.py path ≤ 192 (`variants[<sku ≤ 64>].facts.<key ≤ 64>` reaches 145) / codes.py member |
| error_class | text | Site (BRD "issue type", L1278-1342) | `missing_data\|invalid_value\|category_mismatch\|variation_error\|media_error\|content_error\|identifier_error\|compliance_error\|account_permission\|marketplace_technical\|unknown` |
| retry_class | text | Site [123] L11752-11774 | `auto_retry\|ai_correct\|user_action\|system_failure` |
| severity / auto_fixable / fix_action | text / bool / text? | Site / Site / Proposed | `li_fix`: auto_fixable ⇔ fix_action; `remap_value\|reformat\|derive_field\|rebuild_variation` (L1067) |
| rule_id / error_map_id | uuid? | Site (the rule) / Proposed | → rules (plain FK: the documented exception, §5.2; the guard requires a platform rule or one with the same `tenant_id`); → marketplace_error_map (FK added in 0003, NOT VALID + VALIDATE) |
| marketplace_code / raw_message | text? | Site L1346 | raw code or ImageIssueCode ≤ 128 / exactly as returned ≤ 4000 |
| message / plain_message / suggestion / value_submitted | text | Site L1065 | ≤ 1000 (value ≤ 600) |
| dedupe_key / occurrences / first_seen_at / last_seen_at | text / int / timestamptz | Proposed | `li_key_prefix`: starts with `source\|field_path\|error_code\|` |
| status / resolution / action_taken | text / text? / text? | Site (status, action taken) / Proposed | `open\|auto_fixed\|resolved\|dismissed`; resolution `deterministic_fix\|ai_correction\|human_answer\|human_edit\|regenerated\|revalidated_clean\|marketplace_cleared\|accepted_warning` |
| resolved_at / resolved_by_user_id | timestamptz? / uuid? | Proposed | → m |
| human_task_id / recurrence_of_id | uuid? | Proposed | **soft references** (indexed, no FK): an open issue lives as long as its listing and a recurrence can be opened a year after the issue it repeats, while closed issues and terminal tasks are pruned at 13 months; a hard NO ACTION FK would make `prune_closed` fail, and SET NULL would UPDATE immutable closed rows (§1, §9) |

- **CHECKs:** open ⇔ no `resolved_at` and no resolution; `auto_fixed` ⇒ `deterministic_fix`; `resolved` ⇒ one of the six fix/clear resolutions; `dismissed` ⇒ `accepted_warning`, `severity='warning'` and a resolver ([44]/[50] "accept warning"); `last_seen_at ≥ first_seen_at`.
- **`listing_issues_guard` [0004]:** status moves only `open → {auto_fixed, resolved, dismissed}`; closed rows and identity columns are immutable; a dismissal reads the resolver's membership `FOR SHARE` and needs an active reviewer or owner; **errors can never be dismissed** (the Rules Engine stays the arbiter); `rule_id` must name a platform rule or a rule with the row's `tenant_id` (the plain-FK exception, §5.2).
- **Indexes:** `li_one_open UNIQUE (listing_id, dedupe_key) WHERE status='open'` (the sync's ON CONFLICT target); `(listing_id, dedupe_key, resolved_at DESC)` (recurrence lookup); `(tenant_id, listing_id) WHERE status='open'`; `(tenant_id, created_at DESC, id DESC) WHERE status='open'` (the default open inbox of `GET /api/v1/issues`, which would otherwise scan 13 months of closed rows) plus `(tenant_id, created_at DESC, id DESC)` for the all-status view (keyset; filters code, source, marketplace, date: [114]); `(tenant_id, error_code, created_at DESC)`; `(human_task_id)` and `(recurrence_of_id)` where set; `li_unknown_codes (marketplace, marketplace_code) WHERE error_class='unknown' AND status='open'` (read cross-tenant only via `app_platform_ro`, to grow the error map).
- **Privileges:** SELECT, INSERT, UPDATE; no DELETE (closed rows pruned by the migrator, §9). Audit `listing_issue.dismissed`. `POST /api/v1/issues/{id}/dismiss`.

**Issue sync [Proposed].** `sync_issues(listing, source, report, scope_fields=None)` runs in the same transaction as the `validation_runs` INSERT or the `publish_field_results` write:
1. For each ErrorItem: `dedupe_key = source|field|error_code|COALESCE(rule_id, raw_code, 'template:'+key, '')`, plus `|item:<listing_item_id>` when the item names a SKU (so one size's rejection doesn't merge with another's). Class, retry class, auto_fixable and fix action come from the item, else `ERROR_CODE_META`, and for adapter items from `marketplace_error_map` (no row → `unknown`).
2. `INSERT … ON CONFLICT (listing_id, dedupe_key) WHERE status='open' DO UPDATE SET occurrences = occurrences + 1, last_seen_at, last_validation_run_id, message, value_submitted`; a fresh insert sets `recurrence_of_id` to the latest closed row with the same key.
3. Close open rows of this listing and source whose key is absent from the report. Rules, schema and vision runs are full-scope; adapter results close only rows whose `field_path` is in `scope_fields`. The resolution comes from the cause of the re-run (deterministic fix, correction node, task apply, `origin='edit'` version, regeneration, status sync, else `revalidated_clean`).
4. Items with `retry_class user_action` that aren't auto-fixable, and that survive the BRD "find missing data" ladder (L1015-1025) and the "do not ask" list (L1370-1386), link to a human task (created, or reused through the unique open-fact index). **Built in SI4 phase A for the `rules_engine` and `vision_model` sources** (`services/issue_questions.py`): an open **error** row routed `missing_fact` on a dictionary key opens or reuses one task at `facts.attributes.<key>` (an attribute-stored key; a column key uses `facts.<key>`), an open error row on `images[<i>]` one `image_replacement` task per image, and a live task whose linked rows are all closed is cancelled `issues_closed`. A question never blocks a listing by itself: the open error row behind it does. After an edit or a validate, a question the seller already answered is not asked again while its value is on the product and no `generation` or `regeneration` version of the listing is newer than the answer: the listing stays `blocked/human_task_open` and the next step is to generate it again. Adapter sources get questions in phase B.

Opening a **fact or image** task (`missing_fact`, `conflicting_facts`, `unverified_declaration`, `approval_or_evidence`, `image_replacement`) sets the listing `blocked/human_task_open` (event `human_task_opened`) from `generating`, `validated`, `needs_review`, `approved` (voids the approval), `failed` or `published` (the live version stays), or turns `blocked/validation_errors` into `blocked/human_task_open` (the one reason-only edge, §6.1); the display shows HUMAN_ACTION_REQUIRED. An **account** task (`reconnect_account`, `permission_decision`, `marketplace_error_review`) leaves the listing at `blocked/marketplace_action_required`, already shown as HUMAN_ACTION_REQUIRED, and resumes by `resume_publish`. BRD §23 metrics come straight from these rows: auto-resolution by `resolution`, recurrence by `recurrence_of_id`, question rate from `human_tasks`.

**SI3 (built, v1).** A question never blocks a listing by itself (the SI3/SI4 shared blocking rule, user 2026-11-07, overriding SI3 D9): a listing blocks only when an open **blocking** issue (an ERROR, for example a missing required colour) stands behind it. The `missing_fact` and `conflicting_facts` tasks the generation's photo screen opens (`target_path facts.attributes.<key>`, `resume_from 'generate'`, audited as `human_task.opened` on the product with the job id) therefore leave the listing status as the generation set it. `POST /api/v1/tasks/{id}/answer` is built for the two fact kinds only (any other kind is 422): a value is written as the seller's fact as described below, `skip` writes none, and the listing resumes only when the seller regenerates. A seller write of the key cancels its live question (`superseded`), and so does the seller's reject of an unconfirmed photo value for the key (one `human_task.cancelled` audit row on the product, `reason` naming the cancelled targets).

#### `human_tasks` — [Site] BRD Human Task (L921-925, L1029-1037, L2221) + [Proposed]; 0002 (created before `listing_issues`)
Std tenant + `updated_at`.

| Column | Type | Notes |
|---|---|---|
| kind | text | `missing_fact\|conflicting_facts\|unverified_declaration\|approval_or_evidence\|permission_decision\|reconnect_account\|image_replacement\|marketplace_error_review\|category_review` ([SI14] 0027: `category_review` names a product and no target path or account, one live per product `human_tasks_one_category_review`, answered and applied by the seller's category write, never by the task answer route) (BRD "ask when" L1368-1384, L1330, L1342) |
| product_id / colourway_id / target_path | uuid? / uuid? / text? | product → products (the fact owner: the style for style- and colour-level facts; NULL for a brand fact); [Proposed] colourway → product_colourways (t), set for a colour-level fact so two colourways needing different values get two tasks; path `facts.<key>`, `facts.attributes.<key>` (an attribute-stored dictionary key, SI3/SI4 D19(a)), `brand.<key>` or `account.<settings path>` (e.g. `account.category_approvals.kurtas`), `^(facts\|brand\|account)(\.[a-z0-9_]{1,64}){1,2}$`. Colours are never encoded in the path (colour keys may contain spaces) |
| marketplace_account_id / image_id | uuid? | → marketplace_accounts / → images |
| question / reason | text | 5..500 each: "one clear question" and "why it is required" |
| expected_answer | jsonb | `AnswerSpec {kind enum\|multi_enum\|text\|number\|money_inr\|percent_composition\|boolean\|file\|acknowledge\|reconnect, allowed_values?, unit?, min?, max?, max_length?}` (API-owned, in OpenAPI); `percent_composition` covers "100% cotton or 95% cotton / 5% elastane" (L1033) |
| suggestions / evidence | jsonb | `[{value, label, source, evidence_ref?}]` ≤ 10, never `ai` for a critical fact (L941) / `[{kind raw_marketplace_message\|source_value\|document_ref, text?, ref?}]`; may hold contact data, so no SELECT for the read-only roles (§8.1) |
| status / answer / answered_by_user_id / answered_at | text / jsonb? / uuid? / timestamptz? | `open\|answered\|applied\|cancelled`; answerer → m; answer set once |
| resume_from / applied_at / resume_batch_id | text / timestamptz? / uuid? | `generate\|validate\|publish`; `(tenant_id, resume_batch_id)` → batches (kind `regenerate` or `publish`): one task can resume several listings (Amazon and Flipkart, T20), one job each, so rev 2's single `resume_job_id` is replaced |
| cancelled_reason / request_id | text? | `issues_closed\|listing_archived\|product_deleted\|superseded` (S15: a revoke cancels the account's live `reconnect_account` task as `superseded`, no new value; **[Audit fix 2026-10-10]** a publish attempt that hits AUTH_EXPIRED on a revoked account opens no task on it, and the connect of the replacement account cancels any task still live on the revoked one and links the attempt's open AUTH_EXPIRED issue to one `reconnect_account` task on the new account, answered and applied by that connect, so the publish gate and `human_resolution` accept the resume) |

- **CHECKs:** fact kinds need `target_path`, with `(target_path LIKE 'brand.%') = (product_id IS NULL)` and `colourway_id` only beside a `product_id`; account kinds need the account and a `target_path` under `account.`; `image_replacement` needs the image; open ⇒ no answer fields; answered/applied ⇒ all answer fields; applied ⇔ `applied_at`; cancelled ⇔ reason. "Which products or variants it affects" is derived from the linked issues (T20).
- **Indexes:** `ht_one_live_fact UNIQUE NULLS NOT DISTINCT (tenant_id, product_id, colourway_id, target_path) WHERE status IN ('open','answered') AND target_path IS NOT NULL AND marketplace_account_id IS NULL` (one question per fact across both marketplaces and every variant; a brand fact such as the default manufacturer is one task for the whole brand, not one per product); `ht_one_live_account UNIQUE (tenant_id, marketplace_account_id, kind, target_path) WHERE status IN ('open','answered') AND marketplace_account_id IS NOT NULL` (permission decisions for two categories stay two tasks); inbox `(tenant_id, status, created_at DESC, id DESC)`; `(tenant_id, product_id)`; `(tenant_id, resume_batch_id)` where set.
- **`human_tasks_guard` [0004]:** `open → answered|cancelled`, `answered → applied|cancelled`; terminal rows immutable; kind, targets, question, reason and expected_answer immutable after INSERT. Privileges: SELECT, INSERT, UPDATE; no DELETE. Audit `human_task.answered`, `human_task.applied`. API: `GET /api/v1/tasks`, `POST /api/v1/tasks/{id}/answer` (Idempotency-Key).

**Answer → fact → resume [Proposed; Site L1037, L2223 "continue from the blocked step"].** One transaction, transactional enqueue:
1. CAS `UPDATE … SET status='answered' … WHERE id=:id AND status='open'`; validate the answer against `expected_answer` (422 ErrorReport).
2. Write the fact through the FactWriter: `source 'seller'`, `captured_via 'human_task'`, `evidence_ref 'human_task:<id>'` with its `evidence_snapshot` (§5.6); account kinds write `marketplace_accounts.settings`; `image_replacement` is satisfied by the re-upload. Audited.
3. If the listing has a running job, stop at `answered`; the job's terminal write applies pending answers. Otherwise resume: `generate` → partial regeneration of the linked issues' field paths (a new `origin='regeneration'` version with `changed_paths`, event `task_answered`), then full deterministic revalidation; `validate` → revalidate only (a compliance fact outside the listing text); `publish` → only for `reconnect_account`/`permission_decision`: re-run the failed publish (failed fields only, max 3; event `resume_publish`).
4. `status='applied'`, `applied_at`, `resume_batch_id`, and **every open issue linked to the task closes** in this transaction (`resolved/human_answer`). Rev 2 waited for "the next sync", but an adapter issue closes only on a new adapter result for its fields, which the open issue itself blocked (publish gate), so a resume could never start. If the next run raises the same `dedupe_key`, a new row opens with `recurrence_of_id` set, which is the honest record that the answer didn't fix it.

The answerer is the maker of the resulting version and cannot approve it (T51). A post-approval change to an adapter-only fact (HSN, package dimensions) also needs re-approval in v1.

**Error taxonomy contracts [Site BRD §15, [121]-[123] + Proposed; Tech Lead PR before schemas-v1.0.0].**
- **`enums.py`:** `ErrorClass` (the 11 BRD classes), `RetryClass`, `FixAction`; plus the listing enums of §6 (`ListingDisplayStatus` 14, `MarketplaceState` 8, `ListingStatusReason` 10, `ListingEvent` 30, `SubmissionOutcome` 7, `SubmissionOperation` 3), `Locale`; `JobKind += listing_status_sync`.
- **`ErrorItem` (T21)** gains optional `rule_id`, `raw_code` (≤ 128), `error_class`, `retry_class`, `auto_fixable = False`, `fix_action`; validators: `retryable == (retry_class in {auto_retry, ai_correct})` when set; `auto_fixable == (fix_action is not None)`. The site's `retryable` stays. The correction node routes only `ai_correct` items (AI team's `state.py`).
- **`codes.py`** additions, one merged list (Tech Lead): rules `VALUE_NOT_ALLOWED`, `CROSS_FIELD_MISMATCH`, `PATTERN_MISMATCH`; facts `FACT_SOURCE_FORBIDDEN`, `CRITICAL_FACT_MISSING`, `FACT_NEEDS_CONFIRMATION`, `FACT_MISMATCH`, `UNKNOWN_FACT_KEY`, `FACT_LEVEL_INVALID`, `PRICE_ABOVE_MRP`, `VARIANT_MATRIX_INCOMPLETE`; adapters `IDENTIFIER_MISSING`, `IDENTIFIER_INVALID`, `IDENTIFIER_DUPLICATE`, `VARIATION_INVALID`, `COMPLIANCE_DECLARATION_MISSING`, `ACCOUNT_PERMISSION_DENIED`, `MARKETPLACE_UNAVAILABLE`, `MARKETPLACE_UNKNOWN_ERROR`, `MARKETPLACE_UNCONFIRMED`, `SUBMISSION_NOT_APPLIED`; API/system `MAKER_CHECKER_VIOLATION`, `INVALID_STATUS_TRANSITION`, `LISTING_PAUSED`, `LISTING_ARCHIVED`, `LISTING_BUSY`, `SUBMISSION_ATTEMPTS_EXHAUSTED`, `DUPLICATE_SUBMISSION_BLOCKED`, `SUBMISSION_IN_FLIGHT`, `FACTS_CHANGED_SINCE_APPROVAL` (rev 3), `SELLER_SKU_CONFLICT`, `BATCH_TOO_LARGE`, `BULK_APPROVE_REQUIRES_VALIDATED`; plus `request`/`listing` paths for API-level errors (KI-B).
- **`ERROR_CODE_META: dict[ErrorCode, CodeMeta(error_class?, retry_class, fix_action?)]`** (a CI test: every code has an entry). Defaults: content codes (SCHEMA_INVALID, FIELD_TOO_LONG/SHORT, BANNED_TERM, BYTE_BUDGET_EXCEEDED, UNSUPPORTED_CLAIM, PATTERN_MISMATCH, KEYWORD_DUPLICATE with `reformat`) → `content_error/ai_correct`; REQUIRED_FIELD_MISSING, MISSING_ATTRIBUTE → `missing_data/user_action` (the engine upgrades MISSING_ATTRIBUTE to `ai_correct` when the fact exists and isn't critical, T47); VALUE_NOT_ALLOWED (`remap_value` on a map hit), CROSS_FIELD_MISMATCH → `invalid_value/user_action`; CATEGORY_MISMATCH `user_action`, CATEGORY_NOT_MAPPED `system_failure`; IMAGE_NON_COMPLIANT → `media_error`; SKU_CONFLICT and identifier codes → `identifier_error`; VARIATION_INVALID (`rebuild_variation`) → `variation_error`; COMPLIANCE_DECLARATION_MISSING → `compliance_error`; AUTH_EXPIRED (after one refresh), ACCOUNT_PERMISSION_DENIED → `account_permission`; RATE_LIMITED, MARKETPLACE_UNAVAILABLE, SUBMISSION_NOT_APPLIED, MARKETPLACE_UNCONFIRMED → `marketplace_technical/auto_retry` (retryable, so they justify the next attempt as `retryable_condition`); API_REJECTED_PARTIAL (overridden by the map row), MARKETPLACE_UNKNOWN_ERROR → `unknown/user_action`; JSON_INVALID, TIMEOUT, TOKEN_LIMIT, MODEL_UNAVAILABLE → no class, `auto_retry`; INTERNAL_ERROR, RETRY_EXHAUSTED, JOB_TIMEOUT → `system_failure`.

## 6. Lifecycles

### 6.1 `listings.status` — 9 persisted values [Site]; edges = `listing_status_transitions` [Proposed]

**`listing_status_transitions`** (0004, platform-global, no RLS, SELECT-only, allowlisted in the isolation test, changed only by migration): `from_status`, `to_status` (≠ from, except the one reason-only row below; 9 values each), `event` (the 30-value `last_event` vocabulary), `actor user|worker|any`, `requires_current_approval`, `voids_approval`, `allowed_reasons text[]?` (set ⇔ to is blocked/failed), `requires_from_reason text[]?`; PK `(from_status, to_status, event)`. **Seed, 63 rows** (rev 2 had 55; rev 3 adds 6 `human_task_opened` rows and 2 `revalidate` rows from `publishing`). Self-loops need none, except `blocked → blocked` for `human_task_opened`, a reason-only change:

| Event | From → to | Actor | Flags, reasons |
|---|---|---|---|
| generate | created → generating | user | |
| generation_clean / generation_warnings | generating → validated / needs_review | worker | |
| corrections_exhausted / human_task_opened / generation_failed | generating → blocked / blocked / failed | worker | `corrections_exhausted` / `human_task_open` / `generation_failed` |
| human_task_opened | validated, needs_review, approved (voids), failed, published → blocked; blocked → blocked (reason only) | any | `human_task_open`; the blocked self-row requires from `validation_errors` |
| approve | validated, needs_review → approved | user | guard then checks approved = current |
| reject | validated, needs_review → blocked | user | `rejected` (T40) |
| reject_regenerate | validated, needs_review → generating | user | voids approval |
| regenerate | validated, needs_review, approved, blocked, failed, published → generating | user | voids |
| edit | the same 6 → validated, needs_review, blocked (15 rows) | user | voids; blocked: `validation_errors`. No `blocked → blocked` row: an edit that leaves a blocked draft blocked keeps its reason (`rejected`, or the same reason), else goes `edit` → needs_review, then `revalidate` → blocked, in one transaction |
| revalidate | validated → needs_review, blocked; needs_review → validated, blocked; approved → needs_review, blocked (voids); blocked → validated, needs_review; publishing → needs_review, blocked (voids; the publish job found the facts digest changed, §5.3) | any | blocked: `validation_errors` |
| task_answered | blocked → generating, validated, needs_review | user | from `human_task_open` |
| publish | approved → publishing | user | requires current approval |
| submission_accepted | publishing → published | worker | |
| submission_failed | publishing → failed | any | `publish_failed`, `publish_partial` |
| submission_attempts_exhausted / marketplace_action_required | publishing → blocked | worker | `publish_attempts_exhausted` / `marketplace_action_required` |
| marketplace_rejected | published → failed | worker | `marketplace_rejected` |
| marketplace_action_required / sync_exhausted | published → blocked | worker | `marketplace_action_required` |
| retry_publish | failed → publishing | user | current approval; from `publish_failed`, `publish_partial`, `marketplace_rejected` |
| auto_resubmit | failed → publishing | worker | current approval (T41) |
| resume_publish | blocked → publishing | user | current approval; from `marketplace_action_required` (account tasks keep this reason, §5.7) |

Events without a status change: `create`, `sync`, `refresh_requested`, `pause`, `unpause`, `archive`, `unarchive`. **[S10]** 0004 adds `ck_listings_last_event` over these 30 values (0002 left `last_event` unchecked).

**`listings_status_guard` [Proposed, 0004], rewritten table-driven.** When `NEW.status IS DISTINCT FROM OLD.status` **or `NEW.status_reason IS DISTINCT FROM OLD.status_reason`**: paused or archived → `LST02`; look up `(OLD.status, NEW.status, NEW.last_event)`, none → `LST01` → 409 INVALID_STATUS_TRANSITION (a stale `last_event` usually names no edge and fails, but not always, e.g. `revalidate` twice, so the repository always sets `last_event` explicitly on every transition); `actor='user'` ⇒ `app_user_id()` set, `'worker'` ⇒ `app_job_id()` set; `requires_current_approval` ⇒ `approved_version_id = current_version_id` and approved; `voids_approval` ⇒ approval cleared or not current; reasons match `allowed_reasons`/`requires_from_reason`. Event rules: `edit` ⇒ `current_version_id` moved to a new `origin='edit'` version; approve/reject/reject_regenerate/regenerate ⇒ a `review_decisions` row for `current_version_id` in this transaction (`decided_at = now() AND decided_by_user_id = app_user_id()`, §5.3; `regenerate` needs `regenerate_requested`); generate/regenerate/reject_regenerate ⇒ a queued `listing_generate` job; publish-family events ⇒ a queued `listing_publish` job and fewer than 3 submissions for the version; `submission_accepted` ⇒ `published_version_id` = the accepted version. It stamps `status_changed_at` and `last_event_at`. CI: every seeded edge passes and every other `(from, to, event)` raises `LST01`.

```mermaid
stateDiagram-v2
  state "created - BRD DRAFT" as created
  state "generating - BRD UNDERSTANDING, CLASSIFYING reserved" as generating
  state "validated - BRD READY_FOR_REVIEW" as validated
  state "needs_review - BRD READY_FOR_REVIEW" as needs_review
  state "approved - BRD READY_TO_LIST" as approved
  state "publishing - BRD SUBMITTING" as publishing
  state "published - BRD PROCESSING, or LIVE and PARTIALLY_LIVE from marketplace_state" as published
  state "blocked - BRD BLOCKED, or HUMAN_ACTION_REQUIRED by status_reason" as blocked
  state "failed - BRD ERROR" as failed
  state recheck <<choice>>
  [*] --> created : row per style or product and marketplace
  created --> generating : generate
  generating --> validated : generation_clean
  generating --> needs_review : generation_warnings
  generating --> blocked : corrections_exhausted or human_task_opened
  generating --> failed : generation_failed
  validated --> approved : approve - maker-checker
  needs_review --> approved : approve - maker-checker
  validated --> blocked : reject - status_reason rejected, or human_task_opened
  needs_review --> blocked : reject - status_reason rejected, or human_task_opened
  approved --> blocked : human_task_opened - voids approval
  failed --> blocked : human_task_opened
  blocked --> blocked : human_task_opened - reason only, from validation_errors
  validated --> generating : regenerate or reject_regenerate
  needs_review --> generating : regenerate or reject_regenerate
  approved --> generating : regenerate - voids approval
  blocked --> generating : regenerate or task_answered
  failed --> generating : regenerate
  published --> generating : regenerate - live version stays
  validated --> recheck : edit or revalidate
  needs_review --> recheck : edit or revalidate
  approved --> recheck : edit, or revalidate with findings - voids approval
  blocked --> recheck : edit, revalidate or task_answered
  failed --> recheck : edit
  published --> recheck : edit - live with a draft
  recheck --> validated : checks clean
  recheck --> needs_review : warnings
  recheck --> blocked : errors - status_reason validation_errors
  approved --> publishing : publish - owner or operator
  publishing --> published : submission_accepted - marketplace_state processing
  publishing --> failed : submission_failed - publish_failed or publish_partial
  publishing --> blocked : submission_attempts_exhausted, marketplace_action_required, or revalidate with errors
  published --> failed : marketplace_rejected - status sync
  published --> blocked : marketplace_action_required, sync_exhausted or human_task_opened
  publishing --> needs_review : revalidate - facts digest changed, voids approval
  failed --> publishing : retry_publish, or auto_resubmit if ruled
  blocked --> publishing : resume_publish - approval current, attempts left
  note right of published
    Orthogonal columns, not statuses
    marketplace_state processing pending_review live partially_live
    live_version_id, live_confirmed_at, last_synced_at
    paused_at and archived_at freeze every status change
  end note
```

- **A human edit** creates a new `origin='edit'` version and re-runs the deterministic checks in the same request; the diamond is that re-check, not a status. An edit of a `published` listing leaves the live version in place (*live with a draft*); the marketplace state keeps the display at LIVE.
- **The inner states of `generating`** (load_context → retrieve_brand → 4 agents → merge_outputs → validate_schema → validate_rules ⇄ correct (≤ 3, failed fields only) → validate_vision → quality_check) are PipelineStage nodes, stored only in `job_runs.node` [Canon].
- **Fixes vs rev 1 [Fix]:** `publishing → blocked` added (invariant 9 "max 3, then BLOCKED", and SKU_CONFLICT needs a human, L6254); `failed → edit` added (a content rejection needs an edit and re-approval); `blocked → publishing` added (resume after a marketplace permission fix); `published → failed/blocked` from the status sync added; the reaper now leaves an in-flight submission pending; and rev 1's per-field key (`sha256(tenant, listing, version, marketplace, sorted fields)`) gave a corrected resubmission of the same fields the same key, so a deduping marketplace would drop the fix.

### 6.2 `job_runs.status` — 7 JobState values [Canon]

```mermaid
stateDiagram-v2
  [*] --> queued : row inserted with the queue entry
  queued --> running : compare-and-set claim, lease set
  queued --> cancelled : cancelled before start
  running --> succeeded : all work done
  running --> partial : some fields or rows failed
  running --> queued : retryable, or lease expired - reaper, attempts left
  running --> failed : non-retryable, or JOB_TIMEOUT
  running --> dead_letter : retryable or lease expired, attempts exhausted
  running --> cancelled : cooperative, never mid-publish
  state "new row with parent_job_id" as requeued
  dead_letter --> requeued : requeue from DLQ
  failed --> requeued : user retry
  partial --> requeued : failed fields or rows only
  succeeded --> [*]
  cancelled --> [*]
  requeued --> [*]
```

**Proposed rule (needs an ADR):** `retryable=false` → `failed`; retryable with attempts left → `queued` with backoff; retryable and exhausted → `dead_letter`; a dead worker is detected only by the reaper (§5.4), which applies the same two rules. The claim only ever moves `queued → running`. A `blocked` listing is not a DLQ item: it waits in a human queue.

### 6.3 BRD display projection [Proposed, T12, T13; Site L1101-1253]

Nothing is stored: **`listing_display_status(status, status_reason, marketplace_state, paused, archived)`** and **`listing_display_step(status, marketplace_state)`** are IMMUTABLE SQL functions (0004), so renaming a display value is a function replace, not a table rewrite or a three-team enum break. Wire values are the 14 BRD names in lowercase; the FE renders labels (`LIVE`, "Submitted"). **[SI9, 0020]** `(published, inactive)` (on the marketplace, not buyable yet, or not sold for a field error) shows `human_action_required`, and so does `listing_status_display.human_action_required`; `listing_display_step` keeps `processing`.

| Precedence (first match) | Display |
|---|---|
| `archived_at` set / `paused_at` set | `archived` / `paused` |
| `blocked` with reason `human_task_open` or `marketplace_action_required` | `human_action_required` |
| `marketplace_state` live / partially_live | `live` / `partially_live` |
| else the step: created / generating / validated, needs_review / approved / publishing / published / blocked / failed | `draft` / `understanding` (`classifying` reserved: no classify node in v1) / `ready_for_review` / `ready_to_list` / `submitting` / `processing` / `blocked` (sub-label from `status_reason`, e.g. "Rejected") / `error` |

- **`listing_status_display`** view (`security_invoker = true`, so RLS applies): tenant, listing, product, marketplace, status, reason, marketplace_state, `display_status`, `display_step` (BRD "current step"), `is_live`, `human_action_required`, `live_with_draft`, external_id, marketplace_sku, live_url, last_synced_at, last_event, last_event_at.
- **`product_status_display`** (`security_invoker`), grouped by product. `overall_status`, first match (L1243-1245): all archived → archived; all live or archived → live; any live/partially live → partially_live; any human action or blocked → blocked; any error → error; any submitting/processing → processing; all paused/archived → paused; else the furthest pre-submit step. Plus `open_issue_count` (open `listing_issues`), `human_action_required`, `last_activity_at = GREATEST(product updated_at, max(last_event_at))`, `max(last_synced_at)`. These are the BRD workflow columns `overall_status`, `open_issue_count`, `human_action_required`, `last_updated`: derived, never stored (no drift).
- The spec [17] states map as: REJECTED → blocked/`rejected`; PARTIALLY_PUBLISHED → failed/`publish_partial` (shown as partially_live when some SKUs are live, else error); PUBLISH_FAILED → error. Golden-table test: every combination the CHECKs allow maps to exactly one of the 14 values.

### 6.4 `listing_submissions.outcome` [Proposed]

```mermaid
stateDiagram-v2
  [*] --> pending : row committed before the marketplace call
  pending --> accepted : acknowledged for processing - listing published
  pending --> partially_accepted : some SKUs or fields rejected
  pending --> rejected : rejected synchronously
  pending --> error : definitive failure, nothing applied, or read-before-retry finds nothing
  pending --> pending : ambiguous failure - timeout, reset or 5xx after send - resolved by read-before-retry
  pending --> live : confirmed live in the same response
  accepted --> live : status sync confirms every sent SKU
  accepted --> partially_accepted : status sync finds some SKUs rejected
  accepted --> rejected : status sync finds a processing rejection
  accepted --> error : sync_exhausted - MARKETPLACE_UNCONFIRMED, retryable
  accepted --> superseded : newer approved version's attempt 1, same transaction
  live --> [*]
  partially_accepted --> [*]
  rejected --> [*]
  error --> [*]
  superseded --> [*]
  note right of pending
    At most one pending or accepted row per listing
    A retry is a new row, attempt plus 1, max 3 per version
    attempt above 1 needs retry_justification
  end note
```

`ListingResult` (site L6516) keeps `published|partially_published|failed` and adds `submission_ref`, `marketplace_state`, `items[ItemResult{product_id, seller_sku, external_id, marketplace_state, live_url, fields}]`; `published` means accepted, not live. Mapping: published → `accepted` (`live` if every item is live); partially_published → `partially_accepted`; failed → `rejected`, or `error` for a definitive failure that applied nothing (an ambiguous transport failure leaves the row `pending`, §5.3). New `ListingStatusSnapshot{external_id, marketplace_state, live_url, items, issues, observed_at}` is returned by `get_listing`.

### 6.5 `listing_issues.status` and `human_tasks.status` [Proposed]

```mermaid
stateDiagram-v2
  [*] --> open : ErrorItem synced from a validation run or adapter result
  open --> open : same dedupe_key seen again - occurrences plus 1
  open --> auto_fixed : deterministic fix applied and revalidated clean
  open --> resolved : AI correction, human answer at task apply, edit, regeneration or marketplace cleared
  open --> dismissed : warning accepted by reviewer or owner - audited
  auto_fixed --> [*]
  resolved --> [*]
  dismissed --> [*]
  note right of resolved
    A later run that raises the same dedupe_key
    opens a NEW row with recurrence_of_id set
  end note
```

```mermaid
stateDiagram-v2
  [*] --> open : created from one or more user_action issues
  open --> answered : answer matches expected_answer - answerer recorded
  answered --> applied : fact updated, linked issues closed, resume batch enqueued - one transaction
  open --> cancelled : linked issues closed another way, listing archived or product deleted
  answered --> cancelled : superseded before apply
  applied --> [*]
  cancelled --> [*]
```

## 7. Key flows

### 7.1 Approve — maker-checker in the API and in the database

Batch-shaped (`items[1..200]`, T42); a single approve is a batch of one. A multi-item approve accepts only `validated` (0 errors, 0 warnings); `needs_review` items are approved one at a time. The permission is `listing:approve` (reviewer or owner). A reject needs `reason_code` + `feedback` and may set `regenerate=true` (event `reject_regenerate`, T40).

```mermaid
sequenceDiagram
  autonumber
  actor R as Reviewer
  participant API as FastAPI approve
  participant DB as PostgreSQL
  participant TG as trigger lv_guard
  R->>API: POST /api/v1/listings/approve - Idempotency-Key, items of listing_id + listing_version_id
  API->>API: approver = JWT sub, tenant = tid, client reviewer_id ignored
  API->>DB: BEGIN, set_config app.tenant_id, claim idempotency key, INSERT batches
  API->>DB: lock all target listings - WHERE id = ANY ids ORDER BY id FOR UPDATE
  loop each item, inside its own SAVEPOINT
    API->>DB: read version, approver membership FOR SHARE
    alt version not current, status not validated or needs_review, stale run - rules, template or facts digest, or multi-item and not validated
      API->>API: item result 409 ErrorReport
    else approver is maker or editor, inactive, or not reviewer or owner
      API->>DB: audit listing.approve_denied
      API->>API: item result 403 MAKER_CHECKER_VIOLATION
    else API checks pass
      API->>DB: UPDATE listing_versions SET approved_by_user_id WHERE it IS NULL
      DB->>TG: BEFORE UPDATE
      alt trigger rejects - the backstop
        TG-->>API: RAISE MKC01
        API->>DB: ROLLBACK TO SAVEPOINT, item result 403
      else trigger passes
        TG-->>DB: stamp approved_at
        API->>DB: INSERT review_decisions approve with batch_id and facts_digest
        API->>DB: listings status approved, last_event approve, approved_version_id
        API->>DB: audit listing.approved, RELEASE SAVEPOINT
      end
    end
  end
  API->>DB: store response in idempotency_keys, COMMIT
  API-->>R: 200 BatchResult with per-item results
```

- **Locks are taken once, in id order,** so two overlapping batches, or a batch and a worker's final write, can't deadlock.
- **At publish time,** the approval is checked again by the API, the transition table and the publish-gate trigger.
- **Contracts (`batches.py`, new):** `ApproveItem{listing_id, listing_version_id, decision approve|reject, reason_code?, feedback?, regenerate=False}`, `ApproveRequest{items 1..200}`, `PublishItem`, `PublishRequest`, `RegenerateItem{listing_id, instructions? ≤ 2000}` (rev 3, Site L8121-8123), `BatchItemResult{listing_id, http_status, listing_status?, job_id?, error?}`, `BatchResult`, `BatchAccepted{batch_id, items, poll_url}`, `BatchEnvelope{batch_id, kind, item_count, import_id, counts_by_state, driver, created_at}` (built, v2-2), with `ImportDraftRequest`, `BatchDraftRequest`, `BatchDraftAccepted` and `BatchDriverOut`. No `reviewer_id` (StrictModel `extra=forbid`). The listing read model adds display_status, display_step, status_reason, marketplace_state, is_live, human_action_required, live_with_draft, external_id, marketplace_sku, live_url, live_confirmed_at, last_synced_at, last_event, last_event_at, paused_at, archived_at, published_version, live_version.
- **Other endpoints [Proposed]:** `POST /api/v1/listings/{id}/pause|unpause|archive|unarchive`; `…/refresh-status` (rate-limited); `GET /api/v1/listings/{id}/submissions` (BRD "Submission attempts" panel, with the payload snapshot via a short-lived signed URL). `GET /api/v1/batches/{batch_id}` is built (v2-2). All mutations take an Idempotency-Key.

### 7.2 Enqueue — transactional (Canon ADR-0004) vs enqueue-after-commit (fallback)

```mermaid
sequenceDiagram
  autonumber
  participant FE as Dashboard
  participant API as FastAPI
  participant PG as PostgreSQL 17
  participant W as Worker
  FE->>API: POST /api/v1/products/bulk with Idempotency-Key
  API->>PG: BEGIN, set_config app.tenant_id from JWT tid
  API->>PG: INSERT idempotency_keys ON CONFLICT DO NOTHING
  API->>PG: INSERT imports + job_runs status queued
  alt procrastinate - Canon ADR-0004
    API->>PG: defer task with job_run_id only, same txn
    API->>PG: COMMIT - job row and queue row appear together
    PG-->>W: NOTIFY on commit, polling as fallback
  else Redis + ARQ - only if the spike fails
    API->>PG: COMMIT
    API->>W: enqueue after commit, _job_id = job_run_id
    Note over API,W: a crash here leaves a queued row for the 60 s sweeper
  end
  API-->>FE: 202 JobAccepted with poll_url
  W->>PG: set_config app.job_id, read tenant_id via jr_by_id
  W->>PG: set_config app.tenant_id, budget check, compare-and-set claim
  W->>W: run with no open transaction
  W->>PG: one short txn - results, agent_runs, release reservation, terminal status
  Note over PG,W: a worker that dies leaves a lease - the reaper requeues or dead-letters it
  FE->>API: GET /api/v1/jobs/job_id
  API-->>FE: JobEnvelope from job_runs, never from the queue
```

### 7.3 Publish and bounded status sync [Proposed; Site L1041-1087]

`POST /api/v1/listings/publish` answers **202** with a job per item (T46): marketplace calls can exceed request timeouts, and ADR-0004 routes publish through the `publish` queue. Owner or operator only.

```mermaid
sequenceDiagram
  autonumber
  actor O as Owner or operator
  participant API as FastAPI publish
  participant DB as PostgreSQL
  participant W as Worker - publish queue
  participant A as Adapter
  participant M as Marketplace
  O->>API: POST /api/v1/listings/publish - items 1..200, Idempotency-Key
  API->>DB: BEGIN, batches row, lock listings in id order
  loop each item in its own SAVEPOINT
    API->>DB: INSERT job_runs listing_publish with batch_id - the publish gate sees approved
    API->>DB: UPDATE listing approved to publishing, last_event publish - the guard sees the queued job
    API->>DB: defer the queue entry
  end
  API-->>O: 202 BatchAccepted with per-item job ids or errors
  W->>DB: claim job, lock listing, resolve any pending submission by read-before-retry
  W->>W: recompute facts_digest - on a mismatch send nothing, revalidate, voids approval
  W->>DB: INSERT listing_submissions pending, attempt n, payload hash, facts_digest, idempotency key, upsert listing_items, COMMIT
  W->>A: publish_listing with idempotency key - failed fields only on a retry
  A->>M: mutation
  M-->>A: acknowledgement with reference, or issues
  A-->>W: ListingResult with items and per-field results
  W->>DB: one txn - outcome, publish_field_results, listing_items, issues, listing status, next_sync_at, job terminal
  loop bounded schedule - at most 9 polls over 72 h
    W->>DB: scheduler finds next_sync_at due, enqueues listing_status_sync
    W->>A: get_listing per SKU - read only
    A->>M: status read
    W->>DB: listing_items state, last_synced_at, submission live or rejected, marketplace_state
  end
  W->>DB: every SKU live - live_version_id, live_confirmed_at, display LIVE
```

### 7.4 Error resolution loop [Proposed; Site L1344-1358]

```mermaid
flowchart TD
  SRC["ErrorItem from schema, rules engine, vision or adapter"] --> RAW{"adapter error?"}
  RAW -->|"yes"| MAP["marketplace_error_map: match code, then category"]
  RAW -->|"no"| META["codes.py ERROR_CODE_META plus rule overrides"]
  MAP -->|"no row"| UNK["class unknown - stop unsafe automation"]
  MAP --> ISS["upsert listing_issues on listing_id plus dedupe_key"]
  META --> ISS
  UNK --> ISS
  ISS --> FIX{"auto_fixable and fix not yet tried?"}
  FIX -->|"yes"| DET["deterministic fix - remap_value, reformat, derive_field, rebuild_variation"]
  FIX -->|"no"| RC{"retry_class"}
  RC -->|"auto_retry"| BACK["backoff and retry, bounded, no human"]
  RC -->|"ai_correct"| AIC["correction agent rewrites failed fields only"]
  RC -->|"user_action"| HT["human_tasks - one question per fact"]
  RC -->|"system_failure"| OPS["ops alert - not a seller task"]
  HT --> ANS["answer updates the product fact, source seller"]
  ANS --> PART["partial regeneration of affected field paths"]
  DET --> VAL["re-validate"]
  BACK --> VAL
  AIC --> VAL
  PART --> VAL
  VAL -->|"clean"| CLOSE["close issue - auto_fixed or resolved"]
  VAL -->|"same dedupe_key"| ISS
```

An adapter-side deterministic fix after a rejection (e.g. the §21 size remap) resubmits as `auto_resubmit` only if canonical content is unchanged (approval still current), the payload hash changed and attempts remain (T41); any content or fact change is a new version that needs approval.

## 8. Roles, privileges and migrations

### 8.1 Roles — [Canon 0000] + [Fix KI-B] `app_ro`, `app_platform_ro`

```mermaid
flowchart LR
  SU["host superuser or cloudsqlsuperuser - runs 0000_bootstrap.sql once per env"]
  MIG["migrator - owns every object, runs Alembic, purge, prune and platform loads in the Cloud Run job"]
  RW["app_rw - API and worker pool"]
  PRO["app_platform_ro NOLOGIN - SELECT, secret and contact columns not granted"]
  RO["app_ro - developers, read-only"]
  TT[("tenant tables - RLS ENABLE + FORCE")]
  AUD[("append-only tables")]
  PL[("platform tables - SELECT only")]
  FN["migrator-only - purge_tenant, redact_user, prune_audit_log, prune_append_only, prune_closed"]
  FT["tenant-scoped definers - set_tenant_lifecycle, expire_trials"]
  HF["GUC helpers, audit, fact_map_valid, gtin_valid"]
  SU -->|"extensions, roles, default privileges"| MIG
  MIG -->|"owns"| TT
  MIG -->|"owns"| AUD
  MIG -->|"owns and writes"| PL
  MIG -->|"owns, sole EXECUTE"| FN
  MIG -->|"owns"| FT
  RW -->|"DML under t_tenant"| TT
  RW -->|"INSERT + SELECT only"| AUD
  RW -->|"SELECT"| PL
  RW -->|"EXECUTE"| FT
  RW -->|"EXECUTE"| HF
  RW -.->|"SET LOCAL ROLE in platform_scope"| PRO
  RO -->|"member, INHERIT TRUE"| PRO
  PRO -->|"SELECT under t_platform"| TT
```

**No role has BYPASSRLS.** The host superuser is never used by the app or tests. `app_rw` cannot TRUNCATE, delete tenants, UPDATE/DELETE append-only tables, or write platform tables (brand `rules` rows excepted, §5.2). The two read-only roles can't write, and can't read secret or contact columns.

**Function EXECUTE boundary [Proposed].**
- **Migrator-only:** `purge_tenant`, `redact_user`, `prune_audit_log`, `prune_append_only`, `prune_closed(regclass, cutoff)` (closed issues and terminal tasks). EXECUTE is granted to nobody, so only the owner runs them, from the Cloud Run job logged in as `migrator`. SECURITY INVOKER.
- **Tenant-scoped definers:** `set_tenant_lifecycle` (asserts `p_tenant = app_tenant_id()`) and `expire_trials()`, EXECUTE for `app_rw`.
- **Every SECURITY DEFINER function** declares `SET search_path = pg_catalog, public, pg_temp`. **Helpers** are granted explicitly (§4). **Append-only triggers** check `session_user`, never `current_user`. A dedicated `ops_admin` role is open decision 20.

**Read-only roles get no default SELECT [Proposed].** Each migration grants SELECT per table, and per column on secret- or personal-data tables, so `token_enc`, `hashed_password`, `token_hash`, `state_hash`, `code_verifier`, the `business_parties` contact columns and `gstin`, `import_rows.raw_row` and `human_tasks.answer`/`suggestions`/`evidence` (they can hold the same contact data) are never readable by `app_platform_ro` or `app_ro`.

**Additions to `0000_bootstrap.sql` [Fix KI-B + Proposed]:** create `app_ro` and `app_platform_ro`; `GRANT app_platform_ro TO app_rw WITH INHERIT FALSE, SET TRUE`; on Cloud SQL, `GRANT migrator TO CURRENT_USER WITH INHERIT FALSE, SET TRUE` before `ALTER SCHEMA public OWNER TO migrator` and any `ALTER DEFAULT PRIVILEGES FOR ROLE migrator` (`cloudsqlsuperuser` is not a superuser; verify on staging during the spike); `ALTER DEFAULT PRIVILEGES FOR ROLE migrator REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC`; role timeouts (60 s idle-in-transaction for `app_rw`, 5 s `lock_timeout` for `migrator`), `app_ro` read-only by default; UTC; **passwords only through psql variables** (`ALTER ROLE app_rw PASSWORD :'app_rw_password'`), never in git.

**S5 (verified):** `WITH INHERIT FALSE, SET TRUE` alone does not let a non-superuser run `ALTER DEFAULT PRIVILEGES FOR ROLE migrator`, and a schema grant after the owner change grants nothing; 0000 runs them inside `SET ROLE migrator … RESET ROLE`. The EXECUTE revoke is global (no `IN SCHEMA`); the schema-scoped form leaves PUBLIC EXECUTE in place. Passwords are psql variables holding SCRAM verifiers (`scripts/db/0000_role_passwords.sql`; EXECUTION-PLAN.md:545). That file refuses to send a verifier while the server would log it or `pg_stat_statements.track_utility` is on (the view keeps utility-statement text verbatim, on disk), so set the Cloud SQL flag `pg_stat_statements.track_utility=off`, or leave `pg_stat_statements` unloaded, before running it. It also needs `log_min_error_statement=panic` (it sets it when the login may; on Cloud SQL set the flag), since a failing `ALTER ROLE` would otherwise be logged with its verifier, and it runs the `ALTER ROLE`s in one transaction. A deadlock report logs every waiting statement whatever `log_min_error_statement` says, so inside that transaction the file first takes each target role's row with a no-op `ALTER ROLE … CONNECTION LIMIT` (its current value); no `ALTER ROLE … PASSWORD` then waits on a lock or appears in a deadlock report. Remaining risks: each `ALTER ROLE … PASSWORD` is visible in `pg_stat_activity.query` to superusers and `pg_read_all_stats` members until the next statement, milliseconds later; and (TEAM-QUESTIONS T108, not verified) Cloud SQL Query Insights may capture the query text by its own path on staging.

**CI bootstrap [Proposed]** runs as a non-superuser `CREATEROLE` role, to mimic Cloud SQL. Local dev uses the superuser today, so RLS never runs locally (open decision 9); **[Proposed]** the whole pytest suite runs as `app_rw`.

### 8.2 Migration ledger, re-planned for the 2026-09-27 decisions and rev 2

This needs a Canon PR (A§25) first. The Day 3–12 targets have slipped; the Tech Lead re-baselines them. Nothing exists yet, so these changes cost nothing now.

| Revision | Contents | Status |
|---|---|---|
| `0000_bootstrap.sql` (raw SQL) | extensions `vector, pgcrypto, pg_trgm`; `migrator`, `app_rw`, default privileges; **+** `app_ro`, `app_platform_ro`, Cloud SQL self-grant, EXECUTE revoke, timeouts, password variables | [Canon] + [Fix KI-B] + [Proposed] |
| `0001_core_tenancy` | `set_updated_at()`, GUC helpers, **`fact_map_valid()`, `gtin_valid()`** + grants, naming convention; `tenants` (+ lifecycle, JSONB CHECKs), global `users`, `tenant_memberships`, `invitations`, `products` (+ family + fact columns), **`brand_profiles`, `business_parties`, `product_colourways`, `variant_matrix_cells`: 3 → 9 tables**. [S6] `audit()` is not in 0001: it writes `audit_log` (0002) and is created in `0004_integrity`. The case-fold `variant_key` collision (`M/Navy` vs `m/navy`) is proven with the 0004 variant guard, which writes the key; 0001 has the unique index on stored keys | [Canon] + [ADR-0006/0007] + [Site] + [Proposed] |
| `0002_listing_pipeline` | `rules_revision_seq`; the 11 Canon tables (membership FKs, nullable `audit_log.tenant_id`, rules key + promoted columns, `marketplace_accounts` settings/status + anchor, `images` colourway/metadata/status, `brand_chunks.updated_at`, `performance` key, `agent_runs` trigger CHECK + index); **+** `review_decisions`, `batches`, `listing_items`, `human_tasks`, `listing_issues` (**16 tables**); listings, listing_versions and validation_runs columns; template pin columns without FKs; soft `job_id` columns | [Canon] + [Site] + [Fix] + [Proposed] |
| `0002b_brand_chunks_hnsw` | HNSW + partial index, AUTOCOMMIT; asserts pgvector ≥ 0.8.2 | [Canon ADR-0003] |
| `0003_ops_tables` | the 6 Canon tables (`job_runs` + kinds + `batch_id` FK; `category_templates` versioned) **+** `oauth_states`, `rate_limit_counters`, `listing_submissions`, `publish_field_results`, `attribute_definitions`, `attribute_columns`, `category_attributes`, `marketplace_error_map` (**14 tables**); then `ADD CONSTRAINT … NOT VALID` + `VALIDATE` for `li_error_map_fk`, the `validation_runs` template pin and `listing_versions.category_template_id` (empty tables, instant). FKs into `job_runs` come only from this revision | [Canon] + [Canon ADR-0004/0005] + [Site] + [Proposed] |
| `0003b_procrastinate` | procrastinate's shipped schema (3.10) + grants. [S8] The 3.10.0 `schema.sql`, vendored byte for byte as `apps/api/alembic/sql/procrastinate-3.10.0-schema.sql` (a test compares it with the pinned library), then the spike's GRANT loop: EXECUTE for `app_rw` on every non-trigger `procrastinate%` function; the downgrade drops every `procrastinate_%` table, function and type | [Canon ADR-0004]; [Pending spike] |
| `0004_integrity` | **+ `listing_status_transitions`** (platform) + 63-row seed; `audit()` + its grant (moved from 0001, S6); `lv_guard`, append-only (purge-aware), table-driven `listings_status_guard`, `li_guard`, `ls_guard`, `facts_guard`, variant + `variant_matrix_guard` + deferred matrix check, colour-image guard, `listing_issues_guard`, `human_tasks_guard`, review bulk backstop, rules/template/error-map/dictionary guards, job guards + publish gate + reaper edges, last-owner guard; REVOKEs, column grants; display functions + 2 views; `purge_tenant()`, `redact_user()`, `prune_*()`; `set_tenant_lifecycle()`, `expire_trials()` **[S10] Built** in `apps/api/alembic/sql/0004/` (ordered `NN_name.up.sql`/`.down.sql` pairs); `audit(p_tenant_id, p_actor_type, p_actor_user_id, p_action, p_entity_type, p_entity_id, p_before, p_after, p_reason, p_request_id, p_job_id, p_ip, p_actor_email) RETURNS void`. `facts_guard` and `app.cli dictionary sync` move out to S13's ledger-claimed revision `0007_facts_guard` (S13b, **Built**: PRV01-PRV03 on changed keys, a malformed map left to the 0001 CHECK), after the dictionary loads in CI. SQLSTATEs DATABASE.md leaves unnamed: `OWN01` last owner (→ `LAST_OWNER_REQUIRED`), `REV01` bulk backstop, `GRD01` every other guard refusal (→ `INTERNAL_ERROR`); `LST02` carries CONSTRAINT `paused` or `archived`; `VAR01`/`VAR02` → `VARIATION_INVALID`/`VARIANT_MATRIX_INCOMPLETE`. Purge and prune GUCs: `app.purge_tenant`, `app.prune_table` (a regclass), `app.redact_user`. | [Canon] + [Site] + [Proposed #6] (ADRs before 0004) |
| `0005_rls` | ENABLE + FORCE, 3-policy template on every tenant table, including the 14 new ones: `tenant_memberships`, `invitations`, `brand_profiles` (works because tenant_id is its PK), `business_parties`, `product_colourways`, `variant_matrix_cells` (0001); `review_decisions`, `batches`, `listing_items`, `human_tasks`, `listing_issues` (0002); `oauth_states`, `listing_submissions`, `publish_field_results` (0003). The catalog assertion (RLS forced on every table with `tenant_id`) is the real check, not this list. Plus identity branches, `jr_by_id`, and the 5 `rules` policies (§5.2); platform tables allowlisted; staging first; the Canon "settings flag" → a migrator-run emergency DISABLE script, kept 1 week. **[S10] Built** in `apps/api/alembic/versions/0005_rls.py`: the template policies `t_tenant`, `t_platform`, `t_migrator`; branches `users_self`, `users_login`, `users_signup` (INSERT on the login email), `users_teammates`, `memberships_own`, `tenants_switcher`, `refresh_tokens_hash`, `refresh_tokens_own`, `invitations_hash`, `oauth_states_hash` (on `state_hash`), `jr_by_id`, all SELECT-only but signup; `rules_read`, `rules_write`, `rules_toggle`; `audit_read`, `audit_insert`. The script is `scripts/db/rls_emergency_disable.sql` | [Canon] + [Fix] |
| `0006_oauth_pending` | **[S15]** `oauth_states` pending columns `token_enc`, `kms_key_version`, `seller_id`, `region`, `scopes`, `token_expires_at` (nullable, no default); the 3 CHECKs `ck_oauth_states_pending_complete`, `_no_verifier`, `_bounds` (`NOT VALID` + `VALIDATE`); 0005's SELECT-only `oauth_states_hash` replaced by `oauth_states_hash_select` + `oauth_states_hash_delete` with `token_enc IS NULL`. No `marketplace_accounts` change (the global seller key is 0002's `uq_marketplace_accounts_marketplace_seller_id`). Downgrade deletes pending rows and restores 0005's policy. S15 merged before S13b, so it holds 0006 and S13b's `facts_guard` takes 0007 | [Proposed] (R1) |
| `0009_analytics_trace` | **[S23]** `job_runs.traceparent text` (nullable) + CHECK `ck_job_runs_traceparent_format` (NOT VALID, then validated in its own transaction); 4 analytics read indexes built `CONCURRENTLY` (each after `DROP INDEX CONCURRENTLY IF EXISTS`): `ix_listing_versions_tenant_id_created_at_generated (tenant_id, created_at) WHERE origin IN ('generation','regeneration')`, `ix_review_decisions_tenant_id_decided_at (tenant_id, decided_at) INCLUDE (decision)`, `ix_validation_runs_tenant_id_created_at_first_pass (tenant_id, created_at) INCLUDE (passed, marketplace) WHERE source = 'rules_engine' AND attempt = 1`, `ix_listing_submissions_tenant_id_responded_at (tenant_id, responded_at) INCLUDE (outcome, marketplace) WHERE responded_at IS NOT NULL`. Claimed in parallel with S21's `0008_publish_retry_condition`; re-parented onto it at rebase. **Built** | [Proposed] S23 |
| `0011_mfa_lockout` | **[DPP-1]** the five lockout and password-age columns on `users` and `users_auth_state_guard`; `app_begin_auth_attempt`, `app_note_auth_failure`, `app_clear_auth_failures` (SECURITY DEFINER) and `app_challenge_hash()`; the four per-user MFA tables (§5.1) under forced RLS; `refresh_tokens.amr` and `mfa_at`; the two CHECKs on existing tables validated after the main commit; `redact_user` and `purge_tenant` redefined to clear the four tables (§9). Down restores the 0004 erasure bodies first. Google sign-in moves to 0012 | [Decided by the user, 2026-10-27; ADR-0021 proposed] |
| `0011b_account_purge` | **[DPP 1.7]** `purge_marketplace_account(t, a, force)`, migrator only: deletes the listings still linked to one marketplace account with their trees (submissions included), its human tasks and the account row, 20 days after a revoke or a disconnect; one tombstone; returns the submission object keys (§9). `ls_guard` lets a reconnect of the same seller move a listing's submissions to the new account (`UPDATE (marketplace_account_id)` for app_rw). Called daily by `app.workers.maintenance` | [Proposed 2026-10-28, PR #66] |
| `0012_google_signin` | **[Google sign-in]** `users.google_sub` (partial unique index `uq_users_google_sub`, built CONCURRENTLY) and `users_credential_guard` (only migrator writes `google_sub`, `auth_provider`, `email_verified_at`); `signup_requests.verified_via` (`google` or NULL, set once at insert); `mfa_challenges.link_google_sub` (a link that waits for the password sign-in to finish) and `ck_mfa_challenges_amr` accepting `fed`; the platform table `login_flows` under forced RLS keyed on `app.token_hash` (§5.1); the definers `app_google_user`, `app_create_google_applicant`, `app_link_google_sub`, `app_unlink_google_sub`, `app_prune_login_flows`; `redact_user` and `purge_tenant` redefined to clear `google_sub` and the user's flows (§9) | [Decided by the user, 2026-10-30; ADR-0020 proposed] |
| `0013_trusted_devices` | **[Trusted browsers]** the platform table `trusted_devices` under forced RLS keyed on `app.user_id` (§5.1) with `trusted_devices_guard` (the admin 7-day cap, token-only updates, `prev_token_hash` on rotation); `mfa_challenges.trust_device`; `refresh_tokens.device_id` and `device_auth_at`; the definer `app_prune_trusted_devices`; `redact_user` and `purge_tenant` redefined to delete the user's trusted browsers (§9) | [Decided by the user, 2026-10-30; ADR-0023 proposed] |
| `0014_product_type_definitions` | **[DW2]** the platform table `product_type_definitions` (§5.2): SELECT only for the app roles, `product_type_definitions_guard` (content immutable, only `is_current` moves, no DELETE), `ptd_version_key` and `ptd_one_current`; `audit_allowlist` gains `product_type_definition` | [Ledger claim approved by the user, 2026-11-03] |
| `0018_image_generation` | **[SI7, ADR-0030 proposed]** the tenant table `image_candidates` (§5.2) with the partial cache index and RLS; `images` write-once provenance (`origin`, `parent_image_id`, `candidate_id`, `images_provenance_guard`); `ck_job_runs_entity_type` gains `image_candidate` (NOT VALID, then VALIDATE); `audit_allowlist('image_candidate')` = `{kind, status}`; `purge_tenant_order()` deletes `image_candidates` first. Chained on the single head at build (`0015_image_public_copies`; re-chained at merge after 0016/0017) |
| `0019_gender_baby` | **[SI8]** `ck_products_gender` re-added `NOT VALID` with `baby` (six values), validated in an autocommit block; the downgrade refuses while a `baby` row exists, then restores the five-value CHECK. Chained on the single head at build (`0015_image_public_copies`), re-chained at merge onto `0017_team_access`, then onto `0020_status_truth` (the single head on main after SI9) | [Ledger claim: Tech Lead via chat, 2026-11-07, V1 delegation] |
| `0020_status_truth` | **[SI9]** `ck_published` also allows `marketplace_state = inactive` (not buyable); `listing_display_status` and `listing_status_display.human_action_required` map `(published, inactive)` to `human_action_required`; `products.photo_rejections` with `photo_rejections_valid()`. Downgrade refuses while a `(published, inactive)` row exists | [Claimed 2026-11-07 under the V1 delegation; CANON.md ledger row] |
| `0021_ai_credit_state` | **[SI10]** the platform table `ai_credit_state` (one seeded row, §`ai_credit_state` above) under RLS ENABLE + FORCE with column UPDATE for app_rw; `ai_credit_state_guard` (GRD01 unless migrator, a superuser or a platform admin acting as itself); `app_ai_credit_auto_clear(numeric)`, the worker's SECURITY DEFINER clear. Chained on the single head at build (`0015_image_public_copies`), re-chained at merge onto `0018_image_generation`, then onto `0019_gender_baby` (the single head on `main` after SI8) |
| `0022_autonomous_resolution` | **[SI11, ADR-0028]** event `auto_fix` with 9 worker edges (`auto_fix` -> generating; `corrections_exhausted` -> blocked from validated, needs_review, failed); `listings.remote_check_version_id/status/at` (the marketplace dry run, `pending|clean|issues|failed`); the tenant table `listing_repairs` (adapter-side repairs, one live per listing+item+attribute, one try per listing+issue key+rule, retire once); `listing_repair` audit entity; the platform view `marketplace_error_catalog` (app_platform_ro only). Preview issues are `amazon_adapter` rows whose key ends `|preview`; a live sync never closes them. Downgrade refuses while an `auto_fix` row or a repair exists. Chained on `0021_ai_credit_state` (re-chained from `0020_status_truth` at the 2026-11-08 merge of main) | [Claimed 2026-11-08 under the V1 delegation; CANON.md ledger row] |
| `0023_image_role` | **[SI12]** `images.role` (`back\|close_up`, only on a `secondary` image; `ck_images_role` NOT VALID, then VALIDATE) and `images_one_role` (one live holder per product, colourway and role); `ck_job_runs_entity_type` gains `size_chart_read` (NOT VALID, then VALIDATE); `GRANT SELECT (role)` to `app_ro`, `app_platform_ro`. No allow-list or purge change. The downgrade refuses while a role or a `size_chart_read` job exists. Chained on `0022_autonomous_resolution` (re-chained from `0021_ai_credit_state` at the 2026-11-08 merge of main) | [SI12] |
| `0025_jobruns_budget_idx` | **[V1 hardening #10]** two partial `job_runs` indexes for the AI budget admission (`app/repositories/budget.py`): `ix_job_runs_budget_started_at` `(started_at) INCLUDE (tenant_id, cost_reserved_usd)` and `ix_job_runs_budget_tenant_started_at` `(tenant_id, started_at) INCLUDE (cost_reserved_usd)`, both `WHERE kind IN ('listing_generate', 'brand_embed', 'image_compliance')`, built CONCURRENTLY. Chained on `0023_image_role` (re-chained from `0022_autonomous_resolution` at the 2026-11-08 merge of main) | [Claimed 2026-11-08 under the V1 delegation; CANON.md ledger row] |
| `0026_invitee_email_unverified` | **[V1 hardening #12]** `users.email_unverified boolean NOT NULL DEFAULT false`: set on an account an invite accept creates with a password (a copied link proves no address), cleared by a Google sign-in with the same verified email; such an account cannot approve, in the API and in `lv_guard()` (MKC01; redefined here from 0004's body). SELECT for the read-only roles. Chained on `0025_jobruns_budget_idx` | [Claimed 2026-11-08 under the V1 delegation; CANON.md ledger row] |
| `0024_brief_gaps` | **[SI13]** `ck_listing_repairs_rule` gains `fill_variant_axis`, `ck_job_runs_entity_type` gains `error_proposal` (both NOT VALID, then VALIDATE, lists from the head); `audit_allowlist` gains `marketplace_error_proposal` {`status`}; the platform table `marketplace_error_proposals` (below) with its drafting guard and column grants. No transition edge: a rejected listing is recategorised in place and its regenerate (`failed -> generating`) voids the approval. The downgrade refuses while a proposal, a `fill_variant_axis` repair or an `error_proposal` job exists. Chained on `0026_invitee_email_unverified` (re-chained from `0023_image_role` at the 2026-11-09 merge of main) | [SI13] |
| `0027_v1_1_assist` | **[SI14]** `products.category` DROP NOT NULL and `ck_products_typed_facts_sourced` rebuilt (category sourced only when set); `products.category_suggestion` behind `category_suggestion_valid()`; `ck_human_tasks_kind` gains `category_review` with `ck_human_tasks_category_review` and the partial unique `human_tasks_one_category_review`; `ck_job_runs_entity_type` gains `category_suggestion` and `column_map` (lists from the head); the tenant table `import_column_maps` (above); `imports.column_map_id`; `purge_tenant_order()` gains `import_column_maps`. Expand only, one transaction. The downgrade refuses while a NULL-category product, a `category_review` task, a `category_suggestion` or `column_map` job, or a column map exists. Chained on `0024_brief_gaps` | [SI14] |
| `0032_owner_self_approval` | **[ADR-0031, owner decision 2026-11-11]** `tenants.owner_self_approval boolean NOT NULL DEFAULT false` (app_rw UPDATE on it) and `listing_versions.self_approved boolean NOT NULL DEFAULT false` (written only by `lv_guard`; `ck_listing_versions_self_approved`; `ck_maker_checker` admits a self-approved row); `lv_guard()` redefined from 0026's body: an active owner in the chain passes while the setting is on, and the guard marks the approval; `audit_allowlist` from 0024's body plus `tenant` {`owner_self_approval`}. Expand only, one transaction. The downgrade refuses while a self-approval exists. Chained on `0028_photo_read_on_upload` (0029 is held by #155; re-chain on whichever merges second) | [Claimed 2026-11-11 under the owner decision; CANON.md ledger row] |
| `0028_photo_read_on_upload` | **[V1.1]** `ck_job_runs_entity_type` gains `photo_facts_read` (an `image_compliance` job about a product: the photo read on upload; NOT VALID, then VALIDATE, list from the head). Expand only, one transaction. The downgrade refuses while a `photo_facts_read` job exists. Chained on `0027_v1_1_assist` | [V1.1] |
| `0029_admin_google_link` | `app_link_google_sub(uuid, text)` (0012) redefined without `AND NOT u.is_platform_admin`: a platform admin may link a Google account through the password-and-code link step (ADR-0020 amendment, 11 Nov 2026; the admin's Google sign-in always asks the Kuinn code). Expand only, one transaction, no table change. The downgrade refuses while a platform admin has a linked Google account, then restores 0012's body. | Admin Google |
| `0030_candidate_cache_accepted` | **[ADR-0030 amendment, 11 Nov 2026]** `uq_image_candidates_cache` rebuilt CONCURRENTLY (temporary name, old dropped, renamed back) with `status <> 'accepted'` added to its predicate: an accepted candidate no longer holds its cache key, so the same pixels after its image was deleted or replaced, or for another colourway, get a new candidate. No table change. Downgrade refuses while an accepted row shares its cache key with another covered row. |
| `0031_signup_status_handle` | **[ADR-0019 amendment]** `signup_requests.status_handle_hash bytea` (sha256 of the applicant's opaque status handle) and `status_handle_expires_at timestamptz` (`ck_signup_requests_status_handle`: both or neither, 32 bytes; NOT VALID, then VALIDATE); `uq_signup_requests_status_handle_hash` (partial, CONCURRENTLY); `sr_handle_select` (app_rw reads the row whose live hash is `app.token_hash`); the SECURITY DEFINER `app_set_signup_status_handle(uuid, bytea)` (the caller's own pending request, 30 days); `signup_requests_status_handle_guard` (BEFORE INSERT: only migrator or a superuser may insert either handle column, GRD01). Not granted to the read-only roles; no app_rw UPDATE. Chained on `0029_admin_google_link` | [Claimed 2026-11-11 under the V1 delegation; CANON.md ledger row] |
| `0033_brand_voice` | **[V1.1]** `brand_profiles.brand_voice jsonb` (the seller's "Tell Kuinn about your brand" answers; a JSON object of at most 64 KiB by `ck_brand_profiles_brand_voice`, NOT VALID, then VALIDATE; shape and caps in the API's `BrandVoice`) and `audit_allowlist('brand_profile')` gains `brand_voice` (changed field names only). Expand only, one transaction. The downgrade refuses while a voice is stored. Chained on `0029_admin_google_link` | [V1.1] |
| `0034_sku_counters` | **[Feedback 11 Nov]** The tenant table `sku_counters` (`code` `<BRAND>-<CATEGORY>`, `last_value` only ever raised; UNIQUE `(tenant_id, code)`; FORCE RLS on the plain template; no DELETE for app_rw) behind `POST /api/v1/skus/suggestion`, and `purge_tenant_order()` plus `sku_counters`. Expand only, one transaction. The downgrade refuses while a counter exists. Chained on `0029_admin_google_link` | [Feedback] |
| `0042_v2_listing_health` | **[V2 M1-03]** ONE revision (Appendix B). Step 00 first, in an autocommit block: both `job_runs` budget indexes rebuilt CONCURRENTLY with `health_scan` among the reserving kinds. Then one transaction: the platform tables `evaluation_dimensions`, `evaluation_checks` (versioned by `checks_version`, content immutable, never deleted; `audit_allowlist` gains `evaluation_checks`); the tenant tables `listing_snapshots`, `health_scans` and `health_check_results` (append-only, `listing_health_append_only()`), `health_issues`, `optimization_versions` (forward-only guard), each under the 0005 RLS template with composite tenant FKs; `purge_tenant_order()` and `purge_marketplace_account()` with the five tables; the vocabulary CHECKs widened for contract 3.0.0 and `job_runs_set_queue()` sending both scan kinds to `scan`. Downgrade refuses while V2 rows or values exist. | Claimed 2026-12-05 (user via chat; Canon ledger); applied in prod 2026-12-07 |
| `0045_v2_bulk_draft` | **[V2 M3-05, v2-2]** One transaction with `lock_timeout = '5s'`: `ck_batches_item_count` becomes per kind (`item_count >= 1 AND (item_count <= 200 OR (kind = 'generate' AND item_count <= 20000))`), dropped and added again under the same name NOT VALID, then validated. Then in an autocommit block: `ix_job_runs_waiting_generate` on `job_runs (tenant_id, queued_at, id) WHERE kind = 'listing_generate' AND status = 'queued' AND queue_job_id IS NULL`, built CONCURRENTLY after `DROP INDEX CONCURRENTLY IF EXISTS`. Chained on `0042_v2_listing_health`. Downgrade drops the index, refuses while a batch over 200 items exists, then restores the 1..200 CHECK. | Claimed 2026-12-05 (user via chat; Canon ledger); applied in prod 2026-12-07 |
| `0046_v2_week1_v11` | **[V2 Week 1 v1.1, items 3-7]** ONE expand-only revision (Appendix C), `lock_timeout = '5s'` in every phase. Phase A (autocommit, idempotent): nullable `agent_runs.marketplace|feature|sku`, five `health_scans` compliance summary columns, `listing_snapshots.field_digests|normalised_errors` and its marketplace CHECK widened to five, each CHECK NOT VALID then validated; the `evaluation_*` marketplace CHECKs widened to five; the `validated` fix state and `validated_at`; `uq_optimization_versions_open` rebuilt CONCURRENTLY with `validated`, same name; the fix key `(tenant_id, id, listing_id)` built CONCURRENTLY. Phase B (one transaction, no ACCESS EXCLUSIVE on an existing table): `marketplace_capabilities`; the fix guard; `fix_events` (append-only, log triggers); `batch_items`; both purges; the FKs to `listings`, `listing_versions`, `products` and `batches`, then the fix FK, backfill and log triggers, last. No `listings` change. Downgrade refuses while any v1.1 row or value exists. Chained on `0045_v2_bulk_draft`. | Claimed 2026-12-08 (pending owner sign-off; Canon ledger); applied in prod 2026-12-08 |
| `0049_v2_unknown_scan_refresh` | **[V2 Week 1 P0-1, P0-3; owner-approved values 10 Dec]** Expand only, no column, table or grant, `lock_timeout = '5s'` in every phase. Phase A1 (autocommit, idempotent, one `DROP CONSTRAINT IF EXISTS` plus `ADD ... NOT VALID` statement per table): `ck_health_scans_band` takes `insufficient_data` (`band` holds the overall band), `ck_health_scans_compliance_state` takes `unknown`, `ck_listing_snapshots_origin` takes `scan_refresh`; `ck_health_scans_content_band` is unchanged. Phase A2 (autocommit): each validated under SHARE UPDATE EXCLUSIVE. Chained on `0046_v2_week1_v11` (0047 and 0048 stay reserved and chain after it). Downgrade (local and CI only) refuses (GRD01) while a row holds a new value, then restores the 0042 and 0046 lists. | Claimed 2026-12-10 (Canon ledger); applied in prod 2026-12-10 17:22 UTC (`aimos-migrate-5f4mh`) |
| `0047_v2_market_data` | **[V2 Week 2]** ONE expand-only revision (Appendix D), `lock_timeout = '5s'` in every phase. Phase A (autocommit, idempotent): A1a `listing_issues.acknowledged_at|acknowledged_by_user_id` with `ck_listing_issues_acknowledged` (both or neither) NOT VALID; A1b `fk_listing_issues_acknowledged_by_user_id` to `tenant_memberships` NOT VALID in its own statement, only when absent; A2 validates both; A3 `ix_listing_snapshots_account_created` CONCURRENTLY. Phase B (one transaction): the append-only tenant table `listing_keyword_sets`; both purges take it; its FKs last (`tenants` first). No `comparables`, no prune function, no `digest_version`. Downgrade refuses while a keyword set or an acknowledged alert exists. Chained on `0049_v2_unknown_scan_refresh` (re-chained 11 Dec; was `0046_v2_week1_v11`). | Claimed 2026-12-09; owner sign-off 2026-12-14 (in chat; Canon ledger) |
| `0048_v2_category_registry` | **[V2 Week 3, v2-7 P4]** Expand only (Appendix E), one transaction, as migrator, `lock_timeout = '5s'`. The reserved name keeps its number; it holds the tenant table `category_requests` only (the seller's own words for a category Kuinn does not offer, at most one row per product); the reserved `category_registry` **table** is not created. Steps `sql/0048/01..04`: the table with no FK (CHECKs, the partial unique per product, the FK-side indexes, `set_updated_at`, app_rw SELECT, INSERT and UPDATE of `words`, `words_key`, `updated_at` only, read roles see every column but `words` and `words_key`, RLS on the 0005 template); `purge_tenant_order()` is 0047's body plus `category_requests` ahead of `products`; then its FKs, `tenants` first, then `products` and `tenant_memberships`, NO ACTION but `tenants`. `purge_marketplace_account()` is untouched (no account FK). Last, the staff aggregate `category_request_counts(since)` (v2-7 CODE-PLAN B7): migrator-owned SECURITY DEFINER, pinned search_path, EXECUTE for app_platform_ro only, the keys at least two tenants typed with their counts and the rest folded into one row, no tenant, product or member id. Downgrade (local and CI only) refuses (GRD01) while a request exists, then restores 0047's purge body byte for byte. Chained on `0047_v2_market_data`. | Claimed 2026-12-14 (owner sign-off in chat; Canon ledger) |
| `0050_v2_competitor_snapshots` | **[V2 Week 3, v2-6 W3CA-08, 10, 11]** Expand only (Appendix F), one transaction, as migrator, `lock_timeout = '5s'`. The reserved name keeps its number; it holds the tenant table `comparables` only (one stored competitor refresh of a listing: up to 10 other sellers' products of the same product type, the seller's own item and the search terms, each in the frozen competitor model's JSON, prices kept exactly as given as amount text plus currency, no money column). The v2-6 gaps columns and their `health_scans` FK are left out (W3-ADV-PRE, Q14). Steps `sql/0050/01..04`: the table with no FK (CHECKs: `items` at most 10, `query` at most 3, `items`/`own`/`query` each at most 256 KiB, the ASIN pattern, the pricing state, the closed `cannot_measure` list; `UNIQUE (tenant_id, job_run_id)`; the listing and account indexes; app_rw SELECT, INSERT and DELETE, no UPDATE; the read roles see every column but `items`, `own`, `query` and `pricing`; RLS on the 0005 template); `purge_tenant_order()` is 0048's body plus `comparables` right after `listing_keyword_sets`; `purge_marketplace_account()` is 0047's body (0048 does not touch it) plus one counted `comparables` DELETE (a doomed listing's sets or the account's) before the job, listing and account deletes, and its lease check and job DELETE also match the doomed listings' `competitor_refresh` jobs by `entity_id` (their `listing_id` is NULL); then its FKs, `tenants` first, then `listings` (CASCADE), `marketplace_accounts` (NO ACTION) and `job_runs` (`SET NULL (job_run_id)`). Downgrade (local and CI only) refuses (GRD01) while a set exists, then restores both purge bodies byte for byte. Chained on `0048_v2_category_registry`. | Claimed 2026-12-14 (owner approval in chat; Canon ledger) |
| `0052_v2_fix_not_applied` | **[V2 fix, prod bug]** Expand only (Appendix G), as migrator, `lock_timeout = '5s'` in every phase, no column, table or grant: the event `fix_not_applied` in `ck_listings_last_event` and `ck_listing_status_transitions_event`, `failed -> failed` on that event only in `ck_listing_status_transitions_moves`, and 4 worker edges (`generating -> blocked`, `generating -> failed`, and from `generation_failed` `failed -> blocked` and `failed -> failed`). Chained on `0050_v2_competitor_snapshots`. | Applied in prod 2026-12-18 (#268; Canon ledger) |
| `0051_v2_fee_tables` | **[V2 Week 4, v2-6 PROFIT-06a..c]** Expand only (Appendix H), one transaction, as migrator, `lock_timeout = '5s'`. The reserved name keeps its number; it holds the tenant table `fee_tables` only (a brand's own fee table per marketplace and category; tenant-owned, nothing seeded, a missing pair reads `not_set`). Steps `sql/0051/01..04`: the table with no FK (`id` with no default; `UNIQUE (tenant_id, marketplace, category)`; the marketplace CHECK takes all 5 `Marketplace` values; `category` a slug; `rules` an opaque jsonb object of at most 16 KiB; `version >= 1`; app_rw SELECT, INSERT and UPDATE of `rules`, `version`, `updated_by`, `updated_at` only, no DELETE; the read roles see every column but `rules`; RLS on the 0005 template); `audit_allowlist()` is 0046's body plus `fee_table`; `purge_tenant_order()` is 0050's body plus `fee_tables` last; then its FKs, `tenants` first, then `tenant_memberships`. `purge_marketplace_account()` is untouched (no account FK). Downgrade (local and CI only) refuses (GRD01) while a fee table exists, then restores both bodies byte for byte. Chained on `0052_v2_fix_not_applied` (re-parented from `0050_v2_competitor_snapshots` because 0052 shipped first). | Claimed 2026-12-18 (decision 33 and the owner's 18 Dec delegation, Q37 and Q48; Canon ledger) |
| `0054_v2_product_research` | **[V2 Week 2, T10]** Expand only (Appendix I), one transaction, as migrator, `lock_timeout = '5s'`: a stored research (`comparables`) can belong to a product with no listing. Steps `sql/0054/01..03`: `listing_id` may be NULL, `product_id` and `own_price` are new and nullable, exactly one owner (`ck_comparables_owner`), `own_price` an object of at most 1 KiB, `ix_comparables_product`, the read roles see `product_id` and never `own_price`; `purge_marketplace_account()` is 0050's body that also finds a `competitor_refresh` job by the account its payload names; then the FK to `products` (CASCADE). `purge_tenant_order()` and `audit_allowlist()` are untouched. Downgrade (local and CI only) refuses (GRD01) while a set has a product or an own price, then restores 0050's account purge byte for byte. Chained on `0051_v2_fee_tables`. | Claimed 2026-12-28 (the owner's yes; Canon ledger) |
| `0035_variant_photo_match` | **[V1.1]** `ck_job_runs_entity_type` gains `photo_match` (an `image_compliance` job about one image: does the photo show this product in its colour; NOT VALID, then VALIDATE, list from the head). The verdict, scores, reason, `checked_at` and the seller's keep (who, when) live in `images.metadata.photo_match`, fenced on the clean hash and the match key. Expand only, one transaction. The downgrade refuses while a `photo_match` job exists. Chained on `0032_owner_self_approval` | [V1.1] |
| `0036_section_locks` | **[Client feedback 14]** `listings.locked_paths text[] NOT NULL DEFAULT '{}'` (the paths the seller edited; no regenerate changes them; `ck_listings_locked_paths` at most 256) and `agent_runs.run_reason` / `agent_runs.run_scope` (why a generation job's model call ran and the paths it could change; CHECKs NOT VALID, then VALIDATE). Expand only, one transaction, constant default (no rewrite). Chained on `0032_owner_self_approval` | [Client feedback] |
| `0037_signup_info_request` | **[ADR-0019 amendment, client item 2]** `signup_requests.info_question text`, `info_asked_at timestamptz`, `info_reply text`, `info_replied_at timestamptz` (`ck_signup_requests_info`: each text with its time, a reply only after a question, each 1..1000 characters; NOT VALID, then VALIDATE); app_rw UPDATE on the two question columns only (a platform admin through `sr_admin`); `signup_requests_info_guard` (BEFORE INSERT OR UPDATE OF the question columns: no info column at insert, and one question, by a platform admin, on a pending request; GRD01; migrator and superusers exempt); the SECURITY DEFINER `app_reply_signup_info(bytea, text)` (the one reply on the request whose live status handle has this sha256: `replied`, `same`, `conflict` or `not_found`). The request stays `pending`: no status, index or CHECK on `status` changes. Not granted to the read-only roles. Chained on `0036_section_locks` | [Claimed 2026-11-11 under the V1 delegation; CANON.md ledger row] |
| `0038_d5` | **[Client item 20, V1 delegation]** `tenants.auto_fix_enabled boolean NOT NULL DEFAULT true` (the brand setting "Let Kuinn fix safe listing errors automatically"; app_rw UPDATE on it; only an active owner changes it, after a step-up); `audit_allowlist` from 0033's body plus `tenant` {`auto_fix_enabled`}. Expand only, one transaction, catalog-only add. Chained on `0037_signup_info_request`; the release train renumbers it | [Claimed 2026-11-12 under the V1 delegation; CANON.md ledger row] |

```mermaid
flowchart LR
  B0["0000 bootstrap.sql - superuser"] --> M1["0001 core tenancy - 9 tables"]
  M1 --> M2["0002 listing pipeline - 16 tables"]
  M2 --> M2B["0002b HNSW"]
  M2B --> M3["0003 ops - 14 tables"]
  M3 --> M3B["0003b procrastinate"]
  M3B --> M4["0004 integrity - 1 platform table, guards, views"]
  M4 --> M5["0005 RLS - staging first"]
  M5 --> MN["0006 onward - expand/contract, ids claimed in the Canon first"]
```

**CI** (`docs/RULES.md` §8; EXECUTION-PLAN.md §4.4): bootstrap → upgrade → `alembic check` → downgrade → upgrade → **the dictionary load** (`app.cli dictionary sync`, idempotent) → pytest, with the isolation job running as `app_rw`; the suites load the templates, rules and error-map rows they need themselves. Rev 2 ran the dictionary sync before the downgrade, so pytest started with an empty dictionary and `facts_guard` raised `PRV02` on every product write. **The deploy Cloud Run job** (`APP_ROLE=migrate`) runs `db migrate` → `dictionary sync` → `rules load` → `templates load` after every `upgrade`, each idempotent and each from a file in the image (`rules.seed.json`, `app/db/seed_data/platform_templates.json`), so a fresh environment is never left without its dictionary, rules or templates. Rules load before templates: generation is gated on a current template only, so a failed rules load leaves no category generatable. **[SI9 B2]** then `errors load` (the Amazon map, `app/db/seed_data/error_map.amazon.json`, the CLI default), last, so a refused error-map file fails the job loud. `make bootstrap` runs the image's migrate role twice. The v1 transition seed stays in 0004 because the guards read it. **squawk** on the rendered SQL, `0003b` included [Decided #5]; rules in §8.3.

**Proposed catalog assertions** (what `alembic check` can't see): RLS forced, with its policies, on every tenant table; `app_rw` has no UPDATE or DELETE on append-only tables and no write on platform tables; no function executable by PUBLIC; the helper grants exist; `app_rw` holds no EXECUTE on migrator-only functions; every SECURITY DEFINER function has a `search_path`; `app_platform_ro` and `app_ro` hold no privilege on any column matching `(token|hash|password|secret|verifier|_enc)$`, the party contact columns, `gstin`, `import_rows.raw_row` or `human_tasks.answer|suggestions|evidence`; `purge_tenant()` covers every table with `tenant_id`, in an order that respects every FK, and every table appears in the retention map (§9); **no hard FK runs from a table with longer retention to one with shorter retention** (soft references instead, §1).

**Proposed CI tests** for the database backstops:
- purge: seed `--profile demo`, drive one listing to `approved` and `published`, run `purge_tenant(acme,'data')` then `'final'`; zero `acme` rows remain and `bharat`'s counts are unchanged;
- `kill -9` of a worker during generate and during publish (the reaper), and between the pending-submission COMMIT and the response (read-before-retry resolves it; no duplicate submission);
- two-connection races: approve vs deactivate, two owners demoting each other, a child insert vs a style soft-delete, two publish jobs on one listing (`ux_ls_open` lets exactly one win), two task answers on one product (no lost key);
- maker-checker property tests, including a partial regeneration after a human edit;
- the transition table is exhaustive; the display golden table; a 4th attempt is refused; the same payload after a rejection is refused (`SUB01`), and so is a patch that resends the same failed values; `ck_live_minimum` blocks LIVE without an id or sync time; a paused listing freezes status; a 200-item approve with one `MKC01` and one `needs_review` item;
- publishing ledger (rev 3): `sync_exhausted` → `resume_publish` yields exactly one new attempt; regenerate → approve → publish while the old submission is `accepted` supersedes it; permission denied → task answered → resume → exactly one new attempt (`human_resolution`), with the issue closed or recurred; a timeout after send leaves `pending`, and the next job resolves it by read before inserting; a fact changed after approval makes the publish job revalidate instead of sending, and `ls_guard` refuses a stale `facts_digest` (`SUB04`); a Flipkart family (no parent SKU) reaches LIVE;
- statement order: a publish that UPDATEs `listings` before inserting its job fails; a review decision made in an earlier transaction doesn't satisfy the guard;
- facts: `fact_map_valid` ↔ Pydantic golden test; an `ai` source on a critical key raises `PRV01`; after a key turns critical, a write to another key of a product holding an old `ai` value still succeeds; a prunable evidence ref without a snapshot fails the CHECK; two import rows with one `legal_name` and no address make one party; GTIN check digits and the EAN-13/GTIN-14 collision; the matrix is complete after an import; a soft-deleted child without its cell flipped raises `VAR02`;
- the BRD §21 walkthrough as an automated E2E (T8): lining asked once → answered → partial regeneration → approve → one size rejected → adapter remap → attempt 2 `changed_input` → Amazon LIVE while Flipkart shows PROCESSING;
- a limiter test with one request held open; the vector recall test (§5.5).

### 8.3 Expand/contract rules — [Decided 2026-09-27 #5]

Rollback means **redeploying the previous tag against the new schema**; there is no prod downgrade. So release N must work with release N−1's code.

```mermaid
flowchart LR
  N["Release N - expand: nullable column or table, index CONCURRENTLY, constraint NOT VALID, code writes both"] --> N1["N+1 - batched backfill via app.cli, VALIDATE, read new"]
  N1 --> N2["N+2 - stop touching old"]
  N2 --> N3["N+3 - contract: drop old"]
  RB["Rollback = redeploy previous tag"] -.-> N
```

- **Allowed in one release:** new tables; nullable or constant-default columns; `CREATE INDEX CONCURRENTLY`; `ADD CONSTRAINT … NOT VALID`, then `VALIDATE` in the next release; widening a CHECK (drop it, re-add it `NOT VALID`); a new CHECK function under a **new name** (a replaced function doesn't re-check existing rows); adding a transition-table row or a dictionary/template/error-map row, or widening a dictionary row (data, loaded by migrator).
- **Never in one release:** renames or type changes; dropping anything the previous tag still uses; narrowing a CHECK; removing a transition row; adding or tightening a guard trigger, an RLS policy or a column REVOKE before the code that satisfies it has shipped; changing a GENERATED expression (`colour_key`, `dedupe_key`; `job_runs.queue` and `error_code` are plain columns for this reason); a plain `SET NOT NULL` (use the validated-CHECK trick); **narrowing a dictionary row** (`is_critical` → true, `enabled` → false, fewer `allowed_sources` or `owner_levels`, a new `critical_override`): it is a guard tightening shipped as data, so it takes two steps, first the Rules Engine reports violations (its `rules_version` moves) and a backfill fixes them, then the narrowed row loads.
- **procrastinate upgrades** use its pre/post migration split. **Code writes a new vocabulary value one release after the schema accepts it.** **Every revision** starts with `SET lock_timeout = '5s'`; backfills are idempotent, batched `app.cli` commands.
- **squawk rules:** `require-concurrent-index-creation`, `constraint-missing-not-valid`, `adding-foreign-key-constraint`, `adding-not-nullable-field`, `changing-column-type`, `renaming-column`, `ban-drop-column`, `prefer-timestamp-tz`, `prefer-robust-stmts` [Proposed]. 0001–0005 may be exempted until the first prod tag.
- **0000 role changes survive a redeploy,** so they must be additive only.

## 9. Data lifecycle

**Backups [Canon ADR-0001] + [Proposed].**
- **Prod [Canon ADR-0001]:** Cloud SQL automated backups and **PITR 7 days** (enabled at creation), zonal. **[Proposed]:** backups kept 30 days, and a weekly logical export kept 35 days, satisfying ADR-0001's asia-south1 org policy: an asia-south1 bucket in a separate project with a retention lock, or an explicit exception for asia-south2 (open decision 3). **Staging:** 7 days + PITR.
- **Targets [Proposed]:** **RPO ≤ 5 min**; **RTO ≤ 2 h** for logical damage (clone, swap the secret, redeploy), **≤ 4 h** if the zone is lost (ADR-0001 is zonal; HA roughly doubles the cost; open decision 3).
- **Restore drills** before launch, then quarterly, into an isolated instance: check `alembic_version`, row counts, forced RLS, an `app_rw` login and one `token_enc` decrypt; restore the weekly logical export with `pg_restore` too (CHECK helpers must survive `search_path = ''`, §4). **KMS key versions** are never destroyed while any backup still uses them.

**Retention [Proposed; needs an ADR and counsel].**

| Data | Kept |
|---|---|
| Tenant business data (incl. `brand_profiles`, `business_parties`, `product_colourways`, `variant_matrix_cells`, brand `rules`) | life of the tenant, then purged |
| `audit_log` | 24 months proposed; never under 12 (DPDP log minimum, to confirm) |
| `agent_runs`, `validation_runs` | 13 months (append-only: migrator prune) |
| `review_decisions`, `listing_versions`, `batches` | life of the tenant |
| `listing_items`, `listing_submissions` (+ payload and raw-response objects), `publish_field_results`, `listing_publish` jobs | life of the listing; a listing linked to a marketplace account is deleted with its tree (submissions and objects included) 20 days after the account is revoked or disconnected; a reconnect of the same seller moves the listing and its submissions to the new account first (`purge_marketplace_account`, 0011b; Amazon DPP 1.7) |
| `listing_issues`, `human_tasks` | open: life of the listing; closed or terminal: 13 months (`prune_closed`); references between them are soft (§5.7), so pruning order doesn't matter |
| `job_runs` (other kinds) | 90 days (180 if `failed`/`dead_letter`), pruned by whole requeue chain |
| `listing_snapshots`, `health_scans`, `health_check_results`, `health_issues` (V2, 0042) | `HEALTH_SCAN_RETENTION_DAYS` / `LISTING_SNAPSHOT_RETENTION_DAYS` (default 400 days, floor 90; readiness Q7), pruned by the maintenance job's migrator step `listing_health_prune` while `LISTING_HEALTH_PRUNE_ENABLED` is true (off by default: the step deletes nothing) (`app/repositories/health_retention.py`; no function, no migration; `app_rw` holds no DELETE on any of them). Scans go with their results and issues, children first, and never: the newest scan or the newest `succeeded` scan of a target (a draft's listing; a snapshot's account and seller SKU), a scan a fix or a remaining keyword set names, a scan with an issue mirrored to an open Inbox row, the scan of an open monitor `HEALTH_SCORE_DROP` row's job and that scan's score-drop baseline (the newest earlier succeeded scan of the SKU on the same rubric that rated other content), or the `previous_scan_id` of a kept scan (transitively). Snapshots go one account at a time and never: the newest row of a SKU (by `fetched_at` and by `created_at`), its newest row older than the window, a row a remaining scan or keyword set or a live `health_scan` job names, or the drift-baseline rows (a Kuinn SKU's oldest row; for an adopted (import-rooted) listing of the SKU, the first row fetched at or after its `first_published_at`, the read it was adopted from; and, per last finished own publish, the last row at or before it, the first row after it and the rows inside the landing span) |
| `optimization_versions` (V2, 0042) | kept until the tenant or account purge (a fix is the record of a published change) |
| `listing_snapshots` first prunable row (V2) | rows are written since 2026-12-07 (status sync under `LISTING_HEALTH_ENABLED`), so the step deletes nothing before 2028-01 at the 400-day default (2027-03-07 if the owner sets the 90-day floor). The retention period itself is still the owner's pick |
| `listing_keyword_sets` (V2, 0047) | `LISTING_KEYWORD_SET_RETENTION_DAYS` (default 400, floor 90), the same migrator step, first; never the newest set of a listing (append-only: the `listing_health_append_only()` guard lets the DELETE through only under `app.prune_table`; `app_rw` holds no UPDATE or DELETE). The 24 h reuse copy never reaches a pruned set |
| `category_requests` (V2, 0048) | kept until the tenant purge (the data phase deletes them with the tenant's other rows); a product's row is replaced in place, never duplicated; a product's soft delete keeps it. No prune yet |
| `comparables` (V2, 0050, 0054) | the newest 10 sets per listing and per product (`ComparableRepository.add` prunes the older ones of the same owner in the same transaction; never the newest); all sets of a listing or a product go with it (CASCADE), the account purge or the tenant purge; a product that is only marked deleted keeps its sets until then; a pruned refresh job leaves `job_run_id` NULL |
| `fee_tables` (V2, 0051) | kept until the tenant purge (tenant settings); an account purge leaves them; a save replaces the rules in place and bumps `version`. No prune |
| `fix_events` (V2, 0046) | kept until the tenant or account purge (append-only: the `listing_health_append_only()` guard; `app_rw` holds no UPDATE or DELETE) |
| `batch_items` (V2, 0046) | life of the batch, i.e. of the tenant (kept after its `job_runs` are pruned; `job_run_id` is a soft reference); a listing delete clears only `listing_id` |
| `marketplace_capabilities` (V2, 0046) | forever (platform data; never deleted, superseded by a new version) |
| `imports`, `import_rows`, CSV objects | 90 days |
| `idempotency_keys` / `refresh_tokens` / `invitations` / inactive `brand_chunks` | 24 h / 7 d after expiry / 30 d / 30 d |
| `oauth_states` / `rate_limit_counters` | deleted hourly once expired, state and pending rows alike (S15 `oauth_states_prune`) / 5 min, deleted every minute |
| procrastinate jobs | succeeded: 7 days (`remove_old_jobs`); others follow `job_runs` |
| platform tables (`category_templates`, `rules` platform rows, `attribute_definitions`, `attribute_columns`, `category_attributes`, `marketplace_error_map`, `listing_status_transitions`) | kept; disabled, never deleted (runs pin them) |

**Pruning [Proposed].**
- **Where it runs.** The worker's periodic slots, and in every deployed environment the daily Cloud Run job `aimos-maintenance` (`python -m app.workers.maintenance`, Cloud Scheduler 03:00 IST): OAuth state prune, idempotency keys, `retention_daily` and the marketplace account purge, so retention never waits for the worker.
- **Fact evidence outlives its source rows.** Facts live for the life of the product, but `import_rows` go at 90 days and `human_tasks`/`agent_runs` at 13 months. So a Fact whose `evidence_ref` has a prunable kind carries an `evidence_snapshot` written with it (§5.6, enforced by `fact_map_valid`); after pruning the ref dangles harmlessly and the proof stays readable. Matrix cells' `import:<id>` refs may dangle the same way.
- **Mutable tables:** a daily task loops over tenants with `set_config` and deletes in batches of 1,000, children first (`import_rows`, `imports`, then `job_runs`), then `refresh_tokens` 7 days past `expires_at`, `invitations` 30 days after they closed (`coalesce(accepted_at, revoked_at, expires_at)`) and inactive `brand_chunks` 30 days after deactivation (`updated_at`) (`retention_daily`; audit DB-3).
- **`job_runs` chains** are deleted only when every member is terminal and past its cutoff; job references from longer-lived tables are soft, and `parent_job_id` is NO ACTION, so no SET NULL ever UPDATEs a terminal row.
- **Tables where `app_rw` has no DELETE** (`audit_log`, `agent_runs`, `validation_runs`, closed `listing_issues`, terminal `human_tasks`) are pruned only by the migrator-only `prune_audit_log(cutoff)`, `prune_append_only(regclass, cutoff)` and `prune_closed(regclass, cutoff)`, run from the Cloud Run job. The V2 listing-health tables are pruned by the maintenance job's migrator session directly (`listing_health_prune`, after the account purge): per tenant, batches of 1,000 in short transactions under `lock_timeout = '5s'`, each DELETE right after `set_config('app.prune_table', '<table>', true)`; the 0042/07 guard checks `session_user`, so a SECURITY DEFINER function could not do it. Each refuses a cutoff inside its table's floor and sets the prune GUC the triggers check. The §8.2 catalog assertion fails if a table is missing from this map.

**Tenant lifecycle and DPDP erasure** [Decided 2026-09-27 statuses; Proposed #6 purge; Fix KI-B "audit CASCADE vs append-only"]:

```mermaid
stateDiagram-v2
  [*] --> trial : staff creates tenant, invites owner
  [*] --> active : staff creates paid pilot
  trial --> active : plan set
  trial --> suspended : trial ended - expire_trials, or staff
  active --> suspended : non-payment or abuse
  suspended --> active : reinstated
  trial --> offboarded : staff offboards
  active --> offboarded : contract ends or erasure request
  suspended --> offboarded : not resolved
  offboarded --> active : reactivated before purge_after
  state "offboarded - data purged" as data_purged
  offboarded --> data_purged : purge_tenant data, after purge_after
  state "erased - platform tombstone only" as erased
  data_purged --> erased : purge_tenant final, after audit retention
  erased --> [*]
```

1. **Offboard.** `status='offboarded'`, `offboarded_at`, `purge_after` = + 30 days (proposed). Logins and jobs are refused; marketplace tokens are crypto-shredded immediately; listings are paused by the system.
2. **`purge_tenant(t, 'data')`**, migrator-only, from the Cloud Run job. It runs `SET CONSTRAINTS ALL DEFERRED` (listings ↔ listing_versions, item version pointers) and deletes every tenant table except `tenants`, `tenant_memberships` and `audit_log`, children first: `publish_field_results` → `listing_submissions` → `listing_items`; `listing_submissions` and `imports` before `job_runs`; `review_decisions` and `job_runs` before `batches`; `listing_issues` → `human_tasks`; `variant_matrix_cells` → `product_colourways`; `images`; products; `brand_profiles`, then `business_parties` (RESTRICT FKs). It nulls `actor_email` and `ip` in the tenant's audit rows, pseudonymises users with no other membership, and deletes the tenant's storage prefix (payload snapshots included).
3. **`purge_tenant(t, 'final')`,** after audit retention: deletes the audit rows, then the tenant (cascading to memberships), then orphaned users (`RESTRICT` protects anyone in another brand).

The append-only triggers allow these deletes only when `session_user = 'migrator'` and `app.purge_tenant` matches. Each phase writes a `tenant.purged` platform tombstone (`tenant_id` NULL, `after = {mode, row_counts, backups_expire_by}`). Erasure is complete once backups expire (≤ 35 days).

**User erasure [Proposed].** `redact_user()`, migrator-only (it acts on a global user across tenants): replaces the email with a placeholder, clears the password hash and sets `erased_at`, deactivates memberships, deletes tokens and invitations, nulls `actor_email` and `ip` in audit rows. Since 0011 (DPP-1) it also deletes the user's MFA factor, recovery codes, challenges (they hold an IP and user agent) and password history, and resets the lock state; `purge_tenant(t, 'data')` does the same for the users it pseudonymises. Party contact data is business data of the tenant; a sole proprietor's erasure request is handled by editing or soft-deleting the party, **and** by redacting the same data where it was copied: `import_rows.raw_row` (or deleting the import early) and `human_tasks.answer`/`suggestions`/`evidence`, by the migrator under the redact GUC (open decision 4).

## 10. Scaling path, and what we deliberately do NOT do now

| Stage | Trigger | Moves |
|---|---|---|
| **1 — now** | 5–30 tenants, ~50k products | one zonal Cloud SQL primary, scaled vertically (`db-custom-1-3840` → `2-7680` on a CPU or latency alarm, ADR-0001) |
| **2** | ~100–1,000 tenants | managed pooler (psycopg `prepare_threshold=None`; LISTEN stays direct); read replica for platform reads; time partitioning of append-heavy tables, **only with automated partition creation**; GIN on `products.attributes` if per-key search is needed; move the listing sync schedule columns to a narrow 1:1 table if HOT-update loss on `listings` shows up |
| **3 — global** | many regions | cells: a stack per region, each tenant in a home cell, a thin global directory (tenant → cell, email → user); UUIDs + `tenant_id` make a move an export/import |

**Connection budget per environment.**

| Env | Limit | Pools | Total |
|---|---|---|---|
| prod [Canon ADR-0001] | `max_connections = 100` | API 3 × (5 + 5) = 30; worker 2 × (app 10 + procrastinate 5) = 30; migration job 5; proxy/admin 10; reserved 3 | **78** |
| staging [Proposed] | `db-f1-micro` default is about 25 (verify), or set the flag | API 1 × (2 + 2) = 4; worker 1 × (app 4 + procrastinate 3) = 7; migration job 2; proxy 5 | **18** |

The rate limiter's autocommitted statement, the reaper and the sync scheduler use the same pools. Recompute whenever instances or pools change. **Vectors past ~5–10M chunks:** a `halfvec(1536)` index or per-tenant partitioning; a separate vector DB needs an ADR (named non-goal).

**Not now:** sharding/Citus, partitioning, replicas, PgBouncer, CDC/Kafka, multi-region, a separate vector DB, Redis, materialized analytics views, premium engines, marketplace webhooks. **Kept open cheaply:** UUID keys; `tenant_id` on every row; transaction-local GUCs (safe with a pooler); expand/contract; no blobs in the database; locale-tagged content (a second language is language-tagged values inside one listing, not a second listing; a per-Fact `lang` key can come later).

## 11. Open decisions, changes vs the Canon, and deviations from the site

### 11.1 Open decisions

Rows marked **→ Tn** moved to TEAM-QUESTIONS and are built on its Default.

| # | Decision | Owner |
|---|---|---|
| 1 | ADR-0004 spike: procrastinate, or fall back to Redis + ARQ (T3) | Tech Lead (user) |
| 2 | Approve the Proposed and [Fix] items of §11.2: catalogus #1–#4, #6, #7, and this doc's pointers, guards, grants, reaper, budget reservation, soft job references and the rev-2 designs | user |
| 3 | Hosting leftovers: `GRANT … WITH INHERIT FALSE, SET TRUE` and the non-superuser bootstrap on Cloud SQL (local half answered by the S5 mimic (`make bootstrap`); staging confirms); HA; backup-export location; staging `max_connections` | user |
| 4 | Audit retention (24 mo?), offboarding grace (30 d?), DPDP log minimum, erasure of a sole proprietor's party data (incl. its copies in `import_rows` and `human_tasks`, §9) | user + counsel |
| 5 | `tenants.plan` vocabulary; what happens at `trial_ends_at` | client |
| 6 | Invitation TTL; transactional email provider (**v1 answered by ADR-0029:** 7-day invites, 24-hour reset links, copied links until a provider exists) | user |
| 7 | `reject` semantics → **T40**; statuses → **T12** | client |
| 8 | Who can invite or promote an owner; ownership transfer; password reset in v1 (**v1 answered by ADR-0029:** owner and admin invite, only an owner invites or resets an owner; reset links for sole-tenant members with a confirmed TOTP; ownership transfer stays open) | user |
| 9 | Run the local app as `app_rw` (new env names) | Tech Lead |
| 10 | Per-request membership check; regenerating makes you the maker; contributor chain; the answerer is the maker (**T51**) | user |
| 11 | Does "max 3" count corrections (attempt 1..4) or all attempts (1..3)? (S18 default, D8: at most 3 `validate_rules` port calls; a 4th gets `INTERNAL_ERROR`; the backend re-check is attempt n+1 ≤ 4) | AI team |
| 12 | The merged `codes.py` additions and `request`/`listing` paths (§5.7) | Tech Lead |
| 13 | Rename `gcs_uri` → `storage_key`; `ImportReport.batch_id` → `import_id` (a site departure too: **T67**) | Tech Lead + FE |
| 14 | UUIDv7 generated in the app, or v4 until PG18 | Tech Lead |
| 15 | Variant publishing grain, Flipkart parent row, publish order → **T45** | client + adapters |
| 16 | Performance metrics and report sources (**T14**) | client + adapters |
| 17 | The ops role (KI-A): who may clear `blocked` and failed-publish listings and requeue DLQ rows | client + user |
| 18 | Invitation email delivery: a `job_runs` kind or a procrastinate task outside `job_runs` | user |
| 19 | Invariant 7 on timeout or crash: partial `agent_runs` on cancellation. **Closed for v1 (SI10, Tech Lead 2026-11-07):** no synthetic rows; the hold is zeroed on every terminal path and the key's credit limit is the backstop | AI team + Tech Lead |
| 20 | Migrator-only functions under the `migrator` login, or an `ops_admin` role | Tech Lead |
| 21 | Claim **ADR-0012** "Product facts, provenance and compliance" (amends ADR-0007; records the T31 default) before 0001 | user |
| 22 | A **listing lifecycle and publish ledger** ADR (C2/C3/G3/G16) before 0002, and an **issues, tasks, rules and templates** ADR (G5/G6/G7/G18/G19) | user |
| 23 | Contract changes before schemas-v1.0.0, all needing the three leads: `facts.py` (incl. `evidence_snapshot`, rev 3), `batches.py` (incl. `RegenerateItem`), RuleDef members, CategoryTemplate, ErrorItem fields, enums, codes, `ImageSlot += packaging_label` (T28), `GenerationContext.product/locale/review_feedback/user_instructions` (`user_instructions` is rev 3, Site L8004, L8121-8123), CanonicalListing `locale`/`attribute_sources` (+ T61, T26) | Tech Lead + AI + FE leads |
| 24 | Credential-use audit actions (G11); `audit_log.reason` and the non-personal old/new allow-list are now in §5.1 (rev 3) | Tech Lead |
| 25 | G12: finer publishable media roles (detail vs back vs side; `packaging_label` added in rev 3) and whether per-image-per-marketplace verdicts become a child table (T63) | user |
| 26 | G9: `validate(listing, facts, account_settings)` behind the frozen `PipelineDeps.validate_rules` | AI team + Tech Lead |
| 27 | Verify in the adapter step: SP-API ACCEPTED vs BUYABLE; notifications via SQS/EventBridge; issue categories for the error map | adapters |
| 28 | Measure `facts_guard` per-row cost on a 1k-row import (S13) | Tech Lead |
| 29 | `google-re2` as a pinned dependency under ADR-0005 | Tech Lead |
| 30 | How a fact-only change (e.g. a new MRP) reaches a `published` listing: no text change means no new version, and no edge re-publishes the same version with new facts (rev 3, found by the facts-digest design) | user + client |
| 31 | Re-approving a version whose approval a `revalidate` voided: `approved_by_user_id` is set once and `review_decisions` allows one `approve` per version, so S19 answers 409 `INVALID_STATUS_TRANSITION` ("edit or regenerate to approve again"); an approval history per version needs a migration (**T124**) | user |

### 11.2 Changes vs the Canon

| # | Canon says | This doc says | Why | ADR / PR |
|---|---|---|---|---|
| 1 | `users` unique per `(tenant_id, lower(email))` | global `users`; anchor = `tenant_memberships (tenant_id, user_id)` | ADR-0006; KI-A (T23) | ADR-0006 (proposed; provisional until T23) + Canon row |
| 2 | 0004: approver in the same tenant via `users` | actor FKs → memberships; trigger checks role + active | ADR-0006 | same |
| 3 | 0001 = tenants, users, products | + lifecycle, `auto_publish`, memberships, invitations, variant and fact columns, brand_profiles, business_parties, colourways, matrix cells | ADR-0006/0007/0008; Site BRD §5-§7 | ADR-0012 + ledger |
| 4 | `audit_log.tenant_id NOT NULL`, CASCADE; append-only at trigger + privilege layer | nullable + CHECK; NO ACTION; two-phase purge; migrator-only exemption on `session_user` + GUC; per-entity allow-list of non-personal old/new values; `reason` column | Fix KI-B; Site L929, L1268 | ADR before 0004 |
| 5 | 0005 `current_setting(…)::uuid` + `SET LOCAL` | `set_config(…, true)` + `nullif` helpers | Fix KI-C | Canon PR |
| 6 | 0005 behind a settings flag | staging first + emergency DISABLE script | a migration can't sit behind a flag | Canon PR |
| 7 | 0000 creates `migrator`, `app_rw`; no passwords | + `app_ro`, `app_platform_ro`, EXECUTE revoke, Cloud SQL self-grant, psql-variable passwords; per-table/per-column grants | Fix KI-B | Canon PR |
| 8 | A§6 `platform_scope` = SCOPE_OK + READ ONLY | + `SET LOCAL ROLE app_platform_ro` | Fix KI-B | Addendum PR |
| 9 | A§4 rules key has no type or attribute; v1 platform-only; A§17 "tenant shadows platform" | promoted `rule_type`/`subject`/`pack` + `revision`; 14 RuleDef types; v1 brand rules (2 types), tighten-only, never shadow; `tenant_id` CASCADE | Fix KI-B; Site [62], [70]; invariant 2 (T48, T55) | ADR + Addendum PR + `rules.py` docstring |
| 10 | 0002 = 11 tables, 0003 = 6 | 0001 = 9; 0002 = 16; 0003 = 14; + `0003b`; 0004 adds 1 platform table | rev-2 designs; ADR-0004/0005 | ledger PR (A§25) |
| 11 | `job_runs` columns per the Canon; ADR-0004 removes the sweeper | + `queue` (plain), lease, `error_code`, `batch_id` FK, `cost_reserved_usd`, kind `listing_status_sync`; lease reaper; `jr_by_id` | ADR-0004 gaps; BRD L1057 | ADR-0004 addendum |
| 12 | `listings` stores only a status | + version pointers (published = accepted, live), marketplace identity and LIVE columns, `status_reason`, `last_event`, pause/archive, sync schedule, account id; table-driven transitions; display projection | Site L1081-1087, L1101-1193; invariants 1, 3 (T12, T13) | lifecycle ADR |
| 13 | local `DATABASE_URL` = superuser | local app runs as `app_rw` | RLS never runs in dev | ADR + Canon row |
| 14 | `refresh_tokens` user FK unspecified | composite FK → memberships; `family_id` | ADR-0006 | same as #1 |
| 15 | no rollback strategy | expand/contract, squawk | Decided #5 | release ADR (ADR-0009) |
| 16 | 0001 `CHECK (hashed_password IS NOT NULL OR auth_provider IS NOT NULL)` | `… OR erased_at IS NOT NULL` | user erasure (DPDP) | erasure ADR + Canon PR |
| 17 | A§6 `platform_scope(readonly=False)` for seeding and DLQ requeue | always SELECT-only; cross-tenant writes loop per tenant; platform rows by `migrator` | a SELECT-only branch can't write | Addendum PR |
| 18 | `docs/RULES.md` §3: tenant only from the verified JWT `tid` | tenant switch reads the requested tenant, checked against memberships | ADR-0006 | ADR + `docs/RULES.md` edit |
| 19 | 0005: one policy template on every tenant table | + named invariant-5 exceptions (login email, token hashes, `jr_by_id`, switcher), each tested | pre-login and pre-GUC reads | ADR + Canon PR |
| 20 | Canon publish asserts `status='approved'` (row 124) | `approved_version_id = current_version_id` and status `approved`, `failed` (retry, `auto_resubmit`) or `blocked/marketplace_action_required` (resume); ≤ 3 submissions per version | invariants 9, 10; Site L1358 (T41) | Canon PR |
| 21 | spec `marketplace_accounts.token_enc BYTEA NOT NULL` | nullable + CHECK | crypto-shred (T27) | erasure ADR |
| 22 | job references are FKs (drafts) | soft `job_id` on long-lived tables; `listing_versions.job_run_id` → `job_id`; `products.created_by_user_id` → `created_by` | 90-day pruning; one name per concept | same as #12 |
| 23 | `CategoryTemplate` = required + optional attributes | + conditional/unsupported, `variation_themes`, `specs` per canonical key with `value_map`; `for_generation()`; table versioned with `is_current` | ADR-0007; Site L855-859 (T49, T53) | MINOR `mkos-schemas`, three leads |
| 24 | Canon 0001 `products` (sku, title, attributes, category, …) | + BRD identity/classification, commercial, compliance, identifier, dimension columns; `attributes` = Fact envelopes; `provenance`; `facts_guard` | Site BRD §6, §11, §18 (T32-T37, T39) | ADR-0012 + Canon PR |
| 25 | ADR-0007: two levels, no unavailable combinations | + `product_colourways`, `variant_matrix_cells`, `size_run`, neutral theme vocabulary | Site BRD §7 (T17) | ADR-0012 amends ADR-0007 |
| 26 | 17 schema modules (A§21) | + `facts.py`, `batches.py` | contracts | Canon PR + three leads |
| 27 | Proposed #1 flat `publish_field_results` with per-field key | `listing_items` + `listing_submissions` (write-ahead, ≤ 3, anti-loop incl. `human_resolution`, ambiguous failures stay pending, facts digest pinned at approval) + re-parented results; key includes attempt + payload hash | Site L1041-1079, L1358 (T18, T19, T71) | lifecycle ADR |
| 28 | Canon 0002 `performance` `UNIQUE (listing_id, marketplace, date)` | `UNIQUE (listing_id, date)` + FK → l/mkt (the site asks only for the index; the uniqueness is Proposed) | Site [101] L11205 | Canon PR |
| 29 | Canon 0002 `listings` without `external_id`; `brand_chunks` without `updated_at`; `images` without `metadata` | all three added, tagged [Site] | Site [06] | Canon ledger PR |
| 30 | rev-1 draft `marketplace_accounts` 3 refresh failures → `reauth_required` | one failed refresh → `needs_reconnect` + a task; `settings` jsonb | Site [132] L11943-11947, BRD §5.2 | Canon PR |
| 31 | codes.py and ErrorItem per A§19 | + merged codes, `ERROR_CODE_META`, optional ErrorItem classification | Site BRD §15, [123] (T21) | Tech Lead PR + AI/FE leads |
| 32 | `GenerationContext.product` untyped dict | `PromptProductFacts` (no contacts, no GSTIN) + `locale`, `review_feedback`, `user_instructions` | G1/G2/G15; inv. 6 minimization; Site L8004, L8121-8123 | AI-seam Canon PR |

### 11.3 Review notes

Two reviews (fidelity and DB engineering, 2026-09-27) raised 45 findings on rev 1; all were applied. Sub-points applied differently from the reviewer's suggestion:
- **`ops_admin` role:** not added; migrator-only functions run under the `migrator` login (open decision 20).
- **Synthetic `agent_runs` rows on timeout:** rejected (invariant 7, "exactly one row per model call"); [SI10, 2026-11-07] the reservation is now zeroed on every terminal path, and the provider key's credit limit is the backstop for the few unrecorded calls (decision 19 closed for v1).
- **`agent_runs.model_used NOT NULL`:** rejected; a conditional CHECK is used, because `AgentRunRecord.model_used` is nullable.
- **Spec column names** (`tokens_in/out`, `performance` metrics, `tenants.guidelines`) are kept rather than renamed.
- **`CHECK (tenant_id IS NULL)` on `rules`:** not used; privileges and policies scope brand rows instead.
- **Crashed-job recovery:** the reaper is the only recovery path, so a CAS miss can always be dropped.
- **Invitation email job kind:** not reserved (open decision 18). `listing_status_sync` is not a reservation: BRD L1057 requires it.

**Rev-2 reconciliation** (where the four design areas disagreed, the choice made here):
- **Publishing grain:** one listing per style or standalone product, SKUs as `listing_items` (ADR-0007 "publish the family as one unit"). The per-child alternative would add `listings.parent_listing_id` with FKs `(tenant_id, parent_listing_id) → listings` and `→ l/mkt`; it is recorded under T45, not built.
- **FK anchor on `listings`:** `UNIQUE (id, marketplace)` only; no third `(tenant_id, id, marketplace)` key.
- **Listing ↔ account:** a nullable `listings.marketplace_account_id`, plus `NOT NULL` on each submission (T44), rather than "no column".
- **Account status:** `needs_reconnect` after one failed refresh (site), replacing both `reauth_required` and the 3-failure rule.
- **Rules scope:** v1 brand rules of two types (site [62]) instead of "platform-only in v1".
- **Human-task targets** use the fact dictionary paths (`facts.<key>`, `brand.<key>`); `regenerated_paths` is renamed `changed_paths` everywhere.
- **HUMAN_ACTION_REQUIRED** is derived from `status_reason`; `human_tasks` is the backing record.
- **`rules_revision_seq`** is an integer sequence shared by rules, the dictionary and category attributes; `rules_version` covers all three.
- **Account `commercial_defaults`** are suggestions only; critical commercial facts are never filled from them.
- **`codes.py`:** one merged list; `publish_field_results.marketplace_account_id` moved to `listing_submissions`.

**Rev-3 review** (site fidelity and DB engineering, 2026-09-27, on rev 2): 40 findings (5 high, 20 medium, 15 low). All were checked against the cited lines and all were accepted; none was rejected. New team questions T67–T72. Applied differently from, or narrower than, the reviewer's suggestion:
- **Marketplace Mapping:** recorded as T68 (marketplace category is a function of the internal category) instead of adding a per-listing override column; A.5 now maps all 16 BRD records.
- **Media roles:** one non-publishable slot `packaging_label` added (T28 amended); `detail` is not a separate slot, because the BRD treats detail shots as publishable additional images (L657-659), so they use `secondary`.
- **Consumer care:** a nameless consumer-care party (`legal_name` NULL, keyed on email/phone) rather than Fact columns on `products`, so the Legal Metrology party model stays one table; whether it satisfies the declaration is a rule (T36).
- **Fact evidence vs pruning:** the snapshot option (`evidence_snapshot`, enforced by `fact_map_valid`) rather than exempting rows from pruning, which would have made three prune paths conditional.
- **Accepted submission after `sync_exhausted`:** the reviewer's first option (`accepted → error`, `MARKETPLACE_UNCONFIRMED`), plus the stated supersede rule for a newer version.
- **Facts pinned at approval:** the database can't resolve facts, so its backstop compares stored digests (approve row vs submission, `SUB04`); the API, the FactWriter and the publish job keep the digests honest. Two `revalidate` edges from `publishing` were added for the job's pre-send check, and the gap it exposed (fact-only updates to a live listing) is open decision 30.
- **Resume after a human fix:** all three fixes (apply closes the linked issues; the publish gate ignores answered and older-version issues; `human_resolution` justification, T71), limited to the task kinds T51 lets resume a publish.
- **Status-sync write amplification:** the cheap parts only (no `last_event` stamp on an unchanged sync; the scheduler clears `next_sync_at` on enqueue); the narrow 1:1 schedule table is a stage-2 option (§10), not built.
- **`human_tasks.resume_job_id`:** replaced by `resume_batch_id` → batches rather than dropped.
- **GST slab list:** the enumeration is removed rather than updated; no team question is needed while nothing depends on a slab list.
- **ERD cosmetics** (§5.7 membership keys, the `category_attributes` FK marker) and the reviewer's minor notes (the `human_task_opened` reason slip, the "stale `last_event` always fails" claim, the purge order, unindexed party FKs, the global `rules_version` scope) were fixed too.

### 11.4 Deviations from the site

Every place where we build something other than what a site page says, or where the site disagrees with itself. Each row's TEAM-QUESTIONS Default is what this doc builds until the team answers.

| Area | The site says | We build | T |
|---|---|---|---|
| Queue / job state | Redis + ARQ; job state in Redis (L4779, L6630) | procrastinate; `job_runs` in Postgres | T3, T24 |
| Marketplaces | intro lists Shopify, Walmart, TikTok | CHECK `amazon\|flipkart` | T9 |
| Statuses | BRD 14, plan 9, spec [17] 17 | 9 stored + 4 columns + display projection | T12 |
| Published vs live | plan: adapter success; BRD: marketplace confirms | published = accepted; LIVE from `marketplace_state` | T13 |
| Performance | specs: MVP; plan: Phase 2 | table built; v1 filling per T14 | T14 |
| Maker-checker | one user publishes alone vs creator can't approve | second reviewer required | T15 |
| Colour level, matrix | BRD §7 complete matrix vs ADR-0007 two levels | colourways + matrix cells; gaps recorded as `not_provided` | T17 |
| Status sync | "keep checking until terminal" (unbounded) | 9 polls over 72 h, then blocked | T18 |
| Submission attempts | no maximum (BRD, [17]) | ≤ 3 per approved version | T19 |
| Human task ↔ issue | a task carries one Issue ID | one task per fact, many issues | T20 |
| ErrorItem | [121] field list | + 6 optional classification fields | T21 |
| BRD Marketplace record | a logical record to preserve | no table; TEXT + CHECK | T22 |
| Users | `users.tenant_id`, role on user | global users + memberships | T23 |
| Table count | "12 tables" (13 in DDL) | 13 site + 27 more (+ procrastinate), all additive | T24 |
| `agent_runs.cost` | DECIMAL(10,6) | `cost_usd numeric(12,6)` | T25 |
| `backend_keywords` | two pages agree | `keywords.hidden_terms` | T26 |
| `token_enc` | NOT NULL | nullable after revoke | T27 |
| Image slots | main/secondary/lifestyle | + size_chart, + `packaging_label` (never publishable) | T28 |
| Rules updates | "no deployment" | migrator job run on a rules pack | T29 |
| Extra columns | DDL columns only | the additions per table (Appendix A) | T30 |
| Tenant vs brand | BRD Brand vs Seller Account records | tenant = brand workspace + 1:1 `brand_profiles` | T31 |
| Attribute keys | `color`/`material` vs BRD `color_name`/`fabric_type` | BRD names; `material` alias of `fabric_type` | T32 |
| Source order | §11.1 trust order vs Step 7 search order | §11.1 = trust, Step 7 = search | T33 |
| Critical fields | "define which can be inferred" | dictionary seed critical list | T34 |
| Origin inheritance | brand collects origin vs "do not infer" | inherit only explicit seller value, not with an importer | T35 |
| Blocking declarations | silent | error/warning split per T36 | T36 |
| Selling price | one per SKU vs account conventions | one per variant, all marketplaces | T37 |
| Glossary shape | [88] map vs [61] chunks | JSONB map, chunks derived | T38 |
| GTIN exemption | per product vs per account | status per variant, approval on the account | T39 |
| Reject | plan auto-correct vs spec REJECTED state | blocked/`rejected` + optional regenerate | T40 |
| Auto-resubmit | BRD auto-resubmits vs zero auto-publish | only adapter remaps of approved content | T41 |
| Batch actions | per-row UI vs single-item APIs | batch contracts, 1..200 | T42 |
| PAUSED / ARCHIVED | named only | workflow overlays, marketplace untouched | T43 |
| Listing ↔ account | ER mandatory vs DDL no column | nullable column, NOT NULL per submission | T44 |
| Publishing grain | per variant (BRD) vs one per product (plan) | one listing per style, items per SKU; a Flipkart family has no listing-level SKU; performance rows are family-level | T45 |
| Publish response | per-field results vs job id | 202 + job per item | T46 |
| MISSING_ATTRIBUTE | AI-correct vs ask the seller | ask unless the fact exists and isn't critical | T47 |
| Brand rules | [62] MVP vs rules DDL without tenant | 2 brand rule types, tighten-only | T48 |
| Value maps | adapter vs Attribute Agent | adapter; AI emits canonical values | T49 |
| Error storage | JSONB only vs first-class issues | both | T50 |
| Resume after answer | autonomous vs approval | partial regeneration, re-approval | T51 |
| Flipkart main-image text | "restricted" | warning | T52 |
| Schema refresh | silent on credentials, cadence | migrator job, platform authorization, staff promotion | T53 |
| Plain-language text | silent on author | templates, no LLM | T54 |
| Rule versions | silent | shadow key, highest enabled wins | T55 |
| Internal failures | silent | not seller issues | T56 |
| Account settings trust | silent | source + checked_at per section | T57 |
| `brand_id` | brand_id and tenant_id mixed | `tenant_id` everywhere | T58 |
| Join-only tables | prose: every table has tenant_id; DDL: 7 don't | `tenant_id` on all | T59 |
| `validation_runs.source` | 3 values, two spellings | 7 ErrorSource values | T60 |
| CanonicalListing | flat [06] vs nested [35] | nested + images + run id | T61 |
| `products.images` | JSONB and a table | table authoritative; `source_image_urls` | T62 |
| `images` columns | [06] vs [99] | the union; per-marketplace report object | T63 |
| `embedding_refs` | in [87]/[88], not in DDL | no column | T64 |
| `audit_log` names | [06] vs [97] | [97] entity; `occurred_at` | T65 |
| Vector index | HNSW vs IVFFlat | HNSW + exact scan for small tenants | T66 |
| Import → generate | CSV rows fan out to generation automatically (L7806, L7929, L11345, L12075); bulk import returns a "batch ID" | import ends at the report; the user picks rows and marketplaces in a `generate` batch; `import_id` | T67 |
| Marketplace mapping | per-product marketplace category + product type + confidence (L891-895, L965, L1400) | a function of the internal category via `category_templates` ([71]); no per-product override or confidence | T68 |
| `products.status` | `'draft'` ([06]) vs `"created"` ([104]) | `draft\|active` | T69 |
| Seller documents | 2nd in source priority; product documents are an input (L936, L951) | v1 evidence: images and import rows only; PDFs later | T70 |
| Retry after a human fix | a retry needs a changed input, retryable condition or marketplace transition (L1358) | an applied reconnect or permission task counts (`human_resolution`) | T71 |
| SKU limits | silent | `sku` charset `^[^]\s]{1,64}$`; marketplace length limits per adapter | T72 |
| Python, PG, driver, network, cost, JWT, UAT | site values | ADR-0001..0005, D6, ADR-0010 | T1, T2, T4-T8 |

## Appendix A. Site data-model mapping

Status: **present**, **renamed**, **moved**, **changed**, **added** (ours only), **dropped**, **Fix** (a site item rev 1 got wrong). Site refs: [06] DDL L5873-6024; [85] L10896-10960; model pages [87]-[99]; [100] L11187; [101] L11199-11205.

### A.1 The site's 13 tables

| Site table.column | Site definition | Ours | Status |
|---|---|---|---|
| tenants.id, name, tone, created_at | uuid PK; text NOT NULL; text; DEFAULT now() | same (created_at NOT NULL) | present |
| tenants.guidelines / glossary | jsonb; [88] array of rules / map of preferred terms | jsonb + `jsonb_typeof` CHECKs | present / Fix (T38) |
| tenants.embedding_refs | [87]/[88] prose only | `brand_chunks.tenant_id` | dropped (T64) |
| users.id, email, hashed_password, created_at | uuid PK; text NOT NULL; text | same | present |
| users.tenant_id, role, UNIQUE (tenant_id, email) | FK; CHECK 4 roles | `tenant_memberships`; `UNIQUE (lower(email))` | moved (T23) |
| brand_chunks.id, type, text, embedding | uuid; text NOT NULL (4 types); text NOT NULL; vector(1536) | same; type CHECK; embedding NOT NULL | present |
| brand_chunks.brand_id | → tenants (NOT NULL [06], nullable [85]) | `tenant_id NOT NULL` | renamed (T58) |
| brand_chunks.updated_at | DEFAULT now() | + trigger | Fix (rev 1 missing) |
| products.id, sku, title, attributes, created_at, updated_at | uuid; text NOT NULL ×2; jsonb | same; `attributes` = Fact envelopes | present |
| products.brand_id, UNIQUE (brand_id, sku) | → tenants | `tenant_id`; `products_tenant_sku_idx` | renamed (T58) |
| products.images | jsonb; [89] "S3 URLs" | `source_image_urls` + `images` table | renamed (T62) |
| products.status | DEFAULT 'draft' | same + CHECK `draft\|active` | present |
| marketplace_accounts.id, marketplace, created_at | uuid; text "amazon or flipkart" | same + CHECK | present |
| marketplace_accounts.brand_id | → tenants | `tenant_id` | renamed (T58) |
| marketplace_accounts.token_enc | bytea NOT NULL, KMS-wrapped | nullable + CHECK | changed (T27) |
| marketplace_accounts.status | DEFAULT 'active' | `active\|needs_reconnect\|revoked` DEFAULT active | present |
| listings.id, product_id, marketplace, status (9), external_id, created_at | [06] L5933-5940 | same (+ tenant_id); external_id retagged Site | present |
| listings (tenant) | none in DDL; [86]/[101] every table | `tenant_id NOT NULL` | added (T59) |
| listings ↔ MarketplaceAccount | ER [86] `}o--\|\|` | nullable `marketplace_account_id` | changed (T44) |
| listing_versions.id, listing_id, version, content_json, image_reports_json, created_at | [06] L5943-5954 | same | present |
| listing_versions.generated_by / approved_by_user_id | → users(id) | → memberships | changed (T23) |
| listing_versions CHECK maker ≠ checker; `listing_versions_listing_version_idx` | [06] | superset CHECK + `lv_guard`; site index name | present |
| rules.id, marketplace, category, field, rule_def, severity, version, created_at | [06] L5957-5966; [93] | same + promoted columns, revision, enabled | present |
| rules (tenant) | ERD "Tenant configures Rules"; DDL none | nullable `tenant_id` | added (T48) |
| validation_runs.id, listing_id, passed, error_report_json, created_at | [06] L5969-5976 | same | present |
| validation_runs.source | rules/vision/marketplace_api ([94] rules/vision/api) | 7 ErrorSource values | changed (T60) |
| agent_runs.id, product_id, trigger, model_used, tokens_in/out, duration_ms, status, error_report_json, created_at | [06] L5979-5991 | same; trigger CHECK | present |
| agent_runs.cost | DECIMAL(10,6) | `cost_usd numeric(12,6)` | renamed (T25) |
| images.id, tenant_id, product_id, storage_key, created_at | [06] L5994-6002 | same | present |
| images.metadata / status DEFAULT 'uploaded' | [06] | added / vocabulary fixed | Fix |
| images.s3_url / slot / compliance_status / image_report_json | [99] | dropped / + size_chart / rollup / per-marketplace object | T63, T28 |
| performance.id, listing_id, impressions, clicks, orders, returns, date | [06] L6005-6013 | same | present |
| performance.marketplace, ranking_position | [96] | same | present |
| audit_log.id, action, before, after | [06] L6016-6024 | same | present |
| audit_log.actor / entity / timestamp | uuid → users; [97] user/system, entity_type + entity_id | `actor_type`, `actor_user_id`, `actor_email`; `entity_type`, `entity_id`; `occurred_at` | changed (T65) |
| audit_log (tenant) | ERD "Tenant tracks AuditLog" | nullable `tenant_id` + CHECK | added |

**Columns we add** to site tables (T30) are tagged per table in §5: largest are the listings ledger and LIVE columns, the products family and fact columns, tenants lifecycle, agent_runs job/listing links and validation_runs attempt/rules_version/template pins.

### A.2 CanonicalListing (stored in `listing_versions.content_json`; T61)

| Field | [06] flat | [35] nested | Ours |
|---|---|---|---|
| listing_id, category, version, created_at | — | yes | as [35] |
| product_id, marketplace | yes | yes | present |
| status | — | `'generated'` (not one of the 9) | `ListingStatus`, default created |
| title, bullets, description | top level | under `content` | `content.{…}` |
| keywords.search_terms / backend_keywords | yes | yes | present / `hidden_terms` (T26) |
| attributes | map | map | primitive values; + `attribute_sources` (backend-filled) |
| images[{image_id, slot}] | yes | — | `ImageRef{image_id, slot, position}` |
| image_reports | — | [] | `listing_versions.image_reports_json`, not in the listing |
| confidence_score | yes | yes | float 0..1 or null |
| generated_by / schema_version | `agent_run_552` / `'1.0'` | — | `generated_by_agent_run_id` UUID / `'1.0.0'` |
| (locale) | — | — | `locale 'en-IN'` (Site L2245) |
| [65] generic names, value formats | — | — | the §5.6 dictionary + template value maps |

### A.3 Site indexes

| Site index | Ours | Status |
|---|---|---|
| `brand_chunks_embedding_idx` HNSW cosine (L6039) | same, 0002b | present |
| `products_brand_sku_idx` (L6040) | `products_tenant_sku_idx` | renamed |
| `listing_versions_listing_version_idx` (L6041) | same name | present |
| `agent_runs_product_created_idx` covering (L6042, L11203) | added in 0002 | Fix (rev 1 missing) |
| tenant B-tree on every multi-tenant table (L6043, L11201) | std-tenant anchors; `rules_tenant_idx` | present |
| listings marketplace + status (L11202) | `(tenant_id, status, marketplace)` | present |
| embedding IVFFlat or HNSW (L11204; IVFFlat [183]) | HNSW + exact scan | present (T66) |
| performance listing_id + date (L11205) | `UNIQUE (listing_id, date)` (uniqueness Proposed; family-level under T45) | present + changed |
| [100] errors queryable by field, code, source, marketplace, retryable | GIN on both `error_report_json` + `listing_issues` | added |

### A.4 Tables not on the site (all additive; T24)

`tenant_memberships`, `invitations` (ADR-0006); `refresh_tokens`, `category_templates`, `job_runs`, `imports`, `import_rows`, `idempotency_keys` (Canon 0003); `oauth_states` (ADR-0004); `rate_limit_counters` (ADR-0005); `procrastinate_*` (0003b); `brand_documents` (Canon 0002); `review_decisions`, `batches` (approval); `listing_items`, `listing_submissions`, `publish_field_results`, `listing_status_transitions` (publishing); `brand_profiles`, `business_parties`, `product_colourways`, `variant_matrix_cells`, `attribute_definitions`, `attribute_columns`, `category_attributes` (facts); `listing_issues`, `human_tasks`, `marketplace_error_map` (issues). Several back BRD logical records (A.5).

### A.5 BRD logical records (L827-931; "not an implementation prescription", L829)

| BRD record | Ours |
|---|---|
| Brand (L837-839) | `tenants` + `brand_profiles` + `business_parties` (T31) |
| Seller Account (L843-847) | `marketplace_accounts` (+ `settings`) |
| Marketplace (L849-853) | TEXT + CHECK; supported categories = current `category_templates` (T22) |
| Marketplace Schema (L855-859) | `category_templates` (versioned, `is_current`) |
| Product (L861-865) | `products` (style or standalone) |
| Variant (L873-875) | `products` child + `variant_matrix_cells` + `product_colourways` |
| Product Attribute (L867-871) | Fact envelope in `attributes` / `provenance` (evidence kept by `evidence_snapshot` after pruning, §9) |
| Media Asset (L879-883) | `images` (role = `slot`, incl. the non-publishable `packaging_label`; validation state = `compliance_status` + `image_report_json`) |
| Content Asset (L885-889) | `listing_versions.content_json` (the texts; type = the content path) + `listing_versions.image_reports_json`; source = `generated_by_agent_run_id` / `origin` / `CanonicalListing.attribute_sources`; confidence = `confidence_score`; approval state = `approved_by_user_id`/`approved_at` + `review_decisions` |
| Marketplace Mapping (L891-895) | `listings` (one per product and marketplace) + `listing_versions.category_template_id` → `category_templates` (marketplace category = `external_category_id`, product type = `product_type`; the [71] mapping table) + `listing_items.external_id` / `listings.external_id`; mapped fields = the adapter's `value_map` output, kept in the submission payload snapshot. No per-product override or mapping confidence in v1 (T68) |
| Listing Job (L897-901) | `job_runs` (`kind` = requested action, `listing_id`, `started_at`, `node` = current stage, `status`); the product via the listing |
| Listing (L903-907) | `listings` + `listing_items` + `listing_versions` |
| Validation Result (L909-913) | `validation_runs` + `listing_issues` |
| Issue (L915-919) | `listing_issues` |
| Human Task (L921-925) | `human_tasks` |
| Audit Event (L927-931) | `audit_log` (`reason` column and non-personal old/new values, rev 3; personal fields ids-only) |
| Marketplace submission (L1045-1047) | `listing_submissions` + `publish_field_results` |

### A.6 BRD master field dictionary (64 columns, L1560-2082) → storage

Import headers are these names verbatim. Level: S = style, C = colourway, V = variant/standalone.

| Section | BRD column → ours |
|---|---|
| Identity | `seller_sku` → `products.sku` (V); `parent_style_id` → style row via `parent_product_id`; `product_name` → `title`; `brand_name` → `brand_name` (S, ∈ `brand_names`); `manufacturer_name`, `manufacturer_address` → `business_parties` (the address cell stays whole in `address_line1`, parsed only when unambiguous; match on `dedupe_key`) → `manufacturer_party_id`, fallback brand default; `product_identifier_type` → `identifier_type`; `product_identifier` → `identifier_value` (+ `identifier_status`) |
| Classification | `gender`, `category`, `sub_category`, `product_type` → same columns (S) |
| Attributes | `color_name` → `attributes.color.value` (C, S or V); `normalized_color` → `.normalized` (+ normalized_by, confidence); `size_name` → `attributes.size.value` (V); `normalized_size` → `.normalized` = cell `size_key`; `size_system` → `attributes.size_system` (S); `fit`, `pattern`, `fabric_type`, `fiber_composition`, `lining`, `stretch`, `neckline`, `collar_type`, `sleeve_type`, `sleeve_length`, `garment_length`, `rise`, `leg_style`, `closure`, `pocket_type`, `occasion`, `season` → `attributes.<same key>` |
| Care | `wash_care`, `iron_care` → `attributes.<key>` |
| Compliance | `country_of_origin` → column (ISO alpha-2); `mrp` → column; `consumer_care_email`, `consumer_care_phone` → the brand default party when they match it, else a nameless consumer-care party (`legal_name` NULL, keyed on email/phone) via `consumer_care_party_id`; never a made-up name (§5.4); `hsn_code` → column |
| Commercial | `selling_price`, `tax_rate` → columns; `package_weight` → `package_weight_g` (needs a `g`/`kg` suffix; alias header `package_weight_g` takes bare grams); `package_length_cm`, `package_breadth_cm`, `package_height_cm` → columns |
| Media | `main_image` → `images` slot main (product, colourway); `additional_images` → secondary/lifestyle by position; `size_chart` → slot size_chart on the style; a packaging/label image has no CSV column and is uploaded as `packaging_label` |
| Content (export-only in v1) | `title`, `bullet_1_to_n`, `description`, `keywords` → `listing_versions.content_json` (`content.*`, `keywords.search_terms` + `hidden_terms`) |
| Marketplace (adapter or ledger, inv. 4) | `marketplace_category` → `category_templates.external_category_id`; `marketplace_product_type` → `.product_type` (both from the product's internal category; a seller-supplied value is compared with the current template and a mismatch is a row warning, not a per-product override, T68); `marketplace_sku` → `listings.marketplace_sku` / `listing_items.seller_sku`; `marketplace_listing_id` → `external_id`; `marketplace_status` → `marketplace_state`; `live_url` → `live_url` |
| Workflow (derived, not stored) | `overall_status`, `open_issue_count`, `human_action_required`, `last_updated` → `product_status_display` (§6.3) |

- **BRD fields outside the 64, also mapped:** model/style number → `style_number`; internal product ID → `products.id`; product dimensions/weight → `product_dimensions`, `product_weight_g`; generic name, net quantity, importer, packer, marketer → §5.6 columns; size declaration → `size` + `size_measurements`; certifications and claims → attributes; stock reference → `stock_ref`.
- **Deliberately not on the canonical product:** §6.2 "marketplace colour value" and "marketplace size" (adapter value maps, inv. 4); §5.2 account items (`marketplace_accounts.settings`); stock quantity (non-goal); non-image product documents (v1 evidence is images and import rows; T70); URL/website intake (deferred, SSRF).
- **Import rule:** a child row whose style-level values differ from the style's is an import error, never a silent overwrite. No master column is dropped.

## Appendix B. V2 listing health — revision `0042_v2_listing_health`

Appended here, not inside §5, so the line numbers other files cite stay valid. Source: the Week 1
tech-lead plan (TL:449-463), v2-0 CODE-PLAN T8-T14. Every tenant table below has the 0005 RLS
template (ENABLE + FORCE, `t_tenant`, `t_platform`, `t_migrator`), the composite anchor
`UNIQUE (tenant_id, id)`, `tenant_id → tenants ON DELETE CASCADE`, and composite
`(tenant_id, <ref>) → <table> (tenant_id, id)` foreign keys to every tenant parent, so no row can
name another tenant's parent. CHECK constraints live only in `apps/api/alembic/sql/0042/`.

#### `evaluation_dimensions` (platform) — 0042/01
One dimension weight per `(marketplace, category, checks_version, dimension)`. Columns:
`marketplace` (`amazon|flipkart`), `category` (1..64), `checks_version` (≥ 1), `dimension`
(`T|S|A|K|C`; images are V3), `name` (1..120), `weight numeric(6,3)` (> 0, ≤ 100),
`effective_from`, `is_current`, `created_at`. Keys: `uq_evaluation_dimensions_key` on the four
columns (the target of the checks' dimension FK); one current row per `(marketplace, category,
dimension)` (`uq_evaluation_dimensions_current`). No rule on a version's weight sum: the seed
validator owns it (the founder weights sum to 100.1 and the engine divides by the sum).

#### `evaluation_checks` (platform) — 0042/02
One check per `(marketplace, category, checks_version, check_id)` with the TL:453 fields:
`check_id` (`^[TSAKC][0-9]{2}$`, its letter = `dimension`), `name` (1..200), `weight` (0..100),
`check_type` (`code|judge|code_judge`), `required_inputs text[]` (≤ 20), `severity_rule jsonb?`,
`hard_gate`, `owner_check_id?` (a check id, never itself: the check that takes the penalty for a
finding this one also sees, TL:163), `evidence_required` (DEFAULT true), `remediation_route?`
(1..40), `applicability jsonb?` (both jsonb are objects ≤ 16 KiB), `effective_from`,
`is_current`. FK `(marketplace, category, checks_version, dimension)` → `evaluation_dimensions`;
one current row per `(marketplace, category, check_id)`.

**Guard and privileges (0042/03).** `evaluation_defs_guard()` on both: content is immutable, only
`is_current` moves (a promotion is two ordered UPDATEs), and no row is ever deleted (a scan pins its
`checks_version`; no purge GUC applies to rows without a tenant). The app roles have SELECT only;
the `checks load` CLI writes as migrator and audits each promotion (`audit_allowlist
('evaluation_checks') = {is_current}`).

#### `listing_snapshots` (tenant) — 0042/04
What a marketplace showed for one seller SKU at `fetched_at`: `marketplace_account_id`
(→ marketplace_accounts, and `(marketplace_account_id, marketplace)` → its own marketplace),
`seller_sku` (1..200), `asin?`, `listing_id?` (the Kuinn listing; NULL = not in Kuinn; deleting the
listing clears only it, `SET NULL (listing_id)`), `origin` (`status_sync|catalog_import|monitor|
fix_verify|scan_refresh`; `scan_refresh` from 0049: a scan of a published listing read it fresh), `product_type?`, `statuses text[]`, `suppressed` with `suppressed_signal?`
(`search_suppressed|listing_suppressed|buyable_not_discoverable`, set exactly when suppressed),
`attributes`, `issues`, `offers`, `content` (each jsonb ≤ 1 MiB), `content_digest bytea(32)`,
`changes jsonb?` (the diff against the SKU's previous row; `missing_facts` in it notes a photo,
barcode, fabric, size or colour that is gone, until a second daily read confirms it). Indexes: `(tenant_id,
marketplace_account_id, seller_sku, fetched_at DESC)`, `(tenant_id, listing_id, fetched_at DESC)`,
`(tenant_id, content_digest)`. `app_rw`: SELECT, INSERT only. The read roles see every column but
the five jsonb ones (seller and marketplace text).

Written by v2-1 (Week 1: the status sync, `origin = status_sync`, for a tenant
`LISTING_HEALTH_ENABLED` is on for; `app.services.listing_snapshots`):
- `content` is template-free: `{title, bullets[], description, backend_terms, brand,
  product_type}`, read from fixed marketplace attribute names (Amazon `item_name`, `bullet_point`,
  `product_description`, `generic_keyword`, `brand`; the value for the marketplace), NFC and
  trimmed, a blank as null. `attributes` keeps the marketplace's raw attribute object. Every
  string loses NUL; each jsonb column's compact text is cut to 896 KiB (a margin under the
  1 MiB CHECK): `attributes` and `content` drop their largest keys, `issues` and `offers` their
  trailing entries. `offers` keeps this marketplace's entries only; `issues` keeps at most 100,
  each `{code, severity, categories, attributeNames, enforcement_actions, exemption, message}`
  with the message scrubbed of session tokens and cut to 1,000 characters.
- `content_digest` = sha256 of the canonical JSON (sorted keys, NFC, trimmed strings, compact) of
  `{content, attributes}` with the offer and stock attributes left out. A title or attribute
  change moves it; price, stock, statuses, issues and fetch time do not, and a template change
  never does (attributes map to Kuinn paths only when a health listing is built).
- `suppressed_signal`, in priority order: `search_suppressed` (an issue enforcing
  `SEARCH_SUPPRESSED`), `listing_suppressed` (enforcing `LISTING_SUPPRESSED`),
  `buyable_not_discoverable` (BUYABLE without DISCOVERABLE). An `EXEMPT` or
  `EXEMPT_UNTIL_EXPIRY_DATE` exemption cancels an enforcement; out of stock is not suppression.
  `listings.status` and `marketplace_state` are unchanged by it.
- Write rule: a new row only when the SKU has none, or its digest, statuses, `suppressed`, set of
  issue codes or B2C price changed, or its latest row is more than 24 h old. `changes` is null on
  a SKU's first row, else `{content_paths[], statuses{from,to}, suppressed{from,to},
  issues_added[], issues_cleared[], price{from,to}}` with unchanged parts left out.
- A snapshot never fails the sync: the rows are inserted in a SAVEPOINT after the sync's own
  writes, retried one by one, and a row that still fails is counted and logged
  (`snapshot.write_failed`, counts only). A cross-tenant guard error still fails the job.
- Append-only; pruned by the migrator step `listing_health_prune` (retention table above).

#### `health_scans` (tenant, append-only) — 0042/05
One finished scan, of a Kuinn draft (`listing_version_id` with its `listing_id`; FK `(listing_id,
listing_version_id)` → `listing_versions (listing_id, id)`) or of a snapshot (`snapshot_id`,
`listing_id` NULL), exactly one. `reason` (`creation_gate|manual|bulk|monitor|fix_verify`),
`status` (`succeeded|unavailable|failed`: the outcome; `queued`/`running` live on `job_runs`),
`job_run_id?` (`UNIQUE (tenant_id, job_run_id)`: a retried job never writes a second scan;
`SET NULL (job_run_id)` when job retention deletes the job), `previous_scan_id?` (TL:457;
DEFERRABLE, so a purge deletes a chain in one statement), `engine_version?`, `checks_version?`,
`model_versions jsonb?` (≤ 16 KiB), `score numeric(5,2)?` (0..100), `band?`
(`healthy|needs_work|at_risk|critical`, plus `insufficient_data` from 0049; `critical` exactly when `hard_gates` is non-empty),
`coverage numeric(5,4)?` (0..1), `confidence?`, `hard_gates text[]`, `not_measured text[]`,
`data_as_of?`, `report jsonb?` (the HealthReport, ≤ 1 MiB), `input_digest bytea(32)?`,
`cost_usd numeric(10,4)` (≥ 0), `created_at` (= when the scan finished). A `succeeded` row carries
the report, engine and checks versions, band, coverage and confidence; an `unavailable` or
`failed` one may carry none. The row is inserted once, never updated: there is no `updated_at`.
The scan id is drawn first and held in `job_runs.entity_id` (entity `health_scan`) until the row
exists. Indexes: `(tenant_id, listing_id, created_at DESC)`, `(tenant_id, snapshot_id,
created_at DESC)`. `app_ro` reads every column but `report`; `app_platform_ro` reads only `id,
tenant_id, reason, status, score, band, coverage, confidence, checks_version, engine_version,
cost_usd, created_at, job_run_id`.

#### `health_check_results` (tenant, append-only) — 0042/06
One check's result in one scan, inserted with the scan row: `scan_id`, `check_id`, `dimension`
(its letter), `result` (`score|not_applicable|no_data`), `score smallint?` (0..100), `status?`
(`pass ≥ 80`, `warn 50-79`, `fail < 50`; both set exactly for `score`, the contract's
`CheckResult` rule), `evidence jsonb` (an array of EvidenceItem, ≤ 64 KiB), `source`
(`code|judge|code_judge`). `UNIQUE (tenant_id, scan_id, check_id)`. `app_ro` reads every column
but `evidence`; `app_platform_ro` reads nothing.

**Append-only rule (0042/07).** `listing_health_append_only()` (modelled on 0004's
`append_only_guard()`, kept separate so the V1 tables keep their exact rule) on both tables refuses
UPDATE, DELETE and TRUNCATE for every role, a superuser included (GRD01), except: a DELETE when
the session user is `migrator` and `app.purge_tenant` names the row's tenant (both purges) or
`app.prune_table` names the table (a future prune); and on `health_scans` the one UPDATE whose
only change is `job_run_id` going to NULL (the FK's own SET NULL under job retention). `app_rw`
holds SELECT and INSERT only.

#### `health_issues` (tenant) — 0042/08
The issues one scan reported: `scan_id`, `issue_key` (1..120, `[a-z0-9_.:-]`; `UNIQUE (tenant_id,
scan_id, issue_key)`), `check_ids text[]` (1..20 check ids), `severity`
(`critical|high|medium|low`), `impact`, `confidence`, `priority` (`numeric(4,3)`, 0..1),
`effort` (1..3), `root_cause?` (the five TL:433-447 ids), `label`
(`confirmed_violation|suspected_policy|content_quality|technical|unknown`), `recommendation`
(1..1000), `approval_required` (always true: `CHECK (approval_required)`, TL:475), `status`
(`open|resolved|dismissed`, DEFAULT `open`), `fix jsonb?` (≤ 64 KiB), `listing_issue_id?` (the
Inbox mirror, v2-3; `SET NULL (listing_issue_id)` when that row goes), `created_at`, `updated_at`.
`app_rw` may change `status` and `listing_issue_id` only; dismissing the Inbox row an open issue is
mirrored into sets it `dismissed`. The read roles never see
`recommendation` or `fix`.

**How v2-3 writes them (the scan service, M4-02).**
- *Asking.* `POST /listing-health/scans` writes only `job_runs` rows (kind `health_scan`, queue
  `scan`, entity `health_scan` = the pre-drawn scan id, `listing_id` set only for a draft target).
  A target's live scan, and the tenant's live-scan backlog (at most 200), are read from `job_runs`
  (`queued|running`), never from `health_scans`; the tenant's scan spend (records of its
  `health_scan` jobs plus their open reservations) gates the request. Week 1 item 7: that scan
  spend is the brand's own budget, apart from drafting; `BudgetRepository.tenant_state` (the
  drafting cap) leaves out `health_scan` reservations and the runs of `health_scan` jobs (a run
  with no job still counts), with `RESERVING_KINDS` and the 0042 index predicate unchanged.
- *Finishing.* The job's outcome inserts the one row in the wrapper's fenced terminal transaction:
  `succeeded` with its results and issues, `unavailable`, or `failed`. A job that ended another
  way (cancelled, reaped, timed out) gets its `failed` row from the `health_scan` terminal hook,
  in a savepoint; when the target is gone (the FK refuses), no row is written and the job's own
  `failed` status and `error_code` are the record. A `succeeded` scan of the same input digest,
  `checks_version` and `engine_version` (the installed engine's `ENGINE_VERSION`; an engine that
  names none reuses nothing) within 24 h is copied at `cost_usd` 0 with `previous_scan_id` set.
- *History.* `GET /listing-health/scans` lists finished rows only, newest first; a listing's
  history includes the scans of its snapshots.
- *Inbox mirror.* Only Critical (as `error`) and High (as `warning`) issues of a `manual` or
  `bulk` scan of a Kuinn listing reach `listing_issues` (source `health`), and only from the
  listing's latest snapshot (a draft scan: its current version). Never C01, never an imported
  listing, never the creation gate, monitor or fix-verify. Key
  `health|<field>|<code>|check:<id>`; a `(field, code)` already open under another source is
  skipped, and so is C02 (the marketplace's own issues) when a live adapter row at least as
  severe is already open. A status sync closes an open C02 row when it opened such an adapter row,
  or when its read of a published listing shows no error any more
  (`mirror.close_marketplace_row`). A dismissed High stays dismissed until it turns Critical. The
  row is advisory: `retry_class` `ai_correct` (C02: `user_action`), no `fix_action`, never
  auto-fixable, no `rule_id` or `marketplace_code`, and its message is a fixed action sentence for the check
  (`mirror.CHECK_ACTION`; for an issue that merges several checks, for its root cause:
  `mirror.CAUSE_ACTION`; the model's recommendation stays on the health page).
  `health_issues.listing_issue_id` links each mirrored issue.
- *Inert source.* `listing_issues` rows with source `health` (`INERT_ISSUE_SOURCES`) are left out
  of the display state's open-error count, Home's open-error predicate and its newest-error read;
  the Inbox list and its count show them.

#### `optimization_versions` (tenant) — 0042/09
One proposed fix of a listing (v2-5): `listing_id`, `before_version_id`, `after_version_id?`
(both → `listing_versions (listing_id, id)` of that listing), `before_digest bytea(32)`,
`after_digest bytea(32)?` (NULL exactly with `after_version_id`, v2-5 CR3), `before_scan_id`,
`after_scan_id?`, `verify_scan_id?`, `state` (`proposed|approved|rejected|published|
verified_live|verify_failed`), `proposed_at`, `approved_at?`, `published_at?`, `verified_at?`
(each set exactly from its state on; a rejected fix keeps the approval time it had),
`created_at`, `updated_at`. One open fix per listing (`proposed`, `approved` or `published`).
`optimization_versions_guard()`: a fix is inserted `proposed`; it moves only forward
(proposed → approved | rejected; approved → published | rejected; published → verified_live |
verify_failed); `approved` needs an after-version a person approved
(`listing_versions.approved_by_user_id`, whose maker-checker CHECK already holds); the version ids
and the after-digest freeze once the fix leaves `proposed`. `app_rw` may UPDATE only the state, its
timestamps, the after side, `after_scan_id` and `verify_scan_id`; it has no DELETE. No free-text
column, so the read roles see the whole row.

How v2-5 writes it (no schema change). A fix request inserts the `proposed` row with
`before_digest` = sha256 of the base version's canonical `content_json`, and its
`listing_generate` job (`mode health_fix`) drafts a `regeneration` version (parent = the base,
`changed_paths` = the fields it changed, maker = the requester), then sets the after side once
(`after_digest` likewise, `after_scan_id` = the re-score's `fix_verify` scan). A fix fails closed:
with no trusted re-score its job fails and drafts no version, so a drafted fix always has an
after-scan. The row moves with its version: approve (`→ approved`, after the version's
approval), reject and reject-regenerate (`→ rejected`), an `accepted` publish outcome of that
version (`→ published`), and a generate job that ended with no version (`→ rejected`). A drafted
open fix whose version is no longer current (an edit, any regenerate) is `rejected` (superseded).
After publish, each status sync records a forced `fix_verify` snapshot of the SKU; when every
changed text value is live, a
`health_scan` job (payload `fix_id`) scores it and its end sets `verify_scan_id` and moves the fix
to `verified_live` (no targeted check fails at medium or worse, no new hard gate) or
`verify_failed`; a suppressed listing, a new marketplace error, or 72 h with the values not live
is `verify_failed` with one inert `listing_issues` warning (`source health`, code
`FIX_VERIFY_FAILED`, key `health|<path>|FIX_VERIFY_FAILED|fix:<fix id>`), which a scan's Inbox
mirror never closes (it closes only `health|…|check:<id>` keys). A `published` fix whose version
is no longer the listing's `published_version_id` (a later edit was approved and published over it)
is closed at the next sync or fix request with no live match and no warning: the guard allows only
`verified_live|verify_failed` after `published`, so it ends `verify_failed`, and the API reads it as
`verify_failed_reason = superseded` (no `FIX_VERIFY_FAILED` row for the fix) versus `not_live` (the
row exists). A dedicated `superseded` end state would need a migration. Reads: `GET
/listing-health/fixes/{id}` and `GET /listing-health/fixes?listing_id=&state=` (keyset
`(proposed_at, id)` newest first; a page's versions, scan scores and warning keys are one query each).
A rollback (DOC 2.13) is a new row like any fix and never moves the row it takes back. Since
`published` counts as open in `uq_optimization_versions_open`, a fix can be rolled back only once it
left `published`; a rollback beside a `published` fix would need a migration of that index.

**Purges (0042/10, 0042/11).** `purge_tenant_order()` deletes `health_check_results`,
`health_issues`, `optimization_versions`, `health_scans`, `listing_snapshots` ahead of
`listing_issues`, `job_runs`, `listing_versions`, `listings` and `marketplace_accounts`.
`purge_marketplace_account(t, a)` (0011b's body otherwise unchanged) deletes and counts, before
`listing_issues`: the fixes of the account's listings or naming one of its scans
(`before_scan_id`, `after_scan_id` or `verify_scan_id`; those FKs are not deferrable); the results
and issues of its scans, which are the scans of those listings' drafts **or** of the account's
snapshots (a snapshot scan has no listing), plus every scan chained after one of them through
`previous_scan_id`, whatever its listing (a snapshot may name another account's listing, and the
append-only guard forbids nulling the link); those scans in one statement; then the account's
snapshots.

**Vocabulary widenings (0042/12-13; contract 3.0.0).** `agent_runs.agent_name` + `health`,
`trigger` + `evaluate`, `run_reason` + `health_fix`; `listing_issues.source` and
`validation_runs.source` + `health`, `monitor`; `job_runs.kind` + `health_scan`, `monitor_pass`;
`job_runs.queue` + `scan`; `job_runs.entity_type` + `health_scan`, `optimization_version`,
`monitor_pass`, `catalog_import`, `import_draft`, `competitor_refresh`, `fee_estimate`. Each is
dropped, re-added NOT VALID and validated. `job_runs_set_queue()` sends `health_scan` and
`monitor_pass` to `scan`. A draft-scan job carries `job_runs.listing_id` (one live scan per
listing, `ux_job_runs_live`); a snapshot scan and a monitor pass carry NULL.

**Budget indexes (0042 step 00).** `ix_job_runs_budget_started_at` and
`ix_job_runs_budget_tenant_started_at` are rebuilt CONCURRENTLY, before the transaction, with
`kind IN ('listing_generate', 'brand_embed', 'image_compliance', 'health_scan')`
(= `RESERVING_KINDS`). A failed build leaves nothing else run; a later failure rolls back the
whole transaction and keeps only the wider index, which the three-kind queries still use.

## Appendix C. V2 Week 1 v1.1 — revision `0046_v2_week1_v11`

One expand-only revision, as migrator (this appendix is the committed design record; narrowed: no
`fix_failed` listing event or worker restore, and loose bounds on points the tech lead has not
confirmed). CHECK constraints live only in `apps/api/alembic/sql/0046/` and the phase
A lists of the revision. No table is scanned while ACCESS EXCLUSIVE is held, and no existing
table is held in ACCESS EXCLUSIVE beyond one catalog-only statement.

**Phases.** A1 (autocommit, one idempotent `ALTER TABLE` per existing table: `ADD COLUMN IF NOT
EXISTS`, each CHECK `DROP CONSTRAINT IF EXISTS` + `ADD ... NOT VALID`); A2 (autocommit, `VALIDATE
CONSTRAINT` for each A1 constraint, SHARE UPDATE EXCLUSIVE); A3 (autocommit, on
`optimization_versions`: the open-fix index rebuilt CONCURRENTLY as `_next` and renamed, and the
key `uq_optimization_versions_tenant_id_id_listing_id` built CONCURRENTLY and attached; a leftover
INVALID index is dropped first, and the concurrent statements run with `lock_timeout 0` and
`statement_timeout 120s`); B (one transaction, `sql/0046/02, 03, 05..11`; 01 and 04 of the first
draft moved into A). B takes no ACCESS EXCLUSIVE on an existing table and locks the busy ones only
at its tail (10: `listings`, `listing_versions`, `products`, `batches`; 11: `optimization_versions`,
SHARE ROW EXCLUSIVE, writers wait until the commit). A failed B rolls back and leaves A (an
expansion only); a rerun repeats A (the index swap rebuilds once more). Alembic stamps at the end
of B. `listings` is not touched.

#### `agent_runs` (0002) — 0046 A1
`marketplace text?` (CHECK: the five contract `Marketplace` values; a cost tag never fails a
write the contract allows), `feature text?` (CHECK: snake_case shape `^[a-z][a-z0-9_]{0,31}$`
only; the closed list is the contract's `RunFeature`), `sku text?` (1..200). The brand is
`tenant_id`. NULL means "before 0046". No index (a later one must be CONCURRENTLY).

#### `health_scans` — 0046 A1
`content_band text?` (`healthy|needs_work|at_risk|critical`), `compliance_score numeric(5,2)?`
(0..100), `compliance_state text?` (`clear|issues|blocked`; 0049 adds `unknown`), `compliance_coverage numeric(5,4)?`
(0..1), `category_pack_version int?` (>= 1); `ck_health_scans_compliance` pairs state and
coverage and allows a score only with a state. `band` stays the **overall** band (a column
comment says so); `score`, `coverage` and `confidence` stay Content Quality. Nothing ties
`content_band` or `compliance_state` to `hard_gates` (the gate list is unconfirmed). The five
columns are granted to `app_ro` and `app_platform_ro`. No backfill.

#### `listing_snapshots` — 0046 A1
`field_digests jsonb?` (an object of field path → lowercase hex sha256, at most 256 KiB),
`normalised_errors jsonb?` (an array of `NormalisedError`, at most 1 MiB); neither is granted to
the read roles. `ck_listing_snapshots_marketplace` takes the five values; the account FK still
refuses a marketplace with no account.

#### `evaluation_dimensions`, `evaluation_checks` — 0046 A1
The marketplace CHECKs take the five values (NOT VALID, then validated in A2).
The V1 tables (`listings`, `marketplace_accounts`, `category_templates`, the error maps,
`batch_items`) keep `amazon|flipkart`.

#### `marketplace_capabilities` (platform) — 0046/02-03
One cell of the API capability matrix per `(marketplace, capability, version)`: `access`
(`yes|no|role_pending`), `status` (`unsupported|limited|api_validated|schema_validated|
sandbox_tested|live_tested`; `access = 'no'` forces `unsupported`), `fields text[]` (<= 200),
`restrictions?`, `rate_limit?`, `effective_from`, `is_current` (one current row per pair).
`evaluation_defs_guard()`: content immutable, only `is_current` moves, never deleted. SELECT only
for the app roles; `audit_allowlist('marketplace_capabilities')` = `{is_current}`. Rows come from
`python -m app.cli capabilities load` (the migrate job, after `errors load`), from
`app/db/seed_data/marketplace_capabilities.json`: a changed cell loads as version n+1 and is
promoted. The v1 seed is conservative: no `live_tested` cell. A missing row reads as
`unsupported`.

#### `optimization_versions` — 0046 A1, A3, 0046/06, 0046/11
State `validated` (passed the safety checks, waits for review) and `validated_at timestamptz?`
(`ck_optimization_versions_validated`: a validated fix has its time and its after-version;
`app_rw` may update it). The guard: proposed → validated | approved | rejected; validated →
approved | rejected; approved → published | rejected; published → verified_live | verify_failed.
Into `validated` only with a passing `validation` event for the after-version. The legacy
`proposed → approved` (the deployed image, which writes no validation events) only while the
fix has no `validation` event; a later contract migration drops it. `validated_at` freezes with
the versions once the fix leaves `proposed`. `uq_optimization_versions_open` (same name, so it
still maps to `LISTING_BUSY`; the rebuild's `_next` name maps there too) covers
`proposed|validated|approved|published`. `uq_optimization_versions_tenant_id_id_listing_id` is the
key `fix_events` references.

#### `fix_events` (tenant, append-only) — 0046/05, 0046/10, 0046/11
One row per thing that happened to a fix, ordered by `seq` (identity): `kind` `state` (written by
the log triggers `optimization_versions_log_insert` / `_state` for every new fix and state move,
as the writer, with `app.user_id` and `app.job_id`), `request` (`prior_status`,
`prior_status_reason`, `prior_approved_version_id`: the listing as it was before the fix job took
it, recorded only; `issue_keys`, `target_fields`, `job_run_id`; a rollback's has no `issue_keys`,
`reason_code` `rollback` and, as `version_id`, the version of the fix it takes back), `validation` (`round` >= 1 with no
upper bound, `validation` = one `FixValidation`, `passed` = its verdict, `changes`, `report`,
`version_id`, `cost_usd`), `seller_edit` (`version_id`, `changed_paths`), `feedback`
(`reason_code`, open vocabulary, `note`; a reviewer's reject, or Kuinn's own stop:
`superseded`, `job_failed`). FKs: tenant (CASCADE), the fix through
`(tenant_id, fix_id, listing_id)` (NO ACTION; so an event names its fix's own listing), the
listing, and each version through `(listing_id, version_id)`. `actor_user_id` and `job_run_id` are soft
references. The 0042/07 append-only guard (DELETE only for the migrator's purge or prune), RLS on
the 0005 template, read roles see everything but `validation`, `changes`, `report`, `note`. One
backfilled `state` row (`reason_code backfilled_0046`) per fix that existed at upgrade.

#### `batch_items` (tenant) — 0046/07, 0046/10 (the FKs to batches, listings, products)
One row per bulk-draft item of a `generate` batch: `position` (0..19,999, unique per batch),
`product_id`, `marketplace` (`amazon|flipkart`; unique per batch with the product), `state`
(`queued|drafting|drafted|failed|skipped`), `skip_reason?` (exactly when skipped), `error_code?`
(an `ErrorCode`; required when failed), `retryable?`, `message?` (1..1000, not granted to the read
roles), `listing_id?` (`ON DELETE SET NULL (listing_id)`), `job_run_id?` (soft), `attempts`
(>= 0, no upper bound: the retry limit lives in code), `next_attempt_at?` (only while queued),
`cost_usd`, `finished_at` (exactly in an end state), `created_at`, `updated_at`. `app_rw`: SELECT,
INSERT and the progress columns; only the purges delete. Batches made before 0046 have no items.

**Purges (0046/08, 0046/09).** `purge_tenant_order()` takes `fix_events` before
`optimization_versions` and `batch_items` before `batches`, `listings` and `products`.
`purge_marketplace_account()` deletes and counts (`fix_events`) the events of the doomed fixes
(and of every doomed listing, the same rows since the fix FK carries the listing), right before
the fixes; `batch_items` only lose their `listing_id`.

**Rollback (redeploy the older image).** As migrator, before or right after the redeploy: move
`validated` fixes to `rejected` (the guard allows it and the trigger logs it); wait for in-flight
fix jobs or reject `proposed` fixes that already have a failed `validation` event (the old
`on_approved` would get GRD01 on them, as intended); `batch_items` of a running batch go stale
and are reconciled from `job_runs` by the newer code. The schema stays.

**Downgrade (local and CI only).** Refuses (GRD01) before anything changes while any v1.1 row or
value exists (a non-backfilled fix event, a batch item, a `validated` fix, a new-marketplace
definition or snapshot, a tag, a compliance summary, a digest or normalised error); then swaps
the index back, runs the B down files in reverse and drops the A columns in one transaction.

## Appendix D. V2 Week 2 — revision `0047_v2_market_data`

One expand-only revision, as migrator (design `docs/plans/V2-W2-0047-DESIGN.md`, revision 2).
CHECK constraints live only in `apps/api/alembic/sql/0047/` and the phase A lists of the revision.
No table is scanned while ACCESS EXCLUSIVE is held, and no existing table is held in ACCESS
EXCLUSIVE beyond one catalog-only statement.

**Phases.** A1a (autocommit, one idempotent `ALTER TABLE` on `listing_issues` only); A1b
(autocommit, its own statement: the membership FK NOT VALID, added only when `pg_constraint` has
no such name, never with a DROP, so it takes SHARE ROW EXCLUSIVE on `listing_issues` and
`tenant_memberships` and never ACCESS EXCLUSIVE; split from A1a because memberships are written
on every sign-in); A2 (autocommit, `VALIDATE CONSTRAINT` for the CHECK and the FK); A3
(autocommit, `ix_listing_snapshots_account_created` CONCURRENTLY after dropping an INVALID
leftover, `lock_timeout 0`, `statement_timeout 120s`); B (one transaction, `sql/0047/01..04`:
the table with no FK, both purge bodies, then every FK of the table, `tenants` first, then
`listings`, `listing_versions`, `listing_snapshots`, `health_scans`, SHARE ROW EXCLUSIVE until the
commit). A failed B rolls back and leaves A; a rerun repeats A as no-ops. Alembic stamps at the
end of B.

#### `listing_issues` — 0047 A1a, A1b, A2
`acknowledged_at timestamptz?` and `acknowledged_by_user_id uuid?` (`ck_listing_issues_acknowledged`:
both or neither; `fk_listing_issues_acknowledged_by_user_id` → `tenant_memberships (tenant_id,
user_id)`, the same shape as `resolved_by_user_id`). An acknowledged alert keeps `status = 'open'`,
so `ck_listing_issues_status`, `ck_listing_issues_open`, `li_one_open` (an acknowledged alert still
dedupes), the open partial indexes and `listing_issues_guard()` are unchanged; a closed issue
stays immutable through that guard. Which sources may be acknowledged (`monitor`,
`amazon_adapter`, `flipkart_adapter`) and set-once are repository rules
(`ListingIssueRepository.acknowledge`). Not audited (UI state; the who and when are on the row).
The read roles see both columns through their whole-table grant (no text).

#### `listing_snapshots` — 0047 A3
`ix_listing_snapshots_account_created (tenant_id, marketplace_account_id, created_at)`: the
monitor's daily event window per account (`changed_since`), and the snapshot prune's SKU pages. No
column change; no `digest_version` until a second digest rule exists (NULL will mean rule 1).

#### `listing_keyword_sets` (tenant, append-only) — 0047/01, 0047/04
The trusted keyword clusters of one succeeded scan of a Kuinn listing: `listing_id`, `scan_id`
(unique per tenant: one set per scan), `listing_version_id` (the version the scan read: a draft target's
own version, or for a snapshot target the listing's current version when the scan inputs were
built), `snapshot_id?` (a snapshot
target), `engine_version` (1..120), `clusters` and `coverage` (jsonb arrays of at most 5, each at
most 256 KiB), `created_at`. The DB keeps the shape only: the keyword `source` list and the
empty-demand rule live in the contract (`KeywordTerm`) and the store hook. FKs: tenant (CASCADE);
listing, version (also `(listing_id, listing_version_id)`, so the version is the set's listing's),
snapshot and scan, all NO ACTION and tenant-bound. Indexes: `ix_listing_keyword_sets_listing
(tenant_id, listing_id, created_at DESC)` (the latest set) and `ix_listing_keyword_sets_snapshot
(tenant_id, snapshot_id) WHERE snapshot_id IS NOT NULL` (the snapshot FK's referencing side) and
`ix_listing_keyword_sets_version (listing_version_id)` (both version FKs' referencing side, for the
purges' version deletes). The
0042/07 append-only guard (DELETE only for the migrator's purge or prune), SELECT and INSERT for
`app_rw`, RLS on the 0005 template, read roles see every column but `clusters` and `coverage`.
**Writer:** the scan store's keyword hook only (`services/listing_health/keyword_store.py`), inside
the scan's fenced terminal transaction after the scan row, in a SAVEPOINT (a refused set is logged
`keyword_set.write_failed` and the scan is kept), while `KEYWORDS_ENABLED` is on for the tenant and
the scan is of a Kuinn listing with a current version (a creation scan's set is written with its scan
in the draft job's terminal transaction; never
the fix job's rescore of a proposed version, which passes no keyword target; a post-publish
`fix_verify` scan of a fresh snapshot does store one); a reused scan copies its
source's set. **Growth:** no trim in Week 2 (design 2.3). Each succeeded scan writes one set, and
a reused scan (no spend) copies its source's whole set: the reuse source is the newest succeeded
scan of the digest, a reused one included, so a skipped copy would starve the next reuse. While keywords are on, a
listing whose category has a pack reuses only a scan that looked for keywords: it has a set, or its
job's `result_json.keywords.answer` is `none` or `thin` (each scan with a keyword target writes
`found`, `none` or, when it read too little to say, `thin` there, a copy as its source; a creation
scan's answer is in its draft job). The
retention step keeps the newest set of each listing and every set younger than
`LISTING_KEYWORD_SET_RETENTION_DAYS` (reuse looks back 24 h only). **Readers:** `keywords_listing_get` (the latest, on
`ix_listing_keyword_sets_listing`), the apply's latest-set check, and the competitor refresh's search
of a listing with no search terms of its own, all only while `KEYWORDS_ENABLED` is on for the tenant.

**Purges (0047/02, 0047/03).** `purge_tenant_order()` is 0046's with `listing_keyword_sets` right
before `health_check_results`. `purge_marketplace_account()` is 0046's plus one counted DELETE
(`listing_keyword_sets`) right after the doomed scans are collected: the sets of every doomed
listing, every doomed scan (the chain included) and every snapshot of the account.

**Rollback (redeploy the older image).** Nothing to do: the older image never names the new
columns or the table; the purges' extra count key is read generically.

**Downgrade (local and CI only).** Refuses (GRD01) before anything changes while a keyword set or
an acknowledged alert exists; then drops the index CONCURRENTLY and, in one transaction, runs the
B down files in reverse (the purges back to 0046's bodies byte for byte) and drops the A columns
(their CHECK and FK go with them).

## Appendix E. V2 Week 3 — revision `0048_v2_category_registry`

One expand-only revision, as migrator (v2-7 PLAN P4 and D3, CODE-PLAN T21 as revised by the 12 Dec
Week 3 refresh). The reserved name keeps its number and holds `category_requests` only; the
reserved `category_registry` table is not created (the registry is the data file
`app/core/data/category_registry.json`, v2-7 D2). CHECK constraints live only in
`apps/api/alembic/sql/0048/`.

**Steps.** One transaction, `SET lock_timeout = '5s'` first, `sql/0048/01..04`, each an up/down
pair: `01` the table with no FK; `02` the purge order; `03` every FK of the table, `tenants` in its
own statement first, then `products` and `tenant_memberships`; `04` the staff aggregate. ADD FOREIGN KEY takes SHARE ROW
EXCLUSIVE on the referenced table until the commit, milliseconds later; the new table is empty,
so nothing is validated by a scan. `tenant_memberships` is written on every sign-in: its writers
wait at most the 5 s lock_timeout, and a failed run rolls back whole and can be rerun.

#### `category_requests` (tenant) — 0048/01, 0048/03
The seller's own words for a category Kuinn does not offer ("My category isn't here"), saved
through `catalog_category_requests_create` behind `CATEGORY_REQUESTS_ENABLED`. Columns: `id`,
`tenant_id`, `product_id uuid?` (the product the seller was adding, or none), `words text` (1..120
characters, no control character: `ck_category_requests_words`; the service trims and NFC-normalises
first and refuses every Cc, Cf, Zl and Zp character except U+200C and U+200D, the Indic
joiners it keeps on purpose; the CHECK is the narrower backstop, which the joiners and U+2028
pass), `words_key text`
(the words casefolded with whitespace runs single-spaced, 1..360 characters because a casefold can
grow a string up to 3x, `ß` to `ss`: `ck_category_requests_words_key`), `created_by uuid` (the
member who typed them), `created_at`, `updated_at` (`set_updated_at` trigger). Keys:
`uq_category_requests_tenant_id_id`; `uq_category_requests_product (tenant_id, product_id) WHERE
product_id IS NOT NULL` (one request per product; the service's upsert replaces the words in
place); rows without a product are not deduplicated. FKs: tenant (CASCADE); `(tenant_id,
product_id)` to `products` (products are soft-deleted, so a request outlives its product's
delete until the tenant purge); `(tenant_id, created_by)` to `tenant_memberships (tenant_id,
user_id)`, NO ACTION, as on `photo_links.requested_by`: a membership is only deactivated, never
deleted, except by the tenants CASCADE of the final purge, which runs after the data phase has
deleted every request. Indexes: the partial unique above (the product FK's referencing side;
`product_id = $1` implies NOT NULL), `ix_category_requests_created (tenant_id, created_at)` (the
100-a-day cap without a product, and the tenant FK's side) and `ix_category_requests_created_by
(tenant_id, created_by)` (the membership FK's side). **Grants:** `app_rw` SELECT and INSERT, and
UPDATE of `words`, `words_key` and `updated_at` only (the 0000 default privileges also gave
UPDATE of every column and DELETE: revoked, with TRUNCATE); `app_ro` and `app_platform_ro` SELECT
of every column but `words` and `words_key` (the key is only the words casefolded, so it is the
seller's text too). RLS ENABLE and FORCE with `t_tenant`, `t_platform` and `t_migrator` (the 0005
template); through `t_platform` the read roles see a request's ids and times, never its words.

**Staff aggregate (0048/04).** `category_request_counts(since timestamptz) RETURNS TABLE
(words_key text, requests bigint, tenants bigint)` (v2-7 CODE-PLAN B7): owned by the migrator,
`SECURITY DEFINER`, `STABLE`, `SET search_path = pg_catalog, public, pg_temp`, EXECUTE revoked
from PUBLIC and granted to `app_platform_ro` only (`app_ro` inherits it through the 0000
bootstrap; `app_rw` reaches it only by `SET ROLE`, as `platform_scope()` does). Over the requests
created at or after `since`, it returns each key that at least two tenants typed, with its
request and tenant counts, and folds every other key into one `(other, single tenant)` row, left
out when nothing is folded. It reads every tenant through `t_migrator` and returns no tenant,
product or member id. The read roles have no grant on `words_key`, so this is the only staff read
of the key; the staff CLI (`categories requests`, W3C-39) needs no migration of its own. Its body
is `BEGIN ATOMIC`, so the table cannot be dropped while the function exists.

**Purge (0048/02).** `purge_tenant_order()` is 0047's body with `category_requests` on its own
line right before the `'product_colourways', ... 'products'` line: ahead of `products` and
`marketplace_accounts`, behind every listing table; `photo_links` and `image_candidates` stay
first. `tenant_memberships` is never in the array (the final purge's tenants CASCADE removes it).
`purge_marketplace_account()` is unchanged: a request names no account or listing.

**Rollback (redeploy the older image).** Nothing to do: the older image never names the table.

**Downgrade (local and CI only).** Refuses (GRD01) before anything changes while a request
exists; then, in the same transaction, runs the down files in reverse: drops the staff
aggregate and the FKs, restores 0047's purge body byte for byte and drops the table (its trigger
and policies go with it).

## Appendix F. V2 Week 3 — revision `0050_v2_competitor_snapshots`

One expand-only revision, as migrator (v2-6 PLAN D9, CODE-PLAN T15 as revised by the Week 3
decisions of 14 Dec 2026: option B for the capability vocabulary, so no CHECK widen; money kept as
given, A3a open; no gaps columns, W3-ADV-PRE). The reserved name keeps its number and holds
`comparables` only. CHECK constraints live only in `apps/api/alembic/sql/0050/`.

**Steps.** One transaction, `SET lock_timeout = '5s'` first, `sql/0050/01..04`, each an up/down
pair: `01` the table with no FK; `02` the tenant purge order; `03` the account purge; `04` every FK
of the table, `tenants` in its own statement first, then `listings`, `marketplace_accounts` and
`job_runs`. ADD FOREIGN KEY takes SHARE ROW EXCLUSIVE on the referenced table until the commit,
milliseconds later; the new table is empty, so nothing is validated by a scan. `job_runs` is
written by every worker: its writers wait at most the 5 s lock_timeout, and a failed run rolls back
whole and can be rerun.

#### `comparables` (tenant) — 0050/01, 0050/04
0054 (Appendix I) lets a set belong to a product instead of a listing and adds `product_id` and
`own_price`; the rest of this section still holds.

One stored competitor refresh of a Kuinn listing (W3CA-26 writes it; `competitors_listing_get`
reads the latest). Columns: `id`, `tenant_id`, `listing_id`, `marketplace_account_id` (the account
the reads went through), `job_run_id uuid?` (the refresh job; NULL once job retention prunes it),
`anchor_sku text` (1..200: `ck_comparables_anchor_sku`), `anchor_asin text?` (`^[A-Z0-9]{10}$`:
`ck_comparables_anchor_asin`; none for a draft), `query jsonb` (the search terms, an array of at
most 3: `ck_comparables_query`), `own jsonb?` (the seller's own item, an object:
`ck_comparables_own`), `items jsonb` (the comparables, an array of at most 10:
`ck_comparables_items`), `pricing text` (`ok`, `partial` or `role_missing`:
`ck_comparables_pricing`), `cannot_measure text[]` (the closed `CannotMeasure` list of the
competitor models, at most 10 entries, no NULL: `ck_comparables_cannot_measure`; the models
refuse a repeat, the DB does not), `partial boolean`,
`fetched_at timestamptz`, `created_at`. Each jsonb is at most 256 KiB (`pg_column_size`). `items`
and `own` hold the frozen `ComparableItem` JSON (`api/v1/schemas/competitors.py`, W3CA-07); a
price inside is a `MarketAmount {amount, currency}`, Amazon's amount text exactly as given plus
its currency: nothing is converted, rounded or stored in minor units (A3a). The price position is
derived from them at read, so it has no column. Keys: `uq_comparables_tenant_id_id`;
`uq_comparables_job_run_id (tenant_id, job_run_id)` (one row per refresh job, so a retried attempt
writes one row; NULLs are distinct). FKs: tenant (CASCADE); `(tenant_id, listing_id)` to
`listings` ON DELETE CASCADE (a set has no meaning without its listing); `(tenant_id,
marketplace_account_id)` to `marketplace_accounts`, NO ACTION (the account purge deletes the sets
first); `(tenant_id, job_run_id)` to `job_runs` ON DELETE SET NULL (`job_run_id`) (PG 15+, as
0042 `health_scans`). Indexes: `ix_comparables_listing (tenant_id, listing_id, fetched_at DESC)`
(the latest set, the keep-10 prune and the listing FK's side) and
`ix_comparables_marketplace_account (tenant_id, marketplace_account_id)` (the account FK's side);
the job FK's side is the unique key. No trigger. **Grants:** `app_rw` SELECT, INSERT and DELETE
(the keep-10 prune; the 0000 default privileges also gave UPDATE: revoked, with TRUNCATE);
`app_ro` and `app_platform_ro` SELECT of every column but `items`, `own`, `query` and `pricing`
(other sellers' text and the search; v2-6 CODE-PLAN B7). RLS ENABLE and FORCE with `t_tenant`,
`t_platform` and `t_migrator` (the 0005 template). The v2-6 `gaps` and `gaps_scan_id` columns and
their `health_scans` FK are not created (W3-ADV-PRE; Q14: a later nullable expand).

**Purges (0050/02, 0050/03).** `purge_tenant_order()` is 0048's body with `comparables` on its own
line right after `listing_keyword_sets`: ahead of `job_runs`, `health_scans`, `listings` and
`marketplace_accounts`; `photo_links` and `image_candidates` stay first.
`purge_marketplace_account()` is 0047's body (0048 does not touch it) with one DELETE, counted as
`comparables`, right after the keyword-set DELETE and before the fix events: every set of a doomed
listing or read through the account (a reconnect moves the listings to the new account, not their
older sets), ahead of the job, listing and account deletes. A competitor refresh job keeps
`listing_id` NULL (its listing is its `entity_id`), so the live-lease check and the job DELETE
also match `entity_type = 'competitor_refresh' AND entity_id = ANY (doomed)`: a running refresh of
a doomed listing refuses the purge, and the account's refresh jobs go with it.

**Reads and the refresh request (W3CA-28, W3CA-29; Week 4, no schema change).**
`competitors_listing_get` reads the listing's newest set (`ComparableRepository.latest`) and
recomputes the price position from `own` and `items`. `competitors_listing_refresh` enqueues one
`bulk_import` job about `competitor_refresh` (entity = the listing, `listing_id` NULL) in one
transaction: a transaction advisory lock on `market_jobs:<tenant>`, then on
`competitor_refresh:<listing>`; the live job of the listing is returned; else the cooldowns read
`job_runs` (`last_succeeded_at`, 6 h after a success, the stops `no_item` and `switch_off` left
out; `last_unsuccessful_at`, 15 min after a `failed` or `dead_letter` job or one of those stops);
else at 3 live refreshes in the tenant (`count_live_entity_type`) the request is 429; else the
job and one `competitor_refresh.requested` audit row (entity `listing`). The values are the Q13
defaults (`services/market_data/competitors.py`), decided 18 Dec 2026 under the owner's
delegation.

**Rollback (redeploy the older image).** Nothing to do: the older image never names the table.

**Downgrade (local and CI only).** Refuses (GRD01) before anything changes while a set exists;
then, in the same transaction, runs the down files in reverse: drops the FKs, restores 0047's
account purge and 0048's tenant purge bodies byte for byte and drops the table (its policies go
with it).

## Appendix G. V2 fix — revision `0052_v2_fix_not_applied`

One expand-only revision, as migrator, chained on `0050_v2_competitor_snapshots` (0051 stays
reserved for the fee tables). It builds the worker restore that Appendix C left out.

**Why.** A "Fix with Kuinn" on a `blocked` or `failed` listing moves it to `generating` at request
(the V1 regenerate move; the fix's `request` row in `fix_events` records the status, reason and
approval pointer first). A fix that was rejected (its safety checks failed, or its job ended
`failed`, `dead_letter` or `cancelled` without a version) then went on to
`failed/generation_failed`, so the seller saw "Error" for a listing the fix never changed.

**Event and edges.** The event `fix_not_applied` (both event CHECKs) and four `worker` edges, none
with `requires_current_approval` or `voids_approval`:

| from | to | allowed_reasons | requires_from_reason | used by |
|---|---|---|---|---|
| generating | blocked | every blocked reason | - | the terminal hook |
| generating | failed | every failed reason | - | the terminal hook |
| failed | blocked | every blocked reason | generation_failed | the staff repair |
| failed | failed | publish_failed, publish_partial, marketplace_rejected | generation_failed | the staff repair |

`ck_listing_status_transitions_moves` gains `OR (from_status = 'failed' AND event =
'fix_not_applied')` for the last row.

**What reads it.** `generation_hooks._fail_listing`: for a `health_fix` check job whose fix drafted
nothing and whose `request` row recorded `blocked` or `failed` with a reason, the move goes back
to that status and reason (the job as actor) with one `listing.fix_not_applied` audit row;
every other generate job keeps the `failed/generation_failed` move. The approval pointer is not
restored: the request cleared it, and only a person approves. The staff CLI `listings
restore-fix-state` applies the same rule to listings the old hook already failed (their newest
generate job is that fix job), once.

**Phases.** A1 (autocommit): one `ALTER TABLE` per table, each CHECK `DROP CONSTRAINT IF EXISTS` +
`ADD ... NOT VALID`. A2 (autocommit): `VALIDATE CONSTRAINT`. B (one transaction): the four edges,
`ON CONFLICT DO NOTHING`. Downgrade (local and CI only) refuses (GRD01) while a listing's last
event is `fix_not_applied`, deletes the edges, then restores the 0022 lists and the 0004 moves
CHECK in the same two phases.

## Appendix H. V2 Week 4 — revision `0051_v2_fee_tables`

One expand-only revision, as migrator (v2-6 PLAN D9, D10; CODE-PLAN T16 without `fee_estimates`,
which waits on Q42; owner delegation of 18 Dec 2026: Q37 tenant-owned, Q48 all 5 marketplaces,
Q49 category key from category_templates). The reserved name keeps its number and holds
`fee_tables` only. CHECK constraints live only in `apps/api/alembic/sql/0051/`. Chained on
`0052_v2_fix_not_applied` (Appendix G): 0051 was re-parented from 0050 onto 0052 because 0052
shipped first.

**Steps.** One transaction, `SET lock_timeout = '5s'` first, `sql/0051/01..04`, each an up/down
pair: `01` the table with no FK; `02` the audit allow-list; `03` the tenant purge order; `04`
every FK of the table, `tenants` in its own statement first, then `tenant_memberships`. The new
table is empty, so no FK scans anything; `tenant_memberships` writers wait at most 5 s.

#### `fee_tables` (tenant) — 0051/01, 0051/04
A brand's own fee table for one marketplace and category (PROFIT-08 lists them, PROFIT-B5 saves
them). Columns: `id uuid` (no default: the service derives it with uuid5 from the tenant,
marketplace and category), `tenant_id`, `marketplace text` (all 5 `Marketplace` values:
`ck_fee_tables_marketplace`), `category text` (the `Slug` pattern `^[a-z0-9_]{2,64}$`:
`ck_fee_tables_category`; checked against `category_templates` in the service, not by an FK,
since that table has no unique (marketplace, category)), `rules jsonb` (an object of at most
16 KiB: `ck_fee_tables_rules`; opaque here, the API's `FeeRules` checks the shape), `version
integer` (at least 1: `ck_fee_tables_version`; up by one per save, the If-Match), `updated_by`
(a member), `updated_at` (`set_updated_at`), `created_at`. Keys: `uq_fee_tables_tenant_id_id`,
`uq_fee_tables_pair (tenant_id, marketplace, category)`. FKs: tenant (CASCADE); `(tenant_id,
updated_by)` to `tenant_memberships`, NO ACTION (a membership is only deactivated). Index:
`ix_fee_tables_updated_by` (the membership FK's side). **No seeded rates:** no row is written by
the migration, and a pair with no row reads `not_set` (version 0, no rules). No fee, rate or GST
value is stored anywhere but in a brand's own `rules`.

**Grants:** `app_rw` SELECT, INSERT and UPDATE of `rules`, `version`, `updated_by` and
`updated_at` only (the 0000 default privileges also gave UPDATE of every column and DELETE:
revoked, with TRUNCATE), so `tenant_id`, `marketplace` and `category` never change; `app_ro` and
`app_platform_ro` SELECT of every column but `rules` (v2-6 CODE-PLAN B7). RLS ENABLE and FORCE
with `t_tenant`, `t_platform` and `t_migrator` (the 0005 template).

**Save (PROFIT-07, `FeeTableRepository.upsert`).** One statement fenced on the expected version:
expected 0 is an INSERT at version 1 with `ON CONFLICT DO NOTHING`; expected n is an UPDATE to
version n + 1 where the stored version is still n. No row back means the version moved (409
`STALE_VERSION` in the service).

**Audit and purges (0051/02, 0051/03).** `audit_allowlist()` is 0046's body (0047, 0048, 0050 and 0052
do not touch it) plus `fee_table`: `marketplace`, `category`, `version` and `rules_digest`, never
the rules. `purge_tenant_order()` is 0050's body with `fee_tables` on its own last line, after
`rules`: it references no table in the array and none references it. `purge_marketplace_account()`
is untouched: fee tables have no account and stay when an account goes.

**Rollback (redeploy the older image).** Nothing to do: the older image never names the table.

**Downgrade (local and CI only).** Refuses (GRD01) before anything changes while a fee table
exists; then, in the same transaction, runs the down files in reverse: drops the FKs, restores
0050's purge order and 0046's allow-list bodies byte for byte and drops the table (its trigger
and policies go with it).

## Appendix I. V2 Week 2 — revision `0054_v2_product_research`

One expand-only revision, as migrator, chained on `0051_v2_fee_tables` (T10; T14 and T15 use it
with no change of their own). It lets a stored research belong to a product that has no listing
and no Amazon item yet. CHECK constraints live only in `apps/api/alembic/sql/`.

**Steps.** One transaction, `SET lock_timeout = '5s'` first, `sql/0054/01..03`, each an up/down
pair: `01` the columns, the CHECKs, the index and the grant; `02` the account purge; `03` the FK to
`products`, last. `01` holds `comparables` for the length of the transaction: a refresh that
stores or a screen that reads waits for it (the table is small, at most 10 rows per owner, so its
one scan is short). `03` takes SHARE ROW EXCLUSIVE on `products`: writers of products wait until
the commit right after. No stored row is rewritten, and there is no backfill.

#### `comparables` (tenant) — what 0054 changes
- `listing_id` may be NULL. `product_id uuid?` is new: the style or the single product (a size
  uses its style's research). Exactly one of the two is set: `ck_comparables_owner`. Every row from
  before has its listing.
- `own_price jsonb?` is new: `{amount, currency, source, at}`, the own price the research used,
  where it came from (`amazon_listing`: the seller's live offer; `kuinn`: the price saved on the
  product) and when. An object of at most 1 KiB: `ck_comparables_own_price`. Written and read only
  by `services/market_data/own_price.py`. NULL on every older row: the source is then not known and
  is never guessed. New facts never go inside `own` or `items`: the answer models refuse an unknown
  key there, so an older image could not read the row.
- For a product: `anchor_sku` is the product's SKU, `anchor_asin` and `own` are NULL.
- FK `fk_comparables_product_id (tenant_id, product_id)` to `products` ON DELETE CASCADE, so a brand
  can never name another brand's product. Index `ix_comparables_product (tenant_id, product_id,
  fetched_at DESC) WHERE product_id IS NOT NULL` (the latest set, the keep-10 prune and the FK's
  side).
- **Grants:** `app_ro` and `app_platform_ro` also see `product_id`, never `own_price`. `app_rw` keeps
  SELECT, INSERT and DELETE and never updates. The RLS policies go by `tenant_id` and cover the new
  rows.

**Repository.** `ComparableRepository.add` refuses a set with no owner or two and prunes only the
owner it has; `latest_for_product` and `prune_product` stand beside `latest` and `prune`. A product's
sets and those of its listings never answer or prune for each other.

**The job.** It keeps `entity_type = 'competitor_refresh'`; for a product the `entity_id` is the product
and the payload names `product_id` and `marketplace_account_id`.

**The routes (T15).** `competitors_product_refresh` and `competitors_product_get` work on the live
product. A size or colour is its style before the lock, so a press on either is one job. The locks, the
live job, the waits and the cap are those of Appendix F, one function for both owners
(`services/market_data/competitors.py`), with the product as the entity of the job and of the audit row.
Nothing is queued for a product with no category, for one whose category has no Amazon type, or with no
active Amazon account. The job makes at most one search and one price read, both GET. The GET reads
`latest_for_product` and places the price saved on the product now. A style is placed by the one price
all its live sizes sell at (a size's own, else the style's); with two prices it has no place, only the
range.

**Purges (0054/02).** `purge_marketplace_account()` is 0050's body with one change in two places: the
live-lease check and the job DELETE match a `competitor_refresh` job by its entity (a doomed listing)
**or** by `payload_json ->> 'marketplace_account_id'`. The entity of a product's job is no listing, so
without this the purge would not see it while it runs, and its row would stay. A refresh of a
listing that has moved to another account is found the same way while its payload names the old one.
The sets are deleted by their account since 0050. `purge_tenant_order()` is untouched:
`comparables` already goes before `products`.

**Rollback (redeploy the older image).** The schema stays. The older image names neither new column,
reads and writes by `listing_id`, and never meets a product's row. It refuses the payload of a
product's job (`docs/runbooks/V2-RELEASE.md`, S2).

**Downgrade (local and CI only).** Refuses (GRD01) before anything changes while a set has a product
or an own price; then, in the same transaction, runs the down files in reverse: drops the FK,
restores 0050's account purge byte for byte, drops the index, the CHECKs and both columns and makes
`listing_id` NOT NULL again.
