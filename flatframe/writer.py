"""WRITER + CRITIC: a 40-50 s documentary script built only from verified claims.

draft (writer) -> deterministic gates (script_check) + critic (a different model) -> rewrite the best draft so far
with both sets of fixes, or patch only its broken lines when 1-2 rule problems are left -> ... (writing.rewrite_rounds).
Drafts rank by fewest rule problems, then critic score; if the best one does not pass the topic is rejected.
"""

import json
import re

from . import lessons, script_check
from .common import StageError, fill, log, prompt


def _claims_for_prompt(claims):
    return [{"id": c["id"], "role": c["role"], "fact": c["text"]} for c in claims]


def _shape_error(obj):
    """Why a writer reply cannot be used as a script, or None. Checked BEFORE anything reads or fills in the lines."""
    if not isinstance(obj, dict):
        return "the reply must be one JSON object"
    lines = obj.get("lines")
    if not isinstance(lines, list) or not lines:
        return '"lines" must be a non-empty list of line objects'
    for k, l in enumerate(lines, 1):
        if not isinstance(l, dict):
            return f"line {k} is a {type(l).__name__}, not an object like {LINE_EXAMPLE}"
        if not isinstance(l.get("text"), str):
            return f'line {k} needs a "text" string'
        if not isinstance(l.get("section"), str):
            return f'line {k} needs a "section" string'
        if not isinstance(l.get("speaker", "narrator"), str):
            return f'line {k}: "speaker" must be a string'
        claims = l.get("claims")
        if claims is not None and not (isinstance(claims, list) and all(isinstance(c, str) for c in claims)):
            return f'line {k}: "claims" must be a list of claim ids like ["C1"]'
    return None


LINE_EXAMPLE = '{"section": "hook", "speaker": "narrator", "text": "...", "claims": ["C1"], "card": false}'


def _ask(session, role, system, user, shape_error, max_tokens, avoid=()):
    """One JSON reply that passes `shape_error`; a malformed one is asked again once, then the topic is rejected."""
    for attempt in range(2):
        obj, model = session.json(role, system, user, max_tokens=max_tokens, avoid=avoid)
        why = shape_error(obj)
        if not why:
            return obj, model
        log(f"{role}: reply has the wrong shape ({why}){', asking again' if attempt == 0 else ''}", "WARN")
        user += f"\n\nYour last reply could not be used: {why}. Reply again with ONE JSON object in the exact format asked."
    raise StageError(f"{role} returned unusable JSON twice: {why}")


def _draft(cfg, session, idea, claims, fixes=None, previous=None, avoid=(), surgical=False):
    w = cfg["writing"]
    user = fill(
        prompt("script.md"),
        title=idea["title"],
        question=idea["question"],
        hook=idea["hook"],
        payoff=idea["payoff"],
        claims=json.dumps(_claims_for_prompt(claims), ensure_ascii=False, indent=1),
        words_min=str(w["words_min"]),
        words_max=str(w["words_max"]),
        hook_words=str(w["hook_max_words"]),
        metaphors=json.dumps(idea.get("visual_metaphors") or [], ensure_ascii=False),
    )
    if fixes and surgical:
        user += (
            "\n\n# PATCH\nThis draft is nearly done:\n"
            + json.dumps(previous, ensure_ascii=False, indent=1)
            + "\n\nChange ONLY the line(s) needed to fix these problems. Copy every other line, the title and the "
            "hero_object exactly as they are:\n" + "\n".join(f"- {f}" for f in fixes)
        )
    elif fixes:
        user += (
            "\n\n# REWRITE\nYour previous draft:\n"
            + json.dumps(previous, ensure_ascii=False, indent=1)
            + "\n\nFix ALL of these problems, keep what works:\n"
            + "\n".join(f"- {f}" for f in fixes)
        )
    obj, model = _ask(session, "writer", lessons.system("writer_system.md", "writer"), user, _shape_error, 5000, avoid)
    obj["written_by"] = model
    for l in obj["lines"]:
        l.setdefault("speaker", "narrator")
        l["claims"] = l.get("claims") or []
        l["card"] = bool(l.get("card"))
    return obj


def tidy(script, claims):
    """Mechanical fixes that change no fact: section order, one hook line, unknown claim ids dropped, 2-4 short [CARD]
    lines. Everything with meaning (facts, skit, reveal) stays with the writer and the rules."""
    order = list(script_check.SECTIONS)
    lines = [l for l in script.get("lines", []) if str(l.get("text", "")).strip()]
    for l in lines:
        if l.get("section") not in order:
            l["section"] = "build"
    lines.sort(key=lambda l: order.index(l["section"]))  # stable: keeps the writer's order inside a section
    for l in [l for l in lines if l["section"] == "hook"][1:]:
        l["section"] = "suspense"
    known = {c["id"] for c in claims}
    for l in lines:
        l["claims"] = [c for c in l.get("claims") or [] if c in known]
        words = len(str(l["text"]).split())
        if l.get("card") and (words > 9 or l.get("speaker", "narrator") != "narrator" or l["section"] == "hook"):
            l["card"] = False
    cards = [l for l in lines if l.get("card")]
    for l in cards[4:]:
        l["card"] = False
    if len(cards) < 2:
        spare = sorted(
            (
                l
                for l in lines
                if not l.get("card")
                and l.get("speaker", "narrator") == "narrator"
                and l["section"] in ("suspense", "build", "escalation")
                and len(str(l["text"]).split()) <= 9
            ),
            key=lambda l: len(str(l["text"]).split()),
        )
        for l in spare[: 2 - len(cards)]:
            l["card"] = True
    script["lines"] = lines
    script["comment_hook"] = comment_hook(script)
    return script


def comment_hook(script):
    """the outro question: 3-8 words ending in '?', else a safe question about the story (never empty)"""
    q = re.sub(r"\s+", " ", str(script.get("comment_hook") or "")).strip().strip('"')
    if q and not q.endswith("?"):
        q = q.rstrip(".!") + "?"
    if 3 <= len(q.split()) <= 8 and not re.search(r"comment|let me know|subscribe|like and", q, re.IGNORECASE):
        return q
    return "Would you have done the same?"


def _critic_shape_error(obj):
    if not isinstance(obj, dict) or not isinstance(obj.get("scores"), dict):
        return 'the reply must be a JSON object with a "scores" object'
    return None


def _num(v):
    try:
        return max(0.0, min(10.0, float(v)))
    except (TypeError, ValueError):
        return 0.0


def _texts(v):
    return [str(x) for x in v] if isinstance(v, list) else [str(v)] if v else []


def _critique(cfg, session, script, claims, avoid):
    obj, model = _ask(
        session,
        "critic",
        lessons.system("critic_system.md", "script_critic"),
        fill(
            prompt("script_critic.md"),
            script=json.dumps(script, ensure_ascii=False, indent=1),
            claims=json.dumps(_claims_for_prompt(claims), ensure_ascii=False, indent=1),
        ),
        _critic_shape_error,
        3000,
        avoid,
    )
    keys = ("hook", "suspense", "progression", "clarity", "payoff", "ending", "visual")
    scores = {k: _num(obj["scores"].get(k)) for k in keys}
    raw = round(sum(scores.values()) / len(keys), 2)
    flags = _texts(obj.get("accuracy_flags"))
    return {
        "scores": scores,
        "overall": min(raw, 5.0) if flags else raw,
        "raw_overall": raw,
        "fixes": _texts(obj.get("fixes"))[:8],
        "accuracy_flags": flags,
        "by": model,
    }


FACT_RULES = ("facts no cited claim", "gives away the answer", "must cite", "not verified", "title must be about")


def confirm_flags(review, probs):
    """A free critic often flags 'accuracy' that is not there. The fact check in code (every number, name and claim
    against the verified sources) decides: when it finds no fact problem, the critic's flags stay as rewrite advice
    but do not cap the score."""
    if review["accuracy_flags"] and not any(any(k in p for k in FACT_RULES) for p in probs):
        review = dict(review, overall=review["raw_overall"], flags_unconfirmed=True)
    return review


def rank_key(probs, review):
    """Fewer rule problems ALWAYS beat a higher critic score; the critic breaks ties."""
    return (-len(probs), review["overall"])


def length_fix(w, script):
    """None, or the concrete instruction for a script under words_min: how many words and lines to add"""
    n, lo = script_check.word_count(script), int(w["words_min"])
    if n >= lo:
        return None
    need = lo - n + 6  # land inside the range, not on its edge
    return (
        f"LENGTH: the script is {n} words; it needs {lo}-{w['words_max']}. Write the FULL script again with about "
        f"{need} more words = about {-(-need // 6)} more short lines (about 6 words each), spread over suspense, build "
        "and escalation, using only the claims given. Keep the hook, the reveal and every fact."
    )


def write(cfg, session, idea, claims, topic=""):
    """-> (script, review) or raises StageError. Every rewrite starts from the best draft so far (a worse rewrite never
    replaces it); a draft with 1-2 rule problems and a good critic score is patched line by line, not rewritten."""
    w = cfg["writing"]
    best = None  # (key, draft, review, problems)
    base, fixes, surgical = None, None, False
    for rnd in range(int(w["rewrite_rounds"]) + 1):
        draft = tidy(_draft(cfg, session, idea, claims, fixes, base, surgical=surgical), claims)
        probs = script_check.check(cfg, draft, claims, topic)
        review = confirm_flags(_critique(cfg, session, draft, claims, avoid=(draft["written_by"],)), probs)
        log(
            f"script round {rnd + 1}{' (patch)' if surgical else ''}: {script_check.word_count(draft)} words, "
            f"critic {review['overall']} ({review['by']}), {len(probs)} rule problem(s)"
        )
        for p in probs[:6]:
            log(f"  rule: {p}", "WARN")
        key = rank_key(probs, review)
        if best is None or key > best[0]:
            best = (key, draft, review, probs)
        else:
            log("  worse than the best draft so far; it is discarded")
        _, base, b_review, b_probs = best
        if not b_probs and b_review["overall"] >= float(w["good_enough"]):
            break
        # too short (script_check's "N words; needs" rule) = a full rewrite with more lines; a line patch can't add 20+ words
        short = length_fix(w, base) if any("words; needs" in p for p in b_probs) else None
        surgical = not short and 0 < len(b_probs) <= 2 and not b_review["accuracy_flags"] and b_review["overall"] >= float(cfg["quality"]["min_script_score"])
        fixes = (
            list(b_probs) if surgical else (b_probs + b_review["fixes"] + ([short] if short else []) + [f"ACCURACY: {a}" for a in b_review["accuracy_flags"]])
        )
    _, draft, review, probs = best
    review["rule_problems"] = probs
    if probs:
        raise StageError("script failed the rules after rewrites: " + "; ".join(probs[:4]))
    if review["overall"] < float(cfg["quality"]["min_script_score"]):
        raise StageError(f"script scored {review['overall']} (< {cfg['quality']['min_script_score']}) after rewrites")
    return draft, review
