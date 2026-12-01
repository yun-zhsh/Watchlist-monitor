"""Tata Consultancy Services (TCS.NS): the NSE provider and the nse_indas layout (Ind AS XBRL and the results statement PDF).

The text fixtures below are abridged from TCS's filings on NSE (figures in INR crore, as filed); the saved-data tests at the end run on
data/filings/TCS.NS once the scheduled workflow has saved it."""

import io
import json
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest
import requests
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DictionaryObject, NameObject, StreamObject

from valuation_monitor import nse_indas as nse
from valuation_monitor.config import parse_config
from valuation_monitor.filings import PERIOD_END_SHARES, build_history, parse_announcement
from valuation_monitor.market_calendar import IN, get_market
from valuation_monitor.providers import nse as provider_module
from valuation_monitor.providers.base import Filing
from valuation_monitor.providers.nse import NseProvider, nse_time, results_period, same_figures

FOLDER = Path(__file__).parent.parent / "data" / "filings" / "TCS.NS"


def xbrl(end="2026-09-30", start="2026-07-01", revenue="731880000000", profit="138840000000", eps="38.37", equity="1189860000000",
         capital="3620000000", face="1", nature="Consolidated", prefix="in-capmkt", extra="") -> bytes:
    """A minimal XBRL instance in NSE's form (contexts OneD for the quarter, FourD for the year to date, OneI for the quarter end)."""
    def fact(tag, ctx, value):
        return f'<{prefix}:{tag} contextRef="{ctx}" unitRef="INR" decimals="-7">{value}</{prefix}:{tag}>' if value is not None else ""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:{prefix}="http://example/{prefix}">
<xbrli:context id="OneD"><xbrli:period><xbrli:startDate>{start}</xbrli:startDate><xbrli:endDate>{end}</xbrli:endDate></xbrli:period></xbrli:context>
{fact("NatureOfReportStandaloneConsolidated", "OneD", nature)}
{fact("DateOfStartOfReportingPeriod", "OneD", start)}{fact("DateOfEndOfReportingPeriod", "OneD", end)}
{fact("DateOfStartOfReportingPeriod", "FourD", "2026-04-01")}{fact("DateOfEndOfReportingPeriod", "FourD", end)}
{fact("RevenueFromOperations", "OneD", revenue)}{fact("RevenueFromOperations", "FourD", "1454630000000")}
{fact("ProfitOrLossAttributableToOwnersOfParent", "OneD", profit)}
{fact("BasicEarningsLossPerShareFromContinuingOperations", "OneD", eps)}
{fact("BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations", "OneD", eps)}
{fact("PaidUpValueOfEquityShareCapital", "OneD", capital)}{fact("FaceValueOfEquityShareCapital", "OneD", face)}
{fact("EquityAttributableToOwnersOfParent", "OneI", equity)}{extra}
</xbrli:xbrl>""".encode()


STATEMENT = """TATA CONSULTANCY SERVICES LIMITED
September 30, June 30, September 30, September 30, September 30, March 31,
2026 2026 2025 2026 2025 2026
Revenue from operations 73,188 72,275 65,799 1,45,463 1,29,236 2,67,021
Other income 1,337 1,568 867 2,905 2,527 4,402
TOTAL INCOME 74,525 73,843 66,666 1,48,368 1,31,763 2,71,423
PROFIT FOR THE PERIOD 13,934 13,420 12,131 27,354 24,950 49,454
Profit for the period attributable to:
Shareholders of the Company 13,884 13,349 12,075 27,233 24,835 49,210
Non-controlling interests 50 71 56 121 115 244
Other comprehensive income for the period attributable to:
Shareholders of the Company (163) 253 420 90 1,701 2,750
Non-controlling interests 3 (5) 7 9 12 39
Paid up equity share capital (Face value: 1 per share) 362 362 362 362 362 362
Audited Consolidated Interim Statement of Financial Results
Earnings per equity share:- Basic and diluted (t) 38.37 36.90 33.37 75.27 68.64 135.92"""

BALANCE = """As at As at
September 30, 2026 March 31, 2026
EQUITY AND LIABILITIES
Equity
Share capital 362 362
Other equity 1,18,624 1,06,878
Equity attributable to shareholders of the Company 1,18,986 1,07,240
Non-controlling interests 1,008 1,238
TATA CONSULTANCY SERVICES LIMITED
Audited Consolidated Interim Balance Sheet"""

STANDALONE = """Revenue from operations 60,441 59,553 54,531
Other income 3,049 3,406 1,768
TOTAL INCOME 63,490 62,959 56,299
PROFIT FOR THE PERIOD 14,104 13,642 11,828
Paid up equity share capital (Face value: 1 per share) 362 362 362
Audited Standalone Interim Statement of Financial Results
Earnings per equity share:- Basic and diluted (t) 38.98 37.70 32.70"""


def text_pdf(pages: list[str]) -> bytes:
    """A PDF whose pages show these lines of text in Helvetica (a standard font, nothing embedded)."""
    writer = PdfWriter()
    font = writer._add_object(DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                                                NameObject("/BaseFont"): NameObject("/Helvetica")}))
    for text in pages:
        page = writer.add_blank_page(600, 800)
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        content = StreamObject()
        lines = text.splitlines()
        ops = [f"BT /F1 7 Tf 20 {780 - 11 * i} Td ({line.replace('(', chr(92) + '(').replace(')', chr(92) + ')')}) Tj ET" for i, line in enumerate(lines)]
        content._data = "\n".join(ops).encode("latin-1")
        page[NameObject("/Contents")] = writer._add_object(content)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# --- XBRL ---


def test_xbrl_gives_the_quarter_in_millions_and_the_period_end_shares():
    parsed = nse.parse_xbrl(xbrl())
    assert parsed.period == pd.Period("2026Q3") and parsed.currency == "INR" and parsed.quarterly
    assert parsed.values == {"revenue": [731880.0], "profit": [138840.0], "eps": [38.37], "equity": [1189860.0], "wa_shares": [3620.0]}


def test_xbrl_of_the_older_taxonomy_and_a_quarter_without_a_balance_sheet():
    parsed = nse.parse_xbrl(xbrl(end="2020-09-30", start="2020-07-01", revenue="401350000000.00", profit="74750000000.00", eps="19.93",
                                 equity=None, capital="3750000000.00", prefix="in-bse-fin"))
    assert parsed.period == pd.Period("2020Q3")
    assert parsed.values == {"revenue": [401350.0], "profit": [74750.0], "eps": [19.93], "wa_shares": [3750.0]}


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"nature": "Standalone"}, "standalone"),
        ({"start": "2026-04-01"}, "not a quarter"),
        ({"profit": None}, "profit attributable"),
        ({"extra": '<in-capmkt:BasicEarningsLossPerShareFromContinuingOperations contextRef="OneD">38.73</in-capmkt:BasicEarningsLossPerShareFromContinuingOperations>'}, "different values"),
    ],
)
def test_xbrl_that_cannot_be_used(kwargs, message):
    with pytest.raises(ValueError, match=message):
        nse.parse_xbrl(xbrl(**kwargs))


# --- the results statement ---


def test_statement_gives_the_quarter_column():
    found = nse.read_statement(["auditor's report", STANDALONE, STATEMENT, BALANCE])
    assert found == {"revenue": 73188, "other_income": 1337, "total_income": 74525, "profit_total": 13934, "profit": 13884, "minority": 50,
                     "capital": 362, "eps": 38.37, "equity": 118986}


def test_parsed_statement_is_in_millions_with_the_period_end_shares():
    parsed = nse.parse_statement(text_pdf([STATEMENT, BALANCE]), pd.Period("2026Q3"))
    assert parsed.values == {"revenue": [731880.0], "profit": [138840.0], "eps": [38.37], "wa_shares": [3620.0], "equity": [1189860.0]}


@pytest.mark.parametrize(
    "old, new, message",
    [
        ("Revenue from operations 73,188", "Revenue from operations 73,138", "is not the total income"),  # a misread digit
        ("Shareholders of the Company 13,884", "Shareholders of the Company 13,834", "is not the profit for the period"),
        ("Basic and diluted (t) 38.37", "Basic and diluted (t) 33.37", "net profit / EPS"),
        ("Basic and diluted (t) 38.37", "Basic and diluted (t) 38.3?", "not a well-formed number"),
        ("TOTAL INCOME 74,525", "TOTAL INCOME 74,52S", "not a well-formed number"),
        ("Non-controlling interests 50 71", "Non controlling_ 50 71", "is not the profit for the period"),  # the next split (OCI) is not the profit's
    ],
)
def test_a_statement_that_fails_a_check_is_unreadable(old, new, message):
    with pytest.raises(nse.StatementUnreadable, match=message):
        nse.read_statement([STATEMENT.replace(old, new, 1), BALANCE])


def test_a_statement_without_the_split_of_the_profit_is_unreadable():
    rows = STATEMENT.replace("Non-controlling interests 50", "Non controlling 50").replace("Non-controlling interests 3", "Non controlling 3")
    with pytest.raises(nse.StatementUnreadable, match="no split of the profit"):
        nse.read_statement([rows + "\nNon-controlling interests", BALANCE])


def test_a_balance_sheet_that_fails_its_check_only_drops_the_equity():
    found = nse.read_statement([STATEMENT, BALANCE.replace("1,18,986", "1,18,936")])
    assert "equity" not in found and "is not the equity attributable" in found["equity_unreadable"]
    assert found["profit"] == 13884


def test_a_statement_with_images_only_is_unreadable():
    with pytest.raises(nse.StatementUnreadable, match="no consolidated statement"):
        nse.read_statement(["", "", "Independent Auditor's Report"])


def test_row_numbers_notes_and_formulas_are_not_figures():
    assert nse._row("3 TOTAL INCOME (1+2) 35,486 33,069") == ("totalincome", ["35,486", "33,069"])
    assert nse._row("12 Paid up equity share capital (Face value: 1 per share) 383 191") == ("paidupequitysharecapital", ["383", "191"])
    assert nse._row("Deferred tax (254) (66)") == ("deferredtax", ["(254)", "(66)"])
    assert nse._row("Reve nue from opera tions 70,698 67,087") == ("revenuefromoperations", ["70,698", "67,087"])


# --- announcements and the provider ---


def test_nse_times():
    assert nse_time("08-Oct-2026 15:40:12", "08-Oct-2026 15:40:15") == pd.Timestamp("2026-10-08 15:40:15")
    assert nse_time("09-Jul-2020 17:52:00", "-") == pd.Timestamp("2020-07-09 17:52:00")
    assert results_period(pd.Timestamp("2026-10-08 15:40")) == pd.Period("2026Q3")
    assert results_period(pd.Timestamp("2026-04-09 15:55")) == pd.Period("2026Q1")


def test_market_in_closes_at_1530():
    assert get_market("IN") is IN
    assert IN.available_date(pd.Timestamp("2026-10-08 15:40")) == pd.Timestamp("2026-10-09")
    assert IN.available_date(pd.Timestamp("2026-10-08 15:29")) == pd.Timestamp("2026-10-08")


def test_config_for_an_indian_stock():
    config = parse_config({"stocks": [{"symbol": "TCS.NS", "name": "Tata Consultancy Services", "metrics": ["pe", "ps", "pb"], "fiscal_year_end": 3}]})
    stock = config.stocks[0]
    assert (stock.market, stock.filing_format, stock.fiscal_year_end) == ("IN", "nse_indas", 3)
    assert stock.filing_source.startswith("NSE")
    with pytest.raises(ValueError, match="does not match market"):
        parse_config({"stocks": [{"symbol": "TCS.NS", "name": "x", "filing_format": "cn_report"}]})


ANN = "https://www.nseindia.com/api/corporate-announcements?index=equities&symbol=TCS"
FIN = "https://www.nseindia.com/api/corporates-financial-results?index=equities&symbol=TCS&period=Quarterly"
INT = "https://www.nseindia.com/api/integrated-filing-results?index=equities&symbol=TCS&type=Integrated%20Filing-%20Financials"
ARCHIVE = "https://nsearchives.nseindia.in/corporate/"


def announcements():
    return [
        {"an_dt": "08-Oct-2026 15:40:12", "exchdisstime": "08-Oct-2026 15:40:13", "desc": "Outcome of Board Meeting", "attchmntFile": ARCHIVE + "Q3_results.pdf",
         "attchmntText": "Tata Consultancy Services Limited has submitted to the Exchange, the financial results for the period ended September 30, 2026."},
        {"an_dt": "08-Oct-2026 15:43:32", "exchdisstime": "-", "desc": "Press Release", "attchmntFile": ARCHIVE + "press.pdf", "attchmntText": "press release"},
        {"an_dt": "09-Jul-2026 15:52:21", "exchdisstime": "09-Jul-2026 15:52:23", "desc": "Outcome of Board Meeting", "attchmntFile": ARCHIVE + "Q2_scan.pdf",
         "attchmntText": "submitted to the Exchange, the financial results for the period ended June 30, 2026."},
        {"an_dt": "09-Jul-2026 15:56:21", "exchdisstime": "09-Jul-2026 15:56:23", "desc": "Financial Result Updates", "attchmntFile": ARCHIVE + "Q2_scan_again.pdf",
         "attchmntText": "submitted to the Exchange, the financial results for the period ended June 30, 2026."},
    ]


def responses():
    q2 = xbrl(end="2026-06-30", start="2026-04-01", revenue="722750000000", profit="133490000000", eps="36.9", equity=None)
    return {
        ANN: json.dumps(announcements()).encode(),
        FIN: b"[]",
        INT: json.dumps({"data": [
            {"consolidated": "Consolidated", "qe_Date": "30-SEP-2026", "broadcast_Date": "08-Oct-2026 22:07:33", "creation_Date": "08-Oct-2026 22:08:10", "xbrl": ARCHIVE + "xbrl/q3.xml"},
            {"consolidated": "Standalone", "qe_Date": "30-SEP-2026", "broadcast_Date": "08-Oct-2026 22:07:30", "creation_Date": "08-Oct-2026 22:07:48", "xbrl": ARCHIVE + "xbrl/q3s.xml"},
            {"consolidated": "Consolidated", "qe_Date": "30-JUN-2026", "broadcast_Date": "09-Jul-2026 18:36:12", "creation_Date": "09-Jul-2026 18:36:20", "xbrl": ARCHIVE + "xbrl/q2.xml"},
        ]}).encode(),
        ARCHIVE + "xbrl/q3.xml": xbrl(),
        ARCHIVE + "xbrl/q2.xml": q2,
        ARCHIVE + "Q3_results.pdf": text_pdf(["Dear Sirs", STATEMENT, "Notes", BALANCE]),
        ARCHIVE + "Q2_scan.pdf": text_pdf(["", ""]),  # statement pages as images only
        ARCHIVE + "Q2_scan_again.pdf": text_pdf(["", ""]),
    }


class FakeHttp:
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def get_bytes(self, url, params=None, immutable=False, cache=True, retries=3):
        self.calls.append(url)
        answer = self.answers.get(url)
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            raise requests.HTTPError(f"404 {url}")
        return answer


def test_provider_pairs_each_statement_with_its_xbrl(tmp_path, monkeypatch):
    monkeypatch.setitem(provider_module.FIRST_QUARTER, "TCS.NS", pd.Period("2026Q2"))
    filings = NseProvider(FakeHttp(responses()), tmp_path).results_announcements("TCS.NS", datetime(2026, 1, 1))
    assert [(f.title, f"{f.published}", f.provisional, f.correction) for f in filings] == [
        ("Ind AS XBRL of the consolidated results for the quarter ended June 30, 2026", "2026-07-09 18:36:20", False, False),
        ("Results statement (PDF) for the quarter ended September 30, 2026", "2026-10-08 15:40:13", False, False),  # its XBRL adds nothing
    ]
    assert filings[1].note == "figures confirmed by the Ind AS XBRL of the consolidated results for the quarter ended September 30, 2026 published 2026-10-08 22:08"
    index = json.loads((tmp_path / "TCS.NS" / "index.json").read_text())
    unreadable = [e for e in index if e.get("unreadable")]
    assert [e["url"] for e in unreadable] == [ARCHIVE + "Q2_scan.pdf", ARCHIVE + "Q2_scan_again.pdf"]  # both checked, neither saved
    statement = next(e for e in index if e["kind"] == "statement" and e.get("file"))
    assert statement["pages"] == [2, 4] and len(PdfReader(tmp_path / "TCS.NS" / statement["file"]).pages) == 2  # only the pages read
    assert ARCHIVE + "press.pdf" not in [e["url"] for e in index]
    assert ARCHIVE + "xbrl/q3s.xml" not in [e["url"] for e in index]  # the standalone XBRL is not taken


def test_a_statement_without_its_balance_sheet_is_provisional_until_the_xbrl_adds_the_equity(tmp_path, monkeypatch):
    monkeypatch.setitem(provider_module.FIRST_QUARTER, "TCS.NS", pd.Period("2026Q2"))
    answers = responses()
    answers[ARCHIVE + "Q3_results.pdf"] = text_pdf(["Dear Sirs", STATEMENT, "Notes", BALANCE.replace("1,18,986", "1,18,936")])  # misread
    filings = NseProvider(FakeHttp(answers), tmp_path).results_announcements("TCS.NS", datetime(2026, 1, 1))
    assert [(f.title.split(" for ")[0], f.provisional, f.correction) for f in filings] == [
        ("Ind AS XBRL of the consolidated results", False, False),
        ("Results statement (PDF)", True, False),
        ("Ind AS XBRL of the consolidated results", False, True),
    ]
    parsed = [parse_announcement(f, "nse_indas", IN) for f in filings]
    assert all(a.shares_label == PERIOD_END_SHARES for a in parsed)
    history = build_history(parsed, fiscal_year_end=3, preliminary_kind="results statement")
    q3 = history.quarters["eps"][pd.Period("2026Q3")]
    assert q3.value == 38.37 and q3.published == pd.Timestamp("2026-10-08 15:40:13")  # the same figure in both: the statement's time stays
    equity = history.quarters["equity"][pd.Period("2026Q3")]
    assert equity.value == 1189860.0 and equity.published == pd.Timestamp("2026-10-08 22:08:10")  # from the XBRL's own time
    assert history.ttm["book_value_per_share"].iloc[-1] == pytest.approx(1189860 / 3620, abs=1e-4)
    assert not history.ttm_detail[-1]["provisional"]


def test_history_takes_the_statement_from_its_own_time(tmp_path, monkeypatch):
    monkeypatch.setitem(provider_module.FIRST_QUARTER, "TCS.NS", pd.Period("2026Q2"))
    filings = NseProvider(FakeHttp(responses()), tmp_path).results_announcements("TCS.NS", datetime(2026, 1, 1))
    parsed = [parse_announcement(f, "nse_indas", IN) for f in filings]
    assert all(a.shares_label == PERIOD_END_SHARES for a in parsed)
    history = build_history(parsed, fiscal_year_end=3, preliminary_kind="results statement")
    q3 = history.quarters["eps"][pd.Period("2026Q3")]
    assert q3.value == 38.37 and q3.published == pd.Timestamp("2026-10-08 15:40:13")  # the same figure in both: the statement's time stays
    assert history.label(pd.Period("2026Q3")) == "FY2027Q2"


def test_a_statement_that_differs_from_its_xbrl_is_unreadable(tmp_path, monkeypatch):
    monkeypatch.setitem(provider_module.FIRST_QUARTER, "TCS.NS", pd.Period("2026Q2"))
    answers = responses()
    answers[ARCHIVE + "xbrl/q3.xml"] = xbrl(eps="38.38")
    filings = NseProvider(FakeHttp(answers), tmp_path).results_announcements("TCS.NS", datetime(2026, 1, 1))
    assert [f.title.split(" for ")[0] for f in filings] == ["Ind AS XBRL of the consolidated results", "Ind AS XBRL of the consolidated results"]  # the statement is not used
    index = json.loads((tmp_path / "TCS.NS" / "index.json").read_text())
    assert any("differs from the XBRL" in e.get("unreadable", "") for e in index)


def test_partial_failure_saves_what_was_fetched_and_retries_the_rest(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(provider_module.FIRST_QUARTER, "TCS.NS", pd.Period("2026Q2"))
    answers = responses()
    answers[ARCHIVE + "xbrl/q3.xml"] = requests.ConnectionError("reset")
    answers[ARCHIVE + "Q3_results.pdf"] = requests.ConnectionError("reset")
    filings = NseProvider(FakeHttp(answers), tmp_path).results_announcements("TCS.NS", datetime(2026, 1, 1))
    err = capsys.readouterr().err
    assert err.count("ERROR TCS.NS") == 2
    assert [f.title for f in filings] == ["Ind AS XBRL of the consolidated results for the quarter ended June 30, 2026"]
    index_path = tmp_path / "TCS.NS" / "index.json"
    assert len(json.loads(index_path.read_text())) == 3  # the June XBRL and the two unreadable June statements are registered
    http = FakeHttp(responses())
    filings = NseProvider(http, tmp_path).results_announcements("TCS.NS", datetime(2026, 1, 1))
    assert len(filings) == 2
    assert ARCHIVE + "Q2_scan.pdf" not in http.calls and ARCHIVE + "xbrl/q2.xml" not in http.calls  # what was checked is not downloaded again


def test_an_unreadable_entry_deleted_from_the_index_is_read_again(tmp_path, monkeypatch):
    monkeypatch.setitem(provider_module.FIRST_QUARTER, "TCS.NS", pd.Period("2026Q2"))
    NseProvider(FakeHttp(responses()), tmp_path).results_announcements("TCS.NS", datetime(2026, 1, 1))
    index_path = tmp_path / "TCS.NS" / "index.json"
    index = [e for e in json.loads(index_path.read_text()) if e["url"] != ARCHIVE + "Q2_scan.pdf"]
    index_path.write_text(json.dumps(index))
    http = FakeHttp(responses())
    NseProvider(http, tmp_path).results_announcements("TCS.NS", datetime(2026, 1, 1))
    assert http.calls.count(ARCHIVE + "Q2_scan.pdf") == 1


def test_without_the_network_the_saved_documents_are_used(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(provider_module.FIRST_QUARTER, "TCS.NS", pd.Period("2026Q2"))
    NseProvider(FakeHttp(responses()), tmp_path).results_announcements("TCS.NS", datetime(2026, 1, 1))
    offline = FakeHttp({url: requests.ConnectionError("offline") for url in responses()})
    filings = NseProvider(offline, tmp_path).results_announcements("TCS.NS", datetime(2026, 1, 1))
    assert len(filings) == 2 and "cannot reach NSE" in capsys.readouterr().err


def test_same_figures():
    assert same_figures({"eps": 38.37, "revenue": 731880.0}, {"eps": 38.37, "revenue": 731880.0, "equity": 1.0})
    assert not same_figures({"eps": 38.37}, {"eps": 38.38})


# --- the saved data (data/filings/TCS.NS, saved by the scheduled workflow) ---

saved = pytest.mark.skipif(not (FOLDER / "index.json").exists(), reason="data/filings/TCS.NS is saved by the scheduled workflow")


@saved
def test_every_saved_document_parses_and_net_profit_over_eps_is_near_the_shares():
    index = json.loads((FOLDER / "index.json").read_text(encoding="utf-8"))
    for e in (e for e in index if e.get("file")):
        content = (FOLDER / e["file"]).read_bytes()
        parsed = nse.parse_xbrl(content) if e["kind"] == "xbrl" else nse.parse_statement(content, nse.title_period(e["title"]))
        v = parsed.values
        assert {k: round(x[0], 6) for k, x in sorted(v.items())} == e["figures"], e["file"]
        assert abs(v["profit"][0] / v["eps"][0] / v["wa_shares"][0] - 1) < 0.03, e["file"]


@saved
def test_every_saved_statement_agrees_with_the_xbrl_of_its_quarter():
    index = json.loads((FOLDER / "index.json").read_text(encoding="utf-8"))
    xbrl_figures = {e["period"]: e["figures"] for e in index if e["kind"] == "xbrl"}
    for e in (e for e in index if e["kind"] == "statement" and e.get("file") and e["period"] in xbrl_figures):
        assert same_figures(e["figures"], xbrl_figures[e["period"]]), e["file"]


# --- Cloud Run: NSE refuses (HTTP 403), the repository mirror gives what the scheduled workflow saved ---

MIRROR = "https://raw.githubusercontent.com/owner/repo/main/data/filings"
NSE_HOSTS = {"www.nseindia.com", "www.nseindia.in", "nsearchives.nseindia.in", "nsearchives.nseindia.com"}


def http_response(url: str, status: int, content: bytes = b"") -> requests.Response:
    r = requests.Response()
    r.status_code, r._content, r.url = status, content, url
    r.reason = {200: "OK", 403: "Forbidden", 404: "Not Found"}.get(status, "")
    return r


class RefusingSession:
    """The requests session of HttpClient on Cloud Run: NSE answers 403; the mirror serves the files saved under `root`."""

    def __init__(self, root: Path):
        self.root, self.headers, self.calls = root, {}, []

    def get(self, url, params=None, timeout=None):
        from urllib.parse import urlsplit

        self.calls.append(url)
        if urlsplit(url).hostname in NSE_HOSTS:
            return http_response(url, 403)
        if url.startswith(MIRROR + "/"):
            path = self.root / url[len(MIRROR) + 1:]
            return http_response(url, 200, path.read_bytes()) if path.is_file() else http_response(url, 404)
        return http_response(url, 404)


def test_on_cloud_run_the_mirror_gives_the_same_files_index_and_filings(tmp_path, monkeypatch, capsys):
    from valuation_monitor.providers import http as http_module
    from valuation_monitor.providers.http import HttpClient
    from valuation_monitor.providers.mirror import FilingsMirror

    monkeypatch.setattr(http_module.time, "sleep", lambda s: None)
    monkeypatch.setitem(provider_module.FIRST_QUARTER, "TCS.NS", pd.Period("2026Q2"))
    github = tmp_path / "github"
    expected = NseProvider(FakeHttp(responses()), github).results_announcements("TCS.NS", datetime(2026, 1, 1))  # the scheduled workflow

    http = HttpClient(cache_dir=tmp_path / "cache")
    http.session = RefusingSession(github)
    cloud = tmp_path / "cloud"
    filings = NseProvider(http, cloud, mirror=FilingsMirror(http, MIRROR)).results_announcements("TCS.NS", datetime(2026, 1, 1))
    assert "NSE refused the request" in capsys.readouterr().err
    view = lambda fs: [(f.title, f.published, f.url, f.content, f.note, f.provisional, f.correction) for f in fs]  # noqa: E731
    assert view(filings) == view(expected)
    files = lambda folder: {p.name: p.read_bytes() for p in sorted(folder.iterdir())}  # noqa: E731
    assert files(cloud / "TCS.NS") == files(github / "TCS.NS")  # the same files and index.json, byte for byte


def test_without_the_mirror_a_refusal_with_nothing_saved_is_an_error(tmp_path, monkeypatch):
    from valuation_monitor.providers import http as http_module
    from valuation_monitor.providers.http import HttpClient

    monkeypatch.setattr(http_module.time, "sleep", lambda s: None)
    http = HttpClient(cache_dir=tmp_path / "cache")
    http.session = RefusingSession(tmp_path)
    with pytest.raises(requests.HTTPError, match="403"):
        NseProvider(http, tmp_path / "data").results_announcements("TCS.NS", datetime(2026, 1, 1))


def test_the_monitor_gives_the_mirror_to_nse_only_when_set(tmp_path, monkeypatch):
    from valuation_monitor.providers.mirror import MIRROR_ENV
    from valuation_monitor.service import Monitor

    config = parse_config({"stocks": [{"symbol": "TCS.NS", "name": "Tata Consultancy Services", "metrics": ["pe"], "fiscal_year_end": 3}]})
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv(MIRROR_ENV, raising=False)
    assert Monitor(config, data_dir=tmp_path, cache_dir=tmp_path / "cache").loader.nse.mirror is None
    monkeypatch.setenv(MIRROR_ENV, MIRROR)
    assert Monitor(config, data_dir=tmp_path, cache_dir=tmp_path / "cache").loader.nse.mirror.base_url == MIRROR
