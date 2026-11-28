"""Whole-set Synthesis analogy trial (decision 0010: an analogy is a lens, not a connection).

Sends all non-dismissed Synthesis cards in a single prompt through `egress.ask`, asking for at most `top` sharp
cross-topic structural analogies — each with a proposed lens name, domain-neutral structural definition, cited cards,
and rationale. Writes JSON + a scannable Markdown summary into `folder` and touches no live tables.
"""

import json
from importlib import resources
from pathlib import Path

from im import egress, llm

SYSTEM_TEMPLATE = resources.files("im.prompts").joinpath("analogy_lenses_v1.txt").read_text().rstrip("\n")

SCHEMA = {
    "type": "object",
    "properties": {
        "analogies": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "definition": {"type": "string"},
                    "card_ids": {"type": "array", "items": {"type": "integer"}},
                    "why": {"type": "string"},
                },
                "required": ["name", "definition", "card_ids", "why"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["analogies"],
    "additionalProperties": False,
}


def _clean(text: str) -> str:
    return " ".join((text or "").split())


def _synthesis_cards(conn) -> tuple[list[dict], list]:
    """All non-dismissed origin='synthesis' cards in pub.cards, plus the deduplicated source segment_ids."""
    dismissed = {str(r[0]) for r in conn.execute(
        """SELECT idea_id FROM (
             SELECT DISTINCT ON (idea_id) idea_id, kind FROM pub.feedback_events
             WHERE kind IN ('idea_keep', 'idea_unkeep', 'idea_dismiss')
             ORDER BY idea_id, event_id DESC
           ) x WHERE kind = 'idea_dismiss'""")}
    rows = conn.execute(
        """SELECT c.idea_id::text, c.title, c.statement, d.segment_ids
           FROM pub.cards c JOIN im.ideas d USING (idea_id)
           WHERE c.origin = 'synthesis' ORDER BY c.idea_id""").fetchall()
    cards = []
    segs: set = set()
    for iid, title, stmt, sids in rows:
        if iid in dismissed:
            continue
        cards.append({"num": len(cards) + 1, "idea_id": iid, "title": _clean(title), "statement": _clean(stmt)})
        if sids:
            segs.update(sids)
    return cards, sorted(segs)


def _format_cards(cards: list[dict]) -> str:
    return "\n".join(f"{c['num']}. {c['title']} — {c['statement']}" for c in cards)


def _read_analogies(answer: dict, n_cards: int, top: int) -> list[dict]:
    if not isinstance(answer, dict) or not isinstance(answer.get("analogies"), list):
        raise ValueError("missing analogies array")
    out = []
    for entry in answer["analogies"][:top]:
        if not isinstance(entry, dict):
            raise ValueError("analogy entry must be an object")
        name = _clean(entry.get("name", ""))
        defn = _clean(entry.get("definition", ""))
        why = _clean(entry.get("why", ""))
        raw_ids = entry.get("card_ids")
        if not name or not defn or not why or not isinstance(raw_ids, list):
            raise ValueError("analogy entry missing required text or card_ids")
        seen: list[int] = []
        for x in raw_ids:
            if isinstance(x, bool) or not isinstance(x, int) or not (1 <= x <= n_cards):
                raise ValueError(f"invalid card_id {x!r} for 1..{n_cards}")
            if x not in seen:
                seen.append(x)
        if len(seen) < 2:
            raise ValueError("analogy requires at least 2 distinct card_ids")
        out.append({"name": name, "definition": defn, "card_ids": seen, "why": why})
    return out


def run(conn, client, folder: Path, model: str, effort: str = "medium", top: int = 8,
        monthly_cap_usd: float = 20.0) -> dict:
    """Ask `model` for at most `top` cross-topic structural analogies across all live Synthesis cards."""
    cards, seg_ids = _synthesis_cards(conn)
    if len(cards) < 2:
        raise SystemExit(f"need at least 2 synthesis cards (found {len(cards)})")
    system = SYSTEM_TEMPLATE.format(top=top)
    pv = f"analogy-lenses-1:{llm.version(system, SCHEMA, model, effort)[:12]}"
    a = egress.ask(conn, client, model, effort, system, SCHEMA, _format_cards(cards),
                   segment_ids=seg_ids, prompt_version=pv, monthly_cap_usd=monthly_cap_usd,
                   policy=egress.POLICY_VERSION, read=lambda ans: _read_analogies(ans, len(cards), top))
    if a.failed or a.refused or a.data is None:
        return {"model": model, "effort": effort, "cards": len(cards), "failed": True,
                "cost_usd": round(a.cost_usd, 4)}
    by_num = {c["num"]: c for c in cards}
    enriched = [
        {
            "name": x["name"],
            "definition": x["definition"],
            "why": x["why"],
            "cards": [{"idea_id": by_num[i]["idea_id"], "title": by_num[i]["title"]} for i in x["card_ids"]],
        }
        for x in a.data
    ]
    folder.mkdir(parents=True, exist_ok=True)
    tag = f"{model.replace('/', '_')}-{effort}"
    payload = {"model": model, "effort": effort, "prompt_version": pv, "cards": len(cards),
               "cost_usd": round(a.cost_usd, 4), "analogies": enriched}
    (folder / f"analogies-{tag}.json").write_text(json.dumps(payload, indent=2) + "\n")
    md = [f"# Synthesis analogies — {model} ({effort}, {len(cards)} cards, ${a.cost_usd:.4f})\n"]
    for i, x in enumerate(enriched, 1):
        md.append(f"## {i}. {x['name']}")
        md.append(f"{x['definition']}\n")
        for c in x["cards"]:
            md.append(f"- {c['title']} (`{c['idea_id']}`)")
        md.append(f"\n*Why:* {x['why']}\n")
    (folder / f"analogies-{tag}.md").write_text("\n".join(md))
    return payload
