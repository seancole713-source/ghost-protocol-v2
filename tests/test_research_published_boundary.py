"""A12-27 boundary follow-up: hostile `published_at` values after the paid author call.

Base 80c7fab accepted an explicit-offset instant such as 0001-01-01T00:00:00Z, then FAILED rendering it
in US/Eastern while building the reviewer message -- after the author call was billed and before any
record was written -- leaving no `edge_research` record and the task's reservation (simulated $1.50)
stranded. Here the whole fake worker runs against such values: no network, no real author/reviewer."""
from __future__ import annotations

import json
import random
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from edge import research as RS, research_budget as RB, research_worker as W
from edge.ledger import MemoryStore

DAY = "2026-12-04"
NOW = int(datetime(2026, 12, 4, 13, 35, tzinfo=timezone.utc).timestamp())
REVIEW_OK = json.dumps({"entity_ok": True, "contradictions": [], "dilution_found": False, "stale": False, "notes": ""})
RECORD_KEYS = {"day", "symbol", "made_at", "finished_at", "status", "claims", "author_tool_errors",
               "author_fetch_errors", "attempts", "partial", "unknowns", "review", "author_stop",
               "reviewer_stop", "cost_usd", "reviewer", "independent_review", "independence"}


def reply(text, stop="end_turn"):
    return NS(stop_reason=stop, content=[NS(type="text", text=text)],
              usage=NS(input_tokens=20_000, output_tokens=1_500, cache_creation_input_tokens=0,
                       cache_read_input_tokens=0, server_tool_use=NS(web_search_requests=3)))


def author_json(*published):
    return json.dumps({"claims": [{
        "kind": "contract", "statement": "Shopify announced a thing.", "value": None, "unit": None,
        "citations": [{"url": f"https://s{i}.test/x", "quote": f"q{i}", "published_at": p}
                      for i, p in enumerate(published)],
        "unknowns": []}], "unknowns": []})


class Client:
    def __init__(self, replies, store=None):
        self.replies, self.calls, self.store, self.held_during_call = list(replies), [], store, []
        self.beta = NS(messages=NS(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        if self.store is not None:
            self.held_during_call.append(dict((self.store.get("edge_research_budget", DAY) or {}).get("reservations") or {}))
        return self.replies.pop(0)


class OAIHttp:
    def __init__(self, verdict=REVIEW_OK):
        self.verdict, self.posts = verdict, []

    def get(self, url, headers=None, timeout=None):
        return NS(status_code=200, json=lambda: {"data": [{"id": "gpt-x"}]})

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append(json)
        return NS(status_code=200, json=lambda: {"choices": [{"message": {"content": self.verdict}}]})


@pytest.fixture
def openai_env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("EDGE_OPENAI_MODEL", "gpt-x")


def budget(store):
    return store.get("edge_research_budget", DAY) or {}


HOSTILE_EXPLICIT = ["0001-01-01T00:00:00Z", "0001-01-01T00:00:00+23:59", "9999-12-31T23:59:59-23:59",
                    "9999-12-31T23:59:59Z", "0001-01-01T00:00:00-23:59"]
HOSTILE_MALFORMED = ["2026-12-03T16:05:00+05:60", "2026-12-03T16:05:00-05:99", "2026-12-03T16:05:00+0560",
                     "2026-12-03T16:05:00+05:30:45", "2026-12-03T16:05:00+24:00", "2026-12-03T16:05:00z",
                     "2026-12-03T16:05:00+5:00", "2026-12-03+05:00Z", "2026-12-03-05:00Z",
                     "2026-12-03T16", "2026-12-03/16:05:00Z"]
NONSTRING = [20261203, 1796000000, 1.5, True, False, {}, [], ["2026-12-03T00:00:00Z"], {"v": "2026-12-03T00:00:00Z"}]
OFFSETLESS = ["2026-12-03T16:05:00", "2026-12-03 16:05:00", "2026-12-03", "2026-07-02T16:05:00", "20261203"]


# -------------------------------------------------- full fake-worker runs --

@pytest.mark.parametrize("value", HOSTILE_EXPLICIT + HOSTILE_MALFORMED + NONSTRING + OFFSETLESS
                         + ["1970-01-01T00:00:00Z", None, "", "garbage", "\x00", "9" * 400])
def test_the_openai_review_path_survives_any_published_at_and_reconciles_the_reservation(openai_env, value):
    store = MemoryStore()
    h = OAIHttp()
    c = Client([reply(author_json(value, "2026-12-03T16:05:00-05:00"))], store)
    out = W.research_symbol(c, store, symbol="SHOP", day=DAY, now=NOW, http=h)
    assert out["status"] == "researched"
    rec = store.get("edge_research", f"{DAY}|SHOP")
    assert rec is not None and set(rec) == RECORD_KEYS                      # a record, in the stored shape
    b = budget(store)
    assert b["reservations"] == {}                                            # the simulated $1.50 is reconciled
    assert b["spent_usd"] == pytest.approx(out["cost_usd"], abs=1e-3) and b["spent_usd"] > 0
    assert c.held_during_call[0] and sum(c.held_during_call[0].values()) == pytest.approx(1.5)   # held while it ran
    assert len(h.posts) == 1                                                  # the reviewer really received the message
    assert store.claim(f"research:{DAY}:SHOP", owner="next", ttl_s=1, now=NOW)       # lease was released: claimable at once


@pytest.mark.parametrize("value", HOSTILE_EXPLICIT + HOSTILE_MALFORMED + NONSTRING + ["1970-01-01T00:00:00Z"])
def test_the_claude_review_path_is_equally_unaffected(value):
    store = MemoryStore()
    c = Client([reply(author_json(value, "2026-12-03T16:05:00-05:00")), reply(REVIEW_OK)], store)
    out = W.research_symbol(c, store, symbol="SHOP", day=DAY, now=NOW)
    assert out["status"] == "researched" and len(c.calls) == 2
    assert set(store.get("edge_research", f"{DAY}|SHOP")) == RECORD_KEYS and budget(store)["reservations"] == {}


@pytest.mark.parametrize("value,shown", [
    ("0001-01-01T00:00:00Z", "0001-01-01T00:00:00+00:00"),                   # exact instant, UTC (ET not representable)
    ("0001-01-01T00:00:00+23:59", "(instant outside the displayable range)"),
    ("9999-12-31T23:59:59-23:59", "(instant outside the displayable range)"),
    ("1970-01-01T00:00:00Z", "1969-12-31T19:00:00-05:00"),                   # epoch zero is a real instant
    ("1970-01-01T00:00:00+00:00", "1969-12-31T19:00:00-05:00"),
    ("1969-12-31T23:59:59.5Z", "1969-12-31T18:59:59-05:00"),
    ("9999-12-31T23:59:59.999999Z", "9999-12-31T18:59:59-05:00"),
])
def test_the_reviewer_is_shown_a_true_rendering_or_an_honest_label(openai_env, value, shown):
    store, h = MemoryStore(), OAIHttp()
    W.research_symbol(Client([reply(author_json(value))]), store, symbol="SHOP", day=DAY, now=NOW, http=h)
    assert shown in h.posts[0]["messages"][0]["content"]


@pytest.mark.parametrize("value", HOSTILE_MALFORMED + NONSTRING)
def test_malformed_offsets_and_nonstrings_are_never_shown_as_a_time(openai_env, value):
    store, h = MemoryStore(), OAIHttp()
    W.research_symbol(Client([reply(author_json(value, "2026-12-03T16:05:00-05:00"))]), store, symbol="SHOP", day=DAY, now=NOW, http=h)
    content = h.posts[0]["messages"][0]["content"]
    for frag in ("2026-12-03T05:05", "2026-12-03T17:44", "1796", "20261203", "2026-12-03T00:00:00"):
        assert frag not in content
    claims, _ = json.JSONDecoder().raw_decode(content[content.index("[\n {"):])
    published = claims[0]["published_at"]
    assert published[0] is None and published[1] == "2026-12-03T16:05:00-05:00"   # the bad one is null, the good one exact


@pytest.mark.parametrize("value", OFFSETLESS)
def test_offsetless_inputs_are_never_guessed_on_any_host_zone(openai_env, value):
    store, h = MemoryStore(), OAIHttp()
    W.research_symbol(Client([reply(author_json(value))]), store, symbol="SHOP", day=DAY, now=NOW, http=h)
    content = h.posts[0]["messages"][0]["content"]
    assert value in content and ("not converted" in content or "date only" in content or "20261203" in content)
    assert "-05:00" not in content.split("published_at")[1].split("]")[0]       # no ET offset attached to it


# --------------------------------------- reservation policy is unchanged ----

def test_an_unexpected_failure_after_the_paid_call_still_keeps_the_hold(openai_env, monkeypatch):
    """The frozen policy (uncertain money stays reserved) is untouched: only the cause was removed."""
    from edge import research_openai as RO

    def boom(*a, **k):
        raise RuntimeError("unexpected")
    monkeypatch.setattr(RO, "review", boom)
    store = MemoryStore()
    with pytest.raises(RuntimeError):
        W.research_symbol(Client([reply(author_json("2026-12-03T16:05:00-05:00"))], store), store,
                          symbol="SHOP", day=DAY, now=NOW, http=OAIHttp())
    assert store.get("edge_research", f"{DAY}|SHOP") is None
    assert sum(budget(store)["reservations"].values()) == pytest.approx(1.5)


def test_reservation_amount_and_thresholds_are_unchanged():
    assert RB.CALL_HEADROOM_USD == 0.75
    s = MemoryStore()
    token, amount = RB.reserve(s, DAY, 20.0)
    assert token and amount == 1.5


# ------------------------------------------------- totality of the helpers --

def _fuzz_values():
    rnd = random.Random(1205)
    alphabet = "0123456789-:+TZz. \x00é٣"
    for _ in range(3000):
        yield "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 40)))
    for y in ("0000", "0001", "0002", "1969", "1970", "9998", "9999", "10000", "99999"):
        for off in ("Z", "+00:00", "+23:59", "-23:59", "+24:00", "+05:60", "-00:60", "+0000", "+00"):
            yield f"{y}-12-31T23:59:59{off}"
            yield f"{y}-01-01T00:00:00{off}"
    yield from (None, True, 0, -1, 10**30, float("nan"), float("inf"), b"2026-12-03T00:00:00Z", object(), (1,), {1: 2})


def test_parse_and_render_never_raise_and_keep_their_invariants():
    for v in _fuzz_values():
        epoch, zone, raw = W.parse_published(v)                              # must not raise
        cit = RS.Citation("https://x.test", 1, "q", epoch, zone, raw)
        shown = W.published_for_review(cit)                                   # must not raise
        assert epoch is None or zone == "explicit_offset"
        if zone == "explicit_offset":
            assert isinstance(epoch, int) and isinstance(shown, str) and shown
            assert W._epoch_to_iso(epoch) is None or "T" in W._epoch_to_iso(epoch)
        if zone in (None, "invalid"):
            assert epoch is None and shown is None
        if epoch is None and zone not in ("date_only", "naive_unconverted"):
            assert shown is None
    for ts in (None, True, 0, -1, -62135596800, -62135683140, 253402300799, 253402387139, 2**63, -2**63, 10**30, "x", 1.5):
        W._epoch_to_iso(ts)                                                   # total, any type


def test_epoch_zero_is_kept_through_to_claims():
    raw = json.loads(author_json("1970-01-01T00:00:00Z"))
    cit = W.to_claims("SHOP", raw, made_at=NOW)[0].citations[0]
    assert (cit.published_at, cit.published_zone) == (0, "explicit_offset")
    assert W.published_for_review(cit) == "1969-12-31T19:00:00-05:00"


@pytest.mark.parametrize("text", ["2026-12-03T16:05:00+05:00", "2026-12-03T16:05:00-0500", "2026-12-03T16:05:00+05",
                                  "2026-12-03T16:05:00-23:59", "2026-12-03T16:05:00+00:00", "2026-12-03T16:05:00Z"])
def test_well_formed_offsets_are_still_exact(text):
    epoch, zone, _ = W.parse_published(text)
    assert zone == "explicit_offset" and isinstance(epoch, int)


def test_original_freeze_prompts_and_stale_rule_are_byte_identical_to_b6b3a50():
    import hashlib
    from edge import research_openai as RO
    h = lambda t: hashlib.sha256(t.encode()).hexdigest()   # noqa: E731
    assert h(W.AUTHOR_PROMPT) == "61b502e1cc9e174e7f2b9e6a319fff7d0133e09b7906283f914391336f5a4491"
    assert h(W.REVIEWER_PROMPT) == "c4fd45f9f4c9b331661ce3b29619f50552f1b0f516ebc9c85e0f4c2f020ac9f6"
    assert h(RO.PROMPT) == "bb80070a6182680c50d005956792b2d563c18e5516f97fde9f22ce374241ad12"
