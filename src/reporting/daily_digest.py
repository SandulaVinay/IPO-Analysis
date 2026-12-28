"""Daily IPO digest: evidence-linked status summary without unsupported recommendations."""

import os
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Optional
from zoneinfo import ZoneInfo

from src.common.config import settings
from src.common.logging import logger
from src.notifications.email import EmailProvider
from src.notifications.telegram import TelegramProvider
from src.state.store import StateStore
from src.reporting.pdf import markdown_to_pdf
from src.reporting.email_html import digest_email_html

NSE_IPO_URL = "https://www.nseindia.com/market-data/all-upcoming-issues-ipo"
BSE_IPO_URL = "https://www.bseindia.com/markets/PublicIssues/Issuesummary.aspx"
IST = ZoneInfo("Asia/Kolkata")


def _as_date(value: Any) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _format_date(value: Any) -> str:
    parsed = _as_date(value)
    return parsed.strftime("%d %b %Y") if parsed else "Not verified"


def _format_ipo_date(ipo: Any, side: str) -> str:
    verified = _as_date(getattr(ipo, f"verified_{side}_date", None))
    announced = _as_date(getattr(ipo, f"announced_{side}_date", None))
    if verified:
        return f"{verified.strftime('%d %b %Y')} (official-source date)"
    if announced:
        return f"{announced.strftime('%d %b %Y')} (announced; not verified)"
    return "Not verified"


def _include_ipo(ipo: Any, today: date) -> bool:
    if getattr(ipo, "status", "") == "SOURCE_CONFLICT":
        return True
    close_date = _as_date(getattr(ipo, "verified_close_date", None)) or _as_date(
        getattr(ipo, "announced_close_date", None)
    )
    open_date = _as_date(getattr(ipo, "verified_open_date", None)) or _as_date(
        getattr(ipo, "announced_open_date", None)
    )
    return bool((close_date and close_date >= today) or (open_date and open_date >= today))


def _ipo_status(ipo: Any) -> str:
    if getattr(ipo, "status", "") == "SOURCE_CONFLICT":
        return "WAIT — conflicting official-source dates or pricing metadata; verify the conflicting field before relying on it."
    return (
        "UNABLE_TO_ASSESS — verified RHP/DRHP financial inputs are not yet connected. "
        "No APPLY/AVOID or buy/sell recommendation is issued."
    )



def _verified_rating(ipo: Any) -> Dict[str, Any]:
    """Use the latest ungated analysis run; otherwise fail closed and show no numeric score."""
    runs = list(getattr(ipo, "analysis_runs", None) or [])
    runs.sort(key=lambda item: getattr(item, "run_timestamp", None) or datetime.min, reverse=True)
    listing = long_term = None
    verified = False
    if runs:
        run = runs[0]
        try:
            listing = float(getattr(run, "listing_opportunity_score"))
            long_term = float(getattr(run, "long_term_opportunity_score"))
            completeness = float(getattr(run, "data_completeness_pct", 0) or 0)
            verified_sources = int(getattr(run, "verified_sources_count", 0) or 0)
            conflicts = int(getattr(run, "conflicts_count", 0) or 0)
            verified = (
                not bool(getattr(run, "is_safety_gated", True))
                and str(getattr(run, "verdict", "UNABLE_TO_ASSESS")) != "UNABLE_TO_ASSESS"
                and completeness >= 80
                and verified_sources > 0
                and conflicts == 0
            )
        except (TypeError, ValueError, AttributeError):
            verified = False
    else:
        # Supports explicitly verified precomputed ratings without requiring an ORM analysis run.
        listing = getattr(ipo, "listing_potential_score", None)
        long_term = getattr(ipo, "long_term_quality_score", None)
        verified = bool(getattr(ipo, "rating_verified", False))
    try:
        listing = float(listing)
        long_term = float(long_term)
    except (TypeError, ValueError):
        return {"available": False}
    if not verified or not (0 <= listing <= 10 and 0 <= long_term <= 10):
        return {"available": False}
    return {
        "available": True,
        "listing": listing,
        "long_term": long_term,
        "overall": round((0.4 * listing) + (0.6 * long_term), 1),
    }


def _company_source_links(ipo: Any) -> list[tuple[str, str]]:
    """Collect source URLs attached to this issuer; never imply a generic exchange page is issuer-specific."""
    links: list[tuple[str, str]] = []
    seen = set()

    def add(label: str, url: Any) -> None:
        value = str(url or "").strip()
        if value.startswith("https://") and value not in seen:
            seen.add(value)
            links.append((label, value))

    for item in (getattr(ipo, "document_links", None) or []):
        if isinstance(item, dict):
            add(str(item.get("document_title") or item.get("document_type") or "Issuer document"), item.get("source_url") or item.get("url"))
    add("Issuer source", getattr(ipo, "source_url", None))
    try:
        for document in (getattr(ipo, "documents", None) or []):
            try:
                for version in (getattr(document, "versions", None) or []):
                    add(str(getattr(document, "document_title", None) or getattr(document, "document_type", None) or "Issuer document"), getattr(version, "source_url", None))
            except Exception:
                pass
    except Exception:
        pass
    return links


def _latest_gmp(ipo: Any, now: datetime) -> str:
    """Display a captured GMP only when its timestamp is recent enough to be useful."""
    snapshots = list(getattr(ipo, "gmp_snapshots", None) or [])
    def captured_utc(item: Any) -> datetime:
        value = getattr(item, "captured_at", None)
        if not isinstance(value, datetime):
            return datetime.min.replace(tzinfo=timezone.utc)
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)

    snapshots.sort(key=captured_utc, reverse=True)
    if not snapshots:
        return "Not available from a captured snapshot"
    snapshot = snapshots[0]
    captured = getattr(snapshot, "captured_at", None)
    if not isinstance(captured, datetime):
        return "Not verified — snapshot timestamp missing"
    # Database DateTime columns use the repository's naive-UTC convention.
    captured = captured.replace(tzinfo=timezone.utc) if captured.tzinfo is None else captured.astimezone(timezone.utc)
    now_utc = now.replace(tzinfo=IST).astimezone(timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    captured_ist = captured.astimezone(IST)
    age_hours = (now_utc - captured).total_seconds() / 3600
    if age_hours < 0 or age_hours > 48:
        return f"Stale snapshot ({captured_ist.strftime('%d %b %Y, %I:%M %p IST')}); not used as current GMP"
    source = str(getattr(snapshot, "source", "") or "source not recorded")
    if source.upper() == "IPOWATCH":
        source = "IPOWATCH (unofficial; quote timestamp unavailable; https://ipowatch.cc/gmp)"
    return f"₹{float(snapshot.gmp_value):,.2f} ({source}; captured {captured_ist.strftime('%d %b %Y, %I:%M %p IST')})"




def _ipo_timing(ipo: Any, today: date) -> str:
    """Plain-language timing: open now, opens later, or closed and awaiting listing."""
    open_d = _as_date(getattr(ipo, "verified_open_date", None)) or _as_date(getattr(ipo, "announced_open_date", None))
    close_d = _as_date(getattr(ipo, "verified_close_date", None)) or _as_date(getattr(ipo, "announced_close_date", None))
    verified = bool(getattr(ipo, "verified_open_date", None) and getattr(ipo, "verified_close_date", None))
    suffix = "" if verified else " (dates announced, not verified)"
    if open_d and close_d:
        if today < open_d:
            text = f"Opens {open_d:%d %b %Y}, closes {close_d:%d %b %Y}"
        elif today <= close_d:
            text = f"Open now, closes {close_d:%d %b %Y}"
        else:
            text = f"Closed {close_d:%d %b %Y}; listing date pending"
    elif open_d:
        text = f"Opens {open_d:%d %b %Y}" if today < open_d else f"Opened {open_d:%d %b %Y}"
    else:
        text = "Dates not available"
    return text + suffix


def _price_band_text(ipo: Any) -> str:
    low = getattr(ipo, "min_price", None)
    high = getattr(ipo, "max_price", None)
    if low is None or high is None:
        return "price band not available"
    return f"₹{float(low):,.0f}–₹{float(high):,.0f}"


def _fresh_gmp_value(ipo: Any, now: datetime) -> Optional[float]:
    """Latest GMP number, only if captured within 48 hours (same rule as the GMP text)."""
    snapshots = [s for s in (getattr(ipo, "gmp_snapshots", None) or []) if isinstance(getattr(s, "captured_at", None), datetime)]
    if not snapshots:
        return None
    latest = max(snapshots, key=lambda s: s.captured_at.replace(tzinfo=None))
    captured = latest.captured_at.replace(tzinfo=timezone.utc) if latest.captured_at.tzinfo is None else latest.captured_at.astimezone(timezone.utc)
    now_utc = now.replace(tzinfo=IST).astimezone(timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    age_hours = (now_utc - captured).total_seconds() / 3600
    if age_hours < 0 or age_hours > 48:
        return None
    return float(latest.gmp_value)


GMP_WARNING_LINE = "  Warning: no GMP captured while open; listing-gain status cannot be estimated. Check the IPOWATCH source."


def _open_without_gmp(ipo: Any, now: datetime) -> bool:
    """True when the issue is open now and has no GMP within the 48-hour window."""
    return _ipo_timing(ipo, now.date()).startswith("Open now") and _fresh_gmp_value(ipo, now) is None


def _gmp_action_text(count: int) -> str:
    if count <= 0:
        return ""
    if count == 1:
        return "1 open IPO has no GMP captured."
    return f"{count} open IPOs have no GMP captured."


def _latest_subscription(ipo: Any, now: datetime) -> Optional[float]:
    """Latest NSE subscription multiple captured within 48 hours, or None.

    The NSE feed gives no bidding-day number, so this is the latest reported figure,
    which is intraday until bidding closes. Not a final Day 3 figure.
    """
    snapshots = [
        s for s in (getattr(ipo, "subscription_snapshots", None) or [])
        if isinstance(getattr(s, "captured_at", None), datetime) and s.overall_times is not None
    ]
    if not snapshots:
        return None
    latest = max(snapshots, key=lambda s: s.captured_at.replace(tzinfo=None))
    captured = latest.captured_at.replace(tzinfo=timezone.utc) if latest.captured_at.tzinfo is None else latest.captured_at.astimezone(timezone.utc)
    now_utc = now.replace(tzinfo=IST).astimezone(timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    age_hours = (now_utc - captured).total_seconds() / 3600
    if age_hours < 0 or age_hours > 48:
        return None
    return float(latest.overall_times)


def _status_line(ipo: Any, now: datetime) -> str:
    """Rules-only status (src/analysis/ipo_status.py). Always labelled indicative."""
    from src.analysis.ipo_status import ipo_status

    result = ipo_status(
        source_conflict=getattr(ipo, "status", "") == "SOURCE_CONFLICT",
        gmp_value=_fresh_gmp_value(ipo, now),
        issue_price=getattr(ipo, "max_price", None),
        overall_subscription=_latest_subscription(ipo, now),
    )
    gain = result["estimated_listing_gain_pct"]
    gain_text = f"estimated listing gain {gain:+.1f}% (unofficial GMP)" if gain is not None else "listing gain not available"
    return f"{result['status']} — {result['label']}. {gain_text}. {'; '.join(result['reasons'])}."


def _plain_company_summary(ipo: Any, now: datetime) -> str:
    name = str(getattr(ipo, "company_name", getattr(ipo, "symbol", "UNKNOWN")))
    symbol = str(getattr(ipo, "symbol", "UNKNOWN"))
    rating = _verified_rating(ipo)
    rating_text = (
        f"{rating['overall']:.1f}/10 (listing {rating['listing']:.1f}, long-term {rating['long_term']:.1f})"
        if rating["available"]
        else "not available until verified financials are connected"
    )
    issue_size = getattr(ipo, "issue_size_cr", None)
    size_text = f"₹{float(issue_size):,.2f} Cr" if issue_size is not None else "not available"
    source_links = _company_source_links(ipo)
    if source_links:
        source_text = "\n".join(f"  Source: {label} {url}" for label, url in source_links)
    else:
        source_text = "  Source: not captured yet; check the official NSE/BSE page before acting"
    subscription = _latest_subscription(ipo, now)
    exchange = "BSE" if symbol.endswith(".BSE") else "NSE"
    subscription_text = (
        f"{subscription:.2f}x ({exchange} bids, latest, not final)"
        if subscription is not None
        else f"not available from {exchange} feed"
    )
    return (
        f"{name} ({symbol})\n"
        f"  Timing: {_ipo_timing(ipo, now.date())}\n"
        f"  Price band: {_price_band_text(ipo)}; issue size: {size_text}\n"
        f"  Subscription: {subscription_text}\n"
        f"  GMP: {_latest_gmp(ipo, now)}\n"
        + (f"{GMP_WARNING_LINE}\n" if _open_without_gmp(ipo, now) else "")
        + f"  Rating: {rating_text}\n"
        f"  Status: {_status_line(ipo, now)}\n"
        f"{source_text}"
    )


RESULTS_LABEL = "CANDIDATE, not verified"
MISSING_SOURCE_TEXT = "source not captured"
# Only these figures are shown, and only when the filing record contains a numeric value.
# Every figure is a candidate: the monitor never reconciles it against the original statement.
_CANDIDATE_FIGURE_FIELDS = (
    "Revenue from operations",
    "Profit after tax (PAT)",
    "EPS",
    "Operating cash flow",
)
_PLACEHOLDER_PREFIXES = ("Not specified", "Not provided", "Not available")
_FIGURE_VALUE_PATTERN = re.compile(r"^₹-?[\d,]+(\.\d+)?( Cr)?$")


def _header_value(value: str) -> str:
    """Treat monitor placeholder text as a missing field, so the digest can say so."""
    if not value or value.lower() in {"n/a", "none", "-"} or value.startswith(_PLACEHOLDER_PREFIXES):
        return ""
    return value


def _collect_recent_financial_reports(results_dir: Optional[Path] = None, max_items: int = 5) -> list[Dict[str, Any]]:
    """Parse recent official financial result reports to include in the daily digest."""
    path = results_dir or Path("reports/results")
    if not path.is_dir():
        return []
    records = []
    seen_symbols = set()
    files = sorted(path.glob("*.md"), key=lambda f: f.stat().st_mtime, reverse=True)
    for md_file in files:
        try:
            content = md_file.read_text(encoding="utf-8")
            lines = content.splitlines()
            title = lines[0] if lines else ""
            match_title = re.search(r"Official financial-results filing:\s*(.+?)\s*\(([A-Z0-9]+)\)", title)
            if not match_title:
                continue
            company_name = match_title.group(1).strip()
            symbol = match_title.group(2).strip()
            if symbol in seen_symbols:
                continue

            def find_field(key: str) -> str:
                for line in lines:
                    if f"- **{key}:**" in line:
                        return line.split(f"- **{key}:**", 1)[1].strip()
                return ""

            period_ended = _header_value(find_field("Period ended"))
            broadcast_time = _header_value(find_field("Broadcast time"))
            statement_basis = _header_value(find_field("Statement basis"))
            audited_status = _header_value(find_field("Audited status"))
            filing_url = find_field("Filing attachment")
            filing_url = filing_url if filing_url.startswith("https://") else ""

            candidate_figures = []
            for field in _CANDIDATE_FIGURE_FIELDS:
                value = find_field(field)
                if _FIGURE_VALUE_PATTERN.match(value):
                    candidate_figures.append((field, value))

            seen_symbols.add(symbol)
            records.append({
                "company_name": company_name,
                "symbol": symbol,
                "period_ended": period_ended,
                "broadcast_time": broadcast_time,
                "statement_basis": statement_basis,
                "audited_status": audited_status,
                "filing_url": filing_url,
                "candidate_figures": candidate_figures,
                "file_mtime": md_file.stat().st_mtime,
            })
            if len(records) >= max_items:
                break
        except Exception:
            continue
    return records


def _build_report(
    ipos: Iterable[Any],
    *,
    now: datetime,
    discovery_run: Optional[Dict[str, Any]],
    recent_results: Optional[list[Dict[str, Any]]] = None,
) -> tuple[str, str]:
    today = now.date()
    discovery_status = discovery_run.get("status", "UNKNOWN") if discovery_run else "NOT_RUN"
    if recent_results is None:
        recent_results = _collect_recent_financial_reports()
    selected = [ipo for ipo in ipos if _include_ipo(ipo, today)]
    selected.sort(key=lambda item: (
        _as_date(getattr(item, "verified_open_date", None))
        or _as_date(getattr(item, "announced_open_date", None))
        or date.max,
        str(getattr(item, "company_name", "")),
    ))
    action_text = _gmp_action_text(sum(1 for ipo in selected if _open_without_gmp(ipo, now)))
    lines = [
        "# Daily Indian IPO status digest",
        "",
        f"- **Generated (IST):** {now.strftime('%d %b %Y, %I:%M %p')}",
        f"- **Latest discovery run status:** {discovery_status}",
        *([f"- **Action:** {action_text}"] if action_text else []),
        "- **Assessment policy:** no investment recommendation is generated from incomplete or unverified issuer financials.",
        "",
        "## Upcoming / unresolved IPO records",
        "",
    ]
    if discovery_status != "SUCCESS":
        lines.extend([
            "**Warning:** the latest discovery run did not complete successfully. Any listed records are cached state and may be stale; verify the official source pages before acting.",
            "",
        ])
    if not selected:
        if discovery_status == "SUCCESS":
            lines.extend([
                "No future-dated IPO records or date-conflict records were found in the validated registry.",
                "This is not proof that no IPOs are upcoming; independently verify official exchange announcements.",
                "",
            ])
        else:
            lines.extend([
                "IPO discovery is incomplete. No verified upcoming IPO list can be produced from the current registry.",
                "Do not interpret this empty section as confirmation that no IPOs are open or upcoming. The source adapter must recover before the next digest.",
                "",
            ])
    for ipo in selected[:20]:
        symbol = str(getattr(ipo, "symbol", "UNKNOWN"))
        name = str(getattr(ipo, "company_name", symbol))
        price_min = getattr(ipo, "min_price", None)
        price_max = getattr(ipo, "max_price", None)
        price_band = (
            f"₹{price_min:,.2f}–₹{price_max:,.2f}"
            if price_min is not None and price_max is not None
            else "Not available from current source adapter"
        )
        rating = _verified_rating(ipo)
        if rating["available"]:
            rating_lines = [
                f"- **Overall rating: {rating['overall']:.1f}/10** (40% listing potential + 60% long-term quality)",
                f"- Listing potential: {rating['listing']:.1f}/10",
                f"- Long-term quality: {rating['long_term']:.1f}/10",
                f"- Assessment: {'Consider further' if rating['overall'] >= 6.5 else 'High caution'}; this is a score, not a guarantee of listing gains.",
            ]
        else:
            rating_lines = [
                "- **Overall rating: Unavailable / 10** — insufficient verified inputs; no numeric rating or Apply/Avoid recommendation is issued."
            ]
        source_links = _company_source_links(ipo)
        source_lines = [f"- Company-specific source: [{label}]({url})" for label, url in source_links]
        if not source_lines:
            source_lines = ["- Company-specific prospectus/source link: Not captured yet; verify this issuer on the official exchange before acting."]
        lines.extend([
            f"### {name} ({symbol})",
            "",
            f"- Open date: {_format_ipo_date(ipo, 'open')}",
            f"- Close date: {_format_ipo_date(ipo, 'close')}",
            f"- Price band: {price_band}",
            f"- GMP (grey-market premium): {_latest_gmp(ipo, now)}",
            f"- Issue size: ₹{getattr(ipo, 'issue_size_cr', None):,.2f} Cr" if getattr(ipo, "issue_size_cr", None) is not None else "- Issue size: Not available",
            *rating_lines,
            f"- Status: {_ipo_status(ipo)}",
            *source_lines,
            "",
        ])
    if len(selected) > 20:
        lines.extend([f"_Showing 20 of {len(selected)} records._", ""])

    if recent_results:
        lines.extend([
            "## Latest corporate financial results",
            "",
            "Recent quarterly filings monitored from official exchange feeds. "
            f"Status of every item below: {RESULTS_LABEL}. Figures are not reconciled against the original statement.",
            "",
        ])
        for res in recent_results:
            c_name = res["company_name"]
            c_symbol = res["symbol"]
            filing_link = (
                f"[Official Filing Attachment]({res['filing_url']})" if res.get("filing_url") else MISSING_SOURCE_TEXT
            )
            figure_lines = [
                f"- {label}: {value} (candidate, not verified)"
                for label, value in res.get("candidate_figures") or []
            ] or ["- Candidate figures: none in the filing record"]
            lines.extend([
                f"### {c_name} ({c_symbol})",
                "",
                f"- Status: {RESULTS_LABEL}",
                f"- Period ended: {res.get('period_ended') or MISSING_SOURCE_TEXT}",
                f"- Audited status: {res.get('audited_status') or MISSING_SOURCE_TEXT}",
                f"- Statement basis: {res.get('statement_basis') or MISSING_SOURCE_TEXT}",
                f"- Broadcast time: {res.get('broadcast_time') or MISSING_SOURCE_TEXT}",
                f"- Source: {filing_link}",
                *figure_lines,
                "",
            ])

    lines.extend([
        "## Important limitation",
        "",
        "This discovery/status digest is not an investment recommendation or personalized financial advice. Prospectus candidate passages remain UNVERIFIED until financial periods, units, consolidated/standalone basis, and source evidence are reconciled. Do not apply based on this digest alone.",
        "",
    ])

    results_message_part = ""
    if recent_results:
        entries = []
        for res in recent_results:
            entry = (
                f"- {res['company_name']} ({res['symbol']}) [{RESULTS_LABEL}]\n"
                f"  Period ended: {res.get('period_ended') or MISSING_SOURCE_TEXT}\n"
                f"  Audited status: {res.get('audited_status') or MISSING_SOURCE_TEXT}; "
                f"statement basis: {res.get('statement_basis') or MISSING_SOURCE_TEXT}\n"
                f"  Broadcast time: {res.get('broadcast_time') or MISSING_SOURCE_TEXT}\n"
                f"  Source: {res.get('filing_url') or MISSING_SOURCE_TEXT}"
            )
            for label, value in res.get("candidate_figures") or []:
                entry += f"\n  {label}: {value} (candidate, not verified)"
            entries.append(entry)
        results_message_part = (
            f"\n\nLatest corporate financial results ({RESULTS_LABEL}):\n" + "\n".join(entries)
        )

    more = f"\n(+{len(selected) - 8} more in the full report)" if len(selected) > 8 else ""
    message = (
        f"Discovery status: {discovery_status}"
        + (" — data may be stale" if discovery_status != "SUCCESS" else "")
        + (f"\nAction: {action_text}" if action_text else "")
        + f"\nIPO records open or upcoming: {len(selected)}\n\n"
        + ("\n\n".join(_plain_company_summary(ipo, now) for ipo in selected[:8]) if selected else "No open or upcoming IPO records in the validated registry.")
        + more
        + results_message_part
    )
    return "\n".join(lines), message


def _digest_footer(pdf_attached: bool) -> str:
    if pdf_attached:
        return "Full report: the attached PDF. Not investment advice."
    run_id = os.getenv("GITHUB_RUN_ID")
    repository = os.getenv("GITHUB_REPOSITORY", "SandulaVinay/IPO-Analysis")
    if run_id:
        return (
            "PDF not available this run. Full report: GitHub Actions run "
            f"https://github.com/{repository}/actions/runs/{run_id} (download daily-ipo-digest). Not investment advice."
        )
    return "PDF not available this run. Not investment advice."


_DIGEST_SESSION_LABELS = {
    "PRE_OPEN": "Pre-market",
    "POST_CLOSE": "Post-market",
}


def _digest_session() -> Optional[str]:
    """Return the optional digest session (e.g. PRE_OPEN / POST_CLOSE) from DIGEST_SESSION.

    When set, each session gets its own once-per-day idempotency key so a morning and an
    evening digest can both be sent. Unset keeps the original single daily digest.
    """
    raw = os.getenv("DIGEST_SESSION", "").strip().upper()
    session = re.sub(r"[^A-Z0-9_]", "", raw)
    return session or None


async def generate_daily_ipo_digest(ipos: Iterable[Any], store: Optional[StateStore] = None) -> Dict[str, Any]:
    """Create a daily artifact and send it by SMTP email when configured."""
    store = store or StateStore()
    ipos = list(ipos)
    now = datetime.now(IST)
    session = _digest_session()
    session_suffix = f"_{session}" if session else ""
    session_label = _DIGEST_SESSION_LABELS.get(session or "", session.replace("_", " ").title() if session else "")
    event_key = f"IPO_DAILY_DIGEST_{now.strftime('%Y-%m-%d')}{session_suffix}"
    report_dir = Path("reports/daily")
    report_dir.mkdir(parents=True, exist_ok=True)
    discovery_run = store.latest_run("discover")
    report_text, message = _build_report(ipos, now=now, discovery_run=discovery_run)
    report_path = report_dir / f"ipo_digest_{now.strftime('%Y%m%d')}{session_suffix.lower()}.md"
    subject = f"Daily IPO status digest — {now.strftime('%d %b %Y')}"
    if session_label:
        subject = f"{session_label} IPO status digest — {now.strftime('%d %b %Y')}"
    report_path.write_text(report_text, encoding="utf-8")
    pdf_path = report_path.with_suffix(".pdf")
    pdf_attachments = []
    try:
        markdown_to_pdf(report_text, pdf_path, title="Daily Indian IPO Status Digest")
        if pdf_path.is_file():
            pdf_attachments = [str(pdf_path)]
    except Exception as exc:
        logger.warning("Daily digest PDF rendering failed (%s); sending the email body without an attachment.", type(exc).__name__)

    message = f"{message}\n\n{_digest_footer(bool(pdf_attachments))}"

    # A previous SMTP acceptance is not proof the recipient received the message.
    # Allow an explicitly requested manual resend for the current day's digest, while
    # preserving the normal once-per-day idempotency guard for scheduled runs.
    force_resend = os.getenv("FORCE_RESEND_DIGEST", "").strip().lower() in {"1", "true", "yes"}
    if store.has_processed_event(event_key) and not force_resend:
        logger.info(
            "Daily digest already accepted earlier today; skipping duplicate send. "
            "Set FORCE_RESEND_DIGEST=true only for a deliberate manual retry."
        )
        return {
            "status": "ALREADY_SENT",
            "event_key": event_key,
            "report_path": str(report_path),
            "notifications_accepted": 0,
            "resend_available": True,
        }
    if force_resend and store.has_processed_event(event_key):
        logger.warning("Manual digest resend override enabled for today's already-processed digest.")

    dispatched_channels = []
    accepted = False

    # 1. Telegram dispatch (real-time, free, supports PDF attachment)
    if settings.enable_telegram:
        tg_res = await TelegramProvider().send_notification(
            recipient=settings.telegram_chat_id,
            subject=subject,
            content=message,
            metadata={"attachments": pdf_attachments},
        )
        if tg_res.get("success") and (tg_res.get("accepted") or tg_res.get("delivered")):
            dispatched_channels.append("TELEGRAM")
            accepted = True

    # 2. Email dispatch (SMTP)
    if settings.enable_email:
        email = await EmailProvider().send_notification(
            recipient=settings.email_to,
            subject=subject,
            content=message,
            metadata={
                "attachments": pdf_attachments,
                "html_body": digest_email_html(report_text),
            },
        )
        if email.get("success") and (email.get("accepted") or email.get("delivered")):
            dispatched_channels.append("EMAIL")
            accepted = True

    channel = "+".join(dispatched_channels) if dispatched_channels else None

    if accepted:
        store.record_event(
            event_key,
            event_type="DAILY_IPO_DIGEST",
            symbol="ALL",
            event_date=now.strftime("%Y-%m-%d"),
            status="ACCEPTED",
            channel=channel,
        )
        status = "ACCEPTED"
    elif settings.enable_telegram or settings.enable_whatsapp or settings.enable_email:
        store.record_event(
            event_key,
            event_type="DAILY_IPO_DIGEST",
            symbol="ALL",
            event_date=now.strftime("%Y-%m-%d"),
            status="FAILED",
            channel=None,
        )
        status = "FAILED"
    else:
        status = "REPORT_ONLY"

    store.record_run(
        command="digest",
        status=status,
        detail=f"records={sum(1 for ipo in ipos if _include_ipo(ipo, now.date()))}; channel={channel or 'NONE'}",
    )
    return {
        "status": status,
        "event_key": event_key,
        "report_path": str(report_path),
        "notifications_accepted": int(accepted),
        "channel": channel,
        "pdf_available": bool(pdf_attachments),
    }
