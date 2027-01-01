"""Build state/site.json, the only data file the public website reads.

Every call here is a fixed rule applied the same way to every company. An IPO's `call` is the Telegram digest's
own rule (src/analysis/ipo_status.py), from the grey market and the bids alone. Its `rating` adds the prospectus
(src/website/rating.py) and is what the page shows.
"""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

import requests

from src.analysis.ipo_status import APPLY_MIN_GAIN_PCT, APPLY_MIN_SUBSCRIPTION_TIMES, ipo_status
from src.common.logging import logger
from src.ingestion.bse_ipos import BSE_SUFFIX
from src.results.monitor import extract_xbrl_metrics
from src.website.bse import BseData, name_key
from src.website.briefs import (
    FILED_ORDER,
    FORM_NAMES,
    RULES_VERSION,
    TRIVIAL,
    classify,
    filing_brief,
    is_official_order,
    pick_news,
)
from src.website.ipo_facts import add_ratings, rating_record, update_facts
from src.website.rating import AVOID_BELOW, GOOD_FROM, NAMES, WEIGHTS
from src.website.sources import (
    NSE_SITE,
    NseClient,
    fetch_bse_filings,
    fetch_bse_result_filings,
    fetch_bse_summary,
    fetch_filing_text,
    fetch_news,
    mentions_company,
    short_company_name,
)

IST = ZoneInfo("Asia/Kolkata")
BSE_SITE = "https://www.bseindia.com"
RECENT_IPO_DAYS = 60
FRESH_HOURS = 48  # same freshness window as the Telegram digest
STRONG_REVENUE_YOY, STRONG_PROFIT_YOY, WEAK_PROFIT_YOY = 10.0, 15.0, -10.0

# Routine filings that say nothing about the business.
ROUTINE_FILINGS = re.compile(
    r"trading window|newspaper|certificate under|loss of (share )?certificate|duplicate share|"
    r"investor (meet|presentation)|analysts?/institutional|esop|esos|book closure|shareholders? meeting|"
    r"reg(ulation)?\.? ?74|compliance certificate|machine readable form",
    re.IGNORECASE,
)
# Openings and whole texts that tell the reader nothing.
FILING_PREFIX = re.compile(
    r"^(announcement under regulation 30 ?\(lodr\) ?-? ?|"
    r"(announcement|intimation|discl?o?s?ure) (under|pursuant to) reg(ulation)?\.? ?30 of\b.{0,90}?\bregulations?,? ?2015\W*|"
    r"(pursuant to|in terms of|in compliance with|in accordance with|with reference to)\b.{0,220}?\binform(ed)?\b.{0,40}?\bthat )",
    re.IGNORECASE,
)
EMPTY_DETAIL = re.compile(
    r"^((an )?(intimation|announcement|disclosure)|(as per |please find )?(the )?(attached|enclosed)\b.{0,60}|"
    r"(announcement|intimation|discl?o?s?ure) (under|pursuant to) reg(ulation)?\.? ?30\b.{0,60})$",
    re.IGNORECASE,
)


def classify_flag(text: str, is_subject: Callable[[str], bool] = lambda before: True) -> Optional[Dict[str, str]]:
    """The coloured tag for a good or bad event. Neutral and unclear events get none."""
    event = classify(text, is_subject)
    return {"tone": event.tone, "label": event.label} if event.tone in {"good", "bad"} else None


def _nse_datetime(value: Any) -> Optional[datetime]:
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%d-%b-%Y"):
        try:
            return datetime.strptime(str(value or "").strip().title(), fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def _utc(value: Any) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


# ------------------------------------------------------------------ IPOs
def _latest(snapshots: Iterable[Any], field: str) -> tuple[Optional[float], Optional[datetime]]:
    usable = [s for s in snapshots or [] if _utc(getattr(s, "captured_at", None)) and getattr(s, field, None) is not None]
    if not usable:
        return None, None
    newest = max(usable, key=lambda s: _utc(s.captured_at))
    return float(getattr(newest, field)), _utc(newest.captured_at)


def is_share_issue(ipo: Any) -> bool:
    """The NSE feed also lists public bond issues (symbols like AELNCD4). Those are not IPOs."""
    return not re.search(r"NCD\d*$", str(ipo.symbol or "").upper())


def plain_reason(call: str, gain: Optional[float], times: Optional[float], *, closed: bool, on: str = "NSE") -> str:
    if call == "WAIT":
        return "NSE and BSE show different dates or prices for this issue. Check the exchange before acting."
    if call == "UNABLE_TO_ASSESS":
        demand = f" Bids on {on} so far cover {times:.2f}x of the shares." if times is not None and not closed else ""
        return "There was no usable grey-market price, so there is no basis for a call." + demand
    if call == "AVOID":
        return f"The grey market priced it {abs(gain):.1f}% below the issue price, which points to a listing loss."
    if call == "APPLY":
        return f"The grey market pointed to a {gain:.1f}% listing gain and bids covered {times:.1f}x of the shares."
    if times is None:
        return f"The grey market pointed to a {gain:.1f}% gain, but there is no bid data to confirm demand."
    gaps = []
    if gain < APPLY_MIN_GAIN_PCT:
        gaps.append(f"expected gain is {gain:.1f}% (needs {APPLY_MIN_GAIN_PCT:.0f}%)")
    if times < APPLY_MIN_SUBSCRIPTION_TIMES:
        gaps.append(f"bids cover {times:.1f}x of the shares (needs {APPLY_MIN_SUBSCRIPTION_TIMES:.0f}x)")
    text = " and ".join(gaps)
    return text[:1].upper() + text[1:] + "."


def build_ipo(
    ipo: Any,
    *,
    now: datetime,
    live_subscription: Dict[str, Dict[str, Any]],
    prices: Dict[str, Dict[str, float]],
    companies: Dict[str, Dict[str, str]],
    bse: Optional[BseData] = None,
) -> Optional[Dict[str, Any]]:
    bse = bse or BseData()
    today = now.astimezone(IST).date()
    opens = ipo.verified_open_date or ipo.announced_open_date
    closes = ipo.verified_close_date or ipo.announced_close_date
    if not opens or not closes or not is_share_issue(ipo) or closes < today - timedelta(days=RECENT_IPO_DAYS):
        return None
    symbol = str(ipo.symbol).upper()
    closed = closes < today
    key = name_key(ipo.company_name)
    issue, bse_only = bse.issues.get(key), symbol.endswith(BSE_SUFFIX)
    code = (bse.companies.get(key) or {}).get("code") if bse_only else None
    listed = bse.prices.get(code) if bse_only else prices.get(symbol)
    price = listed if closed else None
    phase = "upcoming" if today < opens else "open" if not closed else "listed" if price else "closed"

    gmp, gmp_at = _latest(ipo.gmp_snapshots, "gmp_value")
    times, times_at = _latest(getattr(ipo, "subscription_snapshots", None), "overall_times")
    live = live_subscription.get(symbol)
    if live and phase == "open":
        times, times_at = float(live["overall_times"]), now
    bids = bse.bids.get(key) if phase == "open" else None
    if bids and bse_only:
        times, times_at = bids["times"], now
    if not closed:  # while bidding is open an old reading must not drive a call
        cutoff = now - timedelta(hours=FRESH_HOURS)
        gmp = gmp if gmp_at and gmp_at >= cutoff else None
        times = times if times_at and times_at >= cutoff else None

    result = ipo_status(
        source_conflict=ipo.status == "SOURCE_CONFLICT",
        gmp_value=gmp,
        issue_price=ipo.max_price,
        overall_subscription=times,
    )
    gain = result["estimated_listing_gain_pct"]
    exchange = "BSE" if bse_only else "NSE"
    reason = plain_reason(result["status"], gain, times, closed=closed, on=exchange)
    if closed and getattr(ipo, "untracked", False):
        reason = "This site was not tracking BSE-only IPOs while bidding was open, so it made no call."
    if bse_only:
        url = f"{BSE_SITE}/stock-share-price/x/y/{code}/" if phase == "listed" else (issue or {}).get("url") or f"{BSE_SITE}/publicissue.html"
    else:
        url = f"{NSE_SITE}/get-quotes/equity?symbol={symbol}" if phase == "listed" else f"{NSE_SITE}/market-data/all-upcoming-issues-ipo"
    record = {
        "symbol": symbol,
        "name": ipo.company_name,
        "kind": "InvIT" if "INVIT" in symbol else "SME" if ipo.issue_type == "SME" else "Main board",
        "exchange": "NSE and BSE" if issue and not bse_only else exchange,
        "phase": phase,
        "opens": opens.isoformat(),
        "closes": closes.isoformat(),
        "price_low": ipo.min_price,
        "price_high": ipo.max_price,
        "size_cr": ipo.issue_size_cr,
        "gmp": gmp,
        "expected_gain_pct": gain,
        "subscription": None if times is None else round(times, 2),
        "subscription_on": exchange,
        "subscription_both": bids["times"] if bids and bids["both"] and not bse_only else None,
        "call": result["status"],
        "reason": reason,
        "listed_on": (bse.listed.get(key) if bse_only else (companies.get(symbol) or {}).get("listed")) or None,
        "price_now": None,
        "vs_issue_pct": None,
        "url": url,
    }
    if price and ipo.max_price:
        record["price_now"] = price["close"]
        record["vs_issue_pct"] = round((price["close"] / ipo.max_price - 1) * 100, 1)
    return record


def untracked_issues(
    ipos: Iterable[Any], bse: BseData, *, today: date, nse_issues: Iterable[Dict[str, Any]] = (),
) -> List[Any]:
    """Issues that discovery has not stored: ones on either exchange it has yet to pick up, and BSE SME ones that
    closed before BSE was tracked. Main-board issues list on both exchanges, so an old one missing here is left out."""
    known = {name_key(ipo.company_name) for ipo in ipos}
    found = []
    for row in nse_issues:
        key, opens, closes = name_key(row["company_name"]), *(_nse_datetime(row.get(f"verified_{end}_date")) for end in ("open", "close"))
        if key in known or not row.get("symbol") or not opens or not closes or closes.date() < today:
            continue
        known.add(key)
        found.append(SimpleNamespace(
            symbol=row["symbol"], company_name=row["company_name"], issue_type=row["issue_type"],
            status="IPO_DISCOVERED", untracked=True,
            verified_open_date=opens.date(), verified_close_date=closes.date(),
            announced_open_date=opens.date(), announced_close_date=closes.date(),
            min_price=row["min_price"], max_price=row["max_price"], issue_size_cr=row["issue_size_cr"],
            gmp_snapshots=[], subscription_snapshots=[],
        ))
    for key, issue in bse.issues.items():
        sme = issue["issue_type"] == "SME"
        if key in known or (issue["closes"] < today and not sme):
            continue
        symbol = (bse.companies.get(key) or {}).get("symbol") or f"ISSUE{issue['ipo_no']}"
        found.append(SimpleNamespace(
            symbol=symbol + (BSE_SUFFIX if sme else ""), company_name=issue["company_name"], issue_type=issue["issue_type"],
            status="IPO_DISCOVERED", untracked=True,
            verified_open_date=issue["opens"], verified_close_date=issue["closes"],
            announced_open_date=issue["opens"], announced_close_date=issue["closes"],
            min_price=issue["min_price"], max_price=issue["max_price"], issue_size_cr=issue["issue_size_cr"],
            gmp_snapshots=[], subscription_snapshots=[],
        ))
    return found


def track_record(ipos: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """How each kind of call has turned out against the issue price, for IPOs that have listed."""
    record: Dict[str, Dict[str, Any]] = {}
    for call in ("APPLY", "NEUTRAL", "AVOID", "UNABLE_TO_ASSESS"):
        moves = [i["vs_issue_pct"] for i in ipos if i["call"] == call and i["vs_issue_pct"] is not None]
        if moves:
            record[call] = {
                "count": len(moves),
                "above_issue": sum(1 for move in moves if move > 0),
                "average_pct": round(sum(moves) / len(moves), 1),
            }
    return record


# ------------------------------------------------------------------ quarterly results
def _change(current: Optional[float], base: Optional[float]) -> Optional[float]:
    """Percent change, only where a percentage is meaningful (positive base)."""
    if current is None or base is None or base <= 0:
        return None
    return round((current / base - 1) * 100, 1)


def read_quarter(current: Dict[str, Any], year_ago: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Strong, mixed or weak, from revenue and profit against the same quarter last year."""
    revenue, profit = current.get("revenue_cr"), current.get("profit_cr")
    base = year_ago or {}
    revenue_yoy, profit_yoy = _change(revenue, base.get("revenue_cr")), _change(profit, base.get("profit_cr"))
    old_profit = base.get("profit_cr")

    def moved(label: str, pct: float) -> str:
        return f"{label} {'up' if pct >= 0 else 'down'} {abs(pct):.1f}%"

    parts = [moved("revenue", revenue_yoy)] if revenue_yoy is not None else []
    if profit is not None and profit < 0:
        before = "" if old_profit is None else ", after a profit" if old_profit > 0 else ", as it did"
        when = " in the same quarter last year" if before else ""
        sales = f" Revenue was {'up' if revenue_yoy >= 0 else 'down'} {abs(revenue_yoy):.1f}%." if revenue_yoy is not None else ""
        return {"view": "WEAK", "reason": f"Made a loss{before}{when}.{sales}",
                "revenue_yoy_pct": revenue_yoy, "profit_yoy_pct": None}
    elif profit is not None and old_profit is not None and old_profit <= 0:
        view = "STRONG" if revenue_yoy is not None and revenue_yoy >= STRONG_REVENUE_YOY else "MIXED"
        parts.append("moved from a loss to a profit")
    elif profit_yoy is None:
        view = "NO_VIEW"
    else:
        parts.append(moved("profit", profit_yoy))
        if profit_yoy <= WEAK_PROFIT_YOY:
            view = "WEAK"
        elif profit_yoy >= STRONG_PROFIT_YOY and revenue_yoy is not None and revenue_yoy >= STRONG_REVENUE_YOY:
            view = "STRONG"
        else:
            view = "MIXED"
    text = " and ".join(parts)
    reason = f"{text[:1].upper()}{text[1:]} against the same quarter last year." if text else (
        "No comparable quarter from last year was found."
    )
    return {"view": view, "reason": reason, "revenue_yoy_pct": revenue_yoy, "profit_yoy_pct": profit_yoy}


def pick_filings(rows: List[Dict[str, Any]]) -> Dict[date, Dict[str, Any]]:
    """One filing per quarter: consolidated if the company files it, and the revised copy if there is one."""
    financial = []
    for row in rows:
        ended = _nse_datetime(row.get("qe_Date"))
        if ended and "financial" in str(row.get("type") or "").lower() and str(row.get("xbrl") or "").startswith("https://"):
            financial.append((ended.date(), row))
    if not financial:
        return {}
    newest = max(ended for ended, _ in financial)
    # Compare like with like: the newest quarter decides consolidated or standalone for all quarters.
    basis = "Consolidated" if any(
        ended == newest and row.get("consolidated") == "Consolidated" for ended, row in financial
    ) else "Standalone"
    picked: Dict[date, Dict[str, Any]] = {}
    for ended, row in financial:
        if row.get("consolidated") != basis:
            continue
        kept = picked.get(ended)
        filed = _nse_datetime(row.get("broadcast_Date")) or (kept or {}).get("filed")
        if kept is None or row.get("type_Sub") == "Revision":
            picked[ended] = {"url": row["xbrl"], "page": row.get("ixbrl") or row["xbrl"], "filed": filed, "basis": basis}
        elif kept["filed"] is None:
            kept["filed"] = filed
    return picked


def latest_results(client: NseClient, symbol: str) -> Optional[Dict[str, Any]]:
    filings = pick_filings(client.integrated_results(symbol))
    if not filings:
        return None
    quarters = sorted(filings, reverse=True)
    newest = quarters[0]
    year_ago = next((q for q in quarters if (q.year, q.month) == (newest.year - 1, newest.month)), None)

    def figures(quarter: Optional[date]) -> Optional[Dict[str, Any]]:
        if quarter is None:
            return None
        metrics = extract_xbrl_metrics(client.get(filings[quarter]["url"]).content, quarter.isoformat(), "Quarter")
        if metrics.get("status") != "EXTRACTED":
            return None
        return {"revenue_cr": metrics.get("revenue_cr"), "profit_cr": metrics.get("pat_cr")}

    current = figures(newest)
    if current is None:
        return None
    filing = filings[newest]
    return {
        "quarter_ended": newest.isoformat(),
        "filed_at": filing["filed"].isoformat() if filing["filed"] else None,
        "basis": filing["basis"].lower(),
        "revenue_cr": current["revenue_cr"],
        "profit_cr": current["profit_cr"],
        "url": filing["page"],
        **read_quarter(current, figures(year_ago)),
    }


# ------------------------------------------------------------------ filings, events, news
def recent_filings(rows: List[Dict[str, Any]], *, today: date, days: int = 30, limit: int = 6) -> List[Dict[str, Any]]:
    filings, seen = [], set()
    for row in rows:
        at = _nse_datetime(row.get("an_dt"))
        title, detail = str(row.get("desc") or "").strip(), str(row.get("attchmntText") or "").strip()
        url = str(row.get("attchmntFile") or "")
        if not at or not title or not 0 <= (today - at.date()).days <= days or not url.startswith("https://"):
            continue
        if ROUTINE_FILINGS.search(title) or ROUTINE_FILINGS.search(detail[:160]):
            continue
        key = (title.lower(), at.date())
        if key in seen:
            continue
        seen.add(key)
        detail = re.sub(r"^.{0,90}? has (informed|submitted to) the Exchange (regarding |about |that )?", "", detail, flags=re.IGNORECASE)
        detail = re.sub(r"\s+", " ", detail).strip(" '\".")
        titled = re.match(r"^a press release dated .{5,30}?, titled \"?(.+)$", detail, re.IGNORECASE)
        detail = text = titled.group(1) if titled else detail
        detail = FILING_PREFIX.sub("", detail)
        detail = detail[:1].upper() + detail[1:] if detail != text else detail
        if detail.lower() == title.lower() or EMPTY_DETAIL.match(detail):
            detail = ""
        if not detail and re.fullmatch(r"(general )?updates?|general|press release|announcement", title, re.IGNORECASE):
            continue  # nothing to tell the reader
        flag = classify_flag(FORM_NAMES.sub("", f"{title}. {detail}"))
        if not flag and FILED_ORDER.search(detail) and not is_official_order(detail):
            flag = {"tone": "good", "label": "Order win"}
        filings.append({
            "title": title,
            "detail": detail if len(detail) <= 200 else detail[:200].rsplit(" ", 1)[0] + "…",
            "url": url,
            "at": at.isoformat(),
            "flag": flag,
        })
    filings.sort(key=lambda item: item["at"], reverse=True)
    return filings[:limit]


def add_briefs(
    filings: List[Dict[str, Any]],
    *,
    company: str,
    revenue_cr: Optional[float],
    previous: Iterable[Dict[str, Any]],
    read: Callable[[str], str],
    limit: int = 6,
) -> tuple[List[Dict[str, Any]], bool]:
    """Give each filing its brief. Returns the ones worth showing, and whether the exchange answered.
    A filing is read once: later builds reuse its brief, and retry only what failed."""
    done = {
        item["url"]: item["brief"] for item in previous
        if (item.get("brief") or {}).get("rules") == RULES_VERSION and item["brief"].get("read")
    }
    kept, seen, reachable = [], set(), True
    for filing in filings:
        title, detail = filing["title"], filing["detail"]
        if TRIVIAL.search(f"{title}. {detail}") and not filing["flag"]:
            continue
        brief = done.get(filing["url"])
        if not brief:
            text, was_read = "", False
            if reachable:
                try:
                    text, was_read = read(filing["url"]), True
                except Exception as exc:
                    logger.warning("Website: a filing of %s could not be read (%s: %s).", company, type(exc).__name__, exc)
                    # When the exchange itself is not answering, the rest waits for the next build.
                    reachable = not isinstance(exc, (requests.Timeout, requests.ConnectionError))
            brief = filing_brief(title, detail, text, revenue_cr, company)
            # Without revenue an order's size is unknown, so that brief is written again once results are in.
            brief["read"] = was_read and (revenue_cr is not None or brief["label"] != "Order win")
        key = (brief["label"], brief["what"][:80].lower())
        if key in seen:
            continue
        seen.add(key)
        flag = {"tone": brief["tone"], "label": brief["label"]} if brief["tone"] in {"good", "bad"} else None
        kept.append({**filing, "flag": flag, "brief": brief})
    return kept[:limit], reachable


def bse_results(entry: Dict[str, Any], *, today: date) -> Optional[Dict[str, Any]]:
    """Companies that file with BSE. Its summary has no year-ago quarter, so no strong or weak view is given."""
    code = str(entry["bse_scrip_code"])
    summary, filings = fetch_bse_summary(code), fetch_bse_result_filings(entry, today=today)
    if not summary and not filings:
        return None
    newest = max(filings, key=lambda item: str(item.get("broadcast_time") or ""), default={})
    filed = newest.get("broadcast_time")
    result = {
        "quarter_ended": None, "filed_at": None, "basis": None, "revenue_cr": None, "profit_cr": None,
        "url": newest.get("attachment_url") or f"https://www.bseindia.com/stock-share-price/x/y/{code}/", "view": "NO_VIEW",
        "reason": "The figures could not be read automatically. Open the filing to see them.",
        "revenue_yoy_pct": None, "profit_yoy_pct": None,
    }
    if filed:
        result["filed_at"] = datetime.fromisoformat(filed).replace(tzinfo=IST, microsecond=0).isoformat()
    if summary:
        current, before = summary["current"], summary["previous"]
        moves = [
            f"{label} {'up' if change >= 0 else 'down'} {abs(change):.1f}%"
            for label, change in (("revenue", _change(current["revenue_cr"], before["revenue_cr"])),
                                  ("profit", _change(current["profit_cr"], before["profit_cr"]))) if change is not None
        ]
        text = " and ".join(moves)
        result.update(
            quarter_ended=summary["quarter_ended"].isoformat(), **current,
            reason=(f"{text[:1].upper()}{text[1:]} against the previous quarter. " if text else "")
            + "BSE's summary has no year-ago quarter to compare with.",
        )
    return result


def display_name(entry: Dict[str, Any]) -> str:
    """Prefer a normally-cased spelling over an all-capitals exchange name."""
    names = [str(entry.get("company_name") or entry["symbol"]), *(entry.get("company_name_aliases") or [])]
    return short_company_name(next((name for name in names if name.upper() != name), names[0]))


def next_event(rows: List[Dict[str, Any]], *, today: date) -> Optional[Dict[str, str]]:
    upcoming = []
    for row in rows:
        when = _nse_datetime(row.get("date"))
        if when and when.date() >= today:
            upcoming.append({"on": when.date().isoformat(), "purpose": str(row.get("purpose") or "Board meeting").strip()})
    return min(upcoming, key=lambda item: item["on"]) if upcoming else None


def build_company(
    entry: Dict[str, Any],
    *,
    client: Optional[NseClient],
    today: date,
    price: Optional[Dict[str, float]],
    previous: Optional[Dict[str, Any]],
    problems: List[str],
) -> Dict[str, Any]:
    symbol, exchange = entry["symbol"], entry["exchange"]
    name = str(entry.get("company_name") or symbol)
    on_nse = exchange == "NSE"

    def part(key: str, label: str, read: Callable[[], Any], empty: Any) -> Any:
        """One failed source keeps the last good copy instead of blanking the card."""
        try:
            return read()
        except Exception as exc:
            logger.warning("Website: %s failed for %s (%s).", label, symbol, type(exc).__name__)
            problems.append(f"{symbol}: {label} could not be refreshed")
            return (previous or {}).get(key, empty)

    record: Dict[str, Any] = {
        "symbol": symbol,
        "name": display_name(entry),
        "exchange": exchange,
        "bse_code": entry.get("bse_scrip_code"),
        "price": price["close"] if price else None,
        "change_pct": _change(price["close"], price["previous"]) if price else None,
        "results": None,
        "filings": [],
        "next_event": None,
        "news": [],
        "url": f"{NSE_SITE}/get-quotes/equity?symbol={symbol}" if on_nse
        else f"https://www.bseindia.com/stock-share-price/x/y/{entry.get('bse_scrip_code')}/",
    }

    def briefed(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        filings, all_read = add_briefs(
            recent_filings(rows, today=today, limit=12), company=record["name"],
            revenue_cr=(record["results"] or {}).get("revenue_cr"),
            previous=(previous or {}).get("filings") or [], read=fetch_filing_text,
        )
        if not all_read:
            problems.append(f"{symbol}: some filings could not be read")
        return filings

    if on_nse and client:
        record["results"] = part("results", "results", lambda: latest_results(client, symbol), None)
        record["filings"] = part("filings", "filings", lambda: briefed(client.announcements(symbol)), [])
        record["next_event"] = part("next_event", "event calendar", lambda: next_event(client.events(symbol), today=today), None)
    elif not on_nse:
        record["results"] = part("results", "results", lambda: bse_results(entry, today=today), None)
        record["filings"] = part("filings", "filings", lambda: briefed(
            fetch_bse_filings(str(entry["bse_scrip_code"]), today=today)), [])
    elif previous:
        record.update({key: previous.get(key) for key in ("results", "filings", "next_event")})
    record["news"] = part("news", "news", lambda: pick_news(
        fetch_news(name, symbol, today=today), company=record["name"],
        is_subject=lambda before: mentions_company(before, name, symbol), filings=record["filings"] or [],
    ), [])
    return record


def watchlist_price(
    entry: Dict[str, Any], *, prices: Dict[str, Dict[str, float]], companies: Dict[str, Dict[str, str]], bse: BseData,
) -> Optional[Dict[str, float]]:
    symbol = entry["symbol"]
    if entry["exchange"] == "NSE":
        return prices.get(symbol)
    # NSE's price stands in only for the same company. Some BSE symbols belong to someone else on NSE.
    nse_name = str((companies.get(symbol) or {}).get("name") or "")
    same = bool(nse_name) and name_key(nse_name) == name_key(str(entry.get("company_name") or ""))
    return bse.prices.get(str(entry.get("bse_scrip_code"))) or (prices.get(symbol) if same else None)


# ------------------------------------------------------------------ whole file
def build_site(
    *,
    ipos: Iterable[Any],
    watchlist: List[Dict[str, Any]],
    client: Optional[NseClient],
    previous: Dict[str, Any],
    companies: Dict[str, Dict[str, str]],
    live_subscription: Dict[str, Dict[str, Any]],
    price_date: Optional[date],
    prices: Dict[str, Dict[str, float]],
    bse: Optional[BseData] = None,
    nse_issues: Iterable[Dict[str, Any]] = (),
    problems: Optional[List[str]] = None,
    now: Optional[datetime] = None,
    ipo_facts: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Everything the page shows. `ipo_facts` holds what was read from each prospectus, and is brought up to date."""
    now = now or datetime.now(timezone.utc)
    problems, bse, ipos = list(problems or []), bse or BseData(), list(ipos)
    today = now.astimezone(IST).date()
    records = [
        record for ipo in [*ipos, *untracked_issues(ipos, bse, today=today, nse_issues=nse_issues)]
        if (record := build_ipo(
            ipo, now=now, live_subscription=live_subscription, prices=prices, companies=companies, bse=bse,
        ))
    ]
    records.sort(key=lambda item: (item["closes"], item["name"]), reverse=True)
    if ipo_facts is not None:
        numbers = {name_key(issue["company_name"]): issue["ipo_no"] for issue in bse.issues.values()}
        updated = update_facts(
            records, ipo_facts, client=client, today=today.isoformat(), problems=problems,
            ipo_numbers={record["symbol"]: numbers[key] for record in records if (key := name_key(record["name"])) in numbers},
        )
        ipo_facts.clear()
        ipo_facts.update(updated)
    add_ratings(records, ipo_facts or {})
    old = {item.get("symbol"): item for item in previous.get("watchlist", []) if isinstance(item, dict)}
    with ThreadPoolExecutor(max_workers=3) as pool:
        cards = list(pool.map(
            lambda entry: build_company(
                entry, client=client, today=today, previous=old.get(entry["symbol"]), problems=problems,
                price=watchlist_price(entry, prices=prices, companies=companies, bse=bse),
            ),
            watchlist,
        ))
    return {
        "schema_version": 1,
        "generated_at": now.isoformat(timespec="seconds"),
        "price_date": price_date.isoformat() if price_date else None,
        "ipos": records,
        "track_record": track_record(records),
        "rating_record": rating_record(records),
        "watchlist": cards,
        "rules": {
            "good_from": GOOD_FROM,
            "avoid_below": AVOID_BELOW,
            "weights": [[NAMES[key], weight] for key, weight in WEIGHTS.items()],
            "apply_min_gain_pct": APPLY_MIN_GAIN_PCT,
            "apply_min_subscription_times": APPLY_MIN_SUBSCRIPTION_TIMES,
            "strong_revenue_yoy_pct": STRONG_REVENUE_YOY,
            "strong_profit_yoy_pct": STRONG_PROFIT_YOY,
            "weak_profit_yoy_pct": WEAK_PROFIT_YOY,
        },
        "problems": sorted(problems),
    }
