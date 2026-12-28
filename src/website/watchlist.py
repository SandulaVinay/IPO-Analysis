"""Watchlist edits that arrive as GitHub issues titled 'watchlist: +INFY -TCS'.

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
) -> Tuple[List[Any], List[Dict[str, Any]]]:
    """Apply the owner's requests in issue order. Returns the new entries and one reply per issue.

    `lookup` returns the names used in filings, and a BSE code when the company files only with BSE.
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
            present = any(symbol_of(entry) == symbol for entry in entries)
            if action == "-":
                entries = [entry for entry in entries if symbol_of(entry) != symbol]
                lines.append(f"Removed {symbol}." if present else f"{symbol} was not on the watchlist.")
            elif present:
                lines.append(f"{symbol} is already on the watchlist.")
            elif symbol not in companies:
                lines.append(f"{symbol} was not added: it is not an NSE-listed symbol.")
            elif len(entries) >= MAX_COMPANIES:
                lines.append(f"{symbol} was not added: the watchlist is full ({MAX_COMPANIES} companies).")
            else:
                name = companies[symbol]["name"]
                found = lookup(symbol)
                entry = {
                    "symbol": symbol,
                    "company_name": name,
                    "company_name_aliases": name_variants(name, *found.get("names", [])),
                }
                if found.get("bse_code"):
                    entry.update(exchange="BSE", bse_scrip_code=found["bse_code"])
                entries.append(entry)
                lines.append(f"Added {name} ({symbol})" + (", which files its results with BSE." if found.get("bse_code") else "."))
        replies.append({
            "number": int(request["number"]),
            "comment": "\n".join(lines) or "No change: use a title like `watchlist: +INFY -TCS`.",
        })
    return entries, replies
