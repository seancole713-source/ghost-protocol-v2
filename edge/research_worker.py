"""The research worker: Claude researches catalysts BEFORE the card, a second
Claude reviews, and only reviewed, cited claims can feed a decision.

Why before: a claim made after a forecast was issued is hindsight -- the claim
contract (edge/research.py) quarantines it. So the worker runs from 08:30 ET up to
the card deadline (09:28 ET, edge/pipeline.RESEARCH_WINDOW), one mover per
scheduler tick, after that tick's card step; a card reads only what FINISHED
before it was issued, and a mover not researched in time stays not_researched.

Author and reviewer are both Claude, with web search. They share a model and
read the same web, so their agreement is recorded as CORRELATED, never as
independent evidence. The reviewer's job is mechanical checking -- right
company, contradictions, dilution the author missed, staleness -- not a second
opinion to be counted.

It spends the operator's API money, so it is OFF unless EDGE_RESEARCH_ENABLED
is set, and it stops for the day at EDGE_RESEARCH_DAILY_USD (default $3),
computed from each response's real token and search usage -- and from calls that
FAILED, which can be billed too (a timed-out request may have run to the end).
A failed call is recorded, charged, and retried at most once, after a backoff
(audit U70); it is never re-run every tick.

Searching (fixed 2026-09-26): research produced nothing on 2026-09-23/24/25. The
author had 5 searches per request while its prompt listed nine kinds of event;
it fanned out one query per kind in a single batch, went past max_uses ("Server
tool use limit exceeded") on the first round, could not open a page, saw only
titles, and discarded what it had found. Now: one symbol per request, a stated
search plan (broad first, then dilution, then confirm), a small page-open
allowance, and what it found before a limit is reported and reviewed, not dropped.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from edge import research as RS
from edge import research_budget as RB
from edge.contracts import ET

MODEL = "claude-opus-5-5"
# claude-opus-5-5 list prices, USD per token, and per web search; cache reads bill at 5% of
# input (platform.claude.com/docs/en/about-claude/pricing).
PRICE_IN, PRICE_OUT, PRICE_SEARCH = 4.00 / 1e6, 20.00 / 1e6, 10.00 / 1000
PRICE_CACHE_READ = PRICE_IN * 0.05
AUTHOR, REVIEWER = f"{MODEL}/author", f"{MODEL}/reviewer"

# Server-tool allowances PER REQUEST, and one request researches ONE symbol. Enough to find and confirm
# one dated catalyst plus a dilution check; the prompts say how to spend them. A search bills $0.01; a
# page open bills only as input tokens, bounded by FETCH_MAX_TOKENS.
AUTHOR_SEARCHES, AUTHOR_FETCHES, FETCH_MAX_TOKENS = 8, 2, 6000
REVIEWER_SEARCHES = 4

# A call that raised may still have been billed (a timeout can fire after the server finished), so it
# is charged at this estimate -- about the dearest research call seen -- and the cap can only
# over-count. Rejections before any work (4xx incl. 429, and 529 overloaded) are not billed.
FAILED_CALL_USD = 0.35
# A symbol whose call failed is retried at most MAX_ATTEMPTS times a day, no sooner than RETRY_AFTER_S
# after the failure. The research window is 08:30-09:28 ET; MAX_ATTEMPTS keeps it to one retry.
RETRY_AFTER_S, MAX_ATTEMPTS = 15 * 60, 2

AUTHOR_PROMPT = """You research one stock for a trading-research ledger. Your output is checked
mechanically and anything unsupported is discarded, so precision beats coverage.

Stock: {symbol}. Research cutoff: {cutoff} (US/Eastern). Only use information published
before the cutoff and within the 24 hours before it.

Find dated, company-specific events for {symbol}: earnings or guidance, FDA/regulatory
decisions, material contracts, M&A, index inclusion, analyst actions with a price target.
Also look specifically for anything dilutive (offerings, ATM programs, registered directs,
warrants) and for reverse splits, and report those as claims too. Dilution means the COMPANY
issues new shares: a primary offering, ATM program, registered direct, PIPE, warrants or
convertibles. A secondary offering in which only existing holders sell adds no new shares and is
NOT dilution: report it with kind "other", never "offering_dilution". A deal that mixes both is.

Search budget: at most {searches} web searches and {fetches} page opens for this whole task;
anything past that fails. Search one query at a time, in this order:
1. One broad search for {symbol}'s latest news. Read the results before searching again.
2. One search for dilution or a reverse split at {symbol} (offering, ATM, warrants, reverse split).
3. Use what is left only to confirm an event you already found: open its press release, filing or
   article (web_fetch) for the exact sentence and publish time.
Do NOT run one search per event type, and do not batch several searches at once.
If a search or page open fails or the limit is reached, stop searching and report the claims that
the results you already have support. Do not drop them because you could not search more.

Rules:
- One checkable fact per claim. Every claim cites at least one URL and quotes the sentence it rests
  on: from the page if you opened it, otherwise the headline or snippet the search result showed.
- If the only date you have is relative ("1 day ago"), report the claim only if that date could fall
  inside the window, set published_at to null, and state the relative date in the claim's "unknowns".
- Numbers carry units.
- No predictions, no price targets of your own, no probabilities or confidence percentages.
- Sector or policy news that does not name {symbol} is not a company catalyst; if that is all
  you find, return no claims and say so in "unknowns".

Reply with ONLY a JSON object, no prose, in this shape:
{{"claims": [{{"kind": one of {kinds}, "statement": str, "value": number or null,
  "unit": str or null, "citations": [{{"url": str, "quote": str, "published_at": ISO-8601 or null}}],
  "unknowns": [str]}}], "unknowns": [str]}}"""

REVIEWER_PROMPT = """You check another researcher's claims about the stock {symbol} before they
enter a trading-research ledger. Research cutoff: {cutoff} (US/Eastern). Use web search to verify.

Claims:
{claims}

Search budget: at most {searches} web searches in total, one query at a time. Use one on {symbol}'s
recent SEC filings and offerings, and the rest only on the claim that matters most. Do not search
once per claim. If search fails or the limit is reached, stop and answer from what you verified.

Check, and only report what you verified (null for what you could not check):
- entity_ok: are the claims about {symbol} itself, not a similarly named company or a sector?
- contradictions: statements a primary source (company release, SEC filing) contradicts.
- dilution_found: is there an offering, ATM program, registered direct or warrant issue in the
  last 30 days that the claims do not mention? Count only new shares issued by the company: a
  secondary sale by existing holders alone is not dilution.
- stale: were the events already public before the prior trading day's close?

Reply with ONLY a JSON object:
{{"entity_ok": bool or null, "contradictions": [str], "dilution_found": bool or null,
  "stale": bool or null, "notes": str}}"""

# Sent once, only when a search limit or error left the author without a usable JSON reply: what it
# already saw is turned into claims (then reviewed like any other) instead of being thrown away.
FINISH_PROMPT = """Searching is over for this task (a search limit or error was reached). Using ONLY the
results you have already seen above, reply now with the JSON object in the shape asked for. Include
every claim those results support, cited as the rules say, and put what you could not check in
"unknowns"."""


class CallFailed(Exception):
    """A research call raised. Carries what it cost: completed responses plus an estimate for the
    failed request, which may have been billed (audit U70)."""

    def __init__(self, cost: float, error: str):
        super().__init__(error)
        self.cost, self.error = cost, error


def _failed_call_charge(exc: BaseException) -> float:
    code = getattr(exc, "status_code", None)
    if isinstance(code, int) and (code < 500 or code == 529):
        return 0.0            # rejected before any work: not billed
    return FAILED_CALL_USD    # timeout, dropped connection, 5xx: may have run, so count it


def enabled() -> bool:
    return os.getenv("EDGE_RESEARCH_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}


def daily_cap_usd() -> float:
    try:
        cap = float(os.getenv("EDGE_RESEARCH_DAILY_USD", "3"))
        return max(0.0, cap) if math.isfinite(cap) else 0.0
    except ValueError:
        return 3.0


def _client():
    import anthropic
    # No SDK retries: a retried timeout is billed twice and was counted zero times. A failed call is
    # charged and retried by research_symbol's backoff instead (audit U70).
    return anthropic.Anthropic(timeout=110.0, max_retries=0)


def probe(client=None):
    """One tiny real call with the research worker's own settings -- model, betas, fallback --
    and which model actually SERVED it (a server-side fallback can answer instead)."""
    from edge.providers import base as B
    cap, prov = "llm.research.author", "anthropic"
    state = f"research {'ON' if enabled() else 'OFF (EDGE_RESEARCH_ENABLED)'}, cap ${daily_cap_usd():g}/day"
    if not (os.getenv("ANTHROPIC_API_KEY") or "").strip():
        return B.Probe(cap, prov, B.NO_KEY, note=f"ANTHROPIC_API_KEY not set; {state}")
    try:
        c = client or _client()
        resp = c.beta.messages.create(
            model=MODEL, max_tokens=300,
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            thinking={"type": "adaptive"}, output_config={"effort": "low"},
            messages=[{"role": "user", "content": "Reply with the single word OK."}],
        )
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "status_code", None)
        msg = str(getattr(exc, "message", "") or exc)[:160]
        return B.Probe(cap, prov, B.classify(code) if code else B.ERROR, http_status=code,
                       note=f"{MODEL} test call failed: {type(exc).__name__}: {msg}; {state}")
    served = str(getattr(resp, "model", "") or "")
    if resp.stop_reason == "refusal":
        return B.Probe(cap, prov, B.ERROR, http_status=200, note=f"{MODEL} refused the test call; {state}")
    who = f"served by {served}" if served and served != MODEL else "served by it"
    return B.Probe(cap, prov, B.OK, http_status=200, rows=1,
                   note=f"using {MODEL} (test call answered, {who}); {state}")


def cost_usd(usage: Any) -> float:
    if usage is None:
        return 0.0
    searches = 0
    stu = getattr(usage, "server_tool_use", None)
    if stu is not None:
        searches = int(getattr(stu, "web_search_requests", 0) or 0)
    tokens_in = (getattr(usage, "input_tokens", 0) or 0) + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
    return (tokens_in * PRICE_IN + (getattr(usage, "cache_read_input_tokens", 0) or 0) * PRICE_CACHE_READ
            + (getattr(usage, "output_tokens", 0) or 0) * PRICE_OUT + searches * PRICE_SEARCH)


NOT_RESEARCHED = "not_researched"
# What a failed search looks like when it only surfaces in the model's own words (the tool's
# error block is the primary signal; this catches the author reporting it, e.g. in "unknowns").
_TOOL_FAILURE = re.compile(
    r"tool use limit|server tool|max_uses_exceeded|too_many_requests|"
    r"(web[ _-]?search|search tool)\b.{0,40}\b(fail|error|unavailable|limit|exceeded)", re.I)


def _tool_errors(content: Any) -> List[str]:
    """Server web-search errors in one response. They do not raise: the result block's content is
    a single error object (e.g. error_code "max_uses_exceeded") where a success is a list."""
    out = []
    for b in content or []:
        if getattr(b, "type", "") != "web_search_tool_result":
            continue
        c = getattr(b, "content", None)
        if isinstance(c, (list, tuple)):
            continue
        code = getattr(c, "error_code", None) if not isinstance(c, dict) else c.get("error_code")
        out.append(str(code or "unknown_error"))
    return out


def _fetch_errors(content: Any) -> List[str]:
    """Page-open (web_fetch) errors in one response. A success is ONE result object, not a list, so an
    error is told apart by its error_code. Kept apart from search errors: a page that would not open
    does not mean the search could not run."""
    out = []
    for b in content or []:
        if getattr(b, "type", "") != "web_fetch_tool_result":
            continue
        c = getattr(b, "content", None)
        code = c.get("error_code") if isinstance(c, dict) else getattr(c, "error_code", None)
        if code:
            out.append(str(code))
    return out


def not_researched_reason(rec: Optional[Dict[str, Any]]) -> Optional[str]:
    """Why a research record is NOT a research result, or None when it is one.

    A search tool that failed, or an author whose output was unusable, found nothing because it
    could not look -- that is not "no catalyst", and must never be booked as a rejection. Also
    reads records written before this status existed (claims empty + a tool failure in unknowns).
    """
    if not rec:
        return None
    if rec.get("status") == NOT_RESEARCHED:
        return str(rec.get("not_researched_reason") or "research did not run")
    claims = rec.get("claims") or []
    if claims:
        # Claims made, but the reviewer never produced a usable check: every claim sits in
        # quarantine for THAT reason alone. Unchecked is unknown, not rejected.
        if all(list(c.get("problems") or []) == [RS.NO_USABLE_REVIEW] for c in claims):
            return f"review did not run (reviewer stop={rec.get('reviewer_stop')})"
        # ... or it ran but left checks unanswered (an empty or partial reply): unknown too (EDGE-06).
        if all(RS.unchecked(list(c.get("problems") or [])) for c in claims):
            return f"review incomplete (reviewer stop={rec.get('reviewer_stop')})"
        return None
    if rec.get("author_tool_errors"):
        return f"web search failed: {', '.join(rec['author_tool_errors'])}"
    for u in rec.get("unknowns") or []:
        if str(u).startswith("author output unusable"):
            return str(u)
        if _TOOL_FAILURE.search(str(u)):
            return f"web search failed: {str(u)[:160]}"
    return None


def _tools(max_searches: int, max_fetches: int) -> List[Dict[str, Any]]:
    tools: List[Dict[str, Any]] = [{"type": "web_search_20260209", "name": "web_search", "max_uses": max_searches}]
    if max_fetches:
        tools.append({"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": max_fetches,
                      "max_content_tokens": FETCH_MAX_TOKENS})
    return tools


def _text(resp: Any) -> str:
    return "".join(getattr(b, "text", "") or "" for b in getattr(resp, "content", None) or []
                   if getattr(b, "type", "") == "text")


def _ask(client, prompt: str, *, max_searches: int = 5, max_fetches: int = 0,
         tool_errors: Optional[List[str]] = None, fetch_errors: Optional[List[str]] = None,
         finish: bool = False, budget_left: Optional[float] = None) -> Tuple[Optional[str], float, str]:
    """(final text, cost, stop_reason). ONE request's worth of research: continues server-tool pauses,
    honours refusals. Web-search / page-open errors (result blocks, not exceptions) are appended to
    tool_errors / fetch_errors. With finish=True, a reply left without usable JSON by such an error
    gets one tool-less follow-up that reports what was already found (stop "finish:<reason>").
    A call that raises becomes CallFailed carrying everything spent, the failed request included."""
    messages: List[Dict[str, Any]] = [{"role": "user", "content": prompt}]
    tools = _tools(max_searches, max_fetches)
    total = 0.0
    errors_seen: List[str] = []

    def create(**extra):
        nonlocal total
        if budget_left is not None and total + RB.CALL_HEADROOM_USD > budget_left:
            raise CallFailed(total, "budget_headroom: no further paid call admitted")
        try:
            resp = client.beta.messages.create(
                model=MODEL, max_tokens=16000,
                betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                thinking={"type": "adaptive"}, output_config={"effort": "medium"},
                tools=tools, messages=messages, **extra,
            )
        except Exception as exc:  # noqa: BLE001 - billed or not, the caller must record it
            msg = str(getattr(exc, "message", "") or exc)[:160]
            raise CallFailed(total + _failed_call_charge(exc), f"{type(exc).__name__}: {msg}") from exc
        total += cost_usd(getattr(resp, "usage", None))
        s_err, f_err = _tool_errors(getattr(resp, "content", None)), _fetch_errors(getattr(resp, "content", None))
        errors_seen.extend(s_err + f_err)
        if tool_errors is not None:
            tool_errors.extend(s_err)
        if fetch_errors is not None:
            fetch_errors.extend(f_err)
        return resp

    resp, text, stop = None, None, "pause_limit"
    for _ in range(3):
        resp = create()
        if resp.stop_reason == "refusal":
            return None, total, "refusal"
        text = _text(resp)
        if resp.stop_reason == "pause_turn":
            messages.append({"role": "assistant", "content": resp.content})
            continue
        stop = resp.stop_reason or ""
        break
    if stop == "pause_limit":
        return text or None, total, stop       # whatever it wrote so far; a paused turn cannot be finished
    if finish and _json(text) is None and (errors_seen or _TOOL_FAILURE.search(text or "")):
        messages.append({"role": "assistant", "content": resp.content})
        messages.append({"role": "user", "content": FINISH_PROMPT})
        last = create(tool_choice={"type": "none"})
        if last.stop_reason == "refusal":
            return text, total, "refusal"
        return _text(last), total, f"finish:{last.stop_reason or ''}"
    return text, total, stop


def _json(text: Optional[str]) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        v = json.loads(m.group(0))
    except (json.JSONDecodeError, ValueError):
        return None
    return v if isinstance(v, dict) else None


def _epoch_to_iso(ts: Optional[int]) -> Optional[str]:
    """An epoch as ISO text, TOTAL: US/Eastern when the instant is representable there, else the same
    instant in UTC (exact, not a guess), else None. Epoch 0 is a real instant, not "missing". Never raises:
    a render failure after the paid author call would leave no record and a stranded budget reservation."""
    if ts is None or isinstance(ts, bool):
        return None
    try:
        return datetime.fromtimestamp(ts, tz=ET).isoformat()
    except (OverflowError, OSError, ValueError, TypeError):
        pass
    try:
        return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=ts)).isoformat()
    except (OverflowError, ValueError, TypeError):
        return None


# Require a complete calendar date, separator and clock before assigning an instant.
_DATE_ONLY = re.compile(r"(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{8})")
_PUBLISHED_CLOCK = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:[.,][0-9]{1,6})?)?"
    r"(?P<zone>Z|[+-](?P<hour>[0-9]{2})(?::?(?P<minute>[0-9]{2}))?)?"
)
_EPOCH_WALL = datetime(1970, 1, 1)


def parse_published(value: Any) -> Tuple[Optional[int], Optional[str], Optional[str]]:
    """(epoch, zone provenance, raw text) for a provider's `published_at` (A12-27). TOTAL: never raises.

    The instant is known only when the provider gave a well-formed explicit UTC offset (or Z). A value with
    no zone -- a clock time or a bare date -- is NOT read in the server's zone and NOT guessed into
    US/Eastern: the epoch stays None and the provider's own string is kept. Only JSON strings are
    accepted: a number, boolean, list or object is "invalid" (an int such as 20261203 is never a date).
    A malformed offset (minutes >= 60, seconds, out of range) is "invalid", never normalised. Epoch 0
    (1970-01-01T00:00:00Z) is a valid instant. Independent of the host's TZ."""
    if value is None:
        return None, None, None
    if not isinstance(value, str):
        return None, "invalid", None
    try:
        raw = value.strip()
        if not raw:
            return None, None, None
        if _DATE_ONLY.fullmatch(raw):
            datetime.fromisoformat(raw)  # Validate day/month without making it an instant.
            return None, "date_only", raw
        clock = _PUBLISHED_CLOCK.fullmatch(raw)
        if not clock:
            return None, "invalid", raw
        if clock["hour"] is not None and (int(clock["hour"]) > 23 or int(clock["minute"] or "0") > 59):
            return None, "invalid", raw
        dt = datetime.fromisoformat(raw[:-1] + "+00:00" if clock["zone"] == "Z" else raw)
        offset = dt.utcoffset()
        if offset is None:
            return None, "naive_unconverted", raw
        # Floor fractions without float rounding, even beyond datetime's UTC year range.
        elapsed = dt.replace(tzinfo=None) - _EPOCH_WALL - offset
        return elapsed.days * 86400 + elapsed.seconds, "explicit_offset", raw
    except Exception:  # noqa: BLE001 - overflow / platform limits: unusable, never fatal
        return None, "invalid", None


def _iso_to_epoch(s: Any) -> Optional[int]:
    return parse_published(s)[0]


def published_for_review(cit: "RS.Citation") -> Optional[str]:
    """What the reviewer is shown for one citation's publication time: the exact instant in ET when the
    provider gave an offset, else the provider's own words labelled as unzoned, else None."""
    try:
        if cit.published_at is not None:
            return _epoch_to_iso(cit.published_at) or (
                f"{cit.published_raw} (instant outside the displayable range)" if cit.published_raw else None)
    except Exception:  # noqa: BLE001 - display only; never fatal after a paid call
        return None
    if cit.published_zone == "date_only":
        return f"{cit.published_raw} (date only: no time or zone given)"
    if cit.published_zone == "naive_unconverted":
        return f"{cit.published_raw} (no time zone given: not converted)"
    return None


def to_claims(symbol: str, raw: Dict[str, Any], *, made_at: int) -> List[RS.Claim]:
    out = []
    for c in raw.get("claims") or []:
        if not isinstance(c, dict):
            continue
        cits = tuple(RS.Citation(str(x.get("url") or ""), made_at - 1, str(x.get("quote") or ""),
                                 *parse_published(x.get("published_at")))
                     for x in c.get("citations") or [] if isinstance(x, dict))
        val = c.get("value")
        out.append(RS.Claim(symbol=symbol.upper(), kind=str(c.get("kind") or "other"),
                            statement=str(c.get("statement") or ""), author=AUTHOR, made_at=made_at,
                            citations=cits, value=float(val) if isinstance(val, (int, float)) else None,
                            unit=c.get("unit"), unknowns=tuple(str(u) for u in c.get("unknowns") or [])))
    return out


def _charge(store, day: str, usd: float) -> None:
    RB.charge(store, day, usd)


def due(store, *, day: str, symbol: str, now: int) -> bool:
    """Should research run for this symbol now? Yes when it has no record, or when its last call
    FAILED, the backoff has passed and it has attempts left. Never every tick (audit U70)."""
    rec = store.get("edge_research", f"{day}|{symbol.upper()}")
    if not rec:
        return True
    return bool(rec.get("call_failed")) and int(rec.get("attempts") or 1) < MAX_ATTEMPTS \
        and now >= int(rec.get("retry_after") or 0)


def _call_failed(store, *, key: str, day: str, symbol: str, now: int, attempts: int, prior_usd: float,
                 exc: CallFailed) -> Dict[str, Any]:
    """Record a failed author call: charged to the day's cap, not_researched (unknown, never a
    rejection), and retryable once the backoff passes -- if attempts remain."""
    _charge(store, day, exc.cost)
    retry_after = now + RETRY_AFTER_S if attempts < MAX_ATTEMPTS else None
    why = f"research call failed ({exc.error}); attempt {attempts} of {MAX_ATTEMPTS}"
    total = round(prior_usd + exc.cost, 4)
    store.put("edge_research", key, {
        "day": day, "symbol": symbol.upper(), "made_at": now, "status": NOT_RESEARCHED,
        "not_researched_reason": why, "call_failed": True, "attempts": attempts, "retry_after": retry_after,
        "last_error": exc.error, "claims": [], "author_tool_errors": [], "unknowns": [], "review": {},
        "author_stop": "error", "reviewer_stop": "skipped", "cost_usd": total, "reviewer": REVIEWER})
    return {"status": NOT_RESEARCHED, "symbol": symbol.upper(), "reason": why, "claims": 0, "usable": 0,
            "cost_usd": round(exc.cost, 4), "retry_after": retry_after}


def _prior_close(store, now: int) -> str:
    """The last regular-session close strictly before the day of `now` (US/Eastern), as text."""
    from datetime import timedelta
    from edge import calendar as K
    d = datetime.fromtimestamp(now, tz=ET).date()
    for _ in range(10):
        d -= timedelta(days=1)
        s = K.session(d, store, now)
        if s.get("trading") and s.get("close"):
            hh, mm = s["close"]
            return f"{d.isoformat()} {hh:02d}:{mm:02d}"
    return "the prior trading day's close"


def research_symbol(client, store, *, symbol: str, day: str, now: int, http=None) -> Dict[str, Any]:
    prev = store.get("edge_research", f"{day}|{symbol.upper()}")
    if prev and not due(store, day=day, symbol=symbol, now=now):
        return _research_symbol(client, store, symbol=symbol, day=day, now=now, http=http)
    token, allowance = RB.reserve(store, day, daily_cap_usd())
    if token is None:
        return {"status": "budget_exhausted", "reason": "insufficient unreserved research headroom"}
    lease = f"research:{day}:{symbol.upper()}"
    if not store.claim(lease, owner=token, ttl_s=1200, now=now):
        RB.release(store, day, token)
        return {"status": "in_progress", "symbol": symbol.upper()}
    try:
        result = _research_symbol(client, store, symbol=symbol, day=day, now=now, http=http,
                                  budget_left=allowance)
    except Exception:
        # An unexpected failure may follow a paid call but precede its charge.
        # Keep the hold rather than funding another call with uncertain money.
        raise
    else:
        RB.release(store, day, token)
        return result
    finally:
        store.release(lease, owner=token)


def _research_symbol(client, store, *, symbol: str, day: str, now: int, http=None,
                     budget_left: Optional[float] = None) -> Dict[str, Any]:
    """Research ONE symbol in one author request (plus one review). Every dollar it spends -- failed
    calls included -- goes on the day's cap; a failed call backs off instead of re-running next tick."""
    key = f"{day}|{symbol.upper()}"
    prev = store.get("edge_research", key)
    attempts, prior_usd = 1, 0.0
    if prev:
        if not prev.get("call_failed"):
            return {"status": "already_researched", "symbol": symbol}
        if not due(store, day=day, symbol=symbol, now=now):
            return {"status": "backoff", "symbol": symbol.upper(), "attempts": prev.get("attempts"),
                    "retry_after": prev.get("retry_after"), "reason": prev.get("not_researched_reason")}
        attempts, prior_usd = int(prev.get("attempts") or 1) + 1, float(prev.get("cost_usd") or 0.0)
    budget = store.get("edge_research_budget", day) or {"spent_usd": 0.0}
    if budget["spent_usd"] >= daily_cap_usd():
        return {"status": "budget_exhausted", "spent_usd": round(budget["spent_usd"], 4)}
    cutoff = datetime.fromtimestamp(now, tz=ET).strftime("%Y-%m-%d %H:%M")
    prior_close = _prior_close(store, now)
    started = time.monotonic()

    def finished_at() -> int:
        # When the record was WRITTEN, on the same clock as `now`: research that finished after a
        # card was issued is never that card's evidence, even if it started before (verdict()).
        return now + int(math.ceil(time.monotonic() - started))

    author_errors: List[str] = []
    fetch_errors: List[str] = []
    try:
        text, c1, stop1 = _ask(client, AUTHOR_PROMPT.format(symbol=symbol, cutoff=cutoff, kinds=list(RS.KINDS),
                                                            searches=AUTHOR_SEARCHES, fetches=AUTHOR_FETCHES),
                               max_searches=AUTHOR_SEARCHES, max_fetches=AUTHOR_FETCHES,
                               tool_errors=author_errors, fetch_errors=fetch_errors, finish=True,
                               budget_left=budget_left)
    except CallFailed as exc:
        return _call_failed(store, key=key, day=day, symbol=symbol, now=now, attempts=attempts,
                            prior_usd=prior_usd, exc=exc)
    raw =_json(text) or {"claims": [], "unknowns": [f"author output unusable (stop={stop1})"]}
    claims = to_claims(symbol, raw, made_at=now)
    if not claims:
        # Nothing found BECAUSE the search could not run is not a finding. Record it as
        # not_researched -- never as a rejection -- and spend nothing on a review.
        why = not_researched_reason({"claims": [], "author_tool_errors": author_errors,
                                     "unknowns": raw.get("unknowns") or []})
        if why:
            _charge(store, day, c1)
            store.put("edge_research", key, {
                "day": day, "symbol": symbol.upper(), "made_at": now, "finished_at": finished_at(),
                "status": NOT_RESEARCHED,
                "not_researched_reason": why, "claims": [], "author_tool_errors": author_errors,
                "author_fetch_errors": fetch_errors, "attempts": attempts,
                "unknowns": [str(u) for u in raw.get("unknowns") or []],
                "review": {}, "author_stop": stop1, "reviewer_stop": "skipped",
                "cost_usd": round(c1 + prior_usd, 4), "reviewer": REVIEWER})
            return {"status": NOT_RESEARCHED, "symbol": symbol.upper(), "reason": why, "claims": 0,
                    "usable": 0, "cost_usd": round(c1, 4)}
    review_raw, c2, c_oai, stop2, reviewer = None, 0.0, 0.0, "skipped", REVIEWER
    review_diagnostic: Dict[str, Any] = {}
    if claims and http is not None:
        from edge import research_openai as RO
        if RO.configured():
            review_raw, c_oai = RO.review(http, symbol=symbol, cutoff=cutoff, prior_close=prior_close,
                diagnostic=review_diagnostic,
                budget_left=None if budget_left is None else max(0, budget_left - c1), claims=[
                {"kind": c.kind, "statement": c.statement,
                 "quotes": [x.quote for x in c.citations], "urls": [x.url for x in c.citations],
                 "published_at": [published_for_review(x) for x in c.citations],
                 "unknowns": list(c.unknowns)}
                for c in claims])
            if review_raw is not None:
                reviewer, stop2 = f"openai:{os.environ.get('EDGE_OPENAI_MODEL', '').strip()}", "openai"
    if claims and review_raw is None:
        try:
            rtext, c2, stop2 = _ask(client, REVIEWER_PROMPT.format(
                symbol=symbol, cutoff=cutoff, searches=REVIEWER_SEARCHES,
                claims=json.dumps([{"kind": c.kind, "statement": c.statement, "unknowns": list(c.unknowns),
                                    "urls": [x.url for x in c.citations]} for c in claims], indent=1)),
                max_searches=REVIEWER_SEARCHES,
                budget_left=None if budget_left is None else max(0, budget_left - c1 - c_oai))
        except CallFailed as exc:
            # The author's work is kept and charged; its claims stay unchecked ("review did not run").
            rtext, c2, stop2 = None, exc.cost, "error"
        review_raw = _json(rtext)
    # Type-checked: a missing or mistyped answer stays None (unknown) and leaves the claim unchecked.
    review = RS.parse_review(review_raw or {}, reviewer=reviewer)
    graded = []
    for c in claims:
        status, problems = (RS.reviewed_status(c, review) if review_raw is not None
                            else (RS.QUARANTINED, [RS.NO_USABLE_REVIEW]))
        graded.append({"kind": c.kind, "statement": c.statement, "status": status, "problems": problems,
                       "urls": [x.url for x in c.citations]})
    spent = c1 + c2 + c_oai            # the daily cap covers BOTH providers
    _charge(store, day, spent)
    rec = {"day": day, "symbol": symbol.upper(), "made_at": now, "finished_at": finished_at(),
           "status": "researched", "claims": graded,
           "author_tool_errors": author_errors, "author_fetch_errors": fetch_errors, "attempts": attempts,
           # Claims made before a search limit / error: what it found, reviewed like any other.
           "partial": bool(author_errors or fetch_errors or stop1.startswith("finish:")),
           "unknowns": [str(u) for u in raw.get("unknowns") or []],
           "review": {"entity_ok": review.entity_ok, "contradictions": review.contradictions,
                      "dilution_found": review.dilution_found, "stale": review.stale, "notes": review.notes},
           "author_stop": stop1, "reviewer_stop": stop2, "cost_usd": round(spent + prior_usd, 4),
           "reviewer": reviewer,
           "independent_review": review_diagnostic,
           "independence": ("reviewer is a different model family, but both read the same citations: "
                            "agreement is still not independent evidence") if reviewer.startswith("openai:")
                           else "author and reviewer share a model: agreement is correlated, not independent"}
    store.put("edge_research", key, rec)
    return {"status": "researched", "symbol": symbol.upper(), "claims": len(graded),
            "usable": sum(1 for g in graded if g["status"] != RS.QUARANTINED), "cost_usd": round(spent, 4)}


def verdict(store, *, day: str, symbol: str, issued_at: int) -> Dict[str, Optional[bool]]:
    """What the card may use: (catalyst, dilutive), each True / False / None (unknown).
    A not_researched record answers None for both -- unknown, never "no catalyst".
    Research that started OR finished at/after `issued_at` is hindsight for that forecast: unknown."""
    rec = store.get("edge_research", f"{day}|{symbol.upper()}")
    if not rec:
        return {"catalyst": None, "dilutive": None}
    done = max(int(rec["made_at"]), int(rec.get("finished_at") or rec["made_at"]))
    if done >= issued_at:
        return {"catalyst": None, "dilutive": None,
                "not_researched": "research finished after the card was issued"}
    why = not_researched_reason(rec)
    if why:
        return {"catalyst": None, "dilutive": None, "not_researched": why}
    specific = {"earnings", "guidance", "fda_regulatory", "contract", "m_and_a", "index_inclusion", "analyst_action"}
    diluting = ("offering_dilution", "reverse_split")
    claims = rec.get("claims") or []
    review = RS.parse_review(rec.get("review") or {}, reviewer=str(rec.get("reviewer") or ""))
    # A claim counts only under an affirmative, complete review. A record written before that rule
    # (audit EDGE-06) may carry a passing status from an empty review: re-checked here -> unknown.
    complete = not RS.review_gaps(review)
    usable = [c for c in claims if not RS.is_quarantined(c.get("status")) and complete]
    pending = [c for c in claims if (not RS.is_quarantined(c.get("status")) and not complete)
               or (RS.is_quarantined(c.get("status")) and RS.unchecked(list(c.get("problems") or [])))]
    headline = next((c["statement"] for c in usable if c["kind"] in specific), None)
    out: Dict[str, Any] = {"headline": headline}
    if headline is not None:
        out["catalyst"] = True
    elif any(c["kind"] in specific for c in pending):
        out["catalyst"] = None            # a catalyst claim nobody finished checking: unknown
        out["not_researched"] = "review incomplete: a catalyst claim was not fully checked"
    else:
        out["catalyst"] = False
    # Dilution: True on any finding; False ONLY when a reviewer answered the dilution check "no" and
    # no dilution claim is left unchecked. Unanswered is unknown, never "no dilution".
    if review.dilution_found is True or any(c["kind"] in diluting for c in usable):
        out["dilutive"] = True
    elif review.dilution_found is False and not any(c["kind"] in diluting for c in pending):
        out["dilutive"] = False
    else:
        out["dilutive"] = None
    return out
