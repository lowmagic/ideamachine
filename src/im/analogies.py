"""Live Analogies stage (decision 0010: an analogy is a lens, not a connection; migration 074).

Finds cross-topic structural analogies across all non-dismissed Syntheses, Pinned, and Canonical cards in a single
prompt (defaulting to thinkingmachines/inkling-2-small at medium effort, ~$0.009/run). Stores proposals in
`im.analogies` for `/analogies`, where one click promotes any analogy into a real lens in `im.lenses`.
"""

from im import analogy_trial, egress, llm
from im.config import SynthesizeConfig

MIN_CARDS = 5
NEW_CARDS_TRIGGER = 10
DEFAULT_TOP = 8


def _clean(text: str) -> str:
    return " ".join((text or "").split())


def _eligible_cards(conn) -> tuple[list[dict], list]:
    """All non-dismissed Syntheses, Pinned, and Canonical cards in pub.cards, plus deduplicated segment_ids."""
    dismissed = {str(r[0]) for r in conn.execute(
        """SELECT idea_id FROM (
             SELECT DISTINCT ON (idea_id) idea_id, kind FROM pub.feedback_events
             WHERE kind IN ('idea_keep', 'idea_unkeep', 'idea_dismiss')
             ORDER BY idea_id, event_id DESC
           ) x WHERE kind = 'idea_dismiss'""")}
    rows = conn.execute(
        """SELECT c.idea_id::text, c.title, c.statement, d.segment_ids
           FROM pub.cards c JOIN im.ideas d USING (idea_id)
           WHERE c.origin = 'synthesis' OR c.kept_as IN ('pinned', 'canonical')
           ORDER BY c.idea_id""").fetchall()
    cards = []
    segs: set = set()
    for iid, title, stmt, sids in rows:
        if iid in dismissed:
            continue
        cards.append({"num": len(cards) + 1, "idea_id": iid, "title": _clean(title),
                      "statement": _clean(stmt), "segment_ids": list(sids or ())})
        if sids:
            segs.update(sids)
    return cards, sorted(segs)


def _existing_names(conn) -> list[str]:
    lenses = [r[0] for r in conn.execute("SELECT name FROM pub.lenses ORDER BY lower(name)")]
    prev = [r[0] for r in conn.execute("SELECT name FROM im.analogies ORDER BY created_at DESC LIMIT 60")]
    seen: list[str] = []
    for n in lenses + prev:
        if n and n.lower() not in {x.lower() for x in seen}:
            seen.append(n)
    return seen


def stage(conn, client, monthly_cap_usd: float = 20.0, cfg: SynthesizeConfig = SynthesizeConfig(),
          force: bool = False, top: int = DEFAULT_TOP) -> dict:
    """Propose up to `top` new cross-topic structural analogies across Syntheses + Pinned + Canonical cards.
    When `force` is False, skips unless at least NEW_CARDS_TRIGGER new eligible cards have arrived since the last run
    (or never run yet with >= MIN_CARDS cards)."""
    cards, all_segs = _eligible_cards(conn)
    last_count = conn.execute(
        "SELECT card_count FROM im.analogies ORDER BY created_at DESC LIMIT 1").fetchone()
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

    system = analogy_trial.SYSTEM_TEMPLATE.format(top=top)
    pv = f"analogies-1:{llm.version(system, analogy_trial.SCHEMA, cfg.model, cfg.effort)[:12]}"
    existing = _existing_names(conn)
    body = analogy_trial._format_cards(cards)
    if existing:
        body += "\n\nAlready-existing lenses or analogies (do NOT repeat these; propose genuinely different moves):\n"
        body += "\n".join(f"- {n}" for n in existing)

    try:
        a = egress.ask(conn, client, cfg.model, cfg.effort, system, analogy_trial.SCHEMA, body,
                       segment_ids=all_segs, prompt_version=pv, monthly_cap_usd=monthly_cap_usd,
                       policy=egress.POLICY_VERSION, max_tokens=cfg.max_tokens,
                       read=lambda ans: analogy_trial._read_analogies(ans, len(cards), top))
    except llm.Stop as exc:
        stats["stopped"] = str(exc)[:200]
        return stats
    stats["cost_usd"] = round(a.cost_usd, 4)
    if a.failed or a.refused or a.data is None:
        stats["skipped_reason"] = "failed"
        return stats

    by_num = {c["num"]: c for c in cards}
    existing_lower = {n.lower() for n in existing}
    with conn.transaction():
        for x in a.data:
            if x["name"].lower() in existing_lower:
                continue
            existing_lower.add(x["name"].lower())
            cited = [by_num[i] for i in x["card_ids"]]
            c_ids = [c["idea_id"] for c in cited]
            s_ids = sorted({s for c in cited for s in c["segment_ids"]})
            conn.execute(
                """INSERT INTO im.analogies (name, definition, why, card_ids, segment_ids, method,
                     card_count, egress_id)
                   VALUES (%s, %s, %s, %s::uuid[], %s::uuid[], %s, %s, %s)""",
                (x["name"], x["definition"], x["why"], c_ids, s_ids, pv, len(cards), a.egress_id))
            stats["proposed"] += 1
    return stats
