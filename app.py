import re
import os
import math
import time as _time_global
import uuid
import smtplib
import concurrent.futures
import threading
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import streamlit as st
import pandas as pd
import numpy as np
import yfinance as yf
import warnings as _warnings
# yfinance still passes inplace=True to pandas; pandas 3 warns on every
# download and floods the console window. Harmless — hide it.
_warnings.filterwarnings("ignore", message=r"The inplace keyword", module=r"yfinance(\.|$)")
try:
    # Every Yahoo request goes through yf_net: retries, a fresh cookie when a
    # download comes back empty, and a record of network failures.
    import yf_net
except Exception:                           # module missing on an old install
    import types as _types
    yf_net = _types.SimpleNamespace(
        download=yf.download, Ticker=yf.Ticker, MAX_THREADS=4,
        mark=lambda: 0, failed_since=lambda _p: False,
        last_failure=lambda within_s=180: None, failure_message=lambda f=None: None,
    )
import functools as _functools


class _YahooFailed(Exception):
    """Carries a result out of st.cache_data so it is returned but not cached."""
    def __init__(self, value):
        super().__init__("Yahoo request failed; result not cached")
        self.value = value


def yahoo_cache(**cache_kwargs):
    """st.cache_data for functions that call Yahoo, minus caching failures.

    Plain st.cache_data kept a timed-out fetch's empty result for the whole TTL
    (an hour for charts), so prices stayed missing long after the network was
    back. Here, if any Yahoo network failure happens during the call, the
    result is still returned but st.cache_data never stores it (it doesn't
    cache calls that raise), so the next rerun tries again.
    """
    def decorate(fn):
        @st.cache_data(**cache_kwargs)
        @_functools.wraps(fn)
        def _cached(*args, **kwargs):
            point = yf_net.mark()
            value = fn(*args, **kwargs)
            if yf_net.failed_since(point):
                raise _YahooFailed(value)
            return value

        @_functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return _cached(*args, **kwargs)
            except _YahooFailed as e:
                return e.value

        wrapper.clear = _cached.clear
        return wrapper
    return decorate
import plotly.graph_objects as go
from pathlib import Path
from db import init_db, get_connection, is_duplicate_trade, find_open_trade_id, find_open_trade_by_ticker_qty, find_open_trades_for_close
import db as _db
import ib_client as _ib_mod
try:
    import schwab_client as _schwab_mod
except Exception as _schwab_import_err:
    # The Schwab integration is optional. If its module (or a dependency) is
    # missing — e.g. a packaged build that didn't bundle schwab_client.py — the
    # whole app must still start so the user can reach Settings → Check for
    # updates and self-heal. The Broker Sync → Schwab tab handles _schwab_mod
    # being None gracefully.
    _schwab_mod = None
try:
    import fidelity_client as _fidelity_mod
except Exception:
    # Optional, same rationale as Schwab above — the Broker Sync → Fidelity tab
    # handles _fidelity_mod being None gracefully.
    _fidelity_mod = None
import updater as _upd
# An install brought up to date by an older updater has only the files that
# copy knew to fetch; a module listed since is absent until the next bump.
# Close the gap before the optional imports below go looking. getattr, not a
# direct call: a stale updater.py without the function must not stop startup.
try:
    getattr(_upd, "fetch_missing_source_files", lambda: [])()
except Exception:
    pass
try:
    import csv_smart as _csvs
except Exception:
    # Optional, same rationale as the broker clients above — the Smart CSV tab
    # checks for None and falls back to the fixed-header importer.
    _csvs = None
try:
    import tos_import as _tos
except Exception:
    # Optional — Data → File Import → thinkorswim says so when it's absent.
    _tos = None
try:
    import cloud_sync as _cloud
except Exception:
    # Optional — Settings → Cloud Sync says so when it's absent.
    _cloud = None
try:
    import reconcile as _recon
except Exception:
    # Optional — Broker Sync → Reconcile Open Positions says so when it's absent.
    _recon = None
try:
    import app_log as _alog
except Exception:
    # Optional — Settings → Log says so when it's absent.
    _alog = None


def applog(level: str, category: str, message: str, detail: str = "") -> None:
    """Record an event on Settings → Log. Never raises."""
    if _alog is not None:
        try:
            _alog.log(level, category, message, detail, dedupe=(level.upper() != "INFO"))
        except Exception:
            pass


def _guess_log_category(text: str) -> str:
    t = text.lower()
    for words, cat in ((("flex",), "Flex"), (("schwab",), "Schwab"), (("fidelity",), "Fidelity"),
                       (("ib ", "ib:", "tws", "gateway", "ib_insync"), "IB"),
                       (("cloud", "upload", "sync"), "Sync"), (("email",), "Email"),
                       (("csv", "xml", "import", "file"), "Import"), (("update",), "Update"),
                       (("trade",), "Trades")):
        if any(w in t for w in words):
            return cat
    return "App"


if _alog is not None and not getattr(_alog, "_app_started", False):
    _alog._app_started = True  # once per process; this file reruns constantly
    try:
        applog("INFO", "App", f"Trade Log v{_upd.get_local_version()} started")
    except Exception:
        pass

# Every red error box the app shows is also written to the log, so a student
# can send the log instead of a screenshot. Wrapped once per process (Streamlit
# re-executes this file on every rerun; the marker stops double-wrapping).
if _alog is not None and not getattr(st.error, "_tradelog_wrapped", False):
    _st_error_orig = st.error

    def _st_error_logged(body, *args, **kwargs):
        try:
            _txt = str(body)
            applog("ERROR", _guess_log_category(_txt), _txt)
        except Exception:
            pass
        return _st_error_orig(body, *args, **kwargs)

    _st_error_logged._tradelog_wrapped = True
    st.error = _st_error_logged

def _is_main_log() -> bool:
    """True while the main log is open (an older db.py has only that one)."""
    return getattr(_db, "is_main_log", lambda: True)()


def _cloud_on() -> bool:
    """Cloud Sync is for the main log only — hidden while another log is open."""
    return _cloud is not None and _is_main_log()


# The main log keeps its files beside the source, as it always has. Another
# log keeps them in its own folder: names are "<trade id>_<file>", and trade
# ids restart in every log, so a shared folder would mix them up.
_LOG_FILES_DIR = Path(__file__).parent if _is_main_log() else _db.data_dir()
ATTACHMENTS_DIR = _LOG_FILES_DIR / "attachments"
ATTACHMENTS_DIR.mkdir(exist_ok=True)

DEFAULT_SETTINGS = {
    "account_balance":      "0",
    "starting_equity":      "100000",
    "starting_date":        "",
    "pct_account_yellow":   "5",
    "pct_account_red":      "10",
    "stop_dist_unit":       "%",
    "stop_dist_yellow":     "5",
    "stop_dist_red":        "2",
    "euro_dates":           "0",   # legacy; superseded by date_format
    # `date_format` is deliberately NOT seeded here: seed_default_settings() runs
    # INSERT OR IGNORE on every startup, so seeding it would stamp "us" onto
    # existing databases and silently override a saved euro_dates preference.
    # resolve_date_format() falls back to euro_dates until the user saves once.
    "smtp_host":            "",
    "smtp_port":            "587",
    "smtp_user":            "",
    "smtp_pass":            "",
    "smtp_to":              "",
    "email_threshold_days": "5",
    "email_last_sent":      "",
    # App mode
    "app_mode":             "demo",  # "demo" | "live"
    # Commission defaults
    "default_commission":   "0",     # flat commission per trade (stocks)
    "options_commission":   "0.65",  # per contract
    "futures_commission":   "2.25",  # per contract
    # Currency
    "native_currency":      "USD",   # see NATIVE_CURRENCIES
    "currency_mode":        "0",     # 0 = USD only, 1 = show native currency
    # Row color coding
    "row_color_enabled":    "0",
    "row_color_style":      "text",   # "text" | "row"
    "color_open_profit":    "#2ecc71",
    "color_open_loss":      "#e74c3c",
    "color_closed_profit":  "#27ae60",
    "color_closed_loss":    "#c0392b",
    # Broker selection
    "broker":               "ib",   # "ib" | "schwab" | "fidelity"
    # Interactive Brokers
    "ib_host":              "127.0.0.1",
    "ib_port":              "7497",
    "ib_client_id":         "1",
    "ib_use_live_prices":   "0",
    "ib_auto_sync_balance": "0",
    "ib_auto_sync_stops":   "0",
    "ib_auto_connect":      "0",
    # Charles Schwab
    "schwab_app_key":           "",
    "schwab_secret":            "",
    "schwab_callback":          "https://127.0.0.1:8182",
    "schwab_account_number":    "",
    # JSON {schwab account number: Trade Log account name} — Schwab's API doesn't
    # expose the nicknames set on schwab.com, so the mapping is kept locally.
    "schwab_account_aliases":   "{}",
    # Theme
    "app_theme":            "ocean_dark",
    # Compact (high-density) layout — see COMPACT_CSS
    "compact_mode":         "0",
    # Onboarding / guided setup tour ("1" once completed or skipped)
    "onboarding_done":      "0",
}

# ── App themes ────────────────────────────────────────────────────────────────
THEMES: dict[str, dict] = {
    "ocean_dark": {
        "label":          "🌊  Ocean Dark",
        "bg_main":        "#131929",
        "bg_sidebar":     "#1a2236",
        "bg_card":        "#1e2a40",
        "bg_input":       "#131929",
        "bg_select":      "#252a36",
        "bg_expander":    "#1a2236",
        "bg_menu":        "#1e222d",
        "bg_form":        "#1a2236",
        "border":         "#252f45",
        "border_input":   "#2e3a50",
        "accent":         "#4e8ef7",
        "text_primary":   "#c8cfe0",
        "text_secondary": "#8fa4c8",
        "text_dim":       "#7a90b0",
        "text_heading":   "#c8cfe0",
        "text_metric":    "#e0e8f5",
        "hr":             "#252f45",
        "tag_bg":         "#363c48",
        "nav_hover_bg":   "#1f2d46",
        "nav_hover_text": "#c8cfe0",
        "nav_active_bg":  "#1e3566",
        "nav_active_text":"#ffffff",
        "option_hover":   "#30363f",
        "chart_bg":       "#1e2535",
        "chart_grid":     "#2e3a50",
        "chart_font":     "#c8cfe0",
        "chart_legend":   "#252d3f",
        "chart_legend_font": "#c8cfe0",
    },
    "midnight": {
        "label":          "🌑  Midnight",
        "bg_main":        "#0a0a0f",
        "bg_sidebar":     "#111118",
        "bg_card":        "#16161f",
        "bg_input":       "#0a0a0f",
        "bg_select":      "#1c1c27",
        "bg_expander":    "#111118",
        "bg_menu":        "#16161f",
        "bg_form":        "#111118",
        "border":         "#2a2a3d",
        "border_input":   "#2a2a3d",
        "accent":         "#9b59b6",
        "text_primary":   "#d4d4e8",
        "text_secondary": "#8888aa",
        "text_dim":       "#666688",
        "text_heading":   "#d4d4e8",
        "text_metric":    "#e8e8f5",
        "hr":             "#2a2a3d",
        "tag_bg":         "#2a2a3d",
        "nav_hover_bg":   "#1e1e2e",
        "nav_hover_text": "#d4d4e8",
        "nav_active_bg":  "#2d1b69",
        "nav_active_text":"#bb86fc",
        "option_hover":   "#252535",
        "chart_bg":       "#0f0f18",
        "chart_grid":     "#2a2a3d",
        "chart_font":     "#d4d4e8",
        "chart_legend":   "#16161f",
        "chart_legend_font": "#d4d4e8",
    },
    "forest": {
        "label":          "🌲  Forest",
        "bg_main":        "#0d1a0f",
        "bg_sidebar":     "#122016",
        "bg_card":        "#172a1c",
        "bg_input":       "#0d1a0f",
        "bg_select":      "#1c2d20",
        "bg_expander":    "#122016",
        "bg_menu":        "#172a1c",
        "bg_form":        "#122016",
        "border":         "#1e3d25",
        "border_input":   "#2a4d32",
        "accent":         "#2ecc71",
        "text_primary":   "#c0d8c4",
        "text_secondary": "#7aa880",
        "text_dim":       "#5a8860",
        "text_heading":   "#c0d8c4",
        "text_metric":    "#d8f0dc",
        "hr":             "#1e3d25",
        "tag_bg":         "#1e3d25",
        "nav_hover_bg":   "#1a3020",
        "nav_hover_text": "#c0d8c4",
        "nav_active_bg":  "#0d3318",
        "nav_active_text":"#2ecc71",
        "option_hover":   "#1c321e",
        "chart_bg":       "#0f1f12",
        "chart_grid":     "#1e3d25",
        "chart_font":     "#c0d8c4",
        "chart_legend":   "#172a1c",
        "chart_legend_font": "#c0d8c4",
    },
    "light": {
        "label":          "☀️  Light",
        "bg_main":        "#f5f7fa",
        "bg_sidebar":     "#e8ecf4",
        "bg_card":        "#ffffff",
        "bg_input":       "#ffffff",
        "bg_select":      "#ffffff",
        "bg_expander":    "#ffffff",
        "bg_menu":        "#ffffff",
        "bg_form":        "#ffffff",
        "border":         "#d0d8e8",
        "border_input":   "#c0ccd8",
        "accent":         "#2563eb",
        "text_primary":   "#1a1f2e",
        "text_secondary": "#4a5568",
        "text_dim":       "#6b7280",
        "text_heading":   "#1a1f2e",
        "text_metric":    "#1a1f2e",
        "hr":             "#d0d8e8",
        "tag_bg":         "#e2e8f0",
        "nav_hover_bg":   "#dde5f0",
        "nav_hover_text": "#1a1f2e",
        "nav_active_bg":  "#dbeafe",
        "nav_active_text":"#1e40af",
        "option_hover":   "#f0f4ff",
        "chart_bg":       "#ffffff",
        "chart_grid":     "#e2e8f0",
        "chart_font":     "#1a1f2e",
        "chart_legend":   "#f8fafc",
        "chart_legend_font": "#1a1f2e",
    },
    "warm_sand": {
        "label":          "🏖️  Warm Sand",
        "bg_main":        "#faf7f0",
        "bg_sidebar":     "#f0ebe0",
        "bg_card":        "#fffdf7",
        "bg_input":       "#fffdf7",
        "bg_select":      "#fffdf7",
        "bg_expander":    "#fdf9f2",
        "bg_menu":        "#fffdf7",
        "bg_form":        "#fdf9f2",
        "border":         "#ddd0bc",
        "border_input":   "#c8b89a",
        "accent":         "#c0622a",
        "text_primary":   "#3d2c1a",
        "text_secondary": "#6b5040",
        "text_dim":       "#8a7060",
        "text_heading":   "#3d2c1a",
        "text_metric":    "#2a1c0a",
        "hr":             "#ddd0bc",
        "tag_bg":         "#ede0cc",
        "nav_hover_bg":   "#e8dcc8",
        "nav_hover_text": "#3d2c1a",
        "nav_active_bg":  "#fde8cc",
        "nav_active_text":"#c0622a",
        "option_hover":   "#f5ede0",
        "chart_bg":       "#fdf9f2",
        "chart_grid":     "#e8dcc8",
        "chart_font":     "#3d2c1a",
        "chart_legend":   "#f5efe0",
        "chart_legend_font": "#3d2c1a",
    },
}

DEFAULT_COLS = [
    "Entry Date", "Ticker", "Quantity", "Entry Price", "Live Price",
    "P&L", "Unrealized P&L %", "Open Risk", "Opening Risk", "% of Account", "Tags",
]
ALL_COLS = [
    "Trade ID", "Status", "Instrument", "Entry Date", "Ticker", "Quantity",
    "Entry Price", "Exit Date", "Exit Price", "Live Price", "P&L",
    "Position Value", "Tags", "Stop Loss", "Notes", "Earnings",
    "Opening Stop", "Current Stop",
    "Days in Trade", "Ann. P&L",
    "Entry Value", "Current Value", "% of Account",
    "Realized P&L $", "Realized P&L %", "Unrealized P&L %", "Unrealized Ann. Return %", "Acct P&L %",
    "Day's Change", "Day Change %", "Day P&L", "Day P&L %",
    "Locked-in Profit", "Open Risk", "Opening Risk",
    "Stop Dist $", "Stop Dist %", "Stop Dist ATR",
    "Sector", "Industry", "Beta", "Correlation",
    # Options / Futures
    "Contract", "Leg", "Expiration", "Strike", "Option Type", "Multiplier", "Spread Group", "Spread Type",
    # Options Greeks (IB)
    "Underlying", "Delta", "Theta",
    # Multi-currency
    "P&L (Native)", "Entry (Native)", "Exit (Native)", "FX Rate Entry",
    # Trade costs
    "Commission",
    # Annualized return
    "Ann. Return %",
]

PRESET_STOCK = [
    "Trade ID", "Status", "Instrument", "Entry Date", "Ticker", "Quantity",
    "Entry Price", "Exit Date", "Exit Price", "Live Price", "P&L",
    "Current Stop", "Open Risk", "% of Account",
]
PRESET_OPTIONS = [
    "Trade ID", "Status", "Instrument", "Underlying", "Expiration", "Strike",
    "Quantity", "Entry Price", "Live Price", "P&L", "% of Account", "Delta", "Theta",
]

# Header tooltips for the trade table (shown via the ⓘ on each column header).
COLUMN_HELP = {
    "Trade ID":         "Internal ID of the trade record.",
    "Status":           "Open if the trade has no exit yet, otherwise Closed.",
    "Instrument":       "Stock, Option or Future — or Spread / Option Roll for a collapsed group of legs.",
    "Entry Date":       "Date the position was opened.",
    "Ticker":           "Symbol traded (the OCC symbol for options).",
    "Quantity":         "Shares or contracts held.",
    "Entry Price":      "Price paid (or received, for shorts) per share/contract, adjusted for dividends received.",
    "Exit Date":        "Date the position was closed. Blank while open.",
    "Exit Price":       "Price per share/contract at exit. Blank while open.",
    "Live Price":       "Latest market price from the last price refresh.",
    "P&L":              "Profit or loss in dollars, including dividends. Uses the live price for open trades and the exit price for closed ones.",
    "Position Value":   "Cost of the position at entry: quantity × entry price × multiplier.",
    "Tags":             "Tags assigned to the trade.",
    "Stop Loss":        "Stop currently in force (current stop, or opening stop if none), or 'No Stop'.",
    "Notes":            "Your notes on the trade.",
    "Earnings":         "Next earnings date — your manual entry, otherwise fetched automatically for open trades.",
    "Opening Stop":     "Stop set when the trade was entered. Never changes.",
    "Current Stop":     "Stop as it stands now. ▲ marks a trailing stop and its trail amount.",
    "Days in Trade":    "Days held — to today for open trades, to the exit date for closed ones.",
    "Ann. P&L":         "Dollar P&L scaled to a full year: P&L ÷ days held × 365.",
    "Entry Value":      "Cost of the position at entry: quantity × entry price × multiplier.",
    "Current Value":    "Market value now (live price) for open trades, or at exit for closed ones.",
    "% of Account":     "Position size as a share of account balance — market value for stocks, max possible loss for options (∞ = unlimited).",
    "Realized P&L $":   "Locked-in dollar P&L on closed trades.",
    "Realized P&L %":   "Percent return from entry to exit on closed trades.",
    "Unrealized P&L %": "Percent gain/loss on open trades from the dividend-adjusted entry price to the live price.",
    "Unrealized Ann. Return %": "Unrealized P&L % scaled to a full year based on days held.",
    "Acct P&L %":       "P&L as a percent of your account balance.",
    "Day's Change":     "Per-share price change today versus yesterday's close.",
    "Day Change %":     "Today's price change as a percent of yesterday's close.",
    "Day P&L":          "Dollar P&L from today's move on this position.",
    "Day P&L %":        "Today's dollar P&L as a percent of the position's entry value.",
    "Locked-in Profit": "Profit guaranteed if the current (or trailing) stop is hit: (stop − entry) × quantity. Negative means a loss is still at risk.",
    "Open Risk":        "How much of your current P&L you would give back if stopped out now: P&L − locked-in profit.",
    "Opening Risk":     "Dollars at risk when the trade was opened: quantity × |entry − opening stop|.",
    "Stop Dist $":      "Distance from the live price down to the stop, in dollars per share.",
    "Stop Dist %":      "Distance from the live price down to the stop, as a percent of the live price.",
    "Stop Dist ATR":    "Distance from the live price to the stop, measured in 14-day ATRs.",
    "Sector":           "Company sector.",
    "Industry":         "Company industry.",
    "Beta":             "Volatility relative to the overall market (1.0 = moves with the market).",
    "Correlation":      "Correlation of the ticker's returns with SPY (1 = moves in lockstep).",
    "Contract":         "Full contract description for options and futures.",
    "Leg":              "Label for this leg within a spread.",
    "Expiration":       "Option or future expiration date.",
    "Strike":           "Option strike price.",
    "Option Type":      "Call or Put.",
    "Multiplier":       "Contract multiplier (100 for standard equity options, 1 for stock).",
    "Spread Group":     "ID shared by the legs of the same spread.",
    "Spread Type":      "Spread structure, e.g. Vertical or Iron Condor.",
    "Underlying":       "Underlying symbol for options; the ticker itself for stock.",
    "Delta":            "Position delta — dollar change in value per $1 move in the underlying.",
    "Theta":            "Position theta — dollars of time decay per day.",
    "P&L (Native)":     "P&L in the instrument's own trading currency.",
    "Entry (Native)":   "Entry price in the instrument's own trading currency.",
    "Exit (Native)":    "Exit price in the instrument's own trading currency.",
    "FX Rate Entry":    "Exchange rate to your base currency on the entry date.",
    "Commission":       "Commissions and fees paid on the trade.",
    "Ann. Return %":    "Percent return on cost scaled to a full year based on days held.",
}

# Group-by-ticker view: columns whose meaning changes when trades are rolled up.
POS_COLUMN_HELP = {
    **COLUMN_HELP,
    "Trade ID":      "Trade ID if the ticker has a single open trade, otherwise the number of open trades.",
    "Entry Date":    "Earliest entry date among this ticker's open trades.",
    "Quantity":      "Total open shares or contracts for this ticker.",
    "Entry Price":   "Weighted-average cost across this ticker's open trades.",
    "Days in Trade": "Days since the earliest open trade in this ticker was entered.",
    "Unrealized P&L %": "Total P&L as a percent of the total cost of this ticker's open trades.",
}


def column_help_config(cols, help_map=COLUMN_HELP) -> dict:
    """st.dataframe column_config that puts a tooltip on each column header."""
    return {c: st.column_config.Column(help=help_map[c]) for c in cols if c in help_map}


SECTOR_ETF_MAP = {
    "Technology":             "XLK",
    "Healthcare":             "XLV",
    "Health Care":            "XLV",
    "Financials":             "XLF",
    "Financial Services":     "XLF",
    "Consumer Cyclical":      "XLY",
    "Consumer Discretionary": "XLY",
    "Communication Services": "XLC",
    "Industrials":            "XLI",
    "Consumer Defensive":     "XLP",
    "Consumer Staples":       "XLP",
    "Energy":                 "XLE",
    "Utilities":              "XLU",
    "Basic Materials":        "XLB",
    "Materials":              "XLB",
    "Real Estate":            "XLRE",
}


# ── Format helpers ─────────────────────────────────────────────────────────────

# Date display formats. The key is what's stored in the `date_format` setting;
# older databases only carry the boolean `euro_dates`, which still maps in.
DATE_FORMATS = {
    "us":   ("%m/%d/%Y", "MM/DD/YYYY  (US)"),
    "euro": ("%d/%m/%Y", "DD/MM/YYYY  (Euro)"),
    "ymd":  ("%Y/%m/%d", "YYYY/MM/DD"),
}
DEFAULT_DATE_FORMAT = "us"


def resolve_date_format(settings_map) -> str:
    """Chosen format key, falling back to the legacy euro_dates boolean."""
    key = (settings_map.get("date_format") or "").strip().lower()
    if key in DATE_FORMATS:
        return key
    return "euro" if settings_map.get("euro_dates", "0") == "1" else DEFAULT_DATE_FORMAT


def fmt_date(date_str, fmt=DEFAULT_DATE_FORMAT) -> str:
    if date_str is None or pd.isna(date_str):
        return "—"
    d = pd.to_datetime(date_str)
    if isinstance(fmt, bool):                    # legacy euro=True/False callers
        fmt = "euro" if fmt else "us"
    return d.strftime(DATE_FORMATS.get(fmt, DATE_FORMATS[DEFAULT_DATE_FORMAT])[0])


def px_num(v) -> str:
    """A price as text, without the currency sign: two decimals from $1 up,
    and up to four under $1 so penny stocks don't all read as $0.00
    ($0.3823, $0.0035; $0.38 stays $0.38). Anything below $0.0001 shows up to
    eight decimals ($0.00005) rather than reading as 0."""
    f = float(v)
    a = abs(f)
    if a >= 1 or a == 0:
        return f"{f:,.2f}"
    if a < 0.0001:
        return f"{f:.8f}".rstrip("0")
    t = f"{f:.4f}".rstrip("0")
    if len(t.split(".")[1]) < 2:
        t = f"{f:.2f}"
    return t


def fmt_price(v) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "—"
    return f"${px_num(v)}"


def fmt_pnl(val) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return "—"
    return f"${val:,.2f}" if val >= 0 else f"-${abs(val):,.2f}"


def fmt_qty(v) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "—"
    f = float(v)
    # Whole numbers print clean (no trailing .0000); fractional shares keep up to
    # 4 decimals with trailing zeros stripped (e.g. 10.5, 0.3333).
    if f == int(f):
        return f"{int(f):,}"
    return f"{f:,.4f}".rstrip("0").rstrip(".")


def fmt_pct(v) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "—"
    return f"{v:.2f}%"


def fmt_signed_pct(v) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "—"
    return f"+{v:.2f}%" if v >= 0 else f"-{abs(v):.2f}%"


# How the Group-by-ticker view rolls a column up across a ticker's open legs.
# Anything not listed shows the legs' shared value, or "—" when they differ.
_POS_SUM_FMT = {
    "P&L": fmt_pnl, "Day P&L": fmt_pnl, "Locked-in Profit": fmt_pnl,
    "Open Risk": fmt_pnl, "Realized P&L $": fmt_pnl,
    "Position Value": fmt_price, "Entry Value": fmt_price, "Current Value": fmt_price,
    "Opening Risk": fmt_price, "Commission": fmt_price,
    "% of Account": fmt_pct, "Acct P&L %": fmt_signed_pct,
    "Delta": lambda v: fmt_num(v, 2), "Theta": lambda v: fmt_num(v, 2),
}


def _pos_cell_num(v):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    s = str(v).replace("$", "").replace(",", "").replace("%", "").replace("+", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def _pos_rollup(col: str, vals: list) -> str:
    present = [v for v in vals if v is not None and not (isinstance(v, float) and pd.isna(v))
               and str(v).strip() not in ("", "—", "nan", "None")]
    if not present:
        return "—"
    if col in _POS_SUM_FMT:
        if any(str(v) == "∞" for v in present):
            return "∞"
        nums = [_pos_cell_num(v) for v in present]
        nums = [n for n in nums if n is not None]
        return _POS_SUM_FMT[col](sum(nums)) if nums else "—"
    if col == "Days in Trade":
        nums = [_pos_cell_num(v) for v in present]
        nums = [n for n in nums if n is not None]
        return str(int(max(nums))) if nums else "—"
    if col == "Tags":
        tags = dict.fromkeys(t.strip() for v in present for t in str(v).split(",") if t.strip())
        return ", ".join(sorted(tags, key=str.lower)) or "—"
    uniq = list(dict.fromkeys(str(v) for v in present))
    return uniq[0] if len(uniq) == 1 else "—"


def _pos_weighted_stop(grp: pd.DataFrame, which: str) -> str | None:
    """One stop for a ticker built from several trades whose stops differ.

    Group by ticker rolls each column up to one value per ticker, and a text
    column whose trades disagree used to collapse to "—" — so a position added
    to at a higher stop showed no stop at all. The quantity-weighted average is
    the single stop that carries the same total risk ((entry − stop) × shares
    summed), and "≈" marks it as averaged. ``which``: "opening", "current", or
    "effective" (current, else opening — the Stop Loss column). Trades without
    a stop are left out; None when none of them has one.
    """
    num, den = 0.0, 0.0
    for _, r in grp.iterrows():
        if which == "effective" and not r.get("stop_enabled"):
            continue
        if which == "opening":
            v = r.get("opening_stop")
        elif which == "current":
            v = r.get("current_stop")
        else:
            v = r.get("current_stop")
            if v is None or pd.isna(v):
                v = r.get("opening_stop")
        q = r.get("quantity")
        if v is None or pd.isna(v) or not q or pd.isna(q):
            continue
        num += float(v) * abs(float(q))
        den += abs(float(q))
    return f"≈{fmt_price(num / den)}" if den else None


def fmt_num(v, decimals: int = 2) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "—"
    return f"{v:,.{decimals}f}"


# ── Instrument helpers ─────────────────────────────────────────────────────────

# IB exchange code → Yahoo Finance ticker suffix for non-US markets.
# US exchanges (NYSE, NASDAQ, ARCA, SMART, etc.) are omitted — no suffix needed.
_IB_EXCHANGE_TO_YF: dict[str, str] = {
    "IBIS":     ".DE",   # Xetra (Germany)
    "IBIS2":    ".DE",
    "FWB":      ".DE",   # Frankfurt
    "LSE":      ".L",    # London Stock Exchange
    "LSEETF":   ".L",
    "AEB":      ".AS",   # Euronext Amsterdam
    "SBF":      ".PA",   # Euronext Paris
    "BVME":     ".MI",   # Borsa Italiana
    "ENEXT.BE": ".BR",   # Euronext Brussels
    "VSE":      ".VI",   # Vienna
    "VIRTX":    ".SW",   # SIX Swiss Exchange
    "TSEJ":     ".T",    # Tokyo Stock Exchange
    "HKEX":     ".HK",   # Hong Kong
    "SEHK":     ".HK",
    "ASX":      ".AX",   # Australian Securities Exchange
    "NZX":      ".NZ",   # New Zealand Exchange
    "TSX":      ".TO",   # Toronto Stock Exchange
    "VENTURE":  ".V",    # TSX Venture
    "SGX":      ".SI",   # Singapore
    "KSE":      ".KS",   # Korea
}

# Dropdown options for the manual Add Trade form: (IB code, user-facing label).
# Sorted alphabetically by country. The empty-string entry represents US/default (no suffix).
_EXCHANGE_OPTIONS: list[tuple[str, str]] = [
    ("",          "— US / Default"),
    ("ASX",       "ASX - Australia"),
    ("VSE",       "VSE - Austria"),
    ("ENEXT.BE",  "ENEXT.BE - Belgium"),
    ("TSX",       "TSX - Canada"),
    ("VENTURE",   "VENTURE - Canada (TSX Venture)"),
    ("SBF",       "SBF - France"),
    ("IBIS",      "IBIS - Germany (Xetra)"),
    ("FWB",       "FWB - Germany (Frankfurt)"),
    ("HKEX",      "HKEX - Hong Kong"),
    ("BVME",      "BVME - Italy"),
    ("TSEJ",      "TSEJ - Japan"),
    ("AEB",       "AEB - Netherlands"),
    ("NZX",       "NZX - New Zealand"),
    ("SGX",       "SGX - Singapore"),
    ("KSE",       "KSE - South Korea"),
    ("VIRTX",     "VIRTX - Switzerland"),
    ("LSE",       "LSE - United Kingdom"),
]
_EXCHANGE_LABEL: dict[str, str] = {code: label for code, label in _EXCHANGE_OPTIONS}


def _yf_symbol(ticker: str, exchange: str = "") -> str:
    """Return the Yahoo Finance symbol for a ticker, appending the exchange suffix if needed."""
    suffix = _IB_EXCHANGE_TO_YF.get((exchange or "").upper().strip(), "")
    if suffix and not ticker.upper().endswith(suffix.upper()):
        return f"{ticker}{suffix}"
    return ticker


# Yahoo quotes a handful of markets in a currency *subunit* rather than the major
# unit — London in pence (GBp), Johannesburg in cents (ZAc), Tel Aviv in agorot
# (ILA) — while a trade is always logged in the major unit. Unscaled, a 33.11
# Shell entry meets a "3311.00" quote and every live price, unrealized P&L and
# trailing stop on that trade is out by 100x.
_SUBUNIT_DIVISOR: dict[str, float] = {"GBp": 100.0, "ZAc": 100.0, "ILA": 100.0}
_SUBUNIT_MAJOR:   dict[str, str]   = {"GBp": "GBP",  "ZAc": "ZAR",  "ILA": "ILS"}


@yahoo_cache(ttl=86400, show_spinner=False)
def quote_units(symbol: str) -> tuple:
    """(divisor, currency code) describing how Yahoo quotes `symbol`.

    Dividing a quote by the divisor lands it in the major currency unit, which
    is the code returned — so a pence-quoted LSE line answers (100.0, "GBP")
    and an ordinary EUR listing answers (1.0, "EUR"). The unit is a property of
    the individual listing, not the exchange (an LSE line can be quoted in GBP,
    USD or EUR), so it comes from the quote itself. Only suffixed symbols are
    asked: a bare symbol is a US listing, always whole USD. Cached for a day —
    a listing does not change the currency it trades in intraday.
    """
    if not symbol or "." not in symbol:
        return 1.0, "USD"
    try:
        cur = str(yf_net.Ticker(symbol).fast_info.currency or "")
    except Exception:
        return 1.0, ""
    if cur in _SUBUNIT_DIVISOR:
        return _SUBUNIT_DIVISOR[cur], _SUBUNIT_MAJOR[cur]
    return 1.0, cur.upper()


def quote_divisor(symbol: str) -> float:
    """Divisor taking a Yahoo quote for `symbol` to its major currency unit."""
    return quote_units(symbol)[0]


def scale_quote(value, divisor: float):
    """Apply a `quote_divisor` result to one price. None-safe, never raises."""
    if value is None or divisor == 1.0:
        return value
    try:
        return float(value) / divisor
    except (TypeError, ValueError):
        return value


@yahoo_cache(ttl=3600, show_spinner=False)
def usd_per_unit(code: str) -> "float | None":
    """Live USD per 1 unit of `code`, or None when no rate can be had.

    Deliberately broader than `get_fx_rate`, which only knows the handful of
    currencies a trade can be *logged* in. A quote can arrive in any currency
    its exchange trades in — JPY, HKD, CHF, KRW — and falling back to 1.0 there
    would quietly value a Tokyo holding in yen as though it were dollars.
    Returning None instead lets callers show "—" rather than a wrong number.
    """
    code = (code or "").upper()
    if not code:
        return None
    if code == "USD":
        return 1.0
    try:
        p = yf_net.Ticker(f"{code}USD=X").fast_info.last_price
        return float(p) if p else None
    except Exception:
        return None


def listing_to_usd(price, symbol: str):
    """A price already in `symbol`'s major currency unit → USD.

    The FX half only. `_get_single_live_price` has already taken its quote out
    of any subunit, so putting its result through `quote_to_usd` would divide by
    100 a second time and value a London holding at a hundredth of its worth.
    """
    if price is None:
        return None
    ccy = quote_units(symbol)[1]
    try:
        val = float(price)
    except (TypeError, ValueError):
        return None
    if not ccy or ccy == "USD":
        return val
    rate = usd_per_unit(ccy)
    return val * rate if rate else None


def quote_to_usd(price, symbol: str):
    """A RAW Yahoo quote for `symbol` → USD, the currency prices are stored in.

    Both halves: out of any subunit (London pence → pounds), then across the FX
    rate (pounds → dollars). Every number compared with a stored entry or exit
    price has to come through here or `listing_to_usd`, or the subtraction is
    between two different currencies.
    """
    if price is None:
        return None
    return listing_to_usd(scale_quote(price, quote_units(symbol)[0]), symbol)


def build_option_symbol(ticker: str, expiration, strike: float, opt_type: str) -> str:
    """OCC-format symbol: AAPL261231C00242500  (strike × 1000, zero-padded to 8 digits)."""
    exp       = pd.to_datetime(expiration)
    type_char = "C" if str(opt_type).upper().startswith("C") else "P"
    return f"{ticker.upper()}{exp.strftime('%y%m%d')}{type_char}{int(round(float(strike) * 1000)):08d}"


def _get_live_ticker(row) -> str:
    """Symbol used for live-price lookup (OCC symbol for options, yfinance-suffixed for non-US stocks)."""
    if str(row.get("instrument_type") or "stock").lower() == "option":
        exp    = row.get("expiration")
        strike = row.get("strike")
        if exp and strike and not pd.isna(strike):
            return build_option_symbol(
                row["ticker"], exp, float(strike), row.get("option_type") or "C"
            )
    return _yf_symbol(row["ticker"], row.get("exchange") or "")


def _live_ticker_series(df: pd.DataFrame) -> pd.Series:
    """Row-wise _get_live_ticker as a Series, safe on empty frames.

    ``df.apply(func, axis=1)`` on a 0-row DataFrame returns the original
    DataFrame (shape (0, n_cols)) instead of an empty Series, which then
    breaks downstream np.where broadcasts. Short-circuit that case.
    """
    if df.empty:
        return pd.Series([], index=df.index, dtype=object)
    return df.apply(_get_live_ticker, axis=1)


def _contract_sym(row) -> str:
    if str(row.get("instrument_type") or "stock").lower() == "option":
        exp    = row.get("expiration")
        strike = row.get("strike")
        if exp and strike and not pd.isna(strike):
            return build_option_symbol(
                row["ticker"], exp, float(strike), row.get("option_type") or "C"
            )
    return "—"


# ── Cached fetchers ────────────────────────────────────────────────────────────

@yahoo_cache(ttl=120)
def _yf_get_live_data(symbols: tuple) -> dict:
    """Batch-fetch live prices from Yahoo Finance in a single download call."""
    if not symbols:
        return {}
    result: dict = {}
    try:
        raw = yf_net.download(
            list(symbols), period="2d", auto_adjust=True,
            progress=False, threads=True, group_by="ticker",
        )
        if raw.empty:
            raise ValueError("empty")
        if isinstance(raw.columns, pd.MultiIndex):
            # Multiple tickers → MultiIndex columns. With group_by="ticker" the
            # levels are (ticker, field) so the close is raw[sym]["Close"]; other
            # layouts use (field, ticker) → raw["Close"][sym]. Detect which level
            # holds the tickers instead of assuming (the wrong assumption made
            # every lookup KeyError, so all live prices came back empty).
            _lvl0 = set(raw.columns.get_level_values(0))
            _ticker_first = any(s in _lvl0 for s in symbols)
            for sym in symbols:
                try:
                    _col   = raw[sym]["Close"] if _ticker_first else raw["Close"][sym]
                    closes = _col.dropna()
                    if len(closes) >= 1:
                        price      = float(closes.iloc[-1])
                        prev_close = float(closes.iloc[-2]) if len(closes) >= 2 else price
                        result[sym] = {"price": price, "prev_close": prev_close}
                    else:
                        result[sym] = {"price": None, "prev_close": None}
                except Exception:
                    result[sym] = {"price": None, "prev_close": None}
        else:
            # Single ticker → flat columns
            sym    = symbols[0]
            closes = raw["Close"].dropna()
            if len(closes) >= 1:
                price      = float(closes.iloc[-1])
                prev_close = float(closes.iloc[-2]) if len(closes) >= 2 else price
                result[sym] = {"price": price, "prev_close": prev_close}
            else:
                result[sym] = {"price": None, "prev_close": None}
    except Exception:
        # Per-ticker fallback
        for t in symbols:
            try:
                fi = yf_net.Ticker(t).fast_info
                result[t] = {"price": fi.last_price, "prev_close": fi.previous_close}
            except Exception:
                result[t] = {"price": None, "prev_close": None}
    # Both paths above hand back raw Yahoo quotes, in whatever unit the listing
    # trades in. This fetcher values the book, and the book is stored in USD, so
    # normalise here once: every consumer (P&L, the trade table, current value,
    # distance from stop) subtracts these from stored USD prices and would
    # otherwise be mixing currencies. The single-quote helper below does NOT do
    # this — see its docstring.
    # The native quote (in the listing's major unit) is kept alongside, so a
    # trade logged in that currency can be marked to market in it — see
    # _live_mark_usd.
    for _sym, _row in result.items():
        _div, _qccy = quote_units(_sym)
        if (_div, _qccy) != (1.0, "USD"):
            _row["price_native"] = scale_quote(_row.get("price"), _div)
            _row["prev_native"]  = scale_quote(_row.get("prev_close"), _div)
            _row["ccy"]          = _qccy
            _row["price"]      = quote_to_usd(_row.get("price"), _sym)
            _row["prev_close"] = quote_to_usd(_row.get("prev_close"), _sym)
    return result


_OCC_RE = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$")


def _is_occ_symbol(s: str) -> bool:
    return bool(_OCC_RE.match(s))


def option_legs_max_risk(legs: list) -> "float | None":
    """Maximum loss (positive dollars) of an option position at expiration.

    `legs` is a list of dicts: {type:'call'/'put', strike, side:'long'/'short',
    qty (contracts, positive), mult (shares/contract), entry_price (premium/share)}.

    Computes the worst-case P&L by evaluating the piecewise-linear expiration payoff
    at S=0 and at every strike (the only breakpoints), net of the entry debit/credit.
    Returns the loss as a positive number, 0.0 if no loss is possible, or None if the
    risk is unbounded (a net-short call position whose payoff → −∞ as the underlying
    rises).
    """
    norm = []
    for lg in legs:
        try:
            k  = float(lg["strike"])
            q  = float(lg["qty"]) * float(lg.get("mult") or 1.0)
            ep = float(lg["entry_price"])
        except (TypeError, ValueError, KeyError):
            return None
        s    = -1.0 if str(lg.get("side", "long")).lower() == "short" else 1.0
        is_c = str(lg.get("type", "")).lower().startswith("c")
        norm.append((s, is_c, k, q, ep))

    if not norm:
        return None

    # Net cash paid at entry (positive = debit paid, negative = credit received)
    cost = sum(s * ep * q for (s, is_c, k, q, ep) in norm)

    # Slope of total payoff as S → ∞ (only calls contribute). Net short → unbounded.
    slope_inf = sum(s * q for (s, is_c, k, q, ep) in norm if is_c)
    if slope_inf < -1e-9:
        return None

    def payoff(S: float) -> float:
        tot = 0.0
        for (s, is_c, k, q, ep) in norm:
            intr = max(S - k, 0.0) if is_c else max(k - S, 0.0)
            tot += s * intr * q
        return tot

    strikes  = sorted({k for (_, _, k, _, _) in norm})
    min_pnl  = min(payoff(S) - cost for S in ([0.0] + strikes))
    return max(0.0, -min_pnl)


def _detect_spread_type(legs) -> str:
    """Infer spread type from leg structure.

    Normalises by collapsing duplicate (side, strike, type, expiration) combos
    first, so a vertical filled in two pieces is still detected as a Vertical.
    """
    if len(legs) < 2:
        return "Single"

    norm_cols = [c for c in ("side", "strike", "option_type", "expiration")
                 if c in legs.columns]
    if norm_cols:
        norm = legs[norm_cols].dropna(subset=norm_cols).drop_duplicates()
    else:
        norm = legs

    n_exps    = norm["expiration"].nunique()  if "expiration"   in norm.columns else 0
    n_strikes = norm["strike"].nunique()      if "strike"       in norm.columns else 0
    n_types   = norm["option_type"].nunique() if "option_type"  in norm.columns else 0

    # ── Multi-expiry ──────────────────────────────────────────────────
    if n_exps > 1:
        # Same strike, different expirations → Calendar
        # Different strikes, different expirations → Diagonal
        return "Calendar" if n_strikes <= 1 else "Diagonal"

    # ── Single expiry — classify by unique strikes and option types ───
    if n_types <= 1:
        # Single option type (all calls or all puts)
        if n_strikes == 2:
            return "Vertical"       # bull/bear spread
        if n_strikes == 3:
            return "Butterfly"      # classic 1-2-1
        if n_strikes == 4:
            return "Condor"         # 1-1-1-1 same type
    else:
        # Mixed calls and puts
        if n_strikes == 1:
            return "Straddle"       # same strike, call + put
        if n_strikes == 2:
            return "Strangle"       # diff strikes, call + put
        if n_strikes == 3:
            return "Iron Fly"       # put spread + call spread, shared middle
        if n_strikes == 4:
            return "Iron Condor"    # put spread + call spread, 4 strikes

    return "Multi-Leg"


def spread_unit_count(quantities) -> "float | None":
    """Number of spread *units* from a list of per-leg quantities.

    A balanced spread (all legs the same quantity) returns that quantity — e.g.
    5 long calls + 5 short calls = 5 spreads. A ratio spread returns the GCD of
    the integer leg quantities (a 1×2 ratio → 1 unit). Returns None when it
    can't be determined (no quantities, or unequal fractional quantities).
    """
    qtys = [abs(float(q)) for q in quantities if q is not None and float(q) != 0]
    if not qtys:
        return None
    if all(abs(q - round(q)) < 1e-9 for q in qtys):
        ints = [int(round(q)) for q in qtys]
        g = ints[0]
        for x in ints[1:]:
            g = math.gcd(g, x)
        return float(g) if g > 0 else None
    if max(qtys) - min(qtys) < 1e-9:
        return qtys[0]
    return None


def row_is_option(row) -> bool:
    return str(row.get("instrument_type") or "stock").lower() == "option"


# ── Black-Scholes greeks (local fallback when IB model greeks aren't available) ──

_SQRT2       = math.sqrt(2.0)
_INV_SQRT2PI = 1.0 / math.sqrt(2.0 * math.pi)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def _norm_pdf(x: float) -> float:
    return _INV_SQRT2PI * math.exp(-0.5 * x * x)


def _bs_price(S: float, K: float, T: float, r: float, sigma: float, is_call: bool) -> float:
    if sigma <= 0 or T <= 0:
        return max(S - K, 0.0) if is_call else max(K - S, 0.0)
    sq = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / sq
    d2 = d1 - sq
    if is_call:
        return S * _norm_cdf(d1) - K * math.exp(-r * T) * _norm_cdf(d2)
    return K * math.exp(-r * T) * _norm_cdf(-d2) - S * _norm_cdf(-d1)


def bs_greeks(S, K, T, r, sigma, is_call):
    """Return (delta_per_share, theta_per_share_per_day) for a European option, or None."""
    try:
        S, K, T, r, sigma = float(S), float(K), float(T), float(r), float(sigma)
    except (TypeError, ValueError):
        return None
    if S <= 0 or K <= 0 or T <= 0 or sigma <= 0:
        return None
    sqrtT = math.sqrt(T)
    sq    = sigma * sqrtT
    d1    = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / sq
    d2    = d1 - sq
    if is_call:
        delta = _norm_cdf(d1)
        theta = (-(S * _norm_pdf(d1) * sigma) / (2 * sqrtT)
                 - r * K * math.exp(-r * T) * _norm_cdf(d2))
    else:
        delta = _norm_cdf(d1) - 1.0
        theta = (-(S * _norm_pdf(d1) * sigma) / (2 * sqrtT)
                 + r * K * math.exp(-r * T) * _norm_cdf(-d2))
    return delta, theta / 365.0


def bs_implied_vol(price, S, K, T, r, is_call):
    """Invert Black-Scholes for implied volatility via bisection. None if not solvable."""
    try:
        price, S, K, T, r = float(price), float(S), float(K), float(T), float(r)
    except (TypeError, ValueError):
        return None
    if price <= 0 or S <= 0 or K <= 0 or T <= 0:
        return None
    intrinsic = max(S - K, 0.0) if is_call else max(K - S, 0.0)
    if price < intrinsic - 1e-6:
        return None  # below intrinsic — bad/stale quote
    lo, hi = 1e-4, 5.0
    if price <= _bs_price(S, K, T, r, lo, is_call):
        return lo
    if price >= _bs_price(S, K, T, r, hi, is_call):
        return hi
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if _bs_price(S, K, T, r, mid, is_call) > price:
            hi = mid
        else:
            lo = mid
    return 0.5 * (lo + hi)


def _yf_close_frame(symbols: tuple, period: str):
    """Download `period` of closes and return a {sym: pandas Series of closes}.
    Handles yfinance's multi-ticker (field, ticker) MultiIndex and the single-ticker
    flat-column layouts uniformly."""
    out: dict = {}
    if not symbols:
        return out
    try:
        raw = yf_net.download(list(symbols), period=period, auto_adjust=True,
                          progress=False, threads=True)
        if raw.empty:
            return out
        if isinstance(raw.columns, pd.MultiIndex):
            close = raw["Close"]  # default layout → top level is the field
            for sym in symbols:
                try:
                    s = close[sym].dropna()
                    if len(s):
                        out[sym] = s
                except Exception:
                    pass
        else:
            s = raw["Close"].dropna()
            if len(s):
                out[symbols[0]] = s
    except Exception:
        pass
    return out


@yahoo_cache(ttl=120)
def get_underlying_spots(symbols: tuple) -> dict:
    """Latest close per symbol from Yahoo. {sym: price}. Correct multi-ticker parsing."""
    return {sym: float(s.iloc[-1]) for sym, s in _yf_close_frame(symbols, "2d").items()}


@yahoo_cache(ttl=3600)
def get_historical_vol(symbols: tuple) -> dict:
    """Annualised historical volatility (decimal) per symbol from ~3 months of closes.
    Used as the volatility input for local greeks when an option market price isn't
    available to imply vol from. Cached hourly."""
    out: dict = {}
    for sym, closes in _yf_close_frame(symbols, "3mo").items():
        try:
            rets = np.log(closes / closes.shift(1)).dropna()
            if len(rets) >= 10:
                out[sym] = float(rets.std() * np.sqrt(252))
        except Exception:
            pass
    return out


def compute_position_greeks(open_trades, live_data) -> dict:
    """Signed POSITION greeks per open option trade, keyed by trade id.

    Returns {trade_id: {"delta": share-equiv position delta, "theta": $/day}}.
    Short legs are negative; greeks scale by sign × qty × multiplier so spread
    groups aggregate by simple summation.

    Greeks are computed locally with Black-Scholes — crucially using each option's
    *real market price* (already fetched into `live_data`) to imply volatility, so
    the delta tracks the broker's model delta closely. Implied vol falls back to the
    underlying's historical vol, then 0.30. Underlying spot prices come from Yahoo
    (no extra IB round-trips, so this never blocks on per-contract market-data snapshots).

    Intended to be called once per price refresh and cached — not on every rerun.
    """
    out: dict = {}
    if open_trades is None or open_trades.empty:
        return out
    opt = open_trades[open_trades.apply(row_is_option, axis=1)]
    if opt.empty:
        return out

    r_rate = fetch_risk_free_rate()

    # Underlying spot prices + historical-vol fallback (Yahoo only — fast, cached).
    _under_syms = tuple(sorted({
        _yf_symbol(r["ticker"], r.get("exchange") or "") for _, r in opt.iterrows()
    }))
    spot_data = get_underlying_spots(_under_syms) if _under_syms else {}
    hv_map    = get_historical_vol(_under_syms) if _under_syms else {}

    for _, r in opt.iterrows():
        try:
            tid = int(r["id"]) if pd.notna(r.get("id")) else None
            if tid is None:
                continue
            sign = -1.0 if str(r.get("side", "long")).lower() == "short" else 1.0
            qty  = float(r["quantity"])
            mult = float(r.get("multiplier") or 1.0)

            under_sym = _yf_symbol(r["ticker"], r.get("exchange") or "")
            S   = spot_data.get(under_sym)
            K   = float(r["strike"]) if pd.notna(r.get("strike")) else None
            exp = pd.to_datetime(r.get("expiration"), errors="coerce")
            if not (S and K and pd.notna(exp)):
                continue
            T = max((exp - today_ts).days, 0) / 365.0
            if T <= 0:
                continue

            is_call = str(r.get("option_type", "")).lower().startswith("c")
            _occ    = build_option_symbol(r["ticker"], exp, K, r.get("option_type") or "C")
            _opt_px = (live_data.get(_occ) or {}).get("price")
            sigma   = bs_implied_vol(_opt_px, S, K, T, r_rate, is_call) if _opt_px else None
            if not sigma:
                sigma = hv_map.get(under_sym) or 0.30

            g = bs_greeks(S, K, T, r_rate, sigma, is_call)
            if g:
                dps, tps = g
                out[tid] = {
                    "delta": sign * qty * mult * float(dps),
                    "theta": sign * qty * mult * float(tps),
                }
        except Exception:
            pass

    return out


def get_live_data(symbols: tuple) -> dict:
    """Live price fetcher: tries IB first (if configured), falls back to Yahoo Finance.

    IB connections are throttled via session_state: at most one socket open per 60s
    per unique symbol set, so rapid Streamlit reruns skip the IB round-trip entirely.
    OCC option symbols (e.g. SPY260619C00605000) are stripped before the Yahoo fallback
    because Yahoo Finance cannot price them.
    """
    if not symbols:
        return {}
    ib_cfg = st.session_state.get("_ib_cfg")
    if ib_cfg and ib_cfg.get("use_live") and _ib_mod.is_available():
        import time as _time
        _ck  = f"_ib_live_{symbols}"
        _hit = st.session_state.get(_ck)
        if _hit and (_time.time() - _hit["ts"]) < 60:
            return _hit["data"]
        # Only US listings go to IB. A Yahoo-suffixed symbol (EDO.AX, 005930.KS)
        # isn't an IB symbol, IB's quote would be in the local currency, and
        # the Yahoo path already converts those to USD — so they skip IB.
        ib_syms = [s for s in symbols if "." not in s]
        ib_result: dict = {}
        if ib_syms:
            try:
                with _ib_mod.IBClient(ib_cfg["host"], ib_cfg["port"], ib_cfg["cid"]) as ib:
                    ib_result = ib.get_live_prices(ib_syms) or {}
                _priced = sum(1 for v in ib_result.values() if v.get("price") is not None)
                if _priced < len(ib_syms):
                    applog("WARNING", "IB",
                           f"IB priced {_priced} of {len(ib_syms)} symbol(s); the rest come "
                           "from Yahoo Finance. 0 usually means no market-data subscription "
                           "in TWS or the market is closed with no snapshot.")
            except Exception as _lp_e:
                applog("WARNING", "IB", f"Live prices from IB failed; using Yahoo Finance instead. {_lp_e}")
        # Yahoo for whatever IB didn't price (it can't price OCC options)
        missing_yf = tuple(
            s for s in symbols
            if (s not in ib_result or ib_result[s].get("price") is None)
            and not _is_occ_symbol(s)
        )
        if missing_yf:
            ib_result.update(_yf_get_live_data(missing_yf))
        # Cache even a partial or failed IB result: before, an empty IB answer
        # skipped the cache, so every click reconnected to TWS and waited again.
        st.session_state[_ck] = {"ts": _time.time(), "data": ib_result}
        return ib_result
    # Yahoo Finance path: strip OCC option symbols it cannot price
    yf_symbols = tuple(s for s in symbols if not _is_occ_symbol(s))
    return _yf_get_live_data(yf_symbols)


def _request_live_price_fetch():
    """Drop every cached quote and flag the Journal to fetch fresh prices once
    on its next render. The Journal clears the flag after that one fetch."""
    _yf_get_live_data.clear()
    for _k in [k for k in st.session_state if k.startswith("_ib_live_")]:
        del st.session_state[_k]
    st.session_state.pop("_live_data_cache", None)
    st.session_state["_live_prices_loaded"] = True


# Every native currency the app supports, in one place. "symbol" prefixes the
# "(Native)" columns; "pair" is the Yahoo ticker quoting USD per 1 unit (None for
# USD itself). Adding a currency = adding one row here — the Settings dropdown,
# the column symbols, and both FX lookups all read from this.
NATIVE_CURRENCIES: dict[str, dict] = {
    "USD": {"symbol": "$",  "pair": None},
    "AUD": {"symbol": "A$", "pair": "AUDUSD=X"},
    "CAD": {"symbol": "C$", "pair": "CADUSD=X"},
    "EUR": {"symbol": "€",  "pair": "EURUSD=X"},
    "GBP": {"symbol": "£",  "pair": "GBPUSD=X"},
    "NZD": {"symbol": "NZ$", "pair": "NZDUSD=X"},
    # The other markets in _IB_EXCHANGE_TO_YF (Euro markets are already EUR)
    "CHF": {"symbol": "CHF ", "pair": "CHFUSD=X"},
    "HKD": {"symbol": "HK$", "pair": "HKDUSD=X"},
    "JPY": {"symbol": "¥",  "pair": "JPYUSD=X"},
    "KRW": {"symbol": "₩",  "pair": "KRWUSD=X"},
    "SGD": {"symbol": "S$", "pair": "SGDUSD=X"},
}
_FX_PAIRS = {k: v["pair"] for k, v in NATIVE_CURRENCIES.items()}


def currency_symbol(code: str) -> str:
    """Display symbol for a currency code, falling back to the code itself."""
    return NATIVE_CURRENCIES.get((code or "").upper(), {}).get("symbol") or code


def trade_currency(row) -> str:
    """The currency a trade's prices were typed in. 'USD' when unset or unknown.

    Prices are always *stored* in USD; this is the denomination the user
    actually entered, kept so the trade can be shown (and edited) in its own
    money and so the exit side converts with the same currency as the entry.
    """
    try:
        v = row.get("native_currency")
    except AttributeError:
        v = None
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return "USD"
    code = str(v).strip().upper()
    return code if code in NATIVE_CURRENCIES else "USD"


# FX rates are quoted USD-per-1-native (see NATIVE_CURRENCIES), so native → USD
# multiplies and USD → native divides. Everything that crosses the storage
# boundary goes through these two so the direction can never drift apart.
def native_to_usd(amount, fx):
    """Price typed in the trade's currency → the USD value we store."""
    if amount is None or not fx:
        return None
    return float(amount) * float(fx)


def usd_to_native(amount, fx):
    """Stored USD → the trade's own currency, for display and editing."""
    if amount is None or not fx:
        return None
    return float(amount) / float(fx)

@yahoo_cache(ttl=3600)
def get_fx_rate(native_currency: str) -> float:
    """Return the USD per 1 unit of native_currency (e.g. EUR→USD rate).
    Returns 1.0 for USD or on error."""
    if native_currency == "USD":
        return 1.0
    pair = _FX_PAIRS.get(native_currency.upper())
    if not pair:
        return 1.0
    try:
        fi = yf_net.Ticker(pair).fast_info
        return float(fi.last_price or 1.0)
    except Exception:
        return 1.0


@yahoo_cache(ttl=86400)
def get_fx_rate_at_date(native_currency: str, date_str: str) -> float:
    """Historical FX rate on a specific date. Returns 1.0 for USD or on error."""
    if native_currency == "USD":
        return 1.0
    pair = _FX_PAIRS.get(native_currency.upper())
    if not pair:
        return 1.0
    try:
        dt  = pd.Timestamp(date_str)
        raw = yf_net.download(pair,
                          start=(dt - pd.Timedelta(days=5)).strftime("%Y-%m-%d"),
                          end=(dt + pd.Timedelta(days=2)).strftime("%Y-%m-%d"),
                          auto_adjust=True, progress=False)
        if raw.empty:
            return 1.0
        if isinstance(raw.columns, pd.MultiIndex):
            raw.columns = raw.columns.get_level_values(0)
        closes = raw["Close"].dropna()
        closes.index = pd.to_datetime(closes.index).normalize()
        on_date = closes[closes.index <= dt.normalize()]
        return float(on_date.iloc[-1]) if not on_date.empty else 1.0
    except Exception:
        return 1.0


@yahoo_cache(ttl=86400)
def get_underlying_price_at_date(ticker: str, date_str: str) -> float | None:
    """Return the closing price of `ticker` on `date_str` (YYYY-MM-DD).
    Falls back to the nearest available close if the exact date has no data (weekend/holiday)."""
    try:
        dt   = pd.Timestamp(date_str)
        # fetch a small window around the target date
        raw  = yf_net.download(
            ticker,
            start=(dt - pd.Timedelta(days=5)).strftime("%Y-%m-%d"),
            end=(dt + pd.Timedelta(days=2)).strftime("%Y-%m-%d"),
            auto_adjust=True, progress=False,
        )
        if raw.empty:
            return None
        if isinstance(raw.columns, pd.MultiIndex):
            raw.columns = raw.columns.get_level_values(0)
        closes = raw["Close"].dropna()
        if closes.empty:
            return None
        # exact date or closest before
        closes.index = pd.to_datetime(closes.index).normalize()
        on_date = closes[closes.index <= dt.normalize()]
        return float(on_date.iloc[-1]) if not on_date.empty else float(closes.iloc[0])
    except Exception:
        return None


@yahoo_cache(ttl=3600)
def get_highest_high_since(ticker: str, entry_date: str, exchange: str = "") -> float | None:
    """Return the highest intraday High for ticker from entry_date through today.

    Takes the trade's exchange so a non-US holding is priced off its own listing
    rather than whatever US symbol happens to share the ticker, and returns the
    high in the major currency unit — a trailing stop derived from a pence quote
    would sit 100x above the position."""
    sym = _yf_symbol(ticker, exchange)
    try:
        today = pd.Timestamp.today().strftime("%Y-%m-%d")
        raw   = yf_net.download(sym, start=entry_date, end=today,
                             auto_adjust=True, progress=False)
        if raw.empty:
            return None
        highs = raw["High"]
        if isinstance(highs, pd.DataFrame):
            highs = highs.iloc[:, 0]
        return scale_quote(float(highs.max()), quote_divisor(sym))
    except Exception:
        return None


def _naive_days(idx) -> pd.DatetimeIndex:
    idx = pd.DatetimeIndex(pd.to_datetime(idx))
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    return idx.normalize()


@yahoo_cache(ttl=86400, show_spinner=False)
def _split_history(symbol: str) -> pd.Series:
    try:
        s = yf_net.Ticker(symbol).splits
        return s if s is not None else pd.Series(dtype=float)
    except Exception:
        return pd.Series(dtype=float)


@yahoo_cache(ttl=86400, show_spinner=False)
def _traded_daily_range(symbol: str, start: str, end: str) -> pd.DataFrame:
    """Daily High/Low for `symbol` from start through end (inclusive), in the
    prices it actually traded at on each day.

    Yahoo split-adjusts its whole history, so a fill from before a split meets
    a high that is out by the split ratio; the factor of every later split is
    multiplied back in. auto_adjust stays off so dividends don't shave the
    highs either. Uses Ticker.history rather than yf.download so it is safe to
    call from worker threads."""
    try:
        end_x = (pd.Timestamp(end) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        raw = yf_net.Ticker(symbol).history(start=start, end=end_x,
                                        auto_adjust=False, actions=False)
        if raw is None or raw.empty:
            return pd.DataFrame()
        bars = raw[["High", "Low"]].dropna().copy()
        bars.index = _naive_days(bars.index)
        splits = _split_history(symbol)
        if not splits.empty:
            split_days = _naive_days(splits.index)
            factor = pd.Series(1.0, index=bars.index)
            for d, ratio in zip(split_days, splits.values):
                if ratio and ratio > 0:
                    factor[bars.index < d] *= float(ratio)
            bars = bars.mul(factor, axis=0)
        return bars
    except Exception:
        return pd.DataFrame()


def trade_peak_price(row) -> float | None:
    """Best price a closed stock trade reached between entry and exit — the
    highest daily High for a long, the lowest daily Low for a short.

    Daily bars only, so the entry and exit days count in full: a high printed
    after the exit fill on the exit day is still counted. Options (the
    underlying's bars aren't the option's) and non-US listings (bars in the
    listing currency, stored prices in USD) return None. So does a trade whose
    exit price falls outside its exit day's range, which means the bars don't
    describe the price series the fills came from."""
    if row_is_option(row) or _is_open(row):
        return None
    xp = pd.to_numeric(row.get("exit_price"), errors="coerce")
    if pd.isna(xp) or xp <= 0:
        return None
    exch = row.get("exchange")
    sym  = _yf_symbol(str(row["ticker"]), exch if isinstance(exch, str) else "")
    if "." in sym:
        return None
    ed, xd = str(row["entry_date"])[:10], str(row["exit_date"])[:10]
    bars = _traded_daily_range(sym, ed, xd)
    if bars.empty:
        return None
    win = bars[(bars.index >= pd.Timestamp(ed)) & (bars.index <= pd.Timestamp(xd))]
    if win.empty:
        return None
    last = win.iloc[-1]
    if win.index[-1] == pd.Timestamp(xd) and not (
            last["Low"] * 0.97 <= xp <= last["High"] * 1.03):
        return None
    short = str(row.get("side") or "long").lower() == "short"
    return float(win["Low"].min()) if short else float(win["High"].max())


def trade_giveback(row, peak) -> tuple:
    """(giveback $, max open profit $) for a closed trade given its peak price.

    Giveback is how far the exit sat from the best price seen, in dollars on the
    full position; max open profit is what the trade was worth at that peak.
    Both None when there is no peak."""
    if peak is None or pd.isna(peak):
        return None, None
    try:
        ep  = float(row["entry_price"])
        xp  = float(row["exit_price"])
        qty = abs(float(row["quantity"]))
        mul = abs(float(row.get("multiplier") or 1.0))
    except (TypeError, ValueError):
        return None, None
    short = str(row.get("side") or "long").lower() == "short"
    sign  = -1.0 if short else 1.0
    give  = max(0.0, sign * (peak - xp)) * qty * mul
    mop   = sign * (peak - ep) * qty * mul
    return give, mop


def peak_prices(df: pd.DataFrame) -> list:
    """trade_peak_price for every row of df, fetched in parallel.

    The worker threads get this run's script context attached so st.cache_data
    works inside them (and keeps quiet about a missing context)."""
    rows = [r for _, r in df.iterrows()]
    if not rows:
        return []
    try:
        from streamlit.runtime.scriptrunner import add_script_run_ctx, get_script_run_ctx
        ctx = get_script_run_ctx()
        init = lambda: add_script_run_ctx(threading.current_thread(), ctx)
    except Exception:
        init = None
    with concurrent.futures.ThreadPoolExecutor(max_workers=8, initializer=init) as pool:
        return list(pool.map(trade_peak_price, rows))


@yahoo_cache(ttl=30)
def _get_single_live_price(ticker: str, exchange: str = "") -> float | None:
    """Fast single-ticker price lookup for trade-entry forms (30-second cache).

    Answers "what is this trading at" in the listing's own currency — pence
    normalised to pounds, but NOT converted to USD, because the caller is
    filling in a box the user types a local price into. Anything doing
    arithmetic against a stored price wants `quote_to_usd` instead."""
    sym = _yf_symbol(ticker, exchange)
    try:
        p = yf_net.Ticker(sym).fast_info.last_price
        return scale_quote(float(p), quote_divisor(sym)) if p else None
    except Exception:
        return None


@yahoo_cache(ttl=3600)
def validate_ticker(ticker: str, exchange: str = "") -> bool:
    try:
        return yf_net.Ticker(_yf_symbol(ticker, exchange)).fast_info.last_price is not None
    except Exception:
        return False


@yahoo_cache(ttl=3600)
def get_ticker_info(ticker: str, exchange: str = "") -> dict | None:
    try:
        info = yf_net.Ticker(_yf_symbol(ticker, exchange)).info
        name = info.get("longName") or info.get("shortName")
        exch = info.get("fullExchangeName") or info.get("exchange")
        return {
            "name":     name,
            "exchange": exch,
            "sector":   info.get("sector"),
            "industry": info.get("industry"),
        } if name else None
    except Exception:
        return None


@yahoo_cache(ttl=86400)
def get_ticker_sector(ticker: str, exchange: str = "") -> str | None:
    try:
        return yf_net.Ticker(_yf_symbol(ticker, exchange)).info.get("sector")
    except Exception:
        return None


@yahoo_cache(ttl=86400)
def get_ticker_metadata(tickers: tuple) -> dict:
    if not tickers:
        return {}
    result = {t: {"sector": None, "industry": None, "beta": None,
                  "atr14": None, "correlation_spy": None} for t in tickers}
    all_dl = list(set(list(tickers) + ([] if "SPY" in tickers else ["SPY"])))
    try:
        raw = yf_net.download(all_dl, period="1y", auto_adjust=True, progress=False)
        if isinstance(raw.columns, pd.MultiIndex):
            close_df = raw["Close"]
            high_df  = raw["High"]
            low_df   = raw["Low"]
        else:
            t0 = all_dl[0]
            close_df = raw[["Close"]].rename(columns={"Close": t0})
            high_df  = raw[["High"]].rename(columns={"High": t0})
            low_df   = raw[["Low"]].rename(columns={"Low": t0})
        returns_df = close_df.pct_change().dropna()
        for t in tickers:
            if t not in close_df.columns:
                continue
            try:
                h  = high_df[t].dropna()
                lo = low_df[t].dropna()
                c  = close_df[t].dropna()
                pc = c.shift(1)
                tr = pd.concat([(h - lo).abs(), (h - pc).abs(), (lo - pc).abs()], axis=1).max(axis=1)
                atr_s = tr.rolling(14).mean().dropna()
                if not atr_s.empty:
                    result[t]["atr14"] = float(atr_s.iloc[-1])
            except Exception:
                pass
            try:
                if "SPY" in returns_df.columns and t in returns_df.columns:
                    result[t]["correlation_spy"] = float(returns_df[t].corr(returns_df["SPY"]))
            except Exception:
                pass
    except Exception:
        pass
    def _fetch_info(t):
        try:
            info = yf_net.Ticker(t).info
            return t, {
                "sector":   info.get("sector"),
                "industry": info.get("industry"),
                "beta":     info.get("beta"),
            }
        except Exception:
            return t, {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=yf_net.MAX_THREADS) as pool:
        for t, info_data in pool.map(_fetch_info, tickers):
            result[t].update(info_data)
    return result


@yahoo_cache(ttl=3600)
def load_chart_data(ticker: str, start: str, end: str) -> pd.DataFrame:
    """OHLCV for a Yahoo symbol, priced in the major currency unit.

    `ticker` is a Yahoo symbol, so a non-US listing needs its suffix (SHEL.L).
    Price columns are scaled out of any subunit quote; Volume is left alone."""
    try:
        raw = yf_net.download(ticker, start=start, end=end, auto_adjust=True, progress=False)
        if isinstance(raw.columns, pd.MultiIndex):
            raw.columns = raw.columns.get_level_values(0)
        div = quote_divisor(ticker)
        if div != 1.0 and not raw.empty:
            raw = raw.copy()
            for _c in ("Open", "High", "Low", "Close", "Adj Close"):
                if _c in raw.columns:
                    raw[_c] = raw[_c] / div
        return raw
    except Exception:
        return pd.DataFrame()


@yahoo_cache(ttl=3600)
def fetch_next_earnings(ticker: str) -> str | None:
    """Return next earnings date (ISO string) for ticker, or None."""
    try:
        info = yf_net.Ticker(ticker).info
        ts = info.get("earningsTimestamp") or info.get("earningsTimestampStart")
        if ts:
            dt = pd.Timestamp(ts, unit="s").date()
            if dt >= pd.Timestamp.today().date():
                return str(dt)
        cal = yf_net.Ticker(ticker).calendar
        if cal is not None:
            today_d = pd.Timestamp.today().date()
            if isinstance(cal, dict):
                for v in cal.get("Earnings Date", []):
                    try:
                        d = pd.to_datetime(v).date()
                        if d >= today_d:
                            return str(d)
                    except Exception:
                        pass
            elif hasattr(cal, "to_dict"):
                for col in cal.columns:
                    for v in cal[col]:
                        try:
                            d = pd.to_datetime(v).date()
                            if d >= today_d:
                                return str(d)
                        except Exception:
                            pass
    except Exception:
        pass
    return None


@yahoo_cache(ttl=3600)
def fetch_risk_free_rate() -> float:
    """Return the current annualised risk-free rate (decimal) from yfinance ^IRX (3-month T-bill).
    Falls back to 4.50% if the feed is unavailable."""
    try:
        raw = yf_net.download("^IRX", period="5d", auto_adjust=True, progress=False)
        if not raw.empty:
            close = raw["Close"].dropna()
            if not close.empty:
                return round(float(close.iloc[-1]) / 100, 4)
    except Exception:
        pass
    return 0.045  # 4.50% default


@yahoo_cache(ttl=3600)
def compute_benchmark_stats(ticker: str, start_date: str, end_date: str) -> dict:
    """Annualised Sharpe, Sortino, Calmar for a benchmark over a date range."""
    try:
        raw = yf_net.download(ticker, start=start_date, end=end_date,
                          auto_adjust=True, progress=False)
        if raw.empty:
            return {}
        prices = raw["Close"]
        if isinstance(prices, pd.DataFrame):
            prices = prices.iloc[:, 0]
        prices = prices.dropna()
        if len(prices) < 5:
            return {}
        daily = prices.pct_change().dropna()
        mean_r = float(daily.mean())
        std_r  = float(daily.std())
        neg    = daily[daily < 0]
        std_d  = float(neg.std()) if len(neg) > 1 else float("nan")
        sharpe  = mean_r / std_r * (252 ** 0.5) if std_r > 0 else float("nan")
        sortino = mean_r / std_d * (252 ** 0.5) if std_d > 0 else float("nan")
        cum        = (1 + daily).cumprod()
        roll_max   = cum.cummax()
        dd         = (roll_max - cum) / roll_max
        max_dd_pct = float(dd.max())
        # Compounded over calendar days — the same CAGR the Equity Curve page
        # uses for your own Calmar. This used to scale the total return
        # linearly by 252 ÷ trading days, so the benchmark's Calmar and yours
        # were annualised two different ways and didn't compare like for like.
        _cal_days  = max(1, (prices.index[-1] - prices.index[0]).days)
        _growth    = float(cum.iloc[-1])
        ann_ret    = _growth ** (365.25 / _cal_days) - 1 if _growth > 0 else -1.0
        calmar     = ann_ret / max_dd_pct if max_dd_pct > 0 else float("nan")
        return {"sharpe": sharpe, "sortino": sortino, "calmar": calmar,
                "max_dd_pct": max_dd_pct * 100}
    except Exception:
        return {}


# ── Settings helpers ───────────────────────────────────────────────────────────

def get_setting(key: str, default: str = "") -> str:
    with get_connection() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str):
    # Skip the write when nothing changes: REPLACE rewrites the row even then,
    # and Cloud Sync would read that as an edit worth uploading.
    with get_connection() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if row is not None and row["value"] == value:
            return
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))


def get_all_settings() -> dict:
    with get_connection() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        return {r["key"]: r["value"] for r in rows}


def seed_default_settings():
    with get_connection() as conn:
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (key, value))


# ── Cached DB wrappers (session-state version counter busts the @cache) ────────

@st.cache_data(show_spinner=False)
def _cached_load_trades(_v: int) -> pd.DataFrame:
    return load_trades()

@st.cache_data(show_spinner=False)
def _cached_get_settings(_v: int) -> dict:
    return get_all_settings()

@st.cache_data(show_spinner=False)
def _cached_load_tags(_v: int) -> list:
    return load_tags()

@st.cache_data(show_spinner=False)
def _cached_load_accounts(_v: int) -> list:
    return load_accounts()

@st.cache_data(show_spinner=False)
def _cached_load_equity_entries(_v: int) -> list:
    return load_equity_entries()

@st.cache_data(show_spinner=False)
def _cached_load_trading_plans(_v: int) -> list:
    return load_trading_plans()


def _plan_by_id(plans: list[dict], plan_id) -> dict | None:
    """Find a plan dict by id within an already-loaded plan list."""
    if plan_id is None or (isinstance(plan_id, float) and pd.isna(plan_id)):
        return None
    try:
        pid = int(plan_id)
    except (TypeError, ValueError):
        return None
    return next((p for p in plans if int(p["id"]) == pid), None)


def _plan_link_label(p: dict) -> str:
    """One-line label for a plan in a selectbox."""
    _saved = str(p.get("saved_at") or "")[:10]
    _tt    = p.get("trade_type") or p.get("sentiment") or ""
    _bits  = [str(p.get("ticker") or "—")]
    if _tt:
        _bits.append(str(_tt))
    if _saved:
        _bits.append(f"saved {_saved}")
    return "  ·  ".join(_bits) + f"  (#{p['id']})"


def _plan_summary_md(p: dict) -> str:
    """Compact markdown summary of a plan — shown when one is linked to a trade."""
    def _px(v):
        try:
            return fmt_price(float(v))
        except (TypeError, ValueError):
            return None
    rows = []
    if p.get("sentiment"):     rows.append(f"**Bias:** {p['sentiment']}")
    if p.get("trade_type"):    rows.append(f"**Type:** {p['trade_type']}")
    if p.get("hold_time"):     rows.append(f"**Hold:** {p['hold_time']}")
    _ep, _pt, _sl = _px(p.get("entry_price")), _px(p.get("profit_target")), _px(p.get("stop_loss"))
    if _ep: rows.append(f"**Planned entry:** {_ep}")
    if _pt: rows.append(f"**Target:** {_pt}")
    if _sl: rows.append(f"**Stop:** {_sl}")
    if p.get("rr_ratio"):
        try:
            rows.append(f"**R:R:** {float(p['rr_ratio']):.2f}")
        except (TypeError, ValueError):
            pass
    head = f"📝 **Plan #{p['id']} — {p.get('ticker') or '—'}**"
    body = "  ·  ".join(rows)
    extra = ""
    if p.get("rationale"):
        extra = f"\n\n*{str(p['rationale']).strip()}*"
    md = head + ("\n\n" + body if body else "") + extra
    # Escape '$' so Streamlit's markdown doesn't treat price pairs as LaTeX math
    # (e.g. "$76.50 ... $146.00" would render the span between as an equation).
    return md.replace("$", "\\$")


def _plan_note_text(p: dict) -> str:
    """Plain-text plan summary suitable for prefilling a trade's Notes field."""
    def _px(v):
        try:
            return fmt_price(float(v))
        except (TypeError, ValueError):
            return None
    parts = [f"From plan #{p['id']} ({p.get('ticker') or '—'})"]
    line = []
    _ep, _pt, _sl = _px(p.get("entry_price")), _px(p.get("profit_target")), _px(p.get("stop_loss"))
    if _ep: line.append(f"entry {_ep}")
    if _pt: line.append(f"target {_pt}")
    if _sl: line.append(f"stop {_sl}")
    if p.get("rr_ratio"):
        try:
            line.append(f"R:R {float(p['rr_ratio']):.2f}")
        except (TypeError, ValueError):
            pass
    if line:
        parts.append(" · ".join(line))
    if p.get("rationale"):
        parts.append(str(p["rationale"]).strip())
    return "\n".join(parts)


def _bust(*keys: str):
    """Increment one or more version counters so the next render re-queries."""
    for k in keys:
        st.session_state[k] = st.session_state.get(k, 0) + 1


# ── Benchmark helpers ──────────────────────────────────────────────────────────

def fetch_benchmark_data(tickers: list, start_date: str):
    if not tickers:
        return
    latest_dates = {}
    with get_connection() as conn:
        for ticker in tickers:
            row = conn.execute(
                "SELECT MAX(date) FROM benchmark_prices WHERE ticker=?", (ticker,)
            ).fetchone()
            latest_dates[ticker] = row[0] if row and row[0] else None

    min_cached = None
    for ticker in tickers:
        ld = latest_dates.get(ticker)
        if ld is None:
            min_cached = None
            break
        if min_cached is None or ld < min_cached:
            min_cached = ld

    fetch_from = min_cached if min_cached else (start_date or "2015-01-01")
    try:
        raw = yf_net.download(tickers, start=fetch_from, auto_adjust=True, progress=False)
        if isinstance(raw.columns, pd.MultiIndex):
            close_df = raw["Close"]
        elif len(tickers) == 1:
            close_df = raw[["Close"]].rename(columns={"Close": tickers[0]})
        else:
            close_df = raw[["Close"]]

        rows_to_insert = []
        for ticker in tickers:
            if ticker not in close_df.columns:
                continue
            for date_idx, price in close_df[ticker].dropna().items():
                date_str = date_idx.strftime("%Y-%m-%d") if hasattr(date_idx, "strftime") else str(date_idx)[:10]
                rows_to_insert.append((ticker, date_str, float(price)))

        if rows_to_insert:
            with get_connection() as conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO benchmark_prices (ticker, date, close) VALUES (?, ?, ?)",
                    rows_to_insert,
                )
    except Exception:
        pass


def load_benchmark_series(ticker: str, start_date: str, start_equity: float,
                          normalize: bool = True) -> pd.Series:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT date, close FROM benchmark_prices WHERE ticker=? AND date >= ? ORDER BY date",
            (ticker, start_date or "1900-01-01"),
        ).fetchall()
    if not rows:
        return pd.Series(dtype=float)
    s = pd.Series([r["close"] for r in rows], index=pd.to_datetime([r["date"] for r in rows]), name=ticker)
    # normalize=False returns the raw closes — used for VIX, which is an index
    # level (≈10–80), not a price to rebase onto the portfolio's equity.
    if normalize and len(s) > 0 and s.iloc[0] != 0:
        s = s / s.iloc[0] * start_equity
    return s


def smooth_line_xy(x_num, y, strength: float, subdivisions: int = 18):
    """Visually smooth a line WITHOUT averaging the data.

    Returns a denser (x, y) curve that still passes through every original point
    but curves smoothly between them, using a centripetal-style Catmull-Rom spline
    on the y-values. `strength` (0..1) blends from the straight polyline (0) to the
    full smooth curve (1); x stays linear within each segment so dates remain
    strictly increasing. Because the curve always hits the original points, this is
    pure line smoothing — not a moving average.
    """
    x_num = np.asarray(x_num, dtype=float)
    y     = np.asarray(y, dtype=float)
    n = len(x_num)
    if n < 3 or strength <= 0:
        return x_num, y
    xs = np.concatenate(([x_num[0]], x_num, [x_num[-1]]))
    ys = np.concatenate(([y[0]],     y,     [y[-1]]))
    t  = np.linspace(0.0, 1.0, subdivisions, endpoint=False)
    t2, t3 = t * t, t * t * t
    out_x, out_y = [], []
    for i in range(1, n):
        p0y, p1y, p2y, p3y = ys[i - 1], ys[i], ys[i + 1], ys[i + 2]
        cy = 0.5 * ((2 * p1y)
                    + (-p0y + p2y) * t
                    + (2 * p0y - 5 * p1y + 4 * p2y - p3y) * t2
                    + (-p0y + 3 * p1y - 3 * p2y + p3y) * t3)
        lx = xs[i] + (xs[i + 1] - xs[i]) * t        # linear x within the segment
        ly = p1y + (p2y - p1y) * t                  # straight-line y reference
        out_x.extend(lx.tolist())
        out_y.extend((ly + (cy - ly) * strength).tolist())
    out_x.append(x_num[-1])
    out_y.append(y[-1])
    return np.asarray(out_x), np.asarray(out_y)


# ── Logic helpers ──────────────────────────────────────────────────────────────

# Below this much capital at work a period's return is noise, not performance
# (an account drained to $0.01, say), so it counts as flat.
EQUITY_MIN_CAPITAL = 1.0


def equity_period_returns(balance, contributions, withdrawals) -> np.ndarray:
    """Return between consecutive equity entries with cash flows stripped out.

    Deposits count as arriving at the *start* of the period (they were there
    to be invested) and withdrawals as leaving at the *end* (the money was
    invested right up until it went out):

        r = (balance + withdrawals) / (prev_balance + contributions) - 1

    The old formula took withdrawals out at the start too, so the base became
    prev − withdrawal. Draining an account (67,827 then −67,495) left a base of
    a few hundred dollars and printed +1,870%, and the next withdrawal pushed
    it to −100%. That froze the whole curve at zero from then on. With this
    formula a withdrawal can't shrink the base, and a period with next to no
    capital at work counts as 0% instead of dividing by almost nothing. The
    first entry is the baseline (0%).
    """
    bal = pd.Series(balance, dtype=float).reset_index(drop=True)
    con = pd.Series(contributions, dtype=float).fillna(0.0).reset_index(drop=True)
    wd  = pd.Series(withdrawals, dtype=float).fillna(0.0).reset_index(drop=True)
    base = bal.shift(1) + con
    ret = np.where(base >= EQUITY_MIN_CAPITAL, (bal + wd) / base.where(base != 0, np.nan) - 1, 0.0)
    ret = np.nan_to_num(ret.astype(float), nan=0.0)
    if len(ret):
        ret[0] = 0.0
    return ret

def _is_open(row) -> bool:
    return pd.isna(row["exit_date"])


def _annualize_ev(ev, avg_days, mode: str):
    """EV per trade scaled to a year of back-to-back trades (365 ÷ avg days).

    In % mode each trade's return is on the whole position, so a year of them
    compounds: (1 + EV)^(trades per year) − 1. Adding them up instead could
    print a loss worse than −100%. $, R and Acct. % are fixed amounts per
    trade, so those add up.
    """
    if ev is None or not avg_days or avg_days <= 0:
        return None
    n = 365 / avg_days
    if mode == "%":
        g = 1 + ev / 100
        return (g ** n - 1) * 100 if g > 0 else -100.0
    return ev * n


def _trade_days_held(df: pd.DataFrame) -> pd.Series:
    """Calendar days each trade has tied up capital, for Expected Ann. Return.

    An open trade is held until today. Its `_date` is its entry date (that's
    what places it on the timeline), and measuring from that gave every open
    trade 0 days, which dragged the average down and inflated the annualised
    figure whenever open trades were included. A trade opened and closed the
    same day counts as 1 day: averaging in zeros implied capital that could be
    turned over endlessly.
    """
    _entry = pd.to_datetime(df["entry_date"], errors="coerce")
    _exit  = pd.to_datetime(df["exit_date"], errors="coerce")
    _end   = _exit.fillna(pd.Timestamp.today().normalize())
    return (_end - _entry).dt.days.dropna().clip(lower=1)


def _native_quote(row, live_data: dict):
    """(native live price, USD per 1 native unit) for an open trade logged in
    the same non-USD currency its listing quotes in; None otherwise."""
    ccy = trade_currency(row)
    if ccy == "USD":
        return None
    q = live_data.get(_get_live_ticker(row)) or {}
    lpn, lp = q.get("price_native"), q.get("price")
    if q.get("ccy") != ccy or not lpn or lp is None:
        return None
    return float(lpn), float(lp) / float(lpn)


def _live_mark_usd(row, live_data: dict):
    """The live price to subtract a trade's stored (USD) entry price from.

    A foreign trade is marked to market in its own currency first: its P&L is
    (live − entry) in that currency, then converted to USD at today's rate. The
    stored entry price was converted at the entry date's rate, so subtracting
    it from a USD-converted quote would book every move in the exchange rate
    as trading P&L — a position whose price hadn't moved would show a profit
    or loss. This returns the USD price that makes (mark − entry_price) equal
    the native P&L at today's rate, so every caller's existing arithmetic
    stays correct. USD trades get the plain quote."""
    lp = (live_data.get(_get_live_ticker(row)) or {}).get("price")
    if lp is None:
        return None
    nq = _native_quote(row, live_data)
    ep = row.get("entry_price")
    try:
        fx_e = float(row.get("fx_rate_entry") or 0)
        ep = float(ep)
    except (TypeError, ValueError):
        return lp
    if not nq or not fx_e or pd.isna(ep):
        return lp
    lpn, fx_now = nq
    return ep + (lpn - ep / fx_e) * fx_now


def _pnl_numeric(row, live_data: dict):
    qty        = row["quantity"]
    ep         = row["entry_price"]
    multiplier = float(row.get("multiplier") or 1.0)
    side       = str(row.get("side") or "long").lower()
    if not qty or not ep:
        return None
    if _is_open(row):
        lp = _live_mark_usd(row, live_data)
        if lp is None:
            return None
        raw = (lp - ep) * qty * multiplier
        return -raw if side == "short" else raw
    xp = row["exit_price"]
    if xp is None or (isinstance(xp, float) and pd.isna(xp)):
        return None
    raw = (float(xp) - ep) * qty * multiplier
    return -raw if side == "short" else raw


def _hex_to_rgba(hex_color: str, alpha: float) -> str:
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return f"rgba({r},{g},{b},{alpha})"


_SORT_PLACEHOLDERS = {"", "—", "-", "N/A", "n/a", "nan", "None", "<NA>"}
# Optional sign, up to 4 non-digit currency chars (e.g. "$", "C$", "HK$", "€"),
# optional sign again, the number, then an optional %, x or R suffix and an
# optional trailing-stop tag ("$5.00 ▲2%").
_SORT_NUM_PATTERN = (
    r"^\s*([+-]?)\s*[^\d\s+\-.,]{0,4}?\s*([+-]?)\s*(\d[\d,]*\.?\d*|\.\d+)\s*(?:%|x|R)?(?:\s*▲.*)?\s*$"
)


def _sortable_values(df: pd.DataFrame, settings: dict):
    """A copy of df where columns made entirely of formatted numbers (or dates
    in the user's date format) hold real floats/timestamps, plus the positions
    of the columns that were converted. Any column with a cell that doesn't
    parse cleanly is left as text.

    Placeholder cells ("—") get -inf / the earliest timestamp rather than
    NaN: Arrow turns NaN into null, and st.dataframe draws a null as "None"
    whatever its display text says. So placeholders sort as the lowest value."""
    date_pat = DATE_FORMATS[resolve_date_format(settings)][0]
    out, converted = df.copy(), []
    for j, col in enumerate(df.columns):
        vals = df.iloc[:, j].astype(str).str.strip()
        real = ~vals.isin(_SORT_PLACEHOLDERS)
        if not real.any():
            continue
        m = vals[real].str.extract(_SORT_NUM_PATTERN)
        if m[2].notna().all():
            neg = ((m[0] == "-") | (m[1] == "-")).to_numpy()
            nums = m[2].str.replace(",", "", regex=False).astype(float).to_numpy()
            col_vals = np.full(len(df), -np.inf)
            col_vals[real.to_numpy()] = np.where(neg, -nums, nums)
            out.isetitem(j, col_vals)
            converted.append(j)
            continue
        dates = pd.to_datetime(vals[real], format=date_pat, errors="coerce")
        if dates.notna().all():
            col_vals = pd.Series(pd.Timestamp.min, index=df.index, dtype="datetime64[ns]")
            col_vals[real] = dates
            out.isetitem(j, col_vals)
            converted.append(j)
    return out, converted


def _style_table(df: pd.DataFrame, settings: dict, group_keys: "pd.Series | None" = None):
    pct_acct_yellow = float(settings.get("pct_account_yellow", 5))
    pct_acct_red    = float(settings.get("pct_account_red",    10))
    stop_unit       = settings.get("stop_dist_unit", "%")
    stop_yellow     = float(settings.get("stop_dist_yellow", 5))
    stop_red        = float(settings.get("stop_dist_red",    2))
    stop_col        = {"%" : "Stop Dist %", "$": "Stop Dist $", "ATR": "Stop Dist ATR"}.get(stop_unit, "Stop Dist %")

    # Row color-coding settings
    rc_enabled = settings.get("row_color_enabled", "0") == "1"
    rc_style   = settings.get("row_color_style",   "text")   # "text" | "row"
    rc_op      = settings.get("color_open_profit",   "#2ecc71")
    rc_ol      = settings.get("color_open_loss",     "#e74c3c")
    rc_cp      = settings.get("color_closed_profit", "#27ae60")
    rc_cl      = settings.get("color_closed_loss",   "#c0392b")

    sign_cols = {"P&L", "Realized P&L $", "Acct P&L %", "Ann. P&L",
                 "Day P&L", "Day P&L %", "Locked-in Profit", "Open Risk",
                 "Day's Change", "Day Change %", "Realized P&L %", "Ann. Return %",
                 "Unrealized P&L %", "Unrealized Ann. Return %"}

    today_date = pd.Timestamp.today().date()
    cols       = df.columns.tolist()
    n_rows     = len(df)

    # Build style array as a 2-D list (rows × cols) using vectorised ops per column.
    # This avoids a Python-level loop over every cell and is 5-10× faster than
    # df.style.apply(row_fn, axis=1) for large DataFrames.
    styles = [[""] * len(cols) for _ in range(n_rows)]

    # Closed-row dim — precompute as a boolean mask
    is_closed_mask = (df["Status"] == "Closed").to_numpy() if "Status" in df.columns else np.zeros(n_rows, dtype=bool)

    # Row color-coding pre-pass: determine per-row base style
    row_base = [""] * n_rows  # stores the base style per row for sign_col merging
    if rc_enabled and "P&L" in df.columns:
        pnl_col_vals = df["P&L"].astype(str)
        for i in range(n_rows):
            v = pnl_col_vals.iloc[i]
            try:
                num = float(v.replace("$", "").replace(",", "").replace("+", "").strip())
                is_profit = num > 0
                is_loss   = num < 0
            except (ValueError, AttributeError):
                continue
            if not is_profit and not is_loss:
                continue
            closed = bool(is_closed_mask[i])
            if closed:
                color = rc_cp if is_profit else rc_cl
            else:
                color = rc_op if is_profit else rc_ol
            if rc_style == "row":
                base = f"background-color:{_hex_to_rgba(color, 0.25)}"
            else:
                base = f"color:{color}"
            row_base[i] = base
            for j in range(len(cols)):
                styles[i][j] = base

    for j, col in enumerate(cols):
        col_vals = df[col].astype(str)

        if col in sign_cols:
            for i, v in enumerate(col_vals):
                if v.startswith("+"):
                    sign_style = "color:#2ecc71;font-weight:bold"
                elif v.startswith("-"):
                    sign_style = "color:#e74c3c;font-weight:bold"
                else:
                    continue
                base = row_base[i]
                if rc_enabled and base:
                    if rc_style == "row":
                        # Keep background tint, add sign color as text
                        styles[i][j] = f"{base};{sign_style}"
                    else:
                        # Text mode: custom color already set; just add bold
                        styles[i][j] = f"{base};font-weight:bold"
                else:
                    styles[i][j] = sign_style

        elif col == "Earnings":
            for i, v in enumerate(col_vals):
                if is_closed_mask[i] or not v or v in ("—", ""):
                    continue
                try:
                    d  = pd.to_datetime(v).date()
                    bd = int(np.busday_count(today_date, d))
                    if bd >= 0:
                        if bd < 5:
                            styles[i][j] = "background-color:#FF0000;color:#FFFFFF;font-weight:bold"
                        elif bd < 10:
                            styles[i][j] = "background-color:#FFD700;color:#000000;font-weight:bold"
                except Exception:
                    pass

        elif col == "% of Account":
            for i, v in enumerate(col_vals):
                try:
                    num = float(v.replace("%", "").replace("$", "").replace(",", "").strip())
                    if num > pct_acct_red:
                        styles[i][j] = "color:#e74c3c;font-weight:bold"
                    elif num > pct_acct_yellow:
                        styles[i][j] = "color:#f39c12"
                except Exception:
                    pass

        elif col == stop_col:
            for i, v in enumerate(col_vals):
                if v == "—":
                    continue
                try:
                    num = float(v.replace("%", "").replace("$", "").replace(",", "").strip())
                    if num < stop_red:
                        styles[i][j] = "color:#e74c3c;font-weight:bold;text-decoration:underline"
                    elif num < stop_yellow:
                        styles[i][j] = "color:#f39c12"
                except Exception:
                    pass

        elif not rc_enabled:
            # Only dim closed rows when color coding is off (color coding provides the distinction)
            for i in range(n_rows):
                if is_closed_mask[i]:
                    styles[i][j] = "color:#888888"

    _pos_map = {label: i for i, label in enumerate(df.index)}
    def _apply_row(row):
        return pd.Series(styles[_pos_map[row.name]], index=row.index)

    # Every cell arrives pre-formatted as text ("$1,234.56", "+12.3%",
    # "03/14/2025"), and st.dataframe sorts by the underlying value — so a
    # header click sorted "$9.00" above "$10,000.00". Hand the Styler real
    # numbers/dates underneath and pin each cell's display back to its
    # original text: sorting is by value, what's shown is unchanged.
    sort_df, sort_cols = _sortable_values(df, settings)
    styled = sort_df.style
    if sort_cols and isinstance(getattr(styled, "_display_funcs", None), dict):
        for j in sort_cols:
            for i, text in enumerate(df.iloc[:, j].astype(str)):
                styled._display_funcs[(i, j)] = (lambda _v, _s=text: _s)
    else:
        styled = df.style
    styled = styled.apply(_apply_row, axis=1)

    if group_keys is not None and len(group_keys):
        _palette   = ["rgba(100,149,237,0.13)", "rgba(144,238,144,0.10)"]
        _group_idx: dict = {}
        for grp in group_keys:
            g = str(grp) if grp and not pd.isna(grp) else ""
            if g and g not in _group_idx:
                _group_idx[g] = len(_group_idx) % len(_palette)

        # Align group_keys by position to the display DataFrame's index labels
        _label_to_grp = dict(zip(df.index, group_keys))

        def _band_row(row):
            g = str(_label_to_grp.get(row.name, ""))
            if g and g not in ("nan", "None") and g in _group_idx:
                c = _palette[_group_idx[g]]
                return [f"background-color:{c}" for _ in row]
            return ["" for _ in row]

        styled = styled.apply(_band_row, axis=1)

    return styled


@st.cache_data(show_spinner=False)
def compute_stats(pnl_tuple: tuple, dates_tuple: tuple, account_balance: float) -> dict:
    pnl_series   = pd.Series(pnl_tuple, dtype=float)
    dates_series = pd.Series(dates_tuple)
    if len(pnl_series) == 0:
        return {}
    winners = pnl_series[pnl_series > 0]
    losers  = pnl_series[pnl_series < 0]
    n       = len(pnl_series)
    stats   = {
        "total":         n,
        "win_rate":      len(winners) / n * 100 if n else 0,
        "avg_winner":    float(winners.mean()) if len(winners) > 0 else None,
        "std_winner":    float(winners.std())  if len(winners) > 1 else None,
        "avg_loser":     float(losers.mean())  if len(losers)  > 0 else None,
        "std_loser":     float(losers.std())   if len(losers)  > 1 else None,
        "sharpe":  None, "sortino": None, "max_dd": None, "recovery_days": None,
        "calmar":  None, "var_95":  None,
    }
    # Historical VaR 95 %: worst 5th-percentile single-trade outcome
    if len(pnl_series) >= 5:
        stats["var_95"] = float(np.percentile(pnl_series, 5))
    # Daily-annualised Sharpe & Sortino (same basis as benchmark calculations)
    if account_balance and account_balance > 0 and len(dates_series) > 1:
        try:
            _dates_dt  = pd.to_datetime(dates_series).dt.normalize()
            _daily_pnl = pd.Series(pnl_series.values, index=_dates_dt).groupby(level=0).sum()
            # Fill every calendar day in range with 0 so std reflects idle periods
            _full_idx  = pd.date_range(_daily_pnl.index.min(), _daily_pnl.index.max(), freq="D")
            _daily_pnl = _daily_pnl.reindex(_full_idx, fill_value=0.0)
            _daily_r   = _daily_pnl / account_balance
            _mean_r    = float(_daily_r.mean())
            _std_r     = float(_daily_r.std(ddof=1)) if len(_daily_r) > 1 else None
            _neg_r     = _daily_r[_daily_r < 0]
            _std_down  = float(_neg_r.std(ddof=1)) if len(_neg_r) > 1 else None
            _ann       = 252 ** 0.5
            stats["sharpe"]  = _mean_r / _std_r   * _ann if _std_r  and _std_r  > 0 else None
            stats["sortino"] = _mean_r / _std_down * _ann if _std_down and _std_down > 0 else None
        except Exception:
            pass
    if len(dates_series) > 0:
        # Drawdown runs on *daily* totals. Trade by trade, the legs of a spread
        # closed the same day (or any same-day trades) were summed in arbitrary
        # order, so a +$18.9k leg followed by its −$11.6k and −$7.7k legs read
        # as a $19k drawdown that never happened in the account. Within a day
        # the order isn't known; the day's net is.
        _daily       = (pd.Series(pnl_series.values,
                                  index=pd.to_datetime(dates_series).dt.normalize())
                        .groupby(level=0).sum().sort_index())
        sorted_pnl   = pd.Series(_daily.values)
        sorted_dates = pd.Series(_daily.index)
        cum          = sorted_pnl.cumsum()
        running_max  = cum.cummax()
        drawdown     = running_max - cum
        max_dd       = float(drawdown.max())
        stats["max_dd"] = max_dd
        if account_balance and account_balance > 0:
            stats["max_dd_pct"] = max_dd / account_balance * 100
        if max_dd > 0:
            trough_i    = int(drawdown.idxmax())
            trough_date = sorted_dates.iloc[trough_i]
            peak_val    = float(running_max.iloc[trough_i])
            post_cum    = cum.iloc[trough_i + 1:]
            post_dates  = sorted_dates.iloc[trough_i + 1:]
            if not post_cum[post_cum >= peak_val].empty:
                rec_date = post_dates.iloc[int((post_cum >= peak_val).values.argmax())]
                stats["recovery_days"] = (rec_date - trough_date).days
        else:
            stats["recovery_days"] = 0
        # Calmar: annualised return / max drawdown (both as fraction of account)
        if account_balance and account_balance > 0 and max_dd > 0:
            date_span_days = max(1, (sorted_dates.iloc[-1] - sorted_dates.iloc[0]).days)
            # Compounded, like every other annualised return in the app (it was
            # linear: total ÷ balance × 365 ÷ days, which overstates short spans
            # and understates long ones next to the Equity Curve's CAGR).
            _growth = 1 + pnl_series.sum() / account_balance
            ann_ret = _growth ** (365.25 / date_span_days) - 1 if _growth > 0 else -1.0
            stats["calmar"] = ann_ret / (max_dd / account_balance)
    return stats


# ── DB functions ───────────────────────────────────────────────────────────────

def load_trades() -> pd.DataFrame:
    with get_connection() as conn:
        _df = pd.read_sql("""
            SELECT
                t.id, t.entry_date, t.ticker, t.quantity, t.entry_price,
                t.exit_date, t.exit_price,
                t.notes, t.stop_enabled, t.opening_stop, t.current_stop,
                t.trail_type, t.trail_amount,
                t.instrument_type, t.expiration, t.strike, t.option_type,
                t.multiplier, t.leg_group, t.leg_label, t.side,
                t.chart_notes, t.earnings_date,
                t.commission, t.underlying_price_at_entry,
                t.account_name, t.roll_group, t.exchange, t.plan_id,
                t.native_currency, t.fx_rate_entry, t.fx_rate_exit,
                GROUP_CONCAT(tg.name, ', ') AS tags
            FROM trades t
            LEFT JOIN trade_tags tt ON tt.trade_id = t.id
            LEFT JOIN tags tg       ON tg.id = tt.tag_id
            GROUP BY t.id
            ORDER BY t.entry_date DESC
        """, conn)
    # GROUP_CONCAT gives no order, so a trade's tags read alphabetically.
    _df["tags"] = _df["tags"].map(
        lambda v: ", ".join(sorted((x.strip() for x in v.split(",") if x.strip()), key=str.lower))
        if isinstance(v, str) else v)
    return _df


def load_accounts() -> list[str]:
    with get_connection() as conn:
        rows = conn.execute("SELECT name FROM accounts ORDER BY name").fetchall()
        names = [r[0] for r in rows]
    return names if names else ["Default"]


def add_account(name: str):
    with get_connection() as conn:
        conn.execute("INSERT OR IGNORE INTO accounts (name) VALUES (?)", (name.strip(),))


def delete_account(name: str):
    with get_connection() as conn:
        conn.execute("DELETE FROM accounts WHERE name=? AND name != 'Default'", (name,))


def load_account_balances() -> dict[str, float]:
    with get_connection() as conn:
        rows = conn.execute("SELECT name, COALESCE(balance, 0) FROM accounts").fetchall()
    return {r[0]: float(r[1]) for r in rows}


def set_account_balances(balances: dict[str, float]):
    with get_connection() as conn:
        conn.executemany("UPDATE accounts SET balance=? WHERE name=?",
                         [(float(v), k) for k, v in balances.items()])


def load_tags() -> list[dict]:
    with get_connection() as conn:
        # NOCASE: plain ORDER BY name puts every lowercase tag after "Z".
        rows = conn.execute("SELECT id, name, description FROM tags "
                            "ORDER BY name COLLATE NOCASE").fetchall()
        return [dict(r) for r in rows]


def load_equity_entries() -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, date, balance, contributions, withdrawals FROM equity_entries ORDER BY date"
        ).fetchall()
        return [dict(r) for r in rows]


def upsert_equity_entry(date: str, balance: float, contributions: float = 0.0, withdrawals: float = 0.0):
    with get_connection() as conn:
        conn.execute(
            """INSERT INTO equity_entries (date, balance, contributions, withdrawals)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(date) DO UPDATE SET
                   balance=excluded.balance,
                   contributions=excluded.contributions,
                   withdrawals=excluded.withdrawals""",
            (date, balance, contributions, withdrawals),
        )


def save_flex_daily_nav(flex_result: dict) -> int:
    """Write a Flex report's day-by-day NAV into the equity curve.

    Every Flex fetch/upload carries `daily_nav` (one row per reporting day from
    ChangeInNAV), but only the dedicated Data → File Import button used to save
    it — so routine trade imports left the curve frozen at the last time that
    button was pressed. Calling this from every Flex load keeps the curve current.
    Upserts by date, so re-running is harmless; a signature in session state
    skips the write when the same report is seen again on a rerun.
    Returns the number of rows written (0 when skipped or empty).
    """
    _nav = (flex_result or {}).get("daily_nav") or []
    if not _nav:
        return 0
    _sig = (len(_nav), _nav[0]["date"], _nav[-1]["date"], _nav[-1]["balance"])
    if st.session_state.get("_flex_nav_saved_sig") == _sig:
        return 0
    with get_connection() as conn:
        conn.executemany(
            """INSERT INTO equity_entries (date, balance, contributions, withdrawals)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(date) DO UPDATE SET
                   balance=excluded.balance,
                   contributions=excluded.contributions,
                   withdrawals=excluded.withdrawals""",
            [(r["date"], float(r["balance"]),
              float(r.get("contributions", 0.0) or 0.0),
              float(r.get("withdrawals", 0.0) or 0.0)) for r in _nav],
        )
    st.session_state["_flex_nav_saved_sig"] = _sig
    applog("INFO", "Flex", f"Equity curve updated with {len(_nav)} daily balance(s) "
           f"({_nav[0]['date']} to {_nav[-1]['date']})")
    _cached_load_equity_entries.clear()
    _bust("_v_equity")
    return len(_nav)


def sync_ib_stops(host: str, port: int, cid: int) -> dict:
    """Pull working stop orders from TWS/Gateway and write them onto the open
    trades they protect: current_stop = the order's trigger price, stops
    switched on, and opening_stop filled in only when the trade has none (so a
    stop you recorded at entry is never overwritten). A trailing stop's trigger
    is saved as a plain stop price -- it's refreshed on every sync -- rather than
    re-deriving it from trail settings the log can't see.

    Returns {orders, matches, updated, unmatched_orders}; raises on connection
    errors so callers can show them.
    """
    with _ib_mod.IBClient(host, port, cid) as _ib:
        _orders = _ib.get_open_stop_orders()
    with get_connection() as conn:
        _cur = conn.execute(
            """SELECT id, ticker, side, instrument_type, expiration, strike,
                      option_type, current_stop, opening_stop, stop_enabled
                 FROM trades WHERE exit_date IS NULL""")
        _cols = [c[0] for c in _cur.description]
        _open = [dict(zip(_cols, r)) for r in _cur.fetchall()]
    _matches = _ib_mod.match_stops_to_trades(_orders, _open)
    _changed = [m for m in _matches if m["changed"]]
    if _changed:
        with get_connection() as conn:
            conn.executemany(
                """UPDATE trades SET current_stop=?, stop_enabled=1,
                          opening_stop=COALESCE(opening_stop, ?)
                    WHERE id=?""",
                [(m["stop_price"], m["stop_price"], m["trade_id"]) for m in _changed],
            )
        _cached_load_trades.clear()
        _bust("_v_trades")
    _matched_tk = {(m["ticker"] or "").upper() for m in _matches}
    applog("INFO", "IB", f"Stop sync: {len(_orders)} stop order(s) in TWS, "
           f"{len(_matches)} open trade(s) matched, {len(_changed)} updated",
           "\n".join(f"#{m['trade_id']} {m['ticker']} {m['side']} -> {m['stop_price']} "
                     f"({m['order_type']}), was {m['old_current_stop']}" for m in _changed))
    return {
        "orders":           _orders,
        "matches":          _matches,
        "updated":          len(_changed),
        "unmatched_orders": [o for o in _orders if (o["ticker"] or "").upper() not in _matched_tk],
    }


def delete_equity_entry(entry_id: int):
    with get_connection() as conn:
        conn.execute("DELETE FROM equity_entries WHERE id = ?", (entry_id,))


def clear_equity_entries():
    with get_connection() as conn:
        conn.execute("DELETE FROM equity_entries")


PLAN_ATTACHMENTS_DIR = _LOG_FILES_DIR / "plan_attachments"
PLAN_ATTACHMENTS_DIR.mkdir(exist_ok=True)


def save_trading_plan(plan: dict) -> int:
    with get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO trading_plans
               (ticker, sentiment, rationale, fundamentals, technicals,
                trade_type, hold_time, entry_signal, confirm1, confirm2,
                entry_price, profit_target, stop_loss, rr_ratio,
                instrument, expiration, strike, delta_target, notes)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                plan.get("ticker"), plan.get("sentiment"), plan.get("rationale"),
                plan.get("fundamentals"), plan.get("technicals"),
                plan.get("trade_type"), plan.get("hold_time"),
                plan.get("entry_signal"), plan.get("confirm1"), plan.get("confirm2"),
                plan.get("entry_price"), plan.get("profit_target"),
                plan.get("stop_loss"), plan.get("rr_ratio"),
                plan.get("instrument"), plan.get("expiration"),
                plan.get("strike"), plan.get("delta_target"), plan.get("notes"),
            ),
        )
        return cur.lastrowid


def load_trading_plans() -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM trading_plans ORDER BY saved_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def delete_trading_plan(plan_id: int):
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT filepath FROM trading_plan_attachments WHERE plan_id=?", (plan_id,)
        ).fetchall()
        for r in rows:
            try:
                Path(r["filepath"]).unlink(missing_ok=True)
            except Exception:
                pass
        conn.execute("DELETE FROM trading_plans WHERE id=?", (plan_id,))


def save_plan_attachment(plan_id: int, filename: str, data: bytes):
    safe_name = f"{plan_id}_{filename}"
    filepath  = PLAN_ATTACHMENTS_DIR / safe_name
    filepath.write_bytes(data)
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO trading_plan_attachments (plan_id, filename, filepath) VALUES (?,?,?)",
            (plan_id, filename, str(filepath)),
        )


def load_plan_attachments(plan_id: int) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, filename, filepath FROM trading_plan_attachments WHERE plan_id=? ORDER BY uploaded_at",
            (plan_id,),
        ).fetchall()
        return [_local_attachment(dict(r), PLAN_ATTACHMENTS_DIR) for r in rows]


def delete_plan_attachment(attachment_id: int):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT filepath FROM trading_plan_attachments WHERE id=?", (attachment_id,)
        ).fetchone()
        if row:
            try:
                Path(row["filepath"]).unlink(missing_ok=True)
            except Exception:
                pass
        conn.execute("DELETE FROM trading_plan_attachments WHERE id=?", (attachment_id,))


def get_trade_tag_ids(trade_id: int) -> list[int]:
    with get_connection() as conn:
        rows = conn.execute("SELECT tag_id FROM trade_tags WHERE trade_id = ?", (trade_id,)).fetchall()
        return [r[0] for r in rows]


def load_attachments(trade_id: int) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, filename, filepath FROM trade_attachments WHERE trade_id = ? ORDER BY uploaded_at",
            (trade_id,),
        ).fetchall()
        return [_local_attachment(dict(r), ATTACHMENTS_DIR) for r in rows]


def _local_attachment(row: dict, folder: Path) -> dict:
    """Point a stored attachment path at this install's folder when the
    stored one doesn't exist — it's an absolute path, so a log synced from
    another computer (Cloud Sync) records that computer's folder."""
    fp = row.get("filepath")
    if fp and not Path(fp).exists():
        alt = folder / fp.replace("\\", "/").rsplit("/", 1)[-1]
        if alt.exists():
            row["filepath"] = str(alt)
    return row


def _link_tags(conn, trade_id: int, tag_ids) -> None:
    """Attach tags to a trade, skipping any id that no longer exists.

    A browser session caches the tag name -> id map, so a tag deleted behind a
    live session — or a whole database swapped underneath one, which is what the
    demo DB does since launch_demo.bat re-seeds it from scratch on every launch —
    leaves the picker handing us ids that are gone. Inserting one raises
    "FOREIGN KEY constraint failed" (INSERT OR IGNORE does not cover FK errors),
    which used to roll the whole trade back. Dropping the dangling id saves the
    trade instead; the stale tag is simply not applied.
    """
    for tid in tag_ids or []:
        if conn.execute("SELECT 1 FROM tags WHERE id=?", (tid,)).fetchone():
            conn.execute(
                "INSERT OR IGNORE INTO trade_tags (trade_id, tag_id) VALUES (?, ?)",
                (trade_id, tid),
            )


def add_trade(entry_date, ticker, quantity, entry_price, exit_date, exit_price,
              notes, stop_enabled, opening_stop, tag_ids, current_stop=None,
              instrument_type="stock", expiration=None, strike=None, option_type=None,
              multiplier=1.0, leg_group=None, leg_label=None, side="long",
              spread_type=None, commission=0.0, underlying_price_at_entry=None,
              account_name="Default", roll_group=None,
              native_currency="USD", fx_rate_entry=1.0, fx_rate_exit=1.0,
              trail_type="fixed", trail_amount=None, exchange="", plan_id=None) -> int:
    with get_connection() as conn:
        cs = current_stop if current_stop is not None else (opening_stop if stop_enabled else None)
        cur = conn.execute("""
            INSERT INTO trades (entry_date, ticker, quantity, entry_price,
                                exit_date, exit_price, notes,
                                stop_enabled, opening_stop, current_stop,
                                instrument_type, expiration, strike, option_type,
                                multiplier, leg_group, leg_label, side, spread_type,
                                commission, underlying_price_at_entry, account_name, roll_group,
                                native_currency, fx_rate_entry, fx_rate_exit,
                                trail_type, trail_amount, exchange, plan_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            entry_date.isoformat() if entry_date else None,
            ticker.upper().strip(),
            quantity or None,
            entry_price or None,
            exit_date.isoformat() if exit_date else None,
            float(exit_price) if exit_price is not None else None,
            notes or None,
            1 if stop_enabled else 0,
            opening_stop if stop_enabled else None,
            cs,
            instrument_type or "stock",
            expiration.isoformat() if hasattr(expiration, "isoformat") else expiration,
            strike or None,
            option_type or None,
            float(multiplier) if multiplier else 1.0,
            leg_group or None,
            leg_label or None,
            side or "long",
            spread_type or None,
            float(commission) if commission else 0.0,
            underlying_price_at_entry or None,
            account_name or "Default",
            roll_group or None,
            native_currency or "USD",
            float(fx_rate_entry) if fx_rate_entry else 1.0,
            float(fx_rate_exit)  if fx_rate_exit is not None else None,
            trail_type or "fixed",
            float(trail_amount) if trail_amount else None,
            exchange or "",
            int(plan_id) if plan_id else None,
        ))
        trade_id = cur.lastrowid
        _link_tags(conn, trade_id, tag_ids)
        # Record the opening lot so tax-lot view starts populated
        if entry_date and entry_price and quantity:
            _lot_date = entry_date.isoformat() if hasattr(entry_date, "isoformat") else str(entry_date)
            conn.execute(
                "INSERT INTO trade_lots (trade_id, date, quantity, price, lot_type) VALUES (?,?,?,?,?)",
                (trade_id, _lot_date, float(quantity), float(entry_price), "open"),
            )
        return trade_id


_UNCHANGED = object()  # sentinel so update_trade can distinguish "leave as-is" from "set NULL"


def update_trade(trade_id, exit_date, exit_price, notes, current_stop, stop_enabled, tag_ids,
                 entry_date=None, ticker=None, quantity=None, entry_price=None,
                 opening_stop=None, instrument_type=None, expiration=None,
                 strike=None, option_type=None, multiplier=None, side=None,
                 commission=None, account_name=None,
                 trail_type=None, trail_amount=None, plan_id=_UNCHANGED,
                 native_currency=None, fx_rate_entry=None, fx_rate_exit=_UNCHANGED,
                 exchange=None):
    with get_connection() as conn:
        # Build the update dynamically — only overwrite fields that were passed
        sets = [
            "exit_date=?", "exit_price=?", "notes=?", "current_stop=?", "stop_enabled=?"
        ]
        vals = [
            exit_date.isoformat() if exit_date else None,
            float(exit_price) if exit_price is not None else None,
            notes or None,
            current_stop if stop_enabled else None,
            1 if stop_enabled else 0,
        ]
        if entry_date is not None:
            sets.append("entry_date=?")
            vals.append(entry_date.isoformat() if hasattr(entry_date, "isoformat") else entry_date)
        if ticker is not None:
            sets.append("ticker=?")
            vals.append(ticker.upper().strip())
        if quantity is not None:
            sets.append("quantity=?")
            vals.append(float(quantity))
        if entry_price is not None:
            sets.append("entry_price=?")
            vals.append(float(entry_price))
        if opening_stop is not None:
            sets.append("opening_stop=?")
            vals.append(float(opening_stop))
        if instrument_type is not None:
            sets.append("instrument_type=?")
            vals.append(instrument_type)
        if expiration is not None:
            sets.append("expiration=?")
            vals.append(expiration.isoformat() if hasattr(expiration, "isoformat") else expiration)
        if strike is not None:
            sets.append("strike=?")
            vals.append(float(strike))
        if option_type is not None:
            sets.append("option_type=?")
            vals.append(option_type)
        if multiplier is not None:
            sets.append("multiplier=?")
            vals.append(float(multiplier))
        if side is not None:
            sets.append("side=?")
            vals.append(side)
        if commission is not None:
            sets.append("commission=?")
            vals.append(float(commission))
        if account_name is not None:
            sets.append("account_name=?")
            vals.append(account_name)
        if trail_type is not None:
            sets.append("trail_type=?")
            vals.append(trail_type)
        if trail_amount is not None:
            sets.append("trail_amount=?")
            vals.append(float(trail_amount))
        if plan_id is not _UNCHANGED:
            sets.append("plan_id=?")
            vals.append(int(plan_id) if plan_id else None)
        if native_currency is not None:
            sets.append("native_currency=?")
            vals.append(str(native_currency).upper())
        if fx_rate_entry is not None:
            sets.append("fx_rate_entry=?")
            vals.append(float(fx_rate_entry))
        if exchange is not None:
            sets.append("exchange=?")
            vals.append(str(exchange).upper().strip())
        # Sentinel-guarded: clearing the exit date must be able to write NULL
        # back, which a plain `is not None` check could never express.
        if fx_rate_exit is not _UNCHANGED:
            sets.append("fx_rate_exit=?")
            vals.append(float(fx_rate_exit) if fx_rate_exit else None)
        vals.append(trade_id)
        conn.execute(f"UPDATE trades SET {', '.join(sets)} WHERE id=?", vals)
        conn.execute("DELETE FROM trade_tags WHERE trade_id=?", (trade_id,))
        _link_tags(conn, trade_id, tag_ids)
        if entry_date is not None or quantity is not None or entry_price is not None:
            _sync_opening_lot(conn, trade_id)


def _sync_opening_lot(conn, trade_id: int) -> None:
    """Make the trade's opening lot agree with its edited entry date, size and price.

    The Position view sizes and prices a position from its lots, the detail
    totals from the trade row, so an edit that changed only the trade left the
    two disagreeing. The trade row is the user's latest word. While a trade is
    open its quantity is opening + added lots - exits (closed: everything held),
    and its entry price is the size-weighted average of the opening and added
    lots, so the opening lot is solved from those. Left alone when the trade
    has no single opening lot, or the answer would be zero or negative.
    """
    t = conn.execute("SELECT entry_date, quantity, entry_price, exit_date FROM trades WHERE id=?",
                     (trade_id,)).fetchone()
    if not t or t["quantity"] is None:
        return
    lots = conn.execute("SELECT id, date, quantity, price, lot_type FROM trade_lots WHERE trade_id=?",
                        (trade_id,)).fetchall()
    opens = [l for l in lots if l["lot_type"] == "open"]
    if len(opens) != 1:
        return
    adds   = [l for l in lots if l["lot_type"] == "add"]
    add_q  = sum(float(l["quantity"] or 0) for l in adds)
    add_c  = sum(float(l["quantity"] or 0) * float(l["price"] or 0) for l in adds)
    exit_q = sum(float(l["quantity"] or 0) for l in lots if l["lot_type"] == "exit")
    q = float(t["quantity"])
    open_q = q - add_q + (exit_q if not t["exit_date"] else 0.0)
    if open_q <= 1e-9:
        return
    lot = opens[0]
    new_date = t["entry_date"] or lot["date"]
    new_px = float(lot["price"] or 0)
    if t["entry_price"] is not None:
        _px = (float(t["entry_price"]) * (open_q + add_q) - add_c) / open_q
        if _px > 0:
            new_px = _px
    if (new_date != lot["date"] or abs(open_q - float(lot["quantity"] or 0)) > 1e-9
            or abs(new_px - float(lot["price"] or 0)) > 1e-9):
        conn.execute("UPDATE trade_lots SET date=?, quantity=?, price=? WHERE id=?",
                     (new_date, open_q, new_px, lot["id"]))


def repair_opening_lots() -> int:
    """One pass over trades whose only lot is an opening lot that no longer
    matches the trade (an edit before _sync_opening_lot existed). Returns the
    number of lots corrected."""
    with get_connection() as conn:
        rows = conn.execute(
            """SELECT t.id FROM trades t JOIN trade_lots l ON l.trade_id = t.id
               WHERE l.lot_type = 'open'
                 AND (SELECT COUNT(*) FROM trade_lots x WHERE x.trade_id = t.id) = 1
                 AND (l.date IS NOT t.entry_date
                      OR ABS(l.quantity - t.quantity) > 1e-9
                      OR ABS(l.price - t.entry_price) > 1e-9)""").fetchall()
        for r in rows:
            _sync_opening_lot(conn, int(r["id"]))
    return len(rows)


def update_spread_group(trade_ids: list, leg_group: str | None, spread_type: str | None):
    with get_connection() as conn:
        for tid in trade_ids:
            conn.execute(
                "UPDATE trades SET leg_group=?, spread_type=? WHERE id=?",
                (leg_group or None, spread_type or None, tid),
            )


def update_chart_notes(trade_id: int, notes: str):
    with get_connection() as conn:
        conn.execute("UPDATE trades SET chart_notes=? WHERE id=?", (notes or None, trade_id))


def update_earnings_override(trade_id: int, date_str: str):
    with get_connection() as conn:
        conn.execute("UPDATE trades SET earnings_date=? WHERE id=?", (date_str or None, trade_id))


def send_earnings_email(alerts: list[dict], settings: dict) -> str:
    """Send earnings alert email. Returns '' on success or error message."""
    host    = settings.get("smtp_host", "")
    port    = int(settings.get("smtp_port", 587) or 587)
    user    = settings.get("smtp_user", "")
    pwd     = settings.get("smtp_pass", "")
    to_addr = settings.get("smtp_to", "")
    if not all([host, user, pwd, to_addr]):
        return "SMTP not fully configured."
    rows = "".join(
        f"<tr><td>{a['ticker']}</td><td>{a['earnings_date']}</td><td>{a['bdays']} trading days</td></tr>"
        for a in alerts
    )
    body = f"""<html><body>
<h2>Upcoming Earnings Alert</h2>
<table border="1" cellpadding="6" cellspacing="0">
<tr><th>Ticker</th><th>Earnings Date</th><th>Days Away</th></tr>
{rows}
</table>
<p>Generated by Trade Log</p>
</body></html>"""
    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"Earnings Alert — {len(alerts)} position(s)"
    msg["From"]    = user
    msg["To"]      = to_addr
    msg.attach(MIMEText(body, "html"))
    try:
        with smtplib.SMTP(host, port, timeout=10) as srv:
            srv.ehlo()
            srv.starttls()
            srv.login(user, pwd)
            srv.sendmail(user, to_addr, msg.as_string())
        return ""
    except Exception as exc:
        return str(exc)


def add_trade_lot(trade_id: int, date: str, quantity: float, price: float,
                  lot_type: str = "add", notes: str = "") -> int:
    with get_connection() as conn:
        cur = conn.execute(
            "INSERT INTO trade_lots (trade_id, date, quantity, price, lot_type, notes) VALUES (?,?,?,?,?,?)",
            (trade_id, date, quantity, price, lot_type, notes or ""),
        )
        return cur.lastrowid


def load_trade_lots(trade_id: int) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT id, date, quantity, price, lot_type, notes FROM trade_lots WHERE trade_id=? ORDER BY date, id",
            (trade_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def load_lots_for_trades(trade_ids: list) -> dict[int, list[dict]]:
    """Return {trade_id: [lot, ...]} for a list of trade IDs in one query."""
    if not trade_ids:
        return {}
    placeholders = ",".join("?" for _ in trade_ids)
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT id, trade_id, date, quantity, price, lot_type, notes "
            f"FROM trade_lots WHERE trade_id IN ({placeholders}) ORDER BY date, id",
            trade_ids,
        ).fetchall()
    result: dict[int, list] = {tid: [] for tid in trade_ids}
    for r in rows:
        result[r["trade_id"]].append(dict(r))
    return result


def load_dividends_for_trades(trade_ids: list) -> dict[int, list[dict]]:
    """Return {trade_id: [div, ...]} for a list of trade IDs in one query."""
    if not trade_ids:
        return {}
    placeholders = ",".join("?" for _ in trade_ids)
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT id, trade_id, ex_date, amount_per_share, quantity, total_amount, notes "
            f"FROM trade_dividends WHERE trade_id IN ({placeholders}) ORDER BY ex_date, id",
            trade_ids,
        ).fetchall()
    result: dict[int, list] = {tid: [] for tid in trade_ids}
    for r in rows:
        result[r["trade_id"]].append(dict(r))
    return result


def delete_trade_lot(lot_id: int):
    with get_connection() as conn:
        conn.execute("DELETE FROM trade_lots WHERE id=?", (lot_id,))


# ── Dividend helpers ───────────────────────────────────────────────────────────

def add_trade_dividend(trade_id: int, ex_date: str, amount_per_share: float,
                       quantity: float | None = None, notes: str = "") -> int:
    total = (amount_per_share * quantity) if quantity else None
    with get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO trade_dividends
               (trade_id, ex_date, amount_per_share, quantity, total_amount, notes)
               VALUES (?,?,?,?,?,?)""",
            (trade_id, ex_date, amount_per_share, quantity, total, notes or ""),
        )
        return cur.lastrowid


def load_trade_dividends(trade_id: int) -> list[dict]:
    with get_connection() as conn:
        rows = conn.execute(
            """SELECT id, ex_date, amount_per_share, quantity, total_amount, notes
               FROM trade_dividends WHERE trade_id=? ORDER BY ex_date, id""",
            (trade_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def delete_trade_dividend(div_id: int):
    with get_connection() as conn:
        conn.execute("DELETE FROM trade_dividends WHERE id=?", (div_id,))


def update_position(trade_id: int, add_qty: float, add_price: float, add_date: str | None = None):
    import datetime as _dt
    with get_connection() as conn:
        row = conn.execute("SELECT quantity, entry_price FROM trades WHERE id=?", (trade_id,)).fetchone()
        if not row:
            raise ValueError(f"Trade {trade_id} not found")
        old_qty   = float(row["quantity"] or 0)
        old_price = float(row["entry_price"] or 0)
        new_qty   = old_qty + add_qty
        new_avg   = (old_qty * old_price + add_qty * add_price) / new_qty if new_qty else 0
        conn.execute("UPDATE trades SET quantity=?, entry_price=? WHERE id=?",
                     (new_qty, new_avg, trade_id))
    # Record lot outside the main connection (lots table is a separate write)
    lot_date = add_date or _dt.date.today().isoformat()
    add_trade_lot(trade_id, lot_date, add_qty, add_price, lot_type="add")
    return new_qty, new_avg


def partial_exit_trade(trade_id: int, exit_qty: float, exit_price: float, exit_date,
                       fx_rate_exit=None):
    """Record selling part of an open position.

    Each call logs an "exit" lot and reduces the position's remaining open
    quantity. The trade stays open (``exit_date`` NULL) while shares remain.
    Once everything has been sold, the trade is closed with the size-weighted
    average of all exit prices, and its quantity is restored to the full amount
    held so realised P&L (exit − entry) × quantity is computed over the whole
    position. Returns the remaining open quantity (0.0 when fully closed).

    ``exit_price`` is USD, like every stored price — the caller converts from
    the trade's own currency first and passes the rate it used as
    ``fx_rate_exit``, which is stamped onto the trade when it fully closes.
    """
    exit_date_str = (
        exit_date.isoformat() if hasattr(exit_date, "isoformat") else (str(exit_date) if exit_date else None)
    )
    add_trade_lot(trade_id, exit_date_str or "", float(exit_qty), float(exit_price), lot_type="exit")

    with get_connection() as conn:
        row = conn.execute("SELECT quantity FROM trades WHERE id=?", (trade_id,)).fetchone()
        live_qty  = float(row["quantity"] or 0) if row else 0.0
        remaining = live_qty - float(exit_qty)
        # Tolerate floating-point dust from fractional shares.
        if remaining <= 1e-9:
            # Fully out — close the trade. Restore quantity to the total held
            # (the sum of every exit piece) and use the size-weighted exit price
            # so realised P&L = (avg exit − entry) × full size.
            exits = [l for l in load_trade_lots(trade_id) if l["lot_type"] == "exit"]
            sold  = sum(l["quantity"] for l in exits)
            wavg_exit = (
                sum(l["quantity"] * l["price"] for l in exits) / sold if sold else float(exit_price)
            )
            if fx_rate_exit:
                conn.execute(
                    "UPDATE trades SET exit_date=?, exit_price=?, quantity=?, fx_rate_exit=? "
                    "WHERE id=?",
                    (exit_date_str, wavg_exit, sold, float(fx_rate_exit), trade_id),
                )
            else:
                conn.execute(
                    "UPDATE trades SET exit_date=?, exit_price=?, quantity=? WHERE id=?",
                    (exit_date_str, wavg_exit, sold, trade_id),
                )
            return 0.0
        # Still open — just shrink the live position; no exit price yet.
        conn.execute(
            "UPDATE trades SET quantity=?, exit_date=NULL, exit_price=NULL WHERE id=?",
            (remaining, trade_id),
        )
    return remaining


def delete_trade(trade_id: int):
    with get_connection() as conn:
        conn.execute("DELETE FROM trades WHERE id=?", (trade_id,))


def bulk_delete_trades(trade_ids: list):
    if not trade_ids:
        return
    placeholders = ",".join("?" for _ in trade_ids)
    with get_connection() as conn:
        conn.execute(f"DELETE FROM trades WHERE id IN ({placeholders})", trade_ids)


def find_duplicate_trade_groups() -> list:
    """Find groups of trades that look like the same fill imported more than once.

    Two trades are flagged as duplicates only when ALL of these match: ticker,
    instrument identity (type / expiration / strike / option type), side, entry
    date, quantity, and entry price. Entry date is the finest execution-time
    granularity stored, so it stands in for "same time". Returns a list of
    groups (each a dict with the shared match key and its member trade rows),
    limited to keys that have 2 or more trades. Read-only — never deletes.
    """
    from collections import defaultdict
    groups: dict = defaultdict(list)
    with get_connection() as conn:
        rows = conn.execute(
            """SELECT id, entry_date, ticker, quantity, entry_price, exit_date,
                      exit_price, side, instrument_type, expiration, strike,
                      option_type, notes
                 FROM trades ORDER BY id"""
        ).fetchall()
    for r in rows:
        key = (
            (r["ticker"] or "").upper().strip(),
            (r["instrument_type"] or "stock").lower(),
            str(r["expiration"] or ""),
            round(float(r["strike"]), 4) if r["strike"] is not None else None,
            (r["option_type"] or "").lower(),
            (r["side"] or "long").lower(),
            str(r["entry_date"] or "")[:10],
            round(float(r["quantity"]), 6) if r["quantity"] is not None else None,
            round(float(r["entry_price"]), 6) if r["entry_price"] is not None else None,
        )
        groups[key].append(dict(r))
    return [{"key": k, "trades": v} for k, v in groups.items() if len(v) >= 2]


def _scale_group_key(r) -> tuple:
    """Identity of a position for scale-in / scale-out detection.

    Everything that makes two fills part of the *same* instrument on the same
    side of the book. leg_group and roll_group are included so legs of one
    spread (or one roll chain) are never blended with another's.
    """
    return (
        (r["ticker"] or "").upper().strip(),
        (r["instrument_type"] or "stock").lower(),
        str(r["expiration"] or "")[:10],
        round(float(r["strike"]), 4) if r["strike"] is not None else None,
        (r["option_type"] or "").lower(),
        (r["side"] or "long").lower(),
        (r["account_name"] or "Default"),
        r["leg_group"] or "",
        r["roll_group"] or "",
    )


_SCALE_ACCT_IDX = 6   # position of account_name in _scale_group_key


def _scale_base_key(r) -> tuple:
    """_scale_group_key without the account."""
    k = _scale_group_key(r)
    return k[:_SCALE_ACCT_IDX] + k[_SCALE_ACCT_IDX + 1:]


def _scale_real_accounts(members) -> set:
    """Broker accounts among a set of trades. "Default" (what a trade typed in
    by hand gets) isn't one, so it doesn't count as a different account."""
    return {(m["account_name"] or "Default") for m in members} - {"Default"}


def find_scale_groups(same_day_overlaps: bool = False) -> list:
    """Find clusters of separate trade rows that are really one scaled position.

    Broker imports write one trade per fill cycle, so buying 100 on Monday and
    100 more on Wednesday before selling 200 on Friday lands as two rows. This
    walks each instrument's trades in entry order and chains any trade that was
    entered while an earlier trade in the chain was still open (its exit date is
    later, or it has no exit yet). Each chain of 2+ trades is one group.

    With ``same_day_overlaps`` False (default) a trade entered on the day an
    earlier one closed is treated as a fresh position, not a scale-in — the
    log has no intraday times, so a same-day re-entry is indistinguishable from
    a same-day add. Read-only — never writes.
    """
    from collections import defaultdict
    by_key: dict = defaultdict(list)
    with get_connection() as conn:
        rows = conn.execute(
            """SELECT id, entry_date, ticker, quantity, entry_price, exit_date,
                      exit_price, side, instrument_type, expiration, strike,
                      option_type, account_name, leg_group, roll_group, notes,
                      commission
                 FROM trades
                WHERE entry_date IS NOT NULL AND entry_date != ''
                ORDER BY entry_date, id"""
        ).fetchall()
    # A trade typed in by hand lands in account "Default", while the broker
    # fills of the same position carry the broker's account id. Grouping on the
    # raw account kept the two apart, so a position whose first buys were added
    # by hand (the broker's history didn't reach back far enough) never showed
    # up here. When an instrument has exactly one broker account, its "Default"
    # trades are treated as that account's.
    by_base: dict = defaultdict(list)
    for r in rows:
        by_base[_scale_base_key(r)].append(dict(r))
    for base, mem in by_base.items():
        accts = _scale_real_accounts(mem)
        for m in mem:
            k = list(_scale_group_key(m))
            if len(accts) == 1 and k[_SCALE_ACCT_IDX] == "Default":
                k[_SCALE_ACCT_IDX] = next(iter(accts))
            by_key[tuple(k)].append(m)

    groups: list = []
    for key, members in by_key.items():
        if len(members) < 2:
            continue
        members.sort(key=lambda t: (str(t["entry_date"])[:10], t["id"]))
        chain: list = []
        chain_end: str | None = None          # latest exit in chain; None = still open
        chain_open = False
        for t in members:
            entry = str(t["entry_date"])[:10]
            exit_ = str(t["exit_date"])[:10] if t.get("exit_date") else None
            overlaps = bool(chain) and (
                chain_open
                or (chain_end is not None
                    and (entry < chain_end or (same_day_overlaps and entry == chain_end)))
            )
            if not overlaps:
                if len(chain) >= 2:
                    groups.append({"key": key, "trades": chain})
                chain, chain_end, chain_open = [], None, False
            chain.append(t)
            if exit_ is None:
                chain_open = True
            elif chain_end is None or exit_ > chain_end:
                chain_end = exit_
        if len(chain) >= 2:
            groups.append({"key": key, "trades": chain})
    groups.sort(key=lambda g: (g["key"][0], str(g["trades"][0]["entry_date"])))
    return groups


def _scale_member_lots(member: dict, lots: list) -> tuple[list, list]:
    """Split a trade's lot ledger into (buy_lots, exit_lots), filling gaps.

    Trades created before lot tracking (or by importers) may have no lots, or
    may be closed with no exit lot recorded — synthesise those from the trade
    row so every member contributes a complete buy/exit picture. Synthesised
    lots carry no ``id`` so the caller knows to insert rather than re-point.
    """
    buys  = [dict(l) for l in lots if l["lot_type"] != "exit"]
    exits = [dict(l) for l in lots if l["lot_type"] == "exit"]
    if not buys and member.get("quantity") and member.get("entry_price") is not None:
        buys.append({
            "date": str(member["entry_date"])[:10],
            "quantity": float(member["quantity"]),
            "price": float(member["entry_price"]),
            "lot_type": "open", "notes": "",
        })
    if member.get("exit_date") and not exits:
        sold = sum(float(l["quantity"]) for l in buys)
        if sold > 0 and member.get("exit_price") is not None:
            exits.append({
                "date": str(member["exit_date"])[:10],
                "quantity": sold,
                "price": float(member["exit_price"]),
                "lot_type": "exit", "notes": "",
            })
    return buys, exits


def summarize_scale_group(members: list, lots_map: dict | None = None) -> dict:
    """Compute what a group of trades would look like merged into one.

    Mirrors the arithmetic of ``update_position`` / ``partial_exit_trade``:
    entry price is the size-weighted average of every buy lot; while any
    shares remain the position is open with ``quantity`` = remaining; once
    everything is sold the trade closes on the last exit date with the
    size-weighted average exit price and ``quantity`` = total sold.
    """
    if lots_map is None:
        lots_map = load_lots_for_trades([int(m["id"]) for m in members])
    buys: list = []
    exits: list = []
    for m in members:
        b, e = _scale_member_lots(m, lots_map.get(int(m["id"]), []))
        buys.extend(b)
        exits.extend(e)
    bought = sum(float(l["quantity"]) for l in buys)
    sold   = sum(float(l["quantity"]) for l in exits)
    avg_entry = sum(float(l["quantity"]) * float(l["price"]) for l in buys) / bought if bought else 0.0
    avg_exit  = sum(float(l["quantity"]) * float(l["price"]) for l in exits) / sold if sold else None
    remaining = bought - sold
    is_open   = remaining > 1e-9
    return {
        "entry_date": min(str(l["date"])[:10] for l in buys) if buys else None,
        "exit_date":  None if is_open else (max(str(l["date"])[:10] for l in exits) if exits else None),
        "bought": bought, "sold": sold, "remaining": max(remaining, 0.0),
        "quantity": remaining if is_open else sold,
        "avg_entry": avg_entry,
        "avg_exit": None if is_open else avg_exit,
        "is_open": is_open,
        "n_buys": len(buys), "n_exits": len(exits),
        "commission": sum(float(m.get("commission") or 0) for m in members),
    }


def consolidate_trades(trade_ids: list) -> int:
    """Merge several trade rows for one scaled position into a single trade.

    The earliest-entered trade (lowest id on ties) survives and keeps its id;
    every other member's lots, tags, attachments and dividends are re-pointed
    to it (their opening lot becomes an ``add`` lot) and the member rows are
    deleted. Closed members with no exit lot get one synthesised so the
    survivor's ledger is complete. Quantity, average entry, exit date/price
    and commission are recomputed from the merged ledger via
    ``summarize_scale_group``. Runs in one transaction. Returns the survivor id.
    """
    ids = sorted({int(i) for i in trade_ids})
    if len(ids) < 2:
        raise ValueError("Need at least two trades to consolidate")
    placeholders = ",".join("?" for _ in ids)
    with get_connection() as conn:
        members = [dict(r) for r in conn.execute(
            f"SELECT * FROM trades WHERE id IN ({placeholders})", ids
        ).fetchall()]
        if len(members) != len(ids):
            raise ValueError("One or more trades no longer exist")
        # Same rule as find_scale_groups: "Default" (entered by hand) can join
        # one broker account, but two different broker accounts never merge.
        _real_accts = _scale_real_accounts(members)
        if len({_scale_base_key(m) for m in members}) != 1 or len(_real_accts) > 1:
            raise ValueError("Trades are not the same instrument / side / account")
        members.sort(key=lambda t: (str(t["entry_date"] or "")[:10], t["id"]))
        survivor = members[0]
        sid      = int(survivor["id"])
        others   = members[1:]

        lot_rows = conn.execute(
            f"SELECT id, trade_id, date, quantity, price, lot_type, notes "
            f"FROM trade_lots WHERE trade_id IN ({placeholders}) ORDER BY date, id", ids
        ).fetchall()
        lots_map: dict = {i: [] for i in ids}
        for l in lot_rows:
            lots_map[int(l["trade_id"])].append(dict(l))
        summary = summarize_scale_group(members, lots_map)

        # Rebuild the lot ledger under the survivor. The survivor's own opening
        # lot stays "open"; every other member's buys become "add".
        for m in members:
            mid = int(m["id"])
            buys, exits = _scale_member_lots(m, lots_map[mid])
            for l in buys + exits:
                lt = l["lot_type"]
                if mid != sid and lt == "open":
                    lt = "add"
                note = (l.get("notes") or "")
                if mid != sid:
                    note = (note + " " if note else "") + f"merged from trade #{mid}"
                if l.get("id"):
                    conn.execute("UPDATE trade_lots SET trade_id=?, lot_type=?, notes=? WHERE id=?",
                                 (sid, lt, note, int(l["id"])))
                else:
                    conn.execute("INSERT INTO trade_lots (trade_id, date, quantity, price, lot_type, notes) "
                                 "VALUES (?,?,?,?,?,?)",
                                 (sid, l["date"], float(l["quantity"]), float(l["price"]), lt, note))

        other_ids = [int(m["id"]) for m in others]
        oph = ",".join("?" for _ in other_ids)
        conn.execute(f"INSERT OR IGNORE INTO trade_tags (trade_id, tag_id) "
                     f"SELECT ?, tag_id FROM trade_tags WHERE trade_id IN ({oph})", [sid, *other_ids])
        conn.execute(f"UPDATE trade_attachments SET trade_id=? WHERE trade_id IN ({oph})", [sid, *other_ids])
        conn.execute(f"UPDATE trade_dividends   SET trade_id=? WHERE trade_id IN ({oph})", [sid, *other_ids])

        # Merge free-text fields: keep distinct values in entry order.
        def _merge_text(field):
            seen, parts = set(), []
            for m in members:
                v = (m.get(field) or "").strip()
                if v and v not in seen:
                    seen.add(v)
                    parts.append(v)
            return "\n".join(parts) or None
        notes = _merge_text("notes")
        audit = "Consolidated from trades #" + ", #".join(str(i) for i in ids)
        notes = f"{notes}\n{audit}" if notes else audit

        # Stops: opening stop belongs to the first entry; current stop is the
        # most recently set one. Latest-known greeks win.
        def _last(field):
            for m in reversed(members):
                if m.get(field) is not None and m.get(field) != "":
                    return m[field]
            return None
        def _first(field):
            for m in members:
                if m.get(field) is not None and m.get(field) != "":
                    return m[field]
            return None
        closed_members = [m for m in members if m.get("exit_date")]
        last_closed = max(closed_members, key=lambda m: str(m["exit_date"])[:10]) if closed_members else None
        fx_exit = (last_closed.get("fx_rate_exit") if (last_closed and not summary["is_open"])
                   else survivor.get("fx_rate_exit"))

        conn.execute(
            """UPDATE trades SET entry_date=?, quantity=?, entry_price=?, exit_date=?, exit_price=?,
                                 notes=?, commission=?, stop_enabled=?, opening_stop=?, current_stop=?,
                                 chart_notes=?, earnings_date=?, delta=?, theta=?,
                                 underlying_price_at_entry=?, fx_rate_exit=?, plan_id=?,
                                 trail_type=?, trail_amount=?
               WHERE id=?""",
            (
                summary["entry_date"] or survivor["entry_date"],
                summary["quantity"],
                summary["avg_entry"],
                summary["exit_date"],
                summary["avg_exit"],
                notes,
                summary["commission"],
                1 if any(m.get("stop_enabled") for m in members) else 0,
                _first("opening_stop"),
                _last("current_stop"),
                _merge_text("chart_notes"),
                _first("earnings_date"),
                _last("delta"), _last("theta"),
                _first("underlying_price_at_entry"),
                fx_exit,
                _first("plan_id"),
                _last("trail_type") or "fixed",
                _last("trail_amount"),
                sid,
            ),
        )
        if _real_accts:
            # The merged trade belongs to the broker account, not "Default".
            conn.execute("UPDATE trades SET account_name=? WHERE id=?",
                         (next(iter(_real_accts)), sid))
        conn.execute(f"DELETE FROM trades WHERE id IN ({oph})", other_ids)
    return sid


_DB_REQUIRED_TABLES = ("trades", "tags", "settings")


def checkpoint_db():
    """Flush the write-ahead log back into the main .db file.

    Connections run in WAL mode, so freshly committed rows can still be sitting
    in ``tradelog.db-wal`` rather than the database file itself. Anything that
    treats the database as a *file* — downloading it, backing it up, swapping
    it out — has to checkpoint first or it ships a stale snapshot.
    """
    try:
        with get_connection() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception:
        pass


def inspect_db_file(path) -> dict:
    """Summarise a .db file so its contents can be shown before it replaces anything.

    Opens read-only and never writes. Raises ValueError when the file isn't a
    Trade Log database — the wrong file entirely, or a truncated upload, is
    caught here rather than after the live data has been overwritten.
    """
    import sqlite3 as _sq
    conn = None
    try:
        conn = _sq.connect(f"file:{path}?mode=ro", uri=True)
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    except _sq.DatabaseError as e:
        if conn is not None:
            conn.close()
        raise ValueError(f"Not a readable SQLite database ({e}).")
    try:
        missing = [t for t in _DB_REQUIRED_TABLES if t not in names]
        if missing:
            raise ValueError(
                "This doesn't look like a Trade Log database — no "
                f"{', '.join(missing)} table. Upload the file produced by "
                "**⬇️ Download DB**.")

        def _n(table, where=""):
            if table not in names:
                return 0
            try:
                return int(conn.execute(
                    f"SELECT COUNT(*) FROM {table} {where}").fetchone()[0] or 0)
            except Exception:
                return 0

        info = {
            "trades":   _n("trades"),
            "open":     _n("trades", "WHERE exit_date IS NULL OR exit_date = ''"),
            "tags":     _n("tags"),
            "accounts": _n("accounts"),
            "equity":   _n("equity_entries"),
            "plans":    _n("trading_plans"),
            "lots":     _n("trade_lots"),
        }
        try:
            row = conn.execute(
                "SELECT MIN(entry_date), MAX(entry_date) FROM trades "
                "WHERE entry_date IS NOT NULL AND entry_date != ''").fetchone()
            info["first_entry"], info["last_entry"] = row[0], row[1]
        except Exception:
            info["first_entry"] = info["last_entry"] = None
        return info
    finally:
        conn.close()


def replace_database(src_path) -> str:
    """Swap the live database for another file, keeping a safety copy first.

    Returns the path of that copy — it is the only way back, so the caller
    shows it to the user. The stale ``-wal``/``-shm`` sidecars belong to the
    file being discarded; left in place SQLite would replay them over the new
    database. ``init_db()`` runs afterwards so a file from an older release
    picks up any columns added since.

    Caches are the caller's problem: every cached frame still holds rows from
    the database that was just replaced.
    """
    import datetime as _dt
    import os as _os
    import shutil as _shu
    from db import BACKUP_DIR as _bd, DB_PATH as _p, init_db as _init

    checkpoint_db()
    _bd.mkdir(exist_ok=True)
    # Stage the incoming file beside the database first. It may itself live in
    # the backups folder — restoring one of these safety copies is the obvious
    # way back — and the copy taken below would otherwise be at risk of
    # overwriting the very file being imported. Staging in the same directory
    # also lets the swap itself be an atomic rename rather than a part-written
    # copy.
    _staged = _p.with_name(_p.name + ".incoming")
    _shu.copy2(src_path, _staged)
    try:
        _stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        safety, _n = _bd / f"before-import-{_stamp}.db", 1
        while safety.exists():
            safety = _bd / f"before-import-{_stamp}-{_n}.db"
            _n += 1
        if _p.exists():
            _shu.copy2(_p, safety)
        # Clear these *before* the swap: a leftover write-ahead log belongs to the
        # database being discarded, and SQLite would replay it over the new
        # file. If one can't be removed something else still holds the database
        # open, and overwriting underneath it would corrupt both — stop while
        # nothing has been touched.
        for _sidecar in ("-wal", "-shm"):
            _s = _p.with_name(_p.name + _sidecar)
            if not _s.exists():
                continue
            try:
                _s.unlink()
            except OSError as _e:
                raise RuntimeError(
                    f"Another copy of Trade Log still has the database open (`{_s.name}` "
                    "is locked). Close any other Trade Log windows and try again — "
                    "nothing has been changed.") from _e
        _os.replace(_staged, _p)
    finally:
        if _staged.exists():
            _staged.unlink()
    _init()
    return str(safety)


def _replace_main_db(src_path) -> str:
    """replace_database for Cloud Sync, which only ever deals in the main log.

    With another log open, replace_database would overwrite *that* log with the
    main log's cloud copy — refuse instead."""
    if not _is_main_log():
        raise RuntimeError("Cloud Sync only works on the main log — switch to it first.")
    return replace_database(src_path)


def add_tag(name: str, description: str):
    with get_connection() as conn:
        conn.execute("INSERT OR IGNORE INTO tags (name, description) VALUES (?, ?)",
                     (name.strip(), description.strip()))


def update_tag(tag_id: int, name: str, description: str):
    with get_connection() as conn:
        conn.execute("UPDATE tags SET name=?, description=? WHERE id=?",
                     (name.strip(), description.strip(), tag_id))


def delete_tag(tag_id: int):
    with get_connection() as conn:
        conn.execute("DELETE FROM tags WHERE id=?", (tag_id,))


def clear_all_tags():
    with get_connection() as conn:
        conn.execute("DELETE FROM tags")


# ── Cache-busting wrappers ──────────────────────────────────────────────────
# Re-shadow each mutating function so callers never need explicit cache calls.
# Use .clear() on the decorated function directly — this is guaranteed to
# invalidate regardless of how Streamlit hashes the cache key internally.
# _bust() still increments the version counter so the *same* cached value is
# never returned for two different logical DB states within one session.
_raw_add_trade = add_trade
def add_trade(*args, **kwargs):
    r = _raw_add_trade(*args, **kwargs)
    _cached_load_trades.clear()
    _bust("_v_trades")
    return r

_raw_update_trade = update_trade
def update_trade(*a, **kw):
    _raw_update_trade(*a, **kw)
    _cached_load_trades.clear()
    _bust("_v_trades")

_raw_delete_trade = delete_trade
def delete_trade(trade_id):
    _raw_delete_trade(trade_id)
    _cached_load_trades.clear()
    _bust("_v_trades")

_raw_bulk_delete_trades = bulk_delete_trades
def bulk_delete_trades(trade_ids: list):
    _raw_bulk_delete_trades(trade_ids)
    _cached_load_trades.clear()
    _bust("_v_trades")

# Position mutations (add-to / partial-exit) change trades.quantity and, on full
# exit, the exit fields — the trade log reads through the cached loader, so they
# must clear it the same way the create/edit/delete paths do. Without the
# .clear() the table keeps serving the pre-mutation snapshot even though the DB
# write succeeded (the action "confirms" but the log never updates).
_raw_partial_exit_trade = partial_exit_trade
def partial_exit_trade(*a, **kw):
    r = _raw_partial_exit_trade(*a, **kw)
    _cached_load_trades.clear()
    _bust("_v_trades")
    return r

_raw_consolidate_trades = consolidate_trades
def consolidate_trades(trade_ids: list):
    r = _raw_consolidate_trades(trade_ids)
    _cached_load_trades.clear()
    _bust("_v_trades")
    return r

_raw_update_position = update_position
def update_position(*a, **kw):
    r = _raw_update_position(*a, **kw)
    _cached_load_trades.clear()
    _bust("_v_trades")
    return r


def close_open_trade(trade_id: int, exit_date, exit_price_usd: float,
                     fx_rate_exit: float = 1.0, add_note: str | None = None) -> None:
    """Close an open trade outright, keeping its notes, stops and tags.

    The one-at-a-time Close in Open Positions passes these through from the
    row it already has; the bulk and spread closes and the broker
    reconciliation have only an id, so this reads them back first.
    ``exit_price_usd`` is USD like every stored price.
    """
    with get_connection() as conn:
        r = conn.execute(
            "SELECT notes, current_stop, stop_enabled, quantity FROM trades WHERE id=?", (trade_id,)
        ).fetchone()
        had_exits = conn.execute(
            "SELECT 1 FROM trade_lots WHERE trade_id=? AND lot_type='exit' LIMIT 1", (trade_id,)
        ).fetchone()
    if not r:
        raise ValueError(f"Trade {trade_id} not found")
    if had_exits:
        # Part of it was already sold. Closing the rest as one more exit piece
        # lets partial_exit_trade restore the full size and average every exit
        # price; writing exit_price directly would price the whole position at
        # the last piece and count only what was still open.
        partial_exit_trade(trade_id, float(r["quantity"] or 0), exit_price_usd, exit_date,
                           fx_rate_exit=fx_rate_exit)
        if add_note:
            append_trade_note(trade_id, add_note)
        return
    notes = r["notes"] or ""
    if add_note:
        notes = f"{notes}\n{add_note}".strip()
    update_trade(
        trade_id, exit_date, float(exit_price_usd), notes or None,
        r["current_stop"], bool(r["stop_enabled"]), get_trade_tag_ids(trade_id),
        fx_rate_exit=fx_rate_exit,
    )


def append_trade_note(trade_id: int, note: str) -> None:
    with get_connection() as conn:
        conn.execute(
            "UPDATE trades SET notes = CASE WHEN COALESCE(notes, '') = '' THEN ? "
            "ELSE notes || char(10) || ? END WHERE id=?",
            (note, note, trade_id),
        )
    _cached_load_trades.clear()
    _bust("_v_trades")


def apply_offset_pair(open_id: int, close_id: int, qty: float, note: str) -> None:
    """Turn a later opposite-side trade into the exit of an earlier one.

    ``close_id`` was the fill that closed ``open_id`` but got logged as a new
    position. ``qty`` of it becomes an exit piece on ``open_id`` at its own
    price, date and FX rate, its share of commission moves across with it,
    and what's used up is removed from ``close_id`` (the whole trade when
    nothing is left) so the fill isn't counted twice.
    """
    with get_connection() as conn:
        c = conn.execute(
            "SELECT ticker, quantity, entry_price, entry_date, commission, fx_rate_entry "
            "FROM trades WHERE id=?", (close_id,)
        ).fetchone()
        if not c:
            raise ValueError(f"Trade {close_id} not found")
        cq  = float(c["quantity"] or 0)
        com = float(c["commission"] or 0)
        moved = com * qty / cq if cq else 0.0
        conn.execute("UPDATE trades SET commission = COALESCE(commission, 0) + ? WHERE id=?",
                     (moved, open_id))
        if cq - qty <= 1e-9:
            conn.execute("DELETE FROM trades WHERE id=?", (close_id,))
        else:
            conn.execute("UPDATE trades SET quantity=?, commission=? WHERE id=?",
                         (cq - qty, com - moved, close_id))
            conn.execute("UPDATE trade_lots SET quantity=? WHERE trade_id=? AND lot_type='open'",
                         (cq - qty, close_id))
    fx = float(c["fx_rate_entry"] or 1.0)
    partial_exit_trade(open_id, qty, float(c["entry_price"] or 0), c["entry_date"],
                       fx_rate_exit=fx if fx != 1.0 else None)
    append_trade_note(open_id, f"{note} — closed by trade #{close_id}, which was logged "
                               f"as a separate opposite position of {fmt_qty(qty)}.")

_raw_add_tag = add_tag
def add_tag(*args, **kwargs):
    r = _raw_add_tag(*args, **kwargs)
    _cached_load_tags.clear()
    _bust("_v_tags")
    return r

_raw_delete_tag = delete_tag
def delete_tag(tag_id):
    _raw_delete_tag(tag_id)
    _cached_load_tags.clear()
    _bust("_v_tags")

_raw_update_tag = update_tag
def update_tag(tag_id, name, description):
    _raw_update_tag(tag_id, name, description)
    _cached_load_tags.clear()
    _bust("_v_tags")

_raw_clear_all_tags = clear_all_tags
def clear_all_tags():
    _raw_clear_all_tags()
    _cached_load_tags.clear()
    _bust("_v_tags")

_raw_set_setting = set_setting
def set_setting(key, value):
    _raw_set_setting(key, value)
    _cached_get_settings.clear()
    _bust("_v_settings")


def _close_from_broker_fill(trade_id: int, td: dict) -> None:
    """Close an open trade with a broker's close-only fill.

    The trade is often one the user typed in (the broker's history didn't reach
    its opening fill), so its own notes and tags stay. The fill's note is
    only used when the trade has none.
    """
    with get_connection() as conn:
        _r = conn.execute("SELECT notes FROM trades WHERE id=?", (int(trade_id),)).fetchone()
    _own = ((_r["notes"] if _r else None) or "").strip()
    update_trade(trade_id, exit_date=td["exit_date"], exit_price=td["exit_price"],
                 notes=_own or td.get("notes"), current_stop=None,
                 stop_enabled=False, tag_ids=get_trade_tag_ids(int(trade_id)),
                 fx_rate_exit=td.get("fx_rate_exit") or _UNCHANGED)


def import_parsed_trades(trade_list: list[dict]) -> dict:
    """Import broker-parsed trade dicts (IB Flex or Schwab) into the log.

    Mirrors the IB Flex import loop: handles close-only fills (whose open is
    outside the fetched range), skips duplicates, and updates a matching open
    trade with closing data when a closed fill duplicates an existing open one.
    Returns counts {imported, closed, dupes, errors}.
    """
    imported = closed = dupes = 0
    errors: list[str] = []
    for td in trade_list:
        try:
            # Close-only: open fill was outside the date range — find the matching
            # open trade by ticker+qty and close it.
            if td.get("close_only"):
                matches = find_open_trades_for_close(
                    td.get("ticker", ""), td.get("quantity"),
                    td.get("instrument_type", "stock"),
                    td.get("expiration"), td.get("strike"),
                )
                if matches:
                    for match in matches:
                        _close_from_broker_fill(match, td)
                    closed += 1
                else:
                    errors.append(f"{td.get('ticker','?')}: closing fill of {td.get('quantity')} found, "
                                  f"but the opening fill is before the 'From' date and the log "
                                  f"has no open trade of that size. Fetch from an earlier date "
                                  f"to bring in both sides")
                continue
            if is_duplicate_trade(
                td.get("ticker", ""), td.get("entry_date"), td.get("quantity"),
                td.get("entry_price"), td.get("instrument_type", "stock"),
                td.get("expiration"), td.get("strike"),
            ):
                # Already have the open leg — if this row also carries a close, apply it.
                if td.get("exit_date") and td.get("exit_price") is not None:
                    open_id = find_open_trade_id(
                        td.get("ticker", ""), td.get("entry_date"), td.get("quantity"),
                        td.get("entry_price"), td.get("instrument_type", "stock"),
                        td.get("expiration"), td.get("strike"),
                    )
                    if open_id:
                        update_trade(open_id, exit_date=td["exit_date"], exit_price=td["exit_price"],
                                     notes=td.get("notes"), current_stop=None,
                                     stop_enabled=False, tag_ids=[])
                        closed += 1
                    else:
                        dupes += 1
                else:
                    dupes += 1
            else:
                add_trade(**{k: td[k] for k in [
                    "entry_date", "ticker", "quantity", "entry_price", "exit_date",
                    "exit_price", "notes", "stop_enabled", "opening_stop", "tag_ids",
                    "current_stop", "instrument_type", "expiration", "strike",
                    "option_type", "multiplier", "leg_group", "leg_label", "side",
                    "exchange", "native_currency", "fx_rate_entry", "fx_rate_exit",
                    "account_name",
                ] if k in td})
                imported += 1
        except Exception as e:
            errors.append(f"{td.get('ticker','?')}: {e}")
    return {"imported": imported, "closed": closed, "dupes": dupes, "errors": errors}


def park_import_result(key: str, counts: dict) -> None:
    """Keep an import's counts for the next run. Anything drawn before
    st.rerun() is wiped, so the summary is drawn by show_import_result instead."""
    st.session_state[key] = counts
    try:
        _src = key.strip("_").replace("_import_result", "").replace("_", " ").title() or "Import"
        _errs = counts.get("errors") or []
        applog("WARNING" if _errs else "INFO", "Import",
               f"{_src} import: {counts.get('imported', 0)} new, {counts.get('closed', 0)} closed, "
               f"{counts.get('dupes', 0)} duplicate(s) skipped, {len(_errs)} not imported",
               "\n".join(str(e) for e in _errs))
    except Exception:
        pass


def show_import_result(key: str) -> None:
    """Draw (once) the summary parked by park_import_result."""
    _c = st.session_state.pop(key, None)
    if not _c:
        return
    _n = _c["imported"] + _c["closed"]
    (st.success if _n else st.warning)(f"Imported {_c['imported']} new trade(s).")
    if _c["closed"]:
        st.info(f"{_c['closed']} existing open trade(s) updated with closing data.")
    if _c["dupes"]:
        st.info(f"{_c['dupes']} duplicate(s) skipped — already in the log.")
    if _c["errors"]:
        st.warning(f"{len(_c['errors'])} trade(s) not imported:\n\n" +
                   "\n".join(f"- {e}" for e in _c["errors"][:10]) +
                   (f"\n- …and {len(_c['errors']) - 10} more" if len(_c["errors"]) > 10 else ""))


# ── IB "today's fills" import ─────────────────────────────────────────────────
# The live IB session only sees today's fills, so a sell of shares bought last
# week arrives with nothing to pair against and used to be logged as a brand
# new short. Replaying the fills in time order against what the log already
# holds fixes that: each fill first closes opposite-side open trades (oldest
# first) and only what's left over opens or adds to a position.

_IB_SEEN_KEY = "ib_imported_exec_ids"


def _ib_seen_exec_ids() -> set:
    import json as _json
    try:
        return set(_json.loads(get_setting(_IB_SEEN_KEY, "[]")) or [])
    except ValueError:
        return set()


def _ib_mark_exec_ids(ids) -> None:
    import json as _json
    seen = list(_ib_seen_exec_ids() | {i for i in ids if i})
    set_setting(_IB_SEEN_KEY, _json.dumps(seen[-5000:]))


def _ib_already_logged(td: dict) -> bool:
    """A record imported by the pre-replay importer: either the trade it made
    is still there, or it has since been turned into an exit lot (e.g. by
    Reconcile pairing a same-day close logged as a short)."""
    if is_duplicate_trade(td.get("ticker", ""), td.get("entry_date"), td.get("quantity"),
                          td.get("entry_price"), td.get("instrument_type", "stock"),
                          td.get("expiration"), td.get("strike")):
        return True
    d = td.get("entry_date")
    d = d.isoformat() if hasattr(d, "isoformat") else str(d or "")[:10]
    with get_connection() as conn:
        rows = conn.execute(
            """SELECT t.ticker, t.instrument_type, t.expiration, t.strike, t.option_type
               FROM trade_lots l JOIN trades t ON t.id = l.trade_id
               WHERE l.lot_type = 'exit' AND l.date = ? AND t.ticker = ?
                 AND ABS(l.quantity - ?) < 0.001 AND ABS(l.price - ?) < 0.0001""",
            (d, str(td.get("ticker", "")).upper(), float(td.get("quantity") or 0),
             float(td.get("entry_price") or 0)),
        ).fetchall()
    key = _recon.contract_key(td.get("instrument_type"), td.get("ticker"), td.get("expiration"),
                              td.get("strike"), td.get("option_type"))
    return any(_recon.contract_key(r["instrument_type"], r["ticker"], r["expiration"],
                                   r["strike"], r["option_type"]) == key for r in rows)


def replay_ib_fills(records: list[dict], apply: bool = False) -> dict:
    """Plan (apply=False) or perform (apply=True) the import of today's fills.

    Returns {"steps": [str], "dupes": int, "errors": [str]}. The plan is worked
    out against the log as it stands, so the preview says exactly what Import
    will do: which open trades get closed and what, if anything, is opened.
    """
    seen = _ib_seen_exec_ids()
    steps, errors, dupes, new_seen = [], [], 0, []
    with get_connection() as conn:
        open_rows = [dict(r) for r in conn.execute(
            """SELECT id, ticker, quantity, side, entry_date, instrument_type,
                      expiration, strike, option_type
               FROM trades WHERE exit_date IS NULL OR exit_date = ''
               ORDER BY entry_date, id""").fetchall()]

    for td in records:
        fills = [f for f in td.get("_fills") or [] if not f.get("exec_id") or f["exec_id"] not in seen]
        label = td.get("ticker", "?")
        if td.get("instrument_type") == "option":
            label += f" {td.get('strike')}{str(td.get('option_type') or '')[:1].upper()} {td.get('expiration')}"
        if not fills or (len(fills) == len(td.get("_fills") or []) and _ib_already_logged(td)):
            dupes += 1
            new_seen += [f.get("exec_id") for f in td.get("_fills") or []]
            continue
        key = _recon.contract_key(td.get("instrument_type"), td.get("ticker"), td.get("expiration"),
                                  td.get("strike"), td.get("option_type"))
        # Open lots on this contract: [id, side, qty, entry_date]; id None for a
        # position this import would open (plan mode only).
        lots = [[r["id"], str(r["side"] or "long"), float(r["quantity"] or 0), r["entry_date"]]
                for r in open_rows
                if _recon.contract_key(r["instrument_type"], r["ticker"], r["expiration"],
                                       r["strike"], r["option_type"]) == key]
        opened: dict = {}   # side → lot opened by this import
        # IB reports fills in the listing's own currency (AUD on the ASX, KRW in
        # Seoul). The log stores USD, so convert at today's rate — these are
        # today's fills — and remember the currency where the app can show it.
        _ccy = str(td.get("currency") or "USD").upper()
        _fx = 1.0 if _ccy == "USD" else usd_per_unit(_ccy)
        _ccy_tag = "" if _ccy == "USD" else f" {_ccy}"
        try:
            if not _fx:
                raise ValueError(f"no {_ccy}→USD exchange rate available right now; not imported")
            for f in sorted(fills, key=lambda f: f["time"]):
                left, px, fd = float(f["quantity"]), float(f["price"]), _to_date_obj(f["date"])
                px_usd = px * _fx
                for lot in lots:
                    if left <= 1e-9:
                        break
                    if lot[1] == f["side"] or lot[2] <= 1e-9:
                        continue
                    take = min(left, lot[2])
                    steps.append(f"{label}: close {fmt_qty(take)} of the {lot[1]} "
                                 f"{'from ' + fmt_date(lot[3]) if lot[3] else 'opened above'}"
                                 f"{' (#' + str(lot[0]) + ')' if lot[0] else ''} @ {px:g}{_ccy_tag}")
                    if apply:
                        partial_exit_trade(lot[0], take, px_usd, fd)
                    lot[2] -= take
                    left -= take
                if left <= 1e-9:
                    continue
                if f["side"] in opened:
                    lot = opened[f["side"]]
                    steps.append(f"{label}: add {fmt_qty(left)} to the new {f['side']} @ {px:g}{_ccy_tag}")
                    if apply:
                        update_position(lot[0], left, px_usd, fd.isoformat())
                    lot[2] += left
                else:
                    steps.append(f"{label}: open {f['side']} {fmt_qty(left)} @ {px:g}{_ccy_tag}")
                    tid = None
                    if apply:
                        # Currencies the app can display natively keep their rate;
                        # others (KRW, JPY…) are stored as plain USD.
                        _native = _ccy in NATIVE_CURRENCIES
                        tid = add_trade(**{**{k: td[k] for k in [
                            "notes", "stop_enabled", "opening_stop", "tag_ids", "current_stop",
                            "instrument_type", "expiration", "strike", "option_type",
                            "multiplier", "leg_group", "leg_label",
                        ] if k in td}, "entry_date": fd, "ticker": td["ticker"],
                            "quantity": left, "entry_price": px_usd, "exit_date": None,
                            "exit_price": None, "side": f["side"],
                            "exchange": td.get("exchange") or "",
                            "native_currency": _ccy if _native else "USD",
                            "fx_rate_entry": _fx if _native else 1.0})
                    lot = [tid, f["side"], left, None]
                    opened[f["side"]] = lot
                    lots.append(lot)
            new_seen += [f.get("exec_id") for f in fills]
        except Exception as e:
            errors.append(f"{label}: {e}")
    if apply:
        _ib_mark_exec_ids(new_seen)
    return {"steps": steps, "dupes": dupes, "errors": errors}


def _to_date_obj(v):
    return v if hasattr(v, "isoformat") else pd.Timestamp(str(v)[:10]).date()


# Columns that are internal plumbing rather than something worth eyeballing in
# an import preview. Kept in one place so every broker preview hides the same set.
_IMPORT_PREVIEW_HIDE_COLS = [
    "notes", "stop_enabled", "opening_stop", "current_stop",
    "tag_ids", "leg_group", "leg_label",
]


def select_trades_to_import(trades: list[dict], key: str,
                            hide_cols: list[str] | None = None) -> list[dict]:
    """Render an import preview with a tick box per row; return the ticked trades.

    Everything except the "Import" column is read-only, so the table still reads
    like the old preview — you just untick anything you don't want. All rows
    start ticked, so the default behaviour is unchanged.

    The editor key folds in a fingerprint of the rows, so a fresh fetch starts
    with a clean slate instead of inheriting tick marks from the previous one.
    """
    if not trades:
        return []

    hide = list(_IMPORT_PREVIEW_HIDE_COLS if hide_cols is None else hide_cols)
    sig = abs(hash(tuple(
        (str(t.get("ticker", "")), str(t.get("entry_date", "")),
         str(t.get("quantity", "")), str(t.get("entry_price", "")),
         str(t.get("exit_date", "")), str(t.get("exit_price", "")))
        for t in trades
    ))) % (10 ** 10)
    ed_key   = f"{key}__{len(trades)}_{sig}"
    dflt_key = f"{ed_key}__default"
    default  = st.session_state.get(dflt_key, True)

    _bc1, _bc2, _bc3 = st.columns([1, 1, 4])
    if _bc1.button("Select all", key=f"{ed_key}__all", width='stretch'):
        st.session_state[dflt_key] = True
        st.session_state.pop(ed_key, None)      # drop stale edits so the default applies
        st.rerun()
    if _bc2.button("Select none", key=f"{ed_key}__none", width='stretch'):
        st.session_state[dflt_key] = False
        st.session_state.pop(ed_key, None)
        st.rerun()

    df = pd.DataFrame(trades).drop(columns=hide, errors="ignore")
    df.insert(0, "Import", default)

    edited = st.data_editor(
        df,
        width='stretch',
        hide_index=True,
        disabled=[c for c in df.columns if c != "Import"],
        column_config={
            "Import": st.column_config.CheckboxColumn(
                "Import", help="Untick any trade you don't want to bring in.",
                default=default, pinned=True, width="small",
            ),
        },
        key=ed_key,
    )

    picked = [t for t, keep in zip(trades, edited["Import"].fillna(False).astype(bool))
              if keep]
    _bc3.caption(f"**{len(picked)}** of {len(trades)} selected.")
    return picked

_raw_add_account = add_account
def add_account(name: str):
    _raw_add_account(name)
    _cached_load_accounts.clear()
    _bust("_v_accounts")

_raw_delete_account = delete_account
def delete_account(name: str):
    _raw_delete_account(name)
    _cached_load_accounts.clear()
    _bust("_v_accounts")
# ───────────────────────────────────────────────────────────────────────────


def add_tag_to_trade(trade_id: int, tag_id: int):
    with get_connection() as conn:
        conn.execute("INSERT OR IGNORE INTO trade_tags (trade_id, tag_id) VALUES (?, ?)", (trade_id, tag_id))


def remove_tag_from_trade(trade_id: int, tag_id: int):
    with get_connection() as conn:
        conn.execute("DELETE FROM trade_tags WHERE trade_id=? AND tag_id=?", (trade_id, tag_id))


def save_attachment(trade_id: int, uploaded_file):
    safe_name = f"{trade_id}_{uploaded_file.name}"
    filepath  = ATTACHMENTS_DIR / safe_name
    filepath.write_bytes(uploaded_file.getbuffer())
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO trade_attachments (trade_id, filename, filepath) VALUES (?, ?, ?)",
            (trade_id, uploaded_file.name, str(filepath)),
        )


def delete_attachment(attachment_id: int, filepath: str):
    try:
        Path(filepath).unlink(missing_ok=True)
    except Exception:
        pass
    with get_connection() as conn:
        conn.execute("DELETE FROM trade_attachments WHERE id=?", (attachment_id,))


def _parse_csv_date(v, dayfirst: bool) -> pd.Timestamp:
    """A date cell from a CSV. A spreadsheet re-saves ISO dates in the
    computer's own format, so 03/04/2026 is read the way the user writes
    dates — but ISO itself is unambiguous, and pandas with dayfirst=True would
    read 2025-11-06 as 11 June, so it never gets the dayfirst hint."""
    s = str(v).strip()
    if re.match(r"^\d{4}-\d{1,2}-\d{1,2}", s):
        return pd.to_datetime(s[:10], format="%Y-%m-%d")
    return pd.to_datetime(s, dayfirst=dayfirst)


def import_trades_from_csv(df: pd.DataFrame,
                           dayfirst: bool = False) -> tuple[int, int, list[str]]:
    """Add the file's trades; a row whose ID is a trade in the log updates it.

    Returns (added, updated, messages). The ID column is what makes an
    exported file (export_trades_csv) round-trip: edit it in a spreadsheet,
    import it back, and the trades change in place instead of being skipped
    as duplicates or added a second time. Rows without an ID, or with one
    the log doesn't have, are new trades as before.
    """
    df.columns = [str(c).strip() for c in df.columns]
    col_map = {
        "id":                "id",
        "entry date":        "entry_date",
        "ticker":            "ticker",
        "q":                 "quantity",
        "entry price":       "entry_price",
        "tags":              "tags_raw",
        "initial stop loss": "opening_stop",
        "current stop":      "current_stop",
        "exit date":         "exit_date",
        "exit price":        "exit_price",
        # broker / options columns
        "instrument type":   "instrument_type",
        "type":              "instrument_type",
        "asset":             "instrument_type",
        "sectype":           "instrument_type",
        "expiration":        "expiration",
        "expiry":            "expiration",
        "exp date":          "expiration",
        "strike":            "strike",
        "strike price":      "strike",
        "option type":       "option_type",
        "put/call":          "option_type",
        "p/c":               "option_type",
        "multiplier":        "multiplier",
        "timestamp":         "timestamp",
        "date/time":         "timestamp",
        "datetime":          "timestamp",
        "time":              "timestamp",
        "side":              "side",
        "buy/sell":          "side",
        "action":            "side",
        "underlying":        "underlying_ticker",
        "underlying ticker": "underlying_ticker",
        "symbol":            "ticker",
        # multi-currency / broker detail (all optional)
        "currency":          "currency",
        "ccy":               "currency",
        "fx rate entry":     "fx_rate_entry",
        "fx rate exit":      "fx_rate_exit",
        "exchange":          "exchange",
        "market":            "exchange",
        "commission":        "commission",
        "fees":              "commission",
        "notes":             "notes",
        "account":           "account_name",
    }
    col_lookup = {}
    for df_col in df.columns:
        key = col_map.get(df_col.lower())
        if key:
            col_lookup[key] = df_col

    def _val(row, key):
        col = col_lookup.get(key)
        if col is None:
            return None
        v = row.get(col)
        if v is None or (isinstance(v, float) and pd.isna(v)) or str(v).strip() == "":
            return None
        return v

    def _float(row, key):
        v = _val(row, key)
        if v is None:
            return None
        try:
            return float(str(v).replace(",", "").replace("$", ""))
        except ValueError:
            return None

    def _date(row, key):
        v = _val(row, key)
        if v is None:
            return None
        try:
            dt = _parse_csv_date(v, dayfirst).date()
            # IB exports 0 for absent dates, which pandas parses as 1970-01-01
            if dt.year < 1990:
                return None
            return dt
        except Exception:
            return None

    tag_cache = {t["name"].lower(): t["id"] for t in load_tags()}

    def _tag_ids(tags_raw) -> list:
        nonlocal tag_cache
        ids = []
        for tname in str(tags_raw or "").split(","):
            tname = tname.strip()
            if not tname:
                continue
            if tname.lower() not in tag_cache:
                add_tag(tname, "")
                tag_cache = {t["name"].lower(): t["id"] for t in load_tags()}
            tid = tag_cache.get(tname.lower())
            if tid and tid not in ids:
                ids.append(tid)
        return ids

    _existing = {}
    if "id" in col_lookup:
        _existing = {int(r["id"]): r for r in load_trades().to_dict("records")}

    def _update_from_row(row, cur: dict) -> bool:
        """Write the row's changes onto trade `cur`; True when anything changed.

        Only columns the file has are touched, so a trimmed-down sheet can't
        blank out the rest. In a column it does have, an empty cell clears
        exit, stops and notes (that's how a trade is reopened or a stop
        removed) but leaves entry date, quantity, entry price, side and
        account alone. Values are compared before writing so the round trip
        through native currency can't nudge an unchanged price.
        """
        has = col_lookup.__contains__
        ccy = str(_val(row, "currency") or "").upper().strip() if has("currency") else ""
        ccy = ccy or trade_currency(cur)
        if ccy not in NATIVE_CURRENCIES:
            raise ValueError(f"currency {ccy} isn't supported")

        def _iso(d):
            return d.isoformat() if d else None

        entry_date = _iso(_date(row, "entry_date")) or cur.get("entry_date")
        exit_date  = (_iso(_date(row, "exit_date")) if has("exit_date")
                      else cur.get("exit_date"))
        if _exit_before_entry(entry_date, exit_date):
            raise ValueError(f"exit date {exit_date} is before entry date {entry_date}")

        def _cur_f(k):
            v = cur.get(k)
            return None if v is None or (isinstance(v, float) and pd.isna(v)) else float(v)

        same_ccy = ccy == trade_currency(cur)
        if ccy == "USD":
            fx_e = 1.0
        else:
            fx_e = _float(row, "fx_rate_entry")
            if fx_e is None and same_ccy and entry_date == cur.get("entry_date"):
                fx_e = _cur_f("fx_rate_entry")
            fx_e = fx_e or get_fx_rate_at_date(ccy, entry_date) or 1.0
        if not exit_date:
            fx_x = None
        elif ccy == "USD":
            fx_x = 1.0
        else:
            fx_x = _float(row, "fx_rate_exit")
            if fx_x is None and same_ccy and exit_date == cur.get("exit_date"):
                fx_x = _cur_f("fx_rate_exit")
            fx_x = fx_x or get_fx_rate_at_date(ccy, exit_date)

        new = {"native_currency": ccy, "fx_rate_entry": fx_e,
               "ticker": str(_val(row, "ticker")).upper().strip(),
               "entry_date": entry_date}
        # USD trades are saved with an exit rate of 1.0 even while open; only
        # write the exit rate when it can mean something.
        if exit_date or ccy != "USD":
            new["fx_rate_exit"] = fx_x
        for k in ("quantity", "multiplier"):
            if _float(row, k) is not None:
                new[k] = _float(row, k)
        if _float(row, "entry_price") is not None:
            new["entry_price"] = native_to_usd(_float(row, "entry_price"), fx_e)
        elif not same_ccy or fx_e != _cur_f("fx_rate_entry"):
            # Rate changed but the cell is empty: keep the price in its own money.
            new["entry_price"] = native_to_usd(
                usd_to_native(_cur_f("entry_price"), _cur_f("fx_rate_entry") or 1.0), fx_e)
        if has("exit_date") or has("exit_price"):
            new["exit_date"] = exit_date
            _xp = _float(row, "exit_price") if has("exit_price") else usd_to_native(
                _cur_f("exit_price"), _cur_f("fx_rate_exit") or _cur_f("fx_rate_entry") or 1.0)
            new["exit_price"] = native_to_usd(_xp, fx_x or fx_e) if exit_date else None
        if has("opening_stop") or has("current_stop"):
            o = (native_to_usd(_float(row, "opening_stop"), fx_e) if has("opening_stop")
                 else _cur_f("opening_stop"))
            c = (native_to_usd(_float(row, "current_stop"), fx_e) if has("current_stop")
                 else _cur_f("current_stop"))
            new["opening_stop"] = o
            new["current_stop"] = c
            # stop_enabled defaults to 1 on trades that never had a stop, so
            # only touch it when the stops themselves change.
            if (o, c) != (_cur_f("opening_stop"), _cur_f("current_stop")):
                new["stop_enabled"] = 1 if (o is not None or c is not None) else 0
        if has("commission"):
            _com = native_to_usd(_float(row, "commission") or 0.0, fx_e)
            if _com or _cur_f("commission"):
                new["commission"] = _com
        if has("notes"):
            _n = _val(row, "notes")
            new["notes"] = str(_n).strip() if _n else None
        if has("exchange"):
            new["exchange"] = str(_val(row, "exchange") or "").upper().strip()
        if _val(row, "account_name"):
            new["account_name"] = str(_val(row, "account_name")).strip()
        if _val(row, "side"):
            new["side"] = ("short" if str(_val(row, "side")).lower()
                           in ("short", "s", "sell", "b/s-sell") else "long")
        if has("expiration"):
            _exp = _date(row, "expiration")
            new["expiration"] = _iso(_exp)
        if has("strike"):
            new["strike"] = _float(row, "strike")
        if _val(row, "option_type"):
            _pc = str(_val(row, "option_type")).strip().lower()[:1]
            # Stored as 'C'/'call' etc. depending on where the trade came
            # from; only the letter matters, so keep the stored spelling.
            if _pc != str(cur.get("option_type") or "").strip().lower()[:1]:
                new["option_type"] = "call" if _pc == "c" else "put"
        if has("expiration") and _iso_or_none(cur.get("expiration")) == new["expiration"]:
            del new["expiration"]   # same date, stored as 20260717 rather than ISO
        if has("instrument_type"):
            _it = str(_val(row, "instrument_type") or "").lower()
            # What the trade will hold once this row is applied.
            _eff_exp    = new.get("expiration", _iso_or_none(cur.get("expiration")))
            _eff_strike = new.get("strike", _cur_f("strike"))
            if any(k in _it for k in ("fut", "future")):
                new["instrument_type"] = "future"   # futures have an expiration too
            elif _eff_exp or _eff_strike is not None:
                new["instrument_type"] = "option"
            elif any(k in _it for k in ("opt", "call", "put", "bag", "combo", "option")):
                new["instrument_type"] = "option"
            elif any(k in _it for k in ("fut", "future")):
                new["instrument_type"] = "future"
            elif _it:
                new["instrument_type"] = "stock"

        def _differs(a, b):
            # None, NaN and "" are all "empty" — notes and exchange are stored
            # either way depending on where the trade came from.
            a = None if a is None or (isinstance(a, float) and pd.isna(a)) or a == "" else a
            b = None if b is None or (isinstance(b, float) and pd.isna(b)) or b == "" else b
            if a is None or b is None:
                return (a is None) != (b is None)
            if isinstance(a, (int, float)) and not isinstance(a, bool):
                try:
                    return abs(float(a) - float(b)) > 1e-6
                except (TypeError, ValueError):
                    return True
            return str(a) != str(b)

        sets = {k: v for k, v in new.items() if _differs(v, cur.get(k))}
        tag_change = None
        if has("tags_raw"):
            want = _tag_ids(_val(row, "tags_raw"))
            if set(want) != set(get_trade_tag_ids(int(cur["id"]))):
                tag_change = want
        if not sets and tag_change is None:
            return False
        with get_connection() as conn:
            if sets:
                conn.execute(f"UPDATE trades SET {', '.join(f'{k}=?' for k in sets)} WHERE id=?",
                             [*sets.values(), int(cur["id"])])
            if tag_change is not None:
                conn.execute("DELETE FROM trade_tags WHERE trade_id=?", (int(cur["id"]),))
                _link_tags(conn, int(cur["id"]), tag_change)
        return True

    success, updated, unchanged, skipped_dupes, errors = 0, 0, 0, 0, []
    for i, row in df.iterrows():
        try:
            ticker = _val(row, "ticker")
            if not ticker:
                errors.append(f"Row {i+2}: Ticker missing — skipped")
                continue
            ticker = str(ticker).upper().strip()

            _id = _float(row, "id")
            if _id is not None and int(_id) in _existing:
                if _update_from_row(row, _existing[int(_id)]):
                    updated += 1
                else:
                    unchanged += 1
                continue

            tag_ids = _tag_ids(_val(row, "tags_raw"))

            opening_stop = _float(row, "opening_stop")
            current_stop = _float(row, "current_stop")
            stop_enabled = opening_stop is not None or current_stop is not None

            # ── Read option fields first so they can inform type detection ─────
            expiration  = _val(row, "expiration")
            if expiration:
                try:
                    expiration = _parse_csv_date(expiration, dayfirst).strftime("%Y-%m-%d")
                except Exception:
                    expiration = None
            strike      = _float(row, "strike")

            # ── Options / futures detection ────────────────────────────────
            raw_itype  = _val(row, "instrument_type")
            itype_str  = str(raw_itype).lower() if raw_itype else ""
            if any(k in itype_str for k in ("fut", "future")):
                # Checked first: a future's expiration isn't an option's
                instrument_type = "future"
            elif expiration or strike is not None:
                # Presence of option-specific fields overrides the type label
                instrument_type = "option"
            elif any(k in itype_str for k in ("opt", "call", "put", "bag", "combo", "option")):
                instrument_type = "option"
            else:
                instrument_type = "stock"
            raw_pc      = _val(row, "option_type")
            option_type = None
            if raw_pc:
                option_type = "call" if str(raw_pc).lower().startswith("c") else "put"
            mult_v      = _float(row, "multiplier") or 1.0
            raw_side    = _val(row, "side")
            side        = "short" if raw_side and str(raw_side).lower() in ("short", "s", "sell", "b/s-sell") else "long"

            # ── Underlying price at timestamp ──────────────────────────────
            underlying_px = None
            if instrument_type == "option":
                raw_ts     = _val(row, "timestamp")
                entry_dt   = _date(row, "entry_date")
                undl_ticker = _val(row, "underlying_ticker") or ticker
                # For options, ticker might be an OCC symbol — derive underlying
                if len(undl_ticker) > 6:
                    # OCC-format symbol: first 1-6 alpha chars are the underlying
                    import re as _re
                    _m = _re.match(r"^([A-Z]{1,6})", undl_ticker.upper())
                    undl_ticker = _m.group(1) if _m else undl_ticker[:5]
                date_for_fetch = None
                if raw_ts:
                    try:
                        date_for_fetch = pd.to_datetime(raw_ts).strftime("%Y-%m-%d")
                    except Exception:
                        pass
                if not date_for_fetch and entry_dt:
                    date_for_fetch = str(entry_dt)
                if date_for_fetch:
                    underlying_px = get_underlying_price_at_date(undl_ticker, date_for_fetch)

            _entry_date  = _date(row, "entry_date")
            _quantity    = _float(row, "quantity")
            _entry_price = _float(row, "entry_price")
            _exit_date   = _date(row, "exit_date")
            _exit_price  = _float(row, "exit_price")

            # Prices in the file are in the row's currency; stored prices are
            # USD. Convert at each trade's own dates — using the file's FX
            # columns when present, otherwise the historical rate — and keep
            # the currency + rates so the trade displays in its own money.
            _ccy = str(_val(row, "currency") or "USD").upper().strip()
            _commission = _float(row, "commission") or 0.0
            _fx_e = _float(row, "fx_rate_entry")
            _fx_x = _float(row, "fx_rate_exit")
            if _ccy == "USD":
                _fx_e, _fx_x = 1.0, 1.0
            elif _ccy not in NATIVE_CURRENCIES:
                errors.append(f"Row {i+2}: currency {_ccy} isn't supported — skipped")
                continue
            else:
                if _fx_e is None and _entry_date:
                    _fx_e = get_fx_rate_at_date(_ccy, str(_entry_date))
                if _fx_x is None and _exit_date:
                    _fx_x = get_fx_rate_at_date(_ccy, str(_exit_date))
                _fx_e = _fx_e or 1.0
                if _entry_price is not None:
                    _entry_price = native_to_usd(_entry_price, _fx_e)
                if opening_stop is not None:
                    opening_stop = native_to_usd(opening_stop, _fx_e)
                if current_stop is not None:
                    current_stop = native_to_usd(current_stop, _fx_e)
                if _exit_price is not None:
                    _exit_price = native_to_usd(_exit_price, _fx_x or _fx_e)
                # Fees are charged in the same money as the fill, so they convert
                # with it — an NZ$34 brokerage is not a US$34 one.
                _commission = native_to_usd(_commission, _fx_e) if _commission else _commission

            if is_duplicate_trade(
                ticker, _entry_date, _quantity, _entry_price,
                instrument_type, expiration, strike,
            ):
                skipped_dupes += 1
                continue

            _notes_v = _val(row, "notes")
            add_trade(
                entry_date               = _entry_date,
                ticker                   = ticker,
                quantity                 = _quantity,
                entry_price              = _entry_price,
                exit_date                = _exit_date,
                exit_price               = _exit_price,
                notes                    = str(_notes_v).strip() if _notes_v else None,
                stop_enabled             = stop_enabled,
                opening_stop             = opening_stop,
                tag_ids                  = tag_ids,
                current_stop             = current_stop,
                instrument_type          = instrument_type,
                expiration               = expiration,
                strike                   = strike,
                option_type              = option_type,
                multiplier               = mult_v,
                side                     = side,
                underlying_price_at_entry= underlying_px,
                commission               = _commission,
                account_name             = str(_val(row, "account_name") or "Default").strip(),
                native_currency          = _ccy,
                fx_rate_entry            = _fx_e,
                fx_rate_exit             = _fx_x,
                exchange                 = str(_val(row, "exchange") or "").upper().strip(),
            )
            success += 1
        except Exception as e:
            errors.append(f"Row {i+2}: {e}")

    if skipped_dupes:
        errors.insert(0, f"ℹ️  {skipped_dupes} row(s) skipped — already exist in the log")
    if unchanged:
        errors.insert(0, f"ℹ️  {unchanged} row(s) matched a trade by ID with nothing to change")
    if updated:
        _cached_load_trades.clear()
        _bust("_v_trades")
    return success, updated, errors


# Same headers import_trades_from_csv reads, so an export can be edited in a
# spreadsheet and imported straight back. ID first: it's what turns a row back
# into an update of that trade.
TRADE_CSV_COLUMNS = [
    "ID", "Entry Date", "Ticker", "Q", "Entry Price", "Tags",
    "Initial Stop Loss", "Current Stop", "Exit Date", "Exit Price",
    "Side", "Currency", "FX Rate Entry", "FX Rate Exit", "Exchange",
    "Commission", "Notes", "Account",
    "Instrument Type", "Expiration", "Strike", "Option Type", "Multiplier",
]


def _iso_or_none(v):
    """A stored date as YYYY-MM-DD — some option expirations are saved as
    20260717, which a spreadsheet would read as a number."""
    if v is None or (isinstance(v, float) and pd.isna(v)) or str(v).strip() == "":
        return None
    d = pd.to_datetime(str(v), errors="coerce")
    return None if pd.isna(d) else d.strftime("%Y-%m-%d")


def export_trades_csv(trade_ids=None) -> bytes:
    """Trades in the import layout, as UTF-8 CSV bytes (BOM so Excel reads it).

    Prices, stops and commission are written in each trade's own currency with
    its FX rates alongside — the same way the import expects them — so a
    non-USD trade comes back to the same stored USD values. `trade_ids` limits
    the export (the Journal's filtered rows); None exports every trade.
    """
    t = load_trades()
    if trade_ids is not None:
        t = t[t["id"].isin([int(i) for i in trade_ids])]
    t = t.sort_values(["entry_date", "id"], na_position="last")

    def _num(v):
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return None
        return round(float(v), 8)

    rows = []
    for r in t.to_dict("records"):
        ccy  = trade_currency(r)
        fx_e = float(r.get("fx_rate_entry") or 1.0) if ccy != "USD" else 1.0
        _fxx = r.get("fx_rate_exit")
        fx_x = (None if _fxx is None or pd.isna(_fxx) else float(_fxx)) if ccy != "USD" else 1.0
        has_exit = bool(r.get("exit_date"))
        itype = r.get("instrument_type") or "stock"
        _pc = str(r.get("option_type") or "").strip().lower()[:1]
        rows.append({
            "ID":                int(r["id"]),
            "Entry Date":        r.get("entry_date"),
            "Ticker":            r.get("ticker"),
            "Q":                 _num(r.get("quantity")),
            "Entry Price":       _num(usd_to_native(r.get("entry_price"), fx_e)),
            "Tags":              r.get("tags") or "",
            "Initial Stop Loss": _num(usd_to_native(r.get("opening_stop"), fx_e)),
            "Current Stop":      _num(usd_to_native(r.get("current_stop"), fx_e)),
            "Exit Date":         r.get("exit_date") if has_exit else None,
            "Exit Price":        (_num(usd_to_native(r.get("exit_price"), fx_x or fx_e))
                                  if has_exit else None),
            "Side":              r.get("side") or "long",
            "Currency":          ccy,
            "FX Rate Entry":     None if ccy == "USD" else _num(fx_e),
            "FX Rate Exit":      None if ccy == "USD" or not has_exit else _num(fx_x),
            "Exchange":          r.get("exchange") or "",
            "Commission":        _num(usd_to_native(r.get("commission") or 0.0, fx_e)),
            "Notes":             r.get("notes") or "",
            "Account":           r.get("account_name") or "Default",
            "Instrument Type":   itype,
            # Futures have an expiration too; strike and C/P are options-only.
            "Expiration":        _iso_or_none(r.get("expiration")),
            "Strike":            _num(r.get("strike")) if itype == "option" else None,
            "Option Type":       ({"c": "Call", "p": "Put"}.get(_pc, "")
                                  if itype == "option" else ""),
            "Multiplier":        _num(r.get("multiplier")) or 1.0,
        })
    return pd.DataFrame(rows, columns=TRADE_CSV_COLUMNS).to_csv(index=False).encode("utf-8-sig")


def read_trades_csv(uploaded) -> pd.DataFrame:
    """Read an uploaded trades CSV, whatever Excel saved it as.

    Excel's plain "CSV" save is the Windows code page, not UTF-8, so a note
    with an em dash or a £ would fail to decode as UTF-8.
    """
    import io
    raw = uploaded.getvalue()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return pd.read_csv(io.BytesIO(raw), encoding=enc)
        except UnicodeDecodeError:
            continue
    return pd.read_csv(io.BytesIO(raw), encoding="latin-1", encoding_errors="replace")


# ── Smart CSV import (BETA) ───────────────────────────────────────────────────
# `import_trades_from_csv` above needs the exact headers it was written for.
# This path takes an arbitrary export instead: csv_smart proposes a mapping, the
# user confirms or corrects it, and only then does anything reach the database.
# A confirmed mapping is remembered against the file's layout, so the same broker
# export imports in one click next time.

_SMART_CSV_PROFILES_KEY = "csv_import_profiles"
_SMART_UNMAPPED         = "—  not mapped  —"
_SMART_MAX_PROFILES     = 40


def _load_csv_profiles() -> dict:
    import json as _json
    try:
        return _json.loads(get_setting(_SMART_CSV_PROFILES_KEY, "") or "{}")
    except Exception:
        return {}


def _save_csv_profile(fingerprint: str, label: str, columns: dict, shape: str):
    """Remember a confirmed mapping, keyed by the file's column layout."""
    import json as _json
    profiles = _load_csv_profiles()
    profiles[fingerprint] = {
        "label":   label,
        "columns": columns,
        "shape":   shape,
        "saved":   pd.Timestamp.today().strftime("%Y-%m-%d"),
    }
    # A classroom churns through layouts; don't let the oldest accumulate forever.
    if len(profiles) > _SMART_MAX_PROFILES:
        stale = sorted(profiles, key=lambda k: profiles[k].get("saved", ""))
        for k in stale[:len(profiles) - _SMART_MAX_PROFILES]:
            profiles.pop(k, None)
    set_setting(_SMART_CSV_PROFILES_KEY, _json.dumps(profiles))


_SMART_CONF_BADGE = {"high": "●●●", "medium": "●●○", "low": "●○○"}


def _smart_csv_read(raw: bytes, name: str):
    """Parse an upload into session state — once per file, not once per rerun."""
    df, rep = _csvs.read_table(raw)
    mapping = _csvs.propose_mapping(df)
    fingerprint = _csvs.header_fingerprint(df.columns)

    saved = _load_csv_profiles().get(fingerprint)
    if saved:
        # A remembered layout outranks a fresh guess — the user already corrected
        # this one by hand. Columns that have since vanished are dropped.
        keep = {k: v for k, v in (saved.get("columns") or {}).items() if v in df.columns}
        mapping.columns.update(keep)
        mapping.scores.update({k: 1.0 for k in keep})

    st.session_state.update({
        "_scsv_df":       df,
        "_scsv_rep":      rep,
        "_scsv_map":      mapping,
        "_scsv_fp":       fingerprint,
        "_scsv_saved":    bool(saved),
        "_scsv_name":     name,
        "_scsv_user_set": [],
        "_scsv_shape":    (saved or {}).get("shape") or _csvs.detect_shape(df, mapping),
    })
    # The mapping editor is keyed, so its previous contents would otherwise
    # survive into a file with entirely different columns.
    st.session_state.pop("_scsv_editor", None)


def _smart_csv_import(dayfirst: bool):
    """Beta importer: read any CSV, confirm the column mapping, then import."""
    st.warning(
        "🧪 **Beta** — this reads the file and *guesses* which column is which. "
        "It gets most exports right, but check the mapping and the preview before "
        "you import. Nothing is written until you press Import."
    )

    # Result of the previous import, shown once. Popped on render so it clears
    # on the next interaction rather than lingering under a new file.
    _res = st.session_state.pop("_scsv_result", None)
    if _res:
        _c = _res["counts"]
        st.success(f"Imported {_c['imported']} trade(s).")
        if _c["closed"]:
            st.info(f"{_c['closed']} existing open trade(s) updated with closing data.")
        if _c["dupes"]:
            st.info(f"{_c['dupes']} duplicate(s) skipped — already in the log.")
        if _c["errors"]:
            st.warning(f"{len(_c['errors'])} trade(s) failed: " + " · ".join(_c["errors"][:5]))
        if _res["ccy_skipped"]:
            _sk = _res["ccy_skipped"]
            st.warning(
                f"{len(_sk)} trade(s) not imported — Trade Log can't log trades in "
                f"that currency: {', '.join(_sk[:6])}{' …' if len(_sk) > 6 else ''}. "
                f"Supported: {', '.join(NATIVE_CURRENCIES)}."
            )

    up = st.file_uploader("Upload CSV", type=["csv", "txt"], key="scsv_upload")
    if not up:
        st.caption(
            "Works with broker statements, spreadsheets kept by hand, and most things "
            "in between — including files with a title block above the headers, "
            "semicolon or tab separators, and one row per fill rather than per trade."
        )
        return

    raw = up.getvalue()
    if _tos is not None and _tos.is_tos_statement(raw):
        st.info("This looks like a thinkorswim Account Statement. The **🟩 thinkorswim** "
                "tab reads it exactly, spreads and open/close included.")
    sig = f"{up.name}:{len(raw)}"
    if st.session_state.get("_scsv_sig") != sig:
        try:
            _smart_csv_read(raw, up.name)
        except Exception as e:
            st.error(f"Could not read this file: {e}")
            return
        st.session_state["_scsv_sig"] = sig

    df      = st.session_state["_scsv_df"]
    rep     = st.session_state["_scsv_rep"]
    mapping = st.session_state["_scsv_map"]

    # ── What came off the disk ────────────────────────────────────────────────
    _dname = {",": "comma", ";": "semicolon", "\t": "tab", "|": "pipe"}
    _m1, _m2, _m3 = st.columns(3)
    _m1.metric("Rows", f"{len(df):,}")
    _m2.metric("Columns", len(df.columns))
    _m3.metric("Separator", _dname.get(rep.delimiter, repr(rep.delimiter)))
    for _msg in rep.messages:
        st.caption(f"· {_msg}")
    if st.session_state.get("_scsv_saved"):
        st.success("Using the column mapping you saved for this layout last time.")

    if st.toggle("Show the file as read", key="_scsv_show_raw"):
        st.dataframe(df.head(10), width='stretch', hide_index=True)

    # ── Mapping, open to correction ───────────────────────────────────────────
    st.markdown("**Column mapping** — change anything it got wrong. ● is how sure "
                "it is; required fields are starred.")
    user_set = set(st.session_state.get("_scsv_user_set", []))
    options  = [_SMART_UNMAPPED] + list(df.columns)

    map_df = pd.DataFrame([{
        "Field":      spec.label + (" *" if spec.required else ""),
        "Column":     mapping.get(spec.key) or _SMART_UNMAPPED,
        "Confidence": ("set by you" if spec.key in user_set else
                       _SMART_CONF_BADGE[_csvs.confidence_label(mapping.scores.get(spec.key, 0.0))]
                       if mapping.get(spec.key) else "—"),
    } for spec in _csvs.FIELDS])

    edited = st.data_editor(
        map_df, width='stretch', hide_index=True,
        disabled=["Field", "Confidence"],
        column_config={
            "Field": st.column_config.TextColumn("Field", width="medium"),
            "Column": st.column_config.SelectboxColumn(
                "Source column", options=options, required=True, width="medium",
                help="Pick the column in your file that holds this value."),
            "Confidence": st.column_config.TextColumn("Sure?", width="small"),
        },
        key="_scsv_editor",
    )

    new_cols, changed = {}, False
    for spec, (_, r) in zip(_csvs.FIELDS, edited.iterrows()):
        pick = r["Column"]
        if (mapping.get(spec.key) or _SMART_UNMAPPED) != pick:
            user_set.add(spec.key)
            changed = True
        if pick and pick != _SMART_UNMAPPED:
            new_cols[spec.key] = pick
    if changed:
        mapping.columns = new_cols
        mapping.scores.update({k: 1.0 for k in user_set if k in new_cols})
        st.session_state["_scsv_user_set"] = sorted(user_set)
        st.session_state["_scsv_map"] = mapping
        # The table above was drawn from the pre-edit mapping, so its confidence
        # column is a beat behind. Re-run once and it catches up; `changed` is
        # False next time round, so this settles immediately.
        st.rerun()

    _picked_cols = list(new_cols.values())
    _dupes = sorted({c for c in _picked_cols if _picked_cols.count(c) > 1})
    if _dupes:
        st.warning(f"Column(s) {', '.join(_dupes)} feed more than one field. "
                   "Allowed, but usually a mistake.")

    missing = mapping.missing_required()
    if missing:
        st.error("Can't import yet — still need a column for: "
                 + ", ".join(_csvs.FIELDS_BY_KEY[k].label for k in missing))
        return

    # ── Row shape ─────────────────────────────────────────────────────────────
    _shapes = ["trades", "fills"]
    shape = st.radio(
        "How the rows are laid out",
        _shapes,
        index=_shapes.index(st.session_state.get("_scsv_shape", "trades")),
        format_func=lambda s: ("One row per trade — entry and exit on the same line"
                               if s == "trades" else
                               "One row per fill — buy and sell lines, paired into round trips"),
        key="_scsv_shape_pick",
    )

    try:
        trades, msgs = _csvs.build_trades(df, mapping, shape, dayfirst)
    except Exception as e:
        st.error(f"Could not build trades from this mapping: {e}")
        return

    for _msg in msgs:
        st.caption(f"· {_msg}")
    if not trades:
        st.info("No importable rows under this mapping.")
        return

    # ── Preview and import ────────────────────────────────────────────────────
    st.markdown(f"**{len(trades)} trade(s) ready.** Untick anything you don't want.")
    picked = select_trades_to_import(trades, key="_scsv_preview")

    remember = st.checkbox(
        "Remember this mapping for files with these columns", value=True,
        key="_scsv_remember",
        help="Next time you upload an export with the same headers, this mapping "
             "is applied automatically.")

    if st.button(f"Import {len(picked)} trade(s)", type="primary",
                 key="_scsv_import", disabled=not picked):
        # Tags arrive as names; create any that don't exist yet, then hand
        # import_parsed_trades the tag_ids it expects.
        tag_cache = {t["name"].lower(): t["id"] for t in load_tags()}
        _ccy_skipped: list = []
        _to_import: list = []
        for td in picked:
            ids = []
            for tname in td.pop("tags", None) or []:
                if tname.lower() not in tag_cache:
                    add_tag(tname, "")
                    tag_cache = {t["name"].lower(): t["id"] for t in load_tags()}
                if tag_cache.get(tname.lower()):
                    ids.append(tag_cache[tname.lower()])
            td["tag_ids"] = ids

            # The broker's reference lives in Notes — there is no column for
            # it, and a reference is exactly what Notes is for. Both sides
            # when a buy and sell were paired into one trade.
            _ref = " → ".join(r for r in (td.pop("transaction_id", None),
                                          td.pop("exit_transaction_id", None)) if r)
            if _ref:
                td["notes"] = f"Ref: {_ref}" + (chr(10) + td["notes"] if td.get("notes") else "")

            # Prices were typed in the file's currency; the columns they land
            # in are USD. Convert at each trade's own dates and hand the rates
            # down, exactly as the Add Trade form does. A currency the app
            # can't log a trade in is refused rather than stored as dollars.
            _ccy = (td.pop("native_currency", None) or "USD").upper()
            if _ccy == "USD":
                td["native_currency"], td["fx_rate_entry"], td["fx_rate_exit"] = "USD", 1.0, 1.0
            elif _ccy not in NATIVE_CURRENCIES:
                _ccy_skipped.append(f"{td.get('ticker', '?')} ({_ccy})")
                continue
            else:
                _fx_e = (get_fx_rate_at_date(_ccy, str(td["entry_date"]))
                         if td.get("entry_date") else None)
                _fx_x = (get_fx_rate_at_date(_ccy, str(td["exit_date"]))
                         if td.get("exit_date") else None)
                for _k, _fx in (("entry_price", _fx_e), ("opening_stop", _fx_e),
                                ("current_stop", _fx_e), ("exit_price", _fx_x or _fx_e)):
                    if td.get(_k) is not None and _fx:
                        td[_k] = native_to_usd(float(td[_k]), _fx)
                td["native_currency"] = _ccy
                td["fx_rate_entry"]   = _fx_e or 1.0
                td["fx_rate_exit"]    = _fx_x
            _to_import.append(td)

        counts = import_parsed_trades(_to_import)
        if remember:
            _save_csv_profile(st.session_state["_scsv_fp"],
                              st.session_state.get("_scsv_name", "CSV"),
                              mapping.columns, shape)
        # Anything written here is gone the instant rerun() fires, so the
        # summary is parked in session state and drawn on the next run.
        st.session_state["_scsv_result"] = {"counts": counts, "ccy_skipped": _ccy_skipped}
        st.session_state.pop("_scsv_sig", None)      # force a fresh read on the next upload
        st.rerun()


# ── thinkorswim import: Account Statement CSV or order-screen screenshot ─────
# tos_import turns either source into review rows (one per order leg). They are
# shown in an editable table, because a screenshot is read by OCR and an order
# screen shows limit prices, not fills: the student checks the rows against
# their screen, fixes anything, and only then are they paired into trades.

_TOS_CLOSE_ERR = ("but the opening fill is before the 'From' date and the log has no "
                  "open trade of that size. Fetch from an earlier date to bring in both sides")


def _tos_instrument(r: dict) -> tuple:
    """(ticker, instrument_type, expiration ISO, strike) of a review row, as stored."""
    itype = {"Put": "option", "Call": "option", "Future": "future"}.get(r.get("Type"), "stock")
    exp = pd.to_datetime(r.get("Expiration"), errors="coerce") if itype == "option" else None
    exp = exp.date().isoformat() if exp is not None and not pd.isna(exp) else None
    strike = r.get("Strike") if itype == "option" else None
    strike = float(strike) if strike is not None and not pd.isna(strike) else None
    return str(r.get("Symbol") or "").strip().upper(), itype, exp, strike


def _tos_holdings_at(day) -> dict:
    """What the log held at the start of `day`: {tos_import key: signed qty}.

    Feeds the Transaction History import, whose fills don't say open or close:
    a trade opened before `day` and not closed until `day` or later was held.
    """
    d = pd.to_datetime(day).date().isoformat()
    out: dict = {}
    with get_connection() as conn:
        rows = conn.execute(
            "SELECT ticker, LOWER(COALESCE(instrument_type,'stock')) AS itype, option_type, "
            "expiration, strike, quantity, LOWER(COALESCE(side,'long')) AS side FROM trades "
            "WHERE entry_date < ? AND (exit_date IS NULL OR exit_date = '' OR exit_date >= ?)",
            (d, d)).fetchall()
    for r in rows:
        if r["itype"] == "option":
            kind = "Put" if str(r["option_type"] or "").lower().startswith("p") else "Call"
            key = _tos._inst_key(r["ticker"], kind, str(r["expiration"] or "")[:10] or None,
                                 r["strike"])
        else:
            key = _tos._inst_key(r["ticker"], "Stock", None, None)
        q = abs(float(r["quantity"] or 0)) * (-1 if r["side"] == "short" else 1)
        out[key] = out.get(key, 0.0) + q
    return out


def _tos_check_log(rows: list) -> str:
    """Duplicate check: compare each review row with the log; fill "In your log".

    Exact matches are unticked, so importing the same screenshot or statement
    twice adds nothing. Near matches (same instrument and size within a few
    days, a trade perhaps typed in by hand) stay ticked but are flagged for the
    student to decide. Returns a one-line summary.
    """
    with get_connection() as conn:
        log = [dict(r) for r in conn.execute(
            "SELECT id, ticker, LOWER(COALESCE(instrument_type,'stock')) AS itype, expiration, "
            "strike, quantity, entry_date, entry_price, exit_date, exit_price, "
            "LOWER(COALESCE(side,'long')) AS side FROM trades").fetchall()]

    def same(t, inst):
        tk, it, ex, stk = inst
        return (t["ticker"] == tk and t["itype"] == it
                and (it != "option" or (str(t["expiration"] or "")[:10] == ex
                                        and abs(float(t["strike"] or 0) - (stk or 0)) < 0.01)))

    def ids(ts):
        return ", ".join(f"#{t['id']}" for t in ts[:3]) + (" …" if len(ts) > 3 else "")

    opening_here = {_tos_instrument(r) for r in rows
                    if r.get("Open/Close") == "TO OPEN" and r.get("Import")}
    exact = similar = 0
    for r in rows:
        if r.get("Status") not in ("", None, "FILLED", "POSITION"):
            r["In your log"] = ""          # working/canceled: never imported, not checked
            continue
        inst = _tos_instrument(r)
        mine = [t for t in log if same(t, inst)]
        open_ = [t for t in mine if not t["exit_date"]]
        qty = float(r.get("Qty") or 0)
        side = "short" if r.get("Side") == "SELL" else "long"
        d = pd.to_datetime(r.get("Date"), errors="coerce")
        d = None if pd.isna(d) else d.date()
        note = ""
        if r.get("Status") == "POSITION":
            held = sum(abs(float(t["quantity"] or 0)) for t in open_ if t["side"] == side)
            other = [t for t in open_ if t["side"] != side]
            if held and abs(held - qty) < 1e-6:
                note, r["Import"] = f"✔ already open in your log ({ids(open_)})", False
                exact += 1
            elif held:
                note = (f"⚠ your log has {held:g} open, the screen shows {qty:g}: "
                        f"set Qty to the difference to add just that")
                r["Import"] = False
                similar += 1
            elif other:
                note = f"⚠ your log holds this the other way round ({ids(other)})"
                similar += 1
            else:
                note = "new"
        elif r.get("Open/Close") == "TO OPEN":
            dup = [t for t in mine if d and str(t["entry_date"])[:10] == d.isoformat()
                   and abs(abs(float(t["quantity"] or 0)) - qty) < 1e-6
                   and r.get("Price") is not None and not pd.isna(r.get("Price"))
                   and abs(float(t["entry_price"] or 0) - float(r["Price"])) < 1e-4]
            near = [t for t in mine if d and t["entry_date"]
                    and abs((pd.to_datetime(t["entry_date"]).date() - d).days) <= 3
                    and abs(abs(float(t["quantity"] or 0)) - qty) < 1e-6]
            if dup:
                note, r["Import"] = f"✔ already in your log ({ids(dup)})", False
                exact += 1
            elif near:
                note = (f"⚠ similar trade {ids(near)} opened "
                        f"{fmt_date(near[0]['entry_date'])}: possible duplicate")
                similar += 1
            else:
                note = "new"
        else:
            done = [t for t in mine if d and str(t["exit_date"] or "")[:10] == d.isoformat()
                    and abs(abs(float(t["quantity"] or 0)) - qty) < 1e-6]
            if done:
                note, r["Import"] = f"✔ already closed in your log ({ids(done)})", False
                exact += 1
            elif open_:
                note = f"closes {ids(open_)}"
            elif inst in opening_here:
                note = "closes a line above"
            else:
                note = "⚠ nothing open in your log to close"
                similar += 1
        r["In your log"] = note
    bits = []
    if exact:
        bits.append(f"{exact} line(s) already in your log, so left unticked")
    if similar:
        bits.append(f"{similar} to look at (marked ⚠ in **In your log**)")
    return "Duplicate check: " + ("; ".join(bits) if bits else "nothing here is in your log yet") + "."


def _tos_review_and_import(rows: list, messages: list, source_label: str, key: str,
                           dupe_note: str = ""):
    """Editable review table for tos_import rows, then sign-off and Import."""
    for m in messages:
        st.info(m)
    if not rows:
        return
    if dupe_note:
        st.markdown(dupe_note)
    df = pd.DataFrame(rows)
    for c in ("Date", "Expiration"):
        df[c] = pd.to_datetime(df[c], errors="coerce").dt.date
    edited = st.data_editor(
        df,
        key=f"{key}_editor",
        hide_index=True,
        num_rows="fixed",
        width="stretch",
        column_order=_tos.REVIEW_COLUMNS,
        column_config={
            "Import":     st.column_config.CheckboxColumn("Import", width="small",
                              help="Untick a line to leave it out."),
            "Date":       st.column_config.DateColumn("Date", format="YYYY-MM-DD"),
            "Time":       st.column_config.TextColumn("Time", disabled=True, width="small"),
            "Side":       st.column_config.SelectboxColumn("Side", options=["BUY", "SELL"],
                                                           required=True, width="small"),
            "Open/Close": st.column_config.SelectboxColumn(
                              "Open/Close", options=["TO OPEN", "TO CLOSE"], required=True,
                              help="TO OPEN starts or adds to a position; TO CLOSE "
                                   "reduces one (a SELL TO CLOSE ends a long, a BUY "
                                   "TO CLOSE ends a short)."),
            "Qty":        st.column_config.NumberColumn("Qty", min_value=0.0, format="%g",
                              help="Shares, or contracts for an option."),
            "Symbol":     st.column_config.TextColumn("Symbol"),
            "Type":       st.column_config.SelectboxColumn(
                              "Type", options=["Stock", "Call", "Put", "Future"], required=True),
            "Expiration": st.column_config.DateColumn("Expiration", format="YYYY-MM-DD"),
            "Strike":     st.column_config.NumberColumn("Strike", format="%g"),
            "Price":      st.column_config.NumberColumn(
                              "Price", min_value=0.0, format="%.4f",
                              help="Per share, or per contract as quoted (0.10, not 10.00). "
                                   "For a position, its average cost (Trade Price)."),
            "Status":     st.column_config.TextColumn("Status", disabled=True, width="small"),
            "In your log": st.column_config.TextColumn(
                              "In your log", disabled=True, width="medium",
                              help="Duplicate check against the trades already in this log."),
            "Check":      st.column_config.TextColumn("Check", disabled=True, width="large"),
        },
    )
    recs = edited.to_dict("records")
    for r in recs:
        if isinstance(r.get("Symbol"), str):
            r["Symbol"] = r["Symbol"].strip().upper()
    ticked = [r for r in recs if r.get("Import")]

    # Positions carry no date: one date for all of them, picked here.
    fallback = None
    if any(r.get("Status") == "POSITION" and r.get("Import")
           and pd.isna(pd.to_datetime(r.get("Date"), errors="coerce")) for r in recs):
        fallback = st.date_input(
            "Entry date for positions with no date", value=None, key=f"{key}_posdate",
            max_value=pd.Timestamp.today().date(), format="YYYY-MM-DD",
            help="The Positions panel doesn't show when you opened a position. Use the "
                 "real date if you know it (type it into the Date column for any that "
                 "differ); your stats use it for holding time.")

    problems = _tos.validate_rows(recs, fallback)
    for p in problems:
        st.warning(p)

    trades, tmsgs = (_tos.rows_to_trades(recs, source_label, fallback) if ticked and not problems
                     else ([], []))
    if trades:
        n_open = sum(1 for t in trades if not t.get("exit_date"))
        n_closed = sum(1 for t in trades if t.get("exit_date") and not t.get("close_only"))
        n_co = sum(1 for t in trades if t.get("close_only"))
        st.caption(" · ".join(filter(None, [
            f"{len(ticked)} line(s) ticked",
            f"{n_open} open trade(s)" if n_open else "",
            f"{n_closed} closed trade(s)" if n_closed else "",
            f"{n_co} close(s) of trades already in your log" if n_co else "",
        ])))
        for m in tmsgs:
            st.caption(m)

    # Student sign-off: nothing imports until they confirm they checked it.
    # Keyed to the file, so a new upload always asks again.
    signed = st.checkbox(
        "✍️  I've checked every ticked line against my screen and it's right.",
        key=f"{key}_signoff_{st.session_state.get('_tos_sig', '')}",
        disabled=not trades,
        help="Required. The import is only as good as what was read, so give each "
             "line a look first. Your sign-off is recorded in each trade's notes.")

    if st.button("📥  Import ticked lines", type="primary", key=f"{key}_go",
                 disabled=not (trades and signed)):
        stamp = f"signed off {pd.Timestamp.today().date().isoformat()}"
        for td in trades:
            td["native_currency"], td["fx_rate_entry"], td["fx_rate_exit"] = "USD", 1.0, 1.0
            td["notes"] = f"{td.get('notes') or ''} · {stamp}".strip(" ·")
        counts = import_parsed_trades(trades)
        counts["errors"] = [e.replace(_TOS_CLOSE_ERR, "but the log has no open trade of "
                                      "that size to close") for e in counts["errors"]]
        park_import_result("_tos_import_result", counts)
        # Re-read the file next run: the duplicate check then marks what just
        # went in, so the same lines can't be imported twice by accident.
        st.session_state.pop("_tos_sig", None)
        st.session_state.pop(f"{key}_editor", None)
        st.rerun()


def _tos_import_ui():
    """Data → File Import → thinkorswim."""
    show_import_result("_tos_import_result")

    src = st.radio(
        "Import from", ["📄  Account Statement (CSV)", "📸  Screenshot  ·  Beta"],
        horizontal=True, key="tos_src", label_visibility="collapsed")
    is_shot = src.startswith("📸")

    if not is_shot:
        st.markdown(
            "In thinkorswim open **Monitor → Account Statement**, set the dates, then use "
            "the menu at the top right of the statement → **Export to File** (CSV). Works "
            "for paperMoney too. This gives each trade's **actual fill price**, spreads "
            "included. A **Transaction History** CSV works too; it doesn't say whether each "
            "fill opened or closed a position, so that's worked out from your log.")
        up = st.file_uploader("Account Statement or Transaction History CSV", type=["csv"], key="tos_csv_up")
    else:
        st.markdown(
            "Drop in a screenshot and Trade Log works out what it shows: an order list "
            "(**Order History**, the **Filled** tab, **Account Statement → Trade History**), "
            "the **Positions** panel, or both. Include the column headers. Working and "
            "canceled orders are read but left unticked, and every line is checked against "
            "your log for duplicates.")
        ok, why = _tos.ocr_available()
        if not ok:
            # Normally installed from requirements.txt; this covers a copy whose
            # update couldn't run pip (see updater.pip_install).
            st.warning("The screenshot reader isn't set up in this copy of Trade Log yet. "
                       "It's a one-time download of about 80 MB.")
            if st.button("⬇  Set up the screenshot reader", key="tos_ocr_install",
                         disabled=not hasattr(_upd, "pip_install")):
                with st.spinner("Downloading and installing — this can take a few minutes…"):
                    _ok, _err = _upd.pip_install(["rapidocr-onnxruntime>=1.3"])
                if _ok:
                    import importlib
                    importlib.invalidate_caches()
                    applog("INFO", "Import", "Screenshot reader installed")
                    st.rerun()
                st.error("Setup didn't finish. The Account Statement CSV works without it.")
                st.code(_err or "", language=None)
                applog("ERROR", "Import", "Screenshot reader install failed", _err or "")
            st.caption(f"Details: {why}")
            return
        up = st.file_uploader("Screenshot", type=["png", "jpg", "jpeg", "webp", "bmp"],
                              key="tos_img_up")
    if not up:
        return

    raw = up.getvalue()
    unknown_sell = "close"
    if not is_shot and _tos.is_transaction_history(raw):
        _us = st.radio(
            "A sell of something not bought earlier in this file most likely…",
            ["closed a position I bought before this file", "opened a short (or wrote an option)"],
            key="tos_unknown_sell", horizontal=True,
            help="Transaction History doesn't say whether each fill opened or closed a "
                 "position. Trade Log works it out from your log and the file, but a sell "
                 "with nothing before it to close could be either. Each such line is "
                 "marked 'guess' in Check, and you can change any of them in the table.")
        unknown_sell = "open" if _us.startswith("opened") else "close"
    sig = f"{'img' if is_shot else 'csv'}:{up.name}:{len(raw)}:{unknown_sell}"
    if st.session_state.get("_tos_sig") != sig:
        try:
            if is_shot:
                with st.spinner("Reading the screenshot…"):
                    rows, msgs, meta = _tos.read_screenshot(raw)
            else:
                rows, msgs, meta = _tos.parse_statement_csv(
                    raw, holdings_at=_tos_holdings_at, unknown_sell=unknown_sell)
        except Exception as e:
            st.error(f"Could not read this file: {e}")
            applog("ERROR", "Import", f"thinkorswim import could not read {up.name}", str(e))
            return
        dupe_note = _tos_check_log(rows) if rows else ""
        st.session_state.update({"_tos_sig": sig, "_tos_rows": rows,
                                 "_tos_msgs": msgs, "_tos_meta": meta,
                                 "_tos_dupe": dupe_note})
        st.session_state.pop("tos_review_editor", None)

    rows = st.session_state.get("_tos_rows") or []
    msgs = st.session_state.get("_tos_msgs") or []
    meta = st.session_state.get("_tos_meta") or {}

    if is_shot:
        with st.expander("Screenshot", expanded=False):
            st.image(raw)
            if meta.get("text"):
                st.caption("What was read:")
                st.code("\n".join(meta["text"]), language=None)
        st.caption("Check every line against your screenshot before importing: it was read "
                   "by OCR, so a misread digit is possible.")
        label = "thinkorswim screenshot"
    else:
        label = f"thinkorswim {meta.get('section') or 'Account Statement'}"
        if label.endswith(("Trade History", "Order History")):
            label = "thinkorswim Account Statement"
        if meta.get("section"):
            st.caption(f"Read from the statement's **{meta['section']}**.")
    _tos_review_and_import(rows, msgs, label, "tos_review",
                           st.session_state.get("_tos_dupe", ""))


# ── Export for Review (PDF report) ────────────────────────────────────────────

def _exp_to_float(v):
    f = pd.to_numeric(v, errors="coerce")
    return float(f) if pd.notna(f) else None


def _exp_effective_stop(row):
    """Active stop level — current_stop for fixed stops, the trailing level otherwise.
    Mirrors the Trading Log table's effective-stop logic; falls back to current_stop
    for cases needing extra market data (ATR trails, short-side trails)."""
    tt = str(row.get("trail_type") or "fixed")
    ta = row.get("trail_amount")
    cs = _exp_to_float(row.get("current_stop"))
    if tt == "fixed" or ta is None or (isinstance(ta, float) and pd.isna(ta)):
        return cs
    side = str(row.get("side") or "long").lower()
    try:
        ta = float(ta)
        if side == "long":
            hh = get_highest_high_since(row.get("ticker") or "", row.get("entry_date") or "",
                                        row.get("exchange") or "")
            if hh is None:
                return cs
            if tt == "$":
                return hh - ta
            if tt == "%":
                return hh * (1 - ta / 100)
        # ATR trails and short-side trails need extra data — use current_stop.
    except Exception:
        return cs
    return cs


def _exp_days_held(entry_date, exit_date):
    try:
        start = pd.to_datetime(entry_date, errors="coerce")
        end   = pd.to_datetime(exit_date, errors="coerce") if exit_date else pd.Timestamp.today()
        if pd.isna(start) or pd.isna(end):
            return None
        return max(0, int((end.normalize() - start.normalize()).days))
    except Exception:
        return None


def _compute_review_rows(df: "pd.DataFrame", live_data: dict, acct_bal: float) -> list:
    """Per-trade numeric metrics for the review report (mirrors the trade-table math)."""
    if df.empty:
        return []
    div_map = load_dividends_for_trades(df["id"].tolist())
    out = []
    for _, r in df.iterrows():
        qty  = _exp_to_float(r.get("quantity"))
        ep   = _exp_to_float(r.get("entry_price"))
        xp   = _exp_to_float(r.get("exit_price"))
        mult = _exp_to_float(r.get("multiplier")) or 1.0
        sign = -1.0 if str(r.get("side") or "long").lower() == "short" else 1.0
        is_open = _is_open(r)
        live_sym = _get_live_ticker(r)
        live_px  = _exp_to_float(_live_mark_usd(r, live_data)) if live_sym else None
        price = live_px if is_open else xp
        div_dollars = float(sum((d.get("total_amount") or 0) for d in div_map.get(r.get("id"), [])))

        if qty is not None and ep is not None and price is not None:
            pnl = (price - ep) * qty * mult * sign + div_dollars
        elif div_dollars:
            pnl = div_dollars
        else:
            pnl = None

        commission = _exp_to_float(r.get("commission")) or 0.0
        pnl_net = (pnl - commission) if pnl is not None else None

        eff_stop     = _exp_to_float(_exp_effective_stop(r))
        opening_stop = _exp_to_float(r.get("opening_stop"))

        opening_risk = (abs(ep - opening_stop) * qty * mult
                        if (ep is not None and opening_stop is not None and qty is not None) else None)
        cur_val  = (qty * price * mult) if (qty is not None and price is not None) else None
        pct_acct = (cur_val / acct_bal * 100) if (cur_val is not None and acct_bal and acct_bal > 0) else None
        open_risk = ((price - eff_stop) * qty * mult
                     if (is_open and price is not None and eff_stop is not None and qty is not None) else None)

        out.append({
            "id": r.get("id"),
            "ticker": str(r.get("ticker") or ""),
            "entry_date": r.get("entry_date") or "",
            "is_open": is_open,
            "qty": qty,
            "entry_price": ep,
            "stop": eff_stop if eff_stop is not None else opening_stop,
            "opening_risk": opening_risk,
            "pct_acct": pct_acct,
            "pnl": pnl,
            "pnl_net": pnl_net,
            "open_risk": open_risk,
            "commission": commission,
            # NaT is truthy, so `or ""` would leak it through and blow up on
            # strftime downstream — normalise missing exits to an empty string.
            "exit_date": ("" if (r.get("exit_date") is None or pd.isna(r.get("exit_date")))
                          else str(r.get("exit_date"))),
            "exit_price": xp,
            "days_held": _exp_days_held(r.get("entry_date"), r.get("exit_date")),
            "tags": ("" if r.get("tags") is None or (isinstance(r.get("tags"), float)
                                                    and pd.isna(r.get("tags"))) else str(r.get("tags"))),
            "notes": ("" if r.get("notes") is None or (isinstance(r.get("notes"), float)
                                                      and pd.isna(r.get("notes"))) else str(r.get("notes"))),
        })
    return out


def _review_stat_lines(rows: list, acct_bal: float, net: bool) -> list:
    """[(label, value), ...] — the full numeric stat set for a group of trades."""
    pnl_key = "pnl_net" if net else "pnl"
    have = [t for t in rows if t.get(pnl_key) is not None]
    if not have:
        return [("Trades", "0")]
    pnls  = [t[pnl_key] for t in have]
    dates = [t["entry_date"] for t in have]
    s = compute_stats(tuple(pnls), tuple(dates), acct_bal)
    pnl_ser = pd.Series(pnls, dtype=float)
    winners = pnl_ser[pnl_ser > 0]
    losers  = pnl_ser[pnl_ser < 0]
    gross_win  = float(winners.sum())
    gross_loss = float(-losers.sum())
    profit_factor = (gross_win / gross_loss) if gross_loss > 0 else (None if gross_win == 0 else float("inf"))
    total_comm = float(sum(t.get("commission") or 0 for t in rows))
    days = [t["days_held"] for t in have if t.get("days_held") is not None]
    avg_days = (sum(days) / len(days)) if days else None

    def money(v): return fmt_pnl(v) if v is not None else "—"
    def price(v): return fmt_price(v) if v is not None else "—"
    def pct(v):   return fmt_pct(v)  if v is not None else "—"
    def num(v, d=2): return fmt_num(v, d) if v is not None else "—"
    pf_str = ("∞" if profit_factor == float("inf") else num(profit_factor)) if profit_factor is not None else "—"

    return [
        ("Trades",               str(len(have))),
        ("Win rate",             pct(s.get("win_rate"))),
        ("Total P&L",            money(float(pnl_ser.sum()))),
        ("Average P&L / trade",  money(float(pnl_ser.mean()))),
        ("Profit factor",        pf_str),
        ("Average winner",       money(s.get("avg_winner"))),
        ("Average loser",        money(s.get("avg_loser"))),
        ("Largest winner",       money(float(winners.max())) if len(winners) else "—"),
        ("Largest loser",        money(float(losers.min()))  if len(losers)  else "—"),
        ("Std dev (winners)",    money(s.get("std_winner"))),
        ("Std dev (losers)",     money(s.get("std_loser"))),
        ("Avg days in trade",    num(avg_days, 1) if avg_days is not None else "—"),
        ("Total commission",     price(total_comm)),
        ("Sharpe (annualised)",  num(s.get("sharpe"))  if s.get("sharpe")  is not None else "—"),
        ("Sortino (annualised)", num(s.get("sortino")) if s.get("sortino") is not None else "—"),
        ("Calmar",               num(s.get("calmar"))  if s.get("calmar")  is not None else "—"),
        ("VaR 95% (per trade)",  money(s.get("var_95"))),
        ("Max drawdown",         money(s.get("max_dd"))),
        ("Max drawdown %",       pct(s.get("max_dd_pct")) if s.get("max_dd_pct") is not None else "—"),
        ("Recovery (days)",      str(s.get("recovery_days")) if s.get("recovery_days") is not None else "—"),
    ]


def _account_summary_lines(all_rows: list, open_rows: list, closed_rows: list,
                           acct_bal: float, net: bool) -> list:
    pnl_key = "pnl_net" if net else "pnl"
    def _sum(rows, key): return float(sum((t.get(key) or 0) for t in rows))
    realized   = _sum(closed_rows, pnl_key)
    unrealized = _sum(open_rows,   pnl_key)
    return [
        ("Account balance",          fmt_price(acct_bal) if acct_bal else "— (set in Settings)"),
        ("Trades in range",          str(len(all_rows))),
        ("  · Closed",               str(len(closed_rows))),
        ("  · Still open",           str(len(open_rows))),
        ("Realized P&L (closed)",    fmt_pnl(realized)),
        ("Unrealized P&L (open)",    fmt_pnl(unrealized)),
        ("Combined P&L",             fmt_pnl(realized + unrealized)),
        ("Total commission",         fmt_price(_sum(all_rows, "commission"))),
        ("Open risk (to stops)",     fmt_pnl(_sum(open_rows, "open_risk"))),
        ("Opening risk (at entry)",  fmt_price(_sum(open_rows, "opening_risk"))),
        ("Open exposure (% of acct)", fmt_pct(_sum(open_rows, "pct_acct")) if acct_bal else "—"),
    ]


# ── Review-export chart settings ───────────────────────────────────────────────
# The on-screen trade chart's controls (timeframe, overlays, SMAs) live in
# session_state and are shared across trades, so the export can't inherit them.
# These fix what every exported chart shows, which also keeps one student's
# report directly comparable to another's.
REVIEW_CHART_BACK_MONTHS = 6      # history shown before the entry
REVIEW_CHART_FWD_MONTHS  = 1      # follow-through shown after the close
REVIEW_PRICE_SMAS        = (50, 150)
REVIEW_VOL_SMA           = 50

_RV_UP     = "#2ecc71"
_RV_DOWN   = "#e74c3c"
_RV_SMA    = {50: "#f39c12", 150: "#3498db"}
_RV_VOLSMA = "#7f8c8d"
_RV_AXIS   = "#9aa4b2"
_RV_GRID   = "#e6eaf1"
_RV_MARK   = "#334155"


def _review_chart_window(entry_date, exit_date):
    """(display_start, end) ISO strings framing one trade."""
    entry = pd.to_datetime(entry_date, errors="coerce")
    if pd.isna(entry):
        return None, None
    last = pd.to_datetime(exit_date, errors="coerce")
    if pd.isna(last):
        last = pd.Timestamp.today().normalize()
    start = (entry - pd.DateOffset(months=REVIEW_CHART_BACK_MONTHS)).strftime("%Y-%m-%d")
    end   = (last  + pd.DateOffset(months=REVIEW_CHART_FWD_MONTHS)).strftime("%Y-%m-%d")
    return start, end


def _review_trade_chart(t, width: float, height: float):
    """One trade's price + volume chart as a reportlab Drawing, or None.

    Mirrors the on-screen trade chart — candles, volume, and vertical entry/exit
    markers — but draws straight into the PDF with reportlab. Plotly's static
    export would mean shipping kaleido and a headless browser to every install;
    this needs nothing that isn't already a dependency.
    """
    from reportlab.graphics.shapes import Drawing, Rect, Line, PolyLine, String
    from reportlab.lib import colors as _c

    disp_start, end = _review_chart_window(t.get("entry_date"), t.get("exit_date"))
    if not disp_start:
        return None

    # Pull extra history before the window so the 150-day SMA is already warm at
    # the left edge — six months is only ~126 trading days, so without this the
    # slower average would be blank across the whole chart.
    warm = (pd.to_datetime(disp_start) - pd.Timedelta(days=320)).strftime("%Y-%m-%d")
    raw = load_chart_data(_yf_symbol(str(t.get("ticker") or ""), str(t.get("exchange") or "")),
                          warm, end)
    if raw is None or getattr(raw, "empty", True):
        return None
    if any(c not in raw.columns for c in ("Open", "High", "Low", "Close")):
        return None
    raw = raw.dropna(subset=["Open", "High", "Low", "Close"])
    if raw.empty:
        return None

    sma_full = {n: raw["Close"].rolling(n).mean() for n in REVIEW_PRICE_SMAS}
    vol_full = raw["Volume"] if "Volume" in raw.columns else None
    vsm_full = vol_full.rolling(REVIEW_VOL_SMA).mean() if vol_full is not None else None

    keep = raw.index >= pd.to_datetime(disp_start)
    df   = raw[keep]
    if len(df) < 2:
        return None
    smas = {n: s[keep] for n, s in sma_full.items()}
    vol  = vol_full[keep] if vol_full is not None else None
    vsma = vsm_full[keep] if vsm_full is not None else None

    # ── Geometry ─────────────────────────────────────────────────────────────
    L, R, B, T = 46.0, 6.0, 15.0, 18.0
    plot_w  = width - L - R
    body_h  = height - B - T
    gap     = 9.0
    price_h = body_h * 0.70
    vol_h   = body_h - price_h - gap
    price_y = B + vol_h + gap
    vol_y   = B

    n  = len(df)
    bw = plot_w / n

    def xc(i):
        return L + (i + 0.5) * bw

    lo = float(df["Low"].min())
    hi = float(df["High"].max())
    for s in smas.values():
        s2 = s.dropna()
        if not s2.empty:
            lo = min(lo, float(s2.min()))
            hi = max(hi, float(s2.max()))
    if not (hi > lo):
        hi = lo + 1.0
    pad = (hi - lo) * 0.04
    lo, hi = lo - pad, hi + pad

    def py(v):
        return price_y + (float(v) - lo) / (hi - lo) * price_h

    vmax = 0.0
    if vol is not None and not vol.dropna().empty:
        vmax = float(vol.max())
        if vsma is not None and not vsma.dropna().empty:
            vmax = max(vmax, float(vsma.max()))

    def vy(v):
        return vol_y + (float(v) / vmax) * vol_h if vmax > 0 else vol_y

    d = Drawing(width, height)
    d.hAlign = "CENTER"

    # ── Price gridlines + axis labels ────────────────────────────────────────
    for k in range(5):
        v = lo + (hi - lo) * k / 4.0
        y = py(v)
        d.add(Line(L, y, L + plot_w, y, strokeColor=_c.HexColor(_RV_GRID), strokeWidth=0.35))
        d.add(String(L - 4, y - 2.4, format(v, ",.2f"),
                     fontSize=5.5, textAnchor="end", fillColor=_c.HexColor(_RV_AXIS)))

    # ── Candles ──────────────────────────────────────────────────────────────
    o_ = df["Open"].values
    h_ = df["High"].values
    l_ = df["Low"].values
    c_ = df["Close"].values
    body_w = max(bw * 0.62, 0.5)
    for i in range(n):
        col = _c.HexColor(_RV_UP if c_[i] >= o_[i] else _RV_DOWN)
        x   = xc(i)
        d.add(Line(x, py(l_[i]), x, py(h_[i]), strokeColor=col, strokeWidth=0.4))
        y0 = py(min(o_[i], c_[i]))
        y1 = py(max(o_[i], c_[i]))
        d.add(Rect(x - body_w / 2, y0, body_w, max(y1 - y0, 0.5),
                   fillColor=col, strokeColor=col, strokeWidth=0.2))

    # ── Moving averages (broken at the NaN warm-up gaps) ─────────────────────
    def _polyline(series, mapper, color, w=0.7):
        run = []
        for i, v in enumerate(series.values):
            if v is None or pd.isna(v):
                if len(run) >= 4:
                    d.add(PolyLine(run, strokeColor=_c.HexColor(color), strokeWidth=w))
                run = []
            else:
                run.extend([xc(i), mapper(v)])
        if len(run) >= 4:
            d.add(PolyLine(run, strokeColor=_c.HexColor(color), strokeWidth=w))

    for nsma in REVIEW_PRICE_SMAS:
        _polyline(smas[nsma], py, _RV_SMA.get(nsma, "#888888"))

    # ── Volume panel ─────────────────────────────────────────────────────────
    if vmax > 0:
        vv = vol.values
        for i in range(n):
            if pd.isna(vv[i]):
                continue
            col = _c.HexColor(_RV_UP if c_[i] >= o_[i] else _RV_DOWN)
            d.add(Rect(xc(i) - body_w / 2, vol_y, body_w, max(vy(vv[i]) - vol_y, 0.3),
                       fillColor=col, strokeColor=None, fillOpacity=0.55))
        if vsma is not None:
            _polyline(vsma, vy, _RV_VOLSMA, 0.6)
        d.add(String(L + 2, vol_y + vol_h - 5,
                     "Volume - SMA " + str(REVIEW_VOL_SMA),
                     fontSize=5, fillColor=_c.HexColor(_RV_AXIS)))

    # ── Entry / exit markers ─────────────────────────────────────────────────
    def _bar_at(when):
        ts = pd.to_datetime(when, errors="coerce")
        if pd.isna(ts):
            return None
        pos = int(df.index.searchsorted(ts))
        return min(max(pos, 0), n - 1)

    marks = []
    for when, label, anchor in ((t.get("entry_date"), "Entry", "start"),
                                (t.get("exit_date"),  "Exit",  "end")):
        i = _bar_at(when)
        if i is not None:
            marks.append((i, label, anchor))

    # On a short hold the two markers land within a few points of each other and
    # their labels overlap into an unreadable smear — stack them instead.
    stacked = len(marks) == 2 and abs(xc(marks[1][0]) - xc(marks[0][0])) < 26.0
    for k, (i, label, anchor) in enumerate(marks):
        x = xc(i)
        d.add(Line(x, B, x, price_y + price_h, strokeColor=_c.HexColor(_RV_MARK),
                   strokeWidth=0.7, strokeDashArray=[2, 2]))
        ly = price_y + price_h + 3.0 + (6.5 if (stacked and k == 1) else 0.0)
        d.add(String(x + (2 if anchor == "start" else -2), ly,
                     label, fontSize=6, textAnchor=anchor,
                     fillColor=_c.HexColor(_RV_MARK)))

    # ── Date axis ────────────────────────────────────────────────────────────
    for k in range(5):
        i = int(round(k * (n - 1) / 4.0))
        anchor = "start" if k == 0 else ("end" if k == 4 else "middle")
        d.add(String(xc(i), 4.0, pd.Timestamp(df.index[i]).strftime("%b %Y"),
                     fontSize=5.5, textAnchor=anchor, fillColor=_c.HexColor(_RV_AXIS)))

    # ── Legend + panel borders ───────────────────────────────────────────────
    lx = L + 3
    for nsma in REVIEW_PRICE_SMAS:
        d.add(String(lx, price_y + price_h - 6, "SMA " + str(nsma), fontSize=5.5,
                     fillColor=_c.HexColor(_RV_SMA.get(nsma, "#888888"))))
        lx += 30
    for y0, hh in ((price_y, price_h), (vol_y, vol_h)):
        if hh > 0:
            d.add(Rect(L, y0, plot_w, hh, fillColor=None,
                       strokeColor=_c.HexColor(_RV_GRID), strokeWidth=0.4))
    return d


_REVIEW_IMG_EXT = (".png", ".jpg", ".jpeg", ".gif", ".webp")


def _review_image(path, max_w: float, max_h: float):
    """A reportlab Image of an attached picture, scaled to fit max_w x max_h.

    Returns None for a file that is missing, not a picture or can't be read,
    so one bad attachment never sinks the whole report."""
    from reportlab.platypus import Image as _RLImage
    try:
        p = Path(path)
        if p.suffix.lower() not in _REVIEW_IMG_EXT or not p.is_file():
            return None
        from PIL import Image as _PILImage
        with _PILImage.open(p) as im:
            w, h = im.size
            if p.suffix.lower() in (".gif", ".webp"):
                # reportlab draws PNG/JPEG reliably; convert the rest in memory.
                from io import BytesIO
                buf = BytesIO()
                im.convert("RGB").save(buf, format="PNG")
                buf.seek(0)
                src = buf
            else:
                src = str(p)
        if not w or not h:
            return None
        scale = min(max_w / w, max_h / h, 1.0)   # shrink to fit, never enlarge
        return _RLImage(src, width=w * scale, height=h * scale)
    except Exception:
        return None


def _review_unshown(att: dict) -> str:
    """Why an attachment is listed by name instead of drawn."""
    try:
        if not Path(att.get("filepath") or "").is_file():
            return "(file not found on this computer)"
    except Exception:
        return "(file not found on this computer)"
    if Path(att["filepath"]).suffix.lower() not in _REVIEW_IMG_EXT:
        return "(not a picture; open it in the app)"
    return "(picture could not be read)"


def _review_plan_lines(plan: dict) -> list[tuple[str, str]]:
    """Label/value pairs for a linked trade plan, blanks left out."""
    def _px(v):
        return fmt_price(v) if v not in (None, "") and not (isinstance(v, float) and pd.isna(v)) else None
    rr = plan.get("rr_ratio")
    lines = [
        ("Saved", str(plan.get("saved_at") or "")[:16]),
        ("Sentiment", plan.get("sentiment")),
        ("Trade type", plan.get("trade_type")),
        ("Instrument", plan.get("instrument")),
        ("Hold time", plan.get("hold_time")),
        ("Planned entry", _px(plan.get("entry_price"))),
        ("Profit target", _px(plan.get("profit_target"))),
        ("Stop loss", _px(plan.get("stop_loss"))),
        ("R:R", f"{rr:.2f}:1" if isinstance(rr, (int, float)) and not pd.isna(rr) else None),
        ("Trigger / rationale", plan.get("rationale")),
        ("Fundamentals", plan.get("fundamentals")),
        ("Technicals", plan.get("technicals")),
        ("Entry signal", plan.get("entry_signal")),
        ("Confirmations", "  ·  ".join(c for c in (plan.get("confirm1"), plan.get("confirm2")) if c)),
        ("Notes", plan.get("notes")),
    ]
    if (plan.get("instrument") or "").lower() == "option":
        lines[4:4] = [("Expiration", plan.get("expiration")),
                      ("Strike", _px(plan.get("strike"))),
                      ("Delta target", plan.get("delta_target"))]
    return [(k, str(v)) for k, v in lines if v not in (None, "") and str(v).strip()]


def build_review_pdf(start_date, end_date, net_commission: bool, acct_bal: float) -> bytes:
    """Build the 'Export for Review' PDF (trade log + full stats) and return its bytes."""
    from io import BytesIO
    from xml.sax.saxutils import escape as _xesc
    from reportlab.lib.pagesizes import letter, landscape
    from reportlab.lib import colors
    from reportlab.lib.units import inch
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import (SimpleDocTemplate, Table, TableStyle,
                                    Paragraph, Spacer, PageBreak, KeepTogether)

    # ── Gather + filter (entry date within range) ────────────────────────────
    df = load_trades()
    if not df.empty:
        _ed  = pd.to_datetime(df["entry_date"], errors="coerce").dt.date
        df = df[(_ed >= start_date) & (_ed <= end_date)].copy()
        df = df.sort_values("entry_date").reset_index(drop=True)

    live_data = {}
    if not df.empty:
        open_syms = sorted({_get_live_ticker(r) for _, r in df.iterrows()
                            if _is_open(r) and _get_live_ticker(r)})
        if open_syms:
            try:
                live_data = get_live_data(tuple(open_syms))
            except Exception:
                live_data = {}

    rows        = _compute_review_rows(df, live_data, acct_bal)
    open_rows   = [t for t in rows if t["is_open"]]
    closed_rows = [t for t in rows if not t["is_open"]]
    pnl_key     = "pnl_net" if net_commission else "pnl"

    # ── Styles ───────────────────────────────────────────────────────────────
    styles = getSampleStyleSheet()
    h1    = ParagraphStyle("rv_h1", parent=styles["Heading1"], fontSize=16, spaceAfter=2)
    h2    = ParagraphStyle("rv_h2", parent=styles["Heading2"], fontSize=12, spaceBefore=12, spaceAfter=4)
    h3    = ParagraphStyle("rv_h3", parent=styles["Heading3"], fontSize=10, spaceAfter=3)
    sub   = ParagraphStyle("rv_sub", parent=styles["Normal"], fontSize=9, textColor=colors.HexColor("#444444"))
    small = ParagraphStyle("rv_sm", parent=styles["Normal"], fontSize=7, leading=8.5)

    def _para(text, style=small):
        return Paragraph(_xesc(str(text or "")).replace("\n", "<br/>"), style)

    story = []
    story.append(Paragraph("Trade Log — Export for Review", h1))
    _range = f"{fmt_date(str(start_date), date_fmt)}  →  {fmt_date(str(end_date), date_fmt)}"
    story.append(Paragraph(
        f"Trades by entry date: <b>{_range}</b> &nbsp;·&nbsp; "
        f"Account balance: <b>{fmt_price(acct_bal) if acct_bal else '—'}</b> &nbsp;·&nbsp; "
        f"P&amp;L basis: <b>{'Net of commission' if net_commission else 'Gross'}</b>", sub))
    story.append(Spacer(1, 8))

    # ── Trade log table ──────────────────────────────────────────────────────
    story.append(Paragraph(f"Trade Log — {len(rows)} trade(s) "
                           f"({len(open_rows)} open, {len(closed_rows)} closed)", h2))
    if rows:
        header = ["Ticker", "Entry Date", "Qty", "Entry", "Stop", "Opening Risk",
                  "% Acct", "P&L", "Open Risk", "Tags", "Notes"]
        data = [header]
        for t in rows:
            data.append([
                _para(t["ticker"]),
                fmt_date(str(t["entry_date"]), date_fmt),
                fmt_qty(t["qty"]) if t["qty"] is not None else "—",
                fmt_price(t["entry_price"]) if t["entry_price"] is not None else "—",
                fmt_price(t["stop"]) if t["stop"] is not None else "—",
                fmt_price(t["opening_risk"]) if t["opening_risk"] is not None else "—",
                fmt_pct(t["pct_acct"]) if t["pct_acct"] is not None else "—",
                fmt_pnl(t[pnl_key]) if t[pnl_key] is not None else "—",
                fmt_pnl(t["open_risk"]) if t["open_risk"] is not None else "—",
                _para(t["tags"]),
                _para(t["notes"]),
            ])
        col_w = [0.7, 0.85, 0.5, 0.72, 0.72, 0.9, 0.55, 0.9, 0.9, 1.25, 1.55]
        tbl = Table(data, colWidths=[w * inch for w in col_w], repeatRows=1)
        tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1a2236")),
            ("TEXTCOLOR",  (0, 0), (-1, 0), colors.white),
            ("FONTNAME",   (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE",   (0, 0), (-1, -1), 7),
            ("ALIGN",      (2, 1), (8, -1), "RIGHT"),
            ("VALIGN",     (0, 0), (-1, -1), "TOP"),
            ("GRID",       (0, 0), (-1, -1), 0.4, colors.HexColor("#cccccc")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f2f5fa")]),
            ("TOPPADDING",    (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ("LEFTPADDING",   (0, 0), (-1, -1), 3),
            ("RIGHTPADDING",  (0, 0), (-1, -1), 3),
        ]))
        story.append(tbl)
    else:
        story.append(Paragraph("No trades have an entry date in this range.", sub))

    # ── Statistics (closed / open / account, side by side) ───────────────────
    story.append(Paragraph("Statistics", h2))

    def _stat_table(lines):
        t = Table([[lbl, val] for lbl, val in lines], colWidths=[1.95 * inch, 1.25 * inch])
        t.setStyle(TableStyle([
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("ALIGN",    (1, 0), (1, -1), "RIGHT"),
            ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#e2e6ee")),
            ("TOPPADDING",    (0, 0), (-1, -1), 1.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
        ]))
        return t

    cell_closed = [Paragraph("Closed trades", h3), _stat_table(_review_stat_lines(closed_rows, acct_bal, net_commission))]
    cell_open   = [Paragraph("Open trades", h3),   _stat_table(_review_stat_lines(open_rows, acct_bal, net_commission))]
    cell_acct   = [Paragraph("Account summary", h3), _stat_table(_account_summary_lines(rows, open_rows, closed_rows, acct_bal, net_commission))]
    stats_layout = Table([[cell_closed, cell_open, cell_acct]],
                         colWidths=[3.3 * inch, 3.3 * inch, 3.3 * inch])
    stats_layout.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 10),
    ]))
    story.append(stats_layout)

    # ── Per-trade charts ─────────────────────────────────────────────────────
    # One chart per trade, framing the entry and exit the same way for every
    # trade so reports stay comparable. Charts are the slow part of the report
    # (one price download per ticker, cached for an hour), so a failure to draw
    # any single one is noted in place rather than losing the whole export.
    _trade_src = ({r["id"]: r for r in df.to_dict("records")} if not df.empty else {})
    try:
        _plans_all = load_trading_plans()
    except Exception:
        _plans_all = []
    if rows:
        story.append(PageBreak())
        story.append(Paragraph("Trade Charts", h2))
        story.append(Paragraph(
            f"{REVIEW_CHART_BACK_MONTHS} months before entry through "
            f"{REVIEW_CHART_FWD_MONTHS} month after the close &nbsp;·&nbsp; "
            f"{REVIEW_PRICE_SMAS[0]}/{REVIEW_PRICE_SMAS[1]}-day SMA on price "
            f"&nbsp;·&nbsp; {REVIEW_VOL_SMA}-day SMA on volume", sub))
        story.append(Spacer(1, 6))

        for t in rows:
            head = (f"<b>{_xesc(t['ticker'])}</b> &nbsp;·&nbsp; "
                    f"entry {fmt_date(str(t['entry_date']), date_fmt)}")
            if t.get("exit_date"):
                head += f" &nbsp;→&nbsp; exit {fmt_date(str(t['exit_date']), date_fmt)}"
            else:
                head += " &nbsp;·&nbsp; <i>open</i>"
            if t.get(pnl_key) is not None:
                head += f" &nbsp;·&nbsp; P&amp;L {_xesc(fmt_pnl(t[pnl_key]))}"

            try:
                drawing = _review_trade_chart(t, 9.4 * inch, 3.05 * inch)
            except Exception as _ce:
                drawing = None
                _why = f"chart could not be drawn ({type(_ce).__name__})"
            else:
                _why = "no price history available for this window"

            block = [Paragraph(head, h3)]
            block.append(drawing if drawing is not None
                         else Paragraph(f"{_xesc(t['ticker'])} — {_why}.", sub))
            story.append(KeepTogether(block))

            # What the trader attached to this trade: chart notes, chart
            # screenshots, and the trade plan it was linked to (with the plan's
            # own pictures). Anything missing is simply left out.
            _src = _trade_src.get(t.get("id"), {})
            _cn = _src.get("chart_notes")
            _cn = "" if _cn is None or (isinstance(_cn, float) and pd.isna(_cn)) else str(_cn).strip()
            if _cn:
                story.append(Paragraph("<b>Chart notes:</b> " + _xesc(_cn).replace("\n", "<br/>"), sub))
            try:
                _t_atts = load_attachments(int(t["id"])) if t.get("id") is not None else []
            except Exception:
                _t_atts = []
            for _a in _t_atts:
                _img = _review_image(_a["filepath"], 9.4 * inch, 5.2 * inch)
                if _img is not None:
                    story.append(KeepTogether([
                        Paragraph(f"Attached chart: {_xesc(_a['filename'])}", small), _img]))
                    story.append(Spacer(1, 4))
                else:
                    story.append(Paragraph(f"Attachment {_review_unshown(_a)}: {_xesc(_a['filename'])}", small))

            _plan = _plan_by_id(_plans_all, _src.get("plan_id"))
            if _plan:
                _pl = Table([[_para(k, small), _para(v, small)] for k, v in _review_plan_lines(_plan)],
                            colWidths=[1.5 * inch, 7.9 * inch], hAlign="LEFT")
                _pl.setStyle(TableStyle([
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
                    ("LINEBELOW", (0, 0), (-1, -1), 0.25, colors.HexColor("#e2e6ee")),
                    ("TOPPADDING", (0, 0), (-1, -1), 1.5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
                ]))
                story.append(KeepTogether([
                    Paragraph(f"Linked trade plan — {_xesc(_plan.get('ticker') or t['ticker'])}", h3), _pl]))
                try:
                    _p_atts = load_plan_attachments(int(_plan["id"]))
                except Exception:
                    _p_atts = []
                for _a in _p_atts:
                    _img = _review_image(_a["filepath"], 9.4 * inch, 5.2 * inch)
                    if _img is not None:
                        story.append(KeepTogether([
                            Paragraph(f"Plan attachment: {_xesc(_a['filename'])}", small), _img]))
                        story.append(Spacer(1, 4))
                    else:
                        story.append(Paragraph(f"Plan attachment {_review_unshown(_a)}: {_xesc(_a['filename'])}", small))
            story.append(Spacer(1, 12))


    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(letter),
                            leftMargin=0.5 * inch, rightMargin=0.5 * inch,
                            topMargin=0.5 * inch, bottomMargin=0.5 * inch,
                            title="Trade Log — Export for Review")
    doc.build(story)
    return buf.getvalue()


def _exit_before_entry(entry_date, exit_date) -> bool:
    """True when an exit date falls before the entry date it belongs to.

    A trade cannot close before it opens, and the pair drives days held,
    annualised return and where the P&L lands on the equity curve — reversed,
    it yields a negative holding period that quietly poisons all three. Either
    side missing is not an error: an open trade simply has no exit yet.
    """
    if entry_date is None or exit_date is None:
        return False
    ent = pd.to_datetime(entry_date, errors="coerce")
    ext = pd.to_datetime(exit_date, errors="coerce")
    if pd.isna(ent) or pd.isna(ext):
        return False
    return ext.normalize() < ent.normalize()


def _exit_before_entry_msg(entry_date, exit_date) -> str:
    return (f"Exit date ({fmt_date(exit_date, date_fmt)}) is before the entry date "
            f"({fmt_date(entry_date, date_fmt)}). Check the dates.")


def _alloc_max_risk_per_trade() -> float | None:
    """Max risk per trade from the saved Allocation Plan, or None if no plan is saved."""
    try:
        _tl = float(settings.get("alloc_total_loss", 0) or 0)
        _rs = int(float(settings.get("alloc_resets", 0) or 0))
        _ct = int(float(settings.get("alloc_conf_trades", 0) or 0))
    except (TypeError, ValueError):
        return None
    if _tl <= 0 or _rs <= 0 or _ct <= 0:
        return None
    return _tl / _rs / _ct


def _planned_risk_lines(risk: float | None, why_none: str = "") -> tuple[list, bool]:
    """Popup lines for a new trade's planned risk, and whether it breaks the plan.

    Every "$" is escaped on the way out: st.markdown reads a second bare $ on a
    line as the start of a LaTeX span.
    """
    if risk is None:
        return ([f"- **Planned risk:** — {why_none}"] if why_none else []), False
    _parts = [fmt_price(risk)]
    if acct_bal and acct_bal > 0:
        _parts.append(f"{risk / acct_bal * 100:.2f}% of account")
    _lines = [f"- **Planned risk:** {'  ·  '.join(_parts)}"]
    _max = _alloc_max_risk_per_trade()
    _over = False
    if _max:
        _over = risk > _max + 1e-9
        _verdict = f"⚠️ over by {fmt_price(risk - _max)}" if _over else "✅ within plan"
        _lines.append(
            f"- **Plan max per trade:** {fmt_price(_max)}  ·  {_verdict}"
            f" ({risk / _max * 100:.0f}% of limit)"
        )
    return [_ln.replace("$", r"\$") for _ln in _lines], _over


@st.dialog("✅  Trade Added")
def _trade_added_dialog(summary: dict):
    st.markdown(f"**{summary.get('title', 'Trade added to your log.')}**")
    for _ln in summary.get("lines", []):
        st.markdown(_ln)
    if summary.get("over_risk"):
        st.warning("This trade risks more than your Allocation Plan allows per trade. "
                   "Consider trimming the size or tightening the stop.", icon="⚠️")
    if st.button("OK", type="primary", width="stretch", key="_trade_added_ok"):
        st.rerun()


def _locked_dialog(title: str):
    """st.dialog that a stray click outside can't dismiss (Streamlit 1.48+).

    Older installs don't have ``dismissible``; they get a normal dialog."""
    try:
        return st.dialog(title, dismissible=False)
    except TypeError:
        return st.dialog(title)


_NEXT_TRADE_NOTE = (
    "**Working on another trade?** The list has moved on and your table "
    "selection has been cleared, so nothing is picked yet. After you click "
    "OK, select the next trade in the table (or in the tool's own list), "
    "check the **ticker and date**, and then save."
)


def _show_saved_summary(summary: dict, title: str):
    st.markdown(f"**{summary.get('title', title)}**")
    for _ln in summary.get("lines", []):
        st.markdown(_ln)
    st.info(_NEXT_TRADE_NOTE, icon="👉")
    if st.button("OK, I'll pick the next trade", type="primary", width="stretch",
                 key="_trade_saved_ok"):
        st.rerun()


@_locked_dialog("📤  Trade Closed")
def _trade_closed_dialog(summary: dict):
    """Closing confirmation — the mirror of _trade_added_dialog above.

    A close used to land as a toast that was gone before it was read, which is a
    thin acknowledgement for the action that finalises a trade's P&L. It can't be
    clicked away: students double-clicked Close and the second click, landing
    on the row that had moved up into its place, closed that trade as well.
    """
    _show_saved_summary(summary, "Trade closed.")


@_locked_dialog("💾  Saved")
def _trade_saved_dialog(summary: dict):
    """Confirmation for every other action-bar save (edit, lots, tags, ...)."""
    _show_saved_summary(summary, "Saved.")


def _confirm_saved(title: str, lines: list | None = None, closed: bool = False) -> None:
    """Queue the save confirmation for the next run and clear the table selection.

    The selection is held as row positions, so once a save re-sorts or shrinks
    the table the same positions point at different trades, and the tool below
    would quietly re-aim at the next one. Clearing it, plus a dialog that has to
    be acknowledged, means the next save is always on a trade picked on purpose.
    The caller still calls st.rerun().
    """
    st.session_state["_trade_closed" if closed else "_trade_saved"] = {
        "title": title, "lines": list(lines or []),
    }
    st.session_state["_reset_table_sel"] = True


def _close_export_dialog():
    """Forget the Export-for-Review dialog and any report built inside it.

    Dismissing an st.dialog with the ✕, ESC or a click outside is handled purely
    in the frontend, so without an on_dismiss hook `_show_export` would stay True
    and the top-level re-render below would pop the dialog straight back open on
    the next rerun — e.g. the moment the user hit REFRESH LIVE PRICES.
    """
    st.session_state["_show_export"] = False
    st.session_state.pop("_exp_pdf", None)
    st.session_state.pop("_exp_pdf_name", None)


@st.dialog("📄  Export for Review", on_dismiss=_close_export_dialog)
def _export_dialog(acct_bal: float):
    st.markdown(
        "Generate a PDF you can save or print — your **trade log** plus the **full "
        "statistics** (open and closed, with account-level totals) for a date range. "
        "Each trade's chart comes with its chart notes, any chart screenshots attached "
        "to it, and the trade plan linked to it."
    )
    _today = pd.Timestamp.today().date()
    st.session_state.setdefault("_exp_from", (pd.Timestamp.today() - pd.Timedelta(days=90)).date())
    st.session_state.setdefault("_exp_to", _today)
    c1, c2 = st.columns(2)
    start = c1.date_input("From", key="_exp_from")
    end   = c2.date_input("To",   key="_exp_to")
    net   = st.checkbox("Show P&L net of commission", value=True, key="_exp_net")

    if start > end:
        st.error("The ‘From’ date must be on or before the ‘To’ date.")
        return

    if st.button("📄  Build PDF report", type="primary", width="stretch", key="_exp_build"):
        with st.spinner("Building report (fetching live prices for open trades)…"):
            try:
                st.session_state["_exp_pdf"] = build_review_pdf(start, end, net, acct_bal)
                st.session_state["_exp_pdf_name"] = f"trade-review_{start}_{end}.pdf"
            except ImportError:
                st.session_state.pop("_exp_pdf", None)
                st.error("The PDF engine (reportlab) isn't installed yet. Update the app, "
                         "or run `pip install reportlab`, then try again.")
            except Exception as _e:
                st.session_state.pop("_exp_pdf", None)
                st.error(f"Could not build the report: {_e}")

    if st.session_state.get("_exp_pdf"):
        st.success("Report ready.")
        st.download_button("⬇  Download PDF", data=st.session_state["_exp_pdf"],
                           file_name=st.session_state.get("_exp_pdf_name", "trade-review.pdf"),
                           mime="application/pdf", width="stretch", key="_exp_dl")

    if st.button("Close", width="stretch", key="_exp_close"):
        _close_export_dialog()
        st.rerun()


# ── Cloud Sync UI helpers ─────────────────────────────────────────────────────

def _cloud_reload_after_pull():
    """Every cached frame holds rows from the database that was replaced."""
    st.cache_data.clear()
    for _k in ("_v_trades", "_v_settings", "_v_tags", "_v_accounts", "_v_equity", "_v_plans"):
        st.session_state[_k] = st.session_state.get(_k, 0) + 1


def _cloud_when(iso) -> str:
    if not iso:
        return "never"
    try:
        t = pd.Timestamp(iso)
        if t.tzinfo is not None:            # Drive reports UTC
            t = t.tz_convert(None) + (pd.Timestamp.now() - pd.Timestamp.utcnow().tz_localize(None))
        mins = int((pd.Timestamp.now() - t).total_seconds() // 60)
    except Exception:
        return str(iso)
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins} min ago"
    if mins < 60 * 24:
        return f"{mins // 60} h ago"
    return t.strftime("%Y-%m-%d %H:%M")


def _cloud_choice_ui(key: str, reason: str):
    """Both copies changed (or this is the first sync): show them side by
    side and let the user pick. The copy that loses is kept as a backup."""
    backend = _cloud.backend_from_state()
    if backend is None:
        return
    st.markdown(reason)
    try:
        _rs = _cloud.remote_summary(backend)
    except Exception as _e:
        st.error(f"Couldn't read the cloud copy: {_e}")
        return
    from db import DB_PATH as _dbp
    _ls = _cloud.db_summary(_dbp)
    st.markdown(
        "| | 💻 This computer | ☁️ Cloud |\n|---|---|---|\n"
        f"| Trades | {_ls['trades']} | {_rs['trades']} |\n"
        f"| Latest trade date | {fmt_date(_ls['last'])} | {fmt_date(_rs['last'])} |\n"
        f"| Cloud copy saved | | {_cloud_when(_rs.get('modified'))} |"
    )
    _c1, _c2 = st.columns(2)
    if _c1.button("☁️  Use the cloud log", key=f"{key}_pull", width="stretch",
                  help="Replace this computer's log with the cloud copy. This computer's "
                       "current log is saved to the backups folder first."):
        try:
            _cloud.pull(backend, _replace_main_db)
        except Exception as _e:
            st.error(f"Couldn't load the cloud log — nothing was changed. ({_e})")
        else:
            _cloud_reload_after_pull()
            st.session_state["_cloud_msg"] = ("Loaded the cloud log. This computer's previous "
                                              "log is in the backups folder.")
            st.rerun()
    if _c2.button("💻  Keep this computer's log", key=f"{key}_push", width="stretch",
                  help="Upload this computer's log over the cloud copy. The cloud copy is "
                       "downloaded to the backups folder first."):
        try:
            _cloud.push(backend, force=True)
        except Exception as _e:
            st.error(f"Couldn't upload — nothing was changed. ({_e})")
        else:
            st.session_state["_cloud_msg"] = ("Uploaded this computer's log. The previous cloud "
                                              "copy is in the backups folder.")
            st.rerun()


def _render_cloud_banners():
    if not _cloud_on():
        return
    _msg = st.session_state.pop("_cloud_msg", None)
    if _msg:
        st.success(f"☁️  {_msg}")
    _cs = _cloud.load_state()
    if not _cs.get("mode"):
        return
    _lk = (_cloud_boot or {}).get("lock")
    _pend = _cs.get("pending")
    if _pend in ("conflict", "choose"):
        with st.container(border=True):
            _cloud_choice_ui(
                "cloud_banner",
                "#### ☁️ Which log do you want to keep?\n"
                + ("This computer's log and the cloud copy **both changed** since they were last "
                   "in sync — probably edited on two computers. Pick the one to keep; the other "
                   "is saved as a backup, never deleted."
                   if _pend == "conflict" else
                   "This computer already has trades, and so does the cloud. Pick which log to "
                   "use from now on; the other is saved as a backup."),
            )
    elif _pend == "remote_newer":
        with st.container(border=True):
            st.markdown(
                "#### ☁️ There's a newer log in the cloud\n"
                "It was saved from another computer after this one last synced."
                + (f" **{_lk['machine']}** still has Trade Log open — close it there first, "
                   "or its next save will clash with this one." if _lk else "")
            )
            if st.button("☁️  Load the newer log", key="cloud_load_newer", type="primary"):
                try:
                    _cloud.pull(_cloud.backend_from_state(), _replace_main_db)
                except Exception as _e:
                    st.error(f"Couldn't load it — nothing was changed. ({_e})")
                else:
                    _cloud_reload_after_pull()
                    st.session_state["_cloud_msg"] = "Loaded the newer log from the cloud."
                    st.rerun()
    if _lk and not st.session_state.get("_cloud_lock_ack"):
        _lc1, _lc2 = st.columns([6, 1])
        _lc1.warning(
            f"☁️  Trade Log is also open on **{_lk['machine']}** (active "
            f"{_lk['minutes_ago']} min ago). Edit on one computer at a time, and let the "
            "other finish syncing first, or you'll be asked which copy to keep."
        )
        if _lc2.button("OK", key="cloud_lock_ok"):
            st.session_state["_cloud_lock_ack"] = True
            st.rerun()


# ── App startup ────────────────────────────────────────────────────────────────

st.set_page_config(page_title="Trade Log", layout="wide")

# Cloud Sync: once per process, before anything reads the database — a newer
# copy from another computer is pulled in here, while no page holds old rows.
_cloud_boot = {}
if _cloud_on():
    try:
        _cloud_boot = _cloud.startup(_replace_main_db)
    except Exception as _e:
        _cloud_boot = {"action": "error", "message": str(_e)}
    if _cloud_boot.get("action") == "pulled" and not st.session_state.get("_cloud_boot_seen"):
        st.cache_data.clear()
        st.toast("☁️  Loaded the latest log from the cloud.", icon="✅")
    st.session_state["_cloud_boot_seen"] = True

# Run schema init + migrations only once per browser session (not on every rerun)
if not st.session_state.get("_db_ready"):
    init_db()
    seed_default_settings()
    # Don't show the setup tour to users who already have trades (existing installs)
    if get_setting("onboarding_done", "0") != "1":
        with get_connection() as _c0:
            _existing_trades = _c0.execute("SELECT COUNT(*) AS n FROM trades").fetchone()["n"]
        if _existing_trades > 0:
            set_setting("onboarding_done", "1")
    # Once per log: realign opening lots that an earlier Edit left behind
    # (Position view and its detail panel then disagreed on size and cost).
    if get_setting("opening_lots_repaired", "0") != "1":
        try:
            repair_opening_lots()
            set_setting("opening_lots_repaired", "1")
        except Exception:
            pass
    st.session_state["_db_ready"] = True

# Initialise version counters used to bust @st.cache_data caches on mutations
for _ck in ("_v_trades", "_v_settings", "_v_tags", "_v_accounts", "_v_equity", "_v_plans"):
    st.session_state.setdefault(_ck, 0)

# Live prices are fetched only on explicit button click — no auto-load

settings   = _cached_get_settings(st.session_state["_v_settings"])
today_ts   = pd.Timestamp.today().normalize()
date_fmt   = resolve_date_format(settings)

# ── Active theme + chart color shorthands ─────────────────────────────────────
_theme_key    = settings.get("app_theme", "ocean_dark")
_TH           = THEMES.get(_theme_key, THEMES["ocean_dark"])

# Compact (high-density) layout. Purely presentational: CSS overrides below plus
# a tighter default row height for the data tables.
_compact      = settings.get("compact_mode", "0") == "1"
COMPACT_ROW_HEIGHT = 26          # px; Streamlit's default table row is 35

# Light/dark family of each theme. The data tables (Streamlit canvas grids) are
# fixed to the light/dark base chosen at launch by launch.py, so crossing this
# line at runtime requires a relaunch — see the Settings → Theme handler.
_THEME_FAMILY = {
    "ocean_dark": "dark", "midnight": "dark", "forest": "dark",
    "light": "light", "warm_sand": "light",
}
_CHT_BG       = _TH["chart_bg"]
_CHT_GRID     = _TH["chart_grid"]
_CHT_FONT     = _TH["chart_font"]
_CHT_LEG      = _TH["chart_legend"]
_CHT_LEG_FONT = _TH["chart_legend_font"]
app_mode   = settings.get("app_mode", "demo")   # "demo" | "live"
is_demo    = app_mode != "live"
# Saved setting in both modes; a broker pull (manual or auto-sync below) overwrites it.
acct_bal = float(settings.get("account_balance", 0) or 0)

# Push IB config to session_state so get_live_data() can read it without DB calls
if "_ib_cfg" not in st.session_state:
    st.session_state["_ib_cfg"] = {
        "host":     settings.get("ib_host",            "127.0.0.1"),
        "port":     int(settings.get("ib_port",         "7497") or 7497),
        "cid":      int(settings.get("ib_client_id",    "1")    or 1),
        "use_live": settings.get("ib_use_live_prices",  "0") == "1",
    }

# Auto-connect to IB once per browser session if enabled (skipped in demo mode)
if (not is_demo
        and settings.get("broker", "ib") == "ib"
        and settings.get("ib_auto_connect", "0") == "1"
        and _ib_mod.is_available()
        and not st.session_state.get("_ib_auto_connect_done")):
    _ib_cfg_ac = st.session_state["_ib_cfg"]
    try:
        _ac_ok, _ac_msg = _ib_mod.test_connection(
            _ib_cfg_ac["host"], _ib_cfg_ac["port"], _ib_cfg_ac["cid"]
        )
        st.session_state["_ib_connected"]    = _ac_ok
        st.session_state["_ib_connect_msg"]  = _ac_msg
    except Exception as _e:
        st.session_state["_ib_connected"]   = False
        st.session_state["_ib_connect_msg"] = str(_e)
    st.session_state["_ib_auto_connect_done"] = True

# Auto-sync account balance from IB once per browser session (skipped in demo mode)
if (not is_demo
        and settings.get("ib_auto_sync_balance") == "1"
        and _ib_mod.is_available()
        and not st.session_state.get("_ib_auto_synced")):
    try:
        _ib_cfg_ss = st.session_state["_ib_cfg"]
        with _ib_mod.IBClient(_ib_cfg_ss["host"], _ib_cfg_ss["port"], _ib_cfg_ss["cid"]) as _ib_auto:
            _auto_acct = _ib_auto.get_account_summary()
        if _auto_acct.get("net_liquidation"):
            acct_bal = _auto_acct["net_liquidation"]
            st.session_state["_live_balance_set"] = True
        st.session_state["_ib_auto_synced"] = True
    except Exception as _as_e:
        applog("WARNING", "IB", f"Auto-sync of account balance failed: {_as_e}")
        st.session_state["_ib_auto_synced"] = True  # don't retry on error

# Auto-sync stop losses from working TWS stop orders once per browser session
if (not is_demo
        and settings.get("broker", "ib") == "ib"
        and settings.get("ib_auto_sync_stops") == "1"
        and _ib_mod.is_available()
        and not st.session_state.get("_ib_stops_synced")):
    st.session_state["_ib_stops_synced"] = True  # once per session, even on error
    try:
        _ib_cfg_st = st.session_state["_ib_cfg"]
        sync_ib_stops(_ib_cfg_st["host"], _ib_cfg_st["port"], _ib_cfg_st["cid"])
    except Exception as _ss_e:
        applog("WARNING", "IB", f"Auto-sync of stop losses failed: {_ss_e}")


# ── Global CSS / JS ────────────────────────────────────────────────────────────

st.markdown("""
<style>
/* ── Hide Streamlit noise ───────────────────────────── */
[data-testid="InputInstructions"] { display: none !important; }

/* ── Base surfaces ──────────────────────────────────── */
[data-testid="stAppViewContainer"]  { background: #131929; }
[data-testid="stSidebar"]           { background: #1a2236 !important; border-right: 1px solid #252f45; }
[data-testid="stSidebarContent"]    { padding-top: 1rem; }
section[data-testid="stMain"]       { background: #131929; }

/* ── Sidebar title ──────────────────────────────────── */
[data-testid="stSidebar"] h1 {
    color: #4e8ef7;
    font-size: 1.4rem;
    letter-spacing: 0.04em;
    border-bottom: 1px solid #2e3a50;
    padding-bottom: 0.5rem;
    margin-bottom: 0.75rem;
}

/* ── Sidebar nav buttons ────────────────────────────── */
[data-testid="stSidebar"] .stButton button {
    background: transparent;
    border: none;
    color: #8fa4c8;
    text-align: left;
    font-size: 0.9rem;
    padding: 0.4rem 0.75rem;
    border-radius: 6px;
    transition: background 0.15s, color 0.15s;
}
[data-testid="stSidebar"] .stButton button:hover {
    background: #1f2d46;
    color: #c8cfe0;
}
[data-testid="stSidebar"] .stButton button[kind="primary"] {
    background: #1e3566;
    color: #ffffff;
    font-weight: 600;
}

/* ── Expanders ──────────────────────────────────────── */
[data-testid="stExpander"] {
    background: #1a2236;
    border: 1px solid #252f45;
    border-radius: 8px;
    margin-bottom: 0.75rem;
}
[data-testid="stExpander"] summary {
    color: #a8b9d8;
    font-weight: 600;
}

/* ── Metric cards ───────────────────────────────────── */
[data-testid="stMetric"] {
    background: #1e2a40;
    border: 1px solid #263045;
    border-radius: 8px;
    padding: 0.65rem 0.9rem;
}
[data-testid="stMetric"] label  { color: #7a90b0 !important; font-size: 0.78rem; }
[data-testid="stMetricValue"]   { color: #e0e8f5 !important; }

/* ── Section heading accents ────────────────────────── */
h4, h5 { color: #c8cfe0; }

/* ── Dividers ───────────────────────────────────────── */
hr { border-color: #252f45 !important; }

/* ── Forms / inputs ─────────────────────────────────── */
[data-testid="stForm"] {
    background: #1a2236;
    border: 1px solid #252f45;
    border-radius: 8px;
    padding: 1rem;
}
input, textarea, select,
[data-baseweb="input"] > div,
[data-baseweb="textarea"] > div {
    background: #131929 !important;
    border-color: #2e3a50 !important;
    color: #c8cfe0 !important;
}

/* ── Dataframe ──────────────────────────────────────── */
[data-testid="stDataFrame"] { border: 1px solid #252f45; border-radius: 6px; }

/* ── Popover ────────────────────────────────────────── */
[data-testid="stPopover"] > div {
    background: #1a2236;
    border: 1px solid #252f45;
}

/* ── Tabs (if any) ──────────────────────────────────── */
[data-testid="stTabs"] button {
    color: #8fa4c8;
}
[data-testid="stTabs"] button[aria-selected="true"] {
    color: #4e8ef7;
    border-bottom-color: #4e8ef7;
}

/* ── Alerts / banners ───────────────────────────────── */
[data-testid="stAlert"] { border-radius: 6px; }

/* ── Mode badge ─────────────────────────────────────── */
.mode-badge-live {
    display: inline-block;
    background: #1e6f3a;
    color: #7fffb0;
    font-weight: 800;
    font-size: 0.85rem;
    letter-spacing: 0.12em;
    padding: 0.3rem 0.9rem;
    border-radius: 20px;
    margin: 0.4rem 0 0.6rem 0;
    width: 100%;
    text-align: center;
    border: 2px solid #27ae60;
}
.mode-badge-demo {
    display: inline-block;
    background: #1e6f3a;
    color: #7fffb0;
    font-weight: 800;
    font-size: 0.85rem;
    letter-spacing: 0.12em;
    padding: 0.3rem 0.9rem;
    border-radius: 20px;
    margin: 0.4rem 0 0.6rem 0;
    width: 100%;
    text-align: center;
    border: 2px solid #27ae60;
}

/* ── Primary action buttons ─────────────────────────── */
button[kind="primary"] {
    color: #0a2558 !important;
    font-weight: 700 !important;
}

/* ── Fetch live button ───────────────────────────────── */
.stButton.fetch-live > button {
    background: #2c3e6a !important;
    border: 1px solid #3a5a9a !important;
    font-weight: 700 !important;
}

/* ── Dropdowns / Selectboxes — neutral gray ─────────── */
[data-baseweb="select"] > div:first-child {
    background-color: #252a36 !important;
    border-color: #424857 !important;
    border-radius: 6px !important;
}
/* Flatten all inner containers to match the outer background */
[data-baseweb="select"] > div:first-child > div,
[data-baseweb="select"] > div:first-child > div > div,
[data-baseweb="select"] > div:first-child > div > div > div,
[data-baseweb="select"] input,
[data-baseweb="input"],
[data-baseweb="base-input"] {
    background-color: #252a36 !important;
    background: #252a36 !important;
}
[data-baseweb="select"] span,
[data-baseweb="select"] [class*="singleValue"],
[data-baseweb="select"] [class*="placeholder"] {
    color: #c8cfe0 !important;
}
[data-baseweb="select"] svg { fill: #7a8598 !important; }
[data-baseweb="menu"] {
    background-color: #1e222d !important;
    border: 1px solid #424857 !important;
    border-radius: 6px !important;
}
[data-baseweb="option"] {
    background-color: transparent !important;
    color: #c8cfe0 !important;
}
[data-baseweb="option"]:hover,
[data-baseweb="option"][aria-selected="true"] {
    background-color: #30363f !important;
    color: #ffffff !important;
}
[data-baseweb="tag"] {
    background-color: #363c48 !important;
    color: #c8cfe0 !important;
}
[data-baseweb="tag"] svg { fill: #7a8598 !important; }

/* ── Remove status/separator lines inside dropdowns ─── */
/* Hides the thin divider bar between the value area and the chevron arrow */
[data-baseweb="select"] > div:first-child > div:last-child {
    border-left: none !important;
}
/* Hide any hr or empty span used as a visual separator.
   The :empty guard is essential — without it this rule also matched the
   multiselect chip's delete (×) wrapper (an aria-hidden span that *contains*
   an svg), hiding it and making individual tags impossible to remove. The
   real separator is an empty span, so :empty hides it while sparing the × . */
[data-baseweb="select"] hr,
[data-baseweb="select"] > div span[aria-hidden="true"]:not([class*="icon"]):empty {
    display: none !important;
}
/* Remove the bottom status/focus bar that appears on some Streamlit builds */
[data-baseweb="form-control"] > div:last-child:not([class]):empty,
[data-testid="stSelectbox"] > div > div:last-child > div:empty {
    display: none !important;
}
/* Suppress any block-level status indicator inside selectbox wrappers */
[data-testid="stSelectbox"] [data-baseweb="select"] ~ *:empty,
[data-testid="stMultiSelect"] [data-baseweb="select"] ~ *:empty {
    display: none !important;
}
</style>
""", unsafe_allow_html=True)

# ── Theme override CSS (applied on top of the base dark styles above) ──────────
def _build_theme_css(t: dict) -> str:
    return f"""
<style>
[data-testid="stAppViewContainer"]  {{ background: {t['bg_main']} !important; }}
section[data-testid="stMain"]       {{ background: {t['bg_main']} !important; }}
[data-testid="stSidebar"]           {{ background: {t['bg_sidebar']} !important; border-right-color: {t['border']} !important; }}

[data-testid="stSidebar"] h1 {{ color: {t['accent']} !important; border-bottom-color: {t['border']} !important; }}
[data-testid="stSidebar"] .stButton button {{ color: {t['text_secondary']} !important; background: transparent !important; }}
[data-testid="stSidebar"] .stButton button:hover {{ background: {t['nav_hover_bg']} !important; color: {t['nav_hover_text']} !important; }}
[data-testid="stSidebar"] .stButton button[kind="primary"] {{ background: {t['nav_active_bg']} !important; color: {t['nav_active_text']} !important; }}

[data-testid="stExpander"] {{ background: {t['bg_expander']} !important; border-color: {t['border']} !important; }}
[data-testid="stExpander"] summary {{ color: {t['text_secondary']} !important; background: {t['bg_expander']} !important; }}
[data-testid="stExpander"] summary svg {{ fill: {t['text_secondary']} !important; }}

[data-testid="stMetric"] {{ background: {t['bg_card']} !important; border-color: {t['border']} !important; }}
[data-testid="stMetric"] label {{ color: {t['text_dim']} !important; }}
[data-testid="stMetricValue"] {{ color: {t['text_metric']} !important; }}

h1, h2, h3, h4, h5, h6 {{ color: {t['text_heading']} !important; }}
hr {{ border-color: {t['hr']} !important; }}
.stMarkdown p, p {{ color: {t['text_primary']}; }}
[data-testid="stCaptionContainer"] p {{ color: {t['text_dim']} !important; }}
[data-testid="stWidgetLabel"] p {{ color: {t['text_secondary']} !important; }}
[data-testid="stRadio"] label p,
[data-testid="stCheckbox"] label p {{ color: {t['text_primary']} !important; }}

[data-testid="stForm"] {{ background: {t['bg_form']} !important; border-color: {t['border']} !important; }}
input, textarea, select,
[data-baseweb="input"] > div,
[data-baseweb="textarea"] > div {{
    background: {t['bg_input']} !important;
    border-color: {t['border_input']} !important;
    color: {t['text_primary']} !important;
}}

[data-baseweb="select"] > div:first-child {{
    background-color: {t['bg_select']} !important;
    border-color: {t['border_input']} !important;
}}
[data-baseweb="select"] > div:first-child > div,
[data-baseweb="select"] > div:first-child > div > div,
[data-baseweb="select"] > div:first-child > div > div > div,
[data-baseweb="select"] input,
[data-baseweb="input"],
[data-baseweb="base-input"] {{
    background-color: {t['bg_select']} !important;
    background: {t['bg_select']} !important;
}}
[data-baseweb="select"] span,
[data-baseweb="select"] [class*="singleValue"],
[data-baseweb="select"] [class*="placeholder"] {{ color: {t['text_primary']} !important; }}
[data-baseweb="menu"] {{
    background-color: {t['bg_menu']} !important;
    border-color: {t['border_input']} !important;
}}
[data-baseweb="option"] {{ color: {t['text_primary']} !important; background: transparent !important; }}
[data-baseweb="option"]:hover,
[data-baseweb="option"][aria-selected="true"] {{
    background-color: {t['option_hover']} !important;
    color: {t['text_primary']} !important;
}}
[data-baseweb="tag"] {{ background-color: {t['tag_bg']} !important; color: {t['text_primary']} !important; }}

[data-testid="stDataFrame"] {{ border-color: {t['border']} !important; }}
[data-testid="stTabs"] button {{ color: {t['text_secondary']} !important; }}
[data-testid="stTabs"] button[aria-selected="true"] {{ color: {t['accent']} !important; border-bottom-color: {t['accent']} !important; }}

[data-testid="stPopover"] > div {{ background: {t['bg_expander']} !important; border-color: {t['border']} !important; }}

/* Main-area buttons (Reset, the Columns popover trigger, etc.) — keep them on-theme
   instead of falling back to Streamlit's fixed dark base. */
/* Number-input +/- steppers — were falling back to Streamlit's dark base */
[data-testid="stNumberInputStepUp"], [data-testid="stNumberInputStepDown"] {{
    background: {t['bg_select']} !important;
    color: {t['text_secondary']} !important;
    border-color: {t['border_input']} !important;
}}
[data-testid="stNumberInputStepUp"]:hover, [data-testid="stNumberInputStepDown"]:hover {{
    background: {t['option_hover']} !important;
    color: {t['text_primary']} !important;
}}

/* File-uploader dropzone */
[data-testid="stFileUploaderDropzone"] {{
    background: {t['bg_select']} !important;
    border-color: {t['border_input']} !important;
}}
[data-testid="stFileUploaderDropzoneInstructions"],
[data-testid="stFileUploaderDropzoneInstructions"] * {{ color: {t['text_secondary']} !important; }}

section[data-testid="stMain"] button[kind="secondary"],
section[data-testid="stMain"] button[kind="secondaryFormSubmit"] {{
    background: {t['bg_select']} !important;
    color: {t['text_primary']} !important;
    border-color: {t['border_input']} !important;
}}
section[data-testid="stMain"] button[kind="secondary"]:hover,
section[data-testid="stMain"] button[kind="secondaryFormSubmit"]:hover {{
    background: {t['option_hover']} !important;
    color: {t['text_primary']} !important;
    border-color: {t['accent']} !important;
}}
</style>
"""

if _theme_key != "ocean_dark":
    st.markdown(_build_theme_css(_TH), unsafe_allow_html=True)


# ── Compact mode CSS ──────────────────────────────────────────────────────────
# Streamlit's defaults are built for prose-width pages: 6rem of padding above the
# first element, 1rem of gap between every block, 36px metric values, 40px
# controls. On a dense trade log that reads as dead space. This block rescales
# the whole page (`html { font-size }` — Streamlit sizes almost everything in
# rem, so one lever shrinks fonts, padding and gaps together) and then flattens
# the vertical rhythm explicitly, which is where the real savings are.
#
# Injected after the theme CSS so it wins on equal specificity. Colors are never
# touched here — compact mode composes with every theme.
COMPACT_CSS = """
<style>
/* ── Global scale ───────────────────────────────────────── */
html { font-size: 13.5px !important; }

/* ── Top chrome: 60px fixed header + 6rem container padding ─ */
header[data-testid="stHeader"] { height: 2.1rem !important; min-height: 2.1rem !important; }
[data-testid="stToolbar"] { height: 2.1rem !important; min-height: 2.1rem !important;
                            top: 0 !important; right: 0.3rem !important; }
[data-testid="stMainBlockContainer"] {
    padding-top: 2.4rem !important;
    padding-bottom: 2rem !important;
    padding-left: 1.6rem !important;
    padding-right: 1.6rem !important;
}

/* ── Vertical rhythm — the single biggest source of dead space ─ */
[data-testid="stVerticalBlock"]   { gap: 0.3rem !important; }
[data-testid="stHorizontalBlock"] { gap: 0.45rem !important; }
[data-testid="stLayoutWrapper"]   { gap: 0.3rem !important; }
hr { margin: 0.4rem 0 !important; }

/* Streamlit pulls these containers up by exactly -1rem: on a heading that
   swallows the parent block's 1rem flex gap so the heading hugs its content,
   and on markdown it swallows the last paragraph's 1rem bottom margin. Both of
   those 1rem values are retuned above, so the compensation has to shrink by the
   same amount — left at -1rem it over-pulls and the text lands on top of
   whatever follows it. Matched to the gap / margin each one cancels.

   Selected structurally: the -1rem lives on a hashed emotion class that changes
   between Streamlit builds, and the markdown containers inside buttons, widget
   labels and tooltips must NOT be pulled up. These four selectors match the
   negative-margin elements exactly — no more, no less. */
[data-testid="stHeading"] [data-testid="stMarkdownContainer"] { margin-bottom: -0.3rem !important; }
[data-testid="stMarkdown"] > div > [data-testid="stMarkdownContainer"] { margin-bottom: -0.25rem !important; }
[data-testid="stMarkdown"] > div > [data-testid="stCaptionContainer"] { margin-bottom: -0.1rem !important; }
/* Alert bodies get the same -1rem, but their paragraph margin is zeroed below,
   so there is nothing left to cancel. */
[data-testid="stAlertContainer"] [data-testid="stMarkdownContainer"] { margin-bottom: 0 !important; }

/* ── Headings ───────────────────────────────────────────── */
section[data-testid="stMain"] h1 { font-size: 1.6rem !important;  padding: 0.15rem 0 0.3rem !important; }
h2 { font-size: 1.35rem !important; padding: 0.15rem 0 0.3rem !important; }
h3 { font-size: 1.15rem !important; padding: 0.1rem 0 0.25rem !important; }
h4 { font-size: 1.05rem !important; padding: 0.1rem 0 0.2rem !important; }
h5, h6 { font-size: 0.95rem !important; padding: 0.1rem 0 0.2rem !important; }

/* ── Text ───────────────────────────────────────────────── */
.stMarkdown p { margin-bottom: 0.25rem !important; line-height: 1.35 !important; }
[data-testid="stCaptionContainer"] p { margin-bottom: 0.1rem !important; line-height: 1.3 !important; }

/* ── Metric cards ───────────────────────────────────────── */
[data-testid="stMetric"] { padding: 0.3rem 0.55rem !important; border-radius: 6px !important; }
[data-testid="stMetricValue"] { font-size: 1.35rem !important; line-height: 1.2 !important;
                                padding-bottom: 0 !important; }
[data-testid="stMetricLabel"] { min-height: 0 !important; }
[data-testid="stMetricLabel"] p { font-size: 0.72rem !important; line-height: 1.2 !important; }
[data-testid="stMetricDelta"] { font-size: 0.72rem !important; padding: 0 !important; }
[data-testid="stMetricDelta"] svg { height: 0.8rem !important; width: 0.8rem !important; }

/* ── Widget labels + controls ───────────────────────────── */
[data-testid="stWidgetLabel"] { min-height: 0 !important; margin-bottom: 0 !important; }
[data-testid="stWidgetLabel"] p { font-size: 0.8rem !important; line-height: 1.25 !important; }
input, textarea { padding-top: 0.15rem !important; padding-bottom: 0.15rem !important;
                  font-size: 0.85rem !important; }
[data-baseweb="input"], [data-baseweb="base-input"] { min-height: 0 !important; }
[data-testid="stNumberInputContainer"],
[data-testid="stTextInputRootElement"],
[data-testid="stDateInputField"] { min-height: 1.9rem !important; height: 1.9rem !important; }
[data-baseweb="select"] > div:first-child { min-height: 1.9rem !important; font-size: 0.85rem !important; }
[data-testid="stTextArea"] textarea { min-height: 3.5rem !important; }
[data-testid="stCheckbox"] label, [data-testid="stRadio"] label { font-size: 0.85rem !important; }
[data-testid="stTooltipIcon"] svg { height: 0.85rem !important; width: 0.85rem !important; }

/* Buttons keep `height: auto` so two-line labels never clip. */
section[data-testid="stMain"] .stButton button,
section[data-testid="stMain"] [data-testid="stFormSubmitButton"] button,
section[data-testid="stMain"] [data-testid="stDownloadButton"] button,
section[data-testid="stMain"] [data-testid="stPopoverButton"] {
    min-height: 1.9rem !important; height: auto !important;
    padding: 0.2rem 0.6rem !important; font-size: 0.83rem !important;
}

/* ── Containers ─────────────────────────────────────────── */
[data-testid="stExpander"] { margin-bottom: 0.3rem !important; border-radius: 6px !important; }
[data-testid="stExpander"] summary { min-height: 0 !important; padding: 0.25rem 0.6rem !important;
                                     font-size: 0.88rem !important; }
[data-testid="stExpanderDetails"] { padding-top: 0.3rem !important; padding-bottom: 0.3rem !important; }
[data-testid="stForm"] { padding: 0.5rem 0.6rem !important; border-radius: 6px !important; }
[data-testid="stAlertContainer"] { padding: 0.35rem 0.6rem !important; }
[data-testid="stAlert"] p { margin-bottom: 0 !important; font-size: 0.85rem !important; }
[data-testid="stTabs"] button { padding: 0.25rem 0.6rem !important; font-size: 0.88rem !important; }
[data-testid="stFileUploaderDropzone"] { padding: 0.4rem 0.6rem !important; }

/* ── Sidebar ────────────────────────────────────────────── */
[data-testid="stSidebarContent"] { padding-top: 0.4rem !important; }
/* The header row only holds the collapse arrow, but reserves 51px by default. */
[data-testid="stSidebarHeader"] { height: auto !important; min-height: 0 !important;
                                  padding-top: 0.1rem !important; padding-bottom: 0.1rem !important;
                                  margin-bottom: 0.1rem !important; }
[data-testid="stSidebarUserContent"] { padding-top: 0.3rem !important; padding-bottom: 0.5rem !important; }
[data-testid="stSidebar"] h1 { font-size: 1.05rem !important; padding-bottom: 0.25rem !important;
                               margin-bottom: 0.35rem !important; }
[data-testid="stSidebar"] .stButton button { padding: 0.2rem 0.5rem !important; min-height: 0 !important;
                                             height: auto !important; font-size: 0.8rem !important; }
[data-testid="stSidebar"] hr { margin: 0.3rem 0 !important; }
.mode-badge-live, .mode-badge-demo { font-size: 0.7rem !important; padding: 0.12rem 0.5rem !important;
                                     margin: 0.15rem 0 0.3rem !important; }

/* The oversized hero buttons style themselves inline further down the page.
   The leading `body` outranks those rules instead of relying on source order.
   The update pair belongs here too — left out, they fell to the generic 0.8rem
   sidebar size and ended up *smaller* than the buttons they sit next to. */
body [data-testid="stSidebar"] .st-key-sb_export_review button,
body [data-testid="stSidebar"] .st-key-sb_fetch_live button,
body [data-testid="stSidebar"] .st-key-sb_do_update button,
body [data-testid="stSidebar"] .st-key-sb_upd_restart button {
    font-size: 0.95rem !important; padding: 0.45rem 0 !important; border-radius: 8px !important;
}
</style>
"""

if _compact:
    st.markdown(COMPACT_CSS, unsafe_allow_html=True)


# The data tables are canvas-rendered, so CSS can't reach their rows —
# st.dataframe/st.data_editor take an explicit row_height instead. Patching the
# two functions here keeps the ~30 call sites throughout the app untouched.
#
# This runs on every rerun, not just the compact ones: Streamlit executes the
# module top-to-bottom each interaction while `st` itself persists for the life
# of the process. So the originals are stashed on the module the first time
# through and every rerun re-wraps *those* — otherwise each rerun would wrap the
# previous wrapper, and turning compact back off would leave the tables patched
# until the app restarted.
def _install_table_defaults():
    for _name in ("dataframe", "data_editor"):
        _orig = getattr(st, f"_tl_orig_{_name}", None)
        if _orig is None:
            _orig = getattr(st, _name)
            setattr(st, f"_tl_orig_{_name}", _orig)

        if not _compact:
            setattr(st, _name, _orig)
            continue

        def _compact_table(*a, _orig=_orig, **kw):
            kw.setdefault("row_height", COMPACT_ROW_HEIGHT)
            return _orig(*a, **kw)

        setattr(st, _name, _compact_table)


_install_table_defaults()

st.iframe("""
<script>
(function() {
    var doc = window.parent.document;

    // Ctrl+Enter form submission
    doc.addEventListener('keydown', function(e) {
        if (e.key === 'Enter' && !e.ctrlKey) {
            var active = doc.activeElement;
            if (active && active.tagName !== 'TEXTAREA') {
                var btn = doc.querySelector(
                    'button[kind="primaryFormSubmit"], button[kind="secondaryFormSubmit"]'
                );
                if (btn) e.preventDefault();
            }
        }
        if (e.ctrlKey && e.key === 'Enter') {
            e.preventDefault();
            // An open dialog (➕ New Trade) owns the keystroke — otherwise the
            // first visible form on the page behind it would be submitted.
            var scope = doc.querySelector('[role="dialog"]') || doc;
            var btns = scope.querySelectorAll(
                'button[kind="primaryFormSubmit"], button[kind="secondaryFormSubmit"]'
            );
            for (var i = 0; i < btns.length; i++) {
                var r = btns[i].getBoundingClientRect();
                if (r.width > 0 && r.height > 0) { btns[i].click(); break; }
            }
        }
    }, true);

    // Green labels for required fields (labels whose text ends with " *")
    function applyRequiredLabelStyle() {
        doc.querySelectorAll('label, [data-testid="stWidgetLabel"] p').forEach(function(el) {
            if (el.dataset && el.dataset.reqStyled) return;
            var txt = el.textContent || '';
            if (txt.indexOf('*') !== -1) {
                el.style.color = '#7fffb0';
                el.style.fontWeight = '600';
                if (el.dataset) el.dataset.reqStyled = '1';
            }
        });
    }
    applyRequiredLabelStyle();
    new MutationObserver(applyRequiredLabelStyle).observe(doc.body, { childList: true, subtree: true });
})();
</script>
""", height=1)  # st.iframe (was components.html, deprecated); min height 1, JS-only injector


# ── Sidebar navigation ────────────────────────────────────────────────────────

_PAGES = ["📋  Journal", "📝  Plan", "📊  Performance", "🔗  Data", "⚙️  Settings"]
P_JOURNAL, P_PLAN, P_PERF, P_DATA, P_SETTINGS = _PAGES

# Sections within a page, shown as a segmented bar under the page. Only the
# chosen section's code runs — unlike st.tabs, which would execute every tab
# (and fetch every tab's market data) on each rerun.
S_PLAN,    S_CALC,     S_ALLOC                    = "📝 Trading Plan", "🧮 Calculators", "🗂️ Allocation Plan"
S_SUMMARY, S_EQUITY,   S_BREAKDOWN, S_BENCH       = "📊 Summary", "📈 Equity Curve", "🧩 Breakdown", "🏁 Benchmarks"
S_BROKERS, S_IMPORT,   S_BALANCES,  S_HEALTH      = "🔌 Brokers", "📥 File Import", "💰 Balances", "🩺 Data Health"
S_DISPLAY, S_TRADING,  S_TAGS, S_ALERTS, S_SYNC, S_LOG, S_HELP = (
    "🎨 Display", "💼 Trading", "🏷️ Tags", "🔔 Alerts", "☁️ Data & Sync", "🧾 Log", "❓ Help")
_SUBPAGES = {
    P_PLAN:     [S_PLAN, S_CALC, S_ALLOC],
    P_PERF:     [S_SUMMARY, S_EQUITY, S_BREAKDOWN, S_BENCH],
    P_DATA:     [S_BROKERS, S_IMPORT, S_BALANCES, S_HEALTH],
    P_SETTINGS: [S_DISPLAY, S_TRADING, S_TAGS, S_ALERTS, S_SYNC, S_LOG, S_HELP],
}
# The nine pages this layout replaced, and where each one lives now.
_LEGACY_PAGES = {
    "📋  Trading Log":   (P_JOURNAL,  None),
    "📝  Trading Plan":  (P_PLAN,     S_PLAN),
    "🛠️  Trading Tools": (P_PLAN,     S_CALC),
    "📊  Statistics":    (P_PERF,     S_SUMMARY),
    "📈  Equity Curve":  (P_PERF,     S_EQUITY),
    "🔗  Broker Sync":   (P_DATA,     S_BROKERS),
    "🏷️  Tags":          (P_SETTINGS, S_TAGS),
    "📖  Glossary":      (P_SETTINGS, S_HELP),
}


def _sub_key(p: str) -> str:
    return "_sub_" + str(_PAGES.index(p))


def _goto(p: str, sub: str | None = None):
    """Navigate to a page (and section) on the next run.

    Queued rather than applied, because the section bar is a widget: its
    state can't be written once it has been drawn this run, and most callers
    are buttons further down the page."""
    st.session_state["_nav_pending"] = (p, sub)
    st.rerun()


def _apply_pending_nav():
    p, sub = st.session_state.pop("_nav_pending", (None, None))
    if p in _LEGACY_PAGES:
        p, sub = _LEGACY_PAGES[p][0], sub or _LEGACY_PAGES[p][1]
    if p in _PAGES:
        st.session_state["nav_page"] = p
        if sub and sub in _SUBPAGES.get(p, []):
            st.session_state[_sub_key(p)] = sub
            st.session_state.setdefault("_sub_mem", {})[p] = sub


def _render_subnav(p: str):
    """Draw the section bar for page p and return the chosen section (or None)."""
    opts = _SUBPAGES.get(p)
    if not opts:
        return None
    key = _sub_key(p)
    mem = st.session_state.setdefault("_sub_mem", {})
    # A widget that isn't drawn loses its state at the end of the run, so a
    # page left and re-entered would reset to its first section — remembered
    # separately and restored here, before the widget exists.
    if st.session_state.get(key) not in opts:
        st.session_state[key] = mem.get(p) if mem.get(p) in opts else opts[0]
    sub = st.segmented_control("Section", opts, key=key, required=True,
                               label_visibility="collapsed")
    mem[p] = sub
    return sub

# ── Glossary content (edit freely — plain markdown) ─────────────────────────────
GLOSSARY_MD = """
**Charting and Analysis Platforms**
- **Thinkorswim** — Charles Schwab's advanced desktop charting and trading platform.
- **TradingView** — Web-based charting platform with social features and scripting (Pine Script).
- **TradeVision** — Charting and analysis platform.
- **StockCharts** — Web-based charting and technical analysis service.

**Screening Platforms**
- **Finviz** — Stock screener and market visualization (heatmaps, news, screens).
- **TradingView** — Built-in screener for stocks, forex, and crypto.
- **Thinkorswim** — Scan/screening tools built into the platform.
- **TradeVision** — Screening platform.
- **StockCharts** — Screening via scans and predefined filters.
- **Chartmill** — Technical and fundamental stock screener.

**Execution Platforms**
- **TradingView** — Order entry and execution through connected brokers.

**Brokers**
- **IBKR** — Interactive Brokers; low-cost global broker with deep API access.
- **Schwab (TOS)** — Charles Schwab, parent of the Thinkorswim platform.
- **Fidelity** — Full-service US broker.
- **Robinhood** — Commission-free mobile-first broker.
- **ETrade** — US online broker (owned by Morgan Stanley).
- **WeBull** — Commission-free broker with active-trader tools.
- **212** — Trading 212; UK/EU commission-free broker.

**Indicator List**
- **RSI** — Relative Strength Index; momentum oscillator measuring speed/magnitude of price moves (0–100).
- **MACD** — Moving Average Convergence Divergence; trend/momentum indicator from two EMAs.
- **Stochastic** — Momentum oscillator comparing close to a range over a period.
- **Moving Averages** — Smoothed average price over a window.
    - **SMA** — Simple Moving Average; equal weighting of all periods.
    - **EMA** — Exponential Moving Average; more weight to recent prices.
- **MRSI** — Mansfield Relative Strength Index; a stock's performance relative to a benchmark (e.g. SPY), measured as the % deviation of the price ratio from its own moving average. Above zero = outperforming; below zero = lagging.
- **Bollinger Bands** — Volatility bands set a number of standard deviations around a moving average.
- **ATR** — Average True Range; measure of volatility.

**Terms**

*Orders*
- **Market** — Buy/sell immediately at the best available price.
- **Limit** — Execute only at a specified price or better.
- **Stop (Market)** — Becomes a market order once the stop price is hit.
- **Stop (Limit)** — Becomes a limit order once the stop price is hit.
- **Stop Buy orders** — Stop order to enter long above the current price.
- **Trailing Stop** — Stop that follows price by a set distance/percentage.
- **OCO** — One-Cancels-Other; filling one order cancels the other.
- **OTOCO** — One-Triggers-OCO; an entry order that triggers a bracket (OCO) of exits.
- **OTO** — One-Triggers-Other; filling the first order activates the next.
- **1st Triggers OCO** — First order, once filled, activates an OCO pair.
- **Multiple OCOs** — Several linked OCO groups managed together.
- **MOC order** — Market-On-Close; executes at the closing price.
- **LOC order** — Limit-On-Close; executes at the close only if the limit is met.
- **AON order** — All-Or-None; fill the entire quantity or none.
- **FOK order** — Fill-Or-Kill; fill immediately and completely or cancel.
- **Conditional code for entries** — Rule/condition-based logic that triggers entries.

*Miscellaneous Jargon*
- _(add terms here)_

**Metrics**
- **Sharpe** — Risk-adjusted return using total volatility (std. deviation).
- **Sortino** — Risk-adjusted return penalizing only downside volatility.
- **R Value** — Profit/loss expressed in multiples of initial risk (1R = risk per trade).
- **Calmar** — Return divided by maximum drawdown.
- **Drawdown** — Peak-to-trough decline in equity.
- **EV/Expectancy** — Average expected profit/loss per trade.

**Risk Management**
- **Risk based position sizing** — Size positions from the dollar risk per trade (entry to stop).
- **Allocation based position sizing** — Size positions as a fixed percentage of account capital.
"""

_apply_pending_nav()
if st.session_state.get("nav_page") not in _PAGES:   # first run, or a pre-consolidation name
    _old_page = st.session_state.get("nav_page")
    st.session_state["_nav_pending"] = (_old_page if _old_page in _LEGACY_PAGES else P_JOURNAL, None)
    _apply_pending_nav()


def _trigger_supervised_restart():
    """Ask launch.py to relaunch us: inject a script that reloads the browser
    tab once the server is back, then exit shortly after this run flushes so the
    supervisor sees the sentinel and restarts. Only meaningful when supervised."""
    st.iframe(
        "<script>(function(){var p=window.parent,o=p.location.origin,down=false;"
        "function poll(){fetch(o+'/',{cache:'no-store',mode:'no-cors'})"
        ".then(function(){if(down){p.location.reload();}else{setTimeout(poll,500);}})"
        ".catch(function(){down=true;setTimeout(poll,500);});}"
        "setTimeout(poll,1000);})();</script>",
        height=1,
    )
    if not st.session_state.get("_restart_thread_started"):
        st.session_state["_restart_thread_started"] = True
        import threading as _threading

        def _delayed_restart():
            _time_global.sleep(1.5)
            try:
                (Path(__file__).resolve().parent / ".restart_requested").touch()
            except Exception:
                pass
            os._exit(0)

        _threading.Thread(target=_delayed_restart, daemon=True).start()


# ── Separate logs (📒) + Easy mode ────────────────────────────────────────────
# A "log" is a whole, separate database: its own trades, tags, settings, equity
# curve and backups (see db.py). Easy mode is a per-log setting that swaps the
# full app for one simple page: add a trade, see the open ones, close them.

def _open_log(slug: str, name: str):
    """Switch to another log and start the page over on it."""
    # The Journal's column layout comes along to a log that hasn't got one
    # of its own yet, so switching doesn't throw the user back to the defaults.
    _carry_cols = get_setting("col_order")
    try:
        _db.switch_log(slug)
    except Exception as _e:
        st.error(f"Couldn't open {name}: {_e}")
        return
    if _carry_cols:
        try:
            if not get_setting("col_order"):
                set_setting("col_order", _carry_cols)
        except Exception:
            pass
    # Every cached frame and most of session state hold the old log's rows,
    # picks and filters. Wipe the lot; the page rebuilds from the new log.
    st.cache_data.clear()
    for _k in list(st.session_state.keys()):
        del st.session_state[_k]
    st.session_state["_log_msg"] = f"📒 Opened **{name}**."
    st.rerun()


def _render_log_picker():
    """Sidebar control: which log is open, switch, create, rename, remove."""
    if not hasattr(_db, "list_logs"):
        return
    _logs = _db.list_logs()
    _cur = next((l for l in _logs if l["active"]), _logs[0])
    with st.popover(f"📒  {_cur['name']}", width="stretch",
                    help="Switch to another trading log, or start a new blank one"):
        st.caption("Each log is completely separate — its own trades, tags, settings, "
                   "balances and equity curve. Switching never changes another log.")
        for _l in _logs:
            _lk = f"log_pick_{_l['slug'] or '_main'}"
            if _l["active"]:
                st.button(f"✓  {_l['name']}", key=_lk, width="stretch", disabled=True)
            elif st.button(_l["name"], key=_lk, width="stretch"):
                _open_log(_l["slug"], _l["name"])

        st.markdown("---")
        with st.form("log_new_form", clear_on_submit=True, border=False):
            _new_nm = st.text_input("New log", placeholder="e.g. Roth IRA, Paper trading")
            if st.form_submit_button("➕  Create and open", width="stretch"):
                try:
                    _new_slug = _db.create_log(_new_nm)
                except ValueError as _e:
                    st.error(str(_e))
                else:
                    _open_log(_new_slug, _new_nm.strip())

        if _cur["slug"]:
            with st.expander("Rename this log"):
                _rn = st.text_input("Name", value=_cur["name"], key="log_rename_val")
                if st.button("Save name", key="log_rename_btn", width="stretch"):
                    try:
                        _db.rename_log(_cur["slug"], _rn)
                    except ValueError as _e:
                        st.error(str(_e))
                    else:
                        st.rerun()
        _removable = [l for l in _logs if l["slug"] and not l["active"]]
        if _removable:
            with st.expander("Remove a log"):
                _rm_name = st.selectbox("Log", [l["name"] for l in _removable], key="log_rm_pick")
                _rm = next(l for l in _removable if l["name"] == _rm_name)
                st.caption("It's taken off this list and its folder is moved to "
                           "`trade_logs/_removed` — nothing is deleted, so it can be put back.")
                _rm_ok = st.checkbox(f"Remove **{_rm_name}**", key="log_rm_confirm")
                if st.button("Remove", key="log_rm_btn", width="stretch", disabled=not _rm_ok):
                    try:
                        _db.archive_log(_rm["slug"])
                    except Exception as _e:
                        st.error(str(_e))
                    else:
                        st.session_state.pop("log_rm_confirm", None)
                        st.session_state["_log_msg"] = f"Removed **{_rm_name}** from the list."
                        st.rerun()


def _set_easy_mode():
    set_setting("easy_mode", "0" if st.session_state.get("easy_mode_full") else "1")


def _render_mode_switch(easy: bool):
    st.toggle("Full app", value=not easy, key="easy_mode_full", on_change=_set_easy_mode,
              help="Off: Easy mode — just a trade entry form and your open trades. "
                   "On: every page and tool. Remembered separately for each log.")


_log_msg = st.session_state.pop("_log_msg", None)
if _log_msg:
    st.toast(_log_msg)

# Easy mode is the default: a log that has never been switched to the full
# app (no easy_mode setting yet) opens in Easy mode.
_easy_mode = settings.get("easy_mode", "1") == "1"


def _easy_tag_ids(names) -> list[int]:
    """Tag ids for the names picked in Easy mode, creating any that are new.

    Matched without regard to case, so typing "momentum" picks up an existing
    "Momentum" instead of making a near-duplicate."""
    _have = {t["name"].lower(): t["id"] for t in load_tags()}
    for _n in names:
        _n = str(_n).strip()
        if _n and _n.lower() not in _have:
            add_tag(_n, "")
    _have = {t["name"].lower(): t["id"] for t in load_tags()}
    return list(dict.fromkeys(_have[str(n).strip().lower()] for n in names
                              if str(n).strip().lower() in _have))


def _txt_or_blank(v) -> str:
    """Text for a cell that may be NULL — pandas hands those over as NaN/None,
    and NaN is truthy, so `v or ""` would print "nan"/"None"."""
    return "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v)


def _render_easy_mode():
    _tag_names = [t["name"] for t in _cached_load_tags(st.session_state["_v_tags"])]
    st.markdown(f"### 📒 {_db.active_log_name() if hasattr(_db, 'active_log_name') else 'Trade Log'}")

    _em = st.session_state.pop("_easy_msg", None)
    if _em:
        st.success(_em)

    # ── New trade ─────────────────────────────────────────────────────────────
    with st.container(border=True):
        st.markdown("**➕ New trade**")
        with st.form("easy_add_form", clear_on_submit=True, border=False):
            _c = st.columns([1.2, 0.9, 1, 1, 1, 1.1])
            _e_tk   = _c[0].text_input("Ticker *", placeholder="e.g. AAPL")
            _e_side = _c[1].selectbox("Side", ["Long", "Short"])
            _e_qty  = _c[2].number_input("Quantity *", min_value=0.0, step=1.0, format="%.4f", value=None)
            _e_px   = _c[3].number_input("Entry price *", min_value=0.0, step=0.01, format="%.4f", value=None)
            _e_stop = _c[4].number_input("Stop (optional)", min_value=0.0, step=0.01, format="%.4f", value=None)
            _e_dt   = _c[5].date_input("Entry date", value=today_ts.date())
            _n1, _n2 = st.columns([1, 1])
            _e_tags  = _n1.multiselect(
                "Tags (optional)", _tag_names, accept_new_options=True,
                placeholder="Pick tags, or type a new one",
                help="Type a name that isn't in the list and press Enter to create it.")
            _e_notes = _n2.text_input("Notes (optional)")
            if st.form_submit_button("Add trade", type="primary"):
                _miss = [n for n, v in (("Ticker", (_e_tk or "").strip()), ("Quantity", _e_qty),
                                        ("Entry price", _e_px)) if not v]
                if _miss:
                    st.error(f"Please fill in: {', '.join(_miss)}")
                else:
                    try:
                        add_trade(
                            _e_dt, _e_tk.strip().upper(), float(_e_qty), float(_e_px),
                            None, None, _e_notes or None,
                            bool(_e_stop), float(_e_stop) if _e_stop else None,
                            _easy_tag_ids(_e_tags or []),
                            instrument_type="stock", side=_e_side.lower(),
                        )
                    except Exception as _e:
                        st.error(f"Couldn't save the trade: {_e}")
                    else:
                        st.session_state["_easy_msg"] = (
                            f"Added {_e_side.lower()} {fmt_qty(_e_qty)} {_e_tk.strip().upper()} "
                            f"@ {fmt_price(_e_px)}.")
                        st.rerun()

    # ── Open trades ───────────────────────────────────────────────────────────
    _all = _cached_load_trades(st.session_state["_v_trades"])
    _open = _all[_all["exit_date"].isna()].copy() if not _all.empty else _all
    _hc1, _hc2 = st.columns([4, 1], vertical_alignment="bottom")
    _hc1.markdown(f"**Open trades** · {len(_open)}")
    if _hc2.button("⚡ Refresh prices", width="stretch", key="easy_refresh",
                   disabled=_open.empty):
        _request_live_price_fetch()
        st.rerun()

    if _open.empty:
        st.info("No open trades in this log yet — add one above.")
        return

    _live = {}
    _syms = tuple(sorted(set(_live_ticker_series(_open).tolist())))
    try:
        with st.spinner("Fetching prices…"):
            _live = get_live_data(_syms) or {}
    except Exception as _e:
        st.caption(f"⚠️ Live prices unavailable: {_e}")

    _rows = []
    for _, _r in _open.iterrows():
        _r = _r.to_dict()
        _pnl = _pnl_numeric(_r, _live)
        _last = _live_mark_usd(_r, _live)
        _label = _r["ticker"]
        if str(_r.get("instrument_type") or "stock").lower() == "option" and _r.get("strike"):
            _label = f"{_r['ticker']} {px_num(_r['strike'])}{(_r.get('option_type') or '')[:1]}"
        def _px_or_none(v):
            return float(v) if v is not None and not pd.isna(v) else None
        _short = str(_r.get("side") or "long").lower() == "short"
        # The stop in force: the current stop, else the opening one; none when
        # stops are switched off for the trade.
        _stop = None
        if _r.get("stop_enabled"):
            _stop = _px_or_none(_r.get("current_stop"))
            if _stop is None:
                _stop = _px_or_none(_r.get("opening_stop"))
        # Room left before the stop, as a % of the live price. Positive while
        # price is on the safe side of the stop, for longs and shorts alike.
        _dist = None
        if _stop is not None and _last:
            _dist = ((_stop - _last) if _short else (_last - _stop)) / _last * 100
        _q = _px_or_none(_r.get("quantity"))
        _rows.append({
            "Entry Date":         pd.to_datetime(_r.get("entry_date"), errors="coerce"),
            "Ticker":             _label,
            "Price":              _px_or_none(_r.get("entry_price")),
            # Shorts show as a negative quantity, since there's no Side column.
            "Q":                  (-_q if _short else _q) if _q is not None else None,
            "Tag":                _txt_or_blank(_r.get("tags")),
            "Open PnL":           float(_pnl) if _pnl is not None else None,
            "Stop":               _stop,
            "Distance from Stop": _dist,
            "Notes":              _txt_or_blank(_r.get("notes")),
        })
    _grid = pd.DataFrame(_rows)

    _tot = _grid["Open PnL"].dropna()
    _m1, _m2, _m3 = st.columns(3)
    _m1.metric("Open positions", len(_grid))
    _m2.metric("Open P&L", fmt_pnl(float(_tot.sum())) if len(_tot) else "—")
    _m3.metric("Priced", f"{len(_tot)} of {len(_grid)}")

    def _pnl_color(v):
        if v is None or pd.isna(v):
            return ""
        return "color:#2ecc71" if v > 0 else "color:#e74c3c" if v < 0 else ""

    # st.dataframe draws a null cell as "None" whatever the Styler says, so an
    # empty one (no stop, no live price yet) holds -inf and is shown as "—" —
    # the same trick as _sortable_values. Cells stay numbers, so columns sort
    # as numbers, with the blanks at the bottom.
    def _or_dash(f):
        return lambda v: "—" if v is None or pd.isna(v) or v == -np.inf else f(v)
    _num_cols = ["Price", "Q", "Open PnL", "Stop", "Distance from Stop"]
    _grid[_num_cols] = _grid[_num_cols].astype(float).fillna(-np.inf)
    _grid = _grid.sort_values("Entry Date", ascending=False, na_position="last")
    st.dataframe(
        _grid.style.map(lambda v: "" if v == -np.inf else _pnl_color(v),
                        subset=["Open PnL"]).format({
            "Entry Date": lambda d: fmt_date(d.date().isoformat(), date_fmt) if pd.notna(d) else "—",
            "Price": _or_dash(fmt_price), "Q": _or_dash(fmt_qty),
            "Open PnL": _or_dash(fmt_pnl), "Stop": _or_dash(fmt_price),
            "Distance from Stop": _or_dash(lambda v: f"{v:+.2f}%")}),
        hide_index=True, width="stretch",
        column_config={
            "Price": st.column_config.Column(help="Entry price"),
            "Q": st.column_config.Column(help="Quantity — negative for a short"),
            "Stop": st.column_config.Column(help="Current stop (the opening stop if none was set since)"),
            "Distance from Stop": st.column_config.Column(
                help="How far the live price is from the stop, as a % of the live price. "
                     "Positive = room left before it's hit; negative = through it."),
        },
    )

    # ── Close / tag / delete ──────────────────────────────────────────────────
    _ids = _open["id"].tolist()
    _lbl = {int(r["id"]): f"{r['ticker']} · {fmt_qty(r['quantity'])} @ {fmt_price(r['entry_price'])}"
                          f" · {fmt_date(r['entry_date'], date_fmt)}"
            for _, r in _open.iterrows()}
    _cc1, _cct, _cc2 = st.columns(3)
    with _cc1.container(border=True):
        st.markdown("**✅ Close a trade**")
        with st.form("easy_close_form", clear_on_submit=True, border=False):
            _cl_id = st.selectbox("Trade", _ids, format_func=lambda i: _lbl.get(int(i), str(i)))
            _x1, _x2 = st.columns(2)
            _cl_px = _x1.number_input("Exit price *", min_value=0.0, step=0.01, format="%.4f", value=None)
            _cl_dt = _x2.date_input("Exit date", value=today_ts.date())
            if st.form_submit_button("Close trade", type="primary"):
                _row = _open[_open["id"] == _cl_id].iloc[0].to_dict()
                if not _cl_px:
                    st.error("Enter the exit price.")
                elif _row.get("entry_date") and str(_cl_dt) < str(_row["entry_date"])[:10]:
                    st.error("The exit date is before the entry date.")
                else:
                    try:
                        _ccy = trade_currency(_row)
                        _fx = get_fx_rate_at_date(_ccy, str(_cl_dt)) if _ccy != "USD" else 1.0
                        close_open_trade(int(_cl_id), _cl_dt, native_to_usd(float(_cl_px), _fx),
                                         fx_rate_exit=_fx)
                    except Exception as _e:
                        st.error(f"Couldn't close it: {_e}")
                    else:
                        st.session_state["_easy_msg"] = f"Closed {_lbl.get(int(_cl_id), '')}."
                        st.rerun()
    with _cct.container(border=True):
        st.markdown("**🏷️ Tag a trade**")
        _tg_id = st.selectbox("Trade", _ids, format_func=lambda i: _lbl.get(int(i), str(i)),
                              key="easy_tag_pick")
        _tg_row = _open[_open["id"] == _tg_id]
        _tg_cur = ([t.strip() for t in _txt_or_blank(_tg_row["tags"].iloc[0]).split(",") if t.strip()]
                   if not _tg_row.empty else [])
        # Keyed by trade id, so picking another trade shows *its* tags rather
        # than the previous trade's selection carried over.
        _tg_new = st.multiselect(
            "Tags", sorted(set(_tag_names) | set(_tg_cur), key=str.lower), default=_tg_cur,
            accept_new_options=True, key=f"easy_tags_{int(_tg_id)}",
            placeholder="Pick tags, or type a new one")
        if st.button("Save tags", key="easy_tag_save", disabled=set(_tg_new) == set(_tg_cur)):
            try:
                _want = set(_easy_tag_ids(_tg_new))
                _had  = set(get_trade_tag_ids(int(_tg_id)))
                for _t in _had - _want:
                    remove_tag_from_trade(int(_tg_id), _t)
                for _t in _want - _had:
                    add_tag_to_trade(int(_tg_id), _t)
                _cached_load_trades.clear()
                _bust("_v_trades")
            except Exception as _e:
                st.error(f"Couldn't save the tags: {_e}")
            else:
                st.session_state.pop(f"easy_tags_{int(_tg_id)}", None)
                st.session_state["_easy_msg"] = f"Tags saved for {_lbl.get(int(_tg_id), '')}."
                st.rerun()
    with _cc2.container(border=True):
        st.markdown("**🗑️ Delete a trade**")
        st.caption("For a trade entered by mistake. To record selling it, close it instead.")
        _dl_id = st.selectbox("Trade", _ids, format_func=lambda i: _lbl.get(int(i), str(i)),
                              key="easy_del_pick")
        _dl_ok = st.checkbox("Yes, delete it — this can't be undone", key="easy_del_ok")
        if st.button("Delete trade", key="easy_del_btn", disabled=not _dl_ok):
            try:
                delete_trade(int(_dl_id))
            except Exception as _e:
                st.error(f"Couldn't delete it: {_e}")
            else:
                st.session_state.pop("easy_del_ok", None)
                st.session_state["_easy_msg"] = f"Deleted {_lbl.get(int(_dl_id), '')}."
                st.rerun()

    st.caption("Need trailing stops, options, imports or stats? Switch on **Full app** in the sidebar — "
               "everything entered here is there too.")


if _easy_mode:
    with st.sidebar:
        st.title("Trade Log")
        _render_log_picker()
        _render_mode_switch(easy=True)
        st.caption("Easy mode: a trade form and your open trades. Turn on **Full app** for "
                   "everything else.")
    _render_easy_mode()
    st.stop()



with st.sidebar:
    st.title("Trade Log")
    _render_log_picker()
    _render_mode_switch(easy=False)

    # Nav styling: left-aligned page buttons, with indented smaller submenu
    # buttons tucked under the active page.
    st.markdown("""
        <style>
        [data-testid='stSidebar'] [class*='st-key-nav_'] button {
            justify-content: flex-start !important;
            text-align: left !important;
            padding-left: 0.85rem !important;
        }
        /* Streamlit wraps the label in an inner flex div that re-centers it —
           force that wrapper left too, for both page and section buttons. */
        [data-testid='stSidebar'] [class*='st-key-nav_'] button > div,
        [data-testid='stSidebar'] [class*='st-key-subnav_'] button > div {
            justify-content: flex-start !important;
            width: 100% !important;
        }
        [data-testid='stSidebar'] [class*='st-key-subnav_'] button {
            font-size: 0.82rem !important;
            min-height: 0 !important;
            padding: 0.2rem 0.5rem 0.2rem 2.0rem !important;
            justify-content: flex-start !important;
            text-align: left !important;
            border: none !important;
            font-weight: 500 !important;
            opacity: 0.9;
        }
        [data-testid='stSidebar'] [class*='st-key-subnav_'] button:hover { opacity: 1; }
        [data-testid='stSidebar'] [class*='st-key-subnav_'] { margin: -0.3rem 0 !important; }
        </style>
    """, unsafe_allow_html=True)

    for _pi, _p in enumerate(_PAGES):
        _active = st.session_state["nav_page"] == _p
        if st.button(_p, width='stretch', key=f"nav_{_pi}",
                     type="primary" if _active else "secondary"):
            st.session_state["nav_page"] = _p
            st.rerun()

        # Little submenu: when a page with sections is active, list its sections
        # so you can jump straight to one from the sidebar. _goto queues the
        # section safely before the main-area section bar is drawn this run.
        _subs = _SUBPAGES.get(_p)
        if _active and _subs:
            _cur_sub = st.session_state.get(_sub_key(_p))
            for _si, _s in enumerate(_subs):
                if st.button(_s, width='stretch', key=f"subnav_{_pi}_{_si}",
                             type="primary" if _s == _cur_sub else "secondary"):
                    _goto(_p, _s)

    # ── Export for Review (big, prominent) ──────────────────────────────────────
    st.markdown("---")
    st.markdown(
        "<style>"
        "[data-testid='stSidebar'] .st-key-sb_export_review button {"
        "  background: linear-gradient(135deg,#3b1d6e,#6d28d9,#8b5cf6) !important;"
        "  color:#fff !important; font-size:1.35rem !important; font-weight:900 !important;"
        "  border:none !important; border-radius:12px !important; padding:1.0rem 0 !important;"
        "  letter-spacing:0.05em !important;"
        "  box-shadow:0 4px 18px rgba(139,92,246,0.5),0 2px 6px #0008 !important;"
        "  text-shadow:0 1px 4px #0005 !important; transition:transform .1s, box-shadow .1s !important;"
        "}"
        "[data-testid='stSidebar'] .st-key-sb_export_review button:hover {"
        "  transform:scale(1.03) !important;"
        "  box-shadow:0 6px 24px rgba(139,92,246,0.65),0 3px 8px #000a !important;"
        "}"
        "</style>",
        unsafe_allow_html=True,
    )
    if st.button("📄  EXPORT FOR REVIEW", width='stretch', key="sb_export_review",
                 help="Create a PDF review report (trade log + full stats) for a date range"):
        st.session_state["_show_export"] = True
        st.rerun()

    # ── App updates ────────────────────────────────────────────────────────────
    st.markdown("---")
    if _cloud_on():
        _cs_sb = _cloud.load_state()
        if _cs_sb.get("mode"):
            if _cs_sb.get("pending") in ("conflict", "choose"):
                st.caption("☁️ ⚠️ Cloud sync needs a decision — see the top of the page")
            elif _cs_sb.get("last_error"):
                st.caption(f"☁️ ⚠️ Not synced: {_cs_sb['last_error']}")
            else:
                _last = max(filter(None, [_cs_sb.get("last_push"), _cs_sb.get("last_pull"),
                                          _cs_sb.get("last_check")]), default=None)
                st.caption(f"☁️ Synced {_cloud_when(_last)}")
    # Yahoo failures used to be silent: prices, charts and stats just came up
    # blank. Say so while it's happening (any failure in the last 3 minutes).
    _yf_msg = yf_net.failure_message()
    if _yf_msg:
        st.caption("📉 ⚠️ Can't reach Yahoo Finance — prices may be missing", help=_yf_msg)
    # Version, update check and the changelog used to be three stacked sidebar
    # items; they're one quiet line now. Only an available update — the one
    # thing here that wants a click — still gets the loud banner below.
    with st.popover(f"v{_upd.get_local_version()}  ·  Updates", width="stretch"):
        if st.button("Check for updates", width="stretch", key="sb_check_updates"):
            with st.spinner("Checking…"):
                _remote_ver = _upd.get_remote_version()
            if _remote_ver is None:
                st.session_state["_upd_status"] = "error"
                st.session_state.pop("_upd_remote_ver", None)
            elif _remote_ver == _upd.get_local_version():
                st.session_state["_upd_status"] = "current"
                st.session_state.pop("_upd_remote_ver", None)
            else:
                st.session_state["_upd_status"] = "available"
                st.session_state["_upd_remote_ver"] = _remote_ver
                try:
                    st.session_state["_upd_changes"] = _upd.changes_since(
                        _upd.get_remote_changelog() or "", _upd.get_local_version())
                except Exception:
                    st.session_state["_upd_changes"] = []
        _upd_status = st.session_state.get("_upd_status")
        if _upd_status == "error":
            st.error("Could not reach GitHub.")
        elif _upd_status == "current":
            st.success("You're up to date.")
        st.caption("What changed in each version: ⚙️ Settings → ❓ Help.")

    if _upd_status == "available":
        # This is the one sidebar item the user is meant to act on, and as a
        # plain st.info + default button it read as a status line rather than a
        # prompt. Same treatment as EXPORT FOR REVIEW above — green rather than
        # purple so the two loud buttons stay distinguishable — plus a slow glow
        # to catch the eye, and the version being moved *from* as well as *to*.
        st.markdown(
            "<style>"
            ".tl-upd-banner {"
            "  background:linear-gradient(135deg,#78350f,#b45309,#f59e0b);"
            "  color:#fff; border-radius:12px; padding:0.7rem 0.85rem;"
            "  margin:0.2rem 0 0.55rem; font-weight:800; font-size:1.05rem;"
            "  line-height:1.25; letter-spacing:0.02em;"
            "  box-shadow:0 4px 18px rgba(245,158,11,0.45),0 2px 6px #0008;"
            "  text-shadow:0 1px 4px #0005;"
            "}"
            ".tl-upd-banner span {"
            "  display:block; font-weight:600; font-size:0.85rem;"
            "  opacity:0.92; margin-top:0.15rem; letter-spacing:0;"
            "}"
            "[data-testid='stSidebar'] .st-key-sb_do_update button {"
            "  background:linear-gradient(135deg,#7c2d12,#d97706,#f59e0b) !important;"
            "  color:#fff !important; font-size:1.45rem !important; font-weight:900 !important;"
            "  border:none !important; border-radius:12px !important; padding:0.95rem 0 !important;"
            "  letter-spacing:0.05em !important; text-shadow:0 1px 4px #0005 !important;"
            "  box-shadow:0 4px 18px rgba(245,158,11,0.5),0 2px 6px #0008 !important;"
            # Glow on `filter`, not `box-shadow`: an !important box-shadow would
            # beat the keyframes and the pulse would never show.
            "  animation:tlUpdGlow 2.4s ease-in-out infinite !important;"
            "  transition:transform .1s !important;"
            "}"
            "[data-testid='stSidebar'] .st-key-sb_do_update button:hover {"
            "  transform:scale(1.03) !important; animation:none !important;"
            "  box-shadow:0 6px 24px rgba(245,158,11,0.8),0 3px 8px #000a !important;"
            "}"
            "@keyframes tlUpdGlow {"
            "  0%,100% { filter:drop-shadow(0 0 0 rgba(251,191,36,0)); }"
            "  50%     { filter:drop-shadow(0 0 12px rgba(251,191,36,0.9)); }"
            "}"
            "@media (prefers-reduced-motion: reduce) {"
            "  [data-testid='stSidebar'] .st-key-sb_do_update button {"
            "    animation:none !important;"
            "  }"
            "}"
            "</style>"
            "<div class='tl-upd-banner'>⬆&nbsp; Update available"
            f"<span>v{_upd.get_local_version()} → v{st.session_state.get('_upd_remote_ver', '')}</span>"
            "</div>",
            unsafe_allow_html=True,
        )
        _upd_changes = st.session_state.get("_upd_changes") or []
        if _upd_changes:
            with st.expander("What's new in this update", expanded=True):
                for _clv, _cli in _upd_changes:
                    st.markdown(f"**v{_clv}**\n" + "\n".join(f"- {_i}" for _i in _cli))
        if st.button("⬇  INSTALL UPDATE", width="stretch", key="sb_do_update",
                     type="primary",
                     help="Download the new version now — Trade Log restarts to finish"):
            with st.spinner("Downloading and installing…"):
                _ok, _err = _upd.download_updates()
            if _ok:
                st.session_state.pop("_upd_status", None)
                st.session_state.pop("_upd_remote_ver", None)
                st.session_state["_upd_installed"] = True
                st.rerun()
            else:
                st.error(f"Update failed: {_err}")

    # After a successful update the new files are on disk, but imported modules
    # stay cached until the process restarts — so prompt for a full restart.
    if st.session_state.get("_upd_installed"):
        if st.session_state.get("_upd_restart_running"):
            st.info("🔄  Restarting to finish the update…")
            _trigger_supervised_restart()
        else:
            st.success("✅  Update installed — but not running yet.")
            if os.environ.get("TRADELOG_SUPERVISED") == "1":
                # Half-finished is the worst state to leave quietly: the files
                # are on disk but the old code is still running. Amber, not the
                # install button's green — this one still wants a click.
                st.markdown(
                    "<style>"
                    "[data-testid='stSidebar'] .st-key-sb_upd_restart button {"
                    "  background:linear-gradient(135deg,#7c2d12,#d97706,#f59e0b) !important;"
                    "  color:#fff !important; font-size:1.15rem !important; font-weight:900 !important;"
                    "  border:none !important; border-radius:12px !important; padding:0.85rem 0 !important;"
                    "  letter-spacing:0.04em !important; text-shadow:0 1px 4px #0005 !important;"
                    "  box-shadow:0 4px 18px rgba(245,158,11,0.5),0 2px 6px #0008 !important;"
                    "  transition:transform .1s !important;"
                    "}"
                    "[data-testid='stSidebar'] .st-key-sb_upd_restart button:hover {"
                    "  transform:scale(1.03) !important;"
                    "  box-shadow:0 6px 24px rgba(245,158,11,0.75),0 3px 8px #000a !important;"
                    "}"
                    "</style>",
                    unsafe_allow_html=True,
                )
                if st.button("🔄  RESTART TO FINISH", width="stretch",
                             key="sb_upd_restart", type="primary",
                             help="Reloads Trade Log so the new version takes effect"):
                    st.session_state["_upd_restart_running"] = True
                    st.rerun()
            else:
                st.warning("Close and reopen Trade Log to finish applying it.")

    # ── Live data fetch (sidebar, always docked) ───────────────────────────
    st.markdown("---")
    st.markdown(
        "<style>"
        "#sb_fetch_live_container { margin: 0.5rem 0 0.25rem 0; }"
        "[data-testid='stSidebar'] .st-key-sb_fetch_live button {"
        "  background: linear-gradient(135deg,#0d4a28,#1a8a40,#22c55e) !important;"
        "  color: #fff !important; font-size: 1.45rem !important;"
        "  font-weight: 900 !important; border: none !important;"
        "  border-radius: 12px !important; padding: 1.1rem 0 !important;"
        "  letter-spacing: 0.06em !important;"
        "  box-shadow: 0 4px 18px rgba(34,197,94,0.5), 0 2px 6px #0008 !important;"
        "  text-shadow: 0 1px 4px #0005 !important;"
        "  transition: transform 0.1s, box-shadow 0.1s !important;"
        "}"
        "[data-testid='stSidebar'] .st-key-sb_fetch_live button:hover {"
        "  transform: scale(1.03) !important;"
        "  box-shadow: 0 6px 24px rgba(34,197,94,0.65), 0 3px 8px #000a !important;"
        "}"
        "</style>",
        unsafe_allow_html=True,
    )
    if st.button("⚡  REFRESH LIVE PRICES", width='stretch', key="sb_fetch_live",
                 help="Clear the price cache and re-fetch all live quotes now"):
        _request_live_price_fetch()
        st.rerun()
    st.markdown(
        "<div style='text-align:center;font-size:0.75rem;color:#888;margin-top:-6px'>"
        "Prices load once on opening the Journal — click above to refresh."
        "</div>",
        unsafe_allow_html=True,
    )

page = st.session_state["nav_page"]

# One fetch on entering the Journal (first load, or arriving from another page).
# Reruns while staying on it reuse the cached prices.
if page == P_JOURNAL and st.session_state.get("_last_page") != P_JOURNAL:
    _request_live_price_fetch()
st.session_state["_last_page"] = page

_render_cloud_banners()


# ── Guided setup tour ─────────────────────────────────────────────────────────
# A first-run walkthrough: a welcome modal, then highlighted "coach" cards pinned
# above the real widgets on each page. Driven by st.session_state["_tour_step"].

TOUR_STEPS = [
    {
        "section": "settings",
        "page": P_SETTINGS, "sub": S_TRADING,
        "title": "Set your account balance and commissions",
        "body": (
            "**Account balance** — in **Account & Equity** below, enter what your "
            "trading account is worth today (cash plus open positions), then click "
            "**💾 Save Account & Equity**.\n\n"
            "Trade Log measures your trades against this number: it's what the "
            "**% of Account** column divides by (so a $500 risk on a $50,000 account "
            "shows as 1%), what each new trade's **planned risk** is shown against when "
            "you save it, and the base for drawdown %, Sharpe and Sortino on "
            "**📊 Performance**. Update it as your "
            "account grows — or connect a broker on **🔗 Data** and it syncs itself.\n\n"
            "**Default commissions** — in **Commission Defaults**, enter your broker's "
            "typical fees for stocks (flat per trade), options and futures (per "
            "contract), then **💾 Save Commission Defaults**. These pre-fill every new "
            "trade so your P&L is shown **net of fees**; you can still override them per "
            "trade. Trade commission-free? Leave them at 0."
        ),
    },
    {
        "section": "settings",
        "page": P_SETTINGS, "sub": S_DISPLAY,
        "title": "Choose your date format",
        "body": (
            "In the **Display** form, pick **MM/DD/YYYY (US)**, "
            "**DD/MM/YYYY (Euro)** or **YYYY/MM/DD**. This changes how every "
            "date is shown across the app."
        ),
    },
    {
        "section": "settings",
        "page": P_SETTINGS, "sub": S_DISPLAY,
        "title": "Set your default currency",
        "body": (
            "Trading in a non-USD account? Open **Multi-Currency**, switch it on, and "
            "pick your **default currency** (AUD, CAD, EUR, GBP, NZD).\n\n"
            "New trades will start on that currency, and Trade Log will show P&L "
            "converted to it alongside the USD figures. USD-only? Skip ahead."
        ),
    },
    {
        "section": "tags",
        "page": P_SETTINGS, "sub": S_TAGS,
        "title": "What tags are for",
        "body": (
            "**Tags** are labels you attach to trades — your strategy, the setup, the "
            "watchlist it came from, your conviction, a mistake you made… anything you "
            "want to measure.\n\n"
            "A trade can carry several tags. Later you can **filter the trade table** by "
            "tag and compare tags side by side on **📊 Performance** — that's how you "
            "find out which setups actually make you money and which ones don't."
        ),
    },
    {
        "section": "tags",
        "page": P_SETTINGS, "sub": S_TAGS,
        "title": "Create your first tag",
        "body": (
            "Type a name in **Add New Tag** below (try something like *Breakout* or "
            "*Swing*) and click **Add**.\n\n"
            "Go ahead and create one now — you'll be able to pick it on your first "
            "trade in the next step."
        ),
    },
    {
        "section": "log",
        "page": P_JOURNAL,
        "title": "Log your first trade",
        "body": (
            "This is home base. Click **➕ New Trade** above the table to open the form.\n\n"
            "Required fields are marked with a green **\\***: **Ticker**, **Quantity**, "
            "and **Entry Price** (plus the **Entry Date**). Everything else — exit "
            "price/date, stop loss, tags, notes — is optional and can be filled in "
            "later. Try adding the tag you just created.\n\n"
            "Press **Ctrl+Enter** or click **Save and Log Trade** to save."
        ),
    },
    {
        "section": "grid",
        "page": P_JOURNAL,
        "title": "The trade table",
        "body": (
            "Every trade lives in the table below — one row per trade. Hover the "
            "**ⓘ** on a column header to see what that column means.\n\n"
            "To **add or remove fields**, click **⚙️ Columns** above the table: tick "
            "columns on or off in **Visible columns**, use **↑ / ↓** to reorder and "
            "**✕** to remove one. Save the layout as your startup view, or hit "
            "**↺ Restore default columns** to start over."
        ),
    },
    {
        "section": "plan",
        "page": P_PLAN, "sub": S_PLAN,
        "title": "Plan your trades before you take them",
        "body": (
            "The **📝 Trading Plan** page walks you through a trade idea before you enter "
            "it: thesis, setup, entry criteria, and your **entry, target and stop** with "
            "the reward-to-risk worked out for you. Click **💾 Log This Plan** to save it.\n\n"
            "**It links back to the Journal:** when you take the trade, open **➕ New "
            "Trade** and pick the plan in **🔗 Link a trade plan**. The plan's summary is "
            "pulled into the trade's notes, and the link is kept so you can later check "
            "whether you followed your plan."
        ),
    },
    {
        "section": "close",
        "page": P_JOURNAL,
        "title": "Close a trade or move a stop",
        "body": (
            "Below the table is the **Actions** bar. Pick **📌 Close / Stops** to see "
            "every open position in one list.\n\n"
            "- **Move a stop:** type the new stop and click **💾** — only the current "
            "stop changes; your opening stop is kept so your original risk stays on "
            "record.\n"
            "- **Close a trade:** enter the **exit price** and **date**, then click "
            "**Close**.\n\n"
            "Selling only part of a position? Use **🔄 Add / Exit Lots** instead."
        ),
    },
    {
        "section": "analysis",
        "page": P_PERF, "sub": S_SUMMARY,
        "title": "Analyze your results",
        "body": (
            "**📊 Performance** turns your log into stats — win rate, average winner "
            "and loser, expected value, risk-adjusted returns and more. Use the "
            "**Filters** to narrow it to a date range, tag or ticker.\n\n"
            "**Not sure what a number means?** Hover the **ⓘ** next to any metric for "
            "its definition and how it's calculated."
        ),
    },
    {
        "section": "analysis",
        "page": P_SETTINGS, "sub": S_HELP,
        "title": "The glossary",
        "body": (
            "For every definition in one place, open **⚙️ Settings → ❓ Help** and "
            "scroll to the **📖 Glossary**. You can also replay this tour from here "
            "anytime.\n\n"
            "That's it — you're set up! Click **Finish ✓** to start journaling."
        ),
    },
]


def _start_tour():
    st.session_state["_tour_active"] = True
    st.session_state["_tour_step"] = 0
    _goto(TOUR_STEPS[0]["page"], TOUR_STEPS[0].get("sub"))


def _end_tour():
    st.session_state["_tour_active"] = False
    st.session_state.pop("_tour_step", None)
    set_setting("onboarding_done", "1")
    _bust("_v_settings")
    st.rerun()


def _tour_goto(idx: int):
    """Advance/rewind the tour to a step index; ends the tour past the last step."""
    if idx < 0:
        idx = 0
    if idx >= len(TOUR_STEPS):
        _end_tour()
        return
    st.session_state["_tour_step"] = idx
    _goto(TOUR_STEPS[idx]["page"], TOUR_STEPS[idx].get("sub"))


def _tour_skip_section(idx: int):
    """Jump to the first step of the next section (or end the tour)."""
    section = TOUR_STEPS[idx]["section"]
    j = idx + 1
    while j < len(TOUR_STEPS) and TOUR_STEPS[j]["section"] == section:
        j += 1
    _tour_goto(j)


def render_tour_panel(page_key: str, sub_key: str | None = None):
    """Render the guided-tour coach card at the top of a page, if it's the active step."""
    if not st.session_state.get("_tour_active"):
        return
    idx = st.session_state.get("_tour_step", 0)
    if idx >= len(TOUR_STEPS):
        return
    step = TOUR_STEPS[idx]
    if step["page"] != page_key or step.get("sub", sub_key) != sub_key:
        return

    with st.container(border=True):
        st.markdown(
            f"<div style='background:linear-gradient(135deg,#1a8a40,#22c55e);"
            f"color:#fff;font-weight:800;padding:0.35rem 0.7rem;border-radius:8px;"
            f"display:inline-block;margin-bottom:0.4rem'>"
            f"🧭 Setup Tour · Step {idx + 1} of {len(TOUR_STEPS)}</div>",
            unsafe_allow_html=True,
        )
        st.markdown(f"#### {step['title']}")
        st.markdown(step["body"])
        is_last = idx == len(TOUR_STEPS) - 1
        b1, b2, b3, b4 = st.columns([1, 1, 1.3, 1.3])
        if b1.button("✕ End tour", key=f"_tour_end_{idx}", width="stretch"):
            _end_tour()
        if b2.button("← Back", key=f"_tour_back_{idx}", width="stretch", disabled=idx == 0):
            _tour_goto(idx - 1)
        if not is_last:
            if b3.button("Skip this section ⏭", key=f"_tour_skipsec_{idx}", width="stretch"):
                _tour_skip_section(idx)
        if b4.button("Finish ✓" if is_last else "Next →", key=f"_tour_next_{idx}",
                     type="primary", width="stretch"):
            _tour_goto(idx + 1)


def _welcome_body():
    st.markdown(
        "Trade Log is your personal trading journal — it runs entirely on **your "
        "own computer** and your data never leaves your machine.\n\n"
        "This quick **setup tour** walks you through getting ready:\n\n"
        "- ⚙️ Setting your **account balance, commissions, date format & currency**\n"
        "- 🏷️ What **tags** are, and creating your first one\n"
        "- 📋 Logging your first **trade**\n"
        "- 🗂️ The **trade table** and choosing its columns\n"
        "- 📝 **Trading plans** and linking them to trades\n"
        "- 📌 **Closing** a trade and **moving a stop**\n"
        "- 📊 The **Performance** page and where to find definitions\n\n"
        "It takes a few minutes, and you can **skip any part** at any time."
    )
    wc1, wc2 = st.columns(2)
    if wc1.button("🧭  Start setup tour", type="primary", width="stretch", key="_welcome_start"):
        _start_tour()
    if wc2.button("Skip for now", width="stretch", key="_welcome_skip"):
        _end_tour()
    st.caption("You can replay this tour anytime from ⚙️ Settings → ❓ Help.")


if hasattr(st, "dialog"):
    @st.dialog("👋  Welcome to Trade Log")
    def _welcome_dialog():
        _welcome_body()
else:
    def _welcome_dialog():
        with st.container(border=True):
            st.markdown("### 👋  Welcome to Trade Log")
            _welcome_body()


# Show the welcome splash on first run. We call it on EVERY run (until the user
# starts or skips) so the dialog's buttons are re-instantiated on the rerun that
# processes a click — otherwise the click would be lost and nothing would happen.
if (settings.get("onboarding_done", "0") != "1"
        and not st.session_state.get("_tour_active")):
    _welcome_dialog()

# Export-for-Review dialog — opened from the sidebar; re-rendered every run while
# open so its buttons (Build / Download / Close) are processed correctly.
if st.session_state.get("_show_export"):
    _export_dialog(acct_bal)

# Sidebar reminder + escape hatch while a tour is running
if st.session_state.get("_tour_active"):
    with st.sidebar:
        st.markdown("---")
        st.info("🧭 Setup tour in progress")
        if st.button("End tutorial", width="stretch", key="sb_end_tour"):
            _end_tour()


# ── Shared data ────────────────────────────────────────────────────────────────

all_tags       = _cached_load_tags(st.session_state["_v_tags"])
tag_name_to_id = {t["name"]: t["id"] for t in all_tags}
tag_id_to_name = {t["id"]: t["name"] for t in all_tags}
all_accounts   = _cached_load_accounts(st.session_state["_v_accounts"])
_default_commission      = float(settings.get("default_commission",  "0")    or 0)
_options_commission      = float(settings.get("options_commission",  "0.65") or 0.65)
_futures_commission      = float(settings.get("futures_commission",  "2.25") or 2.25)


# ── Section bar + tour card ─────────────────────────────────────────────────────
# Every page's sections hang off this one bar; each block below runs only for
# its own page/section, so a page shows exactly one section at a time.
_sub = _render_subnav(page)
render_tour_panel(page, _sub)


# ════════════════════════════════════════════════════════════════════════════════
# PAGE — TRADING LOG
# ════════════════════════════════════════════════════════════════════════════════

if page == P_JOURNAL:

    # Initialise filter defaults once per session (explicit keys prevent rerun-resets)
    _FILTER_DEFAULTS: dict = {
        "filter_status":     "Open",
        "filter_ticker":     [],
        "filter_tags":       [],
        "filter_pnl":        "All",
        "filter_date_col":   "Entry Date",
        "filter_date_range": [],
    }
    for _fk, _fv in _FILTER_DEFAULTS.items():
        if _fk not in st.session_state:
            st.session_state[_fk] = _fv

    # Actions on the selected rows (see the action bar under the table).
    A_EDIT, A_LOTS, A_DIV, A_ROLL, A_CLOSE = (
        "✏️ Edit", "🔄 Add / Exit Lots", "💵 Dividend", "🔁 Roll", "📌 Close / Stops")
    A_SPREAD, A_TAG, A_CHART, A_DELETE = "🔗 Spread", "🏷️ Tag", "📊 Chart", "🗑️ Delete"
    JR_ACTIONS = [A_EDIT, A_LOTS, A_DIV, A_ROLL, A_CLOSE, A_SPREAD, A_TAG, A_CHART, A_DELETE]

    # ── Top bar: ticker lookup · New Trade · Import ───────────────────────────

    tl_col, _, _nt_col, _imp_col = st.columns([1.6, 1.2, 0.6, 0.6], vertical_alignment="bottom")
    if _nt_col.button("➕  New Trade", type="primary", width="stretch", key="jr_new_trade"):
        st.session_state["_show_add_trade"] = True
    if _imp_col.button("📥  Import", width="stretch", key="jr_import",
                       help="Import trades from a CSV, a thinkorswim statement or screenshot, or your broker — opens 🔗 Data"):
        _goto(P_DATA, S_IMPORT)
    lookup_val = tl_col.text_input(
        "🔍 Ticker Lookup",
        placeholder="Type a ticker to see company info…",
        key="ticker_lookup",
    )
    if lookup_val.strip():
        info = get_ticker_info(lookup_val.strip().upper())
        if info and info.get("name"):
            _si = " · ".join(x for x in (info.get("sector"), info.get("industry")) if x)
            tl_col.caption(f"✅ **{info['name']}** · {info.get('exchange', '—')}"
                           + (f"  \n🏢 {_si}" if _si else ""))
        else:
            tl_col.caption("⚠️ Not found on Yahoo Finance")

    # ── Add Trade ─────────────────────────────────────────────────────────────

    # On the rerun after a successful add, surface the confirmation dialog. Popping
    # the flag before opening it makes the dialog one-shot: OK (or dismiss) reruns
    # with no flag → it closes.
    _just_closed = st.session_state.pop("_trade_closed", None)
    if _just_closed:
        _trade_closed_dialog(_just_closed)
    _just_saved = st.session_state.pop("_trade_saved", None)
    if _just_saved and not _just_closed:
        _trade_saved_dialog(_just_saved)

    _just_added = st.session_state.pop("_trade_added", None)
    if _just_added:
        # Reset the ticker field by bumping its key seed: the ticker lives outside
        # the form (so clear_on_submit can't reach it) and deleting its key doesn't
        # reliably reset a text_input. A fresh key = a brand-new, empty widget.
        st.session_state["_add_tk_seed"] = st.session_state.get("_add_tk_seed", 0) + 1
        # Reset the optional plan link back to "none" for the next entry.
        st.session_state.pop("add_link_plan", None)
        st.session_state["_show_add_trade"] = False
        _trade_added_dialog(_just_added)

    def _close_new_trade():
        st.session_state["_show_add_trade"] = False

    # Opened from ➕ New Trade and re-drawn on every run while the flag is up, so
    # the form's own widgets keep working; a successful save drops the flag
    # (above) and closing the dialog drops it through on_dismiss.
    @st.dialog("➕  New Trade", width="large", on_dismiss=_close_new_trade)
    def _new_trade_dialog():

        # Green highlight + bordered box around the fields needed to log a trade
        st.markdown(
            "<style>"
            ".st-key-add_need_ticker, .st-key-add_need_fields {"
            "  border:1px solid rgba(46,204,113,0.55) !important;"
            "  border-radius:10px !important; background:rgba(46,204,113,0.06) !important;"
            "}"
            ".st-key-add_need_ticker label, .st-key-add_need_fields label,"
            ".st-key-add_need_fields .stMarkdown p,"
            ".st-key-add_need_fields [data-testid='stCaptionContainer'],"
            ".st-key-add_opt_tags label, .st-key-add_fut_tags label {"
            "  color:#27ae60 !important; font-weight:700 !important;"
            "}"
            "</style>",
            unsafe_allow_html=True,
        )

        # Instrument type selector — outside form so it drives field layout
        ih1, ih2 = st.columns([3, 1])
        add_inst = ih1.selectbox(
            "Instrument type",
            ["Stock", "Option", "Future"],
            key="add_inst_type",
            label_visibility="collapsed",
        )
        add_num_legs = 1
        if add_inst in ("Option", "Future"):
            add_num_legs = int(ih2.number_input(
                "Legs", min_value=1, max_value=4, value=1, step=1, format="%d",
                key="add_num_legs",
            ))

        # Same-expiration shortcut for option multi-leg entry
        if add_inst == "Option" and add_num_legs > 1:
            _osk1, _osk2 = st.columns(2)
            _osk1.checkbox("Same expiration for all legs", key="opt_same_exp", value=True)
            _osk2.checkbox("Same underlying for all legs", key="opt_same_under", value=True,
                           help="All legs share the underlying ticker entered above")

        # Ticker — outside form so the live price reacts on each keystroke
        _at_inst = st.session_state.get("add_inst_type", "Stock")
        _at_lk_label = "Symbol" if _at_inst == "Future" else "Underlying Ticker" if _at_inst == "Option" else "Ticker"
        with st.container(border=True, key="add_need_ticker"):
            if _at_inst == "Stock":
                _tlk1, _tlkx, _tlk2 = st.columns([1.5, 1.5, 4])
            else:
                _tlk1, _tlk2 = st.columns([2, 3])
            _at_tk_key = f"add_ticker_lookup_{st.session_state.get('_add_tk_seed', 0)}"
            _at_ticker_raw = _tlk1.text_input(
                _at_lk_label,
                key=_at_tk_key,
                placeholder="e.g. AAPL",
                label_visibility="visible",
            )
            _at_ticker = _at_ticker_raw.strip().upper()
            # Exchange sits out here beside the ticker rather than in the form's
            # Advanced section: widgets inside an st.form do not publish to
            # session_state until that form is submitted, so the lookup below
            # could never see the choice until after the trade was already saved.
            if _at_inst == "Stock":
                _at_exchange = _tlkx.selectbox(
                    "Exchange",
                    options=[code for code, _ in _EXCHANGE_OPTIONS],
                    format_func=lambda c: _EXCHANGE_LABEL.get(c, c),
                    key="add_stock_exchange",
                    help="Leave as US / Default for NYSE, NASDAQ and other US exchanges.",
                ) or ""
            else:
                _at_exchange = ""
            if _at_ticker:
                _at_price = _get_single_live_price(_at_ticker, _at_exchange)
                _at_yf_sym = _yf_symbol(_at_ticker, _at_exchange)
                if _at_price is not None:
                    _sym_label = f" · via {_at_yf_sym}" if _at_yf_sym != _at_ticker else ""
                    # Company name / sector / industry (cached .info lookup)
                    _at_info = get_ticker_info(_at_ticker, _at_exchange) or {}
                    _at_meta_bits = [x for x in (_at_info.get("name"),
                                                 _at_info.get("sector"),
                                                 _at_info.get("industry")) if x]
                    _at_meta = (
                        "<div style='font-size:0.82rem;color:#888;margin-top:2px'>"
                        + " · ".join(_at_meta_bits) + "</div>"
                    ) if _at_meta_bits else ""
                    # Label the quote with the listing's own currency — a bare
                    # "$" on an LSE line reads as dollars when it is pounds.
                    _at_ccy    = quote_units(_at_yf_sym)[1] or "USD"
                    _at_px_txt = (f"{currency_symbol(_at_ccy)}{px_num(_at_price)}"
                                  if _at_ccy in NATIVE_CURRENCIES
                                  else f"{px_num(_at_price)} {_at_ccy}")
                    _tlk2.markdown(
                        f"<div style='padding-top:28px;font-size:1rem'>"
                        f"<b>{_at_ticker}</b>{_sym_label} &nbsp; <span style='color:#2ecc71;font-size:1.2rem;font-weight:700'>"
                        f"{_at_px_txt}</span>{_at_meta}</div>",
                        unsafe_allow_html=True,
                    )
                else:
                    _sym_hint = f" ({_at_yf_sym})" if _at_yf_sym != _at_ticker else ""
                    _tlk2.caption(f"No price found{_sym_hint} — check the ticker or exchange code.")
            if _at_inst == "Stock":
                st.caption(
                    "**Non-US listing?** Pick the **Exchange** first, then type the plain local "
                    "ticker — Tesco on the LSE is `TSCO`, not `TSCO.L`. Trade Log adds the Yahoo "
                    "suffix itself, and converts pence-quoted London prices to pounds so they "
                    "match what you type. The exchange sticks until you change it."
                )

        # ── Optional: link a saved trading plan ───────────────────────────────
        # Outside the form so picking a plan reacts immediately — it shows the
        # plan summary and pre-fills the Notes field below.
        _add_plans     = _cached_load_trading_plans(st.session_state["_v_plans"])
        _add_plan_opts = ["— None —"] + [_plan_link_label(p) for p in _add_plans]
        _add_plan_choice = st.selectbox(
            "🔗 Link a trade plan (optional)", _add_plan_opts, key="add_link_plan",
            help="Pulls the plan's summary into this trade and records the link.",
        )
        _add_sel_plan = None
        if _add_plan_choice != "— None —" and _add_plan_choice in _add_plan_opts:
            _add_sel_plan = _add_plans[_add_plan_opts.index(_add_plan_choice) - 1]
        _add_plan_id           = int(_add_sel_plan["id"]) if _add_sel_plan else None
        _add_plan_note_prefill = _plan_note_text(_add_sel_plan) if _add_sel_plan else ""
        if _add_sel_plan:
            st.info(_plan_summary_md(_add_sel_plan))

        # Default currency for new trades, from Settings -> Multi-Currency. It is
        # only a starting point: the picker inside the form still overrides it
        # per trade. Passed as index= so the form's clear_on_submit reset lands
        # back on the default, and re-seeded into session state when the setting
        # itself changes so a saved change takes effect without a restart.
        _add_def_ccy = str(settings.get("native_currency", "USD") or "USD").upper()
        if _add_def_ccy not in NATIVE_CURRENCIES:
            _add_def_ccy = "USD"
        _add_ccy_idx = list(NATIVE_CURRENCIES).index(_add_def_ccy)
        if st.session_state.get("_add_ccy_setting") != _add_def_ccy:
            # Drop the widget's stored choice rather than assigning to it —
            # index= then supplies the new default, and Streamlit does not warn
            # about a keyed widget being written to from both sides.
            st.session_state["_add_ccy_setting"] = _add_def_ccy
            st.session_state.pop("add_stock_ccy", None)

        with st.form("add_trade", clear_on_submit=True):
            inst   = st.session_state.get("add_inst_type", "Stock")
            n_legs = max(1, int(st.session_state.get("add_num_legs", 1))) if inst != "Stock" else 1

            # ── STOCK ───────────────────────────────────────────────────────
            if inst == "Stock":
                s_ticker = _at_ticker
                with st.container(border=True, key="add_need_fields"):
                    st.caption("● Required to log a trade")
                    c0, c1, c2, c3, c4 = st.columns([0.7, 1, 1, 1, 0.75])
                    stock_side  = c0.selectbox(
                        "Side", ["Long", "Short"], key="add_stock_side",
                        help="Long: bought to open, profits as price rises. "
                             "Short: sold to open, profits as price falls — "
                             "put the stop above the entry.")
                    entry_date  = c1.date_input("Entry Date *")
                    quantity    = c2.number_input("Quantity *", min_value=0.0, step=1.0, format="%.4f", value=None,
                                                  help="Fractional shares are supported (e.g. 2.5).")
                    entry_price = c3.number_input("Entry Price *", min_value=0.0, step=0.01, format="%.4f", value=None)
                    add_ccy = c4.selectbox(
                        "Currency",
                        options=list(NATIVE_CURRENCIES),
                        index=_add_ccy_idx,
                        format_func=lambda c: f"{currency_symbol(c)}  {c}",
                        key="add_stock_ccy",
                        help=(
                            "The currency you are typing prices in — entry, stop, and exit. "
                            f"Defaults to {_add_def_ccy} (Settings → 🎨 Display → Multi-Currency); change it "
                            "here for a one-off trade. "
                            "Anything other than USD is converted at that date's FX rate and "
                            "stored in USD, so every stat stays comparable across currencies."
                        ),
                    )
                    st.caption(
                        "Prices below use the selected currency; they are stored in USD "
                        "at the entry- and exit-date FX rate."
                    )
                    st.markdown("**Stop Loss**")
                    sc1, sc2 = st.columns([1, 2])
                    stop_enabled = sc1.checkbox("Enabled", value=True)
                    opening_stop = sc2.number_input("Stop Loss", min_value=0.0, step=0.01, format="%.4f", value=None,
                                                    help="Where you'll get out if the trade goes against you. "
                                                         "Stored as the opening stop and copied to the current "
                                                         "stop, which you can move later.")
                    # Trailing stop sits directly under the fixed stop. Inside the
                    # form a checkbox can't show/hide fields until submit, so the
                    # unit and amount are always visible and only used when ticked.
                    _tr0, _tr1, _tr2 = st.columns([1, 1, 1])
                    _trailing_en      = _tr0.checkbox("Trailing Stop", key="add_trailing_en", value=False)
                    _add_trail_type   = _tr1.selectbox("Trail Unit", ["$", "%", "ATR"], key="add_trail_type",
                                                       help="Used only while **Trailing Stop** is ticked.")
                    _add_trail_amount = _tr2.number_input("Trail Amount", min_value=0.0, step=0.01,
                                                          format="%.4f", value=None, key="add_trail_amount",
                                                          help="Distance the stop trails price by — dollars, "
                                                               "percent or ATRs, per Trail Unit. Required while "
                                                               "**Trailing Stop** is ticked.")
                    if not _trailing_en:
                        _add_trail_type, _add_trail_amount = "fixed", None
                    sel_tag_names = st.multiselect("Tags", options=list(tag_name_to_id.keys()))
                c5, c6 = st.columns(2)
                exit_date  = c5.date_input("Exit Date", value=None)
                exit_price = c6.number_input("Exit Price", min_value=0.0, step=0.01, format="%.4f", value=None)
                notes = st.text_area("Notes", height=68, value=_add_plan_note_prefill,
                                     placeholder="Trade thesis, setup, how it played out…")
                with st.expander("Advanced", expanded=False):
                    ca1, ca2 = st.columns(2)
                    stock_account    = ca1.selectbox("Account", options=all_accounts, key="add_stock_acct")
                    stock_commission = ca2.number_input("Commission ($)", min_value=0.0, step=0.01,
                                                        format="%.2f", value=_default_commission, key="add_stock_comm")
                    # Exchange is chosen beside the ticker above, outside the
                    # form, so the live lookup can react to it.
                    stock_exchange = _at_exchange
                    if stock_exchange:
                        st.caption(f"Exchange: **{_EXCHANGE_LABEL.get(stock_exchange, stock_exchange)}** "
                                   "— change it next to the ticker above.")
                    uploaded_files = st.file_uploader(
                        "Attachments", accept_multiple_files=True,
                        type=["png", "jpg", "jpeg", "gif", "pdf", "webp"],
                    )

            # ── OPTION ──────────────────────────────────────────────────────
            elif inst == "Option":
                s_ticker = _at_ticker
                oc1, oc2 = st.columns(2)
                opt_entry_dt  = oc1.date_input("Entry Date *")
                opt_mult      = oc2.number_input("Multiplier", value=100.0, step=1.0, format="%.0f",
                                                 help="Shares per contract (typically 100)")

                _SPREAD_TYPES = ["Vertical", "Straddle", "Strangle", "Iron Condor", "Butterfly", "Calendar", "Custom"]
                opt_spread_type = st.selectbox("Spread Type", ["—"] + _SPREAD_TYPES, key="opt_spread_type") if n_legs > 1 else None

                # Per-leg fields
                leg_sides, leg_qtys, leg_strikes = [], [], []
                leg_exps, leg_types, leg_prices  = [], [], []

                _same_exp = st.session_state.get("opt_same_exp", True) if n_legs > 1 else False
                if _same_exp and n_legs > 1:
                    st.markdown("**Legs**")
                    st.caption("Side · Qty · Strike · C/P · Premium  (shared expiration below)")
                    _global_exp = st.date_input("Expiration (all legs) *", key="opt_global_exp")
                elif n_legs > 1:
                    st.markdown("**Legs**")
                    st.caption("Side · Qty · Strike · Expiration · C/P · Premium")

                for i in range(n_legs):
                    if n_legs > 1:
                        st.markdown(f"*Leg {i+1}*")
                    if _same_exp and n_legs > 1:
                        lc = st.columns([1, 1, 1, 1, 1])
                        leg_sides.append(lc[0].selectbox("Side",     ["Long", "Short"], key=f"leg_{i}_side"))
                        leg_qtys.append( lc[1].number_input("Qty *", min_value=0.0, step=1.0, format="%.0f", value=None, key=f"leg_{i}_qty"))
                        leg_strikes.append(lc[2].number_input("Strike *", min_value=0.0, step=0.5, format="%.2f", value=None, key=f"leg_{i}_strike"))
                        leg_exps.append(_global_exp)
                        leg_types.append( lc[3].selectbox("C/P",     ["Call", "Put"], key=f"leg_{i}_type"))
                        leg_prices.append(lc[4].number_input("Premium *", min_value=0.0, step=0.01, format="%.4f", value=None, key=f"leg_{i}_price"))
                    else:
                        lc = st.columns([1, 1, 1, 2, 1, 1])
                        leg_sides.append(lc[0].selectbox("Side",       ["Long", "Short"], key=f"leg_{i}_side"))
                        leg_qtys.append( lc[1].number_input("Qty *",   min_value=0.0, step=1.0, format="%.0f", value=None, key=f"leg_{i}_qty"))
                        leg_strikes.append(lc[2].number_input("Strike *", min_value=0.0, step=0.5, format="%.2f", value=None, key=f"leg_{i}_strike"))
                        leg_exps.append(  lc[3].date_input("Expiration *", key=f"leg_{i}_exp"))
                        leg_types.append( lc[4].selectbox("C/P",       ["Call", "Put"],   key=f"leg_{i}_type"))
                        leg_prices.append(lc[5].number_input("Premium *", min_value=0.0, step=0.01, format="%.4f", value=None, key=f"leg_{i}_price"))

                oe1, oe2 = st.columns(2)
                opt_exit_dt    = oe1.date_input("Exit Date (all legs)", value=None)
                opt_exit_price = oe2.number_input("Exit Price", min_value=0.0, step=0.01, format="%.4f", value=None)
                sel_tag_names  = st.multiselect("Tags", options=list(tag_name_to_id.keys()), key="add_opt_tags")
                notes = st.text_area("Notes", height=68, value=_add_plan_note_prefill,
                                     placeholder="Trade thesis, setup, how it played out…")
                with st.expander("Advanced", expanded=False):
                    oa1, oa2, oa3 = st.columns(3)
                    opt_account      = oa1.selectbox("Account", options=all_accounts, key="add_opt_acct")
                    opt_commission   = oa2.number_input("Commission ($)", min_value=0.0, step=0.01,
                                                        format="%.2f", value=_options_commission, key="add_opt_comm",
                                                        help="Per-contract rate from Settings. Override as needed.")
                    opt_underlying_px = oa3.number_input("Underlying Price at Entry",
                                                         min_value=0.0, step=0.01, format="%.4f", value=None,
                                                         help="Price of the underlying stock/ETF at the time of entry.")
                uploaded_files = []

            # ── FUTURE ──────────────────────────────────────────────────────
            else:
                s_ticker = _at_ticker
                fc0, fc1, fc2, fc3 = st.columns([0.8, 1, 1, 1])
                fut_side     = fc0.selectbox("Side", ["Long", "Short"], key="add_fut_side",
                                             help="Long: bought to open. Short: sold to open.")
                fut_mult     = fc1.number_input("Multiplier *", value=50.0, step=1.0, format="%.0f",
                                               help="Contract multiplier (ES=50, NQ=20, CL=1000…)")
                quantity     = fc2.number_input("Contracts *", min_value=0.0, step=1.0, format="%.0f", value=None)
                entry_price  = fc3.number_input("Entry Price *", min_value=0.0, step=0.01, format="%.4f", value=None)
                fe1, fe2     = st.columns(2)
                entry_date   = fe1.date_input("Entry Date *")
                exit_date    = fe2.date_input("Exit Date", value=None)
                exit_price   = st.number_input("Exit Price", min_value=0.0, step=0.01, format="%.4f", value=None)
                sel_tag_names = st.multiselect("Tags", options=list(tag_name_to_id.keys()), key="add_fut_tags")
                notes = st.text_area("Notes", height=68, value=_add_plan_note_prefill,
                                     placeholder="Trade thesis, setup, how it played out…")
                with st.expander("Advanced", expanded=False):
                    fa1, fa2 = st.columns(2)
                    fut_account    = fa1.selectbox("Account", options=all_accounts, key="add_fut_acct")
                    fut_commission = fa2.number_input("Commission ($)", min_value=0.0, step=0.01,
                                                      format="%.2f", value=_futures_commission, key="add_fut_comm",
                                                      help="Per-contract rate from Settings. Override as needed.")
                uploaded_files = []

            st.caption("\\* Required  ·  Ctrl+Enter to submit")
            if st.form_submit_button("Save and Log Trade", width='stretch', type="primary"):

                if inst == "Stock":
                    missing = []
                    if not s_ticker.strip():  missing.append("Ticker")
                    if not quantity:          missing.append("Quantity")
                    if not entry_price:       missing.append("Entry Price")
                    if missing:
                        st.error(f"Please fill in: {', '.join(missing)}")
                    elif _exit_before_entry(entry_date, exit_date):
                        st.error(_exit_before_entry_msg(entry_date, exit_date))
                    elif _trailing_en and not _add_trail_amount:
                        st.error("Enter a **Trail Amount** above zero, or untick **Trailing Stop**.")
                    elif (stop_enabled and opening_stop and entry_price
                          and ((stock_side == "Long" and opening_stop >= entry_price)
                               or (stock_side == "Short" and opening_stop <= entry_price))):
                        st.error(
                            f"The stop is on the wrong side for a {stock_side.lower()}: it must be "
                            + ("below" if stock_side == "Long" else "above")
                            + " the entry price. Check **Side** or the **Stop Loss**.")
                    else:
                        try:
                            t       = s_ticker.upper().strip()
                            _stock_side = "short" if stock_side == "Short" else "long"
                            sel_ids = [tag_name_to_id[n] for n in sel_tag_names]
                            # The picker owns the conversion: prices were typed in
                            # _cur_nat, so multiply by that date's USD-per-native rate
                            # to get the USD we store. USD trades keep fx = 1.0 and
                            # are byte-for-byte what they were before this existed.
                            _cur_nat  = add_ccy or "USD"
                            _fx_entry = (get_fx_rate_at_date(_cur_nat, str(entry_date))
                                         if _cur_nat != "USD" else 1.0)
                            # No exit date yet → leave the exit rate NULL rather than
                            # 1.0, so a still-open trade can't be mistaken for one
                            # that converted at parity. The close paths fill it in.
                            if _cur_nat == "USD":
                                _fx_exit = 1.0
                            elif exit_date:
                                _fx_exit = get_fx_rate_at_date(_cur_nat, str(exit_date))
                            else:
                                _fx_exit = None
                            # An exit price with no exit date has no date to price the
                            # conversion off; fall back to the entry rate.
                            _fx_exit_eff = _fx_exit or _fx_entry
                            new_id  = add_trade(
                                entry_date, t,
                                float(quantity), native_to_usd(entry_price, _fx_entry),
                                exit_date,
                                native_to_usd(exit_price, _fx_exit_eff) if exit_price else None,
                                notes or None,
                                stop_enabled,
                                native_to_usd(opening_stop, _fx_entry) if opening_stop else None,
                                sel_ids,
                                instrument_type="stock",
                                side=_stock_side,
                                commission=float(stock_commission) if stock_commission else 0.0,
                                account_name=stock_account,
                                native_currency=_cur_nat,
                                fx_rate_entry=_fx_entry,
                                fx_rate_exit=_fx_exit,
                                trail_type=_add_trail_type,
                                trail_amount=float(_add_trail_amount) if _add_trail_amount else None,
                                exchange=stock_exchange or "",
                                plan_id=_add_plan_id,
                            )
                            for f in (uploaded_files or []):
                                save_attachment(new_id, f)
                            if _cur_nat == "USD":
                                _conf_entry = fmt_price(entry_price)
                            else:
                                # No "$" anywhere in this line: st.markdown treats
                                # a second bare $ as the start of a LaTeX span and
                                # eats everything between the two.
                                _conf_entry = (
                                    f"{currency_symbol(_cur_nat)}{px_num(entry_price)}"
                                    f"  →  {px_num(native_to_usd(entry_price, _fx_entry))} USD"
                                    f"  (rate {_fx_entry:.4f})"
                                )
                            _conf_lines = [
                                f"- **Side:** {stock_side}",
                                f"- **Quantity:** {fmt_qty(quantity)}",
                                f"- **Entry:** {_conf_entry} on {fmt_date(entry_date, date_fmt)}",
                            ]
                            if exit_price or exit_date:
                                # Same no-bare-second-$ rule as the entry line above.
                                if _cur_nat == "USD":
                                    _conf_exit = fmt_price(exit_price) if exit_price else "—"
                                elif exit_price:
                                    _conf_exit = (
                                        f"{currency_symbol(_cur_nat)}{px_num(exit_price)}"
                                        f"  →  {px_num(native_to_usd(exit_price, _fx_exit_eff))} USD"
                                        f"  (rate {_fx_exit_eff:.4f})"
                                    )
                                else:
                                    _conf_exit = "—"
                                _conf_lines.append(
                                    f"- **Exit:** {_conf_exit} on "
                                    f"{fmt_date(exit_date, date_fmt) if exit_date else '—'}"
                                )
                            if stop_enabled and opening_stop:
                                _risk_usd = abs(native_to_usd(entry_price, _fx_entry)
                                                - native_to_usd(opening_stop, _fx_entry)) * float(quantity)
                                _risk_ln, _over = _planned_risk_lines(_risk_usd)
                            else:
                                _risk_ln, _over = _planned_risk_lines(None, "no stop loss set")
                            st.session_state["_trade_added"] = {
                                "title": f"{t} added to your log.",
                                "lines": _conf_lines + _risk_ln,
                                "over_risk": _over,
                            }
                            st.rerun()
                        except Exception as _err:
                            st.error(f"Failed to save trade: {_err}")

                elif inst == "Option":
                    if not s_ticker.strip():
                        st.error("Underlying ticker is required.")
                    else:
                        try:
                            t            = s_ticker.upper().strip()
                            sel_ids      = [tag_name_to_id[n] for n in sel_tag_names]
                            leg_group_id = str(uuid.uuid4())[:8] if n_legs > 1 else None
                            added        = 0
                            _opt_premium = 0.0
                            _opt_has_short = False
                            for i in range(n_legs):
                                qty    = leg_qtys[i]
                                strike = leg_strikes[i]
                                price  = leg_prices[i]
                                if not qty or not strike or not price:
                                    continue
                                side     = "short" if leg_sides[i] == "Short" else "long"
                                opt_char = "C" if leg_types[i] == "Call" else "P"
                                leg_lbl  = f"{'Short' if side=='short' else 'Long'} {leg_types[i]} ${strike:.2f}"
                                if side == "short":
                                    _opt_has_short = True
                                else:
                                    _opt_premium += float(qty) * float(price) * float(opt_mult)
                                add_trade(
                                    entry_date     = opt_entry_dt,
                                    ticker         = t,
                                    quantity       = float(qty),
                                    entry_price    = float(price),
                                    exit_date      = opt_exit_dt,
                                    exit_price     = float(opt_exit_price) if opt_exit_price else None,
                                    notes          = notes or None,
                                    stop_enabled   = False,
                                    opening_stop   = None,
                                    tag_ids        = sel_ids,
                                    instrument_type= "option",
                                    expiration     = leg_exps[i],
                                    strike         = float(strike),
                                    option_type    = opt_char,
                                    multiplier     = float(opt_mult),
                                    leg_group      = leg_group_id,
                                    leg_label      = leg_lbl,
                                    side           = side,
                                    spread_type    = (opt_spread_type if opt_spread_type and opt_spread_type != "—" else None),
                                    commission     = float(opt_commission) if opt_commission else 0.0,
                                    underlying_price_at_entry = float(opt_underlying_px) if opt_underlying_px else None,
                                    account_name   = opt_account,
                                    plan_id        = _add_plan_id,
                                )
                                added += 1
                            if added:
                                # A long-only position can't lose more than the premium
                                # paid; anything with a short leg needs the full spread
                                # maths, so it's left unrated.
                                if _opt_has_short:
                                    _risk_ln, _over = _planned_risk_lines(
                                        None, "not calculated for positions with short legs")
                                else:
                                    _risk_ln, _over = _planned_risk_lines(_opt_premium)
                                st.session_state["_trade_added"] = {
                                    "title": f"{t} option added to your log.",
                                    "lines": [
                                        f"- **Legs:** {added}",
                                        f"- **Entry date:** {fmt_date(opt_entry_dt, date_fmt)}",
                                    ] + _risk_ln,
                                    "over_risk": _over,
                                }
                                st.rerun()
                            else:
                                st.error("No valid legs to save — check required fields.")
                        except Exception as _err:
                            st.error(f"Failed to save option trade: {_err}")

                else:  # Future
                    missing = []
                    if not s_ticker.strip(): missing.append("Symbol")
                    if not quantity:         missing.append("Contracts")
                    if not entry_price:      missing.append("Entry Price")
                    if missing:
                        st.error(f"Please fill in: {', '.join(missing)}")
                    elif _exit_before_entry(entry_date, exit_date):
                        st.error(_exit_before_entry_msg(entry_date, exit_date))
                    else:
                        try:
                            t       = s_ticker.upper().strip()
                            sel_ids = [tag_name_to_id[n] for n in sel_tag_names]
                            add_trade(
                                entry_date, t,
                                float(quantity), float(entry_price),
                                exit_date,
                                float(exit_price) if exit_price else None,
                                notes or None,
                                False, None, sel_ids,
                                instrument_type="future",
                                side="short" if fut_side == "Short" else "long",
                                multiplier=float(fut_mult),
                                commission=float(fut_commission) if fut_commission else 0.0,
                                account_name=fut_account,
                                plan_id=_add_plan_id,
                            )
                            _fut_lines = [
                                f"- **Side:** {fut_side}",
                                f"- **Contracts:** {fmt_qty(quantity)}",
                                f"- **Entry:** {fmt_price(entry_price)} on {fmt_date(entry_date, date_fmt)}",
                            ]
                            if exit_price or exit_date:
                                _fut_lines.append(
                                    f"- **Exit:** "
                                    f"{fmt_price(exit_price) if exit_price else '—'} on "
                                    f"{fmt_date(exit_date, date_fmt) if exit_date else '—'}"
                                )
                            st.session_state["_trade_added"] = {
                                "title": f"{t} futures trade added to your log.",
                                "lines": _fut_lines,
                            }
                            st.rerun()
                        except Exception as _err:
                            st.error(f"Failed to save futures trade: {_err}")

    if st.session_state.get("_show_add_trade") and not _just_added and not _just_closed:
        _new_trade_dialog()

    # ── Trade Table ───────────────────────────────────────────────────────────

    trades = _cached_load_trades(st.session_state["_v_trades"])

    def trade_label(row):
        inst = str(row.get("instrument_type") or "stock").capitalize()
        return f"{row['ticker']}  ·  {fmt_date(row['entry_date'], date_fmt)}  ·  {inst}  (ID {row['id']})"

    if trades.empty:
        st.info("No trades yet. Click **➕ New Trade** above to add your first one, "
                "or **📥 Import** to bring them in from a CSV or your broker.")
    else:

        # ── Filter bar ────────────────────────────────────────────────────────

        # The filter row sat flush against the table with nothing to separate it,
        # so it read as part of the page rather than as controls. A tinted panel
        # groups it. Both the shade and the border are neutral translucent grey
        # rather than fixed colours, so it lands correctly on every app theme
        # (and in light mode) instead of only the one it was designed against.
        st.markdown(
            "<style>"
            ".st-key-trade_filters {"
            "  background: rgba(125,140,170,0.10);"
            "  border: 1px solid rgba(125,140,170,0.28);"
            "  border-left: 4px solid rgba(78,142,247,0.75);"
            "  border-radius: 10px;"
            "  padding: 0.75rem 0.9rem 0.35rem 0.9rem;"
            "  margin: 0.35rem 0 0.9rem 0;"
            "}"
            ".tl-filter-head {"
            "  font-size: 0.72rem; font-weight: 700; letter-spacing: 0.06em;"
            "  text-transform: uppercase; opacity: 0.62; margin-bottom: 0.15rem;"
            "}"
            "</style>",
            unsafe_allow_html=True,
        )
        _filter_box = st.container(key="trade_filters")
        _filter_box.markdown("<div class='tl-filter-head'>🔎 Filters</div>",
                             unsafe_allow_html=True)

        fr1c1, fr1c2, fr1c3 = _filter_box.columns(3)
        ticker_filter = fr1c1.multiselect("Ticker",
                            options=sorted(trades["ticker"].dropna().unique()),
                            placeholder="All tickers", key="filter_ticker")
        status_filter = fr1c2.selectbox("Status",        ["All", "Open", "Closed"], key="filter_status")
        pnl_filter    = fr1c3.selectbox("Winners/Losers", ["All", "Profit (+)", "Loss (-)"], key="filter_pnl")

        fr2c1, fr2c2, fr2c3, fr2c4 = _filter_box.columns([1, 1, 1, 0.45])
        tag_filter   = fr2c1.multiselect("Tags (any match)",
                            options=sorted(tag_name_to_id.keys(), key=str.lower), placeholder="All tags", key="filter_tags")
        date_col_sel = fr2c2.selectbox("Filter date", ["Entry Date", "Exit Date"], key="filter_date_col")
        date_range   = fr2c3.date_input("Date range", key="filter_date_range")
        fr2c4.markdown("<div style='margin-top:1.6rem'></div>", unsafe_allow_html=True)
        # Reset must run as an on_click callback: callbacks fire before the rerun
        # instantiates the filter widgets, so writing their keys is allowed there.
        def _reset_filters():
            for _fk, _fv in _FILTER_DEFAULTS.items():
                st.session_state[_fk] = _fv
        fr2c4.button("↺ Reset", key="reset_filters", help="Reset all filters to defaults",
                     width='stretch', on_click=_reset_filters)

        # ── Apply filters ─────────────────────────────────────────────────────

        filtered = trades.copy()
        if ticker_filter:
            filtered = filtered[filtered["ticker"].isin(ticker_filter)]

        # Compute open/closed mask once; reused throughout display building below
        def _make_is_open_mask(df: pd.DataFrame) -> pd.Series:
            return df["exit_date"].isna()

        if status_filter == "Open":
            _m = _make_is_open_mask(filtered)
            filtered = filtered[_m]
        elif status_filter == "Closed":
            _m = _make_is_open_mask(filtered)
            filtered = filtered[~_m]
        if tag_filter:
            def _has_any_tag(tags_str):
                if not tags_str or pd.isna(tags_str): return False
                return any(t.strip() in tag_filter for t in tags_str.split(","))
            _tag_direct = filtered["tags"].apply(_has_any_tag)
            if "leg_group" in filtered.columns:
                _tag_groups = filtered.loc[
                    _tag_direct & filtered["leg_group"].notna() & (filtered["leg_group"].astype(str) != ""),
                    "leg_group",
                ].unique()
                filtered = filtered[_tag_direct | filtered["leg_group"].isin(_tag_groups)]
            else:
                filtered = filtered[_tag_direct]
        if isinstance(date_range, (list, tuple)) and len(date_range) == 2:
            start, end = pd.Timestamp(date_range[0]), pd.Timestamp(date_range[1])
            col_key    = "entry_date" if date_col_sel == "Entry Date" else "exit_date"
            dcol       = pd.to_datetime(filtered[col_key], errors="coerce")
            filtered   = filtered[(dcol >= start) & (dcol <= end)]

        # Compute mask on the final filtered set (after all row-level filters)
        is_open_mask    = _make_is_open_mask(filtered)

        def _live_eligible_mask(df: pd.DataFrame) -> "pd.Series":
            """True for rows where a live price fetch makes sense.
            Skips options/futures whose expiration is today or in the past — those
            contracts are expired and neither IB nor Yahoo will return a quote."""
            _open = _make_is_open_mask(df)
            if "expiration" not in df.columns:
                return _open
            _exp = pd.to_datetime(df["expiration"], errors="coerce")
            _has_exp = _exp.notna()
            _expired = _has_exp & (_exp.dt.normalize() < pd.Timestamp.today().normalize())
            return _open & ~_expired

        # Build live tickers for display (filtered view)
        live_ticker_ser  = _live_ticker_series(filtered)
        _eligible_mask   = _live_eligible_mask(filtered)
        # Fetch prices for ALL open positions (not just the filtered subset) so
        # the cache is complete regardless of which filters are currently active.
        _all_live_ser    = _live_ticker_series(trades)
        _all_elig_mask   = _live_eligible_mask(trades)
        live_symbols     = tuple(_all_live_ser[_all_elig_mask].dropna().unique())

        _n_live = len(live_symbols)
        if _n_live > 0 and st.session_state.get("_live_prices_loaded"):
            _est_s = max(2, _n_live // 6)
            _load_msg = (
                f"Fetching live prices for {_n_live} open position(s)…"
                + (f"  ·  large portfolios may take ~{_est_s}–{_est_s * 2}s on first load"
                   if _n_live > 15 else "")
            )
            with st.spinner(_load_msg):
                live_data = get_live_data(live_symbols)
                # Compute option greeks once, here, from the freshly-loaded prices —
                # NOT on every rerun (avoids repeated network round-trips and any
                # per-contract IB market-data blocking).
                try:
                    _open_for_greeks = trades[_make_is_open_mask(trades)]
                    st.session_state["_greeks_cache"] = compute_position_greeks(
                        _open_for_greeks, live_data
                    )
                except Exception:
                    st.session_state["_greeks_cache"] = {}
            # Persist so prices survive navigation away and back
            st.session_state["_live_data_cache"] = live_data
            # Clear flag so subsequent reruns (column changes, etc.) don't re-fetch
            st.session_state["_live_prices_loaded"] = False
        else:
            live_data = st.session_state.get("_live_data_cache", {})

        if pnl_filter != "All":
            pnl_vals = filtered.apply(lambda r: _pnl_numeric(r, live_data), axis=1)
            if pnl_filter == "Profit (+)":
                filtered = filtered[pnl_vals[filtered.index] > 0]
                is_open_mask    = _make_is_open_mask(filtered)
                live_ticker_ser = _live_ticker_series(filtered)
            elif pnl_filter == "Loss (-)":
                filtered = filtered[pnl_vals[filtered.index] < 0]
                is_open_mask    = _make_is_open_mask(filtered)
                live_ticker_ser = _live_ticker_series(filtered)

        # ── View toggle (Positions / Trades) + expand legs ────────────────────

        # Persist the view toggles across reruns. Sidebar actions like "Refresh
        # live prices" call st.rerun() before these widgets are instantiated, so
        # Streamlit drops their widget-keyed state — which made "Group by ticker"
        # snap back to off on a refetch. We mirror each toggle into a plain
        # (non-widget) key and restore it only when the widget key was dropped, so a
        # normal toggle click is never clobbered but an aborted rerun no longer
        # loses the choice. (Passing value= alongside key= is also avoided — it
        # triggers Streamlit's "value set via Session State API" warning.)
        for _tk in ("_positions_view", "_expand_legs"):
            _pk = _tk + "_persist"
            if _pk not in st.session_state:
                # Grouping by ticker is the default view; expanded legs are not.
                st.session_state[_pk] = _tk == "_positions_view"
            if _tk not in st.session_state:
                st.session_state[_tk] = st.session_state[_pk]

        _grp_col1, _grp_col2, _grp_col3 = st.columns([2, 2, 4])
        _positions_view = _grp_col1.toggle(
            "Group by ticker",
            key="_positions_view",
            help=(
                "**On** (default) — aggregates all open trades for the same ticker into one row "
                "showing total quantity, weighted-average cost, and consolidated P&L. "
                "Click any row to drill down into individual tax lots and dividends.\n\n"
                "**Off** — shows every trade entry as its own row."
            ),
        )
        _expand_legs = _grp_col2.toggle(
            "Expand individual legs",
            key="_expand_legs",
            help="When off, spread/roll legs are collapsed into one aggregated row per group. Toggle on to see all legs.",
        )
        # Mirror the live values back into the persist keys for the next rerun.
        st.session_state["_positions_view_persist"] = _positions_view
        st.session_state["_expand_legs_persist"]    = _expand_legs
        # The grouped view only aggregates open trades, so with Closed/All selected
        # it would hide every closed trade. Fall back to the per-trade table there.
        if _positions_view and status_filter != "Open":
            _positions_view = False
            _grp_col3.caption("Group by ticker covers open positions only — "
                              "showing individual trades for this status filter.")

        # ── Column selector ────────────────────────────────────────────────────

        import json as _json
        _raw_presets = get_setting("col_presets", "{}")
        try:
            _custom_presets: dict = _json.loads(_raw_presets)
        except Exception:
            _custom_presets = {}

        # Seed the visible-columns selection once per session so the multiselect is
        # driven purely by session_state (no `default=` param). Passing both a
        # default and a key that's already in session_state triggers Streamlit's
        # "value set via Session State API" warning and can drop the user's custom
        # column view on rerun (e.g. after the Refresh Live Prices button).
        if "visible_cols" not in st.session_state:
            _saved_vc = get_setting("col_order")
            _vc0 = _json.loads(_saved_vc) if _saved_vc else list(DEFAULT_COLS)
            _vc0 = [c for c in _vc0 if c in ALL_COLS] or list(DEFAULT_COLS)
            st.session_state["visible_cols"] = _vc0

        # Apply a deferred column removal here — BEFORE the multiselect widget is
        # instantiated (Streamlit forbids mutating a widget's state afterwards).
        # Same deferral as the removal below: visible_cols is a widget, so its
        # state can only be rewritten before the widget is instantiated.
        if st.session_state.pop("_col_restore_pending", False):
            st.session_state["visible_cols"] = list(DEFAULT_COLS)
            st.session_state["col_order"]    = list(DEFAULT_COLS)

        _rm_pending = st.session_state.pop("_col_remove_pending", None)
        if _rm_pending:
            st.session_state["visible_cols"] = [
                c for c in st.session_state.get("visible_cols", []) if c != _rm_pending
            ]
            if "col_order" in st.session_state:
                st.session_state["col_order"] = [
                    c for c in st.session_state["col_order"] if c != _rm_pending
                ]

        # One popover for every column control. The order list needs the
        # final column order, which is worked out below the multiselect, so the
        # popover is kept as a container and re-entered further down.
        col_pop, _ = st.columns([1, 5])
        with col_pop:
            _cols_pop = st.popover("⚙️  Columns")
            with _cols_pop:
                # ── Built-in presets ───────────────────────────────────────
                _pr1, _pr2, _pr3 = st.columns(3)
                if _pr1.button("Stock", key="preset_stock", width='stretch'):
                    st.session_state["visible_cols"] = list(PRESET_STOCK)
                    st.session_state["col_order"]    = list(PRESET_STOCK)
                    st.rerun()
                if _pr2.button("Options", key="preset_options", width='stretch'):
                    st.session_state["visible_cols"] = list(PRESET_OPTIONS)
                    st.session_state["col_order"]    = list(PRESET_OPTIONS)
                    st.rerun()
                if _pr3.button("Default", key="preset_default", width='stretch'):
                    st.session_state["visible_cols"] = list(DEFAULT_COLS)
                    st.session_state["col_order"]    = list(DEFAULT_COLS)
                    st.rerun()

                # ── Saved custom presets ───────────────────────────────────
                if _custom_presets:
                    st.caption("Saved presets — click to apply · 💾 update · ✕ delete")
                    for _pname, _pcols in list(_custom_presets.items()):
                        _pb_col, _pu_col, _pd_col = st.columns([5, 1, 1])
                        if _pb_col.button(_pname, key=f"preset_custom_{_pname}", width='stretch'):
                            st.session_state["visible_cols"] = list(_pcols)
                            st.session_state["col_order"]    = list(_pcols)
                            st.rerun()
                        if _pu_col.button("💾", key=f"preset_upd_{_pname}", width='stretch',
                                          help=f"Overwrite “{_pname}” with the current columns & order"):
                            _co_now = st.session_state.get(
                                "col_order", st.session_state.get("visible_cols", DEFAULT_COLS))
                            _custom_presets[_pname] = list(_co_now)
                            set_setting("col_presets", _json.dumps(_custom_presets))
                            st.toast(f"Updated preset “{_pname}”.", icon="💾")
                            st.rerun()
                        if _pd_col.button("✕", key=f"preset_del_{_pname}", width='stretch',
                                          help=f"Delete “{_pname}”"):
                            del _custom_presets[_pname]
                            set_setting("col_presets", _json.dumps(_custom_presets))
                            st.rerun()

                # ── Column multiselect ─────────────────────────────────────
                visible_cols = st.multiselect("Visible columns", options=ALL_COLS,
                                              key="visible_cols")

                # ── Save current selection as new preset ───────────────────
                st.caption("Save current selection as preset")
                _sv1, _sv2 = st.columns([3, 1])
                _new_preset_name = _sv1.text_input("Preset name", label_visibility="collapsed",
                                                   placeholder="Preset name…", key="new_preset_name")
                if _sv2.button("Save", key="btn_save_preset", width='stretch'):
                    if _new_preset_name.strip():
                        # Save using current col_order so the preset preserves order
                        _co_now = st.session_state.get("col_order", st.session_state.get("visible_cols", DEFAULT_COLS))
                        _custom_presets[_new_preset_name.strip()] = list(_co_now)
                        set_setting("col_presets", _json.dumps(_custom_presets))
                        st.rerun()


        # ── Column order tracking ──────────────────────────────────────────────
        # Multiselect always returns values in ALL_COLS order, so track insertion
        # order separately: newly-added columns append to the end.
        if "col_order" not in st.session_state:
            _saved_co = get_setting("col_order")
            st.session_state["col_order"] = (
                _json.loads(_saved_co)
                if _saved_co else list(st.session_state.get("visible_cols", DEFAULT_COLS))
            )
        _cur_vis_set  = set(st.session_state.get("visible_cols", DEFAULT_COLS))
        _cur_vis_list = st.session_state.get("visible_cols", DEFAULT_COLS)
        _col_order    = st.session_state["col_order"]
        # Retain existing order; append any newly-selected columns at the end
        _col_order = [c for c in _col_order if c in _cur_vis_set] + \
                     [c for c in _cur_vis_list if c not in _col_order]
        st.session_state["col_order"] = _col_order

        # Every change is saved straight away. visible_cols is widget state, and
        # Streamlit drops it whenever the Journal isn't drawn (another page, a log
        # switch), after which it is re-seeded from this setting — so a layout
        # that lived only in session state snapped back to the old default.
        if "_col_order_saved" not in st.session_state:
            st.session_state["_col_order_saved"] = (
                get_setting("col_order") or _json.dumps(list(DEFAULT_COLS)))
        _co_json = _json.dumps(_col_order)
        if _co_json != st.session_state.get("_col_order_saved"):
            if _col_order:   # never save an empty table as the startup view
                set_setting("col_order", _co_json)
            st.session_state["_col_order_saved"] = _co_json

        # ── Column order (bottom of the Columns popover) ─────────────────────────
        if len(_col_order) >= 1:
            with _cols_pop:
                st.divider()
                st.caption("**Order** — ↑ / ↓ to reorder · ✕ to remove a column.")
                for _ci, _cn in enumerate(_col_order):
                    _rca, _rcb, _rcc, _rcd = st.columns([6, 0.7, 0.7, 0.7])
                    _rca.write(_cn)
                    if _ci > 0 and _rcb.button("↑", key=f"_co_up_{_ci}", help="Move up"):
                        _col_order[_ci - 1], _col_order[_ci] = _col_order[_ci], _col_order[_ci - 1]
                        st.session_state["col_order"] = _col_order
                        st.rerun()
                    if _ci < len(_col_order) - 1 and _rcc.button("↓", key=f"_co_dn_{_ci}", help="Move down"):
                        _col_order[_ci], _col_order[_ci + 1] = _col_order[_ci + 1], _col_order[_ci]
                        st.session_state["col_order"] = _col_order
                        st.rerun()
                    if len(_col_order) > 1 and _rcd.button("✕", key=f"_co_rm_{_ci}",
                                                           help=f"Remove “{_cn}”"):
                        # Defer the mutation — visible_cols is a widget already
                        # instantiated above; apply it at the top of the next run.
                        st.session_state["_col_remove_pending"] = _cn
                        st.rerun()
                st.caption("Your columns and their order are saved as you change them.")

        vis = _col_order

        # Clearing the last column leaves a table with nothing in it, and the
        # order list hides itself at zero columns — so the only way back
        # is the Columns popover, which is not obvious mid-mess. Offer the door.
        if not vis:
            st.info("No columns are selected, so the table below is empty. "
                    "Pick some in **⚙️ Columns**, or start again from the default set.")
            if st.button("↺  Restore default columns", key="restore_default_cols"):
                st.session_state["_col_restore_pending"] = True
                st.rerun()

        # ── Lazy metadata ──────────────────────────────────────────────────────

        needs_meta = any(c in vis for c in ["Sector", "Industry", "Beta", "Correlation", "Stop Dist ATR"])
        if needs_meta and not filtered.empty:
            # Only underlying tickers (not OCC symbols) for metadata
            meta_tickers = tuple(filtered["ticker"].dropna().unique())
            metadata = get_ticker_metadata(meta_tickers) if meta_tickers else {}
        else:
            metadata = {}

        # ── Option greeks (computed once at price-load, mapped from cache here) ──
        # Signed position greeks → spread groups aggregate by simple summation.
        if ("Delta" in vis or "Theta" in vis) and not filtered.empty and "id" in filtered.columns:
            _gc = st.session_state.get("_greeks_cache", {})
            if _gc:
                _idser = filtered["id"]
                filtered["_delta_pos"] = _idser.map(
                    lambda i: (_gc.get(int(i)) or {}).get("delta") if pd.notna(i) else None
                )
                filtered["_theta_pos"] = _idser.map(
                    lambda i: (_gc.get(int(i)) or {}).get("theta") if pd.notna(i) else None
                )

        # ── Build display DataFrame ────────────────────────────────────────────

        def _fmt_stop(row):
            if not row["stop_enabled"]:
                return "No Stop"
            val = row["current_stop"] if row["current_stop"] is not None else row["opening_stop"]
            return fmt_price(val) if val is not None else "—"

        # Sort spread legs together (same leg_group adjacent), then by entry date
        if "leg_group" in filtered.columns:
            _tmp = filtered.copy()
            _tmp["_grp_sort"] = _tmp["leg_group"].fillna("").astype(str)
            _strike_col = _tmp["strike"] if "strike" in _tmp.columns else pd.Series(0, index=_tmp.index)
            _tmp = _tmp.assign(_strike_sort=_strike_col.fillna(0))
            filtered = _tmp.sort_values(
                ["_grp_sort", "entry_date", "_strike_sort"], na_position="last"
            ).drop(columns=["_grp_sort", "_strike_sort"]).reset_index(drop=True)
            # reset_index changes the integer index — recompute positional masks
            is_open_mask    = _make_is_open_mask(filtered)
            live_ticker_ser = _live_ticker_series(filtered)

        # Empty filtered set — e.g. Status=Open when every trade in the log is
        # closed. The display-table build below assumes at least one row:
        # DataFrame.apply(axis=1) returns a frame (not a Series) on empty input,
        # which breaks the column assignments. Show a clear message and skip the
        # table instead of crashing on what is a perfectly normal, empty view.
        if filtered.empty:
            _pre_agg_filtered = filtered.copy()  # Bulk Actions below references this
            _n_open   = int(trades["exit_date"].isna().sum())
            _n_closed = int(trades["exit_date"].notna().sum())
            if status_filter == "Open" and _n_open == 0 and _n_closed:
                st.info(
                    f"No open trades to show — all {_n_closed} trade"
                    f"{'s' if _n_closed != 1 else ''} in your log are closed. "
                    "Switch the **Status** filter above to “All” or “Closed” to see them."
                )
            else:
                st.info(
                    "No trades match the current filters. "
                    "Adjust them above, or click ↺ Reset to clear all filters."
                )
        else:
            display = filtered.copy()
            display["Status"] = np.where(is_open_mask, "Open", "Closed")
            display["Stop Loss"] = display.apply(_fmt_stop, axis=1)
            display["Instrument"] = display["instrument_type"].apply(
                lambda v: {"stock": "Stock", "option": "Option", "future": "Future"}.get(str(v or "stock").lower(), "Stock")
            )
            # Vectorised P&L: map live tickers → prices, then compute in one pass
            # Per row, not per ticker: a foreign trade is marked in its own currency
            # against its own entry rate (see _live_mark_usd).
            _live_prices_ser = filtered.apply(lambda r: _live_mark_usd(r, live_data), axis=1)
            _qty   = pd.to_numeric(filtered["quantity"],    errors="coerce")
            _ep    = pd.to_numeric(filtered["entry_price"], errors="coerce")
            _xp    = pd.to_numeric(filtered["exit_price"],  errors="coerce")
            _mult  = pd.to_numeric(filtered["multiplier"],  errors="coerce").fillna(1.0)
            _sign  = np.where(filtered["side"].fillna("long").str.lower() == "short", -1.0, 1.0)
            _price = np.where(is_open_mask, _live_prices_ser.to_numpy(dtype=object), _xp.to_numpy(dtype=object))
            _price_num = pd.to_numeric(pd.Series(_price, index=filtered.index), errors="coerce")
            _raw   = (_price_num - _ep) * _qty * _mult * pd.Series(_sign, index=filtered.index)
            _valid = _qty.notna() & _ep.notna() & _price_num.notna()
            # Include dividends in P&L. For open trades with a live price, add to price-based
            # P&L. For open trades with no price yet, show dividends alone so the cost-basis
            # reduction is always visible (rather than hidden behind "—").
            _div_ids = filtered["id"].tolist()
            if _div_ids:
                _div_map_pnl = load_dividends_for_trades(_div_ids)
                _div_by_id   = {tid: sum(d.get("total_amount") or 0 for d in divs)
                                for tid, divs in _div_map_pnl.items()}
                _div_series  = filtered["id"].map(_div_by_id).fillna(0.0)
            else:
                _div_series = pd.Series(0.0, index=filtered.index)
            display["_pnl_num"] = np.where(
                _valid.values,
                _raw.values + _div_series.values,
                np.where(_div_series.values > 0, _div_series.values, np.nan),
            )

            display = display.rename(columns={
                "id":           "Trade ID",
                "entry_date":   "Entry Date",
                "ticker":       "Ticker",
                "quantity":     "Quantity",
                "entry_price":  "Entry Price",
                "exit_date":    "Exit Date",
                "exit_price":   "Exit Price",
                "tags":         "Tags",
                "notes":        "Notes",
                "opening_stop": "Opening Stop",
                "current_stop": "Current Stop",
            })

            display["Trade ID"]       = display["Trade ID"].astype(str)
            display["Entry Date"]     = filtered["entry_date"].apply(lambda v: fmt_date(v, date_fmt))
            display["Exit Date"]      = filtered["exit_date"].apply(lambda v: fmt_date(v, date_fmt))
            # Adjust displayed entry price (cost basis) by total dividends received per share
            _adj_ep_vals = np.where(
                (_qty.values > 0) & (_div_series.values > 0),
                _ep.values - _div_series.values / _qty.values,
                _ep.values,
            )
            display["Entry Price"] = [fmt_price(v) if pd.notna(v) else "—" for v in _adj_ep_vals]
            # Shorts show a negative quantity (-100) so the side is readable at a glance.
            _qty_sign = (
                filtered["side"].map(lambda s: -1 if str(s).lower() == "short" else 1)
                if "side" in filtered.columns else pd.Series(1, index=filtered.index)
            )
            display["Quantity"]       = (filtered["quantity"] * _qty_sign).apply(fmt_qty)
            display["Exit Price"]     = np.where(is_open_mask, "", filtered["exit_price"].apply(fmt_price))
            display["Live Price"]     = np.where(
                is_open_mask,
                # Foreign trades show the quote in their own currency (₩71,200,
                # A$0.52), the price their P&L is marked at.
                filtered.apply(
                    lambda r: (lambda nq: f"{currency_symbol(trade_currency(r))}{px_num(nq[0])}" if nq
                               else fmt_price((live_data.get(_get_live_ticker(r)) or {}).get("price")))
                              (_native_quote(r, live_data)), axis=1),
                "—",
            )
            display["P&L"]            = display["_pnl_num"].apply(fmt_pnl)

            # ── Native currency columns (only when currency mode is on) ────────────
            # Each trade stores the currency its prices were typed in, so a mixed
            # book renders every row in its own money rather than forcing one
            # global currency onto all of them. USD rows show "—" — there is
            # nothing to convert.
            _fx_mode = settings.get("currency_mode", "0") == "1"
            if _fx_mode:
                _ccys_held = sorted({
                    c for c in (filtered["native_currency"].dropna().astype(str).str.upper().unique()
                                if "native_currency" in filtered.columns else [])
                    if c in NATIVE_CURRENCIES and c != "USD"
                })
                _live_fx_by_ccy = {c: get_fx_rate(c) for c in _ccys_held}

                def _exit_fx(row, ccy):
                    """Rate to value a closed row at: the one stamped when it closed,
                    else today's — a trade closed before the exit side converted has
                    no stamped rate, and today's beats silently reporting parity."""
                    v = row.get("fx_rate_exit")
                    if v is None or (isinstance(v, float) and pd.isna(v)):
                        return _live_fx_by_ccy.get(ccy)
                    return float(v)

                def _native_pnl(row):
                    ccy = trade_currency(row)
                    if ccy == "USD":
                        return "—"
                    pnl_usd = row.get("_pnl_num")
                    if pnl_usd is None or pd.isna(pnl_usd):
                        return "—"
                    if _is_open(row):
                        # The rate the USD P&L was converted at, so this undoes it exactly
                        _nq = _native_quote(row, live_data)
                        fx  = _nq[1] if _nq else _live_fx_by_ccy.get(ccy)
                    else:
                        fx  = _exit_fx(row, ccy)
                    val = usd_to_native(pnl_usd, fx)
                    return f"{currency_symbol(ccy)}{val:+,.2f}" if val is not None else "—"

                def _native_entry(row):
                    ccy = trade_currency(row)
                    if ccy == "USD":
                        return "—"
                    ep, qty = row.get("entry_price"), row.get("quantity")
                    if not ep or not qty:
                        return "—"
                    mult = float(row.get("multiplier") or 1.0)
                    val  = usd_to_native(float(ep) * float(qty) * mult, row.get("fx_rate_entry"))
                    return f"{currency_symbol(ccy)}{val:,.2f}" if val is not None else "—"

                def _native_exit(row):
                    ccy = trade_currency(row)
                    if ccy == "USD" or _is_open(row):
                        return "—"
                    xp, qty = row.get("exit_price"), row.get("quantity")
                    if not xp or not qty:
                        return "—"
                    mult = float(row.get("multiplier") or 1.0)
                    val  = usd_to_native(float(xp) * float(qty) * mult, _exit_fx(row, ccy))
                    return f"{currency_symbol(ccy)}{val:,.2f}" if val is not None else "—"

                display["P&L (Native)"]    = filtered.apply(_native_pnl,   axis=1)
                display["Entry (Native)"]  = filtered.apply(_native_entry,  axis=1)
                display["Exit (Native)"]   = filtered.apply(_native_exit,   axis=1)
                display["FX Rate Entry"]   = filtered["fx_rate_entry"].apply(
                    # Significant figures, not fixed decimals: a won or yen rate
                    # (0.000695 USD) would show as 0.0007 or 0.0000 at .4f.
                    lambda v: f"{float(v):.6g}" if v and not pd.isna(v) else "—"
                )

            display["Position Value"] = filtered.apply(
                lambda r: fmt_price(r["quantity"] * r["entry_price"] * (r.get("multiplier") or 1.0))
                          if r["quantity"] and r["entry_price"] else "—", axis=1
            )
            display["Opening Stop"] = filtered["opening_stop"].apply(fmt_price)
            def _fmt_current_stop(row):
                cs  = row.get("current_stop")
                tt  = str(row.get("trail_type") or "fixed")
                ta  = row.get("trail_amount")
                lbl = fmt_price(cs) if cs is not None else "—"
                if tt != "fixed" and ta and not pd.isna(ta):
                    lbl += f" ▲{ta}{tt}"
                return lbl
            if "trail_type" in filtered.columns:
                display["Current Stop"] = filtered.apply(_fmt_current_stop, axis=1)
            else:
                display["Current Stop"] = filtered["current_stop"].apply(fmt_price)

            # ── Optional columns ───────────────────────────────────────────────────

            if "Days in Trade" in vis:
                _entry_dt  = pd.to_datetime(filtered["entry_date"], errors="coerce")
                _exit_dt   = pd.to_datetime(filtered["exit_date"],  errors="coerce")
                _days_open = (today_ts - _entry_dt).dt.days.astype("Int64")
                _days_held = (_exit_dt - _entry_dt).dt.days.astype("Int64")
                display["Days in Trade"] = np.where(
                    is_open_mask,
                    _days_open.where(_days_open.notna(), other=pd.NA).astype(str).replace("<NA>", "—"),
                    _days_held.where(_days_held.notna(), other=pd.NA).astype(str).replace("<NA>", "—"),
                )

            if "Entry Value" in vis:
                display["Entry Value"] = filtered.apply(
                    lambda r: fmt_price(r["quantity"] * r["entry_price"] * (r.get("multiplier") or 1.0))
                              if r["quantity"] and r["entry_price"] else "—", axis=1
                )

            need_cur_val = any(c in vis for c in ["Current Value", "% of Account"])
            if need_cur_val:
                _cv_qty  = pd.to_numeric(filtered["quantity"], errors="coerce")
                _cv_live = _live_prices_ser  # already computed above
                _cv_xp   = pd.to_numeric(filtered["exit_price"], errors="coerce")
                _cv_px   = np.where(is_open_mask, _cv_live, _cv_xp)
                _cv_px_s = pd.to_numeric(pd.Series(_cv_px, index=filtered.index), errors="coerce")
                filtered["_cur_val"] = np.where(_cv_qty.notna() & _cv_px_s.notna(),
                                                _cv_qty * _cv_px_s * _mult, np.nan)

            if "Current Value" in vis:
                display["Current Value"] = filtered["_cur_val"].apply(fmt_price)

            if "% of Account" in vis:
                # Options: size by *max risk* (worst-case loss at expiration) as % of
                # account. Stocks/other: size by current market value.
                def _pct_of_account(r):
                    if not (acct_bal > 0):
                        return "—"
                    if row_is_option(r):
                        mr = option_legs_max_risk([{
                            "type": r.get("option_type"), "strike": r.get("strike"),
                            "side": r.get("side"),        "qty":    r.get("quantity"),
                            "mult": r.get("multiplier"),  "entry_price": r.get("entry_price"),
                        }])
                        if mr is None:
                            return "∞"          # unbounded (naked short call)
                        return fmt_pct(mr / acct_bal * 100)
                    if pd.notna(r.get("_cur_val")):
                        return fmt_pct(r["_cur_val"] / acct_bal * 100)
                    return "—"
                display["% of Account"] = filtered.apply(_pct_of_account, axis=1)

            if "Ann. P&L" in vis:
                _ap_pnl    = pd.to_numeric(display["_pnl_num"], errors="coerce")
                _ap_entry  = pd.to_datetime(filtered["entry_date"], errors="coerce")
                _ap_exit   = pd.to_datetime(filtered["exit_date"],  errors="coerce")
                _ap_days   = np.where(is_open_mask,
                                      (today_ts - _ap_entry).dt.days,
                                      (_ap_exit - _ap_entry).dt.days)
                _ap_days_s = pd.to_numeric(pd.Series(_ap_days, index=filtered.index), errors="coerce")
                _ap_ann    = np.where(
                    _ap_pnl.notna() & (_ap_days_s > 0),
                    _ap_pnl / _ap_days_s * 365,
                    np.nan,
                )
                display["Ann. P&L"] = pd.Series(_ap_ann, index=filtered.index).apply(
                    lambda v: fmt_pnl(v) if pd.notna(v) else "—"
                )

            if "Realized P&L $" in vis:
                _rp_raw = (_xp - _ep) * _qty * _mult * pd.Series(_sign, index=filtered.index)
                _rp_valid = ~is_open_mask & _qty.notna() & _ep.notna() & _xp.notna()
                display["Realized P&L $"] = np.where(
                    _rp_valid,
                    _rp_raw.apply(fmt_pnl),
                    "—",
                )

            if "Realized P&L %" in vis:
                _rpct_raw = (_xp - _ep) / _ep * 100 * pd.Series(_sign, index=filtered.index)
                _rpct_valid = ~is_open_mask & _ep.notna() & _xp.notna() & (_ep != 0)
                display["Realized P&L %"] = np.where(
                    _rpct_valid,
                    _rpct_raw.apply(fmt_signed_pct),
                    "—",
                )

            need_urp = any(c in vis for c in ["Unrealized P&L %", "Unrealized Ann. Return %"])
            if need_urp:
                # Dividend-adjusted entry price (per share)
                _urp_adj_ep = pd.Series(
                    np.where(
                        (_qty.values > 0) & (_div_series.values > 0),
                        _ep.values - _div_series.values / _qty.values,
                        _ep.values,
                    ),
                    index=filtered.index,
                )
                _urp_live  = pd.to_numeric(_live_prices_ser, errors="coerce")
                _urp_sign  = pd.Series(_sign, index=filtered.index)
                _urp_valid = is_open_mask & _urp_live.notna() & _urp_adj_ep.notna() & (_urp_adj_ep != 0)
                _urp_raw_pct = np.where(
                    _urp_valid,
                    (_urp_live - _urp_adj_ep) / _urp_adj_ep.abs() * 100 * _urp_sign,
                    np.nan,
                )
                _urp_pct_ser = pd.Series(_urp_raw_pct, index=filtered.index)

            if "Unrealized P&L %" in vis:
                display["Unrealized P&L %"] = _urp_pct_ser.apply(
                    lambda v: fmt_signed_pct(v) if pd.notna(v) else "—"
                )

            if "Unrealized Ann. Return %" in vis:
                _uarp_entry_dt = pd.to_datetime(filtered["entry_date"], errors="coerce")
                _uarp_days     = (today_ts - _uarp_entry_dt).dt.days
                _uarp_ann      = np.where(
                    _urp_valid & (_uarp_days > 0),
                    _urp_raw_pct / _uarp_days * 365,
                    np.nan,
                )
                display["Unrealized Ann. Return %"] = pd.Series(_uarp_ann, index=filtered.index).apply(
                    lambda v: fmt_signed_pct(v) if pd.notna(v) else "—"
                )

            if "Acct P&L %" in vis:
                display["Acct P&L %"] = filtered.apply(
                    lambda r: fmt_signed_pct(display.loc[r.name, "_pnl_num"] / acct_bal * 100)
                              if pd.notna(display.loc[r.name, "_pnl_num"]) and acct_bal > 0 else "—", axis=1
                )

            need_day = any(c in vis for c in ["Day's Change", "Day Change %", "Day P&L", "Day P&L %"])
            if need_day:
                _dc_live  = live_ticker_ser.map(lambda t: live_data.get(t, {}).get("price"))
                _dc_prev  = live_ticker_ser.map(lambda t: live_data.get(t, {}).get("prev_close"))
                _dc_delta = pd.to_numeric(_dc_live, errors="coerce") - pd.to_numeric(_dc_prev, errors="coerce")
                filtered["_day_chg"] = np.where(is_open_mask & _dc_delta.notna(), _dc_delta, np.nan)

            if "Day's Change" in vis:
                display["Day's Change"] = filtered["_day_chg"].apply(lambda v: fmt_pnl(v) if pd.notna(v) else "—")

            if "Day Change %" in vis:
                _dcp_dc   = pd.to_numeric(filtered["_day_chg"], errors="coerce")
                _dcp_prev = pd.to_numeric(_dc_prev, errors="coerce")
                _dcp_pct  = np.where(
                    _dcp_dc.notna() & _dcp_prev.notna() & (_dcp_prev != 0),
                    _dcp_dc / _dcp_prev * 100,
                    np.nan,
                )
                display["Day Change %"] = pd.Series(_dcp_pct, index=filtered.index).apply(
                    lambda v: fmt_signed_pct(v) if pd.notna(v) else "—"
                )

            if "Day P&L" in vis:
                display["Day P&L"] = filtered.apply(
                    lambda r: fmt_pnl(r.get("_day_chg") * r["quantity"] * float(r.get("multiplier") or 1.0))
                              if pd.notna(r.get("_day_chg")) and r["quantity"] else "—", axis=1
                )

            if "Day P&L %" in vis:
                def _day_pnl_pct(row):
                    dc = row.get("_day_chg")
                    qty, ep = row["quantity"], row["entry_price"]
                    if not pd.notna(dc) or not qty or not ep: return "—"
                    entry_val = qty * ep
                    return fmt_signed_pct(dc * qty / entry_val * 100) if entry_val else "—"
                display["Day P&L %"] = filtered.apply(_day_pnl_pct, axis=1)

            need_stop_dist = any(c in vis for c in ["Stop Dist $", "Stop Dist %", "Stop Dist ATR",
                                                     "Locked-in Profit", "Open Risk"])
            if need_stop_dist or "Opening Risk" in vis:
                filtered["_live_p"] = np.where(is_open_mask, _live_prices_ser, np.nan)

            # Compute effective stop: trailing stop level (if trail_type != 'fixed') or current_stop
            def _eff_stop(row):
                tt = str(row.get("trail_type") or "fixed")
                ta = row.get("trail_amount")
                cs = row.get("current_stop")
                if tt == "fixed" or not ta or pd.isna(ta):
                    return cs
                # Trailing — need highest high since entry
                hh = get_highest_high_since(row["ticker"],
                                            str(row["entry_date"])[:10] if row.get("entry_date") else None,
                                            row.get("exchange") or "")
                if hh is None:
                    return cs
                atr = metadata.get(row["ticker"], {}).get("atr14") if metadata else None
                side_val = str(row.get("side") or "long").lower()
                if side_val == "short":
                    # For shorts: trail above the lowest low
                    ll_val = get_highest_high_since(row["ticker"],
                                                    str(row["entry_date"])[:10] if row.get("entry_date") else None,
                                                    row.get("exchange") or "")
                    if tt == "$":
                        return ll_val + float(ta) if ll_val is not None else cs
                    elif tt == "%":
                        return ll_val * (1 + float(ta) / 100) if ll_val is not None else cs
                    elif tt == "ATR":
                        return (ll_val + float(ta) * atr) if ll_val is not None and atr else cs
                else:
                    if tt == "$":
                        return hh - float(ta)
                    elif tt == "%":
                        return hh * (1 - float(ta) / 100)
                    elif tt == "ATR":
                        return (hh - float(ta) * atr) if atr else cs
                return cs

            if need_stop_dist and "trail_type" in filtered.columns:
                filtered["_eff_stop"] = filtered.apply(
                    lambda r: _eff_stop(r) if is_open_mask[filtered.index.get_loc(r.name)] else r.get("current_stop"),
                    axis=1,
                )
            else:
                filtered["_eff_stop"] = filtered["current_stop"]

            if "Locked-in Profit" in vis:
                _lk_cs  = pd.to_numeric(filtered["_eff_stop"],  errors="coerce")
                _lk_ep  = pd.to_numeric(filtered["entry_price"],   errors="coerce")
                _lk_qty = pd.to_numeric(filtered["quantity"],      errors="coerce")
                _lk_mul = pd.to_numeric(filtered["multiplier"],    errors="coerce").fillna(1.0)
                _lk_val = (_lk_cs - _lk_ep) * _lk_qty * _lk_mul
                _lk_ok  = is_open_mask & _lk_cs.notna() & _lk_ep.notna() & _lk_qty.notna()
                display["Locked-in Profit"] = np.where(_lk_ok, _lk_val.apply(fmt_pnl), "—")

            # Computed whether or not the column is shown: the total above the
            # table needs it either way.
            _or_pnl    = pd.to_numeric(display["_pnl_num"], errors="coerce")
            _or_cs     = pd.to_numeric(filtered["_eff_stop"],  errors="coerce")
            _or_ep     = pd.to_numeric(filtered["entry_price"],   errors="coerce")
            _or_qty    = pd.to_numeric(filtered["quantity"],      errors="coerce")
            _or_mul    = pd.to_numeric(filtered["multiplier"],    errors="coerce").fillna(1.0)
            _or_locked = np.where(
                _or_cs.notna() & _or_ep.notna() & _or_qty.notna(),
                (_or_cs - _or_ep) * _or_qty * _or_mul,
                0.0,
            )
            _or_risk = _or_pnl - pd.Series(_or_locked, index=filtered.index)
            _or_ok   = is_open_mask & _or_pnl.notna()
            if "Open Risk" in vis:
                display["Open Risk"] = np.where(_or_ok, _or_risk.apply(fmt_pnl), "—")

            # ── Open Risk total ───────────────────────────────────────────────
            _n_open_shown = int(np.sum(is_open_mask))
            if _n_open_shown:
                _or_total  = float(_or_risk[_or_ok].sum())
                _or_priced = int(np.sum(_or_ok))
                _or_bits   = [f"**Total Open Risk:** {fmt_pnl(_or_total)}"]
                if acct_bal and acct_bal > 0:
                    _or_bits.append(f"{_or_total / acct_bal * 100:.2f}% of account")
                _or_note = f"{_n_open_shown} open trade{'s' if _n_open_shown != 1 else ''}"
                if _or_priced < _n_open_shown:
                    # Name the tickers: in Group by ticker a position with one
                    # unpriced leg (an option beside its stock) still shows a P&L,
                    # so a bare count looks wrong.
                    _or_unpriced = filtered.loc[is_open_mask & ~_or_ok, "ticker"].value_counts()
                    _or_names = ", ".join(
                        f"{_t} ×{_n}" if _n > 1 else str(_t)
                        for _t, _n in sorted(_or_unpriced.items())
                    )
                    _or_note += f" · not counted, no live price: {_or_names}"
                _or_bits.append(_or_note)
                # Escape "$": a second bare $ on one line starts a LaTeX span.
                st.markdown("  ·  ".join(_or_bits).replace("$", r"\$"),
                            help=COLUMN_HELP["Open Risk"] + " Summed over the open trades the filters above show.")

            if "Opening Risk" in vis:
                def _opening_risk(row):
                    qty, ep, os_ = row["quantity"], row["entry_price"], row["opening_stop"]
                    mult = float(row.get("multiplier") or 1.0)
                    return fmt_price(qty * abs(ep - os_) * mult) if qty and ep and os_ else "—"
                display["Opening Risk"] = filtered.apply(_opening_risk, axis=1)

            if "Stop Dist $" in vis:
                display["Stop Dist $"] = filtered.apply(
                    lambda r: fmt_price(r.get("_live_p") - r["_eff_stop"])
                              if pd.notna(r.get("_live_p")) and r["_eff_stop"] is not None else "—", axis=1
                )

            if "Stop Dist %" in vis:
                def _sd_pct(row):
                    lp, cs = row.get("_live_p"), row["_eff_stop"]
                    if not pd.notna(lp) or cs is None or lp == 0: return "—"
                    return fmt_pct((lp - cs) / lp * 100)
                display["Stop Dist %"] = filtered.apply(_sd_pct, axis=1)

            if "Stop Dist ATR" in vis:
                def _sd_atr(row):
                    lp, cs = row.get("_live_p"), row["_eff_stop"]
                    if not pd.notna(lp) or cs is None: return "—"
                    atr = metadata.get(row["ticker"], {}).get("atr14")
                    return fmt_num((lp - cs) / atr) if atr else "—"
                display["Stop Dist ATR"] = filtered.apply(_sd_atr, axis=1)

            # No `if metadata` guard: when the lookup comes back empty these read
            # as "—" on their own, and skipping them instead made the column
            # disappear from the table altogether.
            if "Sector" in vis:
                display["Sector"]      = filtered["ticker"].apply(lambda t: metadata.get(t, {}).get("sector") or "—")
            if "Industry" in vis:
                display["Industry"]    = filtered["ticker"].apply(lambda t: metadata.get(t, {}).get("industry") or "—")
            if "Beta" in vis:
                display["Beta"]        = filtered["ticker"].apply(lambda t: fmt_num(metadata.get(t, {}).get("beta")))
            if "Correlation" in vis:
                display["Correlation"] = filtered["ticker"].apply(
                    lambda t: fmt_num(metadata.get(t, {}).get("correlation_spy"), decimals=3))

            # Options / Futures columns
            if "Contract" in vis:
                display["Contract"] = filtered.apply(_contract_sym, axis=1)
            if "Leg" in vis:
                display["Leg"] = filtered["leg_label"].apply(lambda v: str(v) if v and not pd.isna(v) else "—")
            if "Expiration" in vis:
                display["Expiration"] = filtered["expiration"].apply(lambda v: fmt_date(v, date_fmt) if v and not pd.isna(v) else "—")
            if "Strike" in vis:
                display["Strike"] = filtered["strike"].apply(fmt_price)
            if "Option Type" in vis:
                display["Option Type"] = filtered["option_type"].apply(
                    lambda v: "Call" if str(v or "").upper().startswith("C")
                              else "Put" if str(v or "").upper().startswith("P") else "—"
                )
            if "Multiplier" in vis:
                display["Multiplier"] = filtered["multiplier"].apply(
                    lambda v: fmt_num(float(v)) if v and not pd.isna(v) else "1"
                )
            if "Spread Group" in vis:
                display["Spread Group"] = filtered["leg_group"].apply(
                    lambda v: str(v)[:8] if v and not pd.isna(v) else "—"
                )
            if "Spread Type" in vis:
                display["Spread Type"] = filtered["spread_type"].apply(
                    lambda v: str(v) if v and not pd.isna(v) else "—"
                ) if "spread_type" in filtered.columns else "—"

            if "Underlying" in vis:
                import re as _re
                def _underlying(row):
                    t = str(row.get("ticker") or "")
                    if str(row.get("instrument_type") or "stock").lower() == "option":
                        m = _re.match(r'^([A-Z]{1,6})', t.upper())
                        return m.group(1) if m else t
                    return t
                display["Underlying"] = filtered.apply(_underlying, axis=1)

            if "Delta" in vis:
                display["Delta"] = (
                    filtered["_delta_pos"].apply(lambda v: fmt_num(v, 2) if pd.notna(v) else "—")
                    if "_delta_pos" in filtered.columns else "—"
                )

            if "Theta" in vis:
                display["Theta"] = (
                    filtered["_theta_pos"].apply(lambda v: fmt_num(v, 2) if pd.notna(v) else "—")
                    if "_theta_pos" in filtered.columns else "—"
                )

            if "Commission" in vis:
                display["Commission"] = filtered["commission"].apply(
                    lambda v: fmt_price(float(v)) if v is not None and not pd.isna(v) else "$0.00"
                ) if "commission" in filtered.columns else "$0.00"

            if "Ann. Return %" in vis:
                _arp_pnl   = pd.to_numeric(display["_pnl_num"], errors="coerce")
                _arp_entry = pd.to_datetime(filtered["entry_date"], errors="coerce")
                _arp_exit  = pd.to_datetime(filtered["exit_date"],  errors="coerce")
                _arp_ep    = pd.to_numeric(filtered["entry_price"], errors="coerce")
                _arp_qty   = pd.to_numeric(filtered["quantity"],    errors="coerce")
                _arp_mul   = pd.to_numeric(filtered.get("multiplier", pd.Series(1.0, index=filtered.index)), errors="coerce").fillna(1.0)
                _arp_days  = np.where(is_open_mask,
                                      (today_ts - _arp_entry).dt.days,
                                      (_arp_exit - _arp_entry).dt.days)
                _arp_days_s = pd.to_numeric(pd.Series(_arp_days, index=filtered.index), errors="coerce")
                _arp_cost  = (_arp_ep * _arp_qty * _arp_mul).abs()
                _arp_pct   = np.where(
                    _arp_pnl.notna() & _arp_cost.notna() & (_arp_cost > 0) & (_arp_days_s > 0),
                    _arp_pnl / _arp_cost * 100 / _arp_days_s * 365,
                    np.nan,
                )
                display["Ann. Return %"] = pd.Series(_arp_pct, index=filtered.index).apply(
                    lambda v: fmt_signed_pct(v) if pd.notna(v) else "—"
                )

            # Earnings column — auto-fetch with manual override for open trades
            if "Earnings" in vis:
                _earn_iom = is_open_mask  # close over the precomputed mask
                def _earnings_val(row):
                    manual = row.get("earnings_date")
                    if manual and not pd.isna(manual) and str(manual).strip():
                        return str(manual).strip()
                    if _earn_iom[row.name]:
                        fetched = fetch_next_earnings(row["ticker"])
                        return fetched if fetched else "—"
                    return "—"
                display["Earnings"] = filtered.apply(_earnings_val, axis=1)

            # ── Collapse spread/roll groups (when expand toggle is off) ─────────────

            # Snapshot before aggregation — spread summaries need the full leg data,
            # and the Group-by-ticker view rolls up the per-leg display columns.
            _pre_agg_filtered = filtered.copy()
            _pre_agg_display  = display.copy()

            _group_row_ids: dict[int, list] = {}
            if not _expand_legs:
                # Build aggregated rows for each leg_group / roll_group
                _group_col = "leg_group" if "leg_group" in filtered.columns else None
                _roll_col  = "roll_group" if "roll_group" in filtered.columns else None
                _grouped_ids: set      = set()
                _agg_rows: list        = []
                _agg_member_ids: list  = []  # parallel: member trade IDs for each agg row

                for _gc in [_group_col, _roll_col]:
                    if _gc is None:
                        continue
                    for _grp_key in filtered[_gc].dropna().unique():
                        _grp_mask = filtered[_gc] == _grp_key
                        _grp_rows = display[_grp_mask.values]
                        _grp_filt = filtered[_grp_mask.values]
                        if len(_grp_rows) < 2:
                            continue
                        _grouped_ids.update(_grp_filt.index.tolist())
                        # Aggregate: sum PnL, use first ticker, first entry date
                        _agg_pnl  = _grp_rows["_pnl_num"].dropna().sum()
                        _agg_row  = {c: "—" for c in display.columns}
                        _agg_row["Trade ID"]    = f"[{_gc.replace('_group','')}] {_grp_key}"
                        # Status: open if any leg is still open
                        _any_open = _grp_filt.apply(_is_open, axis=1).any()
                        _agg_row["Status"]      = "Open" if _any_open else "Closed"
                        _agg_row["Ticker"]      = _grp_filt["ticker"].iloc[0]
                        # Instrument: reflect the kind of group
                        _grp_itype = str(_grp_filt["instrument_type"].iloc[0] if "instrument_type" in _grp_filt.columns else "stock").lower()
                        if _gc == "roll_group":
                            _agg_row["Instrument"] = "Option Roll"
                        elif _grp_itype == "option":
                            _agg_row["Instrument"] = "Option Spread"
                        else:
                            _agg_row["Instrument"] = "Spread"
                        _agg_row["Entry Date"]  = _grp_rows["Entry Date"].iloc[0]
                        _agg_row["Exit Date"]   = _grp_rows["Exit Date"].iloc[-1]
                        _agg_row["P&L"]         = fmt_pnl(_agg_pnl)
                        _agg_row["_pnl_num"]    = _agg_pnl
                        # Quantity: for spreads show the number of *spreads* (the per-leg
                        # contract count), which is what traders track — not the leg count,
                        # which is just the structure. Rolls keep the leg count.
                        if _gc == "leg_group":
                            _sp_units = spread_unit_count(_grp_filt["quantity"].tolist())
                            _agg_row["Quantity"] = (
                                fmt_qty(_sp_units) if _sp_units else f"{len(_grp_rows)} legs"
                            )
                        else:
                            _agg_row["Quantity"] = f"{len(_grp_rows)} legs"
                        # Spread Type: stored type wins; otherwise infer from leg structure
                        # so collapsed option spreads still show e.g. "Vertical" / "Iron Condor".
                        if "Spread Type" in _agg_row:
                            _stype_val = None
                            if "spread_type" in _grp_filt.columns and _grp_filt["spread_type"].notna().any():
                                _stype_val = _grp_filt["spread_type"].dropna().iloc[0]
                            if not _stype_val and _grp_itype == "option" and _gc == "leg_group":
                                _stype_val = _detect_spread_type(_grp_filt)
                            _agg_row["Spread Type"] = str(_stype_val) if _stype_val else "—"
                        # Net live price: sum each leg's market price with side polarity
                        if _any_open and live_data:
                            _grp_live_tkrs = live_ticker_ser[_grp_mask]
                            _grp_signs     = np.where(
                                _grp_filt["side"].fillna("long").str.lower() == "short", -1.0, 1.0
                            )
                            _leg_pxs = [
                                float(live_data[sym]["price"]) * sign
                                for sym, sign in zip(_grp_live_tkrs.values, _grp_signs)
                                if sym and live_data.get(sym, {}).get("price") is not None
                            ]
                            if len(_leg_pxs) == len(_grp_filt):
                                _agg_row["Live Price"] = fmt_price(sum(_leg_pxs))

                        # Aggregate position-value columns across legs (net, with side
                        # polarity — consistent with the net Live Price above).
                        _val_signs = np.where(
                            _grp_filt["side"].fillna("long").str.lower() == "short", -1.0, 1.0
                        )
                        # Current Value: net market value of the legs (with side polarity)
                        if "_cur_val" in _grp_filt.columns:
                            _leg_cv = pd.to_numeric(_grp_filt["_cur_val"], errors="coerce").to_numpy()
                            if not np.all(np.isnan(_leg_cv)):
                                _net_cv = float(np.nansum(_leg_cv * _val_signs))
                                _agg_row["Current Value"] = fmt_price(_net_cv)
                        # % of Account: option spreads sized by combined max risk
                        # (worst-case loss across all legs); other groups by net value.
                        if acct_bal > 0:
                            if _grp_itype == "option":
                                _mr = option_legs_max_risk([
                                    {"type": _r.get("option_type"), "strike": _r.get("strike"),
                                     "side": _r.get("side"),        "qty":    _r.get("quantity"),
                                     "mult": _r.get("multiplier"),  "entry_price": _r.get("entry_price")}
                                    for _, _r in _grp_filt.iterrows()
                                ])
                                if _mr is None:
                                    _agg_row["% of Account"] = "∞"
                                elif _mr is not None:
                                    _agg_row["% of Account"] = fmt_pct(_mr / acct_bal * 100)
                            elif "_cur_val" in _grp_filt.columns and not np.all(np.isnan(_leg_cv)):
                                _agg_row["% of Account"] = fmt_pct(_net_cv / acct_bal * 100)
                        # Entry Value: net debit/credit basis across legs
                        _leg_qty  = pd.to_numeric(_grp_filt["quantity"],    errors="coerce").to_numpy()
                        _leg_ep   = pd.to_numeric(_grp_filt["entry_price"], errors="coerce").to_numpy()
                        _leg_mult = pd.to_numeric(_grp_filt["multiplier"],  errors="coerce").fillna(1.0).to_numpy()
                        _leg_ev   = _leg_qty * _leg_ep * _leg_mult
                        if not np.all(np.isnan(_leg_ev)):
                            _agg_row["Entry Value"] = fmt_price(float(np.nansum(_leg_ev * _val_signs)))
                        # Acct P&L % from the summed P&L
                        if acct_bal > 0 and pd.notna(_agg_pnl):
                            _agg_row["Acct P&L %"] = fmt_signed_pct(_agg_pnl / acct_bal * 100)
                        # Days in Trade: legs share an entry date — use the first leg's value
                        if "Days in Trade" in _grp_rows.columns:
                            _agg_row["Days in Trade"] = _grp_rows["Days in Trade"].iloc[0]
                        # Net greeks: sum signed position greeks across legs
                        if "_delta_pos" in _grp_filt.columns:
                            _ds = pd.to_numeric(_grp_filt["_delta_pos"], errors="coerce")
                            if _ds.notna().any():
                                _agg_row["Delta"] = fmt_num(float(_ds.sum()), 2)
                        if "_theta_pos" in _grp_filt.columns:
                            _ts = pd.to_numeric(_grp_filt["_theta_pos"], errors="coerce")
                            if _ts.notna().any():
                                _agg_row["Theta"] = fmt_num(float(_ts.sum()), 2)

                        _agg_rows.append(_agg_row)
                        _agg_member_ids.append(_grp_filt["id"].tolist())

                if _agg_rows or _grouped_ids:
                    # Keep non-grouped rows
                    _non_grp_mask = ~display.index.isin(_grouped_ids)
                    _non_grp_disp = display[_non_grp_mask]
                    _non_grp_count = len(_non_grp_disp)
                    _agg_df       = pd.DataFrame(_agg_rows, columns=display.columns) if _agg_rows else pd.DataFrame(columns=display.columns)
                    display       = pd.concat([_non_grp_disp, _agg_df], ignore_index=True)
                    display["Trade ID"] = display["Trade ID"].astype(str)
                    filtered      = filtered[_non_grp_mask].reset_index(drop=True)
                    # map display index → member trade IDs for each aggregate row
                    _group_row_ids = {
                        _non_grp_count + j: ids for j, ids in enumerate(_agg_member_ids)
                    }
                    is_open_mask  = _make_is_open_mask(filtered)

            # ── Positions view ─────────────────────────────────────────────────────

            if _positions_view:
                # The action bar reads the selection from _bulk_sel_ids; in this
                # view it's the trades under the selected position (set below).
                st.session_state.pop("_bulk_sel_ids", None)
                # Build one aggregated row per ticker (open positions only)
                # Use pre-aggregation data so spread legs aren't invisible here
                _pos_rows = []
                _pos_ticker_ids: dict[str, list[int]] = {}  # ticker → list of trade ids
                _all_open = _pre_agg_filtered[_make_is_open_mask(_pre_agg_filtered)]

                for _tkr, _grp in _all_open.groupby("ticker"):
                    _ids = _grp["id"].tolist()
                    _pos_ticker_ids[_tkr] = _ids
                    # Weighted-average cost from lots if available, else from trades
                    _lots_map = load_lots_for_trades(_ids)
                    _all_lots = [lot for llist in _lots_map.values() for lot in llist]
                    if _all_lots:
                        _trade_side = {
                            int(row["id"]): (-1 if str(row.get("side", "")).lower() == "short" else 1)
                            for _, row in _grp.iterrows()
                        }
                        _open_lots_all = [l for l in _all_lots if l["lot_type"] != "exit"]
                        _exit_lots     = [l for l in _all_lots if l["lot_type"] == "exit"]
                        _signed_lot_qty  = sum(l["quantity"] * _trade_side.get(int(l["trade_id"]), 1) for l in _open_lots_all)
                        _signed_lot_cost = sum(l["quantity"] * _trade_side.get(int(l["trade_id"]), 1) * l["price"] for l in _open_lots_all)
                        # Partial exits reduce the open size but leave the per-share cost basis alone.
                        _signed_exit_qty = sum(l["quantity"] * _trade_side.get(int(l["trade_id"]), 1) for l in _exit_lots)
                        _pos_sign = 1
                        if _signed_lot_qty != 0:
                            _pos_sign  = -1 if (_signed_lot_qty - _signed_exit_qty) < 0 else 1
                            _total_qty = abs(_signed_lot_qty - _signed_exit_qty)
                            _avg_cost  = _signed_lot_cost / _signed_lot_qty
                        else:
                            _total_qty = sum(l["quantity"] for l in _open_lots_all if _trade_side.get(int(l["trade_id"]), 1) == 1)
                            _avg_cost  = (_signed_lot_cost / _total_qty) if _total_qty else 0.0
                        _n_adds     = sum(1 for l in _all_lots if l["lot_type"] == "add")
                    else:
                        _signs      = _grp["side"].map(lambda s: -1 if str(s).lower() == "short" else 1).fillna(1)
                        _signed_qty = (_grp["quantity"].fillna(0) * _signs)
                        _net_qty    = float(_signed_qty.sum())
                        _net_cost   = float((_signed_qty * _grp["entry_price"].fillna(0)).sum())
                        _pos_sign = 1
                        if _net_qty != 0:
                            _pos_sign  = -1 if _net_qty < 0 else 1
                            _total_qty = abs(_net_qty)
                            _avg_cost  = _net_cost / _net_qty
                        else:
                            # Balanced spread: use long-leg qty, net cost as basis
                            _total_qty = float(_grp.loc[_signs == 1, "quantity"].fillna(0).sum())
                            _avg_cost  = (_net_cost / _total_qty) if _total_qty else 0.0
                        _n_adds = 0

                    # Roll the per-leg display columns up to one row per ticker, so
                    # this view shows whatever the column picker has selected.
                    _legs = _pre_agg_display.loc[_grp.index]
                    _pos_row = {"_ids_json": str(_ids)}  # ids as string for drill-down
                    for _pc in dict.fromkeys(["Ticker", *vis]):
                        _vals = _legs[_pc].tolist() if _pc in _legs.columns else []
                        _pos_row[_pc] = _pos_rollup(_pc, _vals)
                    # Trades with different stops: show their weighted stop, not "—".
                    for _sc, _which in (("Opening Stop", "opening"), ("Current Stop", "current"),
                                        ("Stop Loss", "effective")):
                        if _pos_row.get(_sc) == "—" and len(_grp) > 1:
                            _ws = _pos_weighted_stop(_grp, _which)
                            if _ws:
                                _pos_row[_sc] = _ws

                    _leg_pnl = pd.to_numeric(_legs["_pnl_num"], errors="coerce")
                    _pnl_val = float(_leg_pnl.sum()) if _leg_pnl.notna().any() else None
                    _pos_row["_pnl_num"] = _pnl_val
                    _pos_row["Ticker"]   = _tkr
                    _pos_row["Status"]   = "Open"
                    _pos_row["Trade ID"] = str(_ids[0]) if len(_ids) == 1 else f"{len(_ids)} trades"
                    _pos_row["Quantity"]    = fmt_qty(_pos_sign * _total_qty)
                    _pos_row["Entry Price"] = fmt_price(_avg_cost)
                    if "P&L" in vis:
                        _pos_row["P&L"] = fmt_pnl(_pnl_val)
                    if "Entry Date" in vis:
                        _pos_row["Entry Date"] = fmt_date(_grp["entry_date"].dropna().min(), date_fmt)
                    if "Live Price" in vis and _pos_row.get("Live Price", "—") == "—":
                        _live_px = live_data.get(_tkr, {}).get("price")
                        _pos_row["Live Price"] = fmt_price(_live_px) if _live_px else "—"
                    if "Unrealized P&L %" in vis:
                        _ev = float(np.nansum(
                            pd.to_numeric(_grp["quantity"], errors="coerce")
                            * pd.to_numeric(_grp["entry_price"], errors="coerce")
                            * pd.to_numeric(_grp["multiplier"], errors="coerce").fillna(1.0)
                        ))
                        _pos_row["Unrealized P&L %"] = (
                            fmt_signed_pct(_pnl_val / _ev * 100) if _pnl_val is not None and _ev else "—"
                        )
                    _pos_rows.append(_pos_row)

                if not _pos_rows:
                    st.info("No open positions.")
                else:
                    _pos_df = pd.DataFrame(_pos_rows)
                    _pos_display_cols = list(dict.fromkeys(vis)) or ["Ticker"]
                    _pos_event = st.dataframe(
                        _style_table(_pos_df[_pos_display_cols], settings),
                        width='stretch', hide_index=True,
                        column_config=column_help_config(_pos_display_cols, POS_COLUMN_HELP),
                        on_select="rerun", selection_mode="single-row",
                        key="pos_table",
                    )
                    _pos_sel = _pos_event.selection.rows
                    st.caption(f"{len(_pos_rows)} open position{'s' if len(_pos_rows) != 1 else ''}"
                               + (" · click a row to drill down" if not _pos_sel else ""))

                    # ── Drill-down panel ──────────────────────────────────────────
                    if _pos_sel:
                        _sel_pos_row  = _pos_df.iloc[_pos_sel[0]]
                        _sel_ticker   = _sel_pos_row["Ticker"]
                        _sel_ids      = _pos_ticker_ids.get(_sel_ticker, [])
                        st.session_state["_bulk_sel_ids"] = [int(i) for i in _sel_ids]

                        st.markdown(f"#### 🔍  {_sel_ticker} — Position Detail")

                        _dd_lots_map = load_lots_for_trades(_sel_ids)
                        _dd_divs_map = load_dividends_for_trades(_sel_ids)

                        _dd_col1, _dd_col2 = st.columns([3, 2])

                        # Build side sign map once — used by lots table, summary, and trade IDs table
                        # _pre_agg_filtered, not filtered: collapsing spreads drops
                        # their legs from filtered, so a spread-only position would
                        # come back empty here.
                        _dd_trades  = _pre_agg_filtered[_pre_agg_filtered["id"].isin(_sel_ids)]
                        _dd_signs   = _dd_trades["side"].map(lambda s: -1 if str(s).lower() == "short" else 1).fillna(1)
                        _trade_sign = dict(zip(_dd_trades["id"].astype(int), _dd_signs.values))
                        # Contract multiplier (100 for a standard option), so cost
                        # basis is dollars paid, not the quoted per-share premium.
                        _dd_mult    = (pd.to_numeric(_dd_trades["multiplier"], errors="coerce")
                                       .fillna(1.0).replace(0, 1.0))
                        _trade_mult = dict(zip(_dd_trades["id"].astype(int), _dd_mult.values))

                        with _dd_col1:
                            st.markdown("**Tax Lots**")
                            _flat_lots = [
                                {**lot, "Trade ID": tid}
                                for tid, llist in _dd_lots_map.items()
                                for lot in llist
                            ]
                            if _flat_lots:
                                _lot_raw  = pd.DataFrame(_flat_lots)
                                _lot_disp = _lot_raw[["Trade ID", "date", "quantity", "price", "lot_type", "notes"]].copy()
                                _lot_disp.columns = ["Trade ID", "Date", "Qty", "Price", "Type", "Notes"]
                                # Apply sign: short legs show negative qty and cost basis
                                _lot_sign = _lot_raw["Trade ID"].astype(int).map(lambda tid: _trade_sign.get(tid, 1))
                                _lot_disp["Qty"]        = (_lot_raw["quantity"] * _lot_sign).apply(lambda v: int(v) if v == int(v) else v)
                                _lot_mult = _lot_raw["Trade ID"].astype(int).map(lambda tid: _trade_mult.get(tid, 1.0))
                                _lot_disp["Date"]       = _lot_raw["date"].apply(lambda v: fmt_date(v, date_fmt) if v else "—")
                                _lot_disp["Price"]      = _lot_raw["price"].apply(fmt_price)
                                _lot_disp["Cost Basis"] = (_lot_raw["quantity"] * _lot_sign * _lot_raw["price"] * _lot_mult).apply(fmt_price)
                                st.dataframe(_lot_disp, width='stretch', hide_index=True)

                                # Summary under lots — use signed qty from trade side
                                _dd_sq       = (_dd_trades["quantity"].fillna(0) * _dd_signs)
                                _net_qty_dd  = float(_dd_sq.sum())
                                _net_cost_dd = float((_dd_sq * _dd_trades["entry_price"].fillna(0)).sum())
                                if _net_qty_dd != 0:
                                    _total_qty_dd = abs(_net_qty_dd)
                                    _avg_c        = _net_cost_dd / _net_qty_dd
                                else:
                                    _total_qty_dd = float(_dd_trades.loc[_dd_signs == 1, "quantity"].fillna(0).sum())
                                    _avg_c        = (_net_cost_dd / _total_qty_dd) if _total_qty_dd else 0.0
                                _total_basis  = float((_dd_sq * _dd_trades["entry_price"].fillna(0) * _dd_mult).sum())
                                if _net_qty_dd < 0:
                                    _total_basis = -_total_basis
                                _ms1, _ms2, _ms3 = st.columns(3)
                                _ms1.metric("Total Qty",   fmt_qty(_total_qty_dd))
                                _ms2.metric("Avg Cost",    fmt_price(_avg_c))
                                _ms3.metric("Total Basis", fmt_price(_total_basis))
                            else:
                                st.info("No lot records — add them with **🔄 Add / Exit Lots** in the actions below.")

                        with _dd_col2:
                            st.markdown("**Dividends**")
                            _flat_divs = [
                                {**d, "Trade ID": tid}
                                for tid, dlist in _dd_divs_map.items()
                                for d in dlist
                            ]
                            if _flat_divs:
                                _div_disp = pd.DataFrame(_flat_divs)[
                                    ["ex_date", "amount_per_share", "quantity", "total_amount", "notes"]
                                ]
                                _div_disp.columns = ["Ex-Date", "$/Share", "Qty", "Total", "Notes"]
                                _div_disp["$/Share"] = _div_disp["$/Share"].apply(fmt_price)
                                _div_disp["Total"]   = _div_disp["Total"].apply(
                                    lambda v: fmt_price(v) if v and not pd.isna(v) else "—"
                                )
                                st.dataframe(_div_disp, width='stretch', hide_index=True)
                                _div_total = sum(
                                    (d.get("total_amount") or 0) for d in _flat_divs
                                )
                                st.metric("Total Dividends", fmt_price(_div_total))
                            else:
                                st.info("No dividends recorded for this position.")

                            st.markdown("**Individual Trade IDs**")
                            _id_df = _pre_agg_filtered[_pre_agg_filtered["id"].isin(_sel_ids)][
                                ["id", "entry_date", "quantity", "entry_price", "account_name", "side"]
                            ].copy()
                            _id_df.columns = ["ID", "Entry Date", "Qty", "Entry Price", "Account", "side"]
                            _id_df["Qty"]         = (_id_df["Qty"] * _id_df["side"].map(lambda s: -1 if str(s).lower() == "short" else 1)).apply(lambda v: int(v) if v == int(v) else v)
                            _id_df["Entry Date"]  = _id_df["Entry Date"].apply(lambda v: fmt_date(v, date_fmt))
                            _id_df["Entry Price"] = _id_df["Entry Price"].apply(fmt_price)
                            st.dataframe(_id_df.drop(columns=["side"]), width='stretch', hide_index=True)

                # Skip the normal trades table when positions view is active
                _skip_trades_table = True
            else:
                _skip_trades_table = False

            # ── Render table ───────────────────────────────────────────────────────

            # A column that was selected but never built would otherwise be
            # dropped here and simply not appear — the user picks it, nothing
            # happens, and there is nothing on screen to say why. Fill the gap
            # with an em dash instead, so a chosen column is always present,
            # empty rather than absent.
            for _missing_col in [c for c in vis if c not in display.columns]:
                display[_missing_col] = "—"
            safe_vis   = list(vis)
            _grp_keys  = (
                filtered["leg_group"].reset_index(drop=True)
                if "leg_group" in filtered.columns else None
            )
            styled     = _style_table(display[safe_vis], settings, group_keys=_grp_keys)
            selected_rows = []  # initialised here; overwritten below when trades table is rendered
            valid_rows = []
            valid_non_group_rows = []

            if not _positions_view:
                # Resolve pending selection changes BEFORE the widget is instantiated.
                if st.session_state.pop("_reset_table_sel", False):
                    st.session_state["trade_table"] = {"selection": {"rows": [], "columns": []}}
                if st.session_state.pop("_select_all_pending", False):
                    st.session_state["trade_table"] = {"selection": {"rows": list(range(len(display))), "columns": []}}

                event = st.dataframe(styled, width='stretch', hide_index=True,
                                     column_config=column_help_config(safe_vis),
                                     on_select="rerun", selection_mode="multi-row",
                                     key="trade_table")

                selected_rows = event.selection.rows

                valid_rows = [i for i in selected_rows if i < len(display)]
                valid_non_group_rows = [i for i in valid_rows if i not in _group_row_ids and i < len(filtered)]

                def _resolve_ids(indices):
                    ids = []
                    for i in indices:
                        if i in _group_row_ids:
                            ids.extend(int(x) for x in _group_row_ids[i])
                        elif i < len(filtered):
                            ids.append(int(filtered.iloc[i]["id"]))
                    return ids

                if valid_rows:
                    st.session_state["_bulk_sel_ids"] = _resolve_ids(valid_rows)
                else:
                    st.session_state.pop("_bulk_sel_ids", None)

                _cap_c1, _cap_c2, _cap_c3 = st.columns([4, 1, 1])
                _cap_c1.caption(
                    f"{len(filtered)} trade{'s' if len(filtered) != 1 else ''}"
                    + (f"  ·  {len(selected_rows)} selected" if selected_rows else "")
                )
                if _cap_c2.button("☑  Select All", key="select_all_btn", help="Select all visible rows"):
                    st.session_state["_select_all_pending"] = True
                    st.rerun()
                if selected_rows and _cap_c3.button("✕  Clear", key="clear_sel_btn", help="Clear selection"):
                    st.session_state["_reset_table_sel"] = True
                    st.rerun()

        # ── Actions ────────────────────────────────────────────────────────────
        # Everything that changes a trade hangs off this one bar and acts on the
        # rows selected in the table above — it replaces the separate Edit,
        # Delete, Multiple Buy / Sell, Dividend, Roll, Open Positions and Bulk
        # Actions panels. With nothing selected the single-trade tools fall back
        # to their own trade picker, and Tag / Delete offer the filtered set.
        _bulk_all_ids = filtered["id"].tolist() if not filtered.empty else []
        _sel_ids      = st.session_state.get("_bulk_sel_ids", [])
        _jr_one_id    = _sel_ids[0] if len(_sel_ids) == 1 else None
        _jr_one_row   = None
        if _jr_one_id is not None and (trades["id"] == _jr_one_id).any():
            _jr_one_row = trades[trades["id"] == _jr_one_id].iloc[0]

        def _jr_sync_pick(key, labels, want, search_key=None):
            """Point a tool's trade picker at the table selection.

            Applied once per new selection (and whenever the picker is first
            drawn), so choosing a different trade by hand afterwards sticks.
            Must run before the picker — and its search box — are drawn.

            Also keeps the picker on the same trade when a save changes its
            label (Add to Position changes the quantity and price in it): a
            value that is no longer an option makes Streamlit fall back to the
            first trade in the list, so the next Save would go onto that one."""
            _cur = st.session_state.get(key)
            if isinstance(_cur, str) and _cur not in labels:
                _m = re.search(r"\(ID (\d+)\)\s*$", _cur)
                _same = ([l for l in labels if l.rstrip().endswith(f"(ID {_m.group(1)})")]
                         if _m else [])
                if _same:
                    st.session_state[key] = _same[0]
            if not want:
                return
            if any(w not in labels for w in (want if isinstance(want, list) else [want])):
                return
            mark = "_jr_synced_" + key
            if key not in st.session_state or st.session_state.get(mark) != want:
                st.session_state[mark] = want
                st.session_state[key] = want
                if search_key:
                    st.session_state[search_key] = ""

        st.markdown("---")
        _ab1, _ab2 = st.columns([6, 1], vertical_alignment="bottom")
        _jr_act = _ab1.segmented_control(
            "Actions", JR_ACTIONS, key="jr_action",
            help="Select rows in the table, then pick what to do with them. "
                 "Click the active action again to close it.",
        )
        # _pre_agg_filtered: Group by ticker and collapsed spreads roll trades
        # into one row, and the file needs every trade with its own ID.
        _ab2.download_button("📥  Export CSV",
                             data=export_trades_csv(_pre_agg_filtered["id"].tolist()),
                             file_name="trade_log_export.csv", mime="text/csv",
                             width="stretch",
                             help="Download the trades the filters show, in the same layout as "
                                  "CSV import. Edit it in a spreadsheet and import it back on "
                                  "🔗 Data → 📥 File Import (Trade Log headers): rows keep their "
                                  "ID, so they update those trades instead of adding new ones.")
        if _sel_ids:
            st.caption(f"Acting on **{len(_sel_ids)} selected trade{'s' if len(_sel_ids) != 1 else ''}**"
                       + (f" · {_jr_one_row['ticker']} (ID {_jr_one_id})" if _jr_one_row is not None else ""))
        else:
            st.caption("Nothing selected — click rows in the table to act on them, or use "
                       "each tool's own picker.")

        if _jr_act == A_EDIT:
            with st.container():
                _et_all_labels = trades.apply(trade_label, axis=1).tolist()
                _jr_sync_pick("et_select", _et_all_labels,
                              trade_label(_jr_one_row) if _jr_one_row is not None else None,
                              search_key="et_search")
                _et_search     = st.text_input("🔍 Search (ticker, date, or ID)", key="et_search",
                                                placeholder="Type to filter…")
                _et_f_labels   = [o for o in _et_all_labels if _et_search.lower() in o.lower()] \
                                  if _et_search else _et_all_labels
                selected_label = st.selectbox("Select trade", options=_et_f_labels,
                                              index=0 if _et_f_labels else None, key="et_select")
                selected_idx   = _et_all_labels.index(selected_label) if selected_label else 0
                row            = trades.iloc[selected_idx]
                trade_id       = int(row["id"])
                inst_type      = str(row.get("instrument_type") or "stock").lower()

                current_tag_ids   = get_trade_tag_ids(trade_id)
                current_tag_names = sorted((tag_id_to_name[i] for i in current_tag_ids if i in tag_id_to_name), key=str.lower)

                # Prices are stored in USD but were typed in the trade's own currency —
                # show them back in that currency so an edit round-trips to the same
                # number the user originally entered.
                _ed_ccy0 = trade_currency(row)
                _ed_fx_e = float(row.get("fx_rate_entry") or 1.0)
                _ed_fx_x_raw = row.get("fx_rate_exit")
                _ed_fx_x = (float(_ed_fx_x_raw)
                            if _ed_fx_x_raw and not pd.isna(_ed_fx_x_raw) else _ed_fx_e)
                _ed_entry_date0 = (pd.to_datetime(row["entry_date"]).date()
                                   if row["entry_date"] and not pd.isna(row["entry_date"]) else None)

                def _ed_show(v, fx):
                    """Stored USD -> the number to put in the input box."""
                    if v is None or pd.isna(v):
                        return None
                    return float(usd_to_native(v, fx) if _ed_ccy0 != "USD" else v)

                # Currency sits outside the form so the cost-basis warning can react
                # as soon as it changes — widgets inside st.form only report on Save.
                # Keyed per trade: a constant key would carry this trade's choice
                # onto the next one picked, and an unkeyed one would do the same
                # between two trades that share a currency.
                _ed_ccy_opts = list(NATIVE_CURRENCIES)
                _edc1, _edc2 = st.columns([1, 4])
                edit_ccy = _edc1.selectbox(
                    "Currency",
                    options=_ed_ccy_opts,
                    index=_ed_ccy_opts.index(_ed_ccy0) if _ed_ccy0 in _ed_ccy_opts else 0,
                    format_func=lambda c: f"{currency_symbol(c)}  {c}",
                    key=f"edit_ccy_{trade_id}",
                    help=("The currency the prices on this form are in. Changing it "
                          "re-prices the trade at that currency's rate for these dates."),
                )
                if (edit_ccy or "USD") != _ed_ccy0:
                    _ed_basis_msg = ""
                    _ed_ep0 = row.get("entry_price")
                    if _ed_ep0 is not None and not pd.isna(_ed_ep0) and _ed_entry_date0:
                        _ed_units = (abs(float(row.get("quantity") or 0))
                                     * abs(float(row.get("multiplier") or 1.0)))
                        _ed_fx_new = (1.0 if edit_ccy == "USD"
                                      else get_fx_rate_at_date(edit_ccy, str(_ed_entry_date0)))
                        _ed_basis_old = float(_ed_ep0) * _ed_units
                        _ed_basis_new = (native_to_usd(_ed_show(_ed_ep0, _ed_fx_e), _ed_fx_new)
                                         * _ed_units)
                        _ed_basis_msg = (f" Cost basis goes from **${_ed_basis_old:,.2f}** to "
                                         f"**${_ed_basis_new:,.2f}**.")
                    _edc2.warning(
                        f"Changing the currency from {_ed_ccy0} to {edit_ccy} will adjust the "
                        f"cost basis. The prices below keep their numbers but are read as "
                        f"{edit_ccy} and converted to USD at the entry-date rate."
                        + _ed_basis_msg + " Nothing changes until you save.",
                        icon="⚠️",
                    )

                with st.form("edit_trade"):
                    st.markdown("**Core Fields**")
                    ee1, ee2, eex, ee3, ee4 = st.columns(5)
                    edit_entry_date = ee1.date_input("Entry Date", value=_ed_entry_date0)
                    edit_ticker = ee2.text_input("Ticker", value=str(row["ticker"] or ""))
                    # Imports write codes the Add form never offers (NASDAQ, NYSE,
                    # CBOE…) — keep the trade's own code selectable so saving an
                    # unrelated field doesn't silently reset it to US / Default.
                    _ed_exch0 = str(row.get("exchange") or "").upper().strip()
                    _ed_exch_opts = [code for code, _ in _EXCHANGE_OPTIONS]
                    if _ed_exch0 not in _ed_exch_opts:
                        _ed_exch_opts.append(_ed_exch0)
                    edit_exchange = eex.selectbox(
                        "Exchange",
                        options=_ed_exch_opts,
                        index=_ed_exch_opts.index(_ed_exch0),
                        format_func=lambda c: _EXCHANGE_LABEL.get(c, c),
                        # Unkeyed, like the rest of Core Fields (see Currency below).
                        help=("Listing used for price lookups. Leave as US / Default "
                              "for NYSE, NASDAQ and other US exchanges."),
                    ) or ""
                    edit_qty    = ee3.number_input("Quantity", min_value=0.0, step=1.0, format="%.4f",
                                                   value=float(row["quantity"]) if row["quantity"] else None)
                    edit_entry_price = ee4.number_input(
                        "Entry Price", min_value=0.0, step=0.01, format="%.4f",
                        value=_ed_show(row["entry_price"], _ed_fx_e),
                    )
                    ec1, ec2 = st.columns(2)
                    edit_exit_date = ec1.date_input(
                        "Exit Date",
                        value=pd.to_datetime(row["exit_date"]).date()
                              if row["exit_date"] and not pd.isna(row["exit_date"]) else None,
                    )
                    edit_exit_price = ec2.number_input(
                        "Exit Price", min_value=0.0, step=0.01, format="%.4f",
                        value=_ed_show(row["exit_price"], _ed_fx_x),
                    )
                    if _ed_ccy0 != "USD":
                        st.caption(
                            f"Prices shown in {_ed_ccy0}; stored in USD at "
                        f"{_ed_fx_e:.4f} (entry)."
                        )

                    # Account and commission
                    ea1, ea2, ea3 = st.columns(3)
                    _cur_acct = str(row.get("account_name") or "Default")
                    _acct_opts = list(set(all_accounts + [_cur_acct]))
                    # Unkeyed for the same reason as the Core Fields above: a keyed
                    # widget's session_state value wins over `value`/`index` on every
                    # rerun, so these would keep showing the first-selected trade's
                    # data and then save it onto whatever trade is picked next.
                    edit_account    = ea1.selectbox("Account", options=_acct_opts,
                                                   index=_acct_opts.index(_cur_acct) if _cur_acct in _acct_opts else 0)
                    edit_commission = ea2.number_input("Commission ($)", min_value=0.0, step=0.01, format="%.2f",
                                                       value=float(row["commission"]) if row.get("commission") else 0.0)
                    edit_side = ea3.selectbox("Side", ["long", "short"],
                                              index=0 if str(row.get("side") or "long").lower() == "long" else 1)

                    edit_tags  = st.multiselect("Tags", options=list(tag_name_to_id.keys()),
                                                default=current_tag_names)
                    edit_notes = st.text_area("Notes", value=row["notes"] or "", height=80)

                    # ── Linked trading plan ───────────────────────────────────────
                    _et_plans     = _cached_load_trading_plans(st.session_state["_v_plans"])
                    _et_cur_plan  = _plan_by_id(_et_plans, row.get("plan_id"))
                    _et_plan_opts = ["— None —"] + [_plan_link_label(p) for p in _et_plans]
                    _et_plan_default = _plan_link_label(_et_cur_plan) if _et_cur_plan else "— None —"
                    _et_plan_idx = _et_plan_opts.index(_et_plan_default) if _et_plan_default in _et_plan_opts else 0
                    edit_plan_choice = st.selectbox(
                        "🔗 Linked trade plan", _et_plan_opts, index=_et_plan_idx,
                        key=f"edit_link_plan_{trade_id}",
                        help="Associate this trade with a saved plan (or set to None to unlink).",
                    )
                    if _et_cur_plan:
                        st.caption("Currently linked:")
                        st.info(_plan_summary_md(_et_cur_plan))

                    # Instrument-specific fields
                    if inst_type == "stock":
                        st.markdown("**Stop Loss**")
                        es1, es2, es3, es4 = st.columns([1, 2, 2, 1])
                        edit_stop_en  = es1.checkbox("Enabled", value=bool(row["stop_enabled"]))
                        opening_val   = _ed_show(row["opening_stop"], _ed_fx_e) if row["opening_stop"] else None
                        current_val   = (_ed_show(row["current_stop"], _ed_fx_e)
                                         if row["current_stop"] is not None else opening_val)
                        edit_opening_stop = es2.number_input("Opening Stop", min_value=0.0, step=0.01,
                                                              format="%.4f", value=opening_val,
                                                              help="Initial stop set at entry.")
                        edit_current_stop = es3.number_input("Current Stop", min_value=0.0, step=0.01,
                                                              format="%.4f", value=current_val)
                        _cur_trail_en = str(row.get("trail_type") or "fixed") != "fixed"
                        edit_trailing_en = es4.checkbox("Trailing", value=_cur_trail_en)
                        # Unlike Add Trade, this block sits inside st.form, and a form
                        # doesn't rerun when a checkbox is clicked — so fields hidden
                        # behind that tick could never appear before the save that
                        # needs them. Switching a trade to trailing left nowhere to
                        # enter the distance. Keep them on screen either way; the tick
                        # decides whether they're applied.
                        _etr1, _etr2 = st.columns(2)
                        _cur_trail_type = str(row.get("trail_type") or "$")
                        if _cur_trail_type == "fixed":
                            _cur_trail_type = "$"
                        _trail_opts = ["$", "%", "ATR"]
                        edit_trail_type = _etr1.selectbox(
                            "Trail Unit", _trail_opts,
                            index=_trail_opts.index(_cur_trail_type) if _cur_trail_type in _trail_opts else 0,
                            help="Used only while **Trailing** is ticked.")
                        _cur_trail_amount = float(row["trail_amount"]) if row.get("trail_amount") and not pd.isna(row["trail_amount"]) else None
                        edit_trail_amount = _etr2.number_input(
                            "Trail Amount", min_value=0.0, step=0.01, format="%.2f",
                            value=_cur_trail_amount,
                            help="How far the stop follows behind the high — in dollars, "
                             "percent or ATRs, per Trail Unit. Required while "
                             "**Trailing** is ticked.")
                        if not edit_trailing_en:
                            edit_trail_type = "fixed"
                        edit_expiration = edit_strike = edit_option_type = edit_multiplier = None

                    elif inst_type == "option":
                        st.markdown("**Option Details**")
                        eo1, eo2, eo3, eo4 = st.columns(4)
                        _raw_exp = row.get("expiration")
                        _exp_val = pd.to_datetime(_raw_exp).date() if _raw_exp and not pd.isna(_raw_exp) else None
                        edit_expiration = eo1.date_input("Expiration", value=_exp_val)
                        edit_strike     = eo2.number_input("Strike", min_value=0.0, step=0.5, format="%.2f",
                                                           value=float(row["strike"]) if row.get("strike") else None)
                        _opt_choices = ["Call", "Put"]
                        _opt_idx = 0 if str(row.get("option_type") or "C").upper().startswith("C") else 1
                        edit_opt_type_raw = eo3.selectbox("C/P", _opt_choices, index=_opt_idx)
                        edit_option_type  = "C" if edit_opt_type_raw == "Call" else "P"
                        edit_multiplier   = eo4.number_input("Multiplier", min_value=0.1, step=1.0, format="%.0f",
                                                              value=float(row["multiplier"]) if row.get("multiplier") else 100.0)
                        _und_px = row.get("underlying_price_at_entry")
                        edit_underlying_px = st.number_input("Underlying Price at Entry", min_value=0.0,
                                                             step=0.01, format="%.4f",
                                                             value=float(_und_px) if _und_px and not pd.isna(_und_px) else None)
                        edit_stop_en = False
                        edit_current_stop = edit_opening_stop = None
                        st.caption(f"Contract: **{_contract_sym(row)}**")

                    else:  # future
                        st.markdown("**Future Details**")
                        edit_multiplier = st.number_input("Multiplier", min_value=0.1, step=1.0, format="%.0f",
                                                          value=float(row["multiplier"]) if row.get("multiplier") else 50.0)
                        edit_stop_en = False
                        edit_current_stop = edit_opening_stop = edit_expiration = edit_strike = edit_option_type = None

                    # Earnings date override
                    st.markdown("**Earnings Date Override**")
                    _auto_earn = fetch_next_earnings(row["ticker"]) if _is_open(row) else None
                    _manual_earn = row.get("earnings_date")
                    _earn_help = f"Auto-fetched: {_auto_earn}" if _auto_earn else "No upcoming earnings found automatically."
                    _earn_default = None
                    if _manual_earn and not pd.isna(_manual_earn) and str(_manual_earn).strip():
                        try:
                            _earn_default = pd.to_datetime(_manual_earn).date()
                        except Exception:
                            pass
                    elif _auto_earn:
                        try:
                            _earn_default = pd.to_datetime(_auto_earn).date()
                        except Exception:
                            pass
                    edit_earnings = st.date_input("Earnings Date", value=_earn_default,
                                                  help=_earn_help)

                    st.caption("Ctrl+Enter to submit")
                    if st.form_submit_button("Save Changes", width='stretch'):
                        if _exit_before_entry(edit_entry_date, edit_exit_date):
                            st.error(_exit_before_entry_msg(edit_entry_date, edit_exit_date))
                        elif inst_type == "stock" and edit_trailing_en and not edit_trail_amount:
                            st.error(
                                "Enter a **Trail Amount** above zero, or untick **Trailing** — "
                            "a trailing stop with no distance can't be worked out, and the "
                            "trade would fall back to its fixed stop."
                            )
                        else:
                            edit_tag_ids = [tag_name_to_id[n] for n in edit_tags]
                            if edit_plan_choice == "— None —":
                                _edit_plan_id = None
                            else:
                                _edit_plan_id = int(_et_plans[_et_plan_opts.index(edit_plan_choice) - 1]["id"])
                            # The entry rate is only re-looked-up when it could actually
                            # have changed — currency or entry date. Re-fetching on every
                            # save would let a slightly different quote drift the stored
                            # USD entry price a little each time the form is submitted.
                            _ed_ccy_new = edit_ccy or "USD"
                            if _ed_ccy_new == "USD":
                                _fx_e_new = 1.0
                            elif _ed_ccy_new != _ed_ccy0 or edit_entry_date != _ed_entry_date0:
                                _fx_e_new = get_fx_rate_at_date(_ed_ccy_new, str(edit_entry_date))
                            else:
                                _fx_e_new = _ed_fx_e
                            # The exit rate is always resolved from the exit date: this is
                            # the side that used to be left unset, and the date is the only
                            # thing that determines it. No exit date -> no rate.
                            if not edit_exit_date:
                                _fx_x_new = None
                            elif _ed_ccy_new == "USD":
                                _fx_x_new = 1.0
                            else:
                                _fx_x_new = get_fx_rate_at_date(_ed_ccy_new, str(edit_exit_date))
                            _fx_x_eff = _fx_x_new or _fx_e_new

                            update_trade(
                                trade_id,
                                edit_exit_date, native_to_usd(edit_exit_price, _fx_x_eff),
                                edit_notes, native_to_usd(edit_current_stop, _fx_e_new),
                                edit_stop_en, edit_tag_ids,
                                plan_id=_edit_plan_id,
                                entry_date=edit_entry_date,
                                ticker=edit_ticker if edit_ticker.strip() else None,
                                quantity=edit_qty,
                                entry_price=native_to_usd(edit_entry_price, _fx_e_new),
                                opening_stop=(native_to_usd(edit_opening_stop, _fx_e_new)
                                              if inst_type == "stock" else None),
                                native_currency=_ed_ccy_new,
                                fx_rate_entry=_fx_e_new,
                                fx_rate_exit=_fx_x_new,
                                exchange=edit_exchange,
                                expiration=edit_expiration,
                                strike=edit_strike,
                                option_type=edit_option_type,
                                multiplier=edit_multiplier,
                                side=edit_side,
                                commission=edit_commission,
                                account_name=edit_account,
                                trail_type=edit_trail_type if inst_type == "stock" else None,
                                trail_amount=float(edit_trail_amount) if inst_type == "stock" and edit_trail_amount else None,
                            )
                            if inst_type == "option" and "edit_underlying_px" in locals():
                                with get_connection() as _conn:
                                    _conn.execute("UPDATE trades SET underlying_price_at_entry=? WHERE id=?",
                                                 (edit_underlying_px or None, trade_id))
                            earn_str = edit_earnings.isoformat() if edit_earnings else ""
                            update_earnings_override(trade_id, earn_str)
                            # A new listing is a new price symbol the cached quotes
                            # don't have — fetch once so its live price shows.
                            if edit_exchange != _ed_exch0:
                                _request_live_price_fetch()
                            _confirm_saved(f"{edit_ticker.strip() or row['ticker']} (ID {trade_id}) updated.")
                            st.rerun()

                st.markdown("**Attachments**")
                existing_atts = load_attachments(trade_id)
                if existing_atts:
                    for att in existing_atts:
                        ac1, ac2 = st.columns([6, 1])
                        ac1.write(att["filename"])
                        if ac2.button("✕", key=f"del_att_{att['id']}", help="Remove"):
                            delete_attachment(att["id"], att["filepath"])
                            st.rerun()
                else:
                    st.caption("No attachments yet.")
                new_files = st.file_uploader("Add files", accept_multiple_files=True,
                                             type=["png", "jpg", "jpeg", "gif", "pdf", "webp"],
                                             key=f"edit_att_{trade_id}")
                if new_files and st.button("Upload Files"):
                    for f in new_files:
                        save_attachment(trade_id, f)
                    st.rerun()

        if _jr_act == A_LOTS:
            # ── Multiple Buy / Sell ───────────────────────────────────────────────────

            trades_for_multi  = _cached_load_trades(st.session_state["_v_trades"])
            open_trades_multi = trades_for_multi[trades_for_multi.apply(_is_open, axis=1)]

            with st.container():
                if open_trades_multi.empty:
                    st.info("No open trades available.")
                else:
                    def _multi_label(row):
                        return (f"{row['ticker']}  ·  {fmt_date(row['entry_date'], date_fmt)}"
                        f"  ·  {fmt_qty(row['quantity'])} @ {fmt_price(row['entry_price'])}"
                        f"  (ID {row['id']})")

                    ml_left, ml_right = st.columns(2)

                    with ml_left:
                        st.markdown("##### ➕  Add to Position")
                        ap_options = open_trades_multi.apply(_multi_label, axis=1).tolist()
                        _jr_lot_want = (_multi_label(_jr_one_row)
                                        if _jr_one_row is not None and _is_open(_jr_one_row) else None)
                        _jr_sync_pick("ap_select", ap_options, _jr_lot_want)
                        ap_label   = st.selectbox("Trade", options=ap_options, key="ap_select")
                        ap_idx     = ap_options.index(ap_label)
                        ap_row     = open_trades_multi.iloc[ap_idx]
                        ap_id      = int(ap_row["id"])
                        _ap_ticker = str(ap_row.get("ticker") or "").strip().upper()
                        ap_ccy     = trade_currency(ap_row)
                        if _ap_ticker:
                            # Quote shown in the same currency as the Purchase Price box
                            # below, so the number can be typed straight across.
                            _ap_exch     = str(ap_row.get("exchange") or "")
                            _ap_live     = _get_single_live_price(_ap_ticker, _ap_exch)
                            _ap_live_usd = listing_to_usd(_ap_live, _yf_symbol(_ap_ticker, _ap_exch))
                            _ap_fx_live  = get_fx_rate(ap_ccy) if ap_ccy != "USD" else 1.0
                            _ap_live_ccy = (usd_to_native(_ap_live_usd, _ap_fx_live)
                                            if _ap_live_usd is not None and _ap_fx_live else None)
                            if _ap_live_ccy is not None:
                                st.markdown(
                                    f"<div style='margin-bottom:6px'><b>{_ap_ticker}</b> &nbsp;"
                            f"<span style='color:#2ecc71;font-weight:700'>"
                            f"{currency_symbol(ap_ccy)}{_ap_live_ccy:,.2f}</span></div>",
                                    unsafe_allow_html=True,
                                )
                        ap_qty     = st.number_input("Shares/Contracts to Add", min_value=0.01, step=1.0,
                                                     format="%.4f", value=None, key="ap_qty",
                                                     placeholder="e.g. 100")
                        ap_price   = st.number_input(
                            "Purchase Price" if ap_ccy == "USD"
                            else f"Purchase Price ({currency_symbol(ap_ccy)} {ap_ccy})",
                            min_value=0.0001, step=0.01,
                            format="%.4f", value=None, key="ap_price",
                            placeholder="e.g. 150.00",
                            help=(f"This trade was entered in {ap_ccy}. Type the addition in the "
                          "same currency — it is converted at the add date's rate.")
                                  if ap_ccy != "USD" else None,
                        )
                        ap_date    = st.date_input("Add Date", value=pd.Timestamp.today().date(), key="ap_date")
                        if st.button("Add to Position", key="ap_submit", type="primary"):
                            if ap_qty is None or ap_price is None:
                                st.error("Shares/contracts and price are required.")
                            elif ap_qty <= 0 or ap_price <= 0:
                                st.error("Quantity and price must be greater than zero.")
                            else:
                                # The average cost this blends into is stored in USD, so
                                # the addition has to arrive in USD too — priced at the
                                # add date's rate. (fx_rate_entry stays on the original
                                # entry; it only drives the native-currency display, and
                                # a blended position has no single entry rate.)
                                _ap_fx = (get_fx_rate_at_date(ap_ccy, str(ap_date))
                                          if ap_ccy != "USD" else 1.0)
                                new_qty, new_avg = update_position(ap_id, float(ap_qty),
                                                                   native_to_usd(float(ap_price), _ap_fx),
                                                                   add_date=str(ap_date))
                                _bust("_v_trades")
                                _confirm_saved(f"{ap_row['ticker']} (ID {ap_id}): added {fmt_qty(ap_qty)}.",
                                               [f"- **Now:** {fmt_qty(new_qty)} total @ {fmt_price(new_avg)} avg cost"])
                                st.rerun()

                        # ── Tax Lot View ───────────────────────────────────────────
                        ap_lots = load_trade_lots(ap_id)
                        if ap_lots:
                            st.markdown("**Tax Lots**")
                            _lot_df = pd.DataFrame(ap_lots)[["date", "quantity", "price", "lot_type", "notes"]]
                            _lot_df.columns = ["Date", "Qty", "Price", "Type", "Notes"]
                            _lot_df["Price"] = _lot_df["Price"].apply(fmt_price)
                            st.dataframe(_lot_df, width='stretch', hide_index=True, height=160)
                            with st.expander("🗑️ Delete a lot"):
                                _lot_opts = {
                                    f"{l['date']}  {fmt_qty(l['quantity'])} @ {fmt_price(l['price'])} ({l['lot_type']})": l["id"]
                                    for l in ap_lots
                                }
                                _del_lot = st.selectbox("Select lot", options=list(_lot_opts.keys()),
                                                        index=None, placeholder="Choose…", key="ap_del_lot")
                                if _del_lot and st.button("Delete lot", key="ap_del_lot_btn", type="secondary"):
                                    delete_trade_lot(_lot_opts[_del_lot])
                                    st.rerun()

                    with ml_right:
                        st.markdown("##### 📤  Exit in Pieces")
                        _jr_sync_pick("ep_select", ap_options, _jr_lot_want)
                        ep_label = st.selectbox("Trade", options=open_trades_multi.apply(_multi_label, axis=1).tolist(), key="ep_select")
                        ep_idx   = open_trades_multi.apply(_multi_label, axis=1).tolist().index(ep_label)
                        ep_row   = open_trades_multi.iloc[ep_idx]
                        ep_id    = int(ep_row["id"])
                        ep_max   = float(ep_row["quantity"] or 0)
                        _ep_ticker = str(ep_row.get("ticker") or "").strip().upper()
                        ep_ccy   = trade_currency(ep_row)
                        if _ep_ticker:
                            # Quote shown in the same currency as the Exit Price box below.
                            # The exchange has to go in, or a London holding is priced off
                            # whatever US symbol happens to share its ticker.
                            _ep_exch     = str(ep_row.get("exchange") or "")
                            _ep_live     = _get_single_live_price(_ep_ticker, _ep_exch)
                            _ep_live_usd = listing_to_usd(_ep_live, _yf_symbol(_ep_ticker, _ep_exch))
                            _ep_fx_live  = get_fx_rate(ep_ccy) if ep_ccy != "USD" else 1.0
                            _ep_live_ccy = (usd_to_native(_ep_live_usd, _ep_fx_live)
                                            if _ep_live_usd is not None and _ep_fx_live else None)
                            if _ep_live_ccy is not None:
                                st.markdown(
                                    f"<div style='margin-bottom:6px'><b>{_ep_ticker}</b> &nbsp;"
                            f"<span style='color:#2ecc71;font-weight:700'>"
                            f"{currency_symbol(ep_ccy)}{_ep_live_ccy:,.2f}</span></div>",
                                    unsafe_allow_html=True,
                                )
                        ep_qty   = st.number_input(f"Shares to Exit (max {fmt_qty(ep_max)})", min_value=0.0, max_value=ep_max, step=1.0, format="%.4f", value=None, key="ep_qty")
                        ep_price = st.number_input(
                            f"Exit Price ({currency_symbol(ep_ccy)} {ep_ccy})",
                            min_value=0.0, step=0.01, format="%.4f", value=None, key="ep_price",
                            help=("This trade was entered in " + ep_ccy + ". Type the exit in the "
                          "same currency — it is converted at the exit date's rate.")
                                  if ep_ccy != "USD" else None,
                        )
                        ep_date  = st.date_input("Exit Date", key="ep_date")
                        if st.button("Record Exit", key="ep_submit"):
                            if not ep_qty or not ep_price:
                                st.error("Shares and exit price are required.")
                            elif ep_qty > ep_max:
                                st.error(f"Cannot exit more than {fmt_qty(ep_max)} shares.")
                            elif _exit_before_entry(ep_row.get("entry_date"), ep_date):
                                st.error(_exit_before_entry_msg(ep_row.get("entry_date"), ep_date))
                            else:
                                # Exit side of the conversion: price the sale at the exit
                                # date's rate and hand that rate down so it lands on the
                                # trade when the last share goes out.
                                _ep_fx = (get_fx_rate_at_date(ep_ccy, str(ep_date))
                                          if ep_ccy != "USD" else 1.0)
                                _remaining = partial_exit_trade(
                                    ep_id, ep_qty, native_to_usd(ep_price, _ep_fx), ep_date,
                                    fx_rate_exit=_ep_fx,
                                )
                                _bust("_v_trades")
                                _ep_shown = (fmt_price(ep_price) if ep_ccy == "USD"
                                             else f"{currency_symbol(ep_ccy)}{px_num(ep_price)}")
                                _confirm_saved(
                                    f"{ep_row['ticker']} (ID {ep_id}): exited {fmt_qty(ep_qty)} @ {_ep_shown}.",
                                    [f"- **Exit date:** {fmt_date(ep_date, date_fmt)}",
                                     f"- {fmt_qty(_remaining)} still open" if _remaining > 0
                                     else "- Position fully closed"],
                                    closed=_remaining <= 0)
                                st.rerun()


        if _jr_act == A_DIV:
            # ── Dividend Adjustment ───────────────────────────────────────────────────

            all_trades_for_div = _cached_load_trades(st.session_state["_v_trades"])
            open_div_trades    = all_trades_for_div[all_trades_for_div.apply(_is_open, axis=1)]

            with st.container():
                st.caption(
                    "Record dividends received on open positions. "
            "Each dividend is nested under its parent trade and reduces your effective cost basis."
                )
                if open_div_trades.empty:
                    st.info("No open trades to attach dividends to.")
                else:
                    def _div_trade_label(row):
                        return (f"{row['ticker']}  ·  {fmt_date(row['entry_date'], date_fmt)}"
                        f"  ·  {fmt_qty(row['quantity'])} shares  (ID {row['id']})")

                    # Search + select above the two-column layout so both sides share the same trade
                    dv_opts    = open_div_trades.apply(_div_trade_label, axis=1).tolist()
                    _jr_sync_pick("dv_trade_sel", dv_opts,
                                  _div_trade_label(_jr_one_row)
                                  if _jr_one_row is not None and _is_open(_jr_one_row) else None,
                                  search_key="dv_search")
                    dv_search  = st.text_input("🔍 Search trade (ticker, date, or ID)",
                                                key="dv_search", placeholder="Type to filter…")
                    dv_f_opts  = [o for o in dv_opts if dv_search.lower() in o.lower()] if dv_search else dv_opts
                    dv_label   = st.selectbox("Select trade", options=dv_f_opts,
                                               key="dv_trade_sel", index=0 if dv_f_opts else None)

                    if dv_label:
                        dv_idx = dv_opts.index(dv_label)
                        dv_row = open_div_trades.iloc[dv_idx]
                        dv_id  = int(dv_row["id"])

                        dv1, dv2 = st.columns(2)
                        with dv1:
                            st.markdown("##### Record Dividend")
                            dv_date  = st.date_input("Ex-Dividend Date", value=pd.Timestamp.today().date(), key="dv_date")
                            dv_aps   = st.number_input("Amount per Share ($)", min_value=0.0, step=0.01,
                                                       format="%.4f", value=None, key="dv_aps",
                                                       placeholder="e.g. 0.25")
                            dv_qty   = st.number_input("Shares Held", min_value=0.0, step=1.0,
                                                       format="%.4f", value=float(dv_row.get("quantity") or 0) or None,
                                                       key="dv_qty",
                                                       help="Pre-filled from the trade; edit if you held a different quantity on the ex-date.")
                            dv_notes = st.text_input("Notes", placeholder="optional", key="dv_notes")
                            if st.button("Record Dividend", key="dv_submit", type="primary"):
                                if dv_aps is None or dv_aps <= 0:
                                    st.error("Amount per share is required and must be > 0.")
                                else:
                                    add_trade_dividend(dv_id, str(dv_date), float(dv_aps),
                                                       float(dv_qty) if dv_qty else None,
                                                       notes=dv_notes or "")
                                    _confirm_saved(
                                        f"{dv_row['ticker']} (ID {dv_id}): dividend recorded.",
                                        [f"- {fmt_price(dv_aps)} / share"
                                         + (f" · {fmt_price(dv_aps * dv_qty)} total" if dv_qty else ""),
                                         f"- **Ex-date:** {fmt_date(dv_date, date_fmt)}"])
                                    st.rerun()

                        with dv2:
                            st.markdown("##### Dividend History")
                            # History automatically mirrors whichever trade is selected on the left
                            _divs = load_trade_dividends(dv_id)
                            if not _divs:
                                st.info("No dividends recorded for this trade yet.")
                            else:
                                _dv_df = pd.DataFrame(_divs)[["ex_date", "amount_per_share", "quantity",
                                                               "total_amount", "notes"]]
                                _dv_df.columns = ["Ex-Date", "$/Share", "Qty", "Total", "Notes"]
                                _dv_df["$/Share"] = _dv_df["$/Share"].apply(lambda v: fmt_price(v) if v else "—")
                                _dv_df["Total"]   = _dv_df["Total"].apply(lambda v: fmt_price(v) if v else "—")
                                st.dataframe(_dv_df, width='stretch', hide_index=True)
                                _dv_total = sum(d.get("total_amount") or 0 for d in _divs)
                                st.metric("Total Dividends Received", fmt_price(_dv_total))
                                with st.expander("🗑️ Delete a dividend"):
                                    _dv_del_opts = {
                                        f"{d['ex_date']} — {fmt_price(d.get('total_amount') or d['amount_per_share'])}": d["id"]
                                        for d in _divs
                                    }
                                    _dv_del_sel = st.selectbox("Select", options=list(_dv_del_opts.keys()),
                                                                index=None, placeholder="Choose…", key="dv_del_sel")
                                    if _dv_del_sel and st.button("Delete", key="dv_del_btn", type="secondary"):
                                        delete_trade_dividend(_dv_del_opts[_dv_del_sel])
                                        st.rerun()


        if _jr_act == A_ROLL:
            # ── Options Rolling ───────────────────────────────────────────────────────

            _all_option_trades = _cached_load_trades(st.session_state["_v_trades"])
            _option_trades     = _all_option_trades[_all_option_trades["instrument_type"] == "option"]
            if not _option_trades.empty:
                with st.container():
                    st.caption(
                        "Link trades into a roll chain. A roll is when you close an expiring option and open "
                "a new one — grouping them lets you track total aggregated P&L across all legs of the roll."
                    )
                    roll_col1, roll_col2 = st.columns(2)

                    with roll_col1:
                        st.markdown("##### Create / Extend Roll Group")
                        _opt_labels = _option_trades.apply(
                            lambda r: f"{r['ticker']} {r.get('option_type','?')} ${r.get('strike','?')} "
                              f"exp {fmt_date(r.get('expiration'), date_fmt)} (ID {r['id']})",
                            axis=1,
                        ).tolist()
                        _jr_sync_pick("roll_sel", _opt_labels,
                                      [_opt_labels[_i] for _i, _tid in enumerate(_option_trades["id"])
                                       if int(_tid) in _sel_ids],
                                      search_key="roll_search")
                        _roll_search   = st.text_input("🔍 Search legs (ticker, strike, ID)",
                                                        key="roll_search", placeholder="Type to filter…")
                        _roll_f_labels = [o for o in _opt_labels if _roll_search.lower() in o.lower()] \
                                         if _roll_search else _opt_labels
                        _roll_sel = st.multiselect("Select option legs to group as a roll",
                                                   options=_roll_f_labels, key="roll_sel")
                        _roll_name = st.text_input("Roll group name (leave blank to auto-generate)",
                                                   key="roll_name_input")
                        if st.button("🔗  Group as Roll", key="roll_group_btn"):
                            if len(_roll_sel) < 2:
                                st.error("Select at least 2 legs to create a roll group.")
                            else:
                                _rg_name = (_roll_name.strip() or str(uuid.uuid4())[:8])
                                _sel_ids_roll = []
                                for _lbl in _roll_sel:
                                    _ri = _opt_labels.index(_lbl)
                                    _sel_ids_roll.append(int(_option_trades.iloc[_ri]["id"]))
                                with get_connection() as _conn:
                                    for _rid in _sel_ids_roll:
                                        _conn.execute("UPDATE trades SET roll_group=? WHERE id=?",
                                                      (_rg_name, _rid))
                                _cached_load_trades.clear()
                                _bust("_v_trades")
                                _confirm_saved(f"Roll group '{_rg_name}' created with {len(_sel_ids_roll)} legs.")
                                st.rerun()

                    with roll_col2:
                        st.markdown("##### Existing Roll Groups")
                        _rolled = _option_trades[_option_trades["roll_group"].notna()]
                        if _rolled.empty:
                            st.caption("No roll groups yet.")
                        else:
                            for _rg in _rolled["roll_group"].dropna().unique():
                                _rg_legs = _rolled[_rolled["roll_group"] == _rg]
                                _rg_pnl  = _rg_legs.apply(
                                    lambda r: _pnl_numeric(r, {}), axis=1
                                ).dropna().sum()
                                st.markdown(
                                    f"**{_rg}** — {len(_rg_legs)} legs · "
                            f"Net P&L: {fmt_pnl(_rg_pnl) if _rg_pnl else '—'}"
                                )
                                if st.button(f"Ungroup '{_rg}'", key=f"unroll_{_rg}"):
                                    with get_connection() as _conn:
                                        _conn.execute(
                                            "UPDATE trades SET roll_group=NULL WHERE roll_group=?", (_rg,)
                                        )
                                    _cached_load_trades.clear()
                                    _bust("_v_trades")
                                    st.rerun()


        if _jr_act == A_CLOSE:
            # ── Open Positions — quick close ────────────────────────────────────────
            # Close any open trade in one place without hunting for it in the table.
            _open_pos = trades[trades["exit_date"].isna()].copy()
            # Created on every run (filled or not) so the elements below keep
            # their positions when the selection comes and goes.
            _op_note = st.container()
            _op_sel = [i for i in _sel_ids if i in set(_open_pos["id"].astype(int))]
            if _op_sel:
                _open_pos = _open_pos[_open_pos["id"].astype(int).isin(_op_sel)]
                _op_note.caption(f"Showing the {len(_op_sel)} selected open "
                                 f"position{'s' if len(_op_sel) != 1 else ''} — clear the "
                                 "table selection to list them all.")
            # Collapsed on arrival, but a Close re-opens it: an expander resets to
            # this argument on every rerun, so without the flag the list would snap
            # shut after each position closed and have to be re-opened for the next.
            _op_stay_open = bool(st.session_state.pop("_op_stay_open", False))
            # Widgets in these forms keep their submitted value — clear_on_submit is
            # False, which the exit fields rely on — so a saved stop would go on
            # showing the figure just sent (0.0000 after a clear) until the page was
            # reloaded. A per-trade revision in the key makes the next run build a
            # fresh widget, which reads its value from the database instead. The
            # superseded key is dropped here, before any widget exists, because
            # Streamlit forbids touching a live widget's state.
            _op_stop_rev = st.session_state.setdefault("_op_stop_rev", {})
            for _op_stale in st.session_state.pop("_op_stop_drop", []):
                st.session_state.pop(_op_stale, None)
            with st.container():
                if _open_pos.empty:
                    st.caption("No open positions.")
                else:
                    st.caption("Move a stop with 💾, or enter an exit price and click Close — exit "
                           "date defaults to today but can be overridden. Live price (stocks) "
                           "pre-fills the exit field.")
                    # One position per row. The per-field labels live in a single
                    # header instead of on every widget, and the forms are borderless,
                    # so a row is one line tall rather than a stacked card.
                    st.markdown(
                        "<style>"
                    ".st-key-open_pos_list div[data-testid='stForm']{"
                    "  border:none !important;padding:0 !important;margin:0 !important;}"
                    ".st-key-open_pos_list div[data-testid='stVerticalBlock']{gap:0.15rem !important;}"
                    ".st-key-open_pos_list div[data-testid='stElementContainer']{margin-bottom:0 !important;}"
                    "</style>",
                        unsafe_allow_html=True,
                    )
                    _OP_COLS = [2.2, 0.85, 1.05, 1.0, 0.45, 1.1, 1.15, 0.9]
                    _op_list = st.container(key="open_pos_list")
                    _hdr = _op_list.columns(_OP_COLS, vertical_alignment="center")
                    for _hc, _ht in zip(_hdr, ["Position", "Live", "Unrealized", "Stop", "",
                                               "Exit Price", "Exit Date", ""]):
                        _hc.markdown(
                            f"<div style='font-size:0.72rem;color:#888;font-weight:600;"
                        f"text-transform:uppercase;letter-spacing:0.03em'>{_ht}</div>",
                            unsafe_allow_html=True,
                        )
                    _close_today = pd.Timestamp.today().date()
                    for _, _op in _open_pos.iterrows():
                        _opid   = int(_op["id"])
                        _opinst = str(_op.get("instrument_type") or "stock").lower()
                        _opqty  = float(_op["quantity"]) if _op.get("quantity") else 0.0
                        _opep   = float(_op["entry_price"]) if _op.get("entry_price") else 0.0
                        _opmult = float(_op.get("multiplier") or 1.0)
                        _opside = str(_op.get("side") or "long").lower()
                        _opexch = str(_op.get("exchange") or "")
                        _opsym  = _yf_symbol(str(_op["ticker"]), _opexch)
                        _opccy  = trade_currency(_op)
                        # Three currencies meet in this row and none of them are
                        # interchangeable: the quote arrives in the listing's own
                        # money, the P&L has to be struck in the USD every stored
                        # price is in, and the exit box below is typed in the
                        # currency the trade was entered in. Each is derived once
                        # here so nothing downstream has to guess which it holds.
                        # Stocks only — options and futures need the contract quote,
                        # which a plain symbol lookup can't give.
                        _oplive     = _get_single_live_price(str(_op["ticker"]), _opexch) if _opinst == "stock" else None
                        _oplive_usd = listing_to_usd(_oplive, _opsym) if _oplive is not None else None
                        # Live rate for the pre-fill; the close below re-prices at the
                        # exit date's rate, which is the one that actually gets stored.
                        _opfx       = get_fx_rate(_opccy) if _opccy != "USD" else 1.0
                        _oplive_ccy = (usd_to_native(_oplive_usd, _opfx)
                                       if _oplive_usd is not None and _opfx else None)
                        _opep_ccy   = (usd_to_native(_opep, float(_op.get("fx_rate_entry") or 1.0))
                                       if _opccy != "USD" else _opep)
                        _opupnl = None
                        if _oplive_usd is not None and _opqty and _opep:
                            _raw = (_oplive_usd - _opep) * _opqty * _opmult
                            _opupnl = -_raw if _opside == "short" else _raw

                        def _op_money(v):
                            """Format a price in this trade's own currency."""
                            if v is None:
                                return "—"
                            return (fmt_price(v) if _opccy == "USD"
                                    else f"{currency_symbol(_opccy)}{float(v):,.2f}")

                        with _op_list.form(f"close_pos_{_opid}", clear_on_submit=False,
                                           border=False):
                            cpa, cpb, cpc, cpg, cph, cpd, cpf, cpe = st.columns(
                                _OP_COLS, vertical_alignment="center")
                            _lbl = f"**{_op['ticker']}**" + (f" · {_opinst}" if _opinst != "stock" else "")
                            # The currency is only spelled out when it isn't USD — the
                            # Exit Price label that used to carry it is a shared header
                            # now and can no longer say it per row.
                            _ccy_tag = f" {_opccy}" if _opccy != "USD" else ""
                            cpa.markdown(
                                f"{_lbl} <span style='color:#888;font-size:0.85rem'>· "
                            f"{fmt_qty(_opqty)} @ {_op_money(_opep_ccy)}{_ccy_tag} · "
                            f"{fmt_date(_op['entry_date'], date_fmt)}</span>",
                                unsafe_allow_html=True,
                            )
                            cpb.markdown(
                                f"<div style='font-weight:700'>{_op_money(_oplive_ccy)}</div>",
                                unsafe_allow_html=True,
                            )
                            if _opupnl is not None:
                                _pcol = "#2ecc71" if _opupnl >= 0 else "#e74c3c"
                                _upnl_txt = f"<b style='color:{_pcol}'>{fmt_price(_opupnl)}</b>"
                            else:
                                _upnl_txt = "<span style='color:#888'>—</span>"
                            cpc.markdown(f"<div>{_upnl_txt}</div>", unsafe_allow_html=True)
                            # Stops are stored in USD like every other price, and the
                            # entry rate is what Edit Trade converts them with — so use
                            # the same one here or the two panels would disagree.
                            _opfx_e   = float(_op.get("fx_rate_entry") or 1.0)
                            _op_trail = str(_op.get("trail_type") or "fixed") != "fixed"
                            _op_stop_usd = _op.get("current_stop")
                            if _op_stop_usd is None or pd.isna(_op_stop_usd):
                                _op_stop_usd = _op.get("opening_stop")
                            _op_stop_ccy = (
                                float(usd_to_native(float(_op_stop_usd), _opfx_e)
                                      if _opccy != "USD" else float(_op_stop_usd))
                                if _op_stop_usd is not None and not pd.isna(_op_stop_usd) else None
                            )
                            # Only stocks carry a typed stop — Edit Trade offers the
                            # field for stocks alone, and a trailing stop is derived
                            # from the high rather than entered. Both cells are still
                            # drawn so every row keeps the same shape as the header.
                            _op_stop_editable = _opinst == "stock" and not _op_trail
                            _op_stop_key = f"cp_stop_{_opid}_{_op_stop_rev.get(_opid, 0)}"
                            if _op_stop_editable:
                                _cp_stop = cpg.number_input(
                                    "Stop", min_value=0.0, step=0.01, format="%.4f",
                                    value=_op_stop_ccy, key=_op_stop_key,
                                    label_visibility="collapsed",
                                    placeholder="No stop",
                                    help=(f"Stop in {_opccy}. Save with 💾 — this moves the "
                                      "current stop only; the opening stop is left as it was."
                                          if _opccy != "USD" else
                                          "Save with 💾 — this moves the current stop only; "
                                      "the opening stop is left as it was."),
                                )
                            else:
                                _cp_stop = None
                                _op_stop_note = ("trailing stop — change it with ✏️ Edit" if _op_trail
                                                 else "stops are set with ✏️ Edit")
                                cpg.markdown(
                                    f"<div style='color:#888' title='{_op_stop_note}'>"
                                f"{_op_money(_op_stop_ccy)}{' ↗' if _op_trail else ''}</div>",
                                    unsafe_allow_html=True,
                                )
                            _cp_save_stop = cph.form_submit_button(
                                "💾", width='stretch', disabled=not _op_stop_editable,
                                help="Save this stop without closing the position",
                            )
                            _cp_price = cpd.number_input(
                                "Exit Price" if _opccy == "USD"
                                else f"Exit Price ({currency_symbol(_opccy)} {_opccy})",
                                min_value=0.0, step=0.01, format="%.4f",
                                value=float(_oplive_ccy) if _oplive_ccy is not None else None,
                                key=f"cp_px_{_opid}",
                                label_visibility="collapsed",
                                help=(f"This trade was entered in {_opccy}. Type the exit in the "
                                  "same currency — it is converted at the exit date's rate.")
                                      if _opccy != "USD" else None,
                            )
                            _cp_date = cpf.date_input(
                                "Exit Date", value=_close_today, key=f"cp_dt_{_opid}",
                                label_visibility="collapsed",
                            )
                            if _cp_save_stop:
                                # A stop-only save: exit_date and exit_price go in as
                                # None, which is what they already are on an open
                                # trade. Clearing the box removes the stop entirely.
                                _new_stop = float(_cp_stop) if _cp_stop else None
                                _new_usd  = (native_to_usd(_new_stop, _opfx_e)
                                             if _new_stop is not None and _opccy != "USD"
                                             else _new_stop)
                                update_trade(
                                    _opid, None, None, _op.get("notes") or None,
                                    _new_usd, _new_usd is not None,
                                    get_trade_tag_ids(_opid),
                                )
                                _confirm_saved(
                                    f"{_op['ticker']} (ID {_opid}) stop set to {_op_money(_new_stop)}."
                                    if _new_stop is not None else
                                    f"{_op['ticker']} (ID {_opid}) stop removed.")
                                st.session_state["_op_stay_open"] = True
                                st.session_state["_op_stop_drop"] = [_op_stop_key]
                                _op_stop_rev[_opid] = _op_stop_rev.get(_opid, 0) + 1
                                st.rerun()

                            if cpe.form_submit_button("Close", width='stretch', type="primary"):
                                if not _cp_price:
                                    st.warning("Enter an exit price to close.")
                                elif _exit_before_entry(_op.get("entry_date"),
                                                        _cp_date or _close_today):
                                    st.error(_exit_before_entry_msg(
                                        _op.get("entry_date"), _cp_date or _close_today))
                                else:
                                    _cp_cs = (float(_op["current_stop"])
                                              if _op.get("current_stop") is not None
                                              and not pd.isna(_op.get("current_stop", float("nan")))
                                              else None)
                                    # The price was typed in the trade's currency, and
                                    # the column it lands in is USD — convert at the
                                    # exit date's rate and hand that rate down with it,
                                    # exactly as Exit in Pieces does. Without this a
                                    # GBP position closed here was stored as if the
                                    # pounds were dollars.
                                    _cp_dt = _cp_date or _close_today
                                    _cp_fx = (get_fx_rate_at_date(_opccy, str(_cp_dt))
                                              if _opccy != "USD" else 1.0)
                                    update_trade(
                                        _opid,
                                        _cp_dt,
                                        native_to_usd(float(_cp_price), _cp_fx),
                                        _op.get("notes") or None,
                                        _cp_cs,
                                        bool(_op.get("stop_enabled", 1)),
                                        get_trade_tag_ids(_opid),
                                        fx_rate_exit=_cp_fx,
                                    )
                                    # Realised P&L in USD, the currency every stored
                                    # price is in — the same arithmetic the trade
                                    # table does, short side flipped.
                                    _cp_exit_usd = native_to_usd(float(_cp_price), _cp_fx)
                                    _cp_pnl = None
                                    if _opqty and _opep:
                                        _cp_raw = (_cp_exit_usd - _opep) * _opqty * _opmult
                                        _cp_pnl = -_cp_raw if _opside == "short" else _cp_raw
                                    _cp_lines = [
                                        f"- **Quantity:** {fmt_qty(_opqty)}",
                                        f"- **Entry:** {_op_money(_opep_ccy)} on "
                                    f"{fmt_date(_op['entry_date'], date_fmt)}",
                                        f"- **Exit:** {_op_money(_cp_price)} on {fmt_date(_cp_dt, date_fmt)}",
                                    ]
                                    if _cp_pnl is not None:
                                        _cp_lines.append(
                                            f"- **Realised P&L:** {fmt_price(_cp_pnl)}"
                                            + (" USD" if _opccy != "USD" else "")
                                        )
                                    _confirm_saved(f"{_op['ticker']} (ID {_opid}) closed.",
                                                   _cp_lines, closed=True)
                                    st.session_state["_op_stay_open"] = True
                                    st.rerun()

            # ── Close several at once / whole spreads ─────────────────────────────
            # The Open Positions list above closes one trade per click, which for a
            # four-leg condor means four prices, four dates and four Close clicks.
            # Here any mix of positions and whole spreads is picked in one list,
            # priced in one table, and closed with one click. A spread is the open
            # legs sharing a leg_group; picking it picks every leg.
            if len(_open_pos) > 1:
                _mc_stay_open = bool(st.session_state.pop("_mc_stay_open", False))
                st.markdown("**🧺  Close Several Positions / Whole Spreads**")
                with st.container():
                    _mc_df = _open_pos.copy()
                    _mc_df["_lg"] = _mc_df["leg_group"].fillna("").astype(str).str.strip()
                    _mc_lg_n = _mc_df[_mc_df["_lg"] != ""]["_lg"].value_counts()
                    _mc_spreads = [g for g, n in _mc_lg_n.items() if n >= 2]

                    def _mc_leg_text(r) -> str:
                        _sgn = "−" if str(r.get("side") or "long").lower() == "short" else "+"
                        if str(r.get("instrument_type") or "stock").lower() == "option":
                            _k = r.get("strike")
                            _ks = f"{float(_k):g}" if _k is not None and not pd.isna(_k) else "?"
                            _cp = str(r.get("option_type") or "")[:1].upper()
                            return f"{_sgn}{fmt_qty(r['quantity'])} {_ks}{_cp} {fmt_date(r.get('expiration') or None, date_fmt)}"
                        return f"{_sgn}{fmt_qty(r['quantity'])} {r['ticker']}"

                    _mc_items: dict = {}   # option key → (label, [trade ids])
                    for _g in _mc_spreads:
                        _legs = _mc_df[_mc_df["_lg"] == _g]
                        _mc_items[f"spread:{_g}"] = (
                            f"🧩 {_legs.iloc[0]['ticker']} spread ({len(_legs)} legs): "
                            + ", ".join(_mc_leg_text(r) for _, r in _legs.iterrows()),
                            [int(i) for i in _legs["id"]],
                        )
                    for _, _r in _mc_df[~_mc_df["_lg"].isin(_mc_spreads)].iterrows():
                        _inst = str(_r.get("instrument_type") or "stock").lower()
                        _mc_items[f"trade:{int(_r['id'])}"] = (
                            f"{_r['ticker']}{' · ' + _inst if _inst != 'stock' else ''}: "
                        f"{_mc_leg_text(_r)} · {fmt_date(_r['entry_date'], date_fmt)} (ID {int(_r['id'])})",
                            [int(_r["id"])],
                        )

                    st.caption(
                        "Pick positions and/or whole spreads, check the exit prices, and close "
                    "them all in one go. Prices are per share (per contract unit for "
                    "options), in each trade's own currency. Stocks pre-fill with the live "
                    "price and expired options with 0 on their expiration date."
                    )
                    _mc_all = st.checkbox("Select everything", key="mc_select_all")
                    _mc_pick = st.multiselect(
                        "Positions to close", list(_mc_items),
                        default=list(_mc_items) if _mc_all else None,
                        format_func=lambda k: _mc_items[k][0],
                        key=f"mc_pick_{int(_mc_all)}",
                        placeholder="Choose positions or spreads",
                    )
                    _mc_ids = [i for k in _mc_pick for i in _mc_items[k][1]]
                    if _mc_ids:
                        _mc_date = st.date_input(
                            "Exit date", value=_close_today, key="mc_exit_date",
                            help="Used for every row except options already past expiration, "
                             "which default to their expiration date. Each row can be "
                             "changed in the table.",
                        )
                        _mc_sel = _mc_df[_mc_df["id"].isin(_mc_ids)].copy()
                        _mc_sel["_order"] = _mc_sel["id"].map({v: i for i, v in enumerate(_mc_ids)})
                        _mc_sel = _mc_sel.sort_values("_order")

                        # Option quotes only come from IB; ask once for every leg.
                        _mc_occ = {
                            int(r["id"]): _get_live_ticker(r) for _, r in _mc_sel.iterrows()
                            if str(r.get("instrument_type") or "stock").lower() == "option"
                        }
                        try:
                            _mc_opt_live = get_live_data(tuple(sorted(set(_mc_occ.values())))) if _mc_occ else {}
                        except Exception:
                            _mc_opt_live = {}

                        _mc_rows = []
                        for _, r in _mc_sel.iterrows():
                            _id   = int(r["id"])
                            _inst = str(r.get("instrument_type") or "stock").lower()
                            _ccy  = trade_currency(r)
                            _fx_e = float(r.get("fx_rate_entry") or 1.0)
                            _ep   = float(r["entry_price"] or 0)
                            _exp  = str(r.get("expiration") or "")[:10]
                            _px, _dt_row = None, _mc_date
                            if _inst == "option" and _exp and _exp < _close_today.isoformat():
                                _px, _dt_row = 0.0, pd.Timestamp(_exp).date()
                            elif _inst == "option":
                                _px = (_mc_opt_live.get(_mc_occ.get(_id), {}) or {}).get("price")
                            elif _inst == "stock":
                                _live = _get_single_live_price(str(r["ticker"]), str(r.get("exchange") or ""))
                                _usd = (listing_to_usd(_live, _yf_symbol(str(r["ticker"]), str(r.get("exchange") or "")))
                                        if _live is not None else None)
                                if _usd is not None:
                                    _px = _usd if _ccy == "USD" else usd_to_native(_usd, get_fx_rate(_ccy))
                            _mc_rows.append({
                                "ID": _id,
                                "Position": _mc_leg_text(r) if _inst == "option" else str(r["ticker"]),
                                "Ticker": str(r["ticker"]),
                                "Side": str(r.get("side") or "long"),
                                "Qty": float(r["quantity"] or 0),
                                "Entry": round(_ep if _ccy == "USD" else usd_to_native(_ep, _fx_e), 4),
                                "Ccy": _ccy,
                                "Exit Price": round(float(_px), 4) if _px is not None else None,
                                "Exit Date": _dt_row,
                            })
                        _mc_base = pd.DataFrame(_mc_rows)
                        # Keyed on the selection and shared date so a new pick builds a
                        # fresh table with fresh pre-fills rather than keeping edits
                        # typed against a different set of rows.
                        _mc_edited = st.data_editor(
                            _mc_base,
                            key=f"mc_editor_{hash((tuple(_mc_ids), str(_mc_date)))}",
                            hide_index=True, width="stretch",
                            disabled=["ID", "Position", "Ticker", "Side", "Qty", "Entry", "Ccy"],
                            column_config={
                                "Exit Price": st.column_config.NumberColumn(min_value=0.0, format="%.4f",
                                                                            required=True),
                                "Exit Date":  st.column_config.DateColumn(required=True),
                                "Qty":        st.column_config.NumberColumn(format="%g"),
                            },
                        )

                        # P&L preview in USD, and a net price per spread so the total
                        # can be checked against the fill the broker shows.
                        _mc_by_id = {int(r["id"]): r for _, r in _mc_sel.iterrows()}
                        _mc_total, _mc_missing, _mc_bad_dates = 0.0, [], []
                        _mc_net: dict = {}
                        for _, e in _mc_edited.iterrows():
                            r = _mc_by_id[int(e["ID"])]
                            if e["Exit Price"] is None or pd.isna(e["Exit Price"]):
                                _mc_missing.append(e["Position"])
                                continue
                            _d = e["Exit Date"] if not pd.isna(e["Exit Date"]) else _mc_date
                            if _exit_before_entry(r.get("entry_date"), _d):
                                _mc_bad_dates.append(e["Position"])
                            _ccy = e["Ccy"]
                            _fx  = get_fx_rate_at_date(_ccy, str(_d)) if _ccy != "USD" else 1.0
                            _raw = ((native_to_usd(float(e["Exit Price"]), _fx) - float(r["entry_price"] or 0))
                                    * float(r["quantity"] or 0) * float(r.get("multiplier") or 1.0))
                            _mc_total += -_raw if e["Side"] == "short" else _raw
                            _g = r["_lg"]
                            if _g in _mc_spreads:
                                _sgn = -1.0 if e["Side"] == "short" else 1.0
                                _mc_net[_g] = _mc_net.get(_g, 0.0) + _sgn * float(e["Exit Price"]) * float(r["quantity"] or 0)

                        for _g, _nv in _mc_net.items():
                            _legs = _mc_df[_mc_df["_lg"] == _g]
                            _units = spread_unit_count(list(_legs["quantity"])) or 1.0
                            _per = _nv / _units
                            st.caption(
                                f"🧩 {_legs.iloc[0]['ticker']} spread — net exit "
                            f"{'credit' if _per >= 0 else 'debit'} of {fmt_price(abs(_per))} per spread "
                            f"({fmt_qty(_units)} spread{'s' if _units != 1 else ''})"
                            )
                        if not _mc_missing:
                            _pcol = "#2ecc71" if _mc_total >= 0 else "#e74c3c"
                            st.markdown(
                                f"Realised P&L if closed: <b style='color:{_pcol}'>{fmt_price(_mc_total)}</b>",
                                unsafe_allow_html=True,
                            )

                        if st.button(f"Close {len(_mc_edited)} position{'s' if len(_mc_edited) != 1 else ''}",
                                     type="primary", key="mc_close_btn"):
                            if _mc_missing:
                                st.warning("Enter an exit price for: " + ", ".join(_mc_missing))
                            elif _mc_bad_dates:
                                st.error("The exit date is before the entry date for: "
                                         + ", ".join(_mc_bad_dates))
                            else:
                                _mc_errs, _mc_done = [], []
                                for _, e in _mc_edited.iterrows():
                                    _d = e["Exit Date"] if not pd.isna(e["Exit Date"]) else _mc_date
                                    _d = pd.Timestamp(_d).date()
                                    _ccy = e["Ccy"]
                                    _fx  = get_fx_rate_at_date(_ccy, str(_d)) if _ccy != "USD" else 1.0
                                    try:
                                        close_open_trade(int(e["ID"]), _d,
                                                         native_to_usd(float(e["Exit Price"]), _fx),
                                                         fx_rate_exit=_fx)
                                        _mc_done.append(f"- {e['Position']} @ {float(e['Exit Price']):,.4f}"
                                                    f"{' ' + _ccy if _ccy != 'USD' else ''}")
                                    except Exception as ex:
                                        _mc_errs.append(f"- ⚠️ {e['Position']}: {ex}")
                                _confirm_saved(
                                    f"{len(_mc_done)} position{'s' if len(_mc_done) != 1 else ''} closed.",
                                    _mc_done + _mc_errs + [f"- **Realised P&L:** {fmt_price(_mc_total)}"],
                                    closed=True)
                                for _k in ("mc_select_all", "mc_pick_0", "mc_pick_1"):
                                    st.session_state.pop(_k, None)
                                st.session_state["_mc_stay_open"] = True
                                st.rerun()


        if _jr_act == A_SPREAD:
            # ── Spread linking (2+ rows selected) ──────────────────────────
            if len(valid_non_group_rows) >= 2:
                sel_ids = [int(filtered.iloc[i]["id"]) for i in valid_non_group_rows]
                sel_groups = (
                    filtered.iloc[valid_non_group_rows]["leg_group"].dropna().unique().tolist()
                    if "leg_group" in filtered.columns else []
                )
                all_same_group = (
                    len(sel_groups) == 1
                    and all(
                        filtered.iloc[i].get("leg_group") == sel_groups[0]
                        for i in valid_non_group_rows
                    )
                )

                st.markdown("**Spread Linking**")
                sl1, sl2 = st.columns([1, 3])

                if all_same_group:
                    if sl1.button("🔓  Ungroup Spread"):
                        update_spread_group(sel_ids, None, None)
                        _confirm_saved(f"Spread ungrouped ({len(sel_ids)} legs).")
                        st.rerun()

                with sl2:
                    _SPREAD_TYPES_BULK = ["Vertical", "Straddle", "Strangle", "Iron Condor", "Butterfly", "Calendar", "Custom"]
                    bulk_spread_type = st.selectbox("Spread Type", ["—"] + _SPREAD_TYPES_BULK, key="bulk_spread_type")

                if sl1.button("🔗  Group as Spread"):
                    grp = str(uuid.uuid4())[:8]
                    stype = bulk_spread_type if bulk_spread_type != "—" else None
                    update_spread_group(sel_ids, grp, stype)
                    _confirm_saved(f"{len(sel_ids)} legs grouped as a spread"
                                   + (f" ({stype})." if stype else "."))
                    st.rerun()

            if len(valid_non_group_rows) < 2:
                st.info("Select two or more legs in the table (with **Group by ticker** "
                        "off) to group them as a spread, or to ungroup one.")

        if _jr_act == A_TAG:
            _tag_target_hint = (f"{len(_sel_ids)} selected" if _sel_ids
                                else "nothing selected")
            bulk_tag_names = st.multiselect("Apply tags",
                                            options=list(tag_name_to_id.keys()), key="bulk_tag")
            _tag_b1, _tag_b2, _ = st.columns([1, 1, 2])
            _tag_sel_click = _tag_b1.button(
                f"Tag Selected ({len(_sel_ids)})",
                key="bulk_tag_sel", width="stretch",
                disabled=not (bulk_tag_names and _sel_ids),
            )
            _tag_all_click = _tag_b2.button(
                f"Tag All Filtered ({len(_bulk_all_ids)})",
                key="bulk_tag_all", width="stretch",
                disabled=not (bulk_tag_names and _bulk_all_ids),
            )
            if bulk_tag_names and (_tag_sel_click or _tag_all_click):
                _tag_target_ids = _sel_ids if _tag_sel_click else _bulk_all_ids
                for tid in _tag_target_ids:
                    for tag_name in bulk_tag_names:
                        add_tag_to_trade(tid, tag_name_to_id[tag_name])
                _confirm_saved(
                    f"Tagged {len(_tag_target_ids)} trade"
                    f"{'s' if len(_tag_target_ids) != 1 else ''}.",
                    [f"- **Tags:** {', '.join(sorted(bulk_tag_names, key=str.lower))}"])
                st.rerun()
            st.caption("Add, delete and bulk-edit tags in ⚙️ Settings → 🏷️ Tags.")

        if _jr_act == A_CHART:
            with st.container():

                chart_labels = trades.apply(trade_label, axis=1).tolist()
                _jr_sync_pick("chart_trade_sel", chart_labels,
                              trade_label(_jr_one_row) if _jr_one_row is not None else None)
                chart_lbl = st.selectbox("Select trade", chart_labels, key="chart_trade_sel")
                chart_row = trades.iloc[chart_labels.index(chart_lbl)]

                # Always chart the underlying ticker (not OCC symbol)
                chart_ticker = chart_row["ticker"]
                entry_d      = pd.to_datetime(chart_row["entry_date"])
                exit_d       = pd.to_datetime(chart_row["exit_date"]) if (
                                   chart_row["exit_date"] and not pd.isna(chart_row["exit_date"])
                               ) else today_ts

                chart_end = (exit_d + pd.Timedelta(days=5)).strftime("%Y-%m-%d")

                # Time frame selector — controls how much history is shown before chart_end
                _tf_cols = st.columns([3, 2])
                with _tf_cols[1]:
                    _tf_labels = ["Auto", "1M", "3M", "6M", "1Y", "2Y"]
                    _chart_tf  = st.radio(
                        "Time frame", _tf_labels, horizontal=True,
                        index=0, key="chart_tf",
                        help="Auto = 3 months before entry; others = lookback from exit date",
                    )
                if _chart_tf == "Auto":
                    chart_start = (entry_d - pd.DateOffset(months=3)).strftime("%Y-%m-%d")
                else:
                    _tf_months = {"1M": 1, "3M": 3, "6M": 6, "1Y": 12, "2Y": 24}[_chart_tf]
                    chart_start = (exit_d - pd.DateOffset(months=_tf_months)).strftime("%Y-%m-%d")

                # Sector ETF
                sector     = get_ticker_sector(chart_ticker)
                sector_etf = SECTOR_ETF_MAP.get(sector) if sector else None

                overlay_opts = ["SPY", "QQQ"]
                if sector_etf and sector_etf not in overlay_opts:
                    overlay_opts.append(f"{sector_etf} ({sector})")

                with _tf_cols[0]:
                    selected_overlays = st.multiselect("Overlays", overlay_opts, default=[], key="chart_overlays")
                    selected_smas = st.multiselect(
                        "Moving averages (SMA)", [20, 50, 150, 200], default=[],
                        key="chart_smas",
                        help="Simple moving averages of the closing price, drawn on the price axis",
                    )

                # Indicator controls — variable-length EMA (price axis) and Mansfield
                # Relative Strength Index (its own oscillator panel).
                _ind_cols = st.columns([2, 1, 2, 2])
                with _ind_cols[0]:
                    ema_length = st.number_input(
                        "EMA length", min_value=2, max_value=400, value=None, step=1,
                        key="chart_ema_len",
                        help="Exponential moving average of the close, drawn on the price axis. Leave blank to hide.",
                    )
                with _ind_cols[1]:
                    mrsi_on = st.checkbox(
                        "MRSI", value=False, key="chart_mrsi_on",
                        help="Mansfield Relative Strength Index — the stock's performance "
                         "relative to a benchmark, plotted in its own panel around a zero line.",
                    )
                # Benchmark options for MRSI mirror the overlay tickers (SPY/QQQ/sector).
                _mrsi_bench_opts = ["SPY", "QQQ"] + (
                    [f"{sector_etf} ({sector})"] if sector_etf and sector_etf not in ("SPY", "QQQ") else []
                )
                with _ind_cols[2]:
                    mrsi_bench_lbl = st.selectbox(
                        "MRSI benchmark", _mrsi_bench_opts, index=0,
                        key="chart_mrsi_bench", disabled=not mrsi_on,
                        help="Index/ETF the stock's relative strength is measured against.",
                    )
                with _ind_cols[3]:
                    mrsi_length = st.number_input(
                        "MRSI length", min_value=10, max_value=400, value=200, step=1,
                        key="chart_mrsi_len", disabled=not mrsi_on,
                        help="Lookback for the relative-strength moving average. "
                         "Stan Weinstein's default is ~52 weeks (≈200 trading days).",
                    )

                _yf_point = yf_net.mark()
                chart_df = load_chart_data(chart_ticker, chart_start, chart_end)

                if chart_df.empty:
                    st.warning(
                        yf_net.failure_message() if yf_net.failed_since(_yf_point)
                        else f"No price data found for {chart_ticker}."
                    )
                else:
                    fig = go.Figure()

                    # Candlestick — main series
                    fig.add_candlestick(
                        x=chart_df.index,
                        open=chart_df["Open"],
                        high=chart_df["High"],
                        low=chart_df["Low"],
                        close=chart_df["Close"],
                        name=chart_ticker,
                        increasing_line_color="#2ecc71",
                        decreasing_line_color="#e74c3c",
                        showlegend=True,
                    )

                    # Volume — colored bars on a dedicated bottom panel (yaxis y3)
                    if "Volume" in chart_df.columns and chart_df["Volume"].notna().any():
                        _vol_colors = [
                            "rgba(46, 204, 113, 0.45)" if c >= o else "rgba(231, 76, 60, 0.45)"
                            for o, c in zip(chart_df["Open"], chart_df["Close"])
                        ]
                        fig.add_bar(
                            x=chart_df.index,
                            y=chart_df["Volume"],
                            marker_color=_vol_colors,
                            name="Volume",
                            yaxis="y3",
                            showlegend=False,
                            hovertemplate="Vol %{y:,.0f}<extra></extra>",
                        )

                    # Simple moving averages — drawn on the price axis. Fetch extra
                    # history before the visible window so longer SMAs (e.g. 200) are
                    # valid from the chart's left edge instead of starting blank.
                    if selected_smas:
                        _sma_colors = {20: "#f1c40f", 50: "#1abc9c", 150: "#9b59b6", 200: "#e84393"}
                        _max_p = max(selected_smas)
                        _sma_start = (
                            pd.Timestamp(chart_start) - pd.Timedelta(days=int(_max_p * 1.6) + 15)
                        ).strftime("%Y-%m-%d")
                        _sma_src = load_chart_data(chart_ticker, _sma_start, chart_end)
                        if not _sma_src.empty and "Close" in _sma_src.columns:
                            _vis_start = pd.Timestamp(chart_start)
                            for _p in sorted(selected_smas):
                                _sma = _sma_src["Close"].rolling(_p).mean()
                                _sma = _sma[_sma.index >= _vis_start]
                                fig.add_scatter(
                                    x=_sma.index, y=_sma, mode="lines",
                                    name=f"SMA {_p}",
                                    line=dict(width=1.3, color=_sma_colors.get(_p)),
                                    hovertemplate=f"SMA {_p} " + "%{y:.2f}<extra></extra>",
                                )

                    # Variable-length EMA — drawn on the price axis. Fetch warm-up
                    # history before the visible window so the average has converged by
                    # the chart's left edge instead of starting cold.
                    if ema_length:
                        _ema_p = int(ema_length)
                        _ema_start = (
                            pd.Timestamp(chart_start) - pd.Timedelta(days=int(_ema_p * 4) + 15)
                        ).strftime("%Y-%m-%d")
                        _ema_src = load_chart_data(chart_ticker, _ema_start, chart_end)
                        if not _ema_src.empty and "Close" in _ema_src.columns:
                            _ema = _ema_src["Close"].ewm(span=_ema_p, adjust=False).mean()
                            _ema = _ema[_ema.index >= pd.Timestamp(chart_start)]
                            fig.add_scatter(
                                x=_ema.index, y=_ema, mode="lines",
                                name=f"EMA {_ema_p}",
                                line=dict(width=1.3, color="#00bcd4", dash="dot"),
                                hovertemplate=f"EMA {_ema_p} " + "%{y:.2f}<extra></extra>",
                            )

                    # Trade-window shading
                    # Pass dates as strings — plotly's annotation arithmetic breaks with Timestamps in pandas ≥2.x
                    trade_is_open = _is_open(chart_row)
                    entry_s = entry_d.strftime("%Y-%m-%d")
                    exit_s  = exit_d.strftime("%Y-%m-%d")
                    fig.add_vrect(
                        x0=entry_s, x1=exit_s,
                        fillcolor="rgba(52, 152, 219, 0.12)",
                        layer="below", line_width=0,
                    )
                    # add_vline with annotation_text triggers plotly's _mean() on string x-values — use shape+annotation instead
                    fig.add_shape(type="line", x0=entry_s, x1=entry_s, y0=0, y1=1,
                                  xref="x", yref="paper",
                                  line=dict(dash="dash", color="#3498db", width=1))
                    fig.add_annotation(x=entry_s, y=1, xref="x", yref="paper",
                                       text="Entry", showarrow=False, xanchor="left",
                                       font=dict(color="#3498db"), yshift=4)
                    if not trade_is_open:
                        fig.add_shape(type="line", x0=exit_s, x1=exit_s, y0=0, y1=1,
                                      xref="x", yref="paper",
                                      line=dict(dash="dash", color="#e67e22", width=1))
                        fig.add_annotation(x=exit_s, y=1, xref="x", yref="paper",
                                           text="Exit", showarrow=False, xanchor="right",
                                           font=dict(color="#e67e22"), yshift=4)

                    # Mark entry / exit price levels. Skipped for option legs, which are
                    # priced in premium and don't sit on the underlying's price scale.
                    _chart_inst = str(chart_row.get("instrument_type") or "stock")
                    if _chart_inst != "option":
                        _entry_px = chart_row.get("entry_price")
                        if _entry_px is not None and not pd.isna(_entry_px):
                            _entry_px = float(_entry_px)
                            fig.add_shape(type="line", x0=entry_s, x1=exit_s,
                                          y0=_entry_px, y1=_entry_px, xref="x", yref="y",
                                          line=dict(dash="dot", color="#3498db", width=1))
                            fig.add_scatter(
                                x=[entry_d], y=[_entry_px], mode="markers",
                                marker=dict(symbol="diamond", size=11, color="#3498db",
                                            line=dict(color="#ffffff", width=1)),
                                name="Entry price", showlegend=False,
                                hovertemplate=f"Entry ${px_num(_entry_px)}<extra></extra>",
                            )
                            fig.add_annotation(x=entry_s, y=_entry_px, xref="x", yref="y",
                                               text=f"Entry ${px_num(_entry_px)}", showarrow=False,
                                               xanchor="right", xshift=-6,
                                               font=dict(size=10, color="#3498db"),
                                               bgcolor="rgba(0,0,0,0.35)")
                        _exit_px = chart_row.get("exit_price")
                        if not trade_is_open and _exit_px is not None and not pd.isna(_exit_px):
                            _exit_px = float(_exit_px)
                            fig.add_shape(type="line", x0=entry_s, x1=exit_s,
                                          y0=_exit_px, y1=_exit_px, xref="x", yref="y",
                                          line=dict(dash="dot", color="#e67e22", width=1))
                            fig.add_scatter(
                                x=[exit_d], y=[_exit_px], mode="markers",
                                marker=dict(symbol="diamond", size=11, color="#e67e22",
                                            line=dict(color="#ffffff", width=1)),
                                name="Exit price", showlegend=False,
                                hovertemplate=f"Exit ${px_num(_exit_px)}<extra></extra>",
                            )
                            fig.add_annotation(x=exit_s, y=_exit_px, xref="x", yref="y",
                                               text=f"Exit ${px_num(_exit_px)}", showarrow=False,
                                               xanchor="left", xshift=6,
                                               font=dict(size=10, color="#e67e22"),
                                               bgcolor="rgba(0,0,0,0.35)")

                    # Overlays — plotted as % change from their first close on a
                    # dedicated right-hand axis. Previously they were rebased onto the
                    # underlying's price and shared the candlestick's y-axis, so any
                    # overlay whose range differed stretched the axis and squashed the
                    # candles. A separate %-axis lets the candles auto-scale on their
                    # own while the comparison stays clearly readable.
                    _overlay_drawn = False
                    for ov in selected_overlays:
                        ov_ticker = ov.split(" ")[0]
                        ov_df = load_chart_data(ov_ticker, chart_start, chart_end)
                        if ov_df.empty:
                            continue
                        ov_first = float(ov_df["Close"].iloc[0])
                        if ov_first == 0:
                            continue
                        ov_pct = (ov_df["Close"] / ov_first - 1.0) * 100.0
                        fig.add_scatter(
                            x=ov_df.index,
                            y=ov_pct,
                            mode="lines",
                            name=f"{ov_ticker} %",
                            line=dict(width=1.5),
                            yaxis="y2",
                            hovertemplate="%{y:.2f}%<extra>" + ov_ticker + "</extra>",
                        )
                        _overlay_drawn = True

                    # Add-to-position markers (triangles at each additional buy lot)
                    _chart_lots = load_trade_lots(int(chart_row["id"]))
                    _add_lots = [l for l in _chart_lots if l["lot_type"] == "add"]
                    if _add_lots:
                        _lot_dates  = []
                        _lot_prices = []
                        _lot_labels = []
                        for _l in _add_lots:
                            _lot_date_str = _l["date"]
                            _lot_qty      = _l["quantity"]
                            _lot_price    = _l["price"]
                            # Find the chart close on or after the lot date to position the marker
                            _lot_ts = pd.Timestamp(_lot_date_str)
                            _chart_after = chart_df[chart_df.index >= _lot_ts]
                            if not _chart_after.empty:
                                _lot_dates.append(_chart_after.index[0])
                            else:
                                _lot_dates.append(_lot_ts)
                            _lot_prices.append(_lot_price)
                            _lot_labels.append(f"Add {_lot_qty:g} @ {_lot_price:.2f}")
                        fig.add_scatter(
                            x=_lot_dates,
                            y=_lot_prices,
                            mode="markers+text",
                            marker=dict(
                                symbol="triangle-up",
                                size=14,
                                color="#f39c12",
                                line=dict(color="#e67e22", width=1.5),
                            ),
                            text=_lot_labels,
                            textposition="top center",
                            textfont=dict(size=10, color="#f39c12"),
                            name="Add to Position",
                            hovertemplate="%{text}<extra></extra>",
                        )

                    # Mansfield Relative Strength Index — the stock's close divided by
                    # the benchmark's close (the "relative strength" ratio), expressed
                    # as a % deviation from its own moving average. Above zero = the
                    # stock is outperforming the benchmark; below zero = lagging.
                    _mrsi_drawn = False
                    if mrsi_on:
                        _mrsi_p = int(mrsi_length)
                        _mrsi_bench = mrsi_bench_lbl.split(" ")[0]
                        # Warm-up history so the ratio's moving average is valid at the
                        # left edge, same approach as the SMA/EMA overlays.
                        _mrsi_start = (
                            pd.Timestamp(chart_start) - pd.Timedelta(days=int(_mrsi_p * 1.6) + 15)
                        ).strftime("%Y-%m-%d")
                        _stk_src = load_chart_data(chart_ticker, _mrsi_start, chart_end)
                        _bnch_src = load_chart_data(_mrsi_bench, _mrsi_start, chart_end)
                        if (not _stk_src.empty and not _bnch_src.empty
                                and "Close" in _stk_src.columns and "Close" in _bnch_src.columns):
                            _rs = (_stk_src["Close"] / _bnch_src["Close"]).dropna()
                            _rs_ma = _rs.rolling(_mrsi_p).mean()
                            _mrsi = (_rs / _rs_ma - 1.0) * 100.0
                            _mrsi = _mrsi[_mrsi.index >= pd.Timestamp(chart_start)].dropna()
                            if not _mrsi.empty:
                                fig.add_scatter(
                                    x=_mrsi.index, y=_mrsi, mode="lines",
                                    name=f"MRSI {_mrsi_p} vs {_mrsi_bench}",
                                    line=dict(width=1.4, color="#9b59b6"),
                                    yaxis="y4",
                                    hovertemplate="MRSI %{y:.2f}%<extra>vs " + _mrsi_bench + "</extra>",
                                )
                                # Zero reference line on the MRSI panel.
                                fig.add_shape(
                                    type="line", x0=0, x1=1, xref="paper",
                                    y0=0, y1=0, yref="y4",
                                    line=dict(color=_CHT_FONT, width=1, dash="dash"),
                                )
                                _mrsi_drawn = True

                    # Panel layout — stack price / (MRSI) / volume vertically. Reserve a
                    # slice for the MRSI oscillator only when it's actually drawn so the
                    # price panel keeps its full height otherwise.
                    if _mrsi_drawn:
                        _price_dom = [0.46, 1.0]
                        _mrsi_dom  = [0.20, 0.40]
                        _vol_dom   = [0.0, 0.14]
                    else:
                        _price_dom = [0.26, 1.0]
                        _vol_dom   = [0.0, 0.18]

                    trade_status = "Open" if trade_is_open else "Closed"
                    fig.update_layout(
                        title=f"{chart_ticker}  ·  "
                          f"{fmt_date(chart_row['entry_date'], date_fmt)} → "
                          f"{fmt_date(chart_row['exit_date'] if not trade_is_open else str(today_ts.date()), date_fmt)}"
                          f"  ({trade_status})",
                        xaxis_rangeslider_visible=False,
                        hovermode="x unified",
                        height=600,
                        # Match the active app theme instead of Streamlit's fixed dark base
                        paper_bgcolor=_CHT_BG, plot_bgcolor=_CHT_BG,
                        font=dict(color=_CHT_FONT),
                        # Price candles occupy the top panel; volume sits at the bottom,
                        # with the MRSI oscillator (if enabled) sandwiched between them.
                        xaxis=dict(gridcolor=_CHT_GRID),
                        yaxis=dict(domain=_price_dom, title="Price", gridcolor=_CHT_GRID),
                        yaxis3=dict(
                            domain=_vol_dom, title="Volume",
                            showgrid=False, side="left",
                        ),
                        bargap=0.1,
                    )
                    if _mrsi_drawn:
                        fig.update_layout(
                            yaxis4=dict(
                                domain=_mrsi_dom, title="MRSI %",
                                gridcolor=_CHT_GRID, side="left",
                                zeroline=False, ticksuffix="%",
                            ),
                        )
                    if _overlay_drawn:
                        # Right-hand %-axis for the overlays; move the legend up so it
                        # doesn't collide with the axis title.
                        fig.update_layout(
                            yaxis2=dict(
                                title="Overlay % change",
                                overlaying="y", side="right",
                                showgrid=False, zeroline=True,
                                zerolinecolor="rgba(255,255,255,0.18)",
                                ticksuffix="%",
                            ),
                            legend=dict(orientation="h", yanchor="bottom", y=1.02,
                                        xanchor="left", x=0),
                        )
                    # Collapse non-trading days (weekends) so the chart tracks like a
                    # standard trading chart instead of showing flat weekend gaps.
                    fig.update_xaxes(rangebreaks=[dict(bounds=["sat", "mon"])])
                    st.plotly_chart(fig, width='stretch', theme=None)

                # ── Chart notes ───────────────────────────────────────────────────
                st.markdown("#### Chart Notes")
                _chart_id   = int(chart_row["id"])
                _cur_cnotes = str(chart_row.get("chart_notes") or "")
                _new_cnotes = st.text_area("Notes for this chart", value=_cur_cnotes,
                                           height=100, key="chart_notes_input",
                                           placeholder="Observations, patterns, setups…")
                if st.button("Save Chart Notes", key="save_chart_notes"):
                    update_chart_notes(_chart_id, _new_cnotes)
                    st.success("Chart notes saved.")
                    st.rerun()


        if _jr_act == A_DELETE:
            # Delete selected rows (if any) or all filtered trades
            _target_ids   = _sel_ids if _sel_ids else _bulk_all_ids
            _bulk_n       = len(_target_ids)
            _del_label    = f"🗑️  Delete Selected ({_bulk_n})" if _sel_ids else f"🗑️  Delete All Filtered ({_bulk_n})"
            _del_key      = "_bulk_del_confirm"
            _dl1, _ = st.columns([1, 3])
            if not st.session_state.get(_del_key):
                if _dl1.button(_del_label, disabled=_bulk_n == 0, width="stretch"):
                    st.session_state[_del_key] = True
                    st.rerun()
            else:
                _dl1.warning(f"Permanently delete {_bulk_n} trade{'s' if _bulk_n != 1 else ''}? "
                             "This cannot be undone.")
                _dc1, _dc2 = _dl1.columns(2)
                if _dc1.button("Yes", key="bulk_del_yes", type="primary"):
                    bulk_delete_trades(_target_ids)
                    st.session_state[_del_key] = False
                    st.session_state["_reset_table_sel"] = True
                    st.rerun()
                if _dc2.button("No", key="bulk_del_no"):
                    st.session_state[_del_key] = False
                    st.rerun()

        # ── Spread Summaries ───────────────────────────────────────────────────

        if "leg_group" in _pre_agg_filtered.columns:
            _spread_rows = _pre_agg_filtered[
                _pre_agg_filtered["leg_group"].notna() & (_pre_agg_filtered["leg_group"].astype(str) != "")
            ]
            if not _spread_rows.empty:
                st.markdown("---")
                st.markdown("**Spread Summaries**")
                _sum_rows  = []
                _grp_index = {}   # grp → legs DataFrame for the detail view
                _today_dt  = pd.Timestamp.today().normalize()
                for grp, legs in _spread_rows.groupby("leg_group"):
                    if len(legs) < 2:
                        continue
                    is_open_legs = legs.apply(_is_open, axis=1)
                    status       = "Open" if is_open_legs.any() else "Closed"
                    # Stored spread type, or auto-detect
                    stype_val = None
                    if "spread_type" in legs.columns and legs["spread_type"].notna().any():
                        stype_val = legs["spread_type"].dropna().iloc[0]
                    stype_display = stype_val if stype_val else _detect_spread_type(legs)

                    # P&L split: unrealized (open legs) vs realised (closed legs)
                    _u_vals = [_pnl_numeric(r, live_data) for _, r in legs[is_open_legs].iterrows()]
                    _r_vals = [_pnl_numeric(r, live_data) for _, r in legs[~is_open_legs].iterrows()]
                    _u_has_data    = any(v is not None for v in _u_vals)
                    _r_has_data    = any(v is not None for v in _r_vals)
                    unrealized_pnl = sum(v for v in _u_vals if v is not None) if _u_has_data else None
                    realized_pnl   = sum(v for v in _r_vals if v is not None) if _r_has_data else None
                    combined_pnl   = (unrealized_pnl or 0) + (realized_pnl or 0)

                    # Greeks: sum of all legs
                    total_delta = None
                    total_theta = None
                    if "delta" in legs.columns:
                        _d = pd.to_numeric(legs["delta"], errors="coerce").dropna()
                        if not _d.empty:
                            total_delta = float(_d.sum())
                    if "theta" in legs.columns:
                        _t = pd.to_numeric(legs["theta"], errors="coerce").dropna()
                        if not _t.empty:
                            total_theta = float(_t.sum())

                    # DTE: nearest expiration among open legs
                    dte_str = "—"
                    if "expiration" in legs.columns:
                        _open_exp = legs.loc[is_open_legs, "expiration"].dropna()
                        if not _open_exp.empty:
                            _min_exp = pd.to_datetime(_open_exp, errors="coerce").min()
                            if pd.notna(_min_exp):
                                _dte_days = (_min_exp.normalize() - _today_dt).days
                                dte_str = f"{_dte_days}d"

                    _sum_rows.append({
                        "Ticker":          legs["ticker"].iloc[0],
                        "Spread Type":     stype_display,
                        "Legs":            len(legs),
                        "Status":          status,
                        "Delta":           fmt_num(total_delta, 4) if total_delta is not None else "—",
                        "Theta":           fmt_num(total_theta, 4) if total_theta is not None else "—",
                        "Unrealized P&L":  fmt_pnl(unrealized_pnl) if unrealized_pnl is not None else "—",
                        "Realized P&L":    fmt_pnl(realized_pnl)   if realized_pnl   is not None else "—",
                        "Total P&L":       fmt_pnl(combined_pnl) if (_u_has_data or _r_has_data) else "—",
                        "DTE":             dte_str,
                        "_grp":            str(grp),   # hidden key for detail lookup
                    })
                    _grp_index[str(grp)] = legs.copy()

                # ── One expander per spread (inline expand arrow) ─────────
                for _sr in _sum_rows:
                    _exp_title = (
                        f"**{_sr['Ticker']}**  ·  {_sr['Spread Type']}  ·  "
                        f"{_sr['Legs']} legs  ·  {_sr['Status']}  ·  "
                        f"P&L: {_sr['Total P&L']}"
                        + (f"  ·  DTE: {_sr['DTE']}" if _sr['DTE'] != "—" else "")
                    )
                    with st.expander(_exp_title, expanded=False):
                        # Summary metrics row
                        _em1, _em2, _em3, _em4, _em5 = st.columns(5)
                        _em1.metric("Delta",          _sr["Delta"])
                        _em2.metric("Theta",          _sr["Theta"])
                        _em3.metric("Unrealized P&L", _sr["Unrealized P&L"])
                        _em4.metric("Realized P&L",   _sr["Realized P&L"])
                        _em5.metric("DTE",            _sr["DTE"])

                        # Legs table — only include columns that exist
                        _leg_rows = _grp_index[_sr["_grp"]]
                        _leg_col_map = {
                            "ticker":       "Ticker",
                            "leg_label":    "Label",
                            "side":         "Side",
                            "quantity":     "Qty",
                            "entry_price":  "Entry",
                            "exit_price":   "Exit",
                            "expiration":   "Expiration",
                            "strike":       "Strike",
                            "option_type":  "Type",
                            "delta":        "Delta",
                            "theta":        "Theta",
                        }
                        _avail = {k: v for k, v in _leg_col_map.items()
                                  if k in _leg_rows.columns}
                        _leg_disp = _leg_rows[list(_avail.keys())].copy()
                        _leg_disp = _leg_disp.rename(columns=_avail)

                        # Apply sign to Qty: sells are negative, buys positive
                        if "Qty" in _leg_disp and "Side" in _leg_disp:
                            def _signed_qty(r):
                                try:
                                    q = int(r["Qty"]) if r["Qty"] is not None and not pd.isna(r["Qty"]) else 0
                                    s = str(r.get("Side") or "").lower()
                                    return f"-{abs(q):,}" if s in ("sell", "short", "s") else f"+{abs(q):,}"
                                except Exception:
                                    return str(r["Qty"])
                            _leg_disp["Qty"] = _leg_disp.apply(_signed_qty, axis=1)

                        if "Entry" in _leg_disp:
                            _leg_disp["Entry"] = _leg_disp["Entry"].apply(fmt_price)
                        if "Exit" in _leg_disp:
                            _leg_disp["Exit"] = _leg_disp["Exit"].apply(
                                lambda v: fmt_price(v) if v is not None and not pd.isna(v) else "—"
                            )
                        if "Expiration" in _leg_disp:
                            _leg_disp["Expiration"] = _leg_disp["Expiration"].apply(
                                lambda v: fmt_date(v, date_fmt) if v is not None and not pd.isna(v) else "—"
                            )
                        if "Strike" in _leg_disp:
                            _leg_disp["Strike"] = _leg_disp["Strike"].apply(fmt_price)
                        if "Delta" in _leg_disp:
                            _leg_disp["Delta"] = _leg_disp["Delta"].apply(
                                lambda v: fmt_num(float(v), 4) if v is not None and not pd.isna(v) else "—"
                            )
                        if "Theta" in _leg_disp:
                            _leg_disp["Theta"] = _leg_disp["Theta"].apply(
                                lambda v: fmt_num(float(v), 4) if v is not None and not pd.isna(v) else "—"
                            )
                        st.dataframe(_leg_disp, width='stretch', hide_index=True)




# ════════════════════════════════════════════════════════════════════════════════
# PAGE — TRADING TOOLS
# ════════════════════════════════════════════════════════════════════════════════

if page == P_PLAN and _sub in (S_CALC, S_ALLOC):
    if _sub == S_CALC:

        # ── Risk / Reward ─────────────────────────────────────────────────────────
        # (The old Position Size Calculator lived beside this; it did the same sum as
        # Position Size — Risk Based below, which also takes the risk as $ or %.)
        with st.container():
            st.subheader("Risk / Reward Calculator")
            rr1, rr2, rr3 = st.columns(3)
            rr_entry  = rr1.number_input("Entry ($)",  min_value=0.0, step=0.01, format="%.4f", value=None)
            rr_stop   = rr2.number_input("Stop ($)",   min_value=0.0, step=0.01, format="%.4f", value=None)
            rr_target = rr3.number_input("Target ($)", min_value=0.0, step=0.01, format="%.4f", value=None)
            if rr_entry and rr_stop and rr_target and rr_entry != rr_stop:
                risk_pts     = abs(rr_entry - rr_stop)
                reward_pts   = abs(rr_target - rr_entry)
                rr_ratio     = reward_pts / risk_pts
                m1, m2, m3   = st.columns(3)
                m1.metric("Risk",      fmt_price(risk_pts),   f"{risk_pts/rr_entry*100:.2f}%")
                m2.metric("Reward",    fmt_price(reward_pts), f"{reward_pts/rr_entry*100:.2f}%")
                m3.metric("R:R Ratio", f"1 : {rr_ratio:.2f}")

        st.markdown("""
<style>
[data-testid="stExpander"] > details > summary ~ div {
    padding: 1rem 1.25rem 1.5rem;
}
</style>
""", unsafe_allow_html=True)

        st.divider()

        # ── Row 1: ATR Calculator | Stop Calculator ───────────────────────────────
        _tc1, _tc2 = st.columns(2, gap="large")

        with _tc1:
            with st.expander("📐  ATR Calculator", expanded=True):
                at1, at2 = st.columns([2, 1])
                atr_ticker = at1.text_input("Ticker", placeholder="e.g. AAPL", key="atr_ticker")
                atr_period = at2.number_input("Period", min_value=1, max_value=100, value=14, step=1,
                                              format="%d", key="atr_period")
                if atr_ticker.strip():
                    try:
                        _atr_sym = atr_ticker.strip().upper()
                        _atr_raw = yf_net.download(_atr_sym,
                                               period=f"{atr_period + 10}d",
                                               auto_adjust=True, progress=False)
                        if isinstance(_atr_raw.columns, pd.MultiIndex):
                            _atr_raw.columns = _atr_raw.columns.get_level_values(0)
                        # A pence-quoted symbol would give an ATR 100x too wide.
                        _atr_div = quote_divisor(_atr_sym)
                        if _atr_div != 1.0 and not _atr_raw.empty:
                            _atr_raw = _atr_raw.copy()
                            for _c in ("Open", "High", "Low", "Close"):
                                if _c in _atr_raw.columns:
                                    _atr_raw[_c] = _atr_raw[_c] / _atr_div
                        if not _atr_raw.empty and len(_atr_raw) >= atr_period:
                            _h  = _atr_raw["High"]
                            _lo = _atr_raw["Low"]
                            _c  = _atr_raw["Close"]
                            _pc = _c.shift(1)
                            _tr = pd.concat([(_h - _lo).abs(), (_h - _pc).abs(), (_lo - _pc).abs()], axis=1).max(axis=1)
                            _atr_val  = float(_tr.rolling(atr_period).mean().dropna().iloc[-1])
                            _last_px  = float(_c.iloc[-1])
                            _atr_pct  = _atr_val / _last_px * 100
                            atr_mult = st.number_input(
                                "ATR Multiplier", min_value=0.1, max_value=20.0,
                                step=0.5, format="%.1f", value=2.0, key="atr_calc_mult",
                                help="Multiply ATR to calculate stop distance or breakout range.",
                            )
                            am1, am2, am3 = st.columns(3)
                            am1.metric("Last Price",            fmt_price(_last_px))
                            am2.metric(f"ATR ({atr_period})",   fmt_price(_atr_val))
                            am3.metric("ATR %",                 f"{_atr_pct:.2f}%")
                            am4, am5, am6 = st.columns(3)
                            _atr_mult_val = _atr_val * atr_mult
                            _long_stop    = _last_px - _atr_mult_val
                            _short_stop   = _last_px + _atr_mult_val
                            am4.metric(f"ATR × {atr_mult:.1f}",   fmt_price(_atr_mult_val),
                                       help="Stop distance in dollars at this multiplier.")
                            am5.metric("Long Stop Price",           fmt_price(_long_stop),
                                       help=f"Entry − ATR × {atr_mult:.1f}")
                            am6.metric("Short Stop Price",          fmt_price(_short_stop),
                                       help=f"Entry + ATR × {atr_mult:.1f}")
                            st.session_state["_tool_atr"]      = _atr_val
                            st.session_state["_tool_last_px"]  = _last_px
                        else:
                            st.warning("Not enough data to compute ATR for that period.")
                    except Exception as _e:
                        st.error(f"Could not fetch data: {_e}")

        with _tc2:
            with st.expander("🛑  Stop Calculator", expanded=True):
                sc_mode  = st.radio("Mode", ["% Stop", "ATR Stop"], horizontal=True, key="sc_mode")
                sc_side  = st.radio("Side", ["Long", "Short"],      horizontal=True, key="sc_side")
                sc_entry = st.number_input("Entry Price ($)", min_value=0.0, step=0.01,
                                           format="%.4f", value=None, key="sc_entry")
                if sc_mode == "% Stop":
                    sc_pct = st.number_input("Stop %", min_value=0.0, max_value=100.0,
                                             step=0.1, format="%.2f", value=2.0, key="sc_pct")
                    if sc_entry and sc_pct:
                        _dir = -1 if sc_side == "Long" else 1
                        _stop_px = sc_entry * (1 + _dir * sc_pct / 100)
                        _dist_d  = abs(sc_entry - _stop_px)
                        sm1, sm2, sm3 = st.columns(3)
                        sm1.metric("Stop Price",   fmt_price(_stop_px))
                        sm2.metric("Distance $",  fmt_price(_dist_d))
                        sm3.metric("Distance %",  f"{sc_pct:.2f}%")
                        st.session_state["_tool_stop_px"] = _stop_px
                else:
                    _saved_atr = st.session_state.get("_tool_atr")
                    sc_atr = st.number_input("ATR ($)", min_value=0.0, step=0.01, format="%.2f",
                                             value=float(_saved_atr) if _saved_atr else None,
                                             help="Auto-filled from ATR Calculator",
                                             key="sc_atr")
                    sc_mult = st.number_input("ATR Multiplier", min_value=0.1, step=0.1,
                                              format="%.1f", value=1.5, key="sc_mult")
                    if sc_entry and sc_atr and sc_mult:
                        _dir = -1 if sc_side == "Long" else 1
                        _stop_px = sc_entry + _dir * sc_atr * sc_mult
                        _dist_d  = abs(sc_entry - _stop_px)
                        _dist_pct = _dist_d / sc_entry * 100
                        sm1, sm2, sm3 = st.columns(3)
                        sm1.metric("Stop Price",  fmt_price(_stop_px))
                        sm2.metric("Distance $",  fmt_price(_dist_d))
                        sm3.metric("Distance %",  f"{_dist_pct:.2f}%")
                        st.session_state["_tool_stop_px"] = _stop_px

        st.markdown("<div style='margin-top: 1.5rem;'></div>", unsafe_allow_html=True)

        # ── Row 2: Share Count (Max Loss) | Share Count (Allocation) ─────────────
        _tc3, _tc4 = st.columns(2, gap="large")

        with _tc3:
            with st.expander("📊  Position Size — Risk Based", expanded=True):
                ml_acct  = st.number_input("Account Size ($)", min_value=0.0, step=1000.0,
                                           format="%.2f", value=None, key="ml_acct")
                ml_mode  = st.radio("Max Loss as", ["$ Amount", "% of Account"],
                                     horizontal=True, key="ml_mode")
                if ml_mode == "$ Amount":
                    ml_loss = st.number_input("Max Loss ($)", min_value=0.0, step=100.0,
                                              format="%.2f", value=None, key="ml_loss_d")
                else:
                    ml_pct  = st.number_input("Max Loss (%)", min_value=0.0, max_value=100.0,
                                              step=0.1, format="%.2f", value=1.0, key="ml_loss_p")
                    ml_loss = (ml_acct * ml_pct / 100) if ml_acct and ml_pct else None
                ml_entry = st.number_input("Entry Price ($)", min_value=0.0, step=0.01,
                                           format="%.4f", value=None, key="ml_entry")
                _saved_stop = st.session_state.get("_tool_stop_px")
                ml_stop  = st.number_input("Stop Price ($)", min_value=0.0, step=0.01,
                                           format="%.4f",
                                           value=float(_saved_stop) if _saved_stop else None,
                                           help="Auto-filled from Stop Calculator",
                                           key="ml_stop")
                if ml_loss and ml_entry and ml_stop and abs(ml_entry - ml_stop) > 0:
                    _risk_ps = abs(ml_entry - ml_stop)
                    _shares  = ml_loss / _risk_ps
                    _pos_val = _shares * ml_entry
                    _acct_pct = _pos_val / ml_acct * 100 if ml_acct else None
                    mm1, mm2 = st.columns(2)
                    mm1.metric("Shares",         fmt_qty(_shares))
                    mm2.metric("Dollar Risk",    fmt_price(ml_loss))
                    mm3, mm4 = st.columns(2)
                    mm3.metric("Position Value", fmt_price(_pos_val))
                    mm4.metric("% of Account",   fmt_pct(_acct_pct) if _acct_pct else "—")

        with _tc4:
            with st.expander("💰  Share Count — Allocation Based", expanded=True):
                ab_acct = st.number_input("Account Size ($)", min_value=0.0, step=1000.0,
                                          format="%.2f", value=None, key="ab_acct")
                ab_mode = st.radio("Allocation as", ["$ Amount", "% of Portfolio"],
                                    horizontal=True, key="ab_mode")
                if ab_mode == "$ Amount":
                    ab_alloc = st.number_input("Allocation ($)", min_value=0.0, step=1000.0,
                                               format="%.2f", value=None, key="ab_alloc_d")
                else:
                    ab_pct   = st.number_input("Allocation (%)", min_value=0.0, max_value=100.0,
                                               step=0.5, format="%.2f", value=5.0, key="ab_alloc_p")
                    ab_alloc = (ab_acct * ab_pct / 100) if ab_acct and ab_pct else None
                ab_entry = st.number_input("Entry Price ($)", min_value=0.0, step=0.01,
                                           format="%.4f", value=None, key="ab_entry")
                ab_stop  = st.number_input("Stop Price (optional, $)", min_value=0.0, step=0.01,
                                           format="%.4f", value=None, key="ab_stop")
                if ab_alloc and ab_entry and ab_entry > 0:
                    _shares  = ab_alloc / ab_entry
                    am1, am2 = st.columns(2)
                    am1.metric("Shares",         fmt_qty(_shares))
                    am2.metric("Position Value", fmt_price(ab_alloc))
                    if ab_stop and abs(ab_entry - ab_stop) > 0:
                        _risk_d   = _shares * abs(ab_entry - ab_stop)
                        _risk_pct = _risk_d / ab_acct * 100 if ab_acct else None
                        am3, am4  = st.columns(2)
                        am3.metric("Dollar Risk",  fmt_price(_risk_d))
                        am4.metric("Risk % Acct", fmt_pct(_risk_pct) if _risk_pct else "—")


    if _sub == S_ALLOC:
        # ── Portfolio Allocation Plan ─────────────────────────────────────────────
        st.subheader("🗂️  Portfolio Allocation Plan")
        st.markdown(
            "> **Important:** The *Total Loss Limit* is not your trading capital and not your "
            "net worth. It is the most you are prepared to **lose** from active trading. Your "
            "account will usually hold more than this, because positions need capital to open. "
            "The rest of your wealth (super, property, long-term index funds, emergency reserves) "
            "stays separate and is never touched, whatever happens in trading."
        )
        st.caption(
            "This framework answers one question: *if active trading doesn't work out for me, "
            "how do I make sure I don't blow up my financial life in the process?*  "
            "It splits your Total Loss Limit into equal **Resets**. Each Reset is a limit on how "
            "much you can lose, not a separate pot of money: your whole account stays available "
            "for taking positions, and a Reset only limits how much of it you can lose before you "
            "stop. Play one Reset at a time. If your account falls by a full Reset from where that "
            "Reset started, stop, reflect, and decide whether to start the next one. Within each "
            "Reset, keep the risk on each trade small enough to complete a statistically "
            "meaningful number of trades, so your results show your real edge rather than luck."
        )

        st.markdown("---")
        # Streamlit drops widget state whenever this section isn't drawn (another
        # page or section), so the inputs are re-seeded each time they're missing:
        # from the unsaved edits kept in _pa_draft, else from the saved plan.
        _PA_KEYS = ("pa_total_loss", "pa_resets", "pa_conf_trades")
        if "pa_total_loss" not in st.session_state:
            _pa_draft = st.session_state.get("_pa_draft")
            if _pa_draft:
                for _k in _PA_KEYS:
                    if _k in _pa_draft:
                        st.session_state[_k] = _pa_draft[_k]
            else:
                try:
                    _pa_saved_tl = float(settings.get("alloc_total_loss", 0) or 0)
                    if _pa_saved_tl > 0:
                        st.session_state["pa_total_loss"]  = _pa_saved_tl
                        st.session_state["pa_resets"]      = int(float(settings.get("alloc_resets", 5) or 5))
                        st.session_state["pa_conf_trades"] = int(float(settings.get("alloc_conf_trades", 20) or 20))
                except (TypeError, ValueError):
                    pass
        # Pass value= only when session state doesn't already hold one, or
        # Streamlit warns about a widget set from both sides.
        def _pa_default(key, val):
            return {} if key in st.session_state else {"value": val}

        _pa1, _pa2, _pa3 = st.columns(3)

        _pa_total_loss = _pa1.number_input(
            "Total Loss Limit ($)",
            min_value=0.0, step=1000.0, format="%.2f",
            **_pa_default("pa_total_loss", None),
            key="pa_total_loss",
            help=(
                "The absolute maximum you are prepared to lose from your **active trading allocation** "
            "before stepping away from active trading permanently. "
            "Reaching this number means the experiment is over — not the end of your financial life, "
            "just the end of active trading. Set it at a level you can genuinely live with losing."
            ),
        )
        _pa_resets = _pa2.number_input(
            "Total Resets",
            min_value=1, max_value=100, step=1,
            **_pa_default("pa_resets", 5),
            key="pa_resets",
            help=(
                "How many discrete attempts (Resets) you divide your Total Loss Limit into. "
            "Think of each Reset as one 'season' of trading with its own budget. "
            "Losing a full Reset is your signal to pause, review, and decide consciously "
            "whether to start the next one — not to chase losses. "
            "More Resets = smaller per-Reset budget = more conservative each attempt. "
            "3–10 Resets is a sensible range for most traders."
            ),
        )
        _pa_conf_trades = _pa3.number_input(
            "Trades for Statistical Confidence",
            min_value=5, max_value=1000, step=5,
            **_pa_default("pa_conf_trades", 20),
            key="pa_conf_trades",
            help=(
                "How many trades you need before your win rate and average P&L reflect genuine skill "
            "rather than short-run luck. "
            "**20 trades** is the practical minimum — results below this are essentially noise. "
            "**50–100 trades** gives high confidence. "
            "The app uses this number to calculate the maximum you should risk per trade, "
            "guaranteeing you can always complete a full confidence sample within one Reset."
            ),
        )

        st.session_state["_pa_draft"] = {
            "pa_total_loss": _pa_total_loss, "pa_resets": _pa_resets,
            "pa_conf_trades": _pa_conf_trades}

        _pas1, _pas2 = st.columns(2)
        if _pas1.button("💾  Save Allocation Plan", width="stretch", type="primary",
                        disabled=not (_pa_total_loss and _pa_total_loss > 0),
                        help="Saves these numbers so they load next time, and checks each "
                             "new trade's planned risk against Max Risk per Trade."):
            set_setting("alloc_total_loss",  str(float(_pa_total_loss)))
            set_setting("alloc_resets",      str(int(_pa_resets)))
            set_setting("alloc_conf_trades", str(int(_pa_conf_trades)))
            st.toast("Allocation plan saved.", icon="💾")
            st.rerun()
        _pa_saved_max = _alloc_max_risk_per_trade()
        if _pa_saved_max:
            if _pas2.button("🗑️  Clear Saved Plan", width="stretch",
                            help="Forget the saved plan and stop checking new trades against it."):
                set_setting("alloc_total_loss", "0")
                for _k in (*_PA_KEYS, "_pa_draft"):
                    st.session_state.pop(_k, None)
                st.toast("Saved allocation plan cleared.", icon="🗑️")
                st.rerun()
            st.caption(f"Saved plan: new trades are checked against a max risk of "
                       f"**{fmt_price(_pa_saved_max)}** per trade.")
        else:
            st.caption("No plan saved yet. Save one to check each new trade's planned risk against it.")

        if _pa_total_loss and _pa_total_loss > 0 and _pa_resets and _pa_conf_trades:
            _per_reset     = _pa_total_loss / _pa_resets
            _per_trade_max = _per_reset / _pa_conf_trades

            st.markdown("---")
            _pr1, _pr2, _pr3, _pr4 = st.columns(4)

            _pr1.metric(
                "Per Reset Loss Limit",
                fmt_price(_per_reset),
                help=(
                    f"Total Loss Limit ÷ {_pa_resets} Resets. "
                "This is how far your account may fall during one Reset. "
                "Write down your account value when a Reset begins. If it drops by this amount, "
                "stop opening new trades and take at least 2–4 weeks to review "
                "before deciding whether to start the next Reset."
                ),
            )
            _pr2.metric(
                "Max Risk per Trade",
                fmt_price(_per_trade_max),
                help=(
                    f"Per Reset Loss Limit ÷ {_pa_conf_trades} trades. "
                "This is the most you should lose on any single trade within a Reset. "
                "Staying at or below this number guarantees you can always complete "
                f"at least {_pa_conf_trades} trades before exhausting the Reset budget — "
                "enough for your results to be statistically meaningful."
                ),
            )
            _pr3.metric(
                "Reset Budget as % of Total",
                f"{100 / _pa_resets:.1f}%",
                help="Each Reset is this share of your Total Loss Limit.",
            )
            _pr4.metric(
                "Max Risk per Trade as % of Reset",
                f"{1 / _pa_conf_trades * 100:.2f}%",
                help=(
                    f"Risk per trade as a percentage of the Reset budget. "
                "Keeping each trade small relative to the Reset is what guarantees "
                "you survive long enough to accumulate a meaningful track record."
                ),
            )

            st.markdown("---")
            st.markdown("##### How this works — plain English")
            st.markdown(
                f"""
| Step | What to do |
|---|---|
| **Before you start** | Fund your account with the capital your strategy needs to take positions. Write down the account value: that is the starting point for Reset 1 of {_pa_resets}. Reset 1 is over if the account falls **{fmt_price(_per_reset)}** below that value. |
| **Each trade** | Risk no more than **{fmt_price(_per_trade_max)}** on a single position — this is your stop-loss dollar amount, not your position size. |
| **After {_pa_conf_trades} trades** | Review your results. A positive expected value after {_pa_conf_trades}+ trades is genuine signal. Adjust your strategy if needed, then continue. |
| **If you lose the full Reset ({fmt_price(_per_reset)})** | Stop opening new trades. Take at least 2–4 weeks to review every trade, find what went wrong, and decide deliberately whether to start Reset {2 if _pa_resets > 1 else 1}. If you go on, the account value at that point becomes the next Reset's starting point. No new money is needed: only your loss budget moves on to the next Reset. If you do add or withdraw capital, adjust the starting point by the same amount, so the limit keeps measuring losses and not deposits. |
| **If you exhaust all {_pa_resets} Resets** | Your trading losses have reached your Total Loss Limit of **{fmt_price(_pa_total_loss)}**. That was the agreed price of finding out whether active trading works for you, and your broader financial position is intact. Step away from active trading for good; passive index investing is always available. |
""".replace("$", "\\$")
            )

            st.info(
                f"💡  **Quick check:** your max risk per trade of {fmt_price(_per_trade_max)} means "
            f"you need a position where the distance to your stop × shares = {fmt_price(_per_trade_max)}. "
            f"Use **Position Size — Risk Based** and the **Stop Calculator** on the "
            f"**🧮 Calculators** tab to find the right share count.",
                icon="💡",
            )

if _sub == S_IMPORT:
    # ── CSV Import ────────────────────────────────────────────────────────────

    st.markdown("#### Trades from CSV")
    with st.container():
        # Two importers side by side while the smart one earns its keep: the
        # fixed-header path is unchanged and still the one to fall back to.
        _smart_tab, _tos_tab, _fixed_tab = st.tabs(
            ["✨  Any CSV  ·  Beta", "🟩  thinkorswim", "📋  Trade Log headers"])

        with _tos_tab:
            if _tos is None:
                st.info("thinkorswim import is unavailable in this build — use the "
                        "**Any CSV** tab.")
            else:
                _tos_import_ui()

        with _smart_tab:
            if _csvs is None:
                st.info("Smart import is unavailable in this build — use the "
                        "**Trade Log headers** tab.")
            else:
                _smart_csv_import(dayfirst=(date_fmt == "euro"))

        with _fixed_tab:
            st.markdown(
                "Expected headers: `Entry Date`, `Ticker`, `Q`, `Entry Price`, `Tags`, "
                "`Initial Stop Loss`, `Current Stop`, `Exit Date`, `Exit Price`  \n"
                "Optional: `Side`, `Currency` (prices in that currency — converted at the "
                "trade's dates, or use `FX Rate Entry` / `FX Rate Exit`), `Exchange`, "
                "`Commission`, `Notes`, `Account`, and for options `Instrument Type`, "
                "`Expiration`, `Strike`, `Option Type`, `Multiplier`  \n"
                "**To edit trades in a spreadsheet:** download your trades below, change them, "
                "and upload the file here. Rows with an `ID` update that trade; only columns "
                "in the file are changed, and an empty Exit, Stop or Notes cell clears it. "
                "Rows with no `ID` are added as new trades. Deleting a row from the file "
                "doesn't delete the trade."
            )
            _tpl_c, _exp_c = st.columns(2)
            _exp_c.download_button(
                "⬇  Download all my trades",
                data=export_trades_csv(),
                file_name="trade_log_export.csv",
                mime="text/csv",
                key="csv_export_all_dl",
                width="stretch",
                help="Every trade in the log, in this import layout with each trade's ID.",
            )
            # Built here rather than shipped as a file: the installers never
            # carried tradeImport.csv, so the template has to live in the app.
            _tpl_c.download_button(
                "⬇  Download CSV template",
                data=(
                    "Entry Date,Ticker,Q,Entry Price,Tags,Initial Stop Loss,Current Stop,"
                    "Exit Date,Exit Price,Side,Currency,Exchange,Commission,Notes,Account\n"
                    "2025-06-25,AAPL,10,250.00,Breakout,225.00,240.00,2025-07-02,262.50,"
                    "long,USD,,1.00,Example closed trade — delete this row,\n"
                    "2025-07-10,MSFT,5,410.10,\"Breakout, Earnings\",395.00,395.00,,,"
                    "long,USD,,1.00,Example open trade — delete this row,\n"
                ).encode("utf-8-sig"),
                file_name="trade_log_import_template.csv",
                mime="text/csv",
                key="csv_template_dl",
                width="stretch",
            )
            # The result is kept across the rerun that refreshes the trade
            # table; shown inline it would vanish the moment it appeared.
            _csv_res = st.session_state.pop("_csv_import_result", None)
            if _csv_res:
                n_ok, n_upd, errs = _csv_res
                if n_ok or n_upd:
                    st.success(" · ".join(filter(None, [
                        f"Added {n_ok} trade(s)" if n_ok else "",
                        f"updated {n_upd} trade(s)" if n_upd else ""])).capitalize() + ".")
                if errs:
                    _real = [e for e in errs if not e.startswith("ℹ️")]
                    (st.warning if _real else st.info)(
                        "Some rows had issues:" if _real else "Nothing else to do:")
                    for e in errs:
                        st.caption(e)
            csv_file = st.file_uploader("Upload CSV", type=["csv"], key="csv_upload")
            if csv_file:
                try:
                    csv_df = read_trades_csv(csv_file)
                    st.dataframe(csv_df.head(5), width='stretch', hide_index=True)
                    _n_ids = (int(pd.to_numeric(csv_df["ID"], errors="coerce").notna().sum())
                              if "ID" in csv_df.columns else 0)
                    st.caption(f"{len(csv_df)} rows detected"
                               + (f" · {_n_ids} with an ID (these update existing trades)"
                                  if _n_ids else ""))
                    if st.button("Import Trades", type="primary"):
                        n_ok, n_upd, errs = import_trades_from_csv(
                            csv_df, dayfirst=(date_fmt == "euro"))
                        st.session_state["_csv_import_result"] = (n_ok, n_upd, errs)
                        st.rerun()
                except Exception as e:
                    st.error(f"Could not read CSV: {e}")

# ════════════════════════════════════════════════════════════════════════════════
# PAGE — EQUITY CURVE
# ════════════════════════════════════════════════════════════════════════════════

if _sub in (S_EQUITY, S_IMPORT, S_BALANCES):
    import xml.etree.ElementTree as _ET
    import io as _io

    _eq_entries = _cached_load_equity_entries(st.session_state["_v_equity"])

    # One block, three homes: the chart is a Performance section, while typing
    # in balances and importing them are Data sections.

    # ── Chart (Performance → Equity Curve) ────────────────────────────────────
    if _sub == S_EQUITY:
        if not _eq_entries:
            st.info("No equity entries yet. Add them on **🔗 Data → 💰 Balances**, or import "
                    "them on **🔗 Data → 📥 File Import**.")
        else:
            _ec_df = pd.DataFrame(_eq_entries)
            _ec_df["date"] = pd.to_datetime(_ec_df["date"])
            _ec_df = _ec_df.sort_values("date").reset_index(drop=True)
            _ec_df["contributions"] = _ec_df["contributions"].fillna(0.0)
            _ec_df["withdrawals"]   = _ec_df["withdrawals"].fillna(0.0)

            # Cumulative TWR: chain daily sub-period returns, stripping out cash flows
            _period_ret = equity_period_returns(
                _ec_df["balance"], _ec_df["contributions"], _ec_df["withdrawals"])
            _ec_df["twr_pct"] = (pd.Series(_period_ret + 1).cumprod() - 1) * 100

            # ── Controls row 1: benchmarks + view ────────────────────────────
            _ctrl_l, _ctrl_r, _ctrl_s = st.columns([2, 1, 1])
            with _ctrl_l:
                bench_options       = ["SPY", "QQQ", "IWM", "LQD", "JNK", "^VIX"]
                selected_benchmarks = st.multiselect(
                    "Benchmarks", bench_options, default=[],
                    format_func=lambda _t: "VIX" if _t == "^VIX" else _t,
                    help="Normalised to the same start for comparison · VIX is shown on the right axis",
                )
            with _ctrl_r:
                _ec_view = st.radio(
                    "View", ["% Return (TWR)", "Balance ($)"],
                    horizontal=True, key="ec_view_mode",
                )
            with _ctrl_s:
                _ec_smooth = st.slider(
                    "Line smoothing", 0, 100, 0, 5, key="ec_smooth",
                    help="Visually smooths the equity line — it does not average the data",
                )

            # ── Controls row 2: date range ────────────────────────────────────
            _dr_min = _ec_df["date"].min().date()
            _dr_max = _ec_df["date"].max().date()

            # Seed the range in session state (no value= on the widgets below, so
            # setting it here is warning-free) and clamp to the current data bounds.
            st.session_state.setdefault("ec_dr_from", _dr_min)
            st.session_state.setdefault("ec_dr_to",   _dr_max)
            st.session_state["ec_dr_from"] = min(max(st.session_state["ec_dr_from"], _dr_min), _dr_max)
            st.session_state["ec_dr_to"]   = min(max(st.session_state["ec_dr_to"],   _dr_min), _dr_max)

            # Quick presets. Anchored to the latest data date (not today) so they
            # still land on real entries even when the equity history lags. Each
            # sets the From/To pickers and reruns; returns then re-base to From.
            def _ec_set_range(_from, _to=_dr_max):
                _from = _from.date() if hasattr(_from, "date") else _from
                st.session_state["ec_dr_from"] = max(_from, _dr_min)
                st.session_state["ec_dr_to"]   = _to
                st.rerun()

            _qp1, _qp2, _qp3, _qp4, _qp5, _qp6 = st.columns(6)
            if _qp1.button("7D",  key="ec_qp_7d",  width='stretch', help="Last 7 days"):
                _ec_set_range(_dr_max - pd.Timedelta(days=7))
            if _qp2.button("30D", key="ec_qp_30d", width='stretch', help="Last 30 days"):
                _ec_set_range(_dr_max - pd.Timedelta(days=30))
            if _qp3.button("MTD", key="ec_qp_mtd", width='stretch', help="Month to date"):
                _ec_set_range(_dr_max.replace(day=1))
            if _qp4.button("QTD", key="ec_qp_qtd", width='stretch', help="Quarter to date"):
                _q_month = ((_dr_max.month - 1) // 3) * 3 + 1
                _ec_set_range(_dr_max.replace(month=_q_month, day=1))
            if _qp5.button("YTD", key="ec_qp_ytd", width='stretch', help="Year to date"):
                _ec_set_range(_dr_max.replace(month=1, day=1))
            if _qp6.button("All", key="ec_qp_all", width='stretch', help="All time"):
                _ec_set_range(_dr_min)

            _dr_l, _dr_r = st.columns(2)
            _ec_date_from = _dr_l.date_input(
                "From", min_value=_dr_min, max_value=_dr_max, key="ec_dr_from"
            )
            _ec_date_to = _dr_r.date_input(
                "To", min_value=_dr_min, max_value=_dr_max, key="ec_dr_to"
            )

            # Filter to selected range, then re-base returns to the window start.
            _ec_plot_df = _ec_df[
                (_ec_df["date"] >= pd.Timestamp(_ec_date_from)) &
                (_ec_df["date"] <= pd.Timestamp(_ec_date_to))
            ].copy().reset_index(drop=True)

            if _ec_plot_df.empty:
                st.warning("No entries in the selected date range.")
            else:
                # Re-base TWR so the first in-range day reads 0% — returns chain
                # from the selected start, not from inception. This also re-bases
                # every return stat below (total/CAGR/drawdown) to the window.
                _wb_ret = equity_period_returns(
                    _ec_plot_df["balance"], _ec_plot_df["contributions"], _ec_plot_df["withdrawals"])
                _ec_plot_df["twr_pct"] = (pd.Series(_wb_ret + 1).cumprod() - 1) * 100

                _show_twr = (_ec_view == "% Return (TWR)")
                _ec_start_str = str(_ec_plot_df["date"].iloc[0].date())
                _ec_start_bal = float(_ec_plot_df["balance"].iloc[0])

                if selected_benchmarks:
                    fetch_benchmark_data(selected_benchmarks, _ec_start_str)

                _ma_days = 20
                if _show_twr:
                    _plot_series = _ec_plot_df["twr_pct"]
                else:
                    _plot_series = _ec_plot_df["balance"]
                _eq_indexed = pd.Series(_plot_series.values, index=_ec_plot_df["date"])
                _ma20_vals  = _eq_indexed.rolling(f"{_ma_days}D", min_periods=1).mean()
                _ec_plot_df["MA20"] = _ma20_vals.values

                fig = go.Figure()
                if _ec_smooth > 0 and len(_ec_plot_df) >= 3:
                    # Force ns resolution both ways — pandas 2.x may store the date
                    # column as datetime64[us], and a unit mismatch on the round-trip
                    # would map the smoothed dates back to 1970.
                    _date_ns = _ec_plot_df["date"].astype("datetime64[ns]").astype("int64")
                    _sx, _sy = smooth_line_xy(
                        _date_ns.to_numpy(),
                        np.asarray(_plot_series, dtype=float),
                        _ec_smooth / 100.0,
                    )
                    _port_x   = pd.to_datetime(_sx.astype("int64"))  # _sx is in ns
                    _port_y   = _sy
                    _port_mode = "lines"
                else:
                    _port_x, _port_y, _port_mode = _ec_plot_df["date"], _plot_series, "lines+markers"
                fig.add_scatter(
                    x=_port_x, y=_port_y,
                    mode=_port_mode, name="Portfolio",
                    line=dict(color="#2ecc71", width=2, shape="spline", smoothing=1.2),
                    marker=dict(size=5),
                )
                fig.add_scatter(
                    x=_ec_plot_df["date"], y=_ec_plot_df["MA20"],
                    mode="lines", name="20-Day MA",
                    line=dict(color="#f39c12", width=1.5, dash="dot", shape="spline"),
                )
                if len(_ec_plot_df) >= 2:
                    fig.add_annotation(
                        x=_ec_plot_df["date"].iloc[-1], y=_ec_plot_df["MA20"].iloc[-1],
                        text="MA20", showarrow=False, xanchor="left", yanchor="middle",
                        font=dict(color="#f39c12", size=11), xshift=6,
                    )

                _vix_drawn = False
                for bench in selected_benchmarks:
                    if bench == "^VIX":
                        # VIX is a volatility index, not a price benchmark — plot its
                        # raw level on the right axis instead of rebasing onto equity.
                        vs = load_benchmark_series("^VIX", _ec_start_str, _ec_start_bal,
                                                   normalize=False)
                        if not vs.empty:
                            fig.add_scatter(
                                x=vs.index, y=vs.values, mode="lines", name="VIX",
                                line=dict(color="#9b59b6", width=1.4, dash="dot",
                                          shape="spline", smoothing=0.8),
                                yaxis="y2",
                                hovertemplate="VIX %{y:.2f}<extra></extra>",
                            )
                            _vix_drawn = True
                        continue
                    bs = load_benchmark_series(bench, _ec_start_str, _ec_start_bal)
                    if not bs.empty:
                        if _show_twr:
                            bs = (bs / bs.iloc[0] - 1) * 100
                        fig.add_scatter(
                            x=bs.index, y=bs.values, mode="lines", name=bench,
                            line=dict(shape="spline", smoothing=0.8),
                        )

                if _show_twr:
                    _ytitle   = "Return (%)"
                    _yprefix  = ""
                    _ysuffix  = "%"
                    _yformat  = ".2f"
                    _ec_title = "Equity Curve — Time-Weighted Return"
                else:
                    _ytitle   = "Portfolio Value ($)"
                    _yprefix  = "$"
                    _ysuffix  = ""
                    _yformat  = ",.0f"
                    _ec_title = "Equity Curve"

                fig.update_layout(
                    title=_ec_title, xaxis_title="Date",
                    yaxis_title=_ytitle, hovermode="x unified",
                    yaxis_tickprefix=_yprefix, yaxis_ticksuffix=_ysuffix,
                    yaxis_tickformat=_yformat,
                    paper_bgcolor=_CHT_BG, plot_bgcolor=_CHT_BG,
                    font=dict(color=_CHT_FONT),
                    xaxis=dict(gridcolor=_CHT_GRID),
                    yaxis=dict(gridcolor=_CHT_GRID),
                )
                if _vix_drawn:
                    fig.update_layout(
                        yaxis2=dict(
                            title="VIX", overlaying="y", side="right",
                            showgrid=False, rangemode="tozero",
                        )
                    )
                st.plotly_chart(fig, width='stretch', theme=None)

                # ── Core scalars ──────────────────────────────────────────────
                _first_bal    = float(_ec_plot_df["balance"].iloc[0])
                _last_bal     = float(_ec_plot_df["balance"].iloc[-1])
                _net_contribs = float(_ec_plot_df["contributions"].sum() - _ec_plot_df["withdrawals"].sum())
                _twr_total    = float(_ec_plot_df["twr_pct"].iloc[-1])
                # Drawdown is a fall from the peak *relative to that peak*, so it
                # has to be measured on the growth index rather than by
                # subtracting cumulative percentages. Going from +120% to -16%
                # is a 62% drawdown, not the 136 percentage points that
                # subtraction gives — which could print an impossible >100%
                # figure and fed a Calmar ratio to match.
                _twr_index    = 1 + _ec_plot_df["twr_pct"] / 100.0
                _dd_series    = _twr_index / _twr_index.cummax() - 1.0
                _max_dd       = float(-_dd_series.min() * 100.0)

                # ── Daily sub-period returns for the filtered range ────────────
                _ec_plot_pret  = _wb_ret
                _daily_ret_ser = pd.Series(
                    _ec_plot_pret[1:], index=_ec_plot_df["date"].iloc[1:]
                )  # drop first (0% baseline)

                # ── Annualised return (CAGR) ──────────────────────────────────
                _n_days = max(1, (_ec_plot_df["date"].iloc[-1] - _ec_plot_df["date"].iloc[0]).days)
                # An account that went to zero at some point has a TWR of -100% or
                # worse, so the growth factor is non-positive — and a fractional
                # power of a negative number is complex in Python, which then
                # poisons Calmar and the metric formatting. Nothing is left to
                # compound in that case, so call it what it is: a total loss.
                _growth = 1 + _twr_total / 100
                _cagr   = ((_growth ** (365.25 / _n_days) - 1) * 100
                           if _growth > 0 else -100.0)

                # ── Annualised std dev ─────────────────────────────────────────
                _std_ann = (float(_daily_ret_ser.std(ddof=1)) * np.sqrt(252) * 100
                            if len(_daily_ret_ser) > 1 else float("nan"))

                # ── Risk-Free Rate (slider with auto-fetched default) ──────────
                _rfr_fetched = fetch_risk_free_rate()   # decimal, cached 1h
                st.markdown("---")
                _rfr_col, _rfr_info = st.columns([3, 1])
                with _rfr_col:
                    _rfr_pct = st.slider(
                        "Risk-Free Rate (% annual)",
                        min_value=0.0, max_value=10.0,
                        value=round(_rfr_fetched * 100, 2),
                        step=0.25,
                        key="ec_rfr_slider",
                        help="Used for Sharpe & Sortino. Auto-loaded from the 3-month T-bill (^IRX). Drag to override.",
                    )
                _rfr_info.metric("3-Mo T-Bill", f"{_rfr_fetched*100:.2f}%",
                                 help="Live rate from ^IRX (yfinance). Refreshes hourly.")
                _rfr = _rfr_pct / 100.0   # as decimal
                _daily_rfr = _rfr / 252.0

                # ── Sharpe ────────────────────────────────────────────────────
                _excess_daily  = _daily_ret_ser - _daily_rfr
                _sharpe = (
                    float(_excess_daily.mean() / _excess_daily.std(ddof=1) * np.sqrt(252))
                    if len(_excess_daily) > 1 and _excess_daily.std(ddof=1) > 0
                    else float("nan")
                )

                # ── Sortino ───────────────────────────────────────────────────
                # Downside deviation uses only days below RFR; annualise the ratio
                _downside = _daily_ret_ser[_daily_ret_ser < _daily_rfr] - _daily_rfr
                _sortino = (
                    float((_daily_ret_ser.mean() - _daily_rfr) * np.sqrt(252)
                          / np.sqrt((_downside**2).mean()))
                    if len(_downside) > 1 and (_downside**2).mean() > 0
                    else float("nan")
                )

                # ── Calmar ────────────────────────────────────────────────────
                _calmar = (
                    float((_cagr / 100) / (_max_dd / 100))
                    if _max_dd > 0 else float("nan")
                )

                # ── Best / Worst day and week ──────────────────────────────────
                _best_day  = float(_daily_ret_ser.max() * 100) if not _daily_ret_ser.empty else float("nan")
                _worst_day = float(_daily_ret_ser.min() * 100) if not _daily_ret_ser.empty else float("nan")
                _weekly_rets = ((1 + _daily_ret_ser).resample("W").prod() - 1) * 100
                _best_week  = float(_weekly_rets.max()) if not _weekly_rets.empty else float("nan")
                _worst_week = float(_weekly_rets.min()) if not _weekly_rets.empty else float("nan")

                def _fmt_stat(v, suffix="%", prec=2):
                    return f"{v:+.{prec}f}{suffix}" if not np.isnan(v) else "N/A"
                def _fmt_ratio(v, prec=2):
                    return f"{v:.{prec}f}" if not np.isnan(v) else "N/A"

                # ── Row 1: balance / TWR overview ─────────────────────────────
                _sm1, _sm2, _sm3, _sm4 = st.columns(4)
                _sm1.metric("Current Balance", f"${_last_bal:,.2f}")
                _sm2.metric("TWR (period)", f"{_twr_total:+.2f}%")
                _sm3.metric("Net Contributions", f"${_net_contribs:,.2f}")
                _sm4.metric("Max Drawdown", f"{_max_dd:.2f}%")

                # ── Row 2: return quality ──────────────────────────────────────
                _ra1, _ra2, _ra3, _ra4, _ra5 = st.columns(5)
                _ra1.metric("Annualized Return",  _fmt_stat(_cagr),
                            help="CAGR over the selected date range (TWR compounded to 1 year).")
                _ra2.metric("Std Dev (ann.)", _fmt_stat(_std_ann),
                            help="Annualised standard deviation of daily sub-period returns (×√252).")
                _ra3.metric("Sharpe Ratio", _fmt_ratio(_sharpe),
                            help="(Ann. excess return above RFR) ÷ ann. σ. >1 = good, >2 = excellent.")
                _ra4.metric("Sortino Ratio", _fmt_ratio(_sortino),
                            help="Like Sharpe but σ is computed only on days below the RFR — rewards upside volatility.")
                _ra5.metric("Calmar Ratio", _fmt_ratio(_calmar),
                            help="Annualized return ÷ max drawdown. >1 = return more than compensates the worst drawdown.")

                # ── Row 3: extremes ───────────────────────────────────────────
                _ex1, _ex2, _ex3, _ex4 = st.columns(4)
                _ex1.metric("Best Day",   _fmt_stat(_best_day))
                _ex2.metric("Worst Day",  _fmt_stat(_worst_day))
                _ex3.metric("Best Week",  _fmt_stat(_best_week))
                _ex4.metric("Worst Week", _fmt_stat(_worst_week))

                # ── Histogram of daily returns ─────────────────────────────────
                st.markdown("---")
                st.markdown("#### Return Distribution")
                if len(_daily_ret_ser) >= 3:
                    _hist_data = (_daily_ret_ser * 100).dropna()
                    _hist_mean = float(_hist_data.mean())
                    _hist_fig  = go.Figure()
                    _hist_fig.add_trace(go.Histogram(
                        x=_hist_data,
                        nbinsx=min(40, max(10, len(_hist_data) // 3)),
                        name="Daily Returns",
                        marker_color="#4e8ef7",
                        opacity=0.8,
                    ))
                    _hist_fig.add_vline(x=0, line_width=2, line_dash="dash",
                                        line_color="#e74c3c",
                                        annotation_text="0%", annotation_position="top right",
                                        annotation_font_color="#e74c3c")
                    _hist_fig.add_vline(x=_hist_mean, line_width=1.5, line_dash="dot",
                                        line_color="#f39c12",
                                        annotation_text=f"mean {_hist_mean:+.2f}%",
                                        annotation_position="top left",
                                        annotation_font_color="#f39c12")
                    _hist_fig.update_layout(
                        xaxis_title="Daily Return (%)", yaxis_title="Days",
                        paper_bgcolor=_CHT_BG, plot_bgcolor=_CHT_BG,
                        font=dict(color=_CHT_FONT),
                        xaxis=dict(gridcolor=_CHT_GRID, ticksuffix="%"),
                        yaxis=dict(gridcolor=_CHT_GRID),
                        showlegend=False,
                        height=300,
                        margin=dict(t=20, b=40),
                    )
                    st.plotly_chart(_hist_fig, width='stretch', theme=None)
                else:
                    st.info("Need at least 3 data points to show the return distribution.")

                # ── Monthly returns table ──────────────────────────────────────
                st.markdown("---")
                st.markdown("#### Monthly Returns")
                if len(_daily_ret_ser) >= 5:
                    _monthly_rets = ((1 + _daily_ret_ser).resample("ME").prod() - 1) * 100
                    _mo_df = pd.DataFrame({
                        "Year":   _monthly_rets.index.year,
                        "Month":  _monthly_rets.index.month,
                        "Return": _monthly_rets.values,
                    })
                    _month_abbr = ["Jan","Feb","Mar","Apr","May","Jun",
                                   "Jul","Aug","Sep","Oct","Nov","Dec"]
                    _mo_df["MonthAbbr"] = _mo_df["Month"].apply(lambda m: _month_abbr[m-1])
                    _mo_pivot = _mo_df.pivot(index="Year", columns="MonthAbbr", values="Return")
                    # Keep months in calendar order for columns that exist
                    _mo_pivot = _mo_pivot.reindex(
                        columns=[m for m in _month_abbr if m in _mo_pivot.columns]
                    )
                    # Annual totals column
                    _mo_pivot["Annual"] = (
                        (1 + _mo_df.groupby("Year")["Return"].apply(
                            lambda s: (s / 100 + 1).prod() - 1
                        )) - 1
                    ) * 100

                    # Optional benchmark overlay
                    _mo_show_bench = False
                    if selected_benchmarks:
                        _mo_show_bench = st.toggle(
                            "Show benchmark monthly returns", value=False, key="ec_mo_bench_toggle"
                        )

                    def _color_ret(val):
                        if pd.isna(val): return ""
                        return "color: #2ecc71" if val > 0 else "color: #e74c3c"

                    _mo_fmt = {c: "{:+.1f}%" for c in _mo_pivot.columns}
                    st.dataframe(
                        _mo_pivot.style
                            .format(_mo_fmt, na_rep="—")
                            .map(_color_ret),
                        width='stretch',
                    )

                    if _mo_show_bench and selected_benchmarks:
                        for _bench in selected_benchmarks:
                            _bs = load_benchmark_series(
                                _bench, _ec_start_str, _ec_start_bal
                            )
                            if _bs.empty:
                                continue
                            _bs_rets = (_bs.pct_change().dropna())
                            _bs_mo   = ((1 + _bs_rets).resample("ME").prod() - 1) * 100
                            _bs_df   = pd.DataFrame({
                                "Year":  _bs_mo.index.year,
                                "Month": _bs_mo.index.month,
                                "Return":_bs_mo.values,
                            })
                            _bs_df["MonthAbbr"] = _bs_df["Month"].apply(lambda m: _month_abbr[m-1])
                            _bs_pivot = _bs_df.pivot(index="Year", columns="MonthAbbr", values="Return")
                            _bs_pivot = _bs_pivot.reindex(
                                columns=[m for m in _month_abbr if m in _bs_pivot.columns]
                            )
                            _bs_pivot["Annual"] = (
                                (1 + _bs_df.groupby("Year")["Return"].apply(
                                    lambda s: (s / 100 + 1).prod() - 1
                                )) - 1
                            ) * 100
                            st.caption(f"**{_bench}** monthly returns")
                            st.dataframe(
                                _bs_pivot.style
                                    .format(_mo_fmt, na_rep="—")
                                    .map(_color_ret),
                                width='stretch',
                            )
                else:
                    st.info("Need at least 5 data points to compute monthly returns.")

                # ── Daily balance table ───────────────────────────────────────
                _db_head_col, _db_clr_col = st.columns([4, 1])
                _db_head_col.markdown("#### Daily Balances")
                with _db_clr_col:
                    with st.popover("🗑️  Clear All", use_container_width=True):
                        st.warning("Permanently delete **all** equity entries?", icon="⚠️")
                        if st.button("Yes, clear all", type="primary",
                                     use_container_width=True, key="chart_clear_equity_btn"):
                            clear_equity_entries()
                            _cached_load_equity_entries.clear()
                            _bust("_v_equity")
                            st.rerun()
                _tbl = _ec_plot_df[["date", "balance", "contributions", "withdrawals", "twr_pct"]].copy()
                _tbl["Daily Change ($)"] = _tbl["balance"].diff().fillna(0.0)
                _tbl["Daily Return (%)"] = _wb_ret * 100
                # Flag rows that look like missing contributions: >15% single-day move
                # with no cash flow recorded — these are the primary cause of curve spikes.
                _tbl["⚠️"] = np.where(
                    (_tbl["Daily Return (%)"].abs() > 15)
                    & (_tbl["contributions"] == 0)
                    & (_tbl["withdrawals"]   == 0),
                    "⚠️ check", "",
                )
                _tbl = _tbl.rename(columns={
                    "date":          "Date",
                    "balance":       "Balance ($)",
                    "contributions": "Contributions ($)",
                    "withdrawals":   "Withdrawals ($)",
                    "twr_pct":       "Cum. TWR (%)",
                })
                _tbl["Date"] = _tbl["Date"].dt.strftime("%Y-%m-%d")
                _tbl = _tbl[[
                    "Date", "Balance ($)", "Daily Change ($)", "Daily Return (%)",
                    "Cum. TWR (%)", "Contributions ($)", "Withdrawals ($)", "⚠️"
                ]].sort_values("Date", ascending=False).reset_index(drop=True)
                _n_suspect = (_tbl["⚠️"] != "").sum()
                if _n_suspect:
                    st.warning(
                        f"⚠️ **{_n_suspect} row(s) flagged** — a >15% single-day balance "
                        "change with no contributions or withdrawals recorded. "
                        "These are likely caused by deposits/withdrawals that were imported "
                        "without cash-flow data. Edit those entries on **🔗 Data → 💰 Balances** "
                        "to add the correct contributions/withdrawals.",
                        icon="⚠️",
                    )
                st.dataframe(
                    _tbl.style
                        .format({
                            "Balance ($)":        "${:,.2f}",
                            "Daily Change ($)":   "${:+,.2f}",
                            "Daily Return (%)":   "{:+.2f}%",
                            "Cum. TWR (%)":       "{:+.2f}%",
                            "Contributions ($)":  "${:,.2f}",
                            "Withdrawals ($)":    "${:,.2f}",
                        })
                        .map(
                            lambda v: "color: #2ecc71" if isinstance(v, str) and (
                                v.startswith("+") or v.startswith("$+")
                            ) else "color: #e74c3c" if isinstance(v, str) and "-" in v else "",
                            subset=["Daily Change ($)", "Daily Return (%)", "Cum. TWR (%)"],
                        ),
                    width='stretch', hide_index=True,
                )

    # ── Manual entry (Data → Balances) ────────────────────────────────────────
    if _sub == S_BALANCES:
        with st.form("ec_manual_form", clear_on_submit=True):
            _ef1, _ef2, _ef3, _ef4 = st.columns(4)
            _ec_date   = _ef1.date_input("Date *", value=pd.Timestamp.today().date(), key="ec_date")
            _ec_bal    = _ef2.number_input("EOD Balance ($) *", min_value=0.0, step=100.0,
                                           format="%.2f", value=None, key="ec_bal")
            _ec_contr  = _ef3.number_input("Contributions ($)", min_value=0.0, step=100.0,
                                           format="%.2f", value=None, key="ec_contr")
            _ec_withdr = _ef4.number_input("Withdrawals ($)",   min_value=0.0, step=100.0,
                                           format="%.2f", value=None, key="ec_withdr")
            _ec_submit = st.form_submit_button("Add / Update Entry", width='stretch', type="primary")

        if _ec_submit:
            if not _ec_bal:
                st.error("EOD Balance is required.")
            else:
                upsert_equity_entry(
                    str(_ec_date),
                    float(_ec_bal),
                    float(_ec_contr or 0.0),
                    float(_ec_withdr or 0.0),
                )
                _cached_load_equity_entries.clear()
                _bust("_v_equity")
                st.toast(f"Entry saved for {_ec_date}", icon="✅")
                st.rerun()

        if _eq_entries:
            st.markdown("---")
            _clr_ec_col, _ = st.columns([1, 5])
            with _clr_ec_col:
                with st.popover("🗑️  Clear All Entries", width='stretch'):
                    st.warning("This will permanently delete **all equity entries**.", icon="⚠️")
                    if st.button("Yes, delete all", type="primary", width='stretch', key="confirm_clear_equity"):
                        clear_equity_entries()
                        _cached_load_equity_entries.clear()
                        _bust("_v_equity")
                        st.rerun()

            _ec_disp = pd.DataFrame(_eq_entries)[["date", "balance", "contributions", "withdrawals"]].copy()
            _ec_disp = _ec_disp.sort_values("date").reset_index(drop=True)
            # Return since the previous entry, cash flows stripped out — the same
            # figure the Chart tab chains into its time-weighted return, so a
            # suspicious jump can be traced to the entry that caused it.
            _ec_disp["period_ret"] = equity_period_returns(
                _ec_disp["balance"], _ec_disp["contributions"], _ec_disp["withdrawals"]) * 100
            _ec_disp.columns = ["Date", "Balance ($)", "Contributions ($)", "Withdrawals ($)",
                                "Period Return (%)"]
            _ec_disp = _ec_disp.iloc[::-1].reset_index(drop=True)
            st.dataframe(
                _ec_disp, width='stretch', hide_index=True,
                column_config={
                    "Period Return (%)": st.column_config.NumberColumn(
                        format="%+.2f%%",
                        help="Return since the previous entry, not counting deposits or "
                             "withdrawals. Deposits count from the start of the period, "
                             "withdrawals from the end. The first entry is the 0% baseline.",
                    ),
                },
            )

            st.markdown("**Delete an entry**")
            _del_opts = {f"{e['date']} — ${e['balance']:,.2f}": e["id"] for e in sorted(_eq_entries, key=lambda x: x["date"], reverse=True)}
            _del_sel  = st.selectbox("Select entry to delete", options=list(_del_opts.keys()), index=None,
                                     placeholder="Choose entry…", key="ec_del_sel")
            if _del_sel and st.button("Delete selected entry", type="secondary", key="ec_del_btn"):
                delete_equity_entry(_del_opts[_del_sel])
                _cached_load_equity_entries.clear()
                _bust("_v_equity")
                st.rerun()

    # ── Balance imports (Data → File Import) ──────────────────────────────────
    if _sub == S_IMPORT:
        st.markdown("---")
        st.markdown("#### Account Balances from CSV")
        st.caption("Expected columns: `date`, `balance`, `contributions` (optional), `withdrawals` (optional)")
        _csv_file = st.file_uploader("Upload CSV", type=["csv"], key="ec_csv_upload")
        if _csv_file:
            try:
                _csv_df = pd.read_csv(_csv_file)
                _csv_df.columns = [c.strip().lower() for c in _csv_df.columns]
                if "date" not in _csv_df.columns or "balance" not in _csv_df.columns:
                    st.error("CSV must have 'date' and 'balance' columns.")
                else:
                    def _parse_equity_dates(series):
                        """Try US then Euro date parsing; fall back to pandas infer."""
                        s = series.astype(str).str.strip()
                        # Explicit DDMMYYYY or DDMMYY without separators
                        for fmt in ("%d%m%Y", "%d%m%y"):
                            try:
                                parsed = pd.to_datetime(s, format=fmt)
                                return parsed.dt.strftime("%Y-%m-%d")
                            except Exception:
                                pass
                        # With separators — try dayfirst=False (US) then dayfirst=True (Euro)
                        for dayfirst in (False, True):
                            try:
                                parsed = pd.to_datetime(s, dayfirst=dayfirst)
                                return parsed.dt.strftime("%Y-%m-%d")
                            except Exception:
                                pass
                        return pd.to_datetime(s, infer_datetime_format=True).dt.strftime("%Y-%m-%d")
                    _csv_df["date"] = _parse_equity_dates(_csv_df["date"])
                    _csv_df["balance"]       = pd.to_numeric(_csv_df["balance"],       errors="coerce")
                    _csv_df["contributions"] = pd.to_numeric(_csv_df.get("contributions", 0), errors="coerce").fillna(0.0)
                    _csv_df["withdrawals"]   = pd.to_numeric(_csv_df.get("withdrawals",   0), errors="coerce").fillna(0.0)
                    _csv_df = _csv_df.dropna(subset=["balance"]).sort_values("date").reset_index(drop=True)
                    # Spike detection: warn when a large balance jump has no cash flow recorded
                    _csv_df["_impl_ret"] = equity_period_returns(
                        _csv_df["balance"], _csv_df["contributions"], _csv_df["withdrawals"]) * 100
                    _csv_spike = (
                        (_csv_df["_impl_ret"].abs() > 15)
                        & (_csv_df["contributions"] == 0)
                        & (_csv_df["withdrawals"]   == 0)
                    )
                    if _csv_spike.any():
                        _csv_spike_lines = "\n".join(
                            f"- **{r['date']}**: implied {r['_impl_ret']:+.1f}% (balance ${r['balance']:,.2f})"
                            for _, r in _csv_df[_csv_spike].iterrows()
                        )
                        st.warning(
                            f"⚠️ **{_csv_spike.sum()} day(s) show a balance jump >15% with no "
                            "recorded contributions or withdrawals.** "
                            "If a deposit occurred on these dates, add it to the CSV to avoid equity curve spikes.\n\n"
                            + _csv_spike_lines
                        )
                    st.dataframe(_csv_df[["date","balance","contributions","withdrawals"]], width='stretch', hide_index=True)
                    if st.button(f"Import {len(_csv_df)} entries from CSV", type="primary", key="ec_csv_import_btn"):
                        for _, _r in _csv_df.iterrows():
                            upsert_equity_entry(_r["date"], float(_r["balance"]),
                                                float(_r["contributions"]), float(_r["withdrawals"]))
                        _cached_load_equity_entries.clear()
                        _bust("_v_equity")
                        st.success(f"Imported {len(_csv_df)} entries.")
                        st.rerun()
            except Exception as _csv_err:
                st.error(f"CSV parse error: {_csv_err}")

        st.markdown("---")
        st.markdown("#### IB Activity Statement XML Import")
        st.caption("Upload an IB Activity Statement XML. Reads `EquitySummaryByReportDateInBase` elements.")
        _xml_file = st.file_uploader("Upload XML", type=["xml"], key="ec_xml_upload")
        if _xml_file:
            try:
                _xml_root = _ET.parse(_io.BytesIO(_xml_file.read())).getroot()

                # ── Parse cash transactions so deposits/withdrawals are attributed
                # correctly. Without this, deposits look like trading profit and
                # cause massive spikes in the equity curve (TWR denominator error).
                _xml_deps: dict[str, float] = {}
                _xml_wths: dict[str, float] = {}
                for _txn in _xml_root.iter("CashTransaction"):
                    # Skip summary rows — IB emits each transaction twice
                    if _txn.get("levelOfDetail", "").upper() == "SUMMARY":
                        continue
                    _ttype = (_txn.get("type") or "").lower()
                    try:
                        _tamt = float(_txn.get("amount", 0) or 0)
                    except (ValueError, TypeError):
                        _tamt = 0.0
                    _traw = _txn.get("reportDate") or _txn.get("dateTime", "")
                    try:
                        _tdate = pd.to_datetime(str(_traw)[:10]).strftime("%Y-%m-%d")
                    except Exception:
                        continue
                    if "deposit" in _ttype and _tamt > 0:
                        _xml_deps[_tdate] = _xml_deps.get(_tdate, 0.0) + _tamt
                    elif "withdrawal" in _ttype and _tamt < 0:
                        _xml_wths[_tdate] = _xml_wths.get(_tdate, 0.0) + abs(_tamt)

                # ── Build daily rows with correct contributions/withdrawals ──────
                _xml_rows = []
                for _el in _xml_root.iter("EquitySummaryByReportDateInBase"):
                    _rdate = _el.get("reportDate") or _el.get("date")
                    _total = _el.get("total")
                    if _rdate and _total:
                        try:
                            _iso = pd.to_datetime(_rdate).strftime("%Y-%m-%d")
                            _xml_rows.append({
                                "date":          _iso,
                                "balance":       float(_total),
                                "contributions": _xml_deps.get(_iso, 0.0),
                                "withdrawals":   _xml_wths.get(_iso, 0.0),
                            })
                        except Exception:
                            pass

                if not _xml_rows:
                    st.warning("No `EquitySummaryByReportDateInBase` records found in the XML.")
                else:
                    _xml_df = (
                        pd.DataFrame(_xml_rows)
                        .drop_duplicates("date")
                        .sort_values("date")
                        .reset_index(drop=True)
                    )

                    # ── Spike detection: warn before user imports ─────────────
                    _xprev   = _xml_df["balance"].shift(1)
                    _xdenom  = _xprev + _xml_df["contributions"] - _xml_df["withdrawals"]
                    _xret    = np.where(_xdenom > 0, (_xml_df["balance"] / _xdenom - 1) * 100, 0.0)
                    _xml_df["_impl_ret"] = np.where(
                        _xml_df.index == 0, 0.0, _xret
                    )
                    _spike_mask = (
                        (_xml_df["_impl_ret"].abs() > 15)
                        & (_xml_df["contributions"] == 0)
                        & (_xml_df["withdrawals"]   == 0)
                    )
                    if _spike_mask.any():
                        _spike_lines = "\n".join(
                            f"- **{r['date']}**: implied {r['_impl_ret']:+.1f}% "
                            f"(balance ${r['balance']:,.2f})"
                            for _, r in _xml_df[_spike_mask].iterrows()
                        )
                        st.warning(
                            f"⚠️ **{_spike_mask.sum()} day(s) show a balance jump >15% with no "
                            "recorded contributions or withdrawals.**\n\n"
                            "If you deposited or withdrew money on these dates, the equity curve "
                            "will show a false spike. Check whether your XML includes `CashTransaction` "
                            "nodes, or add the deposit/withdrawal manually after importing.\n\n"
                            + _spike_lines
                        )

                    st.dataframe(
                        _xml_df[["date", "balance", "contributions", "withdrawals"]],
                        width='stretch', hide_index=True,
                    )
                    if st.button(f"Import {len(_xml_df)} entries from XML", type="primary", key="ec_xml_import_btn"):
                        for _, _r in _xml_df.iterrows():
                            upsert_equity_entry(
                                _r["date"], float(_r["balance"]),
                                float(_r["contributions"]), float(_r["withdrawals"]),
                            )
                        _cached_load_equity_entries.clear()
                        _bust("_v_equity")
                        st.success(f"Imported {len(_xml_df)} entries.")
                        st.rerun()
            except Exception as _xml_err:
                st.error(f"XML parse error: {_xml_err}")

    # ── IB Flex balance history (Data → File Import) ──────────────────────────
    if _sub == S_IMPORT:
        st.markdown("---")
        st.markdown("#### Import Balance History from IB Flex")
        st.caption(
            "Fetches daily portfolio value (NAV) and any deposits/withdrawals from your "
            "IB Flex report — the same token and query ID you configured in **🔌 Brokers → Flex Query**. "
            "Each day becomes one equity-curve entry."
        )

        def _ecfx_span_range(_nav_rows):
            """Set the From/To date inputs to span all NAV rows just loaded, so the
            full day-by-day history is previewed and imported instead of only the
            last 30 days. No-op when there are no dated rows."""
            _ds = [r["date"] for r in (_nav_rows or []) if r.get("date")]
            if _ds:
                st.session_state["ecfx_from"] = pd.to_datetime(min(_ds)).date()
                st.session_state["ecfx_to"]   = pd.to_datetime(max(_ds)).date()

        _ec_flex_tok = settings.get("flex_token", "").strip()
        _ec_flex_qid = settings.get("flex_query_id", "").strip()
        _ec_flex_configured = bool(_ec_flex_tok) and bool(_ec_flex_qid)

        if not _ec_flex_configured:
            st.warning(
                "No Flex token / query ID saved yet. "
                "Go to **🔌 Brokers → Flex Query** to add them, then come back here."
            )

        # ── Date range ────────────────────────────────────────────────────────
        _ec_fx_today = pd.Timestamp.today().date()
        _ec_fx_ts    = pd.Timestamp.today()
        _ec_fx_c1, _ec_fx_c2, _ec_fx_c3, _ec_fx_c4, _ec_fx_c5, _ec_fx_c6, _ec_fx_c7 = st.columns(7)
        if _ec_fx_c1.button("MTD",         key="ecfx_preset_mtd", width='stretch'):
            st.session_state["ecfx_from"] = _ec_fx_today.replace(day=1)
            st.session_state["ecfx_to"]   = _ec_fx_today
            st.rerun()
        if _ec_fx_c2.button("QTD",         key="ecfx_preset_qtd", width='stretch'):
            _q_start_month = ((_ec_fx_today.month - 1) // 3) * 3 + 1
            st.session_state["ecfx_from"] = _ec_fx_today.replace(month=_q_start_month, day=1)
            st.session_state["ecfx_to"]   = _ec_fx_today
            st.rerun()
        if _ec_fx_c3.button("YTD",         key="ecfx_preset_ytd", width='stretch'):
            st.session_state["ecfx_from"] = _ec_fx_today.replace(month=1, day=1)
            st.session_state["ecfx_to"]   = _ec_fx_today
            st.rerun()
        if _ec_fx_c4.button("Last Month",  key="ecfx_preset_1m",  width='stretch'):
            st.session_state["ecfx_from"] = _ec_fx_today - pd.Timedelta(days=30)
            st.session_state["ecfx_to"]   = _ec_fx_today
            st.rerun()
        if _ec_fx_c5.button("Last 3 Mo",   key="ecfx_preset_3m",  width='stretch'):
            st.session_state["ecfx_from"] = _ec_fx_today - pd.Timedelta(days=90)
            st.session_state["ecfx_to"]   = _ec_fx_today
            st.rerun()
        if _ec_fx_c6.button("Last Year",   key="ecfx_preset_1y",  width='stretch'):
            st.session_state["ecfx_from"] = _ec_fx_today - pd.Timedelta(days=365)
            st.session_state["ecfx_to"]   = _ec_fx_today
            st.rerun()
        if _ec_fx_c7.button("All Time",    key="ecfx_preset_all", width='stretch'):
            st.session_state["ecfx_from"] = pd.Timestamp("2010-01-01").date()
            st.session_state["ecfx_to"]   = _ec_fx_today
            st.rerun()

        _ecfx_d1, _ecfx_d2 = st.columns(2)
        _ecfx_from = _ecfx_d1.date_input(
            "From", key="ecfx_from",
            value=st.session_state.get("ecfx_from", _ec_fx_today - pd.Timedelta(days=30)),
        )
        _ecfx_to = _ecfx_d2.date_input(
            "To", key="ecfx_to",
            value=st.session_state.get("ecfx_to", _ec_fx_today),
        )

        # ── Fetch button ──────────────────────────────────────────────────────
        _ecfx_btn_col, _ = st.columns([1, 2])
        if _ecfx_btn_col.button(
            "📥  Fetch Balance History", width='stretch', key="ecfx_fetch_btn",
            disabled=not _ec_flex_configured,
        ):
            with st.spinner("Contacting IB Flex Web Service… this can take up to 2 minutes."):
                _ecfx_report = _ib_mod.fetch_flex_report(_ec_flex_tok, _ec_flex_qid)
            if _ecfx_report.get("error"):
                st.error(f"Flex error: {_ecfx_report['error']}")
            else:
                _ecfx_nav_found = _ecfx_report.get("daily_nav", [])
                _ecfx_txns_found = _ecfx_report.get("cash_transactions", [])
                if _ecfx_nav_found:
                    st.session_state["_ecfx_nav"] = _ecfx_nav_found
                    # Default the preview/import window to span everything we just
                    # fetched, so a full-year pull isn't silently clipped to the
                    # last 30 days. The presets above still let you narrow it.
                    _ecfx_span_range(_ecfx_nav_found)
                    st.rerun()
                else:
                    st.warning(
                        f"Report fetched successfully but contained **0 daily NAV entries**. "
                        f"({len(_ecfx_txns_found)} cash transaction(s) were found.)\n\n"
                        "To fix this, edit your IB Flex Query and enable at least one of these sections:\n"
                        "1. IB Account Management → Reports → Flex Queries → edit your query\n"
                        "2. Under *Select sections*, enable **Change in NAV** *(preferred)*, "
                        "**Equity Summary by Report Date**, or **Net Asset Value**\n"
                        "3. Save the query and fetch again.\n\n"
                        "Alternatively, upload the XML file directly using the uploader below."
                    )

        # ── XML upload fallback ───────────────────────────────────────────────
        st.markdown("**Or upload a Flex Statement XML directly:**")
        _ecfx_xml = st.file_uploader(
            "Upload Flex XML", type=["xml"], key="ecfx_xml_upload",
            label_visibility="collapsed",
        )
        if _ecfx_xml is not None and st.session_state.get("_ecfx_xml_name") != _ecfx_xml.name:
            # Parse once per uploaded file (re-parsing a multi-MB XML on every
            # rerun is wasteful and would fight the rerun below).
            _ecfx_parsed = _ib_mod._parse_flex_xml(
                _ecfx_xml.read().decode("utf-8", errors="replace")
            )
            if _ecfx_parsed.get("error"):
                st.error(f"XML error: {_ecfx_parsed['error']}")
            else:
                _ecfx_nav_up = _ecfx_parsed.get("daily_nav", [])
                st.session_state["_ecfx_nav"] = _ecfx_nav_up
                st.session_state["_ecfx_xml_name"] = _ecfx_xml.name
                # Span the whole uploaded file by default, same as the fetch path.
                _ecfx_span_range(_ecfx_nav_up)
                st.rerun()

        # ── Preview & import ──────────────────────────────────────────────────
        _ecfx_nav_all = st.session_state.get("_ecfx_nav", [])
        if _ecfx_nav_all:
            # Filter to selected date range
            _ecfx_nav = [
                r for r in _ecfx_nav_all
                if str(_ecfx_from) <= r["date"] <= str(_ecfx_to)
            ]
            st.caption(
                f"{len(_ecfx_nav)} of {len(_ecfx_nav_all)} day(s) in range "
                f"({_ecfx_from} → {_ecfx_to})."
                + (" Adjust the date range above to include more." if len(_ecfx_nav) < len(_ecfx_nav_all) else "")
            )
            if _ecfx_nav:
                _ecfx_prev_df = pd.DataFrame(_ecfx_nav)[["date", "balance", "contributions", "withdrawals"]].copy()
                _ecfx_prev_df.columns = ["Date", "Balance ($)", "Contributions ($)", "Withdrawals ($)"]
                st.dataframe(_ecfx_prev_df, width='stretch', hide_index=True)

                _ecfx_imp_col, _ecfx_clr_col = st.columns(2)
                if _ecfx_imp_col.button(
                    f"✅  Import {len(_ecfx_nav)} Entries", width='stretch',
                    type="primary", key="ecfx_import_btn",
                ):
                    for _nr in _ecfx_nav:
                        upsert_equity_entry(
                            _nr["date"],
                            float(_nr["balance"]),
                            float(_nr.get("contributions", 0.0)),
                            float(_nr.get("withdrawals",   0.0)),
                        )
                    _cached_load_equity_entries.clear()
                    _bust("_v_equity")
                    st.session_state.pop("_ecfx_nav", None)
                    st.session_state.pop("_ecfx_xml_name", None)
                    st.success(f"Imported {len(_ecfx_nav)} equity entries. The chart may take a moment to populate.")
                    st.rerun()
                if _ecfx_clr_col.button("✕  Clear", width='stretch', key="ecfx_clear_btn"):
                    st.session_state.pop("_ecfx_nav", None)
                    st.session_state.pop("_ecfx_xml_name", None)
                    st.rerun()
            else:
                st.info("No NAV entries fall within the selected date range.")


# ════════════════════════════════════════════════════════════════════════════════
# PAGE — TRADING PLAN
# ════════════════════════════════════════════════════════════════════════════════

if _sub == S_PLAN:
    import time as _time_mod


    # ── session defaults ──────────────────────────────────────────────────────
    _TP_TRADE_TYPES = ["Day Trade", "Swing Trade", "Investment"]
    _tp_defaults = {
        "tp_ticker":        "",
        "tp_sentiment":     "Neutral",
        "tp_rationale":     "",
        "tp_fundamentals":  "",
        "tp_technicals":    "",
        "tp_trade_type":    "Swing Trade",
        "tp_hold_time":     "",
        "tp_entry_signal":  "",
        "tp_confirm1":      "",
        "tp_confirm2":      "",
        "tp_entry_price":   None,
        "tp_profit_target": None,
        "tp_stop_loss":     None,
        "tp_instrument":    "Stock",
        "tp_expiration":    None,
        "tp_strike":        None,
        "tp_delta_target":  None,
        "tp_notes":         "",
    }
    for _k, _v in _tp_defaults.items():
        st.session_state.setdefault(_k, _v)

    # ── live price helper with 60 s auto-refresh ──────────────────────────────
    @yahoo_cache(ttl=60, show_spinner=False)
    def _tp_fetch_price(ticker: str):
        try:
            raw = yf_net.download(ticker, period="2d", auto_adjust=True, progress=False)
            closes = raw["Close"].dropna() if not isinstance(raw.columns, pd.MultiIndex) else raw["Close"][ticker].dropna()
            if len(closes) >= 1:
                _div  = quote_divisor(ticker)
                _last = scale_quote(float(closes.iloc[-1]), _div)
                _prev = scale_quote(float(closes.iloc[-2]), _div) if len(closes) >= 2 else _last
                return _last, _prev
        except Exception:
            pass
        return None, None

    @yahoo_cache(ttl=3600, show_spinner=False)
    def _tp_fetch_earnings(ticker: str):
        try:
            t = yf_net.Ticker(ticker)
            cal = t.calendar
            if cal is None:
                return None
            if isinstance(cal, dict):
                ed = cal.get("Earnings Date")
                if isinstance(ed, list) and ed:
                    return pd.to_datetime(ed[0]).date()
                if ed is not None:
                    return pd.to_datetime(ed).date()
            if isinstance(cal, pd.DataFrame) and "Earnings Date" in cal.index:
                return pd.to_datetime(cal.loc["Earnings Date"].iloc[0]).date()
        except Exception:
            pass
        return None

    def _tp_reset_widgets():
        """Ask the next run to copy every tp_* value into its editor widget.

        A keyed widget ignores value=/index= once it exists, and deleting its
        key isn't enough either: the browser keeps the old value and sends it
        back. Writing the widget's own key before it is drawn is the supported
        way to change what it shows, so Load / Clear set this flag and rerun."""
        st.session_state["_tp_sync_widgets"] = True

    def _tp_float(v):
        try:
            f = float(v)
            return f if f == f else None
        except (TypeError, ValueError):
            return None

    _tp_scroll_up = False
    if st.session_state.pop("_tp_sync_widgets", False):
        _ss = st.session_state
        _tp_loaded_msg = _ss.pop("_tp_loaded_msg", None)
        if _tp_loaded_msg:
            st.toast(_tp_loaded_msg, icon="📂")
            _tp_scroll_up = True
        for _f in ("ticker", "rationale", "fundamentals", "technicals", "hold_time",
                   "entry_signal", "confirm1", "confirm2", "notes"):
            _ss[f"tp_{_f}_widget"] = str(_ss.get(f"tp_{_f}") or "")
        _ss["tp_sentiment_widget"] = (_ss.get("tp_sentiment")
                                      if _ss.get("tp_sentiment") in ("Bullish", "Bearish", "Neutral")
                                      else "Neutral")
        _ss["tp_instrument_widget"] = (_ss.get("tp_instrument")
                                       if _ss.get("tp_instrument") in ("Stock", "Option", "Future", "ETF")
                                       else "Stock")
        _ss["tp_trade_type_widget"] = (_ss.get("tp_trade_type")
                                       if _ss.get("tp_trade_type") in _TP_TRADE_TYPES
                                       else _TP_TRADE_TYPES[1])
        for _f in ("strike", "delta_target", "entry_price", "profit_target", "stop_loss"):
            _ss[f"tp_{_f}_widget"] = _tp_float(_ss.get(f"tp_{_f}"))
        try:
            _ss["tp_expiration_widget"] = (pd.to_datetime(_ss["tp_expiration"]).date()
                                           if _ss.get("tp_expiration") else None)
        except Exception:
            _ss["tp_expiration_widget"] = None

    # ════════════════════════════════════════════════════════════════════════
    # Section 1 — Ticker & Sentiment
    # ════════════════════════════════════════════════════════════════════════
    st.subheader("1 · Ticker & Sentiment")
    if _tp_scroll_up:
        # Load into Editor is clicked down in the saved-plan list; bring the
        # filled-in editor into view so the load is visible. The nonce makes
        # Streamlit treat each load as a new frame, so the script runs again.
        st.iframe(f"""
<script>
(function() {{
    var doc = window.parent.document, tries = 0;  // nonce {_time_global.time()}
    (function find() {{
        var hs = doc.querySelectorAll('h1, h2, h3');
        for (var i = 0; i < hs.length; i++) {{
            if ((hs[i].textContent || '').indexOf('1 · Ticker & Sentiment') !== -1) {{
                hs[i].scrollIntoView({{behavior: 'smooth', block: 'start'}});
                return;
            }}
        }}
        if (++tries < 30) setTimeout(find, 100);
    }})();
}})();
</script>
""", height=1)

    _tp_c1, _tp_c2, _tp_c3, _tp_c4 = st.columns([2, 2, 2, 2])

    _tp_ticker_input = _tp_c1.text_input(
        "Ticker", value=st.session_state["tp_ticker"],
        placeholder="e.g. AAPL", key="tp_ticker_widget",
    ).upper().strip()

    if _tp_ticker_input != st.session_state["tp_ticker"]:
        st.session_state["tp_ticker"] = _tp_ticker_input
        _tp_fetch_price.clear()
        _tp_fetch_earnings.clear()
        st.rerun()

    _tp_sentiment = _tp_c2.selectbox(
        "Sentiment", ["Bullish", "Bearish", "Neutral"],
        index=["Bullish", "Bearish", "Neutral"].index(st.session_state["tp_sentiment"]),
        key="tp_sentiment_widget",
    )
    st.session_state["tp_sentiment"] = _tp_sentiment

    # Live price display
    _tp_ticker = st.session_state["tp_ticker"]
    if _tp_ticker:
        _tp_yf_point = yf_net.mark()
        _tp_price, _tp_prev = _tp_fetch_price(_tp_ticker)
        if _tp_price is not None:
            _tp_chg    = _tp_price - _tp_prev
            _tp_chg_pct = _tp_chg / _tp_prev * 100 if _tp_prev else 0.0
            _tp_arrow  = "▲" if _tp_chg >= 0 else "▼"
            _tp_colour = "#2ecc71" if _tp_chg >= 0 else "#e74c3c"
            _tp_c3.markdown(
                f"**Live Price**<br>"
                f"<span style='font-size:1.6rem;font-weight:700;color:{_tp_colour}'>${px_num(_tp_price)}</span>"
                f"&nbsp;<span style='color:{_tp_colour};font-size:0.95rem'>{_tp_arrow} {_tp_chg:+.2f} ({_tp_chg_pct:+.2f}%)</span>"
                f"<br><span style='font-size:0.72rem;color:#888'>auto-refresh 60s</span>",
                unsafe_allow_html=True,
            )
        else:
            _tp_c3.warning(
                "Couldn't reach Yahoo Finance" if yf_net.failed_since(_tp_yf_point)
                else f"No price data for {_tp_ticker}"
            )

        # Earnings date
        _tp_earnings = _tp_fetch_earnings(_tp_ticker)
        if _tp_earnings is not None:
            _tp_today   = pd.Timestamp.today().date()
            _tp_ed_days = (_tp_earnings - _tp_today).days
            _tp_ed_flash = 0 <= _tp_ed_days < 7   # less than a week away → flash
            if _tp_ed_days >= 0:
                _tp_ed_label = f"{_tp_earnings} ({_tp_ed_days}d away)"
                _tp_ed_badge = "#f39c12" if _tp_ed_days <= 14 else "#3498db"
            else:
                _tp_ed_label = f"{_tp_earnings} ({abs(_tp_ed_days)}d ago)"
                _tp_ed_badge = "#888"
            if _tp_ed_flash:
                _tp_c4.markdown(
                    "<style>@keyframes tpEarnFlash{"
                    "0%,49%{color:#f1c40f;text-shadow:0 0 6px rgba(241,196,15,.7)}"
                    "50%,100%{color:#e74c3c;text-shadow:0 0 6px rgba(231,76,60,.7)}}</style>"
                    "**Earnings Date** ⚠️<br>"
                    f"<span style='font-size:1rem;font-weight:700;"
                    f"animation:tpEarnFlash 1s steps(1) infinite'>{_tp_ed_label}</span>",
                    unsafe_allow_html=True,
                )
            else:
                _tp_c4.markdown(
                    f"**Earnings Date**<br>"
                    f"<span style='font-size:1rem;color:{_tp_ed_badge}'>{_tp_ed_label}</span>",
                    unsafe_allow_html=True,
                )
        else:
            _tp_c4.markdown("**Earnings Date**<br><span style='color:#888'>N/A</span>", unsafe_allow_html=True)

    st.divider()

    # ════════════════════════════════════════════════════════════════════════
    # Section 2 — Thesis
    # ════════════════════════════════════════════════════════════════════════
    st.subheader("2 · Thesis")
    _tp_th1, _tp_th2, _tp_th3 = st.columns(3)

    _tp_rationale = _tp_th1.text_area(
        "Trigger / Rationale",
        value=st.session_state["tp_rationale"],
        height=130, placeholder="Why are you considering this trade?",
        key="tp_rationale_widget",
    )
    st.session_state["tp_rationale"] = _tp_rationale

    _tp_fund = _tp_th2.text_area(
        "Fundamentals Notes",
        value=st.session_state["tp_fundamentals"],
        height=130, placeholder="Revenue, earnings, guidance, valuation…",
        key="tp_fundamentals_widget",
    )
    st.session_state["tp_fundamentals"] = _tp_fund

    _tp_tech = _tp_th3.text_area(
        "Technicals Notes",
        value=st.session_state["tp_technicals"],
        height=130, placeholder="Chart pattern, key levels, indicators…",
        key="tp_technicals_widget",
    )
    st.session_state["tp_technicals"] = _tp_tech

    st.divider()

    # ════════════════════════════════════════════════════════════════════════
    # Section 3 — Investment / Trade Setup
    # ════════════════════════════════════════════════════════════════════════
    st.subheader("3 · Investment / Trade Setup")
    _tp_s3a, _tp_s3b, _tp_s3c = st.columns(3)

    _tp_instr_opts = ["Stock", "Option", "Future", "ETF"]
    _tp_instrument = _tp_s3a.selectbox(
        "Instrument",
        _tp_instr_opts,
        index=_tp_instr_opts.index(st.session_state["tp_instrument"])
        if st.session_state["tp_instrument"] in _tp_instr_opts else 0,
        key="tp_instrument_widget",
    )
    st.session_state["tp_instrument"] = _tp_instrument

    _tp_trade_type = _tp_s3b.selectbox(
        "Investment / Trade Type",
        _TP_TRADE_TYPES,
        index=_TP_TRADE_TYPES.index(st.session_state["tp_trade_type"])
        if st.session_state["tp_trade_type"] in _TP_TRADE_TYPES else 1,
        key="tp_trade_type_widget",
    )
    st.session_state["tp_trade_type"] = _tp_trade_type

    _tp_hold_time = _tp_s3c.text_input(
        "Target Hold Time",
        value=st.session_state["tp_hold_time"],
        placeholder="e.g. 3–5 days, 6 months, until earnings…",
        key="tp_hold_time_widget",
    )
    st.session_state["tp_hold_time"] = _tp_hold_time

    # Options-only detail — expiration, strike, optional delta target
    if _tp_instrument == "Option":
        _tp_o1, _tp_o2, _tp_o3 = st.columns(3)
        _tp_exp_val = None
        if st.session_state["tp_expiration"]:
            try:
                _tp_exp_val = pd.to_datetime(st.session_state["tp_expiration"]).date()
            except Exception:
                _tp_exp_val = None
        _tp_expiration = _tp_o1.date_input(
            "Expiration",
            value=_tp_exp_val,
            key="tp_expiration_widget",
        )
        st.session_state["tp_expiration"] = (
            _tp_expiration.isoformat() if _tp_expiration else None
        )

        _tp_strike = _tp_o2.number_input(
            "Strike ($)",
            min_value=0.0, step=0.5, format="%.2f",
            value=st.session_state["tp_strike"],
            key="tp_strike_widget",
        )
        st.session_state["tp_strike"] = _tp_strike if _tp_strike else None

        _tp_delta_target = _tp_o3.number_input(
            "Delta Target (optional)",
            min_value=0.0, max_value=1.0, step=0.05, format="%.2f",
            value=st.session_state["tp_delta_target"],
            key="tp_delta_target_widget",
            help="Target option delta, e.g. 0.30. Leave blank if not used.",
        )
        st.session_state["tp_delta_target"] = _tp_delta_target if _tp_delta_target else None

    st.divider()

    # ════════════════════════════════════════════════════════════════════════
    # Section 4 — Entry Criteria
    # ════════════════════════════════════════════════════════════════════════
    st.subheader("4 · Entry Criteria")
    _tp_e1, _tp_e2, _tp_e3 = st.columns(3)

    _tp_entry_signal = _tp_e1.text_area(
        "Entry Signal",
        value=st.session_state["tp_entry_signal"],
        height=110, placeholder="What triggers the entry? (e.g. break of $X, candle close above MA…)",
        key="tp_entry_signal_widget",
    )
    st.session_state["tp_entry_signal"] = _tp_entry_signal

    _tp_confirm1 = _tp_e2.text_area(
        "Confirmation #1",
        value=st.session_state["tp_confirm1"],
        height=110, placeholder="Volume, sector confirmation, breadth…",
        key="tp_confirm1_widget",
    )
    st.session_state["tp_confirm1"] = _tp_confirm1

    _tp_confirm2 = _tp_e3.text_area(
        "Confirmation #2",
        value=st.session_state["tp_confirm2"],
        height=110, placeholder="Second supporting signal…",
        key="tp_confirm2_widget",
    )
    st.session_state["tp_confirm2"] = _tp_confirm2

    st.divider()

    # ════════════════════════════════════════════════════════════════════════
    # Section 5 — Levels & R:R
    # ════════════════════════════════════════════════════════════════════════
    st.subheader("5 · Levels & Risk / Reward")
    _tp_l1, _tp_l2, _tp_l3, _tp_l4 = st.columns(4)

    _tp_entry_price = _tp_l1.number_input(
        "Planned Entry Price ($)",
        min_value=0.0, step=0.01, format="%.4f",
        value=st.session_state["tp_entry_price"],
        key="tp_entry_price_widget",
    )
    st.session_state["tp_entry_price"] = _tp_entry_price if _tp_entry_price else None

    _tp_profit_target = _tp_l2.number_input(
        "Profit Target ($)",
        min_value=0.0, step=0.01, format="%.4f",
        value=st.session_state["tp_profit_target"],
        key="tp_profit_target_widget",
    )
    st.session_state["tp_profit_target"] = _tp_profit_target if _tp_profit_target else None

    _tp_stop_loss = _tp_l3.number_input(
        "Stop Loss ($)",
        min_value=0.0, step=0.01, format="%.4f",
        value=st.session_state["tp_stop_loss"],
        key="tp_stop_loss_widget",
    )
    st.session_state["tp_stop_loss"] = _tp_stop_loss if _tp_stop_loss else None

    # Self-populating R:R
    _tp_ep  = st.session_state["tp_entry_price"]
    _tp_pt  = st.session_state["tp_profit_target"]
    _tp_sl  = st.session_state["tp_stop_loss"]
    if _tp_ep and _tp_pt and _tp_sl and _tp_ep != _tp_sl:
        _tp_reward = abs(_tp_pt - _tp_ep)
        _tp_risk   = abs(_tp_ep - _tp_sl)
        _tp_rr     = _tp_reward / _tp_risk if _tp_risk > 0 else None
        if _tp_rr is not None:
            _tp_rr_colour = "#2ecc71" if _tp_rr >= 2 else ("#f39c12" if _tp_rr >= 1 else "#e74c3c")
            _tp_l4.markdown(
                f"**R : R Ratio**<br>"
                f"<span style='font-size:1.8rem;font-weight:700;color:{_tp_rr_colour}'>{_tp_rr:.2f} : 1</span><br>"
                f"<span style='font-size:0.78rem;color:#888'>"
                f"Reward ${_tp_reward:.2f} · Risk ${_tp_risk:.2f}"
                f"</span>",
                unsafe_allow_html=True,
            )
        else:
            _tp_l4.markdown("**R : R Ratio**<br><span style='color:#888'>—</span>", unsafe_allow_html=True)
    else:
        _tp_l4.markdown(
            "**R : R Ratio**<br><span style='color:#888'>Fill entry, target & stop</span>",
            unsafe_allow_html=True,
        )

    # Position size from these levels — the same risk-based sum as 🧮 Calculators,
    # sized off the account balance in Settings, so a plan doesn't need a trip
    # to another tab to answer "how many shares?".
    _tp_sz1, _tp_sz2 = st.columns([1, 3], vertical_alignment="bottom")
    _tp_risk_pct = _tp_sz1.number_input(
        "Risk per trade (% of account)", min_value=0.0, max_value=100.0,
        step=0.1, format="%.2f", value=1.0, key="tp_size_risk_pct",
    )
    if not acct_bal:
        _tp_sz2.caption("Set your **Account Balance** in ⚙️ Settings → 💼 Trading to size this plan.")
    elif _tp_ep and _tp_sl and _tp_ep != _tp_sl and _tp_risk_pct:
        _tp_risk_d = acct_bal * _tp_risk_pct / 100
        _tp_shares = _tp_risk_d / abs(_tp_ep - _tp_sl)
        # "$" escaped: two of them on one line would open a LaTeX span.
        _tp_sz2.markdown((
            f"**Position size:** {fmt_qty(_tp_shares)} shares · "
            f"{fmt_price(_tp_shares * _tp_ep)} position · risking {fmt_price(_tp_risk_d)} "
            f"of {fmt_price(acct_bal)}"
        ).replace("$", chr(92) + "$"))
    else:
        _tp_sz2.caption("Fill entry & stop to size the position.")

    st.divider()

    # ════════════════════════════════════════════════════════════════════════
    # Section 6 — Notes
    # ════════════════════════════════════════════════════════════════════════
    st.subheader("6 · Notes")
    _tp_notes = st.text_area(
        "Notes",
        value=st.session_state["tp_notes"],
        height=120,
        placeholder="Any additional notes, reminders, or context for this plan…",
        key="tp_notes_widget",
        label_visibility="collapsed",
    )
    st.session_state["tp_notes"] = _tp_notes

    st.divider()

    # ════════════════════════════════════════════════════════════════════════
    # Section 7 — Attachments
    # ════════════════════════════════════════════════════════════════════════
    st.subheader("7 · Attachments")
    st.caption("Files are staged here and saved permanently when you log the plan.")

    st.session_state.setdefault("tp_pending_attachments", [])

    _tp_uploaded = st.file_uploader(
        "Upload chart, screenshot, or document",
        accept_multiple_files=True,
        key="tp_file_uploader",
        label_visibility="collapsed",
    )
    # Merge newly uploaded files into pending list (deduplicate by name)
    if _tp_uploaded:
        _existing_names = {a["name"] for a in st.session_state["tp_pending_attachments"]}
        for _uf in _tp_uploaded:
            if _uf.name not in _existing_names:
                st.session_state["tp_pending_attachments"].append(
                    {"name": _uf.name, "data": _uf.getbuffer().tobytes()}
                )
                _existing_names.add(_uf.name)

    if st.session_state["tp_pending_attachments"]:
        for _pai, _pa in enumerate(list(st.session_state["tp_pending_attachments"])):
            _pac1, _pac2 = st.columns([8, 1])
            _pac1.markdown(f"📎 `{_pa['name']}` — {len(_pa['data']) / 1024:.1f} KB")
            if _pac2.button("✕", key=f"tp_rm_attach_{_pai}", help="Remove"):
                st.session_state["tp_pending_attachments"].pop(_pai)
                st.rerun()
    else:
        st.caption("No attachments staged yet.")

    st.divider()

    # ════════════════════════════════════════════════════════════════════════
    # Section 8 — Save & Saved Plans
    # ════════════════════════════════════════════════════════════════════════
    st.subheader("8 · Save & Saved Plans")

    _tp_sa1, _tp_sa2 = st.columns([1, 5])
    if _tp_sa1.button("💾  Log This Plan", type="primary", width='stretch', key="tp_save_btn"):
        if not st.session_state.get("tp_ticker"):
            st.error("Ticker is required to log a plan.")
        else:
            _tp_ep  = st.session_state["tp_entry_price"]
            _tp_pt  = st.session_state["tp_profit_target"]
            _tp_sl  = st.session_state["tp_stop_loss"]
            _tp_rr_save = None
            if _tp_ep and _tp_pt and _tp_sl and _tp_ep != _tp_sl:
                _r = abs(_tp_pt - _tp_ep)
                _k = abs(_tp_ep - _tp_sl)
                _tp_rr_save = _r / _k if _k > 0 else None

            _new_plan_id = save_trading_plan({
                "ticker":        st.session_state["tp_ticker"],
                "sentiment":     st.session_state["tp_sentiment"],
                "rationale":     st.session_state["tp_rationale"],
                "fundamentals":  st.session_state["tp_fundamentals"],
                "technicals":    st.session_state["tp_technicals"],
                "trade_type":    st.session_state["tp_trade_type"],
                "hold_time":     st.session_state["tp_hold_time"],
                "entry_signal":  st.session_state["tp_entry_signal"],
                "confirm1":      st.session_state["tp_confirm1"],
                "confirm2":      st.session_state["tp_confirm2"],
                "entry_price":   _tp_ep,
                "profit_target": _tp_pt,
                "stop_loss":     _tp_sl,
                "rr_ratio":      _tp_rr_save,
                "instrument":    st.session_state["tp_instrument"],
                "expiration":    st.session_state["tp_expiration"],
                "strike":        st.session_state["tp_strike"],
                "delta_target":  st.session_state["tp_delta_target"],
                "notes":         st.session_state["tp_notes"],
            })
            for _pa in st.session_state["tp_pending_attachments"]:
                save_plan_attachment(_new_plan_id, _pa["name"], _pa["data"])
            st.session_state["tp_pending_attachments"] = []
            _cached_load_trading_plans.clear()
            _bust("_v_plans")
            st.toast(f"Plan logged for {st.session_state['tp_ticker']}", icon="💾")
            st.rerun()

    if _tp_sa2.button("🗑️  Clear Plan", key="tp_clear_btn", width='stretch'):
        for _k, _v in _tp_defaults.items():
            st.session_state[_k] = _v
        st.session_state["tp_pending_attachments"] = []
        _tp_reset_widgets()
        st.rerun()

    # ── Saved plan log ────────────────────────────────────────────────────────
    _saved_plans = _cached_load_trading_plans(st.session_state["_v_plans"])
    if _saved_plans:
        st.markdown(f"**{len(_saved_plans)} saved plan(s)**")
        for _sp in _saved_plans:
            _sp_rr   = f"{_sp['rr_ratio']:.2f}:1" if _sp.get("rr_ratio") else "—"
            _sp_sent = _sp.get("sentiment", "")
            _sp_sent_icon = {"Bullish": "🟢", "Bearish": "🔴", "Neutral": "🟡"}.get(_sp_sent, "")
            _sp_label = (
                f"{_sp_sent_icon} **{_sp['ticker'] or '—'}**  ·  {_sp.get('trade_type','')}"
                f"  ·  R:R {_sp_rr}  ·  *{str(_sp.get('saved_at',''))[:16]}*"
            )
            with st.expander(_sp_label, expanded=False):
                _sv1, _sv2, _sv3 = st.columns(3)
                _sv1.markdown(f"**Sentiment:** {_sp_sent}")
                _sv2.markdown(f"**Instrument:** {_sp.get('instrument') or 'Stock'}")
                _sv3.markdown(f"**Hold Time:** {_sp.get('hold_time') or '—'}")

                # Options-only detail
                if (_sp.get("instrument") or "").lower() == "option":
                    _so1, _so2, _so3 = st.columns(3)
                    _so1.markdown(f"**Expiration:** {_sp.get('expiration') or '—'}")
                    _sp_strike_str = f"${_sp['strike']:.2f}" if _sp.get('strike') else "—"
                    _so2.markdown(f"**Strike:** {_sp_strike_str}")
                    _sp_delta_str = f"{_sp['delta_target']:.2f}" if _sp.get('delta_target') else "—"
                    _so3.markdown(f"**Delta Target:** {_sp_delta_str}")

                _sv4, _sv5, _sv6 = st.columns(3)
                _sp_ep_str = f"${_sp['entry_price']:.4f}" if _sp.get('entry_price') else "—"
                _sp_pt_str = f"${_sp['profit_target']:.4f}" if _sp.get('profit_target') else "—"
                _sp_sl_str = f"${_sp['stop_loss']:.4f}" if _sp.get('stop_loss') else "—"
                _sv4.markdown(f"**Entry Price:** {_sp_ep_str}")
                _sv5.markdown(f"**Profit Target:** {_sp_pt_str}")
                _sv6.markdown(f"**Stop Loss:** {_sp_sl_str}")
                st.markdown(f"**R:R Ratio:** {_sp_rr}")

                if _sp.get("rationale"):
                    st.markdown(f"**Trigger / Rationale:** {_sp['rationale']}")
                if _sp.get("fundamentals"):
                    st.markdown(f"**Fundamentals:** {_sp['fundamentals']}")
                if _sp.get("technicals"):
                    st.markdown(f"**Technicals:** {_sp['technicals']}")
                if _sp.get("entry_signal"):
                    st.markdown(f"**Entry Signal:** {_sp['entry_signal']}")
                _confs = [_sp.get("confirm1"), _sp.get("confirm2")]
                _confs = [c for c in _confs if c]
                if _confs:
                    st.markdown("**Confirmations:** " + "  ·  ".join(_confs))
                if _sp.get("notes"):
                    st.markdown(f"**Notes:** {_sp['notes']}")

                # Attachments
                _sp_attaches = load_plan_attachments(_sp["id"])
                if _sp_attaches:
                    st.markdown("**Attachments:**")
                    for _spa in _sp_attaches:
                        _spa_c1, _spa_c2, _spa_c3 = st.columns([5, 2, 1])
                        _spa_c1.markdown(f"📎 `{_spa['filename']}`")
                        try:
                            _spa_bytes = Path(_spa["filepath"]).read_bytes()
                            _spa_c2.download_button(
                                "Download", data=_spa_bytes,
                                file_name=_spa["filename"],
                                key=f"tp_dl_{_spa['id']}",
                                width='stretch',
                            )
                        except Exception:
                            _spa_c2.caption("File missing")
                        if _spa_c3.button("✕", key=f"tp_del_att_{_spa['id']}", help="Remove attachment"):
                            delete_plan_attachment(_spa["id"])
                            _cached_load_trading_plans.clear()
                            _bust("_v_plans")
                            st.rerun()

                # Load plan into editor / delete
                _sp_btn1, _sp_btn2, _ = st.columns([2, 2, 6])
                if _sp_btn1.button("📂  Load into Editor", key=f"tp_load_{_sp['id']}", width='stretch'):
                    st.session_state["tp_ticker"]        = _sp.get("ticker") or ""
                    st.session_state["tp_sentiment"]     = (_sp.get("sentiment") if _sp.get("sentiment") in ("Bullish", "Bearish", "Neutral") else "Neutral")
                    st.session_state["tp_rationale"]     = _sp.get("rationale") or ""
                    st.session_state["tp_fundamentals"]  = _sp.get("fundamentals") or ""
                    st.session_state["tp_technicals"]    = _sp.get("technicals") or ""
                    st.session_state["tp_trade_type"]    = _sp.get("trade_type") or "Swing Trade"
                    st.session_state["tp_hold_time"]     = _sp.get("hold_time") or ""
                    st.session_state["tp_entry_signal"]  = _sp.get("entry_signal") or ""
                    st.session_state["tp_confirm1"]      = _sp.get("confirm1") or ""
                    st.session_state["tp_confirm2"]      = _sp.get("confirm2") or ""
                    st.session_state["tp_entry_price"]   = _sp.get("entry_price")
                    st.session_state["tp_profit_target"] = _sp.get("profit_target")
                    st.session_state["tp_stop_loss"]     = _sp.get("stop_loss")
                    st.session_state["tp_instrument"]    = _sp.get("instrument") or "Stock"
                    st.session_state["tp_expiration"]    = _sp.get("expiration")
                    st.session_state["tp_strike"]        = _sp.get("strike")
                    st.session_state["tp_delta_target"]  = _sp.get("delta_target")
                    st.session_state["tp_notes"]         = _sp.get("notes", "") or ""
                    st.session_state["tp_pending_attachments"] = []
                    st.session_state["_tp_loaded_msg"] = (
                        f"Loaded the {_sp.get('ticker') or 'saved'} plan into the editor")
                    _tp_reset_widgets()
                    st.rerun()
                if _sp_btn2.button("🗑️  Delete Plan", key=f"tp_del_{_sp['id']}", width='stretch'):
                    delete_trading_plan(_sp["id"])
                    _cached_load_trading_plans.clear()
                    _bust("_v_plans")
                    st.rerun()
    else:
        st.caption("No plans logged yet. Fill in the sections above and click **Log This Plan**.")


# ════════════════════════════════════════════════════════════════════════════════
# PAGE — STATISTICS
# ════════════════════════════════════════════════════════════════════════════════

if _sub in (S_SUMMARY, S_BREAKDOWN, S_BENCH):
    trades_st = _cached_load_trades(st.session_state["_v_trades"])
    if trades_st.empty:
        st.info("No trades yet.")
    else:
        st.markdown("#### Filters")
        sf1, sf2, sf3, sf4 = st.columns(4)
        st_instrument = sf1.selectbox(
            "Instrument", ["All", "Stocks", "Options", "Futures"],
            key="st_instrument",
            help="Options and Futures are separated by default; combine here if needed.",
        )
        st_ticker    = sf2.multiselect("Ticker", options=sorted(trades_st["ticker"].dropna().unique()),
                                       key="st_ticker", placeholder="All tickers")
        st_status    = sf3.selectbox("Status", ["Closed only", "All (incl. open)", "Open only"],
                                     key="st_status")
        st_tags      = sf4.multiselect("Tags (any match)", options=sorted(tag_name_to_id.keys(), key=str.lower),
                                       key="st_tags", placeholder="All tags")
        sf5, sf6     = st.columns([1, 2])
        st_date_col  = sf5.selectbox("Date column", ["Exit Date", "Entry Date"], key="st_datecol")

        # ── Date range quick-selectors ────────────────────────────────────────
        _today_d  = pd.Timestamp.today().date()
        _dr_cols  = sf6.columns(5)
        _dr_label = None
        if _dr_cols[0].button("YTD",       key="st_dr_ytd"):  _dr_label = "ytd"
        if _dr_cols[1].button("MTD",       key="st_dr_mtd"):  _dr_label = "mtd"
        if _dr_cols[2].button("30 Days",   key="st_dr_30"):   _dr_label = "30d"
        if _dr_cols[3].button("7 Days",    key="st_dr_7"):    _dr_label = "7d"
        if _dr_cols[4].button("All Time",  key="st_dr_all"):  _dr_label = "all"
        if _dr_label:
            from datetime import date as _date_cls
            if   _dr_label == "ytd": st.session_state["st_dr_start"] = _date_cls(_today_d.year, 1, 1)
            elif _dr_label == "mtd": st.session_state["st_dr_start"] = _date_cls(_today_d.year, _today_d.month, 1)
            elif _dr_label == "30d": st.session_state["st_dr_start"] = _today_d - pd.Timedelta(days=30)
            elif _dr_label == "7d":  st.session_state["st_dr_start"] = _today_d - pd.Timedelta(days=7)
            else:                    st.session_state["st_dr_start"] = None
            st.rerun()

        _dr_preset_start = st.session_state.get("st_dr_start")
        if _dr_preset_start:
            _dr_default = [_dr_preset_start, _today_d]
        else:
            _dr_default = []
        st_daterange = st.date_input("Date range", value=_dr_default, key="st_daterange")

        # ── Display options ───────────────────────────────────────────────────
        _opt_c1, _opt_c2, _opt_c3, _opt_c4 = st.columns(4)
        _pnl_mode = _opt_c1.radio(
            "P&L Display", ["$", "%", "Acct. %", "R"],
            index=1, horizontal=True, key="st_pnl_mode",
            help=(
                "**$** — raw dollar P&L. Best for a pure stock portfolio where all "
                "positions are roughly the same size.\n\n"
                "**%** — return as a % of what the position cost "
                "(entry price × qty × multiplier). Best for options, where a $200 "
                "gain on a $500 contract is very different from $200 on a $20,000 stock.\n\n"
                "**Acct. %** — return as a % of your total account balance. Puts every "
                "trade on the same playing field regardless of size or instrument — ideal "
                "for a mixed portfolio of stocks and options, because it shows how much "
                "each trade actually moved the needle for your account.\n\n"
                "**R** — P&L as a multiple of the risk you took at entry "
                "(|entry − opening stop| × qty × multiplier). +2R means you made twice "
                "what you were willing to lose. Measures reward relative to risk, so a "
                "small win on a tight stop can score better than a big win on a loose "
                "one. **Only trades with an opening stop are included.**"
            ),
        )
        _use_pct = _pnl_mode != "$"
        _mean_method = _opt_c2.selectbox(
            "Mean Method", ["Mean", "10% Trimmed Mean"], index=0, key="st_mean_method",
            help=(
                "**Mean**: simple arithmetic average of winners/losers.\n\n"
                "**10% Trimmed Mean**: removes the top 10% and bottom 10% of each group "
                "(winners and losers treated separately), then averages the remainder. "
                "Reduces distortion from outlier trades."
            ),
        )
        _net_comm    = _opt_c3.toggle("Net of Commission",  value=True,  key="st_net_comm",
                                       help="Subtract commission from P&L in all stats")
        _agg_spreads = _opt_c4.toggle("Aggregate Spreads",  value=True,  key="st_agg_spreads",
                                       help="Combine spread legs into one trade for all stats")

        # ── R unit ────────────────────────────────────────────────────────────
        # Trades carry a stop-based risk only if an opening stop was recorded —
        # broker-imported trades never are. This fixed dollar figure is the
        # fallback denominator so those trades still get an R.
        _r_unit = float(settings.get("r_unit_dollars", 0) or 0)
        if _r_unit <= 0:
            _r_unit = round(acct_bal * 0.01, 2) if acct_bal else 100.0
        # Always create the container, even outside R mode: Streamlit matches
        # st.columns blocks by position, so an element that appears in only one
        # mode shifts every later block and strands their children on switch.
        _r_unit_box = st.container()
        if _pnl_mode == "R":
            _ru_c1, _ru_c2 = _r_unit_box.columns([1, 3])
            _r_unit_new = _ru_c1.number_input(
                "1R = ($)", min_value=0.01, step=25.0, value=_r_unit, format="%.2f",
                key="st_r_unit",
                help=(
                    "The dollar risk that counts as 1R for trades with **no opening "
                    "stop recorded** — which is every broker-imported trade. Set it to "
                    "the amount you normally risk per position.\n\n"
                    "Trades that *do* have an opening stop always use their own "
                    "|entry − stop| × qty × multiplier instead of this number."
                ),
            )
            if abs(_r_unit_new - _r_unit) > 1e-9:
                set_setting("r_unit_dollars", str(_r_unit_new))
                st.rerun()
            _r_unit = _r_unit_new

        st.caption(f"Using account balance: **{fmt_price(acct_bal)}** — change in ⚙️ Settings → 💼 Trading.")
        st.divider()

        sf = trades_st.copy()
        # Instrument filter
        if st_instrument == "Stocks":
            sf = sf[sf["instrument_type"].isna() | (sf["instrument_type"] == "stock")]
        elif st_instrument == "Options":
            sf = sf[sf["instrument_type"] == "option"]
        elif st_instrument == "Futures":
            sf = sf[sf["instrument_type"] == "future"]
        # Other filters
        if st_ticker: sf = sf[sf["ticker"].isin(st_ticker)]
        if st_status == "Closed only":  sf = sf[~sf.apply(_is_open, axis=1)]
        elif st_status == "Open only":  sf = sf[sf.apply(_is_open, axis=1)]
        if st_tags:
            def _has_any_tag_st(tags_str):
                if not tags_str or pd.isna(tags_str): return False
                return any(t.strip() in st_tags for t in tags_str.split(","))
            _tag_direct_st = sf["tags"].apply(_has_any_tag_st)
            if "leg_group" in sf.columns:
                _tag_groups_st = sf.loc[
                    _tag_direct_st & sf["leg_group"].notna() & (sf["leg_group"].astype(str) != ""),
                    "leg_group",
                ].unique()
                sf = sf[_tag_direct_st | sf["leg_group"].isin(_tag_groups_st)]
            else:
                sf = sf[_tag_direct_st]
        if isinstance(st_daterange, (list, tuple)) and len(st_daterange) == 2:
            start, end = pd.Timestamp(st_daterange[0]), pd.Timestamp(st_daterange[1])
            dc   = "exit_date" if st_date_col == "Exit Date" else "entry_date"
            dcol = pd.to_datetime(sf[dc], errors="coerce")
            sf   = sf[(dcol >= start) & (dcol <= end)]

        if sf.empty:
            st.info("No trades match the current filters.")
        else:
            _sf_open = sf.apply(_is_open, axis=1)
            if "expiration" in sf.columns:
                _sf_exp     = pd.to_datetime(sf["expiration"], errors="coerce")
                _sf_expired = _sf_exp.notna() & (_sf_exp.dt.normalize() < pd.Timestamp.today().normalize())
                _sf_open    = _sf_open & ~_sf_expired
            _sf_open_rows = sf.loc[_sf_open]
            # DataFrame.apply(axis=1) on an empty frame returns a DataFrame (no
            # .unique()), so guard the no-open-trades case explicitly.
            if _sf_open_rows.empty:
                open_t_st = ()
            else:
                open_t_st = tuple(_live_ticker_series(_sf_open_rows).dropna().unique())
            ld_st      = get_live_data(open_t_st) if open_t_st else {}
            sf["_pnl"] = sf.apply(lambda r: _pnl_numeric(r, ld_st), axis=1)
            sf["_date"] = sf["exit_date"].where(sf["exit_date"].notna(), sf["entry_date"])

            # Opening risk (the "1R" denominator): what the trade stood to lose at
            # entry if the opening stop had been hit. Falls back to the fixed _r_unit
            # when no opening stop was recorded, so imported trades still get an R.
            _rk_ep   = pd.to_numeric(sf["entry_price"],  errors="coerce")
            _rk_stop = pd.to_numeric(sf["opening_stop"], errors="coerce")
            _rk_qty  = pd.to_numeric(sf["quantity"],     errors="coerce")
            _rk_mul  = pd.to_numeric(sf["multiplier"],   errors="coerce").fillna(1.0)
            sf["_risk_stop"] = ((_rk_ep - _rk_stop).abs() * _rk_qty.abs() * _rk_mul).where(
                lambda s: s > 0)
            sf["_risk"] = sf["_risk_stop"].fillna(_r_unit if _pnl_mode == "R" else np.nan)

            # Commission deduction
            if _net_comm and "commission" in sf.columns:
                sf["_pnl"] = sf["_pnl"] - sf["commission"].fillna(0)

            # Spread aggregation: collapse legs sharing a leg_group into one row
            if _agg_spreads and "leg_group" in sf.columns:
                grouped_rows = []
                has_group = sf["leg_group"].notna() & (sf["leg_group"].astype(str) != "")
                for grp, legs in sf[has_group].groupby("leg_group"):
                    if len(legs) < 2:
                        continue
                    agg_pnl  = legs["_pnl"].sum() if legs["_pnl"].notna().any() else None
                    agg_date = legs["_date"].dropna().max()
                    rep = legs.iloc[0].copy()
                    rep["_pnl"]  = agg_pnl
                    rep["_date"] = agg_date
                    # Summing stop-based risk is only valid when every leg has a stop;
                    # a partial sum would understate the spread. Otherwise the whole
                    # spread is one position risking one _r_unit — not one per leg.
                    rep["_risk_stop"] = (legs["_risk_stop"].sum()
                                         if legs["_risk_stop"].notna().all() else np.nan)
                    rep["_risk"] = (rep["_risk_stop"] if pd.notna(rep["_risk_stop"])
                                    else (_r_unit if _pnl_mode == "R" else np.nan))
                    # Merge tags from all legs so the aggregated row is fully tagged
                    _merged_tags = ", ".join(sorted({
                        t.strip()
                        for ts in legs["tags"].dropna()
                        for t in str(ts).split(",")
                        if t.strip()
                    }))
                    rep["tags"] = _merged_tags or None
                    grouped_rows.append(rep)
                if grouped_rows:
                    multi_grps = {r["leg_group"] for r in grouped_rows}
                    ungrouped  = sf[~(has_group & sf["leg_group"].isin(multi_grps))]
                    sf = pd.concat([ungrouped, pd.DataFrame(grouped_rows)], ignore_index=True)

            pnl_avail = sf.dropna(subset=["_pnl"]).copy()
            if pnl_avail.empty:
                st.info("P&L cannot be computed for the selected trades.")
            else:
                pnl_series   = pnl_avail["_pnl"].astype(float)
                dates_series = pnl_avail["_date"]
                stats        = compute_stats(tuple(pnl_series), tuple(dates_series), acct_bal)

                # ── % conversion helper ───────────────────────────────────────
                def _pct_of_trade(row, pnl_val):
                    ep   = row.get("entry_price")
                    qty  = row.get("quantity")
                    mult = float(row.get("multiplier") or 1.0)
                    base = abs(float(ep) * float(qty) * mult) if ep and qty else None
                    return (pnl_val / base * 100) if base and pnl_val is not None else None

                # Mode-dependent notices live in an always-created container for the
                # same reason as _r_unit_box above — a conditional element here would
                # shift the Total Return / Performance column blocks below it.
                _mode_msg = st.container()
                if _pnl_mode == "%":
                    pnl_avail["_pnl_disp"] = pnl_avail.apply(
                        lambda r: _pct_of_trade(r, r["_pnl"]), axis=1)
                elif _pnl_mode == "Acct. %":
                    if not acct_bal:
                        _mode_msg.warning("Set your account balance in ⚙️ Settings → 💼 Trading to use Acct. % mode.")
                    pnl_avail["_pnl_disp"] = pnl_avail["_pnl"].apply(
                        lambda v: (v / acct_bal * 100) if acct_bal and v is not None else None)
                elif _pnl_mode == "R":
                    pnl_avail["_pnl_disp"] = (pnl_avail["_pnl"].astype(float)
                                              / pnl_avail["_risk"].astype(float))
                    _n_by_stop  = int(pnl_avail["_risk_stop"].notna().sum())
                    _n_by_fixed = len(pnl_avail) - _n_by_stop
                    if _n_by_fixed and _n_by_stop:
                        _mode_msg.info(
                            f"**Mixed R basis:** {_n_by_stop} trade(s) measured against "
                            f"their own opening stop, {_n_by_fixed} against the fixed "
                            f"1R = {fmt_price(_r_unit)} (no stop recorded).", icon="ℹ️")
                    elif _n_by_fixed:
                        _mode_msg.info(
                            f"All {_n_by_fixed} trade(s) use the fixed 1R = "
                            f"{fmt_price(_r_unit)} — none have an opening stop recorded, "
                            f"so these R values are only as accurate as that assumption. "
                            f"Record an opening stop on new trades for a true per-trade R.",
                            icon="ℹ️")

                if _pnl_mode in ("%", "Acct. %", "R"):
                    _pct_series = pnl_avail["_pnl_disp"].dropna().astype(float)
                    _eff_series = _pct_series
                    if _pnl_mode == "R":
                        def _mv(v, prefix="", decimals=2):
                            return "N/A" if v is None else f"{v:,.{decimals}f}R"
                    else:
                        def _mv(v, prefix="", decimals=2):
                            return "N/A" if v is None else f"{v:,.{decimals}f}%"
                    _eff_winners = _eff_series[_eff_series > 0]
                    _eff_losers  = _eff_series[_eff_series < 0]
                    _avg_winner_v = float(_eff_winners.mean())   if not _eff_winners.empty else None
                    _avg_loser_v  = float(_eff_losers.mean())    if not _eff_losers.empty  else None
                    _med_winner_v = float(_eff_winners.median()) if not _eff_winners.empty else None
                    _med_loser_v  = float(_eff_losers.median())  if not _eff_losers.empty  else None
                    _std_winner_v = float(_eff_winners.std())    if len(_eff_winners) > 1  else None
                    _std_loser_v  = float(_eff_losers.std())     if len(_eff_losers) > 1   else None
                    _lw_v = float(_eff_winners.max()) if not _eff_winners.empty else None
                    _ll_v = float(_eff_losers.min())  if not _eff_losers.empty  else None
                else:
                    _eff_series   = pnl_series
                    _eff_winners  = _eff_series[_eff_series > 0]
                    _eff_losers   = _eff_series[_eff_series < 0]
                    _avg_winner_v = float(stats["avg_winner"]) if stats["avg_winner"] is not None else None
                    _avg_loser_v  = float(stats["avg_loser"])  if stats["avg_loser"]  is not None else None
                    _med_winner_v = float(_eff_winners.median()) if not _eff_winners.empty else None
                    _med_loser_v  = float(_eff_losers.median())  if not _eff_losers.empty  else None
                    _std_winner_v = float(stats["std_winner"]) if stats["std_winner"] is not None else None
                    _std_loser_v  = float(stats["std_loser"])  if stats["std_loser"]  is not None else None
                    _lw_v = float(pnl_series[pnl_series > 0].max()) if (pnl_series > 0).any() else None
                    _ll_v = float(pnl_series[pnl_series < 0].min()) if (pnl_series < 0).any() else None
                    def _mv(v, prefix="$", decimals=2):
                        return "N/A" if v is None else f"{prefix}{v:,.{decimals}f}"

                # ── Trimmed mean (10% each side, per group) ───────────────────
                _use_trimmed = (_mean_method == "10% Trimmed Mean")

                def _trimmed_group_mean(arr, pct=0.10):
                    if arr is None or len(arr) == 0:
                        return None
                    s = np.sort(arr)
                    n = max(1, int(len(s) * pct)) if len(s) >= 5 else 0
                    trimmed = s[n : len(s) - n] if n else s
                    return float(np.mean(trimmed)) if len(trimmed) > 0 else None

                if _use_trimmed:
                    _avg_winner_disp = _mv(_trimmed_group_mean(_eff_winners.values))
                    _avg_loser_disp  = _mv(_trimmed_group_mean(_eff_losers.values))
                else:
                    _avg_winner_disp = _mv(_avg_winner_v)
                    _avg_loser_disp  = _mv(_avg_loser_v)

                # ── EV and annualized return ──────────────────────────────────
                _n_total = len(_eff_series)
                _n_win   = int((_eff_series > 0).sum())
                _wr      = _n_win / _n_total if _n_total else 0
                _ev      = _wr * (_avg_winner_v or 0) + (1 - _wr) * (_avg_loser_v or 0) if _avg_winner_v is not None or _avg_loser_v is not None else None

                # Average days in trade (closed trades only)
                _days_held = _trade_days_held(pnl_avail)
                _avg_days  = float(_days_held.mean()) if not _days_held.empty else None
                _ann_ev    = _annualize_ev(_ev, _avg_days, _pnl_mode)

                _mode_label = {"$": "", "%": "· % returns", "Acct. %": "· Acct. % returns",
                               "R": "· R multiples (P&L ÷ risk at entry)"}.get(_pnl_mode, "")
                st.markdown(f"**{len(pnl_avail)} trade(s) in analysis**  "
                            f"{_mode_label}  "
                            f"{'· 10% trimmed mean (per group)' if _use_trimmed else ''}")

                # ── Giveback (best price → exit) ──────────────────────────────
                # Costs a price-history fetch per closed stock trade (cached a day),
                # so only the sub-pages that show it pay for it. _gb is in the same
                # unit as the P&L toggle; _gb_cap is the share of the trade's max
                # open profit that was handed back (only when there was a profit).
                if _sub in (S_SUMMARY, S_BREAKDOWN):
                    with st.spinner("Measuring giveback from price history…"):
                        pnl_avail["_peak"] = peak_prices(pnl_avail)
                    _gb_pairs = [trade_giveback(r, r["_peak"]) for _, r in pnl_avail.iterrows()]
                    pnl_avail["_gb_usd"] = [g for g, _ in _gb_pairs]
                    pnl_avail["_mop_usd"] = [m for _, m in _gb_pairs]
                    _gb_usd = pd.to_numeric(pnl_avail["_gb_usd"], errors="coerce")
                    _mop    = pd.to_numeric(pnl_avail["_mop_usd"], errors="coerce")
                    if _pnl_mode == "%":
                        pnl_avail["_gb"] = [
                            _pct_of_trade(r, g) if pd.notna(g) else None
                            for (_, r), g in zip(pnl_avail.iterrows(), _gb_usd)]
                    elif _pnl_mode == "Acct. %":
                        pnl_avail["_gb"] = _gb_usd / acct_bal * 100 if acct_bal else np.nan
                    elif _pnl_mode == "R":
                        pnl_avail["_gb"] = _gb_usd / pnl_avail["_risk"].astype(float)
                    else:
                        pnl_avail["_gb"] = _gb_usd
                    pnl_avail["_gb"] = pd.to_numeric(pnl_avail["_gb"], errors="coerce")
                    pnl_avail["_gb_cap"] = (_gb_usd / _mop * 100).where(_mop > 0)
                    # Highest open profit (peak unrealized) in the current P&L unit,
                    # mirroring the giveback conversion so the metric follows the toggle.
                    if _pnl_mode == "%":
                        pnl_avail["_mop_d"] = [
                            _pct_of_trade(r, m) if pd.notna(m) else None
                            for (_, r), m in zip(pnl_avail.iterrows(), _mop)]
                    elif _pnl_mode == "Acct. %":
                        pnl_avail["_mop_d"] = _mop / acct_bal * 100 if acct_bal else np.nan
                    elif _pnl_mode == "R":
                        pnl_avail["_mop_d"] = _mop / pnl_avail["_risk"].astype(float)
                    else:
                        pnl_avail["_mop_d"] = _mop
                    pnl_avail["_mop_d"] = pd.to_numeric(pnl_avail["_mop_d"], errors="coerce")

                def _gb_summary(df):
                    """(avg, median, % of open profit given back, n measured) for a frame.

                    The open-profit share is pooled — total $ given back over total $
                    of peak open profit, across trades that were ever green — because
                    a per-trade average is swamped by trades that peaked a few cents
                    above entry and then gave back dollars."""
                    if "_gb" not in df.columns:
                        return None, None, None, 0
                    g = df["_gb"].dropna()
                    up = pd.to_numeric(df["_mop_usd"], errors="coerce") > 0
                    mop_sum = float(pd.to_numeric(df.loc[up, "_mop_usd"]).sum())
                    gb_sum  = float(pd.to_numeric(df.loc[up, "_gb_usd"]).sum())
                    return (float(g.mean())   if not g.empty else None,
                            float(g.median()) if not g.empty else None,
                            gb_sum / mop_sum * 100 if mop_sum > 0 else None,
                            len(g))

                def _mop_summary(df):
                    """(highest, average, n measured) of max open profit for a frame,
                    in the current P&L unit.

                    Highest open P&L is the best unrealized profit each closed stock
                    trade ever showed — its best price (highest daily high for a long,
                    lowest daily low for a short) versus entry, on the full position.
                    Returns the single biggest across the frame and the average over
                    every trade that could be measured (same trades as giveback)."""
                    if "_mop_d" not in df.columns:
                        return None, None, 0
                    m = df["_mop_d"].dropna()
                    if m.empty:
                        return None, None, 0
                    return float(m.max()), float(m.mean()), len(m)

                if _sub == S_SUMMARY:
                    # ── Total Return ──────────────────────────────────────────────
                    # Total net P&L across the trades in the current filter, plus that
                    # as a % of starting capital (falls back to account balance).
                    _total_ret   = float(pnl_series.sum())
                    _start_eq    = float(settings.get("starting_equity", 0) or 0)
                    _ret_base    = _start_eq if _start_eq > 0 else acct_bal
                    _total_ret_pct = (_total_ret / _ret_base * 100) if _ret_base else None
                    _base_label  = "starting equity" if _start_eq > 0 else "account balance"
                    st.markdown("##### Total Return")
                    _tr_cols = st.columns(2)
                    _tr_cols[0].metric(
                        "Total Return ($)", fmt_price(_total_ret),
                        delta=f"{_total_ret_pct:+.2f}%" if _total_ret_pct is not None else None,
                        help="Sum of net P&L (after commission if that toggle is on) across "
                         "every trade in the current filter, including unrealized P&L on "
                         "any open trades shown.",
                    )
                    _tr_cols[1].metric(
                        "Total Return (%)",
                        f"{_total_ret_pct:,.2f}%" if _total_ret_pct is not None else "N/A",
                        help=f"Total Return ($) ÷ {_base_label} ({fmt_price(_ret_base)}). "
                         "Set your starting equity in ⚙️ Settings → 💼 Trading for a true return-on-capital figure.",
                    )

                    # ── Performance ───────────────────────────────────────────────
                    st.markdown("##### Performance")
                    _w_label = "Avg Winner" + (" (trimmed)" if _use_trimmed else "")
                    _l_label = "Avg Loser"  + (" (trimmed)" if _use_trimmed else "")
                    # Row 1: win rate + average/median for winners and losers
                    r1 = st.columns(5)
                    r1[0].metric("Win Rate", f"{_wr*100:.1f}%")
                    r1[1].metric(_w_label, _avg_winner_disp,
                                 help="10% trimmed: removes top+bottom 10% of winners before averaging." if _use_trimmed else None)
                    r1[2].metric("Median Winner", _mv(_med_winner_v),
                                 help="Middle value of all winning trades when sorted by P&L. Less sensitive to outliers than the average.")
                    r1[3].metric(_l_label, _avg_loser_disp,
                                 help="10% trimmed: removes top+bottom 10% of losers before averaging." if _use_trimmed else None)
                    r1[4].metric("Median Loser", _mv(_med_loser_v),
                                 help="Middle value of all losing trades when sorted by P&L. Less sensitive to outliers than the average.")
                    # Row 2: dispersion + extremes
                    r2 = st.columns(4)
                    r2[0].metric("Std Dev — Winners", _mv(_std_winner_v),
                                 help="How consistent your winning trades are. A low number means your winners tend to be similar in size. A high number means they're all over the place — some tiny, some huge.")
                    r2[1].metric("Std Dev — Losers",  _mv(_std_loser_v),
                                 help="How consistent your losing trades are. A low number means your losses are predictable and controlled. A high number means you occasionally take a much bigger hit than usual.")
                    r2[2].metric("Largest Winner", _mv(_lw_v),
                                 help="Best single trade result.")
                    r2[3].metric("Largest Loser",  _mv(_ll_v),
                                 help="Worst single trade result.")

                    # ── EV row ────────────────────────────────────────────────────
                    st.markdown("##### Expected Value")
                    _ev_cols = st.columns(4)
                    _ev_cols[0].metric(
                        "EV per Trade",
                        _mv(_ev) if _ev is not None else "N/A",
                        help="EV = win_rate × avg_winner + (1 − win_rate) × avg_loser",
                    )
                    _ev_cols[1].metric(
                        "Avg Days in Trade",
                        f"{_avg_days:.1f}" if _avg_days else "N/A",
                    )
                    _ev_cols[2].metric(
                        "Expected Ann. Return",
                        _mv(_ann_ev) if _ann_ev is not None else "N/A",
                        help="EV per trade × (365 ÷ avg days in trade), in calendar days — compounded in % mode. Assumes one trade at a time, back to back — a projection of your edge, not your account's return (that is the Annualized Return on 📈 Equity Curve). Open trades count as held until today; same-day trades as 1 day.",
                    )
                    _total_comm = float(pnl_avail["commission"].fillna(0).sum()) if "commission" in pnl_avail.columns else 0.0
                    _ev_cols[3].metric(
                        "Total Commission",
                        fmt_price(_total_comm),
                        help="Sum of all commissions in the filtered set.",
                    )

                    # ── Giveback ──────────────────────────────────────────────────
                    st.markdown("##### Giveback")
                    _gb_avg, _gb_med, _gb_cap_avg, _gb_n = _gb_summary(pnl_avail)
                    _gb_win = _gb_summary(pnl_avail[pnl_avail["_pnl"].astype(float) > 0])[0]
                    _gb_cols = st.columns(4)
                    _gb_cols[0].metric(
                        "Avg Giveback", _mv(_gb_avg),
                        help="Average distance from each trade's best price (highest daily high "
                         "for a long, lowest daily low for a short, between entry and exit) "
                         "to its exit price, on the full position. Daily bars, so the whole "
                         "entry and exit days count.",
                    )
                    _gb_cols[1].metric("Median Giveback", _mv(_gb_med),
                                       help="Middle giveback — less swayed by one big round trip.")
                    _gb_cols[2].metric("Avg Giveback — Winners", _mv(_gb_win),
                                       help="Giveback on trades that closed green: profit that "
                                        "was on the table and not banked.")
                    _gb_cols[3].metric(
                        "Open Profit Given Back",
                        f"{_gb_cap_avg:.1f}%" if _gb_cap_avg is not None else "N/A",
                        help="Total $ given back ÷ total $ of max open profit (best price vs "
                         "entry), over trades that were ever in profit. 0% = every trade sold "
                         "its high; 100% = on balance, every gain round-tripped to breakeven; "
                         "over 100% = the green trades closed below entry on balance.",
                    )
                    st.caption(f"Giveback measured on {_gb_n} of {len(pnl_avail)} trade(s). "
                               "Open trades, options and non-US listings are left out.")

                    # ── Highest Open P&L (peak unrealized) ─────────────────────────
                    st.markdown("##### Highest Open P&L")
                    _mop_hi, _mop_avg, _mop_n = _mop_summary(pnl_avail)
                    _mop_cols = st.columns(2)
                    _mop_cols[0].metric(
                        "Highest Open P&L", _mv(_mop_hi),
                        help="The single best unrealized profit any trade in this filter "
                         "ever showed — its best price (highest daily high for a long, "
                         "lowest daily low for a short) between entry and exit, versus "
                         "entry, on the full position.",
                    )
                    _mop_cols[1].metric(
                        "Avg Highest Open P&L", _mv(_mop_avg),
                        help="Average across trades of each trade's highest open P&L — how "
                         "much a trade was typically worth at its best point before it "
                         "was closed.",
                    )
                    st.caption(f"Peak open P&L measured on {_mop_n} of {len(pnl_avail)} "
                               "trade(s). Open trades, options and non-US listings are left out.")

                    # Performance charts — two side-by-side bar charts
                    if _avg_winner_v is not None or _avg_loser_v is not None:
                        _aw = _avg_winner_v or 0
                        _al = _avg_loser_v  or 0
                        _y_prefix = "" if _pnl_mode != "$" else "$"
                        _y_suffix = {"$": "", "R": "R"}.get(_pnl_mode, "%")
                        _y_fmt    = ".2f" if _pnl_mode != "$" else ",.0f"
                        _chart_layout = dict(
                            height=280, showlegend=False,
                            margin=dict(t=40, b=10, l=10, r=10),
                            paper_bgcolor=_CHT_BG, plot_bgcolor=_CHT_BG,
                            font=dict(color=_CHT_FONT),
                            bargap=0.55,
                            yaxis_tickprefix=_y_prefix, yaxis_ticksuffix=_y_suffix,
                            yaxis_tickformat=_y_fmt,
                            yaxis=dict(gridcolor=_CHT_GRID),
                            xaxis=dict(tickfont=dict(size=12)),
                        )

                        _ch_left, _ch_right = st.columns(2)

                        # Left: Avg Winner / Avg Loser
                        _fig_avg = go.Figure()
                        _fig_avg.add_bar(x=["Avg Winner"], y=[_aw], marker_color="#2ecc71")
                        _fig_avg.add_bar(x=["Avg Loser"],  y=[_al], marker_color="#e74c3c")
                        _fig_avg.update_layout(
                            title=f"Average Win / Loss ({_pnl_mode})",
                            **_chart_layout,
                        )
                        _ch_left.plotly_chart(_fig_avg, width='stretch', theme=None)

                        # Right: Largest Winner / Largest Loser
                        _fig_ext = go.Figure()
                        if _lw_v is not None:
                            _fig_ext.add_bar(x=["Largest Winner"], y=[_lw_v], marker_color="#27ae60")
                        if _ll_v is not None:
                            _fig_ext.add_bar(x=["Largest Loser"],  y=[_ll_v], marker_color="#c0392b")
                        _fig_ext.update_layout(
                            title=f"Largest Win / Loss ({_pnl_mode})",
                            **_chart_layout,
                        )
                        _ch_right.plotly_chart(_fig_ext, width='stretch', theme=None)

                    # Scatter plot — P&L over time, respects $ / % mode
                    if not pnl_avail.empty:
                        _sc_dates = pd.to_datetime(pnl_avail["_date"], errors="coerce")
                        if _pnl_mode != "$" and "_pnl_disp" in pnl_avail.columns:
                            _sc_unit    = "R" if _pnl_mode == "R" else "%"
                            _sc_pnl = pnl_avail["_pnl_disp"].values
                            _sc_y_label = f"P&L ({_pnl_mode})"
                            _sc_hover   = [f"{t}<br>{p:,.2f}{_sc_unit}" for t, p in zip(pnl_avail["ticker"].values, _sc_pnl)]
                            _sc_tick_sfx = _sc_unit
                            _sc_tick_pfx = ""
                            _sc_tick_fmt = ".2f"
                        else:
                            _sc_pnl     = pnl_avail["_pnl"].values
                            _sc_y_label = "P&L ($)"
                            _sc_hover   = [f"{t}<br>${p:,.2f}" for t, p in zip(pnl_avail["ticker"].values, _sc_pnl)]
                            _sc_tick_sfx = ""
                            _sc_tick_pfx = "$"
                            _sc_tick_fmt = ",.0f"

                        _sc_colors = ["#2ecc71" if v is not None and not pd.isna(v) and v >= 0
                                      else "#e74c3c" for v in _sc_pnl]
                        _sc_sizes  = [max(8, min(40, abs(float(v)) ** 0.45)) if v is not None and not pd.isna(v) else 8
                                      for v in _sc_pnl]
                        _fig_sc = go.Figure()
                        _fig_sc.add_scatter(
                            x=_sc_dates, y=_sc_pnl,
                            mode="markers",
                            marker=dict(color=_sc_colors, size=_sc_sizes, line=dict(width=0.5, color="#0d1117")),
                            text=_sc_hover,
                            hoverinfo="text+x",
                            name="Trade P&L",
                        )
                        _fig_sc.add_hline(y=0, line=dict(color="#888", dash="dot", width=1))

                        # Linear regression trend line
                        try:
                            _reg_x = np.array([d.value if hasattr(d, "value") else
                                               pd.Timestamp(d).value for d in _sc_dates])
                            _reg_y = np.array([float(v) for v in _sc_pnl], dtype=float)
                            _valid  = ~np.isnan(_reg_y) & ~np.isnan(_reg_x)
                            if _valid.sum() >= 2:
                                _m, _b = np.polyfit(_reg_x[_valid], _reg_y[_valid], 1)
                                _x_sorted = np.sort(_reg_x[_valid])
                                _reg_line  = _m * _x_sorted + _b
                                _x_dates   = pd.to_datetime(_x_sorted)
                                _fig_sc.add_scatter(
                                    x=_x_dates, y=_reg_line,
                                    mode="lines",
                                    line=dict(color="#f39c12", width=2, dash="solid"),
                                    name="Trend (linear)",
                                    hoverinfo="skip",
                                )
                        except Exception:
                            pass

                        _fig_sc.update_layout(
                            title="Trade P&L Over Time",
                            xaxis_title="Date", yaxis_title=_sc_y_label,
                            height=300, showlegend=True,
                            legend=dict(bgcolor=_CHT_LEG, font=dict(size=11, color=_CHT_LEG_FONT)),
                            margin=dict(t=36, b=10, l=10, r=10),
                            paper_bgcolor=_CHT_BG, plot_bgcolor=_CHT_BG,
                            font=dict(color=_CHT_FONT),
                            xaxis=dict(gridcolor=_CHT_GRID),
                            yaxis=dict(gridcolor=_CHT_GRID, tickprefix=_sc_tick_pfx,
                                       ticksuffix=_sc_tick_sfx, tickformat=_sc_tick_fmt),
                            hovermode="closest",
                        )
                        st.plotly_chart(_fig_sc, width='stretch', theme=None)

                    # ── P&L vs Risk ────────────────────────────────────────────────
                    # Each trade's realised/open P&L against the dollars it put at risk
                    # at entry (|entry − opening stop| × qty × mult). Trades with no
                    # opening stop recorded — every broker import — fall back to the
                    # fixed 1R so they still place on the chart. The diagonals mark
                    # whole-R reward:risk ratios: a point sitting on +1R made exactly
                    # what it risked, +2R twice as much, −1R gave back a full unit.
                    if not pnl_avail.empty:
                        _rvr_risk = pnl_avail["_risk_stop"].astype(float).fillna(_r_unit)
                        _rvr = pd.DataFrame({
                            "risk":    _rvr_risk.values,
                            "pnl":     pnl_avail["_pnl"].astype(float).values,
                            "ticker":  pnl_avail["ticker"].values,
                            "by_stop": pnl_avail["_risk_stop"].notna().values,
                        })
                        _rvr = _rvr[(_rvr["risk"] > 0) & _rvr["pnl"].notna()]
                        if not _rvr.empty:
                            _rvr["r_mult"] = _rvr["pnl"] / _rvr["risk"]
                            _rmax = float(_rvr["risk"].max())
                            _rvr_colors = ["#2ecc71" if v >= 0 else "#e74c3c"
                                           for v in _rvr["pnl"]]
                            _rvr_sizes  = [max(8, min(40, abs(float(v)) ** 0.45))
                                           for v in _rvr["pnl"]]
                            _rvr_hover  = [
                                f"{t}<br>Risk ${r:,.0f}<br>P&L ${p:,.0f}<br>{m:+,.2f}R"
                                + ("" if s else "  (assumed 1R)")
                                for t, r, p, m, s in zip(
                                    _rvr["ticker"], _rvr["risk"], _rvr["pnl"],
                                    _rvr["r_mult"], _rvr["by_stop"])
                            ]
                            _fig_rvr = go.Figure()
                            # Whole-R reward:risk diagonals across the risk range
                            for _mult, _dash, _col, _lbl in [
                                ( 2, "dot",  "#27ae60", "+2R"),
                                ( 1, "dash", "#2ecc71", "+1R"),
                                (-1, "dash", "#e74c3c", "−1R"),
                            ]:
                                _fig_rvr.add_scatter(
                                    x=[0, _rmax], y=[0, _mult * _rmax],
                                    mode="lines",
                                    line=dict(color=_col, width=1, dash=_dash),
                                    name=_lbl, hoverinfo="skip",
                                )
                            _fig_rvr.add_hline(y=0, line=dict(color="#888", dash="dot", width=1))
                            _fig_rvr.add_scatter(
                                x=_rvr["risk"], y=_rvr["pnl"],
                                mode="markers",
                                marker=dict(color=_rvr_colors, size=_rvr_sizes,
                                            line=dict(width=0.5, color="#0d1117")),
                                text=_rvr_hover, hoverinfo="text",
                                name="Trade",
                            )
                            _fig_rvr.update_layout(
                                title="P&L vs Risk",
                                xaxis_title="Risk at entry ($)", yaxis_title="P&L ($)",
                                height=320, showlegend=True,
                                legend=dict(bgcolor=_CHT_LEG,
                                            font=dict(size=11, color=_CHT_LEG_FONT)),
                                margin=dict(t=36, b=10, l=10, r=10),
                                paper_bgcolor=_CHT_BG, plot_bgcolor=_CHT_BG,
                                font=dict(color=_CHT_FONT),
                                xaxis=dict(gridcolor=_CHT_GRID, tickprefix="$",
                                           tickformat=",.0f", rangemode="tozero"),
                                yaxis=dict(gridcolor=_CHT_GRID, tickprefix="$",
                                           tickformat=",.0f"),
                                hovermode="closest",
                            )
                            st.plotly_chart(_fig_rvr, width='stretch', theme=None)
                            _n_stop    = int(_rvr["by_stop"].sum())
                            _n_assumed = len(_rvr) - _n_stop
                            if _n_assumed and _n_stop:
                                st.caption(
                                    f"Risk is |entry − opening stop| × qty for {_n_stop} "
                                    f"trade(s); the other {_n_assumed} have no stop recorded "
                                    f"and use the fixed 1R = {fmt_price(_r_unit)}. Diagonals "
                                    f"are whole-R reward:risk ratios.")
                            elif _n_assumed:
                                st.caption(
                                    f"No opening stops recorded, so every trade uses the "
                                    f"fixed 1R = {fmt_price(_r_unit)} as its risk — set it in "
                                    f"R mode above. Diagonals are whole-R reward:risk ratios.")
                            else:
                                st.caption("Risk is |entry − opening stop| × qty at entry. "
                                           "Diagonals are whole-R reward:risk ratios.")

                    st.divider()

                    # ── Risk-Adjusted Returns ─────────────────────────────────────
                    st.markdown("##### Risk-Adjusted Returns")
                    r2 = st.columns(6)
                    r2[0].metric("Sharpe Ratio",
                                 f"{stats['sharpe']:.3f}" if stats["sharpe"] is not None else "N/A",
                                 help=(
                                     "Daily-annualised: mean daily return ÷ σ daily × √252.\n\n"
                                 "**Reference ranges (long-term annualised):**\n"
                                 "- S&P 500 (SPY): 0.5 – 0.7 · Excellent for the index\n"
                                 "- Nasdaq (QQQ): 0.4 – 0.8 · Higher return, higher vol\n"
                                 "- Active traders targeting: > 1.0\n\n"
                                 "Set Account Balance in ⚙️ Settings → 💼 Trading to enable."
                                 ))
                    r2[1].metric("Sortino Ratio",
                                 f"{stats['sortino']:.3f}" if stats["sortino"] is not None else "N/A",
                                 help=(
                                     "Daily-annualised: mean daily return ÷ downside σ × √252.\n\n"
                                 "**Reference ranges:**\n"
                                 "- S&P 500 (SPY): 0.7 – 1.0\n"
                                 "- Nasdaq (QQQ): 0.6 – 1.2\n"
                                 "- Active traders targeting: > 1.5\n\n"
                                 "Set Account Balance in ⚙️ Settings → 💼 Trading to enable."
                                 ))
                    r2[2].metric("Calmar Ratio",
                                 f"{stats['calmar']:.3f}" if stats["calmar"] is not None else "N/A",
                                 help="Annualised return ÷ Max Drawdown. SPY reference: 0.3–0.6 (long-term avg). Set Account Balance in Settings → Trading to enable.")
                    r2[3].metric("VaR 95%",
                                 f"${stats['var_95']:,.2f}" if stats["var_95"] is not None else "N/A",
                                 help="Historical Value at Risk (95%): in 95% of trades your loss will not exceed this $ amount.")
                    r2[4].metric(
                        "Max Drawdown %",
                        f"{stats['max_dd_pct']:.2f}%" if stats.get("max_dd_pct") is not None else "N/A",
                        help="Peak-to-trough drawdown of cumulative trade P&L as % of account balance (account-level).",
                    )
                    r2[5].metric("Recovery Time",
                                 (f"{stats['recovery_days']} days"
                                  if stats.get("recovery_days") is not None else "Not yet recovered")
                                 if stats.get("max_dd") is not None else "N/A")
                    if not acct_bal:
                        st.warning("Account Balance is 0 — Sharpe, Sortino, and Calmar require a balance. Set it in ⚙️ Settings → 💼 Trading.", icon="⚠️")

                if _sub == S_BREAKDOWN:
                    # ── Sector breakdown pie chart ─────────────────────────────────
                    _unique_tix = list(pnl_avail["ticker"].dropna().unique())
                    if _unique_tix:
                        # Capital = cost basis at entry (|price x qty x multiplier|), the
                        # same base _pct_of_trade uses, so "% of account" here means the
                        # share of the account that sector tied up.
                        _sector_data: dict[str, dict] = {"count": {}, "pnl": {}, "capital": {}}
                        for _t in _unique_tix:
                            _sec = get_ticker_sector(_t) or "Unknown"
                            _t_rows = pnl_avail[pnl_avail["ticker"] == _t]
                            _cap = float((
                                pd.to_numeric(_t_rows["entry_price"], errors="coerce").abs()
                                * pd.to_numeric(_t_rows["quantity"], errors="coerce").abs()
                                * pd.to_numeric(_t_rows["multiplier"], errors="coerce").fillna(1.0).abs()
                            ).fillna(0).sum())
                            _sector_data["count"][_sec]   = _sector_data["count"].get(_sec, 0) + len(_t_rows)
                            _sector_data["pnl"][_sec]     = _sector_data["pnl"].get(_sec, 0.0) + float(_t_rows["_pnl"].sum())
                            _sector_data["capital"][_sec] = _sector_data["capital"].get(_sec, 0.0) + _cap

                        _PIE_MODES = ["# of Positions", "Capital $", "% of Account", "Total P&L"]
                        _pie_mode = st.radio("Sector chart by", _PIE_MODES,
                                             horizontal=True, key="st_pie_metric",
                                             label_visibility="collapsed")

                        _pie_vals_raw: dict[str, float] = {}
                        _pie_fmt = lambda v: f"{v:,.2f}"
                        _pie_skip = None
                        if _pie_mode == "# of Positions":
                            _pie_vals_raw = _sector_data["count"]
                            _pie_fmt = lambda v: f"{v:,.0f}"
                        elif _pie_mode == "Capital $":
                            _pie_vals_raw = _sector_data["capital"]
                            _pie_fmt = lambda v: f"${v:,.2f}"
                        elif _pie_mode == "% of Account":
                            if acct_bal:
                                _pie_vals_raw = {k: v / acct_bal * 100
                                                 for k, v in _sector_data["capital"].items()}
                                _pie_fmt = lambda v: f"{v:,.2f}%"
                            else:
                                _pie_skip = ("Set your account balance in ⚙️ Settings → 💼 Trading to chart "
                                         "sector capital as a % of the account.")
                        else:
                            _pie_vals_raw = _sector_data["pnl"]
                            _pie_fmt = lambda v: f"${v:,.2f}"

                        if _pie_skip:
                            st.info(_pie_skip, icon="ℹ️")
                        else:
                            # A pie can only render positive magnitudes — losing sectors
                            # (and zero-capital rows) drop out, so say so rather than
                            # silently showing a partial breakdown.
                            _pie_vals = {k: v for k, v in _pie_vals_raw.items() if v > 0}
                            _pie_dropped = [k for k in _pie_vals_raw if k not in _pie_vals]
                            if _pie_vals:
                                _pie_total = sum(_pie_vals.values())
                                _fig_pie = go.Figure(go.Pie(
                                    labels=list(_pie_vals.keys()),
                                    values=list(_pie_vals.values()),
                                    customdata=[[_pie_fmt(v)] for v in _pie_vals.values()],
                                    hole=0.42,
                                    textinfo="label+percent",
                                    hovertemplate=("%{label}<br>" + _pie_mode
                                                   + ": %{customdata[0]}<br>"
                                               "Share of shown: %{percent}<extra></extra>"),
                                ))
                                _fig_pie.update_layout(
                                    title=f"Sector Breakdown — {_pie_mode}",
                                    height=340, showlegend=True,
                                    margin=dict(t=40, b=10, l=10, r=10),
                                    paper_bgcolor=_CHT_BG,
                                    font=dict(color=_CHT_FONT),
                                    legend=dict(bgcolor=_CHT_LEG),
                                    annotations=[dict(
                                        text=f"<b>{_pie_fmt(_pie_total)}</b><br>total",
                                        x=0.5, y=0.5, showarrow=False,
                                        font=dict(size=13, color=_CHT_FONT),
                                    )],
                                )
                                st.plotly_chart(_fig_pie, width='stretch', theme=None)
                                if _pie_dropped:
                                    st.caption(
                                        "Not shown (zero or negative in this mode): "
                                        + ", ".join(sorted(_pie_dropped))
                                    )
                            else:
                                # Escape the "$" in "Capital $" — st.info renders markdown
                                # and a bare $ can start a LaTeX span.
                                st.info(f"No sector has a positive "
                                    f"{_pie_mode.replace('$', chr(92) + '$')} value to chart.",
                                        icon="ℹ️")

                if _sub == S_BENCH:
                    # ── Rolling Sharpe / Sortino chart ────────────────────────────
                    if len(pnl_series) >= 25:
                        _window = 20
                        _rets   = (pnl_series / acct_bal).values if acct_bal else None
                        if _rets is not None:
                            _roll_sh, _roll_so, _roll_idx = [], [], []
                            for _i in range(_window, len(_rets) + 1):
                                _w = _rets[_i - _window : _i]
                                _mr  = float(np.mean(_w))
                                _std = float(np.std(_w, ddof=1)) if len(_w) > 1 else 0
                                _neg = _w[_w < 0]
                                _sd  = float(np.std(_neg, ddof=1)) if len(_neg) > 1 else 0
                                _roll_sh.append(_mr / _std  if _std  > 0 else float("nan"))
                                _roll_so.append(_mr / _sd   if _sd   > 0 else float("nan"))
                                _roll_idx.append(_i)
                            _fig_roll = go.Figure()
                            _fig_roll.add_scatter(x=_roll_idx, y=_roll_sh, name="Your Sharpe",
                                                  line=dict(color="#3498db", width=2.5))
                            _fig_roll.add_scatter(x=_roll_idx, y=_roll_so, name="Your Sortino",
                                                  line=dict(color="#e67e22", width=2.5))

                            # SPY / QQQ long-run reference bands
                            _bm_start_rs = str(dates_series.min())[:10] if len(dates_series) else None
                            _bm_end_rs   = str(dates_series.max())[:10] if len(dates_series) else None
                            if _bm_start_rs and _bm_end_rs and _bm_start_rs != _bm_end_rs:
                                for _bm_sym, _sh_col, _so_col in [
                                    ("SPY", "rgba(46,204,113,0.55)", "rgba(46,204,113,0.25)"),
                                    ("QQQ", "rgba(155,89,182,0.55)", "rgba(155,89,182,0.25)"),
                                ]:
                                    _bm_s = compute_benchmark_stats(_bm_sym, _bm_start_rs, _bm_end_rs)
                                    if _bm_s:
                                        _bm_sh_val = _bm_s.get("sharpe")
                                        _bm_so_val = _bm_s.get("sortino")
                                        if _bm_sh_val and not np.isnan(_bm_sh_val):
                                            _fig_roll.add_hline(
                                                y=_bm_sh_val, line=dict(color=_sh_col, dash="dash", width=1.5),
                                                annotation_text=f"{_bm_sym} Sharpe {_bm_sh_val:.2f}",
                                                annotation_position="right",
                                                annotation=dict(font_size=10, font_color=_sh_col),
                                            )
                                        if _bm_so_val and not np.isnan(_bm_so_val):
                                            _fig_roll.add_hline(
                                                y=_bm_so_val, line=dict(color=_so_col, dash="dot", width=1.5),
                                                annotation_text=f"{_bm_sym} Sortino {_bm_so_val:.2f}",
                                                annotation_position="right",
                                                annotation=dict(font_size=10, font_color=_so_col),
                                            )

                            _fig_roll.add_hline(y=0, line=dict(color="#888", dash="dot"))
                            _fig_roll.update_layout(
                                title=f"Rolling Sharpe & Sortino ({_window}-trade window) vs SPY / QQQ",
                                xaxis_title="Trade #", yaxis_title="Ratio",
                                height=340, hovermode="x unified",
                                margin=dict(t=50, b=10),
                                paper_bgcolor=_CHT_BG, plot_bgcolor=_CHT_BG,
                                font=dict(color=_CHT_FONT),
                                xaxis=dict(gridcolor=_CHT_GRID),
                                yaxis=dict(gridcolor=_CHT_GRID),
                                legend=dict(bgcolor=_CHT_LEG),
                            )
                            st.plotly_chart(_fig_roll, width='stretch', theme=None)
                            st.caption(
                                "Dashed lines = SPY (green) & QQQ (purple) Sharpe/Sortino over the same period. "
                            "Your rolling ratios beat the benchmark when above the reference lines."
                            )

                    # ── Benchmark comparison ───────────────────────────────────────
                    st.markdown("##### Benchmark Comparison (SPY / QQQ / IWM / LQD / JNK)")
                    with st.container():
                        _bm_start = str(dates_series.min())[:10] if len(dates_series) else None
                        _bm_end   = str(dates_series.max())[:10] if len(dates_series) else None
                        if _bm_start and _bm_end and _bm_start != _bm_end:
                            _bm_rows = []
                            for _bm in ["SPY", "QQQ", "IWM", "LQD", "JNK"]:
                                _bm_s = compute_benchmark_stats(_bm, _bm_start, _bm_end)
                                if _bm_s:
                                    _bm_rows.append({
                                        "Benchmark": _bm,
                                        "Sharpe (ann.)":  f"{_bm_s['sharpe']:.3f}"  if not np.isnan(_bm_s.get("sharpe",  float("nan"))) else "N/A",
                                        "Sortino (ann.)": f"{_bm_s['sortino']:.3f}" if not np.isnan(_bm_s.get("sortino", float("nan"))) else "N/A",
                                        "Calmar (ann.)":  f"{_bm_s['calmar']:.3f}"  if not np.isnan(_bm_s.get("calmar",  float("nan"))) else "N/A",
                                        "Max DD %":       f"{_bm_s['max_dd_pct']:.1f}%" if "max_dd_pct" in _bm_s else "N/A",
                                    })
                            # Add your own row
                            _my_sharpe  = f"{stats['sharpe']:.3f}"  if stats.get("sharpe")  is not None else "N/A"
                            _my_sortino = f"{stats['sortino']:.3f}" if stats.get("sortino") is not None else "N/A"
                            _my_calmar  = f"{stats['calmar']:.3f}"  if stats.get("calmar")  is not None else "N/A"
                            _my_mdd     = f"{stats['max_dd'] / acct_bal * 100:.1f}%" if stats.get("max_dd") and acct_bal else "N/A"
                            _bm_rows.insert(0, {
                                "Benchmark": "📋 Your Trades",
                                "Sharpe (ann.)":  _my_sharpe,
                                "Sortino (ann.)": _my_sortino,
                                "Calmar (ann.)":  _my_calmar,
                                "Max DD %":       _my_mdd,
                            })
                            st.dataframe(pd.DataFrame(_bm_rows), width='stretch', hide_index=True)
                            st.caption("All metrics are daily-annualised (same basis as benchmarks).")
                        else:
                            st.info("Select a date range in the filters above to enable benchmark comparison.")

                if _sub == S_BREAKDOWN:
                    # ── Tag comparison table ──────────────────────────────────────
                    st.divider()
                    st.markdown("##### Tag Comparison")
                    _cmp_tag_names = sorted({
                        t.strip()
                        for ts in pnl_avail["tags"].dropna()
                        for t in str(ts).split(",")
                        if t.strip()
                    })
                    if _cmp_tag_names:
                        _cmp_rows = []
                        for _tname in _cmp_tag_names:
                            _t_mask = pnl_avail["tags"].apply(
                                lambda ts, tn=_tname: bool(ts) and not pd.isna(ts)
                                and any(x.strip() == tn for x in str(ts).split(","))
                            )
                            _t_df = pnl_avail[_t_mask]
                            if _t_df.empty:
                                continue
                            _t_raw = _t_df["_pnl"].astype(float)
                            if _pnl_mode in ("%", "Acct. %", "R") and "_pnl_disp" in _t_df.columns:
                                _t_eff = _t_df["_pnl_disp"].astype(float)
                            else:
                                _t_eff = _t_raw
                            _t_pos = _t_eff[_t_raw > 0]
                            _t_neg = _t_eff[_t_raw < 0]
                            _t_n  = len(_t_raw)
                            _t_nw = int((_t_raw > 0).sum())
                            _t_wr = _t_nw / _t_n if _t_n else 0
                            _t_aw = (_trimmed_group_mean(_t_pos.values) if _use_trimmed
                                     else float(_t_pos.mean()) if not _t_pos.empty else None)
                            _t_al = (_trimmed_group_mean(_t_neg.values) if _use_trimmed
                                     else float(_t_neg.mean()) if not _t_neg.empty else None)
                            _t_mw = float(_t_pos.median()) if not _t_pos.empty else None
                            _t_ml = float(_t_neg.median()) if not _t_neg.empty else None
                            _t_lw = float(_t_pos.max())    if not _t_pos.empty else None
                            _t_ll = float(_t_neg.min())    if not _t_neg.empty else None
                            _t_ev = (
                                _t_wr * (_t_aw or 0) + (1 - _t_wr) * (_t_al or 0)
                                if _t_aw is not None or _t_al is not None else None
                            )
                            _t_days = _trade_days_held(_t_df)
                            _t_avg_days_v = float(_t_days.mean()) if not _t_days.empty else None
                            _t_ann_ev     = _annualize_ev(_t_ev, _t_avg_days_v, _pnl_mode)
                            _t_total_raw  = float(_t_raw.sum())
                            _t_gb, _, _t_gb_cap, _ = _gb_summary(_t_df)
                            _t_mop_hi, _t_mop_avg, _ = _mop_summary(_t_df)
                            _cmp_rows.append({
                                "Tag":             _tname,
                                "Trades":          _t_n,
                                "Win Rate":        f"{_t_wr*100:.1f}%",
                                "Avg Winner":      _mv(_t_aw),
                                "Avg Loser":       _mv(_t_al),
                                "Highest Open P&L":     _mv(_t_mop_hi),
                                "Avg Highest Open P&L": _mv(_t_mop_avg),
                                "Avg Giveback":    _mv(_t_gb),
                                "Open Profit Given Back": (f"{_t_gb_cap:.1f}%"
                                                           if _t_gb_cap is not None else "N/A"),
                                "Median Winner":   _mv(_t_mw),
                                "Median Loser":    _mv(_t_ml),
                                "Largest Winner":  _mv(_t_lw),
                                "Largest Loser":   _mv(_t_ll),
                                "EV / Trade":      _mv(_t_ev) if _t_ev is not None else "N/A",
                                "Avg Days":        f"{_t_avg_days_v:.1f}" if _t_avg_days_v else "N/A",
                                "Ann. Return":     _mv(_t_ann_ev) if _t_ann_ev is not None else "N/A",
                                "Total P&L ($)":   fmt_price(_t_total_raw),
                                # raw numeric for styling only — excluded from display
                                "_ev_raw":         _t_ev,
                                "_pnl_raw":        _t_total_raw,
                                "_ann_raw":        _t_ann_ev,
                            })
                        if _cmp_rows:
                            _cmp_df = pd.DataFrame(_cmp_rows)
                            _style_cols = ["EV / Trade", "Ann. Return", "Total P&L ($)"]
                            _raw_map    = {
                                "EV / Trade":    "_ev_raw",
                                "Ann. Return":   "_ann_raw",
                                "Total P&L ($)": "_pnl_raw",
                            }

                            def _cmp_color(col_name):
                                raw_col = _raw_map[col_name]
                                def _styler(val):
                                    row_idx = _cmp_df.index[_cmp_df[col_name] == val]
                                    if row_idx.empty:
                                        return ""
                                    raw = _cmp_df.loc[row_idx[0], raw_col]
                                    if raw is None or pd.isna(raw):
                                        return ""
                                    return "color: #27ae60; font-weight: 600" if raw > 0 else (
                                        "color: #e74c3c; font-weight: 600" if raw < 0 else ""
                                    )
                                return _styler

                            _display_df = _cmp_df.drop(columns=["_ev_raw", "_pnl_raw", "_ann_raw"])
                            _styled = _display_df.style
                            for _sc in _style_cols:
                                if _sc in _display_df.columns:
                                    _styled = _styled.map(_cmp_color(_sc), subset=[_sc])
                            st.dataframe(_styled, hide_index=True, width='stretch')
                        else:
                            st.info("No tagged trades in the current filter.")
                    else:
                        st.info("No tagged trades in the current filter.")

                    # ── Giveback by trade ─────────────────────────────────────────
                    st.divider()
                    st.markdown("##### Giveback by Trade")
                    _gbt = pnl_avail[pnl_avail["_gb"].notna()].sort_values("_gb", ascending=False)
                    if _gbt.empty:
                        st.info("No closed stock trades with price history in the current filter.")
                    else:
                        st.dataframe(pd.DataFrame({
                            "Exit Date":   [fmt_date(d, date_fmt) for d in _gbt["exit_date"]],
                            "Ticker":      _gbt["ticker"].values,
                            "Side":        (_gbt["side"].fillna("long").astype(str).str.title().values
                                            if "side" in _gbt.columns else "Long"),
                            "Tags":        _gbt["tags"].fillna("").values,
                            "Entry":       [fmt_price(v) for v in _gbt["entry_price"]],
                            "Best Price":  [fmt_price(v) for v in _gbt["_peak"]],
                            "Highest Open P&L": [_mv(v) if pd.notna(v) else "—"
                                                 for v in _gbt["_mop_d"]],
                            "Exit":        [fmt_price(v) for v in _gbt["exit_price"]],
                            "P&L":         [_mv(v) for v in (_gbt["_pnl_disp"] if "_pnl_disp" in _gbt.columns
                                                             else _gbt["_pnl"])],
                            "Giveback":    [_mv(v) for v in _gbt["_gb"]],
                            "Open Profit Given Back": [f"{v:.1f}%" if pd.notna(v) else "—"
                                                       for v in _gbt["_gb_cap"]],
                        }), hide_index=True, width='stretch')


# ════════════════════════════════════════════════════════════════════════════════
# PAGE — TAGS
# ════════════════════════════════════════════════════════════════════════════════

if _sub == S_TAGS:
    tag_list = _cached_load_tags(st.session_state["_v_tags"])


    # ── Clear All button ──────────────────────────────────────────────────────
    _tag_tab_manage, _tag_tab_bulk = st.tabs(["🏷️  Manage Tags", "📋  Bulk Tag Editor"])

    # ── Tab 1: Manage Tags (existing behaviour) ───────────────────────────────
    with _tag_tab_manage:
        if tag_list:
            _clr_col, _ = st.columns([1, 4])
            with _clr_col:
                with st.popover("🗑️  Clear All Tags", width='stretch'):
                    st.warning("This will permanently delete **all tags** and remove them from all trades.", icon="⚠️")
                    if st.button("Yes, delete all tags", type="primary", width='stretch', key="confirm_clear_tags"):
                        clear_all_tags()
                        st.rerun()

        if tag_list:
            st.markdown("#### Existing Tags")
            for tag in tag_list:
                editing = st.session_state.get(f"_edit_tag_{tag['id']}", False)
                if editing:
                    with st.form(key=f"edit_tag_form_{tag['id']}"):
                        ef1, ef2 = st.columns([2, 3])
                        edited_name = ef1.text_input("Name", value=tag["name"], key=f"et_name_{tag['id']}")
                        edited_desc = ef2.text_input("Description", value=tag["description"] or "", key=f"et_desc_{tag['id']}")
                        sb1, sb2 = st.columns(2)
                        if sb1.form_submit_button("Save", type="primary", use_container_width=True):
                            if edited_name.strip():
                                update_tag(tag["id"], edited_name, edited_desc)
                                st.session_state[f"_edit_tag_{tag['id']}"] = False
                                st.rerun()
                            else:
                                st.error("Name is required.")
                        if sb2.form_submit_button("Cancel", use_container_width=True):
                            st.session_state[f"_edit_tag_{tag['id']}"] = False
                            st.rerun()
                else:
                    tc1, tc2, tc3 = st.columns([5, 1, 1])
                    tc1.markdown(f"**{tag['name']}**  \n{tag['description'] or ''}")
                    if tc2.button("✎", key=f"edit_tag_{tag['id']}", help="Edit tag"):
                        st.session_state[f"_edit_tag_{tag['id']}"] = True
                        st.rerun()
                    with tc3.popover("✕", help="Delete tag"):
                        st.warning(f"Delete **{tag['name']}**? It will be removed from all trades.", icon="⚠️")
                        if st.button("Yes, delete", type="primary",
                                     key=f"confirm_del_tag_{tag['id']}", width='stretch'):
                            delete_tag(tag["id"])
                            st.rerun()
            st.divider()
        else:
            st.info("No tags yet.")

        st.markdown("#### Add New Tag")
        with st.form("add_tag", clear_on_submit=True):
            new_tag_name = st.text_input("Name", placeholder="e.g. Breakout")
            new_tag_desc = st.text_area("Description", placeholder="e.g. Range breakout momentum plays", height=80)
            if st.form_submit_button("Add Tag", width='stretch'):
                if new_tag_name.strip():
                    add_tag(new_tag_name, new_tag_desc)
                    st.rerun()
                else:
                    st.error("Name is required.")

    # ── Tab 2: Bulk Tag Editor ────────────────────────────────────────────────
    with _tag_tab_bulk:
        if not tag_list:
            st.info("No tags defined yet — add tags on the **Manage Tags** tab first.")
        else:
            st.caption(
                "Toggle checkboxes to add or remove tags across many trades at once. "
                "Nothing is saved until you click **Save Changes**."
            )

            # Filters
            _be_f1, _be_f2, _be_f3 = st.columns([1, 2, 2])
            _be_status  = _be_f1.selectbox("Status", ["All", "Open", "Closed"], key="be_status")
            _be_ticker  = _be_f2.text_input("Ticker", placeholder="Filter by ticker…", key="be_ticker").strip().upper()
            _be_tag_sel = _be_f3.selectbox(
                "Show only trades tagged with…",
                ["(all trades)"] + [t["name"] for t in tag_list],
                key="be_tag_filter",
            )
            _be_untagged_only = st.checkbox("Untagged trades only", key="be_untagged_only", value=False)

            # Load + filter
            _be_all = _cached_load_trades(st.session_state["_v_trades"]).copy()
            _be_all = _be_all.reset_index(drop=True)

            if _be_status == "Open":
                _be_all = _be_all[_be_all.apply(_is_open, axis=1)].reset_index(drop=True)
            elif _be_status == "Closed":
                _be_all = _be_all[~_be_all.apply(_is_open, axis=1)].reset_index(drop=True)

            if _be_ticker:
                _be_all = _be_all[_be_all["ticker"].str.upper() == _be_ticker].reset_index(drop=True)

            # Tag-presence filter: read trade_tags once
            with get_connection() as _be_conn:
                _be_tt_rows = _be_conn.execute("SELECT trade_id, tag_id FROM trade_tags").fetchall()
            _be_all_tt: dict = {}
            for _r in _be_tt_rows:
                _be_all_tt.setdefault(_r[0], set()).add(_r[1])

            if _be_untagged_only:
                # A spread is "untagged" when none of its legs have any tag
                def _is_untagged(tid):
                    return not _be_all_tt.get(tid)
                _be_direct_untag = _be_all["id"].map(_is_untagged)
                if "leg_group" in _be_all.columns:
                    # For spreads: include all legs only when ALL legs are untagged
                    _be_tagged_grps = _be_all.loc[
                        ~_be_direct_untag & _be_all["leg_group"].notna() & (_be_all["leg_group"].astype(str) != ""),
                        "leg_group",
                    ].unique()
                    _be_all = _be_all[
                        _be_direct_untag & ~_be_all["leg_group"].isin(_be_tagged_grps)
                    ].reset_index(drop=True)
                else:
                    _be_all = _be_all[_be_direct_untag].reset_index(drop=True)

            if _be_tag_sel != "(all trades)":
                _be_filter_tag_id = next((t["id"] for t in tag_list if t["name"] == _be_tag_sel), None)
                if _be_filter_tag_id:
                    _be_direct = _be_all["id"].map(lambda tid: _be_filter_tag_id in _be_all_tt.get(tid, set()))
                    if "leg_group" in _be_all.columns:
                        _be_matched_grps = _be_all.loc[
                            _be_direct & _be_all["leg_group"].notna() & (_be_all["leg_group"].astype(str) != ""),
                            "leg_group",
                        ].unique()
                        _be_all = _be_all[_be_direct | _be_all["leg_group"].isin(_be_matched_grps)].reset_index(drop=True)
                    else:
                        _be_all = _be_all[_be_direct].reset_index(drop=True)

            if _be_all.empty:
                st.info("No trades match the current filters.")
            else:
                # Build display rows, collapsing spread legs into a single row per group
                _has_lg = "leg_group" in _be_all.columns
                # Pre-build group map so the loop never does per-row filtering
                _be_grp_map: dict[str, pd.DataFrame] = {}
                if _has_lg:
                    for _gk, _gdf in _be_all.groupby("leg_group", dropna=True):
                        _be_grp_map[str(_gk)] = _gdf

                _be_trade_id_groups: list[list[int]] = []  # one list of IDs per display row
                _be_rows = []
                _seen_groups: set = set()

                for _, _r in _be_all.iterrows():
                    _lg_raw = _r.get("leg_group") if _has_lg else None
                    _lg = str(_lg_raw).strip() if (_lg_raw is not None and not pd.isna(_lg_raw)) else ""
                    if _lg and _lg in _be_grp_map and _lg not in _seen_groups:
                        _seen_groups.add(_lg)
                        _legs    = _be_grp_map[_lg]
                        _leg_ids = _legs["id"].tolist()
                        _stype   = str(_legs.iloc[0].get("spread_type") or "").strip()
                        _tickers = "/".join(dict.fromkeys(_legs["ticker"].dropna().tolist()))
                        _row = {
                            "Date":   str(_legs["entry_date"].dropna().min() or ""),
                            "Ticker": _tickers,
                            "Type":   "Spread",
                            "Status": "Open" if any(_legs.apply(_is_open, axis=1)) else "Closed",
                            "Detail": _stype if _stype else f"{len(_legs)}-leg",
                        }
                        # Checkbox = True only when ALL legs carry the tag (consistent state)
                        _tset_inter = set.intersection(*[_be_all_tt.get(_lid, set()) for _lid in _leg_ids])
                        for _t in tag_list:
                            _row[_t["name"]] = _t["id"] in _tset_inter
                        _be_trade_id_groups.append(_leg_ids)
                        _be_rows.append(_row)
                    elif not _lg:
                        _tid_s = _r["id"]
                        _itype = str(_r.get("instrument_type") or "stock").lower()
                        _detail = ""
                        if _itype == "option":
                            _exp  = str(_r.get("expiration") or "")
                            _strk = _r.get("strike")
                            _ot   = str(_r.get("option_type") or "").upper()[:1]
                            _detail = f"{_exp} ${_strk:.0f}{_ot}" if _strk else _exp
                        _row = {
                            "Date":   str(_r.get("entry_date") or ""),
                            "Ticker": _r["ticker"],
                            "Type":   {"stock": "Stock", "option": "Option", "future": "Future"}.get(_itype, "Stock"),
                            "Status": "Open" if _is_open(_r) else "Closed",
                            "Detail": _detail,
                        }
                        for _t in tag_list:
                            _row[_t["name"]] = _t["id"] in _be_all_tt.get(_tid_s, set())
                        _be_trade_id_groups.append([_tid_s])
                        _be_rows.append(_row)
                    # else: already emitted this leg_group — skip

                _be_display = pd.DataFrame(_be_rows)
                _n_spreads  = sum(1 for g in _be_trade_id_groups if len(g) > 1)
                _be_caption = f"{len(_be_rows)} entr{'ies' if len(_be_rows) != 1 else 'y'} shown"
                if _n_spreads:
                    _be_caption += f" ({_n_spreads} spread{'s' if _n_spreads != 1 else ''} collapsed — tags apply to all legs)"
                st.caption(_be_caption + ".")

                # Freeze Date + Ticker to the left so the row stays identifiable
                # while scrolling right through many tag columns.
                _be_id_cols = ["Date", "Ticker", "Type", "Status", "Detail"]
                _be_pinned_cols = ["Date", "Ticker"]
                # Keyed container → DOM gets a `.st-key-be_grid_box` class we can
                # target from JS to scope the drag-select guard to this table only.
                with st.container(key="be_grid_box"):
                    _be_edited = st.data_editor(
                        _be_display,
                        use_container_width=True,
                        hide_index=True,
                        disabled=_be_id_cols,
                        column_config={
                            **{
                                _c: st.column_config.Column(_c, pinned=True)
                                for _c in _be_pinned_cols
                            },
                            **{
                                _t["name"]: st.column_config.CheckboxColumn(_t["name"], default=False)
                                for _t in tag_list
                            },
                        },
                        key=f"bulk_tag_editor_{_be_status}_{_be_ticker}_{_be_tag_sel}",
                    )

                # Disable click-drag range selection in the editor above while
                # keeping wheel/scrollbar scrolling and single-click toggles.
                # glide-data-grid exposes no Streamlit option for this, so we
                # swallow mouse-drag pointermove events inside the grid's
                # container (capture phase, before the grid's own handlers).
                st.iframe("""
<script>
(function(){
    var pwin = window.parent, doc = pwin.document;
    if (pwin.__beGridDragGuard) return;   // attach once per page session
    pwin.__beGridDragGuard = true;
    doc.addEventListener('pointermove', function(e){
        if (e.pointerType && e.pointerType !== 'mouse') return;  // keep touch scroll
        if (!e.buttons) return;                                  // only while dragging
        var t = e.target;
        if (t && t.closest && t.closest('.st-key-be_grid_box')) {
            e.stopPropagation();
        }
    }, true);
})();
</script>
""", height=1)  # JS-only injector

                if st.button("💾  Save Changes", type="primary", key="be_save"):
                    with st.spinner("Saving…"):
                        _be_changes = 0
                        for _ri, _erow in _be_edited.iterrows():
                            for _tid in _be_trade_id_groups[_ri]:
                                _cur = _be_all_tt.get(_tid, set())
                                for _t in tag_list:
                                    _was = _t["id"] in _cur
                                    _now = bool(_erow.get(_t["name"], False))
                                    if _was and not _now:
                                        remove_tag_from_trade(_tid, _t["id"])
                                        _be_changes += 1
                                    elif not _was and _now:
                                        add_tag_to_trade(_tid, _t["id"])
                                        _be_changes += 1
                        _cached_load_trades.clear()
                        _bust("_v_trades")
                    if _be_changes:
                        st.toast(f"Saved — {_be_changes} tag assignment(s) updated.", icon="✅")
                        st.rerun()
                    else:
                        st.info("No changes detected.")


# ════════════════════════════════════════════════════════════════════════════════
# PAGE — BROKER SYNC
# ════════════════════════════════════════════════════════════════════════════════

if _sub in (S_BROKERS, S_HEALTH):
    # Data Health's reconcile offers the selected broker as a position source.
    _cur_broker = settings.get("broker", "ib")

    if _sub == S_BROKERS:
        # ── Demo mode warning ─────────────────────────────────────────────────────
        if is_demo:
            st.warning(
                "📴 **Offline Mode** — Broker auto-sync and auto-connect are disabled. "
            "Manual button actions below still work. Switch to **Connected to Broker** mode in ⚙️ Settings → ☁️ Data & Sync to enable auto-sync.",
                icon="ℹ️",
            )

        # ── Broker selector ───────────────────────────────────────────────────────
        st.markdown("#### Select Broker")
        _cur_broker = settings.get("broker", "ib")
        _bc1, _bc2, _bc3 = st.columns(3)
        _ib_selected = _bc1.button(
            "✅  Interactive Brokers" if _cur_broker == "ib" else "Interactive Brokers",
            width='stretch',
            type="primary" if _cur_broker == "ib" else "secondary",
            key="broker_ib_btn",
        )
        _schwab_selected = _bc2.button(
            "✅  Charles Schwab" if _cur_broker == "schwab" else "Charles Schwab",
            width='stretch',
            type="primary" if _cur_broker == "schwab" else "secondary",
            key="broker_schwab_btn",
        )
        _fidelity_selected = _bc3.button(
            "✅  Fidelity" if _cur_broker == "fidelity" else "Fidelity",
            width='stretch',
            type="primary" if _cur_broker == "fidelity" else "secondary",
            key="broker_fidelity_btn",
            help="Import a Fidelity statement PDF (trades, balances, deposits, withdrawals).",
        )

        if _ib_selected and _cur_broker != "ib":
            set_setting("broker", "ib")
            st.rerun()
        if _schwab_selected and _cur_broker != "schwab":
            set_setting("broker", "schwab")
            st.rerun()
        if _fidelity_selected and _cur_broker != "fidelity":
            set_setting("broker", "fidelity")
            st.rerun()

        if _cur_broker == "ib":
            # Show connection status badge
            _conn_status = st.session_state.get("_ib_connected")
            if _conn_status is True:
                st.success(f"Connected — {st.session_state.get('_ib_connect_msg', 'IB TWS/Gateway reachable')}")
            elif _conn_status is False:
                st.error(f"Not connected — {st.session_state.get('_ib_connect_msg', 'Could not reach IB TWS/Gateway')}")

            # ── How-to-connect explainer (auto-opens when not connected) ──────────
            with st.expander("🛟  How to connect — step by step", expanded=(_conn_status is False)):
                st.success(
                    "**Your information stays private.** Trade Log talks only to the TWS / "
                "IB Gateway program **already running on this same computer**, over the "
                "local address `127.0.0.1` (\"localhost\"). Nothing is sent over the "
                "internet, and Trade Log never sees your IB username or password — it "
                "just reads data from the session you've already logged into. The "
                "connection is **read-only**: it cannot place trades or move money.",
                    icon="🔒",
                )
                st.markdown(
                    "Follow these steps once. Most people are connected in under two minutes:\n\n"
                "**1. Open TWS or IB Gateway and log in.**  \n"
                "It must be running on *this* computer at the same time as Trade Log. "
                "*(This is the program Trade Log will talk to.)*\n\n"
                "**2. Turn on the API.**  \n"
                "In **TWS**: *Edit → Global Configuration → API → Settings*. "
                "In **IB Gateway**: *Configure → Settings → API → Settings*. "
                "Tick **“Enable ActiveX and Socket Clients.”** "
                "*(This lets a program on your own machine read data — it's off by default.)*\n\n"
                "**3. Confirm the Socket Port** shown on that same screen, and make sure "
                "it matches the **Port** field below:\n"
                "- `7497` — TWS paper (practice) account\n"
                "- `7496` — TWS live account\n"
                "- `4002` — IB Gateway paper account\n"
                "- `4001` — IB Gateway live account\n\n"
                "*(The port is just the “channel number” the two programs use to talk on "
                "your computer.)*\n\n"
                "**4. (Recommended) Allow localhost.**  \n"
                "Leave **“Allow connections from localhost only”** ticked, and optionally "
                "add `127.0.0.1` to **Trusted IPs**. "
                "*(This keeps the door open only to programs on your own machine, and "
                "skips the “accept connection?” popup each time.)*\n\n"
                "**5. Set the fields below** and click **🔌 Test Connection**:\n"
                "- **Host:** `127.0.0.1`  *(your own computer)*\n"
                "- **Port:** the number from step 3\n"
                "- **Client ID:** any unused number — `1` is fine "
                "*(just a label so TWS can tell apps apart)*\n\n"
                "**6. Approve the connection if asked.**  \n"
                "The very first time, TWS may pop up **“Accept incoming connection?”** — "
                "click **Yes / Allow**. *(That's TWS confirming you trust this app — you do.)*"
                )
                st.info(
                    "Still seeing *“Not connected”*? The usual culprits: TWS/Gateway isn't "
                "running, the **Port** here doesn't match the one in TWS, the API "
                "checkbox in step 2 isn't ticked, or a TWS popup is waiting for you to "
                "click **Yes**. No Interactive Brokers account? You can ignore this "
                "whole section and log trades manually.",
                    icon="💡",
                )

            st.divider()

            if not _ib_mod.is_available():
                st.warning("ib_insync is not installed. Run `pip install ib_insync nest_asyncio` then restart the app.")
                st.info("Flex Query (HTTP-based) does not require ib_insync and will still work below.")

            # ── IB Connection Settings ────────────────────────────────────────────────
            st.markdown("#### Connection Settings")
            bs_ib_host        = settings.get("ib_host",              "127.0.0.1")
            bs_ib_port        = int(settings.get("ib_port",          "7497") or 7497)
            bs_ib_cid         = int(settings.get("ib_client_id",     "1")    or 1)
            bs_ib_live        = settings.get("ib_use_live_prices",   "0") == "1"
            bs_ib_sync        = settings.get("ib_auto_sync_balance", "0") == "1"
            bs_ib_sync_stops  = settings.get("ib_auto_sync_stops",   "0") == "1"
            bs_ib_autoconnect = settings.get("ib_auto_connect",      "0") == "1"

            with st.form("ib_conn_form"):
                ib_c1, ib_c2, ib_c3 = st.columns([3, 2, 1])
                new_ib_host = ib_c1.text_input("IB Host", value=bs_ib_host,
                                                help="TWS / Gateway host — usually 127.0.0.1")
                new_ib_port = ib_c2.number_input("Port", value=bs_ib_port,
                                                  min_value=1, max_value=65535, step=1, format="%d",
                                                  help="7497 = paper, 7496 = live (TWS) | 4002 = paper, 4001 = live (Gateway)")
                new_ib_cid  = ib_c3.number_input("Client ID", value=bs_ib_cid,
                                                  min_value=0, max_value=999, step=1, format="%d")
                new_ib_autoconnect = st.toggle(
                    "Auto-connect to IB on launch",
                    value=bs_ib_autoconnect,
                    help="Attempt a connection test automatically when the app starts.",
                )
                new_ib_live = st.toggle("Use IB for live prices (falls back to Yahoo Finance)",
                                         value=bs_ib_live)
                new_ib_sync = st.toggle("Auto-sync account balance from IB on page load",
                                         value=bs_ib_sync)
                new_ib_sync_stops = st.toggle(
                    "Auto-sync stop losses from TWS stop orders on page load",
                    value=bs_ib_sync_stops,
                    help="Reads your working stop / trailing-stop orders once per session "
                         "and saves each one as the Current Stop of the open trade it protects.",
                )
                ib_form_cols = st.columns([1, 1])
                _save_ib = ib_form_cols[0].form_submit_button("💾  Save IB Settings", width='stretch')
                _test_ib = ib_form_cols[1].form_submit_button("🔌  Test Connection",  width='stretch')

                if _save_ib:
                    set_setting("ib_host",              new_ib_host)
                    set_setting("ib_port",              str(int(new_ib_port)))
                    set_setting("ib_client_id",         str(int(new_ib_cid)))
                    set_setting("ib_use_live_prices",   "1" if new_ib_live else "0")
                    set_setting("ib_auto_sync_balance", "1" if new_ib_sync else "0")
                    set_setting("ib_auto_sync_stops",   "1" if new_ib_sync_stops else "0")
                    set_setting("ib_auto_connect",      "1" if new_ib_autoconnect else "0")
                    st.session_state["_ib_cfg"] = {
                        "host": new_ib_host, "port": int(new_ib_port),
                        "cid": int(new_ib_cid), "use_live": new_ib_live,
                    }
                    st.session_state.pop("_ib_auto_synced",       None)
                    st.session_state.pop("_ib_stops_synced",      None)
                    st.session_state.pop("_ib_auto_connect_done", None)  # re-run auto-connect on next load
                    st.success("IB settings saved.")
                    st.rerun()

                if _test_ib:
                    if not _ib_mod.is_available():
                        st.error("ib_insync is not installed.")
                    else:
                        _ok, _msg = _ib_mod.test_connection(new_ib_host, int(new_ib_port), int(new_ib_cid))
                        if _ok:
                            st.success(_msg)
                        else:
                            st.error(_msg)

            st.divider()

            # ── Flex Query ────────────────────────────────────────────────────────────
            st.markdown("#### Flex Query")
            st.caption(
                "Fetch historical account data (balance, deposits, withdrawals, dividends) "
            "directly from IB via a Flex Query — no TWS connection required. "
            "Set up a Flex Query in [IB Account Management](https://www.interactivebrokers.com/en/software/am3/am3.htm) "
            "under **Reports → Flex Queries**, then paste the token and query ID below."
            )

            bs_flex_token    = settings.get("flex_token",    "")
            bs_flex_query_id = settings.get("flex_query_id", "")

            with st.form("flex_settings_form"):
                fx_c1, fx_c2 = st.columns([3, 2])
                new_flex_token    = fx_c1.text_input("Flex Token",  value=bs_flex_token,
                                                      type="password",
                                                      help="Found in IB Account Management → Reports → Flex Queries → Create/Manage Tokens")
                new_flex_query_id = fx_c2.text_input("Query ID",    value=bs_flex_query_id,
                                                      help="The numeric ID of your Flex Query")
                fl_c1, fl_c2 = st.columns([1, 1])
                _save_flex  = fl_c1.form_submit_button("💾  Save Flex Settings", width='stretch')
                _fetch_flex = fl_c2.form_submit_button("📥  Fetch via Flex Query", width='stretch')

                if _save_flex:
                    set_setting("flex_token",    new_flex_token)
                    set_setting("flex_query_id", new_flex_query_id)
                    st.success("Flex Query settings saved.")

                if _fetch_flex:
                    if not new_flex_token.strip() or not new_flex_query_id.strip():
                        st.error("Enter both a Flex Token and Query ID before fetching.")
                    else:
                        with st.spinner("Contacting IB Flex Web Service… this can take up to 2 minutes."):
                            _flex_result = _ib_mod.fetch_flex_report(
                                new_flex_token.strip(), new_flex_query_id.strip()
                            )
                        if _flex_result.get("error"):
                            st.error(f"Flex Query error: {_flex_result['error']}")
                            st.info("If this keeps failing, use **Upload XML File** below — "
                                "download the report from IB's portal and upload it directly.")
                        else:
                            st.session_state["_flex_result"] = _flex_result
                            _nav_n = save_flex_daily_nav(_flex_result)
                            st.success("Flex report fetched successfully."
                                       + (f" Equity curve updated with {_nav_n} daily balance(s)." if _nav_n else ""))

            # Manual XML upload — reliable fallback when the live API is uncooperative
            st.markdown("##### Or Upload XML Directly")
            st.caption(
                "Download your Flex Statement XML from "
            "[IB Account Management](https://www.interactivebrokers.com/en/software/am3/am3.htm) "
            "→ Reports → Flex Queries → Run, then upload it here."
            )
            _xml_file = st.file_uploader("Upload Flex Statement XML", type=["xml"],
                                          key="flex_xml_upload", label_visibility="collapsed")
            if _xml_file is not None:
                _uploaded_xml = _xml_file.read().decode("utf-8", errors="replace")
                _upload_result = _ib_mod._parse_flex_xml(_uploaded_xml)
                if _upload_result.get("error"):
                    st.error(f"XML parse error: {_upload_result['error']}")
                else:
                    st.session_state["_flex_result"] = _upload_result
                    save_flex_daily_nav(_upload_result)

            # Display Flex results outside the form so buttons inside work
            _flex_data = st.session_state.get("_flex_result")
            if _flex_data:
                _fa = _flex_data.get("account_summary", {})
                _ft = _flex_data.get("cash_transactions", [])

                # Metrics row
                fm1, fm2, fm3, fm4 = st.columns(4)
                fm1.metric("Net Liquidation",  f"${_fa.get('net_liquidation', 0):,.2f}")
                fm2.metric("Cash",             f"${_fa.get('cash', 0):,.2f}")
                fm3.metric("Total Deposits",   f"${_fa.get('total_deposits', 0):,.2f}")
                fm4.metric("Total Withdrawals",f"${_fa.get('total_withdrawals', 0):,.2f}")

                if st.button("⬆️  Update Account Balance from Flex Data", key="flex_update_bal"):
                    _nl = _fa.get("net_liquidation", 0)
                    if _nl:
                        set_setting("account_balance", str(_nl))
                        st.session_state["_live_balance_set"] = True
                        st.success(f"Account balance updated: ${_nl:,.2f}")
                        st.rerun()
                    else:
                        st.warning("Net liquidation value is zero or missing in the Flex report.")

                if _ft:
                    st.markdown("##### Cash Transactions")
                    st.dataframe(
                        pd.DataFrame(_ft),
                        width='stretch',
                        hide_index=True,
                        column_config={
                            "date":        st.column_config.TextColumn("Date",        width="small"),
                            "type":        st.column_config.TextColumn("Type",        width="medium"),
                            "amount":      st.column_config.NumberColumn("Amount",    format="$%.2f", width="small"),
                            "currency":    st.column_config.TextColumn("Currency",    width="small"),
                            "description": st.column_config.TextColumn("Description", width="large"),
                        },
                    )
                else:
                    st.info("No cash transactions found in this Flex report.")

                st.caption("Trade import is in the **Import Trades from IB** section below.")

            st.divider()

            # ── Account Balance Sync (live API) ───────────────────────────────────────
            st.markdown("#### Account Balance Sync")
            st.caption(
                "Pulls the current net liquidation value directly from TWS/Gateway (requires active connection). "
                + ("**📴 Offline mode:** this button is available but auto-sync is disabled." if is_demo else "")
            )
            if st.button("⬇️  Pull Account Balance from IB", width='content'):
                if not _ib_mod.is_available():
                    st.error("ib_insync is not installed.")
                else:
                    try:
                        with _ib_mod.IBClient(bs_ib_host, bs_ib_port, bs_ib_cid) as _ib:
                            _acct = _ib.get_account_summary()
                        if _acct.get("net_liquidation"):
                            set_setting("account_balance", str(_acct["net_liquidation"]))
                            st.session_state["_live_balance_set"] = True
                            st.success(f"Account balance updated: ${_acct['net_liquidation']:,.2f}")
                            st.rerun()
                        else:
                            st.warning("Could not retrieve NetLiquidation from IB.")
                    except Exception as _e:
                        st.error(f"IB error: {_e}")

            st.divider()

            # ── Stop Loss Sync (live API) ─────────────────────────────────────────────
            st.markdown("#### Stop Loss Sync")
            st.caption(
                "Reads your working stop, stop-limit and trailing-stop orders from TWS/Gateway "
                "and saves each as the **Current Stop** of the open trade it protects (a SELL stop "
                "for a long, a BUY stop for a short). A trade with no stop yet also gets it as its "
                "**Opening Stop**; an opening stop you already recorded is kept. Closed trades "
                "aren't touched, since TWS no longer lists their orders."
            )
            if st.button("🛑  Pull Stop Losses from TWS", width='content', key="ib_sync_stops_btn"):
                if not _ib_mod.is_available():
                    st.error("ib_insync is not installed.")
                else:
                    try:
                        st.session_state["_ib_stop_sync_result"] = sync_ib_stops(
                            bs_ib_host, bs_ib_port, bs_ib_cid)
                    except Exception as _e:
                        st.error(f"IB error: {_e}")
            _ss_res = st.session_state.get("_ib_stop_sync_result")
            if _ss_res:
                _ss_m = _ss_res["matches"]
                if not _ss_res["orders"]:
                    st.info("No working stop orders found in TWS.")
                else:
                    st.success(
                        f"{len(_ss_res['orders'])} stop order(s) found · "
                        f"{len(_ss_m)} open trade(s) matched · {_ss_res['updated']} updated."
                    )
                if _ss_m:
                    st.dataframe(pd.DataFrame([{
                        "Trade ID":       m["trade_id"],
                        "Ticker":         m["ticker"],
                        "Side":           m["side"],
                        "Order":          m["order_type"],
                        "Stop":           m["stop_price"],
                        "Previous Stop":  m["old_current_stop"],
                        "Opening Stop":   (m["stop_price"] if m["set_opening"]
                                           else m["old_opening_stop"]),
                    } for m in _ss_m]), width='stretch', hide_index=True)
                if _ss_res["unmatched_orders"]:
                    st.caption(
                        "No open trade in the log for: "
                        + ", ".join(sorted({f"{o['ticker']} ({o['action']} {o['order_type']} "
                                            f"@ {o['stop_price']:g})"
                                            for o in _ss_res["unmatched_orders"]}))
                        + ". Import those positions first, then sync again."
                    )

            st.divider()

            # ── Import Trades from IB ─────────────────────────────────────────────────
            st.markdown("#### Import Trades from IB")
            st.caption("Two ways to get your IB trades into the log — pick based on what you need.")

            # ── Option 1: Today's session ──────────────────────────────────────────
            with st.container(border=True):
                st.markdown("##### 🕐 Today's Trades (Current Session)")
                st.markdown(
                    "Connects directly to TWS/Gateway right now and pulls every fill from "
                "**your current session** — typically just today's trades.\n\n"
                "**Important limitation:** IB's live connection can only see trades made "
                "since you last opened TWS or Gateway. It has no access to yesterday, last "
                "week, or any earlier history. If you need older trades, use Full History below.\n\n"
                "*Requires TWS or IB Gateway to be open and connected (see settings above).*"
                )
                if st.button("📥  Fetch Today's Fills", key="ib_fetch_btn", width='content'):
                    if not _ib_mod.is_available():
                        st.error("ib_insync is not installed.")
                    else:
                        try:
                            with _ib_mod.IBClient(bs_ib_host, bs_ib_port, bs_ib_cid) as _ib:
                                _execs, _exec_errors = _ib.get_executions(
                                    str(pd.Timestamp.today().date())
                                )
                            if _exec_errors:
                                st.warning(
                                    f"{len(_exec_errors)} fill(s) could not be processed:\n" +
                                    "\n".join(f"• {e}" for e in _exec_errors)
                                )
                            if not _execs:
                                st.info("No fills found in the current session.")
                            else:
                                _trade_previews = _ib_mod.parse_ib_executions_to_trades(_execs)
                                st.session_state["_ib_preview"] = _trade_previews
                                st.success(
                                    f"Found {len(_trade_previews)} trade(s) from "
                                f"{len(_execs)} fill(s). Review below and click Import."
                                )
                        except Exception as _e:
                            st.error(f"IB error: {_e}")

                _preview = st.session_state.get("_ib_preview")
                if _preview:
                    st.caption(
                        f"{len(_preview)} trade(s) found — untick any you don't want, "
                    "then import:"
                    )
                    _ib_picked = select_trades_to_import(
                        _preview, "ib_today_pick",
                        hide_cols=["notes", "stop_enabled", "opening_stop", "tag_ids",
                                   "current_stop", "side", "leg_label", "_fills"],
                    )
                    # What Import will actually do, worked out against the log: a sell
                    # of shares bought on an earlier day closes that trade rather
                    # than opening a short.
                    _ib_plan = replay_ib_fills(_ib_picked) if (_ib_picked and _recon) else None
                    if _ib_plan:
                        with st.expander("What Import will do", expanded=True):
                            for _stp in _ib_plan["steps"]:
                                st.markdown(f"- {_stp}")
                            if _ib_plan["dupes"]:
                                st.caption(f"{_ib_plan['dupes']} already in the log — skipped.")
                            if not _ib_plan["steps"] and not _ib_plan["dupes"]:
                                st.caption("Nothing to do.")
                    _imp_c1, _imp_c2 = st.columns(2)
                    _ib_imp_label = (
                        f"✅  Import {len(_ib_picked)} Selected Trade(s)"
                        if len(_ib_picked) < len(_preview)
                        else f"✅  Import All {len(_preview)} Trade(s)"
                    )
                    if _imp_c1.button(_ib_imp_label, width='stretch', key="ib_import_all",
                                      disabled=not _ib_picked):
                        if _recon is not None:
                            _ib_res = replay_ib_fills(_ib_picked, apply=True)
                            st.session_state.pop("_ib_preview", None)
                            if _ib_res["errors"]:
                                st.warning("\n".join(f"• {e}" for e in _ib_res["errors"]))
                            if _ib_res["dupes"]:
                                st.info(f"{_ib_res['dupes']} already in the log — skipped.")
                            st.success(f"Applied {len(_ib_res['steps'])} change(s) from today's fills.")
                            st.rerun()
                        _imported = 0
                        _ib_dupes = 0
                        for _td in _ib_picked:
                            try:
                                if is_duplicate_trade(
                                    _td.get("ticker", ""),
                                    _td.get("entry_date"),
                                    _td.get("quantity"),
                                    _td.get("entry_price"),
                                    _td.get("instrument_type", "stock"),
                                    _td.get("expiration"),
                                    _td.get("strike"),
                                ):
                                    _ib_dupes += 1
                                else:
                                    add_trade(**{k: _td[k] for k in [
                                        "entry_date", "ticker", "quantity", "entry_price",
                                        "exit_date", "exit_price", "notes", "stop_enabled",
                                        "opening_stop", "tag_ids", "current_stop",
                                        "instrument_type", "expiration", "strike",
                                        "option_type", "multiplier", "leg_group", "leg_label", "side",
                                    ] if k in _td})
                                    _imported += 1
                            except Exception:
                                pass
                        st.session_state.pop("_ib_preview", None)
                        if _ib_dupes:
                            st.info(f"{_ib_dupes} duplicate(s) skipped — already in the log.")
                        st.success(f"Imported {_imported} trade(s).")
                        st.rerun()
                    if _imp_c2.button("✕  Cancel", width='stretch', key="ib_import_cancel"):
                        st.session_state.pop("_ib_preview", None)
                        st.rerun()

            # ── Option 2: Full History ─────────────────────────────────────────────
            with st.container(border=True):
                st.markdown("##### 📅 Full History (Any Date Range)")
                st.markdown(
                    "Pulls your complete trade history directly from **IB's servers** — last "
                "week, last month, or further back. **TWS does not need to be running.**\n\n"
                "IB has a feature called a **Flex Report** — think of it as a secure "
                "export of your account history that you can request any time from IB's "
                "website. You set it up once, and then this button fetches it automatically "
                "whenever you need it."
                )

                _flex_tok = settings.get("flex_token", "").strip()
                _flex_qid = settings.get("flex_query_id", "").strip()
                _flex_configured = bool(_flex_tok) and bool(_flex_qid)

                with st.expander(
                    "⚙️  Setup — " + ("configured ✓" if _flex_configured else "required before first use")
                ):
                    st.markdown(
                        "**One-time setup — takes about 2 minutes:**\n\n"
                    "1. Log in to your IB account at "
                    "[interactivebrokers.com](https://www.interactivebrokers.com)\n"
                    "2. Go to **Reports → Flex Queries → Create New Flex Query**\n"
                    "3. Give it a name, add the **Trades** section, and save. "
                    "Note the **Query ID** number shown next to it.\n"
                    "4. Go to **Reports → Flex Queries → Manage Tokens**, "
                    "create a new token, and copy it.\n"
                    "5. Paste both below and click Save — you're done."
                    )
                    with st.form("flex_settings_import_form"):
                        _fsi_c1, _fsi_c2 = st.columns([3, 2])
                        _new_flex_tok = _fsi_c1.text_input(
                            "Flex Token", value=_flex_tok, type="password",
                            help="From IB: Reports → Flex Queries → Manage Tokens"
                        )
                        _new_flex_qid = _fsi_c2.text_input(
                            "Query ID", value=_flex_qid,
                            help="The numeric ID shown next to your Flex Query"
                        )
                        if st.form_submit_button("💾  Save", width='content'):
                            set_setting("flex_token",    _new_flex_tok)
                            set_setting("flex_query_id", _new_flex_qid)
                            st.success("Saved.")
                            st.rerun()

                    st.markdown("---")
                    st.markdown(
                        "**Can't get the automatic fetch to work?** "
                    "Download the XML file manually from IB "
                    "(Reports → Flex Queries → Run → Download) and upload it here:"
                    )
                    _xml_file_imp = st.file_uploader(
                        "Upload Flex Statement XML", type=["xml"],
                        key="flex_xml_upload_imp", label_visibility="collapsed"
                    )
                    if _xml_file_imp is not None:
                        _xml_imp_result = _ib_mod._parse_flex_xml(
                            _xml_file_imp.read().decode("utf-8", errors="replace")
                        )
                        if _xml_imp_result.get("error"):
                            st.error(f"XML error: {_xml_imp_result['error']}")
                        else:
                            st.session_state["_flex_result"] = _xml_imp_result
                            save_flex_daily_nav(_xml_imp_result)
                            st.success("File loaded. Set a date range below and import.")
                            st.rerun()

                _flex_today = pd.Timestamp.today().date()
                _imp2_date_from = st.session_state.get(
                    "flex_filter_from", _flex_today - pd.Timedelta(days=30)
                )
                _imp2_date_to = st.session_state.get("flex_filter_to", _flex_today)

                if _flex_configured or st.session_state.get("_flex_result"):
                    _fpr1, _fpr2, _fpr3, _fpr4 = st.columns(4)
                    if _fpr1.button("Last Week",  key="imp2_preset_week",  width='stretch'):
                        st.session_state["flex_filter_from"] = _flex_today - pd.Timedelta(weeks=1)
                        st.session_state["flex_filter_to"]   = _flex_today
                        st.rerun()
                    if _fpr2.button("Last Month", key="imp2_preset_month", width='stretch'):
                        st.session_state["flex_filter_from"] = _flex_today - pd.Timedelta(days=30)
                        st.session_state["flex_filter_to"]   = _flex_today
                        st.rerun()
                    if _fpr3.button("Last 3 Mo",  key="imp2_preset_3m",   width='stretch'):
                        st.session_state["flex_filter_from"] = _flex_today - pd.Timedelta(days=90)
                        st.session_state["flex_filter_to"]   = _flex_today
                        st.rerun()
                    if _fpr4.button("All Time",   key="imp2_preset_all",  width='stretch'):
                        st.session_state["flex_filter_from"] = pd.Timestamp("2010-01-01").date()
                        st.session_state["flex_filter_to"]   = _flex_today
                        st.rerun()

                    _flt2_c1, _flt2_c2 = st.columns(2)
                    _imp2_date_from = _flt2_c1.date_input(
                        "From",
                        value=_imp2_date_from,
                        key="flex_filter_from",
                    )
                    _imp2_date_to = _flt2_c2.date_input(
                        "To",
                        value=_imp2_date_to,
                        key="flex_filter_to",
                    )

                    _fetch2_col, _ = st.columns([1, 2])
                    if _fetch2_col.button("📥  Fetch Full History", width='stretch', key="imp2_fetch_btn"):
                        if not _flex_configured:
                            st.error("Complete the setup above (token + query ID) first.")
                        else:
                            with st.spinner(
                                "Contacting IB's servers… this can take up to 2 minutes."
                            ):
                                _new_flex = _ib_mod.fetch_flex_report(_flex_tok, _flex_qid)
                            if _new_flex.get("error"):
                                st.error(f"Fetch error: {_new_flex['error']}")
                                st.info(
                                    "If this keeps failing, download the XML from IB manually "
                                "and upload it via the Setup section above."
                                )
                            else:
                                st.session_state["_flex_result"] = _new_flex
                                save_flex_daily_nav(_new_flex)
                                st.success("History fetched. Review below and click Import.")
                                st.rerun()
                else:
                    st.info("Complete the setup above to enable full history import.")

                _flex_imp_data = st.session_state.get("_flex_result")
                if _flex_imp_data:
                    _flex_trades_all = _flex_imp_data.get("trades", [])
                    if _flex_trades_all:
                        def _flex_in_range(t):
                            d = t.get("entry_date")
                            if d is None:
                                return True
                            try:
                                d_iso = d.isoformat() if hasattr(d, "isoformat") else str(d)[:10]
                                return str(_imp2_date_from) <= d_iso <= str(_imp2_date_to)
                            except Exception:
                                return True

                        _flex_in_rng = [t for t in _flex_trades_all if _flex_in_range(t)]
                        st.caption(
                            f"{len(_flex_in_rng)} of {len(_flex_trades_all)} trade(s) in range "
                        f"({_imp2_date_from} → {_imp2_date_to}). "
                        "Open positions have no exit date/price. "
                        "Untick any trade you don't want to bring in."
                        )
                        if _flex_in_rng:
                            _flex_trades = select_trades_to_import(_flex_in_rng, "flex_pick")
                        else:
                            _flex_trades = []
                            st.info("No trades in the selected date range.")

                        _import_label2 = (
                            f"✅  Import {len(_flex_trades)} Trade(s)"
                            if len(_flex_trades) < len(_flex_trades_all)
                            else f"✅  Import All {len(_flex_trades_all)} Trade(s)"
                        )
                        _fc1, _fc2 = st.columns(2)
                        if _flex_trades and _fc1.button(_import_label2, width='stretch', key="flex_import_trades"):
                            import time as _t
                            from pathlib import Path as _Path
                            try:
                                _imp_dir = _Path(__file__).parent / "imports"
                                _imp_dir.mkdir(exist_ok=True)
                                _ts_str = __import__("datetime").datetime.now().strftime("%Y%m%d_%H%M%S")
                                pd.DataFrame(_flex_trades).to_csv(
                                    _imp_dir / f"flex_{_ts_str}.csv", index=False
                                )
                            except Exception:
                                pass
                            _total         = len(_flex_trades)
                            _flex_imported = 0
                            _flex_errors   = []
                            _prog          = st.progress(0, text="Starting import…")
                            _eta_txt       = st.empty()
                            _start         = _t.time()
                            _flex_dupes    = 0
                            _flex_closed   = 0
                            for _i, _ftd in enumerate(_flex_trades):
                                try:
                                    # Close-only: open fill was outside the Flex date range.
                                    # Find the existing open trade by ticker+qty and close it.
                                    if _ftd.get("close_only"):
                                        _co_matches = find_open_trades_for_close(
                                            _ftd.get("ticker", ""),
                                            _ftd.get("quantity"),
                                            _ftd.get("instrument_type", "stock"),
                                            _ftd.get("expiration"),
                                            _ftd.get("strike"),
                                        )
                                        if _co_matches:
                                            for _co_match in _co_matches:
                                                _close_from_broker_fill(_co_match, _ftd)
                                            _flex_closed += 1
                                        else:
                                            _flex_errors.append(
                                                f"{_ftd.get('ticker','?')}: close fill found "
                                            f"but no matching open trade (qty {_ftd.get('quantity')})"
                                            )
                                        _done    = _i + 1
                                        _elapsed = _t.time() - _start
                                        _eta     = (_elapsed / _done) * (_total - _done)
                                        _prog.progress(_done / _total, text=f"Importing {_done}/{_total} — {_ftd.get('ticker','')}")
                                        _eta_txt.caption(f"Elapsed: {_elapsed:.1f}s  ·  ETA: {_eta:.0f}s remaining")
                                        continue
                                    if is_duplicate_trade(
                                        _ftd.get("ticker", ""),
                                        _ftd.get("entry_date"),
                                        _ftd.get("quantity"),
                                        _ftd.get("entry_price"),
                                        _ftd.get("instrument_type", "stock"),
                                        _ftd.get("expiration"),
                                        _ftd.get("strike"),
                                    ):
                                        if _ftd.get("exit_date") and _ftd.get("exit_price") is not None:
                                            _open_id = find_open_trade_id(
                                                _ftd.get("ticker", ""),
                                                _ftd.get("entry_date"),
                                                _ftd.get("quantity"),
                                                _ftd.get("entry_price"),
                                                _ftd.get("instrument_type", "stock"),
                                                _ftd.get("expiration"),
                                                _ftd.get("strike"),
                                            )
                                            if _open_id:
                                                update_trade(
                                                    _open_id,
                                                    exit_date=_ftd["exit_date"],
                                                    exit_price=_ftd["exit_price"],
                                                    notes=_ftd.get("notes"),
                                                    current_stop=None,
                                                    stop_enabled=False,
                                                    tag_ids=[],
                                                )
                                                _flex_closed += 1
                                            else:
                                                _flex_dupes += 1
                                        else:
                                            _flex_dupes += 1
                                    else:
                                        add_trade(**{k: _ftd[k] for k in [
                                            "entry_date", "ticker", "quantity", "entry_price",
                                            "exit_date", "exit_price", "notes", "stop_enabled",
                                            "opening_stop", "tag_ids", "current_stop",
                                            "instrument_type", "expiration", "strike",
                                            "option_type", "multiplier", "leg_group", "leg_label", "side",
                                            "exchange",
                                        ] if k in _ftd})
                                        _flex_imported += 1
                                except Exception as _e:
                                    _flex_errors.append(f"{_ftd.get('ticker','?')}: {_e}")
                                _done    = _i + 1
                                _elapsed = _t.time() - _start
                                _eta     = (_elapsed / _done) * (_total - _done)
                                _prog.progress(
                                    _done / _total,
                                    text=f"Importing {_done}/{_total} — {_ftd.get('ticker','')}"
                                )
                                _eta_txt.caption(
                                    f"Elapsed: {_elapsed:.1f}s  ·  ETA: {_eta:.0f}s remaining"
                                )
                            _prog.progress(1.0, text="Import complete.")
                            _eta_txt.empty()
                            if _flex_errors:
                                st.warning(
                                    f"{len(_flex_errors)} trade(s) failed:\n" +
                                    "\n".join(f"• {e}" for e in _flex_errors[:5])
                                )
                            if _flex_dupes:
                                st.info(f"{_flex_dupes} duplicate(s) skipped — already in the log.")
                            if _flex_closed:
                                st.info(
                                    f"{_flex_closed} existing open trade(s) updated with closing data."
                                )
                            st.success(f"Imported {_flex_imported} trade(s).")
                            # Check which newly-imported non-US tickers can't be resolved on Yahoo Finance.
                            # Those positions will show no live P&L until a closing price is entered manually.
                            _unvalidated = []
                            _seen_for_validation: set = set()
                            for _ftd in _flex_trades:
                                if _ftd.get("close_only"):
                                    continue
                                _vtk  = _ftd.get("ticker", "")
                                _vexc = _ftd.get("exchange", "")
                                _vkey = (_vtk, _vexc)
                                if _vtk and _vexc and _vkey not in _seen_for_validation:
                                    _seen_for_validation.add(_vkey)
                                    if not validate_ticker(_vtk, _vexc):
                                        _unvalidated.append(f"{_vtk} ({_vexc})")
                            if _unvalidated:
                                st.warning(
                                    "The following tickers could not be validated on Yahoo Finance — "
                                "live prices won't be available for these positions. "
                                "You will need to enter the closing price manually. "
                                "These trades will be excluded from P&L results until a closing price is recorded.\n\n"
                                    + "\n".join(f"• {t}" for t in _unvalidated)
                                )
                            st.rerun()
                        if _fc2.button("🗑️  Clear", width='stretch', key="flex_clear"):
                            del st.session_state["_flex_result"]
                            st.rerun()
                    else:
                        st.info("No trades found in the fetched data.")

        elif _cur_broker == "schwab" and _schwab_mod is None:
            st.error(
                "The Schwab integration module (`schwab_client.py`) is missing from this "
            "install, so Schwab sync is unavailable. Use **Check for updates** "
            "under the version number in the sidebar to repair the install, or reinstall the latest build."
            )

        elif _cur_broker == "schwab":
            import datetime as _dt

            sc_app_key  = settings.get("schwab_app_key", "")
            sc_secret   = settings.get("schwab_secret", "")
            sc_callback = settings.get("schwab_callback", "https://127.0.0.1:8182")
            sc_acct_num = settings.get("schwab_account_number", "")

            _tok = _schwab_mod.token_status()

            # ── Connection status badge ────────────────────────────────────────────
            if _tok["connected"] and _tok["refresh_valid"]:
                st.success(
                    f"Connected to Schwab — authorisation valid for about "
                f"{_tok['refresh_days_left']} more day(s)."
                )
            elif _tok["connected"]:
                st.warning("Schwab authorisation has expired (7-day limit). Re-authorise below.")
            else:
                st.info("Not connected to Schwab yet. Enter your credentials and authorise below.")

            # ── How-to-connect explainer ──────────────────────────────────────────
            with st.expander("🛟  How to connect — step by step", expanded=not _tok["connected"]):
                st.success(
                    "**Read-only & secure.** Trade Log uses Schwab's official API with the "
                "App Key and Secret from your own developer app. You log in on Schwab's "
                "own website — Trade Log never sees your Schwab username or password, and "
                "it asks only to **read** your accounts and trades. It can never place "
                "trades or move money.",
                    icon="🔒",
                )
                st.markdown(
                    "There are **two parts**. You only do **Part A once** — after that, "
                "reconnecting takes about a minute.\n\n"
                "⏱️ **Hands-on time:** roughly **15 minutes**, with a **1–2 day wait** in "
                "the middle while Schwab approves your app. You can walk away during the "
                "wait. ☕"
                )

                # ── Visual overview of the journey ────────────────────────────────
                _wt_cards = [
                    ("1", "Sign up at",       "developer.schwab.com"),
                    ("2", "Create an app",    "(Accounts & Trading)"),
                    ("3", "Wait for approval","about 1–2 days"),
                    ("4", "Copy your",        "Key & Secret"),
                    ("5", "Paste here &",     "log in"),
                ]
                _wt_xs = [25, 205, 385, 565, 745]
                _wt_body = ""
                for (_n, _l1, _l2), _x in zip(_wt_cards, _wt_xs):
                    _cx = _x + 75
                    _wt_body += (
                        f'<rect x="{_x}" y="40" rx="12" width="150" height="100" '
                    f'fill="#eef3fa" stroke="#c2d4ec" stroke-width="1.5"/>'
                    f'<circle cx="{_cx}" cy="70" r="15" fill="#2f6fb3"/>'
                    f'<text x="{_cx}" y="75" text-anchor="middle" font-size="16" '
                    f'font-weight="700" fill="#ffffff">{_n}</text>'
                    f'<text x="{_cx}" y="103" text-anchor="middle" font-size="13.5" '
                    f'font-weight="600" fill="#20324a">{_l1}</text>'
                    f'<text x="{_cx}" y="122" text-anchor="middle" font-size="13.5" '
                    f'font-weight="600" fill="#20324a">{_l2}</text>'
                    )
                for _x in _wt_xs[:-1]:
                    _wt_body += (
                        f'<path d="M {_x+154} 90 L {_x+176} 90" stroke="#8aa6c8" '
                    f'stroke-width="2.5" fill="none" marker-end="url(#arr)"/>'
                    )
                _wt_svg = (
                    '<div style="margin:0;font-family:-apple-system,Segoe UI,Roboto,sans-serif">'
                '<svg viewBox="0 0 920 175" width="100%" preserveAspectRatio="xMidYMid meet" '
                'xmlns="http://www.w3.org/2000/svg">'
                '<defs><marker id="arr" markerWidth="8" markerHeight="8" refX="5" refY="3" '
                'orient="auto"><path d="M0,0 L6,3 L0,6 Z" fill="#8aa6c8"/></marker></defs>'
                '<text x="460" y="22" text-anchor="middle" font-size="15" font-weight="600" '
                'fill="#6f8db5">Your one-time setup — then you’re done</text>'
                    + _wt_body +
                    '</svg></div>'
                )
                st.iframe(_wt_svg, height=200)

                st.markdown(
                    "### 🛠️ Part A — Set up your Schwab app  *(one time)*\n\n"
                "**A1. Sign up at the Schwab developer site.**  ⏱️ *~3 min*  \n"
                "Go to **developer.schwab.com**, click **Register**, and verify your email.\n\n"
                "**A2. Create a new app.**  ⏱️ *~1 min*  \n"
                "Sign in, then click **Dashboard → Create App**.\n\n"
                "**A3. Fill in the form** with these exact values, then click **Create**:  ⏱️ *~3 min*  \n"
                "• **API Product:** *Accounts and Trading Production*  \n"
                "• **Order Limit:** `120`  *(any number is fine)*  \n"
                "• **App Name:** anything, e.g. *My Trade Log*  \n"
                "• **Callback URL:** `https://127.0.0.1:8182`  ⚠️ *must match exactly*\n\n"
                "**A4. Wait for Schwab to approve it.**  ⏱️ *usually 1–2 days*  \n"
                "You'll get an email and the app will show **“Approved.”** There's nothing "
                "else to do meanwhile — close everything and come back when it's ready.\n\n"
                "**A5. Copy your two codes.**  ⏱️ *~1 min*  \n"
                "Open the approved app and copy the **App Key** and the **Secret**. "
                "Treat them like passwords — keep them private."
                )

                st.markdown(
                    "### 🔗 Part B — Connect Trade Log  *(about 3 minutes)*\n\n"
                "**B1. Paste the two codes** into the **App Key** and **Secret** boxes "
                "below, then click **💾 Save**.\n\n"
                "**B2. Leave the Callback URL** as `https://127.0.0.1:8182`.\n\n"
                "**B3. Click “🔐 Open Schwab login.”**  \n"
                "Log in with your **normal** Schwab username and password, then click **Allow**.\n\n"
                "**B4. Copy the web address it sends you to.**  \n"
                "Your browser jumps to a page starting with `127.0.0.1` that looks "
                "**broken or blank — that's completely normal.** Click the address bar, "
                "select the **whole** address, and copy it.\n\n"
                "**B5. Paste it back** into **“Paste the redirected URL here”** below and "
                "click **✅ Complete Authorization.**  🎉 You're connected!"
                )

                st.info(
                    "A green **Connected** banner means you're done. You'll only repeat "
                "**Part B** every 7 days (about a minute). No Schwab account? You can "
                "ignore this whole section and enter trades by hand.",
                    icon="✅",
                )

            if not _schwab_mod.is_available():
                st.warning("The 'requests' library is not installed. Run `pip install requests` and restart.")

            st.divider()

            # ── Credentials ────────────────────────────────────────────────────────
            st.markdown("#### Schwab Credentials")
            with st.form("schwab_creds_form"):
                new_sc_key = st.text_input(
                    "App Key (Client ID)", value=sc_app_key,
                    help="From developer.schwab.com → your app → App Key",
                )
                new_sc_secret = st.text_input(
                    "Secret", value=sc_secret, type="password",
                    help="From developer.schwab.com → your app → Secret",
                )
                new_sc_callback = st.text_input(
                    "Callback URL", value=sc_callback,
                    help="Must match exactly what you registered at Schwab",
                )
                if st.form_submit_button("💾  Save Schwab Credentials", width='stretch'):
                    set_setting("schwab_app_key",  new_sc_key.strip())
                    set_setting("schwab_secret",   new_sc_secret.strip())
                    set_setting("schwab_callback", new_sc_callback.strip())
                    st.success("Schwab credentials saved.")
                    st.rerun()

            st.divider()

            # ── Authorize ──────────────────────────────────────────────────────────
            st.markdown("#### Authorize")
            if not sc_app_key or not sc_secret:
                st.warning("Enter and save your App Key and Secret first.")
            else:
                _auth_url = _schwab_mod.build_auth_url(sc_app_key, sc_callback)
                st.link_button("🔐  Open Schwab login", _auth_url, width='content')
                st.caption(
                    "Log in, approve access, then copy the full URL you land on "
                "(the page itself won't load — that's normal)."
                )
                # A code works once, so a failed attempt clears the box: retrying
                # the same pasted URL could only ever fail again.
                if st.session_state.pop("_schwab_clear_redirect", False):
                    st.session_state.pop("schwab_redirect_url", None)
                _redir = st.text_input(
                    "Paste the redirected URL here",
                    key="schwab_redirect_url",
                    placeholder="https://127.0.0.1:8182/?code=...&session=...",
                )
                _ac1, _ac2, _ac3 = st.columns(3)
                if _ac1.button("✅  Complete Authorization", width='stretch', key="schwab_complete_auth"):
                    if not _redir.strip():
                        st.error("Paste the redirected URL first.")
                    else:
                        with st.spinner("Exchanging authorization code…"):
                            _ok, _msg = _schwab_mod.exchange_code(sc_app_key, sc_secret, sc_callback, _redir)
                        st.session_state["_schwab_clear_redirect"] = True
                        if _ok:
                            st.session_state.pop("_schwab_hashes", None)
                            st.session_state.pop("_schwab_auth_error", None)
                            st.success(_msg)
                        else:
                            st.session_state["_schwab_auth_error"] = _msg
                        st.rerun()
                if st.session_state.get("_schwab_auth_error"):
                    st.error(st.session_state["_schwab_auth_error"])
                if _ac2.button("🔌  Test Connection", width='stretch', key="schwab_test_conn"):
                    _ok, _msg = _schwab_mod.test_connection(sc_app_key, sc_secret)
                    (st.success if _ok else st.error)(_msg)
                if _ac3.button("🔓  Disconnect", width='stretch', key="schwab_disconnect"):
                    _schwab_mod.clear_token()
                    st.session_state.pop("_schwab_hashes", None)
                    st.session_state.pop("_schwab_result", None)
                    st.success("Disconnected — Schwab token cleared.")
                    st.rerun()

            # ── Account + data (only when usable) ─────────────────────────────────
            if _tok["connected"] and _tok["refresh_valid"] and sc_app_key and sc_secret:
                st.divider()
                st.markdown("#### Account")

                _ah1, _ah2 = st.columns([4, 1])
                if _ah2.button("🔄  Refresh", width='stretch', key="schwab_refresh_accts"):
                    st.session_state.pop("_schwab_hashes", None)
                    st.rerun()
                if "_schwab_hashes" not in st.session_state:
                    _h, _herr = _schwab_mod.get_account_hashes(sc_app_key, sc_secret)
                    st.session_state["_schwab_hashes"]     = _h
                    st.session_state["_schwab_hashes_err"] = _herr
                _hashes = st.session_state.get("_schwab_hashes", [])
                _herr   = st.session_state.get("_schwab_hashes_err", "")

                _sel_hash = ""
                _sel_acct_name = ""
                if _herr:
                    _ah1.error(_herr)
                elif not _hashes:
                    _ah1.warning("No accounts found for this Schwab login.")
                else:
                    import json as _json

                    try:
                        _alias_map = _json.loads(settings.get("schwab_account_aliases", "{}")) or {}
                        if not isinstance(_alias_map, dict):
                            _alias_map = {}
                    except ValueError:
                        _alias_map = {}

                    def _acct_label(num: str) -> str:
                        # Ignore an alias whose account has since been renamed or deleted,
                        # so the label always matches what the naming expander shows.
                        _alias = _alias_map.get(num)
                        return _alias if _alias in all_accounts else num

                    _nums = [h.get("accountNumber", "") for h in _hashes]
                    if len(_nums) > 1:
                        _default_idx = _nums.index(sc_acct_num) if sc_acct_num in _nums else 0
                        _chosen = _ah1.selectbox("Schwab account", _nums, index=_default_idx,
                                                 format_func=_acct_label,
                                                 key="schwab_acct_select")
                    else:
                        _chosen = _nums[0]
                        _ah1.caption(f"Account: {_acct_label(_chosen)}")
                    if _chosen != sc_acct_num:
                        set_setting("schwab_account_number", _chosen)
                    _sel_hash = next((h.get("hashValue", "") for h in _hashes
                                      if h.get("accountNumber") == _chosen), "")
                    if _alias_map.get(_chosen) in all_accounts:
                        _sel_acct_name = _alias_map[_chosen]

                    with st.expander("✏️  Name these accounts", expanded=False):
                        st.caption(
                            "Schwab's API doesn't share the nicknames you set on schwab.com, so "
                        "pick the Trade Log account each one maps to and that name is shown "
                        "instead of the number. Add accounts under **Accounts** above."
                        )
                        _NO_ALIAS = "— show account number —"
                        _alias_opts = [_NO_ALIAS] + all_accounts
                        _new_map = dict(_alias_map)
                        for _num in _nums:
                            _cur = _alias_map.get(_num, _NO_ALIAS)
                            if _cur not in _alias_opts:   # account was renamed or deleted
                                _cur = _NO_ALIAS
                            _wkey = f"schwab_alias_{_num}"
                            if st.session_state.get(_wkey) not in _alias_opts:
                                st.session_state.pop(_wkey, None)   # account deleted mid-session
                            _pick = st.selectbox(
                                f"••••{_num[-4:]}" if len(_num) > 4 else _num,
                                _alias_opts, index=_alias_opts.index(_cur),
                                key=_wkey,
                            )
                            if _pick == _NO_ALIAS:
                                _new_map.pop(_num, None)
                            else:
                                _new_map[_num] = _pick
                        if _new_map != _alias_map:
                            set_setting("schwab_account_aliases", _json.dumps(_new_map))
                            st.rerun()

                st.divider()
                st.markdown("#### Fetch Account Data & Trades")
                st.caption(
                    "Pulls your current balance and executed trades from Schwab for the date "
                "range below (max one year per fetch)."
                )
                _today = _dt.date.today()
                _dc1, _dc2, _dc3 = st.columns([2, 2, 2])
                _sd = _dc1.date_input("From", value=_today - _dt.timedelta(days=90), key="schwab_from")
                _ed = _dc2.date_input("To", value=_today, key="schwab_to")
                _dc3.write("")
                if _dc3.button("📥  Fetch from Schwab", width='stretch', key="schwab_fetch"):
                    if not _sel_hash:
                        st.error("Select a valid account first.")
                    elif _sd > _ed:
                        st.error("'From' date must be on or before 'To' date.")
                    else:
                        with st.spinner("Contacting Schwab…"):
                            _res = _schwab_mod.fetch_schwab_report(sc_app_key, sc_secret, _sel_hash, _sd, _ed)
                        if _res.get("error"):
                            st.error(_res["error"])
                        else:
                            st.session_state["_schwab_result"] = _res
                            st.rerun()

                _sres = st.session_state.get("_schwab_result")
                if _sres:
                    _sa = _sres.get("account_summary", {})
                    _m1, _m2 = st.columns(2)
                    _m1.metric("Net Liquidation", f"${_sa.get('net_liquidation', 0):,.2f}")
                    _m2.metric("Cash",            f"${_sa.get('cash', 0):,.2f}")

                    if st.button("⬆️  Update Account Balance from Schwab", key="schwab_update_bal"):
                        _nl = _sa.get("net_liquidation", 0)
                        if _nl:
                            set_setting("account_balance", str(_nl))
                            st.session_state["_live_balance_set"] = True
                            st.success(f"Account balance updated: ${_nl:,.2f}")
                            st.rerun()
                        else:
                            st.warning("Net liquidation value is zero or missing.")

                    _strades = _sres.get("trades", [])
                    st.markdown("##### Trades")
                    if _strades:
                        st.caption("Untick any trade you don't want to bring in.")
                        _s_picked = select_trades_to_import(_strades, "schwab_pick")
                        _ic1, _ic2 = st.columns(2)
                        if _ic1.button(f"✅  Import {len(_s_picked)} Trade(s)", width='stretch',
                                       key="schwab_import", disabled=not _s_picked):
                            # File the trades under the name given to this Schwab
                            # account, so they don't all land in Default.
                            if _sel_acct_name:
                                _s_picked = [{**t, "account_name": _sel_acct_name} for t in _s_picked]
                            with st.spinner("Importing…"):
                                _counts = import_parsed_trades(_s_picked)
                            park_import_result("_schwab_import_result", _counts)
                            st.rerun()
                        show_import_result("_schwab_import_result")
                        if _ic2.button("🗑️  Clear", width='stretch', key="schwab_clear"):
                            del st.session_state["_schwab_result"]
                            st.rerun()
                    else:
                        st.info("No trades found in the selected date range.")

        elif _cur_broker == "fidelity":
            st.divider()
            st.markdown("#### Fidelity Statement Import")
            st.warning(
                "🧪 **Beta** — Fidelity statement import is new and still being tuned "
            "against real-world statement layouts. **Always review the parsed trades, "
            "balances, and cash flow below before importing**, and check the raw-text "
            "panel if anything looks off. Please report any statement that doesn't parse "
            "cleanly so it can be improved.",
                icon="⚠️",
            )
            if _fidelity_mod is None or not _fidelity_mod.is_available():
                st.error(
                    "PDF reading isn't available in this build — the `pdfplumber` "
                "library is missing. It's listed in requirements.txt; reinstall "
                "dependencies to enable Fidelity statement import."
                )
            else:
                st.caption(
                    "Drop in a Fidelity **monthly statement PDF**. It reads the trades "
                "(scale-ins and scale-outs are combined into one averaged position "
                "per cycle, exactly like the IB and Schwab imports), the month-end "
                "account value, and any deposits or withdrawals — then lets you "
                "review everything before importing."
                )
                _fid_file = st.file_uploader(
                    "Fidelity statement (PDF)", type=["pdf"], key="fidelity_pdf",
                    accept_multiple_files=False,
                )
                if _fid_file is not None and st.button(
                    "📄  Parse Statement", width='stretch', type="primary", key="fidelity_parse"
                ):
                    with st.spinner("Reading the statement…"):
                        _fres = _fidelity_mod.parse_statement(_fid_file.getvalue(), _fid_file.name)
                    if _fres.get("error"):
                        # Drop any previously parsed statement: leaving it on screen
                        # under the error implies the numbers below came from the file
                        # just uploaded, including the "Update Account Balance" button.
                        st.session_state.pop("_fidelity_result", None)
                        st.error(_fres["error"])
                    else:
                        st.session_state["_fidelity_result"] = _fres
                        st.rerun()

                _fres = st.session_state.get("_fidelity_result")
                if _fres:
                    _fa = _fres.get("account_summary", {})
                    _period = _fa.get("period") or (None, None)
                    if _period[0] or _period[1]:
                        st.markdown(
                            f"**Statement period:** {_period[0] or '?'} → {_period[1] or '?'}"
                        )
                    _fm1, _fm2, _fm3, _fm4 = st.columns(4)
                    _fm1.metric("Ending Value",  f"${_fa.get('net_liquidation', 0):,.2f}")
                    _fm2.metric("Beginning Value", f"${_fa.get('beginning_value', 0):,.2f}")
                    _fm3.metric("Deposits",      f"${_fa.get('total_deposits', 0):,.2f}")
                    _fm4.metric("Withdrawals",   f"${_fa.get('total_withdrawals', 0):,.2f}")

                    if _fa.get("net_liquidation"):
                        if st.button("⬆️  Update Account Balance from Statement",
                                     key="fidelity_update_bal"):
                            set_setting("account_balance", str(_fa["net_liquidation"]))
                            st.session_state["_live_balance_set"] = True
                            st.success(f"Account balance updated: ${_fa['net_liquidation']:,.2f}")
                            st.rerun()

                    # ── Trades ────────────────────────────────────────────────────
                    _ftrades = _fres.get("trades", [])
                    st.markdown(f"##### Trades  ·  {len(_ftrades)} position(s) from "
                            f"{_fres.get('fill_count', 0)} fill(s)")
                    if _ftrades:
                        st.caption("Untick any trade you don't want to bring in.")
                        _f_picked = select_trades_to_import(_ftrades, "fidelity_pick")
                        if st.button(f"✅  Import {len(_f_picked)} Trade(s)", width='stretch',
                                     key="fidelity_import_trades", disabled=not _f_picked):
                            with st.spinner("Importing…"):
                                _counts = import_parsed_trades(_f_picked)
                            park_import_result("_fidelity_import_result", _counts)
                            st.rerun()
                        show_import_result("_fidelity_import_result")
                    else:
                        st.info(
                            "No trades were recognised. Check the **Raw statement text** "
                        "expander below to see what was read — the buy/sell wording or "
                        "layout may differ from what the parser expects."
                        )

                    # ── Cash flow ─────────────────────────────────────────────────
                    _fcash = _fres.get("cash_transactions", [])
                    if _fcash:
                        st.markdown(f"##### Deposits & Withdrawals  ·  {len(_fcash)}")
                        _fcdf = pd.DataFrame(_fcash)[["date", "type", "amount", "description"]].copy()
                        _fcdf.columns = ["Date", "Type", "Amount ($)", "Description"]
                        st.dataframe(_fcdf, width='stretch', hide_index=True)

                    # ── Equity / month-end balance ────────────────────────────────
                    _fnav = _fres.get("daily_nav", [])
                    if _fnav:
                        st.markdown("##### Account Balance & Cash Flow → Equity Curve")
                        _fnavdf = pd.DataFrame(_fnav)[["date", "balance", "contributions", "withdrawals"]].copy()
                        _fnavdf.columns = ["Date", "Balance ($)", "Contributions ($)", "Withdrawals ($)"]
                        st.dataframe(_fnavdf, width='stretch', hide_index=True)
                        st.caption(
                            "Imports the month-end account value (plus this month's deposits "
                        "and withdrawals) as one equity-curve entry. Import one statement "
                        "per month to build the full curve."
                        )
                        if st.button(f"✅  Import {len(_fnav)} Balance Entry(ies)", width='stretch',
                                     key="fidelity_import_nav"):
                            for _nr in _fnav:
                                upsert_equity_entry(
                                    _nr["date"], float(_nr["balance"]),
                                    float(_nr.get("contributions", 0.0)),
                                    float(_nr.get("withdrawals", 0.0)),
                                )
                            _cached_load_equity_entries.clear()
                            _bust("_v_equity")
                            st.success(f"Imported {len(_fnav)} equity entry(ies).")
                            st.rerun()

                    # ── Debug + clear ─────────────────────────────────────────────
                    with st.expander("🔎  Raw statement text (for troubleshooting)"):
                        st.text((_fres.get("raw_text") or "")[:20000])
                    if st.button("🗑️  Clear", key="fidelity_clear"):
                        st.session_state.pop("_fidelity_result", None)
                        st.rerun()

    if _sub == S_HEALTH:
        # ── Reconcile Open Positions ───────────────────────────────────────────────
        # The broker is the source of truth: whatever it says is held is what the
        # log's open positions should add up to. Fetch its positions, net both sides
        # per contract (reconcile.py), and offer the adds and closes that make the
        # log agree. Nothing is written until the changes are reviewed and applied.
        import datetime as _dt
        st.markdown("#### ⚖️ Reconcile Open Positions")
        st.caption(
            "Compares what the log shows as open with what your broker actually holds, "
        "and treats the broker as correct. Positions the log is missing get added, "
        "positions the broker no longer holds get closed, and size differences are "
        "evened up. Oldest trades are closed first. Review every change before applying."
        )
        _rc_msg = st.session_state.pop("_rc_applied", None)
        if _rc_msg:
            (st.warning if _rc_msg["errors"] else st.success)(
                f"Applied {_rc_msg['done']} change(s)."
                + ("\n\n" + "\n".join(f"• {e}" for e in _rc_msg["errors"]) if _rc_msg["errors"] else "")
            )
        if _recon is None:
            st.warning("The reconciliation module (reconcile.py) is missing. Install the latest "
                   "update to get it.")
        else:
            _RC_SCHWAB = "Schwab (live)"
            _RC_IB     = "Interactive Brokers (TWS / Gateway)"
            _RC_CSV    = "Positions file (any broker)"
            _rc_srcs = []
            if _cur_broker == "schwab" and _schwab_mod is not None:
                _rc_srcs.append(_RC_SCHWAB)
            if _cur_broker == "ib" and _ib_mod.is_available():
                _rc_srcs.append(_RC_IB)
            _rc_srcs.append(_RC_CSV)
            _rc_src = st.radio("Get broker positions from", _rc_srcs, horizontal=True, key="rc_src")

            if _rc_src == _RC_SCHWAB:
                if st.button("📥  Fetch positions from Schwab", key="rc_fetch_schwab"):
                    _k, _s = settings.get("schwab_app_key", ""), settings.get("schwab_secret", "")
                    with st.spinner("Contacting Schwab…"):
                        _h, _num, _err = _schwab_mod.resolve_account_hash(
                            _k, _s, settings.get("schwab_account_number", ""))
                        _pos, _err = (_schwab_mod.get_positions(_k, _s, _h) if not _err else ([], _err))
                    if _err:
                        st.error(_err)
                    else:
                        st.session_state["_rc_broker"] = {
                            "id": f"schwab-{_dt.datetime.now():%H%M%S}", "label": f"Schwab ••••{_num[-4:]}",
                            "schwab_acct": _num, "positions": _pos,
                            "at": _dt.datetime.now().strftime("%H:%M:%S"),
                        }
                        st.rerun()
                st.caption("Uses the Schwab account selected above.")
            elif _rc_src == _RC_IB:
                if st.button("📥  Fetch positions from IB", key="rc_fetch_ib"):
                    try:
                        with st.spinner("Contacting TWS / Gateway…"):
                            with _ib_mod.IBClient(settings.get("ib_host", "127.0.0.1"),
                                                  int(settings.get("ib_port", "7497") or 7497),
                                                  int(settings.get("ib_client_id", "1") or 1)) as _ibc:
                                _pos = _ibc.get_positions()
                        st.session_state["_rc_broker"] = {
                            "id": f"ib-{_dt.datetime.now():%H%M%S}", "label": "Interactive Brokers",
                            "positions": _pos, "at": _dt.datetime.now().strftime("%H:%M:%S"),
                        }
                        st.rerun()
                    except Exception as _e:
                        st.error(f"Couldn't reach TWS / Gateway: {_e}")
            else:
                st.caption(
                    "Export your positions from the broker's website as CSV (Fidelity: "
                "Positions → Download; Schwab: Positions → Export) or make your own with "
                "**Symbol**, **Quantity** and optionally **Average Cost** columns. Short "
                "positions have a negative quantity. Options can be OCC symbols "
                "(AAPL260918C00200000), Fidelity style (-AAPL260918C200) or Schwab style "
                "(AAPL 09/18/2026 200.00 C)."
                )
                _rc_file = st.file_uploader("Positions CSV", type=["csv"], key="rc_csv")
                if _rc_file is not None:
                    _rc_fid = f"csv-{_rc_file.name}-{_rc_file.size}"
                    if (st.session_state.get("_rc_broker") or {}).get("id") != _rc_fid:
                        _pos, _err = _recon.parse_positions_csv(_rc_file.getvalue())
                        if _err:
                            st.error(_err)
                        else:
                            st.session_state["_rc_broker"] = {
                                "id": _rc_fid, "label": _rc_file.name, "positions": _pos,
                                "at": _dt.datetime.now().strftime("%H:%M:%S"),
                            }

            _rcb = st.session_state.get("_rc_broker")
            if _rcb:
                _rc_pos = _rcb["positions"]
                st.caption(f"Broker positions: **{_rcb['label']}**, fetched {_rcb['at']} "
                       f"({len(_rc_pos)} line{'s' if len(_rc_pos) != 1 else ''}).")
                if not _rc_pos and str(_rcb.get("id", "")).startswith("ib-"):
                    st.warning(
                        "TWS / Gateway connected but reported **no open positions**. Check that "
                        "TWS is logged in to the account that holds the positions (live vs paper: "
                        "port 7496/4001 is live, 7497/4002 is paper), that TWS has finished loading, "
                        "and see Settings → Log for which account(s) IB reported.")
                _rcc1, _rcc2 = st.columns(2)
                _rc_baccts = sorted({p.get("account") for p in _rc_pos if p.get("account")})
                if len(_rc_baccts) > 1:
                    _rc_bacct = _rcc1.selectbox("Broker account", ["All"] + _rc_baccts,
                                                key=f"rc_bacct_{_rcb['id']}")
                    if _rc_bacct != "All":
                        _rc_pos = [p for p in _rc_pos if p.get("account") == _rc_bacct]

                # Default the log side to the account this broker account is named
                # as (Schwab aliases), else the last one used, else everything.
                _RC_ALL = "All accounts"
                _rc_default = settings.get("reconcile_log_account", _RC_ALL)
                if _rcb.get("schwab_acct"):
                    try:
                        import json as _json
                        _rc_default = (_json.loads(settings.get("schwab_account_aliases", "{}")) or {}
                                       ).get(_rcb["schwab_acct"], _rc_default)
                    except ValueError:
                        pass
                _rc_lopts = [_RC_ALL] + all_accounts
                _rc_lacct = _rcc2.selectbox(
                    "Compare with Trade Log account", _rc_lopts,
                    index=_rc_lopts.index(_rc_default) if _rc_default in _rc_lopts else 0,
                    key=f"rc_lacct_{_rcb['id']}",
                    help="Pick the log account that holds this broker account's trades, or "
                     "positions from your other brokers will show as 'not held'.",
                )
                if _rc_lacct != settings.get("reconcile_log_account", _RC_ALL):
                    set_setting("reconcile_log_account", _rc_lacct)

                _rc_trades = _cached_load_trades(st.session_state["_v_trades"])
                _rc_open = _rc_trades[_rc_trades["exit_date"].isna()]
                if _rc_lacct != _RC_ALL:
                    _rc_open = _rc_open[_rc_open["account_name"].fillna("Default") == _rc_lacct]
                _rc_open_rows = _rc_open.astype(object).where(_rc_open.notna(), None).to_dict("records")
                _rc_rows = _recon.reconcile(_recon.log_positions(_rc_open_rows),
                                            _recon.broker_positions(_rc_pos))
                _rc_diff = [r for r in _rc_rows if r["status"] != _recon.MATCH]

                _rm1, _rm2, _rm3 = st.columns(3)
                _rm1.metric("Contracts compared", len(_rc_rows))
                _rm2.metric("Match", len(_rc_rows) - len(_rc_diff))
                _rm3.metric("Differ", len(_rc_diff))

                def _rc_q(v):
                    return fmt_qty(v) if abs(v) > _recon.QTY_TOL else "—"

                with st.expander("All positions compared", expanded=not _rc_diff):
                    if _rc_rows:
                        st.dataframe(pd.DataFrame([{
                            "Status":     _recon.STATUS_LABEL[r["status"]],
                            "Contract":   r["contract"],
                            "Log qty":    _rc_q(r["log_qty"]),
                            "Broker qty": _rc_q(r["broker_qty"]),
                            "Log avg":    fmt_price(r["log_avg"]) if r["log_avg"] is not None else "—",
                            "Broker avg": fmt_price(r["broker_avg"]) if r["broker_avg"] is not None else "—",
                        } for r in _rc_rows]), hide_index=True, width="stretch")
                    else:
                        st.caption("Nothing open on either side.")

                if not _rc_diff:
                    st.success("✅ The log's open positions match the broker.")
                else:
                    # Pre-fill prices: a close needs an exit price (expired options
                    # went out at 0 on expiry, stocks take the live quote), an add
                    # needs an entry price (whatever brings the log's average cost
                    # to the broker's).
                    _rc_today = _dt.date.today()
                    _rc_occ = {}
                    for r in _rc_diff:
                        if r["close_qty"] and r["key"][0] == "option" and not _recon.option_expired(r["key"]):
                            _rc_occ[r["key"]] = _get_live_ticker(r["trades"][0])
                    try:
                        _rc_live = get_live_data(tuple(sorted(set(_rc_occ.values())))) if _rc_occ else {}
                    except Exception:
                        _rc_live = {}

                    def _rc_side(q):
                        return "short" if q < 0 else "long"

                    _rc_ed_rows = []
                    for i, r in enumerate(_rc_diff):
                        _cp, _cd = None, _rc_today
                        if r["close_qty"]:
                            if _recon.option_expired(r["key"]):
                                _cp, _cd = 0.0, _dt.date.fromisoformat(r["key"][2])
                            elif r["key"][0] == "stock":
                                _exch = str(r["trades"][0].get("exchange") or "")
                                _lp = _get_single_live_price(r["key"][1], _exch)
                                if _lp is not None:
                                    _cp = listing_to_usd(_lp, _yf_symbol(r["key"][1], _exch))
                            else:
                                _cp = (_rc_live.get(_rc_occ.get(r["key"]), {}) or {}).get("price")
                        _ap = None
                        if r["add_qty"]:
                            _ap = (_recon.implied_add_price(r["log_qty"], r["log_avg"],
                                                            r["broker_qty"], r["broker_avg"])
                                   if r["status"] == _recon.QTY else r["broker_avg"])
                        _ntr = len(r["trades"])
                        if r["status"] == _recon.CURRENCY:
                            _act = (f"Delete {_ntr} currency trade{'s' if _ntr != 1 else ''} "
                                    f"(IDs {', '.join(str(x) for x in r['remove_ids'])})")
                        elif r["status"] == _recon.OFFSET:
                            _npair = len(r["offsets"])
                            _act = (f"Close the earlier trade{'s' if _npair != 1 else ''} with the later "
                                f"opposite one{'s' if _npair != 1 else ''} at "
                                    + ", ".join(f"{fmt_qty(o['qty'])} @ {fmt_price(o['price'])}"
                                                for o in r["offsets"]))
                        elif r["status"] == _recon.MISSING:
                            _act = f"Add {_rc_side(r['add_qty'])} {fmt_qty(abs(r['add_qty']))}"
                        elif r["status"] == _recon.EXTRA:
                            _act = f"Close all {fmt_qty(r['close_qty'])} ({_ntr} trade{'s' if _ntr != 1 else ''})"
                        elif r["status"] == _recon.FLIPPED:
                            _act = (f"Close {_rc_side(r['log_qty'])} {fmt_qty(r['close_qty'])}, "
                                f"add {_rc_side(r['add_qty'])} {fmt_qty(abs(r['add_qty']))}")
                        elif r["close_qty"]:
                            _act = f"Close {fmt_qty(r['close_qty'])} (oldest first)"
                        else:
                            _act = f"Add {fmt_qty(abs(r['add_qty']))} to trade ID {int(r['trades'][-1]['id'])}"
                        _rc_ed_rows.append({
                            "#": i, "Apply": True,
                            "Status": _recon.STATUS_LABEL[r["status"]],
                            "Contract": r["contract"],
                            "Log": _rc_q(r["log_qty"]), "Broker": _rc_q(r["broker_qty"]),
                            "Change": _act,
                            "Exit Price": round(float(_cp), 4) if _cp is not None else None,
                            "Entry Price": round(float(_ap), 4) if _ap is not None else None,
                            "Date": _cd,
                        })
                    st.markdown("##### Changes to make the log match")
                    st.caption(
                        "Prices are USD per share (per contract unit for options). **Exit Price** "
                    "is needed where something is closed, **Entry Price** where something is "
                    "added. The broker doesn't report when a missing position was opened, so "
                    "**Date** defaults to today — change it if you know better. 🔀 rows need "
                    "neither: the later trade was the fill that closed the earlier one, so its "
                    "own price and date become the exit. 💱 rows are currency conversions "
                    "imported as trades; applying deletes them. Untick a row to leave it alone."
                    )
                    # Keyed on what's being reconciled so a new fetch, another account
                    # or a changed log builds a fresh table instead of keeping edits
                    # typed against different rows.
                    _rc_sig = hash((_rcb["id"], _rc_lacct, tuple(
                        (r["key"], r["log_qty"], r["broker_qty"]) for r in _rc_diff)))
                    _rc_ed = st.data_editor(
                        pd.DataFrame(_rc_ed_rows), key=f"rc_editor_{_rc_sig}",
                        hide_index=True, width="stretch",
                        disabled=["#", "Status", "Contract", "Log", "Broker", "Change"],
                        column_config={
                            "#": None,
                            "Apply": st.column_config.CheckboxColumn(width="small"),
                            "Exit Price": st.column_config.NumberColumn(min_value=0.0, format="%.4f"),
                            "Entry Price": st.column_config.NumberColumn(min_value=0.0, format="%.4f"),
                            "Date": st.column_config.DateColumn(),
                        },
                    )
                    _rc_sel = [(int(e["#"]), e) for _, e in _rc_ed.iterrows() if e["Apply"]]
                    if st.button(f"✅  Apply {len(_rc_sel)} change(s)", type="primary",
                                 key="rc_apply", disabled=not _rc_sel):
                        _rc_problems = []
                        for i, e in _rc_sel:
                            r = _rc_diff[i]
                            if r["close_qty"] and pd.isna(e["Exit Price"]):
                                _rc_problems.append(f"{r['contract']}: needs an exit price")
                            if r["add_qty"] and pd.isna(e["Entry Price"]):
                                _rc_problems.append(f"{r['contract']}: needs an entry price")
                        if _rc_problems:
                            st.warning("\n".join(f"• {p}" for p in _rc_problems))
                        else:
                            _note = f"Reconciled to {_rcb['label']} on {_rc_today.isoformat()}"
                            _done, _errs = 0, []
                            for i, e in _rc_sel:
                                r = _rc_diff[i]
                                _d = pd.Timestamp(e["Date"]).date() if not pd.isna(e["Date"]) else _rc_today
                                try:
                                    if r.get("remove_ids"):
                                        bulk_delete_trades(r["remove_ids"])
                                    for _o in r.get("offsets") or []:
                                        apply_offset_pair(_o["open_id"], _o["close_id"], _o["qty"], _note)
                                    if r["close_qty"]:
                                        _xp = float(e["Exit Price"])
                                        for _tid, _q, _held in _recon.plan_closes(r["trades"], r["close_qty"]):
                                            _t = next(t for t in r["trades"] if int(t["id"]) == _tid)
                                            _ccy = trade_currency(_t)
                                            _fx = get_fx_rate_at_date(_ccy, str(_d)) if _ccy != "USD" else 1.0
                                            if _q >= _held - _recon.QTY_TOL:
                                                close_open_trade(_tid, _d, _xp, fx_rate_exit=_fx, add_note=_note)
                                            else:
                                                partial_exit_trade(_tid, _q, _xp, _d, fx_rate_exit=_fx)
                                    if r["add_qty"]:
                                        _np = float(e["Entry Price"])
                                        if r["status"] == _recon.QTY:
                                            update_position(int(r["trades"][-1]["id"]), abs(r["add_qty"]),
                                                            _np, _d.isoformat())
                                        else:
                                            _inst, _tkr, _exp, _k, _cpt = r["key"]
                                            add_trade(
                                                _d, _tkr, abs(r["add_qty"]), _np, None, None,
                                                _note + " — added because the broker holds it.",
                                                False, None, [],
                                                instrument_type=_inst, expiration=_exp or None,
                                                strike=_k, option_type=_cpt or None,
                                                multiplier=r["multiplier"], side=_rc_side(r["add_qty"]),
                                                account_name=_rc_lacct if _rc_lacct != _RC_ALL else "Default",
                                            )
                                    _done += 1
                                except Exception as _ex:
                                    _errs.append(f"{r['contract']}: {_ex}")
                            st.session_state["_rc_applied"] = {"done": _done, "errors": _errs}
                            applog("WARNING" if _errs else "INFO", "Reconcile",
                                   f"Reconcile with {_rcb['label']}: {_done} change(s) applied, "
                                   f"{len(_errs)} failed", "\n".join(_errs))
                            st.rerun()

        # ── Find Duplicate Imports ─────────────────────────────────────────────────
        st.divider()
        st.markdown("#### 🔍 Find Duplicate Imports")
        st.caption(
            "Scans your trade log for trades that look like the same fill imported "
        "more than once — matching on ticker, side, entry date, quantity, and "
        "entry price. Nothing is deleted until you review each group and confirm."
        )

        if st.button("🔍  Scan for duplicates", key="dupe_scan_btn"):
            _groups = find_duplicate_trade_groups()
            st.session_state["_dupe_groups"]  = _groups
            st.session_state["_dupe_scanned"] = True
            st.session_state["_dupe_del_confirm"] = False
            # Seed deletion defaults once: keep the lowest-id copy, suggest deleting
            # the rest. Seeding session_state (instead of passing value= alongside
            # key=) keeps each checkbox sticky across reruns without warnings.
            for _g in _groups:
                for _mi, _m in enumerate(sorted(_g["trades"], key=lambda t: t["id"])):
                    st.session_state[f"_dupe_del_{_m['id']}"] = _mi > 0

        if st.session_state.get("_dupe_scanned"):
            _dupe_groups = st.session_state.get("_dupe_groups", [])
            if not _dupe_groups:
                st.success("No duplicate trades found. ✅")
            else:
                _n_extra = sum(len(g["trades"]) - 1 for g in _dupe_groups)
                st.warning(
                    f"Found {len(_dupe_groups)} duplicate group(s) — {_n_extra} trade(s) "
                "look like redundant copies. Review and check the ones to delete."
                )
                _del_ids: list = []
                for _g in _dupe_groups:
                    _members = sorted(_g["trades"], key=lambda t: t["id"])
                    _head    = _members[0]
                    _exp_label = (
                        f"**{_head['ticker']}** · {_head.get('side') or 'long'} · "
                    f"{fmt_qty(_head['quantity'])} @ {fmt_price(_head['entry_price'])} · "
                    f"{str(_head.get('entry_date') or '')[:10]} · {len(_members)} copies"
                    )
                    with st.expander(_exp_label, expanded=True):
                        for _m in _members:
                            _exit_txt = (
                                f" · exit {str(_m['exit_date'])[:10]} @ {fmt_price(_m['exit_price'])}"
                                if _m.get("exit_date") else " · open"
                            )
                            _note_txt = (_m.get("notes") or "").strip()
                            if len(_note_txt) > 70:
                                _note_txt = _note_txt[:70] + "…"
                            _checked = st.checkbox(
                                f"ID {_m['id']}{_exit_txt}" + (f" · {_note_txt}" if _note_txt else ""),
                                key=f"_dupe_del_{_m['id']}",
                            )
                            if _checked:
                                _del_ids.append(int(_m["id"]))

                st.divider()
                if _del_ids:
                    if not st.session_state.get("_dupe_del_confirm"):
                        if st.button(f"🗑️  Delete {len(_del_ids)} selected duplicate(s)",
                                     key="dupe_del_btn", type="primary"):
                            st.session_state["_dupe_del_confirm"] = True
                            st.rerun()
                    else:
                        st.error(
                            f"Permanently delete {len(_del_ids)} trade(s)? "
                        "This also removes their lots, dividends, and tags. Cannot be undone."
                        )
                        _dcc1, _dcc2 = st.columns(2)
                        if _dcc1.button("Yes, delete", key="dupe_del_yes"):
                            bulk_delete_trades(_del_ids)
                            st.session_state["_dupe_del_confirm"] = False
                            st.session_state.pop("_dupe_groups",  None)
                            st.session_state.pop("_dupe_scanned", None)
                            st.success(f"Deleted {len(_del_ids)} duplicate trade(s).")
                            st.rerun()
                        if _dcc2.button("Cancel", key="dupe_del_no"):
                            st.session_state["_dupe_del_confirm"] = False
                            st.rerun()
                else:
                    st.info("No copies checked — tick the trade(s) you want to remove above.")

        # ── Find Scale-In / Scale-Out Lots ────────────────────────────────────────
        st.divider()
        st.markdown("#### 🧩 Consolidate Scaled Positions")
        st.caption(
            "Broker imports log one trade per fill, so scaling into or out of a "
        "position leaves several open rows on the same ticker. This finds trades "
        "that were entered while an earlier trade on the same instrument, side and "
        "account was still open, and merges each cluster into one trade with an "
        "average entry price and a full lot history — the same shape the "
        "**Add to position** / **Partial exit** actions produce. Nothing changes "
        "until you review each group and confirm."
        )

        _sc_c1, _sc_c2 = st.columns([1, 2])
        _sc_same_day = _sc_c2.checkbox(
            "Treat an entry on the same day an earlier trade closed as part of the same position",
            key="scale_same_day",
            help="Off by default: without intraday times, a same-day re-entry looks identical "
             "to a same-day add, so it's safer to leave those as separate trades.",
        )
        if _sc_c1.button("🧩  Scan for scaled positions", key="scale_scan_btn"):
            _sgroups = find_scale_groups(same_day_overlaps=_sc_same_day)
            _all_ids = [int(t["id"]) for g in _sgroups for t in g["trades"]]
            _lots_all = load_lots_for_trades(_all_ids)
            for _g in _sgroups:
                _g["summary"] = summarize_scale_group(_g["trades"], _lots_all)
            st.session_state["_scale_groups"]  = _sgroups
            st.session_state["_scale_scanned"] = True
            st.session_state["_scale_confirm"] = False
            # Seed one "merge this group" checkbox per group, keyed by the survivor id.
            for _g in _sgroups:
                st.session_state[f"_scale_merge_{_g['trades'][0]['id']}"] = True

        # Outcome of the last consolidation, kept until acknowledged so it survives
        # the rerun that refreshes the trade log.
        _scale_result = st.session_state.get("_scale_result")
        if _scale_result:
            if _scale_result["merged"]:
                st.success(
                    f"✅  Consolidated {len(_scale_result['merged'])} position(s):\n\n- "
                    + "\n- ".join(_scale_result["merged"])
                )
            if _scale_result["errors"]:
                st.warning("Some groups could not be merged:\n\n- " + "\n- ".join(_scale_result["errors"]))
            if st.button("✓  OK", key="scale_result_ok"):
                st.session_state.pop("_scale_result", None)
                st.rerun()

        if st.session_state.get("_scale_scanned"):
            _scale_groups = st.session_state.get("_scale_groups", [])
            if not _scale_groups:
                st.success("No scaled positions found — every trade stands alone. ✅")
            else:
                _n_rows = sum(len(g["trades"]) for g in _scale_groups)
                st.warning(
                    f"Found {len(_scale_groups)} scaled position(s) spread across {_n_rows} trade rows. "
                "Untick any group you want to keep as separate trades."
                )
                _merge_groups: list = []
                for _g in _scale_groups:
                    _members = _g["trades"]
                    _head    = _members[0]
                    _sm      = _g["summary"]
                    _status  = (
                        f"open · {fmt_qty(_sm['remaining'])} remaining"
                        if _sm["is_open"] else
                        f"closed {fmt_date(_sm['exit_date'])} @ {fmt_price(_sm['avg_exit'])}"
                    )
                    _exp_label = (
                        f"**{_head['ticker']}** · {_head.get('side') or 'long'} · "
                    f"{len(_members)} rows → {fmt_qty(_sm['bought'])} @ avg {fmt_price(_sm['avg_entry'])} · "
                    f"{fmt_date(_sm['entry_date'])} · {_status}"
                    )
                    with st.expander(_exp_label, expanded=True):
                        _rows = []
                        for _m in _members:
                            _rows.append({
                                "ID":     int(_m["id"]),
                                "Entry":  fmt_date(str(_m["entry_date"])[:10]),
                                "Qty":    fmt_qty(_m["quantity"]),
                                "Price":  fmt_price(_m["entry_price"]),
                                "Exit":   fmt_date(str(_m["exit_date"])[:10]) if _m.get("exit_date") else "open",
                                "Exit $": fmt_price(_m["exit_price"]) if _m.get("exit_price") is not None else "",
                                "Notes":  ((_m.get("notes") or "").strip()[:60]),
                            })
                        st.dataframe(pd.DataFrame(_rows), hide_index=True, width="stretch")
                        _pv = (
                            f"**Merged →** trade #{_head['id']} · entry {fmt_date(_sm['entry_date'])} · "
                        f"{_sm['n_buys']} buy lot(s) totalling {fmt_qty(_sm['bought'])} @ avg {fmt_price(_sm['avg_entry'])}"
                        )
                        if _sm["n_exits"]:
                            _pv += f" · {_sm['n_exits']} exit lot(s) totalling {fmt_qty(_sm['sold'])}"
                        _pv += " · " + (
                            f"still open with {fmt_qty(_sm['remaining'])}"
                            if _sm["is_open"] else
                            f"closed {fmt_date(_sm['exit_date'])} @ avg {fmt_price(_sm['avg_exit'])}"
                        )
                        st.markdown(_pv)
                        if st.checkbox("Consolidate this group", key=f"_scale_merge_{_head['id']}"):
                            _merge_groups.append(_g)

                st.divider()
                if _merge_groups:
                    _n_gone = sum(len(g["trades"]) - 1 for g in _merge_groups)
                    if not st.session_state.get("_scale_confirm"):
                        if st.button(f"🧩  Consolidate {len(_merge_groups)} selected group(s)",
                                     key="scale_merge_btn", type="primary"):
                            st.session_state["_scale_confirm"] = True
                            st.rerun()
                    else:
                        st.error(
                            f"Merge {len(_merge_groups)} group(s)? {_n_gone} trade row(s) will be folded into "
                        "the earliest trade of each group (its tags, attachments and dividends move with it) "
                        "and then removed. Cannot be undone."
                        )
                        _scc1, _scc2 = st.columns(2)
                        if _scc1.button("Yes, consolidate", key="scale_merge_yes"):
                            _merged, _errs = [], []
                            for _g in _merge_groups:
                                try:
                                    _sid = consolidate_trades([int(t["id"]) for t in _g["trades"]])
                                    _merged.append(
                                        f"**{_g['trades'][0]['ticker']}** — {len(_g['trades'])} rows → trade #{_sid}"
                                    )
                                except Exception as _e:
                                    _errs.append(f"{_g['trades'][0]['ticker']}: {_e}")
                            st.session_state["_scale_confirm"] = False
                            st.session_state.pop("_scale_groups",  None)
                            st.session_state.pop("_scale_scanned", None)
                            # The rerun below wipes anything drawn now — stash the
                            # outcome so the next run can show it until dismissed.
                            st.session_state["_scale_result"] = {"merged": _merged, "errors": _errs}
                            st.rerun()
                        if _scc2.button("Cancel", key="scale_merge_no"):
                            st.session_state["_scale_confirm"] = False
                            st.rerun()
                else:
                    st.info("No groups selected — tick the ones you want merged above.")


# ════════════════════════════════════════════════════════════════════════════════
# PAGE — SETTINGS
# ════════════════════════════════════════════════════════════════════════════════

if page == P_SETTINGS and _sub != S_TAGS:

    s_acct_val    = float(settings.get("account_balance",    0))
    s_equity_val  = float(settings.get("starting_equity",    100000))
    s_date_str    = settings.get("starting_date", "")
    s_pct_yellow  = float(settings.get("pct_account_yellow", 5))
    s_pct_red     = float(settings.get("pct_account_red",    10))
    s_stop_unit   = settings.get("stop_dist_unit", "%")
    s_stop_yellow = float(settings.get("stop_dist_yellow",   5))
    s_stop_red    = float(settings.get("stop_dist_red",      2))
    s_date_fmt    = resolve_date_format(settings)

    if _sub == S_DISPLAY:
        # ── Theme ─────────────────────────────────────────────────────────────────
        with st.form("settings_theme_form"):
            st.markdown("#### Theme")
            _theme_options = list(THEMES.keys())
            _theme_labels  = [THEMES[k]["label"] for k in _theme_options]
            _cur_theme_idx = _theme_options.index(_theme_key) if _theme_key in _theme_options else 0
            _new_theme_idx = st.radio(
                "App theme",
                options=range(len(_theme_options)),
                format_func=lambda i: _theme_labels[i],
                index=_cur_theme_idx,
                horizontal=True,
            )
            if st.form_submit_button("💾  Save Theme", width='stretch'):
                _picked = _theme_options[_new_theme_idx]
                set_setting("app_theme", _picked)
                _bust("_v_settings")
                # Everything but the data tables recolors instantly via CSS. The
                # tables follow the light/dark base chosen at launch, so crossing the
                # light<->dark line needs a relaunch (handled below).
                _running_base = (st.get_option("theme.base") or "dark").lower()
                _new_family   = _THEME_FAMILY.get(_picked, "dark")
                if _new_family != _running_base:
                    st.session_state["_theme_restart_pending"] = _theme_labels[_new_theme_idx]
                st.rerun()

        # Restart prompt — only when the light/dark family changed so the data tables
        # can be recolored to match. Auto-relaunch works when launched via launch.py.
        if st.session_state.get("_theme_restart_pending"):
            _rs_lbl = st.session_state["_theme_restart_pending"]
            _supervised = os.environ.get("TRADELOG_SUPERVISED") == "1"
            if st.session_state.get("_theme_restart_running"):
                st.info("🔄  Restarting Trade Log… this page will refresh automatically "
                    "in a few seconds.")
                _trigger_supervised_restart()
            elif _supervised:
                st.warning(
                    f"**{_rs_lbl}** is a different (light/dark) theme family. The data "
                "tables need a quick restart to recolor to match — everything else "
                "has already updated."
                )
                _rc1, _rc2 = st.columns(2)
                if _rc1.button("🔄  Restart now", type="primary", width='stretch',
                               key="theme_restart_now"):
                    st.session_state["_theme_restart_running"] = True
                    st.rerun()
                if _rc2.button("Later", width='stretch', key="theme_restart_later"):
                    st.session_state.pop("_theme_restart_pending", None)
                    st.rerun()
            else:
                st.info(
                    f"**{_rs_lbl}** applied. The data tables will match the new "
                "light/dark theme the next time you start Trade Log."
                )
                st.session_state.pop("_theme_restart_pending", None)

        st.divider()

        # ── Display ───────────────────────────────────────────────────────────────
        with st.form("settings_display_form"):
            st.markdown("#### Display")
            # Every format is spelled out as its own choice rather than hiding US
            # order behind an "off" toggle.
            _fmt_keys = list(DATE_FORMATS)
            new_date_fmt = st.radio(
                "Date format",
                options=_fmt_keys,
                format_func=lambda k: DATE_FORMATS[k][1],
                index=_fmt_keys.index(s_date_fmt) if s_date_fmt in _fmt_keys else 0,
                horizontal=True,
                help="Changes date display format across the entire app.",
            )
            new_compact = st.toggle(
                "Compact layout",
                value=_compact,
                help="High-density layout: smaller text and controls, and most of the "
                 "whitespace between elements removed. Colors are unchanged.",
            )
            st.caption(
                "Compact layout fits roughly twice as much on screen — useful on "
            "laptops or when scanning a long trade log."
            )
            if st.form_submit_button("💾  Save Display Settings", width='stretch'):
                set_setting("date_format", new_date_fmt)
                # Kept in step so anything still reading the old boolean agrees.
                set_setting("euro_dates", "1" if new_date_fmt == "euro" else "0")
                set_setting("compact_mode", "1" if new_compact else "0")
                _bust("_v_settings")
                st.success("Display settings saved.")
                st.rerun()

        st.divider()

        # ── Row Color Coding ──────────────────────────────────────────────────────
        with st.form("settings_color_form"):
            st.markdown("#### Row Color Coding")
            st.caption(
                "Highlight rows in the Trade Log based on whether each trade is "
            "open/closed and profitable/underwater. Colors apply to text or the entire row."
            )
            _rc_en  = settings.get("row_color_enabled", "0") == "1"
            _rc_sty = settings.get("row_color_style",   "text")
            _rc_op  = settings.get("color_open_profit",   "#2ecc71")
            _rc_ol  = settings.get("color_open_loss",     "#e74c3c")
            _rc_cp  = settings.get("color_closed_profit", "#27ae60")
            _rc_cl  = settings.get("color_closed_loss",   "#c0392b")
            rcc1, rcc2 = st.columns([1, 2])
            new_rc_en  = rcc1.toggle("Enable color coding", value=_rc_en)
            new_rc_sty = rcc2.radio("Apply to", ["text", "row"],
                                     index=0 if _rc_sty == "text" else 1,
                                     format_func=lambda x: "Text color" if x == "text" else "Row background",
                                     horizontal=True)
            if new_rc_en:
                rp1, rp2, rp3, rp4 = st.columns(4)
                new_rc_op = rp1.color_picker("Open — Profit",  value=_rc_op)
                new_rc_ol = rp2.color_picker("Open — Loss",    value=_rc_ol)
                new_rc_cp = rp3.color_picker("Closed — Profit", value=_rc_cp)
                new_rc_cl = rp4.color_picker("Closed — Loss",  value=_rc_cl)
            else:
                new_rc_op, new_rc_ol, new_rc_cp, new_rc_cl = _rc_op, _rc_ol, _rc_cp, _rc_cl
            if st.form_submit_button("💾  Save Color Settings", width='stretch'):
                set_setting("row_color_enabled",    "1" if new_rc_en else "0")
                set_setting("row_color_style",      new_rc_sty)
                set_setting("color_open_profit",    new_rc_op)
                set_setting("color_open_loss",      new_rc_ol)
                set_setting("color_closed_profit",  new_rc_cp)
                set_setting("color_closed_loss",    new_rc_cl)
                st.success("Color settings saved.")
                st.rerun()

        st.divider()

        # ── Multi-Currency ────────────────────────────────────────────────────────
        with st.form("settings_currency_form"):
            st.markdown("#### Multi-Currency")
            st.caption(
                "Adds the FX columns - P&L, Entry, and Exit in each trade's own currency - "
            "to the trade table.\n\n"
            "The default currency below pre-fills the Add Trade form; the picker "
            "there still overrides it per trade. "
            "Prices are converted at that date's rate and always stored in USD, so "
            "stats and totals stay comparable across currencies.\n\n"
            "Supported: "
                + ", ".join(f"**{c}**" for c in NATIVE_CURRENCIES if c != "USD")
                + ". FX rates sourced from Yahoo Finance."
            )
            _cur_mode_val  = settings.get("currency_mode", "0") == "1"
            _cur_native    = settings.get("native_currency", "USD")
            cx1, cx2 = st.columns(2)
            new_currency_mode   = cx1.toggle("Show native currency P&L",
                                              value=_cur_mode_val,
                                              help="Adds FX-adjusted P&L columns to the trade table.")
            _ccy_opts = list(NATIVE_CURRENCIES)
            new_native_currency = cx2.selectbox(
                "Default currency",
                options=_ccy_opts,
                index=_ccy_opts.index(_cur_native) if _cur_native in _ccy_opts else 0,
                help=(
                    "The currency the client holds their account in. New stock trades "
                "start on this currency; the picker on the Add Trade form overrides "
                "it per trade, and trades already logged keep the currency they "
                "were entered in. Options and futures are USD-only."
                ),
            )
            if st.form_submit_button("💾  Save Currency Settings", width='stretch'):
                set_setting("currency_mode",     "1" if new_currency_mode else "0")
                set_setting("native_currency",   new_native_currency)
                st.success("Currency settings saved.")
                st.rerun()
            if _cur_mode_val and _cur_native != "USD":
                _live_fx = get_fx_rate(_cur_native)
                st.info(f"Live rate: 1 {_cur_native} = {_live_fx:.4f} USD  (updates hourly)")


    if _sub == S_TRADING:
        # ── Account & Equity ──────────────────────────────────────────────────────
        with st.form("settings_account_form"):
            st.markdown("#### Account & Equity")
            ac1, ac2 = st.columns(2)
            new_acct_bal  = ac1.number_input("Account Balance ($)", min_value=0.0, step=1000.0,
                                             format="%.2f", value=s_acct_val,
                                             help="Used for % of Account column, Sharpe & Sortino")
            new_start_eq  = ac2.number_input("Starting Equity ($)", min_value=0.0, step=1000.0,
                                             format="%.2f", value=s_equity_val,
                                             help="Equity curve and benchmark normalisation starting value")

            use_custom_date = st.checkbox("Set custom starting date for equity curve", value=bool(s_date_str))
            if use_custom_date:
                try:
                    date_default = pd.to_datetime(s_date_str).date()
                except Exception:
                    date_default = pd.Timestamp.today().date()
                new_start_date = st.date_input("Starting Date", value=date_default)
            else:
                new_start_date = None

            if st.form_submit_button("💾  Save Account & Equity", width='stretch'):
                set_setting("account_balance", str(new_acct_bal))
                set_setting("starting_equity", str(new_start_eq))
                set_setting("starting_date",   new_start_date.isoformat() if new_start_date else "")
                st.success("Account & equity settings saved.")
                st.rerun()

        st.divider()

        # ── Alert Thresholds ──────────────────────────────────────────────────────
        with st.form("settings_thresholds_form"):
            st.markdown("#### Alert Thresholds")

            st.markdown("**% of Account**")
            st.caption("Cells in **% of Account** turn yellow / red when position size exceeds these thresholds.")
            pa1, pa2 = st.columns(2)
            new_pct_yellow = pa1.number_input("Yellow threshold (%)", min_value=0.0, step=0.5, format="%.1f", value=s_pct_yellow)
            new_pct_red    = pa2.number_input("Red threshold (%)",    min_value=0.0, step=0.5, format="%.1f", value=s_pct_red)

            st.markdown("**Distance from Stop**")
            st.caption("**Stop Dist** cells turn yellow / red when price is dangerously close to the stop.")
            sd1, sd2, sd3 = st.columns(3)
            new_stop_unit   = sd1.selectbox("Unit", ["%", "$", "ATR"],
                                            index=["%", "$", "ATR"].index(s_stop_unit))
            new_stop_yellow = sd2.number_input("Yellow threshold", min_value=0.0, step=0.1, format="%.2f", value=s_stop_yellow)
            new_stop_red    = sd3.number_input("Red threshold",    min_value=0.0, step=0.1, format="%.2f", value=s_stop_red)

            if st.form_submit_button("💾  Save Thresholds", width='stretch'):
                set_setting("pct_account_yellow", str(new_pct_yellow))
                set_setting("pct_account_red",    str(new_pct_red))
                set_setting("stop_dist_unit",     new_stop_unit)
                set_setting("stop_dist_yellow",   str(new_stop_yellow))
                set_setting("stop_dist_red",      str(new_stop_red))
                st.success("Threshold settings saved.")
                st.rerun()


    if _sub == S_ALERTS:
        # ── Email Alerts ──────────────────────────────────────────────────────────
        st.markdown("#### Email Alerts — Earnings Notifications")
        st.caption("Configure SMTP to receive email alerts when open positions have upcoming earnings.")

        with st.expander("📖  New here? How to set up email alerts (SMTP)", expanded=False):
            st.markdown("""
**What is SMTP?** It's the standard your email provider uses to *send* mail. Trade Log
uses your own email account to send alerts to yourself — nothing is routed through a
third-party server, and your password stays on this machine.

**You'll fill in five things in the form below:**

| Field | What to enter |
|---|---|
| **SMTP Host** | Your provider's outgoing mail server (see the table below) |
| **Port** | Almost always **587** (TLS). Leave it unless your provider says otherwise. |
| **SMTP Username** | Your full email address |
| **SMTP Password** | An **App Password**, *not* your normal login password (see step 2) |
| **Send Alerts To** | Where alerts should land — usually your own email address |

**Step 1 — Find your provider's SMTP host:**

| Provider | SMTP Host | Port |
|---|---|---|
| Gmail | `smtp.gmail.com` | 587 |
| Outlook / Office 365 | `smtp.office365.com` | 587 |
| Yahoo Mail | `smtp.mail.yahoo.com` | 587 |
| iCloud Mail | `smtp.mail.me.com` | 587 |

If your provider isn't listed, search *"[provider name] SMTP settings"* — you're looking
for the **outgoing server** and **port 587**.

**Step 2 — Create an App Password (important!):**

Most providers block apps from signing in with your normal password. Instead you create a
one-off "App Password" dedicated to Trade Log:

- **Gmail:** Turn on 2-Step Verification, then go to
  *myaccount.google.com → Security → App passwords*, create one, and paste the
  16-character code into the **SMTP Password** field.
- **Outlook / Yahoo / iCloud:** Enable two-factor authentication, then look for
  *App passwords* (or *App-specific password*) in your account security settings.

**Step 3 — Fill in the form, click 💾 Save Email Settings, then hit 📧 Send Test Email.**
If the test lands in your inbox, you're done. If it fails, double-check the host, that the
port is 587, and that you used an App Password rather than your login password.
""")

        s_smtp_host  = settings.get("smtp_host",            "")
        s_smtp_port  = settings.get("smtp_port",            "587")
        s_smtp_user  = settings.get("smtp_user",            "")
        s_smtp_pass  = settings.get("smtp_pass",            "")
        s_smtp_to    = settings.get("smtp_to",              "")
        s_email_thr  = int(settings.get("email_threshold_days", "5") or 5)

        with st.form("email_settings_form"):
            em1, em2 = st.columns([3, 1])
            new_smtp_host = em1.text_input("SMTP Host",     value=s_smtp_host, placeholder="example: smtp.gmail.com")
            new_smtp_port = em2.number_input("Port",        value=int(s_smtp_port or 587),
                                             min_value=1, max_value=65535, step=1, format="%d")
            new_smtp_user = st.text_input("SMTP Username",  value=s_smtp_user, placeholder="you@example.com")
            new_smtp_pass = st.text_input("SMTP Password",  value=s_smtp_pass, type="password",
                                          help="For Gmail, use an App Password (not your account password).")
            new_smtp_to   = st.text_input("Send Alerts To", value=s_smtp_to,   placeholder="you@example.com")
            new_email_thr = st.number_input("Alert threshold (trading days to earnings)",
                                            min_value=1, max_value=60, value=s_email_thr, step=1, format="%d")
            if st.form_submit_button("💾  Save Email Settings", width='stretch'):
                set_setting("smtp_host",            new_smtp_host)
                set_setting("smtp_port",            str(int(new_smtp_port)))
                set_setting("smtp_user",            new_smtp_user)
                set_setting("smtp_pass",            new_smtp_pass)
                set_setting("smtp_to",              new_smtp_to)
                set_setting("email_threshold_days", str(int(new_email_thr)))
                st.success("Email settings saved.")
                st.rerun()

        # Test / manual send buttons
        eb1, eb2 = st.columns(2)
        if eb1.button("📧  Send Test Email", width='stretch'):
            _test_settings = get_all_settings()
            _err = send_earnings_email(
                [{"ticker": "TEST", "earnings_date": str(pd.Timestamp.today().date()), "bdays": 0}],
                _test_settings,
            )
            if _err:
                st.error(f"Failed: {_err}")
            else:
                st.success("Test email sent!")

        if eb2.button("📬  Check Earnings & Send Alerts Now", width='stretch'):
            _open_trades = _cached_load_trades(st.session_state["_v_trades"])
            _open_trades = _open_trades[_open_trades.apply(_is_open, axis=1)]
            _thr  = int(get_setting("email_threshold_days", "5") or 5)
            _alerts = []
            for _, _r in _open_trades.iterrows():
                _manual = _r.get("earnings_date")
                _ed = (_manual if _manual and not pd.isna(_manual) and str(_manual).strip()
                       else fetch_next_earnings(_r["ticker"]))
                if _ed:
                    try:
                        _bd = int(np.busday_count(pd.Timestamp.today().date(),
                                                  pd.to_datetime(_ed).date()))
                        if 0 <= _bd <= _thr:
                            _alerts.append({"ticker": _r["ticker"], "earnings_date": _ed, "bdays": _bd})
                    except Exception:
                        pass
            if _alerts:
                _cur_settings = get_all_settings()
                _err = send_earnings_email(_alerts, _cur_settings)
                if _err:
                    st.error(f"Email failed: {_err}")
                else:
                    set_setting("email_last_sent", str(pd.Timestamp.today().date()))
                    st.success(f"Sent alert for {len(_alerts)} position(s).")
            else:
                st.info(f"No open positions have earnings within {_thr} trading days.")


    if _sub == S_SYNC:
        # ── App Mode ──────────────────────────────────────────────────────────────
        with st.form("settings_mode_form"):
            st.markdown("#### App Mode")
            st.caption(
                "**Offline mode** is safe — no broker calls are made automatically. "
            "**Connected to Broker** enables auto-connect and auto-sync features on 🔗 Data → 🔌 Brokers."
            )
            _cur_mode  = settings.get("app_mode", "demo")
            _mode_opts = ["demo", "live"]
            new_mode   = st.radio(
                "Mode",
                _mode_opts,
                index=_mode_opts.index(_cur_mode) if _cur_mode in _mode_opts else 0,
                format_func=lambda m: "📴  Offline (safe, no broker calls)" if m == "demo" else "🟢  Connected to Broker (auto-sync enabled)",
                horizontal=True,
            )
            if st.form_submit_button("💾  Save App Mode", width='stretch'):
                set_setting("app_mode", new_mode)
                st.success(f"App mode set to {'Connected to Broker' if new_mode == 'live' else 'Offline'}. Restart or reload to apply badge.")
                st.rerun()


    if _sub == S_TRADING:
        # ── Commission Defaults ───────────────────────────────────────────────────
        with st.form("settings_commission_form"):
            st.markdown("#### Commission Defaults")
            st.caption(
                "Default commissions pre-filled in the trade entry form. "
            "You can override per trade. Set to 0 if you trade commission-free."
            )
            _oc_col, _fc_col, _sc_col = st.columns(3)
            new_def_comm = _sc_col.number_input(
                "Stocks — per trade ($)",
                min_value=0.0, step=0.01, format="%.2f",
                value=_default_commission,
                help="Flat commission for stock trades. Override individually in the Add Trade form.",
            )
            _opts_comm_val  = float(settings.get("options_commission", "0.65") or 0.65)
            _futs_comm_val  = float(settings.get("futures_commission", "2.25") or 2.25)
            new_opts_comm = _oc_col.number_input(
                "Options — per contract ($)",
                min_value=0.0, step=0.01, format="%.2f",
                value=_opts_comm_val,
                help="Commission charged per option contract (typically $0.50–$1.00 at most brokers).",
            )
            new_futs_comm = _fc_col.number_input(
                "Futures — per contract ($)",
                min_value=0.0, step=0.01, format="%.2f",
                value=_futs_comm_val,
                help="Round-turn commission per futures contract (varies by broker and product).",
            )
            if st.form_submit_button("💾  Save Commission Defaults", width='stretch'):
                set_setting("default_commission",  str(new_def_comm))
                set_setting("options_commission",  str(new_opts_comm))
                set_setting("futures_commission",  str(new_futs_comm))
                st.success("Commission defaults saved.")
                st.rerun()

        st.divider()

        # ── Accounts Management ───────────────────────────────────────────────────
        st.markdown("#### Accounts")
        st.caption(
            "Accounts let you track trades across multiple brokerage accounts. "
        "The 'Default' account cannot be deleted."
        )
        _accts_now = _cached_load_accounts(st.session_state["_v_accounts"])
        for _acct_name in _accts_now:
            _ac1, _ac2 = st.columns([6, 1])
            _ac1.markdown(f"**{_acct_name}**")
            if _acct_name != "Default":
                if _ac2.button("✕", key=f"del_acct_{_acct_name}", help="Delete account"):
                    delete_account(_acct_name)
                    st.rerun()

        st.markdown("**Account Balances**")
        _acct_bals = load_account_balances()
        with st.form("account_balances_form"):
            _new_bals = {}
            for _acct_name in _accts_now:
                # Unkeyed on purpose: a keyed widget would keep its old value
                # after another save or a sync changes the stored balance.
                _new_bals[_acct_name] = st.number_input(
                    _acct_name, min_value=0.0, step=1000.0, format="%.2f",
                    value=_acct_bals.get(_acct_name, 0.0))
            st.caption(f"Total across accounts: **{fmt_price(sum(_new_bals.values()))}**")
            _bal_save, _bal_use = st.columns(2)
            _save_bals = _bal_save.form_submit_button("💾  Save Balances", width='stretch')
            _use_total = _bal_use.form_submit_button(
                "Save & use total as Account Balance", width='stretch',
                help="Also sets Account Balance above (used for % of Account, Sharpe & Sortino) "
                     "to the sum of these balances.")
            if _save_bals or _use_total:
                set_account_balances(_new_bals)
                if _use_total:
                    set_setting("account_balance", str(sum(_new_bals.values())))
                    st.session_state["_live_balance_set"] = True
                st.success("Account balances saved.")
                st.rerun()

        st.markdown("**Add Account**")
        with st.form("add_account_form", clear_on_submit=True):
            new_acct_name = st.text_input("Account Name", placeholder="e.g. Schwab IRA, IB Margin…")
            if st.form_submit_button("Add Account", width='stretch'):
                if new_acct_name.strip():
                    add_account(new_acct_name.strip())
                    st.rerun()
                else:
                    st.error("Account name is required.")


    if _sub == S_SYNC:
        # ── Database ──────────────────────────────────────────────────────────────
        # ── Cloud Sync ────────────────────────────────────────────────────────────
        st.markdown("#### ☁️ Cloud Sync")
        st.caption(
            "Keep your log in your own cloud storage so it follows you between computers. "
        "Trade Log keeps working on this computer's copy (fast, works offline), downloads "
        "the cloud copy when it's newer, and uploads your changes every half minute or so "
        "and when you close it. Use it on one computer at a time. If both copies change, "
        "you're asked which to keep, and the other is saved as a backup."
        )
        if _cloud is None:
            st.warning("The Cloud Sync module (cloud_sync.py) is missing. Install the latest update.")
        elif not _is_main_log():
            st.info(f"📒 You're in **{_db.active_log_name()}**. Cloud Sync works on the "
                    f"**{_db.MAIN_LOG_NAME}** only — switch to it (sidebar → 📒) to set up or "
                    "manage sync. This log stays on this computer; its daily backups are in "
                    f"`{_db.BACKUP_DIR}`.")
        else:
            _cst = _cloud.load_state()

            def _cloud_connected_msg(action: str, where: str) -> str:
                return {
                    "pushed": f"Connected. Your log is now saved in {where}.",
                    "pulled": f"Connected. Loaded your log from {where}.",
                    "choose": "Connected. Both this computer and the cloud have a log, so pick "
                          "which to keep at the top of the page.",
                }.get(action, "Connected.")

            if not _cst.get("mode"):
                _cg, _cf = st.columns(2)
                with _cg.container(border=True):
                    st.markdown("**Google Drive**  \nSign in once. Nothing to install.")
                    st.caption("Trade Log can only see the files it creates: a **Trade Log** "
                           "folder in your Drive. It can't see anything else you keep there.")
                    if not _cloud.google_configured():
                        st.caption("⏳ Google Drive sign-in isn't available in this copy of "
                               "Trade Log yet. Use a synced folder for now.")
                    elif st.button("🔗  Connect Google Drive", key="cloud_gd_connect", type="primary"):
                        try:
                            _gd_url = _cloud.start_google_signin()
                        except Exception as _e:
                            st.error(str(_e))
                        else:
                            st.session_state["_gd_url"] = _gd_url
                            try:
                                import webbrowser as _wb
                                _wb.open(_gd_url)
                            except Exception:
                                pass
                            st.rerun()
                    if st.session_state.get("_gd_url"):
                        st.link_button("Open Google sign-in", st.session_state["_gd_url"],
                                       help="If the sign-in page didn't open by itself.")

                        @st.fragment(run_every=2)
                        def _gd_wait():
                            _state, _m = _cloud.poll_google_signin()
                            if _state == "waiting":
                                st.info("Waiting for you to finish signing in, in your browser…")
                            elif _state in ("error", "idle"):
                                st.session_state.pop("_gd_url", None)
                                if _m:
                                    st.error(_m)
                            elif _state == "done":
                                st.session_state.pop("_gd_url", None)
                                try:
                                    _act = _cloud.connect("gdrive", _replace_main_db)
                                except Exception as _e:
                                    st.session_state["_cloud_msg"] = f"Signed in, but the first sync failed: {_e}"
                                else:
                                    if _act == "pulled":
                                        _cloud_reload_after_pull()
                                    st.session_state["_cloud_msg"] = _cloud_connected_msg(_act, "Google Drive")
                                st.rerun(scope="app")

                        _gd_wait()
                with _cf.container(border=True):
                    st.markdown("**A synced folder**  \nDropbox, OneDrive, iCloud, or Google Drive "
                            "for desktop.")
                    _found = _cloud.detect_cloud_folders()
                    _OTHER = "Another folder…"
                    _fopts = [f"{lbl} — {path}" for lbl, path in _found] + [_OTHER]
                    _fpick = st.selectbox("Cloud folder", _fopts, key="cloud_folder_pick",
                                          help="Folders your cloud apps keep in sync on this computer.")
                    if _fpick == _OTHER:
                        _fbase = st.text_input("Folder path", key="cloud_folder_custom",
                                               placeholder=r"e.g. D:\Dropbox").strip().strip('"')
                    else:
                        _fbase = _fpick.split(" — ", 1)[1]
                    if _fbase:
                        st.caption(f"Your log will be kept in `{Path(_fbase) / _cloud.REMOTE_FOLDER}`.")
                    if st.button("📁  Use this folder", key="cloud_folder_go", disabled=not _fbase):
                        if not Path(_fbase).is_dir():
                            st.error("That folder doesn't exist on this computer.")
                        else:
                            try:
                                _act = _cloud.connect("folder", replace_database,
                                                      folder=str(Path(_fbase) / _cloud.REMOTE_FOLDER))
                            except Exception as _e:
                                st.error(f"Couldn't use that folder: {_e}")
                            else:
                                if _act == "pulled":
                                    _cloud_reload_after_pull()
                                st.session_state["_cloud_msg"] = _cloud_connected_msg(_act, _fbase)
                                st.rerun()
            else:
                _cb = _cloud.backend_from_state(_cst)
                if _cb is None:
                    st.warning("Cloud Sync is on, but the Google sign-in is missing. Disconnect "
                           "and connect again.")
                else:
                    st.markdown(f"Syncing with **{_cb.describe()}**")
                _last = max(filter(None, [_cst.get("last_push"), _cst.get("last_pull"),
                                          _cst.get("last_check")]), default=None)
                st.caption(
                    f"Last checked {_cloud_when(_last)} · last upload {_cloud_when(_cst.get('last_push'))}"
                f" · last download {_cloud_when(_cst.get('last_pull'))}"
                )
                if _cst.get("last_error"):
                    st.warning(f"⚠️ {_cst['last_error']}")
                _s1, _s2, _s3 = st.columns(3)
                if _s1.button("🔄  Sync now", key="cloud_sync_now", width="stretch"):
                    with st.spinner("Syncing…"):
                        _cloud.sync_now()
                    st.rerun()
                with _s2.popover("☁️  Load from cloud…", width="stretch"):
                    st.markdown("Replace this computer's log with the cloud copy. This computer's "
                            "current log is saved to the backups folder first.")
                    if st.button("Load it", key="cloud_pull_confirm", type="primary"):
                        try:
                            _cloud.pull(_cb, _replace_main_db)
                        except Exception as _e:
                            st.error(f"Couldn't load it — nothing was changed. ({_e})")
                        else:
                            _cloud_reload_after_pull()
                            st.session_state["_cloud_msg"] = "Loaded the log from the cloud."
                            st.rerun()
                with _s3.popover("⏏️  Disconnect", width="stretch"):
                    st.markdown("Stop syncing. Your log stays on this computer, and the cloud copy "
                            "stays where it is.")
                    if st.button("Disconnect", key="cloud_disconnect_confirm"):
                        _cloud.disconnect()
                        st.session_state["_cloud_msg"] = "Cloud Sync is off."
                        st.rerun()
        st.divider()

        st.markdown("#### Database")
        from db import DB_PATH as _db_path, BACKUP_DIR as _backup_dir, _do_backup as _manual_backup
        import datetime as _dt
        st.caption(
            f"Data file: `{_db_path}`  \n"
        "To keep personal data out of git, `tradelog.db` is listed in `.gitignore`. "
        "Use the buttons below to download or restore a backup."
        )
        _db_col1, _db_col2, _db_col3 = st.columns(3)
        if _db_path.exists():
            checkpoint_db()          # WAL: fold pending commits in before copying
            _db_size_kb = _db_path.stat().st_size / 1024
            st.caption(f"Current size: **{_db_size_kb:.1f} KB**")
            with open(_db_path, "rb") as _f:
                _db_bytes = _f.read()
            _db_col1.download_button(
                "⬇️  Download DB",
                data=_db_bytes,
                file_name=f"tradelog-{_dt.date.today().isoformat()}.db",
                mime="application/octet-stream",
                width='stretch',
            )
        if _db_col2.button("📦  Backup Now", width='stretch'):
            checkpoint_db()
            _manual_backup()
            _latest = _backup_dir / f"backup-{_dt.date.today().isoformat()}.db"
            if _latest.exists():
                st.success(f"Backed up to `{_latest.name}`")
            else:
                st.info("Database is too large for automatic backup (>10 MB). Download manually above.")

        # ── Import a database file ────────────────────────────────────────────────
        st.divider()
        st.markdown("##### 📤  Import a database file")
        st.caption(
            "Load a `.db` file from somewhere else — a log you've had fixed, or one "
        "sent to you. It **replaces** this install's data rather than merging "
        "into it; a safety copy is saved first so there's a way back."
        )

        # Result of the last import, kept until acknowledged so it survives the
        # rerun that reloads the page against the new database.
        _imp_done = st.session_state.get("_db_import_done")
        if _imp_done:
            st.success(
                f"✅  Database replaced — now showing **{_imp_done['trades']} trade(s)**.\n\n"
            f"The previous data was saved to `{_imp_done['safety']}` and can be "
            "restored from the backup list below."
            )
            if st.button("✓  OK", key="db_import_done_ok"):
                st.session_state.pop("_db_import_done", None)
                st.rerun()

        # The uploader's contents live in the browser, so popping its key doesn't
        # clear it — the panel would re-arm with the file just imported. Changing
        # the key builds a fresh widget instead.
        _imp_nonce = st.session_state.get("_db_import_nonce", 0)
        _imp_file = st.file_uploader(
            "Upload a Trade Log .db file",
            type=["db", "sqlite", "sqlite3"],
            key=f"db_import_upload_{_imp_nonce}",
            help="The file produced by ⬇️ Download DB, from this or any other install.",
        )
        if _imp_file is not None:
            import os as _os
            import tempfile as _tf
            _imp_tmp = _os.path.join(_tf.gettempdir(), f"tradelog-import-{_os.getpid()}.db")
            with open(_imp_tmp, "wb") as _f:
                _f.write(_imp_file.getvalue())
            try:
                _inc = inspect_db_file(_imp_tmp)
            except ValueError as _e:
                st.error(f"❌  {_e}")
            else:
                try:
                    checkpoint_db()
                    _cur = inspect_db_file(_db_path) if _db_path.exists() else None
                except ValueError:
                    _cur = None

                st.markdown(
                    "<style>"
                ".tl-danger-banner {"
                "  background:linear-gradient(135deg,#7f1d1d,#b91c1c,#ef4444);"
                "  color:#fff; border-radius:12px; padding:0.9rem 1rem;"
                "  margin:0.6rem 0 0.8rem; font-weight:900; font-size:1.2rem;"
                "  line-height:1.3; letter-spacing:0.02em;"
                "  box-shadow:0 4px 20px rgba(239,68,68,0.45),0 2px 6px #0008;"
                "  text-shadow:0 1px 4px #0006;"
                "}"
                ".tl-danger-banner span {"
                "  display:block; font-weight:600; font-size:0.9rem;"
                "  opacity:0.95; margin-top:0.35rem; letter-spacing:0;"
                "}"
                "</style>"
                "<div class='tl-danger-banner'>⚠️ THIS WILL OVERWRITE <u>ALL</u> OF YOUR DATA"
                "<span>Every trade, tag, note, stop, plan, equity entry and setting in this "
                "install is thrown away and replaced by the uploaded file. Nothing is merged. "
                "This cannot be undone from inside the app — only by restoring the safety copy "
                "taken just before the swap.</span></div>",
                    unsafe_allow_html=True,
                )

                def _imp_row(label, cur_v, inc_v):
                    return f"| {label} | {cur_v} | {inc_v} |"

                _imp_rows = [
                    "| | 🗑️ Now (will be lost) | 📥 Uploaded (replaces it) |",
                    "|---|---|---|",
                    _imp_row("**Trades**", _cur["trades"] if _cur else "—", _inc["trades"]),
                    _imp_row("&nbsp;&nbsp;of which open", _cur["open"] if _cur else "—", _inc["open"]),
                    _imp_row("Lots", _cur["lots"] if _cur else "—", _inc["lots"]),
                    _imp_row("Tags", _cur["tags"] if _cur else "—", _inc["tags"]),
                    _imp_row("Accounts", _cur["accounts"] if _cur else "—", _inc["accounts"]),
                    _imp_row("Equity entries", _cur["equity"] if _cur else "—", _inc["equity"]),
                    _imp_row("Trading plans", _cur["plans"] if _cur else "—", _inc["plans"]),
                    _imp_row(
                        "Entry dates",
                        (f"{fmt_date(_cur['first_entry'])} → {fmt_date(_cur['last_entry'])}"
                         if _cur and _cur["first_entry"] else "—"),
                        (f"{fmt_date(_inc['first_entry'])} → {fmt_date(_inc['last_entry'])}"
                         if _inc["first_entry"] else "—"),
                    ),
                ]
                st.markdown("\n".join(_imp_rows))
                st.caption(f"Uploaded file: `{_imp_file.name}` · {len(_imp_file.getvalue())/1024:,.1f} KB")

                _imp_n = _cur["trades"] if _cur else 0
                _imp_ack = st.checkbox(
                    f"I understand this permanently replaces the {_imp_n} trade(s) "
                "currently in this install.",
                    key="db_import_ack",
                )
                _impc1, _impc2 = st.columns([2, 3])
                if _impc1.button("🔁  Overwrite my data", type="primary",
                                 disabled=not _imp_ack, width='stretch',
                                 key="db_import_go"):
                    try:
                        _safety = replace_database(_imp_tmp)
                    except Exception as _e:
                        st.error(f"Import failed — your data is unchanged. ({_e})")
                    else:
                        # Every cached frame still holds rows from the file that was
                        # just replaced, including ids that don't exist any more.
                        st.cache_data.clear()
                        _bust("_v_trades", "_v_settings", "_v_tags",
                              "_v_accounts", "_v_equity", "_v_plans")
                        st.session_state["_db_import_done"] = {
                            "trades": _inc["trades"],
                            "safety": _os.path.basename(_safety),
                        }
                        st.session_state["_db_import_nonce"] = _imp_nonce + 1
                        st.session_state.pop("db_import_ack", None)
                        st.rerun()
                if not _imp_ack:
                    _impc2.caption("Tick the box above to enable the button.")

        # List existing backups
        _backups = sorted(
            [*_backup_dir.glob("backup-*.db"), *_backup_dir.glob("before-import-*.db")],
            key=lambda _p: _p.name, reverse=True)
        if _backups:
            st.markdown("**Existing backups:**")
            _restore_pending = st.session_state.get("_restore_pending_bp")
            if _restore_pending:
                st.warning(
                    f"⚠️ Restore **{_restore_pending}**? "
                "All changes made since this backup will be permanently lost.",
                )
                _rc1, _rc2 = st.columns(2)
                if _rc1.button("✅  Yes, restore", type="primary", width='stretch'):
                    import shutil as _shu
                    _bp_path = _backup_dir / _restore_pending
                    if _bp_path.exists():
                        _shu.copy2(_bp_path, _db_path)
                        # Every cache is now holding rows from the file we just
                        # replaced — including tag and plan ids that may not exist
                        # in the restored database. Drop the lot and bump the
                        # version counters so the next render re-reads everything.
                        st.cache_data.clear()
                        _bust("_v_trades", "_v_settings", "_v_tags",
                              "_v_accounts", "_v_equity", "_v_plans")
                        st.session_state.pop("_restore_pending_bp", None)
                        st.success("Backup restored. Reloading…")
                        st.rerun()
                    else:
                        st.error("Backup file not found.")
                if _rc2.button("✕  Cancel", width='stretch'):
                    st.session_state.pop("_restore_pending_bp", None)
                    st.rerun()
            for _bp in _backups[:10]:
                _bp_kb = _bp.stat().st_size / 1024
                _bc1, _bc2, _bc3, _bc4 = st.columns([4, 2, 1, 1])
                _bc1.markdown(f"`{_bp.name}`")
                _bc2.caption(f"{_bp_kb:.1f} KB")
                with open(_bp, "rb") as _f:
                    _bp_bytes = _f.read()
                _bc3.download_button("⬇️", data=_bp_bytes, file_name=_bp.name,
                                     mime="application/octet-stream",
                                     key=f"dl_backup_{_bp.name}")
                if _bc4.button("↩️", key=f"restore_{_bp.name}", help="Restore this backup"):
                    st.session_state["_restore_pending_bp"] = _bp.name
                    st.rerun()

    # ── Log: status and errors ────────────────────────────────────────────────
    if _sub == S_LOG:
        st.markdown("#### 🧾  Status & Error Log")
        st.caption(
            "Everything the app records while it runs: broker connections, Flex fetches, "
            "imports, stop and balance syncs, reconciles, and every error shown on screen. "
            "Newest first. Repeats of the same warning are recorded at most once every "
            "5 minutes. If something isn't working, **Download** the log and send it "
            "along with your question."
        )
        if _alog is None:
            st.warning("The log module (app_log.py) is missing. Update the app from "
                       "Settings → Help to get it back.")
        else:
            _lg_all = _alog.read_entries(3000)
            _lg_n_err = sum(1 for e in _lg_all if e["level"] == "ERROR")
            _lg_n_warn = sum(1 for e in _lg_all if e["level"] == "WARNING")
            _lgm1, _lgm2, _lgm3 = st.columns(3)
            _lgm1.metric("Entries", len(_lg_all))
            _lgm2.metric("Errors", _lg_n_err)
            _lgm3.metric("Warnings", _lg_n_warn)

            _lgf1, _lgf2, _lgf3 = st.columns([2, 2, 3])
            _lg_levels = _lgf1.multiselect(
                "Level", ["ERROR", "WARNING", "INFO"], default=["ERROR", "WARNING", "INFO"],
                key="log_levels")
            _lg_cats = sorted({e["category"] for e in _lg_all})
            _lg_cat_sel = _lgf2.multiselect("Area", _lg_cats, default=[], key="log_cats",
                                            placeholder="All areas")
            _lg_q = _lgf3.text_input("Search", key="log_search", placeholder="e.g. TWS, Flex, AAPL")
            _lg_rows = [
                e for e in _lg_all
                if e["level"] in _lg_levels
                and (not _lg_cat_sel or e["category"] in _lg_cat_sel)
                and (not _lg_q or _lg_q.lower() in (e["message"] + " " + e["detail"]).lower())
            ]
            _lg_icon = {"ERROR": "🔴", "WARNING": "🟡", "INFO": "🔵", "DEBUG": "⚪"}
            if not _lg_all:
                st.info("Nothing logged yet. Entries appear here as you connect to brokers, "
                        "import, and sync.")
            elif not _lg_rows:
                st.info("No entries match these filters.")
            else:
                st.dataframe(pd.DataFrame([{
                    "Time":    e["time"],
                    "Level":   f"{_lg_icon.get(e['level'], '')} {e['level']}",
                    "Area":    e["category"],
                    "Message": e["message"],
                } for e in _lg_rows[:1000]]), hide_index=True, width="stretch", height=420,
                    column_config={
                        "Time":    st.column_config.TextColumn(width="small"),
                        "Level":   st.column_config.TextColumn(width="small"),
                        "Area":    st.column_config.TextColumn(width="small"),
                        "Message": st.column_config.TextColumn(width="large"),
                    })
                if len(_lg_rows) > 1000:
                    st.caption(f"Showing the newest 1,000 of {len(_lg_rows):,} matching entries. "
                               "Download for the rest.")
                _lg_detailed = [e for e in _lg_rows[:200] if e["detail"].strip()]
                if _lg_detailed:
                    with st.expander(f"🔎  Details ({len(_lg_detailed)} entries with extra info)"):
                        for e in _lg_detailed[:50]:
                            st.markdown(f"**{e['time']} · {e['level']} · {e['category']}** — {e['message']}")
                            st.code(e["detail"][:4000], language=None)

            _lgb1, _lgb2, _ = st.columns([1, 1, 2])
            _lgb1.download_button(
                "⬇️  Download log", data=_alog.log_text().encode("utf-8"),
                file_name=f"tradelog_log_{pd.Timestamp.today().date().isoformat()}.txt",
                mime="text/plain", width="stretch", key="log_download",
                disabled=not _lg_all)
            if st.session_state.get("_log_clear_confirm"):
                st.warning("Clear the whole log? This can't be undone.")
                _lcc1, _lcc2, _ = st.columns([1, 1, 2])
                if _lcc1.button("Yes, clear it", type="primary", key="log_clear_yes", width="stretch"):
                    _alog.clear()
                    st.session_state.pop("_log_clear_confirm", None)
                    st.rerun()
                if _lcc2.button("Cancel", key="log_clear_no", width="stretch"):
                    st.session_state.pop("_log_clear_confirm", None)
                    st.rerun()
            elif _lgb2.button("🗑️  Clear log", key="log_clear", width="stretch", disabled=not _lg_all):
                st.session_state["_log_clear_confirm"] = True
                st.rerun()
            st.caption(f"Log file: `{_alog.LOG_FILE}`")

    # ── Help: tour, changelog, glossary ───────────────────────────────────────
    if _sub == S_HELP:
        if not st.session_state.get("_tour_active"):
            _rt_col, _ = st.columns([1, 3])
            if _rt_col.button("🧭  Replay setup tutorial", width="stretch", key="settings_replay_tour"):
                _start_tour()

        # getattr: an install mid-update can pair this app.py with an older updater.
        _cl_sections = (getattr(_upd, "parse_changelog", lambda t: [])(
            getattr(_upd, "get_local_changelog", lambda: "")()))
        if _cl_sections:
            with st.expander(f"📜  What's changed  ·  v{_upd.get_local_version()}"):
                for _clv, _cli in _cl_sections[:8]:
                    st.markdown(f"**v{_clv}**\n" + "\n".join(f"- {_i}" for _i in _cli))
                if len(_cl_sections) > 8:
                    st.caption(f"{len(_cl_sections) - 8} older versions in CHANGELOG.md.")

        st.markdown("#### 📖  Glossary")
        st.caption("Reference for the platforms, brokers, indicators, order types, metrics, and terms used throughout the app.")
        st.markdown(GLOSSARY_MD)
