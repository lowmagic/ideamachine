"""Live Synthesis stage (docs/design/synthesis.md; ROADMAP-v2 Synthesis, decision 0010).

Reads qualifying connected neighborhoods (`lens.neighbourhoods` over `pub.card_links`, >= 3 cards across >= 2
conversations), asks the configured model (`[synthesize]`, default thinkingmachines/inkling-2-small at medium effort)
whether the neighborhood synthesizes into one higher-level idea, and if so inserts an `origin = 'synthesis'` card
(`maturity = 'candidate'`) linked to its source clusters via `im.lineage` (`kind = 'synthesizes'`).

Every read is logged in `im.syntheses` by `(neighborhood_key, method)` with `input_hash`: unchanged neighborhoods
aren't sent again, declines stick, and a method change is held by the re-read gate (`im.reread`) until
`im reread synthesize`.
"""

import hashlib

from im import citations, egress, lattice, llm, reread, synth_trial
from im.config import SynthesizeConfig

STAGE_PREFIX = "synth-1"
MIN_NEW_CARDS = 3      # a shifted neighborhood needs at least this many uncovered cards to synthesize again
MAX_OVERLAP = 0.5      # ...and less than half of its cards already covered by a previously read neighborhood


def method_version(cfg: SynthesizeConfig) -> str:
    return f"{STAGE_PREFIX}:{llm.version(synth_trial.SYSTEM_V1, synth_trial.SCHEMA, cfg.model, cfg.effort)[:12]}"


def _neighborhood_key(member_ids: list[str]) -> str:
    return hashlib.sha256(",".join(sorted(member_ids)).encode()).hexdigest()[:16]


def _is_covered(members: set[str], prior_sets: list[set[str]]) -> bool:
    """True when `members` overlaps a previously read neighborhood too heavily to warrant another synthesis."""
    if not members:
        return True
    for prior in prior_sets:
        if not prior:
            continue
        if len(members - prior) < MIN_NEW_CARDS or len(members & prior) / len(members) >= MAX_OVERLAP:
            return True
    return False


def _pending(conn, method: str) -> tuple[list[dict], list[tuple[dict, str, int]]]:
    """Qualifying neighborhoods split by the re-read gate: (todo, held).

    A neighborhood already read under `method` is skipped (even if a member's quote or edge changed, so we don't
    orphan duplicate syntheses). One processed under another method with the same `input_hash` is held (as
    `(entry, old_method, old_egress_id)`). A shifted neighborhood with a new key is skipped if it heavily overlaps
    any previously read neighborhood (`_is_covered`)."""
    nbs = synth_trial._qualifying_neighborhoods(conn)
    if not nbs:
        return [], []
    entries = []
    for nb in nbs:
        members = sorted(c["idea_id"] for c in nb["cards"])
        prompt = synth_trial._format_neighborhood(nb)
        entries.append({
            "nb": nb,
            "key": _neighborhood_key(members),
            "members": members,
            "prompt": prompt,
            "input_hash": hashlib.sha256(prompt.encode()).hexdigest(),
        })
    keys = [e["key"] for e in entries]
    existing: dict[str, list[tuple[str, str, int]]] = {}
    for k, m, ih, eid in conn.execute(
            """SELECT neighborhood_key, method, input_hash, egress_id
               FROM im.syntheses WHERE neighborhood_key = ANY(%s) ORDER BY created_at DESC""", (keys,)):
        existing.setdefault(k, []).append((m, ih, eid))
    prior_sets = [
        {str(x) for x in m_ids}
        for (m_ids,) in conn.execute("SELECT member_ids FROM im.syntheses")
        if m_ids
    ]
    todo, held = [], []
    for e in entries:
        prev = existing.get(e["key"], [])
        if any(m == method for m, _, _ in prev):
            continue
        same_input = [(m, eid) for m, ih, eid in prev if ih == e["input_hash"]]
        if same_input:
            held.append((e, same_input[0][0], same_input[0][1]))
        elif not _is_covered(set(e["members"]), prior_sets):
            todo.append(e)
    return todo, held


def held(conn, cfg: SynthesizeConfig = SynthesizeConfig()) -> dict | None:
    """Re-read gate report for `im pending` and `im reread synthesize --limit 0`."""
    method = method_version(cfg)
    _, h = _pending(conn, method)
    if not h:
        return None
    return reread.report("synthesize", [m for _, m, _ in h], method,
                         reread.estimate(conn, [eid for _, _, eid in h], lambda _: cfg.model))


def _origin_observations(conn, idea_ids: list[str]) -> dict[str, list]:
    """idea_id -> list of origin observation_ids (citations.ORIGIN_OBSERVATIONS) so checks.UNCITED holds."""
    out: dict[str, list] = {}
    for iid, oid in conn.execute(
            f"WITH o AS ({citations.ORIGIN_OBSERVATIONS}) "
            f"SELECT idea_id::text, observation_id FROM o WHERE idea_id = ANY(%s::uuid[]) ORDER BY 1, 2",
            (idea_ids,)):
        out.setdefault(iid, []).append(oid)
    return out


def stage(conn, client, monthly_cap_usd: float = 20.0, limit: int | None = None,
          cfg: SynthesizeConfig = SynthesizeConfig(), held_only: bool = False,
          embedder=None) -> dict:
    """Synthesize due connected neighborhoods (or only held ones with `held_only`), at most `limit`. When `embedder`
    is given and any new syntheses are created, embeds and places cards so they appear on the sky immediately."""
    method = method_version(cfg)
    todo, h = _pending(conn, method)
    stats: dict = {"method": method, "model": cfg.model, "pending": len(todo),
                   "synthesized": 0, "declined": 0, "failed": 0, "cost_usd": 0.0, "stopped": None}
    if held_only:
        todo = [e for e, _, _ in h]
        stats["pending"] = len(todo)
    if limit == 0 or not todo:
        return reread.add(stats, None if held_only else (
            reread.report("synthesize", [m for _, m, _ in h], method,
                          reread.estimate(conn, [eid for _, _, eid in h], lambda _: cfg.model)) if h else None))
    done_keys: set[str] = set()
    for e in todo[:limit] if limit is not None else todo:
        nb = e["nb"]
        try:
            a = egress.ask(conn, client, cfg.model, cfg.effort, synth_trial.SYSTEM_V1, synth_trial.SCHEMA,
                           e["prompt"], segment_ids=nb["segment_ids"], prompt_version=method,
                           monthly_cap_usd=monthly_cap_usd, policy=egress.POLICY_VERSION,
                           max_tokens=cfg.max_tokens,
                           read=lambda ans, n=len(nb["cards"]): synth_trial._read_synthesis(ans, n))
        except llm.Stop as exc:
            stats["stopped"] = str(exc)[:200]
            break
        stats["cost_usd"] += a.cost_usd
        if a.failed or a.refused or a.data is None:
            stats["failed"] += 1
            continue
        data = a.data
        with conn.transaction():
            idea_id = None
            if data["synthesizable"]:
                src_ids = [nb["cards"][i - 1]["idea_id"] for i in data["source_ids"]]
                seg_rows = conn.execute(
                    "SELECT DISTINCT unnest(segment_ids) FROM im.ideas WHERE idea_id = ANY(%s::uuid[])",
                    (src_ids,)).fetchall()
                seg_ids = [r[0] for r in seg_rows]
                origins = _origin_observations(conn, src_ids)
                idea_id = conn.execute(
                    """INSERT INTO im.ideas (title, statement, origin, segment_ids)
                       VALUES (%s, %s, 'synthesis', %s) RETURNING idea_id""",
                    (data["title"], data["statement"], seg_ids)).fetchone()[0]
                for sid in src_ids:
                    conn.execute(
                        """INSERT INTO im.lineage (from_id, to_id, kind, method, cited_observation_ids)
                           VALUES (%s, %s, 'synthesizes', %s, %s)
                           ON CONFLICT (from_id, to_id, kind) DO NOTHING""",
                        (idea_id, sid, method, origins.get(sid, [])))
                stats["synthesized"] += 1
            else:
                stats["declined"] += 1
            conn.execute(
                """INSERT INTO im.syntheses (neighborhood_key, member_ids, input_hash, method,
                     synthesizable, idea_id, egress_id)
                   VALUES (%s, %s::uuid[], %s, %s, %s, %s, %s)
                   ON CONFLICT (neighborhood_key, method) DO UPDATE
                   SET member_ids = excluded.member_ids, input_hash = excluded.input_hash,
                       synthesizable = excluded.synthesizable, idea_id = excluded.idea_id,
                       egress_id = excluded.egress_id, created_at = now()""",
                (e["key"], e["members"], e["input_hash"], method, data["synthesizable"], idea_id, a.egress_id))
        done_keys.add(e["key"])
    if stats["synthesized"] and embedder is not None:
        lattice._idea_matrix(conn, embedder)
        stats["placed"] = lattice.place(conn, embedder.model_version)
    stats["cost_usd"] = round(stats["cost_usd"], 4)
    remaining = [x for x in h if x[0]["key"] not in done_keys]
    held_rep = reread.report("synthesize", [m for _, m, _ in remaining], method,
                             reread.estimate(conn, [eid for _, _, eid in remaining], lambda _: cfg.model)) \
        if remaining else None
    return reread.add(stats, held_rep)
