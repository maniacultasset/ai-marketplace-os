-- 0046/07_batch_items.up.sql (Week 1 v1.1 item 5; DOC:302-305, 508): one row per bulk-draft item
-- (a product on a marketplace) of a `generate` batch: its state, why it was skipped, its error
-- (temporary or permanent), its tries, its backoff time and its cost. `job_runs` is pruned after
-- 90/180 days while batches are kept, so without these rows a batch's failed-rows list and its
-- cost per row would disappear. Batches made before 0046 have no items (reads fall back to the
-- batch counts).
-- `attempts` has no upper bound here: the retry limit lives in code (DOC:303, not yet confirmed),
-- and "retry failed only" adds tries. `job_run_id` is a soft reference (job_runs is hot and pruned).
-- The FKs to listings and products are added last (10_late_fks); deleting a listing (the account
-- purge) clears only `listing_id`.
CREATE TABLE public.batch_items (
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL,
  batch_id uuid NOT NULL,
  position integer NOT NULL,
  product_id uuid NOT NULL,
  marketplace text NOT NULL,
  state text NOT NULL DEFAULT 'queued',
  skip_reason text,
  error_code text,
  retryable boolean,
  message text,
  listing_id uuid,
  job_run_id uuid,
  attempts smallint NOT NULL DEFAULT 0,
  next_attempt_at timestamptz,
  cost_usd numeric(12, 6) NOT NULL DEFAULT 0,
  finished_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_batch_items PRIMARY KEY (id),
  CONSTRAINT uq_batch_items_tenant_id_id UNIQUE (tenant_id, id),
  CONSTRAINT uq_batch_items_position UNIQUE (tenant_id, batch_id, position),
  -- an idempotent insert (ON CONFLICT DO NOTHING)
  CONSTRAINT uq_batch_items_item UNIQUE (tenant_id, batch_id, product_id, marketplace),
  CONSTRAINT fk_batch_items_tenant_id_tenants FOREIGN KEY (tenant_id)
    REFERENCES public.tenants (id) ON DELETE CASCADE,
  -- NO ACTION: batches are deleted only by the tenant purge, after their items
  CONSTRAINT fk_batch_items_batch_id FOREIGN KEY (tenant_id, batch_id)
    REFERENCES public.batches (tenant_id, id),
  -- the 0045 cap: a generate batch holds at most 20,000 items
  CONSTRAINT ck_batch_items_position CHECK (position BETWEEN 0 AND 19999),
  -- each item becomes a V1 listing, so the V1 marketplaces only
  CONSTRAINT ck_batch_items_marketplace CHECK (marketplace IN ('amazon', 'flipkart')),
  CONSTRAINT ck_batch_items_state
    CHECK (state IN ('queued', 'drafting', 'drafted', 'failed', 'skipped')),
  CONSTRAINT ck_batch_items_skip_reason CHECK (skip_reason ~ '^[a-z][a-z0-9_]{0,63}$'),
  CONSTRAINT ck_batch_items_skipped CHECK ((state = 'skipped') = (skip_reason IS NOT NULL)),
  CONSTRAINT ck_batch_items_error_code CHECK (error_code ~ '^[A-Z][A-Z0-9_]{1,63}$'),
  CONSTRAINT ck_batch_items_failed CHECK (state <> 'failed' OR error_code IS NOT NULL),
  CONSTRAINT ck_batch_items_retryable CHECK (retryable IS NULL OR error_code IS NOT NULL),
  CONSTRAINT ck_batch_items_message CHECK (char_length(message) BETWEEN 1 AND 1000),
  CONSTRAINT ck_batch_items_attempts CHECK (attempts >= 0),
  CONSTRAINT ck_batch_items_drafting CHECK (state <> 'drafting' OR attempts >= 1),
  CONSTRAINT ck_batch_items_next_attempt_at
    CHECK (next_attempt_at IS NULL OR state = 'queued'),
  CONSTRAINT ck_batch_items_cost_usd CHECK (cost_usd >= 0 AND cost_usd <> 'NaN'),
  CONSTRAINT ck_batch_items_finished_at
    CHECK ((finished_at IS NOT NULL) = (state IN ('drafted', 'failed', 'skipped')))
);

-- resume, the failed-rows report and CSV, counts
CREATE INDEX ix_batch_items_state ON public.batch_items (tenant_id, batch_id, state, position);
-- the terminal-hook lookup
CREATE INDEX ix_batch_items_job ON public.batch_items (tenant_id, job_run_id)
  WHERE job_run_id IS NOT NULL;
-- the listing delete's SET NULL
CREATE INDEX ix_batch_items_listing ON public.batch_items (tenant_id, listing_id)
  WHERE listing_id IS NOT NULL;
-- the backoff sweep
CREATE INDEX ix_batch_items_retry ON public.batch_items (tenant_id, next_attempt_at)
  WHERE state = 'queued' AND next_attempt_at IS NOT NULL;

CREATE TRIGGER set_updated_at BEFORE UPDATE ON public.batch_items
  FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

-- app_rw: SELECT, INSERT and the item's progress columns; only the purges delete
REVOKE UPDATE, DELETE, TRUNCATE ON public.batch_items FROM app_rw;
GRANT UPDATE (state, skip_reason, error_code, retryable, message, listing_id, job_run_id,
              attempts, next_attempt_at, cost_usd, finished_at, updated_at)
  ON public.batch_items TO app_rw;
-- the read roles: everything but the seller-facing message
GRANT SELECT (id, tenant_id, batch_id, position, product_id, marketplace, state, skip_reason,
              error_code, retryable, listing_id, job_run_id, attempts, next_attempt_at,
              cost_usd, finished_at, created_at, updated_at)
  ON public.batch_items TO app_ro, app_platform_ro;

ALTER TABLE public.batch_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.batch_items FORCE ROW LEVEL SECURITY;
CREATE POLICY t_tenant ON public.batch_items TO app_rw
  USING (tenant_id = (SELECT public.app_tenant_id()))
  WITH CHECK (tenant_id = (SELECT public.app_tenant_id()));
CREATE POLICY t_platform ON public.batch_items FOR SELECT TO app_platform_ro, app_ro
  USING ((current_user IN ('app_platform_ro', 'app_ro')));
CREATE POLICY t_migrator ON public.batch_items TO migrator USING (true) WITH CHECK (true);
