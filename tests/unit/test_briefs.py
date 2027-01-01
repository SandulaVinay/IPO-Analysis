"""Briefs and the news filter, on wording taken from real filings and headlines of December 2026."""

from datetime import date

import pytest

import requests

from src.website import build as site_build
from src.website import sources
from src.website.briefs import RULES_VERSION, classify, clean_headline, filing_brief, order_value, pick_news, read_pdf, rupee_amounts
from src.website.sources import mentions_company

RNIT = """Annexure A Sr. No. Particulars Details I Name of the entity awarding the order / contract Department of Skill
Development, Employment & Training (SDET), Government of Andhra Pradesh. II Significant terms and conditions of the order /
contract awarded, in brief Paid pilot work order, by way of a Letter of Intent, to design, develop, integrate and maintain an
AI-based Facial Recognition Attendance Management System. Coverage: approximately 1.22 lakh students across 519 ITIs.
III Whether order / contract has been awarded by a domestic / international entity Domestic. IV Nature of the order / contract
Paid pilot work order for an AI-based attendance system. V Whether domestic or international Domestic. VI Time period by which
the order / contract is to be executed The paid pilot work order is for a period of two months. VII Broad consideration or size
of the order / contract Tier - 1* VIII Whether the promoter / promoter group have any interest No
*Project classification inclusive of GST as per the Company's Policy Tier-1 Tier-2 Tier-3 Up to Rs. 1 Cr Rs. 1 Cr to Rs. 5 Cr
Above Rs. 5 Cr"""


def order_text(value, period="6 months", terms="Supply of Radar System"):
    return (
        f"Details 1. Name of the entity awarding the order(s)/contract(s); Example Board 2. Significant terms and conditions of "
        f"order(s)/contract(s) awarded in brief; {terms} 3. Whether order(s) / contract(s) have been awarded by domestic/ "
        f"international entity; Domestic 4. Nature of order(s) / contract(s); {terms} 5. Whether domestic or international; Domestic "
        f"6. Time period by which the order(s)/contract(s) is to be executed; {period} 7. Broad consideration or size of the "
        f"order(s)/contract(s); {value} 8. Whether the promoter/ promoter group have any interest No"
    )


def brief(text, revenue=100.0, title="Awarding of order(s) or contract(s)", detail="", company="Example"):
    return filing_brief(title, detail, text, revenue, company)


def test_an_order_says_what_from_whom_how_big_and_why():
    result = brief(RNIT, 16.4)
    assert (result["label"], result["tone"], result["verdict"]) == ("Order win", "good", "Good news, but small")
    assert result["what"] == "Paid pilot work order for an AI-based attendance system"
    assert dict(result["facts"]) == {
        "From": "Department of Skill Development, Employment & Training (SDET), Government of Andhra Pradesh",
        "Value": "up to ₹1 crore",
        "Time": "The paid pilot work order is for a period of two months",
    }
    assert "at most 6% of the latest quarter's revenue (₹16.4 crore)" in result["why"]
    assert "trial" in result["why"]


@pytest.mark.parametrize("value, period, verdict, words", [
    ("Rs. 148.17 Cr.", "6 months", "Good news, and a large order", "about 148% of"),
    ("Rs. 27,01,61,000/- (Including Tax)", "13 months", "Good news", "about 27% of"),
    ("Rs. 3,22,45,944/-", "12 months", "Good news, but small", "about 3% of"),
    ("Rs. 50,00,000/-", "12 months", "Good news, but small", "worth under 1% of"),
    # Paid over 15 years, so it must not look large beside one quarter.
    ("Revenue of Rs. 188.44 Crore Including GST over a period of 15 years.", "9 Months", "Good news", "spread over 15 years"),
    ("Total Annual Fixed Charge ~₹2 crores", "42 months", "Good news, but small", "A year of it"),
    ("Estimated project cost: Rs. 8000 Cr.", "24 months", "Good news", "what the project costs to build"),
    ("USD 1.02 million", "2 years", "Good news", "does not give a value in rupees"),
    ("Mega Order", "21 months", "Good news", "does not give a value in rupees"),
])
def test_order_size(value, period, verdict, words):
    result = brief(order_text(value, period))
    assert result["verdict"] == verdict
    assert words in result["why"]


def test_no_size_is_given_without_revenue_to_compare_with():
    assert "%" not in brief(order_text("Rs. 148.17 Cr."), None)["why"]


def test_amounts_are_read_in_crore():
    assert rupee_amounts("Rs. 27,01,61,000/- and ₹12.5 crore, INR 50 lakh, Rs 2 lakh crore, Rs. 148.17 Cr.") == pytest.approx(
        [27.0161, 12.5, 0.5, 200_000, 148.17])
    assert order_value("Tier - 2", RNIT)["text"] == "₹1 to ₹5 crore"
    assert order_value("Tier - 3", RNIT) == {"text": "above ₹5 crore", "crore": 5.0, "limit": "at least"}
    assert order_value("Tier - 9", RNIT)["text"] is None


def test_a_tax_order_filed_as_an_order_is_bad_news():
    result = brief(
        "Particulars Details 1 Name of the authority Deputy Commissioner of State Tax, Patiala 2 Nature and details of the "
        "action(s) taken or order(s) passed Issuance of Order in DRC-07 3 Date of receipt of direction or order, including "
        "interim orders or communication Received on December 30, 2026. 4 Details of the violation(s)/contravention(s) committed or "
        "alleged to be committed Tax: Rs. 7,30,55,216/- Interest: Rs.5,58,42,207/- Penalty: Rs. 73,05,521/- 5 Impact on "
        "financial, operational or other activities, quantifiable in monetary terms if possible There is no material impact.",
        title="Award of Order / Receipt of Order")
    assert (result["label"], result["tone"]) == ("Legal or tax case", "bad")
    assert result["verdict"] == "Bad news, but the company expects little effect"
    assert dict(result["facts"]) == {"From": "Deputy Commissioner of State Tax, Patiala", "Amount": "₹13.6 crore"}


def test_a_dropped_demand_is_good_news():
    result = brief("Name of the authority Commissioner of Customs Nature and details of the action(s) taken or order(s) passed "
                   "Demand of Rs. 12 crore dropped by the authority")
    assert (result["label"], result["tone"]) == ("Case dropped", "good")


@pytest.mark.parametrize("title, detail, text, label, tone, what", [
    ("General Updates", "Operationalization of projects",
     "Sub: Intimation under Regulation 30 of the SEBI (LODR) Regulations, 2015 – Operationalization of Projects Example Green Energy "
     "Limited through its various stepdown subsidiaries, has commercially operationalized an aggregate 3,510 MWh battery project at "
     "Khavda, Gujarat. This is for your information.",
     "New capacity running", "good",
     "Example Green Energy Limited has commercially operationalized an aggregate 3,510 MWh battery project at Khavda, Gujarat"),
    ("Credit Rating", "", "we wish to inform you that Crisil Ratings Limited has reviewed the credit ratings assigned to the Company. "
     "Outlook stands revised from ‘Stable’ to ‘Positive’; Rating Reaffirmed.",
     "Rating raised", "good", "Outlook stands revised from ‘Stable’ to ‘Positive’; Rating Reaffirmed"),
    ("Credit Rating", "", "This is to inform that India Ratings has reaffirmed the credit rating of ‘IND AAA’ of the Company.",
     "Rating unchanged", "neutral", "India Ratings has reaffirmed the credit rating of ‘IND AAA’ of the Company"),
    ("Other Restructuring", "This is to inform that Example Shanghai, a step-down subsidiary, stands dissolved.", "",
     "", "unclear", "Example Shanghai, a step-down subsidiary, stands dissolved"),
])
def test_other_filings_give_the_main_sentence(title, detail, text, label, tone, what):
    result = brief(text, title=title, detail=detail, company="Example Green Energy")
    assert (result["label"], result["tone"], result["what"]) == (label, tone, what)


def test_an_unreadable_filing_still_gets_a_plain_brief():
    result = brief("", detail="Company has received order worth Rs. 11.7 Crore from Maharashtra")
    assert (result["label"], result["tone"], result["facts"]) == ("Order win", "good", [])


# ------------------------------------------------------------------ one read per filing
def filing(url="https://nsearchives.nseindia.com/a.pdf", title="General Updates", detail="Operationalization of projects", flag=None):
    return {"title": title, "detail": detail, "url": url, "at": "2026-12-31T10:00:00+05:30", "flag": flag}


def add(filings, read, previous=()):
    return site_build.add_briefs(filings, company="Example", revenue_cr=None, previous=previous, read=read)


def test_a_filing_is_read_once_and_a_failure_is_tried_again():
    def fails(url):
        reads.append(url)
        raise requests.Timeout

    reads = []
    first, complete = add([filing("https://a"), filing("https://b", detail="Power Purchase Agreements")], fails)
    assert not complete and [item["brief"]["read"] for item in first] == [False, False]
    assert reads == ["https://a"]  # the exchange is not answering, so the second one is not tried
    assert first[0]["brief"]["from_heading"]
    reads.clear()
    second, complete = add([filing("https://a")], lambda url: reads.append(url) or "", previous=first)
    assert complete and reads == ["https://a"]
    third, _ = add([filing("https://a")], lambda url: reads.append(url) or "", previous=second)
    assert reads == ["https://a"] and third == second


def test_one_bad_file_does_not_stop_the_others():
    def read(url):
        if url == "https://a":
            raise ValueError("not a readable PDF")
        return order_text("Rs. 5 crore")

    kept, answered = add([filing("https://a"), filing("https://b", "Bagging/Receiving of orders/contracts", "")], read)
    assert answered and dict(kept[1]["brief"]["facts"])["Value"] == "₹5 crore"


def test_an_order_is_sized_later_when_results_were_missing():
    order = filing("https://b", "Bagging/Receiving of orders/contracts", "")
    first, _ = add([order], lambda url: order_text("Rs. 5 crore"))
    assert first[0]["brief"]["read"] is False
    second, _ = site_build.add_briefs([order], company="Example", revenue_cr=100.0, previous=first, read=lambda url: order_text("Rs. 5 crore"))
    assert second[0]["brief"]["read"] and "about 5% of" in second[0]["brief"]["why"]


def test_briefs_from_older_rules_are_written_again():
    old = [{**filing(), "brief": {"rules": RULES_VERSION - 1, "read": True, "what": "old", "label": "", "tone": "unclear"}}]
    assert add([filing()], lambda url: "", previous=old)[0][0]["brief"]["what"] != "old"


def test_publicity_and_repeats_are_left_out():
    kept, _ = add([
        filing("https://a"), filing("https://b"),
        filing("https://c", "Press Release", "Example Foundation collaborates with the Ministry of Culture"),
        filing("https://d", "Updates", "Press Release - Example study finds 86% of manufacturers using AI"),
    ], lambda url: "")
    assert [item["url"] for item in kept] == ["https://a"]


def test_filings_are_read_only_from_the_exchanges(monkeypatch):
    monkeypatch.setattr(sources.requests, "get", lambda *a, **k: pytest.fail("must not be fetched"))
    for url in ("https://example.com/nseindia.com/a.pdf", "https://evilnseindia.com/a.pdf"):
        with pytest.raises(ValueError):
            sources.fetch_filing_text(url)


def test_both_nse_addresses_are_read_and_a_moved_bse_filing_is_found(monkeypatch):
    asked = []

    class Response:
        headers, content = {}, b"%PDF-1.7"

        def __init__(self, url):
            asked.append(url)
            self.status_code = 404 if "AttachLive" in url else 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def raise_for_status(self):
            return None

    monkeypatch.setattr(sources.requests, "get", lambda url, **k: Response(url))
    monkeypatch.setattr(sources, "read_pdf", lambda content: "words")
    assert sources.fetch_filing_text("https://www.bseindia.com/xml-data/corpfiling/AttachLive/a.pdf") == "words"
    assert [url.split("/")[-2] for url in asked] == ["AttachLive", "AttachHis"]
    # NSE's own feed uses .in for its files. Refusing it once left every NSE filing unread without a warning.
    assert sources.fetch_filing_text("https://nsearchives.nseindia.in/corporate/a.pdf") == "words"
    assert sources.fetch_filing_text("https://nsearchives.nseindia.com/corporate/a.pdf") == "words"


def test_a_web_page_in_place_of_a_filing_is_not_taken_as_read():
    with pytest.raises(ValueError):
        read_pdf(b"<html>Access denied")


# ------------------------------------------------------------------ news
@pytest.mark.parametrize("title, expected", [
    ("Best AI stocks to buy in India: Netweb, Persistent Systems, TCS, Anant Raj", None),
    ("Ola Electric shares fall 4% as Moody’s cuts ANI Technologies rating to lowest", None),
    ("Reliance's new strategy leader has 21 years of Army experience: Who is Colonel Ashutosh Sharma?",
     "Reliance's new strategy leader has 21 years of Army experience"),
    ("TCS, Infosys, Wipro: Trump Turns Focus To Offshoring Of US Jobs", None),
    ("Reliance to acquire 52% stake in Hathway: How has the stock performed over years? Check returns", "Reliance to acquire 52% stake in Hathway"),
    ("Reliance Jio Defence plans 400-acre complex to make engines for India's next fighter jet",
     "Reliance Jio Defence plans 400-acre complex to make engines for India's next fighter jet"),
])
def test_price_talk_tips_and_lists_are_not_news(title, expected):
    assert clean_headline(title) == expected


def chosen(titles, filings=(), company="Reliance Industries", symbol="RELIANCE"):
    items = [{"title": title, "at": f"2026-12-{30 - index:02d}T10:00:00+00:00"} for index, title in enumerate(titles)]
    return pick_news(items, company=company, is_subject=lambda before: mentions_company(before, company, symbol), filings=filings)


def test_at_most_three_stories_and_the_weightiest_win():
    result = chosen([
        "Reliance plans 400-acre complex to make engines",
        "Reliance names new chief; CEO Example to retire in March",
        "Reliance to acquire 52% stake in Hathway",
        "Reliance begins commercial production at Jamnagar plant",
        "Reliance donates Rs 3 crore to a trust",
    ])
    assert [item["flag"]["label"] for item in result] == ["Expansion plan", "Stake or acquisition", "New capacity running"]


def test_somebody_else_s_order_is_not_an_order_win():
    assert chosen(["LCC Projects bags ₹46.97 crore order from Reliance Industries"]) == []


def test_a_story_told_twice_or_already_filed_is_left_out():
    filed = [{"brief": {"label": "Stake or acquisition", "what": "Transfer of shares amongst the promoters, Network18 has become a direct subsidiary"}}]
    titles = ["Promoter entities transfer 50.94% stake in Network18 to Reliance Industries",
              "Reliance consolidates Network18 holding through ₹1,779 crore stake deal"]
    assert len(chosen(titles)) == 1
    assert chosen(titles, filed) == []


def test_a_consumer_forum_award_is_too_small_to_matter():
    small = "Consumer Commission orders Ola Electric to pay Rs 50,000 compensation"
    large = "Ola Electric fined Rs 12 crore by the transport department"
    assert [item["title"] for item in chosen([small, large], company="Ola Electric Mobility", symbol="OLAELEC")] == [large]


def test_a_former_chief_is_not_a_leadership_change():
    assert chosen(["Former TCS CEO Rajesh Gopinathan to exit NSE board"], company="Tata Consultancy Services", symbol="TCS") == []


def test_every_neutral_or_unclear_event_stays_untagged():
    assert classify("Example signs memorandum of understanding with a partner").tone == "neutral"
    assert site_build.classify_flag("Example signs memorandum of understanding with a partner") is None


def test_card_gets_briefs_and_few_news(monkeypatch):
    monkeypatch.setattr(site_build, "fetch_bse_filings", lambda code, today: [{
        "an_dt": "31-Dec-2026 15:14:00", "desc": "Awarding of order(s) or contract(s)", "attchmntText": "Receipt of paid pilot work order",
        "attchmntFile": "https://www.bseindia.com/a.pdf"}])
    monkeypatch.setattr(site_build, "bse_results", lambda entry, today: {"revenue_cr": 16.4})
    monkeypatch.setattr(site_build, "fetch_filing_text", lambda url: RNIT)
    monkeypatch.setattr(site_build, "fetch_news", lambda *a, **k: [
        {"title": "RNIT AI Solutions shares jump 5%", "at": "2026-12-31T10:00:00+00:00", "url": "https://n", "source": "Mint"}])
    card = site_build.build_company(
        {"symbol": "RNITAI", "exchange": "BSE", "bse_scrip_code": "543320", "company_name": "RNIT AI Solutions Ltd"},
        client=None, today=date(2027, 1, 1), price=None, previous=None, problems=[])
    assert card["filings"][0]["brief"]["verdict"] == "Good news, but small"
    assert card["filings"][0]["flag"] == {"tone": "good", "label": "Order win"}
    assert card["news"] == []
