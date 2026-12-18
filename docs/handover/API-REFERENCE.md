# AI Marketplace OS API reference (v3.0.0)

> Generated from `packages/schemas/jsonschema/openapi.json` by `scripts/docs/gen_api_reference.py`. Do not edit by hand: change the code, export the contract, then run `make docs-handover`.

This is the complete reference of the backend's HTTP API for the frontend and AI teams. It lists all 164 operations: what each one does, who may call it, what to send and what comes back. The same contract ships as generated TypeScript types in the npm package `@maniacultasset/schemas` (GitHub Packages), which the frontend installs under the alias `@mkos/schemas`, so never hand-write a request or response type.

- Read **Conventions** first: auth, tenants, idempotency, concurrency, paging, errors and jobs work the same everywhere.
- Then use the **summary table** to find an operation, and its section for the details.
- For an interactive view, open [`swagger.html`](swagger.html) in a browser. It opens straight from disk because the spec is embedded in it; the Swagger UI scripts load from `cdn.jsdelivr.net`, so the browser needs internet access.
- For the bigger picture, read the other handover documents in this folder: [`ARCHITECTURE.md`](ARCHITECTURE.md) (how the backend is built and deployed), [`DATABASE.md`](DATABASE.md) (tables, relations and the listing status machine) and [`FRONTEND-GUIDE.md`](FRONTEND-GUIDE.md) (screen by screen integration).

## Base URLs

Every path below already includes its prefix: all routes are under `/api/v1` except `/healthz` and `/readyz`. The full URL is the base URL plus the path, for example `http://localhost:8000/api/v1/auth/login`.

| Environment | Base URL | Notes |
|---|---|---|
| Local (your machine, `make dev`) | `http://localhost:8000` | Port is `API_HOST_PORT` (default 8000). |
| Local mock (`make mock`) | `http://127.0.0.1:4010` | Answers every operation with its example from the contract; send `Prefer: code=<status>` for a declared error. No database, no real data. |
| Staging | `https://api.staging.<DOMAIN>` | Placeholder: filled in after the GCP rollout. |
| Production | `https://api.<DOMAIN>` | Placeholder: filled in after the GCP rollout. |

## How to regenerate

```bash
make docs-handover
```

It rewrites this file and `swagger.html` from the committed `openapi.json`. When an API changes, first re-export the contract (`make -C packages/schemas all`, checked by `make schemas-drift`), then run `make docs-handover`. The generator fails if any operation in the spec is missing from the summary table. `python scripts/docs/gen_api_reference.py --check` exits 1 when the committed files are out of date.

## Words used in this reference

| Term | Meaning |
|---|---|
| **Tenant** | One brand (one seller business). All data belongs to exactly one tenant. Your access token names the active tenant; no route takes a `tenant_id`. |
| **Member / role** | A user's membership in a tenant, with one role: `owner`, `admin`, `operator` or `reviewer`. A user can belong to several tenants. |
| **Product** | The seller's facts about one item (SKU, title, category, attributes, images), independent of any marketplace. |
| **Family / variant** | Apparel is sold as a style (the family, one parent product) with child variant products, one per colour and size. The backend stores the full size x colour matrix, so the AI never invents a variant that does not exist. |
| **Listing** | One product prepared for one marketplace (for example the Amazon listing of SKU-001). It has two states: our lifecycle `status` (`created`, `generating`, `validated`, `needs_review`, `approved`, `publishing`, `published`, `blocked`, `failed`) and the marketplace's own view, `marketplace_state` (`not_submitted`, `processing`, `pending_review`, `live`, `partially_live`, `inactive`, `rejected`, `removed`). |
| **Listing version** | An immutable snapshot of a listing's content (a `CanonicalListing`). Generation and every human edit create a new version; `current_version_id` points to the newest. |
| **Maker-checker** | Whoever generated or edited a version (or an earlier version since the last full generation) can never approve it; another active reviewer or owner must. This stops one person from both writing and signing off content. A violation is a 403 `MAKER_CHECKER_VIOLATION` on that item inside the 200 batch answer of `POST /api/v1/listings/approve`. |
| **Marketplace account** | A seller account on Amazon or Flipkart connected with OAuth. The backend stores its tokens encrypted and never returns them. |
| **Job run** | One background job (generate, publish, import, image check, brand embed, status sync). A 202 answer gives its `job_id`; read it with `GET /api/v1/jobs/{job_id}`. |
| **Issue** | A problem found on a listing (a rule failure, a marketplace rejection), with an error code and a suggested fix. Shown in the issue inbox. |
| **Human task** | A question only a person can answer, such as a missing fact or a reconnect. Shown in the task inbox. |
| **Rules Engine** | The deterministic checker. It validates listing content against versioned rules and marketplace templates and answers with an `ErrorReport`. |

## Conventions every call follows

These rules hold for every operation below. The per-operation sections do not repeat them.

### Authentication

Every `/api/v1` route except `auth/login`, `auth/refresh`, `auth/logout` and the OAuth callback needs an **access token** in the `Authorization` header:

```http
Authorization: Bearer <ACCESS_TOKEN>
```

- **Log in.** `POST /api/v1/auth/login` with `{"email", "password"}` returns `access_token`, `refresh_token`, `expires_in` (seconds) and the user's `memberships`. The active tenant is the one the user used most recently. Every refusal (a wrong password, an unknown email, and so on) is the same `401 UNAUTHENTICATED`, so the answer never tells an attacker which part was wrong. Login is limited to 5 tries a minute per IP and email.
- **Token lifetimes.** The access token lives 30 minutes and the refresh token 14 days (the defaults of `ACCESS_TOKEN_TTL_MINUTES` and `REFRESH_TOKEN_TTL_DAYS`). Read `expires_in` instead of hard-coding it.
- **Refresh.** `POST /api/v1/auth/refresh` with `{"refresh_token"}` returns a new pair and the old refresh token stops working (rotation). Reusing an already rotated refresh token revokes the whole chain (the token "family") and answers 401, because it means a token was stolen or copied. So **serialise refreshes** in the client: two tabs refreshing the same token at once count as reuse and log the user out.
- **Log out.** `POST /api/v1/auth/logout` with `{"refresh_token"}` revokes the family and always answers `204`. An access token already issued stays valid until it expires, so drop it from memory.
- **Who am I.** `GET /api/v1/auth/me` returns the user, the active tenant, the role and all memberships.
- **Switch tenant.** `POST /api/v1/auth/switch-tenant` with `{"target_tenant_id"}` returns a brand-new token pair (a new family) for another tenant the user is an active member of. A tenant the user is not in is `404`. Replace both tokens; the old ones keep pointing at the old tenant.
- **401 vs 403.** A missing, expired or invalid token is `401 UNAUTHENTICATED` (with `WWW-Authenticate: Bearer`). A valid token whose role lacks the permission is `403 PERMISSION_DENIED`.

```mermaid
sequenceDiagram
  participant FE as Frontend
  participant API as API /api/v1
  FE->>API: POST /auth/login (email, password)
  API-->>FE: 200 access_token, refresh_token, expires_in, memberships
  FE->>API: GET /listings (Authorization: Bearer access)
  API-->>FE: 200 page of listings
  Note over FE,API: access token expires after expires_in seconds
  FE->>API: GET /listings (expired token)
  API-->>FE: 401 UNAUTHENTICATED
  FE->>API: POST /auth/refresh (refresh_token)
  API-->>FE: 200 new access_token and new refresh_token
  FE->>API: GET /listings (retry once, new access token)
  API-->>FE: 200 page of listings
  FE->>API: POST /auth/switch-tenant (target_tenant_id)
  API-->>FE: 200 new token pair for the other tenant
  FE->>API: POST /auth/logout (refresh_token)
  API-->>FE: 204
```

How to read it: time runs top to bottom. Solid arrows are requests from the frontend, dashed arrows are the API's answers. The middle part shows the normal recovery from an expired access token: one refresh, then retry the original call once. If the refresh itself answers 401, the session is over: send the user to the login screen. The last two calls show a tenant switch and a log out.

<sub>Source: apps/api/app/api/v1/routers/auth.py, apps/api/app/api/v1/deps.py, apps/api/app/services/auth.py, apps/api/app/core/config.py, apps/api/app/api/rate_limit.py</sub>

### Roles and permissions

Each operation requires one **action** (shown as "Permission" in every operation, from the `x-mkos-action` field of the spec). A member may call it only if their role holds that action. The role comes from the membership row in the database, never from the token, so a role change applies on the next request.

| Action | owner | admin | operator | reviewer | Operations |
|---|---|---|---|---|---|
| `analytics:read` | yes | yes | yes | yes | 3 |
| `listing:approve` | yes | - | - | yes | 2 |
| `listing:edit` | yes | - | yes | - | 5 |
| `listing:generate` | yes | - | yes | - | 5 |
| `listing:publish` | yes | - | yes | - | 3 |
| `listing:regenerate` | yes | - | yes | yes | 3 |
| `marketplace:connect` | yes | yes | - | - | 4 |
| `product:import` | yes | - | yes | - | 29 |
| `settings:manage` | yes | yes | - | - | 9 |
| `team:manage` | yes | yes | - | - | 6 |
| `tenant:read` | yes | yes | yes | yes | 61 |

Public operations (`x-mkos-action: public`) need no token. `/healthz` and `/readyz` carry no action at all. A role not in the table holds nothing. The sign-up queue (`x-mkos-action: platform:admin`, ADR-0019) is not in the table: it needs the caller's own `users.is_platform_admin` flag, whatever their role.

<sub>Source: apps/api/app/core/rbac.py, apps/api/app/api/v1/deps.py</sub>

### Tenant scoping

A **tenant** is one brand. The tenant of every request is the `tid` inside the access token; no route accepts a `tenant_id` in the path, query or body (the one exception is `target_tenant_id` on `auth/switch-tenant`, which is checked against the caller's own memberships). The database enforces the same boundary with row-level security, so a bug in one query still cannot leak another tenant's rows.

An object that belongs to another tenant answers **`404 NOT_FOUND`, never `403`**, so the API never confirms that someone else's id exists.

<sub>Source: apps/api/app/api/v1/deps.py (get_current_principal binds the tenant), apps/api/app/api/v1/routers/auth.py (switch-tenant), docs/architecture/DATABASE.md (RLS)</sub>

### Idempotency-Key

Operations that start background work or change several rows require an `Idempotency-Key` header, so a retry after a network error never does the work twice.

- **Value:** 1 to 255 visible ASCII characters. Use a fresh UUID per user action, and reuse it only to retry that same action.
- **Replay:** the same key, the same method and path, the same body and the same member within **24 hours** returns the stored first answer (same status, same body) without running the work again. A stored `422` is replayed too.
- **Mismatch:** the same key with a different body, a different endpoint or a different member is `409 IDEMPOTENCY_KEY_REUSED`.
- **Failures are not stored:** if the first call failed with an error, the key is released, and a retry with the same key runs again.
- **Expiry:** after 24 hours the key counts as new.
- For a multipart upload, the "body" that is compared is the bytes of the `file` part, not the raw multipart body (its boundary is random).

These operations require it:

- [`POST /api/v1/tenants`](#post-apiv1tenants) (`tenants_create`)
- [`POST /api/v1/brand/documents`](#post-apiv1branddocuments) (`brand_documents_upload`)
- [`POST /api/v1/products/bulk`](#post-apiv1productsbulk) (`products_bulk`)
- [`POST /api/v1/products/bulk-delete`](#post-apiv1productsbulk-delete) (`products_bulk_delete`)
- [`POST /api/v1/products/{product_id}/category-suggestion`](#post-apiv1productsproduct_idcategory-suggestion) (`products_category_suggest`)
- [`POST /api/v1/products/{product_id}/size-chart-read`](#post-apiv1productsproduct_idsize-chart-read) (`size_chart_read_create`)
- [`POST /api/v1/products/{product_id}/size-run`](#post-apiv1productsproduct_idsize-run) (`products_size_run_create`)
- [`POST /api/v1/skus/suggestion`](#post-apiv1skussuggestion) (`skus_suggest`)
- [`POST /api/v1/imports/column-maps`](#post-apiv1importscolumn-maps) (`imports_column_map_create`)
- [`POST /api/v1/imports/column-maps/{map_id}/confirm`](#post-apiv1importscolumn-mapsmap_idconfirm) (`imports_column_map_confirm`)
- [`POST /api/v1/imports/{import_id}/draft`](#post-apiv1importsimport_iddraft) (`imports_draft`)
- [`POST /api/v1/imports/{import_id}/photo-links/retry`](#post-apiv1importsimport_idphoto-linksretry) (`imports_photo_links_retry`)
- [`POST /api/v1/imports/{import_id}/rows/retry`](#post-apiv1importsimport_idrowsretry) (`imports_rows_retry`)
- [`POST /api/v1/image-candidates/{candidate_id}/accept`](#post-apiv1image-candidatescandidate_idaccept) (`image_candidates_accept`)
- [`POST /api/v1/image-candidates/{candidate_id}/reject`](#post-apiv1image-candidatescandidate_idreject) (`image_candidates_reject`)
- [`POST /api/v1/images/upload`](#post-apiv1imagesupload) (`images_upload`)
- [`POST /api/v1/images/{image_id}/photo-match/keep`](#post-apiv1imagesimage_idphoto-matchkeep) (`images_photo_match_keep`)
- [`POST /api/v1/products/{product_id}/image-candidates`](#post-apiv1productsproduct_idimage-candidates) (`image_candidates_create`)
- [`POST /api/v1/products/{product_id}/photo-links/retry`](#post-apiv1productsproduct_idphoto-linksretry) (`products_photo_links_retry`)
- [`POST /api/v1/listings/approve`](#post-apiv1listingsapprove) (`listings_approve`)
- [`POST /api/v1/listings/generate`](#post-apiv1listingsgenerate) (`listings_generate`)
- [`POST /api/v1/listings/generate/batch`](#post-apiv1listingsgeneratebatch) (`listings_generate_batch`)
- [`POST /api/v1/listings/publish`](#post-apiv1listingspublish) (`listings_publish`)
- [`POST /api/v1/listings/{listing_id}/publish/retry-fields`](#post-apiv1listingslisting_idpublishretry-fields) (`listings_retry_fields`)
- [`POST /api/v1/listings/{listing_id}/refresh-status`](#post-apiv1listingslisting_idrefresh-status) (`listings_refresh_status`)
- [`POST /api/v1/listings/{listing_id}/regenerate`](#post-apiv1listingslisting_idregenerate) (`listings_regenerate`)
- [`POST /api/v1/jobs/{job_id}/cancel`](#post-apiv1jobsjob_idcancel) (`jobs_cancel`)
- [`POST /api/v1/issues/{issue_id}/dismiss`](#post-apiv1issuesissue_iddismiss) (`issues_dismiss`)
- [`POST /api/v1/tasks/{task_id}/answer`](#post-apiv1taskstask_idanswer) (`tasks_answer`)
- [`POST /api/v1/tasks/{task_id}/close`](#post-apiv1taskstask_idclose) (`tasks_close`)
- [`POST /api/v1/batches/{batch_id}/retry-failed`](#post-apiv1batchesbatch_idretry-failed) (`batches_retry_failed`)
- [`POST /api/v1/catalog/category-suggestions`](#post-apiv1catalogcategory-suggestions) (`catalog_category_suggest`)
- [`POST /api/v1/inbox/groups/answer`](#post-apiv1inboxgroupsanswer) (`inbox_groups_answer`)
- [`POST /api/v1/keywords/listings/{listing_id}/apply`](#post-apiv1keywordslistingslisting_idapply) (`keywords_listing_apply`)
- [`POST /api/v1/listing-health/catalog-imports`](#post-apiv1listing-healthcatalog-imports) (`listing_health_catalog_imports_create`)
- [`POST /api/v1/listing-health/fixes`](#post-apiv1listing-healthfixes) (`listing_health_fixes_create`)
- [`POST /api/v1/listing-health/listings/{listing_id}/refresh-snapshot`](#post-apiv1listing-healthlistingslisting_idrefresh-snapshot) (`listing_health_listings_refresh_snapshot`)
- [`POST /api/v1/listing-health/scans`](#post-apiv1listing-healthscans) (`listing_health_scans_create`)
- [`POST /api/v1/listing-health/scans/{scan_id}/fix`](#post-apiv1listing-healthscansscan_idfix) (`listing_health_scans_fix`)
- [`POST /api/v1/listing-health/snapshots/{snapshot_id}/adopt`](#post-apiv1listing-healthsnapshotssnapshot_idadopt) (`listing_health_snapshots_adopt`)

<sub>Source: apps/api/app/api/v1/deps.py (IdempotencyKey), apps/api/app/services/idempotency.py, apps/api/app/repositories/idempotency.py</sub>

### ETag and If-Match (optimistic concurrency)

Two resources can be edited by several people at once. Their GET (and every successful PATCH) returns an `ETag` header: the current version id as a quoted UUID, for example `"5f0c7c1e-8d2b-5a4e-9b6f-3c2d1e0f9a8b"`. Send it back as `If-Match` on the next PATCH.

- A stale `If-Match` (someone saved in between) is **`409 STALE_VERSION`**. Re-read the resource, show the user the new content, and let them re-apply their change.
- A missing `If-Match`, or one that is not a quoted UUID, is **`422 VALIDATION_FAILED`** (the header is required).
- This API does **not** use `412 Precondition Failed` or `428 Precondition Required`.
- For a listing, the `ETag` equals `current_version_id` in the body, and each content PATCH creates a new listing version.

These operations require `If-Match`:

- [`PATCH /api/v1/tenants/me`](#patch-apiv1tenantsme) (`tenants_me_update`)
- [`PATCH /api/v1/brand-profile`](#patch-apiv1brand-profile) (`brand_profile_update`)
- [`PATCH /api/v1/products/{product_id}`](#patch-apiv1productsproduct_id) (`products_update`)
- [`PATCH /api/v1/listings/{listing_id}/content`](#patch-apiv1listingslisting_idcontent) (`listings_content_patch`)

<sub>Source: apps/api/app/api/v1/deps.py (IfMatch, IF_MATCH_PATTERN), apps/api/app/api/v1/routers/listings.py, apps/api/app/api/v1/routers/tenants.py</sub>

### Cursor pagination

Every list operation answers the same shape, and pages with an opaque cursor (there is no offset or page number):

```json
{
  "data": [ { "...": "one item" } ],
  "page": { "next_cursor": "<OPAQUE_CURSOR>", "has_more": true, "limit": 50 }
}
```

- Query parameters: `limit` (1 to 200, default 50) and `cursor` (the `page.next_cursor` of the previous page; leave it out for the first page).
- Stop when `has_more` is `false` (then `next_cursor` is `null`).
- Treat the cursor as an opaque string. Do not build or edit one: an invalid cursor is `422` with `details[0].loc = ["query", "cursor"]`. Keep the same filters while you page. Most lists are newest first. The exceptions: members and rules are oldest first, import rows come in the CSV's row order, and `GET /api/v1/listings` filtered to `status=validated` or `status=needs_review` (the review queue) pages oldest first by the time the listing entered that status, so the longest-waiting listing comes first. The review queue refuses a cursor made for the other order (`422`).

These operations are paginated:

- [`GET /api/v1/members`](#get-apiv1members) (`members_list`)
- [`GET /api/v1/brand/documents`](#get-apiv1branddocuments) (`brand_documents_list`)
- [`GET /api/v1/products`](#get-apiv1products) (`products_list`)
- [`GET /api/v1/imports/{import_id}/rows`](#get-apiv1importsimport_idrows) (`imports_rows`)
- [`GET /api/v1/listings`](#get-apiv1listings) (`listings_list`)
- [`GET /api/v1/listings/{listing_id}/history`](#get-apiv1listingslisting_idhistory) (`listings_history`)
- [`GET /api/v1/listings/{listing_id}/submissions`](#get-apiv1listingslisting_idsubmissions) (`listings_submissions`)
- [`GET /api/v1/listings/{listing_id}/versions`](#get-apiv1listingslisting_idversions) (`listings_versions`)
- [`GET /api/v1/issues`](#get-apiv1issues) (`issues_list`)
- [`GET /api/v1/tasks`](#get-apiv1tasks) (`tasks_list`)
- [`GET /api/v1/marketplaces/accounts`](#get-apiv1marketplacesaccounts) (`marketplaces_accounts`)
- [`GET /api/v1/rules`](#get-apiv1rules) (`rules_list`)
- [`GET /api/v1/admin/signup-requests`](#get-apiv1adminsignup-requests) (`admin_signup_requests_list`)
- [`GET /api/v1/admin/tenants`](#get-apiv1admintenants) (`admin_tenants_list`)
- [`GET /api/v1/batches/{batch_id}/failed-items`](#get-apiv1batchesbatch_idfailed-items) (`batches_failed_items`)
- [`GET /api/v1/invites`](#get-apiv1invites) (`invites_list`)
- [`GET /api/v1/listing-health/fixes`](#get-apiv1listing-healthfixes) (`listing_health_fixes_list`)
- [`GET /api/v1/listing-health/scans`](#get-apiv1listing-healthscans) (`listing_health_scans_list`)
- [`GET /api/v1/listing-health/snapshots`](#get-apiv1listing-healthsnapshots) (`listing_health_snapshots_list`)
- [`GET /api/v1/monitoring/alerts`](#get-apiv1monitoringalerts) (`monitoring_alerts_list`)
- [`GET /api/v1/monitoring/listings/{listing_id}/timeline`](#get-apiv1monitoringlistingslisting_idtimeline) (`monitoring_listing_timeline`)

<sub>Source: apps/api/app/api/pagination.py, apps/api/app/repositories/listings.py (QUEUE_STATUSES), apps/api/app/repositories/members.py, apps/api/app/repositories/rules.py, apps/api/app/repositories/imports.py</sub>

### The error envelope

Every non-2xx answer on every `/api/v1` route (including 404 for an unknown path, 405, 413 and 500) has this one shape. The only exception is the `503` of `/readyz`, a fixed probe body (see [`GET /readyz`](#get-readyz)).

```json
{
  "error": {
    "correlation_id": "req-example-0001",
    "details": [
      {
        "loc": [
          "body",
          "field"
        ],
        "msg": "Field required"
      }
    ],
    "error_report": {
      "attempts_used": 0,
      "error_code": "VALIDATION_FAILED",
      "errors": [
        {
          "auto_fixable": false,
          "error_code": "VALIDATION_FAILED",
          "field": "request",
          "message": "Request validation failed.",
          "retryable": false,
          "severity": "error",
          "source": "system"
        }
      ],
      "max_attempts": 3,
      "request_id": "req-example-0001",
      "retryable": false,
      "schema_version": "3.0.0",
      "status": "failed"
    },
    "message": "Request validation failed.",
    "status": 422,
    "type": "VALIDATION_FAILED"
  }
}
```

| Field | Meaning |
|---|---|
| `error.type` | The machine-readable error code. Branch on this, never on `message`. All codes are listed in [Error codes](#error-codes). |
| `error.message` | A short fixed text that is safe to show. It never echoes your input. |
| `error.status` | The HTTP status again, for logging. |
| `error.correlation_id` | The request id (same as the `X-Request-ID` response header). Log it and quote it in bug reports. |
| `error.details` | Only on validation errors: a list of `{loc, msg}`, where `loc` is the path to the bad input, for example `["body", "items", 0, "listing_id"]` or `["query", "cursor"]`. At most 50 items. `null` otherwise. |
| `error.error_report` | The shared `ErrorReport` object (the same shape the Rules Engine uses for listing problems), so one UI component can render both. |

Status codes you will see: `400` malformed request, `401` not authenticated, `403` role lacks the permission (or maker-checker), `404` not found or another tenant's, `405` wrong method (with an `Allow` header), `409` conflict with the current state, `413` body too large, `422` validation failed, `429` rate limited, `500` internal error (never with details), `501` the marketplace is switched off or not configured, `502`/`503` the marketplace answered badly or is down (OAuth callback only; `/readyz` also answers 503 when the database is down).

<sub>Source: apps/api/app/api/errors.py, packages/schemas/src/mkos_schemas/codes.py</sub>

### Request size limits

A request body over 10 MiB (`REQUEST_MAX_BODY_BYTES`, default 10,485,760 bytes) is refused with `413 PAYLOAD_TOO_LARGE` before any processing. `POST /api/v1/rules/dry-run` has a tighter cap of 256 KiB. A malformed `Content-Length` is `400`.

<sub>Source: apps/api/app/api/body_limit.py, apps/api/app/main.py, apps/api/app/api/v1/routers/rules.py</sub>

### Rate limits and Retry-After

| Limit | Applies to | Default |
|---|---|---|
| Per tenant | every authenticated request, counted after the token and membership check pass | 120 per minute by default; production 600 (`RATE_LIMIT_PER_TENANT_PER_MIN`) |
| Per IP | every public route (login, refresh, logout, OAuth callback) | 60 per minute (`RATE_LIMIT_PER_IP_PER_MIN`) |
| Login | `POST /auth/login` and `POST /signup/status`, per IP and email | 5 per minute (`AUTH_LOGIN_RATE_LIMIT_PER_MIN`) |
| Login | `POST /auth/login` and `POST /signup/status`, per email from any address | 10 per minute (`AUTH_LOGIN_EMAIL_RATE_LIMIT_PER_MIN`) |
| Sign-up | `POST /signup`, per IP | 5 per minute (`AUTH_LOGIN_RATE_LIMIT_PER_MIN`) |
| Invite links | `POST /invites/lookup`, `/invites/accept` and `/invites/join`, one bucket per IP | 5 per minute (`AUTH_LOGIN_RATE_LIMIT_PER_MIN`) |
| Reset links | `POST /auth/password/reset`, per IP | 5 per minute (`AUTH_LOGIN_RATE_LIMIT_PER_MIN`) |
| Status refresh | `POST /listings/{listing_id}/refresh-status`, per listing | once per 5 minutes |
| Per-tenant caps | live imports, live image jobs, live brand document jobs, documents and chunks per tenant | fixed caps |
| Daily AI budget | `listings/generate`, `listings/{listing_id}/regenerate`, and (per item) a reject with `regenerate` in `listings/approve` | a daily spend cap per tenant (`LLM_TENANT_DAILY_BUDGET_USD`); answers `429 BUDGET_EXCEEDED` |

The windows are fixed calendar minutes. Every 429 carries a `Retry-After` header in seconds: the time until the minute window resets, the time left on a cap with a known end, 30 seconds for a cap with no known end, or the time to the next midnight UTC for `BUDGET_EXCEEDED`. Wait at least that long before retrying, and do not retry in a tight loop.

<sub>Source: apps/api/app/api/rate_limit.py, apps/api/app/services/rate_limit.py, apps/api/app/core/errors.py (CAP_RETRY_AFTER_S), apps/api/app/core/config.py, apps/api/app/services/publish.py (REFRESH_WINDOW_S), apps/api/app/services/budget.py, apps/api/app/services/imports/cap.py, apps/api/app/services/images.py, apps/api/app/services/brand_documents.py</sub>

### Request ids (X-Request-ID)

Every response carries exactly one `X-Request-ID` header. If you send an `X-Request-ID` that is 1 to 128 characters of `A-Z a-z 0-9 . _ : -`, the API keeps it; otherwise it makes a new UUID. The same id appears as `error.correlation_id` in errors and as `request_id` on jobs started by that request, and it is in every server log line. Send one per user action to trace it end to end.

<sub>Source: apps/api/app/core/middleware.py, apps/api/app/core/request_context.py</sub>

### Background work: 202 and job polling

Slow work (AI generation, publishing, CSV import, image checks, brand document embedding, status refresh) does not finish inside the request, because it can take from seconds to minutes and must survive a restart. The API answers **`202 Accepted`** at once with a body that carries a `job_id` and a `poll_url` (`/api/v1/jobs/{job_id}`).

- `POST /api/v1/listings/publish` is a batch: its 202 body has one item per listing, each with its own `job_id` (or an `error`). Its top-level `poll_url` names only the first job, so poll each item's job.
- Poll `GET /api/v1/jobs/{job_id}` about every 1 to 2 seconds (the end-to-end tests poll every second). `estimated_duration_seconds`, present on some 202 bodies, is a hint for a progress bar.
- `status` moves `queued` -> `running` -> one terminal state: `succeeded`, `partial` (some items failed), `failed`, `cancelled` or `dead_letter` (gave up after its retries). A temporary failure (for example the marketplace timed out) sends the job from `running` back to `queued` for another attempt, so `queued` can come again after `running`. Stop polling only at a terminal state.
- `progress_pct` (0 to 100) and `stage` show progress; `attempt` / `max_attempts` show retries. On failure, `error` holds an `ErrorReport`.
- `POST /api/v1/jobs/{job_id}/cancel` stops a job that is still `queued`; a job that is no longer `queued` is `409 INVALID_STATUS_TRANSITION`.
- A job of another tenant is `404`, like every other object.

```mermaid
sequenceDiagram
  participant FE as Frontend
  participant API as API
  participant DB as Postgres
  participant W as Worker
  FE->>API: POST /listings/generate (Idempotency-Key)
  API->>DB: job_runs row and queue entry, one transaction
  API-->>FE: 202 job_id, poll_url, status queued
  W->>DB: claim the job, status running
  loop every 1 to 2 seconds
    FE->>API: GET /jobs/job_id
    API-->>FE: 200 status queued or running, progress_pct
  end
  W->>DB: save the result, status succeeded
  FE->>API: GET /jobs/job_id
  API-->>FE: 200 status succeeded, result_url
  FE->>API: GET /listings/listing_id
  API-->>FE: 200 listing with its new content
```

How to read it: the request returns before the work is done. The job is written to a queue table in the same database and in the same transaction as the request's other writes, so a job is never lost between the API and the worker. The worker runs it and saves the result; the frontend polls the job, then reads the finished resource (the job's `listing_id` or `result_url`).

<sub>Source: apps/api/app/api/v1/routers/jobs.py, apps/api/app/services/jobs.py, apps/api/app/workers/wrapper.py (retry back to queued), apps/api/app/services/publish.py (BatchAccepted poll_url), packages/schemas/src/mkos_schemas/jobs.py, packages/schemas/src/mkos_schemas/enums.py (JobState), scripts/e2e/generate.sh</sub>

### CORS

Browsers may call the API only from the exact origins in `ALLOWED_ORIGINS` (comma-separated). Staging and production refuse to start with `*`, an http or loopback origin, or a trailing `/`: every entry must be an exact `https://host[:port]`. The local default is `http://localhost:3000`; a Vite dev server on `http://localhost:5173` must be added to the backend's `.env`. Credentials (cookies) are off: auth is the Bearer header only. Allowed methods are the ones the API serves (`GET`, `POST`, `PATCH`, `DELETE`), allowed request headers are `Authorization`, `Content-Type`, `Idempotency-Key`, `If-Match` and `X-Request-ID`, and the readable response headers are `ETag`, `Location`, `Retry-After` and `X-Request-ID`. Preflights are cached for 10 minutes. A preflight from an origin that is not allowed is `400` in the error envelope.

<sub>Source: apps/api/app/api/cors.py, apps/api/app/core/config.py, docs/canon/ENV.md</sub>

### Live Swagger on a running server

On `local` and `staging` the API itself serves Swagger UI at `/docs` and the spec at `/openapi.json` (for example `http://localhost:8000/docs`). "Try it out" works there, because the page and the API share one origin. Production serves neither. The copy next to this file, `swagger.html`, opens from disk anywhere because the spec is embedded in it (its Swagger UI scripts come from a CDN); from disk it can show the API but not call it.

<sub>Source: apps/api/app/main.py</sub>

## A typical journey

The order in which a brand's data moves through the API, from a CSV to a live listing. It is the order the end-to-end acceptance test (`scripts/e2e/acceptance.sh`) follows.

```mermaid
flowchart TD
  conn["POST /marketplaces/connect, then confirm: connect a seller account"]
  imp["POST /products/bulk: import products from a CSV"]
  brand["POST /brand/documents: upload the brand guide"]
  img["POST /images/upload: one call per product image"]
  gen["POST /listings/generate: the AI writes a draft version"]
  get["GET /listings/listing_id: read content and validation"]
  edit["PATCH /listings/listing_id/content with If-Match: a new version"]
  val["POST /listings/validate: re-check against the current rules"]
  appr["POST /listings/approve: a reviewer or owner signs off"]
  prev["GET /listings/listing_id/preview: the payload that will be sent"]
  pub["POST /listings/publish: send it to the marketplace"]
  sub["GET /listings/listing_id/submissions: per-field results"]
  live["POST /listings/listing_id/refresh-status: check marketplace_state"]
  imp --> img
  brand --> gen
  img --> gen
  gen --> get
  get -->|"needs changes"| edit
  edit --> get
  get -->|"looks right"| val
  val -->|"passed"| appr
  appr --> prev
  prev --> pub
  conn --> pub
  pub --> sub
  sub --> live
```

How to read it: each box is one API call, and arrows show what must happen first. Calls that answer `202` (import, brand upload, image upload, generate, publish, refresh-status) start a [background job](#background-work-202-and-job-polling); poll it before you move to the next box. Generation and every content edit already run the Rules Engine and leave the listing `validated` or `needs_review`. `validate` re-checks on demand: an approval needs a passed check against the rules in force now, so if the rules changed since, approve answers 409 `STALE_VERSION` until you validate again. A publish needs an approved listing and a connected account for that marketplace.

<sub>Source: scripts/e2e/acceptance.sh, apps/api/app/services/generation_result.py, apps/api/app/services/listing_edit.py, apps/api/app/services/listing_validate.py, apps/api/app/services/review.py</sub>

## All operations

Auth: `yes` means a Bearer access token is required. Permission: the action the caller's role must hold, then the roles that hold it. Idempotent: whether a retry is safe and why.

| # | Method | Path | Purpose | Auth | Permission (roles) | Idempotent |
|---|---|---|---|---|---|---|
| 1 | GET | [`/api/v1/auth/devices`](#get-apiv1authdevices) | The caller's trusted browsers (the code is skipped there at sign-in) | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 2 | POST | [`/api/v1/auth/devices/sign-out-all`](#post-apiv1authdevicessign-out-all) | Forget every trusted browser and end every other session | yes | `tenant:read`: owner, admin, operator, reviewer | no |
| 3 | DELETE | [`/api/v1/auth/devices/{device_id}`](#delete-apiv1authdevicesdevice_id) | Forget one trusted browser and end the sessions it began | yes | `tenant:read`: owner, admin, operator, reviewer | yes (HTTP method) |
| 4 | GET | [`/api/v1/auth/google/callback`](#get-apiv1authgooglecallback) | Google's return: 303 to the app with an opaque single-use handle | no | none (public) | yes (read-only) |
| 5 | POST | [`/api/v1/auth/google/complete`](#post-apiv1authgooglecomplete) | Finish the Google step: sign in (or the code step), pending, the prefilled sign-up, or the password step that links Google | no | none (public) | no |
| 6 | GET | [`/api/v1/auth/google/config`](#get-apiv1authgoogleconfig) | Whether sign-in with Google is switched on (show the button) | no | none (public) | yes (read-only) |
| 7 | POST | [`/api/v1/auth/google/link`](#post-apiv1authgooglelink) | Link Google to an existing account: its password, then the usual code steps | no | none (public) | no |
| 8 | GET | [`/api/v1/auth/google/start`](#get-apiv1authgooglestart) | Sign in or sign up with Google: redirect to Google's consent page | no | none (public) | yes (read-only) |
| 9 | POST | [`/api/v1/auth/google/unlink`](#post-apiv1authgoogleunlink) | Remove the linked Google account (after a step-up; needs a password) | yes | `tenant:read`: owner, admin, operator, reviewer | no |
| 10 | POST | [`/api/v1/auth/login`](#post-apiv1authlogin) | Log in with email and password: tokens, or the next sign-in step | no | none (public) | no |
| 11 | POST | [`/api/v1/auth/login/mfa`](#post-apiv1authloginmfa) | Sign-in code step: a TOTP code or a recovery code for the login challenge | no | none (public) | no |
| 12 | POST | [`/api/v1/auth/login/mfa/confirm`](#post-apiv1authloginmfaconfirm) | Forced enrolment at sign-in: confirm with a code; recovery codes and the sign-in result | no | none (public) | no |
| 13 | POST | [`/api/v1/auth/login/mfa/enroll`](#post-apiv1authloginmfaenroll) | Forced enrolment at sign-in: a new authenticator secret | no | none (public) | no |
| 14 | POST | [`/api/v1/auth/logout`](#post-apiv1authlogout) | Revoke the refresh token | no | none (public) | yes (always 204; a repeat is a no-op) |
| 15 | GET | [`/api/v1/auth/me`](#get-apiv1authme) | The current principal and memberships | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 16 | POST | [`/api/v1/auth/mfa/recovery-codes`](#post-apiv1authmfarecovery-codes) | Regenerate the recovery codes (after a step-up) | yes | `tenant:read`: owner, admin, operator, reviewer | no |
| 17 | POST | [`/api/v1/auth/mfa/step-up`](#post-apiv1authmfastep-up) | Step up with a code: a new access token for sensitive actions | yes | `tenant:read`: owner, admin, operator, reviewer | no |
| 18 | POST | [`/api/v1/auth/mfa/totp/confirm`](#post-apiv1authmfatotpconfirm) | Confirm the new authenticator with a code; recovery codes | yes | `tenant:read`: owner, admin, operator, reviewer | no |
| 19 | POST | [`/api/v1/auth/mfa/totp/enroll`](#post-apiv1authmfatotpenroll) | Set up or replace the authenticator from account settings | yes | `tenant:read`: owner, admin, operator, reviewer | no |
| 20 | POST | [`/api/v1/auth/password`](#post-apiv1authpassword) | Change the password (current password, DPP rules, not one of the last 10) | yes | `tenant:read`: owner, admin, operator, reviewer | no |
| 21 | POST | [`/api/v1/auth/password/expired`](#post-apiv1authpasswordexpired) | Forced password change at sign-in | no | none (public) | no |
| 22 | POST | [`/api/v1/auth/password/reset`](#post-apiv1authpasswordreset) | Set a new password with a copied reset link (DPP rules, not one of the last 10) | no | none (public) | no |
| 23 | POST | [`/api/v1/auth/refresh`](#post-apiv1authrefresh) | Rotate the refresh token | no | none (public) | no (a repeat counts as token reuse and ends the session) |
| 24 | GET | [`/api/v1/auth/security`](#get-apiv1authsecurity) | Account security: MFA status, recovery codes left, password expiry | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 25 | POST | [`/api/v1/auth/switch-tenant`](#post-apiv1authswitch-tenant) | Switch the active tenant: a new token pair for another of the caller's tenants | yes | `tenant:read`: owner, admin, operator, reviewer | no |
| 26 | POST | [`/api/v1/tenants`](#post-apiv1tenants) | Add another brand: a new trial brand the caller owns (no sign-up review) | yes | `settings:manage`: owner, admin | yes (Idempotency-Key) |
| 27 | GET | [`/api/v1/tenants/me`](#get-apiv1tenantsme) | The brand profile | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 28 | PATCH | [`/api/v1/tenants/me`](#patch-apiv1tenantsme) | Update the brand profile (If-Match: the ETag from GET) | yes | `settings:manage`: owner, admin | no (guarded by If-Match) |
| 29 | GET | [`/api/v1/members`](#get-apiv1members) | List the tenant's members | yes | `team:manage`: owner, admin | yes (read-only) |
| 30 | PATCH | [`/api/v1/members/{user_id}`](#patch-apiv1membersuser_id) | Change a member's role or active flag (only an owner grants or removes owner) | yes | `team:manage`: owner, admin | yes (a repeat sets the same values again) |
| 31 | POST | [`/api/v1/members/{user_id}/password-reset`](#post-apiv1membersuser_idpassword-reset) | A copied password reset link for a member (24 hours, once; sole-tenant members with an authenticator under MFA_ENFORCEMENT=all) | yes | `team:manage`: owner, admin | no |
| 32 | GET | [`/api/v1/brand-profile`](#get-apiv1brand-profile) | The brand profile: the default manufacturer, website, description and voice | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 33 | PATCH | [`/api/v1/brand-profile`](#patch-apiv1brand-profile) | Update the brand profile (If-Match: the ETag from GET) | yes | `settings:manage`: owner, admin | no (guarded by If-Match) |
| 34 | GET | [`/api/v1/brand/documents`](#get-apiv1branddocuments) | List the brand documents | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 35 | POST | [`/api/v1/brand/documents`](#post-apiv1branddocuments) | Upload a brand document for chunking | yes | `settings:manage`: owner, admin | yes (Idempotency-Key) |
| 36 | DELETE | [`/api/v1/brand/documents/{document_id}`](#delete-apiv1branddocumentsdocument_id) | Delete a brand document and deactivate its chunks | yes | `settings:manage`: owner, admin | yes (a repeat is 404) |
| 37 | GET | [`/api/v1/products`](#get-apiv1products) | List products | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 38 | POST | [`/api/v1/products`](#post-apiv1products) | Create one product | yes | `product:import`: owner, operator | no (a repeat with the same SKU is 409 `SKU_CONFLICT`) |
| 39 | POST | [`/api/v1/products/bulk`](#post-apiv1productsbulk) | Import products from a CSV file | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 40 | POST | [`/api/v1/products/bulk-delete`](#post-apiv1productsbulk-delete) | Delete up to 100 products, each answered on its own | yes | `settings:manage`: owner, admin | yes (Idempotency-Key) |
| 41 | GET | [`/api/v1/products/{product_id}`](#get-apiv1productsproduct_id) | Read one product | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 42 | PATCH | [`/api/v1/products/{product_id}`](#patch-apiv1productsproduct_id) | Edit a product (If-Match: the ETag from GET) | yes | `product:import`: owner, operator | no (guarded by If-Match) |
| 43 | DELETE | [`/api/v1/products/{product_id}`](#delete-apiv1productsproduct_id) | Delete a product and its sizes: open questions close, queued work stops, its listings are archived (409 when a listing was sent to a marketplace) | yes | `settings:manage`: owner, admin | yes (HTTP method) |
| 44 | POST | [`/api/v1/products/{product_id}/archive`](#post-apiv1productsproduct_idarchive) | Archive a product and its sizes without deleting it: it leaves the list, its listings are archived (409 when a listing was sent to a marketplace) | yes | `settings:manage`: owner, admin | no |
| 45 | POST | [`/api/v1/products/{product_id}/category-suggestion`](#post-apiv1productsproduct_idcategory-suggestion) | Suggest a category for the seller to confirm | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 46 | POST | [`/api/v1/products/{product_id}/recategorize`](#post-apiv1productsproduct_idrecategorize) | Change the category of a product that has listings; its unpublished listings take the new category and wait for a regenerate (409 when any listing was published) | yes | `product:import`: owner, operator | no |
| 47 | POST | [`/api/v1/products/{product_id}/size-chart-read`](#post-apiv1productsproduct_idsize-chart-read) | Read the size-chart photo into a suggestion | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 48 | POST | [`/api/v1/products/{product_id}/size-run`](#post-apiv1productsproduct_idsize-run) | Make the size variants from the saved size chart | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 49 | POST | [`/api/v1/products/{product_id}/unarchive`](#post-apiv1productsproduct_idunarchive) | Bring an archived product and its listings back | yes | `settings:manage`: owner, admin | no |
| 50 | GET | [`/api/v1/skus/availability`](#get-apiv1skusavailability) | Whether a SKU is free in this brand | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 51 | POST | [`/api/v1/skus/availability-check`](#post-apiv1skusavailability-check) | Which of many SKUs are already used in this brand | yes | `tenant:read`: owner, admin, operator, reviewer | no |
| 52 | POST | [`/api/v1/skus/suggestion`](#post-apiv1skussuggestion) | Make a new SKU for this brand | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 53 | POST | [`/api/v1/imports/column-maps`](#post-apiv1importscolumn-maps) | Map a spreadsheet header row onto the import columns | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 54 | GET | [`/api/v1/imports/column-maps/{map_id}`](#get-apiv1importscolumn-mapsmap_id) | One column map | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 55 | POST | [`/api/v1/imports/column-maps/{map_id}/confirm`](#post-apiv1importscolumn-mapsmap_idconfirm) | Confirm a column map with your answers | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 56 | POST | [`/api/v1/imports/sheet-read`](#post-apiv1importssheet-read) | Read one sheet of an XLSX file as CSV (nothing is stored) | yes | `product:import`: owner, operator | no |
| 57 | GET | [`/api/v1/imports/{import_id}`](#get-apiv1importsimport_id) | The import report (counts; rows via /rows) | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 58 | POST | [`/api/v1/imports/{import_id}/draft`](#post-apiv1importsimport_iddraft) | Draft every product of an import; it keeps going after the page closes | yes | `listing:generate`: owner, operator | yes (Idempotency-Key) |
| 59 | POST | [`/api/v1/imports/{import_id}/photo-links/retry`](#post-apiv1importsimport_idphoto-linksretry) | Download again every spreadsheet photo link of the import that failed | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 60 | GET | [`/api/v1/imports/{import_id}/rows`](#get-apiv1importsimport_idrows) | Import rows, optionally only failed ones | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 61 | POST | [`/api/v1/imports/{import_id}/rows/retry`](#post-apiv1importsimport_idrowsretry) | Re-run the failed rows only | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 62 | POST | [`/api/v1/image-candidates/{candidate_id}/accept`](#post-apiv1image-candidatescandidate_idaccept) | Use a candidate as a product image | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 63 | POST | [`/api/v1/image-candidates/{candidate_id}/reject`](#post-apiv1image-candidatescandidate_idreject) | Discard a candidate | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 64 | POST | [`/api/v1/images/upload`](#post-apiv1imagesupload) | Upload an image (or name an uploaded key) and start the checks | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 65 | POST | [`/api/v1/images/upload-url`](#post-apiv1imagesupload-url) | A signed upload URL for one image | yes | `product:import`: owner, operator | no |
| 66 | PATCH | [`/api/v1/images/{image_id}`](#patch-apiv1imagesimage_id) | Move a photo to another view (a taken Front, Back or Close-up swaps) | yes | `product:import`: owner, operator | no |
| 67 | DELETE | [`/api/v1/images/{image_id}`](#delete-apiv1imagesimage_id) | Delete an image (and its prepared and public copies) | yes | `product:import`: owner, operator | yes (HTTP method) |
| 68 | POST | [`/api/v1/images/{image_id}/photo-match/keep`](#post-apiv1imagesimage_idphoto-matchkeep) | Keep a photo the photo match questioned | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 69 | GET | [`/api/v1/images/{image_id}/report`](#get-apiv1imagesimage_idreport) | The image compliance reports | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 70 | DELETE | [`/api/v1/photo-links/{link_id}`](#delete-apiv1photo-linkslink_id) | Hide a failed or skipped spreadsheet photo link | yes | `product:import`: owner, operator | yes (HTTP method) |
| 71 | GET | [`/api/v1/products/{product_id}/image-candidates`](#get-apiv1productsproduct_idimage-candidates) | The product's image candidates | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 72 | POST | [`/api/v1/products/{product_id}/image-candidates`](#post-apiv1productsproduct_idimage-candidates) | Make an image candidate from a photo or the size chart | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 73 | POST | [`/api/v1/products/{product_id}/photo-links/retry`](#post-apiv1productsproduct_idphoto-linksretry) | Download again the product's spreadsheet photo links that failed | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 74 | GET | [`/api/v1/listings`](#get-apiv1listings) | List listings (the review queue) | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 75 | POST | [`/api/v1/listings/approve`](#post-apiv1listingsapprove) | Approve or reject a batch (maker-checker enforced) | yes | `listing:approve`: owner, reviewer | yes (Idempotency-Key) |
| 76 | POST | [`/api/v1/listings/generate`](#post-apiv1listingsgenerate) | Start AI generation | yes | `listing:generate`: owner, operator | yes (Idempotency-Key) |
| 77 | POST | [`/api/v1/listings/generate/batch`](#post-apiv1listingsgeneratebatch) | Draft many products in one call; it keeps going after the page closes | yes | `listing:generate`: owner, operator | yes (Idempotency-Key) |
| 78 | POST | [`/api/v1/listings/publish`](#post-apiv1listingspublish) | Publish approved listings | yes | `listing:publish`: owner, operator | yes (Idempotency-Key) |
| 79 | POST | [`/api/v1/listings/validate`](#post-apiv1listingsvalidate) | Run schema, rules and vision checks (200 with passed=false on a rules failure) | yes | `listing:edit`: owner, operator | yes (a repeat with unchanged rules returns the stored result) |
| 80 | GET | [`/api/v1/listings/{listing_id}`](#get-apiv1listingslisting_id) | Read one listing with its content and validation | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 81 | PATCH | [`/api/v1/listings/{listing_id}/content`](#patch-apiv1listingslisting_idcontent) | Edit content (creates a new version) | yes | `listing:edit`: owner, operator | no (guarded by If-Match) |
| 82 | POST | [`/api/v1/listings/{listing_id}/fixes/apply`](#post-apiv1listingslisting_idfixesapply) | Apply the fixes Kuinn suggested for this listing (auto-fix off), then re-check or send it again | yes | `listing:edit`: owner, operator | no |
| 83 | GET | [`/api/v1/listings/{listing_id}/history`](#get-apiv1listingslisting_idhistory) | The listing's audit history, newest first | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 84 | GET | [`/api/v1/listings/{listing_id}/issue-history`](#get-apiv1listingslisting_idissue-history) | Every marketplace issue of this listing, who handles it, and each fix Kuinn made (before, after, reason, outcome) | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 85 | GET | [`/api/v1/listings/{listing_id}/preview`](#get-apiv1listingslisting_idpreview) | Preview the marketplace payload of the current version (sends nothing) | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 86 | POST | [`/api/v1/listings/{listing_id}/publish/retry-fields`](#post-apiv1listingslisting_idpublishretry-fields) | Retry only the fields that failed to publish | yes | `listing:publish`: owner, operator | yes (Idempotency-Key) |
| 87 | POST | [`/api/v1/listings/{listing_id}/refresh-status`](#post-apiv1listingslisting_idrefresh-status) | Check the marketplace status now (at most once per 5 minutes per listing) | yes | `listing:publish`: owner, operator | yes (Idempotency-Key) |
| 88 | POST | [`/api/v1/listings/{listing_id}/regenerate`](#post-apiv1listingslisting_idregenerate) | Regenerate an existing listing | yes | `listing:regenerate`: owner, operator, reviewer | yes (Idempotency-Key) |
| 89 | GET | [`/api/v1/listings/{listing_id}/requirements`](#get-apiv1listingslisting_idrequirements) | The marketplace's limits and rules for each field of this listing | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 90 | GET | [`/api/v1/listings/{listing_id}/resolution`](#get-apiv1listingslisting_idresolution) | What Kuinn tried, changed and needs for this listing | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 91 | GET | [`/api/v1/listings/{listing_id}/status`](#get-apiv1listingslisting_idstatus) | Listing status (a convenience alias; poll jobs instead) | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 92 | GET | [`/api/v1/listings/{listing_id}/submissions`](#get-apiv1listingslisting_idsubmissions) | The listing's publish attempts with their per-field results, newest first | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 93 | GET | [`/api/v1/listings/{listing_id}/versions`](#get-apiv1listingslisting_idversions) | The listing's versions with who made, edited and approved each, newest first | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 94 | GET | [`/api/v1/jobs/{job_id}`](#get-apiv1jobsjob_id) | The job envelope, read from job_runs | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 95 | POST | [`/api/v1/jobs/{job_id}/cancel`](#post-apiv1jobsjob_idcancel) | Cancel a queued job | yes | `listing:generate`: owner, operator | yes (Idempotency-Key) |
| 96 | GET | [`/api/v1/issues`](#get-apiv1issues) | The issue inbox (open issues by default) | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 97 | POST | [`/api/v1/issues/{issue_id}/dismiss`](#post-apiv1issuesissue_iddismiss) | Dismiss an open warning (errors cannot be dismissed) | yes | `listing:approve`: owner, reviewer | yes (Idempotency-Key) |
| 98 | GET | [`/api/v1/tasks`](#get-apiv1tasks) | The human task inbox (open tasks by default) | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 99 | POST | [`/api/v1/tasks/{task_id}/answer`](#post-apiv1taskstask_idanswer) | Answer a fact question | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 100 | POST | [`/api/v1/tasks/{task_id}/close`](#post-apiv1taskstask_idclose) | Close an account task (marketplace_error_review, permission_decision) as done or dismissed | yes | `marketplace:connect`: owner, admin | yes (Idempotency-Key) |
| 101 | GET | [`/api/v1/marketplaces/accounts`](#get-apiv1marketplacesaccounts) | Connected accounts and their health | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 102 | POST | [`/api/v1/marketplaces/accounts/{account_id}/revoke`](#post-apiv1marketplacesaccountsaccount_idrevoke) | Revoke a connection: delete the stored tokens | yes | `marketplace:connect`: owner, admin | yes (a repeat returns the account unchanged) |
| 103 | POST | [`/api/v1/marketplaces/connect`](#post-apiv1marketplacesconnect) | Start OAuth; returns the consent URL | yes | `marketplace:connect`: owner, admin | no |
| 104 | POST | [`/api/v1/marketplaces/connect/confirm`](#post-apiv1marketplacesconnectconfirm) | Confirm a pending connection: the account joins the caller's tenant | yes | `marketplace:connect`: owner, admin | no (the pending handle is single-use; a repeat is 409) |
| 105 | GET | [`/api/v1/marketplaces/{marketplace}/callback`](#get-apiv1marketplacesmarketplacecallback) | OAuth return: 303 to the app with an opaque pending handle | no | none (public) | no (the OAuth state is single-use; a replay is 409) |
| 106 | GET | [`/api/v1/rules`](#get-apiv1rules) | List rules | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 107 | POST | [`/api/v1/rules/dry-run`](#post-apiv1rulesdry-run) | Run the Rules Engine on a draft listing; saves nothing | yes | `listing:edit`: owner, operator | yes (saves nothing) |
| 108 | GET | [`/api/v1/analytics`](#get-apiv1analytics) | Operational metrics (alias of /analytics/summary) | yes | `analytics:read`: owner, admin, operator, reviewer | yes (read-only) |
| 109 | GET | [`/api/v1/analytics/quality`](#get-apiv1analyticsquality) | First-pass, blocked and edit rates and cost per listing | yes | `analytics:read`: owner, admin, operator, reviewer | yes (read-only) |
| 110 | GET | [`/api/v1/analytics/summary`](#get-apiv1analyticssummary) | Operational metrics for a date range | yes | `analytics:read`: owner, admin, operator, reviewer | yes (read-only) |
| 111 | POST | [`/api/v1/signup`](#post-apiv1signup) | Sign up a brand: a pending request a platform admin approves | no | none (public) | no |
| 112 | POST | [`/api/v1/signup/google`](#post-apiv1signupgoogle) | Sign up with the Google identity: a pending request a platform admin approves | no | none (public) | no |
| 113 | POST | [`/api/v1/signup/status`](#post-apiv1signupstatus) | The caller's latest sign-up request (email and password) | no | none (public) | no |
| 114 | POST | [`/api/v1/signup/status/poll`](#post-apiv1signupstatuspoll) | A sign-up request's status by its status handle (no password; read only) | no | none (public) | no |
| 115 | POST | [`/api/v1/signup/status/reply`](#post-apiv1signupstatusreply) | Reply once to the admin's question, by the status handle (no password) | no | none (public) | no |
| 116 | GET | [`/api/v1/admin/ai-credit`](#get-apiv1adminai-credit) | The AI credit: pause, last key check, floor and today's platform spend | yes | `platform:admin`: platform admins only (`users.is_platform_admin`), any role | yes (read-only) |
| 117 | POST | [`/api/v1/admin/ai-credit/resume`](#post-apiv1adminai-creditresume) | Resume AI after a top-up or a key fix (repeatable) | yes | `platform:admin`: platform admins only (`users.is_platform_admin`), any role | no |
| 118 | GET | [`/api/v1/admin/quality`](#get-apiv1adminquality) | The quality dashboard across tenants | yes | `platform:admin`: platform admins only (`users.is_platform_admin`), any role | yes (read-only) |
| 119 | GET | [`/api/v1/admin/signup-requests`](#get-apiv1adminsignup-requests) | List sign-up requests, oldest first (platform admins) | yes | `platform:admin`: platform admins only (`users.is_platform_admin`), any role | yes (read-only) |
| 120 | POST | [`/api/v1/admin/signup-requests/{request_id}/approve`](#post-apiv1adminsignup-requestsrequest_idapprove) | Approve a sign-up: create the trial tenant and its owner (idempotent) | yes | `platform:admin`: platform admins only (`users.is_platform_admin`), any role | no |
| 121 | POST | [`/api/v1/admin/signup-requests/{request_id}/ask`](#post-apiv1adminsignup-requestsrequest_idask) | Ask the applicant one question; the request stays pending (idempotent) | yes | `platform:admin`: platform admins only (`users.is_platform_admin`), any role | no |
| 122 | POST | [`/api/v1/admin/signup-requests/{request_id}/reject`](#post-apiv1adminsignup-requestsrequest_idreject) | Reject a sign-up with a reason (idempotent) | yes | `platform:admin`: platform admins only (`users.is_platform_admin`), any role | no |
| 123 | GET | [`/api/v1/admin/tenants`](#get-apiv1admintenants) | List every tenant with its status and trial end, newest first (platform admins) | yes | `platform:admin`: platform admins only (`users.is_platform_admin`), any role | yes (read-only) |
| 124 | POST | [`/api/v1/admin/tenants/{target_tenant_id}/activate`](#post-apiv1admintenantstarget_tenant_idactivate) | Activate a trial or suspended tenant, with a reason (idempotent) | yes | `platform:admin`: platform admins only (`users.is_platform_admin`), any role | no |
| 125 | POST | [`/api/v1/admin/tenants/{target_tenant_id}/extend-trial`](#post-apiv1admintenantstarget_tenant_idextend-trial) | Extend a trial by 1-90 days, or reopen a trial that expired, with a reason | yes | `platform:admin`: platform admins only (`users.is_platform_admin`), any role | no |
| 126 | GET | [`/healthz`](#get-healthz) | Liveness probe: always 200, never touches the database | no | none (public probe) | yes (read-only) |
| 127 | GET | [`/readyz`](#get-readyz) | Readiness probe: 200 when the database answers, else 503 | no | none (public probe) | yes (read-only) |
| 128 | GET | [`/api/v1/batches/{batch_id}`](#get-apiv1batchesbatch_id) | A batch and its jobs by state | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 129 | GET | [`/api/v1/batches/{batch_id}/failed-items`](#get-apiv1batchesbatch_idfailed-items) | A bulk draft run's failed rows, each with its reason and next step | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 130 | GET | [`/api/v1/batches/{batch_id}/failed-items.csv`](#get-apiv1batchesbatch_idfailed-itemscsv) | A bulk draft run's failed rows as a CSV download | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 131 | POST | [`/api/v1/batches/{batch_id}/retry-failed`](#post-apiv1batchesbatch_idretry-failed) | Send a bulk draft run's failed rows again, and only those | yes | `listing:generate`: owner, operator | yes (Idempotency-Key) |
| 132 | GET | [`/api/v1/catalog/categories`](#get-apiv1catalogcategories) | The categories you can pick, and what each marketplace is sent | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 133 | POST | [`/api/v1/catalog/category-suggestions`](#post-apiv1catalogcategory-suggestions) | Suggest a category for a product before it is saved | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 134 | GET | [`/api/v1/catalog/category-suggestions/{suggestion_id}`](#get-apiv1catalogcategory-suggestionssuggestion_id) | Read a category suggestion | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 135 | GET | [`/api/v1/catalog/requirements`](#get-apiv1catalogrequirements) | What each marketplace needs for a category | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 136 | GET | [`/api/v1/home/brands`](#get-apiv1homebrands) | Each of the caller's own brands with its counts, each counted inside that brand | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 137 | GET | [`/api/v1/home/summary`](#get-apiv1homesummary) | Exact listing counts, what needs you, recent agent work and marketplace status | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 138 | GET | [`/api/v1/inbox/groups`](#get-apiv1inboxgroups) | The open Inbox grouped: identical questions and issues across products | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 139 | POST | [`/api/v1/inbox/groups/answer`](#post-apiv1inboxgroupsanswer) | Answer one question for many products (never overwrites a value) | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 140 | GET | [`/api/v1/invites`](#get-apiv1invites) | List the tenant's invites, newest first | yes | `team:manage`: owner, admin | yes (read-only) |
| 141 | POST | [`/api/v1/invites`](#post-apiv1invites) | Invite a teammate: a copied link for 7 days (a new invite for the email replaces the old one) | yes | `team:manage`: owner, admin | no |
| 142 | POST | [`/api/v1/invites/accept`](#post-apiv1invitesaccept) | Accept an invite with a new account (a password, or the matching Google identity) | no | none (public) | no |
| 143 | POST | [`/api/v1/invites/join`](#post-apiv1invitesjoin) | Join the inviting brand with the signed-in account whose email matches | yes | `tenant:read`: owner, admin, operator, reviewer | no |
| 144 | POST | [`/api/v1/invites/lookup`](#post-apiv1inviteslookup) | What an invite link is for: the brand, the role and whether the email has an account | no | none (public) | no |
| 145 | POST | [`/api/v1/invites/{invite_id}/revoke`](#post-apiv1invitesinvite_idrevoke) | Revoke an invite (idempotent; an accepted invite is 409) | yes | `team:manage`: owner, admin | no |
| 146 | GET | [`/api/v1/keywords/listings/{listing_id}`](#get-apiv1keywordslistingslisting_id) | The listing's latest keyword clusters, their coverage and whether they are stale | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 147 | POST | [`/api/v1/keywords/listings/{listing_id}/apply`](#post-apiv1keywordslistingslisting_idapply) | Add chosen keywords to the listing's search terms (a new version that another member approves) | yes | `listing:edit`: owner, operator | yes (Idempotency-Key) |
| 148 | POST | [`/api/v1/listing-health/catalog-imports`](#post-apiv1listing-healthcatalog-imports) | Read the account's existing Amazon listings into Listing Health | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 149 | GET | [`/api/v1/listing-health/fixes`](#get-apiv1listing-healthfixes) | Fixes, newest first | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 150 | POST | [`/api/v1/listing-health/fixes`](#post-apiv1listing-healthfixes) | Fix many scans at once (a human approves each) | yes | `listing:regenerate`: owner, operator, reviewer | yes (Idempotency-Key) |
| 151 | GET | [`/api/v1/listing-health/fixes/{fix_id}`](#get-apiv1listing-healthfixesfix_id) | One fix and its before, after and verify scores | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 152 | GET | [`/api/v1/listing-health/fixes/{fix_id}/history`](#get-apiv1listing-healthfixesfix_idhistory) | One fix's history, oldest first | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 153 | GET | [`/api/v1/listing-health/listings/{listing_id}/fix-history`](#get-apiv1listing-healthlistingslisting_idfix-history) | A listing's fix history, oldest first | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 154 | POST | [`/api/v1/listing-health/listings/{listing_id}/refresh-snapshot`](#post-apiv1listing-healthlistingslisting_idrefresh-snapshot) | Staff: read a published listing again from the marketplace now | yes | `platform:admin`: platform admins only (`users.is_platform_admin`), any role | yes (Idempotency-Key) |
| 155 | GET | [`/api/v1/listing-health/scans`](#get-apiv1listing-healthscans) | Scan history, newest first | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 156 | POST | [`/api/v1/listing-health/scans`](#post-apiv1listing-healthscans) | Scan one listing or a selection | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 157 | GET | [`/api/v1/listing-health/scans/{scan_id}`](#get-apiv1listing-healthscansscan_id) | One scan and its health report | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 158 | POST | [`/api/v1/listing-health/scans/{scan_id}/fix`](#post-apiv1listing-healthscansscan_idfix) | Fix a scan's issues (a human approves) | yes | `listing:regenerate`: owner, operator, reviewer | yes (Idempotency-Key) |
| 159 | GET | [`/api/v1/listing-health/snapshots`](#get-apiv1listing-healthsnapshots) | Live and imported marketplace listings | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 160 | POST | [`/api/v1/listing-health/snapshots/{snapshot_id}/adopt`](#post-apiv1listing-healthsnapshotssnapshot_idadopt) | Bring a marketplace listing into Kuinn | yes | `product:import`: owner, operator | yes (Idempotency-Key) |
| 161 | GET | [`/api/v1/monitoring/alerts`](#get-apiv1monitoringalerts) | Monitoring alerts, newest first | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 162 | GET | [`/api/v1/monitoring/alerts/{alert_id}`](#get-apiv1monitoringalertsalert_id) | One monitoring alert and its lifecycle | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |
| 163 | POST | [`/api/v1/monitoring/alerts/{alert_id}/acknowledge`](#post-apiv1monitoringalertsalert_idacknowledge) | Acknowledge a monitoring alert | yes | `tenant:read`: owner, admin, operator, reviewer | no |
| 164 | GET | [`/api/v1/monitoring/listings/{listing_id}/timeline`](#get-apiv1monitoringlistingslisting_idtimeline) | A listing's change events, newest first | yes | `tenant:read`: owner, admin, operator, reviewer | yes (read-only) |

## Auth

Log in, renew tokens, log out, read who you are, and switch the active tenant. Login, refresh and logout are public (no access token); they are rate limited per IP.

| Operation | Purpose |
|---|---|
| [`GET /api/v1/auth/devices`](#get-apiv1authdevices) | The caller's trusted browsers (the code is skipped there at sign-in) |
| [`POST /api/v1/auth/devices/sign-out-all`](#post-apiv1authdevicessign-out-all) | Forget every trusted browser and end every other session |
| [`DELETE /api/v1/auth/devices/{device_id}`](#delete-apiv1authdevicesdevice_id) | Forget one trusted browser and end the sessions it began |
| [`GET /api/v1/auth/google/callback`](#get-apiv1authgooglecallback) | Google's return: 303 to the app with an opaque single-use handle |
| [`POST /api/v1/auth/google/complete`](#post-apiv1authgooglecomplete) | Finish the Google step: sign in (or the code step), pending, the prefilled sign-up, or the password step that links Google |
| [`GET /api/v1/auth/google/config`](#get-apiv1authgoogleconfig) | Whether sign-in with Google is switched on (show the button) |
| [`POST /api/v1/auth/google/link`](#post-apiv1authgooglelink) | Link Google to an existing account: its password, then the usual code steps |
| [`GET /api/v1/auth/google/start`](#get-apiv1authgooglestart) | Sign in or sign up with Google: redirect to Google's consent page |
| [`POST /api/v1/auth/google/unlink`](#post-apiv1authgoogleunlink) | Remove the linked Google account (after a step-up; needs a password) |
| [`POST /api/v1/auth/login`](#post-apiv1authlogin) | Log in with email and password: tokens, or the next sign-in step |
| [`POST /api/v1/auth/login/mfa`](#post-apiv1authloginmfa) | Sign-in code step: a TOTP code or a recovery code for the login challenge |
| [`POST /api/v1/auth/login/mfa/confirm`](#post-apiv1authloginmfaconfirm) | Forced enrolment at sign-in: confirm with a code; recovery codes and the sign-in result |
| [`POST /api/v1/auth/login/mfa/enroll`](#post-apiv1authloginmfaenroll) | Forced enrolment at sign-in: a new authenticator secret |
| [`POST /api/v1/auth/logout`](#post-apiv1authlogout) | Revoke the refresh token |
| [`GET /api/v1/auth/me`](#get-apiv1authme) | The current principal and memberships |
| [`POST /api/v1/auth/mfa/recovery-codes`](#post-apiv1authmfarecovery-codes) | Regenerate the recovery codes (after a step-up) |
| [`POST /api/v1/auth/mfa/step-up`](#post-apiv1authmfastep-up) | Step up with a code: a new access token for sensitive actions |
| [`POST /api/v1/auth/mfa/totp/confirm`](#post-apiv1authmfatotpconfirm) | Confirm the new authenticator with a code; recovery codes |
| [`POST /api/v1/auth/mfa/totp/enroll`](#post-apiv1authmfatotpenroll) | Set up or replace the authenticator from account settings |
| [`POST /api/v1/auth/password`](#post-apiv1authpassword) | Change the password (current password, DPP rules, not one of the last 10) |
| [`POST /api/v1/auth/password/expired`](#post-apiv1authpasswordexpired) | Forced password change at sign-in |
| [`POST /api/v1/auth/password/reset`](#post-apiv1authpasswordreset) | Set a new password with a copied reset link (DPP rules, not one of the last 10) |
| [`POST /api/v1/auth/refresh`](#post-apiv1authrefresh) | Rotate the refresh token |
| [`GET /api/v1/auth/security`](#get-apiv1authsecurity) | Account security: MFA status, recovery codes left, password expiry |
| [`POST /api/v1/auth/switch-tenant`](#post-apiv1authswitch-tenant) | Switch the active tenant: a new token pair for another of the caller's tenants |

### GET /api/v1/auth/devices

**The caller's trusted browsers (the code is skipped there at sign-in).**

The caller's trusted browsers (ADR-0023), newest first: where the next sign-in skips the code. `current` marks this session's browser. Works with MFA on or off.

| | |
|---|---|
| Operation id | `auth_devices_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `TrustedDevicesOut` |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/auth/devices" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `TrustedDevicesOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `devices` | array of TrustedDeviceOut | yes | The live trusted browsers, newest first (at most 10). | max items 10 |
| `devices[].created_at` | string (date-time) | yes |  |  |
| `devices[].current` | boolean | yes | True for the browser this session signed in on. |  |
| `devices[].expires_at` | string (date-time) | yes |  |  |
| `devices[].id` | string (uuid) | yes |  |  |
| `devices[].label` | string | yes | E.g. "Chrome on macOS". | min length 1 |
| `devices[].last_used_at` | string (date-time) or null | no | The last sign-in that skipped the code here. |  |

200 example:

```json
{
  "devices": [
    {
      "created_at": "2026-10-05T09:30:00Z",
      "current": true,
      "expires_at": "2026-11-04T09:30:00Z",
      "id": "7b0c5f8e-2d1a-4c3b-9e8f-0a1b2c3d4e5f",
      "label": "Chrome on macOS",
      "last_used_at": "2026-10-12T08:15:00Z"
    }
  ]
}
```

[Back to the summary](#all-operations)

### POST /api/v1/auth/devices/sign-out-all

**Forget every trusted browser and end every other session.**

Forget every trusted browser of the caller, this one included, and end every other session in every tenant. This session stays signed in (at most 7 days after its own sign-in); every next sign-in asks for the code.

| | |
|---|---|
| Operation id | `auth_devices_sign_out_all` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | no |
| Success | 204 (no body) |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/devices/sign-out-all" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 204 | Done; no body. |  |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

[Back to the summary](#all-operations)

### DELETE /api/v1/auth/devices/{device_id}

**Forget one trusted browser and end the sessions it began.**

Forget one of the caller's trusted browsers: its next sign-in asks for the code, and the sessions it began end now (this one too, when it is this browser). 404 for an unknown id or another user's browser.

| | |
|---|---|
| Operation id | `auth_devices_remove` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (HTTP method) |
| Success | 204 (no body) |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `device_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X DELETE "http://localhost:8000/api/v1/auth/devices/<device_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 204 | Done; no body. |  |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

[Back to the summary](#all-operations)

### GET /api/v1/auth/google/callback

**Google's return: 303 to the app with an opaque single-use handle.**

Google's return (registered as the OAuth client's redirect URI). Always a 303 to the app's `/auth/google` route: `?handle=` (60 seconds, bound to the browser that started) or `?error=cancelled|failed|unavailable`. Not for direct use.

| | |
|---|---|
| Operation id | `auth_google_callback` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | yes (read-only) |
| Success | 303 (no body) |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `code` | query | string or null | no |  | min length 1; max length 2048 |
| `error` | query | string or null | no |  | min length 1; max length 2048 |
| `state` | query | string or null | no |  | min length 1; max length 2048 |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/auth/google/callback"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 303 | Redirect to the app's `/auth/google` route with an opaque single-use `handle` (60 seconds, bound to the browser), or `?error=cancelled` (the user backed out at Google), `?error=failed` or `?error=unavailable`: no code, token or account data. |  | `Location` |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

Header `Location` on 303: `{dashboard}/auth/google?handle=<opaque>` or `?error=cancelled|failed|unavailable`.

[Back to the summary](#all-operations)

### POST /api/v1/auth/google/complete

**Finish the Google step: sign in (or the code step), pending, the prefilled sign-up, or the password step that links Google.**

The app's `/auth/google` route posts the `handle` and the browser's binding secret, then acts on `outcome`: `sign_in` (store tokens, or continue with `login.challenge_token` at the usual code, enrolment or password step), `pending` (show the request status), `needs_details` (the prefilled sign-up form, then `/signup/google`) or `link_required` (ask the existing account's password, then `/auth/google/link`). A Google sign-in always asks for the Kuinn code when MFA is enforced, unless one of `device_tokens` names a trusted browser of that account (ADR-0023). Every refusal is the same 401 with a generic message.

| | |
|---|---|
| Operation id | `auth_google_complete` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no |
| Success | 200 `GoogleCompleteOut` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `GoogleCompleteRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `binding` | string (password) | yes | The browser's binding secret (43 base64url characters) whose sha256 was sent to `/auth/google/start` as `b`. | min length 43; max length 43; write-only (never returned) |
| `device_tokens` | array of string (password) or null | no | ADR-0023: every trusted-browser token this browser holds (at most 5, no repeats; the account is not known yet). Only the signed-in account's own can match; it skips the Kuinn code step, never Google. | max items 5 |
| `handle` | string (password) | yes | The `handle` of the `/auth/google?handle=` redirect. | min length 1; max length 128; write-only (never returned) |

Example (built from the schema; values are placeholders):

```json
{
  "binding": "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
  "device_tokens": [
    "string"
  ],
  "handle": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/google/complete" \
  -H "Content-Type: application/json" \
  -d '{"binding":"xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx","device_tokens":["string"],"handle":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `GoogleCompleteOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED`, `OAUTH_STATE_INVALID` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `TENANT_SUSPENDED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `details` | GoogleDetailsOut or null | no | `needs_details`: no Kuinn account uses this Google email yet. Prefill the sign-up form. |  |
| `details.details_expires_in` | integer | yes | Seconds the handle stays valid. | min 1 |
| `details.details_handle` | string | yes |  | min length 1 |
| `details.email` | string | yes | Google's verified email: show it read-only. | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `details.email_verified` | const true | no | Always true: show "Verified by Google". | default `true` |
| `details.family_name` | string or null | no |  |  |
| `details.given_name` | string or null | no |  |  |
| `details.owner_name` | string or null | no | Google's full name, editable. |  |
| `details.suggested_brand_name` | string or null | no | From a company email's domain (never a mailbox provider's); editable. |  |
| `email` | string or null | no | The Google account's verified email, on every outcome: show it on the steps that follow (the code step of `sign_in`, the password of `link_required`). | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `link` | GoogleLinkOut or null | no | `link_required`: a Kuinn account already uses this email. Ask for its password once (`/auth/google/link`), then the usual code steps; Google is linked when they pass. |  |
| `link.email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `link.link_expires_in` | integer | yes | Seconds the handle stays valid. | min 1 |
| `link.link_handle` | string | yes |  | min length 1 |
| `login` | LoginResult or null | no | `signed_in` carries today's token fields; every other status carries a challenge for the next step instead (and no token). |  |
| `login.access_token` | string or null | no |  | min length 1 |
| `login.challenge_expires_in` | integer or null | no | Seconds the challenge stays valid (900 to enrol, else 300). | min 1 |
| `login.challenge_token` | string or null | no | Send it to the next step's route; keep it in memory only. | min length 1 |
| `login.device_expires_at` | string (date-time) or null | no | With `device_token`: when this browser stops being trusted (fixed; a use never moves it). |  |
| `login.device_token` | string or null | no | ADR-0023, `signed_in` only: a new trusted-browser token for this email (after `trust_device`, or the next value of the one sent). Replace the stored one; the old value stops working. | min length 1 |
| `login.device_token_invalid` | boolean or null | no | ADR-0023: true when a device token was sent, the first factor passed, and it names no trusted browser of this account: forget the stored token. On `/auth/google/complete` it means none of the sent tokens matched the signed-in account: forget only the entry stored for this `email`, and say nothing when there was none. |  |
| `login.device_trust_days` | integer or null | no | ADR-0023: on the code steps, how many days the "Trust this browser" choice lasts (30, or 7 for a platform admin). Absent: do not offer the choice. | min 1; max 30 |
| `login.expires_in` | integer or null | no | Access token lifetime in seconds. | min 1 |
| `login.memberships` | array of MembershipOut or null | no |  |  |
| `login.memberships[].role` | string (enum) | yes |  | one of: `owner`, `operator`, `reviewer`, `admin` |
| `login.memberships[].tenant_id` | string (uuid) | yes |  |  |
| `login.memberships[].tenant_name` | string | yes |  | min length 1 |
| `login.mfa_grace_until` | string (date-time) or null | no | Set while the user may still sign in without a factor: show a banner. |  |
| `login.refresh_token` | string or null | no |  | min length 1 |
| `login.status` | string (enum) | no |  | one of: `signed_in`, `mfa_required`, `mfa_enrollment_required`, `password_change_required`; default `"signed_in"` |
| `login.token_type` | const "bearer" or null | no |  |  |
| `outcome` | string (enum) | yes |  | one of: `sign_in`, `pending`, `needs_details`, `link_required` |
| `signup` | SignupStatusOut or null | no |  |  |
| `signup.brand_name` | string | yes |  | min length 1 |
| `signup.created_at` | string (date-time) | yes |  |  |
| `signup.decided_at` | string (date-time) or null | no |  |  |
| `signup.reason` | string or null | no |  |  |
| `signup.request_id` | string (uuid) | yes |  |  |
| `signup.status` | string (enum) | yes |  | one of: `pending`, `approved`, `rejected` |
| `signup.status_handle` | string or null | no | ADR-0019 amendment (11 Nov 2026): an opaque read-only handle (43 base64url characters) for `POST /signup/status/poll`, valid 30 days; a newer one for the same request replaces it. Keep it in the browser's storage only: never put it in a URL, a log or analytics. Set only while the request is `pending`. |  |
| `signup.tenant_id` | string (uuid) or null | no |  |  |

200 example:

```json
{
  "details": {
    "details_expires_in": 900,
    "details_handle": "gd_example_opaque_value",
    "email": "asha@acmenaturals.example",
    "email_verified": true,
    "family_name": "Rao",
    "given_name": "Asha",
    "owner_name": "Asha Rao",
    "suggested_brand_name": "Acmenaturals"
  },
  "email": "asha@acmenaturals.example",
  "outcome": "needs_details"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/auth/google/config

**Whether sign-in with Google is switched on (show the button).**

Whether to show "Continue with Google" on the login and sign-up pages. With the flag off `start` only redirects back to `/login?error=google_unavailable`, so hide the button.

| | |
|---|---|
| Operation id | `auth_google_config` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | yes (read-only) |
| Success | 200 `GoogleConfigOut` |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/auth/google/config"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `GoogleConfigOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `enabled` | boolean | yes | `GOOGLE_OAUTH_ENABLED`: Google sign-in is switched on. |  |

200 example:

```json
{
  "enabled": true
}
```

[Back to the summary](#all-operations)

### POST /api/v1/auth/google/link

**Link Google to an existing account: its password, then the usual code steps.**

`link_required`: the existing account's Kuinn password. The answer is the usual login step (tokens, or the code, enrolment or password-change challenge); Google is linked only when that sign-in finishes. A wrong password counts toward the lockout and answers the same 401 as the login; retry with the same handle until it expires (15 minutes).

| | |
|---|---|
| Operation id | `auth_google_link` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no |
| Success | 200 `LoginResult` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `GoogleLinkRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `binding` | string (password) | yes | The browser's binding secret (43 base64url characters) whose sha256 was sent to `/auth/google/start` as `b`. | min length 43; max length 43; write-only (never returned) |
| `link_handle` | string (password) | yes | An opaque single-use handle. | min length 1; max length 128; write-only (never returned) |
| `password` | string (password) | yes |  | min length 1; max length 1024; write-only (never returned) |

Example (built from the schema; values are placeholders):

```json
{
  "binding": "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
  "link_handle": "string",
  "password": "<PASSWORD>"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/google/link" \
  -H "Content-Type: application/json" \
  -d '{"binding":"xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx","link_handle":"string","password":"<PASSWORD>"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `LoginResult` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED`, `OAUTH_STATE_INVALID` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `access_token` | string or null | no |  | min length 1 |
| `challenge_expires_in` | integer or null | no | Seconds the challenge stays valid (900 to enrol, else 300). | min 1 |
| `challenge_token` | string or null | no | Send it to the next step's route; keep it in memory only. | min length 1 |
| `device_expires_at` | string (date-time) or null | no | With `device_token`: when this browser stops being trusted (fixed; a use never moves it). |  |
| `device_token` | string or null | no | ADR-0023, `signed_in` only: a new trusted-browser token for this email (after `trust_device`, or the next value of the one sent). Replace the stored one; the old value stops working. | min length 1 |
| `device_token_invalid` | boolean or null | no | ADR-0023: true when a device token was sent, the first factor passed, and it names no trusted browser of this account: forget the stored token. On `/auth/google/complete` it means none of the sent tokens matched the signed-in account: forget only the entry stored for this `email`, and say nothing when there was none. |  |
| `device_trust_days` | integer or null | no | ADR-0023: on the code steps, how many days the "Trust this browser" choice lasts (30, or 7 for a platform admin). Absent: do not offer the choice. | min 1; max 30 |
| `expires_in` | integer or null | no | Access token lifetime in seconds. | min 1 |
| `memberships` | array of MembershipOut or null | no |  |  |
| `memberships[].role` | string (enum) | yes |  | one of: `owner`, `operator`, `reviewer`, `admin` |
| `memberships[].tenant_id` | string (uuid) | yes |  |  |
| `memberships[].tenant_name` | string | yes |  | min length 1 |
| `mfa_grace_until` | string (date-time) or null | no | Set while the user may still sign in without a factor: show a banner. |  |
| `refresh_token` | string or null | no |  | min length 1 |
| `status` | string (enum) | no |  | one of: `signed_in`, `mfa_required`, `mfa_enrollment_required`, `password_change_required`; default `"signed_in"` |
| `token_type` | const "bearer" or null | no |  |  |

200 example:

```json
{
  "challenge_expires_in": 300,
  "challenge_token": "ch_example_opaque_value",
  "status": "mfa_required"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/auth/google/start

**Sign in or sign up with Google: redirect to Google's consent page.**

Navigate here (same origin, through the dashboard's `/api` proxy) from both the login and the sign-up page. `b` is base64url(sha256(secret)) of a fresh 32-byte random secret the browser keeps in sessionStorage for `/auth/google/complete`. 302 to Google; with Google sign-in off, 302 to `/login?error=google_unavailable`. Only the app's own page navigation may start (`Sec-Fetch-Site: same-origin`, `Sec-Fetch-Mode: navigate` when the browser sends them): from another site it is a 302 to the app's `/auth/google?error=failed` and nothing is stored.

| | |
|---|---|
| Operation id | `auth_google_start` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | yes (read-only) |
| Success | 302 (no body) |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `b` | query | string | yes |  | min length 43; max length 43; pattern `^[A-Za-z0-9_-]{43}$` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/auth/google/start?b=<b>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 302 | Redirect to Google's consent page (authorization code with PKCE S256, `state`, `nonce`, `prompt=select_account`, scopes `openid email profile`). With Google sign-in switched off it redirects to `/login?error=google_unavailable` instead. |  | `Location` |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

Header `Location` on 302: Google's authorize URL (or `/login?error=google_unavailable`).

[Back to the summary](#all-operations)

### POST /api/v1/auth/google/unlink

**Remove the linked Google account (after a step-up; needs a password).**

Remove the Google account linked to the caller (needs a step-up code from the last 30 minutes when MFA is enforced). Refused with 422 while the account has no password, since Google is then its only way in. 204 also when nothing is linked.

| | |
|---|---|
| Operation id | `auth_google_unlink` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | no |
| Success | 204 (no body) |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/google/unlink" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 204 | Done; no body. |  |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `MFA_STEP_UP_REQUIRED`, `MFA_ENROLLMENT_REQUIRED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

[Back to the summary](#all-operations)

### POST /api/v1/auth/login

**Log in with email and password: tokens, or the next sign-in step.**

Email and password in. `status` says what comes next: `signed_in` carries the access and refresh tokens and the user's memberships (the active tenant is the most recently used one); `mfa_required`, `mfa_enrollment_required` and `password_change_required` carry a `challenge_token` for the next step and no token. Every refusal is the same 401, a locked account included (10 failed passwords or codes lock it for 15 minutes). With MFA enforced, a live `device_token` (a trusted browser, ADR-0023) skips the code step: the answer is `signed_in` with the token's next value; a stale one answers `device_token_invalid`.

| | |
|---|---|
| Operation id | `auth_login` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no |
| Success | 200 `LoginResult` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `LoginRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `device_token` | string (password) or null | no | ADR-0023: this browser's trusted-browser token for this email, if any. Read only after the password is correct; when it is live the code step is skipped. | min length 1; max length 128; write-only (never returned) |
| `email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `password` | string (password) | yes |  | min length 1; max length 1024; write-only (never returned) |

Example (built from the schema; values are placeholders):

```json
{
  "device_token": "string",
  "email": "user@example.com",
  "password": "<PASSWORD>"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/login" \
  -H "Content-Type: application/json" \
  -d '{"device_token":"string","email":"user@example.com","password":"<PASSWORD>"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `LoginResult` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `TENANT_SUSPENDED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `access_token` | string or null | no |  | min length 1 |
| `challenge_expires_in` | integer or null | no | Seconds the challenge stays valid (900 to enrol, else 300). | min 1 |
| `challenge_token` | string or null | no | Send it to the next step's route; keep it in memory only. | min length 1 |
| `device_expires_at` | string (date-time) or null | no | With `device_token`: when this browser stops being trusted (fixed; a use never moves it). |  |
| `device_token` | string or null | no | ADR-0023, `signed_in` only: a new trusted-browser token for this email (after `trust_device`, or the next value of the one sent). Replace the stored one; the old value stops working. | min length 1 |
| `device_token_invalid` | boolean or null | no | ADR-0023: true when a device token was sent, the first factor passed, and it names no trusted browser of this account: forget the stored token. On `/auth/google/complete` it means none of the sent tokens matched the signed-in account: forget only the entry stored for this `email`, and say nothing when there was none. |  |
| `device_trust_days` | integer or null | no | ADR-0023: on the code steps, how many days the "Trust this browser" choice lasts (30, or 7 for a platform admin). Absent: do not offer the choice. | min 1; max 30 |
| `expires_in` | integer or null | no | Access token lifetime in seconds. | min 1 |
| `memberships` | array of MembershipOut or null | no |  |  |
| `memberships[].role` | string (enum) | yes |  | one of: `owner`, `operator`, `reviewer`, `admin` |
| `memberships[].tenant_id` | string (uuid) | yes |  |  |
| `memberships[].tenant_name` | string | yes |  | min length 1 |
| `mfa_grace_until` | string (date-time) or null | no | Set while the user may still sign in without a factor: show a banner. |  |
| `refresh_token` | string or null | no |  | min length 1 |
| `status` | string (enum) | no |  | one of: `signed_in`, `mfa_required`, `mfa_enrollment_required`, `password_change_required`; default `"signed_in"` |
| `token_type` | const "bearer" or null | no |  |  |

200 example:

```json
{
  "challenge_expires_in": 300,
  "challenge_token": "ch_example_opaque_value",
  "device_trust_days": 30,
  "status": "mfa_required"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/auth/login/mfa

**Sign-in code step: a TOTP code or a recovery code for the login challenge.**

The code step: the `challenge_token` of `mfa_required` and exactly one of `code` (6 digits from the authenticator) or `recovery_code`. A wrong code, a used code, an expired or burned challenge (5 attempts) and a locked account are all 401. `trust_device` with a TOTP code trusts this browser (ADR-0023): `device_token` comes back with the tokens.

| | |
|---|---|
| Operation id | `auth_login_mfa` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no |
| Success | 200 `LoginResult` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `LoginMfaRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `challenge_token` | string (password) | yes | The opaque `challenge_token` of the last sign-in step (keep it in memory only). | min length 1; max length 256; write-only (never returned) |
| `code` | string or null | no | A 6-digit TOTP code. | pattern `^[0-9]{6}$` |
| `recovery_code` | string (password) or null | no | A recovery code; case, spaces and dashes are ignored. | min length 1; max length 64; write-only (never returned) |
| `trust_device` | boolean | no | ADR-0023: trust this browser after this code (30 days, 7 for a platform admin): the next sign-in here skips the code. Ignored with a recovery code. | default `false` |

Example (built from the schema; values are placeholders):

```json
{
  "challenge_token": "string",
  "code": "string",
  "recovery_code": "string",
  "trust_device": false
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/login/mfa" \
  -H "Content-Type: application/json" \
  -d '{"challenge_token":"string","code":"string","recovery_code":"string","trust_device":false}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `LoginResult` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `access_token` | string or null | no |  | min length 1 |
| `challenge_expires_in` | integer or null | no | Seconds the challenge stays valid (900 to enrol, else 300). | min 1 |
| `challenge_token` | string or null | no | Send it to the next step's route; keep it in memory only. | min length 1 |
| `device_expires_at` | string (date-time) or null | no | With `device_token`: when this browser stops being trusted (fixed; a use never moves it). |  |
| `device_token` | string or null | no | ADR-0023, `signed_in` only: a new trusted-browser token for this email (after `trust_device`, or the next value of the one sent). Replace the stored one; the old value stops working. | min length 1 |
| `device_token_invalid` | boolean or null | no | ADR-0023: true when a device token was sent, the first factor passed, and it names no trusted browser of this account: forget the stored token. On `/auth/google/complete` it means none of the sent tokens matched the signed-in account: forget only the entry stored for this `email`, and say nothing when there was none. |  |
| `device_trust_days` | integer or null | no | ADR-0023: on the code steps, how many days the "Trust this browser" choice lasts (30, or 7 for a platform admin). Absent: do not offer the choice. | min 1; max 30 |
| `expires_in` | integer or null | no | Access token lifetime in seconds. | min 1 |
| `memberships` | array of MembershipOut or null | no |  |  |
| `memberships[].role` | string (enum) | yes |  | one of: `owner`, `operator`, `reviewer`, `admin` |
| `memberships[].tenant_id` | string (uuid) | yes |  |  |
| `memberships[].tenant_name` | string | yes |  | min length 1 |
| `mfa_grace_until` | string (date-time) or null | no | Set while the user may still sign in without a factor: show a banner. |  |
| `refresh_token` | string or null | no |  | min length 1 |
| `status` | string (enum) | no |  | one of: `signed_in`, `mfa_required`, `mfa_enrollment_required`, `password_change_required`; default `"signed_in"` |
| `token_type` | const "bearer" or null | no |  |  |

200 example:

```json
{
  "access_token": "eyJhbGciOiJIUzI1NiJ9.example.signature",
  "device_expires_at": "2026-11-04T09:30:00Z",
  "device_token": "example_device_token_43_base64url_chars_000",
  "expires_in": 1800,
  "memberships": [
    {
      "role": "owner",
      "tenant_id": "0b1c2d3e-0000-4000-8000-000000000001",
      "tenant_name": "Fabrica"
    }
  ],
  "refresh_token": "rt_example_opaque_value",
  "status": "signed_in",
  "token_type": "bearer"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/auth/login/mfa/confirm

**Forced enrolment at sign-in: confirm with a code; recovery codes and the sign-in result.**

Forced enrolment: a code from the new authenticator. Answers the 10 recovery codes (shown once) and `result`, the sign-in to continue with. Every other session and trusted browser of the user ends; `trust_device` trusts this browser (ADR-0023).

| | |
|---|---|
| Operation id | `auth_login_mfa_confirm` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no |
| Success | 200 `LoginConfirmOut` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `LoginConfirmRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `challenge_token` | string (password) | yes | The opaque `challenge_token` of the last sign-in step (keep it in memory only). | min length 1; max length 256; write-only (never returned) |
| `code` | string | yes | A 6-digit TOTP code. | pattern `^[0-9]{6}$` |
| `trust_device` | boolean | no | ADR-0023: trust this browser after this code (30 days, 7 for a platform admin): the next sign-in here skips the code. Ignored with a recovery code. | default `false` |

Example (built from the schema; values are placeholders):

```json
{
  "challenge_token": "string",
  "code": "string",
  "trust_device": false
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/login/mfa/confirm" \
  -H "Content-Type: application/json" \
  -d '{"challenge_token":"string","code":"string","trust_device":false}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `LoginConfirmOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `recovery_codes` | array of string | yes | Shown once: the user must save them. | min items 10; max items 10 |
| `result` | LoginResult | yes | `signed_in` carries today's token fields; every other status carries a challenge for the next step instead (and no token). |  |
| `result.access_token` | string or null | no |  | min length 1 |
| `result.challenge_expires_in` | integer or null | no | Seconds the challenge stays valid (900 to enrol, else 300). | min 1 |
| `result.challenge_token` | string or null | no | Send it to the next step's route; keep it in memory only. | min length 1 |
| `result.device_expires_at` | string (date-time) or null | no | With `device_token`: when this browser stops being trusted (fixed; a use never moves it). |  |
| `result.device_token` | string or null | no | ADR-0023, `signed_in` only: a new trusted-browser token for this email (after `trust_device`, or the next value of the one sent). Replace the stored one; the old value stops working. | min length 1 |
| `result.device_token_invalid` | boolean or null | no | ADR-0023: true when a device token was sent, the first factor passed, and it names no trusted browser of this account: forget the stored token. On `/auth/google/complete` it means none of the sent tokens matched the signed-in account: forget only the entry stored for this `email`, and say nothing when there was none. |  |
| `result.device_trust_days` | integer or null | no | ADR-0023: on the code steps, how many days the "Trust this browser" choice lasts (30, or 7 for a platform admin). Absent: do not offer the choice. | min 1; max 30 |
| `result.expires_in` | integer or null | no | Access token lifetime in seconds. | min 1 |
| `result.memberships` | array of MembershipOut or null | no |  |  |
| `result.memberships[].role` | string (enum) | yes |  | one of: `owner`, `operator`, `reviewer`, `admin` |
| `result.memberships[].tenant_id` | string (uuid) | yes |  |  |
| `result.memberships[].tenant_name` | string | yes |  | min length 1 |
| `result.mfa_grace_until` | string (date-time) or null | no | Set while the user may still sign in without a factor: show a banner. |  |
| `result.refresh_token` | string or null | no |  | min length 1 |
| `result.status` | string (enum) | no |  | one of: `signed_in`, `mfa_required`, `mfa_enrollment_required`, `password_change_required`; default `"signed_in"` |
| `result.token_type` | const "bearer" or null | no |  |  |

200 example:

```json
{
  "recovery_codes": [
    "aaaa-efgh-ijkl-mnop-qrst-uvwx-yz",
    "bbbb-efgh-ijkl-mnop-qrst-uvwx-yz",
    "cccc-efgh-ijkl-mnop-qrst-uvwx-yz",
    "dddd-efgh-ijkl-mnop-qrst-uvwx-yz",
    "eeee-efgh-ijkl-mnop-qrst-uvwx-yz",
    "ffff-efgh-ijkl-mnop-qrst-uvwx-yz",
    "gggg-efgh-ijkl-mnop-qrst-uvwx-yz",
    "hhhh-efgh-ijkl-mnop-qrst-uvwx-yz",
    "jjjj-efgh-ijkl-mnop-qrst-uvwx-yz",
    "kkkk-efgh-ijkl-mnop-qrst-uvwx-yz"
  ],
  "result": {
    "access_token": "eyJhbGciOiJIUzI1NiJ9.example.signature",
    "expires_in": 1800,
    "memberships": [
      {
        "role": "owner",
        "tenant_id": "0b1c2d3e-0000-4000-8000-000000000001",
        "tenant_name": "Fabrica"
      }
    ],
    "refresh_token": "rt_example_opaque_value",
    "status": "signed_in",
    "token_type": "bearer"
  }
}
```

[Back to the summary](#all-operations)

### POST /api/v1/auth/login/mfa/enroll

**Forced enrolment at sign-in: a new authenticator secret.**

Forced enrolment (`mfa_enrollment_required`): a new authenticator secret as an `otpauth://` URI (render it as a QR code) and as base32 for manual entry. The challenge stays valid for 15 minutes; confirm with `/auth/login/mfa/confirm`.

| | |
|---|---|
| Operation id | `auth_login_mfa_enroll` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no |
| Success | 200 `TotpEnrollOut` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `LoginEnrollRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `challenge_token` | string (password) | yes | The opaque `challenge_token` of the last sign-in step (keep it in memory only). | min length 1; max length 256; write-only (never returned) |

Example (built from the schema; values are placeholders):

```json
{
  "challenge_token": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/login/mfa/enroll" \
  -H "Content-Type: application/json" \
  -d '{"challenge_token":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `TotpEnrollOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `otpauth_uri` | string | yes | Render as a QR code on the client. | min length 1 |
| `secret_b32` | string | yes | The same secret for manual entry. | min length 1 |

200 example:

```json
{
  "otpauth_uri": "otpauth://totp/Kuinn:owner%40fabrica.example?secret=JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP&issuer=Kuinn&algorithm=SHA1&digits=6&period=30",
  "secret_b32": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/auth/logout

**Revoke the refresh token.**

Revoke the refresh token's whole family. Always 204: an invalid, expired, unknown or already revoked token is a no-op. An access token already issued stays valid until it expires (CANON.md:82).

| | |
|---|---|
| Operation id | `auth_logout` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | yes (always 204; a repeat is a no-op) |
| Success | 204 (no body) |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `LogoutRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `refresh_token` | string (password) | yes |  | min length 1; max length 4096; write-only (never returned) |

Example (built from the schema; values are placeholders):

```json
{
  "refresh_token": "<REFRESH_TOKEN>"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/logout" \
  -H "Content-Type: application/json" \
  -d '{"refresh_token":"<REFRESH_TOKEN>"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 204 | Done; no body. |  |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

[Back to the summary](#all-operations)

### GET /api/v1/auth/me

**The current principal and memberships.**

The current principal: user, active tenant, role (from the membership row), the live memberships and whether the user is a platform admin.

| | |
|---|---|
| Operation id | `auth_me` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `MeOut` |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/auth/me" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `MeOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `ai_paused` | boolean | no | True while AI generation is refused for every brand (the AI credit is used up or paused): show one calm banner, no retry. | default `false` |
| `display_name` | string or null | no |  |  |
| `email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `is_platform_admin` | boolean | no | True for a platform admin (ADR-0019): show the sign-up request queue. | default `false` |
| `memberships` | array of MembershipOut | yes |  |  |
| `memberships[].role` | string (enum) | yes |  | one of: `owner`, `operator`, `reviewer`, `admin` |
| `memberships[].tenant_id` | string (uuid) | yes |  |  |
| `memberships[].tenant_name` | string | yes |  | min length 1 |
| `role` | string (enum) | yes |  | one of: `owner`, `operator`, `reviewer`, `admin` |
| `tenant_id` | string (uuid) | yes |  |  |
| `trial_ends_at` | string (date-time) or null | no | When the active brand's trial ends, while it is on trial; else null. |  |
| `user_id` | string (uuid) | yes |  |  |

200 example:

```json
{
  "display_name": "Asha",
  "email": "owner@fabrica.example",
  "is_platform_admin": false,
  "memberships": [
    {
      "role": "owner",
      "tenant_id": "0b1c2d3e-0000-4000-8000-000000000001",
      "tenant_name": "Fabrica"
    }
  ],
  "role": "owner",
  "tenant_id": "0b1c2d3e-0000-4000-8000-000000000001",
  "user_id": "0b1c2d3e-0000-4000-8000-000000000002"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/auth/mfa/recovery-codes

**Regenerate the recovery codes (after a step-up).**

A new set of 10 recovery codes (shown once); the old ones stop working. Needs a step-up in the last 30 minutes (TOTP or recovery code).

| | |
|---|---|
| Operation id | `auth_mfa_recovery_codes` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | no |
| Success | 200 `RecoveryCodesOut` |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/mfa/recovery-codes" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `RecoveryCodesOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `MFA_STEP_UP_REQUIRED`, `MFA_ENROLLMENT_REQUIRED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `recovery_codes` | array of string | yes | Shown once: the user must save them. | min items 10; max items 10 |

200 example:

```json
{
  "recovery_codes": [
    "aaaa-efgh-ijkl-mnop-qrst-uvwx-yz",
    "bbbb-efgh-ijkl-mnop-qrst-uvwx-yz",
    "cccc-efgh-ijkl-mnop-qrst-uvwx-yz",
    "dddd-efgh-ijkl-mnop-qrst-uvwx-yz",
    "eeee-efgh-ijkl-mnop-qrst-uvwx-yz",
    "ffff-efgh-ijkl-mnop-qrst-uvwx-yz",
    "gggg-efgh-ijkl-mnop-qrst-uvwx-yz",
    "hhhh-efgh-ijkl-mnop-qrst-uvwx-yz",
    "jjjj-efgh-ijkl-mnop-qrst-uvwx-yz",
    "kkkk-efgh-ijkl-mnop-qrst-uvwx-yz"
  ]
}
```

[Back to the summary](#all-operations)

### POST /api/v1/auth/mfa/step-up

**Step up with a code: a new access token for sensitive actions.**

A code for a sensitive action: a new access token with a fresh code time (keep the stored refresh token). A wrong code is 422; a 401 means the session has no MFA family yet (refresh once, then retry).

| | |
|---|---|
| Operation id | `auth_mfa_step_up` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | no |
| Success | 200 `StepUpOut` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `StepUpRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `code` | string or null | no | A 6-digit TOTP code. | pattern `^[0-9]{6}$` |
| `recovery_code` | string (password) or null | no | A recovery code; case, spaces and dashes are ignored. | min length 1; max length 64; write-only (never returned) |

Example (built from the schema; values are placeholders):

```json
{
  "code": "string",
  "recovery_code": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/mfa/step-up" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"code":"string","recovery_code":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `StepUpOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `access_token` | string | yes |  | min length 1 |
| `expires_in` | integer | yes |  | min 1 |
| `token_type` | const "bearer" | no |  | default `"bearer"` |

200 example:

```json
{
  "access_token": "eyJhbGciOiJIUzI1NiJ9.example.signature",
  "expires_in": 1800,
  "token_type": "bearer"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/auth/mfa/totp/confirm

**Confirm the new authenticator with a code; recovery codes.**

Confirm the new authenticator with a code: the 10 recovery codes (shown once). The user's other sessions and every trusted browser end; this one records the fresh code.

| | |
|---|---|
| Operation id | `auth_mfa_totp_confirm` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | no |
| Success | 200 `TotpConfirmOut` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `TotpConfirmRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `code` | string | yes | A 6-digit TOTP code. | pattern `^[0-9]{6}$` |

Example (built from the schema; values are placeholders):

```json
{
  "code": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/mfa/totp/confirm" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"code":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `TotpConfirmOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `MFA_STEP_UP_REQUIRED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `recovery_codes` | array of string | yes | Shown once: the user must save them. | min items 10; max items 10 |

200 example:

```json
{
  "recovery_codes": [
    "aaaa-efgh-ijkl-mnop-qrst-uvwx-yz",
    "bbbb-efgh-ijkl-mnop-qrst-uvwx-yz",
    "cccc-efgh-ijkl-mnop-qrst-uvwx-yz",
    "dddd-efgh-ijkl-mnop-qrst-uvwx-yz",
    "eeee-efgh-ijkl-mnop-qrst-uvwx-yz",
    "ffff-efgh-ijkl-mnop-qrst-uvwx-yz",
    "gggg-efgh-ijkl-mnop-qrst-uvwx-yz",
    "hhhh-efgh-ijkl-mnop-qrst-uvwx-yz",
    "jjjj-efgh-ijkl-mnop-qrst-uvwx-yz",
    "kkkk-efgh-ijkl-mnop-qrst-uvwx-yz"
  ]
}
```

[Back to the summary](#all-operations)

### POST /api/v1/auth/mfa/totp/enroll

**Set up or replace the authenticator from account settings.**

Set up the authenticator from account settings (`current_password` required while there is no factor), or replace it (needs a step-up in the last 30 minutes, done with a TOTP code or a recovery code: 403 `MFA_STEP_UP_REQUIRED` otherwise).

| | |
|---|---|
| Operation id | `auth_mfa_totp_enroll` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | no |
| Success | 200 `TotpEnrollOut` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `TotpEnrollRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `current_password` | string (password) or null | no |  | min length 1; max length 1024; write-only (never returned) |

Example (built from the schema; values are placeholders):

```json
{
  "current_password": "<PASSWORD>"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/mfa/totp/enroll" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"current_password":"<PASSWORD>"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `TotpEnrollOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `MFA_STEP_UP_REQUIRED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `otpauth_uri` | string | yes | Render as a QR code on the client. | min length 1 |
| `secret_b32` | string | yes | The same secret for manual entry. | min length 1 |

200 example:

```json
{
  "otpauth_uri": "otpauth://totp/Kuinn:owner%40fabrica.example?secret=JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP&issuer=Kuinn&algorithm=SHA1&digits=6&period=30",
  "secret_b32": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/auth/password

**Change the password (current password, DPP rules, not one of the last 10).**

Change the password: the current one, then a new one that meets the rules (422 names each broken rule), is none of the last 10, at most once a day. The other sessions and every trusted browser end (this session stays).

| | |
|---|---|
| Operation id | `auth_password_change` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | no |
| Success | 204 (no body) |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `PasswordChangeRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `current_password` | string (password) | yes |  | min length 1; max length 1024; write-only (never returned) |
| `new_password` | string (password) | yes | 12+ characters with an upper-case letter, a lower-case letter, a digit and a symbol; not the name or the first part of the email; none of the last 10. | min length 1; max length 1024; write-only (never returned) |

Example (built from the schema; values are placeholders):

```json
{
  "current_password": "<PASSWORD>",
  "new_password": "<PASSWORD>"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/password" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"current_password":"<PASSWORD>","new_password":"<PASSWORD>"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 204 | Done; no body. |  |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

[Back to the summary](#all-operations)

### POST /api/v1/auth/password/expired

**Forced password change at sign-in.**

The forced password change (`password_change_required`): a new password that meets the rules (422 names each broken rule) and is none of the last 10. Every other session and every trusted browser ends; a "trust this browser" chosen at the code step is honoured here.

| | |
|---|---|
| Operation id | `auth_password_expired` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no |
| Success | 200 `LoginResult` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `PasswordExpiredRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `challenge_token` | string (password) | yes | The opaque `challenge_token` of the last sign-in step (keep it in memory only). | min length 1; max length 256; write-only (never returned) |
| `new_password` | string (password) | yes | 12+ characters with an upper-case letter, a lower-case letter, a digit and a symbol; not the name or the first part of the email; none of the last 10. | min length 1; max length 1024; write-only (never returned) |

Example (built from the schema; values are placeholders):

```json
{
  "challenge_token": "string",
  "new_password": "<PASSWORD>"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/password/expired" \
  -H "Content-Type: application/json" \
  -d '{"challenge_token":"string","new_password":"<PASSWORD>"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `LoginResult` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `access_token` | string or null | no |  | min length 1 |
| `challenge_expires_in` | integer or null | no | Seconds the challenge stays valid (900 to enrol, else 300). | min 1 |
| `challenge_token` | string or null | no | Send it to the next step's route; keep it in memory only. | min length 1 |
| `device_expires_at` | string (date-time) or null | no | With `device_token`: when this browser stops being trusted (fixed; a use never moves it). |  |
| `device_token` | string or null | no | ADR-0023, `signed_in` only: a new trusted-browser token for this email (after `trust_device`, or the next value of the one sent). Replace the stored one; the old value stops working. | min length 1 |
| `device_token_invalid` | boolean or null | no | ADR-0023: true when a device token was sent, the first factor passed, and it names no trusted browser of this account: forget the stored token. On `/auth/google/complete` it means none of the sent tokens matched the signed-in account: forget only the entry stored for this `email`, and say nothing when there was none. |  |
| `device_trust_days` | integer or null | no | ADR-0023: on the code steps, how many days the "Trust this browser" choice lasts (30, or 7 for a platform admin). Absent: do not offer the choice. | min 1; max 30 |
| `expires_in` | integer or null | no | Access token lifetime in seconds. | min 1 |
| `memberships` | array of MembershipOut or null | no |  |  |
| `memberships[].role` | string (enum) | yes |  | one of: `owner`, `operator`, `reviewer`, `admin` |
| `memberships[].tenant_id` | string (uuid) | yes |  |  |
| `memberships[].tenant_name` | string | yes |  | min length 1 |
| `mfa_grace_until` | string (date-time) or null | no | Set while the user may still sign in without a factor: show a banner. |  |
| `refresh_token` | string or null | no |  | min length 1 |
| `status` | string (enum) | no |  | one of: `signed_in`, `mfa_required`, `mfa_enrollment_required`, `password_change_required`; default `"signed_in"` |
| `token_type` | const "bearer" or null | no |  |  |

200 example:

```json
{
  "access_token": "eyJhbGciOiJIUzI1NiJ9.example.signature",
  "expires_in": 1800,
  "memberships": [
    {
      "role": "owner",
      "tenant_id": "0b1c2d3e-0000-4000-8000-000000000001",
      "tenant_name": "Fabrica"
    }
  ],
  "refresh_token": "rt_example_opaque_value",
  "status": "signed_in",
  "token_type": "bearer"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/auth/password/reset

**Set a new password with a copied reset link (DPP rules, not one of the last 10).**

Set a new password with a copied reset link: the password rules (422 names each broken rule) and none of the last 10; the link then stops working, and every session and trusted browser of the account ends. The authenticator stays. Any refusal of the link (unknown, used, replaced, expired, or the account or its issuer no longer eligible) is the same 404.

| | |
|---|---|
| Operation id | `auth_password_reset` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no |
| Success | 204 (no body) |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `PasswordResetIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `new_password` | string (password) | yes | 12+ characters with an upper-case letter, a lower-case letter, a digit and a symbol; not the name or the first part of the email; none of the last 10. | min length 1; max length 1024; write-only (never returned) |
| `token` | string | yes | The `token` from the link's `#token=` fragment (43 base64url characters). Never log it or send it to analytics. | pattern `^[A-Za-z0-9_-]{43}$` |

Example (built from the schema; values are placeholders):

```json
{
  "new_password": "<PASSWORD>",
  "token": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/password/reset" \
  -H "Content-Type: application/json" \
  -d '{"new_password":"<PASSWORD>","token":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 204 | Done; no body. |  |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

[Back to the summary](#all-operations)

### POST /api/v1/auth/refresh

**Rotate the refresh token.**

Rotate the refresh token; reusing a rotated one revokes the whole chain. Refreshes must be serialised by the client: a concurrent second refresh of one token counts as reuse. With MFA enforced, a session whose code is 7 days old is refused: sign in again.

| | |
|---|---|
| Operation id | `auth_refresh` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no (a repeat counts as token reuse and ends the session) |
| Success | 200 `TokenResponse` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `RefreshRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `refresh_token` | string (password) | yes |  | min length 1; max length 4096; write-only (never returned) |

Example (built from the schema; values are placeholders):

```json
{
  "refresh_token": "<REFRESH_TOKEN>"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/refresh" \
  -H "Content-Type: application/json" \
  -d '{"refresh_token":"<REFRESH_TOKEN>"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `TokenResponse` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `access_token` | string | yes |  | min length 1 |
| `expires_in` | integer | yes | Access token lifetime in seconds. | min 1 |
| `memberships` | array of MembershipOut | yes |  |  |
| `memberships[].role` | string (enum) | yes |  | one of: `owner`, `operator`, `reviewer`, `admin` |
| `memberships[].tenant_id` | string (uuid) | yes |  |  |
| `memberships[].tenant_name` | string | yes |  | min length 1 |
| `refresh_token` | string | yes |  | min length 1 |
| `token_type` | const "bearer" | no |  | default `"bearer"` |

200 example:

```json
{
  "access_token": "eyJhbGciOiJIUzI1NiJ9.example.signature",
  "expires_in": 1800,
  "memberships": [
    {
      "role": "owner",
      "tenant_id": "0b1c2d3e-0000-4000-8000-000000000001",
      "tenant_name": "Fabrica"
    }
  ],
  "refresh_token": "rt_example_opaque_value",
  "token_type": "bearer"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/auth/security

**Account security: MFA status, recovery codes left, password expiry.**

The account-security card: MFA status, recovery codes left (warn at 3 or fewer), the enforcement mode, the grace date and the password's expiry date.

| | |
|---|---|
| Operation id | `auth_security` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `SecurityOut` |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/auth/security" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `SecurityOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `enforcement` | string (enum) | yes |  | one of: `off`, `all` |
| `google_linked` | boolean or null | no | True when a Google account can sign in to this account (ADR-0020); `POST /auth/google/unlink` removes it. |  |
| `has_password` | boolean or null | no | False for an account created with Google (ADR-0020): hide "Change password" and the password dates. |  |
| `mfa_enrolled` | boolean | yes |  |  |
| `mfa_grace_until` | string (date-time) or null | no |  |  |
| `password_changed_at` | string (date-time) or null | no |  |  |
| `password_expires_at` | string (date-time) or null | no |  |  |
| `recovery_codes_left` | integer | yes |  | min 0; max 10 |

200 example:

```json
{
  "enforcement": "all",
  "google_linked": false,
  "has_password": true,
  "mfa_enrolled": true,
  "password_changed_at": "2026-10-05T09:30:00Z",
  "password_expires_at": "2027-10-05T09:30:00Z",
  "recovery_codes_left": 8
}
```

[Back to the summary](#all-operations)

### POST /api/v1/auth/switch-tenant

**Switch the active tenant: a new token pair for another of the caller's tenants.**

A new token pair, in a new family, for another of the caller's active tenants (the one body field naming a tenant: ADR-0006, CODE-PLAN S10 Q9). A tenant the caller is not an active member of, or that is not live, is 404. Tokens already issued keep their `tid`. With MFA enforced, a session whose code is missing or 7 days old is 401: sign in again. A token whose session has ended (signed out, password changed) is 401 too.

| | |
|---|---|
| Operation id | `auth_switch_tenant` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | no |
| Success | 200 `TokenResponse` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `SwitchTenantRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `target_tenant_id` | string (uuid) | yes |  |  |

Example (built from the schema; values are placeholders):

```json
{
  "target_tenant_id": "00000000-0000-4000-8000-000000000000"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/auth/switch-tenant" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"target_tenant_id":"00000000-0000-4000-8000-000000000000"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `TokenResponse` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `access_token` | string | yes |  | min length 1 |
| `expires_in` | integer | yes | Access token lifetime in seconds. | min 1 |
| `memberships` | array of MembershipOut | yes |  |  |
| `memberships[].role` | string (enum) | yes |  | one of: `owner`, `operator`, `reviewer`, `admin` |
| `memberships[].tenant_id` | string (uuid) | yes |  |  |
| `memberships[].tenant_name` | string | yes |  | min length 1 |
| `refresh_token` | string | yes |  | min length 1 |
| `token_type` | const "bearer" | no |  | default `"bearer"` |

200 example:

```json
{
  "access_token": "eyJhbGciOiJIUzI1NiJ9.example.signature",
  "expires_in": 1800,
  "memberships": [
    {
      "role": "owner",
      "tenant_id": "0b1c2d3e-0000-4000-8000-000000000001",
      "tenant_name": "Fabrica"
    }
  ],
  "refresh_token": "rt_example_opaque_value",
  "token_type": "bearer"
}
```

[Back to the summary](#all-operations)

## Tenants

The brand profile of the caller's tenant: tone, guidelines and glossary. The AI uses it when it writes listings. Updates use `ETag` / `If-Match`.

| Operation | Purpose |
|---|---|
| [`POST /api/v1/tenants`](#post-apiv1tenants) | Add another brand: a new trial brand the caller owns (no sign-up review) |
| [`GET /api/v1/tenants/me`](#get-apiv1tenantsme) | The brand profile |
| [`PATCH /api/v1/tenants/me`](#patch-apiv1tenantsme) | Update the brand profile (If-Match: the ETag from GET) |

### POST /api/v1/tenants

**Add another brand: a new trial brand the caller owns (no sign-up review).**

Add another brand without a new sign-up review (ADR-0032). The caller must own the brand the token names (an admin there is 403), own no suspended brand, and own fewer live brands than the cap, 3 while none they own is `active` (403 `PERMISSION_DENIED`, the message says which). The new brand is a `trial` made as an approved sign-up is, with the caller as its owner; its trial ends with the owner's own trial while they are on one; `website` goes on its brand profile. Then switch to it with `POST /auth/switch-tenant`. 501 while the switch (`TENANT_CREATE_ENABLED`) is off. Limited per user.

| | |
|---|---|
| Operation id | `tenants_create` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `settings:manage`: owner, admin |
| Idempotent | yes (Idempotency-Key) |
| Success | 201 `TenantCreated` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `TenantCreate`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `name` | string | yes |  | min length 1; max length 200 |
| `website` | string or null | no |  | max length 2048; pattern `^https?://[^\s/?#\x00-\x1f\x7f]+\.[^\s\x00-\x1f\x7f]+$` |

Example (built from the schema; values are placeholders):

```json
{
  "name": "string",
  "website": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/tenants" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"name":"string","website":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 201 | Success. | `TenantCreated` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED`, `MFA_STEP_UP_REQUIRED`, `MFA_ENROLLMENT_REQUIRED` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**201 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `id` | string (uuid) | yes |  |  |
| `name` | string | yes |  |  |
| `role` | const "owner" | no |  | default `"owner"` |
| `slug` | string | yes |  | pattern `^[a-z0-9][a-z0-9-]{1,39}$` |
| `status` | string (enum) | yes |  | one of: `trial`, `active` |
| `trial_ends_at` | string (date-time) or null | no | When the new brand's trial ends (the sign-up's trial rule). |  |

201 example:

```json
{
  "id": "0b1c2d3e-0000-4000-8000-000000000002",
  "name": "Kalakar Home",
  "role": "owner",
  "slug": "kalakar-home",
  "status": "trial",
  "trial_ends_at": "2026-11-04T09:31:00Z"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/tenants/me

**The brand profile.**

The brand profile of the caller's tenant (tone, guidelines, glossary), with its `ETag`.

| | |
|---|---|
| Operation id | `tenants_me` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `TenantOut` |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/tenants/me" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `TenantOut` | `ETag` |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

Header `ETag` on 200: The current version (of the profile or the listing), a quoted UUID. Send it back as `If-Match` on the next PATCH.

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `auto_fix_enabled` | boolean | no | Client item 20: Kuinn applies safe listing fixes by itself (on by default). Off: each fix Kuinn finds waits as a suggested fix until the seller applies it. | default `true` |
| `capabilities` | TenantCapabilitiesOut | no | This deployment's feature switches, so screens never promise what is off. |  |
| `capabilities.ai_spend_view_enabled` | boolean | no | `AI_SPEND_VIEW_ENABLED` (V2, v2-8): the AI spend view is on for this tenant. The same `off\|pilot\|on` rule as `listing_health_enabled`; false: hide the feature. | default `false` |
| `capabilities.amazon_publishing_enabled` | boolean | no | The Amazon publish kill switch (`AMAZON_PUBLISH_ENABLED`). False: nothing is sent to Amazon (publish, retry, the automatic resend and the dry run are refused); approving still works and keeps the listing ready. Same value as `MarketplaceAccountOut.publishing_enabled` on an Amazon account. | default `true` |
| `capabilities.catalog_import_enabled` | boolean | no | `CATALOG_IMPORT_ENABLED` (V2, v2-1): the catalog import of the seller's existing listings is on for this tenant. True only when `listing_health_enabled` is true too (the import runs on top of Listing Health). The same `off\|pilot\|on` rule as `listing_health_enabled`; false: hide the feature. | default `false` |
| `capabilities.category_lamps_enabled` | boolean | no | `CATEGORY_LAMPS_ENABLED`: listings in the lamps category. | default `false` |
| `capabilities.category_requests_enabled` | boolean | no | `CATEGORY_REQUESTS_ENABLED` (V2, v2-7): this tenant can ask for a new category. The same `off\|pilot\|on` rule as `listing_health_enabled`; false: hide the feature. | default `false` |
| `capabilities.category_suggest_enabled` | boolean | no | `CATEGORY_SUGGEST_ENABLED`: the AI category suggestion. | default `false` |
| `capabilities.column_map_ai_enabled` | boolean | no | `COLUMN_MAP_AI_ENABLED`: the AI column mapping for imports. | default `false` |
| `capabilities.image_edit_enabled` | boolean | no | `IMAGE_EDIT_ENABLED`: the AI white-background edit. | default `false` |
| `capabilities.keywords_enabled` | boolean | no | `KEYWORDS_ENABLED` (V2, v2-6): the keyword sets and their apply are on for this tenant. True only when `listing_health_enabled` is true too (keyword sets come from Listing Health scans). The same `off\|pilot\|on` rule as `listing_health_enabled`; false: hide the feature. | default `false` |
| `capabilities.listing_health_adopt_enabled` | boolean | no | `LISTING_HEALTH_ADOPT_ENABLED` (V2, v2-5): adopting an imported listing into Kuinn is on for this tenant. True only when `listing_health_enabled` is true too (adopt runs on top of Listing Health). The same `off\|pilot\|on` rule as `listing_health_enabled`; false: hide the feature. | default `false` |
| `capabilities.listing_health_enabled` | boolean | no | `LISTING_HEALTH_ENABLED` (V2): Listing Health is on for this tenant (`on`, or `pilot` with this tenant in the pilot list). False: the `/listing-health/*` routes answer 501 and nothing is scanned. | default `false` |
| `capabilities.listing_health_fixes_enabled` | boolean | no | V2: a Listing Health fix can run for this tenant: `listing_health_enabled` is true, `LISTING_HEALTH_FIXES_ENABLED` is on for this tenant (the same `off\|pilot\|on` rule) **and** the installed AI engine has the fix step, the same checks the fix routes make (`POST /listing-health/scans/{scan_id}/fix` and `POST /listing-health/fixes`). False while any is missing: those routes answer 501 (Listing Health off) or 409 `NOT_IMPLEMENTED` "Fixes are not available yet." (fixes switched off, or no fix step), so hide or disable the fix actions. | default `false` |
| `capabilities.monitoring_enabled` | boolean | no | `MONITORING_ENABLED` (V2, v2-4): listing monitoring is on for this tenant. True only when `listing_health_enabled` is true too (monitoring runs on top of Listing Health). The same `off\|pilot\|on` rule as `listing_health_enabled`; false: hide the feature. | default `false` |
| `capabilities.new_categories_enabled` | boolean | no | `NEW_CATEGORIES_ENABLED` (V2, v2-7): the new categories are offered to this tenant. The same `off\|pilot\|on` rule as `listing_health_enabled`; false: hide the feature. | default `false` |
| `capabilities.photo_qa_enabled` | boolean | no | `PHOTO_QA_ENABLED`: the photo QA warnings. | default `false` |
| `capabilities.sheet_photos_enabled` | boolean | no | `SHEET_PHOTOS_ENABLED` (G2): a bulk import downloads the `main_image` and `additional_images` links as product photos. False: links are kept, not downloaded. | default `false` |
| `capabilities.size_chart_read_enabled` | boolean | no | `SIZE_CHART_READ_ENABLED`: the size-chart read. | default `false` |
| `capabilities.tenant_create_enabled` | boolean | no | `TENANT_CREATE_ENABLED`: an owner can add another brand (ADR-0032). | default `false` |
| `glossary` | map of string to string | no |  |  |
| `guidelines` | array of string | no |  |  |
| `id` | string (uuid) | yes |  |  |
| `name` | string | yes |  | min length 1 |
| `owner_self_approval` | boolean | no | ADR-0031: owners may approve listings they generated or edited (off by default). Reviewers never approve their own work, and operators and admins never approve. Every self-approval is recorded in the listing history. | default `false` |
| `slug` | string | yes |  | pattern `^[a-z0-9][a-z0-9-]{1,39}$` |
| `status` | string (enum) | yes |  | one of: `trial`, `active`, `suspended`, `offboarded` |
| `tone` | string or null | no |  |  |
| `trial_ends_at` | string (date-time) or null | no | When the trial ends, while the brand is on trial; else null. |  |

200 example:

```json
{
  "auto_fix_enabled": true,
  "glossary": {
    "kurta set": "kurta and palazzo"
  },
  "guidelines": [
    "Never claim 'best'."
  ],
  "id": "0b1c2d3e-0000-4000-8000-000000000001",
  "name": "Fabrica",
  "slug": "fabrica",
  "status": "active",
  "tone": "Warm, plain and factual."
}
```

[Back to the summary](#all-operations)

### PATCH /api/v1/tenants/me

**Update the brand profile (If-Match: the ETag from GET).**

Update the brand profile. `If-Match` is the `ETag` from GET; a stale one is 409 `STALE_VERSION`. A voice change (tone, guidelines, glossary) re-embeds the profile chunks. `owner_self_approval` (ADR-0031) needs the owner role (else 403 `PERMISSION_DENIED`), then a step-up like a team change (403 `MFA_STEP_UP_REQUIRED` / `MFA_ENROLLMENT_REQUIRED`). `auto_fix_enabled` (client item 20) follows the same rules.

| | |
|---|---|
| Operation id | `tenants_me_update` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `settings:manage`: owner, admin |
| Idempotent | no (guarded by If-Match) |
| Success | 200 `TenantOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `If-Match` | header | string | yes | The quoted `current_version_id` the edit is based on, e.g. "<uuid>". A stale value is 409 STALE_VERSION. | pattern `^"[0-9a-f-]{36}"$` |

#### Request body

Content type `application/json`, required. Schema: `TenantPatch`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `auto_fix_enabled` | boolean or null | no | Let Kuinn fix safe listing errors automatically (owner only, with a recent code). |  |
| `glossary` | map of string to string or null | no |  | max keys 500 |
| `guidelines` | array of string or null | no |  | max items 100 |
| `name` | string or null | no |  | min length 1; max length 200 |
| `owner_self_approval` | boolean or null | no | Owners may approve their own listings (owner only, with a recent code). |  |
| `tone` | string or null | no |  | min length 1; max length 2000 |

Example (built from the schema; values are placeholders):

```json
{
  "auto_fix_enabled": false,
  "glossary": {},
  "guidelines": [
    "string"
  ],
  "name": "string",
  "owner_self_approval": false,
  "tone": "string"
}
```

#### Example call

```bash
curl -X PATCH "http://localhost:8000/api/v1/tenants/me" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H 'If-Match: "<ETAG>"' \
  -H "Content-Type: application/json" \
  -d '{"auto_fix_enabled":false,"glossary":{},"guidelines":["string"],"name":"string","owner_self_approval":false,"tone":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `TenantOut` | `ETag` |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED`, `MFA_STEP_UP_REQUIRED`, `MFA_ENROLLMENT_REQUIRED` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `STALE_VERSION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

Header `ETag` on 200: The current version (of the profile or the listing), a quoted UUID. Send it back as `If-Match` on the next PATCH.

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `auto_fix_enabled` | boolean | no | Client item 20: Kuinn applies safe listing fixes by itself (on by default). Off: each fix Kuinn finds waits as a suggested fix until the seller applies it. | default `true` |
| `capabilities` | TenantCapabilitiesOut | no | This deployment's feature switches, so screens never promise what is off. |  |
| `capabilities.ai_spend_view_enabled` | boolean | no | `AI_SPEND_VIEW_ENABLED` (V2, v2-8): the AI spend view is on for this tenant. The same `off\|pilot\|on` rule as `listing_health_enabled`; false: hide the feature. | default `false` |
| `capabilities.amazon_publishing_enabled` | boolean | no | The Amazon publish kill switch (`AMAZON_PUBLISH_ENABLED`). False: nothing is sent to Amazon (publish, retry, the automatic resend and the dry run are refused); approving still works and keeps the listing ready. Same value as `MarketplaceAccountOut.publishing_enabled` on an Amazon account. | default `true` |
| `capabilities.catalog_import_enabled` | boolean | no | `CATALOG_IMPORT_ENABLED` (V2, v2-1): the catalog import of the seller's existing listings is on for this tenant. True only when `listing_health_enabled` is true too (the import runs on top of Listing Health). The same `off\|pilot\|on` rule as `listing_health_enabled`; false: hide the feature. | default `false` |
| `capabilities.category_lamps_enabled` | boolean | no | `CATEGORY_LAMPS_ENABLED`: listings in the lamps category. | default `false` |
| `capabilities.category_requests_enabled` | boolean | no | `CATEGORY_REQUESTS_ENABLED` (V2, v2-7): this tenant can ask for a new category. The same `off\|pilot\|on` rule as `listing_health_enabled`; false: hide the feature. | default `false` |
| `capabilities.category_suggest_enabled` | boolean | no | `CATEGORY_SUGGEST_ENABLED`: the AI category suggestion. | default `false` |
| `capabilities.column_map_ai_enabled` | boolean | no | `COLUMN_MAP_AI_ENABLED`: the AI column mapping for imports. | default `false` |
| `capabilities.image_edit_enabled` | boolean | no | `IMAGE_EDIT_ENABLED`: the AI white-background edit. | default `false` |
| `capabilities.keywords_enabled` | boolean | no | `KEYWORDS_ENABLED` (V2, v2-6): the keyword sets and their apply are on for this tenant. True only when `listing_health_enabled` is true too (keyword sets come from Listing Health scans). The same `off\|pilot\|on` rule as `listing_health_enabled`; false: hide the feature. | default `false` |
| `capabilities.listing_health_adopt_enabled` | boolean | no | `LISTING_HEALTH_ADOPT_ENABLED` (V2, v2-5): adopting an imported listing into Kuinn is on for this tenant. True only when `listing_health_enabled` is true too (adopt runs on top of Listing Health). The same `off\|pilot\|on` rule as `listing_health_enabled`; false: hide the feature. | default `false` |
| `capabilities.listing_health_enabled` | boolean | no | `LISTING_HEALTH_ENABLED` (V2): Listing Health is on for this tenant (`on`, or `pilot` with this tenant in the pilot list). False: the `/listing-health/*` routes answer 501 and nothing is scanned. | default `false` |
| `capabilities.listing_health_fixes_enabled` | boolean | no | V2: a Listing Health fix can run for this tenant: `listing_health_enabled` is true, `LISTING_HEALTH_FIXES_ENABLED` is on for this tenant (the same `off\|pilot\|on` rule) **and** the installed AI engine has the fix step, the same checks the fix routes make (`POST /listing-health/scans/{scan_id}/fix` and `POST /listing-health/fixes`). False while any is missing: those routes answer 501 (Listing Health off) or 409 `NOT_IMPLEMENTED` "Fixes are not available yet." (fixes switched off, or no fix step), so hide or disable the fix actions. | default `false` |
| `capabilities.monitoring_enabled` | boolean | no | `MONITORING_ENABLED` (V2, v2-4): listing monitoring is on for this tenant. True only when `listing_health_enabled` is true too (monitoring runs on top of Listing Health). The same `off\|pilot\|on` rule as `listing_health_enabled`; false: hide the feature. | default `false` |
| `capabilities.new_categories_enabled` | boolean | no | `NEW_CATEGORIES_ENABLED` (V2, v2-7): the new categories are offered to this tenant. The same `off\|pilot\|on` rule as `listing_health_enabled`; false: hide the feature. | default `false` |
| `capabilities.photo_qa_enabled` | boolean | no | `PHOTO_QA_ENABLED`: the photo QA warnings. | default `false` |
| `capabilities.sheet_photos_enabled` | boolean | no | `SHEET_PHOTOS_ENABLED` (G2): a bulk import downloads the `main_image` and `additional_images` links as product photos. False: links are kept, not downloaded. | default `false` |
| `capabilities.size_chart_read_enabled` | boolean | no | `SIZE_CHART_READ_ENABLED`: the size-chart read. | default `false` |
| `capabilities.tenant_create_enabled` | boolean | no | `TENANT_CREATE_ENABLED`: an owner can add another brand (ADR-0032). | default `false` |
| `glossary` | map of string to string | no |  |  |
| `guidelines` | array of string | no |  |  |
| `id` | string (uuid) | yes |  |  |
| `name` | string | yes |  | min length 1 |
| `owner_self_approval` | boolean | no | ADR-0031: owners may approve listings they generated or edited (off by default). Reviewers never approve their own work, and operators and admins never approve. Every self-approval is recorded in the listing history. | default `false` |
| `slug` | string | yes |  | pattern `^[a-z0-9][a-z0-9-]{1,39}$` |
| `status` | string (enum) | yes |  | one of: `trial`, `active`, `suspended`, `offboarded` |
| `tone` | string or null | no |  |  |
| `trial_ends_at` | string (date-time) or null | no | When the trial ends, while the brand is on trial; else null. |  |

200 example:

```json
{
  "glossary": {
    "kurta outfit": "kurta set"
  },
  "guidelines": [
    "Never claim 'best'.",
    "Name the fabric first."
  ],
  "id": "0b1c2d3e-0000-4000-8000-000000000001",
  "name": "Fabrica",
  "slug": "fabrica",
  "status": "active",
  "tone": "Warm, plain and factual."
}
```

[Back to the summary](#all-operations)

## Members

The people in the tenant and their roles. Only owners and admins manage the team.

| Operation | Purpose |
|---|---|
| [`GET /api/v1/members`](#get-apiv1members) | List the tenant's members |
| [`PATCH /api/v1/members/{user_id}`](#patch-apiv1membersuser_id) | Change a member's role or active flag (only an owner grants or removes owner) |
| [`POST /api/v1/members/{user_id}/password-reset`](#post-apiv1membersuser_idpassword-reset) | A copied password reset link for a member (24 hours, once; sole-tenant members with an authenticator under MFA_ENFORCEMENT=all) |

### GET /api/v1/members

**List the tenant's members.**

The tenant's members, active or not, oldest membership first.

| | |
|---|---|
| Operation id | `members_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `team:manage`: owner, admin |
| Idempotent | yes (read-only) |
| Success | 200 `MemberPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/members" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `MemberPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of MemberOut | yes |  |  |
| `data[].display_name` | string or null | no |  |  |
| `data[].email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `data[].is_active` | boolean | yes |  |  |
| `data[].role` | string (enum) | yes |  | one of: `owner`, `operator`, `reviewer`, `admin` |
| `data[].user_id` | string (uuid) | yes |  |  |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "display_name": "Asha",
      "email": "owner@fabrica.example",
      "is_active": true,
      "role": "owner",
      "user_id": "0b1c2d3e-0000-4000-8000-000000000002"
    },
    {
      "display_name": "Ravi",
      "email": "ravi@fabrica.example",
      "is_active": true,
      "role": "reviewer",
      "user_id": "0b1c2d3e-0000-4000-8000-000000000003"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### PATCH /api/v1/members/{user_id}

**Change a member's role or active flag (only an owner grants or removes owner).**

Change one member's role or active flag. A member of another tenant is 404; an admin touching an owner, or granting owner, is 403; leaving no active owner is 409 LAST_OWNER_REQUIRED. Deactivating revokes that member's refresh tokens.

| | |
|---|---|
| Operation id | `members_patch` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `team:manage`: owner, admin |
| Idempotent | yes (a repeat sets the same values again) |
| Success | 200 `MemberOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `user_id` | path | string (uuid) | yes |  |  |

#### Request body

Content type `application/json`, required. Schema: `MemberPatch`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `is_active` | boolean or null | no |  |  |
| `role` | string (enum) or null | no |  | one of: `owner`, `operator`, `reviewer`, `admin` |

Example (built from the schema; values are placeholders):

```json
{
  "is_active": false,
  "role": "owner"
}
```

#### Example call

```bash
curl -X PATCH "http://localhost:8000/api/v1/members/<user_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"is_active":false,"role":"owner"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `MemberOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED`, `MFA_STEP_UP_REQUIRED`, `MFA_ENROLLMENT_REQUIRED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `LAST_OWNER_REQUIRED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `display_name` | string or null | no |  |  |
| `email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `is_active` | boolean | yes |  |  |
| `role` | string (enum) | yes |  | one of: `owner`, `operator`, `reviewer`, `admin` |
| `user_id` | string (uuid) | yes |  |  |

200 example:

```json
{
  "display_name": "Ravi",
  "email": "ravi@fabrica.example",
  "is_active": true,
  "role": "operator",
  "user_id": "0b1c2d3e-0000-4000-8000-000000000003"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/members/{user_id}/password-reset

**A copied password reset link for a member (24 hours, once; sole-tenant members with an authenticator under MFA_ENFORCEMENT=all).**

A password reset link for a member, shown once: copy it to them (24 hours, once; a new link replaces the old one). Only for a member of this brand alone, with an authenticator, while sign-in codes are required (`MFA_ENFORCEMENT=all`); anyone else, a platform admin included, is 403 "Kuinn support resets this account". Only an owner resets an owner (403); yourself is 422 (change your own password in Security). Needs a TOTP step-up.

| | |
|---|---|
| Operation id | `members_password_reset` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `team:manage`: owner, admin |
| Idempotent | no |
| Success | 201 `ResetLinkOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `user_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/members/<user_id>/password-reset" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 201 | Success. | `ResetLinkOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED`, `MFA_STEP_UP_REQUIRED`, `MFA_ENROLLMENT_REQUIRED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**201 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `expires_at` | string (date-time) | yes |  |  |
| `reset_url` | string | yes | `<dashboard>/reset-password#token=<token>`, shown once: copy it to the member. It works once, for 24 hours; a new link replaces it. |  |

201 example:

```json
{
  "expires_at": "2026-10-06T09:30:00Z",
  "reset_url": "https://kuinn.in/reset-password#token=RRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRRR"
}
```

[Back to the summary](#all-operations)

## Brand

Brand documents (style guides and similar). An upload is split into chunks and embedded in the background, so the AI can quote the brand's own words.

| Operation | Purpose |
|---|---|
| [`GET /api/v1/brand-profile`](#get-apiv1brand-profile) | The brand profile: the default manufacturer, website, description and voice |
| [`PATCH /api/v1/brand-profile`](#patch-apiv1brand-profile) | Update the brand profile (If-Match: the ETag from GET) |
| [`GET /api/v1/brand/documents`](#get-apiv1branddocuments) | List the brand documents |
| [`POST /api/v1/brand/documents`](#post-apiv1branddocuments) | Upload a brand document for chunking |
| [`DELETE /api/v1/brand/documents/{document_id}`](#delete-apiv1branddocumentsdocument_id) | Delete a brand document and deactivate its chunks |

### GET /api/v1/brand-profile

**The brand profile: the default manufacturer, website, description and voice.**

The brand profile (the default manufacturer every product inherits, the brand's website, the brand description and the brand voice), with its `ETag`. A brand that never saved one reads as the empty profile.

| | |
|---|---|
| Operation id | `brand_profile_get` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `BrandProfileOut` |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/brand-profile" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `BrandProfileOut` | `ETag` |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

Header `ETag` on 200: The current version (of the profile or the listing), a quoted UUID. Send it back as `If-Match` on the next PATCH.

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `affected_listings` | array of AffectedListingOut or null | no | PATCH only, with the grouped Inbox on, when a party default (manufacturer, marketer, packer, importer) was set or cleared: the listings with an open question on that party, checked again first, each with its redraft verdict (as `POST /inbox/groups/answer` lists them). Redraft only those with `redraft: true`. Absent otherwise. |  |
| `affected_listings[].listing_id` | string (uuid) | yes |  |  |
| `affected_listings[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `affected_listings[].open_questions` | integer or null | no | `other_questions_open` only: how many other live seller questions stand on the listing; null otherwise. | min 1 |
| `affected_listings[].product_id` | string (uuid) | yes |  |  |
| `affected_listings[].redraft` | boolean | yes | It can be written again now with `POST /listings/{listing_id}/regenerate` and these `sections` with `for_answers: true`: only when nothing blocks it and `sections` is not empty (`redraft_blocked` says why not). |  |
| `affected_listings[].redraft_blocked` | string (enum) or null | no | Why not now: `not_written` (never generated: generate it instead), `nothing_to_redraft` (the answered fact feeds no unlocked section), `busy` (being written or published now), `paused`, or `other_questions_open` (other seller questions, `open_questions` of them, still stand on the listing: redraft once every answer is in). Null when `redraft` is true. | one of: `busy`, `paused`, `other_questions_open`, `nothing_to_redraft`, `not_written` |
| `affected_listings[].sections` | array of string (enum) | no | The sections the answered fact feeds, in card order, less the ones every path of which the seller locked; empty when the fact reaches no section. | max items 5 |
| `affected_listings[].status` | string | yes |  | max length 40 |
| `brand_description` | string or null | no |  |  |
| `brand_voice` | BrandVoiceOut or null | no | Null until the seller answers "Tell Kuinn about your brand". |  |
| `brand_voice.audience` | string or null | no |  |  |
| `brand_voice.claim_limits` | array of string | no |  |  |
| `brand_voice.differentiators` | array of string | no |  |  |
| `brand_voice.example_copy` | string or null | no |  |  |
| `brand_voice.positioning` | string or null | no |  |  |
| `brand_voice.price_segment` | string (enum) or null | no |  | one of: `budget`, `mid`, `premium`, `luxury` |
| `brand_voice.words_to_avoid` | array of string | no |  |  |
| `brand_voice.words_to_use` | array of string | no |  |  |
| `default_importer` | PartyOut or null | no |  |  |
| `default_importer.address_line1` | string or null | no |  |  |
| `default_importer.address_line2` | string or null | no |  |  |
| `default_importer.city` | string or null | no |  |  |
| `default_importer.country_code` | string | no |  | default `"IN"` |
| `default_importer.gstin` | string or null | no |  |  |
| `default_importer.id` | string (uuid) | yes |  |  |
| `default_importer.inherited` | boolean | no | True when the party comes from the brand default. | default `false` |
| `default_importer.legal_name` | string or null | no |  |  |
| `default_importer.postal_code` | string or null | no |  |  |
| `default_importer.state_code` | string or null | no |  |  |
| `default_manufacturer` | PartyOut or null | no |  |  |
| `default_manufacturer.address_line1` | string or null | no |  |  |
| `default_manufacturer.address_line2` | string or null | no |  |  |
| `default_manufacturer.city` | string or null | no |  |  |
| `default_manufacturer.country_code` | string | no |  | default `"IN"` |
| `default_manufacturer.gstin` | string or null | no |  |  |
| `default_manufacturer.id` | string (uuid) | yes |  |  |
| `default_manufacturer.inherited` | boolean | no | True when the party comes from the brand default. | default `false` |
| `default_manufacturer.legal_name` | string or null | no |  |  |
| `default_manufacturer.postal_code` | string or null | no |  |  |
| `default_manufacturer.state_code` | string or null | no |  |  |
| `default_marketer` | PartyOut or null | no |  |  |
| `default_marketer.address_line1` | string or null | no |  |  |
| `default_marketer.address_line2` | string or null | no |  |  |
| `default_marketer.city` | string or null | no |  |  |
| `default_marketer.country_code` | string | no |  | default `"IN"` |
| `default_marketer.gstin` | string or null | no |  |  |
| `default_marketer.id` | string (uuid) | yes |  |  |
| `default_marketer.inherited` | boolean | no | True when the party comes from the brand default. | default `false` |
| `default_marketer.legal_name` | string or null | no |  |  |
| `default_marketer.postal_code` | string or null | no |  |  |
| `default_marketer.state_code` | string or null | no |  |  |
| `default_packer` | PartyOut or null | no |  |  |
| `default_packer.address_line1` | string or null | no |  |  |
| `default_packer.address_line2` | string or null | no |  |  |
| `default_packer.city` | string or null | no |  |  |
| `default_packer.country_code` | string | no |  | default `"IN"` |
| `default_packer.gstin` | string or null | no |  |  |
| `default_packer.id` | string (uuid) | yes |  |  |
| `default_packer.inherited` | boolean | no | True when the party comes from the brand default. | default `false` |
| `default_packer.legal_name` | string or null | no |  |  |
| `default_packer.postal_code` | string or null | no |  |  |
| `default_packer.state_code` | string or null | no |  |  |
| `updated_at` | string (date-time) or null | no |  |  |
| `website_url` | string or null | no |  |  |

200 example:

```json
{
  "brand_description": "Hand-block printed cotton wear from Jaipur.",
  "brand_voice": {
    "audience": "Women 25 to 40 who buy for daily office wear",
    "claim_limits": [
      "No organic claims"
    ],
    "differentiators": [
      "Hand-block printed",
      "Pre-washed cotton"
    ],
    "example_copy": "Soft cotton that keeps its shape wash after wash.",
    "positioning": "Everyday handloom, made to last",
    "price_segment": "mid",
    "words_to_avoid": [
      "cheap",
      "best ever"
    ],
    "words_to_use": [
      "breathable",
      "easy care"
    ]
  },
  "default_manufacturer": {
    "address_line1": "12 MG Road",
    "city": "Bengaluru",
    "country_code": "IN",
    "gstin": "29ABCDE1234F1Z5",
    "id": "0b1c2d3e-0000-4000-8000-000000000101",
    "inherited": false,
    "legal_name": "Fabindia Apparel Pvt Ltd",
    "postal_code": "560001",
    "state_code": "KA"
  },
  "updated_at": "2026-10-05T09:30:00Z",
  "website_url": "https://fabindia.example"
}
```

[Back to the summary](#all-operations)

### PATCH /api/v1/brand-profile

**Update the brand profile (If-Match: the ETag from GET).**

Set or clear the default manufacturer, marketer, packer or importer, the website, the brand description or the brand voice (owner, admin). With the grouped Inbox on, setting a party checks again the listings with an open question on it, so a question it answers closes, and a changed party default returns `affected_listings` with each listing's redraft verdict. `If-Match` is the `ETag` from GET (409 STALE_VERSION when stale); an absent field is unchanged, `null` clears. The voice shapes tone and emphasis only: product facts always win.

| | |
|---|---|
| Operation id | `brand_profile_update` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `settings:manage`: owner, admin |
| Idempotent | no (guarded by If-Match) |
| Success | 200 `BrandProfileOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `If-Match` | header | string | yes | The quoted `current_version_id` the edit is based on, e.g. "<uuid>". A stale value is 409 STALE_VERSION. | pattern `^"[0-9a-f-]{36}"$` |

#### Request body

Content type `application/json`, required. Schema: `BrandProfileIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `brand_description` | string or null | no | What the brand is, in a few lines. Absent leaves it unchanged; null clears it. | min length 1; max length 2000 |
| `brand_voice` | BrandVoice or null | no | The whole brand voice (it replaces the stored one). Absent leaves it unchanged; null, or every answer empty, clears it. |  |
| `brand_voice.audience` | string or null | no | Who buys it, in the seller's words. | min length 1; max length 300 |
| `brand_voice.claim_limits` | array of string | no | Claims the brand never makes. | max items 15 |
| `brand_voice.differentiators` | array of string | no | What makes it different. | max items 8 |
| `brand_voice.example_copy` | string or null | no | A short piece of copy the seller likes. | min length 1; max length 1500 |
| `brand_voice.positioning` | string or null | no | How the brand wants to be seen. | min length 1; max length 500 |
| `brand_voice.price_segment` | string (enum) or null | no | Where the price sits. | one of: `budget`, `mid`, `premium`, `luxury` |
| `brand_voice.words_to_avoid` | array of string | no | Words the copy must not use. | max items 30 |
| `brand_voice.words_to_use` | array of string | no | Words the copy should use. | max items 30 |
| `default_importer` | PartyIn or null | no | The brand's importer for every product without its own. Absent leaves it unchanged; null clears it. |  |
| `default_importer.address_line1` | string | yes |  | min length 1; max length 300 |
| `default_importer.address_line2` | string or null | no |  | min length 1; max length 300 |
| `default_importer.city` | string | yes |  | min length 1; max length 100 |
| `default_importer.country_code` | const "IN" | no |  | default `"IN"` |
| `default_importer.email` | string or null | no |  | max length 254; pattern `^[^@\s]+@[^@\s]+$` |
| `default_importer.gstin` | string or null | no |  | pattern `^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$` |
| `default_importer.legal_name` | string | yes |  | min length 1; max length 300 |
| `default_importer.phone` | string or null | no |  | pattern `^[+]?[0-9][0-9 -]{5,19}$` |
| `default_importer.postal_code` | string | yes | Indian PIN code. | pattern `^[1-9][0-9]{5}$` |
| `default_importer.state_code` | string | yes | ISO 3166-2:IN code without the `IN-` prefix (36 codes in use since 2020). | pattern `^[A-Z]{2}$` |
| `default_manufacturer` | PartyIn or null | no | Absent leaves it unchanged; null clears it. |  |
| `default_manufacturer.address_line1` | string | yes |  | min length 1; max length 300 |
| `default_manufacturer.address_line2` | string or null | no |  | min length 1; max length 300 |
| `default_manufacturer.city` | string | yes |  | min length 1; max length 100 |
| `default_manufacturer.country_code` | const "IN" | no |  | default `"IN"` |
| `default_manufacturer.email` | string or null | no |  | max length 254; pattern `^[^@\s]+@[^@\s]+$` |
| `default_manufacturer.gstin` | string or null | no |  | pattern `^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$` |
| `default_manufacturer.legal_name` | string | yes |  | min length 1; max length 300 |
| `default_manufacturer.phone` | string or null | no |  | pattern `^[+]?[0-9][0-9 -]{5,19}$` |
| `default_manufacturer.postal_code` | string | yes | Indian PIN code. | pattern `^[1-9][0-9]{5}$` |
| `default_manufacturer.state_code` | string | yes | ISO 3166-2:IN code without the `IN-` prefix (36 codes in use since 2020). | pattern `^[A-Z]{2}$` |
| `default_marketer` | PartyIn or null | no | The brand's marketer for every product without its own. Absent leaves it unchanged; null clears it. |  |
| `default_marketer.address_line1` | string | yes |  | min length 1; max length 300 |
| `default_marketer.address_line2` | string or null | no |  | min length 1; max length 300 |
| `default_marketer.city` | string | yes |  | min length 1; max length 100 |
| `default_marketer.country_code` | const "IN" | no |  | default `"IN"` |
| `default_marketer.email` | string or null | no |  | max length 254; pattern `^[^@\s]+@[^@\s]+$` |
| `default_marketer.gstin` | string or null | no |  | pattern `^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$` |
| `default_marketer.legal_name` | string | yes |  | min length 1; max length 300 |
| `default_marketer.phone` | string or null | no |  | pattern `^[+]?[0-9][0-9 -]{5,19}$` |
| `default_marketer.postal_code` | string | yes | Indian PIN code. | pattern `^[1-9][0-9]{5}$` |
| `default_marketer.state_code` | string | yes | ISO 3166-2:IN code without the `IN-` prefix (36 codes in use since 2020). | pattern `^[A-Z]{2}$` |
| `default_packer` | PartyIn or null | no | The brand's packer for every product without its own. Absent leaves it unchanged; null clears it. |  |
| `default_packer.address_line1` | string | yes |  | min length 1; max length 300 |
| `default_packer.address_line2` | string or null | no |  | min length 1; max length 300 |
| `default_packer.city` | string | yes |  | min length 1; max length 100 |
| `default_packer.country_code` | const "IN" | no |  | default `"IN"` |
| `default_packer.email` | string or null | no |  | max length 254; pattern `^[^@\s]+@[^@\s]+$` |
| `default_packer.gstin` | string or null | no |  | pattern `^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$` |
| `default_packer.legal_name` | string | yes |  | min length 1; max length 300 |
| `default_packer.phone` | string or null | no |  | pattern `^[+]?[0-9][0-9 -]{5,19}$` |
| `default_packer.postal_code` | string | yes | Indian PIN code. | pattern `^[1-9][0-9]{5}$` |
| `default_packer.state_code` | string | yes | ISO 3166-2:IN code without the `IN-` prefix (36 codes in use since 2020). | pattern `^[A-Z]{2}$` |
| `website_url` | string or null | no | Optional. Absent leaves it unchanged; null clears it. Never sent to a model. | max length 2000; pattern `^https?://[^\s/?#\x00-\x1f\x7f]+\.[^\s\x00-\x1f\x7f]+$` |

Example (built from the schema; values are placeholders):

```json
{
  "brand_description": "string",
  "brand_voice": {
    "audience": "string",
    "claim_limits": [
      "string"
    ],
    "differentiators": [
      "string"
    ],
    "example_copy": "string",
    "positioning": "string",
    "price_segment": "budget",
    "words_to_avoid": [
      "string"
    ],
    "words_to_use": [
      "string"
    ]
  },
  "default_importer": {
    "address_line1": "string",
    "address_line2": "string",
    "city": "string",
    "country_code": "IN",
    "email": "user@example.com",
    "gstin": "string",
    "legal_name": "string",
    "phone": "string",
    "postal_code": "string",
    "state_code": "string"
  },
  "default_manufacturer": {
    "address_line1": "string",
    "address_line2": "string",
    "city": "string",
    "country_code": "IN",
    "email": "user@example.com",
    "gstin": "string",
    "legal_name": "string",
    "phone": "string",
    "postal_code": "string",
    "state_code": "string"
  },
  "default_marketer": {
    "address_line1": "string",
    "address_line2": "string",
    "city": "string",
    "country_code": "IN",
    "email": "user@example.com",
    "gstin": "string",
    "legal_name": "string",
    "phone": "string",
    "postal_code": "string",
    "state_code": "string"
  },
  "default_packer": {
    "address_line1": "string",
    "address_line2": "string",
    "city": "string",
    "country_code": "IN",
    "email": "user@example.com",
    "gstin": "string",
    "legal_name": "string",
    "phone": "string",
    "postal_code": "string",
    "state_code": "string"
  },
  "website_url": "string"
}
```

#### Example call

```bash
curl -X PATCH "http://localhost:8000/api/v1/brand-profile" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H 'If-Match: "<ETAG>"' \
  -H "Content-Type: application/json" \
  -d '{"brand_description":"string","brand_voice":{"audience":"string","claim_limits":["string"],"differentiators":["string"],"example_copy":"string","positioning":"string","price_segment":"budget","words_to_avoid":["string"],"words_to_use":["string"]},"default_importer":{"address_line1":"string","address_line2":"string","city":"string","country_code":"IN","email":"user@example.com","gstin":"string","legal_name":"string","phone":"string","postal_code":"string","state_code":"string"},"default_manufacturer":{"address_line1":"string","address_line2":"string","city":"string","country_code":"IN","email":"user@example.com","gstin":"string","legal_name":"string","phone":"string","postal_code":"string","state_code":"string"},"default_marketer":{"address_line1":"string","address_line2":"string","city":"string","country_code":"IN","email":"user@example.com","gstin":"string","legal_name":"string","phone":"string","postal_code":"string","state_code":"string"},"default_packer":{"address_line1":"string","address_line2":"string","city":"string","country_code":"IN","email":"user@example.com","gstin":"string","legal_name":"string","phone":"string","postal_code":"string","state_code":"string"},"website_url":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `BrandProfileOut` | `ETag` |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `STALE_VERSION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

Header `ETag` on 200: The current version (of the profile or the listing), a quoted UUID. Send it back as `If-Match` on the next PATCH.

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `affected_listings` | array of AffectedListingOut or null | no | PATCH only, with the grouped Inbox on, when a party default (manufacturer, marketer, packer, importer) was set or cleared: the listings with an open question on that party, checked again first, each with its redraft verdict (as `POST /inbox/groups/answer` lists them). Redraft only those with `redraft: true`. Absent otherwise. |  |
| `affected_listings[].listing_id` | string (uuid) | yes |  |  |
| `affected_listings[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `affected_listings[].open_questions` | integer or null | no | `other_questions_open` only: how many other live seller questions stand on the listing; null otherwise. | min 1 |
| `affected_listings[].product_id` | string (uuid) | yes |  |  |
| `affected_listings[].redraft` | boolean | yes | It can be written again now with `POST /listings/{listing_id}/regenerate` and these `sections` with `for_answers: true`: only when nothing blocks it and `sections` is not empty (`redraft_blocked` says why not). |  |
| `affected_listings[].redraft_blocked` | string (enum) or null | no | Why not now: `not_written` (never generated: generate it instead), `nothing_to_redraft` (the answered fact feeds no unlocked section), `busy` (being written or published now), `paused`, or `other_questions_open` (other seller questions, `open_questions` of them, still stand on the listing: redraft once every answer is in). Null when `redraft` is true. | one of: `busy`, `paused`, `other_questions_open`, `nothing_to_redraft`, `not_written` |
| `affected_listings[].sections` | array of string (enum) | no | The sections the answered fact feeds, in card order, less the ones every path of which the seller locked; empty when the fact reaches no section. | max items 5 |
| `affected_listings[].status` | string | yes |  | max length 40 |
| `brand_description` | string or null | no |  |  |
| `brand_voice` | BrandVoiceOut or null | no | Null until the seller answers "Tell Kuinn about your brand". |  |
| `brand_voice.audience` | string or null | no |  |  |
| `brand_voice.claim_limits` | array of string | no |  |  |
| `brand_voice.differentiators` | array of string | no |  |  |
| `brand_voice.example_copy` | string or null | no |  |  |
| `brand_voice.positioning` | string or null | no |  |  |
| `brand_voice.price_segment` | string (enum) or null | no |  | one of: `budget`, `mid`, `premium`, `luxury` |
| `brand_voice.words_to_avoid` | array of string | no |  |  |
| `brand_voice.words_to_use` | array of string | no |  |  |
| `default_importer` | PartyOut or null | no |  |  |
| `default_importer.address_line1` | string or null | no |  |  |
| `default_importer.address_line2` | string or null | no |  |  |
| `default_importer.city` | string or null | no |  |  |
| `default_importer.country_code` | string | no |  | default `"IN"` |
| `default_importer.gstin` | string or null | no |  |  |
| `default_importer.id` | string (uuid) | yes |  |  |
| `default_importer.inherited` | boolean | no | True when the party comes from the brand default. | default `false` |
| `default_importer.legal_name` | string or null | no |  |  |
| `default_importer.postal_code` | string or null | no |  |  |
| `default_importer.state_code` | string or null | no |  |  |
| `default_manufacturer` | PartyOut or null | no |  |  |
| `default_manufacturer.address_line1` | string or null | no |  |  |
| `default_manufacturer.address_line2` | string or null | no |  |  |
| `default_manufacturer.city` | string or null | no |  |  |
| `default_manufacturer.country_code` | string | no |  | default `"IN"` |
| `default_manufacturer.gstin` | string or null | no |  |  |
| `default_manufacturer.id` | string (uuid) | yes |  |  |
| `default_manufacturer.inherited` | boolean | no | True when the party comes from the brand default. | default `false` |
| `default_manufacturer.legal_name` | string or null | no |  |  |
| `default_manufacturer.postal_code` | string or null | no |  |  |
| `default_manufacturer.state_code` | string or null | no |  |  |
| `default_marketer` | PartyOut or null | no |  |  |
| `default_marketer.address_line1` | string or null | no |  |  |
| `default_marketer.address_line2` | string or null | no |  |  |
| `default_marketer.city` | string or null | no |  |  |
| `default_marketer.country_code` | string | no |  | default `"IN"` |
| `default_marketer.gstin` | string or null | no |  |  |
| `default_marketer.id` | string (uuid) | yes |  |  |
| `default_marketer.inherited` | boolean | no | True when the party comes from the brand default. | default `false` |
| `default_marketer.legal_name` | string or null | no |  |  |
| `default_marketer.postal_code` | string or null | no |  |  |
| `default_marketer.state_code` | string or null | no |  |  |
| `default_packer` | PartyOut or null | no |  |  |
| `default_packer.address_line1` | string or null | no |  |  |
| `default_packer.address_line2` | string or null | no |  |  |
| `default_packer.city` | string or null | no |  |  |
| `default_packer.country_code` | string | no |  | default `"IN"` |
| `default_packer.gstin` | string or null | no |  |  |
| `default_packer.id` | string (uuid) | yes |  |  |
| `default_packer.inherited` | boolean | no | True when the party comes from the brand default. | default `false` |
| `default_packer.legal_name` | string or null | no |  |  |
| `default_packer.postal_code` | string or null | no |  |  |
| `default_packer.state_code` | string or null | no |  |  |
| `updated_at` | string (date-time) or null | no |  |  |
| `website_url` | string or null | no |  |  |

200 example:

```json
{
  "affected_listings": [
    {
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "marketplace": "amazon",
      "product_id": "0b1c2d3e-0000-4000-8000-000000000102",
      "redraft": true,
      "sections": [
        "attributes"
      ],
      "status": "blocked"
    },
    {
      "listing_id": "0b1c2d3e-0000-4000-8000-000000001202",
      "marketplace": "amazon",
      "product_id": "0b1c2d3e-0000-4000-8000-000000000103",
      "redraft": false,
      "redraft_blocked": "not_written",
      "sections": [
        "attributes"
      ],
      "status": "created"
    }
  ],
  "brand_description": "Hand-block printed cotton wear from Jaipur.",
  "brand_voice": {
    "audience": "Women 25 to 40 who buy for daily office wear",
    "claim_limits": [
      "No organic claims"
    ],
    "differentiators": [
      "Hand-block printed",
      "Pre-washed cotton"
    ],
    "example_copy": "Soft cotton that keeps its shape wash after wash.",
    "positioning": "Everyday handloom, made to last",
    "price_segment": "mid",
    "words_to_avoid": [
      "cheap",
      "best ever"
    ],
    "words_to_use": [
      "breathable",
      "easy care"
    ]
  },
  "default_manufacturer": {
    "address_line1": "12 MG Road",
    "city": "Bengaluru",
    "country_code": "IN",
    "gstin": "29ABCDE1234F1Z5",
    "id": "0b1c2d3e-0000-4000-8000-000000000101",
    "inherited": false,
    "legal_name": "Fabindia Apparel Pvt Ltd",
    "postal_code": "560001",
    "state_code": "KA"
  },
  "updated_at": "2026-10-05T09:30:00Z",
  "website_url": "https://fabindia.example"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/brand/documents

**List the brand documents.**

The tenant's live brand documents, newest first; a `failed` one carries its `error`.

| | |
|---|---|
| Operation id | `brand_documents_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `BrandDocumentPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/brand/documents" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `BrandDocumentPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of BrandDocumentOut | yes |  |  |
| `data[].chunk_count` | integer | yes |  |  |
| `data[].created_at` | string (date-time) | yes |  |  |
| `data[].error` | ErrorReport or null | no | Fields: see [ErrorReport](#errorreport). |  |
| `data[].filename` | string | yes |  | min length 1 |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].status` | string (enum) | yes |  | one of: `uploaded`, `processing`, `ready`, `failed` |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "chunk_count": 42,
      "created_at": "2026-10-05T09:30:00Z",
      "filename": "brand-voice.md",
      "id": "0b1c2d3e-0000-4000-8000-000000000901",
      "status": "ready"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### POST /api/v1/brand/documents

**Upload a brand document for chunking.**

Upload a brand document (`.txt` or `.md`, UTF-8); a job chunks and embeds it. The same bytes again (under any key) answer the first upload's job.

| | |
|---|---|
| Operation id | `brand_documents_upload` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `settings:manage`: owner, admin |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `JobAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `multipart/form-data`, required. Schema: `Body_brand_documents_upload`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `file` | binary file | yes | The brand document (multipart, 10 MiB cap). | content type `application/octet-stream` |
| `type` | string (enum) | no | The chunk type of every unit in the file (default `tone_rule`). | one of: `tone_rule`, `glossary`, `compliance`; default `"tone_rule"` |

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/brand/documents" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -F "file=@./<PATH_TO_FILE>" \
  -F "type=tone_rule"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `JobAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `estimated_duration_seconds` | integer | no |  | min 0; default `30` |
| `job_id` | string (uuid) | yes |  |  |
| `listing_id` | string (uuid) or null | no |  |  |
| `poll_url` | string | yes |  | min length 1 |
| `status` | JobState (enum) | no |  | one of: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled`, `dead_letter`; default `"queued"` |
| `waiting_for_slot` | boolean | no | True while a `queued` generation waits for a free slot: its brand already has the most generations on the queue (GENERATION_LIVE_JOBS_PER_TENANT). It starts on its own, oldest first, as the brand's earlier ones finish; nothing to retry. | default `false` |

202 example:

```json
{
  "estimated_duration_seconds": 30,
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301",
  "status": "queued",
  "waiting_for_slot": false
}
```

[Back to the summary](#all-operations)

### DELETE /api/v1/brand/documents/{document_id}

**Delete a brand document and deactivate its chunks.**

Delete a brand document; its chunks stop being used at once. Another tenant's document, an unknown id and an already deleted one are the same 404.

| | |
|---|---|
| Operation id | `brand_documents_delete` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `settings:manage`: owner, admin |
| Idempotent | yes (a repeat is 404) |
| Success | 204 (no body) |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `document_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X DELETE "http://localhost:8000/api/v1/brand/documents/<document_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 204 | Done; no body. |  |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

[Back to the summary](#all-operations)

## Products

Products hold the seller's facts, marketplace-neutral. Create one at a time, or import a CSV in bulk (a background job).

| Operation | Purpose |
|---|---|
| [`GET /api/v1/products`](#get-apiv1products) | List products |
| [`POST /api/v1/products`](#post-apiv1products) | Create one product |
| [`POST /api/v1/products/bulk`](#post-apiv1productsbulk) | Import products from a CSV file |
| [`POST /api/v1/products/bulk-delete`](#post-apiv1productsbulk-delete) | Delete up to 100 products, each answered on its own |
| [`GET /api/v1/products/{product_id}`](#get-apiv1productsproduct_id) | Read one product |
| [`PATCH /api/v1/products/{product_id}`](#patch-apiv1productsproduct_id) | Edit a product (If-Match: the ETag from GET) |
| [`DELETE /api/v1/products/{product_id}`](#delete-apiv1productsproduct_id) | Delete a product and its sizes: open questions close, queued work stops, its listings are archived (409 when a listing was sent to a marketplace) |
| [`POST /api/v1/products/{product_id}/archive`](#post-apiv1productsproduct_idarchive) | Archive a product and its sizes without deleting it: it leaves the list, its listings are archived (409 when a listing was sent to a marketplace) |
| [`POST /api/v1/products/{product_id}/category-suggestion`](#post-apiv1productsproduct_idcategory-suggestion) | Suggest a category for the seller to confirm |
| [`POST /api/v1/products/{product_id}/recategorize`](#post-apiv1productsproduct_idrecategorize) | Change the category of a product that has listings; its unpublished listings take the new category and wait for a regenerate (409 when any listing was published) |
| [`POST /api/v1/products/{product_id}/size-chart-read`](#post-apiv1productsproduct_idsize-chart-read) | Read the size-chart photo into a suggestion |
| [`POST /api/v1/products/{product_id}/size-run`](#post-apiv1productsproduct_idsize-run) | Make the size variants from the saved size chart |
| [`POST /api/v1/products/{product_id}/unarchive`](#post-apiv1productsproduct_idunarchive) | Bring an archived product and its listings back |
| [`GET /api/v1/skus/availability`](#get-apiv1skusavailability) | Whether a SKU is free in this brand |
| [`POST /api/v1/skus/availability-check`](#post-apiv1skusavailability-check) | Which of many SKUs are already used in this brand |
| [`POST /api/v1/skus/suggestion`](#post-apiv1skussuggestion) | Make a new SKU for this brand |

### GET /api/v1/products

**List products.**

List the brand's products, newest first, optionally only those owning a listing in a Home bucket or on a marketplace. Archived products are left out unless `archived=true`.

| | |
|---|---|
| Operation id | `products_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `ProductPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `archived` | query | boolean | no | true: only the archived products (`POST /products/{product_id}/archive`). Default false: archived products are left out. | default `false` |
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |
| `listing` | query | string (enum) or null | no | Only products owning a listing in this Home bucket (`HomeSummaryOut.listings`, the same definition; with `marketplace`, a listing on that marketplace), so the list a Home count opens is filtered on the server. `any_live` is live or partly live. | one of: `live`, `partly_live`, `any_live`, `in_progress`, `problem`, `ready_to_approve`, `ready_to_publish`, `draft`, `inactive` |
| `marketplace` | query | Marketplace (enum) or null | no | Only products owning a listing on this marketplace. | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/products" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ProductPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of ProductOut | yes |  |  |
| `data[].archived_at` | string (date-time) or null | no | When the product was archived (`POST /products/{product_id}/archive`), else null. An archived product is out of `GET /products` (`?archived=true` lists them), its listings are archived and generate answers 409 LISTING_ARCHIVED until it is unarchived. |  |
| `data[].attributes` | map of string to boolean or integer or number or string | no |  |  |
| `data[].brand_name` | string or null | no | SI8: on single reads the effective brand (own, style, else the brand default); on lists the product's own value. |  |
| `data[].brand_name_inherited` | boolean | no | SI8: true when neither the product nor its style holds a brand and the brand default supplied it. Meaningful on single reads only (false on lists). | default `false` |
| `data[].category` | string or null | yes | SI14: null until the seller sets a category. | pattern `^[a-z0-9_]{2,64}$` |
| `data[].category_suggest_enabled` | boolean | no | SI14: whether `POST /products/{product_id}/category-suggestion` can classify the product; while false it answers `unavailable` (hide the button). False on lists. | default `false` |
| `data[].colourways` | array of ColourwayOut | no |  |  |
| `data[].colourways[].colour` | string | yes |  |  |
| `data[].colourways[].colour_sku` | string or null | no |  |  |
| `data[].colourways[].id` | string (uuid) | yes |  |  |
| `data[].country_of_origin` | string or null | no | SI12: own, else the style's, else the brand default on single reads; own on lists. |  |
| `data[].created_at` | string (date-time) | yes |  |  |
| `data[].currency` | string or null | no |  |  |
| `data[].fiber_composition` | array of FibreOut or null | no |  |  |
| `data[].fiber_composition[].fibre` | string | yes |  |  |
| `data[].fiber_composition[].percent` | number | yes |  |  |
| `data[].field_sources` | map of string to FieldSourceOut | no | SI12: per dictionary key, where the value came from; `{}` on lists. |  |
| `data[].gender` | string (enum) or null | no | SI8: the audience; own or the style's on single reads, own on lists. | one of: `women`, `men`, `unisex`, `girls`, `boys`, `baby` |
| `data[].hsn_code` | string or null | no | SI12: own, else the style's on single reads; own on lists. |  |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].identifier_exemption` | boolean | no | SI5: GTIN-exempt. On a style, true only when every live variant is exempt. | default `false` |
| `data[].image_details` | array of ProductImageOut | no |  |  |
| `data[].image_details[].colourway_id` | string (uuid) or null | no |  |  |
| `data[].image_details[].compliance_status` | string (enum) | yes |  | one of: `pending`, `passed`, `failed` |
| `data[].image_details[].fix_unavailable` | string (enum) or null | no | Why a main photo whose checks failed offers no fix: `ai_off` (the white background needs the AI edit, switched off on this server), `not_fixable` (a failed check no candidate can fix: re-export or upload the photo again). Null when `fixes` is not empty, nothing failed or the photo is not the main one. | one of: `ai_off`, `not_fixable` |
| `data[].image_details[].fixes` | array of string (enum) | no |  |  |
| `data[].image_details[].image_id` | string (uuid) | yes |  |  |
| `data[].image_details[].origin` | string (enum) | no |  | one of: `seller`, `generated`, `rendered`; default `"seller"` |
| `data[].image_details[].parent_image_id` | string (uuid) or null | no |  |  |
| `data[].image_details[].photo_match` | PhotoMatchOut or null | no | V1.1: does the photo show this product in its colour; null when it is not checked (the check is off, or the photo is not a product photo that passed its checks). |  |
| `data[].image_details[].photo_match.checked_at` | string (date-time) or null | no |  |  |
| `data[].image_details[].photo_match.colour` | string or null | no | The colour checked; null for a photo every colour shares. |  |
| `data[].image_details[].photo_match.colour_match` | number or null | no |  | min 0; max 1 |
| `data[].image_details[].photo_match.kept` | boolean | no | The seller kept this photo after the question. | default `false` |
| `data[].image_details[].photo_match.kept_at` | string (date-time) or null | no |  |  |
| `data[].image_details[].photo_match.kept_by_user_id` | string (uuid) or null | no |  |  |
| `data[].image_details[].photo_match.product_match` | number or null | no |  | min 0; max 1 |
| `data[].image_details[].photo_match.question` | string or null | no | The seller's question on a `mismatch` or `unsure` photo. |  |
| `data[].image_details[].photo_match.reason` | string or null | no |  |  |
| `data[].image_details[].photo_match.seen_colour` | string or null | no | The colour the check saw. |  |
| `data[].image_details[].photo_match.status` | string (enum) | yes |  | one of: `checking`, `match`, `mismatch`, `unsure`, `failed` |
| `data[].image_details[].position` | integer | yes |  |  |
| `data[].image_details[].role` | string (enum) or null | no | SI12: Back or Close-up. | one of: `back`, `close_up` |
| `data[].image_details[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `data[].image_details[].status` | string | yes |  |  |
| `data[].image_details[].view_expires_at` | string (date-time) or null | no | When to fetch a fresh `view_url`; null with it. |  |
| `data[].image_details[].view_url` | string or null | no | A signed GET of the photo's server-made copy (long side at most 1024 px, no metadata), valid about 10 minutes; null until the photo has been checked. A bearer link: never log or store it. Read the product again before `view_expires_at`. |  |
| `data[].images` | array of string | no |  |  |
| `data[].item` | ItemSizeOut or null | no | Client item 15: the product itself, beside the packed box; own, else the style's on single reads. |  |
| `data[].item.breadth_cm` | number or string or null | no |  |  |
| `data[].item.height_cm` | number or string or null | no |  |  |
| `data[].item.length_cm` | number or string or null | no |  |  |
| `data[].item.weight_g` | integer or null | no |  |  |
| `data[].manufacturer` | PartyOut or null | no | The effective manufacturer (own, style or brand default); null on lists. |  |
| `data[].manufacturer.address_line1` | string or null | no |  |  |
| `data[].manufacturer.address_line2` | string or null | no |  |  |
| `data[].manufacturer.city` | string or null | no |  |  |
| `data[].manufacturer.country_code` | string | no |  | default `"IN"` |
| `data[].manufacturer.gstin` | string or null | no |  |  |
| `data[].manufacturer.id` | string (uuid) | yes |  |  |
| `data[].manufacturer.inherited` | boolean | no | True when the party comes from the brand default. | default `false` |
| `data[].manufacturer.legal_name` | string or null | no |  |  |
| `data[].manufacturer.postal_code` | string or null | no |  |  |
| `data[].manufacturer.state_code` | string or null | no |  |  |
| `data[].mrp` | string or null | no |  |  |
| `data[].package` | PackageOut or null | no | SI12: own, else the style's on single reads; own on lists. |  |
| `data[].package.breadth_cm` | number or string or null | no |  |  |
| `data[].package.height_cm` | number or string or null | no |  |  |
| `data[].package.length_cm` | number or string or null | no |  |  |
| `data[].package.weight_g` | integer or null | no |  |  |
| `data[].package_warnings` | map of string to string | no | Client item 15: the packed box looks unusual for the category (a likely unit slip named when there is one). Never blocks; a box past the category's hard limit is refused with 422 instead. |  |
| `data[].parent_product_id` | string (uuid) or null | no |  |  |
| `data[].photo_facts` | array of PhotoFactOut | no |  |  |
| `data[].photo_facts[].confidence` | number | yes |  |  |
| `data[].photo_facts[].confirmed` | boolean | yes |  |  |
| `data[].photo_facts[].confirmed_at` | string (date-time) or null | no |  |  |
| `data[].photo_facts[].image_id` | string (uuid) | yes |  |  |
| `data[].photo_facts[].key` | string | yes |  |  |
| `data[].photo_facts[].value` | boolean or integer or number or string | yes |  |  |
| `data[].photo_links` | array of PhotoLinkResult | no | G2: the photo links a spreadsheet import named for this product (a style's colour links included, `colourway_id` set) and what became of each; product detail only, empty on lists. Links the seller dismissed are left out. |  |
| `data[].photo_links[].colourway_id` | string (uuid) or null | no | The colour the photo belongs to on a style split by colour. |  |
| `data[].photo_links[].column` | string (enum) | yes |  | one of: `main_image`, `additional_images` |
| `data[].photo_links[].http_status` | integer or null | no |  | min 100; max 599 |
| `data[].photo_links[].image_id` | string (uuid) or null | no |  |  |
| `data[].photo_links[].link_id` | string (uuid) | yes |  |  |
| `data[].photo_links[].message` | string or null | no | The seller sentence for a failed or skipped link (prefix it with Photo N). |  |
| `data[].photo_links[].position` | integer | yes | Which link of the row this is (1 = the first link), for 'Photo N'. | min 1; max 9 |
| `data[].photo_links[].problem` | string (enum) or null | no |  | one of: `not_found`, `not_public`, `not_image`, `unsupported_type`, `too_large`, `too_many_pixels`, `corrupt`, `timeout`, `unreachable`, `blocked_address`, `too_many_redirects`, `server_error`, ... (16 values) |
| `data[].photo_links[].retryable` | boolean | no | A retry (`POST .../photo-links/retry`) would download this link again. | default `false` |
| `data[].photo_links[].status` | string (enum) | yes | `queued` waits to download; `downloading`; `saved` became a product photo (`image_id`, `view`); `failed` could not be used (`problem`, `message`); `skipped` was not downloaded (`problem`: the per-file cap, a photo the seller removed, or a deleted product). | one of: `queued`, `downloading`, `saved`, `failed`, `skipped` |
| `data[].photo_links[].view` | string (enum) or null | no | The view the saved photo holds now (`extra` for a plain additional photo); null until saved, and when the saved photo was removed. | one of: `front`, `back`, `close_up`, `lifestyle`, `size_chart`, `packaging_label`, `extra` |
| `data[].photo_links_pending` | boolean | no | G2: a link is still waiting or downloading (product detail only); poll the product until it is false. Generate is not blocked: it uses the photos present. | default `false` |
| `data[].photo_read` | PhotoReadOut or null | no | The newest photo read; product detail only, null on lists. |  |
| `data[].photo_read.asked` | integer | yes |  | min 0; max 16 |
| `data[].photo_read.at` | string (date-time) | yes |  |  |
| `data[].photo_read.status` | string (enum) | yes |  | one of: `read`, `unchanged`, `failed`, `not_read` |
| `data[].photo_read.written` | integer | yes |  | min 0; max 16 |
| `data[].photo_reading` | boolean | no | V1.1: a photo read on upload is queued or running (product detail only); poll the product until it is false, then `photo_read` and `photo_facts` show the result. | default `false` |
| `data[].photo_views` | array of PhotoViewOut | no | Feedback 7: the photo checklist for the product's category, with what is present; single reads only. Empty on lists and while the checklist is switched off. |  |
| `data[].photo_views[].amazon` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `data[].photo_views[].flipkart` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `data[].photo_views[].image_ids` | array of string (uuid) | no |  |  |
| `data[].photo_views[].label` | string | yes |  |  |
| `data[].photo_views[].requirement` | string (enum) | yes |  | one of: `required`, `recommended`, `optional` |
| `data[].photo_views[].role` | string (enum) or null | no |  | one of: `back`, `close_up` |
| `data[].photo_views[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `data[].photo_views[].status` | string (enum) | yes |  | one of: `present`, `missing`, `invalid` |
| `data[].photo_views[].view` | string (enum) | yes |  | one of: `front`, `back`, `close_up`, `size_chart`, `lifestyle`, `packaging_label` |
| `data[].photo_views[].why` | string | yes | One plain line on why the view helps. |  |
| `data[].product_identifier` | ProductIdentifierOut or null | no | SI5: the barcode (always null on a style). |  |
| `data[].product_identifier.type` | string (enum) | yes |  | one of: `gtin`, `ean`, `upc` |
| `data[].product_identifier.value` | string | yes |  |  |
| `data[].selling_price` | string or null | no |  |  |
| `data[].size_chart` | SizeChart or null | no | A saved size chart. The seller always sends the unit: a read never supplies it, and a read whose unit is `unknown` must be given `cm` or `in` first (else 422 `VALIDATION_FAILED` at `size_chart.unit`). |  |
| `data[].size_chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `data[].size_chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `data[].size_chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `data[].size_chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `data[].size_chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `data[].size_chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `data[].size_chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `data[].size_chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `data[].size_chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `data[].size_chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `data[].size_chart.unit` | string (enum) | yes | Required: `cm` or `in`, chosen by the seller. | one of: `cm`, `in` |
| `data[].size_chart_check` | SizeChartCheckOut or null | no | Feedback 8: the size chart check of a style or standalone; single reads only. Null on lists, on a variant and while the checklist is switched off. |  |
| `data[].size_chart_check.missing_sizes` | array of string | no |  |  |
| `data[].size_chart_check.required` | boolean | yes |  |  |
| `data[].size_chart_check.saved` | boolean | yes |  |  |
| `data[].size_chart_check.unused_sizes` | array of string | no |  |  |
| `data[].size_chart_read_enabled` | boolean | no | SI12: whether `POST /products/{product_id}/size-chart-read` can read the photo; while false it answers `unavailable` (hide the button). False on lists. | default `false` |
| `data[].size_chart_suggestion` | SizeChartSuggestionOut or null | no | SI12: the size-chart read of a style or standalone; null on lists. |  |
| `data[].size_chart_suggestion.chart` | SuggestedSizeChart or null | no | SI12: a chart as read from a size-chart photo. `unit` is `unknown` when the photo prints no unit, or the read unit could not be backed by a printed line: the seller picks one. |  |
| `data[].size_chart_suggestion.chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `data[].size_chart_suggestion.chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `data[].size_chart_suggestion.chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `data[].size_chart_suggestion.chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `data[].size_chart_suggestion.chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `data[].size_chart_suggestion.chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `data[].size_chart_suggestion.chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `data[].size_chart_suggestion.chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `data[].size_chart_suggestion.chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `data[].size_chart_suggestion.chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `data[].size_chart_suggestion.chart.unit` | string (enum) | yes |  | one of: `cm`, `in`, `unknown` |
| `data[].size_chart_suggestion.confidence` | number or null | no |  |  |
| `data[].size_chart_suggestion.image_id` | string (uuid) | yes |  |  |
| `data[].size_chart_suggestion.read_at` | string (date-time) or null | no |  |  |
| `data[].size_chart_suggestion.status` | string (enum) | yes |  | one of: `queued`, `reading`, `read`, `unreadable`, `failed`, `unavailable` |
| `data[].size_chart_suggestion.unit_source_line` | string or null | no | The printed line the read unit came from (for example `All measurements in cm`), shown so the seller can confirm the unit; null when `chart.unit` is `unknown`. | max length 160 |
| `data[].size_chart_url` | string or null | no |  |  |
| `data[].size_run` | array of string | no | V1.1: a style's size keys in order (`POST .../size-run` adds to it). |  |
| `data[].sku` | string | yes | 1-64 characters, no whitespace and no `]` (T72; unique per brand). | pattern `^[^\]\s]{1,64}$` |
| `data[].status` | string (enum) | yes |  | one of: `draft`, `active` |
| `data[].style_number` | string or null | no |  |  |
| `data[].suggestions` | SuggestionsOut | no | SI12: values to suggest while the field is empty; empty on lists. |  |
| `data[].suggestions.category` | CategorySuggestionOut or null | no | SI14: the stored category suggestion; null on lists. |  |
| `data[].suggestions.category.at` | string (date-time) or null | no |  |  |
| `data[].suggestions.category.calibration_version` | string or null | no |  |  |
| `data[].suggestions.category.candidates` | array of CategoryCandidateOut | no |  | max items 3 |
| `data[].suggestions.category.candidates[].category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `data[].suggestions.category.candidates[].confidence` | number | yes |  | min 0; max 1 |
| `data[].suggestions.category.candidates[].rationale` | string | yes |  | max length 300 |
| `data[].suggestions.category.looks_like` | string (enum) or null | no |  | one of: `topwear`, `bottomwear`, `ethnic`, `home`, `other` |
| `data[].suggestions.category.not_listed` | boolean | no |  | default `false` |
| `data[].suggestions.category.status` | string (enum) | yes |  | one of: `suggested`, `unavailable`, `failed`, `confirmed`, `overridden` |
| `data[].suggestions.hsn_code` | HsnSuggestionOut or null | no | SI12: a suggested HSN heading from the category; never stored until the seller saves it. |  |
| `data[].suggestions.hsn_code.basis` | const "category" | yes |  |  |
| `data[].suggestions.hsn_code.value` | string | yes |  |  |
| `data[].thumbnail_expires_at` | string (date-time) or null | no | When to fetch a fresh `thumbnail_url`; null with it. |  |
| `data[].thumbnail_url` | string or null | no | A signed GET of the main photo's server-made copy (a variant shows its style's photo of its colour), valid about 10 minutes; on lists and single reads. Null when there is no checked main photo. A bearer link: never log or store it. |  |
| `data[].title` | string | yes |  | min length 1; max length 500 |
| `data[].updated_at` | string (date-time) | yes |  |  |
| `data[].variant_attributes` | map of string to string | no | SI8: a variant's axes (`color`, `size`); `{}` on styles and standalones. |  |
| `data[].variation_theme` | string (enum) or null | no | V1.1: a style's axes; null on a standalone product or a variant. | one of: `size`, `color`, `size_color` |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "attributes": {
        "color": "indigo",
        "material": "organic cotton",
        "size": "M"
      },
      "category": "ethnic_wear_kurta_sets",
      "created_at": "2026-10-05T09:30:00Z",
      "id": "0b1c2d3e-0000-4000-8000-000000000101",
      "images": [
        "t/0b1c2d3e-0000-4000-8000-000000000001/img/0b1c2d3e-0000-4000-8000-000000000101/main.jpg"
      ],
      "sku": "FAB-KURTA-001",
      "status": "draft",
      "title": "Organic Cotton Kurta Set",
      "updated_at": "2026-10-05T09:30:00Z"
    },
    {
      "attributes": {
        "color": "indigo",
        "material": "organic cotton",
        "size": "M"
      },
      "category": "ethnic_wear_kurta_sets",
      "created_at": "2026-10-05T09:30:00Z",
      "id": "0b1c2d3e-0000-4000-8000-000000000102",
      "images": [
        "t/0b1c2d3e-0000-4000-8000-000000000001/img/0b1c2d3e-0000-4000-8000-000000000102/main.jpg"
      ],
      "sku": "FAB-KURTA-002",
      "status": "draft",
      "title": "Handloom Cotton Kurta",
      "updated_at": "2026-10-05T09:30:00Z"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### POST /api/v1/products

**Create one product.**

Create one product. The SKU is unique per brand (409 SKU_CONFLICT); an unknown attribute key is 422 UNKNOWN_FACT_KEY.

| | |
|---|---|
| Operation id | `products_create` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | no (a repeat with the same SKU is 409 `SKU_CONFLICT`) |
| Success | 201 `ProductOut` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `ProductCreate`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `attributes` | map of string to boolean or integer or number or string | no |  | max keys 200; keys match `^[a-z][a-z0-9_]{0,63}$` |
| `brand_name` | string or null | no | SI8: the brand this product lists under, style or standalone level; one of your brand names (the store name or a brand profile name; 422 VALUE_NOT_ALLOWED otherwise), stored in that name's spelling. Absent: the brand default applies. | min length 1; max length 100 |
| `category` | string or null | no | SI14: optional; without it the product is created with no category, and while `category_suggest_enabled` is on a classification is queued (the seller confirms the suggestion with PATCH). A listing needs a category first. | pattern `^[a-z0-9_]{2,64}$` |
| `country_of_origin` | string or null | no | SI12: ISO 3166 alpha-2, stored upper-cased. | pattern `^[A-Za-z]{2}$` |
| `gender` | string (enum) or null | no | SI8: the audience (style or standalone level); required before an Amazon publish of Kurta sets and T-shirts. | one of: `women`, `men`, `unisex`, `girls`, `boys`, `baby` |
| `hsn_code` | string or null | no | SI12: the HSN code, 4, 6 or 8 digits. | pattern `^([0-9]{4}\|[0-9]{6}\|[0-9]{8})$` |
| `id` | string (uuid) or null | no | The product id minted by `POST /images/upload-url`; needs `image_uploads`. |  |
| `identifier_exemption` | boolean or null | no | SI5: true marks the product GTIN-exempt (clears any barcode); false clears the exemption. On a style it is set on every variant without a barcode. |  |
| `image_uploads` | array of ImageUploadIn | no |  | max items 20 |
| `image_uploads[].role` | string (enum) or null | no | SI12: `back` or `close_up`, only with `slot: secondary` (Front is `main`). A new holder takes the role; the old one stays a plain secondary. | one of: `back`, `close_up` |
| `image_uploads[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `image_uploads[].storage_key` | string | yes | An object key under the caller's tenant prefix, never a URL: ASCII letters, digits and `._/-`, no `..`, no `//`, no leading or trailing `/`. | min length 1; max length 512; pattern `^[A-Za-z0-9][A-Za-z0-9._/-]*$` |
| `images` | array of string | no |  | max items 50 |
| `item` | ItemSizeIn or null | no | Client item 15: the product itself (not the packed box), in cm and grams. |  |
| `item.breadth_cm` | number or string or null | no |  |  |
| `item.height_cm` | number or string or null | no |  |  |
| `item.length_cm` | number or string or null | no |  |  |
| `item.weight_g` | integer or null | no |  | min 1; max 2000000 |
| `manufacturer` | PartyIn or null | no | Only when it differs from the brand default. |  |
| `manufacturer.address_line1` | string | yes |  | min length 1; max length 300 |
| `manufacturer.address_line2` | string or null | no |  | min length 1; max length 300 |
| `manufacturer.city` | string | yes |  | min length 1; max length 100 |
| `manufacturer.country_code` | const "IN" | no |  | default `"IN"` |
| `manufacturer.email` | string or null | no |  | max length 254; pattern `^[^@\s]+@[^@\s]+$` |
| `manufacturer.gstin` | string or null | no |  | pattern `^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$` |
| `manufacturer.legal_name` | string | yes |  | min length 1; max length 300 |
| `manufacturer.phone` | string or null | no |  | pattern `^[+]?[0-9][0-9 -]{5,19}$` |
| `manufacturer.postal_code` | string | yes | Indian PIN code. | pattern `^[1-9][0-9]{5}$` |
| `manufacturer.state_code` | string | yes | ISO 3166-2:IN code without the `IN-` prefix (36 codes in use since 2020). | pattern `^[A-Z]{2}$` |
| `mrp` | string or null | no | INR as a decimal string, above 0, at most 2 decimals. | pattern `^(0\|[1-9][0-9]{0,9})(\.[0-9]{1,2})?$` |
| `package` | PackageIn or null | no | SI12: the shipping package. A JSON merge patch (CP-D8): a key not sent is unchanged. The three dimensions are sent together, all set or all null (null clears them); `weight_g: null` clears the weight. `{}` is refused: send `package: null` to clear all four. |  |
| `package.breadth_cm` | number or string or null | no |  |  |
| `package.height_cm` | number or string or null | no |  |  |
| `package.length_cm` | number or string or null | no |  |  |
| `package.weight_g` | integer or null | no |  | min 1; max 2000000 |
| `product_identifier` | ProductIdentifierIn or null | no | SI5: the barcode of a variant or a standalone product (never a style). The value is digits only with a valid GS1 check digit; `upc` is 12 digits, `ean` 8 or 13, `gtin` 8, 12, 13 or 14. |  |
| `product_identifier.type` | string (enum) | yes |  | one of: `gtin`, `ean`, `upc` |
| `product_identifier.value` | string | yes |  | pattern `^[0-9]{8,14}$` |
| `selling_price` | string or null | no | INR as a decimal string, above 0, at most 2 decimals. | pattern `^(0\|[1-9][0-9]{0,9})(\.[0-9]{1,2})?$` |
| `size_chart` | SizeChart or null | no | A saved size chart. The seller always sends the unit: a read never supplies it, and a read whose unit is `unknown` must be given `cm` or `in` first (else 422 `VALIDATION_FAILED` at `size_chart.unit`). |  |
| `size_chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `size_chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `size_chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `size_chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `size_chart.unit` | string (enum) | yes | Required: `cm` or `in`, chosen by the seller. | one of: `cm`, `in` |
| `sku` | string | yes | 1-64 characters, no whitespace and no `]` (T72; unique per brand). | pattern `^[^\]\s]{1,64}$` |
| `style_number` | string or null | no |  | min length 1; max length 64 |
| `title` | string | yes |  | min length 1; max length 500 |

Example (built from the schema; values are placeholders):

```json
{
  "attributes": {
    "example_key": "string"
  },
  "brand_name": "string",
  "category": "string",
  "country_of_origin": "IN",
  "gender": "women",
  "hsn_code": "6109",
  "id": "00000000-0000-4000-8000-000000000000",
  "identifier_exemption": false,
  "image_uploads": [
    {
      "role": "back",
      "slot": "main",
      "storage_key": "string"
    }
  ],
  "images": [
    "string"
  ],
  "item": {
    "breadth_cm": "30.00",
    "height_cm": "30.00",
    "length_cm": "30.00",
    "weight_g": 450
  },
  "manufacturer": {
    "address_line1": "string",
    "address_line2": "string",
    "city": "string",
    "country_code": "IN",
    "email": "user@example.com",
    "gstin": "string",
    "legal_name": "string",
    "phone": "string",
    "postal_code": "string",
    "state_code": "string"
  },
  "mrp": "1299.00",
  "package": {
    "breadth_cm": "30.00",
    "height_cm": "30.00",
    "length_cm": "30.00",
    "weight_g": 450
  },
  "product_identifier": {
    "type": "gtin",
    "value": "4006381333931"
  },
  "selling_price": "1299.00",
  "size_chart": {
    "basis": "garment",
    "rows": [
      {
        "chest": 0.5,
        "hip": 0.5,
        "inseam": 0.5,
        "length": 0.5,
        "shoulder": 0.5,
        "size": "string",
        "sleeve": 0.5,
        "waist": 0.5
      }
    ],
    "unit": "cm"
  },
  "sku": "SKU-001",
  "style_number": "string",
  "title": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/products" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"attributes":{"example_key":"string"},"brand_name":"string","category":"string","country_of_origin":"IN","gender":"women","hsn_code":"6109","id":"00000000-0000-4000-8000-000000000000","identifier_exemption":false,"image_uploads":[{"role":"back","slot":"main","storage_key":"string"}],"images":["string"],"item":{"breadth_cm":"30.00","height_cm":"30.00","length_cm":"30.00","weight_g":450},"manufacturer":{"address_line1":"string","address_line2":"string","city":"string","country_code":"IN","email":"user@example.com","gstin":"string","legal_name":"string","phone":"string","postal_code":"string","state_code":"string"},"mrp":"1299.00","package":{"breadth_cm":"30.00","height_cm":"30.00","length_cm":"30.00","weight_g":450},"product_identifier":{"type":"gtin","value":"4006381333931"},"selling_price":"1299.00","size_chart":{"basis":"garment","rows":[{"chest":0.5,"hip":0.5,"inseam":0.5,"length":0.5,"shoulder":0.5,"size":"string","sleeve":0.5,"waist":0.5}],"unit":"cm"},"sku":"SKU-001","style_number":"string","title":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 201 | Success. | `ProductOut` | `ETag` |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `SKU_CONFLICT` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED`, `UNKNOWN_FACT_KEY` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

Header `ETag` on 201: The current version (of the profile or the listing), a quoted UUID. Send it back as `If-Match` on the next PATCH.

**201 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `archived_at` | string (date-time) or null | no | When the product was archived (`POST /products/{product_id}/archive`), else null. An archived product is out of `GET /products` (`?archived=true` lists them), its listings are archived and generate answers 409 LISTING_ARCHIVED until it is unarchived. |  |
| `attributes` | map of string to boolean or integer or number or string | no |  |  |
| `brand_name` | string or null | no | SI8: on single reads the effective brand (own, style, else the brand default); on lists the product's own value. |  |
| `brand_name_inherited` | boolean | no | SI8: true when neither the product nor its style holds a brand and the brand default supplied it. Meaningful on single reads only (false on lists). | default `false` |
| `category` | string or null | yes | SI14: null until the seller sets a category. | pattern `^[a-z0-9_]{2,64}$` |
| `category_suggest_enabled` | boolean | no | SI14: whether `POST /products/{product_id}/category-suggestion` can classify the product; while false it answers `unavailable` (hide the button). False on lists. | default `false` |
| `colourways` | array of ColourwayOut | no |  |  |
| `colourways[].colour` | string | yes |  |  |
| `colourways[].colour_sku` | string or null | no |  |  |
| `colourways[].id` | string (uuid) | yes |  |  |
| `country_of_origin` | string or null | no | SI12: own, else the style's, else the brand default on single reads; own on lists. |  |
| `created_at` | string (date-time) | yes |  |  |
| `currency` | string or null | no |  |  |
| `fiber_composition` | array of FibreOut or null | no |  |  |
| `fiber_composition[].fibre` | string | yes |  |  |
| `fiber_composition[].percent` | number | yes |  |  |
| `field_sources` | map of string to FieldSourceOut | no | SI12: per dictionary key, where the value came from; `{}` on lists. |  |
| `gender` | string (enum) or null | no | SI8: the audience; own or the style's on single reads, own on lists. | one of: `women`, `men`, `unisex`, `girls`, `boys`, `baby` |
| `hsn_code` | string or null | no | SI12: own, else the style's on single reads; own on lists. |  |
| `id` | string (uuid) | yes |  |  |
| `identifier_exemption` | boolean | no | SI5: GTIN-exempt. On a style, true only when every live variant is exempt. | default `false` |
| `image_details` | array of ProductImageOut | no |  |  |
| `image_details[].colourway_id` | string (uuid) or null | no |  |  |
| `image_details[].compliance_status` | string (enum) | yes |  | one of: `pending`, `passed`, `failed` |
| `image_details[].fix_unavailable` | string (enum) or null | no | Why a main photo whose checks failed offers no fix: `ai_off` (the white background needs the AI edit, switched off on this server), `not_fixable` (a failed check no candidate can fix: re-export or upload the photo again). Null when `fixes` is not empty, nothing failed or the photo is not the main one. | one of: `ai_off`, `not_fixable` |
| `image_details[].fixes` | array of string (enum) | no |  |  |
| `image_details[].image_id` | string (uuid) | yes |  |  |
| `image_details[].origin` | string (enum) | no |  | one of: `seller`, `generated`, `rendered`; default `"seller"` |
| `image_details[].parent_image_id` | string (uuid) or null | no |  |  |
| `image_details[].photo_match` | PhotoMatchOut or null | no | V1.1: does the photo show this product in its colour; null when it is not checked (the check is off, or the photo is not a product photo that passed its checks). |  |
| `image_details[].photo_match.checked_at` | string (date-time) or null | no |  |  |
| `image_details[].photo_match.colour` | string or null | no | The colour checked; null for a photo every colour shares. |  |
| `image_details[].photo_match.colour_match` | number or null | no |  | min 0; max 1 |
| `image_details[].photo_match.kept` | boolean | no | The seller kept this photo after the question. | default `false` |
| `image_details[].photo_match.kept_at` | string (date-time) or null | no |  |  |
| `image_details[].photo_match.kept_by_user_id` | string (uuid) or null | no |  |  |
| `image_details[].photo_match.product_match` | number or null | no |  | min 0; max 1 |
| `image_details[].photo_match.question` | string or null | no | The seller's question on a `mismatch` or `unsure` photo. |  |
| `image_details[].photo_match.reason` | string or null | no |  |  |
| `image_details[].photo_match.seen_colour` | string or null | no | The colour the check saw. |  |
| `image_details[].photo_match.status` | string (enum) | yes |  | one of: `checking`, `match`, `mismatch`, `unsure`, `failed` |
| `image_details[].position` | integer | yes |  |  |
| `image_details[].role` | string (enum) or null | no | SI12: Back or Close-up. | one of: `back`, `close_up` |
| `image_details[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `image_details[].status` | string | yes |  |  |
| `image_details[].view_expires_at` | string (date-time) or null | no | When to fetch a fresh `view_url`; null with it. |  |
| `image_details[].view_url` | string or null | no | A signed GET of the photo's server-made copy (long side at most 1024 px, no metadata), valid about 10 minutes; null until the photo has been checked. A bearer link: never log or store it. Read the product again before `view_expires_at`. |  |
| `images` | array of string | no |  |  |
| `item` | ItemSizeOut or null | no | Client item 15: the product itself, beside the packed box; own, else the style's on single reads. |  |
| `item.breadth_cm` | number or string or null | no |  |  |
| `item.height_cm` | number or string or null | no |  |  |
| `item.length_cm` | number or string or null | no |  |  |
| `item.weight_g` | integer or null | no |  |  |
| `manufacturer` | PartyOut or null | no | The effective manufacturer (own, style or brand default); null on lists. |  |
| `manufacturer.address_line1` | string or null | no |  |  |
| `manufacturer.address_line2` | string or null | no |  |  |
| `manufacturer.city` | string or null | no |  |  |
| `manufacturer.country_code` | string | no |  | default `"IN"` |
| `manufacturer.gstin` | string or null | no |  |  |
| `manufacturer.id` | string (uuid) | yes |  |  |
| `manufacturer.inherited` | boolean | no | True when the party comes from the brand default. | default `false` |
| `manufacturer.legal_name` | string or null | no |  |  |
| `manufacturer.postal_code` | string or null | no |  |  |
| `manufacturer.state_code` | string or null | no |  |  |
| `mrp` | string or null | no |  |  |
| `package` | PackageOut or null | no | SI12: own, else the style's on single reads; own on lists. |  |
| `package.breadth_cm` | number or string or null | no |  |  |
| `package.height_cm` | number or string or null | no |  |  |
| `package.length_cm` | number or string or null | no |  |  |
| `package.weight_g` | integer or null | no |  |  |
| `package_warnings` | map of string to string | no | Client item 15: the packed box looks unusual for the category (a likely unit slip named when there is one). Never blocks; a box past the category's hard limit is refused with 422 instead. |  |
| `parent_product_id` | string (uuid) or null | no |  |  |
| `photo_facts` | array of PhotoFactOut | no |  |  |
| `photo_facts[].confidence` | number | yes |  |  |
| `photo_facts[].confirmed` | boolean | yes |  |  |
| `photo_facts[].confirmed_at` | string (date-time) or null | no |  |  |
| `photo_facts[].image_id` | string (uuid) | yes |  |  |
| `photo_facts[].key` | string | yes |  |  |
| `photo_facts[].value` | boolean or integer or number or string | yes |  |  |
| `photo_links` | array of PhotoLinkResult | no | G2: the photo links a spreadsheet import named for this product (a style's colour links included, `colourway_id` set) and what became of each; product detail only, empty on lists. Links the seller dismissed are left out. |  |
| `photo_links[].colourway_id` | string (uuid) or null | no | The colour the photo belongs to on a style split by colour. |  |
| `photo_links[].column` | string (enum) | yes |  | one of: `main_image`, `additional_images` |
| `photo_links[].http_status` | integer or null | no |  | min 100; max 599 |
| `photo_links[].image_id` | string (uuid) or null | no |  |  |
| `photo_links[].link_id` | string (uuid) | yes |  |  |
| `photo_links[].message` | string or null | no | The seller sentence for a failed or skipped link (prefix it with Photo N). |  |
| `photo_links[].position` | integer | yes | Which link of the row this is (1 = the first link), for 'Photo N'. | min 1; max 9 |
| `photo_links[].problem` | string (enum) or null | no |  | one of: `not_found`, `not_public`, `not_image`, `unsupported_type`, `too_large`, `too_many_pixels`, `corrupt`, `timeout`, `unreachable`, `blocked_address`, `too_many_redirects`, `server_error`, ... (16 values) |
| `photo_links[].retryable` | boolean | no | A retry (`POST .../photo-links/retry`) would download this link again. | default `false` |
| `photo_links[].status` | string (enum) | yes | `queued` waits to download; `downloading`; `saved` became a product photo (`image_id`, `view`); `failed` could not be used (`problem`, `message`); `skipped` was not downloaded (`problem`: the per-file cap, a photo the seller removed, or a deleted product). | one of: `queued`, `downloading`, `saved`, `failed`, `skipped` |
| `photo_links[].view` | string (enum) or null | no | The view the saved photo holds now (`extra` for a plain additional photo); null until saved, and when the saved photo was removed. | one of: `front`, `back`, `close_up`, `lifestyle`, `size_chart`, `packaging_label`, `extra` |
| `photo_links_pending` | boolean | no | G2: a link is still waiting or downloading (product detail only); poll the product until it is false. Generate is not blocked: it uses the photos present. | default `false` |
| `photo_read` | PhotoReadOut or null | no | The newest photo read; product detail only, null on lists. |  |
| `photo_read.asked` | integer | yes |  | min 0; max 16 |
| `photo_read.at` | string (date-time) | yes |  |  |
| `photo_read.status` | string (enum) | yes |  | one of: `read`, `unchanged`, `failed`, `not_read` |
| `photo_read.written` | integer | yes |  | min 0; max 16 |
| `photo_reading` | boolean | no | V1.1: a photo read on upload is queued or running (product detail only); poll the product until it is false, then `photo_read` and `photo_facts` show the result. | default `false` |
| `photo_views` | array of PhotoViewOut | no | Feedback 7: the photo checklist for the product's category, with what is present; single reads only. Empty on lists and while the checklist is switched off. |  |
| `photo_views[].amazon` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].flipkart` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].image_ids` | array of string (uuid) | no |  |  |
| `photo_views[].label` | string | yes |  |  |
| `photo_views[].requirement` | string (enum) | yes |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].role` | string (enum) or null | no |  | one of: `back`, `close_up` |
| `photo_views[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `photo_views[].status` | string (enum) | yes |  | one of: `present`, `missing`, `invalid` |
| `photo_views[].view` | string (enum) | yes |  | one of: `front`, `back`, `close_up`, `size_chart`, `lifestyle`, `packaging_label` |
| `photo_views[].why` | string | yes | One plain line on why the view helps. |  |
| `product_identifier` | ProductIdentifierOut or null | no | SI5: the barcode (always null on a style). |  |
| `product_identifier.type` | string (enum) | yes |  | one of: `gtin`, `ean`, `upc` |
| `product_identifier.value` | string | yes |  |  |
| `selling_price` | string or null | no |  |  |
| `size_chart` | SizeChart or null | no | A saved size chart. The seller always sends the unit: a read never supplies it, and a read whose unit is `unknown` must be given `cm` or `in` first (else 422 `VALIDATION_FAILED` at `size_chart.unit`). |  |
| `size_chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `size_chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `size_chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `size_chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `size_chart.unit` | string (enum) | yes | Required: `cm` or `in`, chosen by the seller. | one of: `cm`, `in` |
| `size_chart_check` | SizeChartCheckOut or null | no | Feedback 8: the size chart check of a style or standalone; single reads only. Null on lists, on a variant and while the checklist is switched off. |  |
| `size_chart_check.missing_sizes` | array of string | no |  |  |
| `size_chart_check.required` | boolean | yes |  |  |
| `size_chart_check.saved` | boolean | yes |  |  |
| `size_chart_check.unused_sizes` | array of string | no |  |  |
| `size_chart_read_enabled` | boolean | no | SI12: whether `POST /products/{product_id}/size-chart-read` can read the photo; while false it answers `unavailable` (hide the button). False on lists. | default `false` |
| `size_chart_suggestion` | SizeChartSuggestionOut or null | no | SI12: the size-chart read of a style or standalone; null on lists. |  |
| `size_chart_suggestion.chart` | SuggestedSizeChart or null | no | SI12: a chart as read from a size-chart photo. `unit` is `unknown` when the photo prints no unit, or the read unit could not be backed by a printed line: the seller picks one. |  |
| `size_chart_suggestion.chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `size_chart_suggestion.chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `size_chart_suggestion.chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `size_chart_suggestion.chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.unit` | string (enum) | yes |  | one of: `cm`, `in`, `unknown` |
| `size_chart_suggestion.confidence` | number or null | no |  |  |
| `size_chart_suggestion.image_id` | string (uuid) | yes |  |  |
| `size_chart_suggestion.read_at` | string (date-time) or null | no |  |  |
| `size_chart_suggestion.status` | string (enum) | yes |  | one of: `queued`, `reading`, `read`, `unreadable`, `failed`, `unavailable` |
| `size_chart_suggestion.unit_source_line` | string or null | no | The printed line the read unit came from (for example `All measurements in cm`), shown so the seller can confirm the unit; null when `chart.unit` is `unknown`. | max length 160 |
| `size_chart_url` | string or null | no |  |  |
| `size_run` | array of string | no | V1.1: a style's size keys in order (`POST .../size-run` adds to it). |  |
| `sku` | string | yes | 1-64 characters, no whitespace and no `]` (T72; unique per brand). | pattern `^[^\]\s]{1,64}$` |
| `status` | string (enum) | yes |  | one of: `draft`, `active` |
| `style_number` | string or null | no |  |  |
| `suggestions` | SuggestionsOut | no | SI12: values to suggest while the field is empty; empty on lists. |  |
| `suggestions.category` | CategorySuggestionOut or null | no | SI14: the stored category suggestion; null on lists. |  |
| `suggestions.category.at` | string (date-time) or null | no |  |  |
| `suggestions.category.calibration_version` | string or null | no |  |  |
| `suggestions.category.candidates` | array of CategoryCandidateOut | no |  | max items 3 |
| `suggestions.category.candidates[].category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `suggestions.category.candidates[].confidence` | number | yes |  | min 0; max 1 |
| `suggestions.category.candidates[].rationale` | string | yes |  | max length 300 |
| `suggestions.category.looks_like` | string (enum) or null | no |  | one of: `topwear`, `bottomwear`, `ethnic`, `home`, `other` |
| `suggestions.category.not_listed` | boolean | no |  | default `false` |
| `suggestions.category.status` | string (enum) | yes |  | one of: `suggested`, `unavailable`, `failed`, `confirmed`, `overridden` |
| `suggestions.hsn_code` | HsnSuggestionOut or null | no | SI12: a suggested HSN heading from the category; never stored until the seller saves it. |  |
| `suggestions.hsn_code.basis` | const "category" | yes |  |  |
| `suggestions.hsn_code.value` | string | yes |  |  |
| `thumbnail_expires_at` | string (date-time) or null | no | When to fetch a fresh `thumbnail_url`; null with it. |  |
| `thumbnail_url` | string or null | no | A signed GET of the main photo's server-made copy (a variant shows its style's photo of its colour), valid about 10 minutes; on lists and single reads. Null when there is no checked main photo. A bearer link: never log or store it. |  |
| `title` | string | yes |  | min length 1; max length 500 |
| `updated_at` | string (date-time) | yes |  |  |
| `variant_attributes` | map of string to string | no | SI8: a variant's axes (`color`, `size`); `{}` on styles and standalones. |  |
| `variation_theme` | string (enum) or null | no | V1.1: a style's axes; null on a standalone product or a variant. | one of: `size`, `color`, `size_color` |

201 example:

```json
{
  "attributes": {
    "color": "indigo",
    "material": "organic cotton",
    "size": "M"
  },
  "category": "ethnic_wear_kurta_sets",
  "created_at": "2026-10-05T09:30:00Z",
  "id": "0b1c2d3e-0000-4000-8000-000000000101",
  "images": [
    "t/0b1c2d3e-0000-4000-8000-000000000001/img/0b1c2d3e-0000-4000-8000-000000000101/main.jpg"
  ],
  "sku": "FAB-KURTA-001",
  "status": "draft",
  "title": "Organic Cotton Kurta Set",
  "updated_at": "2026-10-05T09:30:00Z"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/products/bulk

**Import products from a CSV file.**

Start a CSV or XLSX import: 202 with the import and its job. Bad rows are isolated, never failing the batch, and the import does not start generation. With `column_map_id` the seller's own header names are mapped by the confirmed map. An XLSX is stored as its sheet's CSV; one XLSX is read per brand at a time (429 RATE_LIMITED for a second).

| | |
|---|---|
| Operation id | `products_bulk` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `ImportAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `multipart/form-data`, required. Schema: `Body_products_bulk`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `column_map_id` | string (uuid) or null | no | SI14: a confirmed column map (`POST /imports/column-maps`); the file's header must be the map's. 422 IMPORT_FAILED (at `request`) when it is not a confirmed map of this brand. |  |
| `file` | binary file | yes | The CSV or XLSX file (XLSX while the brand capability `listing_health_enabled` is on; multipart only, 10 MiB cap). | content type `application/octet-stream` |
| `sheet` | string or null | no | v2-2: the XLSX sheet to read (an exact name, hidden sheets included); the first visible sheet when absent. 422 IMPORT_FAILED (at `request`) for a name not in the workbook, or with a CSV file. Ignored while XLSX upload is off. | max length 31 |

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/products/bulk" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -F "column_map_id=00000000-0000-4000-8000-000000000000" \
  -F "file=@./<PATH_TO_FILE>" \
  -F "sheet=string"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `ImportAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED`, `IMPORT_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

> **Note.** The contract's 202 example shows `poll_url` as `/api/v1/imports/0b1c2d3e-0000-4000-8000-000000000401`. The running API returns `/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301` (source: `apps/api/app/services/imports/upload.py (accepted_body)`); the example below and `swagger.html` show the corrected value. The local mock (`make mock`) still answers the contract's value.

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `import_id` | string (uuid) | yes |  |  |
| `job_id` | string (uuid) | yes |  |  |
| `poll_url` | string | yes |  | min length 1 |
| `status` | string (enum) | no |  | one of: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled`; default `"queued"` |

202 example:

```json
{
  "import_id": "0b1c2d3e-0000-4000-8000-000000000401",
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301",
  "status": "queued"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/products/bulk-delete

**Delete up to 100 products, each answered on its own.**

Delete up to 100 products under the rules of `DELETE /products/{product_id}`, each on its own: 200 with each item's `http_status` (204 deleted, 404, 409 or 422) and `error`. A refused product is left exactly as it was.

| | |
|---|---|
| Operation id | `products_bulk_delete` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `settings:manage`: owner, admin |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `ProductBulkDeleteResult` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `ProductBulkDeleteRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `product_ids` | array of string (uuid) | yes | Up to 100 product ids, each once. A style takes its sizes with it. | min items 1; max items 100 |

Example (built from the schema; values are placeholders):

```json
{
  "product_ids": [
    "00000000-0000-4000-8000-000000000000"
  ]
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/products/bulk-delete" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"product_ids":["00000000-0000-4000-8000-000000000000"]}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ProductBulkDeleteResult` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `items` | array of ProductDeleteItemResult | yes |  |  |
| `items[].error` | ErrorReport or null | no | Fields: see [ErrorReport](#errorreport). |  |
| `items[].http_status` | integer | yes | 204 deleted; 404 unknown, another tenant's or already deleted; 409 a listing was sent to a marketplace (`INVALID_STATUS_TRANSITION`), is being sent (`SUBMISSION_IN_FLIGHT`) or is generating (`LISTING_BUSY`); 422 a size, which goes with its style. | min 100; max 599 |
| `items[].product_id` | string (uuid) | yes |  |  |

200 example:

```json
{
  "items": [
    {
      "http_status": 204,
      "product_id": "0b1c2d3e-0000-4000-8000-000000000101"
    },
    {
      "error": {
        "error_code": "INVALID_STATUS_TRANSITION",
        "errors": [
          {
            "error_code": "INVALID_STATUS_TRANSITION",
            "field": "request",
            "message": "A listing of this product was sent to a marketplace, so it cannot be deleted here.",
            "retryable": false,
            "source": "system"
          }
        ],
        "retryable": false,
        "status": "failed"
      },
      "http_status": 409,
      "product_id": "0b1c2d3e-0000-4000-8000-000000000102"
    }
  ]
}
```

[Back to the summary](#all-operations)

### GET /api/v1/products/{product_id}

**Read one product.**

Read one product with its `ETag` (send it back as `If-Match` on PATCH). Another brand's id is 404, never 403.

| | |
|---|---|
| Operation id | `products_get` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `ProductOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `product_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/products/<product_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ProductOut` | `ETag` |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

Header `ETag` on 200: The current version (of the profile or the listing), a quoted UUID. Send it back as `If-Match` on the next PATCH.

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `archived_at` | string (date-time) or null | no | When the product was archived (`POST /products/{product_id}/archive`), else null. An archived product is out of `GET /products` (`?archived=true` lists them), its listings are archived and generate answers 409 LISTING_ARCHIVED until it is unarchived. |  |
| `attributes` | map of string to boolean or integer or number or string | no |  |  |
| `brand_name` | string or null | no | SI8: on single reads the effective brand (own, style, else the brand default); on lists the product's own value. |  |
| `brand_name_inherited` | boolean | no | SI8: true when neither the product nor its style holds a brand and the brand default supplied it. Meaningful on single reads only (false on lists). | default `false` |
| `category` | string or null | yes | SI14: null until the seller sets a category. | pattern `^[a-z0-9_]{2,64}$` |
| `category_suggest_enabled` | boolean | no | SI14: whether `POST /products/{product_id}/category-suggestion` can classify the product; while false it answers `unavailable` (hide the button). False on lists. | default `false` |
| `colourways` | array of ColourwayOut | no |  |  |
| `colourways[].colour` | string | yes |  |  |
| `colourways[].colour_sku` | string or null | no |  |  |
| `colourways[].id` | string (uuid) | yes |  |  |
| `country_of_origin` | string or null | no | SI12: own, else the style's, else the brand default on single reads; own on lists. |  |
| `created_at` | string (date-time) | yes |  |  |
| `currency` | string or null | no |  |  |
| `fiber_composition` | array of FibreOut or null | no |  |  |
| `fiber_composition[].fibre` | string | yes |  |  |
| `fiber_composition[].percent` | number | yes |  |  |
| `field_sources` | map of string to FieldSourceOut | no | SI12: per dictionary key, where the value came from; `{}` on lists. |  |
| `gender` | string (enum) or null | no | SI8: the audience; own or the style's on single reads, own on lists. | one of: `women`, `men`, `unisex`, `girls`, `boys`, `baby` |
| `hsn_code` | string or null | no | SI12: own, else the style's on single reads; own on lists. |  |
| `id` | string (uuid) | yes |  |  |
| `identifier_exemption` | boolean | no | SI5: GTIN-exempt. On a style, true only when every live variant is exempt. | default `false` |
| `image_details` | array of ProductImageOut | no |  |  |
| `image_details[].colourway_id` | string (uuid) or null | no |  |  |
| `image_details[].compliance_status` | string (enum) | yes |  | one of: `pending`, `passed`, `failed` |
| `image_details[].fix_unavailable` | string (enum) or null | no | Why a main photo whose checks failed offers no fix: `ai_off` (the white background needs the AI edit, switched off on this server), `not_fixable` (a failed check no candidate can fix: re-export or upload the photo again). Null when `fixes` is not empty, nothing failed or the photo is not the main one. | one of: `ai_off`, `not_fixable` |
| `image_details[].fixes` | array of string (enum) | no |  |  |
| `image_details[].image_id` | string (uuid) | yes |  |  |
| `image_details[].origin` | string (enum) | no |  | one of: `seller`, `generated`, `rendered`; default `"seller"` |
| `image_details[].parent_image_id` | string (uuid) or null | no |  |  |
| `image_details[].photo_match` | PhotoMatchOut or null | no | V1.1: does the photo show this product in its colour; null when it is not checked (the check is off, or the photo is not a product photo that passed its checks). |  |
| `image_details[].photo_match.checked_at` | string (date-time) or null | no |  |  |
| `image_details[].photo_match.colour` | string or null | no | The colour checked; null for a photo every colour shares. |  |
| `image_details[].photo_match.colour_match` | number or null | no |  | min 0; max 1 |
| `image_details[].photo_match.kept` | boolean | no | The seller kept this photo after the question. | default `false` |
| `image_details[].photo_match.kept_at` | string (date-time) or null | no |  |  |
| `image_details[].photo_match.kept_by_user_id` | string (uuid) or null | no |  |  |
| `image_details[].photo_match.product_match` | number or null | no |  | min 0; max 1 |
| `image_details[].photo_match.question` | string or null | no | The seller's question on a `mismatch` or `unsure` photo. |  |
| `image_details[].photo_match.reason` | string or null | no |  |  |
| `image_details[].photo_match.seen_colour` | string or null | no | The colour the check saw. |  |
| `image_details[].photo_match.status` | string (enum) | yes |  | one of: `checking`, `match`, `mismatch`, `unsure`, `failed` |
| `image_details[].position` | integer | yes |  |  |
| `image_details[].role` | string (enum) or null | no | SI12: Back or Close-up. | one of: `back`, `close_up` |
| `image_details[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `image_details[].status` | string | yes |  |  |
| `image_details[].view_expires_at` | string (date-time) or null | no | When to fetch a fresh `view_url`; null with it. |  |
| `image_details[].view_url` | string or null | no | A signed GET of the photo's server-made copy (long side at most 1024 px, no metadata), valid about 10 minutes; null until the photo has been checked. A bearer link: never log or store it. Read the product again before `view_expires_at`. |  |
| `images` | array of string | no |  |  |
| `item` | ItemSizeOut or null | no | Client item 15: the product itself, beside the packed box; own, else the style's on single reads. |  |
| `item.breadth_cm` | number or string or null | no |  |  |
| `item.height_cm` | number or string or null | no |  |  |
| `item.length_cm` | number or string or null | no |  |  |
| `item.weight_g` | integer or null | no |  |  |
| `manufacturer` | PartyOut or null | no | The effective manufacturer (own, style or brand default); null on lists. |  |
| `manufacturer.address_line1` | string or null | no |  |  |
| `manufacturer.address_line2` | string or null | no |  |  |
| `manufacturer.city` | string or null | no |  |  |
| `manufacturer.country_code` | string | no |  | default `"IN"` |
| `manufacturer.gstin` | string or null | no |  |  |
| `manufacturer.id` | string (uuid) | yes |  |  |
| `manufacturer.inherited` | boolean | no | True when the party comes from the brand default. | default `false` |
| `manufacturer.legal_name` | string or null | no |  |  |
| `manufacturer.postal_code` | string or null | no |  |  |
| `manufacturer.state_code` | string or null | no |  |  |
| `mrp` | string or null | no |  |  |
| `package` | PackageOut or null | no | SI12: own, else the style's on single reads; own on lists. |  |
| `package.breadth_cm` | number or string or null | no |  |  |
| `package.height_cm` | number or string or null | no |  |  |
| `package.length_cm` | number or string or null | no |  |  |
| `package.weight_g` | integer or null | no |  |  |
| `package_warnings` | map of string to string | no | Client item 15: the packed box looks unusual for the category (a likely unit slip named when there is one). Never blocks; a box past the category's hard limit is refused with 422 instead. |  |
| `parent_product_id` | string (uuid) or null | no |  |  |
| `photo_facts` | array of PhotoFactOut | no |  |  |
| `photo_facts[].confidence` | number | yes |  |  |
| `photo_facts[].confirmed` | boolean | yes |  |  |
| `photo_facts[].confirmed_at` | string (date-time) or null | no |  |  |
| `photo_facts[].image_id` | string (uuid) | yes |  |  |
| `photo_facts[].key` | string | yes |  |  |
| `photo_facts[].value` | boolean or integer or number or string | yes |  |  |
| `photo_links` | array of PhotoLinkResult | no | G2: the photo links a spreadsheet import named for this product (a style's colour links included, `colourway_id` set) and what became of each; product detail only, empty on lists. Links the seller dismissed are left out. |  |
| `photo_links[].colourway_id` | string (uuid) or null | no | The colour the photo belongs to on a style split by colour. |  |
| `photo_links[].column` | string (enum) | yes |  | one of: `main_image`, `additional_images` |
| `photo_links[].http_status` | integer or null | no |  | min 100; max 599 |
| `photo_links[].image_id` | string (uuid) or null | no |  |  |
| `photo_links[].link_id` | string (uuid) | yes |  |  |
| `photo_links[].message` | string or null | no | The seller sentence for a failed or skipped link (prefix it with Photo N). |  |
| `photo_links[].position` | integer | yes | Which link of the row this is (1 = the first link), for 'Photo N'. | min 1; max 9 |
| `photo_links[].problem` | string (enum) or null | no |  | one of: `not_found`, `not_public`, `not_image`, `unsupported_type`, `too_large`, `too_many_pixels`, `corrupt`, `timeout`, `unreachable`, `blocked_address`, `too_many_redirects`, `server_error`, ... (16 values) |
| `photo_links[].retryable` | boolean | no | A retry (`POST .../photo-links/retry`) would download this link again. | default `false` |
| `photo_links[].status` | string (enum) | yes | `queued` waits to download; `downloading`; `saved` became a product photo (`image_id`, `view`); `failed` could not be used (`problem`, `message`); `skipped` was not downloaded (`problem`: the per-file cap, a photo the seller removed, or a deleted product). | one of: `queued`, `downloading`, `saved`, `failed`, `skipped` |
| `photo_links[].view` | string (enum) or null | no | The view the saved photo holds now (`extra` for a plain additional photo); null until saved, and when the saved photo was removed. | one of: `front`, `back`, `close_up`, `lifestyle`, `size_chart`, `packaging_label`, `extra` |
| `photo_links_pending` | boolean | no | G2: a link is still waiting or downloading (product detail only); poll the product until it is false. Generate is not blocked: it uses the photos present. | default `false` |
| `photo_read` | PhotoReadOut or null | no | The newest photo read; product detail only, null on lists. |  |
| `photo_read.asked` | integer | yes |  | min 0; max 16 |
| `photo_read.at` | string (date-time) | yes |  |  |
| `photo_read.status` | string (enum) | yes |  | one of: `read`, `unchanged`, `failed`, `not_read` |
| `photo_read.written` | integer | yes |  | min 0; max 16 |
| `photo_reading` | boolean | no | V1.1: a photo read on upload is queued or running (product detail only); poll the product until it is false, then `photo_read` and `photo_facts` show the result. | default `false` |
| `photo_views` | array of PhotoViewOut | no | Feedback 7: the photo checklist for the product's category, with what is present; single reads only. Empty on lists and while the checklist is switched off. |  |
| `photo_views[].amazon` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].flipkart` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].image_ids` | array of string (uuid) | no |  |  |
| `photo_views[].label` | string | yes |  |  |
| `photo_views[].requirement` | string (enum) | yes |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].role` | string (enum) or null | no |  | one of: `back`, `close_up` |
| `photo_views[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `photo_views[].status` | string (enum) | yes |  | one of: `present`, `missing`, `invalid` |
| `photo_views[].view` | string (enum) | yes |  | one of: `front`, `back`, `close_up`, `size_chart`, `lifestyle`, `packaging_label` |
| `photo_views[].why` | string | yes | One plain line on why the view helps. |  |
| `product_identifier` | ProductIdentifierOut or null | no | SI5: the barcode (always null on a style). |  |
| `product_identifier.type` | string (enum) | yes |  | one of: `gtin`, `ean`, `upc` |
| `product_identifier.value` | string | yes |  |  |
| `selling_price` | string or null | no |  |  |
| `size_chart` | SizeChart or null | no | A saved size chart. The seller always sends the unit: a read never supplies it, and a read whose unit is `unknown` must be given `cm` or `in` first (else 422 `VALIDATION_FAILED` at `size_chart.unit`). |  |
| `size_chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `size_chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `size_chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `size_chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `size_chart.unit` | string (enum) | yes | Required: `cm` or `in`, chosen by the seller. | one of: `cm`, `in` |
| `size_chart_check` | SizeChartCheckOut or null | no | Feedback 8: the size chart check of a style or standalone; single reads only. Null on lists, on a variant and while the checklist is switched off. |  |
| `size_chart_check.missing_sizes` | array of string | no |  |  |
| `size_chart_check.required` | boolean | yes |  |  |
| `size_chart_check.saved` | boolean | yes |  |  |
| `size_chart_check.unused_sizes` | array of string | no |  |  |
| `size_chart_read_enabled` | boolean | no | SI12: whether `POST /products/{product_id}/size-chart-read` can read the photo; while false it answers `unavailable` (hide the button). False on lists. | default `false` |
| `size_chart_suggestion` | SizeChartSuggestionOut or null | no | SI12: the size-chart read of a style or standalone; null on lists. |  |
| `size_chart_suggestion.chart` | SuggestedSizeChart or null | no | SI12: a chart as read from a size-chart photo. `unit` is `unknown` when the photo prints no unit, or the read unit could not be backed by a printed line: the seller picks one. |  |
| `size_chart_suggestion.chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `size_chart_suggestion.chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `size_chart_suggestion.chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `size_chart_suggestion.chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.unit` | string (enum) | yes |  | one of: `cm`, `in`, `unknown` |
| `size_chart_suggestion.confidence` | number or null | no |  |  |
| `size_chart_suggestion.image_id` | string (uuid) | yes |  |  |
| `size_chart_suggestion.read_at` | string (date-time) or null | no |  |  |
| `size_chart_suggestion.status` | string (enum) | yes |  | one of: `queued`, `reading`, `read`, `unreadable`, `failed`, `unavailable` |
| `size_chart_suggestion.unit_source_line` | string or null | no | The printed line the read unit came from (for example `All measurements in cm`), shown so the seller can confirm the unit; null when `chart.unit` is `unknown`. | max length 160 |
| `size_chart_url` | string or null | no |  |  |
| `size_run` | array of string | no | V1.1: a style's size keys in order (`POST .../size-run` adds to it). |  |
| `sku` | string | yes | 1-64 characters, no whitespace and no `]` (T72; unique per brand). | pattern `^[^\]\s]{1,64}$` |
| `status` | string (enum) | yes |  | one of: `draft`, `active` |
| `style_number` | string or null | no |  |  |
| `suggestions` | SuggestionsOut | no | SI12: values to suggest while the field is empty; empty on lists. |  |
| `suggestions.category` | CategorySuggestionOut or null | no | SI14: the stored category suggestion; null on lists. |  |
| `suggestions.category.at` | string (date-time) or null | no |  |  |
| `suggestions.category.calibration_version` | string or null | no |  |  |
| `suggestions.category.candidates` | array of CategoryCandidateOut | no |  | max items 3 |
| `suggestions.category.candidates[].category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `suggestions.category.candidates[].confidence` | number | yes |  | min 0; max 1 |
| `suggestions.category.candidates[].rationale` | string | yes |  | max length 300 |
| `suggestions.category.looks_like` | string (enum) or null | no |  | one of: `topwear`, `bottomwear`, `ethnic`, `home`, `other` |
| `suggestions.category.not_listed` | boolean | no |  | default `false` |
| `suggestions.category.status` | string (enum) | yes |  | one of: `suggested`, `unavailable`, `failed`, `confirmed`, `overridden` |
| `suggestions.hsn_code` | HsnSuggestionOut or null | no | SI12: a suggested HSN heading from the category; never stored until the seller saves it. |  |
| `suggestions.hsn_code.basis` | const "category" | yes |  |  |
| `suggestions.hsn_code.value` | string | yes |  |  |
| `thumbnail_expires_at` | string (date-time) or null | no | When to fetch a fresh `thumbnail_url`; null with it. |  |
| `thumbnail_url` | string or null | no | A signed GET of the main photo's server-made copy (a variant shows its style's photo of its colour), valid about 10 minutes; on lists and single reads. Null when there is no checked main photo. A bearer link: never log or store it. |  |
| `title` | string | yes |  | min length 1; max length 500 |
| `updated_at` | string (date-time) | yes |  |  |
| `variant_attributes` | map of string to string | no | SI8: a variant's axes (`color`, `size`); `{}` on styles and standalones. |  |
| `variation_theme` | string (enum) or null | no | V1.1: a style's axes; null on a standalone product or a variant. | one of: `size`, `color`, `size_color` |

200 example:

```json
{
  "attributes": {
    "color": "indigo",
    "material": "organic cotton",
    "size": "M"
  },
  "brand_name": "Fabindia",
  "brand_name_inherited": true,
  "category": "ethnic_wear_kurta_sets",
  "created_at": "2026-10-05T09:30:00Z",
  "gender": "women",
  "id": "0b1c2d3e-0000-4000-8000-000000000101",
  "images": [
    "t/0b1c2d3e-0000-4000-8000-000000000001/img/0b1c2d3e-0000-4000-8000-000000000101/main.jpg"
  ],
  "photo_facts": [
    {
      "confidence": 0.95,
      "confirmed": false,
      "image_id": "0b1c2d3e-0000-4000-8000-000000000501",
      "key": "neckline",
      "value": "v-neck"
    }
  ],
  "photo_read": {
    "asked": 0,
    "at": "2026-10-05T09:31:00Z",
    "status": "read",
    "written": 1
  },
  "sku": "FAB-KURTA-001",
  "status": "draft",
  "title": "Organic Cotton Kurta Set",
  "updated_at": "2026-10-05T09:30:00Z",
  "variant_attributes": {}
}
```

[Back to the summary](#all-operations)

### PATCH /api/v1/products/{product_id}

**Edit a product (If-Match: the ETag from GET).**

Edit a product. `If-Match` is the `ETag` from GET (409 STALE_VERSION when stale); a body that changes nothing is 200 with the current `ETag`. `null` clears a field; `sku` is immutable.

| | |
|---|---|
| Operation id | `products_update` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | no (guarded by If-Match) |
| Success | 200 `ProductOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `product_id` | path | string (uuid) | yes |  |  |
| `If-Match` | header | string | yes | The quoted `current_version_id` the edit is based on, e.g. "<uuid>". A stale value is 409 STALE_VERSION. | pattern `^"[0-9a-f-]{36}"$` |

#### Request body

Content type `application/json`, required. Schema: `ProductPatch`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `attributes` | map of string to boolean or integer or number or string or null or null | no |  | max keys 200; keys match `^[a-z][a-z0-9_]{0,63}$` |
| `brand_name` | string or null | no | SI8: the brand this product lists under, style or standalone level; one of your brand names (the store name or a brand profile name; 422 VALUE_NOT_ALLOWED otherwise), stored in that name's spelling. Absent: the brand default applies. | min length 1; max length 100 |
| `category` | string or null | no |  | pattern `^[a-z0-9_]{2,64}$` |
| `confirm_attributes` | array of string or null | no | SI3: photo-derived attribute keys the seller confirms as they are. | min items 1; max items 32 |
| `country_of_origin` | string or null | no | SI12: ISO 3166 alpha-2, stored upper-cased. | pattern `^[A-Za-z]{2}$` |
| `gender` | string (enum) or null | no | SI8: the audience (style or standalone level); required before an Amazon publish of Kurta sets and T-shirts. | one of: `women`, `men`, `unisex`, `girls`, `boys`, `baby` |
| `hsn_code` | string or null | no | SI12: the HSN code, 4, 6 or 8 digits. | pattern `^([0-9]{4}\|[0-9]{6}\|[0-9]{8})$` |
| `identifier_exemption` | boolean or null | no | SI5: true marks the product GTIN-exempt (clears any barcode); false clears the exemption. On a style it is set on every variant without a barcode. |  |
| `item` | ItemSizeIn or null | no | Client item 15: the product itself; merges; `null` clears all four values. |  |
| `item.breadth_cm` | number or string or null | no |  |  |
| `item.height_cm` | number or string or null | no |  |  |
| `item.length_cm` | number or string or null | no |  |  |
| `item.weight_g` | integer or null | no |  | min 1; max 2000000 |
| `manufacturer` | PartyIn or null | no |  |  |
| `manufacturer.address_line1` | string | yes |  | min length 1; max length 300 |
| `manufacturer.address_line2` | string or null | no |  | min length 1; max length 300 |
| `manufacturer.city` | string | yes |  | min length 1; max length 100 |
| `manufacturer.country_code` | const "IN" | no |  | default `"IN"` |
| `manufacturer.email` | string or null | no |  | max length 254; pattern `^[^@\s]+@[^@\s]+$` |
| `manufacturer.gstin` | string or null | no |  | pattern `^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$` |
| `manufacturer.legal_name` | string | yes |  | min length 1; max length 300 |
| `manufacturer.phone` | string or null | no |  | pattern `^[+]?[0-9][0-9 -]{5,19}$` |
| `manufacturer.postal_code` | string | yes | Indian PIN code. | pattern `^[1-9][0-9]{5}$` |
| `manufacturer.state_code` | string | yes | ISO 3166-2:IN code without the `IN-` prefix (36 codes in use since 2020). | pattern `^[A-Z]{2}$` |
| `mrp` | string or null | no | INR as a decimal string, above 0, at most 2 decimals. | pattern `^(0\|[1-9][0-9]{0,9})(\.[0-9]{1,2})?$` |
| `package` | PackageIn or null | no | SI12: merges; `null` clears all four values. |  |
| `package.breadth_cm` | number or string or null | no |  |  |
| `package.height_cm` | number or string or null | no |  |  |
| `package.length_cm` | number or string or null | no |  |  |
| `package.weight_g` | integer or null | no |  | min 1; max 2000000 |
| `product_identifier` | ProductIdentifierIn or null | no | SI5: the barcode; `null` clears a stored one. |  |
| `product_identifier.type` | string (enum) | yes |  | one of: `gtin`, `ean`, `upc` |
| `product_identifier.value` | string | yes |  | pattern `^[0-9]{8,14}$` |
| `selling_price` | string or null | no | INR as a decimal string, above 0, at most 2 decimals. | pattern `^(0\|[1-9][0-9]{0,9})(\.[0-9]{1,2})?$` |
| `size_chart` | SizeChart or null | no | A saved size chart. The seller always sends the unit: a read never supplies it, and a read whose unit is `unknown` must be given `cm` or `in` first (else 422 `VALIDATION_FAILED` at `size_chart.unit`). |  |
| `size_chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `size_chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `size_chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `size_chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `size_chart.unit` | string (enum) | yes | Required: `cm` or `in`, chosen by the seller. | one of: `cm`, `in` |
| `size_chart_image_id` | string (uuid) or null | no | SI12: the live size-chart image this chart was read from (only with a non-null `size_chart`); stored as the chart's evidence. |  |
| `style_number` | string or null | no |  | min length 1; max length 64 |
| `title` | string or null | no |  | min length 1; max length 500 |

Example (built from the schema; values are placeholders):

```json
{
  "attributes": {
    "example_key": "string"
  },
  "brand_name": "string",
  "category": "string",
  "confirm_attributes": [
    "string"
  ],
  "country_of_origin": "IN",
  "gender": "women",
  "hsn_code": "6109",
  "identifier_exemption": false,
  "item": {
    "breadth_cm": "30.00",
    "height_cm": "30.00",
    "length_cm": "30.00",
    "weight_g": 450
  },
  "manufacturer": {
    "address_line1": "string",
    "address_line2": "string",
    "city": "string",
    "country_code": "IN",
    "email": "user@example.com",
    "gstin": "string",
    "legal_name": "string",
    "phone": "string",
    "postal_code": "string",
    "state_code": "string"
  },
  "mrp": "1299.00",
  "package": {
    "breadth_cm": "30.00",
    "height_cm": "30.00",
    "length_cm": "30.00",
    "weight_g": 450
  },
  "product_identifier": {
    "type": "gtin",
    "value": "4006381333931"
  },
  "selling_price": "1299.00",
  "size_chart": {
    "basis": "garment",
    "rows": [
      {
        "chest": 0.5,
        "hip": 0.5,
        "inseam": 0.5,
        "length": 0.5,
        "shoulder": 0.5,
        "size": "string",
        "sleeve": 0.5,
        "waist": 0.5
      }
    ],
    "unit": "cm"
  },
  "size_chart_image_id": "00000000-0000-4000-8000-000000000000",
  "style_number": "string",
  "title": "string"
}
```

#### Example call

```bash
curl -X PATCH "http://localhost:8000/api/v1/products/<product_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H 'If-Match: "<ETAG>"' \
  -H "Content-Type: application/json" \
  -d '{"attributes":{"example_key":"string"},"brand_name":"string","category":"string","confirm_attributes":["string"],"country_of_origin":"IN","gender":"women","hsn_code":"6109","identifier_exemption":false,"item":{"breadth_cm":"30.00","height_cm":"30.00","length_cm":"30.00","weight_g":450},"manufacturer":{"address_line1":"string","address_line2":"string","city":"string","country_code":"IN","email":"user@example.com","gstin":"string","legal_name":"string","phone":"string","postal_code":"string","state_code":"string"},"mrp":"1299.00","package":{"breadth_cm":"30.00","height_cm":"30.00","length_cm":"30.00","weight_g":450},"product_identifier":{"type":"gtin","value":"4006381333931"},"selling_price":"1299.00","size_chart":{"basis":"garment","rows":[{"chest":0.5,"hip":0.5,"inseam":0.5,"length":0.5,"shoulder":0.5,"size":"string","sleeve":0.5,"waist":0.5}],"unit":"cm"},"size_chart_image_id":"00000000-0000-4000-8000-000000000000","style_number":"string","title":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ProductOut` | `ETag` |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `STALE_VERSION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED`, `FACT_LEVEL_INVALID`, `UNKNOWN_FACT_KEY` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

Header `ETag` on 200: The current version (of the profile or the listing), a quoted UUID. Send it back as `If-Match` on the next PATCH.

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `archived_at` | string (date-time) or null | no | When the product was archived (`POST /products/{product_id}/archive`), else null. An archived product is out of `GET /products` (`?archived=true` lists them), its listings are archived and generate answers 409 LISTING_ARCHIVED until it is unarchived. |  |
| `attributes` | map of string to boolean or integer or number or string | no |  |  |
| `brand_name` | string or null | no | SI8: on single reads the effective brand (own, style, else the brand default); on lists the product's own value. |  |
| `brand_name_inherited` | boolean | no | SI8: true when neither the product nor its style holds a brand and the brand default supplied it. Meaningful on single reads only (false on lists). | default `false` |
| `category` | string or null | yes | SI14: null until the seller sets a category. | pattern `^[a-z0-9_]{2,64}$` |
| `category_suggest_enabled` | boolean | no | SI14: whether `POST /products/{product_id}/category-suggestion` can classify the product; while false it answers `unavailable` (hide the button). False on lists. | default `false` |
| `colourways` | array of ColourwayOut | no |  |  |
| `colourways[].colour` | string | yes |  |  |
| `colourways[].colour_sku` | string or null | no |  |  |
| `colourways[].id` | string (uuid) | yes |  |  |
| `country_of_origin` | string or null | no | SI12: own, else the style's, else the brand default on single reads; own on lists. |  |
| `created_at` | string (date-time) | yes |  |  |
| `currency` | string or null | no |  |  |
| `fiber_composition` | array of FibreOut or null | no |  |  |
| `fiber_composition[].fibre` | string | yes |  |  |
| `fiber_composition[].percent` | number | yes |  |  |
| `field_sources` | map of string to FieldSourceOut | no | SI12: per dictionary key, where the value came from; `{}` on lists. |  |
| `gender` | string (enum) or null | no | SI8: the audience; own or the style's on single reads, own on lists. | one of: `women`, `men`, `unisex`, `girls`, `boys`, `baby` |
| `hsn_code` | string or null | no | SI12: own, else the style's on single reads; own on lists. |  |
| `id` | string (uuid) | yes |  |  |
| `identifier_exemption` | boolean | no | SI5: GTIN-exempt. On a style, true only when every live variant is exempt. | default `false` |
| `image_details` | array of ProductImageOut | no |  |  |
| `image_details[].colourway_id` | string (uuid) or null | no |  |  |
| `image_details[].compliance_status` | string (enum) | yes |  | one of: `pending`, `passed`, `failed` |
| `image_details[].fix_unavailable` | string (enum) or null | no | Why a main photo whose checks failed offers no fix: `ai_off` (the white background needs the AI edit, switched off on this server), `not_fixable` (a failed check no candidate can fix: re-export or upload the photo again). Null when `fixes` is not empty, nothing failed or the photo is not the main one. | one of: `ai_off`, `not_fixable` |
| `image_details[].fixes` | array of string (enum) | no |  |  |
| `image_details[].image_id` | string (uuid) | yes |  |  |
| `image_details[].origin` | string (enum) | no |  | one of: `seller`, `generated`, `rendered`; default `"seller"` |
| `image_details[].parent_image_id` | string (uuid) or null | no |  |  |
| `image_details[].photo_match` | PhotoMatchOut or null | no | V1.1: does the photo show this product in its colour; null when it is not checked (the check is off, or the photo is not a product photo that passed its checks). |  |
| `image_details[].photo_match.checked_at` | string (date-time) or null | no |  |  |
| `image_details[].photo_match.colour` | string or null | no | The colour checked; null for a photo every colour shares. |  |
| `image_details[].photo_match.colour_match` | number or null | no |  | min 0; max 1 |
| `image_details[].photo_match.kept` | boolean | no | The seller kept this photo after the question. | default `false` |
| `image_details[].photo_match.kept_at` | string (date-time) or null | no |  |  |
| `image_details[].photo_match.kept_by_user_id` | string (uuid) or null | no |  |  |
| `image_details[].photo_match.product_match` | number or null | no |  | min 0; max 1 |
| `image_details[].photo_match.question` | string or null | no | The seller's question on a `mismatch` or `unsure` photo. |  |
| `image_details[].photo_match.reason` | string or null | no |  |  |
| `image_details[].photo_match.seen_colour` | string or null | no | The colour the check saw. |  |
| `image_details[].photo_match.status` | string (enum) | yes |  | one of: `checking`, `match`, `mismatch`, `unsure`, `failed` |
| `image_details[].position` | integer | yes |  |  |
| `image_details[].role` | string (enum) or null | no | SI12: Back or Close-up. | one of: `back`, `close_up` |
| `image_details[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `image_details[].status` | string | yes |  |  |
| `image_details[].view_expires_at` | string (date-time) or null | no | When to fetch a fresh `view_url`; null with it. |  |
| `image_details[].view_url` | string or null | no | A signed GET of the photo's server-made copy (long side at most 1024 px, no metadata), valid about 10 minutes; null until the photo has been checked. A bearer link: never log or store it. Read the product again before `view_expires_at`. |  |
| `images` | array of string | no |  |  |
| `item` | ItemSizeOut or null | no | Client item 15: the product itself, beside the packed box; own, else the style's on single reads. |  |
| `item.breadth_cm` | number or string or null | no |  |  |
| `item.height_cm` | number or string or null | no |  |  |
| `item.length_cm` | number or string or null | no |  |  |
| `item.weight_g` | integer or null | no |  |  |
| `manufacturer` | PartyOut or null | no | The effective manufacturer (own, style or brand default); null on lists. |  |
| `manufacturer.address_line1` | string or null | no |  |  |
| `manufacturer.address_line2` | string or null | no |  |  |
| `manufacturer.city` | string or null | no |  |  |
| `manufacturer.country_code` | string | no |  | default `"IN"` |
| `manufacturer.gstin` | string or null | no |  |  |
| `manufacturer.id` | string (uuid) | yes |  |  |
| `manufacturer.inherited` | boolean | no | True when the party comes from the brand default. | default `false` |
| `manufacturer.legal_name` | string or null | no |  |  |
| `manufacturer.postal_code` | string or null | no |  |  |
| `manufacturer.state_code` | string or null | no |  |  |
| `mrp` | string or null | no |  |  |
| `package` | PackageOut or null | no | SI12: own, else the style's on single reads; own on lists. |  |
| `package.breadth_cm` | number or string or null | no |  |  |
| `package.height_cm` | number or string or null | no |  |  |
| `package.length_cm` | number or string or null | no |  |  |
| `package.weight_g` | integer or null | no |  |  |
| `package_warnings` | map of string to string | no | Client item 15: the packed box looks unusual for the category (a likely unit slip named when there is one). Never blocks; a box past the category's hard limit is refused with 422 instead. |  |
| `parent_product_id` | string (uuid) or null | no |  |  |
| `photo_facts` | array of PhotoFactOut | no |  |  |
| `photo_facts[].confidence` | number | yes |  |  |
| `photo_facts[].confirmed` | boolean | yes |  |  |
| `photo_facts[].confirmed_at` | string (date-time) or null | no |  |  |
| `photo_facts[].image_id` | string (uuid) | yes |  |  |
| `photo_facts[].key` | string | yes |  |  |
| `photo_facts[].value` | boolean or integer or number or string | yes |  |  |
| `photo_links` | array of PhotoLinkResult | no | G2: the photo links a spreadsheet import named for this product (a style's colour links included, `colourway_id` set) and what became of each; product detail only, empty on lists. Links the seller dismissed are left out. |  |
| `photo_links[].colourway_id` | string (uuid) or null | no | The colour the photo belongs to on a style split by colour. |  |
| `photo_links[].column` | string (enum) | yes |  | one of: `main_image`, `additional_images` |
| `photo_links[].http_status` | integer or null | no |  | min 100; max 599 |
| `photo_links[].image_id` | string (uuid) or null | no |  |  |
| `photo_links[].link_id` | string (uuid) | yes |  |  |
| `photo_links[].message` | string or null | no | The seller sentence for a failed or skipped link (prefix it with Photo N). |  |
| `photo_links[].position` | integer | yes | Which link of the row this is (1 = the first link), for 'Photo N'. | min 1; max 9 |
| `photo_links[].problem` | string (enum) or null | no |  | one of: `not_found`, `not_public`, `not_image`, `unsupported_type`, `too_large`, `too_many_pixels`, `corrupt`, `timeout`, `unreachable`, `blocked_address`, `too_many_redirects`, `server_error`, ... (16 values) |
| `photo_links[].retryable` | boolean | no | A retry (`POST .../photo-links/retry`) would download this link again. | default `false` |
| `photo_links[].status` | string (enum) | yes | `queued` waits to download; `downloading`; `saved` became a product photo (`image_id`, `view`); `failed` could not be used (`problem`, `message`); `skipped` was not downloaded (`problem`: the per-file cap, a photo the seller removed, or a deleted product). | one of: `queued`, `downloading`, `saved`, `failed`, `skipped` |
| `photo_links[].view` | string (enum) or null | no | The view the saved photo holds now (`extra` for a plain additional photo); null until saved, and when the saved photo was removed. | one of: `front`, `back`, `close_up`, `lifestyle`, `size_chart`, `packaging_label`, `extra` |
| `photo_links_pending` | boolean | no | G2: a link is still waiting or downloading (product detail only); poll the product until it is false. Generate is not blocked: it uses the photos present. | default `false` |
| `photo_read` | PhotoReadOut or null | no | The newest photo read; product detail only, null on lists. |  |
| `photo_read.asked` | integer | yes |  | min 0; max 16 |
| `photo_read.at` | string (date-time) | yes |  |  |
| `photo_read.status` | string (enum) | yes |  | one of: `read`, `unchanged`, `failed`, `not_read` |
| `photo_read.written` | integer | yes |  | min 0; max 16 |
| `photo_reading` | boolean | no | V1.1: a photo read on upload is queued or running (product detail only); poll the product until it is false, then `photo_read` and `photo_facts` show the result. | default `false` |
| `photo_views` | array of PhotoViewOut | no | Feedback 7: the photo checklist for the product's category, with what is present; single reads only. Empty on lists and while the checklist is switched off. |  |
| `photo_views[].amazon` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].flipkart` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].image_ids` | array of string (uuid) | no |  |  |
| `photo_views[].label` | string | yes |  |  |
| `photo_views[].requirement` | string (enum) | yes |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].role` | string (enum) or null | no |  | one of: `back`, `close_up` |
| `photo_views[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `photo_views[].status` | string (enum) | yes |  | one of: `present`, `missing`, `invalid` |
| `photo_views[].view` | string (enum) | yes |  | one of: `front`, `back`, `close_up`, `size_chart`, `lifestyle`, `packaging_label` |
| `photo_views[].why` | string | yes | One plain line on why the view helps. |  |
| `product_identifier` | ProductIdentifierOut or null | no | SI5: the barcode (always null on a style). |  |
| `product_identifier.type` | string (enum) | yes |  | one of: `gtin`, `ean`, `upc` |
| `product_identifier.value` | string | yes |  |  |
| `selling_price` | string or null | no |  |  |
| `size_chart` | SizeChart or null | no | A saved size chart. The seller always sends the unit: a read never supplies it, and a read whose unit is `unknown` must be given `cm` or `in` first (else 422 `VALIDATION_FAILED` at `size_chart.unit`). |  |
| `size_chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `size_chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `size_chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `size_chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `size_chart.unit` | string (enum) | yes | Required: `cm` or `in`, chosen by the seller. | one of: `cm`, `in` |
| `size_chart_check` | SizeChartCheckOut or null | no | Feedback 8: the size chart check of a style or standalone; single reads only. Null on lists, on a variant and while the checklist is switched off. |  |
| `size_chart_check.missing_sizes` | array of string | no |  |  |
| `size_chart_check.required` | boolean | yes |  |  |
| `size_chart_check.saved` | boolean | yes |  |  |
| `size_chart_check.unused_sizes` | array of string | no |  |  |
| `size_chart_read_enabled` | boolean | no | SI12: whether `POST /products/{product_id}/size-chart-read` can read the photo; while false it answers `unavailable` (hide the button). False on lists. | default `false` |
| `size_chart_suggestion` | SizeChartSuggestionOut or null | no | SI12: the size-chart read of a style or standalone; null on lists. |  |
| `size_chart_suggestion.chart` | SuggestedSizeChart or null | no | SI12: a chart as read from a size-chart photo. `unit` is `unknown` when the photo prints no unit, or the read unit could not be backed by a printed line: the seller picks one. |  |
| `size_chart_suggestion.chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `size_chart_suggestion.chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `size_chart_suggestion.chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `size_chart_suggestion.chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.unit` | string (enum) | yes |  | one of: `cm`, `in`, `unknown` |
| `size_chart_suggestion.confidence` | number or null | no |  |  |
| `size_chart_suggestion.image_id` | string (uuid) | yes |  |  |
| `size_chart_suggestion.read_at` | string (date-time) or null | no |  |  |
| `size_chart_suggestion.status` | string (enum) | yes |  | one of: `queued`, `reading`, `read`, `unreadable`, `failed`, `unavailable` |
| `size_chart_suggestion.unit_source_line` | string or null | no | The printed line the read unit came from (for example `All measurements in cm`), shown so the seller can confirm the unit; null when `chart.unit` is `unknown`. | max length 160 |
| `size_chart_url` | string or null | no |  |  |
| `size_run` | array of string | no | V1.1: a style's size keys in order (`POST .../size-run` adds to it). |  |
| `sku` | string | yes | 1-64 characters, no whitespace and no `]` (T72; unique per brand). | pattern `^[^\]\s]{1,64}$` |
| `status` | string (enum) | yes |  | one of: `draft`, `active` |
| `style_number` | string or null | no |  |  |
| `suggestions` | SuggestionsOut | no | SI12: values to suggest while the field is empty; empty on lists. |  |
| `suggestions.category` | CategorySuggestionOut or null | no | SI14: the stored category suggestion; null on lists. |  |
| `suggestions.category.at` | string (date-time) or null | no |  |  |
| `suggestions.category.calibration_version` | string or null | no |  |  |
| `suggestions.category.candidates` | array of CategoryCandidateOut | no |  | max items 3 |
| `suggestions.category.candidates[].category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `suggestions.category.candidates[].confidence` | number | yes |  | min 0; max 1 |
| `suggestions.category.candidates[].rationale` | string | yes |  | max length 300 |
| `suggestions.category.looks_like` | string (enum) or null | no |  | one of: `topwear`, `bottomwear`, `ethnic`, `home`, `other` |
| `suggestions.category.not_listed` | boolean | no |  | default `false` |
| `suggestions.category.status` | string (enum) | yes |  | one of: `suggested`, `unavailable`, `failed`, `confirmed`, `overridden` |
| `suggestions.hsn_code` | HsnSuggestionOut or null | no | SI12: a suggested HSN heading from the category; never stored until the seller saves it. |  |
| `suggestions.hsn_code.basis` | const "category" | yes |  |  |
| `suggestions.hsn_code.value` | string | yes |  |  |
| `thumbnail_expires_at` | string (date-time) or null | no | When to fetch a fresh `thumbnail_url`; null with it. |  |
| `thumbnail_url` | string or null | no | A signed GET of the main photo's server-made copy (a variant shows its style's photo of its colour), valid about 10 minutes; on lists and single reads. Null when there is no checked main photo. A bearer link: never log or store it. |  |
| `title` | string | yes |  | min length 1; max length 500 |
| `updated_at` | string (date-time) | yes |  |  |
| `variant_attributes` | map of string to string | no | SI8: a variant's axes (`color`, `size`); `{}` on styles and standalones. |  |
| `variation_theme` | string (enum) or null | no | V1.1: a style's axes; null on a standalone product or a variant. | one of: `size`, `color`, `size_color` |

200 example:

```json
{
  "attributes": {
    "color": "indigo",
    "material": "organic cotton",
    "size": "M"
  },
  "brand_name": "Fabindia",
  "brand_name_inherited": false,
  "category": "ethnic_wear_kurta_sets",
  "created_at": "2026-10-05T09:30:00Z",
  "currency": "INR",
  "gender": "women",
  "id": "0b1c2d3e-0000-4000-8000-000000000101",
  "identifier_exemption": false,
  "images": [
    "t/0b1c2d3e-0000-4000-8000-000000000001/img/0b1c2d3e-0000-4000-8000-000000000101/main.jpg"
  ],
  "mrp": "1499.00",
  "photo_facts": [
    {
      "confidence": 0.95,
      "confirmed": true,
      "confirmed_at": "2026-10-05T09:31:00Z",
      "image_id": "0b1c2d3e-0000-4000-8000-000000000501",
      "key": "neckline",
      "value": "v-neck"
    }
  ],
  "product_identifier": {
    "type": "ean",
    "value": "4006381333931"
  },
  "selling_price": "1299.00",
  "sku": "FAB-KURTA-001",
  "status": "draft",
  "style_number": "KS-24",
  "title": "Organic Cotton Kurta Set",
  "updated_at": "2026-10-05T09:30:00Z",
  "variant_attributes": {}
}
```

[Back to the summary](#all-operations)

### DELETE /api/v1/products/{product_id}

**Delete a product and its sizes: open questions close, queued work stops, its listings are archived (409 when a listing was sent to a marketplace).**

Delete a product, and a style's sizes with it. Its open questions close, its queued jobs are cancelled (no AI is spent on it), its listings are archived and it leaves every list and the inbox; its photos are removed by the daily clean-up. 409 `INVALID_STATUS_TRANSITION` when a listing was sent to a marketplace (live, published or ever submitted), 409 `SUBMISSION_IN_FLIGHT` while one is being sent, 409 `LISTING_BUSY` while one is generating; nothing is changed then and no marketplace is called. A size is 422 (delete its style). A second delete is 404, as for another tenant's product.

| | |
|---|---|
| Operation id | `products_delete` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `settings:manage`: owner, admin |
| Idempotent | yes (HTTP method) |
| Success | 204 (no body) |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `product_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X DELETE "http://localhost:8000/api/v1/products/<product_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 204 | Done; no body. |  |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `INVALID_STATUS_TRANSITION`, `LISTING_BUSY`, `SUBMISSION_IN_FLIGHT` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

[Back to the summary](#all-operations)

### POST /api/v1/products/{product_id}/archive

**Archive a product and its sizes without deleting it: it leaves the list, its listings are archived (409 when a listing was sent to a marketplace).**

Archive a product, and a style's sizes with it, without deleting it: it leaves the product list (`GET /products?archived=true` lists it), its listings are archived, its queued jobs are cancelled and its open questions close; its photos, facts and history stay. The same 409s as delete (a listing sent to a marketplace, one being sent, one generating), with nothing changed. A size is 422 (archive its style). Archiving an archived product answers it unchanged.

| | |
|---|---|
| Operation id | `products_archive` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `settings:manage`: owner, admin |
| Idempotent | no |
| Success | 200 `ProductOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `product_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/products/<product_id>/archive" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ProductOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `INVALID_STATUS_TRANSITION`, `LISTING_BUSY`, `SUBMISSION_IN_FLIGHT` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `archived_at` | string (date-time) or null | no | When the product was archived (`POST /products/{product_id}/archive`), else null. An archived product is out of `GET /products` (`?archived=true` lists them), its listings are archived and generate answers 409 LISTING_ARCHIVED until it is unarchived. |  |
| `attributes` | map of string to boolean or integer or number or string | no |  |  |
| `brand_name` | string or null | no | SI8: on single reads the effective brand (own, style, else the brand default); on lists the product's own value. |  |
| `brand_name_inherited` | boolean | no | SI8: true when neither the product nor its style holds a brand and the brand default supplied it. Meaningful on single reads only (false on lists). | default `false` |
| `category` | string or null | yes | SI14: null until the seller sets a category. | pattern `^[a-z0-9_]{2,64}$` |
| `category_suggest_enabled` | boolean | no | SI14: whether `POST /products/{product_id}/category-suggestion` can classify the product; while false it answers `unavailable` (hide the button). False on lists. | default `false` |
| `colourways` | array of ColourwayOut | no |  |  |
| `colourways[].colour` | string | yes |  |  |
| `colourways[].colour_sku` | string or null | no |  |  |
| `colourways[].id` | string (uuid) | yes |  |  |
| `country_of_origin` | string or null | no | SI12: own, else the style's, else the brand default on single reads; own on lists. |  |
| `created_at` | string (date-time) | yes |  |  |
| `currency` | string or null | no |  |  |
| `fiber_composition` | array of FibreOut or null | no |  |  |
| `fiber_composition[].fibre` | string | yes |  |  |
| `fiber_composition[].percent` | number | yes |  |  |
| `field_sources` | map of string to FieldSourceOut | no | SI12: per dictionary key, where the value came from; `{}` on lists. |  |
| `gender` | string (enum) or null | no | SI8: the audience; own or the style's on single reads, own on lists. | one of: `women`, `men`, `unisex`, `girls`, `boys`, `baby` |
| `hsn_code` | string or null | no | SI12: own, else the style's on single reads; own on lists. |  |
| `id` | string (uuid) | yes |  |  |
| `identifier_exemption` | boolean | no | SI5: GTIN-exempt. On a style, true only when every live variant is exempt. | default `false` |
| `image_details` | array of ProductImageOut | no |  |  |
| `image_details[].colourway_id` | string (uuid) or null | no |  |  |
| `image_details[].compliance_status` | string (enum) | yes |  | one of: `pending`, `passed`, `failed` |
| `image_details[].fix_unavailable` | string (enum) or null | no | Why a main photo whose checks failed offers no fix: `ai_off` (the white background needs the AI edit, switched off on this server), `not_fixable` (a failed check no candidate can fix: re-export or upload the photo again). Null when `fixes` is not empty, nothing failed or the photo is not the main one. | one of: `ai_off`, `not_fixable` |
| `image_details[].fixes` | array of string (enum) | no |  |  |
| `image_details[].image_id` | string (uuid) | yes |  |  |
| `image_details[].origin` | string (enum) | no |  | one of: `seller`, `generated`, `rendered`; default `"seller"` |
| `image_details[].parent_image_id` | string (uuid) or null | no |  |  |
| `image_details[].photo_match` | PhotoMatchOut or null | no | V1.1: does the photo show this product in its colour; null when it is not checked (the check is off, or the photo is not a product photo that passed its checks). |  |
| `image_details[].photo_match.checked_at` | string (date-time) or null | no |  |  |
| `image_details[].photo_match.colour` | string or null | no | The colour checked; null for a photo every colour shares. |  |
| `image_details[].photo_match.colour_match` | number or null | no |  | min 0; max 1 |
| `image_details[].photo_match.kept` | boolean | no | The seller kept this photo after the question. | default `false` |
| `image_details[].photo_match.kept_at` | string (date-time) or null | no |  |  |
| `image_details[].photo_match.kept_by_user_id` | string (uuid) or null | no |  |  |
| `image_details[].photo_match.product_match` | number or null | no |  | min 0; max 1 |
| `image_details[].photo_match.question` | string or null | no | The seller's question on a `mismatch` or `unsure` photo. |  |
| `image_details[].photo_match.reason` | string or null | no |  |  |
| `image_details[].photo_match.seen_colour` | string or null | no | The colour the check saw. |  |
| `image_details[].photo_match.status` | string (enum) | yes |  | one of: `checking`, `match`, `mismatch`, `unsure`, `failed` |
| `image_details[].position` | integer | yes |  |  |
| `image_details[].role` | string (enum) or null | no | SI12: Back or Close-up. | one of: `back`, `close_up` |
| `image_details[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `image_details[].status` | string | yes |  |  |
| `image_details[].view_expires_at` | string (date-time) or null | no | When to fetch a fresh `view_url`; null with it. |  |
| `image_details[].view_url` | string or null | no | A signed GET of the photo's server-made copy (long side at most 1024 px, no metadata), valid about 10 minutes; null until the photo has been checked. A bearer link: never log or store it. Read the product again before `view_expires_at`. |  |
| `images` | array of string | no |  |  |
| `item` | ItemSizeOut or null | no | Client item 15: the product itself, beside the packed box; own, else the style's on single reads. |  |
| `item.breadth_cm` | number or string or null | no |  |  |
| `item.height_cm` | number or string or null | no |  |  |
| `item.length_cm` | number or string or null | no |  |  |
| `item.weight_g` | integer or null | no |  |  |
| `manufacturer` | PartyOut or null | no | The effective manufacturer (own, style or brand default); null on lists. |  |
| `manufacturer.address_line1` | string or null | no |  |  |
| `manufacturer.address_line2` | string or null | no |  |  |
| `manufacturer.city` | string or null | no |  |  |
| `manufacturer.country_code` | string | no |  | default `"IN"` |
| `manufacturer.gstin` | string or null | no |  |  |
| `manufacturer.id` | string (uuid) | yes |  |  |
| `manufacturer.inherited` | boolean | no | True when the party comes from the brand default. | default `false` |
| `manufacturer.legal_name` | string or null | no |  |  |
| `manufacturer.postal_code` | string or null | no |  |  |
| `manufacturer.state_code` | string or null | no |  |  |
| `mrp` | string or null | no |  |  |
| `package` | PackageOut or null | no | SI12: own, else the style's on single reads; own on lists. |  |
| `package.breadth_cm` | number or string or null | no |  |  |
| `package.height_cm` | number or string or null | no |  |  |
| `package.length_cm` | number or string or null | no |  |  |
| `package.weight_g` | integer or null | no |  |  |
| `package_warnings` | map of string to string | no | Client item 15: the packed box looks unusual for the category (a likely unit slip named when there is one). Never blocks; a box past the category's hard limit is refused with 422 instead. |  |
| `parent_product_id` | string (uuid) or null | no |  |  |
| `photo_facts` | array of PhotoFactOut | no |  |  |
| `photo_facts[].confidence` | number | yes |  |  |
| `photo_facts[].confirmed` | boolean | yes |  |  |
| `photo_facts[].confirmed_at` | string (date-time) or null | no |  |  |
| `photo_facts[].image_id` | string (uuid) | yes |  |  |
| `photo_facts[].key` | string | yes |  |  |
| `photo_facts[].value` | boolean or integer or number or string | yes |  |  |
| `photo_links` | array of PhotoLinkResult | no | G2: the photo links a spreadsheet import named for this product (a style's colour links included, `colourway_id` set) and what became of each; product detail only, empty on lists. Links the seller dismissed are left out. |  |
| `photo_links[].colourway_id` | string (uuid) or null | no | The colour the photo belongs to on a style split by colour. |  |
| `photo_links[].column` | string (enum) | yes |  | one of: `main_image`, `additional_images` |
| `photo_links[].http_status` | integer or null | no |  | min 100; max 599 |
| `photo_links[].image_id` | string (uuid) or null | no |  |  |
| `photo_links[].link_id` | string (uuid) | yes |  |  |
| `photo_links[].message` | string or null | no | The seller sentence for a failed or skipped link (prefix it with Photo N). |  |
| `photo_links[].position` | integer | yes | Which link of the row this is (1 = the first link), for 'Photo N'. | min 1; max 9 |
| `photo_links[].problem` | string (enum) or null | no |  | one of: `not_found`, `not_public`, `not_image`, `unsupported_type`, `too_large`, `too_many_pixels`, `corrupt`, `timeout`, `unreachable`, `blocked_address`, `too_many_redirects`, `server_error`, ... (16 values) |
| `photo_links[].retryable` | boolean | no | A retry (`POST .../photo-links/retry`) would download this link again. | default `false` |
| `photo_links[].status` | string (enum) | yes | `queued` waits to download; `downloading`; `saved` became a product photo (`image_id`, `view`); `failed` could not be used (`problem`, `message`); `skipped` was not downloaded (`problem`: the per-file cap, a photo the seller removed, or a deleted product). | one of: `queued`, `downloading`, `saved`, `failed`, `skipped` |
| `photo_links[].view` | string (enum) or null | no | The view the saved photo holds now (`extra` for a plain additional photo); null until saved, and when the saved photo was removed. | one of: `front`, `back`, `close_up`, `lifestyle`, `size_chart`, `packaging_label`, `extra` |
| `photo_links_pending` | boolean | no | G2: a link is still waiting or downloading (product detail only); poll the product until it is false. Generate is not blocked: it uses the photos present. | default `false` |
| `photo_read` | PhotoReadOut or null | no | The newest photo read; product detail only, null on lists. |  |
| `photo_read.asked` | integer | yes |  | min 0; max 16 |
| `photo_read.at` | string (date-time) | yes |  |  |
| `photo_read.status` | string (enum) | yes |  | one of: `read`, `unchanged`, `failed`, `not_read` |
| `photo_read.written` | integer | yes |  | min 0; max 16 |
| `photo_reading` | boolean | no | V1.1: a photo read on upload is queued or running (product detail only); poll the product until it is false, then `photo_read` and `photo_facts` show the result. | default `false` |
| `photo_views` | array of PhotoViewOut | no | Feedback 7: the photo checklist for the product's category, with what is present; single reads only. Empty on lists and while the checklist is switched off. |  |
| `photo_views[].amazon` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].flipkart` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].image_ids` | array of string (uuid) | no |  |  |
| `photo_views[].label` | string | yes |  |  |
| `photo_views[].requirement` | string (enum) | yes |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].role` | string (enum) or null | no |  | one of: `back`, `close_up` |
| `photo_views[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `photo_views[].status` | string (enum) | yes |  | one of: `present`, `missing`, `invalid` |
| `photo_views[].view` | string (enum) | yes |  | one of: `front`, `back`, `close_up`, `size_chart`, `lifestyle`, `packaging_label` |
| `photo_views[].why` | string | yes | One plain line on why the view helps. |  |
| `product_identifier` | ProductIdentifierOut or null | no | SI5: the barcode (always null on a style). |  |
| `product_identifier.type` | string (enum) | yes |  | one of: `gtin`, `ean`, `upc` |
| `product_identifier.value` | string | yes |  |  |
| `selling_price` | string or null | no |  |  |
| `size_chart` | SizeChart or null | no | A saved size chart. The seller always sends the unit: a read never supplies it, and a read whose unit is `unknown` must be given `cm` or `in` first (else 422 `VALIDATION_FAILED` at `size_chart.unit`). |  |
| `size_chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `size_chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `size_chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `size_chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `size_chart.unit` | string (enum) | yes | Required: `cm` or `in`, chosen by the seller. | one of: `cm`, `in` |
| `size_chart_check` | SizeChartCheckOut or null | no | Feedback 8: the size chart check of a style or standalone; single reads only. Null on lists, on a variant and while the checklist is switched off. |  |
| `size_chart_check.missing_sizes` | array of string | no |  |  |
| `size_chart_check.required` | boolean | yes |  |  |
| `size_chart_check.saved` | boolean | yes |  |  |
| `size_chart_check.unused_sizes` | array of string | no |  |  |
| `size_chart_read_enabled` | boolean | no | SI12: whether `POST /products/{product_id}/size-chart-read` can read the photo; while false it answers `unavailable` (hide the button). False on lists. | default `false` |
| `size_chart_suggestion` | SizeChartSuggestionOut or null | no | SI12: the size-chart read of a style or standalone; null on lists. |  |
| `size_chart_suggestion.chart` | SuggestedSizeChart or null | no | SI12: a chart as read from a size-chart photo. `unit` is `unknown` when the photo prints no unit, or the read unit could not be backed by a printed line: the seller picks one. |  |
| `size_chart_suggestion.chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `size_chart_suggestion.chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `size_chart_suggestion.chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `size_chart_suggestion.chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.unit` | string (enum) | yes |  | one of: `cm`, `in`, `unknown` |
| `size_chart_suggestion.confidence` | number or null | no |  |  |
| `size_chart_suggestion.image_id` | string (uuid) | yes |  |  |
| `size_chart_suggestion.read_at` | string (date-time) or null | no |  |  |
| `size_chart_suggestion.status` | string (enum) | yes |  | one of: `queued`, `reading`, `read`, `unreadable`, `failed`, `unavailable` |
| `size_chart_suggestion.unit_source_line` | string or null | no | The printed line the read unit came from (for example `All measurements in cm`), shown so the seller can confirm the unit; null when `chart.unit` is `unknown`. | max length 160 |
| `size_chart_url` | string or null | no |  |  |
| `size_run` | array of string | no | V1.1: a style's size keys in order (`POST .../size-run` adds to it). |  |
| `sku` | string | yes | 1-64 characters, no whitespace and no `]` (T72; unique per brand). | pattern `^[^\]\s]{1,64}$` |
| `status` | string (enum) | yes |  | one of: `draft`, `active` |
| `style_number` | string or null | no |  |  |
| `suggestions` | SuggestionsOut | no | SI12: values to suggest while the field is empty; empty on lists. |  |
| `suggestions.category` | CategorySuggestionOut or null | no | SI14: the stored category suggestion; null on lists. |  |
| `suggestions.category.at` | string (date-time) or null | no |  |  |
| `suggestions.category.calibration_version` | string or null | no |  |  |
| `suggestions.category.candidates` | array of CategoryCandidateOut | no |  | max items 3 |
| `suggestions.category.candidates[].category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `suggestions.category.candidates[].confidence` | number | yes |  | min 0; max 1 |
| `suggestions.category.candidates[].rationale` | string | yes |  | max length 300 |
| `suggestions.category.looks_like` | string (enum) or null | no |  | one of: `topwear`, `bottomwear`, `ethnic`, `home`, `other` |
| `suggestions.category.not_listed` | boolean | no |  | default `false` |
| `suggestions.category.status` | string (enum) | yes |  | one of: `suggested`, `unavailable`, `failed`, `confirmed`, `overridden` |
| `suggestions.hsn_code` | HsnSuggestionOut or null | no | SI12: a suggested HSN heading from the category; never stored until the seller saves it. |  |
| `suggestions.hsn_code.basis` | const "category" | yes |  |  |
| `suggestions.hsn_code.value` | string | yes |  |  |
| `thumbnail_expires_at` | string (date-time) or null | no | When to fetch a fresh `thumbnail_url`; null with it. |  |
| `thumbnail_url` | string or null | no | A signed GET of the main photo's server-made copy (a variant shows its style's photo of its colour), valid about 10 minutes; on lists and single reads. Null when there is no checked main photo. A bearer link: never log or store it. |  |
| `title` | string | yes |  | min length 1; max length 500 |
| `updated_at` | string (date-time) | yes |  |  |
| `variant_attributes` | map of string to string | no | SI8: a variant's axes (`color`, `size`); `{}` on styles and standalones. |  |
| `variation_theme` | string (enum) or null | no | V1.1: a style's axes; null on a standalone product or a variant. | one of: `size`, `color`, `size_color` |

200 example:

```json
{
  "archived_at": "2026-10-05T09:31:00Z",
  "attributes": {
    "color": "indigo",
    "material": "organic cotton",
    "size": "M"
  },
  "category": "ethnic_wear_kurta_sets",
  "created_at": "2026-10-05T09:30:00Z",
  "id": "0b1c2d3e-0000-4000-8000-000000000101",
  "images": [
    "t/0b1c2d3e-0000-4000-8000-000000000001/img/0b1c2d3e-0000-4000-8000-000000000101/main.jpg"
  ],
  "sku": "FAB-KURTA-001",
  "status": "draft",
  "title": "Organic Cotton Kurta Set",
  "updated_at": "2026-10-05T09:30:00Z"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/products/{product_id}/category-suggestion

**Suggest a category for the seller to confirm.**

Suggest a category for a style or standalone product from its text and photos. 202 names the job (poll the product for `suggestions.category`); 200 `suggested` when the stored suggestion already matches the product's current text, photos and categories (no new job). The category is never set by this call: confirm a candidate with `PATCH /products/{product_id}`. A variant is 422 `FACT_LEVEL_INVALID`. While AI is paused for every brand it is 503 with the pause's code (SI10); past the daily cap 429. While the classifier is switched off (`category_suggest_enabled: false` on the product) it is 200 `unavailable` with no job and nothing spent.

| | |
|---|---|
| Operation id | `products_category_suggest` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `CategorySuggestionAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `product_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/products/<product_id>/category-suggestion" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Done; answered from a result already stored (no new job). | `CategorySuggestionAccepted` |  |  |
| 202 | Success. | `CategorySuggestionAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED`, `FACT_LEVEL_INVALID` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED`, `BUDGET_EXCEEDED` |
| 503 | The marketplace is unavailable; try again. | `ErrorEnvelope` |  | `AI_CREDIT_EXHAUSTED`, `AI_PROVIDER_KEY_INVALID` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `job_id` | string (uuid) or null | no |  |  |
| `product_id` | string (uuid) | yes |  |  |
| `status` | string (enum) | yes |  | one of: `queued`, `suggested`, `unavailable`, `failed`, `confirmed`, `overridden` |

200 example:

```json
{
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
  "status": "queued"
}
```

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `job_id` | string (uuid) or null | no |  |  |
| `product_id` | string (uuid) | yes |  |  |
| `status` | string (enum) | yes |  | one of: `queued`, `suggested`, `unavailable`, `failed`, `confirmed`, `overridden` |

202 example:

```json
{
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
  "status": "queued"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/products/{product_id}/recategorize

**Change the category of a product that has listings; its unpublished listings take the new category and wait for a regenerate (409 when any listing was published).**

Change the category of a product that already has listings. Its unpublished listings take the new category and are superseded until regenerated; a listing the marketplace has seen is never touched (409 INVALID_STATUS_TRANSITION). The same category is 200, nothing written.

| | |
|---|---|
| Operation id | `products_recategorize` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | no |
| Success | 200 `ProductOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `product_id` | path | string (uuid) | yes |  |  |

#### Request body

Content type `application/json`, required. Schema: `RecategorizeIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |

Example (built from the schema; values are placeholders):

```json
{
  "category": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/products/<product_id>/recategorize" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"category":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ProductOut` | `ETag` |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `INVALID_STATUS_TRANSITION`, `LISTING_BUSY` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

Header `ETag` on 200: The current version (of the profile or the listing), a quoted UUID. Send it back as `If-Match` on the next PATCH.

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `archived_at` | string (date-time) or null | no | When the product was archived (`POST /products/{product_id}/archive`), else null. An archived product is out of `GET /products` (`?archived=true` lists them), its listings are archived and generate answers 409 LISTING_ARCHIVED until it is unarchived. |  |
| `attributes` | map of string to boolean or integer or number or string | no |  |  |
| `brand_name` | string or null | no | SI8: on single reads the effective brand (own, style, else the brand default); on lists the product's own value. |  |
| `brand_name_inherited` | boolean | no | SI8: true when neither the product nor its style holds a brand and the brand default supplied it. Meaningful on single reads only (false on lists). | default `false` |
| `category` | string or null | yes | SI14: null until the seller sets a category. | pattern `^[a-z0-9_]{2,64}$` |
| `category_suggest_enabled` | boolean | no | SI14: whether `POST /products/{product_id}/category-suggestion` can classify the product; while false it answers `unavailable` (hide the button). False on lists. | default `false` |
| `colourways` | array of ColourwayOut | no |  |  |
| `colourways[].colour` | string | yes |  |  |
| `colourways[].colour_sku` | string or null | no |  |  |
| `colourways[].id` | string (uuid) | yes |  |  |
| `country_of_origin` | string or null | no | SI12: own, else the style's, else the brand default on single reads; own on lists. |  |
| `created_at` | string (date-time) | yes |  |  |
| `currency` | string or null | no |  |  |
| `fiber_composition` | array of FibreOut or null | no |  |  |
| `fiber_composition[].fibre` | string | yes |  |  |
| `fiber_composition[].percent` | number | yes |  |  |
| `field_sources` | map of string to FieldSourceOut | no | SI12: per dictionary key, where the value came from; `{}` on lists. |  |
| `gender` | string (enum) or null | no | SI8: the audience; own or the style's on single reads, own on lists. | one of: `women`, `men`, `unisex`, `girls`, `boys`, `baby` |
| `hsn_code` | string or null | no | SI12: own, else the style's on single reads; own on lists. |  |
| `id` | string (uuid) | yes |  |  |
| `identifier_exemption` | boolean | no | SI5: GTIN-exempt. On a style, true only when every live variant is exempt. | default `false` |
| `image_details` | array of ProductImageOut | no |  |  |
| `image_details[].colourway_id` | string (uuid) or null | no |  |  |
| `image_details[].compliance_status` | string (enum) | yes |  | one of: `pending`, `passed`, `failed` |
| `image_details[].fix_unavailable` | string (enum) or null | no | Why a main photo whose checks failed offers no fix: `ai_off` (the white background needs the AI edit, switched off on this server), `not_fixable` (a failed check no candidate can fix: re-export or upload the photo again). Null when `fixes` is not empty, nothing failed or the photo is not the main one. | one of: `ai_off`, `not_fixable` |
| `image_details[].fixes` | array of string (enum) | no |  |  |
| `image_details[].image_id` | string (uuid) | yes |  |  |
| `image_details[].origin` | string (enum) | no |  | one of: `seller`, `generated`, `rendered`; default `"seller"` |
| `image_details[].parent_image_id` | string (uuid) or null | no |  |  |
| `image_details[].photo_match` | PhotoMatchOut or null | no | V1.1: does the photo show this product in its colour; null when it is not checked (the check is off, or the photo is not a product photo that passed its checks). |  |
| `image_details[].photo_match.checked_at` | string (date-time) or null | no |  |  |
| `image_details[].photo_match.colour` | string or null | no | The colour checked; null for a photo every colour shares. |  |
| `image_details[].photo_match.colour_match` | number or null | no |  | min 0; max 1 |
| `image_details[].photo_match.kept` | boolean | no | The seller kept this photo after the question. | default `false` |
| `image_details[].photo_match.kept_at` | string (date-time) or null | no |  |  |
| `image_details[].photo_match.kept_by_user_id` | string (uuid) or null | no |  |  |
| `image_details[].photo_match.product_match` | number or null | no |  | min 0; max 1 |
| `image_details[].photo_match.question` | string or null | no | The seller's question on a `mismatch` or `unsure` photo. |  |
| `image_details[].photo_match.reason` | string or null | no |  |  |
| `image_details[].photo_match.seen_colour` | string or null | no | The colour the check saw. |  |
| `image_details[].photo_match.status` | string (enum) | yes |  | one of: `checking`, `match`, `mismatch`, `unsure`, `failed` |
| `image_details[].position` | integer | yes |  |  |
| `image_details[].role` | string (enum) or null | no | SI12: Back or Close-up. | one of: `back`, `close_up` |
| `image_details[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `image_details[].status` | string | yes |  |  |
| `image_details[].view_expires_at` | string (date-time) or null | no | When to fetch a fresh `view_url`; null with it. |  |
| `image_details[].view_url` | string or null | no | A signed GET of the photo's server-made copy (long side at most 1024 px, no metadata), valid about 10 minutes; null until the photo has been checked. A bearer link: never log or store it. Read the product again before `view_expires_at`. |  |
| `images` | array of string | no |  |  |
| `item` | ItemSizeOut or null | no | Client item 15: the product itself, beside the packed box; own, else the style's on single reads. |  |
| `item.breadth_cm` | number or string or null | no |  |  |
| `item.height_cm` | number or string or null | no |  |  |
| `item.length_cm` | number or string or null | no |  |  |
| `item.weight_g` | integer or null | no |  |  |
| `manufacturer` | PartyOut or null | no | The effective manufacturer (own, style or brand default); null on lists. |  |
| `manufacturer.address_line1` | string or null | no |  |  |
| `manufacturer.address_line2` | string or null | no |  |  |
| `manufacturer.city` | string or null | no |  |  |
| `manufacturer.country_code` | string | no |  | default `"IN"` |
| `manufacturer.gstin` | string or null | no |  |  |
| `manufacturer.id` | string (uuid) | yes |  |  |
| `manufacturer.inherited` | boolean | no | True when the party comes from the brand default. | default `false` |
| `manufacturer.legal_name` | string or null | no |  |  |
| `manufacturer.postal_code` | string or null | no |  |  |
| `manufacturer.state_code` | string or null | no |  |  |
| `mrp` | string or null | no |  |  |
| `package` | PackageOut or null | no | SI12: own, else the style's on single reads; own on lists. |  |
| `package.breadth_cm` | number or string or null | no |  |  |
| `package.height_cm` | number or string or null | no |  |  |
| `package.length_cm` | number or string or null | no |  |  |
| `package.weight_g` | integer or null | no |  |  |
| `package_warnings` | map of string to string | no | Client item 15: the packed box looks unusual for the category (a likely unit slip named when there is one). Never blocks; a box past the category's hard limit is refused with 422 instead. |  |
| `parent_product_id` | string (uuid) or null | no |  |  |
| `photo_facts` | array of PhotoFactOut | no |  |  |
| `photo_facts[].confidence` | number | yes |  |  |
| `photo_facts[].confirmed` | boolean | yes |  |  |
| `photo_facts[].confirmed_at` | string (date-time) or null | no |  |  |
| `photo_facts[].image_id` | string (uuid) | yes |  |  |
| `photo_facts[].key` | string | yes |  |  |
| `photo_facts[].value` | boolean or integer or number or string | yes |  |  |
| `photo_links` | array of PhotoLinkResult | no | G2: the photo links a spreadsheet import named for this product (a style's colour links included, `colourway_id` set) and what became of each; product detail only, empty on lists. Links the seller dismissed are left out. |  |
| `photo_links[].colourway_id` | string (uuid) or null | no | The colour the photo belongs to on a style split by colour. |  |
| `photo_links[].column` | string (enum) | yes |  | one of: `main_image`, `additional_images` |
| `photo_links[].http_status` | integer or null | no |  | min 100; max 599 |
| `photo_links[].image_id` | string (uuid) or null | no |  |  |
| `photo_links[].link_id` | string (uuid) | yes |  |  |
| `photo_links[].message` | string or null | no | The seller sentence for a failed or skipped link (prefix it with Photo N). |  |
| `photo_links[].position` | integer | yes | Which link of the row this is (1 = the first link), for 'Photo N'. | min 1; max 9 |
| `photo_links[].problem` | string (enum) or null | no |  | one of: `not_found`, `not_public`, `not_image`, `unsupported_type`, `too_large`, `too_many_pixels`, `corrupt`, `timeout`, `unreachable`, `blocked_address`, `too_many_redirects`, `server_error`, ... (16 values) |
| `photo_links[].retryable` | boolean | no | A retry (`POST .../photo-links/retry`) would download this link again. | default `false` |
| `photo_links[].status` | string (enum) | yes | `queued` waits to download; `downloading`; `saved` became a product photo (`image_id`, `view`); `failed` could not be used (`problem`, `message`); `skipped` was not downloaded (`problem`: the per-file cap, a photo the seller removed, or a deleted product). | one of: `queued`, `downloading`, `saved`, `failed`, `skipped` |
| `photo_links[].view` | string (enum) or null | no | The view the saved photo holds now (`extra` for a plain additional photo); null until saved, and when the saved photo was removed. | one of: `front`, `back`, `close_up`, `lifestyle`, `size_chart`, `packaging_label`, `extra` |
| `photo_links_pending` | boolean | no | G2: a link is still waiting or downloading (product detail only); poll the product until it is false. Generate is not blocked: it uses the photos present. | default `false` |
| `photo_read` | PhotoReadOut or null | no | The newest photo read; product detail only, null on lists. |  |
| `photo_read.asked` | integer | yes |  | min 0; max 16 |
| `photo_read.at` | string (date-time) | yes |  |  |
| `photo_read.status` | string (enum) | yes |  | one of: `read`, `unchanged`, `failed`, `not_read` |
| `photo_read.written` | integer | yes |  | min 0; max 16 |
| `photo_reading` | boolean | no | V1.1: a photo read on upload is queued or running (product detail only); poll the product until it is false, then `photo_read` and `photo_facts` show the result. | default `false` |
| `photo_views` | array of PhotoViewOut | no | Feedback 7: the photo checklist for the product's category, with what is present; single reads only. Empty on lists and while the checklist is switched off. |  |
| `photo_views[].amazon` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].flipkart` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].image_ids` | array of string (uuid) | no |  |  |
| `photo_views[].label` | string | yes |  |  |
| `photo_views[].requirement` | string (enum) | yes |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].role` | string (enum) or null | no |  | one of: `back`, `close_up` |
| `photo_views[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `photo_views[].status` | string (enum) | yes |  | one of: `present`, `missing`, `invalid` |
| `photo_views[].view` | string (enum) | yes |  | one of: `front`, `back`, `close_up`, `size_chart`, `lifestyle`, `packaging_label` |
| `photo_views[].why` | string | yes | One plain line on why the view helps. |  |
| `product_identifier` | ProductIdentifierOut or null | no | SI5: the barcode (always null on a style). |  |
| `product_identifier.type` | string (enum) | yes |  | one of: `gtin`, `ean`, `upc` |
| `product_identifier.value` | string | yes |  |  |
| `selling_price` | string or null | no |  |  |
| `size_chart` | SizeChart or null | no | A saved size chart. The seller always sends the unit: a read never supplies it, and a read whose unit is `unknown` must be given `cm` or `in` first (else 422 `VALIDATION_FAILED` at `size_chart.unit`). |  |
| `size_chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `size_chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `size_chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `size_chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `size_chart.unit` | string (enum) | yes | Required: `cm` or `in`, chosen by the seller. | one of: `cm`, `in` |
| `size_chart_check` | SizeChartCheckOut or null | no | Feedback 8: the size chart check of a style or standalone; single reads only. Null on lists, on a variant and while the checklist is switched off. |  |
| `size_chart_check.missing_sizes` | array of string | no |  |  |
| `size_chart_check.required` | boolean | yes |  |  |
| `size_chart_check.saved` | boolean | yes |  |  |
| `size_chart_check.unused_sizes` | array of string | no |  |  |
| `size_chart_read_enabled` | boolean | no | SI12: whether `POST /products/{product_id}/size-chart-read` can read the photo; while false it answers `unavailable` (hide the button). False on lists. | default `false` |
| `size_chart_suggestion` | SizeChartSuggestionOut or null | no | SI12: the size-chart read of a style or standalone; null on lists. |  |
| `size_chart_suggestion.chart` | SuggestedSizeChart or null | no | SI12: a chart as read from a size-chart photo. `unit` is `unknown` when the photo prints no unit, or the read unit could not be backed by a printed line: the seller picks one. |  |
| `size_chart_suggestion.chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `size_chart_suggestion.chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `size_chart_suggestion.chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `size_chart_suggestion.chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.unit` | string (enum) | yes |  | one of: `cm`, `in`, `unknown` |
| `size_chart_suggestion.confidence` | number or null | no |  |  |
| `size_chart_suggestion.image_id` | string (uuid) | yes |  |  |
| `size_chart_suggestion.read_at` | string (date-time) or null | no |  |  |
| `size_chart_suggestion.status` | string (enum) | yes |  | one of: `queued`, `reading`, `read`, `unreadable`, `failed`, `unavailable` |
| `size_chart_suggestion.unit_source_line` | string or null | no | The printed line the read unit came from (for example `All measurements in cm`), shown so the seller can confirm the unit; null when `chart.unit` is `unknown`. | max length 160 |
| `size_chart_url` | string or null | no |  |  |
| `size_run` | array of string | no | V1.1: a style's size keys in order (`POST .../size-run` adds to it). |  |
| `sku` | string | yes | 1-64 characters, no whitespace and no `]` (T72; unique per brand). | pattern `^[^\]\s]{1,64}$` |
| `status` | string (enum) | yes |  | one of: `draft`, `active` |
| `style_number` | string or null | no |  |  |
| `suggestions` | SuggestionsOut | no | SI12: values to suggest while the field is empty; empty on lists. |  |
| `suggestions.category` | CategorySuggestionOut or null | no | SI14: the stored category suggestion; null on lists. |  |
| `suggestions.category.at` | string (date-time) or null | no |  |  |
| `suggestions.category.calibration_version` | string or null | no |  |  |
| `suggestions.category.candidates` | array of CategoryCandidateOut | no |  | max items 3 |
| `suggestions.category.candidates[].category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `suggestions.category.candidates[].confidence` | number | yes |  | min 0; max 1 |
| `suggestions.category.candidates[].rationale` | string | yes |  | max length 300 |
| `suggestions.category.looks_like` | string (enum) or null | no |  | one of: `topwear`, `bottomwear`, `ethnic`, `home`, `other` |
| `suggestions.category.not_listed` | boolean | no |  | default `false` |
| `suggestions.category.status` | string (enum) | yes |  | one of: `suggested`, `unavailable`, `failed`, `confirmed`, `overridden` |
| `suggestions.hsn_code` | HsnSuggestionOut or null | no | SI12: a suggested HSN heading from the category; never stored until the seller saves it. |  |
| `suggestions.hsn_code.basis` | const "category" | yes |  |  |
| `suggestions.hsn_code.value` | string | yes |  |  |
| `thumbnail_expires_at` | string (date-time) or null | no | When to fetch a fresh `thumbnail_url`; null with it. |  |
| `thumbnail_url` | string or null | no | A signed GET of the main photo's server-made copy (a variant shows its style's photo of its colour), valid about 10 minutes; on lists and single reads. Null when there is no checked main photo. A bearer link: never log or store it. |  |
| `title` | string | yes |  | min length 1; max length 500 |
| `updated_at` | string (date-time) | yes |  |  |
| `variant_attributes` | map of string to string | no | SI8: a variant's axes (`color`, `size`); `{}` on styles and standalones. |  |
| `variation_theme` | string (enum) or null | no | V1.1: a style's axes; null on a standalone product or a variant. | one of: `size`, `color`, `size_color` |

200 example:

```json
{
  "attributes": {
    "color": "indigo",
    "material": "organic cotton",
    "size": "M"
  },
  "category": "ethnic_wear_kurta_sets",
  "created_at": "2026-10-05T09:30:00Z",
  "id": "0b1c2d3e-0000-4000-8000-000000000101",
  "images": [
    "t/0b1c2d3e-0000-4000-8000-000000000001/img/0b1c2d3e-0000-4000-8000-000000000101/main.jpg"
  ],
  "sku": "FAB-KURTA-001",
  "status": "draft",
  "title": "Organic Cotton Kurta Set",
  "updated_at": "2026-10-05T09:30:00Z"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/products/{product_id}/size-chart-read

**Read the size-chart photo into a suggestion.**

Read the product's size-chart photo (a style or standalone product) into a suggestion. 202 names the job (poll the product for `size_chart_suggestion`); 200 answers a photo already read (`read` or `unreadable`) with no new job. Nothing is saved as a fact: save the edited chart with `PATCH /products/{product_id}` and `size_chart_image_id`. A variant is 422 `FACT_LEVEL_INVALID`, no size-chart photo 422, a photo still being checked 409. While AI is paused for every brand it is 503 with the pause's code (SI10); past the daily cap 429. While the read is switched off (`size_chart_read_enabled: false` on the product) it is 200 `unavailable` with no job and nothing spent.

| | |
|---|---|
| Operation id | `size_chart_read_create` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `SizeChartReadOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `product_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/products/<product_id>/size-chart-read" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Done; answered from a result already stored (no new job). | `SizeChartReadOut` |  |  |
| 202 | Success. | `SizeChartReadOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED`, `FACT_LEVEL_INVALID` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED`, `BUDGET_EXCEEDED` |
| 503 | The marketplace is unavailable; try again. | `ErrorEnvelope` |  | `AI_CREDIT_EXHAUSTED`, `AI_PROVIDER_KEY_INVALID` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `image_id` | string (uuid) | yes |  |  |
| `job_id` | string (uuid) or null | no |  |  |
| `poll_url` | string or null | no |  |  |
| `status` | string (enum) | yes |  | one of: `queued`, `reading`, `read`, `unreadable`, `failed`, `unavailable` |

200 example:

```json
{
  "image_id": "0b1c2d3e-0000-4000-8000-000000000501",
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301",
  "status": "queued"
}
```

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `image_id` | string (uuid) | yes |  |  |
| `job_id` | string (uuid) or null | no |  |  |
| `poll_url` | string or null | no |  |  |
| `status` | string (enum) | yes |  | one of: `queued`, `reading`, `read`, `unreadable`, `failed`, `unavailable` |

202 example:

```json
{
  "image_id": "0b1c2d3e-0000-4000-8000-000000000501",
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301",
  "status": "queued"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/products/{product_id}/size-run

**Make the size variants from the saved size chart.**

Make one variant per size the seller ticked, each a row of the saved size chart (save the chart first with `PATCH /products/{product_id}`). A standalone product becomes a size style; a style keeps its sizes and gains the new ones. SKUs are `<style sku>-<SIZE>`. 201 with the variants made; 200 with none when every size exists. A variant is 422 `FACT_LEVEL_INVALID`; a style split by colour, or a standalone holding a barcode, stock reference or its own size, is 422 `VARIATION_INVALID`; a size not on the chart 422 at `sizes[i]`; a taken SKU 409 `SKU_CONFLICT`; a listing the marketplace has seen 409 `INVALID_STATUS_TRANSITION`; a generating listing 409 `LISTING_BUSY`. An unpublished listing written for the old family waits for a regenerate (an approval is voided).

| | |
|---|---|
| Operation id | `products_size_run_create` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `SizeRunOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `product_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `SizeRunIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `sizes` | array of string | yes |  | min items 1; max items 40 |

Example (built from the schema; values are placeholders):

```json
{
  "sizes": [
    "string"
  ]
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/products/<product_id>/size-run" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"sizes":["string"]}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Done; answered from a result already stored (no new job). | `SizeRunOut` |  |  |
| 201 | Success. | `SizeRunOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `SKU_CONFLICT`, `INVALID_STATUS_TRANSITION`, `LISTING_BUSY` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED`, `FACT_LEVEL_INVALID`, `VARIATION_INVALID` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `created` | array of SizeRunVariantOut | yes |  |  |
| `created[].id` | string (uuid) | yes |  |  |
| `created[].size` | string | yes | The size as the chart spells it. |  |
| `created[].sku` | string | yes | `<style sku>-<SIZE>`. |  |
| `product_id` | string (uuid) | yes |  |  |
| `size_run` | array of string | yes | The style's size keys, in order. |  |
| `variation_theme` | const "size" | yes |  |  |

200 example:

```json
{
  "created": [
    {
      "id": "0b1c2d3e-0000-4000-8000-000000000102",
      "size": "S",
      "sku": "KURTA-001-S"
    },
    {
      "id": "0b1c2d3e-0000-4000-8000-000000000103",
      "size": "M",
      "sku": "KURTA-001-M"
    }
  ],
  "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
  "size_run": [
    "s",
    "m"
  ],
  "variation_theme": "size"
}
```

**201 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `created` | array of SizeRunVariantOut | yes |  |  |
| `created[].id` | string (uuid) | yes |  |  |
| `created[].size` | string | yes | The size as the chart spells it. |  |
| `created[].sku` | string | yes | `<style sku>-<SIZE>`. |  |
| `product_id` | string (uuid) | yes |  |  |
| `size_run` | array of string | yes | The style's size keys, in order. |  |
| `variation_theme` | const "size" | yes |  |  |

201 example:

```json
{
  "created": [
    {
      "id": "0b1c2d3e-0000-4000-8000-000000000102",
      "size": "S",
      "sku": "KURTA-001-S"
    },
    {
      "id": "0b1c2d3e-0000-4000-8000-000000000103",
      "size": "M",
      "sku": "KURTA-001-M"
    }
  ],
  "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
  "size_run": [
    "s",
    "m"
  ],
  "variation_theme": "size"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/products/{product_id}/unarchive

**Bring an archived product and its listings back.**

Bring an archived product back: it is in the product list again and its listings can be drafted, edited and approved again. Its closed questions stay closed. A product that is not archived answers unchanged; a size is 422.

| | |
|---|---|
| Operation id | `products_unarchive` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `settings:manage`: owner, admin |
| Idempotent | no |
| Success | 200 `ProductOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `product_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/products/<product_id>/unarchive" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ProductOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `archived_at` | string (date-time) or null | no | When the product was archived (`POST /products/{product_id}/archive`), else null. An archived product is out of `GET /products` (`?archived=true` lists them), its listings are archived and generate answers 409 LISTING_ARCHIVED until it is unarchived. |  |
| `attributes` | map of string to boolean or integer or number or string | no |  |  |
| `brand_name` | string or null | no | SI8: on single reads the effective brand (own, style, else the brand default); on lists the product's own value. |  |
| `brand_name_inherited` | boolean | no | SI8: true when neither the product nor its style holds a brand and the brand default supplied it. Meaningful on single reads only (false on lists). | default `false` |
| `category` | string or null | yes | SI14: null until the seller sets a category. | pattern `^[a-z0-9_]{2,64}$` |
| `category_suggest_enabled` | boolean | no | SI14: whether `POST /products/{product_id}/category-suggestion` can classify the product; while false it answers `unavailable` (hide the button). False on lists. | default `false` |
| `colourways` | array of ColourwayOut | no |  |  |
| `colourways[].colour` | string | yes |  |  |
| `colourways[].colour_sku` | string or null | no |  |  |
| `colourways[].id` | string (uuid) | yes |  |  |
| `country_of_origin` | string or null | no | SI12: own, else the style's, else the brand default on single reads; own on lists. |  |
| `created_at` | string (date-time) | yes |  |  |
| `currency` | string or null | no |  |  |
| `fiber_composition` | array of FibreOut or null | no |  |  |
| `fiber_composition[].fibre` | string | yes |  |  |
| `fiber_composition[].percent` | number | yes |  |  |
| `field_sources` | map of string to FieldSourceOut | no | SI12: per dictionary key, where the value came from; `{}` on lists. |  |
| `gender` | string (enum) or null | no | SI8: the audience; own or the style's on single reads, own on lists. | one of: `women`, `men`, `unisex`, `girls`, `boys`, `baby` |
| `hsn_code` | string or null | no | SI12: own, else the style's on single reads; own on lists. |  |
| `id` | string (uuid) | yes |  |  |
| `identifier_exemption` | boolean | no | SI5: GTIN-exempt. On a style, true only when every live variant is exempt. | default `false` |
| `image_details` | array of ProductImageOut | no |  |  |
| `image_details[].colourway_id` | string (uuid) or null | no |  |  |
| `image_details[].compliance_status` | string (enum) | yes |  | one of: `pending`, `passed`, `failed` |
| `image_details[].fix_unavailable` | string (enum) or null | no | Why a main photo whose checks failed offers no fix: `ai_off` (the white background needs the AI edit, switched off on this server), `not_fixable` (a failed check no candidate can fix: re-export or upload the photo again). Null when `fixes` is not empty, nothing failed or the photo is not the main one. | one of: `ai_off`, `not_fixable` |
| `image_details[].fixes` | array of string (enum) | no |  |  |
| `image_details[].image_id` | string (uuid) | yes |  |  |
| `image_details[].origin` | string (enum) | no |  | one of: `seller`, `generated`, `rendered`; default `"seller"` |
| `image_details[].parent_image_id` | string (uuid) or null | no |  |  |
| `image_details[].photo_match` | PhotoMatchOut or null | no | V1.1: does the photo show this product in its colour; null when it is not checked (the check is off, or the photo is not a product photo that passed its checks). |  |
| `image_details[].photo_match.checked_at` | string (date-time) or null | no |  |  |
| `image_details[].photo_match.colour` | string or null | no | The colour checked; null for a photo every colour shares. |  |
| `image_details[].photo_match.colour_match` | number or null | no |  | min 0; max 1 |
| `image_details[].photo_match.kept` | boolean | no | The seller kept this photo after the question. | default `false` |
| `image_details[].photo_match.kept_at` | string (date-time) or null | no |  |  |
| `image_details[].photo_match.kept_by_user_id` | string (uuid) or null | no |  |  |
| `image_details[].photo_match.product_match` | number or null | no |  | min 0; max 1 |
| `image_details[].photo_match.question` | string or null | no | The seller's question on a `mismatch` or `unsure` photo. |  |
| `image_details[].photo_match.reason` | string or null | no |  |  |
| `image_details[].photo_match.seen_colour` | string or null | no | The colour the check saw. |  |
| `image_details[].photo_match.status` | string (enum) | yes |  | one of: `checking`, `match`, `mismatch`, `unsure`, `failed` |
| `image_details[].position` | integer | yes |  |  |
| `image_details[].role` | string (enum) or null | no | SI12: Back or Close-up. | one of: `back`, `close_up` |
| `image_details[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `image_details[].status` | string | yes |  |  |
| `image_details[].view_expires_at` | string (date-time) or null | no | When to fetch a fresh `view_url`; null with it. |  |
| `image_details[].view_url` | string or null | no | A signed GET of the photo's server-made copy (long side at most 1024 px, no metadata), valid about 10 minutes; null until the photo has been checked. A bearer link: never log or store it. Read the product again before `view_expires_at`. |  |
| `images` | array of string | no |  |  |
| `item` | ItemSizeOut or null | no | Client item 15: the product itself, beside the packed box; own, else the style's on single reads. |  |
| `item.breadth_cm` | number or string or null | no |  |  |
| `item.height_cm` | number or string or null | no |  |  |
| `item.length_cm` | number or string or null | no |  |  |
| `item.weight_g` | integer or null | no |  |  |
| `manufacturer` | PartyOut or null | no | The effective manufacturer (own, style or brand default); null on lists. |  |
| `manufacturer.address_line1` | string or null | no |  |  |
| `manufacturer.address_line2` | string or null | no |  |  |
| `manufacturer.city` | string or null | no |  |  |
| `manufacturer.country_code` | string | no |  | default `"IN"` |
| `manufacturer.gstin` | string or null | no |  |  |
| `manufacturer.id` | string (uuid) | yes |  |  |
| `manufacturer.inherited` | boolean | no | True when the party comes from the brand default. | default `false` |
| `manufacturer.legal_name` | string or null | no |  |  |
| `manufacturer.postal_code` | string or null | no |  |  |
| `manufacturer.state_code` | string or null | no |  |  |
| `mrp` | string or null | no |  |  |
| `package` | PackageOut or null | no | SI12: own, else the style's on single reads; own on lists. |  |
| `package.breadth_cm` | number or string or null | no |  |  |
| `package.height_cm` | number or string or null | no |  |  |
| `package.length_cm` | number or string or null | no |  |  |
| `package.weight_g` | integer or null | no |  |  |
| `package_warnings` | map of string to string | no | Client item 15: the packed box looks unusual for the category (a likely unit slip named when there is one). Never blocks; a box past the category's hard limit is refused with 422 instead. |  |
| `parent_product_id` | string (uuid) or null | no |  |  |
| `photo_facts` | array of PhotoFactOut | no |  |  |
| `photo_facts[].confidence` | number | yes |  |  |
| `photo_facts[].confirmed` | boolean | yes |  |  |
| `photo_facts[].confirmed_at` | string (date-time) or null | no |  |  |
| `photo_facts[].image_id` | string (uuid) | yes |  |  |
| `photo_facts[].key` | string | yes |  |  |
| `photo_facts[].value` | boolean or integer or number or string | yes |  |  |
| `photo_links` | array of PhotoLinkResult | no | G2: the photo links a spreadsheet import named for this product (a style's colour links included, `colourway_id` set) and what became of each; product detail only, empty on lists. Links the seller dismissed are left out. |  |
| `photo_links[].colourway_id` | string (uuid) or null | no | The colour the photo belongs to on a style split by colour. |  |
| `photo_links[].column` | string (enum) | yes |  | one of: `main_image`, `additional_images` |
| `photo_links[].http_status` | integer or null | no |  | min 100; max 599 |
| `photo_links[].image_id` | string (uuid) or null | no |  |  |
| `photo_links[].link_id` | string (uuid) | yes |  |  |
| `photo_links[].message` | string or null | no | The seller sentence for a failed or skipped link (prefix it with Photo N). |  |
| `photo_links[].position` | integer | yes | Which link of the row this is (1 = the first link), for 'Photo N'. | min 1; max 9 |
| `photo_links[].problem` | string (enum) or null | no |  | one of: `not_found`, `not_public`, `not_image`, `unsupported_type`, `too_large`, `too_many_pixels`, `corrupt`, `timeout`, `unreachable`, `blocked_address`, `too_many_redirects`, `server_error`, ... (16 values) |
| `photo_links[].retryable` | boolean | no | A retry (`POST .../photo-links/retry`) would download this link again. | default `false` |
| `photo_links[].status` | string (enum) | yes | `queued` waits to download; `downloading`; `saved` became a product photo (`image_id`, `view`); `failed` could not be used (`problem`, `message`); `skipped` was not downloaded (`problem`: the per-file cap, a photo the seller removed, or a deleted product). | one of: `queued`, `downloading`, `saved`, `failed`, `skipped` |
| `photo_links[].view` | string (enum) or null | no | The view the saved photo holds now (`extra` for a plain additional photo); null until saved, and when the saved photo was removed. | one of: `front`, `back`, `close_up`, `lifestyle`, `size_chart`, `packaging_label`, `extra` |
| `photo_links_pending` | boolean | no | G2: a link is still waiting or downloading (product detail only); poll the product until it is false. Generate is not blocked: it uses the photos present. | default `false` |
| `photo_read` | PhotoReadOut or null | no | The newest photo read; product detail only, null on lists. |  |
| `photo_read.asked` | integer | yes |  | min 0; max 16 |
| `photo_read.at` | string (date-time) | yes |  |  |
| `photo_read.status` | string (enum) | yes |  | one of: `read`, `unchanged`, `failed`, `not_read` |
| `photo_read.written` | integer | yes |  | min 0; max 16 |
| `photo_reading` | boolean | no | V1.1: a photo read on upload is queued or running (product detail only); poll the product until it is false, then `photo_read` and `photo_facts` show the result. | default `false` |
| `photo_views` | array of PhotoViewOut | no | Feedback 7: the photo checklist for the product's category, with what is present; single reads only. Empty on lists and while the checklist is switched off. |  |
| `photo_views[].amazon` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].flipkart` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].image_ids` | array of string (uuid) | no |  |  |
| `photo_views[].label` | string | yes |  |  |
| `photo_views[].requirement` | string (enum) | yes |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].role` | string (enum) or null | no |  | one of: `back`, `close_up` |
| `photo_views[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `photo_views[].status` | string (enum) | yes |  | one of: `present`, `missing`, `invalid` |
| `photo_views[].view` | string (enum) | yes |  | one of: `front`, `back`, `close_up`, `size_chart`, `lifestyle`, `packaging_label` |
| `photo_views[].why` | string | yes | One plain line on why the view helps. |  |
| `product_identifier` | ProductIdentifierOut or null | no | SI5: the barcode (always null on a style). |  |
| `product_identifier.type` | string (enum) | yes |  | one of: `gtin`, `ean`, `upc` |
| `product_identifier.value` | string | yes |  |  |
| `selling_price` | string or null | no |  |  |
| `size_chart` | SizeChart or null | no | A saved size chart. The seller always sends the unit: a read never supplies it, and a read whose unit is `unknown` must be given `cm` or `in` first (else 422 `VALIDATION_FAILED` at `size_chart.unit`). |  |
| `size_chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `size_chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `size_chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `size_chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `size_chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `size_chart.unit` | string (enum) | yes | Required: `cm` or `in`, chosen by the seller. | one of: `cm`, `in` |
| `size_chart_check` | SizeChartCheckOut or null | no | Feedback 8: the size chart check of a style or standalone; single reads only. Null on lists, on a variant and while the checklist is switched off. |  |
| `size_chart_check.missing_sizes` | array of string | no |  |  |
| `size_chart_check.required` | boolean | yes |  |  |
| `size_chart_check.saved` | boolean | yes |  |  |
| `size_chart_check.unused_sizes` | array of string | no |  |  |
| `size_chart_read_enabled` | boolean | no | SI12: whether `POST /products/{product_id}/size-chart-read` can read the photo; while false it answers `unavailable` (hide the button). False on lists. | default `false` |
| `size_chart_suggestion` | SizeChartSuggestionOut or null | no | SI12: the size-chart read of a style or standalone; null on lists. |  |
| `size_chart_suggestion.chart` | SuggestedSizeChart or null | no | SI12: a chart as read from a size-chart photo. `unit` is `unknown` when the photo prints no unit, or the read unit could not be backed by a printed line: the seller picks one. |  |
| `size_chart_suggestion.chart.basis` | string (enum) | yes |  | one of: `garment`, `body` |
| `size_chart_suggestion.chart.rows` | array of SizeChartRow | yes |  | min items 1; max items 40 |
| `size_chart_suggestion.chart.rows[].chest` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].hip` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].inseam` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].length` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].shoulder` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].size` | string | yes |  | min length 1; max length 20 |
| `size_chart_suggestion.chart.rows[].sleeve` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.rows[].waist` | number or null | no |  | max 500; greater than 0 |
| `size_chart_suggestion.chart.unit` | string (enum) | yes |  | one of: `cm`, `in`, `unknown` |
| `size_chart_suggestion.confidence` | number or null | no |  |  |
| `size_chart_suggestion.image_id` | string (uuid) | yes |  |  |
| `size_chart_suggestion.read_at` | string (date-time) or null | no |  |  |
| `size_chart_suggestion.status` | string (enum) | yes |  | one of: `queued`, `reading`, `read`, `unreadable`, `failed`, `unavailable` |
| `size_chart_suggestion.unit_source_line` | string or null | no | The printed line the read unit came from (for example `All measurements in cm`), shown so the seller can confirm the unit; null when `chart.unit` is `unknown`. | max length 160 |
| `size_chart_url` | string or null | no |  |  |
| `size_run` | array of string | no | V1.1: a style's size keys in order (`POST .../size-run` adds to it). |  |
| `sku` | string | yes | 1-64 characters, no whitespace and no `]` (T72; unique per brand). | pattern `^[^\]\s]{1,64}$` |
| `status` | string (enum) | yes |  | one of: `draft`, `active` |
| `style_number` | string or null | no |  |  |
| `suggestions` | SuggestionsOut | no | SI12: values to suggest while the field is empty; empty on lists. |  |
| `suggestions.category` | CategorySuggestionOut or null | no | SI14: the stored category suggestion; null on lists. |  |
| `suggestions.category.at` | string (date-time) or null | no |  |  |
| `suggestions.category.calibration_version` | string or null | no |  |  |
| `suggestions.category.candidates` | array of CategoryCandidateOut | no |  | max items 3 |
| `suggestions.category.candidates[].category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `suggestions.category.candidates[].confidence` | number | yes |  | min 0; max 1 |
| `suggestions.category.candidates[].rationale` | string | yes |  | max length 300 |
| `suggestions.category.looks_like` | string (enum) or null | no |  | one of: `topwear`, `bottomwear`, `ethnic`, `home`, `other` |
| `suggestions.category.not_listed` | boolean | no |  | default `false` |
| `suggestions.category.status` | string (enum) | yes |  | one of: `suggested`, `unavailable`, `failed`, `confirmed`, `overridden` |
| `suggestions.hsn_code` | HsnSuggestionOut or null | no | SI12: a suggested HSN heading from the category; never stored until the seller saves it. |  |
| `suggestions.hsn_code.basis` | const "category" | yes |  |  |
| `suggestions.hsn_code.value` | string | yes |  |  |
| `thumbnail_expires_at` | string (date-time) or null | no | When to fetch a fresh `thumbnail_url`; null with it. |  |
| `thumbnail_url` | string or null | no | A signed GET of the main photo's server-made copy (a variant shows its style's photo of its colour), valid about 10 minutes; on lists and single reads. Null when there is no checked main photo. A bearer link: never log or store it. |  |
| `title` | string | yes |  | min length 1; max length 500 |
| `updated_at` | string (date-time) | yes |  |  |
| `variant_attributes` | map of string to string | no | SI8: a variant's axes (`color`, `size`); `{}` on styles and standalones. |  |
| `variation_theme` | string (enum) or null | no | V1.1: a style's axes; null on a standalone product or a variant. | one of: `size`, `color`, `size_color` |

200 example:

```json
{
  "attributes": {
    "color": "indigo",
    "material": "organic cotton",
    "size": "M"
  },
  "category": "ethnic_wear_kurta_sets",
  "created_at": "2026-10-05T09:30:00Z",
  "id": "0b1c2d3e-0000-4000-8000-000000000101",
  "images": [
    "t/0b1c2d3e-0000-4000-8000-000000000001/img/0b1c2d3e-0000-4000-8000-000000000101/main.jpg"
  ],
  "sku": "FAB-KURTA-001",
  "status": "draft",
  "title": "Organic Cotton Kurta Set",
  "updated_at": "2026-10-05T09:30:00Z"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/skus/availability

**Whether a SKU is free in this brand.**

Whether `sku` is free in this brand. Styles and variants share one set of SKUs, and a deleted product's SKU stays taken (`deleted: true`). A taken SKU names the product holding it. Another brand's SKUs never count.

| | |
|---|---|
| Operation id | `skus_availability` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `SkuAvailabilityOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `sku` | query | string | yes |  | max length 64; pattern `^[^\]\s\x00]{1,64}$` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/skus/availability?sku=<sku>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `SkuAvailabilityOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `available` | boolean | yes |  |  |
| `deleted` | boolean | no |  | default `false` |
| `family_role` | string (enum) or null | no | Set when the SKU belongs to a family, deleted or not: `style` (the style of a family with sizes or colours) or `variant` (one of its sizes or colours). A CSV row with a variant's SKU needs its `parent_style_id`; a family's style is sent with its variants. Null for a standalone product or a free SKU. | one of: `style`, `variant` |
| `is_variant` | boolean | no |  | default `false` |
| `product_id` | string (uuid) or null | no |  |  |
| `sku` | string | yes | 1-64 characters, no whitespace and no `]` (T72; unique per brand). | pattern `^[^\]\s]{1,64}$` |
| `title` | string or null | no |  | max length 500 |

200 example:

```json
{
  "available": false,
  "deleted": false,
  "is_variant": false,
  "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
  "sku": "ACME-KUR-0007",
  "title": "Cotton kurta set"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/skus/availability-check

**Which of many SKUs are already used in this brand.**

Which of up to 1000 SKUs are already used in this brand, in one call: the variants grid and the bulk upload check before they submit. Same rules as `GET /skus/availability`; only the taken SKUs come back, each once. Another brand's SKUs never count. Nothing is written.

| | |
|---|---|
| Operation id | `skus_availability_check` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | no |
| Success | 200 `SkuBatchCheckOut` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `SkuBatchCheckIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `skus` | array of string | yes |  | min items 1; max items 1000 |

Example (built from the schema; values are placeholders):

```json
{
  "skus": [
    "ACME-KUR-0007"
  ]
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/skus/availability-check" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"skus":["ACME-KUR-0007"]}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `SkuBatchCheckOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `checked` | integer | yes |  | min 0; max 1000 |
| `taken` | array of SkuAvailabilityOut | yes |  |  |
| `taken[].available` | boolean | yes |  |  |
| `taken[].deleted` | boolean | no |  | default `false` |
| `taken[].family_role` | string (enum) or null | no | Set when the SKU belongs to a family, deleted or not: `style` (the style of a family with sizes or colours) or `variant` (one of its sizes or colours). A CSV row with a variant's SKU needs its `parent_style_id`; a family's style is sent with its variants. Null for a standalone product or a free SKU. | one of: `style`, `variant` |
| `taken[].is_variant` | boolean | no |  | default `false` |
| `taken[].product_id` | string (uuid) or null | no |  |  |
| `taken[].sku` | string | yes | 1-64 characters, no whitespace and no `]` (T72; unique per brand). | pattern `^[^\]\s]{1,64}$` |
| `taken[].title` | string or null | no |  | max length 500 |

200 example:

```json
{
  "checked": 6,
  "taken": [
    {
      "available": false,
      "deleted": false,
      "family_role": "variant",
      "is_variant": true,
      "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
      "sku": "ACME-KUR-0007-RED-M",
      "title": "Cotton kurta set"
    }
  ]
}
```

[Back to the summary](#all-operations)

### POST /api/v1/skus/suggestion

**Make a new SKU for this brand.**

A new SKU `<BRAND>-<CATEGORY>-<NNNN>` (the brand's first word, the category's short code, the next number for that pair). It is free in this brand now and was never offered before, so two people asking at once get different SKUs. A replay of the key answers the same SKU. It is not reserved: save the product to keep it. Variant SKUs are made from it.

| | |
|---|---|
| Operation id | `skus_suggest` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `SkuSuggestionOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `SkuSuggestionIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `brand_name` | string or null | no |  | max length 200 |
| `category` | string or null | no |  | pattern `^[a-z0-9_]{2,64}$` |

Example (built from the schema; values are placeholders):

```json
{
  "brand_name": "string",
  "category": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/skus/suggestion" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"brand_name":"string","category":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `SkuSuggestionOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `sku` | string | yes | 1-64 characters, no whitespace and no `]` (T72; unique per brand). | pattern `^[^\]\s]{1,64}$` |

200 example:

```json
{
  "sku": "ACME-KUR-0008"
}
```

[Back to the summary](#all-operations)

## Imports

The report and the rows of a CSV import, and a retry of only the failed rows.

| Operation | Purpose |
|---|---|
| [`POST /api/v1/imports/column-maps`](#post-apiv1importscolumn-maps) | Map a spreadsheet header row onto the import columns |
| [`GET /api/v1/imports/column-maps/{map_id}`](#get-apiv1importscolumn-mapsmap_id) | One column map |
| [`POST /api/v1/imports/column-maps/{map_id}/confirm`](#post-apiv1importscolumn-mapsmap_idconfirm) | Confirm a column map with your answers |
| [`POST /api/v1/imports/sheet-read`](#post-apiv1importssheet-read) | Read one sheet of an XLSX file as CSV (nothing is stored) |
| [`GET /api/v1/imports/{import_id}`](#get-apiv1importsimport_id) | The import report (counts; rows via /rows) |
| [`POST /api/v1/imports/{import_id}/draft`](#post-apiv1importsimport_iddraft) | Draft every product of an import; it keeps going after the page closes |
| [`POST /api/v1/imports/{import_id}/photo-links/retry`](#post-apiv1importsimport_idphoto-linksretry) | Download again every spreadsheet photo link of the import that failed |
| [`GET /api/v1/imports/{import_id}/rows`](#get-apiv1importsimport_idrows) | Import rows, optionally only failed ones |
| [`POST /api/v1/imports/{import_id}/rows/retry`](#post-apiv1importsimport_idrowsretry) | Re-run the failed rows only |

### POST /api/v1/imports/column-maps

**Map a spreadsheet header row onto the import columns.**

Map a header row. Exact names, aliases and close spellings map first; 201 `ready` when nothing is left, or when the AI step is off or AI is paused (the leftovers wait for you). 202 `mapping` while the AI maps the leftovers (poll the map). Sample cells are checked but not stored and never sent to a model. A repeated header is 422.

| | |
|---|---|
| Operation id | `imports_column_map_create` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 201 `ColumnMapOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `ColumnMapCreate`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `headers` | array of string | yes |  | min items 1; max items 200 |
| `samples` | map of string to array of string | no | Up to 3 cells per header, checked but not stored and never sent to a model. Keys must be headers of this map. | max keys 200 |

Example (built from the schema; values are placeholders):

```json
{
  "headers": [
    "string"
  ],
  "samples": {}
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/imports/column-maps" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"headers":["string"],"samples":{}}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 201 | Done; answered from a result already stored (no new job). | `ColumnMapOut` |  |  |
| 202 | Success. | `ColumnMapOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**201 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `created_at` | string (date-time) | yes |  |  |
| `id` | string (uuid) | yes |  |  |
| `mappings` | array of ColumnMapEntry | yes |  | max items 200 |
| `mappings[].confidence` | number | yes |  | min 0; max 1 |
| `mappings[].header_shown` | string | yes |  |  |
| `mappings[].key` | string or null | no |  |  |
| `mappings[].method` | string (enum) | yes |  | one of: `exact`, `alias`, `fuzzy`, `ai`, `none` |
| `mappings[].needs_review` | boolean | yes |  |  |
| `mappings[].position` | integer | yes |  | min 1; max 200 |
| `needs_review_count` | integer | yes |  | min 0 |
| `status` | string (enum) | yes |  | one of: `mapping`, `ready`, `confirmed`, `failed` |

201 example:

```json
{
  "created_at": "2026-11-09T09:30:00Z",
  "id": "0b1c2d3e-0000-4000-8000-000000000451",
  "mappings": [
    {
      "confidence": 1.0,
      "header_shown": "item sku",
      "key": "seller_sku",
      "method": "alias",
      "needs_review": false,
      "position": 1
    },
    {
      "confidence": 1.0,
      "header_shown": "product_name",
      "key": "product_name",
      "method": "exact",
      "needs_review": false,
      "position": 2
    },
    {
      "confidence": 1.0,
      "header_shown": "category",
      "key": "category",
      "method": "exact",
      "needs_review": false,
      "position": 3
    },
    {
      "confidence": 0.0,
      "header_shown": "column 4",
      "method": "none",
      "needs_review": true,
      "position": 4
    }
  ],
  "needs_review_count": 1,
  "status": "ready"
}
```

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `created_at` | string (date-time) | yes |  |  |
| `id` | string (uuid) | yes |  |  |
| `mappings` | array of ColumnMapEntry | yes |  | max items 200 |
| `mappings[].confidence` | number | yes |  | min 0; max 1 |
| `mappings[].header_shown` | string | yes |  |  |
| `mappings[].key` | string or null | no |  |  |
| `mappings[].method` | string (enum) | yes |  | one of: `exact`, `alias`, `fuzzy`, `ai`, `none` |
| `mappings[].needs_review` | boolean | yes |  |  |
| `mappings[].position` | integer | yes |  | min 1; max 200 |
| `needs_review_count` | integer | yes |  | min 0 |
| `status` | string (enum) | yes |  | one of: `mapping`, `ready`, `confirmed`, `failed` |

202 example:

```json
{
  "created_at": "2026-11-09T09:30:00Z",
  "id": "0b1c2d3e-0000-4000-8000-000000000451",
  "mappings": [
    {
      "confidence": 1.0,
      "header_shown": "item sku",
      "key": "seller_sku",
      "method": "alias",
      "needs_review": false,
      "position": 1
    },
    {
      "confidence": 1.0,
      "header_shown": "product_name",
      "key": "product_name",
      "method": "exact",
      "needs_review": false,
      "position": 2
    },
    {
      "confidence": 1.0,
      "header_shown": "category",
      "key": "category",
      "method": "exact",
      "needs_review": false,
      "position": 3
    },
    {
      "confidence": 0.0,
      "header_shown": "column 4",
      "method": "none",
      "needs_review": true,
      "position": 4
    }
  ],
  "needs_review_count": 1,
  "status": "ready"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/imports/column-maps/{map_id}

**One column map.**

One map: each column by position (`header_shown` is the header when it is a plain name, else `column N`), its key, how it was mapped and whether it needs your answer.

| | |
|---|---|
| Operation id | `imports_column_map_get` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `ColumnMapOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `map_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/imports/column-maps/<map_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ColumnMapOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `created_at` | string (date-time) | yes |  |  |
| `id` | string (uuid) | yes |  |  |
| `mappings` | array of ColumnMapEntry | yes |  | max items 200 |
| `mappings[].confidence` | number | yes |  | min 0; max 1 |
| `mappings[].header_shown` | string | yes |  |  |
| `mappings[].key` | string or null | no |  |  |
| `mappings[].method` | string (enum) | yes |  | one of: `exact`, `alias`, `fuzzy`, `ai`, `none` |
| `mappings[].needs_review` | boolean | yes |  |  |
| `mappings[].position` | integer | yes |  | min 1; max 200 |
| `needs_review_count` | integer | yes |  | min 0 |
| `status` | string (enum) | yes |  | one of: `mapping`, `ready`, `confirmed`, `failed` |

200 example:

```json
{
  "created_at": "2026-11-09T09:30:00Z",
  "id": "0b1c2d3e-0000-4000-8000-000000000451",
  "mappings": [
    {
      "confidence": 1.0,
      "header_shown": "item sku",
      "key": "seller_sku",
      "method": "alias",
      "needs_review": false,
      "position": 1
    },
    {
      "confidence": 1.0,
      "header_shown": "product_name",
      "key": "product_name",
      "method": "exact",
      "needs_review": false,
      "position": 2
    },
    {
      "confidence": 1.0,
      "header_shown": "category",
      "key": "category",
      "method": "exact",
      "needs_review": false,
      "position": 3
    },
    {
      "confidence": 0.0,
      "header_shown": "column 4",
      "method": "none",
      "needs_review": true,
      "position": 4
    }
  ],
  "needs_review_count": 1,
  "status": "ready"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/imports/column-maps/{map_id}/confirm

**Confirm a column map with your answers.**

Confirm the map with an answer per column position (a key, or null to skip the column). Every column that needs review must be answered; two columns cannot share a key. 409 while the AI is still mapping or once confirmed; 422 `IMPORT_FAILED` when the result lacks a required column (`seller_sku`, `product_name`, `category`).

| | |
|---|---|
| Operation id | `imports_column_map_confirm` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `ColumnMapOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `map_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `ColumnMapConfirm`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `mappings` | array of ColumnMapAnswer | yes |  | min items 1; max items 200 |
| `mappings[].key` | string or null | no |  | min length 1; max length 64 |
| `mappings[].position` | integer | yes |  | min 1; max 200 |

Example (built from the schema; values are placeholders):

```json
{
  "mappings": [
    {
      "key": "string",
      "position": 1
    }
  ]
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/imports/column-maps/<map_id>/confirm" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"mappings":[{"key":"string","position":1}]}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ColumnMapOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED`, `IMPORT_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `created_at` | string (date-time) | yes |  |  |
| `id` | string (uuid) | yes |  |  |
| `mappings` | array of ColumnMapEntry | yes |  | max items 200 |
| `mappings[].confidence` | number | yes |  | min 0; max 1 |
| `mappings[].header_shown` | string | yes |  |  |
| `mappings[].key` | string or null | no |  |  |
| `mappings[].method` | string (enum) | yes |  | one of: `exact`, `alias`, `fuzzy`, `ai`, `none` |
| `mappings[].needs_review` | boolean | yes |  |  |
| `mappings[].position` | integer | yes |  | min 1; max 200 |
| `needs_review_count` | integer | yes |  | min 0 |
| `status` | string (enum) | yes |  | one of: `mapping`, `ready`, `confirmed`, `failed` |

200 example:

```json
{
  "created_at": "2026-11-09T09:30:00Z",
  "id": "0b1c2d3e-0000-4000-8000-000000000451",
  "mappings": [
    {
      "confidence": 1.0,
      "header_shown": "item sku",
      "key": "seller_sku",
      "method": "alias",
      "needs_review": false,
      "position": 1
    },
    {
      "confidence": 1.0,
      "header_shown": "product_name",
      "key": "product_name",
      "method": "exact",
      "needs_review": false,
      "position": 2
    },
    {
      "confidence": 1.0,
      "header_shown": "category",
      "key": "category",
      "method": "exact",
      "needs_review": false,
      "position": 3
    },
    {
      "confidence": 0.0,
      "header_shown": "column 4",
      "key": "color_name",
      "method": "none",
      "needs_review": false,
      "position": 4
    }
  ],
  "needs_review_count": 0,
  "status": "confirmed"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/imports/sheet-read

**Read one sheet of an XLSX file as CSV (nothing is stored).**

Read one sheet of an XLSX file as CSV text, with the workbook's visible sheet names, so the columns can be matched before the upload. Nothing is stored. One XLSX is read per brand at a time (429 RATE_LIMITED for a second); 501 while XLSX upload is off.

| | |
|---|---|
| Operation id | `imports_sheet_read` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | no |
| Success | 200 `SheetRead` |

#### Parameters

None.

#### Request body

Content type `multipart/form-data`, required. Schema: `Body_imports_sheet_read`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `file` | binary file | yes | The XLSX file (multipart only, 10 MiB cap). | content type `application/octet-stream` |
| `sheet` | string or null | no | The sheet to read (an exact name, hidden sheets included); the first visible sheet when absent. 422 IMPORT_FAILED (at `request`) for a name not in the workbook. | max length 31 |

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/imports/sheet-read" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -F "file=@./<PATH_TO_FILE>" \
  -F "sheet=string"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `SheetRead` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED`, `IMPORT_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `csv` | string | yes |  |  |
| `sheet` | string | yes |  | min length 1; max length 31 |
| `sheets` | array of string | yes |  | max items 255 |

200 example:

```json
{
  "csv": "seller_sku,product_name,category\r\nKUR-001,Cotton Kurta,kurta\r\n",
  "sheet": "Products",
  "sheets": [
    "Products",
    "Sizes"
  ]
}
```

[Back to the summary](#all-operations)

### GET /api/v1/imports/{import_id}

**The import report (counts; rows via /rows).**

The import report: counts and the import-level error. `rows` is always empty here; read rows from `/imports/{import_id}/rows`.

| | |
|---|---|
| Operation id | `imports_get` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `ImportReport` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `import_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/imports/<import_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ImportReport` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `error` | ErrorReport or null | no | Fields: see [ErrorReport](#errorreport). |  |
| `failed` | integer | yes |  | min 0 |
| `import_id` | string (uuid) | yes |  |  |
| `imported` | integer | yes |  | min 0 |
| `photos` | ImportPhotoTotals or null | no | G2: the file's photo links by outcome; null when the import named none. |  |
| `photos.failed` | integer | yes |  | min 0 |
| `photos.retryable` | integer | no | Links a retry (`POST /imports/{import_id}/photo-links/retry`) would download again: the failed ones and the per-file cap skips. | min 0; default `0` |
| `photos.saved` | integer | yes |  | min 0 |
| `photos.skipped` | integer | no | Links not downloaded: the per-file cap, a photo the seller removed, a deleted product. | min 0; default `0` |
| `photos.total` | integer | yes |  | min 0 |
| `photos.waiting` | integer | yes |  | min 0 |
| `rows` | array of ImportRowResult | no |  | max items 10000 |
| `rows[].errors` | array of ErrorItem | no |  |  |
| `rows[].errors[].auto_fixable` | boolean | no |  | default `false` |
| `rows[].errors[].error_class` | ErrorClass (enum) or null | no |  | one of: `missing_data`, `invalid_value`, `category_mismatch`, `variation_error`, `media_error`, `content_error`, `identifier_error`, `compliance_error`, `account_permission`, `marketplace_technical`, `unknown` |
| `rows[].errors[].error_code` | ErrorCode (enum) | yes |  | one of the [error codes](#error-codes) |
| `rows[].errors[].field` | string | yes |  |  |
| `rows[].errors[].fix_action` | FixAction (enum) or null | no |  | one of: `remap_value`, `reformat`, `derive_field`, `rebuild_variation` |
| `rows[].errors[].gate` | Gate (enum) or null | no |  | one of: `identity`, `classification`, `attributes`, `variants`, `media`, `content`, `compliance`, `commercial`, `submission` |
| `rows[].errors[].marketplace` | Marketplace (enum) or null | no |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `rows[].errors[].message` | string | yes |  | min length 1; max length 1000 |
| `rows[].errors[].raw_code` | string or null | no |  | max length 128 |
| `rows[].errors[].retry_class` | RetryClass (enum) or null | no |  | one of: `auto_retry`, `ai_correct`, `user_action`, `system_failure` |
| `rows[].errors[].retryable` | boolean | yes |  |  |
| `rows[].errors[].rule_id` | string (uuid) or null | no |  |  |
| `rows[].errors[].severity` | Severity (enum) | no |  | one of: `error`, `warning`; default `"error"` |
| `rows[].errors[].source` | ErrorSource (enum) | yes |  | one of: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `rows[].errors[].suggestion` | string or null | no |  | min length 1; max length 1000 |
| `rows[].errors[].value_submitted` | string or null | no |  |  |
| `rows[].photos` | array of PhotoLinkResult | no | G2: this row's photo links and what became of each (empty while the photo download is switched off, and for a row whose links another row of the file already named). | max items 9 |
| `rows[].photos[].colourway_id` | string (uuid) or null | no | The colour the photo belongs to on a style split by colour. |  |
| `rows[].photos[].column` | string (enum) | yes |  | one of: `main_image`, `additional_images` |
| `rows[].photos[].http_status` | integer or null | no |  | min 100; max 599 |
| `rows[].photos[].image_id` | string (uuid) or null | no |  |  |
| `rows[].photos[].link_id` | string (uuid) | yes |  |  |
| `rows[].photos[].message` | string or null | no | The seller sentence for a failed or skipped link (prefix it with Photo N). |  |
| `rows[].photos[].position` | integer | yes | Which link of the row this is (1 = the first link), for 'Photo N'. | min 1; max 9 |
| `rows[].photos[].problem` | string (enum) or null | no |  | one of: `not_found`, `not_public`, `not_image`, `unsupported_type`, `too_large`, `too_many_pixels`, `corrupt`, `timeout`, `unreachable`, `blocked_address`, `too_many_redirects`, `server_error`, ... (16 values) |
| `rows[].photos[].retryable` | boolean | no | A retry (`POST .../photo-links/retry`) would download this link again. | default `false` |
| `rows[].photos[].status` | string (enum) | yes | `queued` waits to download; `downloading`; `saved` became a product photo (`image_id`, `view`); `failed` could not be used (`problem`, `message`); `skipped` was not downloaded (`problem`: the per-file cap, a photo the seller removed, or a deleted product). | one of: `queued`, `downloading`, `saved`, `failed`, `skipped` |
| `rows[].photos[].view` | string (enum) or null | no | The view the saved photo holds now (`extra` for a plain additional photo); null until saved, and when the saved photo was removed. | one of: `front`, `back`, `close_up`, `lifestyle`, `size_chart`, `packaging_label`, `extra` |
| `rows[].product_id` | string (uuid) or null | no |  |  |
| `rows[].row_number` | integer | yes |  | min 2 |
| `rows[].sku` | string or null | no |  |  |
| `rows[].status` | string (enum) | yes |  | one of: `imported`, `failed` |
| `schema_version` | string | no |  | default `"3.0.0"` |
| `total_rows` | integer | yes |  | min 0 |

200 example:

```json
{
  "failed": 1,
  "import_id": "0b1c2d3e-0000-4000-8000-000000000401",
  "imported": 2,
  "photos": {
    "failed": 1,
    "saved": 1,
    "total": 2,
    "waiting": 0
  },
  "rows": [],
  "schema_version": "2.0.0",
  "total_rows": 3
}
```

[Back to the summary](#all-operations)

### POST /api/v1/imports/{import_id}/draft

**Draft every product of an import; it keeps going after the page closes.**

Draft every product of the import on the given marketplaces, server-side: one call, and the run keeps going after the page closes. 202 with the batch and its driver job; poll `batch_url` at most once per 3 s. One run per brand at a time (429 RATE_LIMITED); nothing left to draft is 409; 501 while bulk drafting is off for the brand.

| | |
|---|---|
| Operation id | `imports_draft` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:generate`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `BatchDraftAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `import_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `ImportDraftRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `marketplaces` | array of Marketplace (enum) | yes |  | min items 1; max items 2 |

Example (built from the schema; values are placeholders):

```json
{
  "marketplaces": [
    "amazon"
  ]
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/imports/<import_id>/draft" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"marketplaces":["amazon"]}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `BatchDraftAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED`, `BUDGET_EXCEEDED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| 503 | The marketplace is unavailable; try again. | `ErrorEnvelope` |  | `AI_CREDIT_EXHAUSTED`, `AI_PROVIDER_KEY_INVALID` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `batch_id` | string (uuid) | yes |  |  |
| `batch_url` | string | yes |  | min length 1 |
| `item_count` | integer | yes |  | min 1; max 20000 |
| `job_id` | string (uuid) | yes |  |  |
| `poll_url` | string | yes |  | min length 1 |

202 example:

```json
{
  "batch_id": "0b1c2d3e-0000-4000-8000-0000000000b1",
  "batch_url": "/api/v1/batches/0b1c2d3e-0000-4000-8000-0000000000b1",
  "item_count": 200,
  "job_id": "0b1c2d3e-0000-4000-8000-0000000000b2",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-0000000000b2"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/imports/{import_id}/photo-links/retry

**Download again every spreadsheet photo link of the import that failed.**

Download again every photo link of the import that failed (and those the per-file cap skipped), one job per product. The rows' `photos` show the results. 409 when no link can be retried.

| | |
|---|---|
| Operation id | `imports_photo_links_retry` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `PhotoLinksRetryOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `import_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/imports/<import_id>/photo-links/retry" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `PhotoLinksRetryOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `products` | integer | yes |  | min 1 |
| `queued` | integer | yes |  | min 1 |

202 example:

```json
{
  "products": 2,
  "queued": 3
}
```

[Back to the summary](#all-operations)

### GET /api/v1/imports/{import_id}/rows

**Import rows, optionally only failed ones.**

The import's rows, optionally only `imported` or `failed` ones.

| | |
|---|---|
| Operation id | `imports_rows` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `ImportRowPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `import_id` | path | string (uuid) | yes |  |  |
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |
| `status` | query | string (enum) or null | no |  | one of: `imported`, `failed` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/imports/<import_id>/rows" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ImportRowPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of ImportRowResult | yes |  |  |
| `data[].errors` | array of ErrorItem | no |  |  |
| `data[].errors[].auto_fixable` | boolean | no |  | default `false` |
| `data[].errors[].error_class` | ErrorClass (enum) or null | no |  | one of: `missing_data`, `invalid_value`, `category_mismatch`, `variation_error`, `media_error`, `content_error`, `identifier_error`, `compliance_error`, `account_permission`, `marketplace_technical`, `unknown` |
| `data[].errors[].error_code` | ErrorCode (enum) | yes |  | one of the [error codes](#error-codes) |
| `data[].errors[].field` | string | yes |  |  |
| `data[].errors[].fix_action` | FixAction (enum) or null | no |  | one of: `remap_value`, `reformat`, `derive_field`, `rebuild_variation` |
| `data[].errors[].gate` | Gate (enum) or null | no |  | one of: `identity`, `classification`, `attributes`, `variants`, `media`, `content`, `compliance`, `commercial`, `submission` |
| `data[].errors[].marketplace` | Marketplace (enum) or null | no |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `data[].errors[].message` | string | yes |  | min length 1; max length 1000 |
| `data[].errors[].raw_code` | string or null | no |  | max length 128 |
| `data[].errors[].retry_class` | RetryClass (enum) or null | no |  | one of: `auto_retry`, `ai_correct`, `user_action`, `system_failure` |
| `data[].errors[].retryable` | boolean | yes |  |  |
| `data[].errors[].rule_id` | string (uuid) or null | no |  |  |
| `data[].errors[].severity` | Severity (enum) | no |  | one of: `error`, `warning`; default `"error"` |
| `data[].errors[].source` | ErrorSource (enum) | yes |  | one of: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `data[].errors[].suggestion` | string or null | no |  | min length 1; max length 1000 |
| `data[].errors[].value_submitted` | string or null | no |  |  |
| `data[].photos` | array of PhotoLinkResult | no | G2: this row's photo links and what became of each (empty while the photo download is switched off, and for a row whose links another row of the file already named). | max items 9 |
| `data[].photos[].colourway_id` | string (uuid) or null | no | The colour the photo belongs to on a style split by colour. |  |
| `data[].photos[].column` | string (enum) | yes |  | one of: `main_image`, `additional_images` |
| `data[].photos[].http_status` | integer or null | no |  | min 100; max 599 |
| `data[].photos[].image_id` | string (uuid) or null | no |  |  |
| `data[].photos[].link_id` | string (uuid) | yes |  |  |
| `data[].photos[].message` | string or null | no | The seller sentence for a failed or skipped link (prefix it with Photo N). |  |
| `data[].photos[].position` | integer | yes | Which link of the row this is (1 = the first link), for 'Photo N'. | min 1; max 9 |
| `data[].photos[].problem` | string (enum) or null | no |  | one of: `not_found`, `not_public`, `not_image`, `unsupported_type`, `too_large`, `too_many_pixels`, `corrupt`, `timeout`, `unreachable`, `blocked_address`, `too_many_redirects`, `server_error`, ... (16 values) |
| `data[].photos[].retryable` | boolean | no | A retry (`POST .../photo-links/retry`) would download this link again. | default `false` |
| `data[].photos[].status` | string (enum) | yes | `queued` waits to download; `downloading`; `saved` became a product photo (`image_id`, `view`); `failed` could not be used (`problem`, `message`); `skipped` was not downloaded (`problem`: the per-file cap, a photo the seller removed, or a deleted product). | one of: `queued`, `downloading`, `saved`, `failed`, `skipped` |
| `data[].photos[].view` | string (enum) or null | no | The view the saved photo holds now (`extra` for a plain additional photo); null until saved, and when the saved photo was removed. | one of: `front`, `back`, `close_up`, `lifestyle`, `size_chart`, `packaging_label`, `extra` |
| `data[].product_id` | string (uuid) or null | no |  |  |
| `data[].row_number` | integer | yes |  | min 2 |
| `data[].sku` | string or null | no |  |  |
| `data[].status` | string (enum) | yes |  | one of: `imported`, `failed` |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "errors": [
        {
          "error_code": "REQUIRED_FIELD_MISSING",
          "field": "file.row",
          "message": "title is required",
          "retryable": false,
          "severity": "error",
          "source": "schema"
        }
      ],
      "row_number": 3,
      "sku": "FAB-KURTA-003",
      "status": "failed"
    },
    {
      "errors": [],
      "photos": [
        {
          "column": "main_image",
          "image_id": "0b1c2d3e-0000-4000-8000-000000000501",
          "link_id": "0b1c2d3e-0000-4000-8000-000000000511",
          "position": 1,
          "retryable": false,
          "status": "saved",
          "view": "front"
        },
        {
          "column": "additional_images",
          "http_status": 404,
          "link_id": "0b1c2d3e-0000-4000-8000-000000000512",
          "message": "The link returned 404. Check the link is right and public.",
          "position": 2,
          "problem": "not_found",
          "retryable": true,
          "status": "failed"
        }
      ],
      "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
      "row_number": 2,
      "sku": "FAB-KURTA-002",
      "status": "imported"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### POST /api/v1/imports/{import_id}/rows/retry

**Re-run the failed rows only.**

Re-run every failed row of the import, and only those.

| | |
|---|---|
| Operation id | `imports_rows_retry` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `JobAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `import_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/imports/<import_id>/rows/retry" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `JobAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `estimated_duration_seconds` | integer | no |  | min 0; default `30` |
| `job_id` | string (uuid) | yes |  |  |
| `listing_id` | string (uuid) or null | no |  |  |
| `poll_url` | string | yes |  | min length 1 |
| `status` | JobState (enum) | no |  | one of: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled`, `dead_letter`; default `"queued"` |
| `waiting_for_slot` | boolean | no | True while a `queued` generation waits for a free slot: its brand already has the most generations on the queue (GENERATION_LIVE_JOBS_PER_TENANT). It starts on its own, oldest first, as the brand's earlier ones finish; nothing to retry. | default `false` |

202 example:

```json
{
  "estimated_duration_seconds": 30,
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301",
  "status": "queued",
  "waiting_for_slot": false
}
```

[Back to the summary](#all-operations)

## Images

Product images. Either upload the file through the API, or get a signed URL, PUT the file to storage, then register the key. Every image goes through background compliance checks.

| Operation | Purpose |
|---|---|
| [`POST /api/v1/image-candidates/{candidate_id}/accept`](#post-apiv1image-candidatescandidate_idaccept) | Use a candidate as a product image |
| [`POST /api/v1/image-candidates/{candidate_id}/reject`](#post-apiv1image-candidatescandidate_idreject) | Discard a candidate |
| [`POST /api/v1/images/upload`](#post-apiv1imagesupload) | Upload an image (or name an uploaded key) and start the checks |
| [`POST /api/v1/images/upload-url`](#post-apiv1imagesupload-url) | A signed upload URL for one image |
| [`PATCH /api/v1/images/{image_id}`](#patch-apiv1imagesimage_id) | Move a photo to another view (a taken Front, Back or Close-up swaps) |
| [`DELETE /api/v1/images/{image_id}`](#delete-apiv1imagesimage_id) | Delete an image (and its prepared and public copies) |
| [`POST /api/v1/images/{image_id}/photo-match/keep`](#post-apiv1imagesimage_idphoto-matchkeep) | Keep a photo the photo match questioned |
| [`GET /api/v1/images/{image_id}/report`](#get-apiv1imagesimage_idreport) | The image compliance reports |
| [`DELETE /api/v1/photo-links/{link_id}`](#delete-apiv1photo-linkslink_id) | Hide a failed or skipped spreadsheet photo link |
| [`GET /api/v1/products/{product_id}/image-candidates`](#get-apiv1productsproduct_idimage-candidates) | The product's image candidates |
| [`POST /api/v1/products/{product_id}/image-candidates`](#post-apiv1productsproduct_idimage-candidates) | Make an image candidate from a photo or the size chart |
| [`POST /api/v1/products/{product_id}/photo-links/retry`](#post-apiv1productsproduct_idphoto-linksretry) | Download again the product's spreadsheet photo links that failed |

### POST /api/v1/image-candidates/{candidate_id}/accept

**Use a candidate as a product image.**

Use a `ready` candidate as a product image. A white-background or fix candidate becomes the main image and the old main stays as an additional image; a size-chart candidate replaces the size-chart image. The new image gets its own checks (poll `poll_url`). A candidate whose photo or size chart changed since it was made is 409.

| | |
|---|---|
| Operation id | `image_candidates_accept` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `ImageAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `candidate_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/image-candidates/<candidate_id>/accept" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `ImageAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `image_id` | string (uuid) | yes |  |  |
| `job_id` | string (uuid) | yes |  |  |
| `poll_url` | string | yes |  | min length 1 |
| `status` | JobState (enum) | no |  | one of: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled`, `dead_letter`; default `"queued"` |

202 example:

```json
{
  "image_id": "0b1c2d3e-0000-4000-8000-000000000501",
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301",
  "status": "queued"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/image-candidates/{candidate_id}/reject

**Discard a candidate.**

Discard a `ready` candidate (asking for the same one again brings it back, at no cost). The answer carries no preview URLs: list the candidates again for fresh ones.

| | |
|---|---|
| Operation id | `image_candidates_reject` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `ImageCandidateOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `candidate_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/image-candidates/<candidate_id>/reject" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ImageCandidateOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `accepted_image_id` | string (uuid) or null | no |  |  |
| `colourway_id` | string (uuid) or null | no |  |  |
| `cost_usd` | number or string | no |  | default `"0"` |
| `created_at` | string (date-time) | yes |  |  |
| `failure_reason` | string (enum) or null | no |  | one of: `fidelity`, `not_white`, `too_small`, `source_unusable`, `no_size_chart`, `model_failed`, `credit_used_up`, `budget`, `source_changed` |
| `fidelity` | FidelityOut or null | no |  |  |
| `fidelity.agreement` | number | yes |  |  |
| `fidelity.colour_distance` | number | yes |  |  |
| `fidelity.hole_share` | number | yes |  |  |
| `fidelity.mask_iou` | number or null | no |  |  |
| `height` | integer or null | no |  |  |
| `id` | string (uuid) | yes |  |  |
| `kind` | string (enum) | yes |  | one of: `white_background`, `fix`, `size_chart` |
| `model` | string or null | no |  |  |
| `preview_url` | string or null | no | A short-lived signed GET of the candidate; null on the reject answer. | max length 4096 |
| `prompt_version` | string or null | no |  |  |
| `source_image_id` | string (uuid) or null | no |  |  |
| `source_preview_url` | string or null | no | A short-lived signed GET of the source photo; null on the reject answer. | max length 4096 |
| `status` | string (enum) | yes |  | one of: `queued`, `ready`, `failed`, `accepted`, `rejected` |
| `width` | integer or null | no |  |  |

200 example:

```json
{
  "cost_usd": "0.039000",
  "created_at": "2026-10-05T09:30:00Z",
  "fidelity": {
    "agreement": 0.99,
    "colour_distance": 0.02,
    "hole_share": 0.0,
    "mask_iou": 0.97
  },
  "height": 1200,
  "id": "0b1c2d3e-0000-4000-8000-000000001201",
  "kind": "white_background",
  "model": "google/gemini-2.5-flash-image",
  "prompt_version": "image_edit/white_bg/v1",
  "source_image_id": "0b1c2d3e-0000-4000-8000-000000000501",
  "status": "rejected",
  "width": 1200
}
```

[Back to the summary](#all-operations)

### POST /api/v1/images/upload

**Upload an image (or name an uploaded key) and start the checks.**

Upload an image, or name one already uploaded, and start the compliance checks. Send exactly one of `file` and `storage_key`.

| | |
|---|---|
| Operation id | `images_upload` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `ImageAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `multipart/form-data`, required. Schema: `Body_images_upload`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `colourway_id` | string (uuid) or null | no |  |  |
| `file` | binary file or null | no | The image (10 MiB cap). | content type `application/octet-stream` |
| `product_id` | string (uuid) | yes |  |  |
| `role` | string (enum) or null | no | SI12: `back` or `close_up`, only with `slot: secondary`. | one of: `back`, `close_up` |
| `slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `storage_key` | string or null | no | A key from `/images/upload-url`, instead of `file`. | min length 1; max length 512; pattern `^[A-Za-z0-9][A-Za-z0-9._/-]*$` |

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/images/upload" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -F "colourway_id=00000000-0000-4000-8000-000000000000" \
  -F "file=@./<PATH_TO_FILE>" \
  -F "product_id=00000000-0000-4000-8000-000000000000" \
  -F "role=back" \
  -F "slot=main" \
  -F "storage_key=string"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `ImageAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `image_id` | string (uuid) | yes |  |  |
| `job_id` | string (uuid) | yes |  |  |
| `poll_url` | string | yes |  | min length 1 |
| `status` | JobState (enum) | no |  | one of: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled`, `dead_letter`; default `"queued"` |

202 example:

```json
{
  "image_id": "0b1c2d3e-0000-4000-8000-000000000501",
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301",
  "status": "queued"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/images/upload-url

**A signed upload URL for one image.**

A short-lived signed URL to PUT one image to; its `storage_key` is then sent to `/images/upload`.

| | |
|---|---|
| Operation id | `images_upload_url` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | no |
| Success | 200 `UploadUrlOut` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `UploadUrlRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `bytes` | integer | yes |  | min 1; max 10485760 |
| `content_type` | string (enum) | yes |  | one of: `image/jpeg`, `image/png`, `image/webp` |
| `product_id` | string (uuid) or null | no | Omit to mint a product id for a product not created yet (SI1): send it back as `id` with `image_uploads` on `POST /products`. |  |
| `slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |

Example (built from the schema; values are placeholders):

```json
{
  "bytes": 1,
  "content_type": "image/jpeg",
  "product_id": "00000000-0000-4000-8000-000000000000",
  "slot": "main"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/images/upload-url" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"bytes":1,"content_type":"image/jpeg","product_id":"00000000-0000-4000-8000-000000000000","slot":"main"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `UploadUrlOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `expires_at` | string (date-time) | yes |  |  |
| `headers` | map of string to string | no |  |  |
| `product_id` | string (uuid) | yes | The product the key belongs to (minted when omitted). |  |
| `storage_key` | string | yes | An object key under the caller's tenant prefix, never a URL: ASCII letters, digits and `._/-`, no `..`, no `//`, no leading or trailing `/`. | min length 1; max length 512; pattern `^[A-Za-z0-9][A-Za-z0-9._/-]*$` |
| `upload_url` | string | yes |  | min length 1; max length 4096 |

200 example:

```json
{
  "expires_at": "2026-10-05T09:31:00Z",
  "headers": {
    "Content-Type": "image/jpeg"
  },
  "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
  "storage_key": "t/0b1c2d3e-0000-4000-8000-000000000001/img/0b1c2d3e-0000-4000-8000-000000000101/main.jpg",
  "upload_url": "http://localhost:9000/marketplace-images/t/example?X-Amz-Signature=ex"
}
```

[Back to the summary](#all-operations)

### PATCH /api/v1/images/{image_id}

**Move a photo to another view (a taken Front, Back or Close-up swaps).**

Move a saved photo to another view without uploading it again: Front (`main`), Back or Close-up (`secondary` with that `role`), an extra photo (`secondary`), lifestyle, size chart or packaging label. Front, Back and Close-up hold one photo per product and colourway: a taken one swaps, and `swapped` names the photo that took the old view. A photo whose slot changed is checked again (`job_id`); the same view again changes nothing.

| | |
|---|---|
| Operation id | `images_update` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | no |
| Success | 200 `ImageViewOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `image_id` | path | string (uuid) | yes |  |  |

#### Request body

Content type `application/json`, required. Schema: `ImageViewIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `role` | string (enum) or null | no | `back` or `close_up`, only with `slot: secondary`. | one of: `back`, `close_up` |
| `slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |

Example (built from the schema; values are placeholders):

```json
{
  "role": "back",
  "slot": "main"
}
```

#### Example call

```bash
curl -X PATCH "http://localhost:8000/api/v1/images/<image_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"role":"back","slot":"main"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ImageViewOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `compliance_status` | string (enum) | yes |  | one of: `pending`, `passed`, `failed` |
| `image_id` | string (uuid) | yes |  |  |
| `job_id` | string (uuid) or null | no | The `image_compliance` job checking the photo again, when its slot changed (its report is cleared and it is `pending` until the job ends); null when it kept its slot. |  |
| `role` | string (enum) or null | no |  | one of: `back`, `close_up` |
| `slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `swapped` | MovedImageOut or null | no | The photo that held the target view (Front, Back or Close-up hold one photo per product and colourway): it took the moved photo's old view. |  |
| `swapped.compliance_status` | string (enum) | yes |  | one of: `pending`, `passed`, `failed` |
| `swapped.image_id` | string (uuid) | yes |  |  |
| `swapped.job_id` | string (uuid) or null | no | The `image_compliance` job checking the photo again, when its slot changed (its report is cleared and it is `pending` until the job ends); null when it kept its slot. |  |
| `swapped.role` | string (enum) or null | no |  | one of: `back`, `close_up` |
| `swapped.slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |

200 example:

```json
{
  "compliance_status": "passed",
  "image_id": "0b1c2d3e-0000-4000-8000-000000000501",
  "role": "back",
  "slot": "secondary"
}
```

[Back to the summary](#all-operations)

### DELETE /api/v1/images/{image_id}

**Delete an image (and its prepared and public copies).**

Delete an image and its prepared and public copies (a copy a marketplace already fetched stays with the marketplace). Another tenant's image, an unknown id and a deleted one are the same 404.

| | |
|---|---|
| Operation id | `images_delete` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (HTTP method) |
| Success | 204 (no body) |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `image_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X DELETE "http://localhost:8000/api/v1/images/<image_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 204 | Done; no body. |  |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

[Back to the summary](#all-operations)

### POST /api/v1/images/{image_id}/photo-match/keep

**Keep a photo the photo match questioned.**

Keep a photo the photo match questioned (`photo_match.status` `mismatch` or `unsure`): the seller confirms it is the right photo. Who and when are recorded on the match and audited; an unkept `mismatch` blocks approval. The same keep again is 200; a photo with no question is 409 INVALID_STATUS_TRANSITION.

| | |
|---|---|
| Operation id | `images_photo_match_keep` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `PhotoMatchKeptOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `image_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/images/<image_id>/photo-match/keep" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `PhotoMatchKeptOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `image_id` | string (uuid) | yes |  |  |
| `photo_match` | PhotoMatchOut | yes | V1.1 (client feedback item 9): does the photo show this product in its colour. `checking` while the check runs; `match`; `mismatch` or `unsure` with a `question` for the seller (keep the photo with `POST /images/{image_id}/photo-match/keep`, or delete it); `failed` when it could not be checked. At approval an unkept `mismatch` blocks and an unkept `unsure` warns. |  |
| `photo_match.checked_at` | string (date-time) or null | no |  |  |
| `photo_match.colour` | string or null | no | The colour checked; null for a photo every colour shares. |  |
| `photo_match.colour_match` | number or null | no |  | min 0; max 1 |
| `photo_match.kept` | boolean | no | The seller kept this photo after the question. | default `false` |
| `photo_match.kept_at` | string (date-time) or null | no |  |  |
| `photo_match.kept_by_user_id` | string (uuid) or null | no |  |  |
| `photo_match.product_match` | number or null | no |  | min 0; max 1 |
| `photo_match.question` | string or null | no | The seller's question on a `mismatch` or `unsure` photo. |  |
| `photo_match.reason` | string or null | no |  |  |
| `photo_match.seen_colour` | string or null | no | The colour the check saw. |  |
| `photo_match.status` | string (enum) | yes |  | one of: `checking`, `match`, `mismatch`, `unsure`, `failed` |

200 example:

```json
{
  "image_id": "0b1c2d3e-0000-4000-8000-000000000501",
  "photo_match": {
    "checked_at": "2026-10-05T09:31:00Z",
    "colour": "Green",
    "colour_match": 0.08,
    "kept": true,
    "kept_at": "2026-10-05T09:31:00Z",
    "kept_by_user_id": "0b1c2d3e-0000-4000-8000-000000000002",
    "product_match": 0.93,
    "question": "Is this photo the Green Cotton Kurta?",
    "reason": "Same kurta design, but the photo shows a red kurta.",
    "seen_colour": "red",
    "status": "mismatch"
  }
}
```

[Back to the summary](#all-operations)

### GET /api/v1/images/{image_id}/report

**The image compliance reports.**

The image's compliance status and per-marketplace `ImageReport`s.

| | |
|---|---|
| Operation id | `images_report` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `ImageReportOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `image_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/images/<image_id>/report" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ImageReportOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `compliance_status` | string (enum) | yes |  | one of: `pending`, `passed`, `failed` |
| `image_id` | string (uuid) | yes |  |  |
| `reports` | ImageReports | no |  |  |
| `reports.amazon` | ImageReport or null | no |  |  |
| `reports.amazon.agent_run_id` | string (uuid) or null | no |  |  |
| `reports.amazon.checks` | array of ImageCheck | no |  |  |
| `reports.amazon.checks[].check` | string (enum) | yes |  | one of: `format`, `corruption`, `resolution`, `aspect_ratio`, `file_size`, `exif_orientation`, `background`, `fill_ratio`, `text_overlay`, `watermark`, `logo`, `product_visibility` |
| `reports.amazon.checks[].method` | string (enum) | yes |  | one of: `deterministic`, `vision` |
| `reports.amazon.checks[].passed` | boolean | yes |  |  |
| `reports.amazon.confidence` | number or null | no |  | min 0; max 1 |
| `reports.amazon.image_id` | string (uuid) | yes |  |  |
| `reports.amazon.issues` | array of ImageIssue | no |  |  |
| `reports.amazon.issues[].check` | string (enum) | yes |  | one of: `format`, `corruption`, `resolution`, `aspect_ratio`, `file_size`, `exif_orientation`, `background`, `fill_ratio`, `text_overlay`, `watermark`, `logo`, `product_visibility` |
| `reports.amazon.issues[].code` | ImageIssueCode (enum) | yes |  | one of: `BACKGROUND_OFF`, `RESOLUTION_LOW`, `TEXT_DETECTED`, `WATERMARK`, `FILL_RATIO_LOW`, `WRONG_ASPECT`, `FORMAT_UNSUPPORTED`, `FILE_TOO_LARGE`, `CORRUPT`, `LOGO_PROHIBITED` |
| `reports.amazon.issues[].severity` | Severity (enum) or null | no |  | one of: `error`, `warning` |
| `reports.amazon.issues[].suggestion` | string | yes |  | min length 1; max length 1000 |
| `reports.amazon.marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `reports.amazon.model_used` | string or null | no |  |  |
| `reports.amazon.pass` | boolean | yes |  |  |
| `reports.amazon.processed_at` | string (date-time) | yes |  |  |
| `reports.amazon.schema_version` | string | no |  | default `"3.0.0"` |
| `reports.amazon.slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `reports.flipkart` | ImageReport or null | no |  |  |
| `reports.flipkart.agent_run_id` | string (uuid) or null | no |  |  |
| `reports.flipkart.checks` | array of ImageCheck | no |  |  |
| `reports.flipkart.checks[].check` | string (enum) | yes |  | one of: `format`, `corruption`, `resolution`, `aspect_ratio`, `file_size`, `exif_orientation`, `background`, `fill_ratio`, `text_overlay`, `watermark`, `logo`, `product_visibility` |
| `reports.flipkart.checks[].method` | string (enum) | yes |  | one of: `deterministic`, `vision` |
| `reports.flipkart.checks[].passed` | boolean | yes |  |  |
| `reports.flipkart.confidence` | number or null | no |  | min 0; max 1 |
| `reports.flipkart.image_id` | string (uuid) | yes |  |  |
| `reports.flipkart.issues` | array of ImageIssue | no |  |  |
| `reports.flipkart.issues[].check` | string (enum) | yes |  | one of: `format`, `corruption`, `resolution`, `aspect_ratio`, `file_size`, `exif_orientation`, `background`, `fill_ratio`, `text_overlay`, `watermark`, `logo`, `product_visibility` |
| `reports.flipkart.issues[].code` | ImageIssueCode (enum) | yes |  | one of: `BACKGROUND_OFF`, `RESOLUTION_LOW`, `TEXT_DETECTED`, `WATERMARK`, `FILL_RATIO_LOW`, `WRONG_ASPECT`, `FORMAT_UNSUPPORTED`, `FILE_TOO_LARGE`, `CORRUPT`, `LOGO_PROHIBITED` |
| `reports.flipkart.issues[].severity` | Severity (enum) or null | no |  | one of: `error`, `warning` |
| `reports.flipkart.issues[].suggestion` | string | yes |  | min length 1; max length 1000 |
| `reports.flipkart.marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `reports.flipkart.model_used` | string or null | no |  |  |
| `reports.flipkart.pass` | boolean | yes |  |  |
| `reports.flipkart.processed_at` | string (date-time) | yes |  |  |
| `reports.flipkart.schema_version` | string | no |  | default `"3.0.0"` |
| `reports.flipkart.slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |

200 example:

```json
{
  "compliance_status": "passed",
  "image_id": "0b1c2d3e-0000-4000-8000-000000000501",
  "reports": {
    "amazon": {
      "checks": [
        {
          "check": "resolution",
          "method": "deterministic",
          "passed": true
        }
      ],
      "image_id": "0b1c2d3e-0000-4000-8000-000000000501",
      "issues": [],
      "marketplace": "amazon",
      "pass": true,
      "processed_at": "2026-10-05T09:31:00Z",
      "schema_version": "2.0.0",
      "slot": "main"
    }
  }
}
```

[Back to the summary](#all-operations)

### DELETE /api/v1/photo-links/{link_id}

**Hide a failed or skipped spreadsheet photo link.**

Hide a failed or skipped photo link from the product and the import report. 409 for a link that is waiting, downloading or saved.

| | |
|---|---|
| Operation id | `photo_links_dismiss` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (HTTP method) |
| Success | 204 (no body) |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `link_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X DELETE "http://localhost:8000/api/v1/photo-links/<link_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 204 | Done; no body. |  |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

[Back to the summary](#all-operations)

### GET /api/v1/products/{product_id}/image-candidates

**The product's image candidates.**

The product's candidates, newest first (at most 50). `preview_url` and `source_preview_url` are signed for 10 minutes: list again for fresh ones.

| | |
|---|---|
| Operation id | `image_candidates_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `ImageCandidatePage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `product_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/products/<product_id>/image-candidates" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ImageCandidatePage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `items` | array of ImageCandidateOut | yes |  | max items 50 |
| `items[].accepted_image_id` | string (uuid) or null | no |  |  |
| `items[].colourway_id` | string (uuid) or null | no |  |  |
| `items[].cost_usd` | number or string | no |  | default `"0"` |
| `items[].created_at` | string (date-time) | yes |  |  |
| `items[].failure_reason` | string (enum) or null | no |  | one of: `fidelity`, `not_white`, `too_small`, `source_unusable`, `no_size_chart`, `model_failed`, `credit_used_up`, `budget`, `source_changed` |
| `items[].fidelity` | FidelityOut or null | no |  |  |
| `items[].fidelity.agreement` | number | yes |  |  |
| `items[].fidelity.colour_distance` | number | yes |  |  |
| `items[].fidelity.hole_share` | number | yes |  |  |
| `items[].fidelity.mask_iou` | number or null | no |  |  |
| `items[].height` | integer or null | no |  |  |
| `items[].id` | string (uuid) | yes |  |  |
| `items[].kind` | string (enum) | yes |  | one of: `white_background`, `fix`, `size_chart` |
| `items[].model` | string or null | no |  |  |
| `items[].preview_url` | string or null | no | A short-lived signed GET of the candidate; null on the reject answer. | max length 4096 |
| `items[].prompt_version` | string or null | no |  |  |
| `items[].source_image_id` | string (uuid) or null | no |  |  |
| `items[].source_preview_url` | string or null | no | A short-lived signed GET of the source photo; null on the reject answer. | max length 4096 |
| `items[].status` | string (enum) | yes |  | one of: `queued`, `ready`, `failed`, `accepted`, `rejected` |
| `items[].width` | integer or null | no |  |  |

200 example:

```json
{
  "items": [
    {
      "cost_usd": "0.039000",
      "created_at": "2026-10-05T09:30:00Z",
      "fidelity": {
        "agreement": 0.99,
        "colour_distance": 0.02,
        "hole_share": 0.0,
        "mask_iou": 0.97
      },
      "height": 1200,
      "id": "0b1c2d3e-0000-4000-8000-000000001201",
      "kind": "white_background",
      "model": "google/gemini-2.5-flash-image",
      "preview_url": "https://storage.example/candidate.jpg?X-Goog-Signature=example",
      "prompt_version": "image_edit/white_bg/v1",
      "source_image_id": "0b1c2d3e-0000-4000-8000-000000000501",
      "source_preview_url": "https://storage.example/clean.jpg?X-Goog-Signature=example",
      "status": "ready",
      "width": 1200
    }
  ]
}
```

[Back to the summary](#all-operations)

### POST /api/v1/products/{product_id}/image-candidates

**Make an image candidate from a photo or the size chart.**

Ask for a candidate: `white_background` (an AI edit of the live main photo; only while image editing is switched on), `fix` (re-frame the main photo to a white square, no AI) or `size_chart` (an image of the product's size chart, no AI). A candidate is never a product image until it is accepted. The same source asked again answers the same candidate; 202 names its job only when a new one started (poll `poll_url`). `accepted` with `accepted_image_id` means it is already applied: that image is still this colourway's live main, and `applied_preview_url` signs it for 10 minutes so the page can show it. An accepted candidate whose image was replaced or deleted no longer answers: a new one is made. A new AI edit while AI is paused for every brand is 503 with the pause's code and no `Retry-After` (SI10).

| | |
|---|---|
| Operation id | `image_candidates_create` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `ImageCandidateAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `product_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `ImageCandidateIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `kind` | string (enum) | yes |  | one of: `white_background`, `fix`, `size_chart` |
| `source_image_id` | string (uuid) or null | no | The product's live main image; required for `white_background` and `fix`, refused for `size_chart`. |  |

Example (built from the schema; values are placeholders):

```json
{
  "kind": "white_background",
  "source_image_id": "00000000-0000-4000-8000-000000000000"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/products/<product_id>/image-candidates" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"kind":"white_background","source_image_id":"00000000-0000-4000-8000-000000000000"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `ImageCandidateAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 503 | The marketplace is unavailable; try again. | `ErrorEnvelope` |  | `AI_CREDIT_EXHAUSTED`, `AI_PROVIDER_KEY_INVALID` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `accepted_image_id` | string (uuid) or null | no | Set only with status `accepted`: the candidate's image already took this place and still holds it (the live main of the same product and colourway, or the product's size-chart image for a size chart). No new job was started. |  |
| `applied_preview_url` | string or null | no | Set only with `accepted_image_id`: a short-lived signed GET (10 minutes) of the applied image, so a page read before the accept can show it at once. Never stored with the idempotent answer: a replay signs a fresh one. | max length 4096 |
| `candidate_id` | string (uuid) | yes |  |  |
| `job_id` | string (uuid) or null | no | Null when no new job was needed. |  |
| `poll_url` | string or null | no |  | min length 1 |
| `status` | string (enum) | yes |  | one of: `queued`, `ready`, `failed`, `accepted`, `rejected` |

202 example:

```json
{
  "candidate_id": "0b1c2d3e-0000-4000-8000-000000001201",
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301",
  "status": "queued"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/products/{product_id}/photo-links/retry

**Download again the product's spreadsheet photo links that failed.**

Download again the product's photo links that failed (and those the per-file cap skipped). The results show on the product (`photo_links`) as the job runs; poll the product or `poll_url`. 409 when no link can be retried.

| | |
|---|---|
| Operation id | `products_photo_links_retry` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `JobAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `product_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/products/<product_id>/photo-links/retry" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `JobAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `estimated_duration_seconds` | integer | no |  | min 0; default `30` |
| `job_id` | string (uuid) | yes |  |  |
| `listing_id` | string (uuid) or null | no |  |  |
| `poll_url` | string | yes |  | min length 1 |
| `status` | JobState (enum) | no |  | one of: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled`, `dead_letter`; default `"queued"` |
| `waiting_for_slot` | boolean | no | True while a `queued` generation waits for a free slot: its brand already has the most generations on the queue (GENERATION_LIVE_JOBS_PER_TENANT). It starts on its own, oldest first, as the brand's earlier ones finish; nothing to retry. | default `false` |

202 example:

```json
{
  "estimated_duration_seconds": 30,
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301",
  "status": "queued",
  "waiting_for_slot": false
}
```

[Back to the summary](#all-operations)

## Listings

The core flow: generate a listing with AI, validate it, edit it (each edit is a new version), approve it (maker-checker), publish it to a marketplace, then follow its marketplace status.

| Operation | Purpose |
|---|---|
| [`GET /api/v1/listings`](#get-apiv1listings) | List listings (the review queue) |
| [`POST /api/v1/listings/approve`](#post-apiv1listingsapprove) | Approve or reject a batch (maker-checker enforced) |
| [`POST /api/v1/listings/generate`](#post-apiv1listingsgenerate) | Start AI generation |
| [`POST /api/v1/listings/generate/batch`](#post-apiv1listingsgeneratebatch) | Draft many products in one call; it keeps going after the page closes |
| [`POST /api/v1/listings/publish`](#post-apiv1listingspublish) | Publish approved listings |
| [`POST /api/v1/listings/validate`](#post-apiv1listingsvalidate) | Run schema, rules and vision checks (200 with passed=false on a rules failure) |
| [`GET /api/v1/listings/{listing_id}`](#get-apiv1listingslisting_id) | Read one listing with its content and validation |
| [`PATCH /api/v1/listings/{listing_id}/content`](#patch-apiv1listingslisting_idcontent) | Edit content (creates a new version) |
| [`POST /api/v1/listings/{listing_id}/fixes/apply`](#post-apiv1listingslisting_idfixesapply) | Apply the fixes Kuinn suggested for this listing (auto-fix off), then re-check or send it again |
| [`GET /api/v1/listings/{listing_id}/history`](#get-apiv1listingslisting_idhistory) | The listing's audit history, newest first |
| [`GET /api/v1/listings/{listing_id}/issue-history`](#get-apiv1listingslisting_idissue-history) | Every marketplace issue of this listing, who handles it, and each fix Kuinn made (before, after, reason, outcome) |
| [`GET /api/v1/listings/{listing_id}/preview`](#get-apiv1listingslisting_idpreview) | Preview the marketplace payload of the current version (sends nothing) |
| [`POST /api/v1/listings/{listing_id}/publish/retry-fields`](#post-apiv1listingslisting_idpublishretry-fields) | Retry only the fields that failed to publish |
| [`POST /api/v1/listings/{listing_id}/refresh-status`](#post-apiv1listingslisting_idrefresh-status) | Check the marketplace status now (at most once per 5 minutes per listing) |
| [`POST /api/v1/listings/{listing_id}/regenerate`](#post-apiv1listingslisting_idregenerate) | Regenerate an existing listing |
| [`GET /api/v1/listings/{listing_id}/requirements`](#get-apiv1listingslisting_idrequirements) | The marketplace's limits and rules for each field of this listing |
| [`GET /api/v1/listings/{listing_id}/resolution`](#get-apiv1listingslisting_idresolution) | What Kuinn tried, changed and needs for this listing |
| [`GET /api/v1/listings/{listing_id}/status`](#get-apiv1listingslisting_idstatus) | Listing status (a convenience alias; poll jobs instead) |
| [`GET /api/v1/listings/{listing_id}/submissions`](#get-apiv1listingslisting_idsubmissions) | The listing's publish attempts with their per-field results, newest first |
| [`GET /api/v1/listings/{listing_id}/versions`](#get-apiv1listingslisting_idversions) | The listing's versions with who made, edited and approved each, newest first |

### GET /api/v1/listings

**List listings (the review queue).**

List the brand's listings, filtered by status, marketplace, product or Home bucket. `status=validated` or `needs_review` is the review queue, oldest first; any other filter is newest first.

| | |
|---|---|
| Operation id | `listings_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `ListingPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `bucket` | query | string (enum) or null | no | Only listings in this Home bucket (`HomeSummaryOut.listings`, the same definition), so the list a Home count opens holds exactly what it counts. `any_live` is live or partly live. | one of: `live`, `partly_live`, `any_live`, `in_progress`, `problem`, `ready_to_approve`, `ready_to_publish`, `draft`, `inactive` |
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |
| `marketplace` | query | Marketplace (enum) or null | no |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `product_id` | query | string (uuid) or null | no |  |  |
| `status` | query | ListingStatus (enum) or null | no |  | one of: `created`, `generating`, `validated`, `needs_review`, `approved`, `publishing`, `published`, `blocked`, `failed` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listings" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ListingPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of ListingOut | yes |  |  |
| `data[].approved_version_id` | string (uuid) or null | no |  |  |
| `data[].category` | string or null | no |  | pattern `^[a-z0-9_]{2,64}$` |
| `data[].created_at` | string (date-time) | yes |  |  |
| `data[].current_version_id` | string (uuid) or null | no |  |  |
| `data[].display_state` | string (enum) | no | The state every screen shows, computed by the server. `needs_you`: open blocking issues on the current version (`needs_you_count` of them) keep a person from approving it, whatever `status` says. The other values follow `status` (validated is ready_to_approve, approved is ready_to_list, publishing is submitting, failed is error). A stale reviewable listing is checked again with today's rules on read. Always sent; an older payload without it reads as its status's value. | one of: `draft`, `working`, `needs_you`, `needs_review`, `ready_to_approve`, `ready_to_list`, `submitting`, `published`, `blocked`, `error`; default `"draft"` |
| `data[].external_id` | string or null | no | The marketplace's id for the product (the Amazon ASIN), set once the marketplace reads it. With status published and marketplace_state inactive the product is on the marketplace but not buyable yet. | max length 128 |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].live_url` | string or null | no |  |  |
| `data[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `data[].marketplace_state` | MarketplaceState (enum) | yes |  | one of: `not_submitted`, `processing`, `pending_review`, `live`, `partially_live`, `inactive`, `rejected`, `removed` |
| `data[].needs_you_count` | integer | no | Open blocking issues on the current version (the seller's fixes). | min 0; default `0` |
| `data[].product_id` | string (uuid) | yes |  |  |
| `data[].remote_check` | RemoteCheckOut or null | no | SI11: the marketplace's dry-run check of a version before approval (Amazon VALIDATION_PREVIEW): pending, clean, issues or failed. Null when none ran. |  |
| `data[].remote_check.at` | string (date-time) or null | no |  |  |
| `data[].remote_check.status` | string (enum) | yes |  | one of: `pending`, `clean`, `issues`, `failed` |
| `data[].remote_check.version_id` | string (uuid) | yes |  |  |
| `data[].status` | ListingStatus (enum) | yes |  | one of: `created`, `generating`, `validated`, `needs_review`, `approved`, `publishing`, `published`, `blocked`, `failed` |
| `data[].status_changed_at` | string (date-time) | yes |  |  |
| `data[].status_reason` | string or null | no |  |  |
| `data[].updated_at` | string (date-time) | yes |  |  |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "category": "ethnic_wear_kurta_sets",
      "created_at": "2026-10-05T09:30:00Z",
      "current_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
      "id": "0b1c2d3e-0000-4000-8000-000000000201",
      "marketplace": "amazon",
      "marketplace_state": "not_submitted",
      "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
      "status": "needs_review",
      "status_changed_at": "2026-10-05T09:31:00Z",
      "updated_at": "2026-10-05T09:31:00Z"
    },
    {
      "approved_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
      "category": "ethnic_wear_kurta_sets",
      "created_at": "2026-10-05T09:30:00Z",
      "current_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
      "external_id": "B0EXAMPLE1",
      "id": "0b1c2d3e-0000-4000-8000-000000000203",
      "live_url": "https://www.amazon.in/dp/B0EXAMPLE1",
      "marketplace": "amazon",
      "marketplace_state": "inactive",
      "product_id": "0b1c2d3e-0000-4000-8000-000000000102",
      "status": "published",
      "status_changed_at": "2026-10-05T09:31:00Z",
      "updated_at": "2026-10-05T09:31:00Z"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### POST /api/v1/listings/approve

**Approve or reject a batch (maker-checker enforced).**

Approve or reject up to 200 listings. The approver is the JWT subject; whoever generated or edited a version cannot approve it (403 MAKER_CHECKER_VIOLATION per item). The request is 200 with each item's own `http_status` and `error`.

| | |
|---|---|
| Operation id | `listings_approve` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:approve`: owner, reviewer |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `BatchResult` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `ApproveRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `items` | array of ApproveItem | yes |  | min items 1; max items 200 |
| `items[].decision` | string (enum) | yes |  | one of: `approve`, `reject` |
| `items[].feedback` | string or null | no |  | min length 1; max length 2000 |
| `items[].listing_id` | string (uuid) | yes |  |  |
| `items[].listing_version_id` | string (uuid) | yes |  |  |
| `items[].reason_code` | string or null | no |  | pattern `^[a-z0-9_]{2,64}$` |
| `items[].regenerate` | boolean | no |  | default `false` |

Example (built from the schema; values are placeholders):

```json
{
  "items": [
    {
      "decision": "approve",
      "feedback": "string",
      "listing_id": "00000000-0000-4000-8000-000000000000",
      "listing_version_id": "00000000-0000-4000-8000-000000000000",
      "reason_code": "string",
      "regenerate": false
    }
  ]
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/listings/approve" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"items":[{"decision":"approve","feedback":"string","listing_id":"00000000-0000-4000-8000-000000000000","listing_version_id":"00000000-0000-4000-8000-000000000000","reason_code":"string","regenerate":false}]}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `BatchResult` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED`, `MAKER_CHECKER_VIOLATION` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

> **Note.** Maker-checker is checked per item: a refused item comes back inside the `200` body with `http_status` 403 and `error.error_code` `MAKER_CHECKER_VIOLATION`, and the other items still run. The top-level `403` is only `PERMISSION_DENIED` (a role without `listing:approve`, such as an operator). A reject with `regenerate` can also fail per item with 429 `BUDGET_EXCEEDED`. Source: `apps/api/app/services/review.py`, `scripts/e2e/acceptance.sh` (owner_self_approve_item_403).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `batch_id` | string (uuid) | yes |  |  |
| `items` | array of BatchItemResult | yes |  |  |
| `items[].error` | ErrorReport or null | no | Fields: see [ErrorReport](#errorreport). |  |
| `items[].http_status` | integer | yes |  | min 100; max 599 |
| `items[].job_id` | string (uuid) or null | no |  |  |
| `items[].listing_id` | string (uuid) | yes |  |  |
| `items[].listing_status` | ListingStatus (enum) or null | no |  | one of: `created`, `generating`, `validated`, `needs_review`, `approved`, `publishing`, `published`, `blocked`, `failed` |

200 example:

```json
{
  "batch_id": "0b1c2d3e-0000-4000-8000-000000000801",
  "items": [
    {
      "http_status": 200,
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "listing_status": "approved"
    }
  ]
}
```

[Back to the summary](#all-operations)

### POST /api/v1/listings/generate

**Start AI generation.**

Start AI generation for one product on one marketplace: 202 with the job.

| | |
|---|---|
| Operation id | `listings_generate` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:generate`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `JobAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `GenerateListingRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `category` | string or null | no |  | pattern `^[a-z0-9_]{2,64}$` |
| `force_regenerate` | boolean | no |  | default `false` |
| `marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `product_id` | string (uuid) | yes |  |  |
| `user_instructions` | string or null | no |  | min length 1; max length 2000 |

Example (built from the schema; values are placeholders):

```json
{
  "category": "string",
  "force_regenerate": false,
  "marketplace": "amazon",
  "product_id": "00000000-0000-4000-8000-000000000000",
  "user_instructions": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/listings/generate" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"category":"string","force_regenerate":false,"marketplace":"amazon","product_id":"00000000-0000-4000-8000-000000000000","user_instructions":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `JobAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED`, `BUDGET_EXCEEDED` |
| 503 | The marketplace is unavailable; try again. | `ErrorEnvelope` |  | `AI_CREDIT_EXHAUSTED`, `AI_PROVIDER_KEY_INVALID` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**Also returned.** The code returns these too; the contract does not list them yet:

| Status | Error codes | When | Source |
|---|---|---|---|
| 409 | `LISTING_PAUSED`, `LISTING_ARCHIVED`, `LISTING_BUSY`, `INVALID_STATUS_TRANSITION` | The listing is paused, archived, already generating, or in a status that cannot move. | apps/api/app/services/generation.py (_status_gate) |
| 429 | `BUDGET_EXCEEDED` | The tenant's daily AI budget is spent; `Retry-After` is the time to the next midnight UTC. | apps/api/app/api/v1/routers/listings.py (_budget), apps/api/app/services/budget.py |

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `estimated_duration_seconds` | integer | no |  | min 0; default `30` |
| `job_id` | string (uuid) | yes |  |  |
| `listing_id` | string (uuid) or null | no |  |  |
| `poll_url` | string | yes |  | min length 1 |
| `status` | JobState (enum) | no |  | one of: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled`, `dead_letter`; default `"queued"` |
| `waiting_for_slot` | boolean | no | True while a `queued` generation waits for a free slot: its brand already has the most generations on the queue (GENERATION_LIVE_JOBS_PER_TENANT). It starts on its own, oldest first, as the brand's earlier ones finish; nothing to retry. | default `false` |

202 example:

```json
{
  "estimated_duration_seconds": 30,
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301",
  "status": "queued",
  "waiting_for_slot": false
}
```

[Back to the summary](#all-operations)

### POST /api/v1/listings/generate/batch

**Draft many products in one call; it keeps going after the page closes.**

Draft many products (a variant drafts its style) on the given marketplaces, server-side: one call, and the run keeps going after the page closes. 202 with the batch and its driver job. Any product id that is not the brand's is 404 and nothing starts. One run per brand at a time (429 RATE_LIMITED); nothing left to draft is 409; 501 while bulk drafting is off.

| | |
|---|---|
| Operation id | `listings_generate_batch` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:generate`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `BatchDraftAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `BatchDraftRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `marketplaces` | array of Marketplace (enum) | yes |  | min items 1; max items 2 |
| `product_ids` | array of string (uuid) | yes |  | min items 1; max items 200 |

Example (built from the schema; values are placeholders):

```json
{
  "marketplaces": [
    "amazon"
  ],
  "product_ids": [
    "00000000-0000-4000-8000-000000000000"
  ]
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/listings/generate/batch" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"marketplaces":["amazon"],"product_ids":["00000000-0000-4000-8000-000000000000"]}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `BatchDraftAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED`, `BUDGET_EXCEEDED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| 503 | The marketplace is unavailable; try again. | `ErrorEnvelope` |  | `AI_CREDIT_EXHAUSTED`, `AI_PROVIDER_KEY_INVALID` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `batch_id` | string (uuid) | yes |  |  |
| `batch_url` | string | yes |  | min length 1 |
| `item_count` | integer | yes |  | min 1; max 20000 |
| `job_id` | string (uuid) | yes |  |  |
| `poll_url` | string | yes |  | min length 1 |

202 example:

```json
{
  "batch_id": "0b1c2d3e-0000-4000-8000-0000000000b1",
  "batch_url": "/api/v1/batches/0b1c2d3e-0000-4000-8000-0000000000b1",
  "item_count": 2,
  "job_id": "0b1c2d3e-0000-4000-8000-0000000000b2",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-0000000000b2"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/listings/publish

**Publish approved listings.**

Publish approved listings (owner or operator): 202 with per-item results. Each item is one `listing_publish` job; nothing is sent to the marketplace in the request. An item's own `http_status` and `error` say why it was refused (409 for a status, cap or account refusal, 404 for an unknown or another tenant's listing).

| | |
|---|---|
| Operation id | `listings_publish` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:publish`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `BatchAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `PublishRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `items` | array of PublishItem | yes |  | min items 1; max items 200 |
| `items[].listing_id` | string (uuid) | yes |  |  |
| `items[].listing_version_id` | string (uuid) or null | no |  |  |

Example (built from the schema; values are placeholders):

```json
{
  "items": [
    {
      "listing_id": "00000000-0000-4000-8000-000000000000",
      "listing_version_id": "00000000-0000-4000-8000-000000000000"
    }
  ]
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/listings/publish" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"items":[{"listing_id":"00000000-0000-4000-8000-000000000000","listing_version_id":"00000000-0000-4000-8000-000000000000"}]}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `BatchAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `batch_id` | string (uuid) | yes |  |  |
| `items` | array of BatchItemResult | yes |  |  |
| `items[].error` | ErrorReport or null | no | Fields: see [ErrorReport](#errorreport). |  |
| `items[].http_status` | integer | yes |  | min 100; max 599 |
| `items[].job_id` | string (uuid) or null | no |  |  |
| `items[].listing_id` | string (uuid) | yes |  |  |
| `items[].listing_status` | ListingStatus (enum) or null | no |  | one of: `created`, `generating`, `validated`, `needs_review`, `approved`, `publishing`, `published`, `blocked`, `failed` |
| `poll_url` | string | yes |  | min length 1 |

202 example:

```json
{
  "batch_id": "0b1c2d3e-0000-4000-8000-000000000801",
  "items": [
    {
      "http_status": 202,
      "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "listing_status": "publishing"
    }
  ],
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/listings/validate

**Run schema, rules and vision checks (200 with passed=false on a rules failure).**

Schema, rules and vision checks. A rules failure is 200 with `passed: false`, never 422; 422 is only for a malformed request.

| | |
|---|---|
| Operation id | `listings_validate` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:edit`: owner, operator |
| Idempotent | yes (a repeat with unchanged rules returns the stored result) |
| Success | 200 `ValidationSummary` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `ValidateRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `listing_id` | string (uuid) | yes |  |  |
| `listing_version_id` | string (uuid) or null | no |  |  |

Example (built from the schema; values are placeholders):

```json
{
  "listing_id": "00000000-0000-4000-8000-000000000000",
  "listing_version_id": "00000000-0000-4000-8000-000000000000"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/listings/validate" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"listing_id":"00000000-0000-4000-8000-000000000000","listing_version_id":"00000000-0000-4000-8000-000000000000"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ValidationSummary` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `blocking_count` | integer | no |  | min 0; default `0` |
| `listing_id` | string (uuid) | yes |  |  |
| `listing_version_id` | string (uuid) or null | no |  |  |
| `passed` | boolean | yes |  |  |
| `request_id` | string or null | no |  |  |
| `schema_version` | string | no |  | default `"3.0.0"` |
| `stages` | array of ValidationResult | no |  |  |
| `stages[].attempt` | integer | no |  | min 1; default `1` |
| `stages[].created_at` | string (date-time) | yes |  |  |
| `stages[].duration_ms` | integer | no |  | min 0; default `0` |
| `stages[].listing_id` | string (uuid) | yes |  |  |
| `stages[].listing_version_id` | string (uuid) or null | no |  |  |
| `stages[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `stages[].passed` | boolean | yes |  |  |
| `stages[].report` | ErrorReport | yes | Fields: see [ErrorReport](#errorreport). |  |
| `stages[].rules_version` | integer or null | no |  |  |
| `stages[].schema_version` | string | no |  | default `"3.0.0"` |
| `stages[].source` | ErrorSource (enum) | yes |  | one of: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `stages[].tenant_id` | string (uuid) | yes |  |  |
| `stages[].validation_run_id` | string (uuid) or null | no |  |  |
| `warning_count` | integer | no |  | min 0; default `0` |

200 example:

```json
{
  "blocking_count": 1,
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "listing_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
  "passed": false,
  "request_id": "req-example-0001",
  "schema_version": "2.0.0",
  "stages": [
    {
      "attempt": 1,
      "created_at": "2026-10-05T09:31:00Z",
      "duration_ms": 12,
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "listing_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
      "marketplace": "amazon",
      "passed": false,
      "report": {
        "attempts_used": 1,
        "error_code": "VALIDATION_FAILED",
        "errors": [
          {
            "error_class": "content_error",
            "error_code": "FIELD_TOO_LONG",
            "field": "content.title",
            "marketplace": "amazon",
            "message": "Title is 221 chars; Amazon limit is 200",
            "retry_class": "ai_correct",
            "retryable": true,
            "severity": "error",
            "source": "rules_engine",
            "suggestion": "Shorten to <= 200 chars"
          }
        ],
        "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
        "max_attempts": 3,
        "request_id": "req-example-0001",
        "retryable": true,
        "schema_version": "2.0.0",
        "status": "failed"
      },
      "rules_version": 3,
      "schema_version": "2.0.0",
      "source": "rules_engine",
      "tenant_id": "0b1c2d3e-0000-4000-8000-000000000001"
    }
  ],
  "warning_count": 0
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listings/{listing_id}

**Read one listing with its content and validation.**

One listing with its current content and latest validation. `ETag` is the current version id: send it as `If-Match` on the content PATCH.

| | |
|---|---|
| Operation id | `listings_get` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `ListingDetail` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listings/<listing_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ListingDetail` | `ETag` |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

Header `ETag` on 200: The current version (of the profile or the listing), a quoted UUID. Send it back as `If-Match` on the next PATCH.

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `affected_sections` | array of string (enum) | no | The sections that use a fact the seller answered after the last AI run that wrote that section (a generation, a whole regenerate, or a section regenerate or AI fix that covered it), in card order. A seller's edit or a fact-only version is not an AI run, so it never hides them; a fully locked section is left out. Regenerate with these `sections` and `for_answers: true` to use the answers. |  |
| `approve_hint` | string (enum) or null | no | Why `can_approve` is false: `own_work` (you made or edited this version), `no_other_approver` (and nobody else in the brand can approve it yet), `owner_can_enable` (the same, and you are an owner: turning on the brand's `owner_self_approval` lets you approve your own work, ADR-0031) or `not_approver` (your role does not approve). | one of: `own_work`, `no_other_approver`, `not_approver`, `owner_can_enable` |
| `approved_version_id` | string (uuid) or null | no |  |  |
| `can_approve` | boolean or null | no | Whether your role and maker-checker let you approve the current version (SI10). Null unless the listing is reviewable with a current version. The approve call still checks the rest (permission, stale checks, images). |  |
| `category` | string or null | no |  | pattern `^[a-z0-9_]{2,64}$` |
| `content` | CanonicalListing or null | no |  |  |
| `content.attribute_sources` | map of string to string | no |  | max keys 128; keys match `^[a-z0-9_]{1,64}$` |
| `content.attributes` | map of string to array of string or boolean or integer or number or string | no |  | keys match `^[a-z0-9_]{1,64}$` |
| `content.category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `content.claims` | array of Claim | no |  | max items 64 |
| `content.claims[].fact_keys` | array of string | yes |  |  |
| `content.claims[].id` | string (uuid) | yes |  |  |
| `content.claims[].status` | string (enum) | yes |  | one of: `supported`, `unsupported`, `removed` |
| `content.claims[].text_path` | string | yes |  |  |
| `content.confidence_score` | number or null | no |  | min 0; max 1 |
| `content.content` | ListingContent | yes |  |  |
| `content.content.bullets` | array of string | yes |  | min items 1; max items 10 |
| `content.content.description` | string | yes |  | min length 1; max length 5000 |
| `content.content.title` | string | yes |  | min length 1; max length 500 |
| `content.created_at` | string (date-time) or null | no |  |  |
| `content.generated_by_agent_run_id` | string (uuid) or null | no |  |  |
| `content.images` | array of ImageRef | no | Set by the backend from the product's images; a pipeline value is replaced. |  |
| `content.images[].image_id` | string (uuid) | yes |  |  |
| `content.images[].position` | integer | no |  | min 0; max 99; default `0` |
| `content.images[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `content.keyword_reasons` | array of KeywordReason | no |  | max items 50 |
| `content.keyword_reasons[].fact_keys` | array of string | no |  | max items 8 |
| `content.keyword_reasons[].reason` | string | yes |  | min length 1; max length 200 |
| `content.keyword_reasons[].source` | string (enum) | yes |  | one of: `product_facts`, `category`, `search_intent` |
| `content.keyword_reasons[].term` | string | yes |  | min length 1; max length 256 |
| `content.keyword_reasons[].used_in` | array of string (enum) | no |  | max items 4 |
| `content.keywords` | ListingKeywords | no |  |  |
| `content.keywords.hidden_terms` | array of string | no |  | max items 50 |
| `content.keywords.search_terms` | array of string | no |  | max items 50 |
| `content.listing_id` | string (uuid) or null | no |  |  |
| `content.locale` | const "en-IN" | no |  | default `"en-IN"` |
| `content.marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `content.product_id` | string (uuid) | yes |  |  |
| `content.schema_version` | string | no |  | default `"3.0.0"` |
| `content.status` | ListingStatus (enum) | no |  | one of: `created`, `generating`, `validated`, `needs_review`, `approved`, `publishing`, `published`, `blocked`, `failed`; default `"created"` |
| `content.version` | integer | no |  | min 1; default `1` |
| `created_at` | string (date-time) | yes |  |  |
| `current_version_id` | string (uuid) or null | no |  |  |
| `display_state` | string (enum) | no | The state every screen shows, computed by the server. `needs_you`: open blocking issues on the current version (`needs_you_count` of them) keep a person from approving it, whatever `status` says. The other values follow `status` (validated is ready_to_approve, approved is ready_to_list, publishing is submitting, failed is error). A stale reviewable listing is checked again with today's rules on read. Always sent; an older payload without it reads as its status's value. | one of: `draft`, `working`, `needs_you`, `needs_review`, `ready_to_approve`, `ready_to_list`, `submitting`, `published`, `blocked`, `error`; default `"draft"` |
| `external_id` | string or null | no | The marketplace's id for the product (the Amazon ASIN), set once the marketplace reads it. With status published and marketplace_state inactive the product is on the marketplace but not buyable yet. | max length 128 |
| `id` | string (uuid) | yes |  |  |
| `live_url` | string or null | no |  |  |
| `locked_paths` | array of string | no | The paths the seller edited (`content.title`, `content.bullets`, `content.description`, `keywords.search_terms`, `keywords.hidden_terms`, `attributes.<key>`). No regenerate changes them; `unlock` on the content PATCH releases one. Sorted. |  |
| `marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `marketplace_state` | MarketplaceState (enum) | yes |  | one of: `not_submitted`, `processing`, `pending_review`, `live`, `partially_live`, `inactive`, `rejected`, `removed` |
| `needs_you_count` | integer | no | Open blocking issues on the current version (the seller's fixes). | min 0; default `0` |
| `product_id` | string (uuid) | yes |  |  |
| `remote_check` | RemoteCheckOut or null | no | SI11: the marketplace's dry-run check of a version before approval (Amazon VALIDATION_PREVIEW): pending, clean, issues or failed. Null when none ran. |  |
| `remote_check.at` | string (date-time) or null | no |  |  |
| `remote_check.status` | string (enum) | yes |  | one of: `pending`, `clean`, `issues`, `failed` |
| `remote_check.version_id` | string (uuid) | yes |  |  |
| `self_approval` | boolean or null | no | ADR-0031: true when `can_approve` is true and you made or edited this version (an owner under the brand's `owner_self_approval`): the approval is recorded as a self-approval. Null when `can_approve` is null. |  |
| `status` | ListingStatus (enum) | yes |  | one of: `created`, `generating`, `validated`, `needs_review`, `approved`, `publishing`, `published`, `blocked`, `failed` |
| `status_changed_at` | string (date-time) | yes |  |  |
| `status_reason` | string or null | no |  |  |
| `updated_at` | string (date-time) | yes |  |  |
| `validation` | ValidationSummary or null | no |  |  |
| `validation.blocking_count` | integer | no |  | min 0; default `0` |
| `validation.listing_id` | string (uuid) | yes |  |  |
| `validation.listing_version_id` | string (uuid) or null | no |  |  |
| `validation.passed` | boolean | yes |  |  |
| `validation.request_id` | string or null | no |  |  |
| `validation.schema_version` | string | no |  | default `"3.0.0"` |
| `validation.stages` | array of ValidationResult | no |  |  |
| `validation.stages[].attempt` | integer | no |  | min 1; default `1` |
| `validation.stages[].created_at` | string (date-time) | yes |  |  |
| `validation.stages[].duration_ms` | integer | no |  | min 0; default `0` |
| `validation.stages[].listing_id` | string (uuid) | yes |  |  |
| `validation.stages[].listing_version_id` | string (uuid) or null | no |  |  |
| `validation.stages[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `validation.stages[].passed` | boolean | yes |  |  |
| `validation.stages[].report` | ErrorReport | yes | Fields: see [ErrorReport](#errorreport). |  |
| `validation.stages[].rules_version` | integer or null | no |  |  |
| `validation.stages[].schema_version` | string | no |  | default `"3.0.0"` |
| `validation.stages[].source` | ErrorSource (enum) | yes |  | one of: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `validation.stages[].tenant_id` | string (uuid) | yes |  |  |
| `validation.stages[].validation_run_id` | string (uuid) or null | no |  |  |
| `validation.warning_count` | integer | no |  | min 0; default `0` |

200 example:

```json
{
  "category": "ethnic_wear_kurta_sets",
  "content": {
    "attributes": {
      "color": "indigo",
      "material": "organic cotton",
      "size": "M"
    },
    "category": "ethnic_wear_kurta_sets",
    "confidence_score": 0.91,
    "content": {
      "bullets": [
        "100% organic cotton, GOTS certified",
        "Machine washable at 30 degrees C"
      ],
      "description": "A relaxed organic cotton kurta set in indigo.",
      "title": "Fabrica Organic Cotton Kurta Set for Women | Indigo"
    },
    "created_at": "2026-10-05T09:30:00Z",
    "images": [
      {
        "image_id": "0b1c2d3e-0000-4000-8000-000000000501",
        "position": 0,
        "slot": "main"
      }
    ],
    "keywords": {
      "hidden_terms": [
        "indigo kurta"
      ],
      "search_terms": [
        "organic cotton kurta"
      ]
    },
    "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
    "locale": "en-IN",
    "marketplace": "amazon",
    "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
    "schema_version": "2.0.0",
    "status": "needs_review",
    "version": 1
  },
  "created_at": "2026-10-05T09:30:00Z",
  "current_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
  "id": "0b1c2d3e-0000-4000-8000-000000000201",
  "marketplace": "amazon",
  "marketplace_state": "not_submitted",
  "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
  "status": "needs_review",
  "status_changed_at": "2026-10-05T09:31:00Z",
  "updated_at": "2026-10-05T09:31:00Z",
  "validation": {
    "blocking_count": 1,
    "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
    "listing_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
    "passed": false,
    "request_id": "req-example-0001",
    "schema_version": "2.0.0",
    "stages": [
      {
        "attempt": 1,
        "created_at": "2026-10-05T09:31:00Z",
        "duration_ms": 12,
        "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
        "listing_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
        "marketplace": "amazon",
        "passed": false,
        "report": {
          "attempts_used": 1,
          "error_code": "VALIDATION_FAILED",
          "errors": [
            {
              "error_class": "content_error",
              "error_code": "FIELD_TOO_LONG",
              "field": "content.title",
              "marketplace": "amazon",
              "message": "Title is 221 chars; Amazon limit is 200",
              "retry_class": "ai_correct",
              "retryable": true,
              "severity": "error",
              "source": "rules_engine",
              "suggestion": "Shorten to <= 200 chars"
            }
          ],
          "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
          "max_attempts": 3,
          "request_id": "req-example-0001",
          "retryable": true,
          "schema_version": "2.0.0",
          "status": "failed"
        },
        "rules_version": 3,
        "schema_version": "2.0.0",
        "source": "rules_engine",
        "tenant_id": "0b1c2d3e-0000-4000-8000-000000000001"
      }
    ],
    "warning_count": 0
  }
}
```

[Back to the summary](#all-operations)

### PATCH /api/v1/listings/{listing_id}/content

**Edit content (creates a new version).**

A human edit: creates a new version, and the editor can no longer approve it. `If-Match` names the version the edit is based on (409 STALE_VERSION when it is not current).

| | |
|---|---|
| Operation id | `listings_content_patch` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:edit`: owner, operator |
| Idempotent | no (guarded by If-Match) |
| Success | 200 `ListingDetail` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |
| `If-Match` | header | string | yes | The quoted `current_version_id` the edit is based on, e.g. "<uuid>". A stale value is 409 STALE_VERSION. | pattern `^"[0-9a-f-]{36}"$` |

#### Request body

Content type `application/json`, required. Schema: `ListingContentPatch`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `attributes` | map of string to array of string or boolean or integer or number or string or null | no |  | max keys 200; keys match `^[a-z0-9_]{1,64}$` |
| `content` | ListingContent | yes |  |  |
| `content.bullets` | array of string | yes |  | min items 1; max items 10 |
| `content.description` | string | yes |  | min length 1; max length 5000 |
| `content.title` | string | yes |  | min length 1; max length 500 |
| `keywords` | ListingKeywords or null | no |  |  |
| `keywords.hidden_terms` | array of string | no |  | max items 50 |
| `keywords.search_terms` | array of string | no |  | max items 50 |
| `unlock` | array of string | no | Locked paths to release, so a regenerate may rewrite them again. Every path this edit changes is locked (an edited path stays locked). Content sent unchanged with only `unlock` makes no new version. | max items 256 |

Example (built from the schema; values are placeholders):

```json
{
  "attributes": {
    "example_key": "string"
  },
  "content": {
    "bullets": [
      "string"
    ],
    "description": "string",
    "title": "string"
  },
  "keywords": {
    "hidden_terms": [
      "string"
    ],
    "search_terms": [
      "string"
    ]
  },
  "unlock": [
    "string"
  ]
}
```

#### Example call

```bash
curl -X PATCH "http://localhost:8000/api/v1/listings/<listing_id>/content" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H 'If-Match: "<ETAG>"' \
  -H "Content-Type: application/json" \
  -d '{"attributes":{"example_key":"string"},"content":{"bullets":["string"],"description":"string","title":"string"},"keywords":{"hidden_terms":["string"],"search_terms":["string"]},"unlock":["string"]}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ListingDetail` | `ETag` |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `STALE_VERSION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

Header `ETag` on 200: The current version (of the profile or the listing), a quoted UUID. Send it back as `If-Match` on the next PATCH.

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `affected_sections` | array of string (enum) | no | The sections that use a fact the seller answered after the last AI run that wrote that section (a generation, a whole regenerate, or a section regenerate or AI fix that covered it), in card order. A seller's edit or a fact-only version is not an AI run, so it never hides them; a fully locked section is left out. Regenerate with these `sections` and `for_answers: true` to use the answers. |  |
| `approve_hint` | string (enum) or null | no | Why `can_approve` is false: `own_work` (you made or edited this version), `no_other_approver` (and nobody else in the brand can approve it yet), `owner_can_enable` (the same, and you are an owner: turning on the brand's `owner_self_approval` lets you approve your own work, ADR-0031) or `not_approver` (your role does not approve). | one of: `own_work`, `no_other_approver`, `not_approver`, `owner_can_enable` |
| `approved_version_id` | string (uuid) or null | no |  |  |
| `can_approve` | boolean or null | no | Whether your role and maker-checker let you approve the current version (SI10). Null unless the listing is reviewable with a current version. The approve call still checks the rest (permission, stale checks, images). |  |
| `category` | string or null | no |  | pattern `^[a-z0-9_]{2,64}$` |
| `content` | CanonicalListing or null | no |  |  |
| `content.attribute_sources` | map of string to string | no |  | max keys 128; keys match `^[a-z0-9_]{1,64}$` |
| `content.attributes` | map of string to array of string or boolean or integer or number or string | no |  | keys match `^[a-z0-9_]{1,64}$` |
| `content.category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `content.claims` | array of Claim | no |  | max items 64 |
| `content.claims[].fact_keys` | array of string | yes |  |  |
| `content.claims[].id` | string (uuid) | yes |  |  |
| `content.claims[].status` | string (enum) | yes |  | one of: `supported`, `unsupported`, `removed` |
| `content.claims[].text_path` | string | yes |  |  |
| `content.confidence_score` | number or null | no |  | min 0; max 1 |
| `content.content` | ListingContent | yes |  |  |
| `content.content.bullets` | array of string | yes |  | min items 1; max items 10 |
| `content.content.description` | string | yes |  | min length 1; max length 5000 |
| `content.content.title` | string | yes |  | min length 1; max length 500 |
| `content.created_at` | string (date-time) or null | no |  |  |
| `content.generated_by_agent_run_id` | string (uuid) or null | no |  |  |
| `content.images` | array of ImageRef | no | Set by the backend from the product's images; a pipeline value is replaced. |  |
| `content.images[].image_id` | string (uuid) | yes |  |  |
| `content.images[].position` | integer | no |  | min 0; max 99; default `0` |
| `content.images[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `content.keyword_reasons` | array of KeywordReason | no |  | max items 50 |
| `content.keyword_reasons[].fact_keys` | array of string | no |  | max items 8 |
| `content.keyword_reasons[].reason` | string | yes |  | min length 1; max length 200 |
| `content.keyword_reasons[].source` | string (enum) | yes |  | one of: `product_facts`, `category`, `search_intent` |
| `content.keyword_reasons[].term` | string | yes |  | min length 1; max length 256 |
| `content.keyword_reasons[].used_in` | array of string (enum) | no |  | max items 4 |
| `content.keywords` | ListingKeywords | no |  |  |
| `content.keywords.hidden_terms` | array of string | no |  | max items 50 |
| `content.keywords.search_terms` | array of string | no |  | max items 50 |
| `content.listing_id` | string (uuid) or null | no |  |  |
| `content.locale` | const "en-IN" | no |  | default `"en-IN"` |
| `content.marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `content.product_id` | string (uuid) | yes |  |  |
| `content.schema_version` | string | no |  | default `"3.0.0"` |
| `content.status` | ListingStatus (enum) | no |  | one of: `created`, `generating`, `validated`, `needs_review`, `approved`, `publishing`, `published`, `blocked`, `failed`; default `"created"` |
| `content.version` | integer | no |  | min 1; default `1` |
| `created_at` | string (date-time) | yes |  |  |
| `current_version_id` | string (uuid) or null | no |  |  |
| `display_state` | string (enum) | no | The state every screen shows, computed by the server. `needs_you`: open blocking issues on the current version (`needs_you_count` of them) keep a person from approving it, whatever `status` says. The other values follow `status` (validated is ready_to_approve, approved is ready_to_list, publishing is submitting, failed is error). A stale reviewable listing is checked again with today's rules on read. Always sent; an older payload without it reads as its status's value. | one of: `draft`, `working`, `needs_you`, `needs_review`, `ready_to_approve`, `ready_to_list`, `submitting`, `published`, `blocked`, `error`; default `"draft"` |
| `external_id` | string or null | no | The marketplace's id for the product (the Amazon ASIN), set once the marketplace reads it. With status published and marketplace_state inactive the product is on the marketplace but not buyable yet. | max length 128 |
| `id` | string (uuid) | yes |  |  |
| `live_url` | string or null | no |  |  |
| `locked_paths` | array of string | no | The paths the seller edited (`content.title`, `content.bullets`, `content.description`, `keywords.search_terms`, `keywords.hidden_terms`, `attributes.<key>`). No regenerate changes them; `unlock` on the content PATCH releases one. Sorted. |  |
| `marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `marketplace_state` | MarketplaceState (enum) | yes |  | one of: `not_submitted`, `processing`, `pending_review`, `live`, `partially_live`, `inactive`, `rejected`, `removed` |
| `needs_you_count` | integer | no | Open blocking issues on the current version (the seller's fixes). | min 0; default `0` |
| `product_id` | string (uuid) | yes |  |  |
| `remote_check` | RemoteCheckOut or null | no | SI11: the marketplace's dry-run check of a version before approval (Amazon VALIDATION_PREVIEW): pending, clean, issues or failed. Null when none ran. |  |
| `remote_check.at` | string (date-time) or null | no |  |  |
| `remote_check.status` | string (enum) | yes |  | one of: `pending`, `clean`, `issues`, `failed` |
| `remote_check.version_id` | string (uuid) | yes |  |  |
| `self_approval` | boolean or null | no | ADR-0031: true when `can_approve` is true and you made or edited this version (an owner under the brand's `owner_self_approval`): the approval is recorded as a self-approval. Null when `can_approve` is null. |  |
| `status` | ListingStatus (enum) | yes |  | one of: `created`, `generating`, `validated`, `needs_review`, `approved`, `publishing`, `published`, `blocked`, `failed` |
| `status_changed_at` | string (date-time) | yes |  |  |
| `status_reason` | string or null | no |  |  |
| `updated_at` | string (date-time) | yes |  |  |
| `validation` | ValidationSummary or null | no |  |  |
| `validation.blocking_count` | integer | no |  | min 0; default `0` |
| `validation.listing_id` | string (uuid) | yes |  |  |
| `validation.listing_version_id` | string (uuid) or null | no |  |  |
| `validation.passed` | boolean | yes |  |  |
| `validation.request_id` | string or null | no |  |  |
| `validation.schema_version` | string | no |  | default `"3.0.0"` |
| `validation.stages` | array of ValidationResult | no |  |  |
| `validation.stages[].attempt` | integer | no |  | min 1; default `1` |
| `validation.stages[].created_at` | string (date-time) | yes |  |  |
| `validation.stages[].duration_ms` | integer | no |  | min 0; default `0` |
| `validation.stages[].listing_id` | string (uuid) | yes |  |  |
| `validation.stages[].listing_version_id` | string (uuid) or null | no |  |  |
| `validation.stages[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `validation.stages[].passed` | boolean | yes |  |  |
| `validation.stages[].report` | ErrorReport | yes | Fields: see [ErrorReport](#errorreport). |  |
| `validation.stages[].rules_version` | integer or null | no |  |  |
| `validation.stages[].schema_version` | string | no |  | default `"3.0.0"` |
| `validation.stages[].source` | ErrorSource (enum) | yes |  | one of: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `validation.stages[].tenant_id` | string (uuid) | yes |  |  |
| `validation.stages[].validation_run_id` | string (uuid) or null | no |  |  |
| `validation.warning_count` | integer | no |  | min 0; default `0` |

200 example:

```json
{
  "category": "ethnic_wear_kurta_sets",
  "content": {
    "attributes": {
      "color": "indigo",
      "material": "organic cotton",
      "size": "M"
    },
    "category": "ethnic_wear_kurta_sets",
    "confidence_score": 0.91,
    "content": {
      "bullets": [
        "100% organic cotton, GOTS certified",
        "Machine washable at 30 degrees C"
      ],
      "description": "A relaxed organic cotton kurta set in indigo.",
      "title": "Fabrica Organic Cotton Kurta Set for Women | Indigo"
    },
    "created_at": "2026-10-05T09:30:00Z",
    "images": [
      {
        "image_id": "0b1c2d3e-0000-4000-8000-000000000501",
        "position": 0,
        "slot": "main"
      }
    ],
    "keywords": {
      "hidden_terms": [
        "indigo kurta"
      ],
      "search_terms": [
        "organic cotton kurta"
      ]
    },
    "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
    "locale": "en-IN",
    "marketplace": "amazon",
    "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
    "schema_version": "2.0.0",
    "status": "needs_review",
    "version": 1
  },
  "created_at": "2026-10-05T09:30:00Z",
  "current_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
  "id": "0b1c2d3e-0000-4000-8000-000000000201",
  "marketplace": "amazon",
  "marketplace_state": "not_submitted",
  "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
  "status": "needs_review",
  "status_changed_at": "2026-10-05T09:31:00Z",
  "updated_at": "2026-10-05T09:31:00Z"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/listings/{listing_id}/fixes/apply

**Apply the fixes Kuinn suggested for this listing (auto-fix off), then re-check or send it again.**

Client item 20: with the brand's "Let Kuinn fix safe listing errors automatically" off, each fix Kuinn finds waits as a suggestion. This applies them for one listing: the suggested repairs go live and the re-check, resend or fix job runs as it would with the setting on. 409 when the listing is paused, archived or busy, or has no open marketplace error.

| | |
|---|---|
| Operation id | `listings_fixes_apply` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:edit`: owner, operator |
| Idempotent | no |
| Success | 200 `FixesAppliedOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/listings/<listing_id>/fixes/apply" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `FixesAppliedOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `INVALID_STATUS_TRANSITION`, `LISTING_BUSY` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `job_id` | string (uuid) or null | no | The re-check, resend or fix job that now runs, or null when none was needed. |  |
| `released` | integer | yes | Suggested repairs made live by this call (0 on a replay). | min 0 |

200 example:

```json
{
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "released": 1
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listings/{listing_id}/history

**The listing's audit history, newest first.**

The listing's audit history (approvals, denials, rejections, edits), newest first.

| | |
|---|---|
| Operation id | `listings_history` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `ListingHistoryPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listings/<listing_id>/history" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ListingHistoryPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of AuditEventOut | yes |  |  |
| `data[].action` | string | yes |  |  |
| `data[].actor_name` | string or null | no | Item 17: for a person (`actor_type` `user`) who is a member of this brand, the display name, else the email. Null for Kuinn, the support team, an erased account and anyone who is not a member. |  |
| `data[].actor_type` | string (enum) | yes |  | one of: `user`, `system`, `staff` |
| `data[].actor_user_id` | string (uuid) or null | no |  |  |
| `data[].after` | object (free-form) or null | no |  |  |
| `data[].before` | object (free-form) or null | no |  |  |
| `data[].entity_id` | string (uuid) | yes |  |  |
| `data[].entity_type` | string | yes |  |  |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].job_id` | string (uuid) or null | no |  |  |
| `data[].occurred_at` | string (date-time) | yes |  |  |
| `data[].reason` | string or null | no |  |  |
| `data[].request_id` | string or null | no |  |  |
| `data[].review` | AuditReviewOut or null | no | For `listing.approved` and `listing.rejected`: the version decided on, the reason code (never the free-text feedback) and whether the approval was a self-approval. Null for other events (a `listing.self_approved` event, ADR-0031, sits beside its `listing.approved`). |  |
| `data[].review.listing_version_id` | string (uuid) or null | no |  |  |
| `data[].review.reason_code` | string or null | no | The reject reason. The reviewer's free-text feedback is never sent here. |  |
| `data[].review.self_approval` | boolean | no | ADR-0031: an owner approved its own work under the brand's `owner_self_approval`. | default `false` |
| `data[].review.version` | integer or null | no | The version's number. | min 1 |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "action": "listing.approved",
      "actor_name": "Priya Sharma",
      "actor_type": "user",
      "actor_user_id": "0b1c2d3e-0000-4000-8000-000000000003",
      "after": {
        "status": "approved"
      },
      "before": {
        "status": "needs_review"
      },
      "entity_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "entity_type": "listing",
      "id": "0b1c2d3e-0000-4000-8000-000000001201",
      "occurred_at": "2026-10-05T09:31:00Z",
      "request_id": "req-example-0001"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listings/{listing_id}/issue-history

**Every marketplace issue of this listing, who handles it, and each fix Kuinn made (before, after, reason, outcome).**

Feedback item 20: every marketplace ERROR of the listing in plain words with who handles it (Kuinn, you, the marketplace side or Kuinn's team), and each fix Kuinn made with its before and after values, reason and outcome. A read: the engine never runs here.

| | |
|---|---|
| Operation id | `listings_issue_history` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `IssueHistoryOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listings/<listing_id>/issue-history" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `IssueHistoryOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `attempts` | array of HistoryAttemptOut | no | Newest first. | max items 10 |
| `attempts[].actor` | string (enum) | yes |  | one of: `user`, `system` |
| `attempts[].at` | string (date-time) | yes |  |  |
| `attempts[].fix_ids` | array of string (uuid) | no | The fixes Kuinn made after this attempt. | max items 50 |
| `attempts[].issue_ids` | array of string (uuid) | no | The issues first seen on this attempt. | max items 50 |
| `attempts[].kind` | string (enum) | yes |  | one of: `precheck`, `submission` |
| `attempts[].number` | integer | yes |  | min 0; max 99 |
| `attempts[].outcome` | string (enum) | yes |  | one of: `clean`, `issues`, `failed`, `pending`, `accepted`, `partially_accepted`, `rejected`, `error`, `live`, `superseded` |
| `attempts[].version` | integer | yes |  | min 1 |
| `counts` | HistoryCountsOut | yes |  |  |
| `counts.fixed` | integer | no |  | min 0; default `0` |
| `counts.fixing` | integer | no |  | min 0; default `0` |
| `counts.marketplace` | integer | no |  | min 0; default `0` |
| `counts.needs_you` | integer | no |  | min 0; default `0` |
| `counts.staff` | integer | no |  | min 0; default `0` |
| `fixes` | array of FixOut | no | Every fix Kuinn made, newest first. | max items 100 |
| `fixes[].after` | string or null | no | The value Kuinn sends now (null: not shown). | max length 500 |
| `fixes[].at` | string (date-time) | yes |  |  |
| `fixes[].before` | string or null | no | The value the marketplace refused. | max length 500 |
| `fixes[].field` | string | yes |  | min length 1; max length 192 |
| `fixes[].id` | string (uuid) | yes |  |  |
| `fixes[].issue_id` | string (uuid) or null | no |  |  |
| `fixes[].kind` | string (enum) | yes |  | one of: `repair`, `content_fix`, `ai_correction` |
| `fixes[].outcome` | string (enum) | yes |  | one of: `waiting`, `sent`, `accepted`, `refused`, `replaced` |
| `fixes[].reason` | string | yes |  | min length 1; max length 300 |
| `fixes[].rule` | string or null | no |  | max length 64 |
| `fixes[].suggested` | boolean | no | Client item 20: with the brand's auto-fix off, Kuinn only suggests this fix; it is `waiting` until the seller applies it (`POST /listings/{id}/fixes/apply`). | default `false` |
| `issues` | array of HistoryIssueOut | no | Every marketplace ERROR of the listing, newest first. | max items 100 |
| `issues[].action` | string or null | no | What the seller does, when it is theirs. | max length 1000 |
| `issues[].cause` | string | yes | What went wrong, in plain words. | min length 1; max length 1000 |
| `issues[].error_code` | ErrorCode (enum) | yes |  | one of the [error codes](#error-codes) |
| `issues[].field` | string | yes |  | min length 1; max length 192 |
| `issues[].first_seen_at` | string (date-time) | yes |  |  |
| `issues[].group` | string (enum) | yes |  | one of: `content_data`, `missing_attribute`, `image`, `identifier_exemption`, `category_mismatch`, `account_permission`, `marketplace_system`, `unknown` |
| `issues[].handler` | string (enum) | yes |  | one of: `kuinn`, `you`, `marketplace`, `staff` |
| `issues[].id` | string (uuid) | yes |  |  |
| `issues[].lane` | string (enum) or null | no |  | one of: `auto_repair`, `auto_content`, `ai_field`, `seller`, `marketplace`, `retry`, `staff` |
| `issues[].last_seen_at` | string (date-time) | yes |  |  |
| `issues[].marketplace_code` | string or null | no |  | max length 64 |
| `issues[].marketplace_message` | string or null | no | The marketplace's own words, scrubbed. | max length 1000 |
| `issues[].occurrences` | integer | yes |  | min 1 |
| `issues[].resolved_at` | string (date-time) or null | no |  |  |
| `issues[].status` | string (enum) | yes |  | one of: `open`, `auto_fixed`, `resolved`, `dismissed` |
| `issues[].suggested` | boolean | no | Client item 20: with the brand's auto-fix off, Kuinn has a fix for this open issue (a value change, a content fix or an AI rewrite) that waits until the seller applies it (`POST /listings/{id}/fixes/apply`). | default `false` |
| `issues[].value_submitted` | string or null | no |  | max length 500 |
| `marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |

200 example:

```json
{
  "attempts": [
    {
      "actor": "user",
      "at": "2026-10-05T09:31:00Z",
      "fix_ids": [
        "0b1c2d3e-0000-4000-8000-000000001701"
      ],
      "issue_ids": [
        "0b1c2d3e-0000-4000-8000-000000001001",
        "0b1c2d3e-0000-4000-8000-000000001002"
      ],
      "kind": "submission",
      "number": 1,
      "outcome": "rejected",
      "version": 1
    }
  ],
  "counts": {
    "fixed": 1,
    "fixing": 0,
    "marketplace": 0,
    "needs_you": 1,
    "staff": 0
  },
  "fixes": [
    {
      "after": "Navy Blue",
      "at": "2026-10-05T09:31:00Z",
      "before": "navy blue",
      "field": "attributes.color",
      "id": "0b1c2d3e-0000-4000-8000-000000001701",
      "issue_id": "0b1c2d3e-0000-4000-8000-000000001001",
      "kind": "repair",
      "outcome": "accepted",
      "reason": "The marketplace accepts only values from its own list, so Kuinn sent the matching value from that list.",
      "rule": "enum_fold"
    }
  ],
  "issues": [
    {
      "action": "Write the fabric detail the way Amazon's message shows (for example 60% cotton, 40% polyester), then send the listing again.",
      "cause": "Amazon needs a percentage for each fabric in the material detail.",
      "error_code": "PATTERN_MISMATCH",
      "field": "attributes.fabric_type",
      "first_seen_at": "2026-10-05T09:31:00Z",
      "group": "content_data",
      "handler": "you",
      "id": "0b1c2d3e-0000-4000-8000-000000001002",
      "lane": "seller",
      "last_seen_at": "2026-10-05T09:31:00Z",
      "marketplace_code": "18280",
      "marketplace_message": "fabric_type must include a percentage.",
      "occurrences": 1,
      "status": "open",
      "value_submitted": "cotton"
    },
    {
      "action": "Pick a value from Amazon's list for that detail, then send the listing again.",
      "cause": "Amazon accepts only values from its own list for this detail, and the value sent is not on it.",
      "error_code": "VALUE_NOT_ALLOWED",
      "field": "attributes.color",
      "first_seen_at": "2026-10-05T09:31:00Z",
      "group": "content_data",
      "handler": "kuinn",
      "id": "0b1c2d3e-0000-4000-8000-000000001001",
      "lane": "auto_repair",
      "last_seen_at": "2026-10-05T09:31:00Z",
      "marketplace_code": "90244",
      "marketplace_message": "The value for 'color' is not one of the allowed values.",
      "occurrences": 1,
      "resolved_at": "2026-10-05T09:31:00Z",
      "status": "resolved",
      "value_submitted": "navy blue"
    }
  ],
  "marketplace": "amazon"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listings/{listing_id}/preview

**Preview the marketplace payload of the current version (sends nothing).**

What the marketplace adapter would send for the current version, per SKU, with its mapping errors. Sends nothing and needs no marketplace account. 409 LISTING_BUSY while the listing has no version or is generating; 501 for a marketplace with no adapter yet.

| | |
|---|---|
| Operation id | `listings_preview` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `MarketplacePreview` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listings/<listing_id>/preview" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `MarketplacePreview` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `LISTING_BUSY` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `items` | array of PreviewItem | no |  |  |
| `items[].item_role` | string (enum) | yes |  | one of: `standalone`, `parent`, `child` |
| `items[].payload` | map of string to JsonValue | no |  |  |
| `items[].product_id` | string (uuid) | yes |  |  |
| `items[].seller_sku` | string | yes |  | min length 1; max length 64 |
| `listing_id` | string (uuid) | yes |  |  |
| `marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `product_type` | string or null | no |  | max length 128 |
| `report` | ErrorReport | yes | Fields: see [ErrorReport](#errorreport). |  |
| `schema_version` | string | no |  | default `"3.0.0"` |
| `version` | integer | yes |  | min 1 |

200 example:

```json
{
  "items": [
    {
      "item_role": "standalone",
      "payload": {
        "attributes": {
          "item_name": [
            {
              "language_tag": "en_IN",
              "marketplace_id": "A21TJRUUN4KGV",
              "value": "Indigo Organic Cotton Kurta"
            }
          ],
          "main_product_image_locator": [
            {
              "marketplace_id": "A21TJRUUN4KGV",
              "media_location": "image:0b1c2d3e-0000-4000-8000-000000000501"
            }
          ]
        },
        "productType": "SHIRT",
        "requirements": "LISTING_PRODUCT_ONLY"
      },
      "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
      "seller_sku": "KURTA-001"
    }
  ],
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "marketplace": "amazon",
  "product_type": "SHIRT",
  "report": {
    "attempts_used": 1,
    "errors": [],
    "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
    "max_attempts": 3,
    "retryable": false,
    "schema_version": "2.0.0",
    "status": "passed"
  },
  "schema_version": "2.0.0",
  "version": 1
}
```

[Back to the summary](#all-operations)

### POST /api/v1/listings/{listing_id}/publish/retry-fields

**Retry only the fields that failed to publish.**

Retry only the fields that failed to publish (invariant 10): a new attempt that resends the fields whose latest result failed, as a `patch`. 409 when nothing may be retried; 501 "Flipkart is not enabled" for a Flipkart listing while `FLIPKART_ENABLED=false`.

| | |
|---|---|
| Operation id | `listings_retry_fields` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:publish`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `JobAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/listings/<listing_id>/publish/retry-fields" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `JobAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `DUPLICATE_SUBMISSION_BLOCKED`, `INVALID_STATUS_TRANSITION`, `LISTING_BUSY`, `SUBMISSION_ATTEMPTS_EXHAUSTED`, `AUTH_EXPIRED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `estimated_duration_seconds` | integer | no |  | min 0; default `30` |
| `job_id` | string (uuid) | yes |  |  |
| `listing_id` | string (uuid) or null | no |  |  |
| `poll_url` | string | yes |  | min length 1 |
| `status` | JobState (enum) | no |  | one of: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled`, `dead_letter`; default `"queued"` |
| `waiting_for_slot` | boolean | no | True while a `queued` generation waits for a free slot: its brand already has the most generations on the queue (GENERATION_LIVE_JOBS_PER_TENANT). It starts on its own, oldest first, as the brand's earlier ones finish; nothing to retry. | default `false` |

202 example:

```json
{
  "estimated_duration_seconds": 30,
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301",
  "status": "queued",
  "waiting_for_slot": false
}
```

[Back to the summary](#all-operations)

### POST /api/v1/listings/{listing_id}/refresh-status

**Check the marketplace status now (at most once per 5 minutes per listing).**

Check the marketplace status now: 202 with the sync job (a live one is returned as is). Allowed on a `published` listing, or a `failed/publish_partial` one after a partial accept; 409 otherwise, 429 for a second request within 5 minutes.

| | |
|---|---|
| Operation id | `listings_refresh_status` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:publish`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `JobAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/listings/<listing_id>/refresh-status" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `JobAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION`, `LISTING_BUSY` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `estimated_duration_seconds` | integer | no |  | min 0; default `30` |
| `job_id` | string (uuid) | yes |  |  |
| `listing_id` | string (uuid) or null | no |  |  |
| `poll_url` | string | yes |  | min length 1 |
| `status` | JobState (enum) | no |  | one of: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled`, `dead_letter`; default `"queued"` |
| `waiting_for_slot` | boolean | no | True while a `queued` generation waits for a free slot: its brand already has the most generations on the queue (GENERATION_LIVE_JOBS_PER_TENANT). It starts on its own, oldest first, as the brand's earlier ones finish; nothing to retry. | default `false` |

202 example:

```json
{
  "estimated_duration_seconds": 30,
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301",
  "status": "queued",
  "waiting_for_slot": false
}
```

[Back to the summary](#all-operations)

### POST /api/v1/listings/{listing_id}/regenerate

**Regenerate an existing listing.**

Regenerate an existing listing, or only some `sections` of it; a reviewer may do this, but may not generate fresh. The seller's locked edits are never rewritten.

| | |
|---|---|
| Operation id | `listings_regenerate` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:regenerate`: owner, operator, reviewer |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `JobAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, optional (the body may be omitted). Schema: `RegenerateRequest or null`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `for_answers` | boolean | no | The seller's answers asked for it (`affected_sections`); recorded as the run's reason. Needs `sections`. | default `false` |
| `instructions` | string or null | no |  | min length 1; max length 2000 |
| `sections` | array of string (enum) or null | no | Rewrite only these sections; every other part of the listing stays as it is. Locked paths are never rewritten (422 VALIDATION_FAILED on `sections` when every path asked for is locked). Omitted: the whole listing, locked paths kept. | min items 1; max items 5 |

Example (built from the schema; values are placeholders):

```json
{
  "for_answers": false,
  "instructions": "string",
  "sections": [
    "title"
  ]
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/listings/<listing_id>/regenerate" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"for_answers":false,"instructions":"string","sections":["title"]}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `JobAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED`, `BUDGET_EXCEEDED` |
| 503 | The marketplace is unavailable; try again. | `ErrorEnvelope` |  | `AI_CREDIT_EXHAUSTED`, `AI_PROVIDER_KEY_INVALID` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**Also returned.** The code returns these too; the contract does not list them yet:

| Status | Error codes | When | Source |
|---|---|---|---|
| 409 | `LISTING_PAUSED`, `LISTING_ARCHIVED`, `LISTING_BUSY`, `INVALID_STATUS_TRANSITION` | The listing is paused, archived, already generating, or in a status that cannot move. | apps/api/app/services/generation.py (_status_gate) |
| 429 | `BUDGET_EXCEEDED` | The tenant's daily AI budget is spent; `Retry-After` is the time to the next midnight UTC. | apps/api/app/api/v1/routers/listings.py (_budget), apps/api/app/services/budget.py |

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `estimated_duration_seconds` | integer | no |  | min 0; default `30` |
| `job_id` | string (uuid) | yes |  |  |
| `listing_id` | string (uuid) or null | no |  |  |
| `poll_url` | string | yes |  | min length 1 |
| `status` | JobState (enum) | no |  | one of: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled`, `dead_letter`; default `"queued"` |
| `waiting_for_slot` | boolean | no | True while a `queued` generation waits for a free slot: its brand already has the most generations on the queue (GENERATION_LIVE_JOBS_PER_TENANT). It starts on its own, oldest first, as the brand's earlier ones finish; nothing to retry. | default `false` |

202 example:

```json
{
  "estimated_duration_seconds": 30,
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301",
  "status": "queued",
  "waiting_for_slot": false
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listings/{listing_id}/requirements

**The marketplace's limits and rules for each field of this listing.**

The marketplace's limits and rules for each field of this listing, read from the same rules and category template the checks run on: length and count limits, banned words, claims that need an attribute, and each attribute's level and allowed values. It gives no verdict (the checks decide).

| | |
|---|---|
| Operation id | `listings_requirements` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `ListingRequirementsOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listings/<listing_id>/requirements" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ListingRequirementsOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `attributes` | array of AttributeRequirementOut | no |  |  |
| `attributes[].allowed_count` | integer | no |  | min 0; default `0` |
| `attributes[].allowed_values` | array of string | no | The first 100 allowed values; empty means any value. |  |
| `attributes[].key` | string | yes |  | pattern `^[a-z0-9_]{1,64}$` |
| `attributes[].level` | string (enum) | yes |  | one of: `required`, `conditional`, `recommended`, `optional`, `unsupported` |
| `attributes[].max_length` | integer or null | no | Characters. | greater than 0 |
| `attributes[].unit` | string or null | no | A measurement's unit, as the template names it. |  |
| `attributes[].value_type` | string (enum) or null | no |  | one of: `text`, `enum`, `number`, `boolean`, `measurement` |
| `category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `fields` | array of FieldRequirementOut | no |  |  |
| `fields[].banned_count` | integer | no | Every banned word or phrase on the field. | min 0; default `0` |
| `fields[].banned_terms` | array of string | no | The first 60 banned words or phrases. |  |
| `fields[].max_bytes` | integer or null | no | UTF-8 bytes (Amazon backend keywords). | greater than 0 |
| `fields[].max_chars` | integer or null | no |  | greater than 0 |
| `fields[].max_items` | integer or null | no |  | greater than 0 |
| `fields[].max_words` | integer or null | no |  | greater than 0 |
| `fields[].min_bytes` | integer or null | no |  | greater than 0 |
| `fields[].min_chars` | integer or null | no |  | greater than 0 |
| `fields[].min_items` | integer or null | no |  | greater than 0 |
| `fields[].min_words` | integer or null | no |  | greater than 0 |
| `fields[].path` | string (enum) | yes | The field; `content.bullets[*]` is each bullet, `*` every text field. | one of: `content.title`, `content.bullets`, `content.bullets[*]`, `content.description`, `keywords.search_terms`, `keywords.hidden_terms`, `*` |
| `fields[].rules` | array of string | no | Plain lines for the other rules: claims that need an attribute, formats, patterns that are not allowed. |  |
| `has_template` | boolean | yes | False when the category has no current template. |  |
| `listing_id` | string (uuid) | yes |  |  |
| `marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `rules_version` | integer | yes |  | min 0 |

200 example:

```json
{
  "attributes": [
    {
      "key": "color",
      "level": "required",
      "value_type": "text"
    },
    {
      "allowed_count": 3,
      "allowed_values": [
        "Cotton",
        "Silk",
        "Rayon"
      ],
      "key": "fabric_type",
      "level": "required",
      "value_type": "enum"
    },
    {
      "key": "neck_style",
      "level": "recommended",
      "value_type": "text"
    }
  ],
  "category": "ethnic_wear_kurta_sets",
  "fields": [
    {
      "banned_count": 3,
      "banned_terms": [
        "best",
        "guaranteed",
        "free shipping"
      ],
      "max_chars": 200,
      "min_chars": 5,
      "path": "content.title",
      "rules": []
    },
    {
      "max_items": 5,
      "path": "content.bullets"
    },
    {
      "max_chars": 500,
      "path": "content.bullets[*]"
    },
    {
      "max_chars": 2000,
      "path": "content.description"
    },
    {
      "max_bytes": 250,
      "path": "keywords.hidden_terms"
    },
    {
      "banned_count": 2,
      "banned_terms": [
        "best seller",
        "#1"
      ],
      "path": "*",
      "rules": [
        "No links, web addresses, emails or phone numbers.",
        "Claims like “organic”, “gots”, “certified” need the certification attribute on the product."
      ]
    }
  ],
  "has_template": true,
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "marketplace": "amazon",
  "rules_version": 3
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listings/{listing_id}/resolution

**What Kuinn tried, changed and needs for this listing.**

SI11: the resolution timeline (state, cycles used, dry-run verdict, attempts newest first with their failures and changes, and the next step). A read: the engine never runs here.

| | |
|---|---|
| Operation id | `listings_resolution` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `ResolutionOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listings/<listing_id>/resolution" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ResolutionOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `attempts` | array of AttemptOut | no | Newest first. | max items 10 |
| `attempts[].actor` | string (enum) | yes |  | one of: `user`, `system` |
| `attempts[].at` | string (date-time) | yes |  |  |
| `attempts[].changed` | array of ChangeOut | no |  | max items 50 |
| `attempts[].changed[].field` | string | yes |  | min length 1; max length 192 |
| `attempts[].changed[].kind` | string (enum) | yes |  | one of: `repair`, `content_fix`, `ai_correction`, `seller_answer` |
| `attempts[].changed[].rule` | string or null | no |  | max length 64 |
| `attempts[].changed[].summary` | string | yes |  | min length 1; max length 300 |
| `attempts[].failed` | array of AttemptFailureOut | no |  | max items 50 |
| `attempts[].failed[].cause` | string (enum) | yes |  | one of: `seller_fact`, `ai_content`, `mapping`, `image`, `marketplace`, `unknown` |
| `attempts[].failed[].field` | string | yes |  | min length 1; max length 192 |
| `attempts[].failed[].lane` | string (enum) | yes |  | one of: `auto_repair`, `auto_content`, `ai_field`, `seller`, `marketplace`, `retry`, `staff` |
| `attempts[].failed[].marketplace_code` | string or null | no |  | max length 64 |
| `attempts[].failed[].message` | string | yes |  | min length 1; max length 1000 |
| `attempts[].kind` | string (enum) | yes |  | one of: `precheck`, `submission` |
| `attempts[].number` | integer | yes | The send's order on the listing, across its versions (1 for the first send, capped at 99); 0 for a pre-check. | min 0; max 99 |
| `attempts[].outcome` | string (enum) | yes |  | one of: `clean`, `issues`, `failed`, `pending`, `accepted`, `partially_accepted`, `rejected`, `error`, `live`, `superseded` |
| `attempts[].version` | integer | yes |  | min 1 |
| `cycles_used` | integer | yes |  | min 0; max 3 |
| `max_cycles` | const 3 | no |  | default `3` |
| `next_step` | NextStepOut | yes |  |  |
| `next_step.kind` | string (enum) | yes |  | one of: `none`, `wait`, `approve`, `answer`, `marketplace`, `resume`, `regenerate`, `recategorize`, `edit_identifier`, `edit_content` |
| `next_step.task_ids` | array of string (uuid) | no |  | max items 20 |
| `next_step.text` | string | no |  | max length 300; default `""` |
| `remote_check` | RemoteCheckOut or null | no | The marketplace's dry-run verdict (Amazon VALIDATION_PREVIEW) on one version. |  |
| `remote_check.at` | string (date-time) or null | no |  |  |
| `remote_check.status` | string (enum) | yes |  | one of: `pending`, `clean`, `issues`, `failed` |
| `remote_check.version_id` | string (uuid) | yes |  |  |
| `state` | string (enum) | yes |  | one of: `checking`, `fixing`, `resubmitted`, `fix_ready`, `needs_you`, `needs_marketplace`, `stopped`, `live`, `idle` |

200 example:

```json
{
  "attempts": [
    {
      "actor": "system",
      "at": "2026-10-05T09:31:00Z",
      "changed": [],
      "failed": [
        {
          "cause": "seller_fact",
          "field": "attributes.color",
          "lane": "seller",
          "marketplace_code": "90220",
          "message": "The value for 'color' is not one of the allowed values."
        }
      ],
      "kind": "precheck",
      "number": 0,
      "outcome": "issues",
      "version": 1
    }
  ],
  "cycles_used": 1,
  "max_cycles": 3,
  "next_step": {
    "kind": "answer",
    "task_ids": [
      "0b1c2d3e-0000-4000-8000-000000001101"
    ],
    "text": "Answer the open question so Kuinn can fix the listing."
  },
  "remote_check": {
    "at": "2026-10-05T09:31:00Z",
    "status": "issues",
    "version_id": "0b1c2d3e-0000-4000-8000-000000000202"
  },
  "state": "needs_you"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listings/{listing_id}/status

**Listing status (a convenience alias; poll jobs instead).**

Status by listing id: a convenience alias; poll `/jobs/{job_id}` for progress.

| | |
|---|---|
| Operation id | `listings_status` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `ListingStatusOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listings/<listing_id>/status" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ListingStatusOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `listing_id` | string (uuid) | yes |  |  |
| `marketplace_state` | MarketplaceState (enum) | yes |  | one of: `not_submitted`, `processing`, `pending_review`, `live`, `partially_live`, `inactive`, `rejected`, `removed` |
| `status` | ListingStatus (enum) | yes |  | one of: `created`, `generating`, `validated`, `needs_review`, `approved`, `publishing`, `published`, `blocked`, `failed` |
| `status_changed_at` | string (date-time) | yes |  |  |
| `status_reason` | string or null | no |  |  |

200 example:

```json
{
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "marketplace_state": "not_submitted",
  "status": "needs_review",
  "status_changed_at": "2026-10-05T09:31:00Z"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listings/{listing_id}/submissions

**The listing's publish attempts with their per-field results, newest first.**

The listing's publish attempts, newest first: per attempt the operation, the paths a field retry resent, the outcome, the justification of a retry, each SKU's field results and the one ErrorReport. Storage keys, digests and raw marketplace bodies are never returned.

| | |
|---|---|
| Operation id | `listings_submissions` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `SubmissionPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listings/<listing_id>/submissions" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `SubmissionPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of SubmissionOut | yes |  |  |
| `data[].attempt` | integer | yes |  | min 1; max 3 |
| `data[].created_at` | string (date-time) | yes |  |  |
| `data[].error` | ErrorReport or null | no | Fields: see [ErrorReport](#errorreport). |  |
| `data[].error_code` | ErrorCode (enum) or null | no |  | one of the [error codes](#error-codes) |
| `data[].field_paths` | array of string or null | no |  |  |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].items` | array of SubmissionItemOut | no |  |  |
| `data[].items[].fields` | array of FieldResult | no |  |  |
| `data[].items[].fields[].error` | ErrorItem or null | no |  |  |
| `data[].items[].fields[].error.auto_fixable` | boolean | no |  | default `false` |
| `data[].items[].fields[].error.error_class` | ErrorClass (enum) or null | no |  | one of: `missing_data`, `invalid_value`, `category_mismatch`, `variation_error`, `media_error`, `content_error`, `identifier_error`, `compliance_error`, `account_permission`, `marketplace_technical`, `unknown` |
| `data[].items[].fields[].error.error_code` | ErrorCode (enum) | yes |  | one of the [error codes](#error-codes) |
| `data[].items[].fields[].error.field` | string | yes |  |  |
| `data[].items[].fields[].error.fix_action` | FixAction (enum) or null | no |  | one of: `remap_value`, `reformat`, `derive_field`, `rebuild_variation` |
| `data[].items[].fields[].error.gate` | Gate (enum) or null | no |  | one of: `identity`, `classification`, `attributes`, `variants`, `media`, `content`, `compliance`, `commercial`, `submission` |
| `data[].items[].fields[].error.marketplace` | Marketplace (enum) or null | no |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `data[].items[].fields[].error.message` | string | yes |  | min length 1; max length 1000 |
| `data[].items[].fields[].error.raw_code` | string or null | no |  | max length 128 |
| `data[].items[].fields[].error.retry_class` | RetryClass (enum) or null | no |  | one of: `auto_retry`, `ai_correct`, `user_action`, `system_failure` |
| `data[].items[].fields[].error.retryable` | boolean | yes |  |  |
| `data[].items[].fields[].error.rule_id` | string (uuid) or null | no |  |  |
| `data[].items[].fields[].error.severity` | Severity (enum) | no |  | one of: `error`, `warning`; default `"error"` |
| `data[].items[].fields[].error.source` | ErrorSource (enum) | yes |  | one of: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `data[].items[].fields[].error.suggestion` | string or null | no |  | min length 1; max length 1000 |
| `data[].items[].fields[].error.value_submitted` | string or null | no |  |  |
| `data[].items[].fields[].field` | string | yes |  |  |
| `data[].items[].fields[].status` | string (enum) | yes |  | one of: `succeeded`, `failed`, `skipped` |
| `data[].items[].listing_item_id` | string (uuid) | yes |  |  |
| `data[].items[].marketplace_state` | ItemMarketplaceState (enum) | yes |  | one of: `not_submitted`, `processing`, `pending_review`, `live`, `inactive`, `rejected`, `removed` |
| `data[].items[].seller_sku` | string | yes |  | min length 1; max length 64 |
| `data[].listing_version_id` | string (uuid) | yes |  |  |
| `data[].operation` | string (enum) | yes |  | one of: `create`, `update`, `patch` |
| `data[].outcome` | string (enum) | yes |  | one of: `pending`, `accepted`, `partially_accepted`, `rejected`, `error`, `live`, `superseded` |
| `data[].requested_by_user_id` | string (uuid) | yes |  |  |
| `data[].resolved_at` | string (date-time) or null | no |  |  |
| `data[].responded_at` | string (date-time) or null | no |  |  |
| `data[].retry_justification` | string (enum) or null | no |  | one of: `changed_input`, `retryable_condition`, `marketplace_transition`, `human_resolution` |
| `data[].sent_at` | string (date-time) or null | no |  |  |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "attempt": 1,
      "created_at": "2026-10-05T09:30:00Z",
      "id": "0b1c2d3e-0000-4000-8000-000000001301",
      "items": [
        {
          "fields": [
            {
              "field": "content.description",
              "status": "succeeded"
            },
            {
              "field": "content.title",
              "status": "succeeded"
            }
          ],
          "listing_item_id": "0b1c2d3e-0000-4000-8000-000000001401",
          "marketplace_state": "processing",
          "seller_sku": "KURTA-001"
        }
      ],
      "listing_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
      "operation": "create",
      "outcome": "accepted",
      "requested_by_user_id": "0b1c2d3e-0000-4000-8000-000000000002",
      "responded_at": "2026-10-05T09:31:00Z",
      "sent_at": "2026-10-05T09:30:00Z"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listings/{listing_id}/versions

**The listing's versions with who made, edited and approved each, newest first.**

The listing's versions, newest first: who made, edited and approved each one.

| | |
|---|---|
| Operation id | `listings_versions` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `ListingVersionPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listings/<listing_id>/versions" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ListingVersionPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of ListingVersionOut | yes |  |  |
| `data[].approved_at` | string (date-time) or null | no |  |  |
| `data[].approved_by` | VersionPersonOut or null | no | A member of this brand named on a version (item 17, client feedback 11 Nov 2026). |  |
| `data[].approved_by.name` | string or null | no | The display name, else the email. Null for an erased account. |  |
| `data[].approved_by.user_id` | string (uuid) | yes |  |  |
| `data[].created_at` | string (date-time) | yes |  |  |
| `data[].edited_by` | VersionPersonOut or null | no | The member whose edit made this version. |  |
| `data[].edited_by.name` | string or null | no | The display name, else the email. Null for an erased account. |  |
| `data[].edited_by.user_id` | string (uuid) | yes |  |  |
| `data[].generated_by` | VersionPersonOut | yes | The maker: the member who asked Kuinn for the draft (or imported it); an edit keeps its parent's. |  |
| `data[].generated_by.name` | string or null | no | The display name, else the email. Null for an erased account. |  |
| `data[].generated_by.user_id` | string (uuid) | yes |  |  |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].origin` | string (enum) | yes |  | one of: `generation`, `regeneration`, `edit`, `import` |
| `data[].self_approved` | boolean | no | ADR-0031: an owner approved its own work under `owner_self_approval`. | default `false` |
| `data[].version` | integer | yes | The version's number. | min 1 |
| `data[].written_by` | string (enum) | yes | Who wrote the content: `kuinn` for a generation or regeneration (an automatic fix included), `person` for an edit or an import. | one of: `kuinn`, `person` |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "approved_at": "2026-10-05T09:31:00Z",
      "approved_by": {
        "name": "Priya Sharma",
        "user_id": "0b1c2d3e-0000-4000-8000-000000000003"
      },
      "created_at": "2026-10-05T09:30:00Z",
      "generated_by": {
        "name": "Ravi Kumar",
        "user_id": "0b1c2d3e-0000-4000-8000-000000000002"
      },
      "id": "0b1c2d3e-0000-4000-8000-000000000202",
      "origin": "generation",
      "self_approved": false,
      "version": 1,
      "written_by": "kuinn"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

## Jobs

Every background job is readable here. Poll a `job_id` from any 202 answer.

| Operation | Purpose |
|---|---|
| [`GET /api/v1/jobs/{job_id}`](#get-apiv1jobsjob_id) | The job envelope, read from job_runs |
| [`POST /api/v1/jobs/{job_id}/cancel`](#post-apiv1jobsjob_idcancel) | Cancel a queued job |

### GET /api/v1/jobs/{job_id}

**The job envelope, read from job_runs.**

The job envelope, read from `job_runs`, never from the queue.

| | |
|---|---|
| Operation id | `jobs_get` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `JobEnvelope` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `job_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/jobs/<job_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `JobEnvelope` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `attempt` | integer | no |  | min 0; max 3; default `0` |
| `error` | ErrorReport or null | no | Fields: see [ErrorReport](#errorreport). |  |
| `finished_at` | string (date-time) or null | no |  |  |
| `job_id` | string (uuid) | yes |  |  |
| `kind` | JobKind (enum) | yes |  | one of: `listing_generate`, `listing_publish`, `listing_status_sync`, `bulk_import`, `image_compliance`, `brand_embed`, `health_scan`, `monitor_pass` |
| `listing_id` | string (uuid) or null | no |  |  |
| `max_attempts` | integer | no |  | min 1; max 3; default `3` |
| `progress_pct` | integer | no |  | min 0; max 100; default `0` |
| `queued_at` | string (date-time) | yes |  |  |
| `request_id` | string | yes |  | min length 1; max length 128 |
| `result_url` | string or null | no |  |  |
| `schema_version` | string | no |  | default `"3.0.0"` |
| `stage` | PipelineStage (enum) or null | no |  | one of: `load_context`, `retrieve_brand`, `content_agent`, `keyword_agent`, `attribute_agent`, `image_agent`, `merge_outputs`, `validate_schema`, `validate_rules`, `validate_vision`, `correct`, `quality_check` |
| `started_at` | string (date-time) or null | no |  |  |
| `status` | JobState (enum) | yes |  | one of: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled`, `dead_letter` |
| `waiting_for_slot` | boolean | no | True while a `queued` generation waits for a free slot: its brand already has the most generations on the queue (GENERATION_LIVE_JOBS_PER_TENANT). It starts on its own, oldest first, as the brand's earlier ones finish; nothing to retry. | default `false` |

200 example:

```json
{
  "attempt": 1,
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "kind": "listing_generate",
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "max_attempts": 3,
  "progress_pct": 40,
  "queued_at": "2026-10-05T09:30:00Z",
  "request_id": "req-example-0001",
  "schema_version": "2.0.0",
  "stage": "content_agent",
  "started_at": "2026-10-05T09:31:00Z",
  "status": "running",
  "waiting_for_slot": false
}
```

[Back to the summary](#all-operations)

### POST /api/v1/jobs/{job_id}/cancel

**Cancel a queued job.**

Cancel a queued job; a finished one is 409 INVALID_STATUS_TRANSITION.

| | |
|---|---|
| Operation id | `jobs_cancel` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:generate`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `JobEnvelope` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `job_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/jobs/<job_id>/cancel" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `JobEnvelope` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `attempt` | integer | no |  | min 0; max 3; default `0` |
| `error` | ErrorReport or null | no | Fields: see [ErrorReport](#errorreport). |  |
| `finished_at` | string (date-time) or null | no |  |  |
| `job_id` | string (uuid) | yes |  |  |
| `kind` | JobKind (enum) | yes |  | one of: `listing_generate`, `listing_publish`, `listing_status_sync`, `bulk_import`, `image_compliance`, `brand_embed`, `health_scan`, `monitor_pass` |
| `listing_id` | string (uuid) or null | no |  |  |
| `max_attempts` | integer | no |  | min 1; max 3; default `3` |
| `progress_pct` | integer | no |  | min 0; max 100; default `0` |
| `queued_at` | string (date-time) | yes |  |  |
| `request_id` | string | yes |  | min length 1; max length 128 |
| `result_url` | string or null | no |  |  |
| `schema_version` | string | no |  | default `"3.0.0"` |
| `stage` | PipelineStage (enum) or null | no |  | one of: `load_context`, `retrieve_brand`, `content_agent`, `keyword_agent`, `attribute_agent`, `image_agent`, `merge_outputs`, `validate_schema`, `validate_rules`, `validate_vision`, `correct`, `quality_check` |
| `started_at` | string (date-time) or null | no |  |  |
| `status` | JobState (enum) | yes |  | one of: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled`, `dead_letter` |
| `waiting_for_slot` | boolean | no | True while a `queued` generation waits for a free slot: its brand already has the most generations on the queue (GENERATION_LIVE_JOBS_PER_TENANT). It starts on its own, oldest first, as the brand's earlier ones finish; nothing to retry. | default `false` |

200 example:

```json
{
  "attempt": 1,
  "finished_at": "2026-10-05T09:31:00Z",
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "kind": "listing_generate",
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "max_attempts": 3,
  "progress_pct": 40,
  "queued_at": "2026-10-05T09:30:00Z",
  "request_id": "req-example-0001",
  "schema_version": "2.0.0",
  "started_at": "2026-10-05T09:31:00Z",
  "status": "cancelled",
  "waiting_for_slot": false
}
```

[Back to the summary](#all-operations)

## Issues

The issue inbox: problems the system found on listings, with a suggested fix.

| Operation | Purpose |
|---|---|
| [`GET /api/v1/issues`](#get-apiv1issues) | The issue inbox (open issues by default) |
| [`POST /api/v1/issues/{issue_id}/dismiss`](#post-apiv1issuesissue_iddismiss) | Dismiss an open warning (errors cannot be dismissed) |

### GET /api/v1/issues

**The issue inbox (open issues by default).**

The brand's issues, newest first; open ones unless `status` says otherwise.

| | |
|---|---|
| Operation id | `issues_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `IssuePage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `error_code` | query | ErrorCode (enum) or null | no |  | one of the [error codes](#error-codes) |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |
| `listing_id` | query | string (uuid) or null | no |  |  |
| `marketplace` | query | Marketplace (enum) or null | no |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `source` | query | ErrorSource (enum) or null | no |  | one of: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `status` | query | string (enum) | no |  | one of: `open`, `auto_fixed`, `resolved`, `dismissed`; default `"open"` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/issues" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `IssuePage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of IssueOut | yes |  |  |
| `data[].action_taken` | string or null | no |  |  |
| `data[].auto_fixable` | boolean | yes |  |  |
| `data[].cause` | string (enum) or null | no |  | one of: `seller_fact`, `ai_content`, `mapping`, `image`, `marketplace`, `unknown` |
| `data[].created_at` | string (date-time) | yes |  |  |
| `data[].error_class` | ErrorClass (enum) | yes |  | one of: `missing_data`, `invalid_value`, `category_mismatch`, `variation_error`, `media_error`, `content_error`, `identifier_error`, `compliance_error`, `account_permission`, `marketplace_technical`, `unknown` |
| `data[].error_code` | ErrorCode (enum) | yes |  | one of the [error codes](#error-codes) |
| `data[].field_path` | string | yes |  |  |
| `data[].first_seen_at` | string (date-time) | yes |  |  |
| `data[].fix_action` | FixAction (enum) or null | no |  | one of: `remap_value`, `reformat`, `derive_field`, `rebuild_variation` |
| `data[].human_task_id` | string (uuid) or null | no |  |  |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].lane` | string (enum) or null | no |  | one of: `auto_repair`, `auto_content`, `ai_field`, `seller`, `marketplace`, `retry`, `staff` |
| `data[].last_seen_at` | string (date-time) | yes |  |  |
| `data[].listing_id` | string (uuid) | yes |  |  |
| `data[].listing_item_id` | string (uuid) or null | no |  |  |
| `data[].listing_version_id` | string (uuid) or null | no |  |  |
| `data[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `data[].marketplace_code` | string or null | no |  |  |
| `data[].message` | string | yes |  |  |
| `data[].occurrences` | integer | yes |  |  |
| `data[].plain_message` | string or null | no |  |  |
| `data[].product_id` | string (uuid) or null | no | The listing's product, so an inbox row can name its SKU. Set on the list read. |  |
| `data[].raw_message` | string or null | no |  |  |
| `data[].recurrence_of_id` | string (uuid) or null | no |  |  |
| `data[].resolution` | string (enum) or null | no |  | one of: `deterministic_fix`, `ai_correction`, `human_answer`, `human_edit`, `regenerated`, `revalidated_clean`, `marketplace_cleared`, `accepted_warning` |
| `data[].resolved_at` | string (date-time) or null | no |  |  |
| `data[].resolved_by_user_id` | string (uuid) or null | no |  |  |
| `data[].retry_class` | RetryClass (enum) | yes |  | one of: `auto_retry`, `ai_correct`, `user_action`, `system_failure` |
| `data[].severity` | Severity (enum) | yes |  | one of: `error`, `warning` |
| `data[].source` | ErrorSource (enum) | yes |  | one of: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `data[].status` | string (enum) | yes |  | one of: `open`, `auto_fixed`, `resolved`, `dismissed` |
| `data[].suggestion` | string or null | no |  |  |
| `data[].updated_at` | string (date-time) | yes |  |  |
| `data[].value_submitted` | string or null | no |  |  |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "auto_fixable": false,
      "created_at": "2026-10-05T09:30:00Z",
      "error_class": "content_error",
      "error_code": "VALUE_NOT_ALLOWED",
      "field_path": "content.title",
      "first_seen_at": "2026-10-05T09:30:00Z",
      "id": "0b1c2d3e-0000-4000-8000-000000001001",
      "last_seen_at": "2026-10-05T09:30:00Z",
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "listing_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
      "marketplace": "amazon",
      "message": "The title uses a word the brand avoids.",
      "occurrences": 1,
      "retry_class": "user_action",
      "severity": "warning",
      "source": "rules_engine",
      "status": "open",
      "suggestion": "Remove the word.",
      "updated_at": "2026-10-05T09:30:00Z"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### POST /api/v1/issues/{issue_id}/dismiss

**Dismiss an open warning (errors cannot be dismissed).**

Accept an open warning (reviewer or owner). An error is never dismissed: the Rules Engine stays the arbiter (409 INVALID_STATUS_TRANSITION).

| | |
|---|---|
| Operation id | `issues_dismiss` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:approve`: owner, reviewer |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `IssueOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `issue_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/issues/<issue_id>/dismiss" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `IssueOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `action_taken` | string or null | no |  |  |
| `auto_fixable` | boolean | yes |  |  |
| `cause` | string (enum) or null | no |  | one of: `seller_fact`, `ai_content`, `mapping`, `image`, `marketplace`, `unknown` |
| `created_at` | string (date-time) | yes |  |  |
| `error_class` | ErrorClass (enum) | yes |  | one of: `missing_data`, `invalid_value`, `category_mismatch`, `variation_error`, `media_error`, `content_error`, `identifier_error`, `compliance_error`, `account_permission`, `marketplace_technical`, `unknown` |
| `error_code` | ErrorCode (enum) | yes |  | one of the [error codes](#error-codes) |
| `field_path` | string | yes |  |  |
| `first_seen_at` | string (date-time) | yes |  |  |
| `fix_action` | FixAction (enum) or null | no |  | one of: `remap_value`, `reformat`, `derive_field`, `rebuild_variation` |
| `human_task_id` | string (uuid) or null | no |  |  |
| `id` | string (uuid) | yes |  |  |
| `lane` | string (enum) or null | no |  | one of: `auto_repair`, `auto_content`, `ai_field`, `seller`, `marketplace`, `retry`, `staff` |
| `last_seen_at` | string (date-time) | yes |  |  |
| `listing_id` | string (uuid) | yes |  |  |
| `listing_item_id` | string (uuid) or null | no |  |  |
| `listing_version_id` | string (uuid) or null | no |  |  |
| `marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `marketplace_code` | string or null | no |  |  |
| `message` | string | yes |  |  |
| `occurrences` | integer | yes |  |  |
| `plain_message` | string or null | no |  |  |
| `product_id` | string (uuid) or null | no | The listing's product, so an inbox row can name its SKU. Set on the list read. |  |
| `raw_message` | string or null | no |  |  |
| `recurrence_of_id` | string (uuid) or null | no |  |  |
| `resolution` | string (enum) or null | no |  | one of: `deterministic_fix`, `ai_correction`, `human_answer`, `human_edit`, `regenerated`, `revalidated_clean`, `marketplace_cleared`, `accepted_warning` |
| `resolved_at` | string (date-time) or null | no |  |  |
| `resolved_by_user_id` | string (uuid) or null | no |  |  |
| `retry_class` | RetryClass (enum) | yes |  | one of: `auto_retry`, `ai_correct`, `user_action`, `system_failure` |
| `severity` | Severity (enum) | yes |  | one of: `error`, `warning` |
| `source` | ErrorSource (enum) | yes |  | one of: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `status` | string (enum) | yes |  | one of: `open`, `auto_fixed`, `resolved`, `dismissed` |
| `suggestion` | string or null | no |  |  |
| `updated_at` | string (date-time) | yes |  |  |
| `value_submitted` | string or null | no |  |  |

200 example:

```json
{
  "auto_fixable": false,
  "created_at": "2026-10-05T09:30:00Z",
  "error_class": "content_error",
  "error_code": "VALUE_NOT_ALLOWED",
  "field_path": "content.title",
  "first_seen_at": "2026-10-05T09:30:00Z",
  "id": "0b1c2d3e-0000-4000-8000-000000001001",
  "last_seen_at": "2026-10-05T09:30:00Z",
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "listing_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
  "marketplace": "amazon",
  "message": "The title uses a word the brand avoids.",
  "occurrences": 1,
  "resolution": "accepted_warning",
  "resolved_at": "2026-10-05T09:31:00Z",
  "resolved_by_user_id": "0b1c2d3e-0000-4000-8000-000000000003",
  "retry_class": "user_action",
  "severity": "warning",
  "source": "rules_engine",
  "status": "dismissed",
  "suggestion": "Remove the word.",
  "updated_at": "2026-10-05T09:31:00Z"
}
```

[Back to the summary](#all-operations)

## Tasks

The human task inbox: questions only a person can answer (a missing fact, a reconnect).

| Operation | Purpose |
|---|---|
| [`GET /api/v1/tasks`](#get-apiv1tasks) | The human task inbox (open tasks by default) |
| [`POST /api/v1/tasks/{task_id}/answer`](#post-apiv1taskstask_idanswer) | Answer a fact question |
| [`POST /api/v1/tasks/{task_id}/close`](#post-apiv1taskstask_idclose) | Close an account task (marketplace_error_review, permission_decision) as done or dismissed |

### GET /api/v1/tasks

**The human task inbox (open tasks by default).**

The brand's human tasks, newest first; open ones unless `status` says otherwise.

| | |
|---|---|
| Operation id | `tasks_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `TaskPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |
| `status` | query | string (enum) | no |  | one of: `open`, `answered`, `applied`, `cancelled`; default `"open"` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/tasks" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `TaskPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of TaskOut | yes |  |  |
| `data[].answered_at` | string (date-time) or null | no |  |  |
| `data[].answered_by_user_id` | string (uuid) or null | no |  |  |
| `data[].applied_at` | string (date-time) or null | no |  |  |
| `data[].blocking` | boolean | no | An open listing ERROR waits on this answer, so the question blocks that listing (a photo question can too). Set on the list read; false once closed. | default `false` |
| `data[].cancelled_reason` | string or null | no |  |  |
| `data[].colourway_id` | string (uuid) or null | no |  |  |
| `data[].created_at` | string (date-time) | yes |  |  |
| `data[].expected_answer` | object (free-form) | yes |  |  |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].image_id` | string (uuid) or null | no |  |  |
| `data[].kind` | string (enum) | yes |  | one of: `missing_fact`, `conflicting_facts`, `unverified_declaration`, `approval_or_evidence`, `permission_decision`, `reconnect_account`, `image_replacement`, `marketplace_error_review`, `category_review` |
| `data[].marketplace_account_id` | string (uuid) or null | no |  |  |
| `data[].product_id` | string (uuid) or null | no |  |  |
| `data[].question` | string | yes |  |  |
| `data[].reason` | string | yes |  |  |
| `data[].resolution` | string (enum) or null | no | SI9: how an account task (marketplace_error_review, permission_decision) was closed; null for every other task. | one of: `done`, `dismissed` |
| `data[].resume_batch_id` | string (uuid) or null | no |  |  |
| `data[].resume_from` | string (enum) | yes |  | one of: `generate`, `validate`, `publish` |
| `data[].status` | string (enum) | yes |  | one of: `open`, `answered`, `applied`, `cancelled` |
| `data[].suggestions` | array of any JSON value | yes |  |  |
| `data[].target_path` | string or null | no |  |  |
| `data[].updated_at` | string (date-time) | yes |  |  |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "created_at": "2026-10-05T09:30:00Z",
      "expected_answer": {
        "kind": "reconnect"
      },
      "id": "0b1c2d3e-0000-4000-8000-000000001101",
      "kind": "reconnect_account",
      "marketplace_account_id": "0b1c2d3e-0000-4000-8000-000000000601",
      "question": "Reconnect the Amazon account.",
      "reason": "The marketplace refused the stored token.",
      "resume_from": "publish",
      "status": "open",
      "suggestions": [],
      "target_path": "account.oauth",
      "updated_at": "2026-10-05T09:30:00Z"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### POST /api/v1/tasks/{task_id}/answer

**Answer a fact question.**

Answer a fact question (`missing_fact`, `conflicting_facts`): a `value` becomes the seller's own fact, `skip: true` writes nothing; the task is then `applied`. The same answer again is 200; another answer to a closed task is 409 INVALID_STATUS_TRANSITION. Regenerate the listing to use the answer.

| | |
|---|---|
| Operation id | `tasks_answer` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `TaskOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `task_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `TaskAnswerIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `skip` | const true or null | no |  |  |
| `value` | boolean or integer or number or string or null | no |  |  |

Example (built from the schema; values are placeholders):

```json
{
  "skip": true,
  "value": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/tasks/<task_id>/answer" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"skip":true,"value":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `TaskOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED`, `FACT_LEVEL_INVALID`, `UNKNOWN_FACT_KEY` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `answered_at` | string (date-time) or null | no |  |  |
| `answered_by_user_id` | string (uuid) or null | no |  |  |
| `applied_at` | string (date-time) or null | no |  |  |
| `blocking` | boolean | no | An open listing ERROR waits on this answer, so the question blocks that listing (a photo question can too). Set on the list read; false once closed. | default `false` |
| `cancelled_reason` | string or null | no |  |  |
| `colourway_id` | string (uuid) or null | no |  |  |
| `created_at` | string (date-time) | yes |  |  |
| `expected_answer` | object (free-form) | yes |  |  |
| `id` | string (uuid) | yes |  |  |
| `image_id` | string (uuid) or null | no |  |  |
| `kind` | string (enum) | yes |  | one of: `missing_fact`, `conflicting_facts`, `unverified_declaration`, `approval_or_evidence`, `permission_decision`, `reconnect_account`, `image_replacement`, `marketplace_error_review`, `category_review` |
| `marketplace_account_id` | string (uuid) or null | no |  |  |
| `product_id` | string (uuid) or null | no |  |  |
| `question` | string | yes |  |  |
| `reason` | string | yes |  |  |
| `resolution` | string (enum) or null | no | SI9: how an account task (marketplace_error_review, permission_decision) was closed; null for every other task. | one of: `done`, `dismissed` |
| `resume_batch_id` | string (uuid) or null | no |  |  |
| `resume_from` | string (enum) | yes |  | one of: `generate`, `validate`, `publish` |
| `status` | string (enum) | yes |  | one of: `open`, `answered`, `applied`, `cancelled` |
| `suggestions` | array of any JSON value | yes |  |  |
| `target_path` | string or null | no |  |  |
| `updated_at` | string (date-time) | yes |  |  |

200 example:

```json
{
  "answered_at": "2026-10-05T09:31:00Z",
  "answered_by_user_id": "0b1c2d3e-0000-4000-8000-000000000002",
  "applied_at": "2026-10-05T09:31:00Z",
  "created_at": "2026-10-05T09:30:00Z",
  "expected_answer": {
    "allowed_values": [
      "maroon",
      "red"
    ],
    "kind": "enum"
  },
  "id": "0b1c2d3e-0000-4000-8000-000000001101",
  "image_id": "0b1c2d3e-0000-4000-8000-000000000501",
  "kind": "missing_fact",
  "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
  "question": "What is the colour of this product?",
  "reason": "The photos suggest maroon, but not clearly enough to use it.",
  "resume_from": "generate",
  "status": "applied",
  "suggestions": [
    {
      "evidence_ref": "image:0b1c2d3e-0000-4000-8000-000000000501",
      "label": "maroon",
      "source": "ai",
      "value": "maroon"
    }
  ],
  "target_path": "facts.attributes.color",
  "updated_at": "2026-10-05T09:31:00Z"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/tasks/{task_id}/close

**Close an account task (marketplace_error_review, permission_decision) as done or dismissed.**

Close an account task (`marketplace_error_review`, `permission_decision`) as `done` or `dismissed`. The same close again is 200; another close of a closed task is 409 INVALID_STATUS_TRANSITION; any other task kind is 422.

| | |
|---|---|
| Operation id | `tasks_close` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `marketplace:connect`: owner, admin |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `TaskOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `task_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `TaskCloseIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `note` | string or null | no |  | min length 1; max length 500 |
| `resolution` | string (enum) | yes |  | one of: `done`, `dismissed` |

Example (built from the schema; values are placeholders):

```json
{
  "note": "string",
  "resolution": "done"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/tasks/<task_id>/close" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"note":"string","resolution":"done"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `TaskOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `answered_at` | string (date-time) or null | no |  |  |
| `answered_by_user_id` | string (uuid) or null | no |  |  |
| `applied_at` | string (date-time) or null | no |  |  |
| `blocking` | boolean | no | An open listing ERROR waits on this answer, so the question blocks that listing (a photo question can too). Set on the list read; false once closed. | default `false` |
| `cancelled_reason` | string or null | no |  |  |
| `colourway_id` | string (uuid) or null | no |  |  |
| `created_at` | string (date-time) | yes |  |  |
| `expected_answer` | object (free-form) | yes |  |  |
| `id` | string (uuid) | yes |  |  |
| `image_id` | string (uuid) or null | no |  |  |
| `kind` | string (enum) | yes |  | one of: `missing_fact`, `conflicting_facts`, `unverified_declaration`, `approval_or_evidence`, `permission_decision`, `reconnect_account`, `image_replacement`, `marketplace_error_review`, `category_review` |
| `marketplace_account_id` | string (uuid) or null | no |  |  |
| `product_id` | string (uuid) or null | no |  |  |
| `question` | string | yes |  |  |
| `reason` | string | yes |  |  |
| `resolution` | string (enum) or null | no | SI9: how an account task (marketplace_error_review, permission_decision) was closed; null for every other task. | one of: `done`, `dismissed` |
| `resume_batch_id` | string (uuid) or null | no |  |  |
| `resume_from` | string (enum) | yes |  | one of: `generate`, `validate`, `publish` |
| `status` | string (enum) | yes |  | one of: `open`, `answered`, `applied`, `cancelled` |
| `suggestions` | array of any JSON value | yes |  |  |
| `target_path` | string or null | no |  |  |
| `updated_at` | string (date-time) | yes |  |  |

200 example:

```json
{
  "answered_at": "2026-10-05T09:31:00Z",
  "answered_by_user_id": "0b1c2d3e-0000-4000-8000-000000000002",
  "applied_at": "2026-10-05T09:31:00Z",
  "created_at": "2026-10-05T09:30:00Z",
  "expected_answer": {
    "kind": "reconnect"
  },
  "id": "0b1c2d3e-0000-4000-8000-000000001101",
  "kind": "marketplace_error_review",
  "marketplace_account_id": "0b1c2d3e-0000-4000-8000-000000000601",
  "question": "Review the error Amazon reported for this listing.",
  "reason": "The marketplace refused the stored token.",
  "resolution": "done",
  "resume_from": "publish",
  "status": "applied",
  "suggestions": [],
  "target_path": "account.listing_error",
  "updated_at": "2026-10-05T09:31:00Z"
}
```

[Back to the summary](#all-operations)

## Marketplaces

Connect an Amazon or Flipkart seller account with OAuth, list the connected accounts and revoke one. A marketplace that is not configured answers 501 `NOT_IMPLEMENTED`: Flipkart is off unless `FLIPKART_ENABLED=true`, and Amazon needs `AMAZON_AUTHORIZE_URL` (`make dev` points both at a local fake marketplace).

How a seller account gets connected:

```mermaid
sequenceDiagram
  participant B as Browser
  participant API as API
  participant M as Marketplace
  B->>API: POST /marketplaces/connect (marketplace)
  API-->>B: 200 authorize_url
  B->>M: open authorize_url, the seller consents
  M-->>B: redirect to the API callback with state and code
  B->>API: GET /marketplaces/amazon/callback (state, spapi_oauth_code)
  API->>M: exchange the code for tokens, stored encrypted
  API-->>B: 303 to DASHBOARD_BASE_URL/marketplaces/connected?pending=handle
  B->>API: POST /marketplaces/connect/confirm (pending)
  API-->>B: 200 the marketplace account, status active
```

How to read it: the browser is redirected through the marketplace and back; the frontend makes only the first and the last call. The callback carries no access token (the marketplace's redirect cannot), so the backend holds the new account as pending and the frontend page at `/marketplaces/connected` must send the `pending` handle to `connect/confirm` with the user's token. The handle and the OAuth `state` are single-use and expire (`OAUTH_STATE_TTL_SECONDS`, default 600 seconds); a replay is 409 `OAUTH_STATE_INVALID`. Flipkart sends `code` instead of `spapi_oauth_code`.

<sub>Source: apps/api/app/api/v1/routers/marketplaces.py, apps/api/app/api/v1/schemas/marketplaces.py (CALLBACK_LOCATION_TEMPLATE), apps/api/app/core/config.py, scripts/e2e/marketplace_connect.sh</sub>

| Operation | Purpose |
|---|---|
| [`GET /api/v1/marketplaces/accounts`](#get-apiv1marketplacesaccounts) | Connected accounts and their health |
| [`POST /api/v1/marketplaces/accounts/{account_id}/revoke`](#post-apiv1marketplacesaccountsaccount_idrevoke) | Revoke a connection: delete the stored tokens |
| [`POST /api/v1/marketplaces/connect`](#post-apiv1marketplacesconnect) | Start OAuth; returns the consent URL |
| [`POST /api/v1/marketplaces/connect/confirm`](#post-apiv1marketplacesconnectconfirm) | Confirm a pending connection: the account joins the caller's tenant |
| [`GET /api/v1/marketplaces/{marketplace}/callback`](#get-apiv1marketplacesmarketplacecallback) | OAuth return: 303 to the app with an opaque pending handle |

### GET /api/v1/marketplaces/accounts

**Connected accounts and their health.**

Connected marketplace accounts and their connection health (`status`: `active`, `needs_reconnect` or `revoked`), newest first. No credential is returned.

| | |
|---|---|
| Operation id | `marketplaces_accounts` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `MarketplaceAccountPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/marketplaces/accounts" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `MarketplaceAccountPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of MarketplaceAccountOut | yes |  |  |
| `data[].created_at` | string (date-time) | yes |  |  |
| `data[].expires_at` | string (date-time) or null | no |  |  |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `data[].marketplace_id` | string or null | no | The marketplace this account sells on: Amazon's marketplace id (`A21TJRUUN4KGV`, Amazon.in), or null when there is none to name. |  |
| `data[].needs_reconnect_since` | string (date-time) or null | no |  |  |
| `data[].publishing_enabled` | boolean | no | Whether this deployment may publish to the account's marketplace (the publish kill switch, `AMAZON_PUBLISH_ENABLED` for Amazon). False: publish and field retry answer 501 NOT_IMPLEMENTED "Publishing to Amazon is paused for this workspace" with nothing sent, and neither the automatic resend nor the marketplace dry run runs; reads and connect still work. | default `true` |
| `data[].region` | string or null | no | Where the account sells: the stored region, else the country of this deployment's marketplace (`India` for Amazon.in and Flipkart). |  |
| `data[].seller_id` | string | yes |  | min length 1 |
| `data[].status` | string (enum) | yes |  | one of: `active`, `needs_reconnect`, `revoked` |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "created_at": "2026-10-05T09:30:00Z",
      "id": "0b1c2d3e-0000-4000-8000-000000000601",
      "marketplace": "amazon",
      "marketplace_id": "A21TJRUUN4KGV",
      "region": "India",
      "seller_id": "A1EXAMPLESELLER",
      "status": "active"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### POST /api/v1/marketplaces/accounts/{account_id}/revoke

**Revoke a connection: delete the stored tokens.**

Revoke a marketplace connection (owner or admin). This deletes the stored tokens only: the app stays authorized at the marketplace until the brand removes it in Seller Central (Amazon) or the Flipkart seller dashboard. Revoking an already revoked account returns it unchanged.

| | |
|---|---|
| Operation id | `marketplaces_accounts_revoke` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `marketplace:connect`: owner, admin |
| Idempotent | yes (a repeat returns the account unchanged) |
| Success | 200 `MarketplaceAccountOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `account_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/marketplaces/accounts/<account_id>/revoke" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `MarketplaceAccountOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED`, `MFA_STEP_UP_REQUIRED`, `MFA_ENROLLMENT_REQUIRED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `created_at` | string (date-time) | yes |  |  |
| `expires_at` | string (date-time) or null | no |  |  |
| `id` | string (uuid) | yes |  |  |
| `marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `marketplace_id` | string or null | no | The marketplace this account sells on: Amazon's marketplace id (`A21TJRUUN4KGV`, Amazon.in), or null when there is none to name. |  |
| `needs_reconnect_since` | string (date-time) or null | no |  |  |
| `publishing_enabled` | boolean | no | Whether this deployment may publish to the account's marketplace (the publish kill switch, `AMAZON_PUBLISH_ENABLED` for Amazon). False: publish and field retry answer 501 NOT_IMPLEMENTED "Publishing to Amazon is paused for this workspace" with nothing sent, and neither the automatic resend nor the marketplace dry run runs; reads and connect still work. | default `true` |
| `region` | string or null | no | Where the account sells: the stored region, else the country of this deployment's marketplace (`India` for Amazon.in and Flipkart). |  |
| `seller_id` | string | yes |  | min length 1 |
| `status` | string (enum) | yes |  | one of: `active`, `needs_reconnect`, `revoked` |

200 example:

```json
{
  "created_at": "2026-10-05T09:30:00Z",
  "id": "0b1c2d3e-0000-4000-8000-000000000601",
  "marketplace": "amazon",
  "marketplace_id": "A21TJRUUN4KGV",
  "region": "India",
  "seller_id": "A1EXAMPLESELLER",
  "status": "revoked"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/marketplaces/connect

**Start OAuth; returns the consent URL.**

Start OAuth for a marketplace: returns the consent URL (owner or admin). A marketplace that is not configured here answers 501 NOT_IMPLEMENTED and writes nothing.

| | |
|---|---|
| Operation id | `marketplaces_connect` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `marketplace:connect`: owner, admin |
| Idempotent | no |
| Success | 200 `ConnectOut` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `ConnectRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |

Example (built from the schema; values are placeholders):

```json
{
  "marketplace": "amazon"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/marketplaces/connect" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"marketplace":"amazon"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ConnectOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED`, `MFA_STEP_UP_REQUIRED`, `MFA_ENROLLMENT_REQUIRED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `authorize_url` | string | yes |  | min length 1; max length 2048 |

200 example:

```json
{
  "authorize_url": "https://sellercentral.amazon.in/apps/authorize/consent?state=st_ex"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/marketplaces/connect/confirm

**Confirm a pending connection: the account joins the caller's tenant.**

Confirm the pending connection named by the callback's `pending` handle (owner or admin). Only the user who started the flow, in its tenant, can confirm it; an unknown, used, expired or foreign handle is 409 OAUTH_STATE_INVALID. A seller account already live (in this tenant under another seller, or in any other tenant) is 409 MARKETPLACE_ACCOUNT_CONFLICT: revoke it first.

| | |
|---|---|
| Operation id | `marketplaces_connect_confirm` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `marketplace:connect`: owner, admin |
| Idempotent | no (the pending handle is single-use; a repeat is 409) |
| Success | 200 `MarketplaceAccountOut` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `ConnectConfirmRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `pending` | string | yes |  | pattern `^[A-Za-z0-9_-]{43}$` |

Example (built from the schema; values are placeholders):

```json
{
  "pending": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/marketplaces/connect/confirm" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"pending":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `MarketplaceAccountOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `MARKETPLACE_ACCOUNT_CONFLICT`, `OAUTH_STATE_INVALID` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `created_at` | string (date-time) | yes |  |  |
| `expires_at` | string (date-time) or null | no |  |  |
| `id` | string (uuid) | yes |  |  |
| `marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `marketplace_id` | string or null | no | The marketplace this account sells on: Amazon's marketplace id (`A21TJRUUN4KGV`, Amazon.in), or null when there is none to name. |  |
| `needs_reconnect_since` | string (date-time) or null | no |  |  |
| `publishing_enabled` | boolean | no | Whether this deployment may publish to the account's marketplace (the publish kill switch, `AMAZON_PUBLISH_ENABLED` for Amazon). False: publish and field retry answer 501 NOT_IMPLEMENTED "Publishing to Amazon is paused for this workspace" with nothing sent, and neither the automatic resend nor the marketplace dry run runs; reads and connect still work. | default `true` |
| `region` | string or null | no | Where the account sells: the stored region, else the country of this deployment's marketplace (`India` for Amazon.in and Flipkart). |  |
| `seller_id` | string | yes |  | min length 1 |
| `status` | string (enum) | yes |  | one of: `active`, `needs_reconnect`, `revoked` |

200 example:

```json
{
  "created_at": "2026-10-05T09:30:00Z",
  "id": "0b1c2d3e-0000-4000-8000-000000000601",
  "marketplace": "amazon",
  "marketplace_id": "A21TJRUUN4KGV",
  "region": "India",
  "seller_id": "A1EXAMPLESELLER",
  "status": "active"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/marketplaces/{marketplace}/callback

**OAuth return: 303 to the app with an opaque pending handle.**

OAuth return (no JWT). Flipkart sends `code`; Amazon sends `spapi_oauth_code` and `selling_partner_id`. A forged, expired or replayed `state`, or a path marketplace that is not the state's, is 409 OAUTH_STATE_INVALID. The answer is a 303 to the dashboard's fixed route carrying only an opaque single-use `pending` handle.

| | |
|---|---|
| Operation id | `marketplaces_callback` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no (the OAuth state is single-use; a replay is 409) |
| Success | 303 (no body) |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `marketplace` | path | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `code` | query | string or null | no |  | min length 1; max length 2048 |
| `selling_partner_id` | query | string or null | no |  | pattern `^[A-Za-z0-9]{1,64}$` |
| `spapi_oauth_code` | query | string or null | no |  | min length 1; max length 2048 |
| `state` | query | string | yes |  | min length 1; max length 2048 |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/marketplaces/<marketplace>/callback?state=<state>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 303 | Redirect to the app. `Location` carries only an opaque single-use `pending` handle: no code, token or account data. |  | `Location` |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `OAUTH_STATE_INVALID` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| 502 | The marketplace answered unexpectedly; try again. | `ErrorEnvelope` |  | `MARKETPLACE_UNKNOWN_ERROR` |
| 503 | The marketplace is unavailable; try again. | `ErrorEnvelope` |  | `MARKETPLACE_UNAVAILABLE` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

Header `Location` on 303: The fixed app route plus `?pending=<opaque>`.

[Back to the summary](#all-operations)

## Rules

The Rules Engine's rules, and a dry run that checks a draft listing without saving.

| Operation | Purpose |
|---|---|
| [`GET /api/v1/rules`](#get-apiv1rules) | List rules |
| [`POST /api/v1/rules/dry-run`](#post-apiv1rulesdry-run) | Run the Rules Engine on a draft listing; saves nothing |

### GET /api/v1/rules

**List rules.**

Platform and brand rules, filtered by marketplace or category.

| | |
|---|---|
| Operation id | `rules_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `RulePage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `category` | query | string or null | no |  | pattern `^[a-z0-9_]{2,64}$` |
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |
| `marketplace` | query | Marketplace (enum) or null | no |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/rules" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `RulePage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of RuleOut | yes |  |  |
| `data[].category` | string or null | no |  | pattern `^[a-z0-9_]{2,64}$` |
| `data[].enabled` | boolean | yes |  |  |
| `data[].field` | string | yes |  |  |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `data[].rule_type` | string (enum) | yes |  | one of: `max_length`, `min_length`, `banned_terms`, `required_attribute`, `max_items`, `min_items`, `allowed_values`, `conditional_required`, `cross_field`, `claim_requires_attribute`, `image_requirement`, `pattern`, ... (14 values) |
| `data[].scope` | string (enum) | yes |  | one of: `platform`, `tenant` |
| `data[].severity` | Severity (enum) | yes |  | one of: `error`, `warning` |
| `data[].version` | integer | yes |  | min 1 |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "enabled": true,
      "field": "content.title",
      "id": "0b1c2d3e-0000-4000-8000-000000000701",
      "marketplace": "amazon",
      "rule_type": "max_length",
      "scope": "platform",
      "severity": "error",
      "version": 1
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### POST /api/v1/rules/dry-run

**Run the Rules Engine on a draft listing; saves nothing.**

Run the Rules Engine on a draft listing; nothing is saved.

The dry-run knows no product facts and no marketplace account, so a rule conditioned on `product.*` or `account.*` never applies here. A marketplace and category pair with no current category template is refused with 422 `VALIDATION_FAILED` on `listing.category`. The request body is capped at 256 KiB.

| | |
|---|---|
| Operation id | `rules_dry_run` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:edit`: owner, operator |
| Idempotent | yes (saves nothing) |
| Success | 200 `ValidationResult` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `DryRunRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `listing` | CanonicalListing | yes |  |  |
| `listing.attribute_sources` | map of string to string | no |  | max keys 128; keys match `^[a-z0-9_]{1,64}$` |
| `listing.attributes` | map of string to array of string or boolean or integer or number or string | no |  | keys match `^[a-z0-9_]{1,64}$` |
| `listing.category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `listing.claims` | array of Claim | no |  | max items 64 |
| `listing.claims[].fact_keys` | array of string | yes |  |  |
| `listing.claims[].id` | string (uuid) | yes |  |  |
| `listing.claims[].status` | string (enum) | yes |  | one of: `supported`, `unsupported`, `removed` |
| `listing.claims[].text_path` | string | yes |  |  |
| `listing.confidence_score` | number or null | no |  | min 0; max 1 |
| `listing.content` | ListingContent | yes |  |  |
| `listing.content.bullets` | array of string | yes |  | min items 1; max items 10 |
| `listing.content.description` | string | yes |  | min length 1; max length 5000 |
| `listing.content.title` | string | yes |  | min length 1; max length 500 |
| `listing.created_at` | string (date-time) or null | no |  |  |
| `listing.generated_by_agent_run_id` | string (uuid) or null | no |  |  |
| `listing.images` | array of ImageRef | no | Set by the backend from the product's images; a pipeline value is replaced. |  |
| `listing.images[].image_id` | string (uuid) | yes |  |  |
| `listing.images[].position` | integer | no |  | min 0; max 99; default `0` |
| `listing.images[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `listing.keyword_reasons` | array of KeywordReason | no |  | max items 50 |
| `listing.keyword_reasons[].fact_keys` | array of string | no |  | max items 8 |
| `listing.keyword_reasons[].reason` | string | yes |  | min length 1; max length 200 |
| `listing.keyword_reasons[].source` | string (enum) | yes |  | one of: `product_facts`, `category`, `search_intent` |
| `listing.keyword_reasons[].term` | string | yes |  | min length 1; max length 256 |
| `listing.keyword_reasons[].used_in` | array of string (enum) | no |  | max items 4 |
| `listing.keywords` | ListingKeywords | no |  |  |
| `listing.keywords.hidden_terms` | array of string | no |  | max items 50 |
| `listing.keywords.search_terms` | array of string | no |  | max items 50 |
| `listing.listing_id` | string (uuid) or null | no |  |  |
| `listing.locale` | const "en-IN" | no |  | default `"en-IN"` |
| `listing.marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `listing.product_id` | string (uuid) | yes |  |  |
| `listing.schema_version` | string | no |  | default `"3.0.0"` |
| `listing.status` | ListingStatus (enum) | no |  | one of: `created`, `generating`, `validated`, `needs_review`, `approved`, `publishing`, `published`, `blocked`, `failed`; default `"created"` |
| `listing.version` | integer | no |  | min 1; default `1` |

Example (built from the schema; values are placeholders):

```json
{
  "listing": {
    "attribute_sources": {
      "example_key": "string"
    },
    "attributes": {
      "example_key": "string"
    },
    "category": "string",
    "claims": [
      {
        "fact_keys": [
          "string"
        ],
        "id": "00000000-0000-4000-8000-000000000000",
        "status": "supported",
        "text_path": "string"
      }
    ],
    "confidence_score": 0.5,
    "content": {
      "bullets": [
        "string"
      ],
      "description": "string",
      "title": "string"
    },
    "created_at": "2026-10-05T09:30:00Z",
    "generated_by_agent_run_id": "00000000-0000-4000-8000-000000000000",
    "images": [
      {
        "image_id": "00000000-0000-4000-8000-000000000000",
        "position": 0,
        "slot": "main"
      }
    ],
    "keyword_reasons": [
      {
        "fact_keys": [
          "string"
        ],
        "reason": "string",
        "source": "product_facts",
        "term": "string",
        "used_in": [
          "title"
        ]
      }
    ],
    "keywords": {
      "hidden_terms": [
        "string"
      ],
      "search_terms": [
        "string"
      ]
    },
    "listing_id": "00000000-0000-4000-8000-000000000000",
    "locale": "en-IN",
    "marketplace": "amazon",
    "product_id": "00000000-0000-4000-8000-000000000000",
    "schema_version": "3.0.0",
    "status": "created",
    "version": 1
  }
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/rules/dry-run" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"listing":{"attribute_sources":{"example_key":"string"},"attributes":{"example_key":"string"},"category":"string","claims":[{"fact_keys":["string"],"id":"00000000-0000-4000-8000-000000000000","status":"supported","text_path":"string"}],"confidence_score":0.5,"content":{"bullets":["string"],"description":"string","title":"string"},"created_at":"2026-10-05T09:30:00Z","generated_by_agent_run_id":"00000000-0000-4000-8000-000000000000","images":[{"image_id":"00000000-0000-4000-8000-000000000000","position":0,"slot":"main"}],"keyword_reasons":[{"fact_keys":["string"],"reason":"string","source":"product_facts","term":"string","used_in":["title"]}],"keywords":{"hidden_terms":["string"],"search_terms":["string"]},"listing_id":"00000000-0000-4000-8000-000000000000","locale":"en-IN","marketplace":"amazon","product_id":"00000000-0000-4000-8000-000000000000","schema_version":"3.0.0","status":"created","version":1}}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ValidationResult` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `attempt` | integer | no |  | min 1; default `1` |
| `created_at` | string (date-time) | yes |  |  |
| `duration_ms` | integer | no |  | min 0; default `0` |
| `listing_id` | string (uuid) | yes |  |  |
| `listing_version_id` | string (uuid) or null | no |  |  |
| `marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `passed` | boolean | yes |  |  |
| `report` | ErrorReport | yes | Fields: see [ErrorReport](#errorreport). |  |
| `rules_version` | integer or null | no |  |  |
| `schema_version` | string | no |  | default `"3.0.0"` |
| `source` | ErrorSource (enum) | yes |  | one of: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `tenant_id` | string (uuid) | yes |  |  |
| `validation_run_id` | string (uuid) or null | no |  |  |

200 example:

```json
{
  "attempt": 1,
  "created_at": "2026-10-05T09:31:00Z",
  "duration_ms": 12,
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "listing_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
  "marketplace": "amazon",
  "passed": false,
  "report": {
    "attempts_used": 1,
    "error_code": "VALIDATION_FAILED",
    "errors": [
      {
        "error_class": "content_error",
        "error_code": "FIELD_TOO_LONG",
        "field": "content.title",
        "marketplace": "amazon",
        "message": "Title is 221 chars; Amazon limit is 200",
        "retry_class": "ai_correct",
        "retryable": true,
        "severity": "error",
        "source": "rules_engine",
        "suggestion": "Shorten to <= 200 chars"
      }
    ],
    "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
    "max_attempts": 3,
    "request_id": "req-example-0001",
    "retryable": true,
    "schema_version": "2.0.0",
    "status": "failed"
  },
  "rules_version": 3,
  "schema_version": "2.0.0",
  "source": "rules_engine",
  "tenant_id": "0b1c2d3e-0000-4000-8000-000000000001"
}
```

[Back to the summary](#all-operations)

## Analytics

Operational counts for a date range.

| Operation | Purpose |
|---|---|
| [`GET /api/v1/analytics`](#get-apiv1analytics) | Operational metrics (alias of /analytics/summary) |
| [`GET /api/v1/analytics/quality`](#get-apiv1analyticsquality) | First-pass, blocked and edit rates and cost per listing |
| [`GET /api/v1/analytics/summary`](#get-apiv1analyticssummary) | Operational metrics for a date range |

### GET /api/v1/analytics

**Operational metrics (alias of /analytics/summary).**

Operational metrics for the range (an alias of `/analytics/summary`).

| | |
|---|---|
| Operation id | `analytics_get` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `analytics:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `AnalyticsSummary` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `from` | query | string (date) or null | no |  |  |
| `to` | query | string (date) or null | no |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/analytics" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `AnalyticsSummary` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `approval_rate` | number or null | no |  | min 0; max 1 |
| `by_marketplace` | array of MarketplaceBreakdown or null | no |  | max items 2 |
| `by_marketplace[].approval_rate` | number or null | no |  | min 0; max 1 |
| `by_marketplace[].counts` | AnalyticsCounts | yes | The counts each rate is computed from, for the range. |  |
| `by_marketplace[].counts.approvals` | integer | yes |  | min 0 |
| `by_marketplace[].counts.listings_generated` | integer | yes |  | min 0 |
| `by_marketplace[].counts.publish_failed` | integer | yes |  | min 0 |
| `by_marketplace[].counts.publish_succeeded` | integer | yes |  | min 0 |
| `by_marketplace[].counts.rejections` | integer | yes |  | min 0 |
| `by_marketplace[].counts.validation_first_pass_passed` | integer | yes |  | min 0 |
| `by_marketplace[].counts.validation_first_pass_total` | integer | yes |  | min 0 |
| `by_marketplace[].listings_generated` | integer | yes |  | min 0 |
| `by_marketplace[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `by_marketplace[].publish_success_rate` | number or null | no |  | min 0; max 1 |
| `by_marketplace[].validation_pass_rate` | number or null | no |  | min 0; max 1 |
| `counts` | AnalyticsCounts or null | no | The counts each rate is computed from, for the range. |  |
| `counts.approvals` | integer | yes |  | min 0 |
| `counts.listings_generated` | integer | yes |  | min 0 |
| `counts.publish_failed` | integer | yes |  | min 0 |
| `counts.publish_succeeded` | integer | yes |  | min 0 |
| `counts.rejections` | integer | yes |  | min 0 |
| `counts.validation_first_pass_passed` | integer | yes |  | min 0 |
| `counts.validation_first_pass_total` | integer | yes |  | min 0 |
| `from` | string (date) | yes |  |  |
| `listings_generated` | integer | yes |  | min 0 |
| `publish_success_rate` | number or null | no |  | min 0; max 1 |
| `to` | string (date) | yes |  |  |
| `validation_pass_rate` | number or null | no |  | min 0; max 1 |

200 example:

```json
{
  "approval_rate": 0.82,
  "by_marketplace": [
    {
      "approval_rate": 0.82,
      "counts": {
        "approvals": 82,
        "listings_generated": 120,
        "publish_failed": 3,
        "publish_succeeded": 77,
        "rejections": 18,
        "validation_first_pass_passed": 108,
        "validation_first_pass_total": 120
      },
      "listings_generated": 120,
      "marketplace": "amazon",
      "publish_success_rate": 0.9625,
      "validation_pass_rate": 0.9
    }
  ],
  "counts": {
    "approvals": 82,
    "listings_generated": 120,
    "publish_failed": 3,
    "publish_succeeded": 77,
    "rejections": 18,
    "validation_first_pass_passed": 108,
    "validation_first_pass_total": 120
  },
  "from": "2026-09-01",
  "listings_generated": 120,
  "publish_success_rate": 0.9625,
  "to": "2026-09-30",
  "validation_pass_rate": 0.9
}
```

[Back to the summary](#all-operations)

### GET /api/v1/analytics/quality

**First-pass, blocked and edit rates and cost per listing.**

SI14: first-pass, blocked and edit rates and the model cost per generated listing for the range, with the most edited fields. A rate is null while nothing was generated or approved.

| | |
|---|---|
| Operation id | `analytics_quality` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `analytics:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `QualitySummary` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `from` | query | string (date) or null | no |  |  |
| `to` | query | string (date) or null | no |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/analytics/quality" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `QualitySummary` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `blocked_rate` | number or null | no |  | min 0; max 1 |
| `by_marketplace` | array of QualityMarket | no |  | max items 2 |
| `by_marketplace[].blocked_rate` | number or null | no |  | min 0; max 1 |
| `by_marketplace[].cost_per_listing_usd` | number or null | no |  | min 0 |
| `by_marketplace[].cost_usd` | number | yes |  | min 0 |
| `by_marketplace[].edit_rate` | number or null | no |  | min 0; max 1 |
| `by_marketplace[].first_pass_rate` | number or null | no |  | min 0; max 1 |
| `by_marketplace[].listings_generated` | integer | yes |  | min 0 |
| `by_marketplace[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `by_tenant` | array of QualityTenant or null | no |  | max items 200 |
| `by_tenant[].blocked_rate` | number or null | no |  | min 0; max 1 |
| `by_tenant[].cost_usd` | number | yes |  | min 0 |
| `by_tenant[].edit_rate` | number or null | no |  | min 0; max 1 |
| `by_tenant[].first_pass_rate` | number or null | no |  | min 0; max 1 |
| `by_tenant[].listings_generated` | integer | yes |  | min 0 |
| `by_tenant[].tenant_id` | string (uuid) | yes |  |  |
| `cost_per_listing_usd` | number or null | no |  | min 0 |
| `edit_rate` | number or null | no |  | min 0; max 1 |
| `edited_fields` | array of EditedField | no |  | max items 20 |
| `edited_fields[].count` | integer | yes |  | min 0 |
| `edited_fields[].path` | string | yes |  | max length 192 |
| `first_pass_rate` | number or null | no |  | min 0; max 1 |
| `from` | string (date) | yes |  |  |
| `listings_generated` | integer | yes |  | min 0 |
| `to` | string (date) | yes |  |  |

200 example:

```json
{
  "blocked_rate": 0.0833,
  "by_marketplace": [
    {
      "blocked_rate": 0.0833,
      "cost_per_listing_usd": 0.007,
      "cost_usd": 0.084,
      "edit_rate": 0.3,
      "first_pass_rate": 0.6,
      "listings_generated": 12,
      "marketplace": "amazon"
    }
  ],
  "cost_per_listing_usd": 0.007,
  "edit_rate": 0.3,
  "edited_fields": [
    {
      "count": 2,
      "path": "content.title"
    }
  ],
  "first_pass_rate": 0.6,
  "from": "2026-11-01",
  "listings_generated": 12,
  "to": "2026-11-09"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/analytics/summary

**Operational metrics for a date range.**

Volume, approval rate, validation pass rate and publish success for the range.

| | |
|---|---|
| Operation id | `analytics_summary` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `analytics:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `AnalyticsSummary` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `from` | query | string (date) or null | no |  |  |
| `to` | query | string (date) or null | no |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/analytics/summary" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `AnalyticsSummary` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `approval_rate` | number or null | no |  | min 0; max 1 |
| `by_marketplace` | array of MarketplaceBreakdown or null | no |  | max items 2 |
| `by_marketplace[].approval_rate` | number or null | no |  | min 0; max 1 |
| `by_marketplace[].counts` | AnalyticsCounts | yes | The counts each rate is computed from, for the range. |  |
| `by_marketplace[].counts.approvals` | integer | yes |  | min 0 |
| `by_marketplace[].counts.listings_generated` | integer | yes |  | min 0 |
| `by_marketplace[].counts.publish_failed` | integer | yes |  | min 0 |
| `by_marketplace[].counts.publish_succeeded` | integer | yes |  | min 0 |
| `by_marketplace[].counts.rejections` | integer | yes |  | min 0 |
| `by_marketplace[].counts.validation_first_pass_passed` | integer | yes |  | min 0 |
| `by_marketplace[].counts.validation_first_pass_total` | integer | yes |  | min 0 |
| `by_marketplace[].listings_generated` | integer | yes |  | min 0 |
| `by_marketplace[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `by_marketplace[].publish_success_rate` | number or null | no |  | min 0; max 1 |
| `by_marketplace[].validation_pass_rate` | number or null | no |  | min 0; max 1 |
| `counts` | AnalyticsCounts or null | no | The counts each rate is computed from, for the range. |  |
| `counts.approvals` | integer | yes |  | min 0 |
| `counts.listings_generated` | integer | yes |  | min 0 |
| `counts.publish_failed` | integer | yes |  | min 0 |
| `counts.publish_succeeded` | integer | yes |  | min 0 |
| `counts.rejections` | integer | yes |  | min 0 |
| `counts.validation_first_pass_passed` | integer | yes |  | min 0 |
| `counts.validation_first_pass_total` | integer | yes |  | min 0 |
| `from` | string (date) | yes |  |  |
| `listings_generated` | integer | yes |  | min 0 |
| `publish_success_rate` | number or null | no |  | min 0; max 1 |
| `to` | string (date) | yes |  |  |
| `validation_pass_rate` | number or null | no |  | min 0; max 1 |

200 example:

```json
{
  "approval_rate": 0.82,
  "by_marketplace": [
    {
      "approval_rate": 0.82,
      "counts": {
        "approvals": 82,
        "listings_generated": 120,
        "publish_failed": 3,
        "publish_succeeded": 77,
        "rejections": 18,
        "validation_first_pass_passed": 108,
        "validation_first_pass_total": 120
      },
      "listings_generated": 120,
      "marketplace": "amazon",
      "publish_success_rate": 0.9625,
      "validation_pass_rate": 0.9
    }
  ],
  "counts": {
    "approvals": 82,
    "listings_generated": 120,
    "publish_failed": 3,
    "publish_succeeded": 77,
    "rejections": 18,
    "validation_first_pass_passed": 108,
    "validation_first_pass_total": 120
  },
  "from": "2026-09-01",
  "listings_generated": 120,
  "publish_success_rate": 0.9625,
  "to": "2026-09-30",
  "validation_pass_rate": 0.9
}
```

[Back to the summary](#all-operations)

## Signup

Self-serve brand sign-up (ADR-0019): a pending request a platform admin approves, and the applicant's status read. Both are public and rate limited per IP.

| Operation | Purpose |
|---|---|
| [`POST /api/v1/signup`](#post-apiv1signup) | Sign up a brand: a pending request a platform admin approves |
| [`POST /api/v1/signup/google`](#post-apiv1signupgoogle) | Sign up with the Google identity: a pending request a platform admin approves |
| [`POST /api/v1/signup/status`](#post-apiv1signupstatus) | The caller's latest sign-up request (email and password) |
| [`POST /api/v1/signup/status/poll`](#post-apiv1signupstatuspoll) | A sign-up request's status by its status handle (no password; read only) |
| [`POST /api/v1/signup/status/reply`](#post-apiv1signupstatusreply) | Reply once to the admin's question, by the status handle (no password) |

### POST /api/v1/signup

**Sign up a brand: a pending request a platform admin approves.**

Brand name, owner name, email and password (phone and website optional) in; a pending request out. Always 202 with this shape: the answer never says whether the email already had an account. Re-submitting while a request is pending answers that request. The brand logs in only after a platform admin approves (until then the login is 401; read the status with `POST /signup/status`). The rest of the brand profile is filled in after approval with `PATCH /tenants/me` and `/brand/documents`. The password must be 12+ characters with an upper-case letter, a lower-case letter, a digit and a symbol, and must not contain the owner name or the first part of the email: otherwise 422 with each broken rule in `details`. The `request_id` is not stable for an email that already has an account: do not store or compare it. `status_handle` reads the request's status with `POST /signup/status/poll` (keep it in the browser's storage, never in a URL).

| | |
|---|---|
| Operation id | `signup_create` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no |
| Success | 202 `SignupAccepted` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `SignupCreate`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `brand_name` | string | yes |  | min length 1; max length 200 |
| `email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `owner_name` | string | yes |  | min length 1; max length 200 |
| `password` | string (password) | yes |  | min length 12; max length 1024; write-only (never returned) |
| `phone` | string or null | no |  | max length 32; pattern `^\+?[0-9][0-9 ()-]{5,30}$` |
| `website` | string or null | no |  | max length 2048; pattern `^https?://[^\s/?#\x00-\x1f\x7f]+\.[^\s\x00-\x1f\x7f]+$` |

Example (built from the schema; values are placeholders):

```json
{
  "brand_name": "string",
  "email": "user@example.com",
  "owner_name": "string",
  "password": "<PASSWORD>",
  "phone": "string",
  "website": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/signup" \
  -H "Content-Type: application/json" \
  -d '{"brand_name":"string","email":"user@example.com","owner_name":"string","password":"<PASSWORD>","phone":"string","website":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `SignupAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `request_id` | string (uuid) | yes |  |  |
| `status` | const "pending" | yes |  |  |
| `status_handle` | string or null | no | ADR-0019 amendment (11 Nov 2026): an opaque read-only handle (43 base64url characters) for `POST /signup/status/poll`, valid 30 days; a newer one for the same request replaces it. Keep it in the browser's storage only: never put it in a URL, a log or analytics. Always set; like `request_id`, a handle for an email that already had an account may name nothing (the poll then answers 404). |  |

202 example:

```json
{
  "request_id": "0b1c2d3e-0000-4000-8000-000000001501",
  "status": "pending",
  "status_handle": "sh_ExampleOnly_0123456789abcdefghijklmnopqr"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/signup/google

**Sign up with the Google identity: a pending request a platform admin approves.**

`needs_details`: the sign-up form after Google (brand name, owner name, optional phone and website; the email is Google's verified one). Always 202 with the new pending request: a platform admin approves it as for any sign-up (it shows "Verified by Google"). After approval, "Continue with Google" signs in (the authenticator is set up at the first sign-in). The generic 401 when the email or Google account got an account meanwhile.

| | |
|---|---|
| Operation id | `signup_google` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no |
| Success | 202 `SignupStatusOut` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `GoogleSignupRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `binding` | string (password) | yes | The browser's binding secret (43 base64url characters) whose sha256 was sent to `/auth/google/start` as `b`. | min length 43; max length 43; write-only (never returned) |
| `brand_name` | string | yes |  | min length 1; max length 200 |
| `details_handle` | string (password) | yes | An opaque single-use handle. | min length 1; max length 128; write-only (never returned) |
| `owner_name` | string | yes |  | min length 1; max length 200 |
| `phone` | string or null | no |  | max length 32; pattern `^\+?[0-9][0-9 ()-]{5,30}$` |
| `website` | string or null | no |  | max length 2048; pattern `^https?://[^\s/?#\x00-\x1f\x7f]+\.[^\s\x00-\x1f\x7f]+$` |

Example (built from the schema; values are placeholders):

```json
{
  "binding": "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
  "brand_name": "string",
  "details_handle": "string",
  "owner_name": "string",
  "phone": "string",
  "website": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/signup/google" \
  -H "Content-Type: application/json" \
  -d '{"binding":"xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx","brand_name":"string","details_handle":"string","owner_name":"string","phone":"string","website":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `SignupStatusOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED`, `OAUTH_STATE_INVALID` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `brand_name` | string | yes |  | min length 1 |
| `created_at` | string (date-time) | yes |  |  |
| `decided_at` | string (date-time) or null | no |  |  |
| `reason` | string or null | no |  |  |
| `request_id` | string (uuid) | yes |  |  |
| `status` | string (enum) | yes |  | one of: `pending`, `approved`, `rejected` |
| `status_handle` | string or null | no | ADR-0019 amendment (11 Nov 2026): an opaque read-only handle (43 base64url characters) for `POST /signup/status/poll`, valid 30 days; a newer one for the same request replaces it. Keep it in the browser's storage only: never put it in a URL, a log or analytics. Set only while the request is `pending`. |  |
| `tenant_id` | string (uuid) or null | no |  |  |

202 example:

```json
{
  "brand_name": "Acme Naturals",
  "created_at": "2026-10-05T09:30:00Z",
  "request_id": "0b1c2d3e-0000-4000-8000-000000001501",
  "status": "pending",
  "status_handle": "sh_ExampleOnly_0123456789abcdefghijklmnopqr"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/signup/status

**The caller's latest sign-up request (email and password).**

The caller's newest sign-up request: `pending` (show "waiting for approval"), `rejected` (with the admin's `reason`; the brand may sign up again) or `approved` (log in). Every refusal (unknown email, wrong password, no request) is the same 401 as the login. A pending answer carries a new `status_handle` for `POST /signup/status/poll`.

| | |
|---|---|
| Operation id | `signup_status` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no |
| Success | 200 `SignupStatusOut` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `SignupStatusRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `password` | string (password) | yes |  | min length 1; max length 1024; write-only (never returned) |

Example (built from the schema; values are placeholders):

```json
{
  "email": "user@example.com",
  "password": "<PASSWORD>"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/signup/status" \
  -H "Content-Type: application/json" \
  -d '{"email":"user@example.com","password":"<PASSWORD>"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `SignupStatusOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `brand_name` | string | yes |  | min length 1 |
| `created_at` | string (date-time) | yes |  |  |
| `decided_at` | string (date-time) or null | no |  |  |
| `reason` | string or null | no |  |  |
| `request_id` | string (uuid) | yes |  |  |
| `status` | string (enum) | yes |  | one of: `pending`, `approved`, `rejected` |
| `status_handle` | string or null | no | ADR-0019 amendment (11 Nov 2026): an opaque read-only handle (43 base64url characters) for `POST /signup/status/poll`, valid 30 days; a newer one for the same request replaces it. Keep it in the browser's storage only: never put it in a URL, a log or analytics. Set only while the request is `pending`. |  |
| `tenant_id` | string (uuid) or null | no |  |  |

200 example:

```json
{
  "brand_name": "Kalakar Weaves",
  "created_at": "2026-10-05T09:30:00Z",
  "request_id": "0b1c2d3e-0000-4000-8000-000000001501",
  "status": "pending",
  "status_handle": "sh_ExampleOnly_0123456789abcdefghijklmnopqr"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/signup/status/poll

**A sign-up request's status by its status handle (no password; read only).**

The status of the one sign-up request a `status_handle` names (the waiting page polls it every 15 s while visible): `pending`, `approved` (continue to sign in) or `rejected` (with the admin's `reason`). Read only, with no password: it answers only the status, the brand name, when it was requested and decided, and the reason. An unknown, replaced or expired handle is the same 404. The handle travels only in this body, never in a URL.

| | |
|---|---|
| Operation id | `signup_status_poll` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no |
| Success | 200 `SignupPollOut` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `SignupPollRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `status_handle` | string | yes | The `status_handle` a sign-up answer returned (43 base64url characters). Never log it or put it in a URL. | pattern `^[A-Za-z0-9_-]{43}$` |

Example (built from the schema; values are placeholders):

```json
{
  "status_handle": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/signup/status/poll" \
  -H "Content-Type: application/json" \
  -d '{"status_handle":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `SignupPollOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `asked_at` | string (date-time) or null | no | When `question` was asked. |  |
| `brand_name` | string | yes |  | min length 1 |
| `decided_at` | string (date-time) or null | no |  |  |
| `question` | string or null | no | Client item 2: the one question a platform admin asked, while the request is `pending` (the status does not change). Answer it once with `POST /signup/status/reply`. Null when none was asked or once decided. |  |
| `reason` | string or null | no | The admin's reason, when `rejected`. |  |
| `replied_at` | string (date-time) or null | no | When `reply` was sent. |  |
| `reply` | string or null | no | The applicant's own reply to `question`, once sent (null once decided). |  |
| `requested_at` | string (date-time) | yes |  |  |
| `status` | string (enum) | yes |  | one of: `pending`, `approved`, `rejected` |

200 example:

```json
{
  "asked_at": "2026-10-05T09:31:00Z",
  "brand_name": "Kalakar Weaves",
  "question": "Which marketplaces do you sell on today, and under which store name?",
  "requested_at": "2026-10-05T09:30:00Z",
  "status": "pending"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/signup/status/reply

**Reply once to the admin's question, by the status handle (no password).**

Client item 2: the applicant's one reply to the question a platform admin asked (the poll's `question`), authorised by the same `status_handle` alone, in the body. Plain text up to 1000 characters. The answer is the poll's, with `reply` set; the request stays `pending` and goes back to the admin. Sending the same reply again answers it again; a different second reply, no open question or a decided request is 409 `INVALID_STATUS_TRANSITION`. An unknown, replaced or expired handle is the poll's 404.

| | |
|---|---|
| Operation id | `signup_status_reply` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no |
| Success | 200 `SignupPollOut` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `SignupReplyRequest`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `reply` | string | yes | Plain text, up to 1000 characters; sent once. | min length 1; max length 1000 |
| `status_handle` | string | yes | The `status_handle` a sign-up answer returned (43 base64url characters). Never log it or put it in a URL. | pattern `^[A-Za-z0-9_-]{43}$` |

Example (built from the schema; values are placeholders):

```json
{
  "reply": "string",
  "status_handle": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/signup/status/reply" \
  -H "Content-Type: application/json" \
  -d '{"reply":"string","status_handle":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `SignupPollOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `asked_at` | string (date-time) or null | no | When `question` was asked. |  |
| `brand_name` | string | yes |  | min length 1 |
| `decided_at` | string (date-time) or null | no |  |  |
| `question` | string or null | no | Client item 2: the one question a platform admin asked, while the request is `pending` (the status does not change). Answer it once with `POST /signup/status/reply`. Null when none was asked or once decided. |  |
| `reason` | string or null | no | The admin's reason, when `rejected`. |  |
| `replied_at` | string (date-time) or null | no | When `reply` was sent. |  |
| `reply` | string or null | no | The applicant's own reply to `question`, once sent (null once decided). |  |
| `requested_at` | string (date-time) | yes |  |  |
| `status` | string (enum) | yes |  | one of: `pending`, `approved`, `rejected` |

200 example:

```json
{
  "asked_at": "2026-10-05T09:31:00Z",
  "brand_name": "Kalakar Weaves",
  "question": "Which marketplaces do you sell on today, and under which store name?",
  "replied_at": "2026-10-05T09:31:00Z",
  "reply": "Amazon India as Kalakar Weaves, and our own website.",
  "requested_at": "2026-10-05T09:30:00Z",
  "status": "pending"
}
```

[Back to the summary](#all-operations)

## Admin

The platform admin's sign-up queue: list, approve (creates the trial tenant and its owner) and reject. Platform admins only; everyone else gets 403.

| Operation | Purpose |
|---|---|
| [`GET /api/v1/admin/ai-credit`](#get-apiv1adminai-credit) | The AI credit: pause, last key check, floor and today's platform spend |
| [`POST /api/v1/admin/ai-credit/resume`](#post-apiv1adminai-creditresume) | Resume AI after a top-up or a key fix (repeatable) |
| [`GET /api/v1/admin/quality`](#get-apiv1adminquality) | The quality dashboard across tenants |
| [`GET /api/v1/admin/signup-requests`](#get-apiv1adminsignup-requests) | List sign-up requests, oldest first (platform admins) |
| [`POST /api/v1/admin/signup-requests/{request_id}/approve`](#post-apiv1adminsignup-requestsrequest_idapprove) | Approve a sign-up: create the trial tenant and its owner (idempotent) |
| [`POST /api/v1/admin/signup-requests/{request_id}/ask`](#post-apiv1adminsignup-requestsrequest_idask) | Ask the applicant one question; the request stays pending (idempotent) |
| [`POST /api/v1/admin/signup-requests/{request_id}/reject`](#post-apiv1adminsignup-requestsrequest_idreject) | Reject a sign-up with a reason (idempotent) |
| [`GET /api/v1/admin/tenants`](#get-apiv1admintenants) | List every tenant with its status and trial end, newest first (platform admins) |
| [`POST /api/v1/admin/tenants/{target_tenant_id}/activate`](#post-apiv1admintenantstarget_tenant_idactivate) | Activate a trial or suspended tenant, with a reason (idempotent) |
| [`POST /api/v1/admin/tenants/{target_tenant_id}/extend-trial`](#post-apiv1admintenantstarget_tenant_idextend-trial) | Extend a trial by 1-90 days, or reopen a trial that expired, with a reason |

### GET /api/v1/admin/ai-credit

**The AI credit: pause, last key check, floor and today's platform spend.**

The AI credit: the pause, the last key check, the floor and today's platform spend.

| | |
|---|---|
| Operation id | `admin_ai_credit_get` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `platform:admin`: platform admins only (`users.is_platform_admin`), any role |
| Idempotent | yes (read-only) |
| Success | 200 `AiCreditOut` |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/admin/ai-credit" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `AiCreditOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `checked_at` | string (date-time) or null | no |  |  |
| `daily_cap_usd` | string | yes | The platform's daily AI cap. | pattern `^\d{1,6}\.\d{6}$` |
| `floor_usd` | string | yes | Below this remaining credit, generation is refused. | pattern `^\d{1,6}\.\d{6}$` |
| `limit_usd` | string or null | no | The key's credit limit. | pattern `^\d{1,6}\.\d{6}$` |
| `paused_at` | string (date-time) or null | no |  |  |
| `paused_reason` | string (enum) or null | no |  | one of: `credit_exhausted`, `key_invalid` |
| `remaining_usd` | string or null | no | What is left of the limit. | pattern `^\d{1,6}\.\d{6}$` |
| `state` | string (enum) | yes | `paused`: AI is paused for every brand; `low`: the last check (within 15 minutes) is below the floor, so generation is refused; `unknown`: never checked or the check is stale; `ok` otherwise. | one of: `ok`, `low`, `paused`, `unknown` |
| `today_spend_usd` | string | yes | Today's (UTC) platform AI spend plus live reservations. | pattern `^\d{1,6}\.\d{6}$` |
| `usage_usd` | string or null | no | What the key has used. | pattern `^\d{1,6}\.\d{6}$` |

200 example:

```json
{
  "checked_at": "2026-10-05T09:31:00Z",
  "daily_cap_usd": "3.000000",
  "floor_usd": "0.500000",
  "limit_usd": "10.000000",
  "paused_at": "2026-10-05T09:31:00Z",
  "paused_reason": "credit_exhausted",
  "remaining_usd": "0.400000",
  "state": "paused",
  "today_spend_usd": "0.420000",
  "usage_usd": "9.600000"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/admin/ai-credit/resume

**Resume AI after a top-up or a key fix (repeatable).**

Clear the AI pause now (after a top-up or a key fix). Repeatable; the credit floor still applies at the next check.

| | |
|---|---|
| Operation id | `admin_ai_credit_resume` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `platform:admin`: platform admins only (`users.is_platform_admin`), any role |
| Idempotent | no |
| Success | 200 `AiCreditOut` |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/admin/ai-credit/resume" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `AiCreditOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `checked_at` | string (date-time) or null | no |  |  |
| `daily_cap_usd` | string | yes | The platform's daily AI cap. | pattern `^\d{1,6}\.\d{6}$` |
| `floor_usd` | string | yes | Below this remaining credit, generation is refused. | pattern `^\d{1,6}\.\d{6}$` |
| `limit_usd` | string or null | no | The key's credit limit. | pattern `^\d{1,6}\.\d{6}$` |
| `paused_at` | string (date-time) or null | no |  |  |
| `paused_reason` | string (enum) or null | no |  | one of: `credit_exhausted`, `key_invalid` |
| `remaining_usd` | string or null | no | What is left of the limit. | pattern `^\d{1,6}\.\d{6}$` |
| `state` | string (enum) | yes | `paused`: AI is paused for every brand; `low`: the last check (within 15 minutes) is below the floor, so generation is refused; `unknown`: never checked or the check is stale; `ok` otherwise. | one of: `ok`, `low`, `paused`, `unknown` |
| `today_spend_usd` | string | yes | Today's (UTC) platform AI spend plus live reservations. | pattern `^\d{1,6}\.\d{6}$` |
| `usage_usd` | string or null | no | What the key has used. | pattern `^\d{1,6}\.\d{6}$` |

200 example:

```json
{
  "checked_at": "2026-10-05T09:31:00Z",
  "daily_cap_usd": "3.000000",
  "floor_usd": "0.500000",
  "limit_usd": "10.000000",
  "remaining_usd": "6.000000",
  "state": "ok",
  "today_spend_usd": "0.420000",
  "usage_usd": "4.000000"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/admin/quality

**The quality dashboard across tenants.**

SI14: the quality dashboard across tenants (or one `target_tenant_id`), with the per-tenant breakdown in `by_tenant` (ids and counts only, never a name or any text).

| | |
|---|---|
| Operation id | `admin_quality` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `platform:admin`: platform admins only (`users.is_platform_admin`), any role |
| Idempotent | yes (read-only) |
| Success | 200 `QualitySummary` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `from` | query | string (date) or null | no |  |  |
| `target_tenant_id` | query | string (uuid) or null | no |  |  |
| `to` | query | string (date) or null | no |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/admin/quality" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `QualitySummary` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `blocked_rate` | number or null | no |  | min 0; max 1 |
| `by_marketplace` | array of QualityMarket | no |  | max items 2 |
| `by_marketplace[].blocked_rate` | number or null | no |  | min 0; max 1 |
| `by_marketplace[].cost_per_listing_usd` | number or null | no |  | min 0 |
| `by_marketplace[].cost_usd` | number | yes |  | min 0 |
| `by_marketplace[].edit_rate` | number or null | no |  | min 0; max 1 |
| `by_marketplace[].first_pass_rate` | number or null | no |  | min 0; max 1 |
| `by_marketplace[].listings_generated` | integer | yes |  | min 0 |
| `by_marketplace[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `by_tenant` | array of QualityTenant or null | no |  | max items 200 |
| `by_tenant[].blocked_rate` | number or null | no |  | min 0; max 1 |
| `by_tenant[].cost_usd` | number | yes |  | min 0 |
| `by_tenant[].edit_rate` | number or null | no |  | min 0; max 1 |
| `by_tenant[].first_pass_rate` | number or null | no |  | min 0; max 1 |
| `by_tenant[].listings_generated` | integer | yes |  | min 0 |
| `by_tenant[].tenant_id` | string (uuid) | yes |  |  |
| `cost_per_listing_usd` | number or null | no |  | min 0 |
| `edit_rate` | number or null | no |  | min 0; max 1 |
| `edited_fields` | array of EditedField | no |  | max items 20 |
| `edited_fields[].count` | integer | yes |  | min 0 |
| `edited_fields[].path` | string | yes |  | max length 192 |
| `first_pass_rate` | number or null | no |  | min 0; max 1 |
| `from` | string (date) | yes |  |  |
| `listings_generated` | integer | yes |  | min 0 |
| `to` | string (date) | yes |  |  |

200 example:

```json
{
  "blocked_rate": 0.0833,
  "by_marketplace": [
    {
      "blocked_rate": 0.0833,
      "cost_per_listing_usd": 0.007,
      "cost_usd": 0.084,
      "edit_rate": 0.3,
      "first_pass_rate": 0.6,
      "listings_generated": 12,
      "marketplace": "amazon"
    }
  ],
  "by_tenant": [
    {
      "blocked_rate": 0.0833,
      "cost_usd": 0.084,
      "edit_rate": 0.3,
      "first_pass_rate": 0.6,
      "listings_generated": 12,
      "tenant_id": "0b1c2d3e-0000-4000-8000-000000000001"
    }
  ],
  "cost_per_listing_usd": 0.007,
  "edit_rate": 0.3,
  "edited_fields": [
    {
      "count": 2,
      "path": "content.title"
    }
  ],
  "first_pass_rate": 0.6,
  "from": "2026-11-01",
  "listings_generated": 12,
  "to": "2026-11-09"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/admin/signup-requests

**List sign-up requests, oldest first (platform admins).**

Every brand's sign-up requests, oldest first, optionally one status.

| | |
|---|---|
| Operation id | `admin_signup_requests_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `platform:admin`: platform admins only (`users.is_platform_admin`), any role |
| Idempotent | yes (read-only) |
| Success | 200 `SignupRequestPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |
| `status` | query | string (enum) or null | no | Only this status (`pending` for the queue). | one of: `pending`, `approved`, `rejected` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/admin/signup-requests" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `SignupRequestPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of SignupRequestOut | yes |  |  |
| `data[].asked_at` | string (date-time) or null | no |  |  |
| `data[].brand_name` | string | yes |  | min length 1 |
| `data[].created_at` | string (date-time) | yes |  |  |
| `data[].decided_at` | string (date-time) or null | no |  |  |
| `data[].email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].owner_name` | string | yes |  | min length 1 |
| `data[].phone` | string or null | no |  |  |
| `data[].question` | string or null | no | Client item 2: the one question asked with `.../ask` (the request stays `pending`). With no `reply` yet, the request waits for the applicant. |  |
| `data[].reason` | string or null | no |  |  |
| `data[].replied_at` | string (date-time) or null | no |  |  |
| `data[].reply` | string or null | no | The applicant's one reply to `question`: the request is back with the admin. |  |
| `data[].status` | string (enum) | yes |  | one of: `pending`, `approved`, `rejected` |
| `data[].tenant_id` | string (uuid) or null | no | The tenant created on approve; null until then. |  |
| `data[].user_id` | string (uuid) | yes |  |  |
| `data[].verified_via` | const "google" or null | no | `google` when Google verified the applicant's email (ADR-0020): show a "Verified by Google" badge. Null for a password sign-up. |  |
| `data[].website` | string or null | no |  |  |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "brand_name": "Kalakar Weaves",
      "created_at": "2026-10-05T09:30:00Z",
      "email": "founder@kalakar.example",
      "id": "0b1c2d3e-0000-4000-8000-000000001501",
      "owner_name": "Meera Iyer",
      "phone": "+91 98765 43210",
      "status": "pending",
      "user_id": "0b1c2d3e-0000-4000-8000-000000001502",
      "website": "https://kalakar.example"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### POST /api/v1/admin/signup-requests/{request_id}/approve

**Approve a sign-up: create the trial tenant and its owner (idempotent).**

Create the brand's tenant (status `trial`, `trial_days` default 30, a unique slug from the brand name) and its owner membership, exactly as the staff `tenant create` does. The owner then logs in normally. Approving an approved request answers it again; a rejected one is 409 `INVALID_STATUS_TRANSITION`; an unknown id is 404.

| | |
|---|---|
| Operation id | `admin_signup_requests_approve` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `platform:admin`: platform admins only (`users.is_platform_admin`), any role |
| Idempotent | no |
| Success | 200 `SignupRequestOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `request_id` | path | string (uuid) | yes |  |  |

#### Request body

Content type `application/json`, optional (the body may be omitted). Schema: `SignupApprove or null`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `trial_days` | integer or null | no | Trial length in days (default 30). | min 1; max 365 |

Example (built from the schema; values are placeholders):

```json
{
  "trial_days": 1
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/admin/signup-requests/<request_id>/approve" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"trial_days":1}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `SignupRequestOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `asked_at` | string (date-time) or null | no |  |  |
| `brand_name` | string | yes |  | min length 1 |
| `created_at` | string (date-time) | yes |  |  |
| `decided_at` | string (date-time) or null | no |  |  |
| `email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `id` | string (uuid) | yes |  |  |
| `owner_name` | string | yes |  | min length 1 |
| `phone` | string or null | no |  |  |
| `question` | string or null | no | Client item 2: the one question asked with `.../ask` (the request stays `pending`). With no `reply` yet, the request waits for the applicant. |  |
| `reason` | string or null | no |  |  |
| `replied_at` | string (date-time) or null | no |  |  |
| `reply` | string or null | no | The applicant's one reply to `question`: the request is back with the admin. |  |
| `status` | string (enum) | yes |  | one of: `pending`, `approved`, `rejected` |
| `tenant_id` | string (uuid) or null | no | The tenant created on approve; null until then. |  |
| `user_id` | string (uuid) | yes |  |  |
| `verified_via` | const "google" or null | no | `google` when Google verified the applicant's email (ADR-0020): show a "Verified by Google" badge. Null for a password sign-up. |  |
| `website` | string or null | no |  |  |

200 example:

```json
{
  "brand_name": "Kalakar Weaves",
  "created_at": "2026-10-05T09:30:00Z",
  "decided_at": "2026-10-05T09:31:00Z",
  "email": "founder@kalakar.example",
  "id": "0b1c2d3e-0000-4000-8000-000000001501",
  "owner_name": "Meera Iyer",
  "phone": "+91 98765 43210",
  "status": "approved",
  "tenant_id": "0b1c2d3e-0000-4000-8000-000000000001",
  "user_id": "0b1c2d3e-0000-4000-8000-000000001502",
  "website": "https://kalakar.example"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/admin/signup-requests/{request_id}/ask

**Ask the applicant one question; the request stays pending (idempotent).**

Ask the applicant one question instead of deciding (client item 2). The request stays `pending`; the applicant reads the question on the waiting page (the status poll) and sends one reply, shown here as `reply`. Asking the same question again answers it again; a different second question, or any question on a decided request, is 409 `INVALID_STATUS_TRANSITION`; an unknown id is 404. Approve and reject stay open throughout.

| | |
|---|---|
| Operation id | `admin_signup_requests_ask` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `platform:admin`: platform admins only (`users.is_platform_admin`), any role |
| Idempotent | no |
| Success | 200 `SignupRequestOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `request_id` | path | string (uuid) | yes |  |  |

#### Request body

Content type `application/json`, required. Schema: `SignupAsk`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `question` | string | yes | One question the applicant reads and answers once. | min length 1; max length 1000 |

Example (built from the schema; values are placeholders):

```json
{
  "question": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/admin/signup-requests/<request_id>/ask" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"question":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `SignupRequestOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `asked_at` | string (date-time) or null | no |  |  |
| `brand_name` | string | yes |  | min length 1 |
| `created_at` | string (date-time) | yes |  |  |
| `decided_at` | string (date-time) or null | no |  |  |
| `email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `id` | string (uuid) | yes |  |  |
| `owner_name` | string | yes |  | min length 1 |
| `phone` | string or null | no |  |  |
| `question` | string or null | no | Client item 2: the one question asked with `.../ask` (the request stays `pending`). With no `reply` yet, the request waits for the applicant. |  |
| `reason` | string or null | no |  |  |
| `replied_at` | string (date-time) or null | no |  |  |
| `reply` | string or null | no | The applicant's one reply to `question`: the request is back with the admin. |  |
| `status` | string (enum) | yes |  | one of: `pending`, `approved`, `rejected` |
| `tenant_id` | string (uuid) or null | no | The tenant created on approve; null until then. |  |
| `user_id` | string (uuid) | yes |  |  |
| `verified_via` | const "google" or null | no | `google` when Google verified the applicant's email (ADR-0020): show a "Verified by Google" badge. Null for a password sign-up. |  |
| `website` | string or null | no |  |  |

200 example:

```json
{
  "asked_at": "2026-10-05T09:31:00Z",
  "brand_name": "Kalakar Weaves",
  "created_at": "2026-10-05T09:30:00Z",
  "email": "founder@kalakar.example",
  "id": "0b1c2d3e-0000-4000-8000-000000001501",
  "owner_name": "Meera Iyer",
  "phone": "+91 98765 43210",
  "question": "Which marketplaces do you sell on today, and under which store name?",
  "status": "pending",
  "user_id": "0b1c2d3e-0000-4000-8000-000000001502",
  "website": "https://kalakar.example"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/admin/signup-requests/{request_id}/reject

**Reject a sign-up with a reason (idempotent).**

Reject with a reason the applicant reads from `POST /signup/status`. Rejecting a rejected request answers it again; an approved one is 409 `INVALID_STATUS_TRANSITION`; an unknown id is 404.

| | |
|---|---|
| Operation id | `admin_signup_requests_reject` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `platform:admin`: platform admins only (`users.is_platform_admin`), any role |
| Idempotent | no |
| Success | 200 `SignupRequestOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `request_id` | path | string (uuid) | yes |  |  |

#### Request body

Content type `application/json`, required. Schema: `SignupReject`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `reason` | string | yes |  | min length 1; max length 1000 |

Example (built from the schema; values are placeholders):

```json
{
  "reason": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/admin/signup-requests/<request_id>/reject" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"reason":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `SignupRequestOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `asked_at` | string (date-time) or null | no |  |  |
| `brand_name` | string | yes |  | min length 1 |
| `created_at` | string (date-time) | yes |  |  |
| `decided_at` | string (date-time) or null | no |  |  |
| `email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `id` | string (uuid) | yes |  |  |
| `owner_name` | string | yes |  | min length 1 |
| `phone` | string or null | no |  |  |
| `question` | string or null | no | Client item 2: the one question asked with `.../ask` (the request stays `pending`). With no `reply` yet, the request waits for the applicant. |  |
| `reason` | string or null | no |  |  |
| `replied_at` | string (date-time) or null | no |  |  |
| `reply` | string or null | no | The applicant's one reply to `question`: the request is back with the admin. |  |
| `status` | string (enum) | yes |  | one of: `pending`, `approved`, `rejected` |
| `tenant_id` | string (uuid) or null | no | The tenant created on approve; null until then. |  |
| `user_id` | string (uuid) | yes |  |  |
| `verified_via` | const "google" or null | no | `google` when Google verified the applicant's email (ADR-0020): show a "Verified by Google" badge. Null for a password sign-up. |  |
| `website` | string or null | no |  |  |

200 example:

```json
{
  "brand_name": "Kalakar Weaves",
  "created_at": "2026-10-05T09:30:00Z",
  "decided_at": "2026-10-05T09:31:00Z",
  "email": "founder@kalakar.example",
  "id": "0b1c2d3e-0000-4000-8000-000000001501",
  "owner_name": "Meera Iyer",
  "phone": "+91 98765 43210",
  "reason": "We could not verify the brand; write to support with your GSTIN.",
  "status": "rejected",
  "user_id": "0b1c2d3e-0000-4000-8000-000000001502",
  "website": "https://kalakar.example"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/admin/tenants

**List every tenant with its status and trial end, newest first (platform admins).**

Every tenant, newest first, with its status and trial end (platform admins).

| | |
|---|---|
| Operation id | `admin_tenants_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `platform:admin`: platform admins only (`users.is_platform_admin`), any role |
| Idempotent | yes (read-only) |
| Success | 200 `TenantAdminPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |
| `status` | query | string (enum) or null | no | Only this status. | one of: `trial`, `active`, `suspended`, `offboarded` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/admin/tenants" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `TenantAdminPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of TenantAdminOut | yes |  |  |
| `data[].created_at` | string (date-time) | yes |  |  |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].name` | string | yes |  |  |
| `data[].slug` | string | yes |  | pattern `^[a-z0-9][a-z0-9-]{1,39}$` |
| `data[].status` | string (enum) | yes |  | one of: `trial`, `active`, `suspended`, `offboarded` |
| `data[].trial_ends_at` | string (date-time) or null | no | Shown for a `trial` tenant; kept as stored after activation. |  |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "created_at": "2026-09-20T09:30:00Z",
      "id": "0b1c2d3e-0000-4000-8000-000000000001",
      "name": "Fabrica",
      "slug": "fabrica",
      "status": "suspended",
      "trial_ends_at": "2026-10-04T09:30:00Z"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### POST /api/v1/admin/tenants/{target_tenant_id}/activate

**Activate a trial or suspended tenant, with a reason (idempotent).**

A trial or suspended tenant becomes active (its members sign in again; no session is restored). Active already: the same row. Offboarded: 409. Unknown: 404. Audited with the reason as staff, with your email.

| | |
|---|---|
| Operation id | `admin_tenants_activate` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `platform:admin`: platform admins only (`users.is_platform_admin`), any role |
| Idempotent | no |
| Success | 200 `TenantAdminOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `target_tenant_id` | path | string (uuid) | yes |  |  |

#### Request body

Content type `application/json`, required. Schema: `TenantActivate`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `reason` | string | yes |  | min length 1; max length 500 |

Example (built from the schema; values are placeholders):

```json
{
  "reason": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/admin/tenants/<target_tenant_id>/activate" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"reason":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `TenantAdminOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `created_at` | string (date-time) | yes |  |  |
| `id` | string (uuid) | yes |  |  |
| `name` | string | yes |  |  |
| `slug` | string | yes |  | pattern `^[a-z0-9][a-z0-9-]{1,39}$` |
| `status` | string (enum) | yes |  | one of: `trial`, `active`, `suspended`, `offboarded` |
| `trial_ends_at` | string (date-time) or null | no | Shown for a `trial` tenant; kept as stored after activation. |  |

200 example:

```json
{
  "created_at": "2026-09-20T09:30:00Z",
  "id": "0b1c2d3e-0000-4000-8000-000000000001",
  "name": "Fabrica",
  "slug": "fabrica",
  "status": "active",
  "trial_ends_at": "2026-10-04T09:30:00Z"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/admin/tenants/{target_tenant_id}/extend-trial

**Extend a trial by 1-90 days, or reopen a trial that expired, with a reason.**

A trial ends `days` later (from its end, or from now when that has passed); a tenant suspended because its trial ran out returns to `trial`, ending in `days`. Any other state, a tenant suspended by staff included, is 409. Audited with the reason.

| | |
|---|---|
| Operation id | `admin_tenants_extend_trial` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `platform:admin`: platform admins only (`users.is_platform_admin`), any role |
| Idempotent | no |
| Success | 200 `TenantAdminOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `target_tenant_id` | path | string (uuid) | yes |  |  |

#### Request body

Content type `application/json`, required. Schema: `TenantExtendTrial`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `days` | integer | yes |  | min 1; max 90 |
| `reason` | string | yes |  | min length 1; max length 500 |

Example (built from the schema; values are placeholders):

```json
{
  "days": 1,
  "reason": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/admin/tenants/<target_tenant_id>/extend-trial" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"days":1,"reason":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `TenantAdminOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `created_at` | string (date-time) | yes |  |  |
| `id` | string (uuid) | yes |  |  |
| `name` | string | yes |  |  |
| `slug` | string | yes |  | pattern `^[a-z0-9][a-z0-9-]{1,39}$` |
| `status` | string (enum) | yes |  | one of: `trial`, `active`, `suspended`, `offboarded` |
| `trial_ends_at` | string (date-time) or null | no | Shown for a `trial` tenant; kept as stored after activation. |  |

200 example:

```json
{
  "created_at": "2026-09-20T09:30:00Z",
  "id": "0b1c2d3e-0000-4000-8000-000000000001",
  "name": "Fabrica",
  "slug": "fabrica",
  "status": "trial",
  "trial_ends_at": "2026-11-04T09:31:00Z"
}
```

[Back to the summary](#all-operations)

## Health

Probes for the load balancer and for you. Not under `/api/v1`, no auth, never rate limited. They answer plain JSON, not the error envelope.

| Operation | Purpose |
|---|---|
| [`GET /healthz`](#get-healthz) | Liveness probe: always 200, never touches the database |
| [`GET /readyz`](#get-readyz) | Readiness probe: 200 when the database answers, else 503 |

### GET /healthz

**Liveness probe: always 200, never touches the database.**

Liveness: always 200 and never touches the database.

| | |
|---|---|
| Operation id | `healthz_healthz_get` |
| Auth | none |
| Permission (roles that hold it) | none (public probe) |
| Idempotent | yes (read-only) |
| Success | 200 `map of string to string` |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/healthz"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `map of string to string` |  |  |

200 body (from the code; the contract declares no fields):

```json
{
  "status": "ok"
}
```

[Back to the summary](#all-operations)

### GET /readyz

**Readiness probe: 200 when the database answers, else 503.**

Readiness: 200 when `SELECT 1` succeeds, else 503 with a fixed body and no detail.

| | |
|---|---|
| Operation id | `readyz_readyz_get` |
| Auth | none |
| Permission (roles that hold it) | none (public probe) |
| Idempotent | yes (read-only) |
| Success | 200 `any JSON value` |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/readyz"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `any JSON value` |  |  |
| 503 | Not ready: `SELECT 1` failed. The body names the dependency only. |  |  |  |

The error status above answers plain JSON (its example below), not the [error envelope](#the-error-envelope).

200 body (from the code; the contract declares no fields):

```json
{
  "status": "ok",
  "checks": {
    "postgres": "ok"
  }
}
```

503 example (`application/json`):

```json
{
  "checks": {
    "postgres": "unavailable"
  },
  "status": "unavailable"
}
```

[Back to the summary](#all-operations)

## Batches

| Operation | Purpose |
|---|---|
| [`GET /api/v1/batches/{batch_id}`](#get-apiv1batchesbatch_id) | A batch and its jobs by state |
| [`GET /api/v1/batches/{batch_id}/failed-items`](#get-apiv1batchesbatch_idfailed-items) | A bulk draft run's failed rows, each with its reason and next step |
| [`GET /api/v1/batches/{batch_id}/failed-items.csv`](#get-apiv1batchesbatch_idfailed-itemscsv) | A bulk draft run's failed rows as a CSV download |
| [`POST /api/v1/batches/{batch_id}/retry-failed`](#post-apiv1batchesbatch_idretry-failed) | Send a bulk draft run's failed rows again, and only those |

### GET /api/v1/batches/{batch_id}

**A batch and its jobs by state.**

A batch and its jobs by state (`waiting` is a generation the brand's backlog holds back), with its bulk draft driver's sent, skipped and unsent counts, and (runs since Week 1 v1.1) its rows by state, outcome and AI cost. Poll it at most once per 3 s.

| | |
|---|---|
| Operation id | `batches_get` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `BatchEnvelope` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `batch_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/batches/<batch_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `BatchEnvelope` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `batch_id` | string (uuid) | yes |  |  |
| `counts_by_state` | map of string to integer | yes |  |  |
| `created_at` | string (date-time) | yes |  |  |
| `driver` | BatchDriverOut or null | no | The bulk draft driver of a batch: how many items it sent, skipped (by reason) or left unsent, and why it stopped early (`budget`: the brand's daily AI budget; `ai_paused`). |  |
| `driver.job_id` | string (uuid) | yes |  |  |
| `driver.not_sent` | integer | yes |  | min 0 |
| `driver.sent` | integer | yes |  | min 0 |
| `driver.skipped` | map of string to integer | yes |  |  |
| `driver.status` | JobState (enum) | yes |  | one of: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled`, `dead_letter` |
| `driver.stopped_reason` | string (enum) or null | no |  | one of: `budget`, `ai_paused` |
| `import_id` | string (uuid) or null | no |  |  |
| `item_count` | integer | yes |  | min 1; max 20000 |
| `items` | BatchItemsOut or null | no | A bulk draft run's rows (runs accepted since Week 1 v1.1; null for an older batch). `counts` holds every row state: `queued` (not sent yet, or waiting for its retry), `drafting`, `drafted`, `failed` and `skipped` (an archived style, a listing that needs no draft, and so on: the driver's `skipped` says why). `needs_attention` is the failed rows, the ones `failed_items_url` lists. `outcome` is the run's status, read from its rows (the driver job tracks sending only): `running`, `stopped` (rows the daily budget or the AI pause left unsent, in `counts.queued`; retry sends them), `succeeded`, `partial` (some rows failed) or `failed` (every row failed). `cost_usd` is the AI cost of every try of every row (from `agent_runs`), `cost_usd_per_drafted` that cost over the drafted rows (null with none). |  |
| `items.cost_usd` | number or string | yes |  |  |
| `items.cost_usd_per_drafted` | number or string or null | no |  |  |
| `items.counts` | map of string to integer | yes |  |  |
| `items.failed_items_csv_url` | string | yes |  | min length 1 |
| `items.failed_items_url` | string | yes |  | min length 1 |
| `items.needs_attention` | integer | yes |  | min 0 |
| `items.outcome` | string (enum) | yes |  | one of: `running`, `stopped`, `succeeded`, `partial`, `failed` |
| `items.retry_url` | string | yes |  | min length 1 |
| `kind` | string (enum) | yes |  | one of: `generate`, `regenerate`, `approve`, `reject`, `publish`, `status_refresh` |

200 example:

```json
{
  "batch_id": "0b1c2d3e-0000-4000-8000-0000000000b1",
  "counts_by_state": {
    "cancelled": 0,
    "dead_letter": 0,
    "failed": 2,
    "partial": 0,
    "queued": 4,
    "running": 4,
    "succeeded": 110,
    "waiting": 80
  },
  "created_at": "2026-12-05T09:00:00Z",
  "driver": {
    "job_id": "0b1c2d3e-0000-4000-8000-0000000000b2",
    "not_sent": 0,
    "sent": 200,
    "skipped": {
      "not_draftable": 3
    },
    "status": "succeeded"
  },
  "import_id": "0b1c2d3e-0000-4000-8000-0000000000b3",
  "item_count": 200,
  "items": {
    "cost_usd": "0.912000",
    "cost_usd_per_drafted": "0.005153",
    "counts": {
      "drafted": 177,
      "drafting": 0,
      "failed": 20,
      "queued": 0,
      "skipped": 3
    },
    "failed_items_csv_url": "/api/v1/batches/0b1c2d3e-0000-4000-8000-0000000000b1/failed-items.csv",
    "failed_items_url": "/api/v1/batches/0b1c2d3e-0000-4000-8000-0000000000b1/failed-items",
    "needs_attention": 20,
    "outcome": "partial",
    "retry_url": "/api/v1/batches/0b1c2d3e-0000-4000-8000-0000000000b1/retry-failed"
  },
  "kind": "generate"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/batches/{batch_id}/failed-items

**A bulk draft run's failed rows, each with its reason and next step.**

The bulk draft run's failed rows, in row order: each with its reason, its next step, whether the failure was temporary, its tries and its AI cost.

| | |
|---|---|
| Operation id | `batches_failed_items` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `FailedItemPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `batch_id` | path | string (uuid) | yes |  |  |
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/batches/<batch_id>/failed-items" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `FailedItemPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of FailedItemOut | yes |  |  |
| `data[].attempts` | integer | yes |  | min 0 |
| `data[].cost_usd` | number or string | yes |  |  |
| `data[].error_code` | string | yes |  | pattern `^[A-Z][A-Z0-9_]{1,63}$` |
| `data[].finished_at` | string (date-time) or null | no |  |  |
| `data[].item_id` | string (uuid) | yes |  |  |
| `data[].listing_id` | string (uuid) or null | no |  |  |
| `data[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `data[].next_step` | string | yes |  | min length 1; max length 1000 |
| `data[].position` | integer | yes |  | min 0; max 19999 |
| `data[].product_id` | string (uuid) | yes |  |  |
| `data[].reason` | string | yes |  | min length 1; max length 1000 |
| `data[].retryable` | boolean | yes |  |  |
| `data[].sku` | string or null | no |  |  |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "attempts": 1,
      "cost_usd": "0.004100",
      "error_code": "GENERATION_FAILED",
      "finished_at": "2026-12-05T09:04:00Z",
      "item_id": "0b1c2d3e-0000-4000-8000-0000000000c7",
      "listing_id": "0b1c2d3e-0000-4000-8000-0000000000d7",
      "marketplace": "amazon",
      "next_step": "Check the product's facts and photos, then retry it.",
      "position": 7,
      "product_id": "0b1c2d3e-0000-4000-8000-0000000000a7",
      "reason": "Kuinn could not write a listing from this product's data.",
      "retryable": false,
      "sku": "KURTA-07"
    },
    {
      "attempts": 4,
      "cost_usd": "0.000000",
      "error_code": "MODEL_UNAVAILABLE",
      "finished_at": "2026-12-05T09:31:00Z",
      "item_id": "0b1c2d3e-0000-4000-8000-0000000000c9",
      "listing_id": "0b1c2d3e-0000-4000-8000-0000000000d9",
      "marketplace": "amazon",
      "next_step": "Retry it; the problem was temporary.",
      "position": 9,
      "product_id": "0b1c2d3e-0000-4000-8000-0000000000a9",
      "reason": "The AI service was busy or down on every try.",
      "retryable": true,
      "sku": "KURTA-09"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### GET /api/v1/batches/{batch_id}/failed-items.csv

**A bulk draft run's failed rows as a CSV download.**

Every failed row of the bulk draft run as a CSV download (the same columns as the page).

| | |
|---|---|
| Operation id | `batches_failed_items_csv` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `string` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `batch_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/batches/<batch_id>/failed-items.csv" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | The failed rows as CSV (UTF-8, CRLF; a cell starting like a formula gets a `'`). | `string` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`text/csv`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| (whole body) | string | yes |  |  |

200 example:

```json
"position,sku,product_id,marketplace,error_code,retryable,reason,next_step,attempts,cost_usd,listing_id\r\n7,KURTA-07,0b1c2d3e-0000-4000-8000-0000000000a7,amazon,GENERATION_FAILED,false,Kuinn could not write a listing from this product's data.,\"Check the product's facts and photos, then retry it.\",1,0.004100,\r\n"
```

[Back to the summary](#all-operations)

### POST /api/v1/batches/{batch_id}/retry-failed

**Send a bulk draft run's failed rows again, and only those.**

Send the run's failed rows (and any the daily budget left unsent) again, and only those: a drafted row is never drafted again. 202 with the new driver job; one run per brand at a time (429 RATE_LIMITED); nothing to retry, or a batch from before per-row state, is 409.

| | |
|---|---|
| Operation id | `batches_retry_failed` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:generate`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `BatchDraftAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `batch_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/batches/<batch_id>/retry-failed" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `BatchDraftAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED`, `BUDGET_EXCEEDED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| 503 | The marketplace is unavailable; try again. | `ErrorEnvelope` |  | `AI_CREDIT_EXHAUSTED`, `AI_PROVIDER_KEY_INVALID` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `batch_id` | string (uuid) | yes |  |  |
| `batch_url` | string | yes |  | min length 1 |
| `item_count` | integer | yes |  | min 1; max 20000 |
| `job_id` | string (uuid) | yes |  |  |
| `poll_url` | string | yes |  | min length 1 |

202 example:

```json
{
  "batch_id": "0b1c2d3e-0000-4000-8000-0000000000b1",
  "batch_url": "/api/v1/batches/0b1c2d3e-0000-4000-8000-0000000000b1",
  "item_count": 20,
  "job_id": "0b1c2d3e-0000-4000-8000-0000000000b4",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-0000000000b4"
}
```

[Back to the summary](#all-operations)

## Catalog

| Operation | Purpose |
|---|---|
| [`GET /api/v1/catalog/categories`](#get-apiv1catalogcategories) | The categories you can pick, and what each marketplace is sent |
| [`POST /api/v1/catalog/category-suggestions`](#post-apiv1catalogcategory-suggestions) | Suggest a category for a product before it is saved |
| [`GET /api/v1/catalog/category-suggestions/{suggestion_id}`](#get-apiv1catalogcategory-suggestionssuggestion_id) | Read a category suggestion |
| [`GET /api/v1/catalog/requirements`](#get-apiv1catalogrequirements) | What each marketplace needs for a category |

### GET /api/v1/catalog/categories

**The categories you can pick, and what each marketplace is sent.**

Every category with a current template, sorted by its plain name: whether it can be picked for a new product (`enabled`; lamps only while `CATEGORY_LAMPS_ENABLED` is on), and per marketplace the product type the listing sends, its plain name and the external category id (null until mapped). `suggest_enabled` says whether the category suggestion is switched on. The same answer for every tenant.

| | |
|---|---|
| Operation id | `catalog_categories_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `CategoryCatalogOut` |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/catalog/categories" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `CategoryCatalogOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `items` | array of CategoryOut | no |  |  |
| `items[].category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `items[].enabled` | boolean | yes |  |  |
| `items[].group` | string (enum) | no | Feedback 17 Nov: the picker heading the category sits under. | one of: `topwear`, `bottomwear`, `ethnic`, `home`, `other`; default `"other"` |
| `items[].label` | string | yes |  | max length 200 |
| `items[].marketplaces` | array of MarketplaceCategoryOut | no |  |  |
| `items[].marketplaces[].external_category_id` | string or null | no |  | max length 200 |
| `items[].marketplaces[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `items[].marketplaces[].product_type` | string | yes |  | max length 200 |
| `items[].marketplaces[].product_type_name` | string | yes |  | max length 200 |
| `items[].marketplaces[].template_version` | integer | yes |  |  |
| `suggest_enabled` | boolean | no |  | default `false` |

200 example:

```json
{
  "items": [
    {
      "category": "ethnic_wear_kurta_sets",
      "enabled": true,
      "group": "ethnic",
      "label": "Kurta sets",
      "marketplaces": [
        {
          "marketplace": "amazon",
          "product_type": "KURTA",
          "product_type_name": "Kurta",
          "template_version": 3
        },
        {
          "marketplace": "flipkart",
          "product_type": "kurta",
          "product_type_name": "Kurta",
          "template_version": 3
        }
      ]
    }
  ],
  "suggest_enabled": true
}
```

[Back to the summary](#all-operations)

### POST /api/v1/catalog/category-suggestions

**Suggest a category for a product before it is saved.**

Suggest up to 3 categories from what the seller typed so far (the name, and the description, brand and attribute values when given), before the product is saved. 202 names the suggestion to read with `GET /catalog/category-suggestions/{suggestion_id}`. Nothing is set or saved: the seller picks the category. The same draft asked again answers the earlier suggestion with nothing spent: 202 while it runs, 200 with its candidates within a day. While the suggestion is switched off (or no category can be offered) it is 200 `unavailable` with nothing spent. While AI is paused for every brand it is 503 with the pause's code (SI10); past the daily cap 429.

| | |
|---|---|
| Operation id | `catalog_category_suggest` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `CategoryDraftSuggestionOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `CategoryDraftIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `attributes` | map of string to string | no |  | max keys 60; keys match `^[a-z][a-z0-9_]{0,63}$` |
| `brand` | string or null | no |  | max length 200 |
| `description` | string or null | no |  | max length 5000 |
| `title` | string | yes |  | min length 1; max length 500 |

Example (built from the schema; values are placeholders):

```json
{
  "attributes": {
    "example_key": "string"
  },
  "brand": "string",
  "description": "string",
  "title": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/catalog/category-suggestions" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"attributes":{"example_key":"string"},"brand":"string","description":"string","title":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Done; answered from a result already stored (no new job). | `CategoryDraftSuggestionOut` |  |  |
| 202 | Success. | `CategoryDraftSuggestionOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED`, `BUDGET_EXCEEDED` |
| 503 | The marketplace is unavailable; try again. | `ErrorEnvelope` |  | `AI_CREDIT_EXHAUSTED`, `AI_PROVIDER_KEY_INVALID` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `candidates` | array of CategoryDraftCandidateOut | no |  |  |
| `candidates[].category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `candidates[].confidence` | number | yes |  | min 0; max 1 |
| `candidates[].label` | string | yes |  | max length 200 |
| `candidates[].rationale` | string | yes |  | max length 300 |
| `candidates[].unsure` | boolean | yes |  |  |
| `looks_like` | string (enum) or null | no |  | one of: `topwear`, `bottomwear`, `ethnic`, `home`, `other` |
| `not_listed` | boolean | no |  | default `false` |
| `status` | string (enum) | yes |  | one of: `queued`, `suggested`, `unavailable`, `failed` |
| `suggestion_id` | string (uuid) or null | no |  |  |

200 example:

```json
{
  "candidates": [],
  "status": "queued",
  "suggestion_id": "0b1c2d3e-0000-4000-8000-000000000301"
}
```

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `candidates` | array of CategoryDraftCandidateOut | no |  |  |
| `candidates[].category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `candidates[].confidence` | number | yes |  | min 0; max 1 |
| `candidates[].label` | string | yes |  | max length 200 |
| `candidates[].rationale` | string | yes |  | max length 300 |
| `candidates[].unsure` | boolean | yes |  |  |
| `looks_like` | string (enum) or null | no |  | one of: `topwear`, `bottomwear`, `ethnic`, `home`, `other` |
| `not_listed` | boolean | no |  | default `false` |
| `status` | string (enum) | yes |  | one of: `queued`, `suggested`, `unavailable`, `failed` |
| `suggestion_id` | string (uuid) or null | no |  |  |

202 example:

```json
{
  "candidates": [],
  "status": "queued",
  "suggestion_id": "0b1c2d3e-0000-4000-8000-000000000301"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/catalog/category-suggestions/{suggestion_id}

**Read a category suggestion.**

One category suggestion: `queued` while it runs, then `suggested` with up to 3 candidates (highest confidence first; `unsure` below 0.80), `unavailable` or `failed`. Another tenant's suggestion is 404, as a missing one.

| | |
|---|---|
| Operation id | `catalog_category_suggestion_get` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `CategoryDraftSuggestionOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `suggestion_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/catalog/category-suggestions/<suggestion_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `CategoryDraftSuggestionOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `candidates` | array of CategoryDraftCandidateOut | no |  |  |
| `candidates[].category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `candidates[].confidence` | number | yes |  | min 0; max 1 |
| `candidates[].label` | string | yes |  | max length 200 |
| `candidates[].rationale` | string | yes |  | max length 300 |
| `candidates[].unsure` | boolean | yes |  |  |
| `looks_like` | string (enum) or null | no |  | one of: `topwear`, `bottomwear`, `ethnic`, `home`, `other` |
| `not_listed` | boolean | no |  | default `false` |
| `status` | string (enum) | yes |  | one of: `queued`, `suggested`, `unavailable`, `failed` |
| `suggestion_id` | string (uuid) or null | no |  |  |

200 example:

```json
{
  "candidates": [
    {
      "category": "ethnic_wear_kurta_sets",
      "confidence": 0.92,
      "label": "Kurta sets",
      "rationale": "The name says kurta with palazzo and dupatta.",
      "unsure": false
    }
  ],
  "status": "suggested",
  "suggestion_id": "0b1c2d3e-0000-4000-8000-000000000301"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/catalog/requirements

**What each marketplace needs for a category.**

The dictionary keys Amazon and Flipkart need for a listing of `category`: each marketplace's required facts, the category template's required attributes and a reviewed extras table (Flipkart: HSN, package size and weight; Amazon: a barcode or the GTIN exemption, and the audience for Kurta sets and T-shirts). Shown as "Needed"; the extras are never sent. An unknown category answers the facts and extras only, with empty levels. `photo_views` is the category's photo checklist (each view required, recommended or optional, and why). `levels` gives each marketplace template's requirement level per attribute (`required`, `conditional`, `recommended`, `optional`, `unsupported`); a missing `recommended` one is a non-blocking warning on review.

| | |
|---|---|
| Operation id | `catalog_requirements_get` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `RequirementsOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `category` | query | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/catalog/requirements?category=<category>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `RequirementsOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `amazon` | array of string | no |  |  |
| `category` | string | yes |  | pattern `^[a-z0-9_]{2,64}$` |
| `flipkart` | array of string | no |  |  |
| `levels` | RequirementLevelsOut | no | Feedback item 10: each marketplace's current category template, as the requirement level of every attribute it names (`required`, `conditional`, `recommended`, `optional`, `unsupported`). Empty when the category has no template (or is switched off). |  |
| `levels.amazon` | map of string to string (enum) | no |  |  |
| `levels.flipkart` | map of string to string (enum) | no |  |  |
| `photo_views` | array of PhotoViewRuleOut | no | Feedback 7: the category's photo view checklist, in display order; empty while the checklist is switched off (show the fixed Front, Back, Close-up and Size chart tiles then). |  |
| `photo_views[].amazon` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].flipkart` | string (enum) or null | no |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].label` | string | yes |  |  |
| `photo_views[].requirement` | string (enum) | yes |  | one of: `required`, `recommended`, `optional` |
| `photo_views[].role` | string (enum) or null | no |  | one of: `back`, `close_up` |
| `photo_views[].slot` | ImageSlot (enum) | yes |  | one of: `main`, `secondary`, `lifestyle`, `size_chart`, `packaging_label` |
| `photo_views[].view` | string (enum) | yes |  | one of: `front`, `back`, `close_up`, `size_chart`, `lifestyle`, `packaging_label` |
| `photo_views[].why` | string | yes | One plain line on why the view helps. |  |
| `size_profile` | SizeProfileOut or null | no | Feedback 17 Nov: the category's sizes and size chart measures; null when the category has no size step (lamps, an unknown or no category). |  |
| `size_profile.measures` | array of string (enum) | no |  |  |
| `size_profile.size_system` | string (enum) | yes |  | one of: `alpha`, `waist` |
| `size_profile.sizes` | array of string | no |  |  |

200 example:

```json
{
  "amazon": [
    "brand_name",
    "color",
    "country_of_origin",
    "fabric_type",
    "gender",
    "identifier",
    "manufacturer",
    "mrp",
    "selling_price"
  ],
  "category": "tshirts",
  "flipkart": [
    "color",
    "country_of_origin",
    "fabric_type",
    "hsn_code",
    "manufacturer",
    "mrp",
    "package_dimensions",
    "package_weight",
    "selling_price"
  ],
  "levels": {
    "amazon": {
      "color": "required",
      "country_of_origin": "optional",
      "fabric_type": "required",
      "fiber_composition": "optional",
      "fit": "recommended",
      "manufacturer": "optional",
      "neckline": "recommended",
      "number_of_pieces": "optional",
      "pattern": "recommended",
      "product_weight": "optional",
      "size": "optional",
      "sleeve_length": "recommended"
    },
    "flipkart": {
      "color": "required",
      "country_of_origin": "optional",
      "fabric_type": "required",
      "fiber_composition": "optional",
      "fit": "recommended",
      "manufacturer": "optional",
      "neckline": "recommended",
      "number_of_pieces": "optional",
      "pattern": "recommended",
      "size": "optional",
      "sleeve_length": "recommended"
    }
  },
  "size_profile": {
    "measures": [
      "chest",
      "waist",
      "hip",
      "length"
    ],
    "size_system": "alpha",
    "sizes": [
      "XS",
      "S",
      "M",
      "L",
      "XL",
      "XXL",
      "3XL"
    ]
  }
}
```

[Back to the summary](#all-operations)

## Home

| Operation | Purpose |
|---|---|
| [`GET /api/v1/home/brands`](#get-apiv1homebrands) | Each of the caller's own brands with its counts, each counted inside that brand |
| [`GET /api/v1/home/summary`](#get-apiv1homesummary) | Exact listing counts, what needs you, recent agent work and marketplace status |

### GET /api/v1/home/brands

**Each of the caller's own brands with its counts, each counted inside that brand.**

Client feedback item 18: each of the caller's own brands (active memberships in live brands, by name) with its exact listing counts, products and what waits on the caller there for the caller's role in it. Each brand is counted in its own transaction under its own tenant, so RLS scopes every count; no statement reads two brands. A read past its 5 s budget answers 500 `INTERNAL_ERROR`, as the summary does.

| | |
|---|---|
| Operation id | `home_brands` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `HomeBrandsOut` |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/home/brands" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `HomeBrandsOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `as_of` | string (date-time) | yes |  |  |
| `brands` | array of BrandSummary | yes |  | max items 25 |
| `brands[].current` | boolean | yes | The brand the caller's token is signed in to. |  |
| `brands[].listings` | ListingCounts | yes | Each listing that is not archived, in exactly one bucket (module docstring). |  |
| `brands[].listings.draft` | integer | yes | Created, not written yet. | min 0 |
| `brands[].listings.in_progress` | integer | yes | Kuinn or the marketplace is working: writing, sending, or sent and waiting for the marketplace to confirm. Nothing to do. | min 0 |
| `brands[].listings.inactive` | integer | yes | Published once, now inactive or removed. | min 0 |
| `brands[].listings.live` | integer | yes | The marketplace confirmed the listing live. | min 0 |
| `brands[].listings.live_products` | integer | yes | Distinct products with at least one live or partly live listing. | min 0 |
| `brands[].listings.partly_live` | integer | yes | The marketplace has some of its variants live. | min 0 |
| `brands[].listings.problem` | integer | yes | Stopped: the marketplace rejected it, the last step failed, a check blocked it, or an open blocking issue sits on its current version. | min 0 |
| `brands[].listings.ready_to_approve` | integer | yes | Written and checked, with no open blocking issue: a person approves next. | min 0 |
| `brands[].listings.ready_to_publish` | integer | yes | Approved: a person publishes next. | min 0 |
| `brands[].listings.total` | integer | yes |  | min 0 |
| `brands[].name` | string | yes |  |  |
| `brands[].needs_you` | integer | yes | What waits on the caller in this brand, for the caller's role there (`NeedsYouCounts.total`, the same definition). | min 0 |
| `brands[].products` | integer | yes | Products that are not deleted (styles and standalones). | min 0 |
| `brands[].role` | string (enum) | yes | The caller's role in this brand. | one of: `owner`, `operator`, `reviewer`, `admin` |
| `brands[].tenant_id` | string (uuid) | yes |  |  |
| `more` | boolean | no | The caller has more brands than the overview reads (25). | default `false` |

200 example:

```json
{
  "as_of": "2026-10-05T09:31:00Z",
  "brands": [
    {
      "current": true,
      "listings": {
        "draft": 1,
        "in_progress": 1,
        "inactive": 0,
        "live": 3,
        "live_products": 2,
        "partly_live": 0,
        "problem": 2,
        "ready_to_approve": 1,
        "ready_to_publish": 1,
        "total": 9
      },
      "name": "Bharat Threads",
      "needs_you": 3,
      "products": 12,
      "role": "owner",
      "tenant_id": "0b1c2d3e-0000-4000-8000-000000000001"
    },
    {
      "current": false,
      "listings": {
        "draft": 0,
        "in_progress": 0,
        "inactive": 0,
        "live": 1,
        "live_products": 2,
        "partly_live": 1,
        "problem": 0,
        "ready_to_approve": 2,
        "ready_to_publish": 0,
        "total": 4
      },
      "name": "Kuinn Kids",
      "needs_you": 2,
      "products": 4,
      "role": "reviewer",
      "tenant_id": "0b1c2d3e-0000-4000-8000-000000000099"
    }
  ],
  "more": false
}
```

[Back to the summary](#all-operations)

### GET /api/v1/home/summary

**Exact listing counts, what needs you, recent agent work and marketplace status.**

Exact counts of the tenant's listings in one bucket each, the caller's work (blocked listings, blocking questions, listings to approve and to publish), the top 5 things to do, the 8 newest agent actions, and each marketplace's account and next step. A read past its 5 s budget answers 500 `INTERNAL_ERROR` with no driver text, as the analytics reads do.

| | |
|---|---|
| Operation id | `home_summary` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `HomeSummaryOut` |

#### Parameters

None.

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/home/summary" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `HomeSummaryOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `activity` | array of ActivityItem | yes |  | max items 8 |
| `activity[].at` | string (date-time) | yes |  |  |
| `activity[].import_id` | string (uuid) or null | no | A spreadsheet import (`kind` `import`): its import, to open its rows. |  |
| `activity[].kind` | string (enum) | yes |  | one of: `write`, `send`, `photo_check`, `import`, `brand`, `fix` |
| `activity[].listing_id` | string (uuid) or null | no |  |  |
| `activity[].marketplace` | Marketplace (enum) or null | no |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `activity[].needs_fix` | integer | no | A finished spreadsheet import: its rows that failed and need a fix. An import that imported none of its rows is `failed`. | min 0; default `0` |
| `activity[].product_id` | string (uuid) or null | no |  |  |
| `activity[].product_title` | string or null | no |  |  |
| `activity[].state` | string (enum) | yes |  | one of: `completed`, `failed`, `pending` |
| `activity[].text` | string | yes | What happened, in plain words. | max length 300 |
| `as_of` | string (date-time) | yes |  |  |
| `by_marketplace` | array of MarketplaceCounts | yes |  | max items 2 |
| `by_marketplace[].in_progress` | integer | yes |  | min 0 |
| `by_marketplace[].listings` | integer | yes |  | min 0 |
| `by_marketplace[].live` | integer | yes |  | min 0 |
| `by_marketplace[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `by_marketplace[].partly_live` | integer | yes |  | min 0 |
| `by_marketplace[].problem` | integer | yes |  | min 0 |
| `by_marketplace[].ready_to_approve` | integer | yes |  | min 0 |
| `by_marketplace[].ready_to_publish` | integer | yes |  | min 0 |
| `inbox` | InboxCounts | yes | Client pass 2, B16: the Inbox's numbers, for every role (the Inbox lists are the same for every member). Each reads the same rows as its list, so the sidebar, the Inbox and Home agree. |  |
| `inbox.blocking_questions` | integer | yes | Of `questions`, those an open blocking issue waits on (`TaskOut.blocking`). | min 0 |
| `inbox.issues` | integer | yes | Open issues (the Issues list), with or without a question. | min 0 |
| `inbox.issues_without_question` | integer | yes | Of `issues`, those no open question stands for: listed on their own in All. | min 0 |
| `inbox.open_items` | integer | yes | The Inbox's All view and the sidebar badge: `questions + issues_without_question` (an issue an open question stands for is listed once, as its question). | min 0 |
| `inbox.questions` | integer | yes | Open questions (the Questions list): `blocking_questions` plus the ones that only improve a listing. For a role that answers, `needs_you.questions + needs_you.improve`. | min 0 |
| `listings` | ListingCounts | yes | Each listing that is not archived, in exactly one bucket (module docstring). |  |
| `listings.draft` | integer | yes | Created, not written yet. | min 0 |
| `listings.in_progress` | integer | yes | Kuinn or the marketplace is working: writing, sending, or sent and waiting for the marketplace to confirm. Nothing to do. | min 0 |
| `listings.inactive` | integer | yes | Published once, now inactive or removed. | min 0 |
| `listings.live` | integer | yes | The marketplace confirmed the listing live. | min 0 |
| `listings.live_products` | integer | yes | Distinct products with at least one live or partly live listing. | min 0 |
| `listings.partly_live` | integer | yes | The marketplace has some of its variants live. | min 0 |
| `listings.problem` | integer | yes | Stopped: the marketplace rejected it, the last step failed, a check blocked it, or an open blocking issue sits on its current version. | min 0 |
| `listings.ready_to_approve` | integer | yes | Written and checked, with no open blocking issue: a person approves next. | min 0 |
| `listings.ready_to_publish` | integer | yes | Approved: a person publishes next. | min 0 |
| `listings.total` | integer | yes |  | min 0 |
| `marketplaces` | array of MarketplaceStatus | yes |  | max items 2 |
| `marketplaces[].account` | string (enum) | yes |  | one of: `connected`, `needs_reconnect`, `not_connected` |
| `marketplaces[].enabled` | boolean | yes | Listing on this marketplace is open on this deployment. |  |
| `marketplaces[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `marketplaces[].next_step` | string (enum) | yes | `connect` (no account), `reconnect` (access expired), `fix` (a listing here is stopped), `add_listing` (connected, nothing listed yet), else `none`. | one of: `connect`, `reconnect`, `add_listing`, `fix`, `none` |
| `marketplaces[].publishing_enabled` | boolean | yes |  |  |
| `needs_you` | NeedsYouCounts | yes | The caller's work. `total = blocked + questions + ready_to_approve + ready_to_publish`. Every count is 0 for a role that cannot act on it. |  |
| `needs_you.blocked` | integer | yes | Problem listings that wait on a fix rather than an answer: a listing whose every open blocking issue waits on an open question is counted under `questions`. For a role that edits or rewrites listings. | min 0 |
| `needs_you.blocked_without_issue` | integer | yes | Of `blocked`, listings with no open blocking issue (a failed step or a marketplace rejection): the Inbox has no row for them, the Products list does. | min 0 |
| `needs_you.improve` | integer | yes | Open questions that hold no listing back (answering improves a listing), for a role that answers them. | min 0 |
| `needs_you.own_work` | integer | yes | Listings ready to approve that the caller made or edited: another approver must approve them. Said, never counted in `total`. | min 0 |
| `needs_you.publishing_paused` | integer | yes | Approved listings waiting while publishing to their marketplace is paused, for a role that approves or publishes. Said, never counted in `total`. | min 0 |
| `needs_you.questions` | integer | yes | Open questions an open blocking issue waits on (`TaskOut.blocking`), for a role that answers them. | min 0 |
| `needs_you.ready_to_approve` | integer | yes | Listings ready to approve that the caller may approve: 0 for a role that cannot approve, and without the caller's own work (maker-checker). | min 0 |
| `needs_you.ready_to_publish` | integer | yes | Approved listings the caller can publish now; 0 for a role that cannot publish. An approved listing on a marketplace whose publishing is paused, or whose account is not connected, is not counted. | min 0 |
| `needs_you.total` | integer | yes |  | min 0 |
| `needs_you.waiting_on_account` | integer | yes | Approved listings on a marketplace whose account is not connected or needs reconnecting, for a role that approves or publishes. Said, never counted in `total`. | min 0 |
| `needs_you_items` | array of NeedsYouItem | yes |  | max items 5 |
| `needs_you_items[].action` | string (enum) | yes |  | one of: `fix`, `answer`, `approve`, `publish` |
| `needs_you_items[].at` | string (date-time) | yes |  |  |
| `needs_you_items[].issue` | string | yes | What is wrong, in the seller's words. | max length 500 |
| `needs_you_items[].issue_count` | integer | no | Open blocking issues on the listing (`blocked` only). | min 0; default `0` |
| `needs_you_items[].issue_id` | string (uuid) or null | no |  |  |
| `needs_you_items[].kind` | string (enum) | yes |  | one of: `blocked`, `question`, `approve`, `publish` |
| `needs_you_items[].listing_id` | string (uuid) or null | no |  |  |
| `needs_you_items[].marketplace` | Marketplace (enum) or null | no |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `needs_you_items[].product_id` | string (uuid) or null | no |  |  |
| `needs_you_items[].product_sku` | string or null | no |  |  |
| `needs_you_items[].product_title` | string or null | no |  |  |
| `needs_you_items[].task_id` | string (uuid) or null | no |  |  |
| `products` | integer | yes | Products that are not deleted (styles and standalones). | min 0 |

200 example:

```json
{
  "activity": [
    {
      "at": "2026-10-05T09:31:00Z",
      "kind": "write",
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "marketplace": "amazon",
      "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
      "product_title": "Hand Block Print Kurta Set",
      "state": "completed",
      "text": "Wrote the Amazon listing for Hand Block Print Kurta Set"
    }
  ],
  "as_of": "2026-10-05T09:31:00Z",
  "by_marketplace": [
    {
      "in_progress": 1,
      "listings": 6,
      "live": 2,
      "marketplace": "amazon",
      "partly_live": 0,
      "problem": 1,
      "ready_to_approve": 1,
      "ready_to_publish": 1
    },
    {
      "in_progress": 0,
      "listings": 3,
      "live": 1,
      "marketplace": "flipkart",
      "partly_live": 0,
      "problem": 1,
      "ready_to_approve": 0,
      "ready_to_publish": 0
    }
  ],
  "inbox": {
    "blocking_questions": 1,
    "issues": 2,
    "issues_without_question": 1,
    "open_items": 4,
    "questions": 3
  },
  "listings": {
    "draft": 1,
    "in_progress": 1,
    "inactive": 0,
    "live": 3,
    "live_products": 2,
    "partly_live": 0,
    "problem": 2,
    "ready_to_approve": 1,
    "ready_to_publish": 1,
    "total": 9
  },
  "marketplaces": [
    {
      "account": "connected",
      "enabled": true,
      "marketplace": "amazon",
      "next_step": "fix",
      "publishing_enabled": false
    },
    {
      "account": "not_connected",
      "enabled": false,
      "marketplace": "flipkart",
      "next_step": "connect",
      "publishing_enabled": true
    }
  ],
  "needs_you": {
    "blocked": 1,
    "blocked_without_issue": 0,
    "improve": 2,
    "own_work": 0,
    "publishing_paused": 1,
    "questions": 1,
    "ready_to_approve": 1,
    "ready_to_publish": 0,
    "total": 3,
    "waiting_on_account": 0
  },
  "needs_you_items": [
    {
      "action": "fix",
      "at": "2026-10-05T09:31:00Z",
      "issue": "The title is longer than Amazon allows.",
      "issue_count": 1,
      "issue_id": "0b1c2d3e-0000-4000-8000-000000001001",
      "kind": "blocked",
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "marketplace": "amazon",
      "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
      "product_sku": "KURTA-001",
      "product_title": "Hand Block Print Kurta Set"
    },
    {
      "action": "answer",
      "at": "2026-10-05T09:31:00Z",
      "issue": "What is the fabric?",
      "kind": "question",
      "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
      "product_sku": "KURTA-001",
      "product_title": "Hand Block Print Kurta Set",
      "task_id": "0b1c2d3e-0000-4000-8000-000000001101"
    }
  ],
  "products": 7
}
```

[Back to the summary](#all-operations)

## Inbox

| Operation | Purpose |
|---|---|
| [`GET /api/v1/inbox/groups`](#get-apiv1inboxgroups) | The open Inbox grouped: identical questions and issues across products |
| [`POST /api/v1/inbox/groups/answer`](#post-apiv1inboxgroupsanswer) | Answer one question for many products (never overwrites a value) |

### GET /api/v1/inbox/groups

**The open Inbox grouped: identical questions and issues across products.**

The open Inbox with identical items across the brand's products in one group: a question by its kind, field and allowed answer; an issue by its code, field, marketplace and severity. `view=all` is the Inbox's All view (questions, and the issues no open question stands for), `questions` the Questions list and `issues` the Issues list, so `total_items` (and the sum of the group counts) equals the Home summary's `inbox.open_items`, `inbox.questions` or `inbox.issues`. Blocking groups first, then the biggest, then the newest; at most 300 groups (`more`) and 1,000 members per group (`members_more`). With the switch off, `enabled: false` and no groups. A read past its 5 s budget answers 500 `INTERNAL_ERROR`.

| | |
|---|---|
| Operation id | `inbox_groups_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `InboxGroupsOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `view` | query | string (enum) | no |  | one of: `all`, `questions`, `issues`; default `"all"` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/inbox/groups" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `InboxGroupsOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `as_of` | string (date-time) | yes |  |  |
| `enabled` | boolean | yes | False while the grouped Inbox is switched off: `groups` is empty, use the plain lists. |  |
| `groups` | array of InboxGroupOut | no |  | max items 300 |
| `groups[].answer` | object (free-form) or null | no | The AnswerSpec every question of the group shares (the same allowed values); null for an issue group. |  |
| `groups[].at` | string (date-time) | yes | When the newest item opened. |  |
| `groups[].blocking` | boolean | yes | At least one item holds a listing back (an ERROR). |  |
| `groups[].brand_value_set` | boolean | no | `brand` only: the brand's default for this party (manufacturer, marketer, packer or importer) is set already, so the items were written before it was; check or redraft them to use it. | default `false` |
| `groups[].categories` | array of string | no |  | max items 20 |
| `groups[].count` | integer | yes | The items in the group (every one, past the row cap too): the sum of its members' `items` unless `members_more`. The sum over the groups is `total_items`. | min 1 |
| `groups[].error_code` | ErrorCode (enum) or null | no |  | one of the [error codes](#error-codes) |
| `groups[].field` | string or null | no | The dictionary key a question asks about (`gender`, `manufacturer`, `identifier`), or the field family (`images[]`, `content.bullets[]`). |  |
| `groups[].item_kind` | string (enum) | yes |  | one of: `task`, `issue` |
| `groups[].key` | string | yes | Opaque. Send it back as `group` on `POST /inbox/groups/answer`. | max length 200 |
| `groups[].listings` | integer | yes | The distinct listings the items stand on. | min 0 |
| `groups[].marketplace` | Marketplace (enum) or null | no | Issues only. | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `groups[].members` | array of InboxGroupMemberOut | no | The rows, newest first: one per question, one per listing for an issue group (so an issue group lists `listings` rows). | max items 1000 |
| `groups[].members[].at` | string (date-time) | yes |  |  |
| `groups[].members[].has_value` | boolean | no | The product (or its style) already holds this fact, or for a barcode question already has a barcode or an exemption: an answer for many keeps it as it is. | default `false` |
| `groups[].members[].issue_id` | string (uuid) or null | no | The row's newest issue (the one to open). |  |
| `groups[].members[].issue_ids` | array of string (uuid) | no | Issues only: the row's issues, newest first (at most 50; `items` counts them all). Empty for a question. | max items 50 |
| `groups[].members[].items` | integer | no | The group's items this row stands for: 1 for a question; for issues, every open issue of the group on this listing (two photos failing the same check, or two required photo views missing, are two issues on one row). | min 1; default `1` |
| `groups[].members[].listing_ids` | array of string (uuid) | no | The listings this item stands on: an issue's own listing, or the product's listings that are not archived (a question is shared by both marketplaces). | max items 4 |
| `groups[].members[].product_id` | string (uuid) or null | no |  |  |
| `groups[].members[].sku` | string or null | no |  |  |
| `groups[].members[].task_id` | string (uuid) or null | no |  |  |
| `groups[].members[].title` | string or null | no |  |  |
| `groups[].members_more` | boolean | no | More rows than the 1,000 listed. | default `false` |
| `groups[].products` | integer | yes |  | min 0 |
| `groups[].sample_issue` | IssueOut or null | no | The newest issue, as `GET /issues` lists it. |  |
| `groups[].sample_issue.action_taken` | string or null | no |  |  |
| `groups[].sample_issue.auto_fixable` | boolean | yes |  |  |
| `groups[].sample_issue.cause` | string (enum) or null | no |  | one of: `seller_fact`, `ai_content`, `mapping`, `image`, `marketplace`, `unknown` |
| `groups[].sample_issue.created_at` | string (date-time) | yes |  |  |
| `groups[].sample_issue.error_class` | ErrorClass (enum) | yes |  | one of: `missing_data`, `invalid_value`, `category_mismatch`, `variation_error`, `media_error`, `content_error`, `identifier_error`, `compliance_error`, `account_permission`, `marketplace_technical`, `unknown` |
| `groups[].sample_issue.error_code` | ErrorCode (enum) | yes |  | one of the [error codes](#error-codes) |
| `groups[].sample_issue.field_path` | string | yes |  |  |
| `groups[].sample_issue.first_seen_at` | string (date-time) | yes |  |  |
| `groups[].sample_issue.fix_action` | FixAction (enum) or null | no |  | one of: `remap_value`, `reformat`, `derive_field`, `rebuild_variation` |
| `groups[].sample_issue.human_task_id` | string (uuid) or null | no |  |  |
| `groups[].sample_issue.id` | string (uuid) | yes |  |  |
| `groups[].sample_issue.lane` | string (enum) or null | no |  | one of: `auto_repair`, `auto_content`, `ai_field`, `seller`, `marketplace`, `retry`, `staff` |
| `groups[].sample_issue.last_seen_at` | string (date-time) | yes |  |  |
| `groups[].sample_issue.listing_id` | string (uuid) | yes |  |  |
| `groups[].sample_issue.listing_item_id` | string (uuid) or null | no |  |  |
| `groups[].sample_issue.listing_version_id` | string (uuid) or null | no |  |  |
| `groups[].sample_issue.marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `groups[].sample_issue.marketplace_code` | string or null | no |  |  |
| `groups[].sample_issue.message` | string | yes |  |  |
| `groups[].sample_issue.occurrences` | integer | yes |  |  |
| `groups[].sample_issue.plain_message` | string or null | no |  |  |
| `groups[].sample_issue.product_id` | string (uuid) or null | no | The listing's product, so an inbox row can name its SKU. Set on the list read. |  |
| `groups[].sample_issue.raw_message` | string or null | no |  |  |
| `groups[].sample_issue.recurrence_of_id` | string (uuid) or null | no |  |  |
| `groups[].sample_issue.resolution` | string (enum) or null | no |  | one of: `deterministic_fix`, `ai_correction`, `human_answer`, `human_edit`, `regenerated`, `revalidated_clean`, `marketplace_cleared`, `accepted_warning` |
| `groups[].sample_issue.resolved_at` | string (date-time) or null | no |  |  |
| `groups[].sample_issue.resolved_by_user_id` | string (uuid) or null | no |  |  |
| `groups[].sample_issue.retry_class` | RetryClass (enum) | yes |  | one of: `auto_retry`, `ai_correct`, `user_action`, `system_failure` |
| `groups[].sample_issue.severity` | Severity (enum) | yes |  | one of: `error`, `warning` |
| `groups[].sample_issue.source` | ErrorSource (enum) | yes |  | one of: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `groups[].sample_issue.status` | string (enum) | yes |  | one of: `open`, `auto_fixed`, `resolved`, `dismissed` |
| `groups[].sample_issue.suggestion` | string or null | no |  |  |
| `groups[].sample_issue.updated_at` | string (date-time) | yes |  |  |
| `groups[].sample_issue.value_submitted` | string or null | no |  |  |
| `groups[].sample_task` | TaskOut or null | no | The newest question, as `GET /tasks` lists it. |  |
| `groups[].sample_task.answered_at` | string (date-time) or null | no |  |  |
| `groups[].sample_task.answered_by_user_id` | string (uuid) or null | no |  |  |
| `groups[].sample_task.applied_at` | string (date-time) or null | no |  |  |
| `groups[].sample_task.blocking` | boolean | no | An open listing ERROR waits on this answer, so the question blocks that listing (a photo question can too). Set on the list read; false once closed. | default `false` |
| `groups[].sample_task.cancelled_reason` | string or null | no |  |  |
| `groups[].sample_task.colourway_id` | string (uuid) or null | no |  |  |
| `groups[].sample_task.created_at` | string (date-time) | yes |  |  |
| `groups[].sample_task.expected_answer` | object (free-form) | yes |  |  |
| `groups[].sample_task.id` | string (uuid) | yes |  |  |
| `groups[].sample_task.image_id` | string (uuid) or null | no |  |  |
| `groups[].sample_task.kind` | string (enum) | yes |  | one of: `missing_fact`, `conflicting_facts`, `unverified_declaration`, `approval_or_evidence`, `permission_decision`, `reconnect_account`, `image_replacement`, `marketplace_error_review`, `category_review` |
| `groups[].sample_task.marketplace_account_id` | string (uuid) or null | no |  |  |
| `groups[].sample_task.product_id` | string (uuid) or null | no |  |  |
| `groups[].sample_task.question` | string | yes |  |  |
| `groups[].sample_task.reason` | string | yes |  |  |
| `groups[].sample_task.resolution` | string (enum) or null | no | SI9: how an account task (marketplace_error_review, permission_decision) was closed; null for every other task. | one of: `done`, `dismissed` |
| `groups[].sample_task.resume_batch_id` | string (uuid) or null | no |  |  |
| `groups[].sample_task.resume_from` | string (enum) | yes |  | one of: `generate`, `validate`, `publish` |
| `groups[].sample_task.status` | string (enum) | yes |  | one of: `open`, `answered`, `applied`, `cancelled` |
| `groups[].sample_task.suggestions` | array of any JSON value | yes |  |  |
| `groups[].sample_task.target_path` | string or null | no |  |  |
| `groups[].sample_task.updated_at` | string (date-time) | yes |  |  |
| `groups[].scope` | string (enum) | yes | What one answer may do: `brand` (set the brand manufacturer, marketer, packer or importer once with `PATCH /brand-profile`), `product_fact` (one value for every product without one), `exemption` (mark the products without a barcode as GTIN exempt), `per_item` (each item needs its own fix). | one of: `brand`, `product_fact`, `exemption`, `per_item` |
| `groups[].task_kind` | string (enum) or null | no |  | one of: `missing_fact`, `conflicting_facts`, `unverified_declaration`, `approval_or_evidence`, `permission_decision`, `reconnect_account`, `image_replacement`, `marketplace_error_review`, `category_review` |
| `more` | boolean | no | More groups than the 300 listed. | default `false` |
| `total_items` | integer | yes | Every item of the view, past the group cap too. It equals the summary's `inbox.open_items` (all), `inbox.questions` or `inbox.issues`. | min 0 |
| `view` | string (enum) | yes |  | one of: `all`, `questions`, `issues` |

200 example:

```json
{
  "as_of": "2026-10-05T09:31:00Z",
  "enabled": true,
  "groups": [
    {
      "answer": {
        "kind": "text",
        "max_length": 256
      },
      "at": "2026-10-05T09:30:00Z",
      "blocking": true,
      "brand_value_set": false,
      "categories": [
        "kurta_sets"
      ],
      "count": 34,
      "field": "manufacturer",
      "item_kind": "task",
      "key": "t|missing_fact|facts.manufacturer|cae91fb30742",
      "listings": 68,
      "members": [
        {
          "at": "2026-10-05T09:30:00Z",
          "has_value": false,
          "listing_ids": [
            "0b1c2d3e-0000-4000-8000-000000000201"
          ],
          "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
          "sku": "KTEST-001",
          "task_id": "0b1c2d3e-0000-4000-8000-000000001101",
          "title": "Hand Block Print Kurta Set"
        }
      ],
      "members_more": false,
      "products": 34,
      "sample_task": {
        "blocking": true,
        "created_at": "2026-10-05T09:30:00Z",
        "expected_answer": {
          "kind": "text",
          "max_length": 256
        },
        "id": "0b1c2d3e-0000-4000-8000-000000001101",
        "kind": "missing_fact",
        "product_id": "0b1c2d3e-0000-4000-8000-000000000101",
        "question": "Add the manufacturer. Set it once for the brand in Settings > Compliance, or on this product.",
        "reason": "Amazon needs the manufacturer's name and address for this product.",
        "resume_from": "generate",
        "status": "open",
        "suggestions": [],
        "target_path": "facts.manufacturer",
        "updated_at": "2026-10-05T09:30:00Z"
      },
      "scope": "brand",
      "task_kind": "missing_fact"
    },
    {
      "answer": {
        "allowed_values": [
          "women",
          "men",
          "unisex"
        ],
        "kind": "enum"
      },
      "at": "2026-10-05T09:30:00Z",
      "blocking": true,
      "brand_value_set": false,
      "categories": [
        "kurta_sets"
      ],
      "count": 12,
      "field": "gender",
      "item_kind": "task",
      "key": "t|missing_fact|facts.gender|503f4d45ede0",
      "listings": 24,
      "members": [
        {
          "at": "2026-10-05T09:30:00Z",
          "has_value": false,
          "listing_ids": [
            "0b1c2d3e-0000-4000-8000-000000000201"
          ],
          "product_id": "0b1c2d3e-0000-4000-8000-000000000102",
          "sku": "KTEST-002",
          "task_id": "0b1c2d3e-0000-4000-8000-000000001102",
          "title": "Cotton Straight Kurta"
        },
        {
          "at": "2026-10-05T09:30:00Z",
          "has_value": true,
          "listing_ids": [],
          "product_id": "0b1c2d3e-0000-4000-8000-000000000103",
          "sku": "KTEST-003",
          "task_id": "0b1c2d3e-0000-4000-8000-000000001103",
          "title": "Printed A-Line Kurta"
        }
      ],
      "members_more": false,
      "products": 12,
      "sample_task": {
        "blocking": true,
        "created_at": "2026-10-05T09:30:00Z",
        "expected_answer": {
          "allowed_values": [
            "women",
            "men",
            "unisex"
          ],
          "kind": "enum"
        },
        "id": "0b1c2d3e-0000-4000-8000-000000001102",
        "kind": "missing_fact",
        "product_id": "0b1c2d3e-0000-4000-8000-000000000102",
        "question": "Add the gender on the product.",
        "reason": "Amazon needs the gender for this category.",
        "resume_from": "generate",
        "status": "open",
        "suggestions": [],
        "target_path": "facts.gender",
        "updated_at": "2026-10-05T09:30:00Z"
      },
      "scope": "product_fact",
      "task_kind": "missing_fact"
    }
  ],
  "more": false,
  "total_items": 46,
  "view": "all"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/inbox/groups/answer

**Answer one question for many products (never overwrites a value).**

One answer for up to 100 questions of one group (`group` is the group's `key`). A product that already holds a value is skipped (`has_value`), never overwritten; each value is checked against that question's own allowed values (`not_allowed`); each answered product gets the same fact and audit rows as a single answer, with the caller as the actor. A `product_fact` group takes the value; an `exemption` group takes `true` and marks the products without a barcode as GTIN exempt (a barcode is never touched). Any other group, or a task of another group, is 422; when every product refuses the value, 422 at `value`. `listings` names the affected listings and which can be redrafted now (`POST /listings/{listing_id}/regenerate`); nothing is regenerated here. 501 while `INBOX_GROUPS_ENABLED` is off.

| | |
|---|---|
| Operation id | `inbox_groups_answer` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `InboxGroupAnswerOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `InboxGroupAnswerIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `group` | string | yes |  | min length 1; max length 200 |
| `task_ids` | array of string (uuid) | yes |  | min items 1; max items 100 |
| `value` | boolean or integer or number or string | yes |  |  |

Example (built from the schema; values are placeholders):

```json
{
  "group": "string",
  "task_ids": [
    "00000000-0000-4000-8000-000000000000"
  ],
  "value": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/inbox/groups/answer" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"group":"string","task_ids":["00000000-0000-4000-8000-000000000000"],"value":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `InboxGroupAnswerOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `applied` | array of AppliedOut | yes |  |  |
| `applied[].product_id` | string (uuid) | yes |  |  |
| `applied[].task_id` | string (uuid) | yes |  |  |
| `listings` | array of AffectedListingOut | yes | The listings (not archived) of the products answered. A listing uses the answer only once it is written again. |  |
| `listings[].listing_id` | string (uuid) | yes |  |  |
| `listings[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `listings[].open_questions` | integer or null | no | `other_questions_open` only: how many other live seller questions stand on the listing; null otherwise. | min 1 |
| `listings[].product_id` | string (uuid) | yes |  |  |
| `listings[].redraft` | boolean | yes | It can be written again now with `POST /listings/{listing_id}/regenerate` and these `sections` with `for_answers: true`: only when nothing blocks it and `sections` is not empty (`redraft_blocked` says why not). |  |
| `listings[].redraft_blocked` | string (enum) or null | no | Why not now: `not_written` (never generated: generate it instead), `nothing_to_redraft` (the answered fact feeds no unlocked section), `busy` (being written or published now), `paused`, or `other_questions_open` (other seller questions, `open_questions` of them, still stand on the listing: redraft once every answer is in). Null when `redraft` is true. | one of: `busy`, `paused`, `other_questions_open`, `nothing_to_redraft`, `not_written` |
| `listings[].sections` | array of string (enum) | no | The sections the answered fact feeds, in card order, less the ones every path of which the seller locked; empty when the fact reaches no section. | max items 5 |
| `listings[].status` | string | yes |  | max length 40 |
| `skipped` | array of SkippedOut | yes |  |  |
| `skipped[].product_id` | string (uuid) or null | no |  |  |
| `skipped[].reason` | string (enum) | yes | `has_value`: the product already holds a value (kept); `closed`: the question is no longer open; `not_allowed`: the value is not one this product's category accepts; `wrong_level`: the fact belongs on another level of the product (its style or its sizes); `gone`: no such question in this brand. | one of: `has_value`, `closed`, `not_allowed`, `wrong_level`, `gone` |
| `skipped[].task_id` | string (uuid) | yes |  |  |

200 example:

```json
{
  "applied": [
    {
      "product_id": "0b1c2d3e-0000-4000-8000-000000000102",
      "task_id": "0b1c2d3e-0000-4000-8000-000000001102"
    }
  ],
  "listings": [
    {
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "marketplace": "amazon",
      "product_id": "0b1c2d3e-0000-4000-8000-000000000102",
      "redraft": true,
      "sections": [
        "bullets",
        "description",
        "keywords",
        "attributes"
      ],
      "status": "blocked"
    },
    {
      "listing_id": "0b1c2d3e-0000-4000-8000-000000001201",
      "marketplace": "flipkart",
      "open_questions": 2,
      "product_id": "0b1c2d3e-0000-4000-8000-000000000102",
      "redraft": false,
      "redraft_blocked": "other_questions_open",
      "sections": [
        "bullets",
        "description",
        "keywords",
        "attributes"
      ],
      "status": "needs_review"
    }
  ],
  "skipped": [
    {
      "product_id": "0b1c2d3e-0000-4000-8000-000000000103",
      "reason": "has_value",
      "task_id": "0b1c2d3e-0000-4000-8000-000000001103"
    }
  ]
}
```

[Back to the summary](#all-operations)

## Invites

| Operation | Purpose |
|---|---|
| [`GET /api/v1/invites`](#get-apiv1invites) | List the tenant's invites, newest first |
| [`POST /api/v1/invites`](#post-apiv1invites) | Invite a teammate: a copied link for 7 days (a new invite for the email replaces the old one) |
| [`POST /api/v1/invites/accept`](#post-apiv1invitesaccept) | Accept an invite with a new account (a password, or the matching Google identity) |
| [`POST /api/v1/invites/join`](#post-apiv1invitesjoin) | Join the inviting brand with the signed-in account whose email matches |
| [`POST /api/v1/invites/lookup`](#post-apiv1inviteslookup) | What an invite link is for: the brand, the role and whether the email has an account |
| [`POST /api/v1/invites/{invite_id}/revoke`](#post-apiv1invitesinvite_idrevoke) | Revoke an invite (idempotent; an accepted invite is 409) |

### GET /api/v1/invites

**List the tenant's invites, newest first.**

The tenant's invites, newest first; never a token or its hash.

| | |
|---|---|
| Operation id | `invites_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `team:manage`: owner, admin |
| Idempotent | yes (read-only) |
| Success | 200 `InvitePage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |
| `status` | query | string (enum) or null | no | Only this status. | one of: `pending`, `accepted`, `revoked`, `expired` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/invites" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `InvitePage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of InviteOut | yes |  |  |
| `data[].accepted_at` | string (date-time) or null | no |  |  |
| `data[].created_at` | string (date-time) | yes |  |  |
| `data[].email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `data[].expires_at` | string (date-time) | yes |  |  |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].invited_by_user_id` | string (uuid) or null | no |  |  |
| `data[].revoked_at` | string (date-time) or null | no |  |  |
| `data[].role` | string (enum) | yes |  | one of: `owner`, `admin`, `operator`, `reviewer` |
| `data[].status` | string (enum) | yes | Derived: `accepted`, `revoked`, `expired` (past `expires_at`), else `pending`. | one of: `pending`, `accepted`, `revoked`, `expired` |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "created_at": "2026-10-05T09:30:00Z",
      "email": "meera@fabrica.example",
      "expires_at": "2026-10-12T09:30:00Z",
      "id": "0b1c2d3e-0000-4000-8000-000000001601",
      "invited_by_user_id": "0b1c2d3e-0000-4000-8000-000000000002",
      "role": "reviewer",
      "status": "pending"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### POST /api/v1/invites

**Invite a teammate: a copied link for 7 days (a new invite for the email replaces the old one).**

Invite a teammate by email and role. The answer holds `invite_url` once: copy it to the person (it works once, for 7 days). Only an owner invites an owner (403). The email of a member here, active or not, is 422 at `email`, and so is a 51st pending invite. A new invite for an email with an open one revokes the old link. Needs a recent step-up under `MFA_ENFORCEMENT=all`.

| | |
|---|---|
| Operation id | `invites_create` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `team:manage`: owner, admin |
| Idempotent | no |
| Success | 201 `InviteCreated` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `InviteCreate`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `role` | string (enum) | yes |  | one of: `owner`, `admin`, `operator`, `reviewer` |

Example (built from the schema; values are placeholders):

```json
{
  "email": "user@example.com",
  "role": "owner"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/invites" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"email":"user@example.com","role":"owner"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 201 | Success. | `InviteCreated` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED`, `MFA_STEP_UP_REQUIRED`, `MFA_ENROLLMENT_REQUIRED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**201 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `invite` | InviteOut | yes |  |  |
| `invite.accepted_at` | string (date-time) or null | no |  |  |
| `invite.created_at` | string (date-time) | yes |  |  |
| `invite.email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `invite.expires_at` | string (date-time) | yes |  |  |
| `invite.id` | string (uuid) | yes |  |  |
| `invite.invited_by_user_id` | string (uuid) or null | no |  |  |
| `invite.revoked_at` | string (date-time) or null | no |  |  |
| `invite.role` | string (enum) | yes |  | one of: `owner`, `admin`, `operator`, `reviewer` |
| `invite.status` | string (enum) | yes | Derived: `accepted`, `revoked`, `expired` (past `expires_at`), else `pending`. | one of: `pending`, `accepted`, `revoked`, `expired` |
| `invite_url` | string | yes | `<dashboard>/invite#token=<token>`, shown once: copy it to the person. It works once, for 7 days; a new invite for the same email replaces it. |  |

201 example:

```json
{
  "invite": {
    "created_at": "2026-10-05T09:30:00Z",
    "email": "meera@fabrica.example",
    "expires_at": "2026-10-12T09:30:00Z",
    "id": "0b1c2d3e-0000-4000-8000-000000001601",
    "invited_by_user_id": "0b1c2d3e-0000-4000-8000-000000000002",
    "role": "reviewer",
    "status": "pending"
  },
  "invite_url": "https://kuinn.in/invite#token=TTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTTT"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/invites/accept

**Accept an invite with a new account (a password, or the matching Google identity).**

Create the invited account and join the brand: a password (12+ characters, an upper-case and a lower-case letter, a digit and a symbol, not the name or the email's first part: 422 with each broken rule) or the matching Google identity. An email whose account can sign in is 409: sign in, then open the link. An account that cannot sign in yet (a pending sign-up, or no active brand) joins with its own password: a wrong one is 401 and counts toward the lockout. The person then signs in as usual.

| | |
|---|---|
| Operation id | `invites_accept` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no |
| Success | 200 `InviteAccepted` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `InviteAccept`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `display_name` | string or null | no |  | min length 1; max length 120 |
| `google` | GoogleProof or null | no | The `needs_details` handle of `auth_google_complete`, and the browser's binding. |  |
| `google.binding` | string (password) | yes | The browser's binding secret (43 base64url characters) whose sha256 was sent to `/auth/google/start` as `b`. | min length 43; max length 43; write-only (never returned) |
| `google.handle` | string (password) | yes | An opaque single-use handle. | min length 1; max length 128; write-only (never returned) |
| `password` | string (password) or null | no | 12+ characters with an upper-case letter, a lower-case letter, a digit and a symbol; not the name or the first part of the email; none of the last 10. | min length 1; max length 1024; write-only (never returned) |
| `token` | string | yes | The `token` from the link's `#token=` fragment (43 base64url characters). Never log it or send it to analytics. | pattern `^[A-Za-z0-9_-]{43}$` |

Example (built from the schema; values are placeholders):

```json
{
  "display_name": "string",
  "google": {
    "binding": "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    "handle": "string"
  },
  "password": "<PASSWORD>",
  "token": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/invites/accept" \
  -H "Content-Type: application/json" \
  -d '{"display_name":"string","google":{"binding":"xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx","handle":"string"},"password":"<PASSWORD>","token":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `InviteAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED`, `OAUTH_STATE_INVALID` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `tenant_name` | string | yes |  |  |

200 example:

```json
{
  "email": "meera@fabrica.example",
  "tenant_name": "Fabrica"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/invites/join

**Join the inviting brand with the signed-in account whose email matches.**

Join the inviting brand with the signed-in account, when the invite names its email (anything else is the generic 404). Already a member there, active or not: 409. Then call `auth_switch_tenant` with the answered `tenant_id`.

| | |
|---|---|
| Operation id | `invites_join` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | no |
| Success | 200 `InviteJoined` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `InviteTokenIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `token` | string | yes | The `token` from the link's `#token=` fragment (43 base64url characters). Never log it or send it to analytics. | pattern `^[A-Za-z0-9_-]{43}$` |

Example (built from the schema; values are placeholders):

```json
{
  "token": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/invites/join" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"token":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `InviteJoined` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `role` | string (enum) | yes |  | one of: `owner`, `admin`, `operator`, `reviewer` |
| `tenant_id` | string (uuid) | yes |  |  |

200 example:

```json
{
  "role": "reviewer",
  "tenant_id": "0b1c2d3e-0000-4000-8000-000000000001"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/invites/lookup

**What an invite link is for: the brand, the role and whether the email has an account.**

What an invite link is for: the brand, the role, the invited email and its account (`existing`: it can sign in, so sign in, then `invites_join`; `own_password`: it cannot sign in yet, such as a pending sign-up, so `invites_accept` with that account's current password; `new`: `invites_accept` with a new password or Google). Every refusal (unknown, used, revoked or expired link, a brand that is not active, an inviter who lost the role) is the same 404.

| | |
|---|---|
| Operation id | `invites_lookup` |
| Auth | none |
| Permission (roles that hold it) | none (public) |
| Idempotent | no |
| Success | 200 `InvitePreview` |

#### Parameters

None.

#### Request body

Content type `application/json`, required. Schema: `InviteTokenIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `token` | string | yes | The `token` from the link's `#token=` fragment (43 base64url characters). Never log it or send it to analytics. | pattern `^[A-Za-z0-9_-]{43}$` |

Example (built from the schema; values are placeholders):

```json
{
  "token": "string"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/invites/lookup" \
  -H "Content-Type: application/json" \
  -d '{"token":"string"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `InvitePreview` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `account` | string (enum) | yes | `existing`: the email has a Kuinn account that can sign in, so sign in and call `invites_join`. `own_password`: the email has an account that cannot sign in yet (a pending or rejected sign-up, or removed from every brand), so accept with `invites_accept` and that account's current password (no confirm or name fields; a wrong one is 401 and counts toward the lockout). `new`: no account for the email, so accept with `invites_accept` and a new password or Google. | one of: `new`, `existing`, `own_password` |
| `email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `expires_at` | string (date-time) | yes |  |  |
| `role` | string (enum) | yes |  | one of: `owner`, `admin`, `operator`, `reviewer` |
| `tenant_name` | string | yes |  |  |

200 example:

```json
{
  "account": "new",
  "email": "meera@fabrica.example",
  "expires_at": "2026-10-12T09:30:00Z",
  "role": "reviewer",
  "tenant_name": "Fabrica"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/invites/{invite_id}/revoke

**Revoke an invite (idempotent; an accepted invite is 409).**

Revoke a pending or expired invite; revoking it again answers the same row. An accepted invite is 409; an owner invite is revoked only by an owner (403); another tenant's is 404.

| | |
|---|---|
| Operation id | `invites_revoke` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `team:manage`: owner, admin |
| Idempotent | no |
| Success | 200 `InviteOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `invite_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/invites/<invite_id>/revoke" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `InviteOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `accepted_at` | string (date-time) or null | no |  |  |
| `created_at` | string (date-time) | yes |  |  |
| `email` | string | yes |  | min length 3; max length 320; pattern `^[^@\s]+@[^@\s]+$` |
| `expires_at` | string (date-time) | yes |  |  |
| `id` | string (uuid) | yes |  |  |
| `invited_by_user_id` | string (uuid) or null | no |  |  |
| `revoked_at` | string (date-time) or null | no |  |  |
| `role` | string (enum) | yes |  | one of: `owner`, `admin`, `operator`, `reviewer` |
| `status` | string (enum) | yes | Derived: `accepted`, `revoked`, `expired` (past `expires_at`), else `pending`. | one of: `pending`, `accepted`, `revoked`, `expired` |

200 example:

```json
{
  "created_at": "2026-10-05T09:30:00Z",
  "email": "meera@fabrica.example",
  "expires_at": "2026-10-12T09:30:00Z",
  "id": "0b1c2d3e-0000-4000-8000-000000001601",
  "invited_by_user_id": "0b1c2d3e-0000-4000-8000-000000000002",
  "revoked_at": "2026-10-05T09:31:00Z",
  "role": "reviewer",
  "status": "revoked"
}
```

[Back to the summary](#all-operations)

## Keywords

| Operation | Purpose |
|---|---|
| [`GET /api/v1/keywords/listings/{listing_id}`](#get-apiv1keywordslistingslisting_id) | The listing's latest keyword clusters, their coverage and whether they are stale |
| [`POST /api/v1/keywords/listings/{listing_id}/apply`](#post-apiv1keywordslistingslisting_idapply) | Add chosen keywords to the listing's search terms (a new version that another member approves) |

### GET /api/v1/keywords/listings/{listing_id}

**The listing's latest keyword clusters, their coverage and whether they are stale.**

The listing's latest keyword clusters and their coverage map, `stale` once the listing changed after the scan that found them; `keyword_set` is null before the first scan with keywords. Terms are labelled with their source and carry no search volumes.

| | |
|---|---|
| Operation id | `keywords_listing_get` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `KeywordsOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/keywords/listings/<listing_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `KeywordsOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `keyword_set` | KeywordSetOut or null | no |  |  |
| `keyword_set.clusters` | array of KeywordCluster | yes |  | max items 5 |
| `keyword_set.clusters[].kind` | string (enum) | yes |  | one of: `primary`, `material`, `fit`, `style`, `wrong_intent` |
| `keyword_set.clusters[].terms` | array of KeywordIntelTerm | no |  | max items 30 |
| `keyword_set.clusters[].terms[].covered` | boolean | no |  | default `false` |
| `keyword_set.clusters[].terms[].fetched_at` | string (date-time) or null | no |  |  |
| `keyword_set.clusters[].terms[].placements` | array of string (enum) | no |  | max items 4 |
| `keyword_set.clusters[].terms[].provider` | string or null | no |  | min length 1; max length 200 |
| `keyword_set.clusters[].terms[].relevance` | string (enum) | yes |  | one of: `high`, `medium`, `low`, `wrong` |
| `keyword_set.clusters[].terms[].source` | string (enum) | yes |  | one of: `facts`, `category_seed`, `keyword_writer`, `seller_terms`, `external_demand` |
| `keyword_set.clusters[].terms[].term` | string | yes |  |  |
| `keyword_set.clusters[].terms[].trend` | number or string or null | no |  |  |
| `keyword_set.clusters[].terms[].volume` | integer or null | no |  | min 0 |
| `keyword_set.coverage` | array of ClusterCoverage | yes |  | max items 5 |
| `keyword_set.coverage[].covered_in` | array of string (enum) | no |  | max items 4 |
| `keyword_set.coverage[].kind` | string (enum) | yes |  | one of: `primary`, `material`, `fit`, `style`, `wrong_intent` |
| `keyword_set.created_at` | string (date-time) | yes |  |  |
| `keyword_set.engine_version` | string | yes |  | max length 120 |
| `keyword_set.id` | string (uuid) | yes |  |  |
| `keyword_set.scan_id` | string (uuid) | yes |  |  |
| `keyword_set.stale` | boolean | yes |  |  |
| `listing_id` | string (uuid) | yes |  |  |

200 example:

```json
{
  "keyword_set": {
    "clusters": [
      {
        "kind": "primary",
        "terms": [
          {
            "covered": true,
            "placements": [
              "title"
            ],
            "relevance": "high",
            "source": "facts",
            "term": "linen shirt"
          },
          {
            "covered": false,
            "placements": [],
            "relevance": "medium",
            "source": "keyword_writer",
            "term": "summer shirt"
          }
        ]
      },
      {
        "kind": "wrong_intent",
        "terms": [
          {
            "covered": false,
            "placements": [],
            "relevance": "wrong",
            "source": "category_seed",
            "term": "linen fabric roll"
          }
        ]
      }
    ],
    "coverage": [
      {
        "covered_in": [
          "title"
        ],
        "kind": "primary"
      }
    ],
    "created_at": "2026-12-09T09:00:00Z",
    "engine_version": "health-1.0",
    "id": "0b1c2d3e-0000-4000-8000-0000000000c2",
    "scan_id": "0b1c2d3e-0000-4000-8000-0000000000c3",
    "stale": false
  },
  "listing_id": "0b1c2d3e-0000-4000-8000-0000000000c1"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/keywords/listings/{listing_id}/apply

**Add chosen keywords to the listing's search terms (a new version that another member approves).**

Add chosen terms of the listing's latest keyword set to its backend search terms, as a seller edit: one new version that another member approves. A term that is not in the set, low or wrong, already there or past 50 terms is skipped with its reason. Nothing added: no new version, `version_id` is the current one.

| | |
|---|---|
| Operation id | `keywords_listing_apply` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:edit`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `KeywordApplyOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `KeywordApplyIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `based_on_version_id` | string (uuid) | yes |  |  |
| `keyword_set_id` | string (uuid) | yes |  |  |
| `terms` | array of string | yes |  | min items 1; max items 20 |

Example (built from the schema; values are placeholders):

```json
{
  "based_on_version_id": "00000000-0000-4000-8000-000000000000",
  "keyword_set_id": "00000000-0000-4000-8000-000000000000",
  "terms": [
    "string"
  ]
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/keywords/listings/<listing_id>/apply" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"based_on_version_id":"00000000-0000-4000-8000-000000000000","keyword_set_id":"00000000-0000-4000-8000-000000000000","terms":["string"]}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `KeywordApplyOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `STALE_VERSION`, `LISTING_BUSY`, `LISTING_PAUSED`, `LISTING_ARCHIVED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `added` | array of string | no |  | max items 20 |
| `listing_id` | string (uuid) | yes |  |  |
| `skipped` | array of KeywordSkipOut | no |  | max items 20 |
| `skipped[].reason` | string (enum) | yes |  | one of: `not_in_set`, `low_relevance`, `competitor_brand`, `already_present`, `cap` |
| `skipped[].term` | string | yes |  | max length 100 |
| `version_id` | string (uuid) | yes |  |  |

200 example:

```json
{
  "added": [
    "summer shirt"
  ],
  "listing_id": "0b1c2d3e-0000-4000-8000-0000000000c1",
  "skipped": [
    {
      "reason": "already_present",
      "term": "linen shirt"
    },
    {
      "reason": "low_relevance",
      "term": "linen fabric roll"
    }
  ],
  "version_id": "0b1c2d3e-0000-4000-8000-0000000000c4"
}
```

[Back to the summary](#all-operations)

## Listing_health

| Operation | Purpose |
|---|---|
| [`POST /api/v1/listing-health/catalog-imports`](#post-apiv1listing-healthcatalog-imports) | Read the account's existing Amazon listings into Listing Health |
| [`GET /api/v1/listing-health/fixes`](#get-apiv1listing-healthfixes) | Fixes, newest first |
| [`POST /api/v1/listing-health/fixes`](#post-apiv1listing-healthfixes) | Fix many scans at once (a human approves each) |
| [`GET /api/v1/listing-health/fixes/{fix_id}`](#get-apiv1listing-healthfixesfix_id) | One fix and its before, after and verify scores |
| [`GET /api/v1/listing-health/fixes/{fix_id}/history`](#get-apiv1listing-healthfixesfix_idhistory) | One fix's history, oldest first |
| [`GET /api/v1/listing-health/listings/{listing_id}/fix-history`](#get-apiv1listing-healthlistingslisting_idfix-history) | A listing's fix history, oldest first |
| [`POST /api/v1/listing-health/listings/{listing_id}/refresh-snapshot`](#post-apiv1listing-healthlistingslisting_idrefresh-snapshot) | Staff: read a published listing again from the marketplace now |
| [`GET /api/v1/listing-health/scans`](#get-apiv1listing-healthscans) | Scan history, newest first |
| [`POST /api/v1/listing-health/scans`](#post-apiv1listing-healthscans) | Scan one listing or a selection |
| [`GET /api/v1/listing-health/scans/{scan_id}`](#get-apiv1listing-healthscansscan_id) | One scan and its health report |
| [`POST /api/v1/listing-health/scans/{scan_id}/fix`](#post-apiv1listing-healthscansscan_idfix) | Fix a scan's issues (a human approves) |
| [`GET /api/v1/listing-health/snapshots`](#get-apiv1listing-healthsnapshots) | Live and imported marketplace listings |
| [`POST /api/v1/listing-health/snapshots/{snapshot_id}/adopt`](#post-apiv1listing-healthsnapshotssnapshot_idadopt) | Bring a marketplace listing into Kuinn |

### POST /api/v1/listing-health/catalog-imports

**Read the account's existing Amazon listings into Listing Health.**

Read the account's existing Amazon listings into Listing Health: one job lists the seller's catalog and stores the latest read of each listing (a snapshot), including the listings Kuinn did not create. Nothing is changed on Amazon. 202 names the job (an import already queued or running for the account is returned). Poll `GET /jobs/{job_id}`.

| | |
|---|---|
| Operation id | `listing_health_catalog_imports_create` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `JobAccepted` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `CatalogImportIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `marketplace_account_id` | string (uuid) | yes |  |  |

Example (built from the schema; values are placeholders):

```json
{
  "marketplace_account_id": "00000000-0000-4000-8000-000000000000"
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/listing-health/catalog-imports" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"marketplace_account_id":"00000000-0000-4000-8000-000000000000"}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `JobAccepted` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `AUTH_EXPIRED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `estimated_duration_seconds` | integer | no |  | min 0; default `30` |
| `job_id` | string (uuid) | yes |  |  |
| `listing_id` | string (uuid) or null | no |  |  |
| `poll_url` | string | yes |  | min length 1 |
| `status` | JobState (enum) | no |  | one of: `queued`, `running`, `succeeded`, `partial`, `failed`, `cancelled`, `dead_letter`; default `"queued"` |
| `waiting_for_slot` | boolean | no | True while a `queued` generation waits for a free slot: its brand already has the most generations on the queue (GENERATION_LIVE_JOBS_PER_TENANT). It starts on its own, oldest first, as the brand's earlier ones finish; nothing to retry. | default `false` |

202 example:

```json
{
  "estimated_duration_seconds": 30,
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "poll_url": "/api/v1/jobs/0b1c2d3e-0000-4000-8000-000000000301",
  "status": "queued",
  "waiting_for_slot": false
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listing-health/fixes

**Fixes, newest first.**

Fixes, newest first, of one listing (`listing_id`) and in one state (`state`) when given (v2-5).

| | |
|---|---|
| Operation id | `listing_health_fixes_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `HealthFixPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |
| `listing_id` | query | string (uuid) or null | no |  |  |
| `state` | query | string (enum) or null | no |  | one of: `proposed`, `validated`, `approved`, `rejected`, `published`, `verified_live`, `verify_failed` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listing-health/fixes" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `HealthFixPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of HealthFixOut | yes |  |  |
| `data[].after_scan_id` | string (uuid) or null | no |  |  |
| `data[].after_score` | number or string or null | no |  |  |
| `data[].after_version_id` | string (uuid) or null | no |  |  |
| `data[].approved_at` | string (date-time) or null | no |  |  |
| `data[].before_scan_id` | string (uuid) | yes |  |  |
| `data[].before_score` | number or string or null | no |  |  |
| `data[].before_version_id` | string (uuid) | yes |  |  |
| `data[].changed_paths` | array of string | no |  |  |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].job_id` | string (uuid) or null | no |  |  |
| `data[].listing_id` | string (uuid) | yes |  |  |
| `data[].proposed_at` | string (date-time) | yes |  |  |
| `data[].published_at` | string (date-time) or null | no |  |  |
| `data[].state` | string (enum) | yes |  | one of: `proposed`, `validated`, `approved`, `rejected`, `published`, `verified_live`, `verify_failed` |
| `data[].verified_at` | string (date-time) or null | no |  |  |
| `data[].verify_failed_reason` | string (enum) or null | no | Set only when `state` is `verify_failed`: `not_live` when the marketplace did not show the fix in its window (an Inbox warning is open for it); `superseded` when a later edit was approved and published over it (not a marketplace failure). | one of: `not_live`, `superseded` |
| `data[].verify_scan_id` | string (uuid) or null | no |  |  |
| `data[].verify_score` | number or string or null | no |  |  |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "before_scan_id": "0b1c2d3e-0000-4000-8000-000000001801",
      "before_score": "78.8",
      "before_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
      "changed_paths": [
        "content.title"
      ],
      "id": "0b1c2d3e-0000-4000-8000-000000001802",
      "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "proposed_at": "2026-10-05T09:30:00Z",
      "state": "proposed"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### POST /api/v1/listing-health/fixes

**Fix many scans at once (a human approves each).**

Fix the issues of many scans at once (v2-5, "Fix selected"). Each item is one fix request with the single fix's rules, answered in request order with its fix and job, or with the code that refused it (`NOT_FOUND`, `LISTING_NOT_IN_KUINN`, `STALE_VERSION`, `LISTING_BUSY`, ...); a later scan of a listing an earlier item already took (a fix or questions) is `LISTING_BUSY`; a refused item takes nothing. Every drafted version waits for a person's approval before anything is published (an owner of a self-approve brand may approve their own).

| | |
|---|---|
| Operation id | `listing_health_fixes_create` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:regenerate`: owner, operator, reviewer |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `HealthFixBatchOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `HealthFixBatchIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `items` | array of HealthFixBatchItem | yes |  | min items 1; max items 1000 |
| `items[].issue_keys` | array of string or null | no |  | min items 1; max items 50 |
| `items[].scan_id` | string (uuid) | yes |  |  |

Example (built from the schema; values are placeholders):

```json
{
  "items": [
    {
      "issue_keys": [
        "string"
      ],
      "scan_id": "00000000-0000-4000-8000-000000000000"
    }
  ]
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/listing-health/fixes" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"items":[{"issue_keys":["string"],"scan_id":"00000000-0000-4000-8000-000000000000"}]}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `HealthFixBatchOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `NOT_IMPLEMENTED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED`, `BATCH_TOO_LARGE` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED`, `BUDGET_EXCEEDED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| 503 | The marketplace is unavailable; try again. | `ErrorEnvelope` |  | `AI_CREDIT_EXHAUSTED`, `AI_PROVIDER_KEY_INVALID` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of HealthFixBatchItemOut | yes |  |  |
| `data[].error_code` | ErrorCode (enum) or null | no |  | one of the [error codes](#error-codes) |
| `data[].fix_id` | string (uuid) or null | no |  |  |
| `data[].job_id` | string (uuid) or null | no |  |  |
| `data[].scan_id` | string (uuid) | yes |  |  |

202 example:

```json
{
  "data": [
    {
      "fix_id": "0b1c2d3e-0000-4000-8000-000000001802",
      "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
      "scan_id": "0b1c2d3e-0000-4000-8000-000000001801"
    },
    {
      "error_code": "LISTING_BUSY",
      "scan_id": "0b1c2d3e-0000-4000-8000-000000001803"
    }
  ]
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listing-health/fixes/{fix_id}

**One fix and its before, after and verify scores.**

One fix: its state (`proposed`, `approved`, `rejected`, `published`, `verified_live` or `verify_failed`), its versions, and its before, after and verify scores (v2-5).

| | |
|---|---|
| Operation id | `listing_health_fixes_get` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `HealthFixOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `fix_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listing-health/fixes/<fix_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `HealthFixOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `after_scan_id` | string (uuid) or null | no |  |  |
| `after_score` | number or string or null | no |  |  |
| `after_version_id` | string (uuid) or null | no |  |  |
| `approved_at` | string (date-time) or null | no |  |  |
| `before_scan_id` | string (uuid) | yes |  |  |
| `before_score` | number or string or null | no |  |  |
| `before_version_id` | string (uuid) | yes |  |  |
| `changed_paths` | array of string | no |  |  |
| `id` | string (uuid) | yes |  |  |
| `job_id` | string (uuid) or null | no |  |  |
| `listing_id` | string (uuid) | yes |  |  |
| `proposed_at` | string (date-time) | yes |  |  |
| `published_at` | string (date-time) or null | no |  |  |
| `state` | string (enum) | yes |  | one of: `proposed`, `validated`, `approved`, `rejected`, `published`, `verified_live`, `verify_failed` |
| `verified_at` | string (date-time) or null | no |  |  |
| `verify_failed_reason` | string (enum) or null | no | Set only when `state` is `verify_failed`: `not_live` when the marketplace did not show the fix in its window (an Inbox warning is open for it); `superseded` when a later edit was approved and published over it (not a marketplace failure). | one of: `not_live`, `superseded` |
| `verify_scan_id` | string (uuid) or null | no |  |  |
| `verify_score` | number or string or null | no |  |  |

200 example:

```json
{
  "before_scan_id": "0b1c2d3e-0000-4000-8000-000000001801",
  "before_score": "78.8",
  "before_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
  "changed_paths": [
    "content.title"
  ],
  "id": "0b1c2d3e-0000-4000-8000-000000001802",
  "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "proposed_at": "2026-10-05T09:30:00Z",
  "state": "proposed"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listing-health/fixes/{fix_id}/history

**One fix's history, oldest first.**

One fix's history, oldest first: every state move, the request, each safety-check round (its four checks and why one failed), seller edits and rejection feedback.

| | |
|---|---|
| Operation id | `listing_health_fix_history` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `HealthFixHistoryOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `fix_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listing-health/fixes/<fix_id>/history" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `HealthFixHistoryOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `events` | array of HealthFixEventOut | no |  |  |
| `events[].actor_user_id` | string (uuid) or null | no |  |  |
| `events[].changed_paths` | array of string | no |  |  |
| `events[].checks` | array of HealthFixCheckOut | no |  |  |
| `events[].checks[].check` | string (enum) | yes |  | one of: `deterministic`, `marketplace`, `rescore`, `regression` |
| `events[].checks[].outcome` | string (enum) | yes |  | one of: `passed`, `failed`, `not_validated`, `unavailable`, `not_run` |
| `events[].checks[].reasons` | array of string | no |  |  |
| `events[].cost_usd` | number or string | no |  | default `"0"` |
| `events[].created_at` | string (date-time) | yes |  |  |
| `events[].fix_id` | string (uuid) | yes |  |  |
| `events[].from_state` | string (enum) or null | no |  | one of: `proposed`, `validated`, `approved`, `rejected`, `published`, `verified_live`, `verify_failed` |
| `events[].id` | string (uuid) | yes |  |  |
| `events[].issue_keys` | array of string | no |  |  |
| `events[].job_run_id` | string (uuid) or null | no |  |  |
| `events[].kind` | string (enum) | yes |  | one of: `state`, `request`, `validation`, `seller_edit`, `feedback` |
| `events[].listing_id` | string (uuid) | yes |  |  |
| `events[].note` | string or null | no |  |  |
| `events[].passed` | boolean or null | no |  |  |
| `events[].prior_approved_version_id` | string (uuid) or null | no |  |  |
| `events[].prior_status` | string or null | no |  |  |
| `events[].prior_status_reason` | string or null | no |  |  |
| `events[].reason_code` | string or null | no |  |  |
| `events[].round` | integer or null | no |  |  |
| `events[].seq` | integer | yes |  |  |
| `events[].target_fields` | array of string | no |  |  |
| `events[].to_state` | string (enum) or null | no |  | one of: `proposed`, `validated`, `approved`, `rejected`, `published`, `verified_live`, `verify_failed` |
| `events[].version_id` | string (uuid) or null | no |  |  |
| `fix_id` | string (uuid) or null | no |  |  |
| `listing_id` | string (uuid) | yes |  |  |
| `truncated` | boolean | no |  | default `false` |

200 example:

```json
{
  "events": [
    {
      "actor_user_id": "0b1c2d3e-0000-4000-8000-000000000002",
      "changed_paths": [],
      "checks": [],
      "cost_usd": "0",
      "created_at": "2026-10-05T09:30:00Z",
      "fix_id": "0b1c2d3e-0000-4000-8000-000000001802",
      "id": "0b1c2d3e-0000-4000-8000-000000001911",
      "issue_keys": [],
      "job_run_id": "0b1c2d3e-0000-4000-8000-000000000301",
      "kind": "state",
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "seq": 1,
      "target_fields": [],
      "to_state": "proposed"
    },
    {
      "actor_user_id": "0b1c2d3e-0000-4000-8000-000000000002",
      "changed_paths": [],
      "checks": [],
      "cost_usd": "0",
      "created_at": "2026-10-05T09:30:00Z",
      "fix_id": "0b1c2d3e-0000-4000-8000-000000001802",
      "id": "0b1c2d3e-0000-4000-8000-000000001912",
      "issue_keys": [
        "t03:title_missing_fit"
      ],
      "job_run_id": "0b1c2d3e-0000-4000-8000-000000000301",
      "kind": "request",
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "prior_approved_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
      "prior_status": "published",
      "seq": 2,
      "target_fields": [
        "content.title"
      ]
    },
    {
      "changed_paths": [],
      "checks": [
        {
          "check": "deterministic",
          "outcome": "passed",
          "reasons": []
        },
        {
          "check": "marketplace",
          "outcome": "not_validated",
          "reasons": [
            "This marketplace has no validation dry run; the version is not marketplace-validated."
          ]
        },
        {
          "check": "rescore",
          "outcome": "failed",
          "reasons": [
            "t03:title_missing_fit: the fix did not resolve or improve the issue."
          ]
        },
        {
          "check": "regression",
          "outcome": "not_run",
          "reasons": []
        }
      ],
      "cost_usd": "0.0021",
      "created_at": "2026-10-05T09:30:00Z",
      "fix_id": "0b1c2d3e-0000-4000-8000-000000001802",
      "id": "0b1c2d3e-0000-4000-8000-000000001913",
      "issue_keys": [],
      "job_run_id": "0b1c2d3e-0000-4000-8000-000000000301",
      "kind": "validation",
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "passed": false,
      "round": 1,
      "seq": 3,
      "target_fields": []
    }
  ],
  "fix_id": "0b1c2d3e-0000-4000-8000-000000001802",
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "truncated": false
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listing-health/listings/{listing_id}/fix-history

**A listing's fix history, oldest first.**

Every fix event of one listing, oldest first (the newest 500).

| | |
|---|---|
| Operation id | `listing_health_listing_fix_history` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `HealthFixHistoryOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listing-health/listings/<listing_id>/fix-history" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `HealthFixHistoryOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `events` | array of HealthFixEventOut | no |  |  |
| `events[].actor_user_id` | string (uuid) or null | no |  |  |
| `events[].changed_paths` | array of string | no |  |  |
| `events[].checks` | array of HealthFixCheckOut | no |  |  |
| `events[].checks[].check` | string (enum) | yes |  | one of: `deterministic`, `marketplace`, `rescore`, `regression` |
| `events[].checks[].outcome` | string (enum) | yes |  | one of: `passed`, `failed`, `not_validated`, `unavailable`, `not_run` |
| `events[].checks[].reasons` | array of string | no |  |  |
| `events[].cost_usd` | number or string | no |  | default `"0"` |
| `events[].created_at` | string (date-time) | yes |  |  |
| `events[].fix_id` | string (uuid) | yes |  |  |
| `events[].from_state` | string (enum) or null | no |  | one of: `proposed`, `validated`, `approved`, `rejected`, `published`, `verified_live`, `verify_failed` |
| `events[].id` | string (uuid) | yes |  |  |
| `events[].issue_keys` | array of string | no |  |  |
| `events[].job_run_id` | string (uuid) or null | no |  |  |
| `events[].kind` | string (enum) | yes |  | one of: `state`, `request`, `validation`, `seller_edit`, `feedback` |
| `events[].listing_id` | string (uuid) | yes |  |  |
| `events[].note` | string or null | no |  |  |
| `events[].passed` | boolean or null | no |  |  |
| `events[].prior_approved_version_id` | string (uuid) or null | no |  |  |
| `events[].prior_status` | string or null | no |  |  |
| `events[].prior_status_reason` | string or null | no |  |  |
| `events[].reason_code` | string or null | no |  |  |
| `events[].round` | integer or null | no |  |  |
| `events[].seq` | integer | yes |  |  |
| `events[].target_fields` | array of string | no |  |  |
| `events[].to_state` | string (enum) or null | no |  | one of: `proposed`, `validated`, `approved`, `rejected`, `published`, `verified_live`, `verify_failed` |
| `events[].version_id` | string (uuid) or null | no |  |  |
| `fix_id` | string (uuid) or null | no |  |  |
| `listing_id` | string (uuid) | yes |  |  |
| `truncated` | boolean | no |  | default `false` |

200 example:

```json
{
  "events": [
    {
      "actor_user_id": "0b1c2d3e-0000-4000-8000-000000000002",
      "changed_paths": [],
      "checks": [],
      "cost_usd": "0",
      "created_at": "2026-10-05T09:30:00Z",
      "fix_id": "0b1c2d3e-0000-4000-8000-000000001802",
      "id": "0b1c2d3e-0000-4000-8000-000000001911",
      "issue_keys": [],
      "job_run_id": "0b1c2d3e-0000-4000-8000-000000000301",
      "kind": "state",
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "seq": 1,
      "target_fields": [],
      "to_state": "proposed"
    },
    {
      "actor_user_id": "0b1c2d3e-0000-4000-8000-000000000002",
      "changed_paths": [],
      "checks": [],
      "cost_usd": "0",
      "created_at": "2026-10-05T09:30:00Z",
      "fix_id": "0b1c2d3e-0000-4000-8000-000000001802",
      "id": "0b1c2d3e-0000-4000-8000-000000001912",
      "issue_keys": [
        "t03:title_missing_fit"
      ],
      "job_run_id": "0b1c2d3e-0000-4000-8000-000000000301",
      "kind": "request",
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "prior_approved_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
      "prior_status": "published",
      "seq": 2,
      "target_fields": [
        "content.title"
      ]
    },
    {
      "changed_paths": [],
      "checks": [
        {
          "check": "deterministic",
          "outcome": "passed",
          "reasons": []
        },
        {
          "check": "marketplace",
          "outcome": "not_validated",
          "reasons": [
            "This marketplace has no validation dry run; the version is not marketplace-validated."
          ]
        },
        {
          "check": "rescore",
          "outcome": "failed",
          "reasons": [
            "t03:title_missing_fit: the fix did not resolve or improve the issue."
          ]
        },
        {
          "check": "regression",
          "outcome": "not_run",
          "reasons": []
        }
      ],
      "cost_usd": "0.0021",
      "created_at": "2026-10-05T09:30:00Z",
      "fix_id": "0b1c2d3e-0000-4000-8000-000000001802",
      "id": "0b1c2d3e-0000-4000-8000-000000001913",
      "issue_keys": [],
      "job_run_id": "0b1c2d3e-0000-4000-8000-000000000301",
      "kind": "validation",
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "passed": false,
      "round": 1,
      "seq": 3,
      "target_fields": []
    }
  ],
  "fix_id": "0b1c2d3e-0000-4000-8000-000000001802",
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "truncated": false
}
```

[Back to the summary](#all-operations)

### POST /api/v1/listing-health/listings/{listing_id}/refresh-snapshot

**Staff: read a published listing again from the marketplace now.**

Staff: read a published listing again from the marketplace now. Queues one manual scan of its latest snapshot; the scan reads the live listing first and stores what it read when it changed. 202 names the scan (one already queued or running is returned, not queued again). Poll `GET /listing-health/scans/{scan_id}`.

| | |
|---|---|
| Operation id | `listing_health_listings_refresh_snapshot` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `platform:admin`: platform admins only (`users.is_platform_admin`), any role |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `HealthScanSummaryOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/listing-health/listings/<listing_id>/refresh-snapshot" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `HealthScanSummaryOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `INVALID_STATUS_TRANSITION` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED`, `BUDGET_EXCEEDED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| 503 | The marketplace is unavailable; try again. | `ErrorEnvelope` |  | `AI_CREDIT_EXHAUSTED`, `AI_PROVIDER_KEY_INVALID` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `band` | string (enum) or null | no | The report's `overall` band: the worse of Content Quality and compliance, or `insufficient_data` when the scan had too little data to rate. | one of: `healthy`, `needs_work`, `at_risk`, `critical`, `insufficient_data` |
| `checks_version` | integer or null | no |  | min 1 |
| `confidence` | string (enum) or null | no |  | one of: `high`, `medium`, `low` |
| `coverage` | number or string or null | no |  |  |
| `created_at` | string (date-time) | yes |  |  |
| `engine_version` | string or null | no |  | max length 120 |
| `finished_at` | string (date-time) or null | no |  |  |
| `hard_gates` | array of string | no |  |  |
| `id` | string (uuid) | yes |  |  |
| `listing_id` | string (uuid) or null | no |  |  |
| `listing_version_id` | string (uuid) or null | no |  |  |
| `reason` | string (enum) | yes |  | one of: `creation_gate`, `manual`, `bulk`, `monitor`, `fix_verify` |
| `score` | number or string or null | no | The report's Content Quality score (T S A K only). |  |
| `snapshot_id` | string (uuid) or null | no |  |  |
| `status` | string (enum) | yes |  | one of: `queued`, `running`, `succeeded`, `unavailable`, `failed` |

202 example:

```json
{
  "created_at": "2026-10-05T09:30:00Z",
  "hard_gates": [],
  "id": "0b1c2d3e-0000-4000-8000-000000001801",
  "listing_id": "7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
  "listing_version_id": "9c8b7a6d-5e4f-4321-8fed-cba987654321",
  "reason": "manual",
  "status": "queued"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listing-health/scans

**Scan history, newest first.**

Finished scans, newest first; `listing_id` also lists the scans of its snapshots. A scan still queued or running is read with `GET /listing-health/scans/{scan_id}`.

| | |
|---|---|
| Operation id | `listing_health_scans_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `HealthScanPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |
| `listing_id` | query | string (uuid) or null | no |  |  |
| `snapshot_id` | query | string (uuid) or null | no |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listing-health/scans" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `HealthScanPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of HealthScanSummaryOut | yes |  |  |
| `data[].band` | string (enum) or null | no | The report's `overall` band: the worse of Content Quality and compliance, or `insufficient_data` when the scan had too little data to rate. | one of: `healthy`, `needs_work`, `at_risk`, `critical`, `insufficient_data` |
| `data[].checks_version` | integer or null | no |  | min 1 |
| `data[].confidence` | string (enum) or null | no |  | one of: `high`, `medium`, `low` |
| `data[].coverage` | number or string or null | no |  |  |
| `data[].created_at` | string (date-time) | yes |  |  |
| `data[].engine_version` | string or null | no |  | max length 120 |
| `data[].finished_at` | string (date-time) or null | no |  |  |
| `data[].hard_gates` | array of string | no |  |  |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].listing_id` | string (uuid) or null | no |  |  |
| `data[].listing_version_id` | string (uuid) or null | no |  |  |
| `data[].reason` | string (enum) | yes |  | one of: `creation_gate`, `manual`, `bulk`, `monitor`, `fix_verify` |
| `data[].score` | number or string or null | no | The report's Content Quality score (T S A K only). |  |
| `data[].snapshot_id` | string (uuid) or null | no |  |  |
| `data[].status` | string (enum) | yes |  | one of: `queued`, `running`, `succeeded`, `unavailable`, `failed` |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "band": "needs_work",
      "checks_version": 1,
      "confidence": "high",
      "coverage": "1.0",
      "created_at": "2026-01-01T00:00:00Z",
      "engine_version": "health-1.0",
      "finished_at": "2026-01-01T00:00:00Z",
      "hard_gates": [],
      "id": "0b1c2d3e-0000-4000-8000-000000001801",
      "listing_id": "7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
      "listing_version_id": "9c8b7a6d-5e4f-4321-8fed-cba987654321",
      "reason": "manual",
      "score": "72.5",
      "status": "succeeded"
    },
    {
      "band": "insufficient_data",
      "checks_version": 1,
      "confidence": "low",
      "coverage": "0.1",
      "created_at": "2026-01-01T00:00:00Z",
      "engine_version": "health-1.0",
      "finished_at": "2026-01-01T00:00:00Z",
      "hard_gates": [],
      "id": "0b1c2d3e-0000-4000-8000-000000001804",
      "listing_id": "7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
      "listing_version_id": "9c8b7a6d-5e4f-4321-8fed-cba987654321",
      "reason": "manual",
      "status": "succeeded"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### POST /api/v1/listing-health/scans

**Scan one listing or a selection.**

Scan one listing or a selection (up to 200). A Kuinn listing is scanned as its latest marketplace snapshot when it has one, else as its current draft. 202 names one scan per target, in request order (`queued`; a scan already queued or running for a target is returned, not queued again). Poll `GET /listing-health/scans/{scan_id}`.

| | |
|---|---|
| Operation id | `listing_health_scans_create` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `HealthScanBatchOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, required. Schema: `HealthScanCreateIn`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `targets` | array of HealthScanTarget | yes |  | min items 1; max items 1000 |
| `targets[].listing_id` | string (uuid) or null | no |  |  |
| `targets[].snapshot_id` | string (uuid) or null | no |  |  |

Example (built from the schema; values are placeholders):

```json
{
  "targets": [
    {
      "listing_id": "00000000-0000-4000-8000-000000000000",
      "snapshot_id": "00000000-0000-4000-8000-000000000000"
    }
  ]
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/listing-health/scans" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"targets":[{"listing_id":"00000000-0000-4000-8000-000000000000","snapshot_id":"00000000-0000-4000-8000-000000000000"}]}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `HealthScanBatchOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED`, `BATCH_TOO_LARGE` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED`, `BUDGET_EXCEEDED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| 503 | The marketplace is unavailable; try again. | `ErrorEnvelope` |  | `AI_CREDIT_EXHAUSTED`, `AI_PROVIDER_KEY_INVALID` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of HealthScanSummaryOut | yes |  |  |
| `data[].band` | string (enum) or null | no | The report's `overall` band: the worse of Content Quality and compliance, or `insufficient_data` when the scan had too little data to rate. | one of: `healthy`, `needs_work`, `at_risk`, `critical`, `insufficient_data` |
| `data[].checks_version` | integer or null | no |  | min 1 |
| `data[].confidence` | string (enum) or null | no |  | one of: `high`, `medium`, `low` |
| `data[].coverage` | number or string or null | no |  |  |
| `data[].created_at` | string (date-time) | yes |  |  |
| `data[].engine_version` | string or null | no |  | max length 120 |
| `data[].finished_at` | string (date-time) or null | no |  |  |
| `data[].hard_gates` | array of string | no |  |  |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].listing_id` | string (uuid) or null | no |  |  |
| `data[].listing_version_id` | string (uuid) or null | no |  |  |
| `data[].reason` | string (enum) | yes |  | one of: `creation_gate`, `manual`, `bulk`, `monitor`, `fix_verify` |
| `data[].score` | number or string or null | no | The report's Content Quality score (T S A K only). |  |
| `data[].snapshot_id` | string (uuid) or null | no |  |  |
| `data[].status` | string (enum) | yes |  | one of: `queued`, `running`, `succeeded`, `unavailable`, `failed` |

202 example:

```json
{
  "data": [
    {
      "created_at": "2026-10-05T09:30:00Z",
      "hard_gates": [],
      "id": "0b1c2d3e-0000-4000-8000-000000001801",
      "listing_id": "7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
      "listing_version_id": "9c8b7a6d-5e4f-4321-8fed-cba987654321",
      "reason": "manual",
      "status": "queued"
    }
  ]
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listing-health/scans/{scan_id}

**One scan and its health report.**

One scan and, once `succeeded`, its health report (`agent_runs` left out).

| | |
|---|---|
| Operation id | `listing_health_scans_get` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `HealthScanOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `scan_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listing-health/scans/<scan_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `HealthScanOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `band` | string (enum) or null | no | The report's `overall` band: the worse of Content Quality and compliance, or `insufficient_data` when the scan had too little data to rate. | one of: `healthy`, `needs_work`, `at_risk`, `critical`, `insufficient_data` |
| `checks_version` | integer or null | no |  | min 1 |
| `confidence` | string (enum) or null | no |  | one of: `high`, `medium`, `low` |
| `coverage` | number or string or null | no |  |  |
| `created_at` | string (date-time) | yes |  |  |
| `engine_version` | string or null | no |  | max length 120 |
| `error_code` | ErrorCode (enum) or null | no |  | one of the [error codes](#error-codes) |
| `finished_at` | string (date-time) or null | no |  |  |
| `hard_gates` | array of string | no |  |  |
| `id` | string (uuid) | yes |  |  |
| `listing_id` | string (uuid) or null | no |  |  |
| `listing_version_id` | string (uuid) or null | no |  |  |
| `reason` | string (enum) | yes |  | one of: `creation_gate`, `manual`, `bulk`, `monitor`, `fix_verify` |
| `report` | HealthReportOut or null | no | The stored report as the API shows it: without `agent_runs` (cost and model records stay with the staff views). |  |
| `report.checks_version` | integer | yes |  | min 1 |
| `report.compliance_status` | ComplianceStatus | yes | Compliance & Status, its own section (DOC:147): a score over C01-C05 and a state, `blocked` exactly when a C hard gate fails. Named apart from the V1 listing's `compliance_status` string only by where it sits (`HealthReport.compliance_status`). |  |
| `report.compliance_status.checks` | array of string | no |  | max items 60 |
| `report.compliance_status.coverage` | number or string | yes |  |  |
| `report.compliance_status.score` | number or string or null | no |  |  |
| `report.compliance_status.state` | string (enum) | yes |  | one of: `clear`, `issues`, `blocked`, `unknown` |
| `report.content_quality` | ContentQuality | yes | The Content Quality score over T S A K (DOC:146); compliance never moves it (DOC:483). `band` is `critical` exactly when a T S A K hard gate fails, else it follows the score. |  |
| `report.content_quality.band` | string (enum) | yes |  | one of: `healthy`, `needs_work`, `at_risk`, `critical` |
| `report.content_quality.confidence` | string (enum) | yes |  | one of: `high`, `medium`, `low` |
| `report.content_quality.confidence_reasons` | array of string | no |  | max items 10 |
| `report.content_quality.coverage` | number or string | yes |  |  |
| `report.content_quality.coverage_notes` | array of CoverageNote | no |  | max items 60 |
| `report.content_quality.coverage_notes[].check` | string | yes |  | pattern `^[TSAKC][0-9]{2}$` |
| `report.content_quality.coverage_notes[].reason` | string (enum) | yes |  | one of: `no_data`, `stale`, `not_supported`, `not_applicable` |
| `report.content_quality.coverage_notes[].text` | string | yes |  | min length 1; max length 200 |
| `report.content_quality.score` | number or string or null | no |  |  |
| `report.data_as_of` | string (date-time) or null | no |  |  |
| `report.dimensions` | array of DimensionResult | no |  | max items 6 |
| `report.dimensions[].checks` | array of CheckResult | no |  | max items 60 |
| `report.dimensions[].checks[].evidence` | array of EvidenceItem | no |  | max items 20 |
| `report.dimensions[].checks[].evidence[].fetched_at` | string (date-time) or null | no |  |  |
| `report.dimensions[].checks[].evidence[].field_path` | string or null | no |  |  |
| `report.dimensions[].checks[].evidence[].finding_key` | string or null | no |  | min length 1; max length 120; pattern `^[a-z0-9_.:-]+$` |
| `report.dimensions[].checks[].evidence[].penalised` | boolean | no |  | default `true` |
| `report.dimensions[].checks[].evidence[].source_type` | string (enum) | yes |  | one of: `marketplace_observed`, `kuinn_draft`, `seller_entered`, `kuinn_inferred`, `unavailable` |
| `report.dimensions[].checks[].evidence[].text` | string | yes |  | min length 1; max length 500 |
| `report.dimensions[].checks[].id` | string | yes |  | pattern `^[TSAKC][0-9]{2}$` |
| `report.dimensions[].checks[].result` | string (enum) | yes |  | one of: `score`, `not_applicable`, `no_data` |
| `report.dimensions[].checks[].score` | integer or null | no |  | min 0; max 100 |
| `report.dimensions[].checks[].source` | string (enum) | yes |  | one of: `code`, `judge`, `code_judge` |
| `report.dimensions[].checks[].status` | string (enum) or null | no |  | one of: `pass`, `warn`, `fail` |
| `report.dimensions[].coverage` | number or string | yes |  |  |
| `report.dimensions[].dimension` | string (enum) | yes |  | one of: `T`, `S`, `A`, `K`, `C` |
| `report.dimensions[].score` | number or string or null | no |  |  |
| `report.dimensions[].weight` | number or string | yes |  |  |
| `report.engine_version` | string | yes |  | min length 1; max length 120 |
| `report.hard_gates` | array of string | no |  | max items 60 |
| `report.issues` | array of HealthIssue | no |  | max items 100 |
| `report.issues[].approval_required` | const true | no |  | default `true` |
| `report.issues[].check_ids` | array of string | yes |  | min items 1; max items 20 |
| `report.issues[].confidence` | number or string | yes |  |  |
| `report.issues[].effort` | integer | yes |  | min 1; max 3 |
| `report.issues[].fix` | ProposedFix or null | no | A suggested change to one field (TL:132); a human approves it and the rules re-validate it. |  |
| `report.issues[].fix.suggested_value` | string or null | no |  | max length 2000 |
| `report.issues[].fix.target` | string | yes |  |  |
| `report.issues[].fix.validation_required` | boolean | no |  | default `true` |
| `report.issues[].impact` | number or string | yes |  |  |
| `report.issues[].issue_key` | string | yes |  | min length 1; max length 120; pattern `^[a-z0-9_.:-]+$` |
| `report.issues[].label` | string (enum) | yes |  | one of: `confirmed_violation`, `suspected_policy`, `content_quality`, `technical`, `unknown` |
| `report.issues[].priority` | number or string | yes |  |  |
| `report.issues[].recommendation` | string | yes |  | min length 1; max length 1000 |
| `report.issues[].root_cause` | string (enum) or null | no |  | one of: `keyword_mapping_incomplete`, `facts_incomplete`, `wrong_fact`, `required_attribute_missing`, `wrong_product_type` |
| `report.issues[].severity` | string (enum) | yes |  | one of: `critical`, `high`, `medium`, `low` |
| `report.listing_ref` | HealthListingRef | yes | Which listing a scan read (TL:122): a Kuinn draft version or a marketplace snapshot. |  |
| `report.listing_ref.category` | string or null | no |  | pattern `^[a-z0-9_]{2,64}$` |
| `report.listing_ref.fetched_at` | string (date-time) or null | no |  |  |
| `report.listing_ref.listing_id` | string (uuid) or null | no |  |  |
| `report.listing_ref.listing_version_id` | string (uuid) or null | no |  |  |
| `report.listing_ref.marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `report.listing_ref.snapshot_id` | string (uuid) or null | no |  |  |
| `report.listing_ref.source` | string (enum) | yes |  | one of: `kuinn_draft`, `live_snapshot`, `imported` |
| `report.model_versions` | map of string to string | no |  | max keys 40 |
| `report.not_measured` | array of string | no |  | max items 60 |
| `report.overall` | string (enum) | yes |  | one of: `healthy`, `needs_work`, `at_risk`, `critical`, `insufficient_data` |
| `report.schema_version` | string | no |  | default `"3.0.0"` |
| `score` | number or string or null | no | The report's Content Quality score (T S A K only). |  |
| `snapshot_id` | string (uuid) or null | no |  |  |
| `status` | string (enum) | yes |  | one of: `queued`, `running`, `succeeded`, `unavailable`, `failed` |

200 example:

```json
{
  "band": "needs_work",
  "checks_version": 1,
  "confidence": "high",
  "coverage": "1.0",
  "created_at": "2026-01-01T00:00:00Z",
  "engine_version": "health-1.0",
  "finished_at": "2026-01-01T00:00:00Z",
  "hard_gates": [],
  "id": "0b1c2d3e-0000-4000-8000-000000001801",
  "listing_id": "7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
  "listing_version_id": "9c8b7a6d-5e4f-4321-8fed-cba987654321",
  "reason": "manual",
  "report": {
    "checks_version": 1,
    "compliance_status": {
      "checks": [
        "C01",
        "C02",
        "C03",
        "C04",
        "C05"
      ],
      "coverage": "1.0",
      "score": "100.0",
      "state": "clear"
    },
    "content_quality": {
      "band": "needs_work",
      "confidence": "high",
      "confidence_reasons": [],
      "coverage": "1.0",
      "coverage_notes": [],
      "score": "72.5"
    },
    "dimensions": [
      {
        "checks": [
          {
            "evidence": [
              {
                "penalised": true,
                "source_type": "kuinn_inferred",
                "text": "The title names a kurta set for women"
              }
            ],
            "id": "T01",
            "result": "score",
            "score": 85,
            "source": "judge",
            "status": "pass"
          },
          {
            "evidence": [
              {
                "field_path": "content.title",
                "penalised": true,
                "source_type": "kuinn_draft",
                "text": "Facts say fit_type=Straight; the title omits it"
              }
            ],
            "id": "T03",
            "result": "score",
            "score": 40,
            "source": "code",
            "status": "fail"
          },
          {
            "evidence": [
              {
                "field_path": "content.title",
                "penalised": true,
                "source_type": "kuinn_draft",
                "text": "Every title claim is backed by a fact"
              }
            ],
            "id": "T06",
            "result": "score",
            "score": 100,
            "source": "code",
            "status": "pass"
          },
          {
            "evidence": [
              {
                "field_path": "content.title",
                "penalised": true,
                "source_type": "kuinn_draft",
                "text": "Title is 70 characters, inside the soft target"
              }
            ],
            "id": "T07",
            "result": "score",
            "score": 100,
            "source": "code",
            "status": "pass"
          }
        ],
        "coverage": "1.0",
        "dimension": "T",
        "score": "77.5",
        "weight": "20"
      },
      {
        "checks": [
          {
            "evidence": [
              {
                "penalised": true,
                "source_type": "kuinn_inferred",
                "text": "The description says what it is but not who it is for"
              }
            ],
            "id": "S01",
            "result": "score",
            "score": 70,
            "source": "judge",
            "status": "warn"
          }
        ],
        "coverage": "1.0",
        "dimension": "S",
        "score": "70.0",
        "weight": "20"
      },
      {
        "checks": [
          {
            "evidence": [
              {
                "field_path": "attributes",
                "penalised": true,
                "source_type": "kuinn_draft",
                "text": "Every required attribute is filled"
              }
            ],
            "id": "A01",
            "result": "score",
            "score": 100,
            "source": "code",
            "status": "pass"
          },
          {
            "evidence": [
              {
                "field_path": "attributes.material",
                "penalised": true,
                "source_type": "kuinn_draft",
                "text": "Material 'cotton blend' is not an allowed value"
              }
            ],
            "id": "A03",
            "result": "score",
            "score": 55,
            "source": "code",
            "status": "warn"
          },
          {
            "evidence": [
              {
                "penalised": true,
                "source_type": "kuinn_draft",
                "text": "GTIN exemption is on file"
              }
            ],
            "id": "A08",
            "result": "score",
            "score": 100,
            "source": "code",
            "status": "pass"
          }
        ],
        "coverage": "1.0",
        "dimension": "A",
        "score": "85.0",
        "weight": "20"
      },
      {
        "checks": [
          {
            "evidence": [
              {
                "field_path": "content.bullets",
                "penalised": true,
                "source_type": "kuinn_draft",
                "text": "The main keyword is in the title but in no bullet"
              }
            ],
            "id": "K01",
            "result": "score",
            "score": 60,
            "source": "code",
            "status": "warn"
          },
          {
            "evidence": [
              {
                "field_path": "keywords.hidden_terms",
                "penalised": true,
                "source_type": "kuinn_draft",
                "text": "Backend terms add three new words"
              }
            ],
            "id": "K06",
            "result": "score",
            "score": 80,
            "source": "code",
            "status": "pass"
          }
        ],
        "coverage": "1.0",
        "dimension": "K",
        "score": "65.0",
        "weight": "40"
      },
      {
        "checks": [
          {
            "evidence": [
              {
                "penalised": true,
                "source_type": "kuinn_draft",
                "text": "Not checked on a draft"
              }
            ],
            "id": "C01",
            "result": "not_applicable",
            "source": "code"
          },
          {
            "evidence": [
              {
                "penalised": true,
                "source_type": "kuinn_draft",
                "text": "Not checked on a draft"
              }
            ],
            "id": "C02",
            "result": "not_applicable",
            "source": "code"
          },
          {
            "evidence": [
              {
                "penalised": true,
                "source_type": "kuinn_draft",
                "text": "No rule is broken"
              }
            ],
            "id": "C03",
            "result": "score",
            "score": 100,
            "source": "code",
            "status": "pass"
          },
          {
            "evidence": [
              {
                "penalised": true,
                "source_type": "kuinn_draft",
                "text": "Not checked on a draft"
              }
            ],
            "id": "C04",
            "result": "not_applicable",
            "source": "code"
          },
          {
            "evidence": [
              {
                "penalised": true,
                "source_type": "kuinn_draft",
                "text": "The draft passes the stored product type schema"
              }
            ],
            "id": "C05",
            "result": "score",
            "score": 100,
            "source": "code",
            "status": "pass"
          }
        ],
        "coverage": "1.0",
        "dimension": "C",
        "score": "100.0",
        "weight": "100"
      }
    ],
    "engine_version": "health-1.0",
    "hard_gates": [],
    "issues": [
      {
        "approval_required": true,
        "check_ids": [
          "T03"
        ],
        "confidence": "1.0",
        "effort": 1,
        "fix": {
          "suggested_value": "Fabrica Organic Cotton Straight Fit Kurta Set for Women | Indigo",
          "target": "content.title",
          "validation_required": true
        },
        "impact": "0.6",
        "issue_key": "t03:title_missing_fit",
        "label": "content_quality",
        "priority": "0.6",
        "recommendation": "Include the straight fit in the title",
        "root_cause": "facts_incomplete",
        "severity": "medium"
      },
      {
        "approval_required": true,
        "check_ids": [
          "A03"
        ],
        "confidence": "1.0",
        "effort": 1,
        "fix": {
          "suggested_value": "Cotton",
          "target": "attributes.material",
          "validation_required": true
        },
        "impact": "0.5",
        "issue_key": "a03:material_value",
        "label": "technical",
        "priority": "0.5",
        "recommendation": "Use an allowed material value such as Cotton",
        "root_cause": "wrong_fact",
        "severity": "medium"
      },
      {
        "approval_required": true,
        "check_ids": [
          "K01"
        ],
        "confidence": "1.0",
        "effort": 2,
        "impact": "0.4",
        "issue_key": "k01:main_keyword_bullets",
        "label": "content_quality",
        "priority": "0.2",
        "recommendation": "Use the main keyword in the first bullet",
        "root_cause": "keyword_mapping_incomplete",
        "severity": "low"
      }
    ],
    "listing_ref": {
      "category": "ethnic_wear_kurta_sets",
      "listing_id": "7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d",
      "listing_version_id": "9c8b7a6d-5e4f-4321-8fed-cba987654321",
      "marketplace": "amazon",
      "source": "kuinn_draft"
    },
    "model_versions": {
      "judge": "stub",
      "prompt": "health/stub"
    },
    "not_measured": [
      "images (V3)",
      "sales and traffic",
      "commercial signals"
    ],
    "overall": "needs_work",
    "schema_version": "3.0.0"
  },
  "score": "72.5",
  "status": "succeeded"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/listing-health/scans/{scan_id}/fix

**Fix a scan's issues (a human approves).**

Fix a scan's issues (v2-5). Kuinn rewrites only the fields the chosen issues name (no body: every critical, high and medium issue) into a new version that waits for a person's approval before anything is published (an owner of a self-approve brand may approve their own); an issue only the seller can answer becomes a question. 202 names the fix (`proposed`; null when only questions were asked), the questions and the skipped issues. Poll `GET /listing-health/fixes/{fix_id}`.

| | |
|---|---|
| Operation id | `listing_health_scans_fix` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `listing:regenerate`: owner, operator, reviewer |
| Idempotent | yes (Idempotency-Key) |
| Success | 202 `HealthFixAcceptedOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `scan_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

Content type `application/json`, optional (the body may be omitted). Schema: `HealthFixIn or null`.

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `issue_keys` | array of string or null | no |  | min items 1; max items 50 |

Example (built from the schema; values are placeholders):

```json
{
  "issue_keys": [
    "string"
  ]
}
```

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/listing-health/scans/<scan_id>/fix" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>" \
  -H "Content-Type: application/json" \
  -d '{"issue_keys":["string"]}'
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 202 | Success. | `HealthFixAcceptedOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `STALE_VERSION`, `LISTING_NOT_IN_KUINN`, `LISTING_BUSY`, `LISTING_PAUSED`, `LISTING_ARCHIVED`, `INVALID_STATUS_TRANSITION`, `NOT_IMPLEMENTED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED`, `BUDGET_EXCEEDED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| 503 | The marketplace is unavailable; try again. | `ErrorEnvelope` |  | `AI_CREDIT_EXHAUSTED`, `AI_PROVIDER_KEY_INVALID` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**202 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `asks` | array of HealthFixAsk | no |  |  |
| `asks[].check_ids` | array of string | yes |  |  |
| `asks[].issue_key` | string | yes |  | min length 1; max length 120; pattern `^[a-z0-9_.:-]+$` |
| `asks[].task_id` | string (uuid) or null | no |  |  |
| `fix` | HealthFixOut or null | no | One `optimization_versions` row with its scores from the before, after and verify scans. |  |
| `fix.after_scan_id` | string (uuid) or null | no |  |  |
| `fix.after_score` | number or string or null | no |  |  |
| `fix.after_version_id` | string (uuid) or null | no |  |  |
| `fix.approved_at` | string (date-time) or null | no |  |  |
| `fix.before_scan_id` | string (uuid) | yes |  |  |
| `fix.before_score` | number or string or null | no |  |  |
| `fix.before_version_id` | string (uuid) | yes |  |  |
| `fix.changed_paths` | array of string | no |  |  |
| `fix.id` | string (uuid) | yes |  |  |
| `fix.job_id` | string (uuid) or null | no |  |  |
| `fix.listing_id` | string (uuid) | yes |  |  |
| `fix.proposed_at` | string (date-time) | yes |  |  |
| `fix.published_at` | string (date-time) or null | no |  |  |
| `fix.state` | string (enum) | yes |  | one of: `proposed`, `validated`, `approved`, `rejected`, `published`, `verified_live`, `verify_failed` |
| `fix.verified_at` | string (date-time) or null | no |  |  |
| `fix.verify_failed_reason` | string (enum) or null | no | Set only when `state` is `verify_failed`: `not_live` when the marketplace did not show the fix in its window (an Inbox warning is open for it); `superseded` when a later edit was approved and published over it (not a marketplace failure). | one of: `not_live`, `superseded` |
| `fix.verify_scan_id` | string (uuid) or null | no |  |  |
| `fix.verify_score` | number or string or null | no |  |  |
| `skipped` | array of HealthFixSkip | no |  |  |
| `skipped[].issue_key` | string | yes |  | min length 1; max length 120; pattern `^[a-z0-9_.:-]+$` |
| `skipped[].reason` | string (enum) | yes |  | one of: `locked`, `not_fixable`, `below_threshold`, `over_cap` |

202 example:

```json
{
  "asks": [
    {
      "check_ids": [
        "K01"
      ],
      "issue_key": "k01:main_keyword_bullets",
      "task_id": "0b1c2d3e-0000-4000-8000-000000001101"
    }
  ],
  "fix": {
    "before_scan_id": "0b1c2d3e-0000-4000-8000-000000001801",
    "before_score": "78.8",
    "before_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
    "changed_paths": [
      "content.title"
    ],
    "id": "0b1c2d3e-0000-4000-8000-000000001802",
    "job_id": "0b1c2d3e-0000-4000-8000-000000000301",
    "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
    "proposed_at": "2026-10-05T09:30:00Z",
    "state": "proposed"
  },
  "skipped": [
    {
      "issue_key": "a03:material_value",
      "reason": "below_threshold"
    }
  ]
}
```

[Back to the summary](#all-operations)

### GET /api/v1/listing-health/snapshots

**Live and imported marketplace listings.**

The latest read of each live or imported marketplace listing, one per account and SKU, ordered by account then SKU. `in_kuinn` keeps the SKUs that are (or are not) items of a Kuinn listing; `suppressed` filters on the newest read only, so a listing suppressed once and live again is not listed as suppressed. No raw marketplace payload is returned.

| | |
|---|---|
| Operation id | `listing_health_snapshots_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `ListingSnapshotPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `in_kuinn` | query | boolean or null | no |  |  |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |
| `marketplace_account_id` | query | string (uuid) or null | no |  |  |
| `suppressed` | query | boolean or null | no |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/listing-health/snapshots" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `ListingSnapshotPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of ListingSnapshotOut | yes |  |  |
| `data[].asin` | string or null | no |  | max length 20 |
| `data[].content_digest` | string | yes |  | pattern `^[0-9a-f]{64}$` |
| `data[].fetched_at` | string (date-time) | yes |  |  |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].in_kuinn` | boolean | yes |  |  |
| `data[].listing_id` | string (uuid) or null | no |  |  |
| `data[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `data[].marketplace_account_id` | string (uuid) | yes |  |  |
| `data[].origin` | string (enum) | yes |  | one of: `status_sync`, `catalog_import`, `monitor`, `fix_verify`, `scan_refresh` |
| `data[].price` | SnapshotPrice or null | no |  |  |
| `data[].price.amount` | number or string | yes |  |  |
| `data[].price.currency` | string | yes |  | pattern `^[A-Z]{3}$` |
| `data[].product_type` | string or null | no |  | max length 64 |
| `data[].seller_sku` | string | yes |  | min length 1; max length 200 |
| `data[].statuses` | array of string (enum) | no |  |  |
| `data[].suppressed` | boolean | yes |  |  |
| `data[].suppressed_signal` | string (enum) or null | no |  | one of: `search_suppressed`, `listing_suppressed`, `buyable_not_discoverable` |
| `data[].title` | string or null | no |  | max length 500 |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "asin": "B0CXYZ1234",
      "content_digest": "5d41402abc4b2a76b9719d911017c5925d41402abc4b2a76b9719d911017c592",
      "fetched_at": "2026-10-05T09:30:00Z",
      "id": "0b1c2d3e-0000-4000-8000-000000001803",
      "in_kuinn": false,
      "marketplace": "amazon",
      "marketplace_account_id": "0b1c2d3e-0000-4000-8000-000000000601",
      "origin": "catalog_import",
      "price": {
        "amount": "1499.00",
        "currency": "INR"
      },
      "product_type": "KURTA",
      "seller_sku": "FAB-KUR-001",
      "statuses": [
        "BUYABLE",
        "DISCOVERABLE"
      ],
      "suppressed": false,
      "title": "Fabrica Organic Cotton Kurta Set for Women"
    },
    {
      "asin": "B0CXYZ5678",
      "content_digest": "7d793037a0760186574b0282f2f435e77d793037a0760186574b0282f2f435e7",
      "fetched_at": "2026-10-05T09:30:00Z",
      "id": "0b1c2d3e-0000-4000-8000-000000001805",
      "in_kuinn": true,
      "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
      "marketplace": "amazon",
      "marketplace_account_id": "0b1c2d3e-0000-4000-8000-000000000601",
      "origin": "scan_refresh",
      "price": {
        "amount": "1299.00",
        "currency": "INR"
      },
      "product_type": "KURTA",
      "seller_sku": "FAB-KUR-002",
      "statuses": [
        "BUYABLE",
        "DISCOVERABLE"
      ],
      "suppressed": false,
      "title": "Fabrica Linen Kurta for Women"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### POST /api/v1/listing-health/snapshots/{snapshot_id}/adopt

**Bring a marketplace listing into Kuinn.**

Bring a marketplace listing into Kuinn (v2-5): a standalone listing Kuinn did not create becomes a Kuinn product and listing with its live text as version 1, so Listing Health can fix it. Nothing is sent to the marketplace. 201 names the new product, listing and version; 200 (`created` false) when the SKU is already a Kuinn listing on the same seller account. A later fix drafts a version that waits for a person's approval (an owner of a self-approve brand may approve their own) and is sent as a text-only update: never images, price or seller facts.

| | |
|---|---|
| Operation id | `listing_health_snapshots_adopt` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `product:import`: owner, operator |
| Idempotent | yes (Idempotency-Key) |
| Success | 200 `AdoptOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `snapshot_id` | path | string (uuid) | yes |  |  |
| `Idempotency-Key` | header | string | yes | 1-255 visible ASCII characters. The same key with the same body replays the stored response; with a different body it is 409 IDEMPOTENCY_KEY_REUSED (24 h). | pattern `^[\x21-\x7E]{1,255}$` |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/listing-health/snapshots/<snapshot_id>/adopt" \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Idempotency-Key: <UNIQUE_KEY>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Done; answered from a result already stored (no new job). | `AdoptOut` |  |  |
| 201 | Success. | `AdoptOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 403 | Permission denied. | `ErrorEnvelope` |  | `PERMISSION_DENIED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 409 | The request conflicts with the current state. | `ErrorEnvelope` |  | `IDEMPOTENCY_KEY_REUSED`, `STALE_VERSION`, `SKU_CONFLICT` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED`, `CATEGORY_NOT_MAPPED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `created` | boolean | yes |  |  |
| `listing_id` | string (uuid) | yes |  |  |
| `listing_version_id` | string (uuid) | yes |  |  |
| `product_id` | string (uuid) | yes |  |  |

200 example:

```json
{
  "created": true,
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "listing_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
  "product_id": "0b1c2d3e-0000-4000-8000-000000000101"
}
```

**201 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `created` | boolean | yes |  |  |
| `listing_id` | string (uuid) | yes |  |  |
| `listing_version_id` | string (uuid) | yes |  |  |
| `product_id` | string (uuid) | yes |  |  |

201 example:

```json
{
  "created": true,
  "listing_id": "0b1c2d3e-0000-4000-8000-000000000201",
  "listing_version_id": "0b1c2d3e-0000-4000-8000-000000000202",
  "product_id": "0b1c2d3e-0000-4000-8000-000000000101"
}
```

[Back to the summary](#all-operations)

## Monitoring

| Operation | Purpose |
|---|---|
| [`GET /api/v1/monitoring/alerts`](#get-apiv1monitoringalerts) | Monitoring alerts, newest first |
| [`GET /api/v1/monitoring/alerts/{alert_id}`](#get-apiv1monitoringalertsalert_id) | One monitoring alert and its lifecycle |
| [`POST /api/v1/monitoring/alerts/{alert_id}/acknowledge`](#post-apiv1monitoringalertsalert_idacknowledge) | Acknowledge a monitoring alert |
| [`GET /api/v1/monitoring/listings/{listing_id}/timeline`](#get-apiv1monitoringlistingslisting_idtimeline) | A listing's change events, newest first |

### GET /api/v1/monitoring/alerts

**Monitoring alerts, newest first.**

Monitoring alerts, newest first (`state=open` by default: open and acknowledged).

| | |
|---|---|
| Operation id | `monitoring_alerts_list` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `MonitoringAlertPage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |
| `listing_id` | query | string (uuid) or null | no |  |  |
| `state` | query | string (enum) | no |  | one of: `open`, `all`; default `"open"` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/monitoring/alerts" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `MonitoringAlertPage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of MonitoringAlertOut | yes |  |  |
| `data[].acknowledged_at` | string (date-time) or null | no |  |  |
| `data[].acknowledged_by` | string (uuid) or null | no |  |  |
| `data[].created_at` | string (date-time) | yes |  |  |
| `data[].error_code` | ErrorCode (enum) | yes |  | one of the [error codes](#error-codes) |
| `data[].field_path` | string | yes |  |  |
| `data[].first_seen_at` | string (date-time) | yes |  |  |
| `data[].id` | string (uuid) | yes |  |  |
| `data[].last_seen_at` | string (date-time) | yes |  |  |
| `data[].lifecycle` | string (enum) | yes | open, acknowledged, resolved or dismissed. An acknowledged alert raised again reads open (see `reraised`). An alert resolves only when a fresh marketplace read verifies it. | one of: `open`, `acknowledged`, `resolved`, `dismissed` |
| `data[].listing_id` | string (uuid) | yes |  |  |
| `data[].marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `data[].message` | string | yes |  |  |
| `data[].occurrences` | integer | yes |  |  |
| `data[].reraised` | boolean | yes | A monitor alert raised again by a new event after it was acknowledged; it can be acknowledged again. Always false for an adapter alert (status sync repeating the same error is not a re-raise). |  |
| `data[].resolution` | string (enum) or null | no |  | one of: `deterministic_fix`, `ai_correction`, `human_answer`, `human_edit`, `regenerated`, `revalidated_clean`, `marketplace_cleared`, `accepted_warning` |
| `data[].resolved_at` | string (date-time) or null | no |  |  |
| `data[].seller_sku` | string or null | no | The SKU a monitor alert is about; null for an adapter alert. |  |
| `data[].severity` | Severity (enum) | yes |  | one of: `error`, `warning` |
| `data[].source` | ErrorSource (enum) | yes |  | one of: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `data[].status` | string (enum) | yes |  | one of: `open`, `auto_fixed`, `resolved`, `dismissed` |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "acknowledged_at": "2026-12-24T04:10:00Z",
      "acknowledged_by": "0b1c2d3e-0000-4000-8000-0000000000c3",
      "created_at": "2026-12-23T21:00:05Z",
      "error_code": "CONTENT_DRIFT",
      "field_path": "content.title",
      "first_seen_at": "2026-12-23T21:00:05Z",
      "id": "0b1c2d3e-0000-4000-8000-0000000000c1",
      "last_seen_at": "2026-12-23T21:00:05Z",
      "lifecycle": "acknowledged",
      "listing_id": "0b1c2d3e-0000-4000-8000-0000000000c2",
      "marketplace": "amazon",
      "message": "This listing changed on Amazon, and the change did not come from Kuinn.",
      "occurrences": 1,
      "reraised": false,
      "seller_sku": "KURTA-RED-M",
      "severity": "warning",
      "source": "monitor",
      "status": "open"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

### GET /api/v1/monitoring/alerts/{alert_id}

**One monitoring alert and its lifecycle.**

One alert with its derived lifecycle.

| | |
|---|---|
| Operation id | `monitoring_alerts_get` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `MonitoringAlertOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `alert_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/monitoring/alerts/<alert_id>" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `MonitoringAlertOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `acknowledged_at` | string (date-time) or null | no |  |  |
| `acknowledged_by` | string (uuid) or null | no |  |  |
| `created_at` | string (date-time) | yes |  |  |
| `error_code` | ErrorCode (enum) | yes |  | one of the [error codes](#error-codes) |
| `field_path` | string | yes |  |  |
| `first_seen_at` | string (date-time) | yes |  |  |
| `id` | string (uuid) | yes |  |  |
| `last_seen_at` | string (date-time) | yes |  |  |
| `lifecycle` | string (enum) | yes | open, acknowledged, resolved or dismissed. An acknowledged alert raised again reads open (see `reraised`). An alert resolves only when a fresh marketplace read verifies it. | one of: `open`, `acknowledged`, `resolved`, `dismissed` |
| `listing_id` | string (uuid) | yes |  |  |
| `marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `message` | string | yes |  |  |
| `occurrences` | integer | yes |  |  |
| `reraised` | boolean | yes | A monitor alert raised again by a new event after it was acknowledged; it can be acknowledged again. Always false for an adapter alert (status sync repeating the same error is not a re-raise). |  |
| `resolution` | string (enum) or null | no |  | one of: `deterministic_fix`, `ai_correction`, `human_answer`, `human_edit`, `regenerated`, `revalidated_clean`, `marketplace_cleared`, `accepted_warning` |
| `resolved_at` | string (date-time) or null | no |  |  |
| `seller_sku` | string or null | no | The SKU a monitor alert is about; null for an adapter alert. |  |
| `severity` | Severity (enum) | yes |  | one of: `error`, `warning` |
| `source` | ErrorSource (enum) | yes |  | one of: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `status` | string (enum) | yes |  | one of: `open`, `auto_fixed`, `resolved`, `dismissed` |

200 example:

```json
{
  "acknowledged_at": "2026-12-24T04:10:00Z",
  "acknowledged_by": "0b1c2d3e-0000-4000-8000-0000000000c3",
  "created_at": "2026-12-23T21:00:05Z",
  "error_code": "CONTENT_DRIFT",
  "field_path": "content.title",
  "first_seen_at": "2026-12-23T21:00:05Z",
  "id": "0b1c2d3e-0000-4000-8000-0000000000c1",
  "last_seen_at": "2026-12-23T21:00:05Z",
  "lifecycle": "acknowledged",
  "listing_id": "0b1c2d3e-0000-4000-8000-0000000000c2",
  "marketplace": "amazon",
  "message": "This listing changed on Amazon, and the change did not come from Kuinn.",
  "occurrences": 1,
  "reraised": false,
  "seller_sku": "KURTA-RED-M",
  "severity": "warning",
  "source": "monitor",
  "status": "open"
}
```

[Back to the summary](#all-operations)

### POST /api/v1/monitoring/alerts/{alert_id}/acknowledge

**Acknowledge a monitoring alert.**

Acknowledge an open alert (once per raise). It stays open until a fresh marketplace read resolves it; a new change raises a monitor alert again, and it can then be acknowledged again.

| | |
|---|---|
| Operation id | `monitoring_alerts_acknowledge` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | no |
| Success | 200 `MonitoringAlertOut` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `alert_id` | path | string (uuid) | yes |  |  |

#### Request body

None.

#### Example call

```bash
curl -X POST "http://localhost:8000/api/v1/monitoring/alerts/<alert_id>/acknowledge" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `MonitoringAlertOut` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `acknowledged_at` | string (date-time) or null | no |  |  |
| `acknowledged_by` | string (uuid) or null | no |  |  |
| `created_at` | string (date-time) | yes |  |  |
| `error_code` | ErrorCode (enum) | yes |  | one of the [error codes](#error-codes) |
| `field_path` | string | yes |  |  |
| `first_seen_at` | string (date-time) | yes |  |  |
| `id` | string (uuid) | yes |  |  |
| `last_seen_at` | string (date-time) | yes |  |  |
| `lifecycle` | string (enum) | yes | open, acknowledged, resolved or dismissed. An acknowledged alert raised again reads open (see `reraised`). An alert resolves only when a fresh marketplace read verifies it. | one of: `open`, `acknowledged`, `resolved`, `dismissed` |
| `listing_id` | string (uuid) | yes |  |  |
| `marketplace` | Marketplace (enum) | yes |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `message` | string | yes |  |  |
| `occurrences` | integer | yes |  |  |
| `reraised` | boolean | yes | A monitor alert raised again by a new event after it was acknowledged; it can be acknowledged again. Always false for an adapter alert (status sync repeating the same error is not a re-raise). |  |
| `resolution` | string (enum) or null | no |  | one of: `deterministic_fix`, `ai_correction`, `human_answer`, `human_edit`, `regenerated`, `revalidated_clean`, `marketplace_cleared`, `accepted_warning` |
| `resolved_at` | string (date-time) or null | no |  |  |
| `seller_sku` | string or null | no | The SKU a monitor alert is about; null for an adapter alert. |  |
| `severity` | Severity (enum) | yes |  | one of: `error`, `warning` |
| `source` | ErrorSource (enum) | yes |  | one of: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `status` | string (enum) | yes |  | one of: `open`, `auto_fixed`, `resolved`, `dismissed` |

200 example:

```json
{
  "acknowledged_at": "2026-12-24T04:10:00Z",
  "acknowledged_by": "0b1c2d3e-0000-4000-8000-0000000000c3",
  "created_at": "2026-12-23T21:00:05Z",
  "error_code": "CONTENT_DRIFT",
  "field_path": "content.title",
  "first_seen_at": "2026-12-23T21:00:05Z",
  "id": "0b1c2d3e-0000-4000-8000-0000000000c1",
  "last_seen_at": "2026-12-23T21:00:05Z",
  "lifecycle": "acknowledged",
  "listing_id": "0b1c2d3e-0000-4000-8000-0000000000c2",
  "marketplace": "amazon",
  "message": "This listing changed on Amazon, and the change did not come from Kuinn.",
  "occurrences": 1,
  "reraised": false,
  "seller_sku": "KURTA-RED-M",
  "severity": "warning",
  "source": "monitor",
  "status": "open"
}
```

[Back to the summary](#all-operations)

### GET /api/v1/monitoring/listings/{listing_id}/timeline

**A listing's change events, newest first.**

A listing's change events, newest first. The cursor pages its stored marketplace reads; a page can hold none, one or several events per read.

| | |
|---|---|
| Operation id | `monitoring_listing_timeline` |
| Auth | Bearer access token |
| Permission (roles that hold it) | `tenant:read`: owner, admin, operator, reviewer |
| Idempotent | yes (read-only) |
| Success | 200 `MonitoringTimelinePage` |

#### Parameters

| Name | In | Type | Required | Description | Constraints |
|---|---|---|---|---|---|
| `listing_id` | path | string (uuid) | yes |  |  |
| `cursor` | query | string or null | no | Opaque `page.next_cursor` from the previous page. | min length 1; max length 512 |
| `limit` | query | integer | no | Page size, 1..200 (default 50). | min 1; max 200; default `50` |

#### Request body

None.

#### Example call

```bash
curl -X GET "http://localhost:8000/api/v1/monitoring/listings/<listing_id>/timeline" \
  -H "Authorization: Bearer <ACCESS_TOKEN>"
```

#### Responses

| Status | Meaning | Body | Headers | Error codes |
|---|---|---|---|---|
| 200 | Success. | `MonitoringTimelinePage` |  |  |
| 400 | The request could not be parsed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 401 | Authentication required. | `ErrorEnvelope` |  | `UNAUTHENTICATED` |
| 404 | Not found. | `ErrorEnvelope` |  | `NOT_FOUND` |
| 413 | Request body too large. | `ErrorEnvelope` |  | `PAYLOAD_TOO_LARGE` |
| 422 | Request validation failed. | `ErrorEnvelope` |  | `VALIDATION_FAILED` |
| 429 | Too many requests. | `ErrorEnvelope` | `Retry-After` | `RATE_LIMITED` |
| 501 | Not implemented yet. | `ErrorEnvelope` |  | `NOT_IMPLEMENTED` |
| default | Any other failure, in the same envelope: 405 `METHOD_NOT_ALLOWED`, 500 `INTERNAL_ERROR`. | `ErrorEnvelope` |  |  |

Every error status above answers with the [error envelope](#the-error-envelope).

**200 body fields** (`application/json`):

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `data` | array of MonitoringEventOut | yes |  |  |
| `data[].detail` | object (free-form) | no | Field paths, error codes, statuses, prices or scores; never listing text. |  |
| `data[].kind` | string | yes | suppressed, unsuppressed, buyable_lost, status_change, marketplace_error, content_drift, content_published, content_changed, price_change or score_drop; read an unknown kind as a generic change. |  |
| `data[].marketplace_account_id` | string (uuid) | yes |  |  |
| `data[].occurred_at` | string (date-time) | yes |  |  |
| `data[].scan_id` | string (uuid) or null | no |  |  |
| `data[].seller_sku` | string | yes |  |  |
| `data[].severity` | string | yes | critical, high, medium or low. |  |
| `data[].snapshot_id` | string (uuid) or null | no |  |  |
| `page` | PageInfo | yes |  |  |
| `page.has_more` | boolean | yes |  |  |
| `page.limit` | integer | yes |  | min 1; max 200 |
| `page.next_cursor` | string or null | no |  | max length 512 |

200 example:

```json
{
  "data": [
    {
      "detail": {
        "paths": [
          "title"
        ]
      },
      "kind": "content_drift",
      "marketplace_account_id": "0b1c2d3e-0000-4000-8000-0000000000c4",
      "occurred_at": "2026-12-23T18:42:11Z",
      "seller_sku": "KURTA-RED-M",
      "severity": "high",
      "snapshot_id": "0b1c2d3e-0000-4000-8000-0000000000c5"
    },
    {
      "detail": {
        "from": "899.00",
        "to": "799.00"
      },
      "kind": "price_change",
      "marketplace_account_id": "0b1c2d3e-0000-4000-8000-0000000000c4",
      "occurred_at": "2026-12-22T18:40:02Z",
      "seller_sku": "KURTA-RED-M",
      "severity": "low",
      "snapshot_id": "0b1c2d3e-0000-4000-8000-0000000000c6"
    }
  ],
  "page": {
    "has_more": false,
    "limit": 50
  }
}
```

[Back to the summary](#all-operations)

## Shared objects

Objects that appear inside many answers. Operation tables link here instead of repeating their fields.

### ErrorReport

| Field | Type | Required | Description | Constraints |
|---|---|---|---|---|
| `attempts_used` | integer | no |  | min 0; max 3; default `0` |
| `error_code` | ErrorCode (enum) or null | no |  | one of the [error codes](#error-codes) |
| `errors` | array of ErrorItem | no |  | max items 500 |
| `errors[].auto_fixable` | boolean | no |  | default `false` |
| `errors[].error_class` | ErrorClass (enum) or null | no |  | one of: `missing_data`, `invalid_value`, `category_mismatch`, `variation_error`, `media_error`, `content_error`, `identifier_error`, `compliance_error`, `account_permission`, `marketplace_technical`, `unknown` |
| `errors[].error_code` | ErrorCode (enum) | yes |  | one of the [error codes](#error-codes) |
| `errors[].field` | string | yes |  |  |
| `errors[].fix_action` | FixAction (enum) or null | no |  | one of: `remap_value`, `reformat`, `derive_field`, `rebuild_variation` |
| `errors[].gate` | Gate (enum) or null | no |  | one of: `identity`, `classification`, `attributes`, `variants`, `media`, `content`, `compliance`, `commercial`, `submission` |
| `errors[].marketplace` | Marketplace (enum) or null | no |  | one of: `amazon`, `flipkart`, `myntra`, `meesho`, `nykaa` |
| `errors[].message` | string | yes |  | min length 1; max length 1000 |
| `errors[].raw_code` | string or null | no |  | max length 128 |
| `errors[].retry_class` | RetryClass (enum) or null | no |  | one of: `auto_retry`, `ai_correct`, `user_action`, `system_failure` |
| `errors[].retryable` | boolean | yes |  |  |
| `errors[].rule_id` | string (uuid) or null | no |  |  |
| `errors[].severity` | Severity (enum) | no |  | one of: `error`, `warning`; default `"error"` |
| `errors[].source` | ErrorSource (enum) | yes |  | one of: `schema`, `rules_engine`, `vision_model`, `ai_model`, `amazon_adapter`, `flipkart_adapter`, `system`, `health`, `monitor` |
| `errors[].suggestion` | string or null | no |  | min length 1; max length 1000 |
| `errors[].value_submitted` | string or null | no |  |  |
| `listing_id` | string (uuid) or null | no |  |  |
| `max_attempts` | integer | no |  | min 1; max 3; default `3` |
| `request_id` | string or null | no |  | min length 1; max length 128 |
| `retryable` | boolean | no |  | default `false` |
| `schema_version` | string | no |  | default `"3.0.0"` |
| `status` | string (enum) | yes |  | one of: `passed`, `failed`, `partial` |

## Error codes

Every value `error.type` (and `error_code` inside an `ErrorReport`) can take. The list is the `ErrorCode` enum in the spec. The area, class and retry class come from the one code registry, `packages/schemas/src/mkos_schemas/codes.py`, which is where to look for the authoritative list.

How to act on the retry class:

- `auto_retry`: a temporary problem. Retry later (respect `Retry-After` when present).
- `user_action`: the user must change something (fix the input, reconnect an account, ask someone else to approve).
- `ai_correct`: a content problem the system fixes itself by regenerating; show it as "being fixed".
- `system_failure`: our side failed. Show a generic error and report the `correlation_id`.

"Returned directly by" lists the operations whose responses name the code as `error.type`: declared in the contract, or listed under "Also returned" in the operation. An empty cell means no response declares it there; such a code usually reaches you inside an `ErrorReport` instead (a batch item's `error`, a job's `error`, a validation result, an import row or an issue). The contract lists the codes of the common cases; a status can carry another code from this table, so always fall back on the HTTP status for a code your screen does not handle.

| Code | Area | Class | Retry class | Fix action | Returned directly by |
|---|---|---|---|---|---|
| `ACCOUNT_PERMISSION_DENIED` | adapter | account_permission | user_action |  |  |
| `AI_CREDIT_EXHAUSTED` | ai (SI10) |  | system_failure |  | 13 operations |
| `AI_PROVIDER_KEY_INVALID` | ai (SI10) |  | system_failure |  | 13 operations |
| `API_REJECTED_PARTIAL` | adapter | unknown | user_action |  |  |
| `AUTH_EXPIRED` | ai (SI10) | account_permission | user_action |  | `listing_health_catalog_imports_create`, `listings_retry_fields` |
| `BANNED_TERM` | rules | content_error | ai_correct |  |  |
| `BATCH_TOO_LARGE` | api |  | user_action |  | `listing_health_fixes_create`, `listing_health_scans_create` |
| `BUDGET_EXCEEDED` | api |  | system_failure |  | `batches_retry_failed`, `catalog_category_suggest`, `imports_draft`, `listing_health_fixes_create`, `listing_health_listings_refresh_snapshot`, `listing_health_scans_create`, `listing_health_scans_fix`, `listings_generate`, `listings_generate_batch`, `listings_regenerate`, `products_category_suggest`, `size_chart_read_create` |
| `BULK_APPROVE_REQUIRES_VALIDATED` | api |  | user_action |  |  |
| `BYTE_BUDGET_EXCEEDED` | rules | content_error | ai_correct |  |  |
| `CATEGORY_MISMATCH` | rules | category_mismatch | user_action |  |  |
| `CATEGORY_NOT_MAPPED` | adapter |  | system_failure |  | `listing_health_snapshots_adopt` |
| `COMPLIANCE_DECLARATION_MISSING` | health (3.0.0, V2) | compliance_error | user_action |  |  |
| `CONTENT_DRIFT` | health (3.0.0, V2) | content_error | ai_correct |  |  |
| `CRITICAL_FACT_MISSING` | facts | missing_data | user_action |  |  |
| `CROSS_FIELD_MISMATCH` | rules | invalid_value | user_action |  |  |
| `DUPLICATE_SKU_IN_FILE` | schema | identifier_error | user_action |  |  |
| `DUPLICATE_SUBMISSION_BLOCKED` | api |  | user_action |  | `listings_retry_fields` |
| `FACTS_CHANGED_SINCE_APPROVAL` | api |  | user_action |  |  |
| `FACT_LEVEL_INVALID` | facts | invalid_value | user_action |  | `products_category_suggest`, `products_size_run_create`, `products_update`, `size_chart_read_create`, `tasks_answer` |
| `FACT_MISMATCH` | facts | invalid_value | ai_correct |  |  |
| `FACT_NEEDS_CONFIRMATION` | facts | missing_data | user_action |  |  |
| `FACT_SOURCE_FORBIDDEN` | facts | invalid_value | user_action |  |  |
| `FIELD_TOO_LONG` | rules | content_error | ai_correct |  |  |
| `FIELD_TOO_SHORT` | rules | content_error | ai_correct |  |  |
| `FIX_VERIFY_FAILED` | health (3.0.0, V2) | marketplace_technical | ai_correct |  |  |
| `GENERATION_FAILED` | summary |  | user_action |  |  |
| `HEADER_DUPLICATE_COLUMN` | schema | invalid_value | user_action |  |  |
| `HEADER_MISSING_COLUMN` | schema | missing_data | user_action |  |  |
| `HEADER_UNKNOWN_COLUMN` | schema | invalid_value | user_action |  |  |
| `HEALTH_CONTENT_WEAK` | health (3.0.0, V2) | content_error | ai_correct |  |  |
| `HEALTH_SCORE_DROP` | health (3.0.0, V2) | content_error | ai_correct |  |  |
| `IDEMPOTENCY_KEY_REUSED` | api |  | user_action |  | 40 operations |
| `IDENTIFIER_DUPLICATE` | adapter | identifier_error | user_action |  |  |
| `IDENTIFIER_INVALID` | adapter | identifier_error | user_action |  |  |
| `IDENTIFIER_MISSING` | adapter | identifier_error | user_action |  |  |
| `IMAGE_NON_COMPLIANT` | vision | media_error | user_action |  |  |
| `IMPORT_FAILED` | summary |  | user_action |  | `imports_column_map_confirm`, `imports_sheet_read`, `products_bulk` |
| `INTERNAL_ERROR` | system |  | system_failure |  | 162 operations |
| `INVALID_STATUS_TRANSITION` | api |  | user_action |  | 38 operations |
| `JOB_TIMEOUT` | system |  | system_failure |  |  |
| `JSON_INVALID` | ai |  | auto_retry |  |  |
| `KEYWORD_DUPLICATE` | rules | content_error | ai_correct | reformat |  |
| `LAST_OWNER_REQUIRED` | api |  | user_action |  | `members_patch` |
| `LISTING_ARCHIVED` | api |  | user_action |  | `keywords_listing_apply`, `listing_health_scans_fix`, `listings_generate`, `listings_regenerate` |
| `LISTING_BUSY` | api |  | user_action |  | `keywords_listing_apply`, `listing_health_scans_fix`, `listings_fixes_apply`, `listings_generate`, `listings_preview`, `listings_refresh_status`, `listings_regenerate`, `listings_retry_fields`, `products_archive`, `products_delete`, `products_recategorize`, `products_size_run_create` |
| `LISTING_NOT_BUYABLE` | health (3.0.0, V2) | compliance_error | ai_correct |  |  |
| `LISTING_NOT_IN_KUINN` | health (3.0.0, V2) |  | user_action |  | `listing_health_scans_fix` |
| `LISTING_PAUSED` | api |  | user_action |  | `keywords_listing_apply`, `listing_health_scans_fix`, `listings_generate`, `listings_regenerate` |
| `LISTING_SUPPRESSED` | health (3.0.0, V2) | compliance_error | ai_correct |  |  |
| `MAKER_CHECKER_VIOLATION` | api |  | user_action |  | `listings_approve` |
| `MARKETPLACE_ACCOUNT_CONFLICT` | api |  | user_action |  | `marketplaces_connect_confirm` |
| `MARKETPLACE_UNAVAILABLE` | adapter | marketplace_technical | auto_retry |  | `marketplaces_callback` |
| `MARKETPLACE_UNCONFIRMED` | adapter | marketplace_technical | auto_retry |  |  |
| `MARKETPLACE_UNKNOWN_ERROR` | adapter | unknown | user_action |  | `marketplaces_callback` |
| `METHOD_NOT_ALLOWED` | api |  | user_action |  | 162 operations |
| `MFA_ENROLLMENT_REQUIRED` | api (2.0.0, DPP-1, ADR-0021) |  | user_action |  | `auth_google_unlink`, `auth_mfa_recovery_codes`, `invites_create`, `marketplaces_accounts_revoke`, `marketplaces_connect`, `members_password_reset`, `members_patch`, `tenants_create`, `tenants_me_update` |
| `MFA_STEP_UP_REQUIRED` | api (2.0.0, DPP-1, ADR-0021) |  | user_action |  | `auth_google_unlink`, `auth_mfa_recovery_codes`, `auth_mfa_totp_confirm`, `auth_mfa_totp_enroll`, `invites_create`, `marketplaces_accounts_revoke`, `marketplaces_connect`, `members_password_reset`, `members_patch`, `tenants_create`, `tenants_me_update` |
| `MISSING_ATTRIBUTE` | rules | missing_data | user_action |  |  |
| `MODEL_UNAVAILABLE` | ai |  | auto_retry |  |  |
| `NOT_FOUND` | api |  | user_action |  | 91 operations |
| `NOT_IMPLEMENTED` | api |  | system_failure |  | 47 operations |
| `OAUTH_STATE_INVALID` | api |  | user_action |  | `auth_google_complete`, `auth_google_link`, `invites_accept`, `marketplaces_callback`, `marketplaces_connect_confirm`, `signup_google` |
| `PATTERN_MISMATCH` | rules | content_error | ai_correct |  |  |
| `PAYLOAD_TOO_LARGE` | api |  | user_action |  | 162 operations |
| `PERMISSION_DENIED` | api |  | user_action |  | 77 operations |
| `PRICE_ABOVE_MRP` | facts | invalid_value | user_action |  |  |
| `PUBLISH_FAILED` | summary |  | user_action |  |  |
| `RATE_LIMITED` | adapter | marketplace_technical | auto_retry |  | 162 operations |
| `REQUIRED_FIELD_MISSING` | schema | missing_data | user_action |  |  |
| `RETRY_EXHAUSTED` | system |  | system_failure |  |  |
| `SCHEMA_INVALID` | schema | content_error | ai_correct |  |  |
| `SELLER_SKU_CONFLICT` | adapter | identifier_error | user_action |  |  |
| `SKU_CONFLICT` | adapter | identifier_error | user_action |  | `listing_health_snapshots_adopt`, `products_create`, `products_size_run_create` |
| `STALE_VERSION` | api |  | user_action |  | `brand_profile_update`, `keywords_listing_apply`, `listing_health_scans_fix`, `listing_health_snapshots_adopt`, `listings_content_patch`, `products_update`, `tenants_me_update` |
| `SUBMISSION_ATTEMPTS_EXHAUSTED` | api |  | user_action |  | `listings_retry_fields` |
| `SUBMISSION_IN_FLIGHT` | api |  | user_action |  | `products_archive`, `products_delete` |
| `SUBMISSION_NOT_APPLIED` | adapter | marketplace_technical | auto_retry |  |  |
| `TENANT_SUSPENDED` | api (SI10) |  | user_action |  | `auth_google_complete`, `auth_login` |
| `TIMEOUT` | api (SI10) |  | auto_retry |  |  |
| `TOKEN_LIMIT` | api (SI10) |  | auto_retry |  |  |
| `UNAUTHENTICATED` | api |  | user_action |  | 152 operations |
| `UNKNOWN_FACT_KEY` | facts | invalid_value | user_action |  | `products_create`, `products_update`, `tasks_answer` |
| `UNSUPPORTED_CLAIM` | rules | content_error | ai_correct |  |  |
| `VALIDATION_FAILED` | summary |  | user_action |  | 162 operations |
| `VALUE_NOT_ALLOWED` | rules | invalid_value | user_action |  |  |
| `VARIANT_MATRIX_INCOMPLETE` | facts | variation_error | user_action |  |  |
| `VARIATION_INVALID` | adapter | variation_error | user_action | rebuild_variation | `products_size_run_create` |
