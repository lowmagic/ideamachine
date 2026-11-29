"""Live Cross-topic Tensions stage and /tensions UI (migration 076)."""

import json

import pytest

from im import analogies, checks, config, llm, pipeline, tensions, web

from test_synth_trial import _seed_neighborhood


def test_read_tensions_validates_bounds_kinds_and_deduplicates():
    good = {"tensions": [
        {"title": "Speed vs guarantees", "kind": "trade_off", "a": 1, "b": 2, "why": "Fast skips rigor."},
        {"title": "Duplicate reversed pair", "kind": "contradiction", "a": 2, "b": 1, "why": "Same pair."},
        {"title": "Early vs late habit", "kind": "change_of_mind", "a": 2, "b": 3, "why": "Changed approach."},
    ]}
    parsed = tensions._read_tensions(good, n_cards=3, top=8)
    assert [(x["a"], x["b"], x["kind"]) for x in parsed] == [(1, 2, "trade_off"), (2, 3, "change_of_mind")]

    for bad in (
        {"tensions": [{"title": "Self", "kind": "contradiction", "a": 1, "b": 1, "why": "Same."}]},
        {"tensions": [{"title": "Bad kind", "kind": "analogy", "a": 1, "b": 2, "why": "Wrong."}]},
        {"tensions": [{"title": "Out", "kind": "trade_off", "a": 1, "b": 4, "why": "Out of range."}]},
        {"tensions": [{"title": "Bool", "kind": "trade_off", "a": True, "b": 2, "why": "Bool."}]},
    ):
        with pytest.raises(ValueError):
            tensions._read_tensions(bad, n_cards=3, top=8)


def test_tensions_stage_ui_accept_dismiss_echoes_and_tombstone(pipe, cfg, stream, admin):
    """stage() reads Syntheses + Pinned + Canonical cards, writes im.tensions, skips until enough new cards arrive,
    renders /tensions, accepting writes `link` + `tension_accept` (updating pub.card_links, /idea, and /echoes),
    dismissing hides cleanly, demo hides redacted tensions, and tombstones purge im.tensions cleanly."""
    _seed_neighborhood(pipe, cfg, stream)
    by_conv: dict = {}
    for iid, cid in pipe.execute(
            "SELECT DISTINCT idea_id, conversation_id FROM pub.card_moments ORDER BY conversation_id, idea_id"):
        by_conv.setdefault(cid, iid)
    conv_cards = list(by_conv.values())
    assert len(conv_cards) >= 2
    s1 = pipe.execute(
        """INSERT INTO im.ideas (title, statement, origin, segment_ids)
           SELECT 'Own the build stack', 'Pinning build inputs keeps systems predictable.', 'synthesis', segment_ids
           FROM im.ideas WHERE idea_id = %s RETURNING idea_id""", (conv_cards[0],)).fetchone()[0]
    pipe.execute("INSERT INTO im.lineage (from_id, to_id, kind, method) VALUES (%s, %s, 'synthesizes', 't')",
                 (s1, conv_cards[0]))
    pipe.execute("INSERT INTO pub.feedback_events (kind, idea_id, payload) VALUES ('idea_keep', %s, '{\"as\":\"pinned\"}')",
                 (conv_cards[0],))
    pipe.execute("INSERT INTO pub.feedback_events (kind, idea_id, payload) VALUES ('idea_keep', %s, '{\"as\":\"canonical\"}')",
                 (conv_cards[1],))

    eligible, _ = analogies._eligible_cards(pipe)
    num_of = {c["idea_id"]: c["num"] for c in eligible}
    n_c0, n_c1, n_s1 = num_of[str(conv_cards[0])], num_of[str(conv_cards[1])], num_of[str(s1)]

    ans = {"tensions": [
        {"title": "Rigidity vs improvisation", "kind": "trade_off", "a": n_c0, "b": n_c1,
         "why": "Pinning every layer fights improvising under pressure."},
        {"title": "Push forward vs pause", "kind": "competing_pulls", "a": n_s1, "b": n_c1,
         "why": "Steady control conflicts with stepping back early."},
    ]}
    calls = []

    def fake_post(body):
        calls.append(body)
        return {"id": f"tn-{len(calls)}", "model": "thinkingmachines/inkling-2-small",
                "usage": {"prompt_tokens": 500, "completion_tokens": 110, "cost": 0.001},
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(ans), "refusal": None}}]}

    client = llm.OpenRouter(post=fake_post)
    scfg = config.SynthesizeConfig()

    skip = tensions.stage(pipe, client, cfg.extract.monthly_cap_usd, scfg, force=False)
    assert skip["skipped_reason"] == "too_few_cards" and len(calls) == 0

    st = tensions.stage(pipe, client, cfg.extract.monthly_cap_usd, scfg, force=True)
    assert st["eligible_cards"] == 3 and st["proposed"] == 2 and len(calls) == 1

    st2 = tensions.stage(pipe, client, cfg.extract.monthly_cap_usd, scfg, force=False)
    assert st2["skipped_reason"] == "too_few_cards" and len(calls) == 1

    html = web.tensions_page(pipe)
    assert "Rigidity vs improvisation" in html and "Push forward vs pause" in html and "Keep as tension" in html

    by_title = {t: (tid, str(a), str(b)) for tid, a, b, t in pipe.execute(
        "SELECT tension_id::text, a, b, title FROM pub.tensions")}
    t1_id, a1, b1 = by_title["Rigidity vs improvisation"]
    t2_id, _, _ = by_title["Push forward vs pause"]

    # Accept as lattice_app -> populates pub.card_links with 'tension', /tensions, /idea/<id>, and /echoes fallback why.
    with admin.transaction():
        admin.execute("SET LOCAL ROLE lattice_app")
        assert web.accept_tension(admin, t1_id)
    assert pipe.execute("SELECT status FROM pub.tensions WHERE tension_id = %s", (t1_id,)).fetchone() == ("accepted",)
    link_row = pipe.execute("SELECT kind, kinds FROM pub.card_links WHERE a = %s AND b = %s", (a1, b1)).fetchone()
    assert link_row is not None and "tension" in link_row[1]

    idea_html = web.card(pipe, a1)
    assert "Rigidity vs improvisation: Pinning every layer fights improvising under pressure." in idea_html
    echo_html = web.echoes(pipe, kind="tension")
    assert "Rigidity vs improvisation: Pinning every layer fights improvising under pressure." in echo_html

    # Dismiss the second tension -> disappears from /tensions.
    assert web.dismiss_tension(pipe, t2_id)
    html2 = web.tensions_page(pipe)
    assert "Push forward vs pause" not in html2 and "Accepted tensions (1)" in html2

    # Demo mode hides accepted tension when an endpoint is marked sensitive, and removes write controls.
    pipe.execute("INSERT INTO pub.feedback_events (kind, idea_id, payload) VALUES ('idea_sensitive', %s, %s)",
                 (b1, json.dumps({"sensitive": True})))
    demo_html = web.tensions_page(pipe, demo=True)
    assert "Rigidity vs improvisation" not in demo_html and "Keep as tension" not in demo_html

    # Tombstoning a source segment purges im.tensions cleanly.
    seg = pipe.execute("SELECT segment_ids[1] FROM im.tensions WHERE tension_id = %s", (t1_id,)).fetchone()[0]
    pipe.execute("INSERT INTO im.source_tombstones (segment_id, forgotten_at, reason) VALUES (%s, now(), 'test')", (seg,))
    pipeline._purge_tombstoned(pipe)
    assert pipe.execute("SELECT count(*) FROM im.tensions WHERE tension_id = %s", (t1_id,)).fetchone()[0] == 0
    assert pipe.execute(checks.TOMBSTONED).fetchall() == []
