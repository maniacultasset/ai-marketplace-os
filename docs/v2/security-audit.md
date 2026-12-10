# SEC-01: security audit and prod config review

Tech-lead doc task SEC-01 (M1, P0): repo visibility, gitleaks over the full history, rotation of
any exposed secret, review of the committed prod deploy config, GCP service accounts and IAM, CORS
and auth, the prod feature flags, branch protection and CODEOWNERS. Done when this report has
findings, fixes and rotated secrets, the repos are private (or the owner records otherwise), no
Critical is open, and Ashish signs it off.

| | |
|---|---|
| Code reviewed | backend `7719aed8` (main, the image in prod since 9 Dec) |
| Backend part | Yash (prod config, GCP, IAM, CORS, secrets, gitleaks on the backend) |
| Tech-lead part | Ashish (contract, auth and RBAC review, branch protection, sign-off); not written yet |
| Live evidence | Read-only Cloud Logging reads on `aimos-prod` (admin activity audit log and service logs), 10 Dec 2026 |
| Status | **Not signed off.** Prod was deployed 7 times on 7-9 Dec before this sign-off (D-2) |

Labels: **[repo]** checked in committed files at `7719aed8`; **[log]** checked in the prod logs;
**[live?]** live GCP or GitHub state not checked (needs an owner-run read).

## Summary

- **No committed secret.** gitleaks 8.30.1, `gitleaks git --redact --log-opts=--all` with the
  repo config, over the local backend history on 10 Dec: 1,575 commits, no leaks. The only hits of
  a default-rules scan (8 Dec) are the published local-dev KMS key in test files, already
  allow-listed in `.gitleaks.toml`.
- **Rotated secrets: none needed.** No secret value was ever committed or exposed, so nothing was
  rotated.
- **No Critical finding**, on the severities proposed here (High, Medium, Low, Info); the tech
  lead confirms or changes them at sign-off. The app-side controls hold (see "Verified OK").
- **Open:** the governance items (sign-off, visibility, branch protection, deviations D-1 to
  D-3), prod alerting, and two small config cleanups (F-6, F-7).

## Findings

| # | Severity | Finding | Where | Fix | Status |
|---|---|---|---|---|---|
| F-1 | High | Both app repos are public and the prod deploy config is committed. The tech-lead doc asks for private repos. | `scripts/deploy/gcp/prod.env`, `deploy.sh`, `docs/runbooks/` | Owner decision (O-1). Going private does not reach existing clones or forks: treat the prod topology as disclosed. | OPEN (owner) |
| F-2 | High | `main` is unprotected. GitHub Free offers branch protection and rulesets on public repos, so one compromised member account can push to `main`, and the next deploy ships it. CODEOWNERS uses team handles, so it routes reviews only if the org's `tech-lead` team exists with write access and branch protection requires code-owner review. While the repos are public, Free supports both; if they go private on Free, both are lost. | `.github/CODEOWNERS`; ADR-0013 | Turn on protection now (PR required; required checks; 1 review; squash only). CODEOWNERS routes `packages/schemas/`, `apps/api/alembic/` and `.github/` to the `tech-lead` team handle only: name the tech lead's own account on those paths here, and on `mkos_pipeline/health/` in the pipeline repo. Going private on Free loses protection unless the org buys Team. | OPEN (owner, Ashish) |
| F-3 | Medium | Client staff personal email addresses were in the incident contacts. | `docs/security/INCIDENT-RESPONSE.md` | Replaced with role placeholders that point to a private contact sheet (this PR). They remain in git history: a rewrite needs the owner's OK (O-4). | FIXED in this PR (history: owner) |
| F-4 | Medium | The default compute service account held `roles/editor`. | `docs/security/ACCESS-MANAGEMENT.md` | **[log]** Removed 2 Nov 2026 06:53 UTC (`SetIamPolicy`, REMOVE `roles/editor`). The register now says so (this PR). | FIXED |
| F-5 | Medium | Prod alerting is not provisioned. `ALERT_EMAIL` is blank, so `deploy.sh prod edge alerts` refuses (no uptime, worker heartbeat, 5xx or Cloud SQL alerts, no 400-day security-logs bucket). The Sentry org and project are blank, so `sentry-alerts` refuses. **[log]** No `monitoring` admin activity found on `aimos-prod` over the last 60 days. A failing scan, bulk or fix job would go unnoticed for every brand. | `prod.env:260`, `:275-277` | Fill in `ALERT_EMAIL` and the Sentry slugs, then run `edge alerts` and `sentry-alerts` (a security-fix deploy). | OPEN (owner) |
| F-6 | Low | `ADMIN_SESSION_SECRET` is mounted on the prod API, but the admin is never mounted in production. | `deploy.sh:52`; `apps/api/app/main.py:73` | Drop it from `API_SECRETS` when `APP_ENV=production` (separate PR). | OPEN |
| F-7 | Low | CORS allows two `*.vercel.app` origins next to the kuinn.in origins. If either Vercel project is renamed or deleted, someone else can claim the name. Impact is low: credentials are off and tokens live on another origin. | `prod.env:10` | Remove the origins the web app no longer serves from (separate PR). | OPEN |
| F-8 | Low | One HMAC identity (`aimos-storage`) has object admin on the image, CSV and submission buckets, shared by the API, worker and maintenance job. | `deploy.sh` (`setup` HMAC key) | Later: one identity per role, or service-account-native GCS auth. Keep the yearly rotation. | ACCEPTED for V1 (owner to confirm) |
| F-9 | Low | The public image bucket's anonymous read was set by hand; `deploy.sh` does not codify it, so drift cannot be seen. | `prod.env:60` | **[live?]** Read its IAM policy; codify it in `setup_buckets`. | OPEN |
| F-10 | Low | A leftover `INITIAL_PASSWORD_*` secret from first-owner setup; the Q4 access review is due 31 Dec. | `ACCESS-MANAGEMENT.md` | **[live?]** List and delete it; record the review. | OPEN (owner) |
| F-11 | Info | Cloud Run allows unauthenticated calls with ingress `all`, compensated by `ORIGIN_AUTH=enforce` (403 without the edge secret, constant-time compare). No Cloud Armor (Cloudflare Free), so rate limits live in the app only. | `deploy.sh:1287`; `prod.env:249` | Accepted for now; lock ingress when Armor quota allows. | ACCEPTED |
| F-12 | Info | Cloud SQL has a public IP, mitigated by `--connector-enforcement=REQUIRED --ssl-mode=ENCRYPTED_ONLY` and no authorized networks. | `deploy.sh:870` | Private IP and a VPC connector later. | ACCEPTED |
| F-13 | Info | Old tooling files and commit trailers are in public `main` history. A policy matter, not a security one. | git history | Part of the history-rewrite decision (O-4). | OPEN (owner) |

## Prod flags reviewed (`prod.env` at `7719aed8`)

| Flag | Value | Note |
|---|---|---|
| `LISTING_HEALTH_ENABLED` (:169) | `true` | The tech-lead doc says off in prod except the test tenant. See D-1. |
| `V2_PILOT_TENANT_IDS` (:170) | blank | Every tenant, the owner's own brand included. |
| `PIPELINE_REF` (:111) | `79fc22e7` (engine v0.9.0) | `evaluate_listing` only, no `propose_fix`, no model calls. Scans run and store reports (see `RELEASE-W1.md`). Fixes answer 409 while `V2_ENGINE_GATE_PASSED` is `False`. |
| `HEALTH_SCAN_DAILY_BUDGET_USD` / per tenant (:172-173) | 2.00 / 0.50 | Scan budget apart from drafting. |
| `AMAZON_PUBLISH_ENABLED` (:204) | `true` | Owner decision, 16 Nov; approve-then-publish. |
| `TENANT_CREATE_ENABLED` (:207) | `true` | Recorded decision. |
| `MFA_ENFORCEMENT` (:210) | `all` | Grace period over. |
| `AMAZON_PTD_TENANT_SLUGS` (:227) | `test` | The owner's own brand reads PTDs. |
| `ORIGIN_AUTH` (:249) | `enforce` | Edge secret required. |
| `ALERT_EMAIL` (:260), `SENTRY_ORG` / `SENTRY_PROJECT` (:275-276) | blank | F-5. |

The earlier note that "the all-brands flag is low risk because scans end `unavailable`" no longer
holds: since 9 Dec the engine is pinned and scans store reports for every brand. The risk is now
seller-facing report truth (a report can read better than the listing is), with no model spend.

## Accepted deviations (owner decision needed)

| # | Deviation | Evidence | Decision | Status |
|---|---|---|---|---|
| D-1 | Listing Health and bulk drafting are ON for every brand, not a flag-gated test tenant (tech-lead doc 2.10 rule 6, A4). | `prod.env:169-170`; owner via chat, 7 Dec | | OPEN |
| D-2 | Prod was deployed before the SEC-01 sign-off (tech-lead doc: no deploy until signed off, except security fixes). | **[log]** 7 migrate-job runs on 7-9 Dec: 7 Dec 14:45 and 17:00, 8 Dec 09:44 and 13:27, 9 Dec 12:22, 13:25 and 16:05 UTC | | OPEN |
| D-3 | Module order: M2-M5 work merged while the M1 gate is red (tech-lead doc section 6: no module N+1 PR merges before module N's gate is green). | Merged while the M1 gate is open: M2-01 (pipeline #25), M3-05, M4-02, M5-02 and M5-03 (backend #239) | | OPEN |

## Verified OK [repo]

- **CORS** (`apps/api/app/api/cors.py`): exact origins, `allow_credentials=False`, methods and
  headers allow-listed. Boot refuses `*`, http, loopback, a path or a trailing slash outside local
  (`app/core/config.py`).
- **No secrets in env files.** `prod.env` holds public IDs only (the LWA, Google OAuth and SP-API
  app client IDs). Secrets come from Secret Manager, bound per secret per role (`deploy.sh:52-60`),
  and are entered without echo. The pipeline deploy key goes in as a build secret, never into an
  image layer.
- **Least-privilege identities** (`deploy.sh` `setup_accounts`, `setup_kms`): the API may only
  encrypt OAuth tokens, the worker may encrypt and decrypt, the MFA key belongs to the API.
  Buckets use uniform access and public-access prevention, except the public image bucket (F-9).
- **API hardening:** Swagger and the OpenAPI document are off in prod (`main.py:44`); the staff
  admin never mounts in production (`main.py:73`); JWT HS256, 30-minute TTL, pinned audience;
  boot refuses weak or committed secrets; HSTS; login rate limits and lockout; the edge client-IP
  header is trusted only after origin auth.
- **SSRF:** seller photo and PTD fetches pass `is_public_address`
  (`app/core/public_address.py`), which refuses metadata, private, CGNAT and tunnel ranges; each
  connection is pinned to the vetted IP and every redirect hop is checked again.
- **CI on a public repo:** workflows use `permissions: {}`, actions pinned by SHA,
  `persist-credentials: false`, no secrets and no `pull_request_target`. gitleaks runs on every PR,
  every push to `main` and nightly over the full history; `pip-audit` runs nightly.

## What a public repo exposes (for the visibility decision)

The prod topology (project, region, service accounts, buckets, KMS keys, Cloud SQL instance and job
names, the run.app origin, the edge design); public client IDs, which help a convincing phishing
consent page; live flags, budgets and rate limits, which help plan a budget-exhaustion attempt;
the security posture docs; contributors' commit email addresses. Not exposed: no secret values,
database credentials, tokens, seller IDs or seller data were found in tracked files or history.

## Not covered yet

- gitleaks over `ai-marketplace-os-web` and `mkos-pipeline`, and over `git clone --mirror` copies
  of all three repos (to reach `refs/pull/*` and deleted branches): `gitleaks git --redact
  --log-opts="--all" .` in each.
- The **[live?]** reads: 2-Step Verification on the GCP owner account, a second GCP admin, GitHub
  org 2FA, the public image bucket's IAM, the `INITIAL_PASSWORD_*` secret.
- Ashish's part: contract, auth and RBAC review, branch protection and CODEOWNERS.

## Owner decisions

- **O-1** Repo visibility: private (loses free branch protection unless the org buys Team), or
  public with branch protection on now.
- **O-2** D-1 to D-3: accept as recorded deviations, or act (for D-1: a pilot list).
- **O-3** OK for the security-fix deploys: F-5 alerting, F-6 and F-7 config cleanups.
- **O-4** History rewrite for F-3 and F-13: yes or no. It does not reach existing clones or forks.

## Sign-off

| Role | Name | Date | Decision |
|---|---|---|---|
| Tech lead (SEC-01 sign-off) | Ashish | | |
| Backend and prod config | Yash | | |
| Owner decisions O-1 to O-4 recorded | | | |
