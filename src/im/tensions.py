"""Live Cross-topic Tensions stage (ROADMAP-v2 §4; migration 076).

Finds cross-topic contradictions, trade-offs, changes of mind, and competing pulls across all non-dismissed Syntheses,
Pinned, and Canonical cards in a single prompt (defaulting to thinkingmachines/inkling-2-small at medium effort).
Stores proposals in `im.tensions` for `/tensions`, where accepting promotes the pair into a real `'tension'` link.
"""

from importlib import resources

from im import analogies, analogy_trial, egress, llm
from im.config import SynthesizeConfig

KINDS = ("contradiction", "trade_off", "change_of_mind", "competing_pulls")
KIND_LABELS = {
    "contradiction": "Contradiction",
    "trade_off": "Trade-off",
    "change_of_mind": "Change of mind",
    "competing_pulls": "Competing pulls",
}
MIN_CARDS = analogies.MIN_CARDS
NEW_CARDS_TRIGGER = analogies.NEW_CARDS_TRIGGER
DEFAULT_TOP = analogies.DEFAULT_TOP

SYSTEM_TEMPLATE = resources.files("im.prompts").joinpath("tensions_v1.txt").read_text().rstrip("\n")

SCHEMA = {
    "type": "object",
    "properties": {
        "tensions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "kind": {"type": "string", "enum": list(KINDS)},
                    "a": {"type": "integer"},
                    "b": {"type": "integer"},
                    "why": {"type": "string"},
                },
                "required": ["title", "kind", "a", "b", "why"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["tensions"],
    "additionalProperties": False,
}


def _clean(text: str) -> str:
    return " ".join((text or "").split())


def _read_tensions(answer: dict, n_cards: int, top: int) -> list[dict]:
    if not isinstance(answer, dict) or not isinstance(answer.get("tensions"), list):
        raise ValueError("missing tensions array")
    out: list[dict] = []
    seen_pairs: set[tuple[int, int]] = set()
    for entry in answer["tensions"][:top]:
        if not isinstance(entry, dict):
            raise ValueError("tension entry must be an object")
        title = _clean(entry.get("title", ""))
        kind = entry.get("kind")
        why = _clean(entry.get("why", ""))
        a_id, b_id = entry.get("a"), entry.get("b")
        if not title or not why or kind not in KINDS:
            raise ValueError("tension entry missing required title, kind, or why")
        for x in (a_id, b_id):
            if isinstance(x, bool) or not isinstance(x, int) or not (1 <= x <= n_cards):
                raise ValueError(f"invalid card_id {x!r} for 1..{n_cards}")
        if a_id == b_id:
            raise ValueError("tension requires two distinct cards")
        pair = (min(a_id, b_id), max(a_id, b_id))
        if pair in seen_pairs:
            continue
        seen_pairs.add(pair)
        out.append({"title": title, "kind": kind, "a": a_id, "b": b_id, "why": why})
    return out


def _existing_pairs(conn) -> tuple[set[tuple[str, str]], list[tuple[str, str, str]]]:
    """Pairs that already have a proposed/decided tension or a `'tension'` connection kind."""
    tensions = [
        (r[0], r[1], r[2])
        for r in conn.execute("SELECT a::text, b::text, title FROM im.tensions ORDER BY created_at DESC LIMIT 80")
    ]
    conn_tensions = [
        (r[0], r[1])
        for r in conn.execute("SELECT a::text, b::text FROM im.connection_kinds WHERE kind = 'tension'")
    ]
    seen = {(min(a, b), max(a, b)) for a, b, _ in tensions} | {(min(a, b), max(a, b)) for a, b in conn_tensions}
    return seen, tensions


def stage(conn, client, monthly_cap_usd: float = 20.0, cfg: SynthesizeConfig = SynthesizeConfig(),
          force: bool = False, top: int = DEFAULT_TOP) -> dict:
    """Propose up to `top` new cross-topic tensions across Syntheses + Pinned + Canonical cards.
    When `force` is False, skips unless at least NEW_CARDS_TRIGGER new eligible cards have arrived since the last run
    (or never run yet with >= MIN_CARDS cards)."""
    cards, all_segs = analogies._eligible_cards(conn)
    last_count = conn.execute(
        "SELECT card_count FROM im.tensions ORDER BY created_at DESC LIMIT 1").fetchone()
    last_n = last_count[0] if last_count else 0
    stats: dict = {"model": cfg.model, "eligible_cards": len(cards), "last_card_count": last_n,
                   "proposed": 0, "skipped_reason": None, "cost_usd": 0.0, "stopped": None}
    if len(cards) < 2 or (not force and len(cards) < MIN_CARDS):
        stats["skipped_reason"] = "too_few_cards"
        return stats
    if not force and last_count is not None and (len(cards) - last_n) < NEW_CARDS_TRIGGER:
        stats["skipped_reason"] = "below_new_card_threshold"
        return stats
    if client is None:
        stats["skipped_reason"] = "no_client"
        return stats

    system = SYSTEM_TEMPLATE.format(top=top)
    pv = f"tensions-1:{llm.version(system, SCHEMA, cfg.model, cfg.effort)[:12]}"
    existing_pairs, existing_rows = _existing_pairs(conn)
    by_id = {c["idea_id"]: c for c in cards}
    body = analogy_trial._format_cards(cards)
    if existing_rows:
        notes = []
        for a_id, b_id, title in existing_rows:
            if a_id in by_id and b_id in by_id:
                notes.append(f"- ({by_id[a_id]['num']}, {by_id[b_id]['num']}) {title}")
            else:
                notes.append(f"- {title}")
        body += "\n\nAlready-recorded tensions (do NOT repeat these pairs or tensions):\n" + "\n".join(notes)

    try:
        a = egress.ask(conn, client, cfg.model, cfg.effort, system, SCHEMA, body,
                       segment_ids=all_segs, prompt_version=pv, monthly_cap_usd=monthly_cap_usd,
                       policy=egress.POLICY_VERSION, max_tokens=cfg.max_tokens,
                       read=lambda ans: _read_tensions(ans, len(cards), top))
    except llm.Stop as exc:
        stats["stopped"] = str(exc)[:200]
        return stats
    stats["cost_usd"] = round(a.cost_usd, 4)
    if a.failed or a.refused or a.data is None:
        stats["skipped_reason"] = "failed"
        return stats

    by_num = {c["num"]: c for c in cards}
    with conn.transaction():
        for x in a.data:
            c_a, c_b = sorted((by_num[x["a"]], by_num[x["b"]]), key=lambda c: c["idea_id"])
            pair = (c_a["idea_id"], c_b["idea_id"])
            if pair in existing_pairs:
                continue
            existing_pairs.add(pair)
            s_ids = sorted({s for s in c_a["segment_ids"]} | {s for s in c_b["segment_ids"]})
            cur = conn.execute(
                """INSERT INTO im.tensions (a, b, kind, title, why, segment_ids, method, card_count, egress_id)
                   VALUES (%s::uuid, %s::uuid, %s, %s, %s, %s::uuid[], %s, %s, %s)
                   ON CONFLICT (a, b) DO NOTHING""",
                (pair[0], pair[1], x["kind"], x["title"], x["why"], s_ids, pv, len(cards), a.egress_id))
            if (cur.rowcount or 0) > 0:
                stats["proposed"] += 1
    return stats
