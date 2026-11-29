-- Cross-topic Tensions feed (ROADMAP-v2 §4, "Tensions"):
--
-- im.tensions stores pairs of non-dismissed Syntheses, Pinned, and Canonical cards in tension across topics.
-- Accepting a tension from /tensions writes both a `link` feedback event (making it a real edge in
-- im.shown_connections / pub.card_links) and `tension_accept`, so `pub.card_links.kinds` gains `'tension'`.
-- Dismissing writes `tension_dismiss`. Both go through pub.feedback_events so lattice_app never writes to im.*.

CREATE TABLE im.tensions (
  tension_id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  a            uuid NOT NULL REFERENCES im.ideas(idea_id) ON DELETE CASCADE,
  b            uuid NOT NULL REFERENCES im.ideas(idea_id) ON DELETE CASCADE,
  kind         text NOT NULL CHECK (kind IN ('contradiction', 'trade_off', 'change_of_mind', 'competing_pulls')),
  title        text NOT NULL,
  why          text NOT NULL,
  segment_ids  uuid[] NOT NULL DEFAULT '{}',
  method       text NOT NULL,
  card_count   int NOT NULL,
  egress_id    bigint NOT NULL REFERENCES im.egress_log(egress_id) ON DELETE CASCADE,
  created_at   timestamptz NOT NULL DEFAULT now(),
  CHECK (a < b),
  UNIQUE (a, b)
);

CREATE INDEX tensions_b_idx ON im.tensions (b);
CREATE INDEX tensions_segments_idx ON im.tensions USING gin (segment_ids);

ALTER TABLE pub.feedback_events DROP CONSTRAINT feedback_events_kind_check;
ALTER TABLE pub.feedback_events ADD CONSTRAINT feedback_events_kind_check CHECK (kind IN (
  'star', 'unstar', 'keep', 'discard', 'link', 'unlink', 'pin_theme', 'unpin_theme', 'rename_theme', 'reject_theme',
  'item_keep', 'item_discard', 'item_star', 'idea_correct', 'idea_note', 'idea_compare', 'digest_star',
  'digest_dismiss', 'idea_add', 'merge_theme', 'split_theme', 'file_idea', 'unfile_idea', 'idea_sensitive',
  'theme_sensitive', 'vocab_add', 'vocab_remove', 'idea_keep', 'idea_unkeep', 'idea_dismiss', 'idea_distinct',
  'demo_on', 'demo_off', 'lens_add', 'lens_edit', 'lens_state', 'lens_pin', 'lens_unpin', 'board_place',
  'board_remove', 'item_reading', 'analogy_promote', 'analogy_dismiss', 'sensitivity_filter',
  'tension_accept', 'tension_dismiss'));
ALTER TABLE pub.feedback_events ADD CONSTRAINT feedback_events_tension CHECK (
  kind NOT IN ('tension_accept', 'tension_dismiss') OR (
    idea_id IS NULL AND other_idea_id IS NULL AND theme_id IS NULL
    AND coalesce(im.is_uuid(payload->>'tension_id'), false)));

-- Must NOT read pub.cards or pub.card_links (pub.cards reads pub.card_links, and pub.card_links reads pub.tensions).
CREATE VIEW pub.tensions AS
SELECT t.tension_id, t.a, t.b, t.kind, t.title, t.why, t.created_at,
       CASE WHEN f.kind = 'tension_accept' THEN 'accepted'
            WHEN f.kind = 'tension_dismiss' THEN 'dismissed'
            ELSE 'pending' END AS status
FROM im.tensions t
LEFT JOIN LATERAL (
  SELECT fe.kind FROM pub.feedback_events fe
  WHERE fe.kind IN ('tension_accept', 'tension_dismiss')
    AND fe.payload->>'tension_id' = t.tension_id::text
  ORDER BY fe.event_id DESC LIMIT 1
) f ON true
WHERE NOT EXISTS (SELECT 1 FROM im.idea_merges m WHERE m.other_id IN (t.a, t.b));

CREATE OR REPLACE VIEW pub.card_links AS
WITH base AS (
  SELECT s.a, s.b, s.kind, s.method,
         coalesce((SELECT array_agg(k.kind ORDER BY k.kind) FROM im.connection_kinds k WHERE k.a = s.a AND k.b = s.b),
                  '{}') AS kinds
  FROM im.shown_connections s
)
SELECT b.a, b.b, b.kind, b.method,
       CASE WHEN EXISTS (SELECT 1 FROM pub.tensions t WHERE t.a = b.a AND t.b = b.b AND t.status = 'accepted')
                 AND NOT ('tension' = ANY(b.kinds))
            THEN ARRAY(SELECT x FROM unnest(array_append(b.kinds, 'tension')) x ORDER BY x)
            ELSE b.kinds END AS kinds
FROM base b;

CREATE VIEW pub.demo_tensions AS
SELECT t.* FROM pub.tensions t
WHERE NOT EXISTS (
  SELECT 1 FROM pub.demo_cards c
  WHERE c.idea_id IN (t.a, t.b) AND c.redacted
);

GRANT SELECT ON pub.tensions, pub.demo_tensions TO im_reader, lattice_app;
