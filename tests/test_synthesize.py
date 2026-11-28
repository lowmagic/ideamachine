"""Live Synthesis stage (docs/design/synthesis.md; migration 073)."""

import json

from im import checks, cli, config, llm, observations, pipeline, synthesize, web

from helpers import HashEmbedder
from test_synth_trial import _seed_neighborhood


def _fake_client(ans, cost=0.0011):
    calls = []

    def _post(body):
        calls.append(body)
        return {"id": f"syn-{len(calls)}", "model": "thinkingmachines/inkling-2-small",
                "usage": {"prompt_tokens": 500, "completion_tokens": 90, "cost": cost},
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(ans), "refusal": None}}]}

    return llm.OpenRouter(post=_post), calls


def test_synthesize_stage_creates_candidate_card_lineage_ui_and_reread_gate(pipe, cfg, stream, monkeypatch, capsys):
    """stage() creates an origin='synthesis' candidate card with im.lineage ('synthesizes') and origin citations,
    surfaces it in pub.cards, /idea/<id>, and /threads, passes all checks, is idempotent, respects the re-read gate,
    and purges cleanly when a source segment is forgotten."""
    idea_ids = _seed_neighborhood(pipe, cfg, stream)
    observations.assign_stage(pipe)

    ans = {"synthesizable": True, "title": "Own the build and data stack",
           "statement": "Pinning build inputs and running my own database keeps the stack predictable.",
           "source_ids": [1, 2], "reason": "Two cards express the same control principle."}
    client, calls = _fake_client(ans)
    scfg = config.SynthesizeConfig()

    stats = synthesize.stage(pipe, client, cfg.extract.monthly_cap_usd, scfg.max_per_run, scfg, embedder=HashEmbedder())
    assert (stats["pending"], stats["synthesized"], stats["declined"], stats["failed"]) == (1, 1, 0, 0)
    assert stats["placed"] == 4 and len(calls) == 1

    # Synthesis card appears in pub.cards as a candidate and has im.lineage rows with valid citations.
    row = pipe.execute(
        "SELECT idea_id::text, title, statement, origin, maturity FROM pub.cards WHERE origin = 'synthesis'"
    ).fetchone()
    assert row is not None and row[1] == "Own the build and data stack" and row[4] == "candidate"
    synth_id = row[0]
    lin = pipe.execute("SELECT to_id, cited_observation_ids FROM im.lineage WHERE from_id = %s AND kind = 'synthesizes'",
                       (synth_id,)).fetchall()
    assert len(lin) == 2 and all(len(obs) >= 1 for _, obs in lin)
    assert all(not rows for rows in checks.run_checks(pipe).values())

    # Web UI surfaces the Synthesis badge on /idea/<id>, banner on /threads, and places it on /sky immediately.
    page = web.card(pipe, synth_id)
    assert "Synthesis" in page and "synthesizes" in page
    threads_html = web.threads(pipe)
    assert "Own the build and data stack" in threads_html and f'/idea/{synth_id}' in threads_html
    sky_html = web.sky(pipe, seed=synth_id)
    assert sky_html is not None and f'"{synth_id}"' in sky_html and "synthSprite" in sky_html
    assert web.sky(pipe, constellation=synth_id) is not None

    # Idempotent: running again sends nothing.
    again = synthesize.stage(pipe, client, cfg.extract.monthly_cap_usd, scfg.max_per_run, scfg)
    assert again["pending"] == 0 and again["synthesized"] == 0 and len(calls) == 1

    # Re-read gate: switching model holds the existing neighborhood instead of re-sending unasked.
    alt_cfg = config.SynthesizeConfig(model="openai/gpt-6.1-terra", effort="medium")
    held_rep = synthesize.held(pipe, alt_cfg)
    assert held_rep is not None and held_rep["held"] == 1 and held_rep["approve"] == "im reread synthesize"
    gated = synthesize.stage(pipe, client, cfg.extract.monthly_cap_usd, alt_cfg.max_per_run, alt_cfg)
    assert gated["pending"] == 0 and gated["held"]["held"] == 1 and len(calls) == 1

    # Explicit held_only re-read sends it under the new method.
    reread_stats = synthesize.stage(pipe, client, cfg.extract.monthly_cap_usd, 1, alt_cfg, held_only=True)
    assert reread_stats["synthesized"] == 1 and len(calls) == 2

    # Forgetting a source segment purges the synthesis cleanly.
    seg = pipe.execute("SELECT segment_ids[1] FROM im.ideas WHERE idea_id = %s", (synth_id,)).fetchone()[0]
    pipe.execute("INSERT INTO im.source_tombstones (segment_id, forgotten_at, reason) VALUES (%s, now(), 'test')",
                 (seg,))
    pipeline._purge_tombstoned(pipe)
    assert pipe.execute("SELECT 1 FROM im.ideas WHERE idea_id = %s", (synth_id,)).fetchone() is None
    res = checks.run_checks(pipe)
    assert not res["tombstoned"] and not res["uncited"]


def test_synthesize_declined_neighborhood_is_recorded_and_skipped(pipe, cfg, stream):
    _seed_neighborhood(pipe, cfg, stream)
    ans = {"synthesizable": False, "title": "", "statement": "", "source_ids": [], "reason": "Topical only."}
    client, calls = _fake_client(ans)
    scfg = config.SynthesizeConfig()

    s1 = synthesize.stage(pipe, client, cfg.extract.monthly_cap_usd, scfg.max_per_run, scfg)
    assert (s1["synthesized"], s1["declined"]) == (0, 1) and len(calls) == 1
    assert pipe.execute("SELECT count(*) FROM pub.cards WHERE origin = 'synthesis'").fetchone()[0] == 0

    s2 = synthesize.stage(pipe, client, cfg.extract.monthly_cap_usd, scfg.max_per_run, scfg)
    assert s2["pending"] == 0 and len(calls) == 1
