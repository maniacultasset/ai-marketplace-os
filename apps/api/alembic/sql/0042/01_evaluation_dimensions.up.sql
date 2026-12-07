-- 0042/01_evaluation_dimensions.up.sql (V2 M1-03; Week 1 plan TL:453): the listing-health dimension
-- weights per marketplace, category and `checks_version`, versioned like `category_templates`
-- (0003): a weight change is a new `checks_version`, and `is_current` moves to it. A platform table:
-- no tenant_id, no RLS, read by every app role, written only by the `checks load` CLI as migrator.
-- No rule on the sum of a version's weights: the seed validator owns it (the founder weights sum
-- to 100.1 and the engine divides by the sum).
CREATE TABLE public.evaluation_dimensions (
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  marketplace text NOT NULL,
  category text NOT NULL,
  checks_version integer NOT NULL,
  dimension text NOT NULL,
  name text NOT NULL,
  weight numeric(6, 3) NOT NULL,
  effective_from timestamptz NOT NULL,
  is_current boolean NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT pk_evaluation_dimensions PRIMARY KEY (id),
  -- the composite target of evaluation_checks' dimension FK
  CONSTRAINT uq_evaluation_dimensions_key
    UNIQUE (marketplace, category, checks_version, dimension),
  CONSTRAINT ck_evaluation_dimensions_marketplace CHECK (marketplace IN ('amazon', 'flipkart')),
  CONSTRAINT ck_evaluation_dimensions_category CHECK (char_length(category) BETWEEN 1 AND 64),
  CONSTRAINT ck_evaluation_dimensions_checks_version CHECK (checks_version >= 1),
  -- no `I`: image checks are V3
  CONSTRAINT ck_evaluation_dimensions_dimension CHECK (dimension IN ('T', 'S', 'A', 'K', 'C')),
  CONSTRAINT ck_evaluation_dimensions_name CHECK (char_length(name) BETWEEN 1 AND 120),
  CONSTRAINT ck_evaluation_dimensions_weight CHECK (weight > 0 AND weight <= 100)
);

CREATE UNIQUE INDEX uq_evaluation_dimensions_current
  ON public.evaluation_dimensions (marketplace, category, dimension) WHERE is_current;
