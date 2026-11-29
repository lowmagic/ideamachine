"""Sensitivity tags: Jev's yes or no per tag on each idea and lens (a theme); my own marks win, at once."""

import json

import psycopg
import pytest

from im import jev, sensitivity

from helpers import table
from test_review import as_web_role


def lens(conn, name):
    return table(conn, "SELECT lens_id FROM im.lenses WHERE name = %s", name)[0][0]


def tagger(word="coffee", broken=0):
    """Jev saying `violence` of anything whose text mentions `word`, and no to every other tag; its first `broken`
    answers come back without one."""
    sent = []

    def post(body):
        sent.append(body)
        hit = word in json.dumps(body["state"]).lower()
        answers = {q: {"type": "noul", "noul": 0.9 if hit and q == "violence" else 0.1} for q in body["questions"]}
        if len(sent) <= broken:
            answers.pop("violence")
        return {"model": "jev-1.14.0", "answers": answers, "usage": {"input_tokens": 300}}
    return jev.Jev(post=post), sent


def shown(admin):
    return {(k, str(i)): (s, c, b) for k, i, s, c, b in as_web_role(
        admin, 'SELECT kind, id, sensitive, categories, "by" FROM pub.sensitivity')}


def test_jev_tags_once_and_again_when_the_text_changes(seeded_lattice, admin):
    pipe = seeded_lattice
    client, sent = tagger()
    n = table(pipe, "SELECT (SELECT count(*) FROM pub.ideas) + (SELECT count(*) FROM im.lenses)")[0][0]
    stats = sensitivity.tag_stage(pipe, client)
    assert stats["pending"] == stats["tagged"] == len(sent) == n and stats["sensitive"] == 1
    assert set(sent[0]["questions"]) == set(sensitivity.TAGS)
    coffee = table(pipe, "SELECT idea_id FROM pub.ideas WHERE statement LIKE '%%coffee%%'")[0][0]
    assert shown(admin) == {("idea", str(coffee)): (True, ["violence"], "model")}   # untagged: not listed
    (p,) = table(pipe, "SELECT probabilities FROM im.idea_sensitivity WHERE idea_id = %s", coffee)[0]
    assert p == {t: 0.9 if t == "violence" else 0.1 for t in sensitivity.TAGS}   # kept, to set the cut from my marks
    assert sensitivity.tag_stage(pipe, client)["pending"] == 0

    as_web_role(admin, "INSERT INTO pub.feedback_events (kind, idea_id, payload) VALUES ('idea_correct', %s, %s)",
               coffee, json.dumps({"title": "Tea runs it", "statement": "The tea order is the real meeting."}))
    stats = sensitivity.tag_stage(pipe, client)   # the changed idea alone, asked again
    assert (stats["pending"], stats["tagged"]) == (1, 1) and "The tea order" in json.dumps(sent[-1]["state"])

    item = table(pipe, "SELECT item_id FROM pub.card_evidence WHERE idea_id = %s AND item_id IS NOT NULL", coffee)[0][0]
    as_web_role(admin, "INSERT INTO pub.feedback_events (kind, item_id, payload) VALUES ('item_reading', %s, %s)",
                item, json.dumps({"reading": "Who's got the tea order?", "meaning_changed": True}))
    stats = sensitivity.tag_stage(pipe, client)   # my reading of its quote: that card alone, with my reading
    assert (stats["pending"], stats["tagged"]) == (1, 1)
    assert sent[-1]["state"]["item"]["my_readings"] == ["Who's got the tea order?"]


def test_my_marks_win_at_once_either_way(seeded_lattice, admin):
    pipe = seeded_lattice
    sensitivity.tag_stage(pipe, tagger()[0])
    coffee = table(pipe, "SELECT idea_id FROM pub.ideas WHERE statement LIKE '%%coffee%%'")[0][0]
    jokes = lens(pipe, "Jokes")
    mark = "INSERT INTO pub.feedback_events (kind, idea_id, theme_id, payload) VALUES (%s, %s, %s, %s)"
    as_web_role(admin, mark, "idea_sensitive", coffee, None, json.dumps({"sensitive": False}))
    as_web_role(admin, mark, "theme_sensitive", None, jokes, json.dumps({"sensitive": True}))
    assert shown(admin) == {("idea", str(coffee)): (False, ["violence"], "owner"),
                            ("theme", str(jokes)): (True, [], "owner")}
    for kind, idea, theme, payload in [("idea_sensitive", coffee, None, {}),
                                       ("idea_sensitive", None, None, {"sensitive": True}),
                                       ("idea_sensitive", coffee, None, {"sensitive": "yes"}),
                                       ("theme_sensitive", None, None, {"sensitive": True})]:
        with pytest.raises(psycopg.errors.CheckViolation):
            as_web_role(admin, mark, kind, idea, theme, json.dumps(payload))
    other = lens(pipe, "Models and signals")
    as_web_role(admin, "INSERT INTO pub.feedback_events (kind, theme_id, payload) VALUES ('merge_theme', %s, %s)",
               jokes, json.dumps({"into": str(other)}))
    assert ("theme", str(jokes)) not in shown(admin)   # merged away, archived; its old mark stays as history


def test_my_latest_mark_is_what_demo_mode_hides(seeded_lattice, admin):
    pipe = seeded_lattice
    coffee = table(pipe, "SELECT idea_id FROM pub.ideas WHERE statement LIKE '%%coffee%%'")[0][0]
    jokes = lens(pipe, "Jokes")
    mark = "INSERT INTO pub.feedback_events (kind, idea_id, theme_id, payload) VALUES (%s, %s, %s, %s)"
    for sensitive in (True, False, True, False):   # I change my mind, and back, and again
        as_web_role(admin, mark, "idea_sensitive", coffee, None, json.dumps({"sensitive": sensitive}))
        as_web_role(admin, mark, "theme_sensitive", None, jokes, json.dumps({"sensitive": not sensitive}))
        assert shown(admin) == {("idea", str(coffee)): (sensitive, [], "owner"),
                                ("theme", str(jokes)): (not sensitive, [], "owner")}


def test_quotes_are_read_too(seeded_lattice, admin):
    pipe = seeded_lattice
    client, sent = tagger(word="lora")   # only the LoRa idea's quote says "LoRa"; its title doesn't
    sensitivity.tag_stage(pipe, client)
    lora = table(pipe, "SELECT idea_id FROM pub.ideas WHERE title = 'Something new'")[0][0]
    assert ("idea", str(lora)) in shown(admin)
    assert any("said" in b["state"]["item"] for b in sent)


def test_an_answer_that_fails_is_logged_and_asked_again_next_run(seeded_lattice):
    pipe = seeded_lattice
    client, sent = tagger(broken=2)
    stats = sensitivity.tag_stage(pipe, client)
    assert stats["failed"] == 2 and stats["tagged"] == stats["pending"] - 2   # the ones after them were tagged
    logged = table(pipe, "SELECT count(*), count(error) FROM im.egress_log WHERE prompt_version = %s",
                   f"sensitivity:{sensitivity.tagger_version(client)}")
    assert logged == [(len(sent), 2)]
    again = sensitivity.tag_stage(pipe, tagger()[0])
    assert again["pending"] == again["tagged"] == 2


def test_redact_vulgarity_and_policy_hides():
    assert sensitivity.redact_vulgarity("Shit, this is fucking broken.") == "████, this is ███████ broken."
    assert sensitivity.redact_vulgarity("Clean thought here") == "Clean thought here"
    assert sensitivity.redact_vulgarity(None) is None

    pol = sensitivity.Policy(hide=frozenset({"politics", "offensive"}), redact_profanity=True, hide_manual=False)
    assert pol.hides(True, ["racism"], "model")
    assert pol.hides(True, ["political_extremism"], "model")
    assert not pol.hides(True, ["profanity"], "model")
    assert not pol.hides(False, ["offensive"], "owner")
    assert not pol.hides(True, [], "owner")

    demo_pol = sensitivity.DEFAULT_DEMO
    assert demo_pol.hides(True, [], "owner")
    assert demo_pol.hides(True, ["violence"], "model")
    assert not demo_pol.hides(True, ["profanity"], "model")
    assert demo_pol.text("Shit happens") == "████ happens"


def test_effective_policy_scopes_inheritance_and_url_overrides():
    class Cur:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class Conn:
        def execute(self, sql, args=()):
            return Cur([
                ("web", ["politics"], False, False),
                ("view:sky", ["violence"], True, False),
                ("mcp", ["drugs"], True, True),
            ])

    conn = Conn()
    # Unconfigured view:* inherits web.
    feed_pol = sensitivity.effective_policy(conn, "view:feed")
    assert feed_pol == sensitivity.Policy(frozenset({"politics"}), False, False)
    # Configured view:sky overrides web.
    sky_pol = sensitivity.effective_policy(conn, "view:sky")
    assert sky_pol == sensitivity.Policy(frozenset({"violence"}), True, False)
    # URL overrides outside demo mode support aliases and clearing with 'none'.
    over = sensitivity.effective_policy(conn, "view:feed", query_hide="racism,drugs", query_redact="1")
    assert over == sensitivity.Policy(frozenset({"offensive", "drugs"}), True, False)
    cleared = sensitivity.effective_policy(conn, "view:sky", query_hide="none", query_redact="0")
    assert cleared == sensitivity.Policy(frozenset(), False, False)
    # Inside demo mode, URL overrides are ignored and DEFAULT_DEMO floor holds.
    demo_over = sensitivity.effective_policy(conn, "view:feed", demo=True, query_hide="none", query_redact="0")
    assert demo_over.hide == sensitivity.DEFAULT_DEMO.hide | {"politics"}
    assert demo_over.redact_profanity and demo_over.hide_manual


def test_sensitivity_settings_probabilities_and_demo_profanity(seeded_lattice, admin):
    pipe = seeded_lattice
    sensitivity.tag_stage(pipe, tagger()[0])
    coffee = str(table(pipe, "SELECT idea_id FROM pub.ideas WHERE statement LIKE '%%coffee%%'")[0][0])
    probs = as_web_role(admin, "SELECT probabilities FROM pub.sensitivity WHERE id = %s", coffee)[0][0]
    assert probs["violence"] == 0.9 and coffee in {str(x[0]) for x in table(pipe, "SELECT idea_id FROM pub.demo_hidden_ideas")}

    # Owner safe mark overrides violence in demo_hidden_ideas; profanity-only card stays visible (and redacted) by default.
    as_web_role(admin, "INSERT INTO pub.feedback_events (kind, idea_id, payload) VALUES ('idea_sensitive', %s, %s)",
                coffee, json.dumps({"sensitive": False}))
    assert coffee not in {str(x[0]) for x in table(pipe, "SELECT idea_id FROM pub.demo_hidden_ideas")}

    rude_id = "00000000-0000-0000-0000-000000000099"
    as_web_role(admin, "INSERT INTO pub.feedback_events (kind, idea_id, payload) VALUES ('idea_add', %s, %s)",
                rude_id, json.dumps({"title": "Shit happens", "statement": "Damn builds fail."}))

    def prof_post(body):
        hit = "shit" in json.dumps(body["state"]).lower()
        answers = {q: {"type": "noul", "noul": 0.9 if hit and q == "profanity" else 0.1} for q in body["questions"]}
        return {"model": "jev-1.14.0", "answers": answers, "usage": {"input_tokens": 100}}

    sensitivity.tag_stage(pipe, jev.Jev(post=prof_post))
    assert rude_id not in {str(x[0]) for x in table(pipe, "SELECT idea_id FROM pub.demo_hidden_ideas")}

    # Persisting scope='demo' with profanity added hides it cleanly; reset returns view:* to inheriting web.
    as_web_role(admin, "INSERT INTO pub.feedback_events (kind, payload) VALUES ('sensitivity_filter', %s)",
                json.dumps({"scope": "demo", "hide": ["profanity"], "redact_profanity": True, "hide_manual": True}))
    assert ("profanity",) == table(pipe, "SELECT hide[1] FROM pub.sensitivity_settings WHERE scope = 'demo'")[0]
    assert rude_id in {str(x[0]) for x in table(pipe, "SELECT idea_id FROM pub.demo_hidden_ideas")}
    as_web_role(admin, "INSERT INTO pub.feedback_events (kind, payload) VALUES ('sensitivity_filter', %s)",
                json.dumps({"scope": "view:sky", "hide": ["politics"], "redact_profanity": False, "hide_manual": False}))
    as_web_role(admin, "INSERT INTO pub.feedback_events (kind, payload) VALUES ('sensitivity_filter', %s)",
                json.dumps({"scope": "view:sky", "inherit": True}))
    assert table(pipe, "SELECT 1 FROM pub.sensitivity_settings WHERE scope = 'view:sky'") == []
