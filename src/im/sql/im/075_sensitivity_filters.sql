-- Per-view / MCP sensitivity category filters, in-place vulgarity redaction, and probabilities on pub.sensitivity
-- (ROADMAP-v2 §4, "Removing sensitive elements").
--
-- Sensitivity filter preferences are stored as append-only feedback events (`sensitivity_filter`), so `lattice_app`
-- can update them from `/sensitivity` and the latest event per scope wins (`pub.sensitivity_settings`).
-- Default demo mode hides all sensitive categories except `profanity` (redacted in place instead of hiding the whole
-- card unless `profanity` is also checked in demo's hide list) plus manual owner marks (`hide_manual = true`).

CREATE FUNCTION im.sensitivity_filter_ok(p jsonb) RETURNS boolean LANGUAGE sql IMMUTABLE SECURITY DEFINER
SET search_path = pg_catalog, im
AS $$
SELECT CASE
  WHEN p IS NULL OR jsonb_typeof(p) <> 'object' THEN false
  WHEN NOT (coalesce(p->>'scope', '') ~
    '^(web|demo|mcp|view:(feed|sky|trails|echoes|threads|apart|crossroads|tree|grid|lenses|analogies|tensions))$')
    THEN false
  WHEN p ? 'inherit' THEN
    coalesce((p->>'scope') LIKE 'view:%', false)
    AND coalesce(p->'inherit' = 'true'::jsonb, false)
    AND NOT EXISTS (SELECT 1 FROM jsonb_object_keys(p) k WHERE k NOT IN ('scope', 'inherit'))
  ELSE
    NOT EXISTS (SELECT 1 FROM jsonb_object_keys(p) k
                WHERE k NOT IN ('scope', 'hide', 'redact_profanity', 'hide_manual'))
    AND coalesce(jsonb_typeof(p->'hide'), '') = 'array'
    AND coalesce(p->'hide' <@
      '["profanity", "sex", "gender_politics", "politics", "drugs", "offensive", "violence", "private_person"]'::jsonb,
      false)
    AND coalesce(jsonb_typeof(p->'redact_profanity'), '') = 'boolean'
    AND (NOT p ? 'hide_manual' OR coalesce(jsonb_typeof(p->'hide_manual'), '') = 'boolean')
END
$$;

ALTER TABLE pub.feedback_events DROP CONSTRAINT feedback_events_kind_check;
ALTER TABLE pub.feedback_events ADD CONSTRAINT feedback_events_kind_check CHECK (kind IN (
  'star', 'unstar', 'keep', 'discard', 'link', 'unlink', 'pin_theme', 'unpin_theme', 'rename_theme', 'reject_theme',
  'item_keep', 'item_discard', 'item_star', 'idea_correct', 'idea_note', 'idea_compare', 'digest_star',
  'digest_dismiss', 'idea_add', 'merge_theme', 'split_theme', 'file_idea', 'unfile_idea', 'idea_sensitive',
  'theme_sensitive', 'vocab_add', 'vocab_remove', 'idea_keep', 'idea_unkeep', 'idea_dismiss', 'idea_distinct',
  'demo_on', 'demo_off', 'lens_add', 'lens_edit', 'lens_state', 'lens_pin', 'lens_unpin', 'board_place',
  'board_remove', 'item_reading', 'analogy_promote', 'analogy_dismiss', 'sensitivity_filter'));
ALTER TABLE pub.feedback_events ADD CONSTRAINT feedback_events_sensitivity_filter CHECK (
  kind <> 'sensitivity_filter' OR (
    idea_id IS NULL AND other_idea_id IS NULL AND theme_id IS NULL AND im.sensitivity_filter_ok(payload)));

-- Keep 071's first five columns unchanged; append Jev's per-category probabilities for /sensitivity review.
CREATE OR REPLACE VIEW pub.sensitivity AS
WITH idea_marks AS (
  SELECT DISTINCT ON (f.idea_id) f.idea_id AS id, (f.payload->>'sensitive')::boolean AS sensitive
  FROM pub.feedback_events f WHERE f.kind = 'idea_sensitive' ORDER BY f.idea_id, f.event_id DESC
), theme_marks AS (
  SELECT DISTINCT ON (f.theme_id) f.theme_id AS id, (f.payload->>'sensitive')::boolean AS sensitive
  FROM pub.feedback_events f WHERE f.kind = 'theme_sensitive' AND f.theme_id IS NOT NULL
  ORDER BY f.theme_id, f.event_id DESC
), both_kinds AS (
  SELECT 'idea' AS kind, x.idea_id AS id, m.sensitive AS mine, s.categories, s.probabilities
  FROM im.idea_text x LEFT JOIN idea_marks m ON m.id = x.idea_id LEFT JOIN im.idea_sensitivity s USING (idea_id)
  UNION ALL
  SELECT 'theme', l.lens_id, m.sensitive, s.categories, s.probabilities
  FROM im.lenses l LEFT JOIN theme_marks m ON m.id = l.lens_id LEFT JOIN im.lens_sensitivity s USING (lens_id)
  WHERE l.state <> 'archived'
)
SELECT kind, id, coalesce(mine, cardinality(categories) > 0) AS sensitive, coalesce(categories, '{}') AS categories,
       CASE WHEN mine IS NOT NULL THEN 'owner' ELSE 'model' END AS "by",
       coalesce(probabilities, '{}'::jsonb) AS probabilities
FROM both_kinds
WHERE mine IS NOT NULL OR cardinality(categories) > 0;

CREATE VIEW pub.sensitivity_settings AS
WITH latest AS (
  SELECT DISTINCT ON (f.payload->>'scope')
         f.payload->>'scope' AS scope, f.payload, f.at
  FROM pub.feedback_events f
  WHERE f.kind = 'sensitivity_filter'
  ORDER BY f.payload->>'scope', f.event_id DESC
)
SELECT l.scope,
       ARRAY(SELECT jsonb_array_elements_text(coalesce(l.payload->'hide', '[]'::jsonb))) AS hide,
       (l.payload->>'redact_profanity')::boolean AS redact_profanity,
       coalesce((l.payload->>'hide_manual')::boolean, l.scope = 'demo') AS hide_manual,
       l.at AS updated_at
FROM latest l
WHERE NOT coalesce((l.payload->>'inherit')::boolean, false);

-- Demo mode hidden ideas and themes: driven by pub.sensitivity_settings (scope = 'demo'), defaulting to hiding
-- everything except profanity (which is redacted in place) plus manual owner marks. Owner sensitive=false always wins.
CREATE OR REPLACE VIEW pub.demo_hidden_ideas AS
WITH cfg AS (
  SELECT coalesce((SELECT s.hide FROM pub.sensitivity_settings s WHERE s.scope = 'demo'),
                  ARRAY['sex', 'gender_politics', 'politics', 'drugs', 'offensive', 'violence', 'private_person'])
           AS hide,
         coalesce((SELECT s.hide_manual FROM pub.sensitivity_settings s WHERE s.scope = 'demo'), true) AS hide_manual
)
SELECT s.id AS idea_id
FROM pub.sensitivity s, cfg
WHERE s.kind = 'idea'
  AND (
    (s."by" = 'owner' AND s.sensitive AND (
      cfg.hide_manual OR EXISTS (
        SELECT 1 FROM unnest(s.categories) u(c)
        WHERE CASE u.c WHEN 'racism' THEN 'offensive' WHEN 'political_extremism' THEN 'politics' ELSE u.c END
              = ANY(cfg.hide))))
    OR (s."by" <> 'owner' AND EXISTS (
      SELECT 1 FROM unnest(s.categories) u(c)
      WHERE CASE u.c WHEN 'racism' THEN 'offensive' WHEN 'political_extremism' THEN 'politics' ELSE u.c END
            = ANY(cfg.hide))));

CREATE OR REPLACE VIEW pub.demo_themes AS
WITH cfg AS (
  SELECT coalesce((SELECT s.hide FROM pub.sensitivity_settings s WHERE s.scope = 'demo'),
                  ARRAY['sex', 'gender_politics', 'politics', 'drugs', 'offensive', 'violence', 'private_person'])
           AS hide,
         coalesce((SELECT s.hide_manual FROM pub.sensitivity_settings s WHERE s.scope = 'demo'), true) AS hide_manual
)
SELECT t.* FROM pub.themes t
WHERE t.theme_id NOT IN (
  SELECT s.id FROM pub.sensitivity s, cfg
  WHERE s.kind = 'theme'
    AND (
      (s."by" = 'owner' AND s.sensitive AND (
        cfg.hide_manual OR EXISTS (
          SELECT 1 FROM unnest(s.categories) u(c)
          WHERE CASE u.c WHEN 'racism' THEN 'offensive' WHEN 'political_extremism' THEN 'politics' ELSE u.c END
                = ANY(cfg.hide))))
      OR (s."by" <> 'owner' AND EXISTS (
        SELECT 1 FROM unnest(s.categories) u(c)
        WHERE CASE u.c WHEN 'racism' THEN 'offensive' WHEN 'political_extremism' THEN 'politics' ELSE u.c END
              = ANY(cfg.hide)))));

GRANT SELECT ON pub.sensitivity, pub.sensitivity_settings, pub.demo_hidden_ideas, pub.demo_themes
  TO im_reader, lattice_app;
