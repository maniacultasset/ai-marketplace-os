-- 0042/12_vocab_checks.down.sql (local and CI only): refuses while any row holds a V2 value, then
-- restores each head list (0002, 0003, 0036/02, 0040/02).
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM public.job_runs
              WHERE kind IN ('health_scan', 'monitor_pass') OR queue = 'scan'
                 OR entity_type IN ('health_scan', 'optimization_version', 'monitor_pass',
                                    'catalog_import', 'import_draft', 'competitor_refresh',
                                    'fee_estimate'))
     OR EXISTS (SELECT 1 FROM public.agent_runs
                 WHERE agent_name = 'health' OR trigger = 'evaluate'
                    OR run_reason = 'health_fix')
     OR EXISTS (SELECT 1 FROM public.listing_issues WHERE source IN ('health', 'monitor'))
     OR EXISTS (SELECT 1 FROM public.validation_runs WHERE source IN ('health', 'monitor')) THEN
    RAISE EXCEPTION '0042 downgrade refused: V2 vocabulary values exist'
      USING ERRCODE = 'GRD01';
  END IF;
END
$$;
ALTER TABLE public.agent_runs DROP CONSTRAINT ck_agent_runs_agent_name;
ALTER TABLE public.agent_runs ADD CONSTRAINT ck_agent_runs_agent_name CHECK (agent_name IN (
  'content', 'keyword', 'attribute', 'image', 'correction', 'embedding', 'quality'
));
ALTER TABLE public.agent_runs DROP CONSTRAINT ck_agent_runs_trigger;
ALTER TABLE public.agent_runs ADD CONSTRAINT ck_agent_runs_trigger
  CHECK (trigger IN ('generate', 'correct', 'embed', 'vision'));
ALTER TABLE public.agent_runs DROP CONSTRAINT ck_agent_runs_run_reason;
ALTER TABLE public.agent_runs ADD CONSTRAINT ck_agent_runs_run_reason CHECK (
  run_reason IS NULL
  OR run_reason IN ('generate', 'regenerate', 'section_regenerate', 'answers_applied',
                    'resolution')
);
ALTER TABLE public.listing_issues DROP CONSTRAINT ck_listing_issues_source;
ALTER TABLE public.listing_issues ADD CONSTRAINT ck_listing_issues_source CHECK (source IN (
  'schema', 'rules_engine', 'vision_model', 'amazon_adapter', 'flipkart_adapter'
));
ALTER TABLE public.validation_runs DROP CONSTRAINT ck_validation_runs_source;
ALTER TABLE public.validation_runs ADD CONSTRAINT ck_validation_runs_source CHECK (source IN (
  'schema', 'rules_engine', 'vision_model', 'ai_model', 'amazon_adapter', 'flipkart_adapter',
  'system'
));
ALTER TABLE public.job_runs DROP CONSTRAINT ck_job_runs_kind;
ALTER TABLE public.job_runs ADD CONSTRAINT ck_job_runs_kind CHECK (kind IN (
  'listing_generate', 'listing_publish', 'listing_status_sync', 'bulk_import',
  'image_compliance', 'brand_embed'
));
ALTER TABLE public.job_runs DROP CONSTRAINT ck_job_runs_queue;
ALTER TABLE public.job_runs ADD CONSTRAINT ck_job_runs_queue CHECK (queue IN ('default', 'publish'));
ALTER TABLE public.job_runs DROP CONSTRAINT ck_job_runs_entity_type;
ALTER TABLE public.job_runs ADD CONSTRAINT ck_job_runs_entity_type
  CHECK (entity_type IN (
    'listing', 'import', 'image', 'brand_document', 'image_candidate', 'size_chart_read',
    'error_proposal', 'category_suggestion', 'column_map', 'photo_facts_read', 'photo_match',
    'photo_links'
  ));
