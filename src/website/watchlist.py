"""Watchlist edits that arrive as GitHub issues titled 'watchlist: +INFY -TCS'.

A company that is only on BSE is named by its six-digit code, because some BSE symbols are also
used by a different company on NSE.

GitHub Pages cannot store anything, and a token must never sit in a public page. So the website
opens a pre-filled issue, and only issues written by the repository owner are applied.
"""

import re
from typing import Any, Callable, Dict, List, Optional, Tuple

TITLE_PREFIX = "watchlist:"
MAX_COMPANIES = 40
_TOKEN = re.compile(r"^([+-])([A-Z0-9&._-]{1,30})$")


def parse_title(title: str) -> List[Tuple[str, str]]:
    """'watchlist: +INFY -TCS' -> [('+', 'INFY'), ('-', 'TCS')]. Unknown words are ignored."""
    text = str(title or "").strip()
    if not text.lower().startswith(TITLE_PREFIX):
        return []
    tokens = (_TOKEN.match(word.upper()) for word in text[len(TITLE_PREFIX):].replace(",", " ").split())
    return [(match.group(1), match.group(2)) for match in tokens if match]


def name_variants(*names: Optional[str]) -> List[str]:
    """The results monitor matches issuer names exactly, so keep both the Ltd and Limited spellings."""
    variants: List[str] = []
    for name in names:
        clean = re.sub(r"\s+", " ", str(name or "")).strip()
        if not clean:
            continue
        for option in (clean, re.sub(r"\bLimited\.?$", "Ltd", clean, flags=re.IGNORECASE),
                       re.sub(r"\bLtd\.?$", "Limited", clean, flags=re.IGNORECASE)):
            if option.lower() not in {item.lower() for item in variants}:
                variants.append(option)
    return variants


def apply_requests(
    entries: List[Any],
    requests: List[Dict[str, Any]],
    *,
    owner: str,
    companies: Dict[str, Dict[str, str]],
    lookup: Callable[[str], Dict[str, Any]] = lambda symbol: {},
    bse_company: Callable[[str], Optional[Dict[str, Any]]] = lambda code: None,
) -> Tuple[List[Any], List[Dict[str, Any]]]:
    """Apply the owner's requests in issue order. Returns the new entries and one reply per issue.

    `lookup` returns the names used in filings, and a BSE code when the company files only with BSE.
    `bse_company` finds a company by BSE code, with its NSE symbol when it has one.
    """
    def symbol_of(entry: Any) -> str:
        return str(entry.get("symbol") if isinstance(entry, dict) else entry).strip().upper()

    entries, replies = list(entries), []
    for request in sorted(requests, key=lambda item: int(item["number"])):
        author = str((request.get("author") or {}).get("login") or "")
        title = str(request.get("title") or "")
        if author.lower() != owner.lower() or not title.lower().startswith(TITLE_PREFIX):
            continue
        lines = []
        for action, symbol in parse_title(title):
            company = None
            if re.fullmatch(r"\d{6}", symbol):
                code = symbol
                held = next((entry for entry in entries if isinstance(entry, dict) and str(entry.get("bse_scrip_code")) == code), None)
                company = bse_company(code) if action == "+" and not held else None
                if not held and not company:
                    lines.append(f"{code} was not on the watchlist." if action == "-"
                                 else f"{code} was not added: it is not an active BSE code.")
                    continue
                symbol = symbol_of(held) if held else company.get("nse_symbol") or company["symbol"]
                company = None if held or company.get("nse_symbol") else company
            present = any(symbol_of(entry) == symbol for entry in entries)
            if action == "-":
                entries = [entry for entry in entries if symbol_of(entry) != symbol]
                lines.append(f"Removed {symbol}." if present else f"{symbol} was not on the watchlist.")
            elif present and company:
                lines.append(f"{company['name']} was not added: another company with the symbol {symbol} is on the watchlist.")
            elif present:
                lines.append(f"{symbol} is already on the watchlist.")
            elif symbol not in companies and not company:
                lines.append(f"{symbol} was not added: it is not an NSE symbol. For a company only on BSE, use its six-digit code.")
            elif len(entries) >= MAX_COMPANIES:
                lines.append(f"{symbol} was not added: the watchlist is full ({MAX_COMPANIES} companies).")
            else:
                name = company["name"] if company else companies[symbol]["name"]
                found = {"bse_code": company["code"]} if company else lookup(symbol)
                entry = {
                    "symbol": symbol,
                    "company_name": name,
                    "company_name_aliases": name_variants(name, *found.get("names", [])),
                }
                if found.get("bse_code"):
                    entry.update(exchange="BSE", bse_scrip_code=found["bse_code"])
                entries.append(entry)
                lines.append(f"Added {name} ({symbol})" + (", watched on BSE." if company else ", which files its results with BSE." if found.get("bse_code") else "."))
        replies.append({
            "number": int(request["number"]),
            "comment": "\n".join(lines) or "No change: use a title like `watchlist: +INFY -TCS`.",
        })
    return entries, replies
