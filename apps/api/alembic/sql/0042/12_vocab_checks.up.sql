-- 0042/12_vocab_checks.up.sql (V2 M1-03; contract 3.0.0, a recorded out-of-window MAJOR, user via
-- chat 2026-12-05, v2-0 CODE-PLAN A2, A11): each CHECK is the head's list plus the V2 members,
-- dropped, re-added NOT VALID, then validated (SHARE UPDATE EXCLUSIVE; existing rows already
-- hold V1 values). The revision that last set each list is named beside it.
-- agent_runs (0002): the listing-health engine is agent `health`, trigger `evaluate`.
ALTER TABLE public.agent_runs DROP CONSTRAINT IF EXISTS ck_agent_runs_agent_name;
ALTER TABLE public.agent_runs ADD CONSTRAINT ck_agent_runs_agent_name CHECK (agent_name IN (
  'content', 'keyword', 'attribute', 'image', 'correction', 'embedding', 'quality', 'health'
)) NOT VALID;
ALTER TABLE public.agent_runs VALIDATE CONSTRAINT ck_agent_runs_agent_name;
ALTER TABLE public.agent_runs DROP CONSTRAINT IF EXISTS ck_agent_runs_trigger;
ALTER TABLE public.agent_runs ADD CONSTRAINT ck_agent_runs_trigger
  CHECK (trigger IN ('generate', 'correct', 'embed', 'vision', 'evaluate')) NOT VALID;
ALTER TABLE public.agent_runs VALIDATE CONSTRAINT ck_agent_runs_trigger;
-- agent_runs.run_reason (0036/02_agent_run_reason): `health_fix`, a proposed fix's model call
-- (v2-5 CR2)
ALTER TABLE public.agent_runs DROP CONSTRAINT IF EXISTS ck_agent_runs_run_reason;
ALTER TABLE public.agent_runs ADD CONSTRAINT ck_agent_runs_run_reason CHECK (
  run_reason IS NULL
  OR run_reason IN ('generate', 'regenerate', 'section_regenerate', 'answers_applied',
                    'resolution', 'health_fix')
) NOT VALID;
ALTER TABLE public.agent_runs VALIDATE CONSTRAINT ck_agent_runs_run_reason;
-- listing_issues.source (0002): the Inbox mirror of a scan or a monitoring finding (v2-3, v2-4)
ALTER TABLE public.listing_issues DROP CONSTRAINT IF EXISTS ck_listing_issues_source;
ALTER TABLE public.listing_issues ADD CONSTRAINT ck_listing_issues_source CHECK (source IN (
  'schema', 'rules_engine', 'vision_model', 'amazon_adapter', 'flipkart_adapter', 'health',
  'monitor'
)) NOT VALID;
ALTER TABLE public.listing_issues VALIDATE CONSTRAINT ck_listing_issues_source;
-- validation_runs.source (0002): every ErrorSource value (CANON-ADDENDUM §19)
ALTER TABLE public.validation_runs DROP CONSTRAINT IF EXISTS ck_validation_runs_source;
ALTER TABLE public.validation_runs ADD CONSTRAINT ck_validation_runs_source CHECK (source IN (
  'schema', 'rules_engine', 'vision_model', 'ai_model', 'amazon_adapter', 'flipkart_adapter',
  'system', 'health', 'monitor'
)) NOT VALID;
ALTER TABLE public.validation_runs VALIDATE CONSTRAINT ck_validation_runs_source;
-- job_runs.kind and .queue (0003): both V2 kinds run on the `scan` queue (13)
ALTER TABLE public.job_runs DROP CONSTRAINT IF EXISTS ck_job_runs_kind;
ALTER TABLE public.job_runs ADD CONSTRAINT ck_job_runs_kind CHECK (kind IN (
  'listing_generate', 'listing_publish', 'listing_status_sync', 'bulk_import',
  'image_compliance', 'brand_embed', 'health_scan', 'monitor_pass'
)) NOT VALID;
ALTER TABLE public.job_runs VALIDATE CONSTRAINT ck_job_runs_kind;
ALTER TABLE public.job_runs DROP CONSTRAINT IF EXISTS ck_job_runs_queue;
ALTER TABLE public.job_runs ADD CONSTRAINT ck_job_runs_queue
  CHECK (queue IN ('default', 'publish', 'scan')) NOT VALID;
ALTER TABLE public.job_runs VALIDATE CONSTRAINT ck_job_runs_queue;
-- job_runs.entity_type (0040/02_job_entity_type; 0041 leaves it alone): the seven V2 entity
-- types (O4): `health_scan` (entity = the pre-drawn scan id) and `optimization_version` (kind
-- health_scan), `monitor_pass` (kind monitor_pass), `catalog_import`, `import_draft`,
-- `competitor_refresh` and `fee_estimate` (kind bulk_import).
ALTER TABLE public.job_runs DROP CONSTRAINT IF EXISTS ck_job_runs_entity_type;
ALTER TABLE public.job_runs ADD CONSTRAINT ck_job_runs_entity_type
  CHECK (entity_type IN (
    'listing', 'import', 'image', 'brand_document', 'image_candidate', 'size_chart_read',
    'error_proposal', 'category_suggestion', 'column_map', 'photo_facts_read', 'photo_match',
    'photo_links',
    'health_scan', 'optimization_version', 'monitor_pass', 'catalog_import', 'import_draft',
    'competitor_refresh', 'fee_estimate'
  ))
  NOT VALID;
ALTER TABLE public.job_runs VALIDATE CONSTRAINT ck_job_runs_entity_type;
