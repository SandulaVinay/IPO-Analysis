"""Short briefs for the watchlist: what happened, how big it is, and whether it is good or bad news.

Everything here is fixed rules over the company's own filing, or over a news headline. No AI is used.
A brief describes the news for the company. It is not advice to buy or sell, and it says "Unclear"
when the rules cannot tell.

Listed companies must describe an order, or an action by an authority, in a standard table. The
patterns below were written from 50 such filings read in December 2026.
"""

import io
import re
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional

from pypdf import PdfReader

RULES_VERSION = 1  # raise this when the rules change, so that stored briefs are written again
MAX_PDF_BYTES, MAX_PDF_PAGES = 15_000_000, 8
SMALL_ORDER, LARGE_ORDER = 0.10, 0.50  # share of the latest quarter's revenue


# ------------------------------------------------------------------ what kind of news it is
class Event(NamedTuple):
    label: str
    tone: str  # good, bad, neutral or unclear
    weight: int  # how much it matters to a shareholder, 0 to 10
    why: str


_RULES = [(Event(label, tone, weight, why), re.compile(pattern, re.IGNORECASE)) for label, tone, weight, why, pattern in (
    ("Debt default", "bad", 10, "The company has missed a payment to lenders.", r"\bdefault(s|ed)?\b|delay in (payment|servicing)"),
    ("Insolvency case", "bad", 10, "A court could take control away from the owners.", r"insolvency|\bnclt\b"),
    ("Auditor resigned", "bad", 10, "An auditor leaving early can point to a problem in the accounts.", r"auditor.{0,40}resign|resign.{0,40}auditor"),
    ("Fraud concern", "bad", 10, "Wait for the facts before trusting the numbers.", r"\bfraud|forensic audit"),
    ("Rating cut", "bad", 9, "Borrowing can cost more.", r"downgrad|moody.s cuts|outlook.{0,40}revised.{0,40}\bto\b.{0,4}negative"),
    ("Cyber incident", "bad", 8, "Watch for lost data, lost business or repair costs.", r"unauthori[sz]ed access|cyber ?(attack|incident|security (incident|breach))|data breach|ransomware"),
    ("Accident", "bad", 8, "Watch for lost output, compensation or a shutdown.", r"rescue operations|\bmishap\b|\baccident\b|\bfatal|mine tragedy"),
    ("Regulatory action", "bad", 8, "Watch for a penalty or limits on the business.", r"search and seizure|\braids?\b|enforcement directorate|show cause"),
    ("Legal or tax case", "bad", 7, "Watch the amount and what the court or authority decides next.",
     r"pendency of litigation|provisional(ly)? attach|tax demand|demand notice|notice of demand|adjudication order|\b(gst|tax) (order|authority|demand)|order.{0,30}\b(gst|income tax)\b"),
    ("Order win", "good", 8, "It adds to future sales.", r"bags? .{0,40}orders?|order win|letter of award|wins? .{0,30}(order|contract)|receipt of order|bagging"),
    ("New contract", "good", 7, "It adds to future sales, but the value is not stated here.", r"\bselected by\b|\bappoints?\b.{0,40} to (develop|build|run|manage|supply|operate)|\bto (reimagine|shape|moderni[sz]e|transform|digiti[sz]e)\b"),
    ("Long-term sale agreement", "good", 7, "It locks in a buyer for years.", r"(power purchase|energy storage service|supply|offtake) ?agreements?"),
    ("Trial production", "good", 6, "Sales start only after the trial run ends.", r"trial (production|runs?)\b"),
    ("Higher output", "good", 6, "It has more to sell.", r"full capacity|record (production|output)|(production|output) (rises|up|jumps|grows)"),
    ("New capacity running", "good", 7, "It can now produce and sell more.",
     r"(commenc|begin|began|start|commission)\w*.{0,50}(production|operations?\b|plants?\b|projects?\b|units?\b)|operationali[sz]"),
    ("Buyback", "good", 6, "The company is buying its own shares from holders.", r"buy ?back"),
    ("Dividend or bonus", "good", 5, "It is a payout to shareholders, not a change in the business.",
     r"\bbonus (issue|shares?)|(declare|announce|consider|interim|final|special|record date).{0,40}\bdividend\b"),
    ("Rating raised", "good", 6, "Borrowing can get cheaper.", r"outlook.{0,40}revised.{0,40}\bto\b.{0,4}positive|rating.{0,30}upgrad|upgrad.{0,30}rating"),
    ("Rating unchanged", "neutral", 2, "Nothing changes for lenders.", r"re-?affirm"),
    ("Sales falling", "bad", 7, "It is selling less, or losing ground to rivals.",
     r"sales.{0,30}(new lows?|\bfalls?\b|\bfell\b|drops?|declin|slump)|slips? to (second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|no)|los(es|ing) market share"),
    ("Sales rising", "good", 6, "It is selling more.", r"\b(net )?sales.{0,60}\bup \d|record sales|sales (rise|jump|grow|surge)"),
    ("Production stopped", "bad", 8, "It cannot sell what it does not make.", r"(halt|suspend|stop)(s|ed)? (production|operations)|plant shut ?down|workers.{0,20}strike|product recall"),
    ("Penalty", "bad", 6, "Check the amount against the company's profit.", r"penalt(y|ies)|\bfined\b|orders .{0,60}to pay|pay .{0,30}compensation"),
    ("Stake or acquisition", "neutral", 7, "Whether it helps depends on the price and what it adds.",
     r"\bacqui(re|res|red|ring|sition)\b|\bstake\b|\btakeover\b|amalgamat|\bmerge[rs]?\b|de-?merger|slump sale|direct subsidiary"),
    ("Partnership", "neutral", 6, "The value depends on the final terms and on follow-through.",
     r"partnership|selected as|joins? hands|joint venture|\bjv\b|\bmou\b|memorandum of understanding|term sheets?|signs? .{0,40}(agreement|pact|deal)|settlement agreement"),
    ("Fund raising", "neutral", 6, "New money helps growth, but new shares reduce each holder's part.",
     r"\bqip\b|rights issue|preferential (issue|allotment)|\brais(e|es|ing)\b.{0,30}(crore|funds|capital)|debentures"),
    ("Expansion plan", "neutral", 6, "It is a plan. Gains come only if it is built and sells.",
     r"\bplans?\b.{0,50}(complex|plant|factory|capacity|crore|gw\b|mw\b)|to set up|\bexpansion\b|new lines? of business|steps? up .{0,40}(bet|investment)|\b(targets?|eyes)\b.{0,30}\d"),
    ("Leadership change", "neutral", 5, "Watch who takes over and whether plans change.",
     r"\b(ceo|cfo|coo|managing director|whole.?time director|chief \w+ officer|chairman)\b.{0,90}(resign|step|retire|exit|quit|appoint)|"
     r"(resign|retire|appoint|step(s|ping)? down).{0,90}\b(ceo|cfo|coo|managing director|whole.?time director|chief \w+ officer|chairman)\b"),
    ("Guarantee given", "neutral", 4, "The company must pay if the other party cannot.", r"corporate guarantee|giving guarantees?"),
    ("Production update", "neutral", 4, "Compare it with the same month last year.", r"provisional production|production (and off-?take )?performance|production target"),
)]
UNCLEAR = Event("", "unclear", 1, "The filing does not say enough to tell. Open it to check.")

# Publicity and paperwork. These never become a brief and are left out of the card.
TRIVIAL = re.compile(
    r"foundation|donat|\bcsr\b|biennale|getaway|study finds|\bstudy:|\bpov\b|recogni[sz]ed as|strong performer|\bawards?\b(?! of)|webinar|"
    r"reply to clarification|sought clarification|company secretary|compliance officer|change in senior management|as other of the company|"
    r"data centre opportunity pipeline",
    re.IGNORECASE,
)


# Companies also file tax, court and regulator orders under the exchange's "receipt of order" heading.
# Tax wording about the price of an order ("Rs 90 crore excluding GST") is removed before this check.
PRICE_TAX = re.compile(
    r"\b(excluding|exclusive of|including|inclusive of|plus|net of|before|without)( of)?( all| the)?( applicable)? (gst|tax(es)?|duties)\b( (and|&) (gst|tax(es)?|duties)\b)?",
    re.IGNORECASE,
)
OFFICIAL_ORDER = re.compile(
    r"\b(gst|c?gst act|tax|customs|excise|commissioner(ate)?|assessment|adjudicat\w+|penalty|demand (order|notice)|"
    r"tribunal|court|nclt|nclat|sebi|appeal|appellate|arbitra\w+|show cause|under section|cancel\w*|terminat\w+)\b",
    re.IGNORECASE,
)
# Only for a company's own filings: in news, the order may be one it gave to somebody else.
FILED_ORDER = re.compile(
    r"\b(receipts?|rec(ei|ie)v\w+|secur\w+|bag(s|ged|ging)|w[io]ns?|winning|new)\b.{0,80}?\b(orders?|contracts?|letters? of (award|intent|acceptance))\b",
    re.IGNORECASE,
)
# Form names that mention an order or a default whatever the filing itself says. They are never evidence for a tag.
FORM_NAMES = re.compile(
    r"award of order ?/ ?receipt of order|(quarterly )?disclosures? by listed entities of defaults?\b[^.]*",
    re.IGNORECASE,
)


def is_official_order(text: str) -> bool:
    return bool(OFFICIAL_ORDER.search(PRICE_TAX.sub("", text)))


def classify(text: str, is_subject: Callable[[str], bool] = lambda before: True) -> Event:
    """The first matching kind of news. For good and bad news, `is_subject` checks the words up to the match,
    so that 'LCC bags order from Reliance' is not reported as an order win for Reliance."""
    text = PRICE_TAX.sub("", text)  # "Rs 90 crore excluding GST" is a price, not a tax case
    for event, pattern in _RULES:
        match = pattern.search(text)
        if not match or (event.tone != "neutral" and not is_subject(text[: match.end()])):
            continue
        if event.label == "Order win" and is_official_order(text):
            continue
        return event
    return UNCLEAR


# ------------------------------------------------------------------ amounts
_NUMBER = r"(\d[\d,]*(?:\.\d+)?)"
_RUPEES = re.compile(rf"(?:₹|\brs\.?|\binr)\s*{_NUMBER}\s*(?:/-)?\s*(lakh crores?|crores?|crs?\b|lakhs?|lacs?|millions?|mn\b|billions?|bn\b)?", re.IGNORECASE)
_SCALE = {"lakh crore": 100_000, "crore": 1, "cr": 1, "lakh": 0.01, "lac": 0.01, "million": 0.1, "mn": 0.1, "billion": 100, "bn": 100, "": 1e-7}


def rupee_amounts(text: str) -> List[float]:
    """Every rupee amount in the text, in crore."""
    found = []
    for number, unit in _RUPEES.findall(text):
        unit = re.sub(r"s$", "", unit.lower().strip())
        found.append(float(number.replace(",", "")) * _SCALE.get(unit, 1e-7))
    return found


def crore_text(value: float) -> str:
    if value >= 1:
        return f"₹{value:,.0f} crore" if value >= 100 else f"₹{value + 1e-9:.1f} crore".replace(".0 ", " ")
    return f"₹{value * 100:.0f} lakh" if value >= 0.01 else "under ₹1 lakh"


def order_value(text: str, whole: str) -> Dict[str, Any]:
    """The value as written, in crore when it can be read. `limit` marks a value that is only an upper or lower end."""
    amounts = rupee_amounts(text)
    if amounts:
        cost = bool(re.search(r"project cost|capital expenditure|\bcapex\b", text, re.IGNORECASE))
        yearly = bool(re.search(r"\bannual|per (annum|year)|/ ?year|\bp\.a\b", text, re.IGNORECASE))
        shown = ("project cost " if cost else "") + crore_text(max(amounts)) + (" a year" if yearly else "")
        return {"text": shown, "crore": None if cost else max(amounts), "cost": cost, "yearly": yearly}
    foreign = re.search(r"\b(?:usd|us\$|\$|eur|€|gbp|£|aed)\s?[\d.,]+\s*(?:million|mn|billion|bn)?", text, re.IGNORECASE)
    if foreign:
        return {"text": foreign.group(0).strip(" ."), "crore": None}
    # Some companies give only a size class, and explain the classes in a footnote.
    tier = re.search(r"\btier\s*-?\s*(\d)\b", text, re.IGNORECASE)
    if tier:
        bands = re.findall(
            r"(up to|above|more than)?\s*(?:₹|rs\.?|inr)\s*([\d.]+)\s*cr\w*(?:\s*to\s*(?:₹|rs\.?|inr)\s*([\d.]+)\s*cr\w*)?",
            whole[whole.lower().rfind("classification"):], re.IGNORECASE)
        classes = {int(number) for number in re.findall(r"tier\s*-\s*(\d)", whole, re.IGNORECASE)}
        if classes and len(bands) == max(classes) and int(tier.group(1)) <= len(bands):
            word, low, high = bands[int(tier.group(1)) - 1]
            if high:
                return {"text": f"₹{low} to ₹{high} crore", "crore": float(high), "limit": "at most"}
            upper = word.lower() == "up to"
            return {"text": f"{'up to' if upper else 'above'} ₹{low} crore", "crore": float(low), "limit": "at most" if upper else "at least"}
    return {"text": None, "crore": None}


# ------------------------------------------------------------------ the two standard tables
_ORDER = r"(?:work )?(?:order|contract)\s*(?:\(\s*s\s*\))?\s*(?:[\]/|]\s*)*(?:(?:order|contract)\s*(?:\(\s*s\s*\))?)?"
_ORDER_HEADINGS = {
    "customer": rf"name of (?:the )?(?:entity|entities|customer|client)(?:\s*\(s\))?,?\s*(?:awarding|awarded|placing|issuing)?\s*(?:the )?{_ORDER}",
    "terms": rf"(?:significant|main|brief)\s+terms\s+(?:and|&)\s+conditions\s*(?:of\s+)?(?:the\s+)?{_ORDER}\s*(?:awarded)?,?\s*(?:in brief)?",
    "ordinary": rf"whether\s+(?:the\s+)?{_ORDER}\s*is\s+(?:in\s+)?(?:the\s+)?ordinary course of business",
    "awarded_by": rf"whether\s+(?:the\s+)?{_ORDER}\s*(?:have|has|is|are|were)?\s*(?:been\s+)?awarded\s+(?:by|to)\s+(?:an?\s+)?domestic\s*(?:/|or)?\s*in\w+\s+entity",
    "nature": rf"nature\s+of\s+(?:the\s+)?{_ORDER}",
    "domestic": r"whether\s+domestic\s+or\s+international",
    "period": rf"time\s+period\s*,?\s*(?:if\s+any,?\s*)?(?:,?\s*associated\s+with\s+(?:the\s+)?|by\s+which\s+(?:the\s+)?){_ORDER}\s*(?:is\s+to\s+(?:be\s+)?executed)?",
    "value": rf"b?road\s+(?:commercial\s+)?consideration\s+or\s+size\s+of\s+(?:the\s+)?{_ORDER}\s*(?:\(in\s+\w+\))?",
    "end": r"whether\s+(?:the\s+)?promoter",
}
_ACTION_HEADINGS = {
    "authority": r"name\s+of\s+(?:the\s+)?authority",
    "action": r"nature\s+and\s+details\s+of\s+(?:the\s+)?action\s*\(?s?\)?\s*taken,?\s*(?:initiated)?,?\s*(?:or|/)?\s*order\s*\(?s?\)?\s*passed",
    "received": r"date\s*(?:&|and)?\s*(?:time)?\s*of\s+receipt\s+of\s+(?:the\s+)?(?:direction|order|communication)[^.]{0,140}?(?:authority|communication|orders)",
    "violation": r"details\s+of\s+(?:the\s+)?violation\s*\(?s?\)?\s*/?\s*contravention\s*\(?s?\)?\s*committed\s+or\s+alleged\s+to\s+be\s+committed",
    "impact": r"impact\s+on\s+(?:the\s+)?financials?,?\s*operations?(?:al)?\s+or\s+other\s+activities[^.]{0,120}?(?:extent\s+possible|if\s+possible)",
}


def _table(text: str, headings: Dict[str, str]) -> Dict[str, str]:
    """Each heading's answer: the words between it and the next heading."""
    marks = []
    for name, pattern in headings.items():
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            marks.append((match.start(), match.end(), name))
    marks.sort()
    answers = {}
    for index, (_, end, name) in enumerate(marks):
        stop = marks[index + 1][0] if index + 1 < len(marks) else min(len(text), end + 400)
        answer = text[end:stop].strip(" ;:?-–,*")
        answer = re.sub(r"\s*(?:\(?\b(?:[a-z]|\d{1,2}|[IVX]{1,5})\b\s*[.)]?)$", "", answer).strip(" ;:?-–,*")  # next row's number
        answers[name] = re.sub(r"^(?:[.)\]]|\(s\))\s*", "", answer)
    return answers


def _years(text: str) -> float:
    """The longest time the text gives, in years. 0 when it gives none."""
    spans = re.findall(r"(\d+)\s*(?:\([^)]{1,15}\)\s*)?(month|year)", text, re.IGNORECASE)
    return max((int(number) / (12 if unit.lower() == "month" else 1) for number, unit in spans), default=0)


def shorten(text: str, limit: int = 170) -> str:
    """Whole sentences when they fit, otherwise whole words."""
    text = re.sub(r"\s+", " ", text).strip(" ;,-–")
    sentence = re.match(r"^.{25,}?[a-z0-9)]{2}(?<!\bRef)(?<!\bNo)(?<!\bRs)(?<!\bLtd)\.(?=\s+[A-Z]|$)", text)
    if sentence and len(sentence.group(0)) <= limit:
        text = sentence.group(0)
    if len(text) > limit:
        text = re.sub(r"[\s,;:(]+\S*$", "", text[: limit + 1]) + "…"
    return text[:1].upper() + text[1:].rstrip(".")


def _work(table: Dict[str, str]) -> Optional[str]:
    """What the order is for. Companies put it under "terms" or "nature", and a formality under the other."""
    formal = re.compile(r"^(as per|to submit|one.?time|lo[ai]\b|letter of (award|intent)$|the value|domestic|supply$|na$|nil$)", re.IGNORECASE)
    usable = [answer for key in ("nature", "terms") if len(answer := table.get(key, "")) >= 15 and not formal.search(answer)]
    return shorten(min(usable, key=len)) if usable else None


def order_brief(text: str, revenue_cr: Optional[float]) -> Optional[Dict[str, Any]]:
    table = _table(text, _ORDER_HEADINGS)
    if "customer" not in table or not ({"value", "period", "nature", "terms"} & table.keys()):
        return None
    value, work = order_value(table.get("value", ""), text), _work(table)
    period = shorten(table.get("period", ""), 110)
    facts = [["From", shorten(table["customer"], 110)]]
    if value["text"]:
        facts.append(["Value", value["text"]])
    if period and not re.match(r"^(as per|na$|n\.?a|not applicable)", period, re.IGNORECASE):
        facts.append(["Time", period])
    verdict, why = "Good news", "It adds to future sales. The filing does not give a value in rupees."
    if value.get("cost"):
        why = "It adds to future sales. The amount is what the project costs to build, not what it will earn."
    elif value["crore"] and revenue_cr and revenue_cr > 0:
        share, limit = value["crore"] / revenue_cr, value.get("limit")
        # An order paid over many years must not look large beside one quarter.
        years = 1 if value.get("yearly") else max(1, _years(f"{table.get('value', '')} {table.get('period', '')}"))
        if share / years < SMALL_ORDER and limit != "at least":
            verdict = "Good news, but small"
        elif share / years >= LARGE_ORDER and limit != "at most":
            verdict = "Good news, and a large order"
        size = "under 1%" if share < 0.01 else f"{share * 100:.0f}%" if share < 2 else f"{share:.1f} times"
        why = f"{'A year of it' if value.get('yearly') else 'It'} is worth {limit + ' ' if limit else '' if share < 0.01 else 'about '}{size} {'of ' if share < 2 else ''}the latest quarter's revenue ({crore_text(revenue_cr)})"
        why += f", spread over {years:g} years." if years >= 2 else "."
    elif value["crore"]:
        why = "It adds to future sales."
    body = " ".join(table.values())
    if re.search(r"\bpilot\b|trial (order|basis|period)|proof of concept", body, re.IGNORECASE):
        why += " It is a trial, so watch whether it is extended."
    elif re.search(r"will sign|thereafter signing|subject to (the )?(signing|execution)|definitive agreement", body, re.IGNORECASE):
        why += " The final agreement is still to be signed."
    return {"label": "Order win", "tone": "good", "verdict": verdict, "what": work, "facts": facts, "why": why}


def action_brief(text: str) -> Optional[Dict[str, Any]]:
    """An order or notice from a tax office, court or regulator."""
    table = _table(text, _ACTION_HEADINGS)
    if "authority" not in table or not ({"action", "violation"} & table.keys()):
        return None
    body = " ".join(table.get(key, "") for key in ("action", "violation", "impact"))
    parts = [rupee_amounts(found.group(0)) for name in ("tax", "interest", "penalty")
             if (found := re.search(rf"\b{name}\s*:\s*(?:₹|rs\.?|inr)\s*[\d,.]+\s*(?:/-)?\s*(?:crores?|lakhs?)?", body, re.IGNORECASE))]
    amounts = rupee_amounts(body)
    amount = sum(part[0] for part in parts if part) if len(parts) >= 2 else max(amounts, default=None)
    facts = [["From", shorten(table["authority"], 110)]] if table["authority"] else []
    if amount:
        facts.append(["Amount", crore_text(amount)])
    if re.search(r"\b(demand|proceedings?|penalty)\b.{0,40}\b(dropped|set aside|quashed|withdrawn|deleted)\b|\bnil demand\b", body, re.IGNORECASE):
        return {"label": "Case dropped", "tone": "good", "verdict": "Good news", "what": shorten(table.get("action", "")), "facts": facts,
                "why": "The claim against the company has been dropped."}
    minor = re.search(r"\bno (?:\w+ ){0,2}impact\b|not (?:have|expected to have) any (?:\w+ )?impact", text, re.IGNORECASE)
    return {
        "label": "Legal or tax case", "tone": "bad",
        "verdict": "Bad news, but the company expects little effect" if minor else "Bad news",
        "what": shorten(table.get("action") or table.get("violation", "")), "facts": facts,
        "why": "Watch the amount and whether an appeal succeeds.",
    }


# ------------------------------------------------------------------ every other filing
_LAW = r"(?:sebi|securities and exchange board of india|listing|lodr)"
_OPENING = re.compile(
    r"\b(?:inform(?:ed)?|intimate|notify)\s*(?:you|the exchanges?|your good ?self|all)?\s*that,?\s+|\bthis is to inform (?:you )?that,?\s+", re.IGNORECASE)


_ASIDE = re.compile(
    r"\s*\((?:hereinafter|the|referred)?[^()]{0,30}[\"“”'‘’][^()]{1,40}\)|"
    r",?\s*(?:acting )?through its (?:\w+[ -]){0,4}subsidiar(?:y|ies)\b.{0,220}?,?(?=\s(?:has|have|had)\b)",
    re.IGNORECASE,
)


def main_sentence(text: str, company: str = "") -> Optional[str]:
    """The sentence after "we wish to inform you that", or else the first one saying what the company has done."""
    starts = list(_OPENING.finditer(text))
    if company:
        words = r"\s+".join(re.escape(word) for word in company.split()[:2])
        starts += re.finditer(rf"(?={words}\b[^.]{{0,200}}?\b(?:has|have|had|will|shall)\s+(?:\w+ly\s+)?\w+)", text, re.IGNORECASE)
    for match in starts:
        rest = text[match.end():match.end() + 700]
        sentence = re.match(r"^.{30,}?(?<!\bNo)(?<!\bLtd)(?<!\bRs)(?<!\bMr)(?<!\bMs)(?<!\bPvt)(?<!\bCo)\.(?=\s+[A-Z(“\"]|\s*$)", rest)
        found = _ASIDE.sub("", sentence.group(0) if sentence else rest).strip()
        if len(found) >= 30 and not re.match(rf"^(?:pursuant|in terms|the (?:copy|above)|the meeting)\b|.{{0,40}}{_LAW} regulations", found, re.IGNORECASE):
            return found
    return None


def subject_line(text: str) -> Optional[str]:
    match = re.search(r"\b(?:sub|subject)\b\s*\.?\s*[:\-–]+\s*(.{10,400}?)(?=\s(?:dear|ref\b|respected|scrip code|महोदय|in terms of|pursuant to|this is to|please find|we are|we wish)\b)", text, re.IGNORECASE)
    if not match:
        return None
    subject = re.sub(rf"^.*\bregulations?\b\s*,?\s*(?:2015)?\)?\s*[-–:]*\s*", "", match.group(1)) if re.search(_LAW, match.group(1), re.IGNORECASE) else match.group(1)
    return subject.strip(" .-–:") if len(subject) >= 10 else None


def filing_brief(title: str, detail: str, text: str, revenue_cr: Optional[float] = None, company: str = "") -> Dict[str, Any]:
    """Brief for one filing. `text` is the filing itself, or empty when it could not be read."""
    text = re.sub(r"\s+", " ", text)
    brief = order_brief(text, revenue_cr) or action_brief(text)
    if brief:
        brief["what"] = brief["what"] or shorten(detail or title)
    else:
        subject, sentence = subject_line(text) or "", main_sentence(text, company) or ""
        # The heading and subject say what kind of filing it is. The sentence is used only when they do not.
        parts = (FORM_NAMES.sub("", f"{title}. {detail}"), subject, sentence)
        event = next((found for part in parts if (found := classify(part)).label), UNCLEAR)
        if not event.label and any(FILED_ORDER.search(part) and not is_official_order(part) for part in (detail, subject)):
            event = next(event for event, _ in _RULES if event.label == "Order win")
        what = detail if len(detail) >= 45 else sentence or subject or detail or title
        facts = []
        if re.search(r"credit rating", title, re.IGNORECASE):
            rating = classify(text[:2500])
            event = rating if rating.label.startswith("Rating") else event
            change = re.search(r"[^.:]{0,40}\boutlook\b[^.]{0,30}\brevised\b[^.]{0,60}", text, re.IGNORECASE)
            agency = re.match(r"^(.{5,80}?)(?:,? vide\b| has\b)", sentence)
            if change and agency:
                what, facts = change.group(0), [["From", agency.group(1)]]
        opening = _OPENING.search(what[:80])
        what = what[opening.end():] if opening else what
        what = re.sub(r"^(please find (?:attached|enclosed)\b.{0,60}?\btitled\W+|press release\s*[-:–]\s*)", "", what, flags=re.IGNORECASE)
        words = {"good": "Good news", "bad": "Bad news", "neutral": "Neither good nor bad yet", "unclear": "Unclear"}
        brief = {"label": event.label, "tone": event.tone, "verdict": words[event.tone], "what": shorten(what, 220), "facts": facts, "why": event.why}
    known = next((event for event, _ in _RULES if event.label == brief["label"]), None)
    brief["weight"] = known.weight if known else (6 if brief["label"] else UNCLEAR.weight)
    brief["from_heading"] = not text  # the filing was scanned or could not be read
    brief["rules"] = RULES_VERSION
    return brief


def read_pdf(content: bytes) -> str:
    """The filing's words. A scanned filing has none, which gives an empty string."""
    if not content.lstrip()[:4] == b"%PDF" or len(content) > MAX_PDF_BYTES:
        raise ValueError("not a readable PDF")
    return "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(content)).pages[:MAX_PDF_PAGES])


# ------------------------------------------------------------------ news
NEWS_LIMIT, NEWS_MIN_WEIGHT = 3, 5

# Share-price talk, stock tips, lists and explainers. None of it is news about the business.
CHATTER = re.compile(
    r"\?|\b(shares?|stocks?|scrip) (price|jumps?|gains?|falls?|fell|rises?|slips?|tumbles?|surges?|soars?|drops?|rall(y|ies)|are|is|see|hit|up|down|to (buy|trade|sell))\b|"
    r"\b(slips?|jumps?|falls?|gains?|tanks?|soars?) as\b|52.?week|\b(buy|sell),? |\bstock (picks?|market)\b|brokerage|analysts?\b|target price|price targets?|bullish|bearish|"
    r"nifty|sensex|f&o|vwap|moving average|technical|multibagger|top (gainers|losers)|mutual fund|d-?street|preview|market.?cap|"
    r"dividend (alert|stocks?|kings?|darlings?)|upcoming dividend|record dates|\bcheck\b|who is\b|\bmeet\b|\bhow\b|\bwhy\b|here.s|explained|experts?\b|ask profit|takeaways|"
    r"price (today|live)|holiday",
    re.IGNORECASE,
)
PEER_LIST = re.compile(r"(?:[A-Z][\w&.'’-]*(?: [A-Z][\w&.'’-]*){0,3}, ){2,}[A-Z]")
_PLAIN_WORDS = set("about after amid between company companies crore from have india indian into limited lakh more over says than that their this till will with year years".split())


def clean_headline(title: str) -> Optional[str]:
    """The news part of a headline, or None when it is price talk, a tip or a list."""
    for separator in (" | ", ": ", " - ", " – ", " — "):
        head, found, tail = title.partition(separator)
        if found and len(head) >= 30 and CHATTER.search(tail) and not CHATTER.search(head):
            title = head
    return None if CHATTER.search(title) or PEER_LIST.search(title) else title


def _story_words(text: str, company: str) -> set:
    own = set(re.findall(r"[a-z0-9]+", company.lower()))
    words = {word.replace(",", "") for word in re.findall(r"[a-z0-9][a-z0-9,]*[a-z0-9]", text.lower())}
    return {word for word in words if (len(word) > 3 or word.isdigit() and len(word) > 2) and word not in _PLAIN_WORDS and word not in own}


def pick_news(
    items: Iterable[Dict[str, Any]],
    *,
    company: str,
    is_subject: Callable[[str], bool],
    filings: Iterable[Dict[str, Any]] = (),
    limit: int = NEWS_LIMIT,
) -> List[Dict[str, Any]]:
    """The few headlines that report something the company did or that happened to it, newest first.
    A story the company has already filed with the exchange is left out, because its brief covers it."""
    told = [(filing["brief"]["label"], _story_words(filing["brief"]["what"], company)) for filing in filings if filing.get("brief")]
    chosen = []
    for item in items:
        title = clean_headline(item["title"])
        event = classify(title, is_subject) if title else UNCLEAR
        if event.weight < NEWS_MIN_WEIGHT or TRIVIAL.search(title):
            continue
        if event.label == "Penalty" and max(rupee_amounts(title), default=0) < 1:
            continue  # a consumer forum's small award
        if event.label == "Leadership change" and re.search(r"\b(former|ex)\b", title, re.IGNORECASE):
            continue
        words = _story_words(title, company)
        repeat = any(len(words & other) >= (2 if label == event.label else 3) for label, other in told)
        told.append((event.label, words))
        if not repeat:
            chosen.append((event.weight, {**item, "title": title, "flag": {"tone": event.tone, "label": event.label}}))
    chosen.sort(key=lambda pair: (pair[0], pair[1]["at"]), reverse=True)
    return sorted((item for _, item in chosen[:limit]), key=lambda item: item["at"], reverse=True)
