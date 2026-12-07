-- 0042/02_evaluation_checks.up.sql (V2 M1-03; Week 1 plan TL:453): one listing-health check per
-- marketplace, category and `checks_version` (the TL:453 fields), versioned with its dimensions.
-- `owner_check_id` names the check that takes the penalty for a finding this check also sees
-- (TL:163; NULL = the check owns its own findings). `severity_rule` and `applicability` stay loose
-- JSON objects until the M1-04 seed fills them, each capped at 16 KiB.
CREATE TABLE public.evaluation_checks (
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  marketplace text NOT NULL,
  category text NOT NULL,
  checks_version integer NOT NULL,
  check_id text NOT NULL,
  dimension text NOT NULL,
  name text NOT NULL,
  weight numeric(6, 3) NOT NULL,
  check_type text NOT NULL,
  required_inputs text[] NOT NULL DEFAULT '{}'::text[],
  severity_rule jsonb,
  hard_gate boolean NOT NULL,
  owner_check_id text,
  evidence_required boolean NOT NULL DEFAULT true,
  remediation_route text,
  applicability jsonb,
  effective_from timestamptz NOT NULL,
  is_current boolean NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_evaluation_checks PRIMARY KEY (id),
  CONSTRAINT uq_evaluation_checks_key UNIQUE (marketplace, category, checks_version, check_id),
  CONSTRAINT fk_evaluation_checks_dimension
    FOREIGN KEY (marketplace, category, checks_version, dimension)
    REFERENCES public.evaluation_dimensions (marketplace, category, checks_version, dimension),
  CONSTRAINT ck_evaluation_checks_marketplace CHECK (marketplace IN ('amazon', 'flipkart')),
  CONSTRAINT ck_evaluation_checks_category CHECK (char_length(category) BETWEEN 1 AND 64),
  CONSTRAINT ck_evaluation_checks_checks_version CHECK (checks_version >= 1),
  CONSTRAINT ck_evaluation_checks_check_id CHECK (check_id ~ '^[TSAKC][0-9]{2}$'),
  CONSTRAINT ck_evaluation_checks_dimension CHECK (dimension IN ('T', 'S', 'A', 'K', 'C')),
  -- a check's id names its dimension (T01 is a T check)
  CONSTRAINT ck_evaluation_checks_letter CHECK (left(check_id, 1) = dimension),
  CONSTRAINT ck_evaluation_checks_name CHECK (char_length(name) BETWEEN 1 AND 200),
  CONSTRAINT ck_evaluation_checks_weight CHECK (weight >= 0 AND weight <= 100),
  CONSTRAINT ck_evaluation_checks_check_type CHECK (check_type IN ('code', 'judge', 'code_judge')),
  CONSTRAINT ck_evaluation_checks_required_inputs CHECK (cardinality(required_inputs) <= 20),
  CONSTRAINT ck_evaluation_checks_owner_check_id
    CHECK (owner_check_id ~ '^[TSAKC][0-9]{2}$' AND owner_check_id <> check_id),
  CONSTRAINT ck_evaluation_checks_remediation_route
    CHECK (char_length(remediation_route) BETWEEN 1 AND 40),
  CONSTRAINT ck_evaluation_checks_severity_rule CHECK (
    jsonb_typeof(severity_rule) = 'object' AND pg_column_size(severity_rule) <= 16384
  ),
  CONSTRAINT ck_evaluation_checks_applicability CHECK (
    jsonb_typeof(applicability) = 'object' AND pg_column_size(applicability) <= 16384
  )
);

CREATE UNIQUE INDEX uq_evaluation_checks_current
  ON public.evaluation_checks (marketplace, category, check_id) WHERE is_current;
