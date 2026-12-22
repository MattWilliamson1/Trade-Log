"""thinkorswim import — Account Statement CSVs and order-screen screenshots.

Two ways in, one way out:

    parse_statement_csv(raw)   thinkorswim Account Statement export (CSV)
    read_screenshot(image)     a screenshot of an order list, read by OCR

Both return *review rows*: one dict per order leg, with the fields a student
can check against their screen (date, side, open/close, quantity, symbol, type,
expiration, strike, price, status). The app shows them in an editable table,
then hands the confirmed rows to

    rows_to_trades(rows)       FIFO-pair opens and closes into trade dicts
                               shaped for app.import_parsed_trades()

Why rows first, not trades: a screenshot is read by OCR and an order screen
shows *order* prices (the limit), not fills. Nothing here is certain enough to
write to a log unseen, so the caller always shows the rows first.

OCR is RapidOCR (onnxruntime), installed from requirements.txt like every other
dependency, so students install nothing by hand. It is imported lazily: the
CSV path, and the rest of the app, work without it.

Free of Streamlit and database imports, so it can be tested on sample files.
"""

from __future__ import annotations

import csv
import datetime as _dt
import io
import re

_MONTHS = {m: i for i, m in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN",
     "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), start=1)}

# Spread names thinkorswim puts in the "Spread" column. SINGLE and STOCK are one
# leg; anything else is a multi-leg order whose price is the net for the combo.
_SINGLE_SPREADS = {"SINGLE", "STOCK"}
_SPREADS = _SINGLE_SPREADS | {
    "VERTICAL", "STRADDLE", "STRANGLE", "BUTTERFLY", "CONDOR", "IRON", "CALENDAR",
    "DIAGONAL", "COVERED", "COLLAR", "CUSTOM", "BACKRATIO", "COMBO", "VERT", "ROLL",
    "DBL", "DIAG", "UNBALANCED", "SYNTHETIC", "STRAP", "STRIP", "BWB",
}
_ORDER_TYPES = {"LMT", "LIMIT", "MKT", "MARKET", "STP", "STOP", "TRSTP", "TRAIL",
                "MOC", "LOC", "NET", "DEBIT", "CREDIT", "EVEN"}
_TIFS = {"DAY", "GTC", "EXT", "EXTO", "GTC_EXT", "FOK", "IOC", "WO"}
_STATUSES = {
    "FILLED": "FILLED", "CANCELED": "CANCELED", "CANCELLED": "CANCELED",
    "WORKING": "WORKING", "WAIT_TRG": "WAIT TRG", "REJECTED": "REJECTED",
    "EXPIRED": "EXPIRED", "REPLACED": "REPLACED", "QUEUED": "QUEUED",
    "PENDING": "PENDING", "PARTIAL": "PARTIAL",
}
_TYPES = {"PUT": "Put", "CALL": "Call", "STOCK": "Stock", "ETF": "Stock",
          "FUTURE": "Future", "FUT": "Future"}
_SIDES = {"BUY": "BUY", "SELL": "SELL", "BOT": "BUY", "SOLD": "SELL"}
_EFFECTS = {"TO_OPEN": "TO OPEN", "TO_CLOSE": "TO CLOSE"}

# Every word the row lexer knows; a token made only of these is split back
# apart ("LMTDAY" → LMT DAY), because OCR often drops the space between words.
_KEYWORDS = (set(_SPREADS) | _ORDER_TYPES | _TIFS | set(_STATUSES) | set(_TYPES)
             | set(_SIDES) | set(_EFFECTS) | {"MARGIN", "CASH", "IRA"})

REVIEW_COLUMNS = ["Import", "Date", "Time", "Side", "Open/Close", "Qty", "Symbol",
                  "Type", "Expiration", "Strike", "Price", "Status", "In your log", "Check"]


# ── Small parsers ─────────────────────────────────────────────────────────────

def _num(tok) -> float | None:
    """'1,851' / '+1' / '.10' / '(2.50)' → float, else None."""
    if tok is None:
        return None
    s = str(tok).strip().replace(",", "").replace("$", "")
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    if not re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)", s):
        return None
    v = float(s)
    return -v if neg else v


def _is_int_tok(tok: str) -> bool:
    return bool(re.fullmatch(r"[+-]?\d{1,3}(,\d{3})+|[+-]?\d+", tok))


def _year(y: int) -> int:
    return y + 2000 if y < 100 else y


def _infer_year(month: int, day: int, after: _dt.date) -> _dt.date | None:
    """An expiration shown without a year ("Jan 15") is the next one on/after `after`."""
    for y in (after.year, after.year + 1):
        try:
            d = _dt.date(y, month, day)
        except ValueError:
            continue
        if d >= after:
            return d
    return None


def parse_expiration(text, ref: _dt.date | None = None) -> _dt.date | None:
    """'19 JAN 29', 'JAN 15', 'Jan 15 (25d)', '1/19/2029', '2029-01-19' → date."""
    if text is None:
        return None
    s = str(text).upper().strip()
    if not s:
        return None
    s = re.sub(r"\(.*?\)", " ", s)              # "(25D)", "(WEDNESDAY)", "[AM]"
    s = re.sub(r"\[.*?\]", " ", s)
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s.strip())
    if m:
        try:
            return _dt.date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return None
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", s.strip())
    if m:
        try:
            return _dt.date(_year(int(m[3])), int(m[1]), int(m[2]))
        except ValueError:
            return None
    toks = re.sub(r"(?<=[A-Z])(?=\d)|(?<=\d)(?=[A-Z])", " ", s).split()
    mi = next((i for i, t in enumerate(toks) if t[:3] in _MONTHS and t.isalpha()), None)
    if mi is None:
        return None
    month = _MONTHS[toks[mi][:3]]
    nums = [int(t) for t in toks if t.isdigit()]
    before = [int(t) for t in toks[:mi] if t.isdigit()]
    try:
        if before:                                  # 19 JAN 29
            day = before[-1]
            after = [int(t) for t in toks[mi + 1:] if t.isdigit()]
            if after:
                return _dt.date(_year(after[0]), month, day)
            return _infer_year(month, day, ref or _dt.date.today())
        if len(nums) >= 2:                          # JAN 15 27
            return _dt.date(_year(nums[1]), month, nums[0])
        if nums:                                    # JAN 15
            return _infer_year(month, nums[0], ref or _dt.date.today())
    except ValueError:
        return None
    return None


_DT_RE = re.compile(
    r"(\d{1,2})/(\d{1,2})/(\d{2}|\d{4}),?\s*(?:(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?)?")


def _parse_datetime(text: str):
    """First 'MM/DD/YY[,] HH:MM[:SS] [AM|PM]' in text → (date, 'HH:MM:SS', span)."""
    m = _DT_RE.search(text)
    if not m:
        return None, None, None
    mo, d, y, hh, mm, ss, ampm = m.groups()
    try:
        date = _dt.date(_year(int(y)), int(mo), int(d))
    except ValueError:
        return None, None, None
    tm = None
    if hh is not None:
        h = int(hh)
        if ampm == "PM" and h < 12:
            h += 12
        elif ampm == "AM" and h == 12:
            h = 0
        if 0 <= h < 24 and 0 <= int(mm) < 60:
            tm = f"{h:02d}:{mm}:{ss or '00'}"
    return date, tm, m.span()


def _split_glued(tok: str) -> list[str]:
    """'LMTDAY' → ['LMT', 'DAY'] when the whole token is known words; else [tok]."""
    if tok in _KEYWORDS or not tok.isalpha() and "_" not in tok:
        return [tok]
    n = len(tok)
    best: list[list[str] | None] = [None] * (n + 1)
    best[0] = []
    for i in range(n):
        if best[i] is None:
            continue
        for w in _KEYWORDS:
            if tok.startswith(w, i) and best[i + len(w)] is None:
                best[i + len(w)] = best[i] + [w]
    return best[n] if best[n] and len(best[n]) > 1 else [tok]


# ── One order line → one review row ──────────────────────────────────────────

def _normalize_line(text: str) -> str:
    s = str(text).upper().replace("—", " ").replace("–", " ").replace("~", " ")
    s = s.replace("’", "'").replace("|", " ")
    # OCR reads 0 as O inside numbers ("US$O.00").
    s = re.sub(r"(?<=[\d$.,])O(?=[\d.,]|\b)", "0", s)
    s = re.sub(r"(?<=\$)O", "0", s)
    s = re.sub(r"T[O0]\s*OPEN", " TO_OPEN ", s)
    s = re.sub(r"T[O0]\s*CLOSE", " TO_CLOSE ", s)
    s = re.sub(r"WAIT\s*TRG", " WAIT_TRG ", s)
    return s


def parse_order_line(text: str, ref_date: _dt.date | None = None) -> dict | None:
    """Pull an order leg out of one line of an order screen, or None.

    Works on the text OCR produces, which keeps the columns in order but often
    loses the spaces between them ("+1TOOPENNWL19JAN291PUT"). Fields are found by
    what they look like, not where they sit, so both the desktop layout (Spread,
    Side, Qty, Pos Effect, Symbol, Exp, Strike, Type, Price) and the web one
    (Side, Pos Effect, Qty, Amount, Symbol, Desc, Price, Status) read the same.
    A line with no BUY/SELL is not an order (a header, a positions row): None.
    """
    s = _normalize_line(text)
    date, tm, span = _parse_datetime(s)
    if span:
        s = s[:span[0]] + " " + s[span[1]:]
    s = re.sub(r"\(?US\$\s*[\d,]*\.?\d+\)?", " ", s)      # Amount column
    s = re.sub(r"\(?\$\s*[\d,]*\.?\d+\)?", " ", s)
    s = re.sub(r"[+-]?\d*\.?\d+%", " ", s)                # percentages
    s = re.sub(r"\[[^\]]*\]?", " ", s)                    # "[OCO]", "[1ST TRGS OCO]"
    s = re.sub(r"\(\d+D\)", " ", s)                       # days to expiry
    # OCR glue between letters and numbers: "1PUT", ".10LMT", "19JAN29".
    s = re.sub(r"(?<=[A-Z])(?=[+\-]?\d|\.\d)", " ", s)
    s = re.sub(r"(?<=\d)(?=[A-Z])", " ", s)
    toks: list[str] = []
    for t in s.split():
        t = t.strip(":;,")
        if re.fullmatch(r"[A-Z]+\.", t):            # "LMT." — never ".10"
            t = t[:-1]
        if t:
            toks.extend(_split_glued(t))

    side_i = next((i for i, t in enumerate(toks) if t in _SIDES), None)
    if side_i is None:
        return None
    side = _SIDES[toks[side_i]]
    spread = next((t for t in toks[:side_i] if t in _SPREADS), None)
    effect = next((_EFFECTS[t] for t in toks if t in _EFFECTS), None)
    status = next((_STATUSES[t] for t in toks if t in _STATUSES), None)

    # Quantity: the first whole number after the side (skipping the effect).
    qty, qty_i = None, None
    for i in range(side_i + 1, len(toks)):
        if _is_int_tok(toks[i]):
            qty, qty_i = abs(_num(toks[i])), i
            break
        if toks[i] not in _EFFECTS:
            break
    if qty is None:
        return None

    # Symbol: the token after the quantity (past the effect, if it sits there).
    # Positional, not vocabulary-based: NET, CASH and DAY are real tickers.
    sym, sym_i = None, None
    for i in range(qty_i + 1, len(toks)):
        t = toks[i]
        if t in _EFFECTS:
            continue
        if re.fullmatch(r"/?[A-Z][A-Z0-9.]{0,9}", t) and t not in _SIDES:
            sym, sym_i = t, i
        break
    if sym is None:
        return None

    rest = toks[sym_i + 1:]
    # The web layout repeats the symbol in its Desc column.
    while rest and rest[0] == sym:
        rest = rest[1:]

    # Option leg: '<exp…> <strike> PUT|CALL|P|C'.
    itype, strike, exp, type_end = "Stock", None, None, 0
    for i, t in enumerate(rest):
        is_type = t in ("PUT", "CALL") or (t in ("P", "C") and i > 0
                                          and _num(rest[i - 1]) is not None)
        if is_type and i > 0 and _num(rest[i - 1]) is not None:
            itype = "Put" if t.startswith("P") else "Call"
            strike = abs(_num(rest[i - 1]))
            exp = parse_expiration(" ".join(rest[:i - 1]), ref_date or date)
            type_end = i + 1
            break
        if t in ("STOCK", "ETF"):
            type_end = i + 1
            break
        if t in ("FUTURE", "FUT"):
            itype, type_end = "Future", i + 1
            break
    if sym.startswith("/") and itype == "Stock":
        itype = "Future"

    # Price: a number written beside an order type ("5.02 LIMIT") is the order's
    # price; otherwise the first number after the instrument (Trade History).
    tail = rest[type_end:]
    price, price_kind = None, None
    for i, t in enumerate(tail):
        if t in _ORDER_TYPES and i > 0 and _num(tail[i - 1]) is not None:
            price, price_kind = abs(_num(tail[i - 1])), "order"
            break
    if price is None:
        for t in tail:
            if t in _TIFS or t in _STATUSES:
                break
            if _num(t) is not None:
                price, price_kind = abs(_num(t)), "fill"
                break

    return {
        "date": date, "time": tm, "spread": spread, "side": side, "effect": effect,
        "qty": qty, "symbol": sym, "type": itype, "expiration": exp, "strike": strike,
        "price": price, "price_kind": price_kind, "status": status,
    }


def _finish_rows(legs: list[dict], prices_are: str, today: _dt.date) -> tuple[list[dict], list[str]]:
    """Give child legs their parent's date, mark spreads, default Import, add checks.

    A line with no date of its own is another leg of the order above it (a
    spread's second leg, or the brackets of a 1st-triggers-OCO). It takes the
    parent's date, and its status too when it shows none.
    """
    messages: list[str] = []
    rows: list[dict] = []
    group = 0
    parent = None
    for leg in legs:
        if leg["date"] is not None or parent is None:
            group += 1
            parent = leg
        else:
            leg["date"] = parent["date"]
            leg["time"] = leg["time"] or parent["time"]
            if not leg["status"]:
                leg["status"] = parent["status"]
            leg["spread"] = leg["spread"] or parent["spread"]
        leg["group"] = group
        rows.append(leg)

    # A multi-leg order shows one net price for the whole combo, so no leg has a
    # price of its own: clear them rather than book the net on one leg.
    by_group: dict[int, list[dict]] = {}
    for r in rows:
        by_group.setdefault(r["group"], []).append(r)
    spreads = 0
    for g, legs_g in by_group.items():
        sp = legs_g[0].get("spread")
        multi = (sp and sp not in _SINGLE_SPREADS) or (
            len(legs_g) > 1 and any(r["price"] is None for r in legs_g[1:]))
        if multi and prices_are != "fill":
            spreads += 1
            net = legs_g[0]["price"]
            for r in legs_g:
                r["net_price"] = net
                r["price"] = None
                r["price_kind"] = None
    if spreads:
        messages.append(
            f"{spreads} multi-leg order(s): the screen shows only the net price for the "
            "whole spread, so each leg's price is left blank. Type each leg's fill "
            "price in, or import the Account Statement CSV instead, which has them.")

    out = []
    skipped = 0
    for r in rows:
        checks = []
        status = r.get("status")
        include = status == "FILLED" or (status is None and prices_are == "fill")
        if status and status != "FILLED":
            skipped += 1
        if status is None and prices_are != "fill":
            checks.append("status not shown, so check this order filled")
            include = True
        if r.get("price_kind") == "order" and include:
            checks.append("this is the order's limit/stop price; the fill may differ")
        if "net_price" in r:
            checks.append(f"spread net {r['net_price']:g}, so enter this leg's price"
                          if r["net_price"] is not None else "spread leg, so enter its price")
        if r["date"] and r["date"] > today:
            checks.append("date is after today (a time-zone setting?)")
        if r.get("effect") is None:
            checks.append("open/close not shown, so it was guessed from the side")
        if r["type"] in ("Put", "Call") and r.get("expiration") is None:
            checks.append("expiration not read")
        if r["type"] == "Future":
            checks.append("futures aren't supported by this import")
            include = False
        out.append({
            "Import":     bool(include),
            "Date":       r["date"],
            "Time":       r.get("time") or "",
            "Side":       r["side"],
            "Open/Close": r.get("effect") or ("TO OPEN" if r["side"] == "BUY" else "TO CLOSE"),
            "Qty":        r["qty"],
            "Symbol":     r["symbol"],
            "Type":       r["type"],
            "Expiration": r.get("expiration"),
            "Strike":     r.get("strike"),
            "Price":      r.get("price"),
            "Status":     status or "",
            "Check":      "; ".join(checks),
            "In your log": "",
            "_group":     r["group"],
        })
    if skipped:
        messages.append(f"{skipped} order line(s) not filled (working, canceled, "
                        "waiting on a trigger…), left unticked.")
    return out, messages


# ── Screenshot ────────────────────────────────────────────────────────────────

_ENGINE = None


def ocr_available() -> tuple[bool, str]:
    """(True, '') when the OCR engine can load, else (False, why)."""
    try:
        import rapidocr_onnxruntime  # noqa: F401
        return True, ""
    except Exception as e:                          # pragma: no cover - env dependent
        return False, f"{type(e).__name__}: {e}"


def _engine():
    global _ENGINE
    if _ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR
        _ENGINE = RapidOCR()
    return _ENGINE


def ocr_boxes(image_bytes: bytes) -> list:
    """Run OCR: [(box corner points, text)] in the image's own pixels.

    Small screenshots are enlarged first: thinkorswim's table text is ~12 px
    high, near the bottom of what the recogniser reads reliably.
    """
    from PIL import Image
    import numpy as np

    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    scale = 1.0
    if img.height < 1200 and img.width < 2600:
        scale = 2.0
        img = img.resize((int(img.width * scale), int(img.height * scale)), Image.LANCZOS)
    result, _ = _engine()(np.array(img))
    return [([[p[0] / scale, p[1] / scale] for p in box], str(txt))
            for box, txt, _score in (result or [])]


def group_lines(raw_boxes: list) -> list:
    """OCR boxes → lines, top to bottom; each line a list of (x0, x1, text).

    A box joins the current line when its centre sits within half a text height
    of the line's centre. The x extents are kept because the Positions panel is
    read by column: a value belongs to the header straight above it.
    """
    boxes = []
    for pts, txt in raw_boxes:
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        boxes.append((min(xs), max(xs), (min(ys) + max(ys)) / 2, max(ys) - min(ys), txt))
    if not boxes:
        return []
    boxes.sort(key=lambda b: b[2])
    heights = sorted(b[3] for b in boxes)
    tol = max(4.0, heights[len(heights) // 2] * 0.5)
    lines: list[list[tuple]] = []
    for b in boxes:
        if lines and abs(b[2] - sum(x[2] for x in lines[-1]) / len(lines[-1])) <= tol:
            lines[-1].append(b)
        else:
            lines.append([b])
    return [[(b[0], b[1], b[4]) for b in sorted(ln, key=lambda b: b[0])] for ln in lines]


def _line_text(line) -> str:
    return line if isinstance(line, str) else " ".join(t for _, _, t in line)


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text.upper())


# ── Positions panel ──────────────────────────────────────────────────────────

# Column headers, squashed (no spaces, upper case) → field.
_POS_HEADERS = (
    ("TRADEPRICE", "trade_price"), ("TRADEPRC", "trade_price"),
    ("AVGPRICE", "trade_price"), ("AVERAGEPRICE", "trade_price"),
    ("TOTALCOST", "cost"), ("COSTBASIS", "cost"),
    ("NETLIQ", "net_liq"), ("MARKETVALUE", "net_liq"), ("MARKVALUE", "net_liq"),
    ("MARK", "mark"), ("QTY", "qty"), ("QUANTITY", "qty"), ("DELTA", "delta"),
)


def _is_positions_header(text: str) -> bool:
    q = _squash(text)
    return ("TRADEPRICE" in q or "TRADEPRC" in q or "AVGPRICE" in q) and (
        "POSITION" in q or "INSTRUMENT" in q or "SYMBOL" in q or "MARK" in q)


def _is_orders_header(text: str) -> bool:
    q = _squash(text)
    return "SIDE" in q and ("POSEFFECT" in q or "QTY" in q) and "TRADEPRICE" not in q


def _money(text) -> float | None:
    """'US$1,997.10' / '(US$32.20)' / '-70.00' / '1,389.10' → float."""
    if text is None:
        return None
    s = str(text).upper().replace("US$", "").replace("$", "").replace("O", "0").strip()
    return _num(s)


_OPT_RE_TYPES = ("CALL", "PUT", "C", "P")


def _parse_option_desc(cell: str, today: _dt.date):
    """'+20 Jan 15 (25d) 32.5 C' / '100 19 JAN 29 1 PUT' → (qty|None, exp, strike, type) or None.

    A signed leading number is the position size; an unsigned one ("100") is
    the contract multiplier thinkorswim's desktop layout prints first.
    """
    s = cell.upper()
    days = re.search(r"\(\s*(\d+)\s*D\s*\)", s)
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.sub(r"(ITM|OTM|ATM)\s*$", " ", s.strip())
    s = re.sub(r"(?<=[A-Z])(?=[+\-]?\d|\.\d)|(?<=\d)(?=[A-Z])", " ", s)
    toks = s.split()
    mi = next((i for i, t in enumerate(toks) if t[:3] in _MONTHS and t.isalpha() and len(t) <= 4), None)
    if mi is None:
        return None
    ti = next((i for i in range(len(toks) - 1, mi, -1) if toks[i] in _OPT_RE_TYPES
               and _num(toks[i - 1]) is not None and i - 1 > mi), None)
    if ti is None:
        return None
    strike = abs(_num(toks[ti - 1]))
    qty = None
    first = toks[0] if toks else ""
    if re.fullmatch(r"[+-][\d,]+", first):
        qty = _num(first)
        exp_toks = toks[1:ti - 1]
    else:
        exp_toks = toks[:ti - 1]
    exp = parse_expiration(" ".join(exp_toks), today)
    if days:
        by_days = today + _dt.timedelta(days=int(days.group(1)))
        # "(25d)" pins the year exactly; trust it unless the month/day disagree
        # by more than a day of time-zone slop.
        if exp is None or abs((exp - by_days).days) > 1:
            if exp is None or (exp.month, exp.day) == (by_days.month, by_days.day):
                exp = by_days
        else:
            exp = exp if exp.year == by_days.year else by_days
    return qty, exp, strike, ("Put" if toks[ti].startswith("P") else "Call")


def _qty_candidates(rest: str) -> list[float]:
    """Signed quantities the glued text after a symbol could start with.

    OCR runs the Position cell together: "ALOT-7028.990.000.00%" is ALOT, -70,
    last 28.99… but could as well be -702 at 8.99. Every split is offered; the
    caller picks the one the cost columns agree with.
    """
    m = re.match(r"\s*([+-])\s*([\d,]+)(\.?)", rest)
    if not m:
        return []
    sign = -1 if m.group(1) == "-" else 1
    digits = m.group(2).replace(",", "")
    if not m.group(3):                       # "+80" then a space: unambiguous
        return [sign * float(digits)] if digits else []
    # The last digit at least belongs to the price that follows ("28.99").
    return [sign * float(digits[:k]) for k in range(1, len(digits))]


def _pick_qty(cands: list[float], vals: dict, mult: float):
    """(qty, agreement note) — the candidate the cost columns agree with best."""
    targets = []
    if vals.get("cost") is not None and vals.get("trade_price"):
        targets.append(abs(vals["cost"]) / (vals["trade_price"] * mult))
    if vals.get("net_liq") is not None and vals.get("mark"):
        targets.append(abs(vals["net_liq"]) / (vals["mark"] * mult))
    if vals.get("delta") is not None and mult == 1:
        targets.append(abs(vals["delta"]))
    if not cands:
        return None, ""
    if not targets:
        return (cands[0] if len(cands) == 1 else None), (
            "" if len(cands) == 1 else "quantity unclear, no cost columns to check it by")
    best, err = None, None
    for c in cands:
        e = min(abs(abs(c) - t) / max(t, 1e-9) for t in targets)
        if err is None or e < err:
            best, err = c, e
    note = "" if err <= 0.03 else "quantity doesn't match the cost columns, so check it"
    return best, note


def parse_positions(header, lines: list, today: _dt.date) -> tuple[list[dict], list[str]]:
    """Positions panel lines (with x extents) → review rows (open positions).

    Columns are matched to the header above by right edge (the panel's numbers
    are right-aligned under right-aligned headers). The first column, the
    position itself, is everything left of the first numeric header.
    """
    messages: list[str] = []
    cols = []
    first_x = None
    for x0, x1, t in header:
        q = _squash(t)
        for key, field in _POS_HEADERS:
            if key in q:
                cols.append((x1, field))
                first_x = x0 if first_x is None else min(first_x, x0)
                break
    # Headers OCR may merge ("P/L Open % P/L Day $") still mark where numbers begin.
    for x0, x1, t in header:
        if any(k in _squash(t) for k in ("P/L", "%", "$")):
            first_x = x0 if first_x is None else min(first_x, x0)
    if not cols or first_x is None:
        return [], ["The Positions panel's column headers couldn't be read."]
    has_qty_col = any(f == "qty" for _, f in cols)

    parsed = []
    for line in lines:
        if isinstance(line, str):
            continue
        cell = " ".join(t for x0, x1, t in line if x0 < first_x - 4).strip()
        vals: dict = {}
        for x0, x1, t in line:
            if x0 < first_x - 4:
                continue
            x_right, field = min(cols, key=lambda c: abs(c[0] - x1))
            if abs(x_right - x1) <= 25 and field not in vals:
                vals[field] = _money(t)
        parsed.append((cell, vals))

    rows = []
    parent = None
    collapsed = 0
    for i, (cell, vals) in enumerate(parsed):
        if not cell or _squash(cell).startswith("TOTAL"):
            continue
        opt = _parse_option_desc(cell, today)
        nxt_is_opt = (i + 1 < len(parsed) and parsed[i + 1][0]
                      and _parse_option_desc(parsed[i + 1][0], today) is not None)
        if opt is None:
            m = re.match(r"\W*(/?[A-Z][A-Z0-9.]{0,9})(.*)$", cell.upper())
            if not m:
                continue
            sym, rest = m.group(1), m.group(2)
            parent = sym
            if nxt_is_opt:
                continue                      # an underlying's header row
            mult = 1.0
            itype, exp, strike = ("Future" if sym.startswith("/") else "Stock"), None, None
            cands = ([vals["qty"]] if has_qty_col and vals.get("qty") is not None
                     else _qty_candidates(rest))
        else:
            if parent is None:
                continue
            sym = parent
            q, exp, strike, itype = opt
            mult = 100.0
            cands = ([vals["qty"]] if has_qty_col and vals.get("qty") is not None
                     else ([q] if q is not None else []))
        if not vals.get("trade_price"):
            collapsed += 1
            continue
        qty, note = _pick_qty(cands, vals, mult)
        if qty is None:
            qty = 0.0
            note = note or "quantity not read"
        short = qty < 0 or (qty == 0 and (vals.get("cost") or 0) < 0)
        checks = ["entry date isn't on the screen, so set it below"]
        if note:
            checks.append(note)
        if itype == "Future":
            checks.append("futures aren't supported by this import")
        rows.append({
            "Import": itype != "Future" and qty != 0,
            "Date": None, "Time": "",
            "Side": "SELL" if short else "BUY",
            "Open/Close": "TO OPEN",
            "Qty": abs(qty), "Symbol": sym, "Type": itype,
            "Expiration": exp, "Strike": strike,
            "Price": abs(vals["trade_price"]),
            "Status": "POSITION",
            "Check": "; ".join(checks), "In your log": "",
            "_group": None,
        })
    if collapsed:
        messages.append(f"{collapsed} position(s) showed no trade price (a collapsed group, "
                        "or an underlying with no shares) and were left out. Expand them in "
                        "thinkorswim and screenshot again to include their legs.")
    return rows, messages


def _same_instrument(a: dict, b: dict) -> bool:
    return (str(a.get("Symbol")).upper() == str(b.get("Symbol")).upper()
            and a.get("Type") == b.get("Type")
            and _cell_date(a.get("Expiration")) == _cell_date(b.get("Expiration"))
            and (a.get("Strike") or 0) == (b.get("Strike") or 0))


def parse_screen_lines(lines: list, today: _dt.date | None = None) -> tuple[list[dict], list[str], dict]:
    """OCR lines → (review rows, messages, meta). Split from OCR for testing.

    Works out what the screenshot shows: order lists (any line with BUY/SELL),
    a Positions panel (a header with Trade Price), or both. Each part is read
    its own way and the rows are combined.
    """
    today = today or _dt.date.today()
    texts = [_line_text(ln) for ln in lines]
    joined = _squash(" ".join(texts))
    prices_are = "fill" if "EXECTIME" in joined else "order"

    # Split off the Positions panel: from its header to the next order header,
    # its Totals line, or the end.
    pos_start = next((i for i, t in enumerate(texts) if _is_positions_header(t)), None)
    pos_lines, order_lines = [], list(range(len(lines)))
    if pos_start is not None:
        end = len(lines)
        for j in range(pos_start + 1, len(lines)):
            if _is_orders_header(texts[j]) or _squash(texts[j]).startswith("TOTAL"):
                end = j
                break
        pos_lines = list(range(pos_start + 1, end))
        order_lines = [i for i in order_lines if i < pos_start or i >= end]

    legs = [leg for leg in (parse_order_line(texts[i], today) for i in order_lines) if leg]
    rows, messages = (_finish_rows(legs, prices_are, today) if legs else ([], []))
    for r in rows:
        r["In your log"] = ""

    pos_rows: list[dict] = []
    if pos_start is not None:
        if isinstance(lines[pos_start], str):
            messages.append("A Positions panel was found, but it needs the image itself "
                            "(column positions) to be read.")
        else:
            pos_rows, pmsgs = parse_positions(lines[pos_start],
                                              [lines[i] for i in pos_lines], today)
            messages.extend(pmsgs)
            # A filled opening order and the position it created can both be on
            # one screen: keep the order (it has the date), untick the position.
            for p in pos_rows:
                for r in rows:
                    if (r["Import"] and r["Open/Close"] == "TO OPEN"
                            and _same_instrument(p, r) and abs(r["Qty"] - p["Qty"]) < 1e-9):
                        p["Import"] = False
                        p["Check"] += "; same as the filled order on this screen"
                        break
            if pos_rows:
                messages.append(
                    f"{len(pos_rows)} open position(s) read from the Positions panel. Its "
                    "Trade Price is your average cost, but it doesn't say when you opened "
                    "them, so set an entry date before importing.")

    meta = {"prices_are": prices_are, "lines": len(lines), "orders": len(legs),
            "positions": len(pos_rows),
            "kind": " + ".join(k for k, n in (("orders", len(legs)), ("positions", len(pos_rows))) if n)
                    or "nothing recognised"}
    if not legs and not pos_rows:
        messages.append("Nothing to import was found in this image. Screenshot an order list "
                        "(Order History, the Filled tab, or Account Statement → Trade "
                        "History) or the Positions panel, with its column headers showing.")
    return rows + pos_rows, messages, meta


def read_screenshot(image_bytes: bytes, today: _dt.date | None = None) -> tuple[list[dict], list[str], dict]:
    """Screenshot bytes → (review rows, messages, meta). Raises if OCR is missing."""
    lines = group_lines(ocr_boxes(image_bytes))
    rows, messages, meta = parse_screen_lines(lines, today)
    meta["text"] = [_line_text(ln) for ln in lines]
    return rows, messages, meta


# ── Account Statement CSV ─────────────────────────────────────────────────────

def _norm(h) -> str:
    return re.sub(r"[^a-z]", "", str(h or "").lower())


_COL_ALIASES = {
    "time":   ("exectime", "timeplaced", "time", "datetime", "date"),
    "spread": ("spread",),
    "side":   ("side",),
    "qty":    ("qty", "quantity"),
    "effect": ("poseffect", "positioneffect"),
    "symbol": ("symbol",),
    "exp":    ("exp", "expiration"),
    "strike": ("strike",),
    "type":   ("type",),
    "price":  ("price",),
    "net":    ("netprice", "netprc"),
    "otype":  ("ordertype",),
    "status": ("status",),
}


def _header_map(cells: list[str]) -> dict:
    normed = [_norm(c) for c in cells]
    out = {}
    for key, aliases in _COL_ALIASES.items():
        for a in aliases:
            if a in normed:
                out[key] = normed.index(a)
                break
    return out


def is_transaction_history(raw: bytes) -> bool:
    return _is_transaction_history(raw[:5000].decode("utf-8-sig", errors="replace"))


def is_tos_statement(raw: bytes) -> bool:
    """True for a thinkorswim Account Statement export."""
    head = raw[:20000].decode("utf-8-sig", errors="replace")
    return ("Account Trade History" in head or "Account Order History" in head
            or ("Account Statement for" in head and "Pos Effect" in head)
            or ("Exec Time" in head and "Pos Effect" in head)
            or _is_transaction_history(head))


def _is_transaction_history(text: str) -> bool:
    """thinkorswim's Transaction History export (web / new Schwab layout)."""
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    h = _norm(first)
    return "executiontime" in h and "description" in h and "amount" in h


# "BOT +5 KLIC 100 18 DEC 26 60 PUT @4.00", "SOLD -1,190 BORR @3.91",
# "SOLD -1 ADP 100 (Weeklys) 27 NOV 26 307.5 PUT @9.00"
_TXN_RE = re.compile(
    r"^\s*(BOT|SOLD)\s+([+-]?[\d,]*\.?\d+)\s+(/?[A-Z][A-Z0-9./]*)\s+"
    r"(?:(\d+)\s+(?:\([^)]*\)\s+)*(\d{1,2}\s+[A-Z]{3}\s+\d{2,4})\s+(\d*\.?\d+)\s+(CALL|PUT)\s+)?"
    r"@\s*(-?\d*\.?\d+)", re.I)
_ASSIGN_RE = re.compile(
    r"^\s*(BOUGHT|SOLD)\s+([\d,]*\.?\d+)\s+(/?[A-Z][A-Z0-9./]*)\s+DUE TO\s+(ASSIGNMENT|EXERCISE)", re.I)


def _inst_key(sym, itype, exp, strike) -> tuple:
    """The identity holdings are keyed by: (symbol, 'Stock'|'Call'|'Put', ISO exp, strike)."""
    if itype in ("Call", "Put"):
        return (str(sym).upper(), itype, exp.isoformat() if hasattr(exp, "isoformat") else exp,
                round(float(strike), 4) if strike is not None else None)
    return (str(sym).upper(), itype, None, None)


def parse_transaction_history(text: str, today: _dt.date | None = None,
                              holdings_at=None, unknown_sell: str = "close"
                              ) -> tuple[list[dict], list[str], dict]:
    """Transaction History CSV → (review rows, messages, meta).

    This export lists fills with fees and cash, but never says whether a fill
    opened or closed a position. That is worked out by replaying the fills in
    time order from what was held when the file starts: `holdings_at(date)`
    returns {instrument key: signed quantity} from the log (long +, short −).
    A sell against a long closes it. A sell with nothing (left) to close is
    the one real ambiguity: `unknown_sell` "close" reads it as closing a position
    bought before the file (the importer then looks for it in the log), "open" as
    opening a short. Either way the line is flagged for the student to confirm.
    """
    today = today or _dt.date.today()
    rows_in = list(csv.reader(io.StringIO(text)))
    head_i = next(i for i, r in enumerate(rows_in) if any(c.strip() for c in r))
    hdr = [_norm(c) for c in rows_in[head_i]]

    def col(*names):
        for n in names:
            if n in hdr:
                return hdr.index(n)
        return None
    c_time, c_type, c_desc = col("executiontime", "datetime", "date"), col("type"), col("description")
    c_misc, c_comm, c_amt = col("miscfees"), col("commissionsfees", "commissions"), col("amount")

    def cell(r, i):
        return r[i].strip() if i is not None and i < len(r) else ""

    fills, unread, auto_exp, assigned = [], [], 0, 0
    for n, r in enumerate(rows_in[head_i + 1:], start=head_i + 2):
        if not any(x.strip() for x in r):
            continue
        typ = cell(r, c_type).upper()
        desc = cell(r, c_desc)
        if typ in ("BAL", ""):
            continue
        when = cell(r, c_time)
        try:
            ts = __import__("pandas").Timestamp(when)
            if ts.tzinfo is not None:
                ts = ts.tz_convert("America/New_York")   # the trading day, not UTC's
            date, tm = ts.date(), ts.strftime("%H:%M:%S")
        except Exception:
            date, tm = None, None
        fees = abs(_num(cell(r, c_misc)) or 0) + abs(_num(cell(r, c_comm)) or 0)
        amount = _num(cell(r, c_amt))
        m = _TXN_RE.match(desc)
        if m:
            side = "BUY" if m.group(1).upper() == "BOT" else "SELL"
            qty = abs(_num(m.group(2)) or 0)
            sym = m.group(3).upper()
            if m.group(7):
                itype = "Call" if m.group(7).upper() == "CALL" else "Put"
                mult = float(m.group(4) or 100)
                exp = parse_expiration(m.group(5), date)
                strike = float(m.group(6))
            else:
                itype = "Future" if sym.startswith("/") else "Stock"
                mult, exp, strike = 1.0, None, None
            price = abs(_num(m.group(8)) or 0)
            check = []
            # The cash column is an independent check on what was read.
            if amount is not None and qty and price:
                gross = qty * price * mult
                if abs(abs(amount) - gross) > max(0.02 * gross, 1.0):
                    check.append(f"amount {abs(amount):,.2f} doesn't match qty × price "
                                 f"({gross:,.2f}), so check it")
            fills.append({"date": date, "time": tm, "side": side, "qty": qty, "symbol": sym,
                          "type": itype, "expiration": exp, "strike": strike, "price": price,
                          "fees": fees, "check": check, "row": n})
            continue
        a = _ASSIGN_RE.match(desc)
        if a:
            qty = abs(_num(a.group(2)) or 0)
            price = abs(amount) / qty if amount and qty else None
            fills.append({"date": date, "time": tm,
                          "side": "BUY" if a.group(1).upper() == "BOUGHT" else "SELL",
                          "qty": qty, "symbol": a.group(3).upper(), "type": "Stock",
                          "expiration": None, "strike": None, "price": price, "fees": fees,
                          "check": [f"from an option {a.group(4).lower()}: close the option "
                                    "itself in your log by hand"], "row": n})
            assigned += 1
            continue
        if "EXPIRATION" in desc.upper():
            auto_exp += 1
            continue
        if typ in ("TRD", "EXP"):
            unread.append(n)

    fills.sort(key=lambda f: (f["date"] or _dt.date.min, f["time"] or "", f["row"]))
    start = next((f["date"] for f in fills if f["date"]), None)
    held = dict(holdings_at(start) if (holdings_at and start) else {})

    legs = []
    for f in fills:
        key = _inst_key(f["symbol"], f["type"], f["expiration"], f["strike"])
        pos = held.get(key, 0.0)
        sign = 1 if f["side"] == "BUY" else -1
        q = f["qty"]
        # Closing part: a buy against a short, or a sell against a long.
        closing = min(q, abs(pos)) if pos * sign < 0 else 0.0
        rest = q - closing
        # A sell beyond what's long (with no short already open) is the guess;
        # selling more of an open short is plainly adding to it.
        guessed = f["side"] == "SELL" and rest > 1e-9 and pos > -1e-9
        parts = []
        if closing > 1e-9:
            parts.append(("TO CLOSE", closing, False))
        if rest > 1e-9:
            as_close = guessed and unknown_sell == "close"
            parts.append(("TO CLOSE" if as_close else "TO OPEN", rest, guessed))
        if guessed and unknown_sell == "close":
            held[key] = 0.0                  # it closed something held before the file
        else:
            held[key] = pos + sign * q
        for k, (eff, pq, was_guess) in enumerate(parts):
            check = list(f["check"])
            if was_guess and eff == "TO CLOSE":
                check.append("guess: nothing to close in your log or earlier in this file, "
                             "so read as closing a position bought before it; if this "
                             "opened a short, change it to TO OPEN")
            elif was_guess:
                check.append("guess: nothing held in your log or earlier in this file, so "
                             "read as opening a short; if it closed something bought before "
                             "this file, change it to TO CLOSE")
            if len(parts) > 1:
                check.append(f"split: {closing:g} of this fill closed what was held; "
                             f"{rest:g} is the part above" if was_guess else
                             f"split: {closing:g} closed what was held, {rest:g} more follows")
            legs.append({
                "Import": f["type"] != "Future" and f["price"] is not None,
                "Date": f["date"], "Time": f["time"] or "", "Side": f["side"],
                "Open/Close": eff, "Qty": pq, "Symbol": f["symbol"], "Type": f["type"],
                "Expiration": f["expiration"], "Strike": f["strike"], "Price": f["price"],
                "Status": "FILLED",
                "Check": "; ".join(check + (["futures aren't supported by this import"]
                                            if f["type"] == "Future" else [])),
                "In your log": "", "_group": None,
                "_fees": round(f["fees"] * pq / f["qty"], 4) if f["qty"] else 0.0,
            })

    # Options still held after the last fill but already past expiry: the file
    # shows no closing fill (expirations come only as a bare "Automatic
    # Expiration" line), so say so on the line that opened them.
    file_end = max((f["date"] for f in fills if f["date"]), default=None)
    expired = 0
    for key, q in held.items():
        if abs(q) < 1e-9 or key[1] not in ("Call", "Put") or not key[2] or not file_end:
            continue
        if key[2] < min(file_end, today).isoformat():
            expired += 1
            for lg in legs:
                if (lg["Open/Close"] == "TO OPEN"
                        and _inst_key(lg["Symbol"], lg["Type"], lg["Expiration"], lg["Strike"]) == key):
                    lg["Check"] = "; ".join(filter(None, [
                        lg["Check"], f"expired {key[2]} with no closing fill in this file: "
                                     "close it in your log (exit 0 if it expired worthless)"]))

    messages = []
    if expired:
        messages.append(f"{expired} option position(s) are past expiry with no closing fill in "
                        "this file (marked in Check). They'll import as open; close each one "
                        "in your log once imported.")
    if unread:
        messages.append(f"{len(unread)} trade line(s) couldn't be read and were left out "
                        f"(file rows {', '.join(map(str, unread[:8]))}"
                        f"{' …' if len(unread) > 8 else ''}). Add them by hand.")
    if auto_exp:
        messages.append(f"{auto_exp} \"Automatic Expiration\" line(s) don't say which option "
                        "expired, so they weren't imported. Close expired options in your log "
                        "by hand (exit price 0 for one that expired worthless).")
    if assigned:
        messages.append(f"{assigned} stock line(s) came from an option assignment or exercise. "
                        "They're included; close the option that was assigned by hand.")
    if holdings_at is None:
        messages.append("Open/close was worked out from this file alone.")
    else:
        messages.append("This export doesn't say whether each fill opened or closed a "
                        "position, so it was worked out from what your log held on "
                        f"{start.isoformat() if start else 'the first day'} plus the fills "
                        "before it. Lines marked in Check are the guesses worth a look.")
    return legs, messages, {"section": "Transaction History", "prices_are": "fill"}


def _statement_sections(text: str) -> dict:
    """{section title: (header cells, [row cells])} for each table in the export."""
    rows = list(csv.reader(io.StringIO(text)))
    sections: dict = {}
    title = None
    i = 0
    while i < len(rows):
        cells = [c.strip() for c in rows[i]]
        nonempty = [c for c in cells if c]
        if len(nonempty) == 1 and len(cells) <= 2:
            title = nonempty[0]
            i += 1
            continue
        hm = _header_map(cells)
        if title and {"side", "qty", "symbol"} <= hm.keys():
            body = []
            i += 1
            while i < len(rows):
                c = [x.strip() for x in rows[i]]
                if not any(c):
                    break
                if len([x for x in c if x]) == 1 and len(c) <= 2:
                    break
                body.append(c)
                i += 1
            sections.setdefault(title, (cells, body))
            title = None
            continue
        i += 1
    return sections


def parse_statement_csv(raw: bytes, today: _dt.date | None = None,
                        holdings_at=None, unknown_sell: str = "close"
                        ) -> tuple[list[dict], list[str], dict]:
    """thinkorswim Account Statement CSV → (review rows, messages, meta).

    Uses the Account Trade History table: real fills, with each leg's own price.
    Falls back to Account Order History (filled orders only, limit prices) when a
    statement was exported without trade history.
    """
    today = today or _dt.date.today()
    text = raw.decode("utf-8-sig", errors="replace")
    if _is_transaction_history(text):
        return parse_transaction_history(text, today, holdings_at, unknown_sell)
    sections = _statement_sections(text)
    pick = None
    for name in sections:
        if "trade history" in name.lower():
            pick, prices_are = name, "fill"
            break
    if pick is None:
        for name in sections:
            if "order history" in name.lower():
                pick, prices_are = name, "order"
                break
    if pick is None:
        return [], ["No trade table found. In thinkorswim open Monitor → Account "
                    "Statement, pick the date range, and use the menu at the top right "
                    "to Export to File (CSV)."], {"section": None}

    header, body = sections[pick]
    hm = _header_map(header)

    def cell(r, key):
        i = hm.get(key)
        return r[i].strip() if i is not None and i < len(r) else ""

    legs = []
    unread = 0
    for r in body:
        side = _SIDES.get(cell(r, "side").upper())
        qty = _num(cell(r, "qty"))
        sym = cell(r, "symbol").upper()
        if not side or qty is None or not sym:
            if any(r):
                unread += 1
            continue
        date, tm, _ = _parse_datetime(cell(r, "time"))
        t = cell(r, "type").upper()
        itype = _TYPES.get(t, "Stock")
        if sym.startswith("/"):
            itype = "Future"
        eff = cell(r, "effect").upper().replace(" ", "_")
        price = _num(cell(r, "price"))
        status = cell(r, "status").upper().replace(" ", "_")
        legs.append({
            "date": date, "time": tm,
            "spread": cell(r, "spread").upper().split(" ")[0] or None,
            "side": side, "effect": _EFFECTS.get(eff), "qty": abs(qty), "symbol": sym,
            "type": itype,
            "expiration": parse_expiration(cell(r, "exp"), date) if itype in ("Put", "Call") else None,
            "strike": abs(_num(cell(r, "strike"))) if itype in ("Put", "Call") and _num(cell(r, "strike")) is not None else None,
            "price": abs(price) if price is not None else None,
            "price_kind": prices_are,
            "status": (_STATUSES.get(status, status) if status else
                       ("FILLED" if prices_are == "fill" else None)),
        })
    rows, messages = _finish_rows(legs, prices_are, today)
    if unread:
        messages.append(f"{unread} line(s) in {pick} could not be read and were left out.")
    if prices_are == "order":
        messages.append("This statement has no Trade History, so prices come from Order "
                        "History (the order's limit price). Re-export with Trade History "
                        "for exact fills.")
    return rows, messages, {"section": pick, "prices_are": prices_are}


# ── Review rows → trades ──────────────────────────────────────────────────────

def _cell_date(v):
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        import pandas as pd
        if pd.isna(v):                      # NaT is a datetime subclass: test first
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, _dt.datetime):
        return v.date()
    if isinstance(v, _dt.date):
        return v
    try:
        import pandas as pd
        if pd.isna(v):
            return None
        return pd.to_datetime(v).date()
    except Exception:
        return None


def _isblank(v) -> bool:
    if v is None:
        return True
    try:
        import math
        return isinstance(v, float) and math.isnan(v)
    except Exception:
        return False


def validate_rows(rows: list[dict], fallback_date=None) -> list[str]:
    """Problems that would stop a ticked row from importing, by row number.

    `fallback_date` stands in for a missing Date (positions carry none).
    """
    problems = []
    for n, r in enumerate(rows, start=1):
        if not r.get("Import"):
            continue
        miss = []
        if _cell_date(r.get("Date")) is None and _cell_date(fallback_date) is None:
            miss.append("entry date" if r.get("Status") == "POSITION" else "date")
        if _isblank(r.get("Qty")) or not r.get("Qty"):
            miss.append("quantity")
        if not str(r.get("Symbol") or "").strip():
            miss.append("symbol")
        if _isblank(r.get("Price")):
            miss.append("price")
        if r.get("Type") in ("Put", "Call"):
            if _cell_date(r.get("Expiration")) is None:
                miss.append("expiration")
            if _isblank(r.get("Strike")):
                miss.append("strike")
        if r.get("Type") == "Future":
            problems.append(f"Row {n} ({r.get('Symbol')}): futures can't be imported here.")
            continue
        if miss:
            problems.append(f"Row {n} ({r.get('Symbol') or '?'}): no {', '.join(miss)}.")
    return problems


def rows_to_trades(rows: list[dict], source_label: str = "thinkorswim",
                   fallback_date=None) -> tuple[list[dict], list[str]]:
    """Ticked review rows → (trade dicts for import_parsed_trades, messages).

    Pairs closes against opens first in, first out, per instrument (an option's
    strike and expiration are part of the instrument). Opens of one instrument
    on the same day at the same side merge into one trade, as a typed-in trade
    would. A close larger than what this file opened is passed on as close-only,
    for the importer to match against a trade already in the log. A position
    partly closed in the file splits into a closed trade and an open remainder.
    """
    messages: list[str] = []
    fills = []
    for n, r in enumerate(rows):
        if not r.get("Import"):
            continue
        d = _cell_date(r.get("Date")) or _cell_date(fallback_date)
        if d is None:                       # validate_rows reports it; never store NaT
            messages.append(f"{r.get('Symbol')}: no date, so left out.")
            continue
        itype = {"Put": "option", "Call": "option"}.get(r.get("Type"), "stock")
        exp = _cell_date(r.get("Expiration")) if itype == "option" else None
        strike = float(r["Strike"]) if itype == "option" and not _isblank(r.get("Strike")) else None
        side = str(r.get("Side") or "").upper()
        eff = str(r.get("Open/Close") or "").upper()
        is_open = "OPEN" in eff if eff else side == "BUY"
        fills.append({
            "n": n, "date": d, "time": str(r.get("Time") or ""),
            "ticker": str(r.get("Symbol")).strip().upper(),
            "itype": itype, "exp": exp.isoformat() if exp else None, "strike": strike,
            "opt": r.get("Type", "").lower() if itype == "option" else None,
            "qty": abs(float(r["Qty"])), "price": float(r["Price"]),
            "buy": side == "BUY", "open": is_open, "group": r.get("_group"),
            "fee": 0.0 if _isblank(r.get("_fees")) else float(r.get("_fees") or 0),
        })
    fills.sort(key=lambda f: (f["date"], f["time"], f["n"]))

    def key(f):
        return (f["ticker"], f["itype"], f["exp"], f["strike"], f["opt"])

    def base(f, side, fee=0.0):
        mult = 100.0 if f["itype"] == "option" else 1.0
        note = f"Imported from {source_label}"
        if fee > 0.005:
            note += f" · Fees: ${fee:.2f}"
        return {
            "ticker": f["ticker"], "instrument_type": f["itype"],
            "expiration": f["exp"], "strike": f["strike"], "option_type": f["opt"],
            "multiplier": mult, "side": side, "exchange": "",
            "notes": note,
            "stop_enabled": False, "opening_stop": None, "current_stop": None,
            "tag_ids": [], "leg_group": None, "leg_label": None,
        }

    lots: dict[tuple, list[dict]] = {}
    trades: list[dict] = []
    for f in fills:
        k = key(f)
        book = lots.setdefault(k, [])
        side = "long" if f["buy"] else "short"
        if f["open"]:
            last = book[-1] if book else None
            if (last and last["date"] == f["date"] and last["side"] == side
                    and not last["exits"]):
                q = last["qty"] + f["qty"]
                last["price"] = (last["price"] * last["qty"] + f["price"] * f["qty"]) / q
                last["qty"] = last["orig"] = q
                last["fee"] += f["fee"]
            else:
                book.append({"f": f, "date": f["date"], "side": side, "qty": f["qty"],
                             "orig": f["qty"], "price": f["price"], "exits": [],
                             "group": f["group"], "fee": f["fee"]})
            continue
        # A close: buying closes shorts, selling closes longs.
        want = "short" if f["buy"] else "long"
        remaining = f["qty"]
        for lot in book:
            if remaining <= 1e-9:
                break
            if lot["side"] != want or lot["qty"] <= 1e-9:
                continue
            take = min(lot["qty"], remaining)
            lot["exits"].append((take, f["price"], f["date"], f["fee"] * take / f["qty"]))
            lot["qty"] -= take
            remaining -= take
        if remaining > 1e-9:
            td = base(f, want, f["fee"] * remaining / f["qty"])
            td.update({"entry_date": None, "entry_price": None, "quantity": remaining,
                       "exit_date": f["date"], "exit_price": round(f["price"], 6),
                       "close_only": True})
            trades.append(td)

    for book in lots.values():
        for lot in book:
            closed = sum(e[0] for e in lot["exits"])
            if closed > 1e-9:
                px = sum(e[0] * e[1] for e in lot["exits"]) / closed
                fee = lot["fee"] * closed / lot["orig"] + sum(e[3] for e in lot["exits"])
                td = base(lot["f"], lot["side"], fee)
                td.update({"entry_date": lot["date"], "entry_price": round(lot["price"], 6),
                           "quantity": closed, "exit_date": max(e[2] for e in lot["exits"]),
                           "exit_price": round(px, 6), "_group": lot["group"]})
                trades.append(td)
            if lot["qty"] > 1e-9:
                td = base(lot["f"], lot["side"], lot["fee"] * lot["qty"] / lot["orig"])
                td.update({"entry_date": lot["date"], "entry_price": round(lot["price"], 6),
                           "quantity": lot["qty"], "exit_date": None, "exit_price": None,
                           "_group": lot["group"]})
                trades.append(td)

    # Legs opened by one multi-leg order are one spread.
    import uuid
    groups: dict = {}
    for t in trades:
        if t["instrument_type"] == "option" and t.get("_group") is not None and not t.get("close_only"):
            groups.setdefault((t["_group"], t["exit_date"] is None), []).append(t)
    for legs in groups.values():
        if len(legs) < 2:
            continue
        gid = uuid.uuid4().hex[:8]
        for t in legs:
            t["leg_group"] = gid
            t["leg_label"] = (f"{'Long' if t['side'] == 'long' else 'Short'} "
                              f"{(t['option_type'] or '').title()} ${t['strike']:.2f}")
    for t in trades:
        t.pop("_group", None)

    co = sum(1 for t in trades if t.get("close_only"))
    if co:
        messages.append(f"{co} closing order(s) have no opening order in this import. "
                        "They'll close the matching open trade already in your log, if there is one.")
    trades.sort(key=lambda t: (t.get("entry_date") or t.get("exit_date"), t["ticker"]))
    return trades, messages
