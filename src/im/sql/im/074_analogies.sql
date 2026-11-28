-- Live Analogies feed (decision 0010: an analogy is a lens, not a connection).
--
-- im.analogies stores cross-topic structural analogies proposed across Syntheses, Pinned, and Canonical cards.
-- Promoting one writes a lens_add + analogy_promote event; dismissing writes analogy_dismiss. Both go through
-- pub.feedback_events so lattice_app never writes to im.* directly.

CREATE TABLE im.analogies (
  analogy_id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name         text NOT NULL,
  definition   text NOT NULL,
  why          text NOT NULL,
  card_ids     uuid[] NOT NULL,
  segment_ids  uuid[] NOT NULL DEFAULT '{}',
  method       text NOT NULL,
  card_count   int NOT NULL,
  egress_id    bigint NOT NULL REFERENCES im.egress_log(egress_id) ON DELETE CASCADE,
  created_at   timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE pub.feedback_events DROP CONSTRAINT feedback_events_kind_check;
ALTER TABLE pub.feedback_events ADD CONSTRAINT feedback_events_kind_check CHECK (kind IN (
  'star', 'unstar', 'keep', 'discard', 'link', 'unlink', 'pin_theme', 'unpin_theme', 'rename_theme', 'reject_theme',
  'item_keep', 'item_discard', 'item_star', 'idea_correct', 'idea_note', 'idea_compare', 'digest_star',
  'digest_dismiss', 'idea_add', 'merge_theme', 'split_theme', 'file_idea', 'unfile_idea', 'idea_sensitive',
  'theme_sensitive', 'vocab_add', 'vocab_remove', 'idea_keep', 'idea_unkeep', 'idea_dismiss', 'idea_distinct',
  'demo_on', 'demo_off', 'lens_add', 'lens_edit', 'lens_state', 'lens_pin', 'lens_unpin', 'board_place',
  'board_remove', 'item_reading', 'analogy_promote', 'analogy_dismiss'));
ALTER TABLE pub.feedback_events ADD CONSTRAINT feedback_events_analogy CHECK (
  kind NOT IN ('analogy_promote', 'analogy_dismiss') OR (
    idea_id IS NULL AND other_idea_id IS NULL AND theme_id IS NULL
    AND im.is_uuid(payload->>'analogy_id')
    AND (kind <> 'analogy_promote' OR im.is_uuid(payload->>'lens_id'))));

CREATE VIEW pub.analogies AS
SELECT a.analogy_id, a.name, a.definition, a.why, a.card_ids, a.created_at,
       CASE WHEN f.kind = 'analogy_promote' THEN 'promoted'
            WHEN f.kind = 'analogy_dismiss' THEN 'dismissed'
            ELSE 'pending' END AS status,
       CASE WHEN f.kind = 'analogy_promote' THEN (f.payload->>'lens_id')::uuid END AS lens_id
FROM im.analogies a
LEFT JOIN LATERAL (
  SELECT fe.kind, fe.payload FROM pub.feedback_events fe
  WHERE fe.kind IN ('analogy_promote', 'analogy_dismiss')
    AND fe.payload->>'analogy_id' = a.analogy_id::text
  ORDER BY fe.event_id DESC LIMIT 1
) f ON true;

CREATE VIEW pub.demo_analogies AS
SELECT a.* FROM pub.analogies a
WHERE NOT EXISTS (
  SELECT 1 FROM unnest(a.card_ids) cid
  JOIN pub.demo_cards c ON c.idea_id = cid
  WHERE c.redacted
);

GRANT SELECT ON pub.analogies, pub.demo_analogies TO im_reader, lattice_app;
