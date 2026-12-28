"""BSE public issues: what is open, upcoming or recently closed, and how much has been bid for.

These are the JSON feeds BSE's own public-issue pages read (observed December 2026):
  GetPublicIssue_par_updated      flag=1 open and upcoming, flag=2 past issues
  GetMkt_ISSUE_BBS_IPO            one issue in detail, including its trading symbol
  Pubissues_BBS_CumultveCatdem_ng bids on NSE and BSE together; empty for SME issues
  Pubissues_GetBkbldgCatdem_PAR_ng bids on BSE only
Parsing is separate from fetching, so it can be tested without network access.
"""

import json
import re
import time
from datetime import date, datetime
from typing import Any, Dict, List, Optional

import requests

BSE_API = "https://api.bseindia.com/BseIndiaAPI/api"
BSE_ISSUE_PAGE = "https://www.bseindia.com/markets/publicIssues/DisplayIPO"
# NSE and BSE give the same symbol to different companies (FOCUS and ZEAL, for example).
# IPOs that exist only on BSE carry this suffix, so they never pick up an NSE company's data.
BSE_SUFFIX = ".BSE"


def bse_get(path: str, params: Dict[str, Any], attempts: int = 2) -> Any:
    from src.results.monitor import bse_api_headers  # imported late: the monitor imports this package

    for attempt in range(1, attempts + 1):
        try:
            with requests.Session() as session:
                session.headers.update(bse_api_headers())
                response = session.get(f"{BSE_API}/{path}/w", params=params, timeout=30)
                response.raise_for_status()
                payload = response.json()  # an unknown path answers 200 with an HTML page, which fails here
                return json.loads(payload) if isinstance(payload, str) else payload
        except (requests.Timeout, requests.ConnectionError):
            if attempt == attempts:
                raise
            time.sleep(attempt)
    raise RuntimeError("unreachable")


def _day(value: Any) -> Optional[date]:
    text = str(value or "").strip()
    for fmt, length in (("%Y-%m-%d", 10), ("%d %b %Y", 11)):
        try:
            return datetime.strptime(text[:length], fmt).date()
        except ValueError:
            continue
    return None


def _number(value: Any) -> Optional[float]:
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None


def parse_issue_list(payload: Any) -> List[Dict[str, Any]]:
    """IPOs only. The feed also carries rights issues, buybacks, takeovers and bonds.

    BSE files fixed-price offers under FPO. On its SME platform those are first-time offers.
    """
    issues = []
    for row in (payload.get("Table") if isinstance(payload, dict) else None) or []:
        sme = str(row.get("eXCHANGE_PLATFORM") or "").strip().upper() == "SME"
        flag = str(row.get("IR_flag") or "").strip().upper()
        if flag != "IPO" and not (flag == "FPO" and sme):
            continue
        name = re.sub(r"\s+", " ", str(row.get("Scrip_Name") or "")).strip()
        name = name.title() if name.isupper() else name
        opens, closes = _day(row.get("Start_Dt")), _day(row.get("End_Dt"))
        prices = [float(price) for price in re.findall(r"\d+(?:\.\d+)?", str(row.get("Price_Band") or "").replace(",", ""))]
        number = _number(row.get("IPO_NO"))
        if not name or not opens or not closes or not prices or not number:
            continue
        shares = _number(row.get("IssueSize"))
        url = str(row.get("navigate_url") or "")
        issues.append({
            "company_name": name,
            "issue_type": "SME" if sme else "MAINBOARD",
            "opens": opens,
            "closes": closes,
            "min_price": min(prices),
            "max_price": max(prices),
            "shares": shares,
            "issue_size_cr": round(shares * max(prices) / 10_000_000, 2) if shares else None,
            "ipo_no": int(number),
            "url": url if url.startswith("https://www.bseindia.com/") else (
                f"{BSE_ISSUE_PAGE}?id={row.get('Scrip_cd')}&type={flag}&idtype=1&status={row.get('Status') or 'H'}"
                f"&IPONo={int(number)}&startdt={opens:%d/%m/%Y}"
            ),
        })
    return issues


def parse_issue_symbol(payload: Any) -> Optional[str]:
    rows = payload.get("IPONO_0") if isinstance(payload, dict) else None
    symbol = str((rows or [{}])[0].get("Symbol") or "").strip().upper()
    return symbol if re.fullmatch(r"[A-Z0-9&-]{1,20}", symbol) else None


def parse_bids(payload: Any, shares: Optional[float] = None) -> Optional[float]:
    """How many times the whole issue has been bid for. `shares` fills in when BSE leaves the offer size blank."""
    rows = (payload.get("Table") or payload.get("table1")) if isinstance(payload, dict) else None
    total = next((row for row in rows or [] if str(row.get("col2") or "").strip().lower() == "total"), None)
    if not total:
        return None
    bid, offered = _number(total.get("col4")), _number(total.get("col3")) or shares
    if bid and offered:
        return round(bid / offered, 2)
    return None  # no bids yet, or one of the zero answers BSE sometimes gives; neither is a usable reading


def open_issues() -> List[Dict[str, Any]]:
    """Open and upcoming issues."""
    return parse_issue_list(bse_get("GetPublicIssue_par_updated", {"flag": 1}))


def past_issues(since: date) -> List[Dict[str, Any]]:
    issues: List[Dict[str, Any]] = []
    for flag in ("IPO", "FPO"):
        issues += parse_issue_list(bse_get("GetPublicIssue_par_updated", {"flag": 2, "status": "", "exchange": "", "ir_flag": flag}))
    return [issue for issue in issues if issue["closes"] >= since]


def issue_symbol(ipo_no: int) -> Optional[str]:
    return parse_issue_symbol(bse_get("GetMkt_ISSUE_BBS_IPO", {"IPO_NO": ipo_no}))


def issue_bids(issue: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Latest bids as {times, both}. `both` is True when NSE and BSE bids are counted together."""
    feeds = [("Pubissues_BBS_CumultveCatdem_ng", True)] if issue["issue_type"] != "SME" else []
    feeds.append(("Pubissues_GetBkbldgCatdem_PAR_ng", False))
    for path, both in feeds * 2:  # asked twice, because BSE now and then answers zero for an issue that has bids
        times = parse_bids(bse_get(path, {"IPO_NO": issue["ipo_no"]}), issue.get("shares"))
        if times is not None:
            return {"times": times, "both": both}
    return None
