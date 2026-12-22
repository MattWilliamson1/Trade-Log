"""One door to Yahoo Finance.

Every Yahoo request in the app goes through here, so network trouble is handled
the same way everywhere:

* Bulk downloads use a few threads (not one per ticker) and a longer timeout.
  A burst of dozens of parallel requests overwhelms a slow ISP resolver, and
  yfinance's default 10 s timeout then fails most of them ("curl: (28)
  Resolving timed out after 10000 milliseconds").
* An empty download is retried once with a fresh Yahoo cookie. A stale saved
  cookie (in %LOCALAPPDATA%\\py-yfinance) can make Yahoo answer with no rows
  and no error.
* Tickers that failed on a network error are retried once, one at a time.
* Every network failure is counted and remembered, so callers can avoid
  caching a failed result and tell the user "couldn't reach Yahoo" instead of
  yfinance's misleading "possibly delisted; no timezone found".

Everything that touches yfinance internals is guarded: if a yfinance release
renames them, the app falls back to plain yfinance behaviour.
"""

from __future__ import annotations

import re
import threading
import time

import pandas as pd
import yfinance as yf

TIMEOUT = 20        # seconds per request (yfinance's download default is 10)
MAX_THREADS = 4     # parallel tickers per bulk download
RETRIES = 1         # yfinance's own retry of transient network errors

Ticker = yf.Ticker

_NETWORK_RE = re.compile(
    r"timed?\s*out|timeout|resolv|dns|connection|connect|curl: \(\d+\)|"
    r"failed to perform|network|unreachable|ssl", re.I)
_RATE_RE = re.compile(r"rate.?limit|too many requests|\b429\b", re.I)

_lock = threading.Lock()
_fail_count = 0
_last_failure: dict | None = None   # {"at": epoch, "kind": ..., "detail": ...}


# ── Failure bookkeeping ──────────────────────────────────────────────────────

def classify(err) -> str | None:
    """'network', 'rate_limit' or None for an exception or error string."""
    text = f"{type(err).__name__}: {err}" if isinstance(err, BaseException) else str(err)
    if _RATE_RE.search(text):
        return "rate_limit"
    if _NETWORK_RE.search(text):
        return "network"
    return None


def _record(kind: str, detail: str) -> None:
    global _fail_count, _last_failure
    with _lock:
        _fail_count += 1
        _last_failure = {"at": time.time(), "kind": kind, "detail": detail[:300]}


def mark() -> int:
    """A point to compare against with failed_since()."""
    return _fail_count


def failed_since(point: int) -> bool:
    """True if any Yahoo network failure happened after mark() returned point."""
    return _fail_count > point


def last_failure(within_s: float = 180) -> dict | None:
    """The most recent network failure if it happened in the last within_s seconds."""
    f = _last_failure
    if f and time.time() - f["at"] <= within_s:
        return f
    return None


def failure_message(failure: dict | None = None) -> str | None:
    """Plain-English explanation of a failure, or None."""
    f = failure or last_failure()
    if not f:
        return None
    if f["kind"] == "rate_limit":
        return ("Yahoo Finance is rate-limiting this network (too many requests). "
                "Prices will come back after a short wait; a VPN or shared network "
                "makes this more likely.")
    return ("Couldn't reach Yahoo Finance (network or DNS timeout). Check the "
            "internet connection; if other sites load fine, switching DNS to "
            "1.1.1.1 or 8.8.8.8 often fixes it.")


# ── Hook yfinance's request path so Ticker.* failures are counted too ────────

def _install_request_hook() -> None:
    try:
        from yfinance.data import YfData
        orig = YfData._make_request
    except Exception:
        return
    if getattr(orig, "_yf_net_hooked", False):
        return

    def _make_request(self, *args, **kwargs):
        try:
            return orig(self, *args, **kwargs)
        except Exception as e:
            kind = classify(e)
            if kind:
                _record(kind, f"{type(e).__name__}: {e}")
            raise

    _make_request._yf_net_hooked = True
    try:
        YfData._make_request = _make_request
    except Exception:
        pass


def _configure() -> None:
    try:
        yf.config.network.retries = RETRIES
    except Exception:
        pass
    _install_request_hook()


_configure()


# ── Cookie reset ─────────────────────────────────────────────────────────────

def reset_cookie() -> None:
    """Forget Yahoo's saved cookie/crumb so the next request fetches new ones."""
    try:
        yf.cache.get_cookie_cache().store("curlCffi", None)
    except Exception:
        pass
    try:
        from yfinance.data import YfData
        data = YfData()                     # singleton
        with data._cookie_lock:
            data._cookie = None
            data._crumb = None
            try:
                data._session.cookies.clear()
            except Exception:
                pass
    except Exception:
        pass


# ── Download ─────────────────────────────────────────────────────────────────

def _errors_snapshot() -> dict:
    try:
        from yfinance import shared
        return dict(shared._ERRORS)
    except Exception:
        return {}


def _download_once(tickers, kwargs) -> tuple[pd.DataFrame, dict]:
    try:
        raw = yf.download(tickers, **kwargs)
        errors = _errors_snapshot()
    except Exception as e:
        raw, errors = None, {"*": f"{type(e).__name__}: {e}"}
    if raw is None:
        raw = pd.DataFrame()
    return raw, errors


def _network_failed(errors: dict) -> list[str]:
    return [t for t, err in errors.items() if classify(err)]


def _record_errors(errors: dict) -> None:
    for err in errors.values():
        kind = classify(err)
        if kind:
            _record(kind, str(err))
            return


def _ticker_list(tickers) -> list[str]:
    if isinstance(tickers, str):
        return [t for t in re.split(r"[\s,]+", tickers) if t]
    return list(tickers)


def download(tickers, **kwargs) -> pd.DataFrame:
    """yf.download with sane network settings, a retry, and failure tracking.

    Always returns a DataFrame (possibly empty), never None.
    """
    kwargs.setdefault("progress", False)
    kwargs.setdefault("timeout", TIMEOUT)
    threads = kwargs.get("threads", True)
    if threads is True or (isinstance(threads, int) and threads > MAX_THREADS):
        kwargs["threads"] = MAX_THREADS

    raw, errors = _download_once(tickers, kwargs)
    symbols = _ticker_list(tickers)

    if raw.empty:
        # Nothing at all: maybe a stale cookie, maybe the network. Retry once,
        # serially, with a fresh cookie.
        if not _network_failed(errors):
            reset_cookie()
        raw, errors = _download_once(tickers, {**kwargs, "threads": False})
        _record_errors(errors)
        return raw

    failed = _network_failed(errors)
    if failed and len(symbols) > 1 and isinstance(raw.columns, pd.MultiIndex):
        # Some tickers came back, some timed out: fetch just those again.
        retry_syms = [s for s in symbols if s.upper() in {f.upper() for f in failed}]
        raw2, errors2 = _download_once(retry_syms, {**kwargs, "threads": False})
        if not raw2.empty and isinstance(raw2.columns, pd.MultiIndex):
            lvl = 0 if kwargs.get("group_by") == "ticker" else 1
            names = {s.upper() for s in retry_syms}
            keep = raw.loc[:, [str(c).upper() not in names
                               for c in raw.columns.get_level_values(lvl)]]
            raw = pd.concat([keep, raw2], axis=1)
        _record_errors(errors2)
    elif failed:
        _record_errors(errors)
    return raw
