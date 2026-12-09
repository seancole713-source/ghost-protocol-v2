import collections as _collections
import hmac
import json
import logging
import os
import sys
import threading
import time
from shared.native_threads import cap_native_threads as _cap_native_threads
_cap_native_threads()  # before any numpy/xgboost import: libgomp pool crash
import config.symbols  # noqa: F401 — pin official watchlist before engine imports
from contextlib import asynccontextmanager
from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from core.db import db_conn, init_db, ensure_ghost_state

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    stream=sys.stdout,
)
LOGGER = logging.getLogger("ghost")

# F33: requests exceptions embed request URLs (Telegram /bot<TOKEN>/, Polygon
# apiKey=...). Mask credentials in every record the root/uvicorn handlers emit.
from shared.redaction import install_log_redaction as _install_log_redaction
from shared.request_guard import CREDENTIAL_LOCKOUT as _CREDENTIAL_LOCKOUT
from shared.request_guard import client_ip as _request_client_ip
_install_log_redaction()

# PR #70: suppress yfinance library noise (JSON parse errors, 429s, delisted warnings).
# yfinance logs at ERROR level for transient Yahoo API issues that Ghost already
# handles via circuit breakers. Duplicate logging clutters Railway logs.
logging.getLogger("yfinance").setLevel(logging.CRITICAL)

# PR #15 cache-bust banner. Logged once at module import. If this line is
# missing from Railway logs after a deploy, the container is stale (the
# Procfile boot echo is the shell-level twin of this check).
LOGGER.info(
    "[wolf_app] BOOT_BANNER PR168_SEPT1_BUGFIX_SWEEP "
    "DEPLOY_VERSION=%s GIT_SHA=%s DEPLOY_ID=%s",
    os.getenv("DEPLOY_VERSION", "unset"),
    os.getenv("RAILWAY_GIT_COMMIT_SHA", "unset"),
    os.getenv("RAILWAY_DEPLOYMENT_ID", "unset"),
)

CRON_SECRET = os.getenv("CRON_SECRET", "")

# PR #77: refuse to boot in production without CRON_SECRET set.
# _cron_ok() fails open when the secret is empty (dev convenience), but
# production must never expose admin/cron/training routes without auth.
if os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("RAILWAY_SERVICE_NAME"):
    if not CRON_SECRET:
        raise RuntimeError(
            "CRON_SECRET is required in production (Railway). "
            "Set it in the Railway dashboard under Variables."
        )


def _cron_ok(provided: str, strict: bool = False) -> bool:
    """Constant-time check for x-cron-secret header.

    strict=False (default): if no CRON_SECRET is configured, allow (dev mode).
    strict=True: if no CRON_SECRET is configured, REJECT. Use on endpoints
                 that must never be exposed without explicit auth, even in dev.

    PR #125 audit: GHOST_DEV_MODE=1 must be explicitly set for dev-mode bypass.
    Without it, strict=False behaves like strict=True (reject when unconfigured).
    """
    secret = os.environ.get("CRON_SECRET", "")
    if not secret:
        dev_mode = os.getenv("GHOST_DEV_MODE", "").strip().lower() in ("1", "true", "yes", "on")
        if dev_mode:
            return not strict
        return False  # reject: no secret and not explicitly in dev mode
    return hmac.compare_digest((provided or "").encode("utf-8"),
                               secret.encode("utf-8"))

# Semantic app version. Bumped to 2.1.0 for the audit batch: kill conditions +
# enforcement, full pick journal, realized P&L, security hardening, regime tag,
# Telegram cards, admin lineage/audit, rate limiting, short-interest wiring.
APP_VERSION = "2.5.0"

_COVERAGE_RETRAIN_RUNNING = False
_RETRAIN_JOB_LOCK = threading.Lock()
_APP_BOOT_TS = time.time()


def _record_admin_action(action: str, detail: str = "") -> None:
    """Append an operator action to a rolling audit log in ghost_state (last 100).
    Best-effort: never raises into the calling endpoint. Audit trail for
    destructive/admin mutations (purges, training, engine resume, etc.)."""
    try:
        import json as _j
        entry = {"ts": int(time.time()), "action": str(action)[:60], "detail": str(detail)[:200]}
        with db_conn() as conn:
            cur = conn.cursor()
            ensure_ghost_state(cur)
            cur.execute("SELECT val FROM ghost_state WHERE key='admin_audit_log'")
            row = cur.fetchone()
            log = []
            if row and row[0]:
                try:
                    log = _j.loads(row[0])
                except Exception:
                    log = []
            if not isinstance(log, list):
                log = []
            log.append(entry)
            log = log[-100:]
            cur.execute(
                "INSERT INTO ghost_state(key,val) VALUES('admin_audit_log', %s) "
                "ON CONFLICT(key) DO UPDATE SET val=EXCLUDED.val", (_j.dumps(log),))
    except Exception as _e:
        LOGGER.warning("admin audit log write failed: " + str(_e)[:80])


_COCKPIT_DB_CACHE = {"t": 0.0, "stats": None, "direction": None, "v3": None, "activity": None}
_COCKPIT_DB_CACHE_LOCK = threading.Lock()


def _bump_cockpit_db_cache():
    with _COCKPIT_DB_CACHE_LOCK:
        _COCKPIT_DB_CACHE["t"] = 0.0
        for _k in ("stats", "direction", "v3", "activity"):
            _COCKPIT_DB_CACHE[_k] = None


def _v32_stats_start_ts(cur):
    """Unix start of v3.2 stats window with non-drifting persistence.

    Priority:
    1) V3_STATS_START_TS env override (if set)
    2) persisted ghost_state.v32_stats_start_ts (sticky, never move forward)
    3) bootstrap candidate from model metas + recent symbol history
    """
    import json as _json

    # 1) Hard override from env
    try:
        _env_ts = int(os.getenv("V3_STATS_START_TS", "0") or 0)
        if _env_ts > 0:
            return _env_ts
    except Exception:
        pass

    from core.db import in_passive_inspection

    passive = in_passive_inspection()

    # Ensure state table exists (shared with other lightweight state keys)
    if not passive:
        try:
            ensure_ghost_state(cur)
        except Exception:
            pass

    # Correct bad persisted cutover (Apr 8 = 1775606400 -> Apr 5 = 1775347200)
    CORRECT_V32_TS = 1775347200  # 2026-04-05 00:00 UTC — v3.2 deploy date
    try:
        cur.execute("SELECT val FROM ghost_state WHERE key='v32_stats_start_ts'")
        _row = cur.fetchone()
        if _row and int(_row[0]) >= 1775606400:
            if passive:
                # Report the corrected value without persisting it.
                return CORRECT_V32_TS
            cur.execute("UPDATE ghost_state SET val=%s WHERE key='v32_stats_start_ts'", (str(CORRECT_V32_TS),))
            LOGGER.info("v32_stats_start_ts corrected to Apr 5 2026")
    except Exception:
        pass

    # 2) Existing sticky cutover if present
    sticky_ts = 0
    try:
        cur.execute("SELECT val FROM ghost_state WHERE key='v32_stats_start_ts'")
        _row = cur.fetchone()
        if _row and _row[0]:
            sticky_ts = int(_row[0])
    except Exception:
        sticky_ts = 0

    # 3) Bootstrap candidate (if sticky missing or to allow safe backward correction only)
    model_ts = 0
    model_syms = []
    try:
        cur.execute("SELECT key, value FROM ghost_v3_model WHERE key LIKE 'meta_%'")
        trained = []
        for key, val in cur.fetchall():
            try:
                m = _json.loads(val)
                if m.get("label_type") != "tp_sl_daily":
                    continue
                ts = int(m.get("trained_at", 0) or 0)
                if ts > 0:
                    trained.append(ts)
                sym = _strip_model_direction_suffix(
                    str(key or "").replace("meta_", "").strip()
                ).upper()
                if sym:
                    model_syms.append(sym)
            except Exception:
                continue
        if trained:
            model_ts = min(trained)
    except Exception:
        model_ts = 0

    # Recent symbol-history anchor (helps recover when model_ts drifts forward after retrain churn)
    # Scoped to recent history to avoid pulling legacy-era rows.
    hist_ts = 0
    try:
        model_syms = sorted(set(model_syms))
        if model_syms:
            placeholders = ",".join(["%s"] * len(model_syms))
            cur.execute(
                f"SELECT MIN(predicted_at) FROM predictions "
                f"WHERE predicted_at IS NOT NULL AND predicted_at >= %s "
                f"AND symbol IN ({placeholders})",
                [int(time.time()) - 90 * 86400, *model_syms],
            )
            _h = cur.fetchone()
            if _h and _h[0]:
                hist_ts = int(_h[0])
    except Exception:
        hist_ts = 0

    candidates = [t for t in (model_ts, hist_ts) if t > 0]
    candidate_ts = min(candidates) if candidates else 0

    # Never move cutover forward implicitly; allow only first set or backward correction.
    if sticky_ts > 0 and candidate_ts > 0:
        final_ts = min(sticky_ts, candidate_ts)
    else:
        final_ts = sticky_ts or candidate_ts or 0

    if final_ts > 0 and final_ts != sticky_ts and not passive:
        try:
            cur.execute(
                "INSERT INTO ghost_state(key,val) VALUES('v32_stats_start_ts',%s) "
                "ON CONFLICT(key) DO UPDATE SET val=EXCLUDED.val",
                (str(final_ts),),
            )
        except Exception:
            pass
    return final_ts


from core.prediction_filters import (  # noqa: E402,F401 — compatibility facade exports
    CRYPTO_JUNK_WHERE,
    NON_RESEARCH_WHERE,
    REAL_TRADE_WHERE,
    RESOLVED_FOR_WINRATE_WHERE,
    V32_ERA_MIN_ID as _V32_ERA_MIN_ID,
    non_research_where,
    picks_where as _picks_where,
)


def _build_symbol_universe_payload() -> dict:
    """Consolidated symbol layers: code watchlist, env scan set, portfolio, models, picks."""
    from config.symbols import OFFICIAL_WATCHLIST, watchlist_symbol_pairs

    from core.portfolio_routes import _is_ghost_symbol

    now_ts = int(time.time())
    official = list(OFFICIAL_WATCHLIST)
    official_set = set(official)
    env_syms = [s.strip().upper() for s in os.getenv("STOCK_SYMBOLS", "").split(",") if s.strip()]
    scan_syms = [sym for sym, _atype in watchlist_symbol_pairs(include_portfolio=False)]

    portfolio_rows = []
    picks_tally = {}
    open_by_sym = {}
    models_db = []

    with db_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT symbol, quantity, buy_price, notes FROM user_portfolio ORDER BY symbol"
        )
        portfolio_rows = [
            {
                "symbol": str(r[0]).upper(),
                "quantity": float(r[1]),
                "buy_price": float(r[2]),
                "notes": r[3] or "",
            }
            for r in cur.fetchall()
            if not _is_ghost_symbol(r[0])
        ]
        cur.execute(
            "SELECT key, updated_at FROM ghost_v3_model WHERE key LIKE 'meta_%' ORDER BY key"
        )
        models_db = [
            {"symbol": str(k).replace("meta_", "").upper(), "updated_at": ts,
             "base_symbol": _strip_model_direction_suffix(str(k).replace("meta_", "")).upper()}
            for k, ts in cur.fetchall()
        ]
        cur.execute(
            "SELECT symbol, outcome, COUNT(*) FROM predictions WHERE "
            + REAL_TRADE_WHERE
            + " GROUP BY symbol, outcome ORDER BY symbol, outcome"
        )
        for sym, outcome, cnt in cur.fetchall():
            sym_u = str(sym).upper()
            bucket = picks_tally.setdefault(
                sym_u,
                {"total": 0, "wins": 0, "losses": 0, "expired": 0, "other": 0},
            )
            n = int(cnt)
            bucket["total"] += n
            if outcome == "WIN":
                bucket["wins"] = n
            elif outcome == "LOSS":
                bucket["losses"] = n
            elif outcome == "EXPIRED":
                bucket["expired"] = n
            else:
                bucket["other"] = bucket.get("other", 0) + n
        cur.execute(
            "SELECT symbol, COUNT(*) FROM predictions WHERE outcome IS NULL AND "
            + REAL_TRADE_WHERE
            + " GROUP BY symbol ORDER BY symbol"
        )
        open_by_sym = {str(r[0]).upper(): int(r[1]) for r in cur.fetchall()}

    portfolio_syms = sorted({p["symbol"] for p in portfolio_rows})
    portfolio_set = set(portfolio_syms)

    try:
        from core.signal_engine import get_model_status
        model_st = get_model_status() or {}
    except Exception as e:
        model_st = {"trained": False, "reason": str(e)[:120]}

    stored = model_st.get("stored_symbols") or {}
    serveable = model_st.get("symbols") or {}
    # stored_symbols keys carry the Phase 2 direction suffix (WOLF_up);
    # normalize to bare symbols for watchlist comparisons.
    stored_syms = sorted({_strip_model_direction_suffix(k) for k in stored.keys()})
    serveable_syms = sorted(serveable.keys())

    picks_enriched = {}
    for sym, stats in picks_tally.items():
        wins = int(stats.get("wins") or 0)
        losses = int(stats.get("losses") or 0)
        resolved = wins + losses
        picks_enriched[sym] = {
            **stats,
            "open": open_by_sym.get(sym, 0),
            "resolved": resolved,
            "win_rate_pct": round(wins / resolved * 100, 1) if resolved else None,
        }
    for sym, n in open_by_sym.items():
        if sym not in picks_enriched:
            picks_enriched[sym] = {
                "total": n, "wins": 0, "losses": 0, "expired": 0, "other": 0,
                "open": n, "resolved": 0, "win_rate_pct": None,
            }

    fired_syms = sorted(picks_enriched.keys())

    return {
        "ok": True,
        "checked_at": now_ts,
        "official_watchlist": {
            "count": len(official),
            "symbols": official,
            "source": "config/symbols.py OFFICIAL_WATCHLIST (no DB watchlist table)",
        },
        "stock_symbols_env": {
            "count": len(env_syms),
            "symbols": env_syms,
            "matches_official": env_syms == official,
            "scan_universe_count": len(scan_syms),
            "scan_universe_symbols": scan_syms,
        },
        "portfolio": {
            "count": len(portfolio_syms),
            "symbols": portfolio_syms,
            "positions": portfolio_rows,
            "in_official_watchlist": sorted(portfolio_set & official_set),
            "not_in_official_watchlist": sorted(portfolio_set - official_set),
            "source": "user_portfolio table (manual / Cash App imports)",
        },
        "models": {
            "stored_count": len(stored_syms),
            "serveable_count": len(serveable_syms),
            "stored_symbols": stored_syms,
            "serveable_symbols": serveable_syms,
            "stored_rows": models_db,
            "by_symbol": stored,
            "official_missing_model": sorted(official_set - set(stored_syms)),
            "official_not_serveable": sorted(
                sym for sym in official_set if sym in set(stored_syms) and sym not in serveable
            ),
        },
        "picks": {
            "by_symbol": picks_enriched,
            "symbols_with_fired_picks": fired_syms,
            "official_without_picks": sorted(official_set - set(fired_syms)),
            "filter": REAL_TRADE_WHERE,
            "source": "predictions table (engine-fired picks only)",
        },
        "summary": {
            "official_watchlist": len(official),
            "portfolio_symbols": len(portfolio_syms),
            "models_stored": len(stored_syms),
            "models_serveable": len(serveable_syms),
            "symbols_with_fired_picks": len(fired_syms),
            "prediction_engine_scan_count": len(scan_syms),
        },
        "notes": [
            "Portfolio rows do not expand the scan universe — see watchlist_symbol_pairs().",
            "Scan loop uses STOCK_SYMBOLS; picks appear only after gates pass and INSERT.",
            "WOLF-only picks history does not mean predict_live_ex is WOLF-hardcoded.",
        ],
    }


def _compute_get_stats(cur):
    """Payload for GET /api/stats using an existing cursor."""
    # Outcome-based stats exclude research picks (low-bar learning probes) so the
    # headline win rate matches what the objective gate / kill switch actually use.
    cur.execute(
        "SELECT outcome, COUNT(*) FROM predictions WHERE " + RESOLVED_FOR_WINRATE_WHERE
        + " AND predicted_at IS NOT NULL AND " + REAL_TRADE_WHERE
        + " AND " + NON_RESEARCH_WHERE + " GROUP BY outcome"
    )
    rows = {r[0]: r[1] for r in cur.fetchall()}
    wins = rows.get("WIN", 0)
    losses = rows.get("LOSS", 0)
    expired = rows.get("EXPIRED", 0)
    total = wins + losses + expired
    cur.execute(
        "SELECT COUNT(*) FROM predictions WHERE outcome IS NULL AND " + REAL_TRADE_WHERE
    )
    open_count = cur.fetchone()[0]
    v32_start_ts = _v32_stats_start_ts(cur)
    v32_wins = v32_losses = v32_expired = v32_total = 0
    v32r_wins = v32r_losses = v32r_expired = v32r_total = 0
    if v32_start_ts > 0:
        cur.execute(
            "SELECT outcome, COUNT(*) FROM predictions "
            "WHERE " + RESOLVED_FOR_WINRATE_WHERE + " AND predicted_at IS NOT NULL AND predicted_at >= %s "
            "AND " + REAL_TRADE_WHERE + " AND " + NON_RESEARCH_WHERE + " GROUP BY outcome",
            (v32_start_ts,),
        )
        v32_rows = {r[0]: r[1] for r in cur.fetchall()}
        v32_wins = v32_rows.get("WIN", 0)
        v32_losses = v32_rows.get("LOSS", 0)
        v32_expired = v32_rows.get("EXPIRED", 0)
        v32_total = v32_wins + v32_losses + v32_expired
        # Closes after cutover (matches "Recent Results" feel; can include picks issued before cutover)
        cur.execute(
            "SELECT outcome, COUNT(*) FROM predictions "
            "WHERE " + RESOLVED_FOR_WINRATE_WHERE + " AND resolved_at IS NOT NULL AND resolved_at >= %s "
            "AND " + REAL_TRADE_WHERE + " AND " + NON_RESEARCH_WHERE + " GROUP BY outcome",
            (v32_start_ts,),
        )
        v32r_rows = {r[0]: r[1] for r in cur.fetchall()}
        v32r_wins = v32r_rows.get("WIN", 0)
        v32r_losses = v32r_rows.get("LOSS", 0)
        v32r_expired = v32r_rows.get("EXPIRED", 0)
        v32r_total = v32r_wins + v32r_losses + v32r_expired
    scan_stocks = [s.strip().upper() for s in os.getenv("STOCK_SYMBOLS", "WOLF").split(",") if s.strip()] or ["WOLF"]

    def _wilson_lb95(w: int, n: int) -> float:
        # 95% Wilson lower bound — the honest floor on a small-sample win rate.
        # Stops 5-of-6 luck from being quoted as "83%". (PR #135 audit)
        if n <= 0:
            return 0.0
        z = 1.96
        p = w / n
        denom = 1 + z * z / n
        center = p + z * z / (2 * n)
        margin = z * ((p * (1 - p) + z * z / (4 * n)) / n) ** 0.5
        return round(max(0.0, (center - margin) / denom) * 100, 1)

    return {
        "ok": True,
        "wins": wins,
        "losses": losses,
        "expired": expired,
        "total": total,
        "win_rate_pct": round(wins / total * 100, 1) if total else 0,
        "win_rate_wilson_lb95_pct": _wilson_lb95(wins, total),
        "sample_note": "win_rate under N=30 resolved picks is statistically weak — quote the Wilson lower bound",
        "open_positions": open_count,
        "post_v32": {
            "start_ts": v32_start_ts,
            "wins": v32_wins,
            "losses": v32_losses,
            "expired": v32_expired,
            "total": v32_total,
            "win_rate_pct": round(v32_wins / v32_total * 100, 1) if v32_total else 0.0,
        },
        "post_v32_resolved": {
            "start_ts": v32_start_ts,
            "wins": v32r_wins,
            "losses": v32r_losses,
            "expired": v32r_expired,
            "total": v32r_total,
            "win_rate_pct": round(v32r_wins / v32r_total * 100, 1) if v32r_total else 0.0,
        },
        "scan_symbols": {"stocks": scan_stocks},
    }


def _cockpit_activity_on_cursor(cur):
    """Summary counts embedded in /api/cockpit/context."""
    cur.execute(
        "SELECT COUNT(*) FROM predictions WHERE outcome IS NULL AND expires_at > extract(epoch from now())"
    )
    open_predictions = cur.fetchone()[0]
    cur.execute(
        "SELECT COUNT(*) FROM predictions WHERE resolved_at > extract(epoch from now()) - 86400"
    )
    resolved_24h = cur.fetchone()[0]
    cur.execute(
        "SELECT outcome, COUNT(*) FROM predictions WHERE resolved_at > extract(epoch from now()) - 604800 GROUP BY outcome"
    )
    weekly_outcomes = {r[0]: r[1] for r in cur.fetchall()}
    return {
        "open_predictions": open_predictions,
        "resolved_24h": resolved_24h,
        "weekly_outcomes": weekly_outcomes,
    }


def _has_loadable_v3_model() -> bool:
    """True only if at least one configured symbol has a model that actually
    LOADS — passing load_model's label_type / feature_schema / age guards — not
    merely a row present in ghost_v3_model.

    A stored-but-rejected model (e.g. after a feature_schema bump from a
    model-shape change) must still trigger the startup retrain; otherwise the
    engine sits dormant with no usable model until someone retrains by hand.
    This closes the gap between "a row exists" and "a model is serveable" that
    left the engine down after the W1 feature_schema guard shipped (the old
    rows kept label_type=tp_sl_daily, so the prior existence check thought a
    model was present while load_model rejected every one).
    """
    try:
        from core.signal_engine import load_model
        syms = [s.strip().upper() for s in os.getenv("STOCK_SYMBOLS", "WOLF").split(",") if s.strip()] or ["WOLF"]
        for s in syms:
            model, _cols, _meta = load_model(s)
            if model is not None:
                return True
        return False
    except Exception:
        return False


def _purge_v3_stale_or_weak():
    """Remove off-watchlist and pre-v3.2 models only.

    Do not second-guess train gates on accuracy/edge/wf — that deleted symbols
    like NOK immediately after a successful retrain (train passes at 38% holdout,
    purge required 55%).
    """
    import json as _j
    from core.signal_engine import model_serve_guard

    try:
        from config.symbols import watchlist_symbols
        allowed = watchlist_symbols(include_portfolio=True)
    except Exception:
        allowed = None
    purged = 0
    try:
        with db_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT key, value FROM ghost_v3_model WHERE key LIKE 'meta_%'")
            for key, val in cur.fetchall():
                raw = key.replace("meta_", "")
                # Phase 2 keys carry a direction suffix (meta_WOLF_up); the
                # watchlist check must use the bare symbol or WOLF_UP would
                # read as off-watchlist and purge WOLF's own models.
                sym = _strip_model_direction_suffix(raw)
                try:
                    meta = _j.loads(val)
                    if model_serve_guard(meta) is None:
                        continue
                    off_watchlist = allowed is not None and sym.upper() not in allowed
                    legacy = meta.get("label_type") != "tp_sl_daily"
                    if off_watchlist or legacy:
                        cur.execute(
                            "DELETE FROM ghost_v3_model WHERE key IN (%s,%s)",
                            (f"model_{raw}", f"meta_{raw}"),
                        )
                        purged += 1
                except Exception:
                    pass
            if purged:
                from core.precision_gate import invalidate_global_threshold_persistent
                invalidate_global_threshold_persistent(cur)
        if purged:
            try:
                from core.precision_gate import invalidate_global_threshold_cache
                from core.signal_engine import invalidate_model_cache
                invalidate_global_threshold_cache()
                invalidate_model_cache()
            except Exception:
                pass
        return purged
    except Exception:
        return 0


def _strip_model_direction_suffix(raw_key: str) -> str:
    """Bare symbol from a ghost_v3_model key stem (Phase 2 directional keys).

    'WOLF_up' / 'WOLF_down' -> 'WOLF'; legacy 'WOLF' passes through.
    """
    if raw_key.endswith("_up"):
        return raw_key[:-3]
    if raw_key.endswith("_down"):
        return raw_key[:-5]
    return raw_key


def _expire_open_picks_without_v3_model():
    """Expire active picks for symbols that currently have no v3 TP/SL model."""
    expired = 0
    now = int(time.time())
    try:
        with db_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT key FROM ghost_v3_model WHERE key LIKE 'meta_%'")
            # Normalize Phase 2 directional keys (meta_WOLF_up) to bare
            # symbols, or every open pick would mass-expire once the legacy
            # meta_WOLF row ages out.
            model_syms = {
                _strip_model_direction_suffix(row[0].replace("meta_", ""))
                for row in cur.fetchall()
            }
            cur.execute(
                "SELECT id, symbol FROM predictions "
                "WHERE outcome IS NULL AND expires_at > %s",
                (now,),
            )
            rows = cur.fetchall()
            for pid, sym in rows:
                if (sym or "").upper() not in model_syms:
                    # Idempotent: only a still-open row is voided, so a re-run
                    # (leader handoff, restart) or a race with the resolver can
                    # never overwrite a WIN/LOSS or re-stamp resolved_at.
                    # U55: this is an administrative closure, not a market
                    # outcome -- canonical EXPIRED means a completed horizon.
                    # Same ADMIN_VOID convention as core/db.py's dedup void.
                    cur.execute(
                        "UPDATE predictions SET outcome='ADMIN_VOID', resolved_at=%s, "
                        "exit_price=NULL, pnl_pct=NULL, "
                        "scores=COALESCE(scores, '{}'::jsonb) || "
                        "'{\"administrative_reason\":\"no_v3_model_at_boot\"}'::jsonb "
                        "WHERE id=%s AND outcome IS NULL",
                        (now, pid),
                    )
                    if cur.rowcount == 1:
                        expired += 1
        return expired
    except Exception:
        return 0


# ── Telegram card assembly (feat/telegram-cards) ─────────────────────────

def _daily_min_conf() -> float:
    """High-conviction threshold below which the daily card goes to SILENCE."""
    try:
        return float(os.getenv("TELEGRAM_DAILY_MIN_CONF", "0.85"))
    except Exception:
        return 0.85


def _wolf_track_record() -> dict:
    """All-time W/L, win rate, last-5 (newest first), and current streak for
    WOLF v3.2-era resolved picks. Genuine full-term EXPIRED picks (reconciler
    pnl_pct set) count as non-wins in the denominator, matching the gates."""
    out = {"wins": 0, "losses": 0, "expired": 0, "win_rate_pct": 0, "last5": [], "streak": "--"}
    try:
        with db_conn() as c:
            cur = c.cursor()
            cur.execute(
                "SELECT outcome FROM predictions WHERE symbol='WOLF' AND id >= %s "
                "AND " + RESOLVED_FOR_WINRATE_WHERE + " ORDER BY resolved_at DESC NULLS LAST, id DESC",
                (_V32_ERA_MIN_ID,))
            outs = [r[0] for r in cur.fetchall()]
        wins = outs.count("WIN")
        losses = outs.count("LOSS")
        expired = outs.count("EXPIRED")
        tot = wins + losses + expired
        out["wins"], out["losses"], out["expired"] = wins, losses, expired
        out["win_rate_pct"] = round(wins / tot * 100, 1) if tot else 0
        out["last5"] = ["W" if o == "WIN" else "L" for o in outs[:5]]
        if outs:
            first = outs[0]
            n = 0
            for o in outs:
                if o == first:
                    n += 1
                else:
                    break
            out["streak"] = str(n) + ("W" if first == "WIN" else "L")
    except Exception:
        pass
    return out


def _wolf_week_rate_bounds():
    """(highest, lowest) confidence pct among WOLF picks predicted in last 7d."""
    try:
        with db_conn() as c:
            cur = c.cursor()
            cur.execute(
                "SELECT MAX(confidence), MIN(confidence) FROM predictions "
                "WHERE symbol='WOLF' AND predicted_at >= %s",
                (int(time.time()) - 7 * 86400,))
            r = cur.fetchone()
        if r and r[0] is not None:
            return int(round(float(r[0]) * 100)), int(round(float(r[1]) * 100))
    except Exception:
        pass
    return None, None


def _wolf_retrain_in_days():
    """Days until the WOLF model goes stale (14d window from trained_at)."""
    try:
        with db_conn() as c:
            cur = c.cursor()
            # Phase 2 directional key first, legacy key as fallback.
            cur.execute(
                "SELECT value FROM ghost_v3_model WHERE key IN ('meta_WOLF_up','meta_WOLF') "
                "ORDER BY key DESC LIMIT 1"
            )
            r = cur.fetchone()
        if r and r[0]:
            ta = json.loads(r[0]).get("trained_at")
            if ta:
                return max(0, int(round(14 - (time.time() - float(ta)) / 86400)))
    except Exception:
        pass
    return None


def _build_daily_card_data(pick: dict) -> dict:
    """Assemble the daily-card payload from a saved pick + DB-derived context."""
    import datetime as _dt
    import pytz as _tz
    from core.telegram_cards import conviction_from_confidence, compute_news_influence
    tz = _tz.timezone(os.getenv("GHOST_TZ", "America/Chicago"))
    conf = float(pick.get("confidence") or 0)
    entry = float(pick.get("entry_price") or 0)
    target = float(pick.get("target_price") or 0)
    stop = float(pick.get("stop_price") or 0)
    direction = pick.get("direction", "UP")
    exp_move = ((target - entry) / entry * 100) if entry else 0.0
    feats = pick.get("features") or {}
    conf_raw = feats.get("confidence_raw", conf)
    news = compute_news_influence(conf, conf_raw)
    if news["influence_pct"] > 0:
        news["summary"] = _wolf_news_summary()
    hi, lo = _wolf_week_rate_bounds()
    conf_pct = int(round(conf * 100))
    gs_score = None
    try:
        from api.wolf_endpoints import ghost_score_payload_sync
        _gs = ghost_score_payload_sync(use_cache=True)
        if _gs.get("ok"):
            gs_score = float(_gs.get("score") or 0)
    except Exception:
        pass
    from core.engine_mode import core_engine_mode, core_is_research
    from core.risk_discipline import position_sizing_plan, pick_action_tier
    if core_is_research():
        # CORE_ENGINE_MODE=research: a core pick is never sized or tiered.
        sizing, action, conviction = None, None, None
    else:
        sizing = position_sizing_plan(entry, stop, confidence=conf)
        action = pick_action_tier(conf, gs_score)
        conviction = conviction_from_confidence(conf)
    return {
        "date": _dt.datetime.now(tz).strftime("%A %b %d, %Y"),
        "model_version": "v3.2",
        "core_engine_mode": core_engine_mode(),
        "symbol": pick.get("symbol"),
        "direction": direction,
        "confidence": conf,
        "conviction": conviction,
        "pick_action": action,
        "position_sizing": sizing,
        "current_price": entry,
        "buy_point": entry,
        "sell_target": target,
        "stop_loss": stop,
        "expected_move_pct": round(exp_move, 1),
        "news": news,
        "rates": {"today_pct": conf_pct,
                  "week_high_pct": hi if hi is not None else conf_pct,
                  "week_low_pct": lo if lo is not None else conf_pct},
        "track_record": _wolf_track_record(),
    }


def _wolf_news_summary():
    """Best-effort 1-line catalyst headline for the news-influence section.
    Returns None on any failure (formatter then shows just the influence split)."""
    try:
        from core.wolf_context import _get_catalyst_news_score
        _score, headlines = _get_catalyst_news_score("UP")
        if headlines:
            return str(headlines[0])[:160]
    except Exception:
        pass
    return None


def _build_silence_card_data(diag: dict) -> dict:
    """Assemble the SILENCE card from the cycle diagnostics + a Ghost Score."""
    reason = "No qualifying signal — gates not cleared"
    try:
        floor = diag.get("confidence_floor")
        label = diag.get("top_reason_label") or diag.get("top_reason_code")
        if label:
            reason = str(label)
        if floor:
            from core.engine_mode import core_is_research, fmt_raw_prob
            if core_is_research():
                reason += " (floor " + fmt_raw_prob(floor) + ", raw prob)"
            else:
                reason += " (floor " + str(int(round(float(floor) * 100))) + "%)"
    except Exception:
        pass
    score = "--"
    gs_score_f = None
    try:
        from api.wolf_endpoints import ghost_score_payload_sync
        gs = ghost_score_payload_sync(use_cache=False)
        if gs.get("ok") and gs.get("score") is not None:
            gs_score_f = float(gs["score"])
            score = int(round(gs_score_f))
    except Exception:
        pass
    from core.risk_discipline import (
        bias_label_from_score,
        combined_trading_block,
        is_daily_loss_locked,
        trade_action_from_context,
    )
    from core.prediction import engine_pause_state
    pause = engine_pause_state()
    action_ctx = trade_action_from_context(
        has_official_pick=False,
        ghost_score=gs_score_f,
        gates_blocked=True,
        engine_paused=bool(pause.get("paused")),
        daily_locked=is_daily_loss_locked(),
    )
    from core.telegram_cards import next_scan_note

    out = {
        "ghost_score": score,
        "bias_label": bias_label_from_score(float(gs_score_f or 50)),
        "reason": reason,
        "next_scan_note": next_scan_note(),
        "top_candidates": _top_scan_candidates(),
        **action_ctx,
    }
    block = combined_trading_block()
    if block.get("blocked") and block.get("reasons"):
        out["risk_block"] = "; ".join(block["reasons"])
    return out


def _build_daily_summary():
    """Aggregate the day's engine activity (roadmap #3b): scans + candidates +
    saves from the per-cycle gate history, today's resolutions, and the engine
    pause state. Pure of scheduling — callable any time."""
    import datetime as _dt
    import json as _j
    import pytz as _tz
    tz = _tz.timezone(os.getenv("GHOST_TZ", "America/Chicago"))
    now_ct = _dt.datetime.now(tz)
    day_start = int(now_ct.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    s = {"date": now_ct.strftime("%Y-%m-%d"), "ts": int(time.time()),
         "scans": 0, "candidates": 0, "saved": 0, "would_fire_cycles": 0,
         "resolved": {"wins": 0, "losses": 0, "expired": 0, "pnl_pct": 0.0}, "engine_paused": False}
    try:
        with db_conn() as c:
            cur = c.cursor()
            cur.execute("SELECT val FROM ghost_state WHERE key='gate_outcome_history'")
            row = cur.fetchone()
            hist = []
            if row and row[0]:
                try:
                    hist = _j.loads(row[0])
                except Exception:
                    hist = []
            for h in hist if isinstance(hist, list) else []:
                if (h.get("ts") or 0) >= day_start:
                    s["scans"] += 1
                    s["candidates"] += h.get("candidates", 0) or 0
                    s["saved"] += h.get("saved", 0) or 0
                    if h.get("would_fire"):
                        s["would_fire_cycles"] += 1
            cur.execute(
                "SELECT outcome, pnl_pct FROM predictions WHERE symbol='WOLF' "
                "AND resolved_at >= %s AND " + RESOLVED_FOR_WINRATE_WHERE + " "
                "AND " + NON_RESEARCH_WHERE, (day_start,))
            for o, p in cur.fetchall():
                if o == "WIN":
                    s["resolved"]["wins"] += 1
                elif o == "LOSS":
                    s["resolved"]["losses"] += 1
                elif o == "EXPIRED":
                    s["resolved"]["expired"] = s["resolved"].get("expired", 0) + 1
                s["resolved"]["pnl_pct"] += float(p or 0)
            s["resolved"]["pnl_pct"] = round(s["resolved"]["pnl_pct"], 3)
    except Exception as e:
        LOGGER.warning("daily summary build failed: " + str(e)[:80])
    try:
        from core.prediction import engine_pause_state
        s["engine_paused"] = bool(engine_pause_state().get("paused"))
    except Exception:
        pass
    return s


def _daily_summary_job():
    """Store one daily summary per CT day at DAILY_SUMMARY_HOUR (default 16, after
    close). Registered hourly with an ISO-date dedup so it fires once/day across
    restarts. Appends to ghost_state.daily_summary_history (last 30)."""
    import datetime
    import json as _j
    import pytz
    if os.getenv("DAILY_SUMMARY_ENABLED", "1").strip().lower() not in ("1", "true", "yes", "on"):
        return
    ct = pytz.timezone(os.getenv("GHOST_TZ", "America/Chicago"))
    now_ct = datetime.datetime.now(ct)
    try:
        want_hour = int(os.getenv("DAILY_SUMMARY_HOUR", "16"))
    except Exception:
        want_hour = 16
    if now_ct.hour != want_hour:
        return
    date_str = now_ct.strftime("%Y-%m-%d")
    try:
        with db_conn() as c:
            cur = c.cursor()
            ensure_ghost_state(cur)
            cur.execute("SELECT val FROM ghost_state WHERE key='last_daily_summary_date'")
            row = cur.fetchone()
            if row and row[0] == date_str:
                return  # already stored today
    except Exception:
        pass
    summary = _build_daily_summary()
    try:
        with db_conn() as c:
            cur = c.cursor()
            cur.execute("SELECT val FROM ghost_state WHERE key='daily_summary_history'")
            row = cur.fetchone()
            hist = []
            if row and row[0]:
                try:
                    hist = _j.loads(row[0])
                except Exception:
                    hist = []
            if not isinstance(hist, list):
                hist = []
            hist.append(summary)
            hist = hist[-30:]
            cur.execute("INSERT INTO ghost_state(key,val) VALUES('daily_summary_history',%s) "
                        "ON CONFLICT(key) DO UPDATE SET val=EXCLUDED.val", (_j.dumps(hist),))
            cur.execute("INSERT INTO ghost_state(key,val) VALUES('last_daily_summary_date',%s) "
                        "ON CONFLICT(key) DO UPDATE SET val=EXCLUDED.val", (date_str,))
        LOGGER.info("Daily summary stored %s: scans=%d saved=%d", date_str, summary["scans"], summary["saved"])
    except Exception as e:
        LOGGER.error("daily summary store failed: " + str(e)[:100])


def _market_scan_gap_s(now_et=None):
    """Required seconds between scans: shorter during US RTH + pre-market (ET)."""
    try:
        market_min = int(os.getenv("SCAN_INTERVAL_MARKET_MIN", "30"))
        off_min = int(os.getenv("SCAN_INTERVAL_OFFHOURS_MIN", "60"))
    except Exception:
        market_min, off_min = 30, 60
    from core.market_hours import is_us_premarket, is_us_rth
    from core.prediction import _premarket_scan_enabled

    is_premarket = is_us_premarket(now_et) and _premarket_scan_enabled()
    is_market = is_us_rth(now_et) or is_premarket
    return (market_min if is_market else off_min) * 60, is_market


def _market_scan_job():
    """Run the prediction cycle on a market-aware cadence (roadmap #3a).

    Registered at the short (market) interval; self-gates via ghost_state so it
    actually scans every SCAN_INTERVAL_MARKET_MIN during market hours and only
    every SCAN_INTERVAL_OFFHOURS_MIN otherwise. This is the scan loop the engine
    lacked — previously it only ran once/day with the morning card. Saving is
    deduped inside run_prediction_cycle (one open WOLF pick at a time), and any
    pick that fires is pushed through the alert sweep (Telegram + email/SMS)."""
    if os.getenv("MARKET_SCAN_ENABLED", "1").strip().lower() not in ("1", "true", "yes", "on"):
        return
    # P3 (audit): degraded mode — evaluate before scan
    try:
        from core.degraded_mode import check_degraded
        check_degraded()
    except Exception:
        pass
    import datetime as _dt
    import pytz as _tz
    from core.prediction import run_prediction_cycle
    now = int(time.time())
    now_ct = _dt.datetime.now(_tz.timezone("America/Chicago"))
    gap, is_market = _market_scan_gap_s(now_ct)
    try:
        with db_conn() as c:
            cur = c.cursor()
            ensure_ghost_state(cur)
            cur.execute("SELECT val FROM ghost_state WHERE key='last_market_scan_ts'")
            row = cur.fetchone()
            last = int(row[0]) if row and row[0] else 0
        if now - last < gap - 30:   # 30s slack for scheduler tick jitter
            return
    except Exception as _ge:
        LOGGER.warning("market scan gate failed: " + str(_ge)[:80])
    try:
        picks = run_prediction_cycle()
        with db_conn() as c:
            c.cursor().execute(
                "INSERT INTO ghost_state(key,val) VALUES('last_market_scan_ts',%s) "
                "ON CONFLICT(key) DO UPDATE SET val=EXCLUDED.val", (str(now),))
        LOGGER.info("Market scan: %d pick(s) saved (market_hours=%s)", len(picks or []), is_market)
        # Notify on any freshly-fired pick (Telegram + email/SMS), deduped internally.
        try:
            wolf_signal_alert_check(x_cron_secret=os.getenv("CRON_SECRET", ""))
        except Exception:
            pass
    except Exception as e:
        LOGGER.error("Market scan failed: " + str(e)[:120])


def _morning_card_job():
    """Run prediction cycle and send morning Telegram card."""
    import datetime as _dt
    import pytz as _pytz
    from core.prediction import run_prediction_cycle
    from core.db import db_conn
    _cycle_diag = {}
    # Dedup: Telegram morning card only once per CT day — but always run prediction cycle
    # (redeploys used to return [] here and skipped inserts until next calendar day).
    _ct_tz = _pytz.timezone("America/Chicago")
    _today_ct = _dt.datetime.now(_ct_tz).strftime("%Y-%m-%d")
    _skip_telegram = False
    try:
        with db_conn() as _dc2:
            _cur_d = _dc2.cursor()
            _cur_d.execute("SELECT val FROM ghost_state WHERE key='last_morning_card_date'")
            _row = _cur_d.fetchone()
            if _row and _row[0] == _today_ct:
                _skip_telegram = True
                LOGGER.info(
                    "Morning card already sent today (" + _today_ct + ") — will run prediction cycle, skip duplicate Telegram"
                )
    except Exception as _de:
        LOGGER.warning("Dedup check failed: "+str(_de)[:60])
    picks, _cycle_diag = run_prediction_cycle(with_diag=True)
    # PR #80: only claim the CT-day dedup slot AFTER a successful send.
    # Previously the slot was claimed before the send, so a dead-lettered
    # card would consume the slot and prevent automatic retry that day.
    if _skip_telegram:
        LOGGER.info("Morning card: Telegram skipped (same CT day); cycle returned %s saved picks", len(picks or []))
        return picks
    # Overhauled cards (feat/telegram-cards): a high-conviction pick gets the
    # full daily card; otherwise the SILENCE card. The once-per-CT-day dedup
    # above (last_morning_card_date) prevents duplicate sends on restart/self-heal.
    min_conf = _daily_min_conf()
    top = max(picks, key=lambda p: float(p.get("confidence") or 0)) if picks else None
    if top and float(top.get("confidence") or 0) >= min_conf:
        try:
            from core.telegram import send_daily_card
            ok = send_daily_card(_build_daily_card_data(top))
            if ok:
                _record_morning_card_sent()
                LOGGER.info("Daily card sent: %s %s @ %.0f%%", top.get("symbol"),
                            top.get("direction"), float(top.get("confidence") or 0) * 100)
            else:
                LOGGER.error("Daily card FAILED to send (dead-lettered): %s", top.get("symbol"))
        except Exception as _ce:
            LOGGER.error("Daily card send failed: " + str(_ce)[:120])
    else:
        try:
            from core.telegram import send_silence_card
            ok = send_silence_card(_build_silence_card_data(_cycle_diag if isinstance(_cycle_diag, dict) else {}))
            if ok:
                _record_morning_card_sent()
                LOGGER.info("Silence card sent (no pick >= %.0f%%)", min_conf * 100)
            else:
                LOGGER.error("Silence card FAILED to send (dead-lettered)")
        except Exception as _se:
            LOGGER.error("Silence card send failed: " + str(_se)[:120])
    return picks


def _record_morning_card_sent():
    """PR #80: record morning card sent date AFTER successful send, not before."""
    try:
        import datetime as _dt2
        import pytz as _pytz2
        _ct2 = _pytz2.timezone("America/Chicago")
        _date_str = _dt2.datetime.now(_ct2).strftime("%Y-%m-%d")
        with db_conn() as _tc:
            _cur_tc = _tc.cursor()
            _cur_tc.execute(
                "INSERT INTO ghost_state(key,val) VALUES('last_morning_card_ts',%s) ON CONFLICT(key) DO UPDATE SET val=EXCLUDED.val",
                (str(int(time.time())),),
            )
            _cur_tc.execute(
                "INSERT INTO ghost_state(key,val) VALUES('last_morning_card_date',%s) ON CONFLICT(key) DO UPDATE SET val=EXCLUDED.val",
                (_date_str,),
            )
    except Exception:
        pass


def _morning_card_state() -> dict:
    """Persisted morning-card send/attempt record from ghost_state."""
    out = {"last_sent_date": None, "last_sent_ts": None, "last_attempt_ts": None}
    with db_conn() as _mc:
        _mcur = _mc.cursor()
        _mcur.execute(
            "SELECT key, val FROM ghost_state WHERE key IN "
            "('last_morning_card_date','last_morning_card_ts','last_morning_card_attempt_ts')"
        )
        for _key, _val in _mcur.fetchall() or []:
            if _key == "last_morning_card_date":
                out["last_sent_date"] = _val
            elif _key == "last_morning_card_ts":
                out["last_sent_ts"] = float(_val) if _val else None
            elif _key == "last_morning_card_attempt_ts":
                out["last_attempt_ts"] = float(_val) if _val else None
    return out


def _morning_card_tick(now_ts: float | None = None):
    """F31: scheduler tick for the morning card at a FIXED ET wall-clock time.

    Registered on a short interval by _start_leader_runtime, so it also runs
    right after any process becomes leader (boot or rolling-deploy takeover):
    that first tick is the self-heal. Idempotent: it sends only inside the
    window and only while today's send is not recorded in ghost_state.
    """
    from core import morning_card_schedule as mcs

    now = time.time() if now_ts is None else float(now_ts)
    try:
        state = _morning_card_state()
    except Exception as _mse:
        LOGGER.warning("Morning card tick: state read failed: %s", str(_mse)[:120])
        return {"ran": False, "reason": "state_unavailable"}
    decision = mcs.due(now, last_sent_date=state["last_sent_date"],
                       last_attempt_ts=state["last_attempt_ts"])
    if not decision["due"]:
        return {"ran": False, "reason": decision["reason"]}
    try:
        with db_conn() as _ac:
            _ac.cursor().execute(
                "INSERT INTO ghost_state(key,val) VALUES('last_morning_card_attempt_ts',%s) "
                "ON CONFLICT(key) DO UPDATE SET val=EXCLUDED.val",
                (str(int(now)),),
            )
    except Exception as _ae:
        # Without an attempt record a failing send could retry every tick.
        LOGGER.warning("Morning card tick: attempt record failed, skipping: %s", str(_ae)[:120])
        return {"ran": False, "reason": "attempt_record_failed"}
    LOGGER.warning("Morning card due (%s window, CT date %s): running",
                   decision["start_et"], decision["card_date"])
    _morning_card_job()
    return {"ran": True, "reason": "due"}

_WEEKDAY_INDEX = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
                  "friday": 4, "saturday": 5, "sunday": 6}


def _build_weekly_card_data() -> dict:
    """Assemble the overhauled weekly-summary payload: followed-pick P&L over the
    week (via core.pnl), all-time record, retrain countdown, top/weakest pick by
    confidence, and how many of the week's picks were news-driven."""
    import datetime as _dt
    import pytz as _tz
    tz = _tz.timezone(os.getenv("GHOST_TZ", "America/Chicago"))
    now = int(time.time())
    cutoff = now - 7 * 86400

    pnl_trades = []
    wk_wins = wk_losses = wk_expired = 0
    prows = []
    try:
        with db_conn() as c:
            cur = c.cursor()
            cur.execute(
                "SELECT resolved_at,outcome,pnl_pct,entry_price,exit_price FROM predictions "
                "WHERE symbol='WOLF' AND resolved_at >= %s AND " + RESOLVED_FOR_WINRATE_WHERE + " "
                "AND " + NON_RESEARCH_WHERE + " ORDER BY resolved_at ASC",
                (cutoff,))
            for r in cur.fetchall():
                if r[1] == "WIN":
                    wk_wins += 1
                elif r[1] == "LOSS":
                    wk_losses += 1
                elif r[1] == "EXPIRED":
                    wk_expired += 1
                if r[2] is not None:
                    pnl_trades.append({"resolved_at": r[0], "outcome": r[1],
                                       "pnl_pct": float(r[2]), "entry_price": r[3], "exit_price": r[4]})
            cur.execute(
                "SELECT predicted_at,confidence,features FROM predictions "
                "WHERE symbol='WOLF' AND predicted_at >= %s ORDER BY confidence DESC",
                (cutoff,))
            prows = cur.fetchall()
    except Exception:
        pass

    from core.pnl import realized_pnl
    pnl = realized_pnl(pnl_trades)

    def _day(ts):
        try:
            return _dt.datetime.fromtimestamp(float(ts), tz=_tz.utc).astimezone(tz).strftime("%A")
        except Exception:
            return "--"

    top = weak = {}
    news_driven = 0
    total_week = len(prows)
    if prows:
        hi, lo = prows[0], prows[-1]
        top = {"day": _day(hi[0]), "confidence_pct": int(round(float(hi[1]) * 100))}
        weak = {"day": _day(lo[0]), "confidence_pct": int(round(float(lo[1]) * 100))}
        for pr in prows:
            try:
                f = pr[2]
                if isinstance(f, str):
                    f = json.loads(f)
                if isinstance(f, dict):
                    cr = f.get("confidence_raw")
                    if cr is not None and abs(float(pr[1]) - float(cr)) > 1e-9:
                        news_driven += 1
            except Exception:
                pass

    tr = _wolf_track_record()
    wk_tot = wk_wins + wk_losses + wk_expired
    start = _dt.datetime.now(tz) - _dt.timedelta(days=6)
    week_range = start.strftime("%b %d") + " - " + _dt.datetime.now(tz).strftime("%b %d")
    retrain_days = _wolf_retrain_in_days()
    return {
        "week_range": week_range,
        "followed": {"wins": wk_wins, "losses": wk_losses, "expired": wk_expired,
                     "win_rate_pct": round(wk_wins / wk_tot * 100, 1) if wk_tot else 0,
                     "pnl_usd": pnl["realized_pnl_usd"]},
        "alltime": {"win_rate_pct": tr["win_rate_pct"], "wins": tr["wins"], "losses": tr["losses"], "expired": tr["expired"]},
        "retrain_in_days": retrain_days if retrain_days is not None else "--",
        "top_pick": top,
        "weakest_pick": weak,
        "news_driven": {"count": news_driven, "total": total_week},
    }


def _weekly_summary_job():
    """Fire the weekly summary once on the configured day/hour CT (default Sunday
    6 PM). Registered hourly; an ISO-week dedup in ghost_state guarantees a single
    send per week even across restarts."""
    import datetime
    import pytz
    ct = pytz.timezone(os.getenv("GHOST_TZ", "America/Chicago"))
    now_ct = datetime.datetime.now(ct)
    want_day = _WEEKDAY_INDEX.get(os.getenv("TELEGRAM_WEEKLY_DAY", "sunday").strip().lower(), 6)
    try:
        want_hour = int(os.getenv("TELEGRAM_WEEKLY_HOUR", "18"))
    except Exception:
        want_hour = 18
    if not (now_ct.weekday() == want_day and now_ct.hour == want_hour):
        return  # not the configured slot

    iso = now_ct.isocalendar()
    week_tag = str(iso[0]) + "-W" + str(iso[1])
    try:
        with db_conn() as c:
            cur = c.cursor()
            ensure_ghost_state(cur)
            cur.execute("SELECT val FROM ghost_state WHERE key='last_weekly_summary_week'")
            row = cur.fetchone()
            if row and row[0] == week_tag:
                return  # already sent this ISO week
    except Exception:
        pass

    from core.telegram import send_weekly_card
    try:
        send_weekly_card(_build_weekly_card_data())
        with db_conn() as c:
            c.cursor().execute(
                "INSERT INTO ghost_state(key,val) VALUES('last_weekly_summary_week',%s) "
                "ON CONFLICT(key) DO UPDATE SET val=EXCLUDED.val", (week_tag,))
        LOGGER.info("Weekly summary sent (%s)", week_tag)
    except Exception as e:
        LOGGER.error("Weekly summary failed: " + str(e))


def _build_train_symbol_list():
    """Training symbol universe from STOCK_SYMBOLS + portfolio holdings."""
    from config.symbols import watchlist_symbol_pairs
    return watchlist_symbol_pairs(include_portfolio=True)


# model_serve_guard rejects a research-tier model with exactly this code. It is
# the ONLY reject that still leaves a usable artifact: the pickle loads, every
# schema matches, and the scan scores shadow probabilities from it every cycle.
# Every other reject (stale schema, expired, bad sha, missing pickle) means
# there is genuinely nothing to serve.
_LOADABLE_DESPITE = frozenset({"tier_unproven"})

# model_serve_guard expires an unactivated model at 14 days.
_MODEL_SERVE_MAX_AGE_DAYS = 14.0


def _model_refresh_within_days() -> float:
    """How close to the serve expiry a model must be before it is retrained."""
    try:
        return max(0.5, min(13.0, float(os.getenv("MODEL_REFRESH_WITHIN_DAYS", "3"))))
    except (TypeError, ValueError):
        return 3.0


def _model_fleet_coverage() -> dict:
    """One get_model_status() read reduced to what the retrain jobs need.

    LOADABLE, not PROVEN. This is the fix for a loop that could never end.
    Both retrain jobs used get_model_status()["symbols"], which is built only
    where model_serve_guard returns None -- i.e. proven tier only. With every
    model stamped "research" that map is empty, so coverage saw missing=107
    forever and retrained the whole fleet every cycle, and the map it read
    could never be raised by the loop reading it. Its own docstring said
    "lack a LOADABLE v3 model" and the job comment said "if too few loadable
    v3 models"; the implementation never matched either.

    Why it mattered more than wasted CPU: proven_skill_gate counts resolved
    shadow outcomes WHERE model_sha256=%s, and every retrain rewrites that sha.
    Measured live 2026-09-05 over 30 days -- 3,252 identity groups for 207
    lanes, 3,252 distinct shas, max n=6, and ZERO groups reaching the n>=10 the
    gate requires. Pooled by lane instead of by sha the same outcomes give a
    mean of 19.3, and 153 of 207 lanes clear 10. The evidence was never thin;
    it was being shredded into 3,252 buckets holding ~1 outcome each.
    """
    try:
        from core.signal_engine import get_model_status
        stored = (get_model_status() or {}).get("stored_symbols") or {}
    except Exception:
        return _empty_fleet_coverage()
    return _fleet_coverage_from_stored(stored)


def _empty_fleet_coverage() -> dict:
    return {"loadable_symbols": set(), "loadable_models": 0,
            "expiring_symbols": set(), "checked": 0}


def _fleet_coverage_from_stored(stored: dict) -> dict:
    """The pure reduction of get_model_status()["stored_symbols"] used by every retrain job."""
    out = _empty_fleet_coverage()
    refresh_within = _model_refresh_within_days()
    for key, meta in stored.items():
        if not isinstance(meta, dict):
            continue
        out["checked"] += 1
        reject = meta.get("serve_reject")
        if reject is not None and reject not in _LOADABLE_DESPITE:
            continue
        raw = str(key)
        if raw.endswith("_up"):
            sym = raw[:-3]
        elif raw.endswith("_down"):
            sym = raw[:-5]
        else:
            sym = raw
        out["loadable_symbols"].add(sym)
        out["loadable_models"] += 1
        age = meta.get("age_days")
        # Unknown age is treated as due for refresh: a model whose trained_at
        # cannot be read is exactly the one that might already be expired.
        if age is None or float(age) >= _MODEL_SERVE_MAX_AGE_DAYS - refresh_within:
            out["expiring_symbols"].add(sym)
    return out


def _watchlist_missing_symbol_pairs() -> list:
    """Watchlist symbols that currently lack a loadable v3 model."""
    try:
        expected = _build_train_symbol_list()
        loadable = _model_fleet_coverage()["loadable_symbols"]
        return [(sym, atype) for sym, atype in expected if sym not in loadable]
    except Exception:
        return []


# get_model_status() returns exactly this (no "stored_symbols") when ghost_v3_model holds no model rows --
# a SUCCESSFUL empty inventory. Its database-failure result has the same {"trained": False, "reason": ...}
# shape with the error text instead, so the reason is the only discriminator (pinned by a test against the
# real get_model_status).
_NO_STORED_MODELS_REASON = "No models — run /api/v3/train"


def _stored_inventory_strict() -> dict:
    """get_model_status()["stored_symbols"], accepted ONLY if the status call succeeded and is shaped like an
    inventory: a stored_symbols mapping of mapping entries (possibly empty), or the exact empty-store result.
    A raising call, its error-shaped result, None/{}/non-mappings and malformed entries all RAISE -- "cannot
    tell what is stored" must never read as "every model is missing" on the path that starts training."""
    from core.signal_engine import get_model_status
    status = get_model_status()                      # a raise propagates
    if not isinstance(status, dict):
        raise RuntimeError("model status unreadable: not a mapping")
    if "stored_symbols" in status:
        stored = status["stored_symbols"]
        if not isinstance(stored, dict) or not all(isinstance(v, dict) for v in stored.values()):
            raise RuntimeError("model status unreadable: malformed stored_symbols")
        return stored
    if (status.get("trained") is False and status.get("reason") == _NO_STORED_MODELS_REASON
            and not status.get("models_stored")):
        return {}                                    # successful, genuinely empty: everything is missing
    raise RuntimeError("model status unreadable: error or unexpected result")


def _due_pairs(expected: list, cov: dict) -> list:
    due = cov["expiring_symbols"]
    loadable = cov["loadable_symbols"]
    return [(sym, atype) for sym, atype in expected
            if sym not in loadable or sym in due]


def _models_needing_retrain_strict() -> list:
    """Symbols with no loadable model, or one close enough to the 14-day serve
    expiry that it must be refreshed before it stops loading.

    Retraining anything else is not free: it rewrites model_sha256 and resets
    the proven-skill gate's forward-evidence count to zero. A model that still
    loads and is not near expiry is left alone so its evidence can accumulate.

    RAISES if the inventory cannot be built OR the model status is unreadable
    (it raised, or returned its error-shaped result), so the weekly job, which
    must not mistake "cannot tell" for "everything is missing" or "nothing is
    due", can tell them apart. A successful empty store is still eligible.
    """
    expected = _build_train_symbol_list()
    return _due_pairs(expected, _fleet_coverage_from_stored(_stored_inventory_strict()))


def _models_needing_retrain() -> list:
    """Lenient form (coverage maintenance and other callers): unchanged contract. A status read that
    fails degrades to "all missing" (the documented coverage policy); only a failing watchlist read
    gives []."""
    try:
        return _due_pairs(_build_train_symbol_list(), _model_fleet_coverage())
    except Exception:
        return []


def _startup_auto_train_enabled() -> bool:
    """Require an explicit opt-in before training the fleet during web startup."""
    return os.getenv("V3_STARTUP_AUTO_TRAIN_ENABLED", "0").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _leader_startup_cleanup_enabled() -> bool:
    """Require an explicit opt-in for deletion or expiry on leadership startup."""
    return os.getenv("GHOST_LEADER_STARTUP_CLEANUP_ENABLED", "0").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _coverage_maintenance_schedule() -> tuple[int, int]:
    """Return the coverage interval and a timeout long enough for a fleet run."""
    interval_s = max(900, int(os.getenv("COVERAGE_CHECK_INTERVAL_SEC", "3600")))
    timeout_s = max(
        interval_s,
        900,
        int(os.getenv("COVERAGE_MAINTENANCE_TIMEOUT_SEC", "21600")),
    )
    return interval_s, timeout_s


def _coverage_maintenance_job():
    """
    Keep model coverage above a floor.
    If loaded model count is too low, run a rate-limited retrain pass.
    """
    global _COVERAGE_RETRAIN_RUNNING
    if os.getenv("AUTO_COVERAGE_RETRAIN_ENABLED", "1").strip() not in ("1", "true", "TRUE", "yes", "on"):
        return
    if _COVERAGE_RETRAIN_RUNNING:
        LOGGER.info("Coverage maintenance: retrain already running, skip")
        return

    min_models = max(1, int(os.getenv("MODEL_COVERAGE_MIN_MODELS", "3")))
    cooldown_s = max(900, int(os.getenv("COVERAGE_RETRAIN_COOLDOWN_SEC", "21600")))
    boot_grace_s = max(0, int(os.getenv("COVERAGE_BOOT_GRACE_SEC", "600")))
    low_yield_ratio = max(0.0, min(1.0, float(os.getenv("COVERAGE_LOW_YIELD_RATIO", "0.25"))))
    low_yield_backoff_s = max(3600, int(os.getenv("COVERAGE_LOW_YIELD_BACKOFF_SEC", "43200")))
    now = int(time.time())
    _lock_acquired = False
    if (time.time() - _APP_BOOT_TS) < boot_grace_s:
        LOGGER.info("Coverage maintenance: boot grace active, defer (%ss)", int(boot_grace_s - (time.time() - _APP_BOOT_TS)))
        return

    last_ts = 0
    low_yield_until_ts = 0
    try:
        with db_conn() as conn:
            cur = conn.cursor()
            ensure_ghost_state(cur)
            cur.execute("SELECT val FROM ghost_state WHERE key='last_coverage_retrain_ts'")
            row = cur.fetchone()
            last_ts = int(row[0]) if row and row[0] else 0
            cur.execute("SELECT val FROM ghost_state WHERE key='last_coverage_low_yield_until_ts'")
            row2 = cur.fetchone()
            low_yield_until_ts = int(row2[0]) if row2 and row2[0] else 0
    except Exception as e:
        LOGGER.warning("Coverage maintenance state read failed: %s", str(e)[:80])

    if low_yield_until_ts and now < low_yield_until_ts:
        LOGGER.info("Coverage maintenance: low-yield backoff active (%ss left)", low_yield_until_ts - now)
        return

    if last_ts and now - last_ts < cooldown_s:
        LOGGER.info("Coverage maintenance: cooldown active (%ss left)", cooldown_s - (now - last_ts))
        return

    try:
        from core.signal_engine import train_and_validate
        # LOADABLE, not proven. st["models"] counts only proven-tier models and
        # is 0, so this arm never short-circuited and the job retrained the
        # whole fleet every cycle -- shredding the sha the skill gate counts on.
        cov = _model_fleet_coverage()
        loaded = cov["loadable_models"]
        missing = _watchlist_missing_symbol_pairs()
        if loaded >= min_models and not missing:
            LOGGER.info("Coverage maintenance: loaded models %s >= floor %s, watchlist complete", loaded, min_models)
            return

        # Never fall back to the whole fleet. A blanket retrain is what reset
        # every model_sha256 and zeroed the proven-skill evidence count; only
        # symbols with no loadable model, or one near the 14-day serve expiry,
        # actually need one.
        syms = missing if missing else _models_needing_retrain()
        if not syms:
            LOGGER.info(
                "Coverage maintenance: %s loadable models, none missing or near "
                "expiry — leaving shas stable so skill evidence can accumulate",
                loaded,
            )
            return

        if not _RETRAIN_JOB_LOCK.acquire(blocking=False):
            LOGGER.info("Coverage maintenance: retrain lock busy, skip this run")
            return
        _lock_acquired = True
        _COVERAGE_RETRAIN_RUNNING = True
        # Write retrain timestamp BEFORE starting so cooldown works even if
        # the process crashes/restarts mid-retrain. Without this, every restart
        # triggers another retrain because the timestamp is never persisted.
        try:
            with db_conn() as conn:
                cur = conn.cursor()
                cur.execute(
                    "INSERT INTO ghost_state(key,val) VALUES('last_coverage_retrain_ts',%s) "
                    "ON CONFLICT(key) DO UPDATE SET val=EXCLUDED.val",
                    (str(int(time.time())),),
                )
        except Exception:
            pass
        LOGGER.warning(
            "Coverage maintenance: loaded=%s floor=%s missing=%s — retraining %s symbols",
            loaded, min_models, len(missing), len(syms)
        )
        _, acc_ratio, _ok = train_and_validate(syms)
        trained = int(round(acc_ratio * len(syms))) if syms else 0
        failed = len(syms) - trained
        try:
            purged = _auto_purge_bad_models()
            pv = _purge_v3_stale_or_weak()
            LOGGER.info("Coverage maintenance purge: legacy=%s v3=%s", purged, pv)
        except Exception as e:
            LOGGER.warning("Coverage maintenance purge failed: %s", str(e)[:80])
        _bump_cockpit_db_cache()
        LOGGER.info(
            "Coverage maintenance retrain complete: %s trained, %s failed (acc_ratio=%.3f)",
            trained, failed, float(acc_ratio or 0.0)
        )
        if float(acc_ratio or 0.0) < low_yield_ratio:
            try:
                with db_conn() as conn:
                    cur = conn.cursor()
                    cur.execute(
                        "INSERT INTO ghost_state(key,val) VALUES('last_coverage_low_yield_until_ts',%s) "
                        "ON CONFLICT(key) DO UPDATE SET val=EXCLUDED.val",
                        (str(int(time.time()) + low_yield_backoff_s),),
                    )
                LOGGER.warning(
                    "Coverage maintenance: low-yield retrain (acc_ratio=%.3f < %.3f), backoff %ss",
                    float(acc_ratio or 0.0), low_yield_ratio, low_yield_backoff_s
                )
            except Exception as e:
                LOGGER.warning("Coverage maintenance low-yield backoff write failed: %s", str(e)[:80])
    except Exception as e:
        LOGGER.warning("Coverage maintenance retrain failed: %s", str(e)[:120])
    finally:
        if _lock_acquired:
            try:
                _RETRAIN_JOB_LOCK.release()
            except Exception:
                pass
        _COVERAGE_RETRAIN_RUNNING = False
        if _lock_acquired:
            try:
                with db_conn() as conn:
                    cur = conn.cursor()
                    cur.execute(
                        "INSERT INTO ghost_state(key,val) VALUES('last_coverage_retrain_ts',%s) "
                        "ON CONFLICT(key) DO UPDATE SET val=EXCLUDED.val",
                        (str(int(time.time())),),
                    )
            except Exception:
                pass

def _leader_boot_maintenance() -> None:
    """Boot-time ledger/model cleanup, run only by the background-work leader.

    U25: this used to run in the lifespan before any leader check, so every
    replica (including a follower booting beside the old leader) deleted model
    and portfolio rows. It now runs when a process becomes leader (boot or
    takeover). Every step is idempotent and individually guarded.
    """
    # Purge weak / legacy-schema models on startup
    try:
        purged = _auto_purge_bad_models()
        if purged:
            LOGGER.info(f"Boot purge: removed {purged} legacy ghost_models below floor")
        pv = _purge_v3_stale_or_weak()
        if pv:
            LOGGER.info(f"Boot v3 purge: removed {pv} stale or sub-floor TP/SL models")
    except Exception as _bpe:
        LOGGER.warning("Boot purge failed: "+str(_bpe)[:60])

    # PR #26: auto-purge ghost/test rows from user_portfolio on every boot.
    # The /admin "Purge Ghost Portfolio" button (PR #23) was never run —
    # the ZZE2E* probe-ticker rows persisted. Self-healing: deletes rows
    # matching the ghost patterns on each startup so they can't pollute
    # the investor portfolio totals. Legit WOLF (and any deliberately-added
    # non-ghost symbol) is untouched.
    try:
        with db_conn() as _pc:
            _pcur = _pc.cursor()
            _pcur.execute("SELECT id, symbol FROM user_portfolio")
            _prows = _pcur.fetchall()
            _purged_ids = []
            for _rid, _sym in _prows:
                _up = str(_sym or "").strip().upper()
                if any(_up.startswith(p) or _up == p for p in _GHOST_PORTFOLIO_PATTERNS):
                    _pcur.execute("DELETE FROM user_portfolio WHERE id=%s", (int(_rid),))
                    _purged_ids.append(_rid)
            if _purged_ids:
                LOGGER.info("Boot portfolio purge: removed %s ghost rows %s",
                            len(_purged_ids), _purged_ids[:10])
    except Exception as _ppe:
        LOGGER.warning("Boot portfolio purge failed: " + str(_ppe)[:80])


@asynccontextmanager
async def lifespan(app: FastAPI):
    LOGGER.info("Ghost Protocol v2 starting...")
    if os.getenv("GHOST_TEST_MODE", "0").strip().lower() in ("1", "true", "yes", "on"):
        LOGGER.info("Ghost Protocol v2 test mode startup: skipping DB init and schedulers")
        yield
        return
    init_db()
    # Compact legacy training diagnostics before any public status endpoint can
    # parse them. The transaction advisory lock makes this safe across replicas.
    try:
        from core.signal_engine import compact_persisted_training_state

        _compaction = compact_persisted_training_state()
        LOGGER.info(
            "Training state compacted: details=%sB lineage=%sB",
            _compaction.get("last_train_details_bytes"),
            _compaction.get("model_lineage_bytes"),
        )
    except Exception as _tce:
        LOGGER.warning("Training state compaction failed: %s", str(_tce)[:120])
    # BG-4/ST-8: elect a single background-work leader across replicas. Railway
    # deploys can overlap (old instance draining while new boots) and scaling to
    # >1 replica would otherwise run the scheduler + intraday monitors in every
    # process. The leader holds a session-level advisory lock for its lifetime;
    # non-leaders serve HTTP only.
    from core.leader_lock import try_acquire_leader
    _is_leader = try_acquire_leader()
    try:
        from core.news_store import ensure_news_tables
        ensure_news_tables()
    except Exception as _nte:
        LOGGER.warning("News tables init failed: " + str(_nte)[:80])
    # U25: the boot model purges and the ghost-portfolio purge DELETE rows, so
    # they require explicit opt-in in _start_leader_runtime, never on a
    # booting follower that overlaps the old leader during a rolling deploy.

    # F31: the boot-time morning-card "self-heal" that lived here ran only when
    # THIS process won the leader lock at boot, so a rolling deploy (new
    # replica boots as follower, takes over later) skipped it. The card is now
    # a fixed ET wall-clock job (_morning_card_tick) registered in
    # _start_leader_runtime; its first tick after any leadership start is the
    # idempotent self-heal.

    import asyncio as _aio

    _leader_runtime_started = False

    _leader_watch_task = None

    async def _start_leader_runtime() -> None:
        nonlocal _leader_runtime_started, _leader_watch_task
        if _leader_runtime_started:
            return
        from core import scheduler
        from core.leader_lock import is_leader, watch_leadership
        from core.prediction import reconcile_outcomes
        from core.news import run_news_cycle
        # Per-tick guard: the scheduler starts no job while this process is not
        # the leader (lock session dropped and not yet re-acquired).
        scheduler.set_dispatch_gate(is_leader)
        import asyncio as _lr_aio

        _leader_watch_task = _lr_aio.get_running_loop().create_task(watch_leadership())
        if _leader_startup_cleanup_enabled():
            try:
                await _lr_aio.get_running_loop().run_in_executor(None, _leader_boot_maintenance)
            except Exception as _lbm:
                LOGGER.warning("Leader boot maintenance failed: %s", str(_lbm)[:120])
            # Ledger write moved off the boot path (was before any leader check):
            # only the elected leader expires active picks whose model is gone.
            try:
                expired_orphans = _expire_open_picks_without_v3_model()
                if expired_orphans:
                    LOGGER.info(
                        "Leader pick cleanup: expired %s active picks with no model",
                        expired_orphans,
                    )
            except Exception as _eoe:
                LOGGER.warning("Leader pick cleanup failed: %s", str(_eoe)[:120])
        # F31: fixed ET wall-clock schedule (core.morning_card_schedule), not
        # "24 h after boot". A short tick + the persisted send record make it
        # fire once per day in the window, and the first tick ~30 s after this
        # process becomes leader (boot OR takeover) is the self-heal.
        scheduler.register(
            "morning_card", _morning_card_tick, interval_s=300,
            timeout_s=600, initial_delay_s=30,
        )
        # Market-hours scan loop (roadmap #3a): tick at the market interval; the job
        # self-gates to SCAN_INTERVAL_MARKET_MIN / SCAN_INTERVAL_OFFHOURS_MIN.
        try:
            _scan_tick = max(300, int(os.getenv("SCAN_INTERVAL_MARKET_MIN", "30")) * 60)
        except Exception:
            _scan_tick = 1800
        scheduler.register(
            "market_scan", _market_scan_job, interval_s=_scan_tick,
            timeout_s=600, initial_delay_s=300,
        )
        from core.daily_model_issuance import run_daily_model_issuance

        def _daily_model_issuance_job():
            result = run_daily_model_issuance()
            if result.get("ok") is not True:
                raise RuntimeError(f"daily model issuance failed: {result}")

        scheduler.register(
            "daily_model_issuance", _daily_model_issuance_job,
            interval_s=300, timeout_s=600, initial_delay_s=60,
        )
        # Watchdog: real-time hit alerts every 5 minutes
        from core.watchdog import run_watchdog as _scheduled_watchdog
        scheduler.register("watchdog", _scheduled_watchdog, interval_s=300)
        # Weekly summary: every Friday at 4 PM CT = 22:00 UTC = 79200s from midnight
        # Approximated as 7-day interval - fires on first Friday after deploy
        scheduler.register("weekly_summary", _weekly_summary_job, interval_s=3600)
        # Daily summary (roadmap #3b): hourly tick, fires once/day at DAILY_SUMMARY_HOUR.
        scheduler.register("daily_summary", _daily_summary_job, interval_s=3600)
        from core.squeeze_outcomes import run_squeeze_eod_job as _squeeze_eod_job

        scheduler.register("squeeze_eod", _squeeze_eod_job, interval_s=3600)
        # Forward clock on options evidence: one point-in-time chain snapshot per
        # symbol per trading day (self-gates to the 13:00-15:00 CT window and
        # once/day inside the job). Historical options data is paywalled — this
        # accrues the honest history a future options-feature test needs.
        from core.options_snapshots import run_options_snapshot_job as _options_snap_job

        def _options_snapshots_job():
            try:
                _options_snap_job()
            except Exception as _e:
                LOGGER.warning("options snapshot job failed: %s", str(_e)[:80])
                raise

        scheduler.register("options_snapshots", _options_snapshots_job, interval_s=3600)
        # PR #84: Super Ghost Truth Ledger — resolve logged predictions vs realized
        # price at 1/5/20-day horizons so accuracy + if-followed stats accrue.
        from core.super_ghost_ledger import run_resolver_job as _super_ghost_resolver

        def _super_ghost_ledger_job():
            try:
                _super_ghost_resolver()
            except Exception as _e:
                LOGGER.warning("super ghost ledger job failed: %s", str(_e)[:80])
                raise

        # Hourly job with ten ledger/learning passes: 120 s default was too tight
        # (timeout #1..#13 on 2026-09-23/24); the work finished anyway, but late
        # and logged as an ERROR every hour.
        scheduler.register("super_ghost_ledger", _super_ghost_ledger_job, interval_s=3600, timeout_s=600)
        scheduler.register("reconcile", reconcile_outcomes, interval_s=900)
        # Public Hunter reads are snapshot-only. This single-flight scheduler is the
        # sole producer, using batched bars and cached optional evidence so a page
        # view can never exhaust shared market-data provider limits.
        from core.squeeze_hunter import refresh_hunter_snapshot as _hunter_refresh

        def _hunter_snapshot_job():
            result = _hunter_refresh(limit=20)
            if not isinstance(result, dict) or not result.get("ok", False):
                raise RuntimeError(f"squeeze hunter snapshot failed: {result}")
            return result

        scheduler.register(
            "squeeze_hunter_snapshot",
            _hunter_snapshot_job,
            interval_s=900,
            timeout_s=300,
            initial_delay_s=5,
        )
        # Squeeze Hunter resolver: resolve Hunter evaluations vs realized 1/5/14-day
        # returns so the audit trail accrues outcomes (the raw evidence for a future
        # Wilson/Brier calibration step). Writes only ghost_squeeze_hunter_* tables.
        from core.squeeze_hunter_ledger import resolve_hunter_predictions as _hunter_resolver

        def _hunter_resolver_job():
            result = _hunter_resolver(limit=200)
            if not isinstance(result, dict) or not result.get("ok", False):
                raise RuntimeError(f"squeeze hunter resolver failed: {result}")
            return result

        scheduler.register("squeeze_hunter_resolver", _hunter_resolver_job, interval_s=3600)
        # Squeeze Hunter issuance: preregistered sampler writes ONE evaluation per
        # symbol per session date (idempotent). This is the only path that persists
        # Hunter evaluations — public GET traffic stays read-only. Runs every 15 min
        # so the frozen 15:05-16:00 CT sampling window is never missed by an hourly
        # tick landing outside it.
        from core.squeeze_hunter_ledger import issue_hunter_samples as _hunter_issue

        def _hunter_issue_job():
            result = _hunter_issue()
            if not isinstance(result, dict) or not result.get("ok", False):
                raise RuntimeError(f"squeeze hunter issuance failed: {result}")
            return result

        scheduler.register("squeeze_hunter_issue", _hunter_issue_job, interval_s=900)
        # One-off YMM earnings scenario: immutable snapshots at preregistered event
        # phases plus a five-session outcome resolver. Both are shadow-only.
        from core.bull_run_ledger import (
            resolve_scenario as _bull_run_resolver,
            run_snapshot_job as _bull_run_snapshot,
        )

        def _bull_run_snapshot_job():
            result = _bull_run_snapshot()
            if not isinstance(result, dict) or not result.get("ok", False):
                raise RuntimeError(f"bull-run snapshot failed: {result}")
            return result

        def _bull_run_resolver_job():
            result = _bull_run_resolver()
            if not isinstance(result, dict) or not result.get("ok", False):
                raise RuntimeError(f"bull-run resolver failed: {result}")
            return result

        # U31: the scenario's phases ended 2026-08-19 and its outcome window
        # 2026-08-25, so the jobs are retired by default. The cron-gated
        # /api/bull-run/checklist/{snapshot/run,resolve} endpoints still work;
        # BULL_RUN_JOBS_ENABLED=1 re-schedules them.
        if os.getenv("BULL_RUN_JOBS_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on"):
            scheduler.register("bull_run_snapshot", _bull_run_snapshot_job, interval_s=900)
            scheduler.register("bull_run_resolver", _bull_run_resolver_job, interval_s=3600)
        # Checklist-confidence calibration loop. Snapshots are frozen synchronously
        # inside the prediction transaction (no delayed reconstruction), so only the
        # outcome resolver runs on a schedule: it copies resolved TP/SL outcomes
        # back onto the immutable snapshots so the completeness->win-rate table
        # accrues samples prospectively.
        from core.checklist_ledger import resolve_open_snapshots as _checklist_resolver

        def _checklist_resolver_job():
            result = _checklist_resolver()
            if not isinstance(result, dict) or not result.get("ok", False):
                raise RuntimeError(f"checklist resolver failed: {result}")
            return result

        scheduler.register("checklist_resolver", _checklist_resolver_job, interval_s=1800)
        # Shadow-lane twin of the checklist resolver: copies resolved shadow-pick
        # outcomes (ghost_shadow_outcomes) onto their frozen checklist snapshots.
        # This is the lane that keeps accruing calibration samples while the
        # official engine is paused — the daily virtual picks are its game play.
        from core.checklist_ledger import resolve_open_shadow_snapshots as _shadow_checklist_resolver

        def _shadow_checklist_resolver_job():
            result = _shadow_checklist_resolver()
            if not isinstance(result, dict) or not result.get("ok", False):
                raise RuntimeError(f"shadow checklist resolver failed: {result}")
            return result

        scheduler.register("checklist_shadow_resolver", _shadow_checklist_resolver_job, interval_s=1800)

        # Retrospective checklist screen. The prospective calibration cohorts
        # only started filling on 2026-09-04 (PR #180 unblocked snapshot
        # writes), so the "does the checklist separate winners from losers"
        # question is otherwise weeks away. This replays the checklist against
        # already-resolved shadow rows using point-in-time evidence and caches
        # the result for the context payload. Screening only, writes nothing to
        # the checklist ledger, and never touches a gate.
        #
        # initial_delay_s is explicit on purpose: register() otherwise defers by
        # a full interval, which is exactly how weekly_retrain went years
        # without firing (PR #178). Daily refresh, first pass shortly after boot.
        def _checklist_screen_job():
            from core.checklist_backfill_screen import refresh_screen
            refresh_screen()

        scheduler.register(
            "checklist_backfill_screen", _checklist_screen_job,
            interval_s=86400, timeout_s=1800, initial_delay_s=300,
        )

        # Market-wide discovery alerts. The external screener has been pulling
        # movers hourly into an advisory ledger the whole time, but that lane
        # never surfaced anything -- which is why GPRO ran ~183% in five days
        # (merger announced 2026-09-01) without Ghost mentioning it. It is not
        # in config/symbols.py, and that 107-symbol list is the entire universe
        # Ghost scans. Read-only consumer: it cannot create a candidate, and
        # external_screener_ingest keeps its "never sends alerts" invariant
        # because the alerting lives in the consumer, not the ingest path.
        # Explicit initial_delay_s for the PR #178 reason.
        def _discovery_alerts_job():
            from core.discovery_alerts import log_discovery_alerts
            log_discovery_alerts()

        scheduler.register(
            "discovery_alerts", _discovery_alerts_job,
            interval_s=1800, timeout_s=120, initial_delay_s=420,
        )
        # Shadow evidence scoring: turns ACCEPTED agent-workflow research
        # (core.agent_workflow) into a deterministic five-dimension quality score
        # (core.evidence_scoring) and persists it to a shadow-only feature ledger
        # (core.shadow_evidence_ledger). Read-only against the fire path -- this
        # job never touches predictions, gates, or the wallet, and a score is
        # written once and never overwritten.
        from core.shadow_evidence_ledger import score_pending_evidence as _score_pending_evidence

        def _shadow_evidence_scoring_job():
            result = _score_pending_evidence()
            if not isinstance(result, dict) or not result.get("ok", False):
                raise RuntimeError(f"shadow evidence scoring failed: {result}")
            return result

        scheduler.register("shadow_evidence_scoring", _shadow_evidence_scoring_job, interval_s=600)
        # T19: Auto-refresh portfolio stock prices every 15 min
        from core.portfolio_routes import auto_refresh_portfolio_prices
        scheduler.register("portfolio_price_refresh", auto_refresh_portfolio_prices, interval_s=900)
        from core.risk_discipline import run_risk_discipline_cycle

        def _risk_discipline_job():
            try:
                run_risk_discipline_cycle(notify=True)
            except Exception as _e:
                LOGGER.warning("risk discipline job failed: %s", str(_e)[:80])
                raise

        scheduler.register("risk_discipline", _risk_discipline_job, interval_s=300)
        scheduler.register("news", run_news_cycle, interval_s=1800)
        # PR #134: structured news-event ingestion (Alpaca+Finnhub → typed events)
        # and the defensive tripwire (dark until NEWS_DEFENSE_ENABLED=1).
        from core.news_ingest import run_news_ingest_cycle as _news_ingest_cycle
        from core.news_defense import run_defense_check as _news_defense_check

        def _news_ingest_job():
            try:
                _news_ingest_cycle()
            except Exception as _e:
                LOGGER.warning("news ingest job failed: %s", str(_e)[:100])
                raise

        def _news_defense_job():
            try:
                _news_defense_check()
            except Exception as _e:
                LOGGER.warning("news defense job failed: %s", str(_e)[:100])
                raise

        scheduler.register("news_event_ingest", _news_ingest_job, interval_s=900)
        scheduler.register("news_defense", _news_defense_job, interval_s=300)
        # PR #138: paper wallet — fake-money mirror of Ghost's signals (gated +
        # shadow books) so fill-level evidence accrues with zero real risk.
        from core.paper_wallet import run_wallet_cycle as _paper_wallet_cycle

        def _paper_wallet_job():
            try:
                _paper_wallet_cycle()
            except Exception as _e:
                LOGGER.warning("paper wallet job failed: %s", str(_e)[:100])
                raise

        scheduler.register("paper_wallet", _paper_wallet_job, interval_s=300)
        # Shadow scoring: resolve every silenced model eval as a virtual pick so
        # per-symbol live hit rates accrue without firing (core.shadow_outcomes).
        from core.shadow_outcomes import run_shadow_cycle as _shadow_cycle

        def _shadow_outcomes_job():
            try:
                _shadow_cycle()
            except Exception as _e:
                LOGGER.warning("shadow outcomes job failed: %s", str(_e)[:80])
                raise

        scheduler.register("shadow_outcomes", _shadow_outcomes_job, interval_s=3600)
        # PR #153: Watcher notebook — append-only observability snapshots.
        # This writes only ghost_watcher_snapshots and never influences decisions.
        from core.watcher import snapshot_watcher as _watcher_snapshot

        def _watcher_job():
            try:
                _watcher_snapshot(days=30)
            except Exception as _e:
                LOGGER.warning("watcher snapshot job failed: %s", str(_e)[:100])
                raise

        scheduler.register("watcher", _watcher_job, interval_s=900)
        # Research platform: isolated scoring and resolution (Phase 5-7).
        # Writes only ghost_research_* tables. Never touches live models or picks.
        from core.research_runner import run_research_cycle as _research_cycle

        def _research_runner_job():
            try:
                _research_cycle()
            except Exception as _e:
                LOGGER.warning("research runner job failed: %s", str(_e)[:80])
                raise

        scheduler.register("research_runner", _research_runner_job, interval_s=3600)
        # Research outbox processor: evaluates forward proof and triggers activation.
        from core.research_ledger import get_outbox_pending, mark_outbox_processed, mark_outbox_failed

        def _research_outbox_job():
            try:
                pending = get_outbox_pending(limit=20)
                for row in pending:
                    try:
                        # Look up the prediction to get its artifact and symbol
                        from core.db import db_conn
                        with db_conn() as _conn:
                            _c = _conn.cursor()
                            _c.execute(
                                "SELECT artifact_sha, symbol, direction, contract_id"
                                " FROM ghost_research_predictions WHERE id = %s",
                                (row["prediction_id"],),
                            )
                            pred_row = _c.fetchone()
                        if not pred_row:
                            mark_outbox_processed(row["id"])
                            continue
                        pred_artifact_sha = pred_row[0]
                        pred_symbol = pred_row[1]
                        pred_direction = pred_row[2]

                        # Find the forward registration for this artifact
                        from core.research_forward import update_forward_proof_status, get_active_registrations
                        from core.research_activation import activate_artifact, auto_activation_enabled
                        registrations = get_active_registrations(status="COLLECTING")
                        for reg in registrations:
                            if reg.get("artifact_sha") != pred_artifact_sha:
                                continue
                            proof = update_forward_proof_status(reg["registration_id"])
                            if proof.get("status") == "PROVEN" and auto_activation_enabled():
                                activate_artifact(
                                    symbol=pred_symbol,
                                    direction=pred_direction,
                                    artifact_sha=pred_artifact_sha,
                                    registration_id=reg["registration_id"],
                                )
                        mark_outbox_processed(row["id"])
                    except Exception as _oe:
                        mark_outbox_failed(row["id"], str(_oe)[:200])
            except Exception as _e:
                LOGGER.warning("research outbox job failed: %s", str(_e)[:80])
                raise

        scheduler.register("research_outbox", _research_outbox_job, interval_s=60)

        def _agent_workflow_maintenance_job():
            try:
                from core.agent_workflow import maintain_workflow
                result = maintain_workflow()
                if result.get("expired") or result.get("requeued") or result.get("dead_letter"):
                    LOGGER.info(
                        "agent workflow maintenance expired=%s requeued=%s dead_letter=%s",
                        result.get("expired", 0), result.get("requeued", 0),
                        result.get("dead_letter", 0),
                    )
            except Exception as _e:
                LOGGER.warning("agent workflow maintenance failed: %s", str(_e)[:80])
                raise

        scheduler.register(
            "agent_workflow_maintenance",
            _agent_workflow_maintenance_job,
            interval_s=60,
        )
        # Activation lease maintenance remains enabled even when new automatic
        # activations are disabled, so an existing lease can still expire safely.
        def _research_activation_lease_job():
            try:
                from core.research_activation import review_active_leases
                result = review_active_leases()
                if result.get("failed"):
                    raise RuntimeError(
                        f"{result['failed']} activation lease review(s) failed"
                    )
            except Exception as _e:
                LOGGER.warning("research activation lease job failed: %s", str(_e)[:80])
                raise

        scheduler.register(
            "research_activation_lease",
            _research_activation_lease_job,
            interval_s=300,
        )
        # Research resolver: resolves pending research predictions using the
        # same TP/SL resolver as production. Writes only ghost_research_* tables.
        from core.research_ledger import get_pending_predictions
        from core.research_resolvers import resolve_pending_tp_sl_prediction

        def _research_resolver_job():
            try:
                pending = get_pending_predictions(limit=50)
                if not pending:
                    return
                for pred in pending:
                    try:
                        from core.research_ledger import resolve_research_prediction
                        from core.signal_engine import _fetch_ohlcv
                        context = pred.get("context") or {}
                        asset_type = str(context.get("asset_type") or "stock")
                        daily_bars = _fetch_ohlcv(
                            pred["symbol"], asset_type, period="1y", interval="1d",
                        )
                        result = resolve_pending_tp_sl_prediction(
                            pred,
                            daily_bars=daily_bars,
                        )
                        if result:
                            resolve_research_prediction(
                                prediction_id=pred["id"],
                                resolver_id="tp_sl_bar_path/v1",
                                resolver_version="1.0.0",
                                outcome=result.outcome,
                                observed_value=result.observed_value,
                                resolved_ts=result.resolved_ts,
                                evidence_available_ts=result.available_ts,
                                evidence_payload=result.evidence,
                                reason=result.reason,
                            )
                    except Exception as _re:
                        LOGGER.debug("research resolver skip for pred %s: %s", pred["id"], str(_re)[:80])
            except Exception as _e:
                LOGGER.warning("research resolver job failed: %s", str(_e)[:80])
                raise

        scheduler.register("research_resolver", _research_resolver_job, interval_s=900)
        # Daily report notebook — append-only observability snapshots answering
        # "what is Ghost doing and why?" Writes only ghost_daily_report_logs.
        from core.daily_report import snapshot_daily_report as _daily_report_snapshot

        def _daily_report_job():
            try:
                _daily_report_snapshot()
            except Exception as _e:
                LOGGER.warning("daily report snapshot job failed: %s", str(_e)[:100])
                raise

        scheduler.register("daily_report", _daily_report_job, interval_s=900)
        # Explosion-event benchmark — resumable detection-recall measurement over
        # completed daily bars. Self-gates by NYSE session and DB run claim, so it
        # is safe to poll hourly; it never blocks a pick or loosens a trade gate.
        from core.explosion_benchmark import run_daily_benchmark_job as _run_benchmark

        def _explosion_benchmark_job():
            try:
                _run_benchmark()
            except Exception as _e:
                LOGGER.warning("explosion benchmark job failed: %s", str(_e)[:120])
                raise

        scheduler.register(
            "explosion_benchmark",
            _explosion_benchmark_job,
            interval_s=3600,
            timeout_s=600,
        )

        # Advisory external context — leader-only because this scheduler exists only
        # after the cross-replica leader gate. HTTP handlers read persisted snapshots.
        def _external_screener_job():
            try:
                from core.external_screener_ingest import run_external_screener_cycle
                result = run_external_screener_cycle()
                # Per-screen, not just the total. The cycle already computes a
                # full status per screen and used to discard it into two
                # numbers, which meant nothing in production could distinguish
                # "day_losers was fetched and returned rows" from "day_losers
                # was never requested" -- the exact configured-versus-fetched
                # ambiguity PR #185 was written to close. Rows that arrive
                # stale (a screen polled while the market has been shut for
                # hours) land validation_valid=FALSE and never reach the alert
                # list, so invalid is reported beside inserted rather than
                # left to look like a quiet tape.
                LOGGER.info(
                    "external screener status=%s inserted=%s | %s",
                    result.get("status"), result.get("inserted", 0),
                    " ".join(
                        "{}={}/{} in={} bad={}".format(
                            screen, state.get("rows", 0), state.get("received", 0),
                            state.get("inserted", 0), state.get("invalid", 0),
                        )
                        if state.get("status") == "available"
                        else "{}=UNAVAILABLE({})".format(
                            screen, state.get("reason", "unknown"))
                        for screen, state in (result.get("screens") or {}).items()
                    ) or "no screens configured",
                )
                # Enrich only after the immutable discoveries have been persisted.
                # This batch-only lane remains separate from candidates and alerts.
                from core.external_radar import run_external_radar_cycle
                radar = run_external_radar_cycle()
                LOGGER.info(
                    "external radar status=%s observed=%s/%s",
                    radar.get("status"), radar.get("observed_count", 0),
                    radar.get("selected_count", 0),
                )
                # Agent workflow availability must never fail the market-data lane.
                try:
                    from core.agent_workflow import enqueue_external_radar_tasks
                    queued = enqueue_external_radar_tasks(radar)
                    LOGGER.info(
                        "agent mover triage attempted=%s created=%s reused=%s",
                        queued.get("attempted", 0), queued.get("created", 0),
                        queued.get("reused", 0),
                    )
                    if queued.get("errors"):
                        LOGGER.warning(
                            "agent mover triage errors=%s first=%s",
                            len(queued["errors"]), str(queued["errors"][0])[:120],
                        )
                except Exception as _agent_e:
                    LOGGER.warning("agent mover triage unavailable: %s", str(_agent_e)[:120])
            except Exception as _e:
                LOGGER.warning("external screener job failed: %s", str(_e)[:120])
                raise

        scheduler.register(
            "external_screener",
            _external_screener_job,
            interval_s=max(300, int(os.getenv("EXTERNAL_SCREENER_INTERVAL", "900"))),
            timeout_s=120,
        )

        # Full-market discovery. The Yahoo screens above see ~100 symbols per
        # cycle out of ~11,000 US tickers and carry no day_losers screen at
        # all; this pulls every ticker's close-to-close move from one Polygon
        # grouped-daily call. Same advisory ledger, same invariants -- it
        # cannot create a candidate or enter the modelled universe.
        def _market_wide_snapshot_job():
            try:
                from core.market_wide_snapshot import run_market_wide_cycle
                result = run_market_wide_cycle()
                LOGGER.info(
                    "market-wide scan status=%s day=%s scanned=%s stored=%s",
                    result.get("status"), result.get("latest_day"),
                    result.get("scanned", 0), result.get("inserted", 0),
                )
            except Exception as _e:
                LOGGER.warning("market-wide snapshot job failed: %s", str(_e)[:120])
                raise

        # One-shot read-only stop-geometry sweep. V3_STOP_VOL_MULT=1.8 is the
        # binding constraint on the entire engine -- every lane of the live
        # retrain fails, most with NEGATIVE walk-forward edge, so every model is
        # stamped tier="research" and hard-blocked. The two sweep scripts answer
        # which multiplier restores edge, and they can only run here: the OHLCV
        # chain needs the provider keys and egress that exist on this box alone.
        # Runs once ever (ghost_state marker), in a CHILD process so its
        # V3_STOP_VOL_MULT writes cannot touch the live engine, and under the
        # retrain lock so the two never compete for CPU.
        def _geometry_sweep_job():
            try:
                from core.geometry_sweep_job import run_geometry_sweep_once
                result = run_geometry_sweep_once()
                if result.get("status") not in ("already_run", "disabled"):
                    LOGGER.info("geometry sweep status=%s ok=%s",
                                result.get("status", "ran"), result.get("ok"))
            except Exception as _e:
                LOGGER.warning("geometry sweep job failed: %s", str(_e)[:160])
                raise

        scheduler.register(
            "geometry_sweep",
            _geometry_sweep_job,
            interval_s=1800,
            # Longer than the sweep's own subprocess timeout, so the scheduler
            # never kills it half-way and leaves no marker.
            timeout_s=max(600, int(os.getenv("GEOMETRY_SWEEP_TIMEOUT_S", "3600"))) + 600,
            # register() defers a full interval without this -- the PR #178 trap.
            initial_delay_s=180,
        )

        scheduler.register(
            "market_wide_snapshot",
            _market_wide_snapshot_job,
            interval_s=max(3600, int(os.getenv("MARKET_WIDE_INTERVAL_S", "21600"))),
            timeout_s=300,
            # register() defers a task by a full interval when this is omitted,
            # which is how weekly_retrain went a year without firing (PR #178).
            initial_delay_s=600,
        )

        # edge readiness probe: what the CURRENT data keys can actually see, per
        # capability and per strategy, BEFORE the operator buys any feed. Read-
        # only, one bounded request per capability (Polygon paced so Ghost's own
        # pricing is not rate-limited), results written to the log as
        # EDGE_PROBE_SUMMARY lines. edge/ is the independent build and imports
        # nothing from Ghost's engine; this is its only hook.
        def _edge_scan_selftest():
            """Once per deployed commit, outside the probe's quiet hours: run the premarket scan
            against live data and log what it can see (IEX vs 15-min-delayed SIP), so a scanner
            change is proven on the day it ships instead of at the next morning's card."""
            try:
                import time as _time
                from core.db import db_conn as _sdb
                from edge import premarket as _epm
                from edge.probe import QUIET_END as _QE, QUIET_START as _QS
                from edge.store_pg import PostgresStore as _SStore
                sha = (os.getenv("RAILWAY_GIT_COMMIT_SHA") or "")[:7]
                now = int(_time.time())
                from datetime import datetime as _sdt
                from edge.contracts import ET as _SET
                t = _sdt.fromtimestamp(now, tz=_SET)
                if not sha or (t.weekday() < 5 and _QS <= (t.hour, t.minute) < _QE):
                    return
                st = _SStore(_sdb)
                if (st.get("edge_probe", "scan_selftest") or {}).get("sha") == sha:
                    return
                p = _epm.probe()
                LOGGER.warning("EDGE_SCAN_SELFTEST %s %s rows=%s %s", sha, p.status, p.rows, (p.note or "")[:900])
                st.put("edge_probe", "scan_selftest", {"sha": sha, "at": now, "status": p.status,
                                                       "rows": p.rows, "note": p.note})
            except Exception as exc:  # noqa: BLE001 - a self-test never breaks the probe job
                from shared.redaction import redact_exc as _rx
                LOGGER.warning("EDGE_SCAN_SELFTEST failed: %s", _rx(exc, 200))

        def _edge_probe_job():
            if os.getenv("EDGE_PROBE_ENABLED", "1").strip().lower() not in {"1", "true", "yes", "on"}:
                return
            try:
                import json as _json
                import time as _time
                from edge.probe import due as _edge_probe_due, run as _edge_probe_run, summary_lines as _edge_lines
                import requests as _rq
                try:
                    from core.db import db_conn as _pdb
                    from edge.store_pg import PostgresStore as _PStore
                    _last = (_PStore(_pdb).get("edge_probe", "latest") or {}).get("checked_at")
                except Exception:  # noqa: BLE001 - no record yet: run
                    _last = None
                if not _edge_probe_due(int(_time.time()), _last):
                    _edge_scan_selftest()
                    return
                rep = _edge_probe_run(http=_rq)
                for ln in _edge_lines(rep):
                    LOGGER.warning("EDGE_PROBE_SUMMARY %s", ln)
                for cap, row in sorted(rep["capabilities"].items()):
                    LOGGER.warning("EDGE_PROBE_CAP %s %s via %s http=%s rows=%s %s", cap,
                                   row["status"], row["provider"], row.get("http_status"),
                                   row.get("rows"), (row.get("note") or "")[:600])
                LOGGER.info("EDGE_PROBE %s", _json.dumps(rep, separators=(",", ":"), default=str)[:20000])
                try:
                    from core.db import db_conn
                    from edge.store_pg import PostgresStore as _EdgeStore
                    _st = _EdgeStore(db_conn)
                    _st.ensure()
                    _st.put("edge_probe", "latest", {k: v for k, v in rep.items() if k != "probes"})
                    # Market calendar (holidays + early closes) from Alpaca, refreshed daily.
                    import time as _time
                    from datetime import datetime as _dt
                    from zoneinfo import ZoneInfo as _Z
                    from edge import calendar as _cal
                    _c = _cal.refresh(_rq, _st, today=_dt.now(_Z("America/New_York")).date(),
                                      now=int(_time.time()))
                    LOGGER.warning("EDGE_CALENDAR %s", _json.dumps(_c, default=str)[:600])
                except Exception as _pe:
                    LOGGER.warning("edge probe store failed: %s", str(_pe)[:120])
            except Exception as _e:
                LOGGER.warning("edge probe job failed: %s", str(_e)[:160])
                raise

        scheduler.register(
            "edge_readiness_probe",
            _edge_probe_job,
            # Checked every 30 min; edge.probe.due() runs it once per ET day and
            # never during the session, whatever time Ghost was (re)deployed.
            interval_s=1800,
            timeout_s=300,
            initial_delay_s=240,
        )

        # edge shadow pipeline: forecasts every market day WITHOUT trading.
        # 09:05-09:28 ET it records a card (forecasts + abstentions, before the
        # open); 16:20-20:00 ET it grades them from minute bars and runs the
        # miss review. Outside those windows a tick does nothing. Its own
        # experiment (gap_and_go_auto@v1), its own table (edge_rows); it never
        # touches Ghost's picks, gates or the operator's scoreboard.
        _edge_store_ready = {"done": False}

        def _edge_shadow_job():
            if os.getenv("EDGE_SHADOW_ENABLED", "1").strip().lower() not in {"1", "true", "yes", "on"}:
                return
            try:
                import json as _json
                import time as _time
                from core.db import db_conn
                from edge.ledger import Ledger as _EdgeLedger
                from edge.pipeline import noteworthy as _edge_noteworthy, run as _edge_run
                from edge.providers.base import default_get as _edge_get
                from edge.store_pg import PostgresStore as _EdgeStore
                store = _EdgeStore(db_conn)
                if not _edge_store_ready["done"]:
                    store.ensure()
                    _edge_store_ready["done"] = True
                import requests as _requests
                paper_on = os.getenv("EDGE_PAPER_ENABLED", "1").strip().lower() in {"1", "true", "yes", "on"}
                tg_on = os.getenv("EDGE_TELEGRAM_ENABLED", "1").strip().lower() in {"1", "true", "yes", "on"}
                import socket as _socket
                _owner = f"{os.getenv('RAILWAY_DEPLOYMENT_ID') or _socket.gethostname()}:{os.getpid()}"
                if not store.claim("edge_shadow", owner=_owner, ttl_s=280):
                    LOGGER.warning("EDGE_SHADOW skipped: another Ghost container holds the tick lease")
                    return
                try:
                    out = _edge_run(_edge_get(), _EdgeLedger(store), now=int(_time.time()),
                                    http=_requests if paper_on else None,
                                    notifier=_requests if tg_on else None,
                                    clock=_time.time)   # re-read at issuance, after the slow fetches
                finally:
                    store.release("edge_shadow", owner=_owner)
                if _edge_noteworthy(out):
                    # Errors first, so a long evening report can never push them off the line.
                    _errs = {k: v for k, v in out.items() if isinstance(v, dict) and v.get("status") == "error"}
                    if _errs:
                        LOGGER.warning("EDGE_SHADOW_ERRORS %s", _json.dumps(_errs, default=str)[:4000])
                    LOGGER.warning("EDGE_SHADOW %s", _json.dumps(out, default=str)[:12000])
                    # The scheduled agents read these from Railway logs (once per stage per day).
                    from edge.readout import views_to_log as _edge_views_to_log
                    for _n, _d, _j in _edge_views_to_log(store, out, now=int(_time.time())):
                        LOGGER.warning("EDGE_VIEW %s %s %s", _n, _d, _j)
            except Exception as _e:
                LOGGER.warning("edge shadow job failed: %s", str(_e)[:200])
                raise

        scheduler.register(
            "edge_shadow",
            _edge_shadow_job,
            interval_s=300,
            timeout_s=240,
            initial_delay_s=60,
            # On the clock (:x0:05, :x5:05): the 09:45 ET radar window's first tick is 09:45:05,
            # not up to 5 min later depending on when the container started (2026-10-09: 09:49:20).
            align_s=300,
            offset_s=5,
        )

        # Every minute, cancel an unfilled PAPER entry the minute its entry window ends. The
        # 5-minute shadow tick let an order fill ~5 min after its window (WHLR, 2026-09-23).
        def _edge_paper_guard_job():
            if os.getenv("EDGE_PAPER_ENABLED", "1").strip().lower() not in {"1", "true", "yes", "on"}:
                return
            try:
                import json as _json
                import time as _time
                import requests as _requests
                from core.db import db_conn
                from edge.ledger import Ledger as _EdgeLedger
                from edge.pipeline import paper_guard as _edge_paper_guard
                from edge.store_pg import PostgresStore as _EdgeStore
                out = _edge_paper_guard(_requests, _EdgeLedger(_EdgeStore(db_conn)), now=int(_time.time()))
                if out.get("canceled") or out.get("errors") or out.get("unprotected") or out.get("protected"):
                    LOGGER.warning("EDGE_PAPER_GUARD %s", _json.dumps(out, default=str)[:1000])
            except Exception as _e:
                LOGGER.warning("edge paper guard failed: %s", str(_e)[:200])
                raise

        scheduler.register(
            "edge_paper_guard",
            _edge_paper_guard_job,
            interval_s=30,          # WHLR filled 38 s after its window; a 60 s guard could still miss that
            timeout_s=25,
            initial_delay_s=90,
        )

        # edge backtest: the FROZEN Gap-and-Go rule on the last N past sessions,
        # point-in-time at 09:10 ET, with the same resolver and baseline as the
        # live shadow. Research evidence, never the forward ledger. Runs ONCE
        # per BACKTEST_VERSION (stored marker), only overnight (20:00-05:00 ET)
        # so its paced Polygon calls cannot crowd Ghost's daytime use of the key.
        def _edge_backtest_job():
            if os.getenv("EDGE_BACKTEST_ENABLED", "1").strip().lower() not in {"1", "true", "yes", "on"}:
                return
            try:
                import json as _json
                import time as _time
                from datetime import datetime as _dt
                from zoneinfo import ZoneInfo as _Z
                from core.db import db_conn
                from edge import backtest as _bt
                from edge.pipeline import previous_trading_day as _prev_td
                from edge.providers.base import default_get as _edge_get
                from edge.store_pg import PostgresStore as _EdgeStore
                now_et = _dt.now(_Z("America/New_York"))
                if 5 <= now_et.hour < 20:
                    return
                store = _EdgeStore(db_conn)
                store.ensure()
                days = max(5, min(250, int(os.getenv("EDGE_BACKTEST_DAYS", "60"))))
                end = _prev_td(now_et.date() if now_et.hour >= 20 else now_et.date())
                if not store.get("edge_backtest", _bt.BACKTEST_VERSION):
                    out = _bt.run(_edge_get(), store, end_day=end, days=days)
                    LOGGER.warning("EDGE_BACKTEST %s", _json.dumps(out, default=str)[:6000])
                    return
                # One job per tick: the post-split hypothesis runs on the next tick after the
                # main backtest is stored, once per version.
                from edge import backtest_postsplit as _ps
                if not store.get("edge_backtest_postsplit", _ps.VERSION):
                    out = _ps.run(_edge_get(), store, end_day=end, days=days)
                    LOGGER.warning("EDGE_BACKTEST_POSTSPLIT %s", _json.dumps(out, default=str)[:6000])
                    return
                # Then the two preregistered 2026-10-03 hypotheses, run side by side (operator: "run
                # both, then see what works"): second_day_open@v1 and edgar_8k_breakout@v1. Both are
                # resumable multi-tick replays, once per version; while both are pending they take
                # alternate ticks, so neither waits for the other to finish.
                from edge import backtest_edgar8k as _e8k
                from edge import backtest_second_day as _sd
                sd_due = not store.get(_sd.TABLE, _sd.VERSION)
                e8_due = not store.get(_e8k.TABLE, _e8k.VERSION)
                if sd_due and (not e8_due or int(_time.time() // 1800) % 2 == 0):
                    budget = float(os.getenv("EDGE_BT2_BUDGET_S", "2700"))
                    out = _sd.run(_edge_get(), store, end_day=_sd.WINDOW_END, budget_s=budget)
                    LOGGER.warning("EDGE_BACKTEST_SECOND_DAY %s", _json.dumps(out, default=str)[:6000])
                elif e8_due:
                    out = _e8k.run(_edge_get(), store, end_day=_e8k.END_DAY)
                    LOGGER.warning("EDGE_BACKTEST_EDGAR8K %s", _json.dumps(out, default=str)[:6000])
            except Exception as _e:
                LOGGER.warning("edge backtest job failed: %s", str(_e)[:200])
                raise

        scheduler.register(
            "edge_backtest",
            _edge_backtest_job,
            interval_s=1800,
            timeout_s=3300,
            initial_delay_s=300,
        )

        def _broad_market_context_job():
            try:
                from core.broad_market_context import refresh_broad_market_context
                result = refresh_broad_market_context()
                LOGGER.info(
                    "broad market context status=%s valid=%s/%s",
                    result.get("status"), result.get("valid_count", 0),
                    result.get("expected_count", 0),
                )
            except Exception as _e:
                LOGGER.warning("broad market context job failed: %s", str(_e)[:120])
                raise

        scheduler.register(
            "broad_market_context",
            _broad_market_context_job,
            interval_s=max(300, int(os.getenv("BROAD_MARKET_CONTEXT_INTERVAL", "900"))),
            timeout_s=180,
        )

        # Coverage maintenance: if too few loadable v3 models, run rate-limited retrain.
        # Five-year full-fleet runs can exceed three hours, so keep their
        # scheduler timeout separate from the cadence and never shorter than
        # the next tick.
        coverage_interval_s, coverage_timeout_s = _coverage_maintenance_schedule()
        scheduler.register(
            "coverage_maintenance",
            _coverage_maintenance_job,
            interval_s=coverage_interval_s,
            timeout_s=coverage_timeout_s,
        )
        # Weekly model retrain — keeps models fresh as market conditions change
        from core.signal_engine import train_and_validate as _tv
        def _weekly_retrain():
            # A12-08: admission window, cadence guard and truthful outcome live in core.weekly_retrain
            # (WEEKLY_RETRAIN_MODE window|off|anytime; default window = Sat 08:00 - Sun 12:00 ET).
            # The fleet is still the due list (_models_needing_retrain_strict: raises if it cannot tell),
            # never the whole fleet (model_sha256 stays stable for skill evidence). State key and cadence
            # env are unchanged; the claim is an atomic compare-and-set and must be confirmed before training.
            from core import weekly_retrain as _wr

            def _read_last_ts():
                with db_conn() as _wc:
                    _wcur = _wc.cursor()
                    ensure_ghost_state(_wcur)
                    _wcur.execute("SELECT val FROM ghost_state WHERE key='last_weekly_retrain_ts'")
                    _wr_row = _wcur.fetchone()
                    return int(_wr_row[0]) if _wr_row and _wr_row[0] else 0

            def _claim(now_ts, last_ts, min_interval_s):
                # one compare-and-set statement on ghost_state: replicas serialise on the row lock, and
                # db_conn commits on exit (a failed commit raises -> the claim is unconfirmed -> no training)
                with db_conn() as _wc2:
                    _wcur2 = _wc2.cursor()
                    ensure_ghost_state(_wcur2)
                    return _wr.cas_claim(_wcur2, now_ts, min_interval_s)

            def _release(now_ts, last_ts):
                # True only if the matching row was restored AND the transaction committed (db_conn commits
                # on exit; a failed commit raises -> reported as not released)
                return _wr.release_claim(db_conn, now_ts, last_ts)

            def _purge():
                return "legacy=%s v3=%s" % (_auto_purge_bad_models(), _purge_v3_stale_or_weak())

            try:
                return _wr.run(_wr.Deps(
                    lock=_RETRAIN_JOB_LOCK, read_last_ts=_read_last_ts, claim=_claim,
                    models_needing=_models_needing_retrain_strict, train=_tv, purge=_purge, log=LOGGER,
                    release=_release, clock=time.time,
                ), int(time.time()))
            except _wr.RetrainFailed:
                raise                      # let the scheduler record a failed pass as failed
            except Exception as _e:
                LOGGER.warning("Weekly retrain error: "+str(_e)[:80])
        # POLL hourly; the CADENCE is enforced by _weekly_retrain itself against
        # last_weekly_retrain_ts in ghost_state (WEEKLY_RETRAIN_MIN_INTERVAL_SEC,
        # default 604800). Registering at 604800 meant the job could never fire:
        # scheduler.register sets next_run_at = now + interval_s and that field
        # is in-memory only, so every deploy or restart pushed the next run
        # another seven days out. This service redeploys far more often than
        # weekly, so the retrain effectively never ran on its own and models
        # only ever refreshed when someone POSTed /api/v3/train by hand. Every
        # other registered job is <=24h and so survives its own interval; this
        # was the only one that could not. The DB timestamp is the durable
        # cadence guard and is unaffected by restarts, which is exactly what it
        # is for — the scheduler interval just needs to be short enough to ask.
        # Timeout sized like coverage_maintenance (PR #169): a five-year
        # full-fleet run exceeded three hours, and the default task timeout
        # would mark it failed while the shielded work kept running.
        _, retrain_timeout_s = _coverage_maintenance_schedule()
        scheduler.register(
            "weekly_retrain", _weekly_retrain,
            interval_s=3600, timeout_s=retrain_timeout_s,
        )
        scheduler.start()
        # Intraday monitors (must run in lifespan — engines/startup._on_startup is not invoked).
        import asyncio as _aio
        _bg_loop = _aio.get_running_loop()
        try:
            from core.wolf_monitor import start_wolf_monitor
            _bg_loop.create_task(start_wolf_monitor())
            LOGGER.info("[GHOST STARTUP] WOLF autonomous monitor started")
        except Exception as _wme:
            LOGGER.warning("WOLF monitor start failed: %s", str(_wme)[:80])
        try:
            from core.squeeze_monitor import start_squeeze_monitor
            _bg_loop.create_task(start_squeeze_monitor())
            LOGGER.info("[GHOST STARTUP] Watchlist squeeze monitor started (44 symbols)")
        except Exception as _sqe:
            LOGGER.warning("Squeeze monitor start failed: %s", str(_sqe)[:80])
        # Ghost v3: auto-train on startup if no model in DB
        def _startup_train():
            _lock_acquired = False
            try:
                from core.signal_engine import train_and_validate
                if not _has_loadable_v3_model():
                    if not _RETRAIN_JOB_LOCK.acquire(blocking=False):
                        LOGGER.info("Startup training skipped: retrain lock busy")
                        return
                    _lock_acquired = True
                    LOGGER.info("No loadable v3.2 TP/SL model found — training on startup...")
                    _record_v3_train_state(
                        ts=int(time.time()), state="started", force="startup",
                        accuracy="", passed="", error="", models_before="", models_after="",
                    )
                    stocks = _v3_train_collect_symbols()
                    _record_v3_train_state(state="running", stocks=str(stocks))
                    m, acc, passed = train_and_validate(stocks)
                    LOGGER.info(f"Startup training: acc={round((acc or 0)*100,1)}% passed={passed}")
                    _record_v3_train_state(
                        state="passed" if passed else "failed",
                        accuracy=f"{(acc or 0):.4f}", passed=str(bool(passed)).lower(),
                        finished_at=int(time.time()), error="",
                    )
                    if _leader_startup_cleanup_enabled():
                        try:
                            purged = _auto_purge_bad_models()
                            pv = _purge_v3_stale_or_weak()
                            LOGGER.info(f"Startup purge: legacy={purged} v3={pv}")
                        except Exception as _spe:
                            LOGGER.warning("Startup purge failed: "+str(_spe)[:60])
                else:
                    LOGGER.info("v3 TP/SL model loaded from DB — ready")
                    if _leader_startup_cleanup_enabled():
                        try:
                            purged = _auto_purge_bad_models()
                            pv = _purge_v3_stale_or_weak()
                            if purged or pv:
                                LOGGER.info(f"Startup cleanup: legacy={purged} v3={pv}")
                        except Exception:
                            pass
                    missing = _watchlist_missing_symbol_pairs()
                    if missing and _RETRAIN_JOB_LOCK.acquire(blocking=False):
                        _lock_acquired = True
                        LOGGER.warning(
                            "Startup coverage gap: %s watchlist symbols missing models — training",
                            len(missing),
                        )
                        _record_v3_train_state(
                            ts=int(time.time()), state="started", force="startup_missing",
                            accuracy="", passed="", error="", models_before="", models_after="",
                        )
                        _record_v3_train_state(state="running", stocks=str(missing))
                        m, acc, passed = train_and_validate(missing)
                        LOGGER.info(
                            "Startup missing-model training: acc=%s%% passed=%s symbols=%s",
                            round((acc or 0) * 100, 1), passed, len(missing),
                        )
                        _record_v3_train_state(
                            state="passed" if passed else "failed",
                            accuracy=f"{(acc or 0):.4f}", passed=str(bool(passed)).lower(),
                            finished_at=int(time.time()), error="",
                        )
                        if _leader_startup_cleanup_enabled():
                            try:
                                purged = _auto_purge_bad_models()
                                pv = _purge_v3_stale_or_weak()
                                if purged or pv:
                                    LOGGER.info(f"Post-startup-missing purge: legacy={purged} v3={pv}")
                            except Exception:
                                pass
            except Exception as _te:
                LOGGER.warning("Startup training failed: " + str(_te))
                try:
                    _record_v3_train_state(
                        state="exception", error=str(_te)[:300], finished_at=int(time.time()),
                    )
                except Exception:
                    pass
            finally:
                if _lock_acquired:
                    try:
                        _RETRAIN_JOB_LOCK.release()
                    except Exception:
                        pass
        if _startup_auto_train_enabled():
            import threading as _th

            _th.Thread(target=_startup_train, daemon=True).start()
        else:
            LOGGER.info(
                "Startup auto-training disabled; scheduled/manual training remains available"
            )
        LOGGER.info("Ghost Protocol v2 ready.")
        _leader_runtime_started = True

    _takeover_task = None
    if _is_leader:
        await _start_leader_runtime()
    else:
        from core.leader_lock import wait_for_leadership

        LOGGER.info(
            "Not the background-work leader — serving HTTP and retrying leadership"
        )
        _takeover_task = _aio.create_task(
            wait_for_leadership(_start_leader_runtime)
        )

        def _restart_on_takeover_failure(task):
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                LOGGER.critical(
                    "Background runtime failed during leader handoff: %s",
                    str(exc)[:200],
                )
                # A clean process restart is safer than serving indefinitely
                # without prediction issuance, resolution, or market monitors.
                os._exit(1)

        _takeover_task.add_done_callback(_restart_on_takeover_failure)
        LOGGER.info("Ghost Protocol v2 ready (HTTP; leadership handoff pending).")

    try:
        yield
    finally:
        from core import scheduler
        from core.leader_lock import close_background_admission

        close_background_admission()
        scheduler.stop()
        for _bg_task in (_takeover_task, _leader_watch_task):
            if _bg_task is not None and not _bg_task.done():
                _bg_task.cancel()
                try:
                    await _bg_task
                except _aio.CancelledError:
                    pass
        await scheduler.wait_stopped()
        # Keep the leader session until process exit. Scheduler drain cannot
        # certify completion of detached monitor, manual, or startup threads.

# Security (audit): /docs (Swagger UI), /redoc, and the OpenAPI schema are
# disabled unless DOCS_ENABLED is explicitly truthy. When the schema IS exposed,
# every /api/admin/* route sets include_in_schema=False so destructive endpoints
# never appear in openapi.json or "Try it out".
_DOCS_ENABLED = os.getenv("DOCS_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")
APP = FastAPI(
    title="Ghost Protocol v2", version=APP_VERSION, lifespan=lifespan,
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
)
# CORS: cockpit pages are same-origin, so cross-site browser access is denied by
# default. GHOST_CORS_ORIGINS may explicitly allow trusted frontends; "*" is
# still accepted only when an operator deliberately configures it.
_CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv("GHOST_CORS_ORIGINS", "").split(",")
    if origin.strip()
]
APP.add_middleware(CORSMiddleware, allow_origins=_CORS_ORIGINS, allow_methods=["*"], allow_headers=["*"])


# ── Global exception handlers (audit: DB outage → 503, bad input → 422) ──
# Without these, a Postgres outage or a hand-parsed bad query param surfaces
# as an opaque 500 from every endpoint that touches the failure.
try:
    import psycopg2 as _psycopg2

    @APP.exception_handler(_psycopg2.OperationalError)
    @APP.exception_handler(_psycopg2.InterfaceError)
    @APP.exception_handler(_psycopg2.pool.PoolError)
    async def _db_unavailable_handler(request: Request, exc: Exception):
        LOGGER.error("[db] unavailable on %s: %s", request.url.path, exc)
        return JSONResponse(
            status_code=503,
            content={"ok": False, "error": "database_unavailable",
                     "detail": "Database is unreachable. Retry shortly."},
        )
except Exception:  # psycopg2 absent in some test contexts
    pass


# A ValueError is only client input if it was raised in a route-handler file
# (hand-parsed query params: int(...), float(...), date parsing). One raised
# deeper — core/, engines, third-party libs — is an internal bug and must stay
# a 500 with a logged traceback, not masquerade as "invalid_input" (PR #131).
_ROUTE_FILE_MARKERS = ("wolf_app.py", f"{os.sep}api{os.sep}", "portfolio_routes.py")


def _valueerror_origin_is_route(exc: BaseException) -> bool:
    tb = exc.__traceback__
    origin = ""
    while tb:
        origin = tb.tb_frame.f_code.co_filename
        tb = tb.tb_next
    return any(m in origin for m in _ROUTE_FILE_MARKERS)


@APP.exception_handler(ValueError)
async def _value_error_handler(request: Request, exc: ValueError):
    if _valueerror_origin_is_route(exc):
        return JSONResponse(
            status_code=422,
            content={"ok": False, "error": "invalid_input", "detail": str(exc)[:300]},
        )
    LOGGER.error("unhandled ValueError on %s", request.url.path, exc_info=exc)
    return JSONResponse(
        status_code=500,
        content={"ok": False, "error": "internal_error",
                 "detail": "Unexpected server error. The failure has been logged."},
    )


# ── Public-endpoint rate limiting (audit) ────────────────────────────────
# In-process per-IP sliding window (60s). The app runs single-instance on
# Railway, so process-local state is sufficient. Admin/cron routes have their
# own auth and are exempt; /api/health is exempt for uptime monitors.
_RL_LOCK = threading.Lock()
_RL_HITS = _collections.defaultdict(_collections.deque)  # bucket -> deque[ts]
_RL_EXEMPT_PREFIXES = ("/api/admin", "/api/cron", "/api/v3/train")
_RL_EXEMPT_PATHS = ("/api/health",)


def _rate_limit_cfg():
    enabled = os.getenv("RATE_LIMIT_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")
    try:
        # Legacy catch-all budget (kept for backward compatibility).
        rpm_default = max(1, int(os.getenv("RATE_LIMIT_RPM", "300")))
    except Exception:
        rpm_default = 120
    try:
        # Read-heavy cockpit/dashboard traffic can legitimately burst.
        rpm_get = max(1, int(os.getenv("RATE_LIMIT_RPM_GET", "1200")))
    except Exception:
        rpm_get = max(rpm_default, 600)
    try:
        # Keep writes tighter than GET to reduce abuse blast radius.
        rpm_write = max(1, int(os.getenv("RATE_LIMIT_RPM_WRITE", str(rpm_default))))
    except Exception:
        rpm_write = rpm_default
    return enabled, rpm_default, rpm_get, rpm_write


def _rate_limit_budget(request: Request, rpm_default: int, rpm_get: int, rpm_write: int) -> int:
    method = (request.method or "").upper()
    if method == "GET":
        # Dashboard loads fan out across many read-only API families. Applying
        # the write/default budget to some GET paths made one legitimate page
        # refresh starve later reads from the same client.
        return max(rpm_get, rpm_default)
    if method in ("POST", "PUT", "PATCH", "DELETE"):
        return min(rpm_write, rpm_default)
    return rpm_default


def _client_ip(request: Request) -> str:
    # U26: uvicorn runs with --forwarded-allow-ips="*", which copies the
    # LEFTMOST (client-chosen) X-Forwarded-For entry into request.client.host,
    # so keying on it let a spoofed header mint a fresh rate-limit/throttle
    # bucket per request. The entry appended by the trusted edge proxy
    # (rightmost, GHOST_TRUSTED_PROXY_HOPS) is used instead.
    return _request_client_ip(request)


@APP.middleware("http")
async def _cron_secret_lockout_mw(request: Request, call_next):
    """U18: throttle online guessing of CRON_SECRET via the x-cron-secret header.

    /api/admin, /api/cron and /api/v3/train are exempt from the rate limiter,
    so a wrong presented secret is counted per client and, past the limit,
    every request that presents one is refused until the window drains (a
    correct guess included, so the lockout is not an oracle). Requests without
    the header are untouched.
    """
    provided = request.headers.get("x-cron-secret")
    if provided:
        ip = _client_ip(request)
        retry = _CREDENTIAL_LOCKOUT.retry_after(ip)
        if retry:
            return JSONResponse(
                {"ok": False, "error": "too_many_failed_credentials", "retry_after_s": retry},
                status_code=429, headers={"Retry-After": str(retry)})
        secret = os.environ.get("CRON_SECRET", "")
        if secret and not hmac.compare_digest(provided.encode("utf-8"), secret.encode("utf-8")):
            _CREDENTIAL_LOCKOUT.record_failure(ip, kind="cron_secret")
    return await call_next(request)


@APP.middleware("http")
async def _rate_limit_mw(request: Request, call_next):
    enabled, rpm_default, rpm_get, rpm_write = _rate_limit_cfg()
    path = request.url.path
    if (enabled and request.method != "OPTIONS" and path.startswith("/api/")
            and not path.startswith(_RL_EXEMPT_PREFIXES) and path not in _RL_EXEMPT_PATHS):
        ip = _client_ip(request)
        budget = _rate_limit_budget(request, rpm_default, rpm_get, rpm_write)
        # Separate counters by class so read bursts don't starve writes.
        method_class = "read" if request.method.upper() == "GET" else "write"
        bucket = f"{ip}:{method_class}"
        now = time.time()
        with _RL_LOCK:
            dq = _RL_HITS[bucket]
            cutoff = now - 60
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= budget:
                retry = int(60 - (now - dq[0])) + 1
                return JSONResponse(
                    {"ok": False, "error": "rate_limited", "retry_after_s": retry},
                    status_code=429, headers={"Retry-After": str(retry)})
            dq.append(now)
            # Bound memory: drop emptied buckets when the table grows large.
            if len(_RL_HITS) > 4096:
                for _k in [k for k, v in list(_RL_HITS.items()) if not v]:
                    _RL_HITS.pop(_k, None)
    return await call_next(request)


# ── Security headers + CSP (audit v2 #6/#7) ──────────────────────────────
# CSP allows the cockpit's CDN (Chart.js from jsdelivr) and the inline
# <style>/<script>/onclick the pages rely on ('unsafe-inline'); frame-ancestors
# 'none' + X-Frame-Options DENY block clickjacking. HSTS only on HTTPS.
_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)


@APP.middleware("http")
async def _security_headers_mw(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("Content-Security-Policy", _CSP)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    resp.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
    resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return resp


# P3-5 (audit): latency SLO tracking middleware — records p50/p95/p99 per route.
# Excludes long-running training endpoints (v3_train, v3_train_sync) which
# would inflate p95/p99 and make SLOs meaningless for normal API routes.
_SLO_EXCLUDE_PREFIXES = ("/api/v3/train",)

@APP.middleware("http")
async def _latency_slo_mw(request: Request, call_next):
    t0 = time.time()
    resp = await call_next(request)
    elapsed_ms = (time.time() - t0) * 1000
    try:
        path = request.url.path
        if not any(path.startswith(p) for p in _SLO_EXCLUDE_PREFIXES):
            from core.latency_slo import record, route_label
            # SEC-01: store the route TEMPLATE, never the raw path — the raw
            # /mcp/<token> path carries a credential and is client-chosen.
            record(route_label(request.scope), elapsed_ms)
    except Exception:
        pass
    return resp


# ── Static/SEO + version routes (audit v2 #1/#2/#3/#9) ───────────────────
_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://ghost-protocol-v2-production.up.railway.app").rstrip("/")


@APP.get("/robots.txt", include_in_schema=False)
def robots_txt():
    body = ("User-agent: *\n"
            "Allow: /\n"
            "Allow: /cockpit\n"
            "Disallow: /admin\n"
            "Disallow: /api/\n"
            "Sitemap: " + _BASE_URL + "/sitemap.xml\n")
    return Response(content=body, media_type="text/plain")


@APP.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml():
    urls = ["/", "/picks", "/cockpit"]
    items = "".join("<url><loc>" + _BASE_URL + u + "</loc></url>" for u in urls)
    body = ('<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + items + "</urlset>")
    return Response(content=body, media_type="application/xml")


@APP.get("/version")
def version_public():
    """Public deploy-metadata endpoint (audit v2 #1). Same payload as
    /api/_version — app version + Railway git/deploy IDs for one-curl checks."""
    return deploy_version()


@APP.get("/api/v1/ghost-score")
async def v1_ghost_score():
    """Stable /api/v1 alias for the WOLF Ghost Score (audit v2 #9)."""
    from api.wolf_endpoints import get_ghost_score
    return await get_ghost_score()


# Mount portfolio router — WOLF position tracking, price refresh, ghost predictions
from core.portfolio_routes import portfolio_router  # noqa: E402
from core.stats_direction import compute_stats_by_direction  # noqa: E402
APP.include_router(portfolio_router)

# Phase 4: WOLF Intel endpoints
try:
    from api.wolf_endpoints import router as wolf_router
    APP.include_router(wolf_router)
    LOGGER.info("[INIT] WOLF Intel endpoints loaded")
except Exception as _we:
    LOGGER.warning(f"[INIT] wolf_endpoints unavailable: {_we}")

try:
    from mcp.routes import router as mcp_router
    APP.include_router(mcp_router)
    LOGGER.info("[INIT] Ghost MCP Phase 2.0 routes loaded at /mcp")
except Exception as _mcp:
    LOGGER.warning(f"[INIT] MCP routes unavailable: {_mcp}")

try:
    from mcp.oauth_routes import router as oauth_router
    APP.include_router(oauth_router)
    LOGGER.info("[INIT] Ghost MCP OAuth discovery loaded")
except Exception as _oauth:
    LOGGER.warning(f"[INIT] MCP OAuth routes unavailable: {_oauth}")

try:
    from api.research_endpoints import router as research_router
    APP.include_router(research_router)
    LOGGER.info("[INIT] Research platform endpoints loaded at /api/research")
except Exception as _re:
    LOGGER.warning(f"[INIT] Research endpoints unavailable: {_re}")

try:
    from api.agent_workflow_endpoints import router as agent_workflow_router
    APP.include_router(agent_workflow_router)
    LOGGER.info("[INIT] Agent workflow endpoints loaded at /api/agent-workflow")
except Exception as _agent_workflow:
    LOGGER.warning(f"[INIT] Agent workflow endpoints unavailable: {_agent_workflow}")






def _auto_purge_bad_models():
    """Purge all sub-52% accuracy models from DB. Called after every retrain."""
    try:
        MIN_ACC = 0.52
        from core.db import db_conn as _dbc
        import json as _j
        with _dbc() as _c:
            cur = _c.cursor()
            # Legacy table may not exist on newer deployments; skip quietly if absent.
            cur.execute("SELECT to_regclass('public.ghost_models')")
            reg = cur.fetchone()
            if not reg or not reg[0]:
                return 0
            cur.execute("SELECT id, symbol, metadata FROM ghost_models")
            rows = cur.fetchall()
            purged = 0
            for rid, sym, meta in rows:
                try:
                    m = _j.loads(meta) if isinstance(meta, str) else (meta or {})
                    acc = float(m.get('accuracy', 1.0))
                    if acc < MIN_ACC:
                        cur.execute("DELETE FROM ghost_models WHERE id=%s", (rid,))
                        purged += 1
                except Exception as _pe:
                    LOGGER.warning("auto-purge skip model id=%s: %s", rid, str(_pe)[:120])
        return purged
    except Exception as _pe:
        LOGGER.warning("auto-purge bad models failed: %s", str(_pe)[:120])
        return 0




_GHOST_PORTFOLIO_PATTERNS = ("ZZE2E", "STOCK GHOST", "GHOST", "ZZ", "TEST")




# Synthetic/test symbols that pollute the predictions ledger (e2e roundtrips
# create ZZE2E<ts> rows; ZZ/TEST/GHOST are manual probes). Real tickers never
# match these prefixes. user_portfolio is already self-healed on boot; this
# covers the predictions table, which feeds stats and the pick journal.
_TEST_PREDICTION_PATTERNS = ("ZZE2E%", "ZZ%", "TEST%", "GHOST%", "STOCK GHOST%")








def _model_readiness_summary(model_status: dict | None) -> dict:
    """Expose model readiness without making liveness depend on it."""
    status = model_status or {}
    fleet = status.get("fleet_summary") or {}
    stored = status.get("stored_symbols") or {}
    reasons = [
        {"model": key, "reason": value.get("fire_block_reason")}
        for key, value in stored.items()
        if isinstance(value, dict)
        and value.get("serveable")
        and value.get("fire_block_reason")
    ]
    fireable = fleet.get("fireable_now")
    try:
        ready = int(fireable) > 0 if fireable is not None else None
    except (TypeError, ValueError):
        ready = None
    return {
        "serveable": fleet.get("serveable"),
        "fireable_now": fireable,
        "precision_ok": fleet.get("precision_ok"),
        "fire_block_reasons": reasons,
        "ready_to_trade": ready,
    }


def _prediction_cycle_stale_min() -> int:
    """Minutes before a silent prediction-cycle heartbeat is an ISSUE (U04).

    The market-scan job runs the cycle every SCAN_INTERVAL_MARKET_MIN (30) /
    SCAN_INTERVAL_OFFHOURS_MIN (60) minutes around the clock and writes the
    heartbeat even when it saves no pick, so the old 36 h default let a
    day and a half of broken forecasting read "healthy". Default: 6 h while the
    scan loop is enabled, 36 h when only the daily morning card runs cycles.
    PREDICTION_CYCLE_STALE_MIN overrides either (minimum 60).
    """
    scan_on = os.getenv("MARKET_SCAN_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")
    default = 360 if scan_on else 2160
    try:
        return max(60, int(os.getenv("PREDICTION_CYCLE_STALE_MIN", str(default))))
    except (TypeError, ValueError):
        return default


def _scheduler_task_findings(tasks) -> tuple[list, list]:
    """Score scheduler task state for health() (U04).

    A task failing (error or timeout) 3+ times in a row is an issue; 1-2 in a
    row is a warning; a run still going after twice max(interval, timeout)
    (a hung sync job the scheduler cannot cancel) is a warning.
    """
    issues, warnings = [], []
    try:
        repeat = max(1, int(os.getenv("HEALTH_TASK_FAIL_ISSUE_AFTER", "3")))
    except (TypeError, ValueError):
        repeat = 3
    failing_hard, failing_soft, overrunning = [], [], []
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        name = str(t.get("name") or "?")
        try:
            streak = int(t.get("consecutive_failures") or 0)
        except (TypeError, ValueError):
            streak = 0
        if streak >= repeat:
            failing_hard.append(f"{name}x{streak}")
        elif streak > 0:
            failing_soft.append(f"{name}x{streak}")
        if t.get("running") and t.get("last_run_ago_s") is not None:
            try:
                budget = 2 * max(float(t.get("interval_s") or 0), float(t.get("timeout_s") or 0))
                if budget > 0 and float(t["last_run_ago_s"]) > budget:
                    overrunning.append(f"{name} {int(t['last_run_ago_s'])}s")
            except (TypeError, ValueError):
                pass
    if failing_hard:
        issues.append("Tasks failing repeatedly: " + ", ".join(failing_hard[:6]))
    if failing_soft:
        warnings.append("Tasks failing: " + ", ".join(failing_soft[:6]))
    if overrunning:
        warnings.append("Tasks overrunning: " + ", ".join(overrunning[:6]))
    return issues, warnings


def health():
    """FULL (expensive) health: provider feed probes, ledger freshness, model
    readiness, breaker auto-recovery. Never call it from a public probe or a
    polled page -- use health_cached() (60 s single-flight cache). The public
    /health and /api/health use the cheap _health_public() instead.

    Inside ``core.db.passive_inspection()`` it is a pure inspection: feeds are
    read from breaker state (no provider probes), no picks are voided, breakers
    are not auto-recovered, degraded mode is read without re-evaluation, and
    every DB transaction is READ ONLY. Issues (critical findings) are still
    computed from the same reads."""
    import time as _t
    from core.db import in_passive_inspection
    from core.prices import check_feeds, passive_feed_status
    from core import scheduler
    passive = in_passive_inspection()
    issues = []
    warnings = []

    # 1. DB
    db_ok = False
    try:
        with db_conn() as conn:
            conn.cursor().execute("SELECT 1")
        db_ok = True
    except Exception as e:
        issues.append("DB failed: " + str(e)[:60])

    # 2. Price feeds
    feeds = {"alpaca_stock": False, "yfinance": False, "summary": "0/2 feeds responding"}
    try:
        feeds = passive_feed_status() if passive else check_feeds()
        feeds_ok = sum(1 for k,v in feeds.items() if k != "summary" and v)
        if feeds_ok < 2:
            warnings.append(feeds.get("summary", "<2 feeds responding"))
    except Exception as _fe:
        LOGGER.warning("health.check_feeds failed: " + str(_fe)[:120])

    # 3. Prediction freshness vs cycle freshness
    freshness_min = None
    cycle_freshness_min = None
    cycle_last_saved = None
    cycle_last_scanned = None
    try:
        with db_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT predicted_at FROM predictions WHERE predicted_at IS NOT NULL ORDER BY predicted_at DESC LIMIT 1")
            row = cur.fetchone()
            if row and row[0]:
                freshness_min = int((_t.time() - float(row[0])) / 60)
            cur.execute("SELECT val FROM ghost_state WHERE key='last_prediction_cycle_ts'")
            cyc = cur.fetchone()
            if cyc and cyc[0]:
                cycle_freshness_min = int((_t.time() - float(cyc[0])) / 60)
            cur.execute("SELECT val FROM ghost_state WHERE key='last_prediction_cycle_saved'")
            cyc_saved = cur.fetchone()
            if cyc_saved and cyc_saved[0] is not None:
                cycle_last_saved = int(cyc_saved[0])
            cur.execute("SELECT val FROM ghost_state WHERE key='last_prediction_cycle_scanned'")
            cyc_scan = cur.fetchone()
            if cyc_scan and cyc_scan[0] is not None:
                cycle_last_scanned = int(cyc_scan[0])

        cycle_stale_min = _prediction_cycle_stale_min()
        if cycle_freshness_min is None:
            warnings.append("Prediction cycle heartbeat missing")
        elif cycle_freshness_min > cycle_stale_min:
            issues.append("Prediction cycle stale: " + str(cycle_freshness_min) + "m")

        # No-pick periods are normal when gates block trades; do not hard-fail if cycle is alive.
        if freshness_min and freshness_min > 2880:
            if cycle_freshness_min is not None and cycle_freshness_min <= cycle_stale_min:
                warnings.append("No picks inserted recently: " + str(freshness_min) + "m (cycle alive)")
            else:
                issues.append("Predictions stale: " + str(freshness_min) + "m")
    except Exception as _pe:
        LOGGER.warning("health.prediction_freshness_block failed: " + str(_pe)[:120])

    # 4. Telegram
    tg_ok = bool(os.getenv("TELEGRAM_BOT_TOKEN","") and os.getenv("TELEGRAM_CHAT_ID",""))
    if not tg_ok:
        issues.append("Telegram credentials missing")

    # 5. Open picks + dedup
    open_picks = 0
    dedup_blocked = False
    try:
        with db_conn() as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM predictions WHERE outcome IS NULL AND expires_at > %s", (_t.time(),))
            open_picks = cur.fetchone()[0]
        total_syms = len([s for s in os.getenv("STOCK_SYMBOLS","WOLF").split(",") if s.strip()]) or 1
        if open_picks >= total_syms > 0:
            dedup_blocked = True
            warnings.append("Dedup blocking all " + str(total_syms) + " symbols")
        from core.leader_lock import is_leader as _hl_is_leader
        # Ledger write: only the background-work leader may void picks, and
        # never from a passive (read-only) inspection.
        if dedup_blocked and not passive and _hl_is_leader():
            try:
                with db_conn() as _fc:
                    _fc.cursor().execute(
                        "UPDATE predictions SET outcome='EXPIRED', resolved_at=%s WHERE outcome IS NULL AND predicted_at < %s",
                        (int(_t.time()), int(_t.time() - 50*3600))
                    )
            except Exception as _de:
                LOGGER.warning("health.dedup_expire_update failed: " + str(_de)[:120])
    except Exception as _oe:
        LOGGER.warning("health.open_picks_block failed: " + str(_oe)[:120])

    # 6. Confidence floor
    conf_floor = float(os.getenv("MIN_ALERT_CONFIDENCE","0.75"))
    if conf_floor < 0.70:
        warnings.append("Confidence floor " + str(conf_floor) + " is low")

    # 7. Tasks
    tasks = []
    last_card_min = None
    try:
        tasks = scheduler.status()
    except Exception as _se:
        LOGGER.warning("health.scheduler_status failed: " + str(_se)[:120])
    # U04: scheduler failures used to be listed but never scored.
    _task_issues, _task_warnings = _scheduler_task_findings(tasks)
    issues.extend(_task_issues)
    warnings.extend(_task_warnings)
    # F31: the morning_card task now ticks every few minutes, so its
    # process-local last_run says nothing about the card. Health reads the
    # persisted SEND record (shared across replicas and restarts) instead: a
    # card that ran but dead-lettered is now visible, and a day whose window
    # closed without a send is an issue.
    try:
        from core import morning_card_schedule as _mcs
        _mc_state = _morning_card_state()
        if _mc_state.get("last_sent_ts"):
            last_card_min = int((_t.time() - float(_mc_state["last_sent_ts"])) / 60)
        _now_h = _t.time()
        _win = _mcs.window(_now_h)
        _in_window = _win["start_ts"] <= _now_h < _win["end_ts"]
        if _mcs.missed_today(_now_h, last_sent_date=_mc_state.get("last_sent_date")):
            issues.append(
                "Morning card not sent today (last sent "
                + (str(last_card_min) + "m ago" if last_card_min is not None else "never") + ")"
            )
        elif last_card_min is not None and last_card_min > 1440 and not _in_window:
            # Outside today's window the old 24 h staleness rule still applies
            # (inside it, the tick is sending and missed_today takes over).
            issues.append("Morning card last sent " + str(last_card_min) + "m ago")
    except Exception as _mce:
        LOGGER.warning("health.morning_card_state failed: " + str(_mce)[:120])

    # 8. Degraded mode (P3 audit)
    degraded = False
    degraded_reasons = []
    try:
        from core.degraded_mode import check_degraded, peek_degraded
        d = peek_degraded() if passive else check_degraded()
        degraded = d.get("degraded", False)
        if degraded:
            degraded_reasons = d.get("reasons", [])
            warnings.append("DEGRADED MODE: " + ", ".join(degraded_reasons[:3]))
    except Exception:
        pass

    # 8b. Auto-recover stale breakers (PR #114) -- a repair, never passive.
    if not passive:
        try:
            from core.circuit_breaker import auto_recover_breakers
            ar = auto_recover_breakers()
            if ar.get("recovered"):
                warnings.append("Auto-recovered breakers: " + ", ".join(ar["recovered"]))
        except Exception:
            pass

    # 9. Dead-letter queue (P1-2 audit)
    dead_letter_count = 0
    try:
        from core.telegram import get_dead_letter_queue
        dlq = get_dead_letter_queue()
        dead_letter_count = len(dlq)
        if dead_letter_count > 0:
            warnings.append(f"Telegram dead-letter queue: {dead_letter_count} undelivered alerts")
    except Exception:
        pass

    # 9b. Model readiness — separate from liveness (checklist #15).
    # "Online" (DB/feeds/freshness) must never masquerade as "ready to trade".
    # Readiness is defined by the authoritative fireable_now count plus the
    # exact per-model block reason, so zero official picks always has a visible
    # cause instead of a bare "0 saved".
    model_readiness = {
        "serveable": None, "fireable_now": None, "precision_ok": None,
        "fire_block_reasons": [], "ready_to_trade": None,
    }
    try:
        from core.signal_engine import get_model_status
        _ms = get_model_status() or {}
        model_readiness = _model_readiness_summary(_ms)
    except Exception as _mr:
        LOGGER.warning("health.model_readiness failed: " + str(_mr)[:120])

    # 9c. Pipeline readiness (audit I02): did today's due jobs complete (edge
    # morning card, intraday ticks, agent workflow, scan coverage)? Reported
    # beside liveness and deliberately NOT added to issues/warnings, so it can
    # never move the score, status or the Railway healthcheck.
    pipeline_readiness = None
    try:
        from core.pipeline_readiness import build_readiness
        pipeline_readiness = build_readiness()
    except Exception as _pr:
        LOGGER.warning("health.pipeline_readiness failed: " + str(_pr)[:120])

    score = max(0, min(100, 100 - len(issues)*20 - len(warnings)*5))
    status_str = "healthy" if score >= 80 and not issues else "degraded" if score >= 50 else "critical"
    return {
        "status": status_str, "score": score, "db": db_ok,
        "telegram_configured": tg_ok, "predictions_freshness_min": freshness_min,
        "prediction_cycle_freshness_min": cycle_freshness_min,
        "last_prediction_cycle_saved": cycle_last_saved,
        "last_prediction_cycle_scanned": cycle_last_scanned,
        "open_picks": open_picks, "dedup_blocked": dedup_blocked,
        "last_morning_card_min": last_card_min, "confidence_floor": conf_floor,
        "price_feeds": feeds, "tasks": tasks, "issues": issues, "warnings": warnings,
        "degraded": degraded, "degraded_reasons": degraded_reasons,
        "dead_letter_count": dead_letter_count,
        "model_readiness": model_readiness,
        "readiness": pipeline_readiness,
    }

_HEALTH_FULL_CACHE: dict = {"t": 0.0, "v": None}
_HEALTH_FULL_LOCK = threading.Lock()
_HEALTH_RANK = {"healthy": 0, "degraded": 1, "critical": 2}


def _health_full_ttl_s() -> float:
    try:
        return max(5.0, float(os.getenv("HEALTH_FULL_CACHE_SEC", "60")))
    except (TypeError, ValueError):
        return 60.0


def health_cached(max_age_s: float | None = None) -> dict:
    """Full health(), cached and single-flight (F28).

    The full check probes four market-data providers and touches breakers; run
    per request it tripped the Alpaca circuit breaker during deploys. Callers
    within the TTL share one result, and concurrent misses wait for the one
    in-flight computation instead of each probing providers.
    """
    ttl = _health_full_ttl_s() if max_age_s is None else max(0.0, float(max_age_s))
    cached, ts = _HEALTH_FULL_CACHE["v"], _HEALTH_FULL_CACHE["t"]
    if cached is not None and (time.time() - ts) < ttl:
        return cached
    with _HEALTH_FULL_LOCK:
        cached, ts = _HEALTH_FULL_CACHE["v"], _HEALTH_FULL_CACHE["t"]
        if cached is not None and (time.time() - ts) < ttl:
            return cached
        value = health()
        _HEALTH_FULL_CACHE["v"], _HEALTH_FULL_CACHE["t"] = value, time.time()
        return value


def _health_db_ping(timeout_ms: int = 2000) -> bool:
    """SELECT 1 through the existing pool with a short server-side timeout."""
    try:
        with db_conn() as conn:
            cur = conn.cursor()
            cur.execute("SET LOCAL statement_timeout = %s", (str(int(timeout_ms)),))
            cur.execute("SELECT 1")
            row = cur.fetchone()
        return bool(row) and row[0] == 1
    except Exception as e:
        LOGGER.warning("health.db_ping failed: %s", str(e)[:120])
        return False


def _health_public():
    """Cheap public liveness (F28 + audit v2 #10).

    Railway's healthcheck, uptime monitors and the console hit this, so it must
    never probe market-data providers or write anything: one pooled SELECT 1
    plus in-memory scheduler/leader heartbeat. When the (60 s cached) full
    check has run recently, its status/score is folded in (worse-of) so the
    number keeps its old meaning; internals are never exposed here -- full
    detail stays behind the cookie-gated /admin/health.
    """
    issues = 0
    warnings = 0
    db_ok = _health_db_ping()
    if not db_ok:
        issues += 1
    leader = False
    sched = {"running": False, "tasks": 0, "last_tick_ago_s": None, "dispatching": False}
    try:
        from core.leader_lock import is_leader
        from core.scheduler import heartbeat

        leader = bool(is_leader())
        sched = heartbeat()
        stale_after = max(60, int(os.getenv("HEALTH_SCHEDULER_STALE_S", "120")))
        tick_ago = sched.get("last_tick_ago_s")
        if sched.get("running") and tick_ago is not None and tick_ago > stale_after:
            warnings += 1
    except Exception as e:
        LOGGER.warning("health.heartbeat failed: %s", str(e)[:120])
    score = max(0, min(100, 100 - issues * 20 - warnings * 5))
    status = "healthy" if score >= 80 and not issues else "degraded" if score >= 50 else "critical"

    detail_age_s = None
    cached, cached_ts = _HEALTH_FULL_CACHE["v"], _HEALTH_FULL_CACHE["t"]
    if isinstance(cached, dict) and cached_ts:
        age = time.time() - cached_ts
        if age <= max(_health_full_ttl_s() * 10, 600.0):
            detail_age_s = int(age)
            try:
                score = min(score, int(cached.get("score", score)))
            except (TypeError, ValueError):
                pass
            c_status = cached.get("status")
            if _HEALTH_RANK.get(c_status, -1) > _HEALTH_RANK.get(status, 0):
                status = c_status
    return {
        "status": status, "score": score, "ts": int(time.time()),
        "leader": leader, "scheduler": sched,
        "detail_age_s": detail_age_s,
    }


@APP.get("/health")
def health_public_route():
    return _health_public()


@APP.get("/api/health")
def api_health():
    """Public liveness probe for external monitors — slimmed (no internals)."""
    return _health_public()


_READINESS_CACHE: dict = {"t": 0.0, "v": None}
_READINESS_LOCK = threading.Lock()


def _readiness_cached(ttl_s: float = 30.0) -> dict:
    """Pipeline readiness (audit I02), cached and single-flight like health_cached."""
    cached, ts = _READINESS_CACHE["v"], _READINESS_CACHE["t"]
    if cached is not None and (time.time() - ts) < ttl_s:
        return cached
    with _READINESS_LOCK:
        cached, ts = _READINESS_CACHE["v"], _READINESS_CACHE["t"]
        if cached is not None and (time.time() - ts) < ttl_s:
            return cached
        from core.pipeline_readiness import build_readiness
        value = build_readiness()
        _READINESS_CACHE["v"], _READINESS_CACHE["t"] = value, time.time()
        return value


@APP.get("/api/readiness")
def api_readiness(request: Request):
    """Pipeline readiness: due-job completion for today's ET session.

    Separate from liveness by design (audit I02): /health and /api/health keep
    their score and HTTP status (Railway's healthcheck), and this endpoint
    always answers 200 -- "not_ready" is a reported state, not a failed probe.
    Public callers get per-component status only; the full detail (worker
    counts, error text) needs the admin cookie, like /admin/health.
    """
    try:
        from core.pipeline_readiness import slim
        full = _readiness_cached()
        if _admin_token_valid(request.cookies.get(_ADMIN_COOKIE, "")):
            return full
        return slim(full)
    except Exception:  # noqa: BLE001
        LOGGER.warning("api_readiness failed", exc_info=True)
        return {"ready": False, "status": "unknown", "error": "readiness_unavailable"}




@APP.post("/api/health/audit")
def health_audit(x_cron_secret: str = Header(default=""), auto_fix: bool = False, persist: bool = True):
    """
    Deep reliability audit with persistent findings and optional auto-fix hooks.

    Self-heal writes are opt-in (``auto_fix=true``; audit U48 -- the default
    used to be true, so any caller that forgot the flag wrote production).
    ``persist=false`` also skips the history row; release gates in CI use
    ``auto_fix=false&persist=false``.

    Returns structured PASS/FAIL records for each check:
    status, location, evidence, impact, auto_fix, fix_result.
    """
    if not _cron_ok(x_cron_secret):
        raise HTTPException(status_code=403)

    import contextlib as _contextlib
    from core.db import passive_inspection

    # auto_fix=false&persist=false (the CI release gate) is passive: every DB
    # transaction is READ ONLY and no self-heal, DDL or provider probe runs.
    passive = not auto_fix and not persist
    with (passive_inspection() if passive else _contextlib.nullcontext()):
        return _health_audit_impl(auto_fix=bool(auto_fix), persist=bool(persist), passive=passive)


def _health_audit_impl(*, auto_fix: bool, persist: bool, passive: bool):
    import asyncio as _asyncio
    from core.health_audit import run_health_audit

    stage = "init"
    try:
        stage = "health"
        h = health()

        stage = "diagnostics"
        d = {"score": 0, "checks_passed": 0, "warnings": 0, "errors": 1, "details": {"errors": [{"check": "diagnostics.fallback", "detail": "diagnostics fallback used"}]}}
        try:
            # Avoid creating an un-awaited coroutine if we are already inside a running loop.
            _loop_running = False
            try:
                _asyncio.get_running_loop()
                _loop_running = True
            except RuntimeError:
                _loop_running = False
            if _loop_running:
                d = {
                    "score": 0,
                    "checks_passed": 0,
                    "warnings": 0,
                    "errors": 1,
                    "details": {"errors": [{"check": "diagnostics.loop", "detail": "running loop detected; fallback diagnostics used"}]},
                }
            else:
                d = _asyncio.run(diagnostics())
        except Exception as _de:
            d = {
                "score": 0,
                "checks_passed": 0,
                "warnings": 0,
                "errors": 1,
                "details": {"errors": [{"check": "diagnostics.error", "detail": str(_de)[:160]}]},
            }

        stage = "stats"
        try:
            with db_conn() as conn:
                cur = conn.cursor()
                s = _compute_get_stats(cur)
        except Exception as _se:
            s = {
                "ok": False,
                "wins": 0,
                "losses": 0,
                "total": 0,
                "open_positions": 0,
                "error": "stats_unavailable: " + str(_se)[:120],
            }

        stage = "cockpit"
        try:
            if passive:
                # cockpit_context() goes through health_cached() and the v3
                # status path; the audit only compares stats + activity, so read
                # those directly (READ ONLY) instead.
                with db_conn() as conn:
                    cur = conn.cursor()
                    c = {
                        "ok": True,
                        "stats": _compute_get_stats(cur),
                        "activity": _cockpit_activity_on_cursor(cur),
                    }
            else:
                c = cockpit_context()
            if isinstance(c, JSONResponse):
                c = {"ok": False, "error": "cockpit_context returned JSONResponse error"}
        except Exception as _ce:
            c = {"ok": False, "error": "cockpit_context_failed: " + str(_ce)[:120]}

        stage = "audit"
        report = run_health_audit(
            app=APP,
            db_conn=db_conn,
            health_payload=h,
            diagnostics_payload=d,
            stats_payload=s,
            cockpit_payload=c,
            auto_fix=bool(auto_fix),
            persist=bool(persist),
        )
        if passive:
            report["mode"] = "passive_read_only"
        return {"ok": True, "audit": report}
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:200], "stage": stage}, status_code=500)


@APP.get("/api/health/audit/history")
def health_audit_history(limit: int = 20):
    """Persistent audit run history for recurrence analysis."""
    lim = max(1, min(200, int(limit)))
    try:
        with db_conn() as conn:
            cur = conn.cursor()
            # U48: a public GET must not run DDL. The table is created by the
            # (authenticated) POST /api/health/audit writer; before its first
            # run there is simply no history.
            cur.execute("SELECT to_regclass('health_audit_runs')")
            _exists = cur.fetchone()
            if not _exists or _exists[0] is None:
                return {"ok": True, "runs": []}
            cur.execute(
                """
                SELECT id, run_ts, status, coverage_pct, unresolved_count, resolved_count
                FROM health_audit_runs
                ORDER BY id DESC
                LIMIT %s
                """,
                (lim,),
            )
            rows = cur.fetchall()
        out = [
            {
                "id": int(r[0]),
                "run_ts": int(r[1]),
                "status": r[2],
                "coverage_pct": float(r[3]),
                "unresolved_count": int(r[4]),
                "resolved_count": int(r[5]),
            }
            for r in rows
        ]
        return {"ok": True, "runs": out}
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:200]}, status_code=500)









def _norm_pred(r):
    _conf = r.get("confidence") or r.get("confidence_score") or 0
    from core.engine_mode import core_is_research
    if core_is_research():
        # CORE_ENGINE_MODE=research: API consumers get no %-of-account size
        # for a core pick (the stored pick row is untouched).
        _pos = None
    elif _conf >= 0.90:
        _pos = 5.0
    elif _conf >= 0.85:
        _pos = 4.0
    elif _conf >= 0.80:
        _pos = 3.0
    elif _conf >= 0.75:
        _pos = 2.0
    else:
        _pos = 1.0
    return {
        "id": r.get("id"),
        "symbol": r.get("symbol",""),
        "direction": r.get("direction",""),
        "confidence": _conf,
        "pos_size_pct": _pos,
        "entry_price": r.get("entry_price") or r.get("entry") or 0,
        "target_price": r.get("target_price") or r.get("target") or 0,
        "stop_price": r.get("stop_price") or r.get("stop") or 0,
        "predicted_at": r.get("predicted_at") or r.get("run_at") or 0,
        "expires_at": r.get("expires_at") or 0,
        "outcome": r.get("outcome") or r.get("result"),
        "exit_price": r.get("exit_price"),
        "pnl_pct": r.get("pnl_pct") or r.get("pnl"),
        "asset_type": r.get("asset_type","stock"),
        # Same rule as prediction_filters.non_research_where(): research picks
        # feed the learning loop and are never shown as approved picks.
        "research_pick": _scores_research_pick(r.get("scores")),
    }


def _scores_research_pick(scores) -> bool:
    """True when a prediction's scores JSON marks it ``research_pick`` (SQL:
    ``scores->>'research_pick' = 'true'``)."""
    if isinstance(scores, str):
        try:
            scores = json.loads(scores)
        except (TypeError, ValueError):
            return False
    if not isinstance(scores, dict):
        return False
    return str(scores.get("research_pick")).lower() == "true"



def _is_wolf_relevant(a: dict) -> bool:
    """True only if the article TEXT mentions WOLF/Wolfspeed/SiC. The Finnhub
    company-news feed tags every article ['WOLF'] including market-roundup
    pieces about other tickers, so the tag is unreliable — trust the text."""
    title = a.get("title") or a.get("headline") or ""
    body = a.get("summary") or a.get("description") or ""
    blob = (title + " " + body).upper()
    words = set(blob.replace(",", " ").replace(".", " ").replace(":", " ")
                .replace(";", " ").replace("(", " ").replace(")", " ").split())
    return ("WOLFSPEED" in blob or "WOLF" in words or "SIC" in words
            or "SILICON CARBIDE" in blob)












@APP.get("/api/diag/data-sources")
def diag_data_sources(x_cron_secret: str = Header(default=""), symbol: str = "WOLF", period: str = "1y"):
    """Probe each OHLCV data source independently and report results.

    Lets you see in-browser exactly which sources return bars and which
    fail, without grep'ing training logs. Mirrors the chain order in
    core/signal_engine._fetch_ohlcv (Alpaca SIP → IEX → Polygon → yfinance
    → Stooq).

    Each entry includes: ok, bar count, first/last timestamp on success,
    error string on failure, and request latency in ms.
    """
    if not _cron_ok(x_cron_secret):
        raise HTTPException(status_code=403)

    try:
        from core.signal_engine import (
            _try_polygon_ohlcv,
            _try_yfinance_ohlcv,
            _try_stooq_ohlcv,
        )
    except Exception as e:
        return JSONResponse({"ok": False, "error": "import failed: " + str(e)[:200]}, status_code=500)

    results = []

    def _probe(name, fn):
        t0 = time.time()
        try:
            rows = fn()
            elapsed_ms = int((time.time() - t0) * 1000)
            if rows:
                results.append({
                    "source": name,
                    "ok": True,
                    "bars": len(rows),
                    "first_ts": rows[0].get("ts"),
                    "last_ts": rows[-1].get("ts"),
                    "elapsed_ms": elapsed_ms,
                })
            else:
                results.append({
                    "source": name,
                    "ok": False,
                    "bars": 0,
                    "error": "returned no data (see Railway logs for per-branch detail)",
                    "elapsed_ms": elapsed_ms,
                })
        except Exception as exc:
            elapsed_ms = int((time.time() - t0) * 1000)
            results.append({
                "source": name,
                "ok": False,
                "bars": 0,
                "error": str(exc)[:300],
                "elapsed_ms": elapsed_ms,
            })

    _probe("polygon", lambda: _try_polygon_ohlcv(symbol, period))
    _probe("yfinance", lambda: _try_yfinance_ohlcv(symbol, period))
    _probe("stooq", lambda: _try_stooq_ohlcv(symbol, period))

    working = [r["source"] for r in results if r["ok"]]
    broken = [r["source"] for r in results if not r["ok"]]
    return {
        "ok": True,
        "symbol": symbol,
        "period": period,
        "results": results,
        "summary": {"working": working, "broken": broken, "total_working": len(working)},
        "note": "Alpaca SIP/IEX are nested inside _fetch_ohlcv and not directly probed; check Railway logs for those.",
    }












































def _top_scan_candidates(limit: int = 5) -> list:
    """Ranked up_prob leaderboard from the most recent scan cycle's evals."""
    try:
        with db_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT symbol, up_prob, skip_code, min_win_proba, fired "
                "FROM ghost_perf_symbol_evals "
                "WHERE cycle_id = (SELECT MAX(id) FROM ghost_perf_cycles) "
                "AND up_prob IS NOT NULL ORDER BY up_prob DESC LIMIT %s",
                (max(1, min(10, int(limit))),),
            )
            rows = cur.fetchall()
        return [
            {
                "symbol": r[0],
                "up_prob": float(r[1]),
                "skip_code": r[2],
                "min_win_proba": float(r[3]) if r[3] is not None else None,
                "fired": bool(r[4]),
            }
            for r in rows
        ]
    except Exception as e:
        LOGGER.debug("top candidates failed: %s", str(e)[:80])
        return []


# v3.2 era marker — predictions with id >= this are Ghost's high-conviction
# v3.2-engine picks. Used across the codebase (core.stats_direction, core.prediction)
# to exclude ~223k legacy v1 rows from credibility stats.
def _pick_journal_scope(symbol: str):
    """Return (sql_prefix, params, label) for pick-journal symbol filter."""
    sym = str(symbol or "ALL").strip().upper()
    if sym in ("ALL", "*", ""):
        return "", (), "ALL"
    return "symbol = %s AND ", (sym,), sym


def _coerce_json(v):
    """psycopg2 may hand back JSONB as dict already, or as text. Normalise to obj."""
    if v is None:
        return {}
    if isinstance(v, (dict, list)):
        return v
    try:
        import json as _j
        return _j.loads(v)
    except Exception:
        return {}







































_HTML_NO_CACHE = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
}


def _serve_html_page(filename: str) -> HTMLResponse:
    """Serve a repo HTML page with build stamp + no-cache headers (avoid stale cockpit)."""
    import os as _os
    _path = _os.path.join(_os.path.dirname(__file__), filename)
    with open(_path, encoding="utf-8") as _f:
        html = _f.read()
    meta = _deploy_meta()
    short = meta.get("build_id") or meta.get("git_sha_short") or "dev"
    stamp = f'<meta name="ghost-build" content="{short}">'
    import re as _re
    if not _re.search(r'<meta\s+name="ghost-build"', html):
        html = html.replace("<head>", "<head>\n  " + stamp, 1)
    else:
        html = _re.sub(
            r'<meta name="ghost-build" content="[^"]*">',
            stamp,
            html,
            count=1,
        )
    return HTMLResponse(html, headers=_HTML_NO_CACHE)


@APP.get("/cockpit", include_in_schema=False)
def cockpit():
    return _serve_html_page("cockpit.html")


@APP.get("/picks", include_in_schema=False)
def picks_page():
    """Simplified consumer picks page (checklist-confidence rebuild).

    Four tabs -- Today / My stocks / Record / System -- reading the
    transparent checklist confidence at /api/ghost/checklist/*, in place of
    the 13-tab operator console this route served through PR #86-#161. The
    full operator console moved to /console (/ redirects here via
    portfolio_routes).
    """
    return _serve_html_page("picks.html")


@APP.get("/console", include_in_schema=False)
def console_page():
    """Full operator console (13-section Liquid Glass dashboard, PR #86).

    Kept for the operator surface -- cron triggers, contract-70 views,
    Hunter board -- after /picks became the simple consumer page. Without
    this route ghost_console.html is unreachable.
    """
    return _serve_html_page("ghost_console.html")


@APP.get("/studios", include_in_schema=False)
def studios_page():
    """Studio booking management display — Pink/Retro/Red Studio cards."""
    return _serve_html_page("studios.html")


# Tiny inline ghost favicon (SVG). PR #92: browsers auto-request /favicon.ico on
# every page load; without this route that request 404s (flagged in the launch
# review). Served as an SVG data-equivalent with long cache so it costs nothing.
_FAVICON_SVG = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'>"
    "<rect width='32' height='32' rx='8' fill='#0b1424'/>"
    "<text x='16' y='23' font-size='20' text-anchor='middle' fill='#5eead4' "
    "font-family='Arial'>G</text></svg>"
)


@APP.get("/favicon.ico", include_in_schema=False)
@APP.get("/favicon.svg", include_in_schema=False)
def favicon():
    """Serve a small ghost favicon so /favicon.ico no longer 404s."""
    return Response(
        content=_FAVICON_SVG,
        media_type="image/svg+xml",
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ────────────────────────────────────────────────────────────────
# /admin — cookie-login operator console (PR #28)
# ────────────────────────────────────────────────────────────────
# Replaced HTTP Basic Auth (PR #23) which rendered blank on production —
# browsers/edge proxies mishandle the 401 Basic challenge. Cookie login is
# a plain HTML form → no browser auth dialog, no proxy quirks. The cookie
# is an HMAC-signed {expiry}.{sig} token so it can't be forged client-side.
_ADMIN_COOKIE = "gp_admin"
_ADMIN_TTL_S = 28800  # 8 hours


def _admin_cookie_key() -> str:
    """HMAC key for the admin cookie (U61).

    GHOST_ADMIN_COOKIE_KEY when set, so the cookie-signing key is not the same
    value as the CRON_SECRET login credential; falls back to CRON_SECRET so
    existing deployments (and live sessions) keep working until it is set.
    """
    return os.environ.get("GHOST_ADMIN_COOKIE_KEY", "").strip() or os.environ.get("CRON_SECRET", "")


def _admin_mint_token(ttl_s: int = _ADMIN_TTL_S) -> str:
    key = _admin_cookie_key()
    exp = str(int(time.time()) + ttl_s)
    sig = hmac.new(key.encode("utf-8"), exp.encode("utf-8"), "sha256").hexdigest()
    return exp + "." + sig


def _admin_token_valid(token: str) -> bool:
    """True if the cookie token is a non-expired, correctly-signed value.

    Dev mode (no CRON_SECRET) requires explicit GHOST_DEV_MODE=1 — mirrors
    _cron_ok semantics. Without the flag, an unset secret fails CLOSED so a
    deploy on any platform (not just Railway, whose boot guard refuses to
    start) never exposes /admin, /api/portfolio, or /api/my-picks.
    """
    secret = os.environ.get("CRON_SECRET", "")
    if not secret:
        return os.getenv("GHOST_DEV_MODE", "").strip().lower() in ("1", "true", "yes", "on")
    if not token or "." not in token:
        return False
    try:
        exp_str, sig = token.rsplit(".", 1)
        if int(exp_str) < int(time.time()):
            return False
        expected = hmac.new(_admin_cookie_key().encode("utf-8"), exp_str.encode("utf-8"), "sha256").hexdigest()
        return hmac.compare_digest(sig, expected)
    except Exception:
        return False


_ADMIN_LOGIN_HTML = """<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Ghost Protocol — Admin Login</title>
<style>*{margin:0;padding:0;box-sizing:border-box}body{background:#0a0a0a;color:#fff;
font-family:-apple-system,BlinkMacSystemFont,'SF Pro Text',sans-serif;min-height:100vh;
display:flex;align-items:center;justify-content:center}
.box{background:#111;border:1px solid #1e1e1e;border-radius:14px;padding:32px;width:340px;max-width:90vw}
.logo{font-size:16px;font-weight:800;letter-spacing:2px;margin-bottom:6px}.logo span{color:#ff3b3b}
.sub{font-size:12px;color:#666;margin-bottom:20px}
input{width:100%;background:#0a0a0a;border:1px solid #2a2a2a;color:#fff;padding:11px 12px;
border-radius:8px;font-size:14px;font-family:ui-monospace,Menlo,monospace;margin-bottom:12px}
button{width:100%;background:#ff3b3b;color:#fff;border:none;padding:11px;border-radius:8px;
font-size:13px;font-weight:700;letter-spacing:.5px;cursor:pointer}button:hover{background:#e03333}
.err{color:#ff3b3b;font-size:12px;min-height:16px;margin-top:10px}</style></head><body>
<div class="box"><div class="logo">&#128123; GHOST <span>ADMIN</span></div>
<div class="sub">Enter the cron secret to access the operator console.</div>
<input type="password" id="secret" placeholder="CRON_SECRET" autocomplete="off" autofocus
onkeydown="if(event.key==='Enter')doLogin()">
<button onclick="doLogin()">Sign in</button><div class="err" id="err"></div></div>
<script>
async function doLogin(){
  var s=document.getElementById('secret').value||'';
  var e=document.getElementById('err');e.textContent='Signing in...';
  try{
    var r=await fetch('/admin/login',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({secret:s})});
    if(r.ok){location.reload();}
    else{e.textContent='Wrong secret. Try again.';}
  }catch(_){e.textContent='Network error.';}
}
</script></body></html>"""




# /admin/login sits outside the /api/* rate-limit middleware, so it needs its
# own throttle — the admin secret is the whole security boundary and must not
# be brute-forceable online.
_LOGIN_ATTEMPTS = _collections.defaultdict(_collections.deque)  # ip -> deque[ts]
_LOGIN_ATTEMPTS_LOCK = threading.Lock()


def _login_throttled(ip: str) -> bool:
    """True if this IP exceeded LOGIN_ATTEMPTS_PER_MIN (default 5) in 60s."""
    try:
        limit = max(1, int(os.getenv("LOGIN_ATTEMPTS_PER_MIN", "5")))
    except Exception:
        limit = 5
    now = time.time()
    with _LOGIN_ATTEMPTS_LOCK:
        dq = _LOGIN_ATTEMPTS[ip]
        cutoff = now - 60
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= limit:
            return True
        dq.append(now)
        if len(_LOGIN_ATTEMPTS) > 4096:
            for _k in [k for k, v in list(_LOGIN_ATTEMPTS.items()) if not v]:
                _LOGIN_ATTEMPTS.pop(_k, None)
    return False






if os.path.exists("static"):
    APP.mount("/static", StaticFiles(directory="static"), name="static")

# ════════════════════════════════════════════════════════════
# GHOST v3 ENDPOINTS — Backtested signal engine
# ════════════════════════════════════════════════════════════

def _v3_system_health(model_status: dict) -> dict:
    """Aggregate, DB-cheap system health (audit). Composes engine heartbeat,
    kill-condition + pause state, model coverage, recent activity and realized
    P&L into one snapshot with a healthy/degraded/critical roll-up. Every block
    is independently guarded so a single failure degrades gracefully rather than
    500-ing the status endpoint."""
    now = int(time.time())
    issues = []

    db_ok = True
    try:
        with db_conn() as c:
            c.cursor().execute("SELECT 1")
    except Exception:
        db_ok = False
        issues.append("db_unreachable")

    cycle = {"ts": None, "saved": None, "scanned": None, "age_min": None,
             "skips": None, "no_price": None, "no_v3_model": None}
    try:
        import json as _v3j
        with db_conn() as c:
            cur = c.cursor()
            cur.execute(
                "SELECT key,val FROM ghost_state WHERE key IN "
                "('last_prediction_cycle_ts','last_prediction_cycle_saved','last_prediction_cycle_scanned','last_prediction_cycle_skips')")
            kv = {k: v for k, v in cur.fetchall()}
        if kv.get("last_prediction_cycle_ts"):
            cycle["ts"] = int(kv["last_prediction_cycle_ts"])
            cycle["age_min"] = int((now - cycle["ts"]) / 60)
        if kv.get("last_prediction_cycle_saved") is not None:
            cycle["saved"] = int(kv["last_prediction_cycle_saved"])
        if kv.get("last_prediction_cycle_scanned") is not None:
            cycle["scanned"] = int(kv["last_prediction_cycle_scanned"])
        if kv.get("last_prediction_cycle_skips"):
            try:
                _skips = _v3j.loads(kv["last_prediction_cycle_skips"])
                if isinstance(_skips, dict):
                    cycle["skips"] = _skips
                    cycle["no_price"] = int(_skips.get("no_price", 0))
                    cycle["no_v3_model"] = int(_skips.get("no_v3_model", 0))
            except Exception:
                pass
    except Exception:
        pass

    pause = {"paused": False}
    try:
        from core.prediction import engine_pause_state
        pause = engine_pause_state()
    except Exception:
        pass
    if pause.get("paused"):
        issues.append("engine_paused")

    kill = {"enabled": None, "any_triggered": None, "resolved_available": None}
    try:
        from core.prediction import evaluate_kill_conditions
        ev = evaluate_kill_conditions()
        kill = {"enabled": ev.get("enabled"), "any_triggered": ev.get("any_triggered"),
                "resolved_available": ev.get("resolved_available")}
        if ev.get("any_triggered"):
            issues.append("kill_condition_triggered")
    except Exception:
        pass

    trained = bool(model_status.get("trained"))
    if not trained:
        issues.append("no_model")
    min_models = max(1, int(os.getenv("MODEL_COVERAGE_MIN_MODELS", "3")))
    loaded = int(model_status.get("models", 0)) if trained else 0
    expected = sorted({sym for sym, _atype in _v3_train_collect_symbols()})
    missing_models = [sym for sym in expected if sym not in (model_status.get("symbols") or {})]
    if missing_models:
        issues.append("watchlist_models_missing")
    if loaded < min_models:
        issues.append("coverage_below_floor")

    watchlist_syms = expected or ["WOLF"]
    activity = {"open": None, "resolved_24h": None}
    pnl = None
    try:
        with db_conn() as c:
            cur = c.cursor()
            cur.execute(
                "SELECT COUNT(*) FROM predictions WHERE symbol = ANY(%s) "
                "AND outcome IS NULL AND expires_at > %s",
                (watchlist_syms, now),
            )
            activity["open"] = int(cur.fetchone()[0])
            cur.execute(
                "SELECT COUNT(*) FROM predictions WHERE symbol = ANY(%s) AND resolved_at >= %s",
                (watchlist_syms, now - 86400),
            )
            activity["resolved_24h"] = int(cur.fetchone()[0])
            cur.execute(
                "SELECT resolved_at,symbol,outcome,pnl_pct,entry_price,exit_price FROM predictions "
                "WHERE symbol = ANY(%s) AND id >= %s AND outcome IS NOT NULL AND pnl_pct IS NOT NULL "
                "AND " + NON_RESEARCH_WHERE + " "
                "ORDER BY resolved_at ASC NULLS LAST, id ASC",
                (watchlist_syms, _V32_ERA_MIN_ID),
            )
            rows = cur.fetchall()
        from core.pnl import realized_pnl
        trades = [{"resolved_at": r[0], "symbol": r[1], "outcome": r[2],
                   "pnl_pct": float(r[3]) if r[3] is not None else None,
                   "entry_price": r[4], "exit_price": r[5]} for r in rows]
        full = realized_pnl(trades)
        pnl = {k: full[k] for k in ("count", "wins", "losses", "win_rate",
                                    "realized_pnl_usd", "total_return_pct",
                                    "profit_factor", "max_drawdown_pct")}
    except Exception:
        pass

    if not db_ok or not trained:
        status = "critical"
    elif issues:
        status = "degraded"
    else:
        status = "healthy"

    return {
        "status": status,
        "issues": issues,
        "db_ok": db_ok,
        "engine": {
            "last_cycle": cycle,
            "paused": bool(pause.get("paused")),
            "pause_reason": pause.get("reason"),
            "pause_auto_resume_at": pause.get("auto_resume_at"),
        },
        "kill": kill,
        "coverage": {
            "loaded_models": loaded,
            "min_models_floor": min_models,
            "below_floor": loaded < min_models,
            "expected_symbols": expected,
            "missing_models": missing_models,
        },
        "activity": activity,
        "pnl": pnl,
        "checked_at": now,
    }






















def _cockpit_cached_db_payload():
    """
    Stats + direction + activity in one DB connection; v3 JSON cached with them.
    Health and regime stay fresh per request. TTL: COCKPIT_CONTEXT_CACHE_SEC (0 = off).
    """
    ttl = float(os.getenv("COCKPIT_CONTEXT_CACHE_SEC", "8"))
    now = time.time()
    if (
        ttl > 0
        and _COCKPIT_DB_CACHE["stats"] is not None
        and (now - _COCKPIT_DB_CACHE["t"]) < ttl
    ):
        return (
            _COCKPIT_DB_CACHE["stats"],
            _COCKPIT_DB_CACHE["direction"],
            _COCKPIT_DB_CACHE["v3"],
            _COCKPIT_DB_CACHE["activity"],
        )
    with db_conn() as conn:
        cur = conn.cursor()
        stats = _compute_get_stats(cur)
        direction = compute_stats_by_direction(cur)
        activity = _cockpit_activity_on_cursor(cur)
    v3 = v3_status()
    if ttl > 0:
        _COCKPIT_DB_CACHE["t"] = now
        _COCKPIT_DB_CACHE["stats"] = stats
        _COCKPIT_DB_CACHE["direction"] = direction
        _COCKPIT_DB_CACHE["v3"] = v3
        _COCKPIT_DB_CACHE["activity"] = activity
    return stats, direction, v3, activity


@APP.get("/api/cockpit/context", include_in_schema=False)
def cockpit_context():
    """Single fetch for /cockpit: health, stats, direction, regime, v3, activity summary."""
    try:
        stats, direction, v3, activity = _cockpit_cached_db_payload()
        # WOLF-only mode: regime gate is a no-op.
        regime = {"ok": True, "block_crypto_buys": False, "reduce_size": False, "reason": "", "btc_24h_pct": 0.0}
        # P1-3: circuit breaker status for cockpit visibility
        cb_status = {}
        try:
            from core.circuit_breaker import all_breaker_status
            cb_status = all_breaker_status()
        except Exception:
            pass
        # P3: degraded mode status
        degraded = {}
        try:
            from core.degraded_mode import check_degraded
            degraded = check_degraded()
        except Exception:
            pass
        # P3: latency SLO summary
        latency = {}
        try:
            from core.latency_slo import all_stats
            latency = all_stats()
        except Exception:
            pass
        return {
            "ok": True,
            # Polled every 60 s by every open cockpit: shared 60 s cache, so
            # viewers never multiply provider probes (F28).
            "health": health_cached(),
            "stats": stats,
            "direction": direction,
            "regime": regime,
            "v3": v3,
            "activity": activity,
            "deploy": _deploy_meta(),
            "circuit_breakers": cb_status,
            "degraded": degraded,
            "latency": latency.get("overall", {}),
        }
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:120]}, status_code=500)


# P3-3 (audit): WebSocket live feed for cockpit — pushes price updates,
# squeeze alerts, and prediction changes without polling.
# Also provides an HTTP polling fallback (/api/cockpit/live) for when
# the websockets library isn't available in the deployment environment.
_WS_CLIENTS: set = set()


@APP.get("/api/cockpit/live", include_in_schema=False)
def cockpit_live_poll():
    """HTTP polling fallback for cockpit live data (WebSocket alternative).

    Returns the same payload the WebSocket would push on a ping, so the
    cockpit can use this when /ws/cockpit is unavailable (e.g. nixpacks
    build cache preventing websockets from installing).
    """
    payload = {"type": "pong", "ts": int(time.time())}
    try:
        from core.squeeze_monitor import get_squeeze_picks
        sp = get_squeeze_picks()
        payload["squeeze"] = {
            "picks": sp.get("picks", [])[:5],
            "radar_active": sp.get("radar_active"),
        }
    except Exception:
        payload["squeeze"] = {"error": "unavailable"}
    try:
        from core.prices import get_stock_price
        price = get_stock_price("WOLF")
        payload["wolf_price"] = price       # PR #77: canonical key
        payload["wol f_price"] = price      # legacy typo — remove after frontend migration
    except Exception:
        payload["wolf_price"] = None
        payload["wol f_price"] = None
    return payload


@APP.websocket("/ws/cockpit")
async def ws_cockpit(ws: WebSocket):
    await ws.accept()
    _WS_CLIENTS.add(ws)
    try:
        while True:
            try:
                data = await ws.receive_text()
                if data == "ping":
                    # Push a lightweight snapshot: latest squeeze picks + WOLF price
                    payload = {"type": "pong", "ts": int(time.time())}
                    try:
                        from core.squeeze_monitor import get_squeeze_picks
                        sp = get_squeeze_picks()
                        payload["squeeze"] = {
                            "picks": sp.get("picks", [])[:5],
                            "radar_active": sp.get("radar_active"),
                        }
                    except Exception:
                        payload["squeeze"] = {"error": "unavailable"}
                    try:
                        from core.prices import get_stock_price
                        price = get_stock_price("WOLF")
                        payload["wolf_price"] = price       # PR #77: canonical key
                        payload["wol f_price"] = price      # legacy typo
                    except Exception:
                        payload["wolf_price"] = None
                        payload["wol f_price"] = None
                    await ws.send_json(payload)
            except WebSocketDisconnect:
                break
            except Exception:
                await ws.send_json({"type": "error", "detail": "invalid message"})
    finally:
        _WS_CLIENTS.discard(ws)


async def _ws_broadcast(payload: dict) -> None:
    """Best-effort broadcast to all connected cockpit WebSocket clients."""
    dead: list = []
    for ws in list(_WS_CLIENTS):
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        _WS_CLIENTS.discard(ws)


def _v3_train_collect_symbols() -> list:
    """Collect symbols for v3 training from env + user portfolio."""
    from config.symbols import watchlist_symbol_pairs
    return watchlist_symbol_pairs(include_portfolio=True)


def _record_v3_train_state(**fields) -> None:
    """Write v3_train phase markers into ghost_state for /api/v3/train/last.

    Fields are keyed as last_v3_train_<name>; each call upserts only the
    provided fields so partial updates work across the train phases.
    """
    if not fields:
        return
    try:
        with db_conn() as conn:
            cur = conn.cursor()
            ensure_ghost_state(cur)
            for name, value in fields.items():
                cur.execute(
                    "INSERT INTO ghost_state(key,val) VALUES(%s,%s) "
                    "ON CONFLICT(key) DO UPDATE SET val=EXCLUDED.val",
                    (f"last_v3_train_{name}", "" if value is None else str(value)),
                )
    except Exception as _e:
        LOGGER.warning("v3_train state write failed: " + str(_e)[:120])




# PR #19 deploy-version constant. Bump on every "did Railway pick up
# the new code?" PR so /api/_version reveals the truth in one curl.
_RUNNING_PR_VERSION = 168


def _deploy_meta() -> dict:
    """Railway-injected deploy metadata for cockpit/admin verification."""
    sha = os.getenv("RAILWAY_GIT_COMMIT_SHA", "unset")
    short = sha[:7] if sha and sha != "unset" else "unset"
    meta = {
        "git_sha": sha,
        "git_sha_short": short,
        "build_id": short if short != "unset" else f"pr-{_RUNNING_PR_VERSION}",
        "deploy_id": os.getenv("RAILWAY_DEPLOYMENT_ID", "unset"),
        "deploy_version_env": os.getenv("DEPLOY_VERSION", "unset"),
        "app_version": APP_VERSION,
        "_pr_version": _RUNNING_PR_VERSION,
    }
    try:
        from core.accuracy_contract import contract_summary
        meta["accuracy_contract"] = contract_summary()
    except Exception:
        pass
    return meta


@APP.get("/api/_version")
def deploy_version():
    """Return the running code version + Railway-injected git/deploy IDs.

    Lets the operator verify from a single curl whether the deployed
    container is running the expected commit. No auth required —
    nothing sensitive in the response.
    """
    return {
        "ok": True,
        "ts": int(time.time()),
        "endpoints_present": {
            "v3_train_force_param": True,    # PR #18
            "v3_train_last": True,            # PR #18
            "v3_train_sync": True,            # PR #19
            "diag_data_sources": True,        # PR #17
            "wolf_signal_alert_check": True,  # PR #8
        },
        **_deploy_meta(),
    }








# ── PR #130: endpoint groups split into api/routes_* modules ──
# Routers import at the very end so every helper they late-import already
# exists. Names are re-exported so wolf_app.<endpoint> imports, monkeypatch
# targets, and inspect.getsource contract tests keep working.
from api.routes_admin import router as _routes_admin_router  # noqa: E402
APP.include_router(_routes_admin_router)
from api.routes_admin import (  # noqa: E402,F401 — facade re-exports
    admin_page,
    admin_health,
    admin_login,
    admin_logout,
    admin_audit_log,
    admin_agent_workflow,
    delete_model,
    fix_stock_expiry,
    news_import,
    news_import_format,
    purge_crypto_junk,
    purge_ghost_portfolio,
    purge_test_predictions,
    admin_reset_breakers,
    admin_resume_engine,
    admin_shadow_cycle,
    admin_squeeze_resolve,
    admin_squeeze_scan,
    admin_symbol_universe,
    admin_telegram_dead_letter,
    admin_telegram_dead_letter_replay,
    diagnostics,
    clean_garbage,
    dedup_picks,
    migrate_outcomes,
    run_watchdog,
    test_alert,
)
from api.routes_ghost_system import router as _routes_ghost_system_router  # noqa: E402
APP.include_router(_routes_ghost_system_router)
from api.routes_ghost_system import (  # noqa: E402,F401 — facade re-exports
    ghost_blueprint_endpoint,
    ghost_contract_endpoint,
    ghost_doctrine_spec_endpoint,
    ghost_doctrine_symbol_endpoint,
    ghost_drift_endpoint,
    ghost_options_endpoint,
    ghost_regime_endpoint,
    ghost_score_spec_endpoint,
    ghost_sentiment_endpoint,
    watcher_summary_endpoint,
    watcher_snapshots_endpoint,
    watcher_contract_70_register_endpoint,
    watcher_contract_70_slices_endpoint,
    shadow_stats_endpoint,
    squeeze_daily_log_endpoint,
    squeeze_picks_endpoint,
    squeeze_status_endpoint,
    system_breakers_endpoint,
    system_degraded_endpoint,
    system_latency_endpoint,
    api_regime,
    api_objective,
    api_objective_report,
)
from api.routes_v3 import router as _routes_v3_router  # noqa: E402
APP.include_router(_routes_v3_router)
from api.routes_v3 import (  # noqa: E402,F401 — facade re-exports
    v3_backtest,
    v3_explain,
    v3_lineage,
    v3_status,
    v3_train,
    v3_train_last,
    v3_train_sync,
    retrain,
)
from api.routes_wolf_ops import router as _routes_wolf_ops_router  # noqa: E402
APP.include_router(_routes_wolf_ops_router)
from api.routes_wolf_ops import (  # noqa: E402,F401 — facade re-exports
    wolf_gate_status,
    wolf_gate_history,
    wolf_kill_status,
    wolf_pnl,
    wolf_daily_summary,
    wolf_pick_journal,
    wolf_perf_log_cycles,
    wolf_perf_log_cycle_detail,
    wolf_perf_log_events,
    wolf_perf_log_progress,
    wolf_perf_log_symbol,
    wolf_signal_alert_check,
    cron_signal_check,
)
from api.routes_data import router as _routes_data_router  # noqa: E402
APP.include_router(_routes_data_router)
from api.routes_data import (  # noqa: E402,F401 — facade re-exports
    get_big_movers,
    get_picks,
    get_history,
    get_news,
    get_schema,
    get_stats,
    get_stats_v32,
    get_stats_confidence_buckets,
    symbol_accuracy,
    telegram_status,
    coverage_status,
    db_probe,
    research_status_endpoint,
    debug_signal,
    get_market_session_endpoint,
    get_price_endpoint,
    trigger_predictions,
    trigger_morning_card,
    trigger_reconcile,
    get_daily_report,
    get_daily_report_logs,
    create_daily_report_snapshot,
)
from api.routes_studios import router as _routes_studios_router  # noqa: E402
APP.include_router(_routes_studios_router)
