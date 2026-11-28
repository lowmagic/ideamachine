"""Whole-set Synthesis analogy trial (im trial-analogies)."""

import json

from im import cli, llm

from test_synth_trial import _seed_neighborhood


def test_trial_analogies_finds_cross_topic_lenses_over_syntheses(pipe, cfg, stream, tmp_path, monkeypatch, capsys):
    idea_ids = _seed_neighborhood(pipe, cfg, stream)
    # Create two live synthesis cards linked via im.lineage ('synthesizes') so both appear in pub.cards.
    s1 = pipe.execute(
        """INSERT INTO im.ideas (title, statement, origin, segment_ids)
           SELECT 'Own the build stack', 'Pinning build inputs keeps systems predictable.', 'synthesis', segment_ids
           FROM im.ideas WHERE idea_id = %s RETURNING idea_id""", (idea_ids[0],)).fetchone()[0]
    s2 = pipe.execute(
        """INSERT INTO im.ideas (title, statement, origin, segment_ids)
           SELECT 'Pay friction up front', 'Early filtering prevents bigger drag later.', 'synthesis', segment_ids
           FROM im.ideas WHERE idea_id = %s RETURNING idea_id""", (idea_ids[1],)).fetchone()[0]
    pipe.execute("INSERT INTO im.lineage (from_id, to_id, kind, method) VALUES (%s, %s, 'synthesizes', 't'), "
                 "(%s, %s, 'synthesizes', 't')", (s1, idea_ids[0], s2, idea_ids[1]))

    ans = {"analogies": [{
        "name": "Upfront constraint buys downstream freedom",
        "definition": "Imposing a small, explicit constraint early prevents compounding drag and ambiguity later.",
        "card_ids": [1, 2],
        "why": "Both cards pay a small upfront discipline cost to keep later operations predictable.",
    }]}

    def fake_post(body):
        return {"id": "an-1", "model": "thinkingmachines/inkling-2-small",
                "usage": {"prompt_tokens": 600, "completion_tokens": 120, "cost": 0.0012},
                "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(ans), "refusal": None}}]}

    monkeypatch.setattr(cli.db, "pipeline_dsn", lambda: pipe.info.dsn + " password=" + pipe.info.password)
    monkeypatch.setattr(llm, "client_for", lambda model, zdr=False: llm.OpenRouter(post=fake_post))
    folder = tmp_path / "analogies"
    cli.main(["trial-analogies", str(folder), "--model", "thinkingmachines/inkling-2-small", "--effort", "medium"])
    out = json.loads(capsys.readouterr().out)
    assert out["cards"] == 2 and len(out["analogies"]) == 1
    assert out["analogies"][0]["name"] == "Upfront constraint buys downstream freedom"
    assert len(out["analogies"][0]["cards"]) == 2
    assert (folder / "analogies-thinkingmachines_inkling-2-small-medium.md").exists()
    assert pipe.execute("SELECT count(*) FROM im.lenses").fetchone()[0] == 0
