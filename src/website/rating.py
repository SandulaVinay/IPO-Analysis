"""Score an IPO out of 10 from facts in its prospectus, with the reason for every point.

Seven factors, each out of 10, with a fixed weight. The rule is the same for every company and uses no opinion
of ours. A factor without data gets no score and its weight is left out: nothing is guessed. The result is
indicative. It is not advice and it has not been checked by a registered adviser.

A good score alone never gives "apply". Of 52 IPOs rated after the event on 1 January 2027, the score had no link
to the share price after listing. So "apply" also needs the sign of a listing gain that the Telegram digest uses.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

from src.analysis.ipo_status import APPLY_MIN_GAIN_PCT, APPLY_MIN_SUBSCRIPTION_TIMES

RATING_VERSION = 1
GOOD_FROM, AVOID_BELOW = 6.5, 5.0
MIN_WEIGHT = 60  # a suggestion needs factors worth at least this much, and always the finances
WEIGHTS = {"finance": 30, "price": 20, "issue": 15, "sector": 10, "demand": 10, "risks": 10, "listing": 5}
NAMES = {
    "finance": "Finance", "price": "Price", "issue": "Issue size and use of money", "sector": "Sector",
    "demand": "Demand", "risks": "Risks", "listing": "Listing day",
}
USES = {
    "repay": "repay loans", "working": "day-to-day working capital", "buy": "buy other companies",
    "build": "new plant, machines or outlets", "lend": "more money to lend", "market": "marketing and brand",
    "tech": "technology and research", "general": "general company needs",
}
GROWTH_USES = {"working", "buy", "build", "lend", "market", "tech"}
LENDER = re.compile(r"financ|fincorp|lending|micro ?fin|\bnbfc\b|non-banking|\bbank\b", re.IGNORECASE)

Point = Dict[str, Any]


def _steps(value: float, table: Tuple[Tuple[float, float], ...], otherwise: float) -> float:
    """First score whose limit the value reaches. Limits run from high to low."""
    return next((score for limit, score in table if value >= limit), otherwise)


def _factor(
    key: str, score: Optional[float], reason: str, points: List[Point], page: Optional[int] = None,
    bars: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """bars is the picture behind the score: {"title", "unit", "rows": [[label, value, is this company]]}."""
    return {
        "key": key, "name": NAMES[key], "weight": WEIGHTS[key],
        "score": None if score is None else int(min(10, max(0, score)) + 0.5), "reason": reason, "points": points, "page": page, "bars": bars,
    }


def _point(text: str, good: Optional[bool] = None) -> Point:
    return {"text": text, "good": good}


def money(crore: float) -> str:
    sign = "-" if crore < 0 else ""
    value = abs(crore)
    return f"{sign}₹{value:,.0f} crore" if value >= 100 else f"{sign}₹{value:.1f} crore".replace(".0 ", " ")


def _number(value: float) -> str:
    return f"{value:.0f}" if abs(value) >= 10 else f"{value:.1f}".rstrip("0").rstrip(".")


def yearly_growth(first: float, last: float, years: int) -> Optional[float]:
    return round(((last / first) ** (1 / years) - 1) * 100, 1) if first > 0 and last > 0 and years > 0 else None


def months_of(period: Dict[str, Any]) -> int:
    """Months in a part year. Indian financial years start in April."""
    return (period["month"] - 3) % 12 or 12


def split_periods(financials: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Full years, oldest first, and the newest part year if it is later than the last full year."""
    full = [period for period in financials["periods"] if period["month"] == 3]
    part = financials["periods"][-1]
    return full, part if part["month"] != 3 else None


# ------------------------------------------------------------------ the seven factors
def rate_finance(facts: Dict[str, Any], lender: bool) -> Dict[str, Any]:
    financials = facts.get("financials")
    if not financials:
        return _factor("finance", None, "The figures in the prospectus could not be read safely, so there is no score.", [])
    full, part = split_periods(financials)
    first, last = full[0], full[-1]
    years = last["year"] - first["year"]
    got, possible, points = 0.0, 0.0, []

    def add(earned: float, most: float, text: str) -> None:
        nonlocal got, possible
        got, possible = got + earned, possible + most
        points.append(_point(text, True if earned >= most * 0.6 else False if earned <= most * 0.3 else None))

    sales = yearly_growth(first["revenue_cr"], last["revenue_cr"], years)
    if sales is not None:
        add(_steps(sales, ((25, 2.5), (12, 2.0), (5, 1.25), (0, 0.75)), 0), 2.5,
            f"Revenue {'grew' if sales >= 0 else 'fell'} {_number(abs(sales))}% a year, from {money(first['revenue_cr'])} to {money(last['revenue_cr'])}")
    profits = [period["profit_cr"] for period in full]
    profit_growth = yearly_growth(profits[0], profits[-1], years)
    if profits[-1] <= 0:
        add(0, 2.5, f"Made a loss of {money(-profits[-1])} in the last full year")
    elif min(profits) <= 0:
        add(0.75, 2.5, f"Made a loss in an earlier year, then a profit of {money(profits[-1])} in the last one")
    elif all(later >= earlier for earlier, later in zip(profits, profits[1:])):
        add(2.5 if profit_growth >= 12 else 1.75, 2.5, f"Profit rose every year, from {money(profits[0])} to {money(profits[-1])}")
    elif profits[-1] >= profits[0]:
        add(1.25, 2.5, f"Profit went up and down: {', '.join(money(value) for value in profits)}")
    else:
        add(0.25, 2.5, f"Profit fell, from {money(profits[0])} to {money(profits[-1])}")
    margin = last["profit_margin_pct"]
    if margin is not None:
        kept = f"Keeps ₹{_number(margin)} as profit from every ₹100 of revenue" if margin > 0 else "Loses money on what it sells"
        add(_steps(margin, ((12, 2.0), (6, 1.5), (3, 1.0), (0.01, 0.5)), 0), 2.0, kept)
    equity_return = last.get("roe_pct")
    if equity_return is None and facts.get("ronw") and facts["ronw"]["year"] == last["year"]:
        equity_return = facts["ronw"]["latest"]
    if equity_return is not None and -100 < equity_return < 200:
        add(_steps(equity_return, ((20, 1.5), (12, 1.0), (6, 0.5)), 0), 1.5, f"Earned {_number(equity_return)}% on the owners' money last year")
    debt = last.get("debt_equity")
    if debt is not None and debt >= 0 and not lender:
        add(1.5 if debt <= 0.5 else 1.0 if debt <= 1 else 0.5 if debt <= 2 else 0, 1.5, f"Owes ₹{_number(debt)} for every ₹1 of the owners' money")
    cash = [(facts.get("cash") or {}).get("years", {}).get(str(period["year"])) for period in full]
    earned = sum(profits)
    cash_note = ""
    if not lender and None not in cash and earned > 0:
        came = sum(cash)
        part_in_cash = came / earned
        span = f"{len(full)} years"
        add(2.5 if part_in_cash >= 0.8 else 1.5 if part_in_cash >= 0.4 else 0.75 if part_in_cash >= 0 else 0, 2.5,
            f"Over {span} it reported {money(earned)} of profit, and its business {'brought in' if came >= 0 else 'used up'} {money(abs(came))} of cash")
        if part_in_cash < 0:
            cash_note = " But the profit has not arrived as cash."
    score = got / possible * 10
    now = cash_note
    if part:
        months = months_of(part)
        pace = part["profit_cr"] * 12 / months
        if part["profit_cr"] <= 0:
            score -= 2
            now += f" It made a loss in the latest {months} months."
            points.append(_point(f"Latest {months} months: a loss of {money(-part['profit_cr'])}", False))
        elif profits[-1] > 0 and pace < 0.6 * profits[-1]:
            score -= 1
            now += f" Profit has slowed in the latest {months} months."
            points.append(_point(f"Latest {months} months: profit of {money(part['profit_cr'])}, well behind last year's pace", False))
        else:
            points.append(_point(f"Latest {months} months: profit of {money(part['profit_cr'])} on revenue of {money(part['revenue_cr'])}", True if pace >= 1.15 * max(profits[-1], 0.01) else None))
    if sales is None:
        reason = f"Profit was {money(profits[-1])} in the last full year."
    else:
        direction = "Revenue grew" if sales >= 0 else "Revenue fell"
        tail = (
            "and it made a loss last year" if profits[-1] <= 0 else
            f"and profit grew {_number(profit_growth)}%" if profit_growth is not None and profit_growth >= 0 else
            f"but profit fell {_number(-profit_growth)}%" if profit_growth is not None else "and it moved from loss to profit"
        )
        reason = f"{direction} {_number(abs(sales))}% a year {tail}."
    return _factor("finance", max(0, score), reason + now, points, financials["page"])


def shares_after(facts: Dict[str, Any], price: Optional[float], offer: Optional[Dict[str, float]]) -> Optional[float]:
    shares = facts.get("shares") or {}
    if shares.get("shares_after"):
        return float(shares["shares_after"])
    if not shares.get("shares_before") or not price or not offer:
        return None
    return shares["shares_before"] + offer["fresh_cr"] * 1e7 / price


def rate_price(facts: Dict[str, Any], price: Optional[float], offer: Optional[Dict[str, float]], lender: bool) -> Dict[str, Any]:
    financials, count = facts.get("financials"), shares_after(facts, price, offer)
    if not price:
        return _factor("price", None, "The price band is not out yet.", [])
    if not financials or not count:
        return _factor("price", None, "The profit or the number of shares could not be read safely, so there is no score.", [])
    full, part = split_periods(financials)
    value, profit = price * count / 1e7, full[-1]["profit_cr"]
    worth = _point(f"At ₹{_number(price)} a share the whole company is valued at {money(value)}")
    if profit <= 0:
        return _factor("price", 1, "It made a loss last year, so the price rests on hopes of future profit.", [worth, _point("No profit to compare the price with", False)], facts["financials"]["page"])
    multiple = value / profit
    if not 1 <= multiple <= 2000:  # outside this the share count and the profit do not belong together
        return _factor("price", None, "The profit and the number of shares do not fit together, so there is no score.", [])
    points, used = [worth, _point(f"That is {_number(multiple)} times last year's profit of {money(profit)}")], multiple
    if part and months_of(part) >= 5 and part["profit_cr"] > 0:
        pace = value / (part["profit_cr"] * 12 / months_of(part))
        used = (multiple + pace) / 2
        points.append(_point(f"At the pace of the latest {months_of(part)} months it is {_number(pace)} times. The score uses the middle of the two"))
    peers = facts.get("peers") or {}
    typical = peers.get("average") or (peers["low"] + peers["high"]) / 2 if peers.get("low") else None
    if typical:
        compared = min(typical, 50)
        ratio = used / compared
        score = 9 if ratio <= 0.6 else 7.5 if ratio <= 0.85 else 6 if ratio <= 1.1 else 4 if ratio <= 1.5 else 2
        points.append(_point(f"Similar listed companies trade at {_number(peers['low'])} to {_number(peers['high'])} times, {_number(typical)} on average", ratio <= 0.85 if ratio <= 0.85 or ratio > 1.1 else None))
        if typical > 50:
            points.append(_point("That average is very high, so the score compares with 50 times instead"))
        word = "cheaper than" if ratio <= 0.85 else "about the same as" if ratio <= 1.1 else "costlier than"
        reason = f"Priced at {_number(used)} times yearly profit, {word} similar companies."
    else:
        score = 8 if used <= 12 else 6.5 if used <= 20 else 5 if used <= 30 else 3.5 if used <= 45 else 2
        none = "The company says no listed company is comparable" if peers.get("none") else "No comparison with listed companies was found"
        points.append(_point(f"{none}, so the score looks at the multiple alone"))
        reason = f"Priced at {_number(used)} times yearly profit, with no listed company to compare."
    if used > 80 and score > 3:
        score = 3
        points.append(_point("More than 80 times profit is costly whatever others trade at", False))
    rows = [["This IPO", round(used, 1), True]]
    if typical:
        rows += [["Similar companies, average", round(typical, 1), False], ["Cheapest of them", round(peers["low"], 1), False]]
    return _factor("price", score, reason, points, peers.get("page") or financials["page"],
                   {"title": "Price as a multiple of yearly profit. Lower is cheaper", "unit": "times", "rows": rows})


def rate_issue(facts: Dict[str, Any], offer: Optional[Dict[str, float]]) -> Dict[str, Any]:
    if not offer:
        return _factor("issue", None, "The size of the issue is not out yet.", [])
    fresh, sale = offer["fresh_cr"], offer["sale_cr"]
    size = fresh + sale
    share = fresh / size
    points = [_point(f"Issue size {money(size)}")]
    score = 5 if share >= 0.99 else 4 if share >= 0.7 else 2.5 if share >= 0.4 else 1.5 if share > 0 else 0.5
    if sale <= 0.01 * size:
        points.append(_point("All of it is new money for the company", True))
        where = "All the money goes to the company"
    elif fresh <= 0.01 * size:
        points.append(_point("All of it goes to owners who are selling. The company gets nothing", False))
        where = "All the money goes to owners who are selling, none to the company"
    else:
        points.append(_point(f"{money(fresh)} is new money for the company and {money(sale)} goes to owners who are selling", True if share >= 0.7 else False if share < 0.4 else None))
        where = f"{share * 100:.0f}% of the money goes to the company, the rest to owners who are selling"
    uses = merge_uses(facts.get("uses"), fresh)
    kinds = {use["kind"] for use in uses}
    purpose = ""
    if fresh > 0.01 * size:
        if kinds & GROWTH_USES:
            main = max((use for use in uses if use["kind"] != "general"), key=lambda use: use["amount_cr"] or 0)
            growth = sum(use["amount_cr"] or 0 for use in uses if use["kind"] in GROWTH_USES)
            debt = sum(use["amount_cr"] or 0 for use in uses if use["kind"] == "repay")
            score += 2 if debt > growth else 3
            purpose = f", mainly to {main['name']}" if main["kind"] in ("repay", "buy") else f", mainly for {main['name']}"
        elif "repay" in kinds:
            score += 2
            purpose = ", mainly to repay loans"
        elif kinds:
            score += 1
            purpose = ", with no clear plan named"
        for use in uses:
            amount = f": {money(use['amount_cr'])}" if use["amount_cr"] else ""
            points.append(_point(f"{use['name'][:1].upper()}{use['name'][1:]}{amount}", True if use["kind"] in GROWTH_USES else None))
        if not kinds:
            points.append(_point("What the money is for could not be read"))
    score += 0.5 if size < 50 else 1.5 if size < 250 else 2
    if size < 50:
        points.append(_point("Very small issue, so the share price can swing sharply after listing", False))
    rows = [["To the company", fresh, True], ["To owners who are selling", sale, False]]
    return _factor("issue", score, f"{money(size)}. {where}{purpose}.", points, (facts.get("uses") or {}).get("page"),
                   {"title": "Where the money goes", "unit": "crore", "rows": rows})


def merge_uses(uses: Optional[Dict[str, Any]], fresh: float) -> List[Dict[str, Any]]:
    """One line for each purpose. Amounts are dropped when they add up to more than the company raises."""
    merged: Dict[str, Optional[float]] = {}
    for use in (uses or {}).get("uses", []):
        before = merged.get(use["kind"])
        merged[use["kind"]] = before if use["amount_cr"] is None else round((before or 0) + use["amount_cr"], 2)
    if sum(amount or 0 for amount in merged.values()) > fresh * 1.02:
        merged = {kind: None for kind in merged}
    return [{"kind": kind, "name": USES[kind], "amount_cr": amount} for kind, amount in merged.items()]


def rate_sector(facts: Dict[str, Any]) -> Dict[str, Any]:
    sector, financials = facts.get("sector"), facts.get("financials")
    if not sector:
        return _factor("sector", None, "No growth forecast for its Indian market was found in the prospectus.", [])
    growth = sector["growth_pct"]
    score = _steps(growth, ((15, 9), (10, 7.5), (7, 6), (4, 4.5)), 3)
    points = [_point(f"Its market in India is expected to grow about {_number(growth)}% a year", True if growth >= 10 else False if growth < 4 else None)]
    if sector["forecasts"] > 1:
        points.append(_point(f"That is the middle of {sector['forecasts']} forecasts in the prospectus, from {_number(sector['low'])}% to {_number(sector['high'])}%"))
    reason = f"Its market is expected to grow about {_number(growth)}% a year."
    rows = [["Its market, expected", growth, False]]
    if financials:
        full, _ = split_periods(financials)
        own = yearly_growth(full[0]["revenue_cr"], full[-1]["revenue_cr"], full[-1]["year"] - full[0]["year"])
        if own is not None:
            faster = own > growth
            rows.insert(0, ["This company, last years", own, True])
            score += 1 if faster else -1
            points.append(_point(f"The company's own revenue {'grew' if own >= 0 else 'fell'} {_number(abs(own))}% a year, {'faster' if faster else 'slower'} than that", faster))
            reason += " The company grew faster." if faster else " The company grew slower."
    points.append(_point("The company paid for this market report, so read the forecast with care"))
    return _factor("sector", score, reason, points, sector["page"], {"title": "Growth a year", "unit": "%", "rows": rows})


def rate_demand(times: Optional[float], phase: str) -> Dict[str, Any]:
    if times is None:
        text = {"upcoming": "Bidding has not started.", "open": "No bid figures yet."}.get(phase, "No bid figures were recorded for this IPO.")
        return _factor("demand", None, text, [])
    score = _steps(times, ((50, 10), (20, 8.5), (10, 7), (3, 5), (1, 3)), 1)
    when = "so far" if phase == "open" else "in all"
    reason = f"Investors bid for {_number(times)} times the shares on offer {when}."
    return _factor("demand", score, reason, [_point(reason[:-1], True if times >= 10 else False if times < 3 else None)])


def rate_listing(gain: Optional[float], gmp: Optional[float]) -> Dict[str, Any]:
    if gain is None:
        return _factor("listing", None, "No grey-market price was recorded.", [])
    score = _steps(gain, ((30, 9), (15, 7.5), (5, 6), (0, 4)), 1)
    move = f"{_number(abs(gain))}% {'above' if gain >= 0 else 'below'}"
    points = [_point(f"Unofficial buyers pay ₹{_number(abs(gmp or 0))} {'more' if gain >= 0 else 'less'} than the issue price", gain >= 15 if gain >= 15 or gain < 0 else None),
              _point("Grey-market prices are unofficial and can change or be wrong, so this counts for little")]
    return _factor("listing", score, f"The grey market points to a listing about {move} the issue price.", points)


def rate_risks(facts: Dict[str, Any], kind: str, lender: bool) -> Dict[str, Any]:
    cases, financials = facts.get("cases"), facts.get("financials")
    if not cases:
        return _factor("risks", None, "The court case table in the prospectus could not be read safely.", [])
    score, points = 10.0, []

    def take(amount: float, text: str) -> None:
        nonlocal score
        score -= amount
        points.append(_point(text, False))

    total = cases["criminal"] + cases["tax"] + cases["regulatory"] + cases["civil"]
    if cases["criminal"]:
        take(3 if cases["criminal"] >= 10 else 2, f"{cases['criminal']} criminal case{'s' if cases['criminal'] != 1 else ''} against the company")
    if cases["people_criminal"]:
        take(2, f"{cases['people_criminal']} criminal case{'s' if cases['people_criminal'] != 1 else ''} against its promoters or directors")
    if cases["regulatory"]:
        take(1, f"{cases['regulatory']} action{'s' if cases['regulatory'] != 1 else ''} by regulators")
    if cases["tax"] >= 20:
        take(1, f"{cases['tax']} tax cases")
    profit = split_periods(financials)[0][-1]["profit_cr"] if financials else None
    if cases["amount_cr"] and profit and profit > 0:
        part = cases["amount_cr"] / profit
        text = f"{money(cases['amount_cr'])} is at stake in cases, against a yearly profit of {money(profit)}"
        if part > 0.05:
            take(3 if part > 1 else 2 if part > 0.25 else 1, text)
        else:
            points.append(_point(text, True))
    if kind == "SME":
        take(1, "SME share: you must buy a large lot, and it can be hard to sell later")
    if financials:
        full, part_year = split_periods(financials)
        if len(full) > 1 and full[-2]["profit_cr"] > 0 and full[-1]["profit_cr"] >= 2.5 * full[-2]["profit_cr"]:
            take(1, f"Profit jumped {_number(full[-1]['profit_cr'] / full[-2]['profit_cr'])} times in the year before the IPO. Check that it can last")
        debt = full[-1].get("debt_equity")
        if debt is not None and debt > 2 and not lender:
            take(1, f"High debt: ₹{_number(debt)} for every ₹1 of the owners' money")
        if part_year and part_year["profit_cr"] <= 0:
            take(1, f"It lost money in the latest {months_of(part_year)} months")
    if not total:
        points.insert(0, _point("No court, tax or regulatory case against the company", True))
    reason = "No cases against the company." if not total else f"{total} case{'s' if total != 1 else ''} against the company, mostly {_mostly(cases)}."
    if cases["people_criminal"]:
        reason += " Its promoters or directors face a criminal case."
    return _factor("risks", max(1, score), reason, points, cases["page"])


def _mostly(cases: Dict[str, Any]) -> str:
    names = {"criminal": "criminal", "tax": "about tax", "regulatory": "by regulators", "civil": "civil"}
    return names[max(names, key=lambda kind: cases[kind])]


# ------------------------------------------------------------------ the total
def rate_ipo(ipo: Dict[str, Any], facts: Optional[Dict[str, Any]], offer: Optional[Dict[str, float]]) -> Dict[str, Any]:
    """The seven factors, the total out of 10 and the suggestion. ipo is the record built for the page."""
    known = facts or {}
    lender = bool(LENDER.search(f"{ipo['name']} {(known.get('business') or {}).get('text', '')}"))
    factors = [
        rate_finance(known, lender), rate_price(known, ipo["price_high"], offer, lender), rate_issue(known, offer), rate_sector(known),
        rate_demand(ipo["subscription"], ipo["phase"]), rate_risks(known, ipo["kind"], lender), rate_listing(ipo["expected_gain_pct"], ipo["gmp"]),
    ]
    scored = [factor for factor in factors if factor["score"] is not None]
    weight = sum(factor["weight"] for factor in scored)
    finance = factors[0]["score"]
    if finance is None or weight < MIN_WEIGHT:
        reason = "The prospectus has not been read yet." if not facts else "Too little could be read safely from the prospectus to give a rating."
        return {"score": None, "view": "NO_RATING", "reason": reason, "factors": factors, "weight": weight}
    score = round(sum(factor["score"] * factor["weight"] for factor in scored) / weight, 1)
    view, why = suggest(score, finance, ipo)
    return {"score": score, "view": view, "reason": why, "summary": _summary(scored), "factors": factors, "weight": weight}


def suggest(score: float, finance: int, ipo: Dict[str, Any]) -> Tuple[str, str]:
    """Apply only when the company is sound and there is a sign of a listing gain. Each alone is not enough."""
    gain, times = ipo["expected_gain_pct"], ipo["subscription"]
    if score < AVOID_BELOW:
        return "AVOID", "The company scores low."
    if gain is not None and gain < 0:
        return "AVOID", "The grey market points to a loss on listing."
    if score < GOOD_FROM or finance < 5:
        return "NEUTRAL", "The company is average, so there is no strong reason to apply."
    if gain is not None and gain >= APPLY_MIN_GAIN_PCT and times is not None and times >= APPLY_MIN_SUBSCRIPTION_TIMES:
        return "APPLY", "The company scores well, demand is strong and the grey market points to a gain on listing."
    if ipo["phase"] in ("open", "upcoming"):
        return "WAIT", "The company scores well. Look again on the last day, when the bids and the grey-market price show if a listing gain is likely."
    missing = []
    if times is not None and times < APPLY_MIN_SUBSCRIPTION_TIMES:
        missing.append("demand was not strong")
    if gain is None:
        missing.append("no grey-market price was recorded")
    elif gain < APPLY_MIN_GAIN_PCT:
        missing.append("little gain was expected on listing")
    return "NEUTRAL", f"The company scores well, but {' and '.join(missing) or 'no bid figures were recorded'}."


_GOOD = {"finance": "strong finances", "price": "a fair price", "issue": "a sensible use of the money", "sector": "a growing market", "demand": "strong demand", "risks": "few legal risks", "listing": "a likely gain on listing"}
_BAD = {"finance": "weak finances", "price": "a high price", "issue": "most money going to sellers or no clear plan", "sector": "a slow market", "demand": "weak demand", "risks": "legal or other risks", "listing": "no gain expected on listing"}


def _summary(scored: List[Dict[str, Any]]) -> str:
    ranked = sorted(scored, key=lambda factor: -factor["weight"])
    good = [_GOOD[factor["key"]] for factor in ranked if factor["score"] >= 7][:3]
    bad = [_BAD[factor["key"]] for factor in ranked if factor["score"] <= 4][:3]

    def joined(items: List[str]) -> str:
        return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"

    parts = ([f"Good: {joined(good)}."] if good else []) + ([f"Weak: {joined(bad)}."] if bad else [])
    return " ".join(parts) or "Average on every factor."
