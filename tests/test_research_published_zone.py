"""A12-27: the reviewer must be shown the publication time the provider actually gave.

A time with no zone used to be read in the HOST's zone and re-rendered in ET (a 16:05 ET release read as
11:05 ET on a UTC host, before the prior close -> "stale" -> quarantined). Now: an explicit offset is
exact; a time or date with no zone is never converted or guessed. No network; fixtures are independent
of the code's own parsing (expected instants are built with datetime(..., tzinfo=UTC))."""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from edge import research as RS, research_openai as RO, research_worker as W
from edge.ledger import MemoryStore

UTC = timezone.utc
HOSTS = ["UTC", "America/New_York", "America/Chicago", "Asia/Tokyo"]


def utc_epoch(*a):
    return int(datetime(*a, tzinfo=UTC).timestamp())


@pytest.fixture
def host(monkeypatch):
    """Run the code as if the machine's clock zone were `tz`."""
    saved = os.environ.get("TZ")

    def set_tz(tz):
        monkeypatch.setenv("TZ", tz)
        time.tzset()
    yield set_tz
    if saved is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = saved
    time.tzset()


# ---------------------------------------------------------------- offsets --

@pytest.mark.parametrize("tz", HOSTS)
@pytest.mark.parametrize("text,epoch", [
    ("2026-12-03T16:05:00-05:00", utc_epoch(2026, 12, 3, 21, 5)),     # winter ET release (the audit case)
    ("2026-07-02T16:05:00-04:00", utc_epoch(2026, 7, 2, 20, 5)),      # summer ET release
    ("2026-12-03T21:05:00Z", utc_epoch(2026, 12, 3, 21, 5)),
    ("2026-12-03T21:05:00+00:00", utc_epoch(2026, 12, 3, 21, 5)),
    ("2026-12-04T06:05:00+09:00", utc_epoch(2026, 12, 3, 21, 5)),     # a non-US offset is preserved
    ("2026-12-03T15:05:00-06:00", utc_epoch(2026, 12, 3, 21, 5)),
    ("2026-12-03T16:05:00-0500", utc_epoch(2026, 12, 3, 21, 5)),      # compact offset
    ("2026-12-03T21:05:00.250Z", utc_epoch(2026, 12, 3, 21, 5)),      # fractional seconds
    (" 2026-12-03T21:05:00Z ", utc_epoch(2026, 12, 3, 21, 5)),        # stray whitespace
])
def test_explicit_offsets_are_exact_on_every_host(host, tz, text, epoch):
    host(tz)
    got, zone, raw = W.parse_published(text)
    assert (got, zone) == (epoch, "explicit_offset") and raw == text.strip()


@pytest.mark.parametrize("tz", HOSTS)
def test_explicit_offset_renders_to_the_same_et_clock_on_every_host(host, tz):
    host(tz)
    cit = W.RS.Citation("https://x.test", 1, "q", *W.parse_published("2026-12-03T21:05:00Z"))
    assert W.published_for_review(cit) == "2026-12-03T16:05:00-05:00"
    summer = W.RS.Citation("https://x.test", 1, "q", *W.parse_published("2026-07-02T20:05:00+00:00"))
    assert W.published_for_review(summer) == "2026-07-02T16:05:00-04:00"


# --------------------------------------------- no zone: never guessed ------

@pytest.mark.parametrize("tz", HOSTS)
@pytest.mark.parametrize("text", [
    "2026-12-03T16:05:00",            # winter, no zone (the audit's 11:05 case on a UTC host)
    "2026-07-02T16:05:00",            # summer, no zone
    "2026-12-03 16:05:00",
    "2026-12-03T16:05",
    "2026-11-01T01:30:00",            # ambiguous local hour (DST ends): no fold guessed
    "2026-03-08T02:30:00",            # nonexistent local hour (DST starts)
])
def test_a_clock_time_without_a_zone_is_not_converted_on_any_host(host, tz, text):
    host(tz)
    assert W.parse_published(text) == (None, "naive_unconverted", text)
    assert W._iso_to_epoch(text) is None


@pytest.mark.parametrize("tz", HOSTS)
def test_a_date_only_value_is_not_given_a_midnight_or_a_zone(host, tz):
    host(tz)
    assert W.parse_published("2026-12-03") == (None, "date_only", "2026-12-03")
    assert W.parse_published("2026-07-02") == (None, "date_only", "2026-07-02")


def test_the_reviewer_is_shown_the_providers_words_for_unzoned_values():
    naive = RS.Citation("https://x.test", 1, "q", *W.parse_published("2026-12-03T16:05:00"))
    dated = RS.Citation("https://x.test", 1, "q", *W.parse_published("2026-12-03"))
    assert W.published_for_review(naive) == "2026-12-03T16:05:00 (no time zone given: not converted)"
    assert W.published_for_review(dated) == "2026-12-03 (date only: no time or zone given)"


# ------------------------------------------------------------ invalid -----

@pytest.mark.parametrize("value,zone", [
    (None, None), ("", None), ("   ", None), (True, "invalid"), (False, "invalid"),     # nonstring JSON is invalid
    ("garbage", "invalid"), ("2026-13-45", "invalid"), ("1796000000", "invalid"), ("yesterday", "invalid"),
    ("1 day ago", "invalid"), ({}, "invalid"), ([], "invalid"),
])
def test_missing_and_invalid_values_never_become_a_time(value, zone):
    epoch, z, _raw = W.parse_published(value)
    assert epoch is None and z == zone
    cit = RS.Citation("https://x.test", 1, "q", epoch, z, _raw)
    out = W.published_for_review(cit)
    assert out is None


def test_an_out_of_range_offset_instant_does_not_raise():
    for text in ("0001-01-01T00:00:00+23:59", "9999-12-31T23:59:59-23:59"):
        epoch, zone, _ = W.parse_published(text)
        assert zone in ("explicit_offset", "invalid")


# ----------------------------------------- end to end through the worker --

CITED = {"claims": [{"kind": "contract", "statement": "Shopify announced a thing.", "value": None, "unit": None,
                     "citations": [{"url": "https://a.test/x", "quote": "q1", "published_at": "2026-12-03T16:05:00"},
                                   {"url": "https://b.test/y", "quote": "q2", "published_at": "2026-12-03T16:05:00-05:00"},
                                   {"url": "https://c.test/z", "quote": "q3", "published_at": "2026-12-03"},
                                   {"url": "https://d.test/w", "quote": "q4", "published_at": "soon"}],
                     "unknowns": []}], "unknowns": []}
REVIEW_OK = json.dumps({"entity_ok": True, "contradictions": [], "dilution_found": False, "stale": False, "notes": ""})


@pytest.mark.parametrize("tz", ["UTC", "America/New_York"])
def test_to_claims_is_identical_on_a_utc_host_and_an_et_host(host, tz):
    host(tz)
    cits = W.to_claims("SHOP", CITED, made_at=2_000_000_000)[0].citations
    assert [(c.published_at, c.published_zone, c.published_raw) for c in cits] == [
        (None, "naive_unconverted", "2026-12-03T16:05:00"),
        (utc_epoch(2026, 12, 3, 21, 5), "explicit_offset", "2026-12-03T16:05:00-05:00"),
        (None, "date_only", "2026-12-03"),
        (None, "invalid", "soon")]


class OAIHttp:
    def __init__(self, verdict):
        self.verdict, self.posts = verdict, []

    def get(self, url, headers=None, timeout=None):
        return NS(status_code=200, json=lambda: {"data": [{"id": "gpt-x"}]})

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append(json)
        return NS(status_code=200, json=lambda: {"choices": [{"message": {"content": self.verdict}}]})


def reply(text):
    return NS(stop_reason="end_turn", content=[NS(type="text", text=text)],
              usage=NS(input_tokens=20_000, output_tokens=1_500, cache_creation_input_tokens=0,
                       cache_read_input_tokens=0, server_tool_use=NS(web_search_requests=3)))


class Client:
    def __init__(self, replies):
        self.replies, self.calls = list(replies), []
        self.beta = NS(messages=NS(create=self._create))

    def _create(self, **kw):
        self.calls.append(kw)
        return self.replies.pop(0)


@pytest.mark.parametrize("tz", ["UTC", "America/New_York"])
def test_the_openai_reviewer_never_sees_a_shifted_time(host, monkeypatch, tz):
    host(tz)
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("EDGE_OPENAI_MODEL", "gpt-x")
    h = OAIHttp(REVIEW_OK)
    now = int(datetime(2026, 12, 4, 8, 35, tzinfo=UTC).timestamp()) + 5 * 3600
    W.research_symbol(Client([reply(json.dumps(CITED))]), MemoryStore(), symbol="SHOP", day="2026-12-04",
                      now=now, http=h)
    content = h.posts[0]["messages"][0]["content"]
    assert "2026-12-03T16:05:00 (no time zone given: not converted)" in content
    assert "2026-12-03T16:05:00-05:00" in content                    # the explicit one, unchanged
    assert "2026-12-03 (date only: no time or zone given)" in content
    assert "11:05" not in content and "17:05" not in content and "01:00:00" not in content


def test_the_claude_reviewer_path_and_stored_record_are_unchanged_in_shape():
    store = MemoryStore()
    c = Client([reply(json.dumps(CITED)), reply(REVIEW_OK)])
    out = W.research_symbol(c, store, symbol="SHOP", day="2026-12-04",
                            now=int(datetime(2026, 12, 4, 13, 35, tzinfo=UTC).timestamp()))
    assert out["status"] == "researched"
    rec = store.get("edge_research", "2026-12-04|SHOP")
    assert set(rec["claims"][0]) == {"kind", "statement", "status", "problems", "urls"}   # no new stored fields
    assert "published" not in json.dumps(rec)


# --------------------------------------------------- frozen things unmoved --

def test_the_frozen_prompts_and_staleness_rule_are_byte_identical_to_b6b3a50():
    h = lambda t: hashlib.sha256(t.encode()).hexdigest()   # noqa: E731
    assert h(W.AUTHOR_PROMPT) == "61b502e1cc9e174e7f2b9e6a319fff7d0133e09b7906283f914391336f5a4491"
    assert h(W.REVIEWER_PROMPT) == "c4fd45f9f4c9b331661ce3b29619f50552f1b0f516ebc9c85e0f4c2f020ac9f6"
    assert h(RO.PROMPT) == "bb80070a6182680c50d005956792b2d563c18e5516f97fde9f22ce374241ad12"


def test_stale_still_quarantines_exactly_as_before():
    c = RS.Claim("SHOP", "contract", "s", "claude", 10, (RS.Citation("https://a.test", 9), RS.Citation("https://b.test", 9)))
    ok = RS.Review("openai:x", entity_ok=True, dilution_found=False, stale=False)
    stale = RS.Review("openai:x", entity_ok=True, dilution_found=False, stale=True)
    assert RS.reviewed_status(c, ok)[0] == RS.VERIFIED
    assert RS.reviewed_status(c, stale)[0] == RS.QUARANTINED
