-- Live Synthesis stage (docs/design/synthesis.md; ROADMAP-v2 Synthesis, decision 0010).
--
-- A synthesis is a proposed idea (origin 'synthesis', maturity 'candidate' until kept) linked to the source clusters
-- it draws from via im.lineage (kind = 'synthesizes'). im.syntheses records every neighborhood read by
-- (neighborhood_key, method) so unchanged neighborhoods aren't sent again, declines stick, and a method change is
-- held by the re-read gate until `im reread synthesize`.

ALTER TABLE im.ideas DROP CONSTRAINT ideas_origin_check;
ALTER TABLE im.ideas ADD CONSTRAINT ideas_origin_check CHECK (origin IN ('captured', 'mine', 'synthesis'));

CREATE TABLE im.syntheses (
  neighborhood_key  text NOT NULL,
  member_ids        uuid[] NOT NULL,
  input_hash        text NOT NULL,
  method            text NOT NULL,
  synthesizable     boolean NOT NULL,
  idea_id           uuid NULL REFERENCES im.ideas(idea_id) ON DELETE SET NULL,
  egress_id         bigint NOT NULL REFERENCES im.egress_log(egress_id) ON DELETE CASCADE,
  created_at        timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (neighborhood_key, method)
);
CREATE INDEX syntheses_idea_id ON im.syntheses (idea_id) WHERE idea_id IS NOT NULL;

-- Same columns as 055; a synthesis starts as a candidate until kept (or pinned/starred).
CREATE OR REPLACE VIEW im.idea_maturity AS
SELECT d.idea_id,
       CASE WHEN k.kept_as IS NOT NULL THEN 'idea'
            WHEN d.origin = 'synthesis' THEN 'candidate'
            WHEN EXISTS (SELECT 1 FROM im.idea_evidence ev JOIN im.items i USING (item_id)
                         LEFT JOIN im.episodes e ON e.episode_id = i.episode_id
                         JOIN im.observation_speaker o USING (observation_id)
                         WHERE ev.idea_id = d.idea_id AND o.speaker = 'me'
                           AND (e.current OR i.episode_id IS NULL)) THEN 'candidate'
            ELSE 'observation' END AS maturity,
       k.kept_as
FROM im.ideas d
JOIN im.idea_kept k USING (idea_id);

-- Same columns as 057; also includes syntheses that still point to at least one source cluster.
CREATE OR REPLACE VIEW pub.cards AS
WITH links AS (
  SELECT x.idea_id, count(*) AS links
  FROM pub.card_links l CROSS JOIN LATERAL (VALUES (l.a), (l.b)) x(idea_id)
  GROUP BY x.idea_id
), seen AS (
  SELECT ce.idea_id,
         count(DISTINCT coalesce(ce.observation_id, ce.item_id)) AS observations,
         count(DISTINCT coalesce(ce.observation_id, ce.item_id)) FILTER (WHERE ce.speaker = 'me') AS by_me,
         count(DISTINCT coalesce(ce.observation_id, ce.item_id)) FILTER (WHERE ce.speaker = 'me_diar') AS by_me_diar,
         count(DISTINCT coalesce(ce.observation_id, ce.item_id)) FILTER (WHERE ce.speaker = 'not_me') AS by_others,
         count(DISTINCT ce.conversation_id) AS conversations,
         min(ce.said_at) AS first_said, max(ce.said_at) AS last_said
  FROM pub.card_evidence ce GROUP BY ce.idea_id
)
SELECT d.idea_id, x.title, x.statement, d.origin, m.maturity, m.kept_as, x.my_note,
       coalesce(s.observations, 0) AS observations, coalesce(s.by_me, 0) AS by_me,
       coalesce(s.by_me_diar, 0) AS by_me_diar, coalesce(s.by_others, 0) AS by_others,
       coalesce(s.conversations, 0) AS conversations, s.first_said, coalesce(s.last_said, d.created_at) AS last_seen,
       coalesce(l.links, 0) AS links, p.idea_id IS NOT NULL AS proposed
FROM im.ideas d
JOIN im.idea_text x USING (idea_id)
JOIN im.idea_maturity m USING (idea_id)
LEFT JOIN seen s ON s.idea_id = d.idea_id
LEFT JOIN links l ON l.idea_id = d.idea_id
LEFT JOIN (SELECT DISTINCT idea_id FROM pub.proposals) p ON p.idea_id = d.idea_id
WHERE d.origin = 'mine'
   OR s.idea_id IS NOT NULL
   OR (d.origin = 'synthesis' AND EXISTS (
         SELECT 1 FROM im.lineage ln WHERE ln.from_id = d.idea_id AND ln.kind = 'synthesizes'));
