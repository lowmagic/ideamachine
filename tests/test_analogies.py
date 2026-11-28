"""Live Analogies stage and /analogies UI (migration 074)."""

import json

from im import analogies, config, llm, pipeline, web

from test_synth_trial import _seed_neighborhood


def test_analogies_stage_ui_promote_dismiss_and_tombstone(pipe, cfg, stream):
    """stage() reads Syntheses + Pinned + Canonical cards, writes im.analogies, skips until enough new cards arrive,
    renders /analogies, promotes to a real lens via pub.feedback_events, dismisses cleanly, and purges on tombstone."""
    idea_ids = _seed_neighborhood(pipe, cfg, stream)
    # 1 synthesis + 1 pinned + 1 canonical = 3 eligible cards (all 3 tiers covered).
    s1 = pipe.execute(
        """INSERT INTO im.ideas (title, statement, origin, segment_ids)
           SELECT 'Own the build stack', 'Pinning build inputs keeps systems predictable.', 'synthesis', segment_ids
           FROM im.ideas WHERE idea_id = %s RETURNING idea_id""", (idea_ids[0],)).fetchone()[0]
    pipe.execute("INSERT INTO im.lineage (from_id, to_id, kind, method) VALUES (%s, %s, 'synthesizes', 't')",
                 (s1, idea_ids[0]))
    pipe.execute("INSERT INTO pub.feedback_events (kind, idea_id, payload) VALUES ('idea_keep', %s, '{\"as\":\"pinned\"}')",
                 (idea_ids[1],))
    pipe.execute("INSERT INTO pub.feedback_events (kind, idea_id, payload) VALUES ('idea_keep', %s, '{\"as\":\"canonical\"}')",
                 (idea_ids[2],))

    ans = {"analogies": [
        {"name": "Upfront constraint buys freedom",
         "definition": "Imposing a small explicit constraint early prevents compounding drag later.",
         "card_ids": [1, 2], "why": "Both cards pay a small upfront discipline cost."},
        {"name": "Repair beats avoidance",
         "definition": "Fast recovery in place outperforms trying to avoid errors altogether.",
         "card_ids": [1, 3], "why": "Both treat recovery capacity as the real skill."},
    ]}
    calls = []

    def fake_post(body):
        calls.append(body)
        return {"id": f"an-{len(calls)}", "model": "thinkingmachines/inkling-2-small",
                "usage": {"prompt_tokens": 500, "completion_tokens": 120, "cost": 0.001},
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(ans), "refusal": None}}]}

    client = llm.OpenRouter(post=fake_post)
    scfg = config.SynthesizeConfig()

    # Without --force, < MIN_CARDS (5) skips cleanly.
    skip = analogies.stage(pipe, client, cfg.extract.monthly_cap_usd, scfg, force=False)
    assert skip["skipped_reason"] == "too_few_cards" and len(calls) == 0

    # With force=True, runs over all 3 eligible cards (synthesis + pinned + canonical).
    st = analogies.stage(pipe, client, cfg.extract.monthly_cap_usd, scfg, force=True)
    assert st["eligible_cards"] == 3 and st["proposed"] == 2 and len(calls) == 1

    # Re-running without force skips (below NEW_CARDS_TRIGGER).
    st2 = analogies.stage(pipe, client, cfg.extract.monthly_cap_usd, scfg, force=False)
    assert st2["skipped_reason"] == "too_few_cards" and len(calls) == 1

    # /analogies renders both pending analogies with Make lens + Dismiss controls.
    html = web.analogies_page(pipe)
    assert "Upfront constraint buys freedom" in html and "Repair beats avoidance" in html and "Make lens" in html

    rows = pipe.execute("SELECT analogy_id::text, name FROM pub.analogies ORDER BY name").fetchall()
    by_name = {n: aid for aid, n in rows}

    # Promote the first analogy -> creates a Jev lens (not kind='all') with its cited cards pinned in.
    lid = web.promote_analogy(pipe, by_name["Upfront constraint buys freedom"])
    assert lid is not None
    lens_row = pipe.execute("SELECT name, description, kind, query FROM pub.lenses WHERE lens_id = %s",
                            (lid,)).fetchone()
    assert lens_row[0] == "Upfront constraint buys freedom" and lens_row[2] == "jev"
    assert "pattern" in lens_row[3]["deciding"]
    members = pipe.execute("SELECT count(*) FROM pub.lens_members WHERE lens_id = %s", (lid,)).fetchone()[0]
    total = pipe.execute("SELECT count(*) FROM pub.cards").fetchone()[0]
    assert 2 <= members < total   # only the cited cards (and their shared-segment source), not every card in the lattice
    assert pipe.execute("SELECT status, lens_id::text FROM pub.analogies WHERE analogy_id = %s",
                        (by_name["Upfront constraint buys freedom"],)).fetchone() == ("promoted", lid)

    # Dismiss the second analogy -> disappears from /analogies.
    assert web.dismiss_analogy(pipe, by_name["Repair beats avoidance"])
    html2 = web.analogies_page(pipe)
    assert "Repair beats avoidance" not in html2 and f'/lens/{lid}' in html2

    # Tombstoning a source segment purges im.analogies cleanly.
    seg = pipe.execute("SELECT segment_ids[1] FROM im.analogies WHERE analogy_id = %s",
                       (by_name["Upfront constraint buys freedom"],)).fetchone()[0]
    pipe.execute("INSERT INTO im.source_tombstones (segment_id, forgotten_at, reason) VALUES (%s, now(), 'test')", (seg,))
    pipeline._purge_tombstoned(pipe)
    assert pipe.execute("SELECT count(*) FROM im.analogies WHERE analogy_id = %s",
                        (by_name["Upfront constraint buys freedom"],)).fetchone()[0] == 0
