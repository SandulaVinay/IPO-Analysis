"""Read each IPO's prospectus once, keep the facts, and rate the IPO on every build.

A prospectus has 300 to 1,200 pages and takes about ten seconds to read, so the facts are kept in
state/ipo_facts.json. Only public facts from the exchanges' own files are stored. A build stops starting new ones
when its time is used up, and the next build goes on from there.
"""

import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from multiprocessing import get_context
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote_plus, urlsplit

import requests

from src.common.logging import logger
from src.ingestion.bse_ipos import bse_get
from src.results.monitor import bse_api_headers
from src.website.prospectus import PARSER_VERSION, bse_offer, read_offer_text, read_pages, read_prospectus
from src.website.rating import months_of, rate_ipo, split_periods
from src.website.sources import NSE_SITE, USER_AGENT

READ_SECONDS = 240  # no new prospectus is started after this. The website job may take ten minutes in all
GROUP_SECONDS = 120  # for a few read side by side. One that takes longer is stopped
TOGETHER = 3
KEEP_DAYS = 90
MAX_DOWNLOAD_BYTES = 80_000_000
HOSTS = (".nseindia.com", ".nseindia.in", ".bseindia.com")
PHASE_ORDER = {"open": 0, "upcoming": 1, "closed": 2, "listed": 3}


def find_source(record: Dict[str, Any], client: Any, ipo_no: Optional[int]) -> Dict[str, Any]:
    """Where the prospectus is and what the exchange says about the size of the issue."""
    if record["exchange"] == "BSE":
        if not ipo_no:
            return {}
        row = (bse_get("GetMkt_ISSUE_BBS_IPO", {"IPO_NO": ipo_no}).get("IPONO_0") or [{}])[0]
        shares = re.sub(r"\D", "", str(row.get("Issue_Size_No_of_shares") or ""))
        return {"url": str(row.get("Prospectus_GID") or "").strip(), "shares": int(shares) if shares else None}
    if client is None:
        return {}
    series = "SME" if record["kind"] == "SME" else "EQ"
    detail = client.api(f"ipo-detail?symbol={quote_plus(record['symbol'])}&series={series}")
    rows = {str(row.get("title") or ""): str(row.get("value") or "") for row in (detail.get("issueInfo") or {}).get("dataList") or []}
    size = next((value for title, value in rows.items() if re.search(r"issue\s+size", title, re.IGNORECASE)), "")
    linked = next((value for title, value in rows.items() if re.search(r"prospectus|offer document", title, re.IGNORECASE) and "http" in value), "")
    address = re.search(r"https?://[^\s<>\"']+", linked)
    return {"url": address.group(0) if address else "", "size_text": re.sub(r"\s+", " ", size).strip()}


def read_facts(url: str) -> Dict[str, Any]:
    """Download and read one prospectus. Nothing is saved to disk. Runs in its own process."""
    host = urlsplit(url).hostname or ""
    if not url.startswith("https://") or not host.endswith(HOSTS):
        raise ValueError(f"not an exchange address: {host}")
    headers = bse_api_headers() if host.endswith("bseindia.com") else {"User-Agent": USER_AGENT, "Referer": f"{NSE_SITE}/"}
    with requests.get(url, headers=headers, timeout=(8, 40), stream=True) as response:
        response.raise_for_status()
        content = bytearray()
        for piece in response.iter_content(1 << 20):
            content += piece
            if len(content) > MAX_DOWNLOAD_BYTES:
                raise ValueError("the prospectus is too large to read")
    return read_prospectus(read_pages(bytes(content)))


def _wanted(record: Dict[str, Any], entry: Dict[str, Any], today: str) -> bool:
    if record["kind"] == "InvIT":  # a trust has no such accounts
        return False
    # A file that failed, or an issue whose details can still change, is looked at again once a day.
    return entry.get("checked_on") != today and (not _is_read(entry) or record["phase"] in ("open", "upcoming"))


def _is_read(entry: Dict[str, Any]) -> bool:
    return bool(entry.get("facts")) and entry["facts"].get("parser") == PARSER_VERSION


def read_together(urls: List[str]) -> List[Optional[Dict[str, Any]]]:
    """Read a few prospectuses side by side, in processes of their own. A damaged file cannot hold up the website:
    what is not finished in time is stopped and gives None."""
    with get_context("spawn").Pool(len(urls)) as pool:  # leaving this block ends the processes
        jobs, end, results = [pool.apply_async(read_facts, (url,)) for url in urls], time.monotonic() + GROUP_SECONDS, []
        for url, job in zip(urls, jobs):
            try:
                results.append(job.get(timeout=max(0.1, end - time.monotonic())))
            except Exception as exc:
                logger.warning("Website: a prospectus was not read (%s): %s", type(exc).__name__, url)
                results.append(None)
    return results


def update_facts(
    records: List[Dict[str, Any]], stored: Dict[str, Any], *, client: Any, ipo_numbers: Dict[str, int], today: str,
    problems: List[str], seconds: float = READ_SECONDS, source: Callable[..., Dict[str, Any]] = find_source,
    read: Callable[[List[str]], List[Optional[Dict[str, Any]]]] = read_together, clock: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    """Facts for every IPO on the page, newest first, until the time is used up."""
    # An IPO can be missing from one build when an exchange does not answer, so its facts outlive that.
    oldest = (date.fromisoformat(today) - timedelta(days=KEEP_DAYS)).isoformat()
    facts = {symbol: dict(entry) for symbol, entry in stored.items() if entry.get("checked_on", "") >= oldest}
    for record in records:
        facts.setdefault(record["symbol"], dict(stored.get(record["symbol"]) or {}))
    waiting = [record for record in records if _wanted(record, facts[record["symbol"]], today)]
    waiting.sort(key=lambda record: record["closes"], reverse=True)
    waiting.sort(key=lambda record: PHASE_ORDER.get(record["phase"], 9))
    if not waiting:
        return facts
    began, left = clock(), 0

    def look(record: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return source(record, client, ipo_numbers.get(record["symbol"]))
        except Exception as exc:
            logger.warning("Website: no issue details for %s (%s).", record["symbol"], type(exc).__name__)
            return {}

    for start in range(0, len(waiting), TOGETHER):
        if clock() - began > seconds:
            left = len(waiting) - start
            break
        group = waiting[start:start + TOGETHER]
        with ThreadPoolExecutor(max_workers=TOGETHER) as threads:
            found = list(threads.map(look, group))
        to_read = []
        for record, details in zip(group, found):
            entry = facts[record["symbol"]]
            changed = bool(details.get("url")) and details["url"] != entry.get("url")
            entry.update({key: value for key, value in details.items() if value})
            if entry.get("url") and (changed or not _is_read(entry)):
                to_read.append(entry)
        for entry, known in zip(to_read, read([entry["url"] for entry in to_read]) if to_read else []):
            if known:
                entry["facts"] = known
        for record in group:  # an issue taking bids now is tried again in the next build, not tomorrow
            entry = facts[record["symbol"]]
            if _is_read(entry) or record["phase"] not in ("open", "upcoming"):
                entry["checked_on"] = today
    if left:
        problems.append(f"{left} IPO prospectus{'es are' if left != 1 else ' is'} still to be read")
    return facts


def chart_years(facts: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Columns for the page's charts: full years, then the newest part year."""
    financials = facts.get("financials")
    if not financials:
        return []
    full, part = split_periods(financials)
    cash = (facts.get("cash") or {}).get("years", {})
    columns = [
        {"year": item["year"], "months": 12, "revenue_cr": item["revenue_cr"], "profit_cr": item["profit_cr"], "cash_cr": cash.get(str(item["year"]))}
        for item in full
    ]
    if part:
        columns.append({
            "year": part["year"], "month": part["month"], "months": months_of(part),
            "revenue_cr": part["revenue_cr"], "profit_cr": part["profit_cr"], "cash_cr": None,
        })
    return columns


def add_ratings(records: List[Dict[str, Any]], facts: Dict[str, Any]) -> None:
    """Put the rating, the charts' figures and the true issue size on each IPO record."""
    for record in records:
        entry = facts.get(record["symbol"]) or {}
        known, price = entry.get("facts"), record["price_high"]
        if record["exchange"] == "BSE":
            offer = bse_offer((known or {}).get("shares") or {}, entry.get("shares"), price)
        else:
            offer = read_offer_text(entry["size_text"], price) if entry.get("size_text") else None
        if offer:  # the exchanges' own size leaves out the part sold to anchor investors
            record["size_cr"] = round(offer["fresh_cr"] + offer["sale_cr"], 2)
        record["rating"] = rate_ipo(record, known, offer)
        if record["kind"] == "InvIT":
            record["rating"]["reason"] = "This is an investment trust, not a company, so the rating does not fit it."
        elif not known and entry.get("checked_on") and not entry.get("url"):
            record["rating"]["reason"] = "The exchange has not linked its prospectus, so there is nothing to rate it on."
        record["years"] = chart_years(known or {})
        record["about"] = ((known or {}).get("business") or {}).get("text")
        record["prospectus"] = entry.get("url") or None


def rating_record(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """How listed IPOs have done against the issue price, by rating. Shows whether the rating means anything."""
    bands = []
    for name, low, high in (("7 or more", 7.0, 10.1), ("5 to 6.9", 5.0, 7.0), ("under 5", 0.0, 5.0)):
        moves = [
            record["vs_issue_pct"] for record in records
            if record["vs_issue_pct"] is not None and record["rating"]["score"] is not None and low <= record["rating"]["score"] < high
        ]
        if moves:
            bands.append({
                "band": name, "count": len(moves), "above_issue": sum(1 for move in moves if move > 0),
                "average_pct": round(sum(moves) / len(moves), 1),
            })
    return bands
