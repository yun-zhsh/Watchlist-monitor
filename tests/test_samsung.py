"""Samsung Electronics: parsing of the IR website pages, and the K-IFRS parsing verified with the English financial statements saved in the repo (data/filings/005930.KS)."""

import json
from datetime import datetime
from functools import cache
from pathlib import Path

import pandas as pd
import pytest

from valuation_monitor import kifrs
from valuation_monitor.filings import PRELIMINARY_KINDS, build_history, parse_announcement
from valuation_monitor.kifrs import parse_kifrs, parse_kifrs_deck
from valuation_monitor.market_calendar import get_market
from valuation_monitor.providers.dart import DartError, DartFiling
from valuation_monitor.providers.samsung import (
    CALL_TIME_NOTES, EARLIER_RULE_NOTE, SamsungIrProvider, discover, discover_decks, migrate, parse_calls, uses,
)

FOLDER = Path(__file__).parent.parent / "data" / "filings" / "005930.KS"

EVENTS_HTML = """<ul>
<li>3Q26 Earnings Conference Call</li><li>October 29, 2026, 10:00 a.m. KST</li>
<li>4Q15 Earnings Conference Call</li><li>January 28, 2016, 9:30 a.m. KST</li>
<li>3Q FY2014 Earnings Conference Call</li><li>October 30, 2014</li>
<li>2Q FY2010 Earnings Conference Call</li><li>July 30, 2009</li>
<li>CLSA, Investor's Forum 2026</li><li>September 21 ~ 22, 2026</li>
</ul>"""


def test_parse_calls():
    calls = parse_calls(EVENTS_HTML)
    assert calls[(2026, 3)] == pd.Timestamp("2026-10-29 10:00")
    assert calls[(2015, 4)] == pd.Timestamp("2016-01-28 09:30")  # the fiscal Q4 is published in January of the next year
    assert calls[(2014, 3)] == pd.Timestamp("2014-10-30 10:00")  # only the date is given: 10:00 is assumed
    assert (2010, 2) not in calls  # entries with a wrong year on the page (date not 15-60 days after the quarter end) are dropped


def test_discover_prefers_corrected_versions():
    html = "2019_con_quarter02_soi_new.pdf 2019_con_quarter02_bs_new.pdf 2022_con_quarter04_soi.pdf 2022_con_quarter04_soi_1.pdf 2022_con_quarter04_cf.pdf"
    found = discover([html])
    assert found[(2019, 2)]["soi"].endswith("2019_con_quarter02_soi_new.pdf")
    assert found[(2022, 4)]["soi"].endswith("2022_con_quarter04_soi_1.pdf") and "cf" not in found[(2022, 4)]


class FakeHttp:
    def __init__(self):
        self.requests = []

    def get_bytes(self, url, **kwargs):
        self.requests.append(url)
        if "events" in url:
            return EVENTS_HTML.encode()
        if "audited" in url:
            return b"2026_con_quarter02_soi.pdf 2026_con_quarter02_bs.pdf 2026_con_quarter03_soi.pdf 2026_con_quarter03_bs.pdf"
        if "earnings-release" in url:
            return b""
        return b"%PDF " + url.rsplit("/", 1)[-1].encode()


def test_provider_uses_call_time_and_skips_quarters_without_a_call(tmp_path):
    provider = SamsungIrProvider(FakeHttp(), tmp_path)
    found = provider.results_announcements("005930.KS", datetime(2026, 1, 1))
    assert [f.published for f in found] == [pd.Timestamp("2026-10-29 10:00")]  # 2026Q2 has no call date; only 2026Q3 does
    assert found[0].attachments["bs"] == b"%PDF 2026_con_quarter03_bs.pdf"
    index = json.loads((tmp_path / "005930.KS" / "index.json").read_text(encoding="utf-8"))
    assert [(e["year"], e["quarter"]) for e in index] == [(2026, 3)]


pytestmark_saved = pytest.mark.skipif(not (FOLDER / "index.json").exists(), reason="no saved Samsung statements")


@cache
def parsed(year: int, quarter: int):
    entry = next(e for e in saved_index() if (e["year"], e["quarter"], e["kind"]) == (year, quarter, "statements"))
    return parse_kifrs(f"Samsung Electronics {quarter}Q {year}", (FOLDER / entry["files"]["soi"]).read_bytes(), (FOLDER / entry["files"]["bs"]).read_bytes())


@pytestmark_saved
def test_interim_statement_takes_three_month_columns():
    p = parsed(2026, 2)
    assert p.period == pd.Period("2026Q2") and p.quarterly and p.currency == "KRW"
    assert p.values["revenue"] == [171499470, 74566317]
    assert p.values["profit"] == [71269468, 4934034]
    assert p.values["eps"] == [10849, 737]  # matches the ordinary-share EPS in the earnings call material
    assert p.values["equity"] == [565064740, 424313255]  # total equity 579,309,676 - non-controlling interests 14,244,936


@pytestmark_saved
def test_annual_statement_is_cumulative_and_digit_group_artifacts_are_repaired():
    p = parsed(2025, 4)
    assert not p.quarterly and p.period == pd.Period("2025Q4")
    assert p.values["profit"] == [44260956, 33621363]  # written as "44, 260,956" in the PDF
    assert p.values["eps"] == [6605, 4950]


@pytestmark_saved
def test_label_variants_and_control_characters():
    assert parsed(2021, 1).values["profit"][0] == 7092786  # “Owners of the Company”
    assert parsed(2020, 3).values["equity"][0] == pytest.approx(267942140)  # control characters inside the text


@cache
def saved_index() -> list[dict]:
    index = json.loads((FOLDER / "index.json").read_text(encoding="utf-8"))
    migrate(index)
    return index


@pytestmark_saved
def test_every_saved_statement_parses():
    index = saved_index()
    assert len(index) >= 40
    for e in (e for e in index if e["kind"] == "statements"):
        p = parsed(e["year"], e["quarter"])
        assert p.period == pd.Period(year=e["year"], quarter=e["quarter"], freq="Q")
        assert {"revenue", "profit", "eps", "equity"} <= p.values.keys()


# Quarters whose owners' equity estimated from the deck (total equity x the previous quarter's owners' share) is more than 0.5% from the
# statements, with the evidence (the decks do not disclose the non-controlling interests):
KNOWN_EQUITY_ESTIMATE_DEVIATIONS = {
    # 3Q 2026: the non-controlling interests fell from 14,244,936 (2.459% of the total equity, 2Q 2026) to 8,667,593 (1.411%) during the
    # quarter, while their share of the profit was a loss of only 71,996: the estimate 599,010,902 is 1.06% below the statements' 605,443,984
    (2026, 3): 0.011,
}


@pytestmark_saved
def test_every_saved_deck_parses_and_is_close_to_its_statements():
    """The decks of 2018 on, parsed as the provider gives them (with the statements of the earlier quarters, see earlier_statements), against the
    exact figures of their quarter where those are saved: revenue and net profit are rounded to KRW 0.01 or 0.1 trillion (at most 0.7% here), EPS
    is exact. The decks give the total equity only, which equals the statements' total equity to the deck's precision (KRW 0.1 billion); the
    owners' equity is estimated from it (within 0.5%, except the quarters of KNOWN_EQUITY_ESTIMATE_DEVIATIONS) and always noted as an estimate.
    The 2018 decks give no attributable net profit and no EPS: their estimates are within 2.1% (a single quarter; the full year 2018 within 0.4%),
    their EPS compared on the share basis of the statements (the split of May 2018)."""
    from valuation_monitor.providers.samsung import earlier_statements

    def total_equity(bs: bytes) -> float:
        return kifrs.pair(kifrs.TOTAL_EQUITY_RE, kifrs.read_text(bs), "Total equity")[0]

    index = saved_index()
    statements = {(e["year"], e["quarter"]): e for e in index if e["kind"] == "statements"}
    decks = [e for e in index if e["kind"] == "deck" and not e.get("unreadable")]
    assert decks and not [e for e in index if e["kind"] == "deck" and e.get("unreadable")]
    estimated = []
    for e in decks:
        y, q = e["year"], e["quarter"]
        prev = statements[(y - 1, 4) if q == 1 else (y, q - 1)]
        d = parse_kifrs_deck(f"Samsung Electronics {q}Q {y} x", (FOLDER / e["files"]["deck"]).read_bytes(), (FOLDER / prev["files"]["bs"]).read_bytes(),
                             earlier_statements(FOLDER, y, q, statements))
        assert d.period == pd.Period(year=y, quarter=q, freq="Q") and d.quarterly == (q != 4)
        assert {"revenue", "profit", "eps", "equity"} <= d.values.keys()
        assert d.notes["equity"] == kifrs.EQUITY_ESTIMATE_NOTE
        assert ("profit" in d.notes) == (y == 2018) and all(d.notes[k] == kifrs.ESTIMATE_NOTE for k in d.notes.keys() - {"equity"})
        if (y, q) not in statements:
            continue
        x = parsed(y, q)
        deck_total = kifrs.deck_equity(kifrs.balance_page(kifrs.deck_pages((FOLDER / e["files"]["deck"]).read_bytes())), y, q,
                                       total_equity((FOLDER / prev["files"]["bs"]).read_bytes()))
        assert abs(deck_total - total_equity((FOLDER / statements[(y, q)]["files"]["bs"]).read_bytes())) <= 100, (y, q)  # KRW 0.1 billion
        equity_limit = KNOWN_EQUITY_ESTIMATE_DEVIATIONS.get((y, q), 0.005)
        if "profit" in d.notes:  # the estimate: this period only
            estimated.append((y, q))
            assert abs(d.values["profit"][0] / x.values["profit"][0] - 1) <= (0.004 if q == 4 else 0.021), (y, q)
            exact_shares = x.values["profit"][0] / x.values["eps"][0]
            assert abs(d.values["eps"][0] * d.values["wa_shares"][0] / exact_shares / x.values["eps"][0] - 1) <= 0.021, (y, q)
            assert abs(d.values["revenue"][0] / x.values["revenue"][0] - 1) <= 0.001 and abs(d.values["equity"][0] / x.values["equity"][0] - 1) <= equity_limit, (y, q)
            continue
        for key, values in d.values.items():
            limit = {"revenue": 0.001, "profit": 0.01, "eps": 0, "equity": equity_limit}[key]
            for a, b in zip(values, x.values[key]):  # this period and the same period last year
                assert abs(a / b - 1) <= limit, (y, q, key, a, b)
    assert estimated in ([], [(2018, 1), (2018, 2), (2018, 3), (2018, 4)])


@pytestmark_saved
def test_the_saved_2026q3_deck_still_parses():
    deck = next((e for e in saved_index() if (e["year"], e["quarter"], e["kind"]) == (2026, 3, "deck")), None)
    if deck is None:
        pytest.skip("the 2026Q3 deck is not saved")
    prev = next(e for e in saved_index() if (e["year"], e["quarter"], e["kind"]) == (2026, 2, "statements"))
    p = parse_kifrs_deck("Samsung Electronics 3Q 2026 x", (FOLDER / deck["files"]["deck"]).read_bytes(), (FOLDER / prev["files"]["bs"]).read_bytes())
    assert p.period == pd.Period("2026Q3") and p.quarterly
    assert p.values["eps"] == [11462, 1802, 10849]  # this quarter, same quarter last year, previous quarter
    assert p.values["revenue"] == [195_300_000, 86_100_000, 171_500_000]  # trillion KRW precise to 0.1
    assert p.values["equity"][0] == pytest.approx(614_111_600 * 565_064_740 / 579_309_676)  # total equity scaled by the previous quarter's attributable ratio


# The pages of the decks that are read, as the PDF text extraction gives them (shortened: only the table header and numbers, and the label words
# the pages are recognized by)
LABELS = " Cost of Sales Net profit Income tax"
DECKS = {
    # 2018: the numbers first, row by row (the labels after them); no net profit attributable to the owners and no EPS; the fourth quarter has the full years
    "4Q 2018": (
        "4Q ’18 % of sales 4Q ’17 % of sales 3Q ’18 FY ’18 % of sales FY ’17 % of sales 59.27 100.0% 65.98 100.0% 65.46 243.77 100.0% 239.58 100.0% "
        "34.02 57.4% 35.73 54.2% 35.19 132.39 54.3% 129.29 54.0% 25.25 42.6% 30.25 45.8% 30.27 111.38 45.7% 110.28 46.0% 14.45 24.4% 15.10 22.9% 12.69 "
        "52.49 21.5% 56.64 23.6% 5.24 8.8% 4.43 6.7% 4.52 18.35 7.5% 16.36 6.8% 10.80 18.2% 15.15 23.0% 17.57 58.89 24.2% 53.65 22.4% 0.05 0.1% 1.33 2.0% "
        "0.02 0.34 0.1% 1.59 0.7% 0.25 0.4% 0.08 0.1% 0.12 0.54 0.2% 0.20 0.1% 0.51 0.9% 0.14 0.2% 0.25 1.39 0.6% 0.76 0.3% 11.61 19.6% 16.70 25.3% 17.97 "
        "61.16 25.1% 56.20 23.5% 3.15 5.3% 4.45 6.7% 4.82 16.82 6.9% 14.01 5.8% 8.46 14.3% 12.26 18.6% 13.15 44.34 18.2% 42.19 17.6% Key Profitability Indicators" + LABELS,
        "[Appendix 1] Financial Position (Unit : KRW Billion) Dec 31, 2018 Sep 30, 2018 Dec 31, 2017 ... Shareholders' Equity 247,753.2 242,103.2 214,491.4 - Capital Stock 897.5",
    ),
    # 2019 to 2022: the same with two more rows, and from the third quarter of 2020 another column order (this quarter, previous quarter, a year ago)
    "3Q 2020": (
        "Q3 ’20 % of sales Q2 ’20 % of sales Q3 ’19 66.96 100.0% 52.97 100.0% 62.00 39.97 59.7% 31.91 60.2% 39.99 26.99 40.3% 21.06 39.8% 22.01 14.64 21.9% "
        "12.91 24.4% 14.23 5.31 7.9% 5.22 9.9% 5.13 12.35 18.4% 8.15 15.4% 7.78 0.06 0.1% △0.77 - 0.19 0.23 0.3% 0.09 0.2% 0.11 0.21 0.3% 0.31 0.6% 0.54 "
        "12.84 19.2% 7.77 14.7% 8.62 3.48 5.2% 2.21 4.2% 2.33 9.36 14.0% 5.56 10.5% 6.29 9.27 13.8% 5.49 10.4% 6.11 1,364 808 899 Key Profitability Indicators" + LABELS,
        "[Appendix 1] Financial Position (Unit : KRW Billion) Sep 30, 2020 Jun 30, 2020 Sep 30, 2019 ... Shareholders' Equity 276,136.1 269,807.8 263,442.3 - Capital Stock 897.5",
    ),
    # from 2023: each label followed by its numbers; this deck prints the equity in KRW billions without the decimal point
    "1Q 2023": (
        "(Unit: KRW Trillion) 1Q23 % of sales 4Q22 % of sales 1Q22 Sales 63.75 100.0% 70.46 100.0% 77.78 Cost of sales 46.01 72.2% 48.63 69.0% 47.07 "
        "Profit Before Income Tax 1.83 2.9% 5.05 7.2% 15.07 Income tax 0.25 - (18.79) - 3.75 Net profit 1.57 2.5% 23.84 33.8% 11.32 "
        "Profit attributable to owners of the parent 1.40 2.2% 23.50 33.4% 11.13 Earnings Per Share (KRW Won) 206 3,460 1,638",
        "Appendix 1 Financial Position (Unit : KRW Billion) 31.Mar.23 31.Dec.22 31.Mar.22 ... Shareholders' Equity 3,597,994 3,547,496 3,152,909 Capital stock 8,975",
    ),
    # from the second quarter of 2024: a year ago, previous quarter, this quarter
    "2Q 2024": (
        "(Unit: KRW trillion) 2Q23 1Q24 % of sales 2Q24 % of sales Sales 60.01 71.92 100.0% 74.07 100.0% Cost of sales 41.65 45.89 63.8% 44.31 59.8% "
        "Income tax (0.01) 0.95 - 1.75 - Net profit 1.72 6.75 9.4% 9.84 13.3% Profitattributable to owners of the parent 1.55 6.62 9.2% 9.64 13.0% "
        "Earnings per share (KRW) 228 975 1,419",
        "Appendix 1: Financial Position (Summary) (Unit: KRW billion) 30.Jun.23 31.Mar.24 30.Jun.24 ... Shareholders' equity 358,975.6 371,916.1 383,526.7 Capital stock 897.5",
    ),
}


def statement_text(profit: str, total: str, eps: str) -> bytes:
    return f"Profit for the period {total} 1,000,000 Profit attributable to owners of the parent {profit} 1,000,000 Earnings per share (in Korean won) - Basic {eps} 100".encode()


# The figures of the statements of 2018 (the first quarter on the shares before the 50-for-1 split of May 2018); without the EPS note page the
# shares are implied (net profit / EPS)
STATEMENTS_2018 = {
    (2018, 1): (statement_text("11,611,833", "11,688,544", "85,435"), None),
    (2018, 2): (statement_text("10,981,547", "11,043,412", "1,617"), None),
    (2018, 3): (statement_text("12,967,428", "13,150,715", "1,909"), None),
}


def test_the_2018_estimate_of_net_profit_and_eps(deck_texts):
    """The rule of kifrs.estimate_from_net_profit, step by step, with the figures of 2018."""
    figures = {k: kifrs.statement_figures(str(k), soi, note) for k, (soi, note) in STATEMENTS_2018.items()}
    q3 = kifrs.estimate_from_net_profit(2018, 3, 13_150_000, {k: v for k, v in figures.items() if k != (2018, 3)})
    assert q3["profit"] == pytest.approx([13_150_000 * 10_981_547 / 11_043_412])  # the deck's net profit x the owners' share of 2018Q2
    assert q3["wa_shares"] == pytest.approx([10_981_547 / 1_617]) and q3["eps"] == pytest.approx([q3["profit"][0] / (10_981_547 / 1_617)])
    year = kifrs.estimate_from_net_profit(2018, 4, 44_340_000, figures)
    fourth = year["profit"][0] - (11_611_833 + 10_981_547 + 12_967_428)
    shares_q3 = 12_967_428 / 1_909
    assert year["eps"] == pytest.approx([85_435 / 50 + 1_617 + 1_909 + fourth / shares_q3])  # the first quarter put on the shares after the split
    days = [90, 91, 92, 92]
    assert year["wa_shares"] == pytest.approx([(11_611_833 / 85_435 * 50 * 90 + 10_981_547 / 1_617 * 91 + shares_q3 * 92 + shares_q3 * 92) / sum(days)])
    with pytest.raises(ValueError, match="statements of 2018Q2 needed to estimate it are not saved"):
        kifrs.estimate_from_net_profit(2018, 3, 13_150_000, {})


def previous_bs(total: float, nci: float) -> bytes:
    return f"Total equity {total:,.0f} 1,000,000 Non-controlling interests {nci:,.0f} 10,000".encode()


@pytest.fixture
def deck_texts(monkeypatch):
    """parse_kifrs_deck on the texts above: the deck is given as b"deck <quarter>", the previous statements as previous_bs()."""
    monkeypatch.setattr(kifrs, "deck_pages", lambda pdf: list(DECKS[pdf.decode().removeprefix("deck ")]))
    monkeypatch.setattr(kifrs, "read_text", lambda pdf: pdf.decode())


@pytest.mark.parametrize(
    "quarter, values",
    [
        ("4Q 2018", {"revenue": [243_770_000, 239_580_000], "profit": [44_340_000 * 12_967_428 / 13_150_715], "eps": [6436.2], "wa_shares": [6793.0]}),  # estimated
        ("3Q 2020", {"revenue": [66_960_000, 62_000_000, 52_970_000], "profit": [9_270_000, 6_110_000, 5_490_000], "eps": [1364, 899, 808]}),
        ("1Q 2023", {"revenue": [63_750_000, 77_780_000, 70_460_000], "profit": [1_400_000, 11_130_000, 23_500_000], "eps": [206, 1638, 3460]}),
        ("2Q 2024", {"revenue": [74_070_000, 60_010_000, 71_920_000], "profit": [9_640_000, 1_550_000, 6_620_000], "eps": [1419, 228, 975]}),
    ],
)
def test_deck_layouts_since_2018(deck_texts, quarter, values):
    """Each value as [this period, same period last year, previous quarter] (the fourth quarter: [this year, last year]), whatever the column order."""
    equity = {"4Q 2018": 247_753_200, "3Q 2020": 276_136_100, "1Q 2023": 359_799_400, "2Q 2024": 383_526_700}[quarter]
    p = parse_kifrs_deck(f"Samsung Electronics {quarter} x", f"deck {quarter}".encode(), previous_bs(equity * 0.98, equity * 0.98 * 0.03), STATEMENTS_2018)
    assert p.quarterly == (not quarter.startswith("4Q"))
    assert {k: v for k, v in p.values.items() if k != "equity"}.keys() == values.keys()
    for key, expected in values.items():
        assert p.values[key] == pytest.approx(expected, rel=1e-4)
    assert p.notes == {"equity": kifrs.EQUITY_ESTIMATE_NOTE, **({"profit": kifrs.ESTIMATE_NOTE, "eps": kifrs.ESTIMATE_NOTE} if quarter == "4Q 2018" else {})}
    assert p.values["equity"] == pytest.approx([equity * 0.97])  # total equity (KRW billions; 1Q 2023 without its decimal point) by the attributable ratio


def test_a_deck_of_another_quarter_or_whose_rows_do_not_add_up_is_refused(deck_texts, monkeypatch):
    bs = previous_bs(240_000_000, 7_000_000)
    with pytest.raises(ValueError, match="not for 1Q 2020"):
        parse_kifrs_deck("Samsung Electronics 1Q 2020 x", b"deck 3Q 2020", bs)
    with pytest.raises(Exception):
        parse_kifrs_deck("Samsung Electronics 3Q 2026 x", b"not a pdf", bs)
    shifted = dict(DECKS, **{"4Q 2018": (DECKS["4Q 2018"][0].replace("59.27 100.0% 65.98", "59.27 100.0% 59.27 65.98", 1), DECKS["4Q 2018"][1])})
    monkeypatch.setattr(kifrs, "deck_pages", lambda pdf: list(shifted[pdf.decode().removeprefix("deck ")]))
    with pytest.raises(ValueError):
        parse_kifrs_deck("Samsung Electronics 4Q 2018 x", b"deck 4Q 2018", previous_bs(240_000_000, 7_000_000))


def test_discover_decks_keeps_the_full_link():
    html = (
        '<a href="//images.samsung.com/is/content/samsung/p5/global/ir/docs/2018_1Q_conference_eng.pdf">'
        '<a href="//images.samsung.com/is/content/samsung/assets/global/ir/docs/2023_3Q_conference_eng_01.pdf"> 20170124_conference_eng.pdf'
    )
    assert discover_decks([html]) == {
        (2018, 1): "https://images.samsung.com/is/content/samsung/p5/global/ir/docs/2018_1Q_conference_eng.pdf",
        (2023, 3): "https://images.samsung.com/is/content/samsung/assets/global/ir/docs/2023_3Q_conference_eng_01.pdf",
    }


# --- the provider: decks from the call, statements from their DART filing time ---

EVENTS_2017 = "".join(
    f"<li>{q}Q{y % 100} Earnings Conference Call</li><li>{day}, 10:00 a.m. KST</li>"
    for (y, q), day in {(2017, 4): "January 31, 2018", (2018, 1): "April 26, 2018", (2018, 2): "July 31, 2018", (2018, 3): "October 31, 2018"}.items()
)
DART_TIMES = {(2018, 1): "2018-05-15 16:32", (2018, 2): "2018-08-14 15:30"}


class FakeDart:
    def __init__(self, filed=None, error=None):
        self.filed = dict(filed or {})
        self.error = error
        self.asked = []

    def exact_filing(self, corp_code, year, quarter, today=None):
        assert corp_code == "00126380"
        self.asked.append((year, quarter))
        if self.error is not None:
            raise self.error
        when = self.filed.get((year, quarter))
        return None if when is None else DartFiling(f"{year}0{quarter}15000123", "quarterly report", pd.Timestamp(when), True)


class FakeSite:
    """The IR website: statements of 2017Q4 to 2018Q2 (and 2018Q3 when `third` is set), decks of 2017Q4 to 2018Q3."""

    def __init__(self):
        self.requests = []
        self.third = False
        self.fail = set()

    def get_bytes(self, url, **kwargs):
        self.requests.append(url)
        if url in self.fail:
            raise OSError("connection reset")
        if "events" in url:
            return EVENTS_2017.encode()
        if "audited" in url:
            quarters = [(2017, 4), (2018, 1), (2018, 2)] + ([(2018, 3)] if self.third else [])
            return " ".join(f"{y}_con_quarter0{q}_{k}.pdf" for y, q in quarters for k in ("soi", "bs")).encode()
        if "earnings-release" in url:
            return b"20180131_conference_eng.pdf 2018_1Q_conference_eng.pdf 2018_2Q_conference_eng.pdf 2018_3Q_conference_eng.pdf"
        return b"%PDF " + url.rsplit("/", 1)[-1].encode()


@pytest.fixture
def decks_read(monkeypatch):
    """Every deck reads (an excerpt is the deck itself), except one whose name is in the returned set."""
    unreadable = set()
    monkeypatch.setattr(kifrs, "deck_excerpt", lambda pdf: None if any(n.encode() in pdf for n in unreadable) else pdf)
    monkeypatch.setattr(kifrs, "parse_kifrs_deck", lambda title, deck, bs, statements=None: None)
    return unreadable


def provider(tmp_path, dart=None, site=None):
    p = SamsungIrProvider(site or FakeSite(), tmp_path, dart=dart)
    p.now = lambda: pd.Timestamp("2018-11-10")
    return p


def summary(found):
    return [(f.title.removeprefix("Samsung Electronics "), f"{f.published:%Y-%m-%d %H:%M}", f.provisional, f.correction) for f in found]


SINCE = datetime(2017, 6, 1)


def test_decks_count_from_the_call_and_statements_from_their_dart_filing(tmp_path, decks_read):
    dart = FakeDart(DART_TIMES)
    found = provider(tmp_path, dart).results_announcements("005930.KS", SINCE)
    assert summary(found) == [
        ("4Q 2017 consolidated financial statements", "2018-01-31 10:00", False, False),  # 2017: the rule kept, from the call; its deck is not read
        ("1Q 2018 earnings call presentation", "2018-04-26 10:00", True, False),
        ("1Q 2018 consolidated financial statements", "2018-05-15 16:32", False, True),  # a correction of the deck, from the DART filing
        ("2Q 2018 earnings call presentation", "2018-07-31 10:00", True, False),
        ("2Q 2018 consolidated financial statements", "2018-08-14 15:30", False, True),
        ("3Q 2018 earnings call presentation", "2018-10-31 10:00", True, False),  # no statements yet: provisional
    ]
    assert found[0].note == EARLIER_RULE_NOTE
    assert found[1].note == "its figures are replaced by those of the statements filed on DART 2018-05-15 16:32 (Korea time)" and found[5].note == ""
    assert "receipt number 20180115000123" in found[2].note and "until then those of the earnings call presentation" in found[2].note
    assert found[1].attachments["previous_bs"] == b"%PDF 2017_con_quarter04_bs.pdf"
    index = json.loads((tmp_path / "005930.KS" / "index.json").read_text(encoding="utf-8"))
    assert [(e["year"], e["quarter"], e["kind"]) for e in index] == [
        (2017, 4, "statements"), (2018, 1, "deck"), (2018, 1, "statements"), (2018, 2, "deck"), (2018, 2, "statements"), (2018, 3, "deck"),
    ]
    assert index[2]["dart"]["filed"] == "2018-05-15T16:32:00" and index[2]["published"] == "2018-04-26T10:00:00"
    assert sorted(p.name for p in (tmp_path / "005930.KS").glob("*conference*")) == [f"2018Q{q}_2018_{q}Q_conference_eng.pdf" for q in (1, 2, 3)]
    assert set(dart.asked) == {(2018, 1), (2018, 2)}  # not 2017 (the rule kept), not 2018Q3 (no statements on the website)

    again = provider(tmp_path, FakeDart(DART_TIMES))
    assert summary(again.results_announcements("005930.KS", SINCE)) == summary(found)  # nothing is downloaded or looked up again
    assert SamsungIrProvider(None, tmp_path).release_info("005930.KS").keys() == {"https://images.samsung.com/is/content/samsung/assets/global/ir/docs/2017_con_quarter04_soi.pdf"}


def test_statements_wait_for_their_dart_filing(tmp_path, decks_read, capsys):
    site = FakeSite()
    site.third = True  # the English statements of 2018Q3 are out, the Korean ones not on DART yet
    found = provider(tmp_path, FakeDart(DART_TIMES), site).results_announcements("005930.KS", SINCE)
    assert summary(found)[-1] == ("3Q 2018 earnings call presentation", "2018-10-31 10:00", True, False)
    assert "2018Q3 English statements are out but the Korean statements are not on DART yet" in capsys.readouterr().err

    late = provider(tmp_path, FakeDart(DART_TIMES), site)
    late.now = lambda: pd.Timestamp("2019-06-01")  # long after the quarter: not filed at all, the statements keep the time of the call
    found = late.results_announcements("005930.KS", SINCE)
    assert summary(found)[-1] == ("3Q 2018 consolidated financial statements", "2018-10-31 10:00", False, False)
    assert found[-1].note == CALL_TIME_NOTES["no_dart"]
    assert "WARNING 005930.KS: no DART filing of the 2018Q3 statements was found" in capsys.readouterr().err


def test_without_the_key_statements_keep_the_call_time_until_a_run_with_the_key(tmp_path, decks_read, capsys):
    found = provider(tmp_path).results_announcements("005930.KS", SINCE)
    assert summary(found) == [
        ("4Q 2017 consolidated financial statements", "2018-01-31 10:00", False, False),
        ("1Q 2018 consolidated financial statements", "2018-04-26 10:00", False, False),  # the deck is not used
        ("2Q 2018 consolidated financial statements", "2018-07-31 10:00", False, False),
        ("3Q 2018 earnings call presentation", "2018-10-31 10:00", True, False),
    ]
    assert found[1].note == CALL_TIME_NOTES["no_dart"]
    err = capsys.readouterr().err
    assert err.count("WARNING") == 1 and "no DART API key (DART_API_KEY is not set), so the filing time of the Korean statements of 2018Q1, 2018Q2 is not known" in err

    found = provider(tmp_path, FakeDart(DART_TIMES)).results_announcements("005930.KS", SINCE)  # the key: the saved statements get their filing time
    assert [s[:2] for s in summary(found)][1:5] == [
        ("1Q 2018 earnings call presentation", "2018-04-26 10:00"), ("1Q 2018 consolidated financial statements", "2018-05-15 16:32"),
        ("2Q 2018 earnings call presentation", "2018-07-31 10:00"), ("2Q 2018 consolidated financial statements", "2018-08-14 15:30"),
    ]


def test_a_dart_failure_is_one_error_and_the_statements_wait(tmp_path, decks_read, capsys):
    dart = FakeDart(error=DartError("the OpenDART filing list answered status 020 (the daily request limit is exceeded)"))
    found = provider(tmp_path, dart).results_announcements("005930.KS", SINCE)
    # the statements of 2018 wait; the 2018Q1 deck is used (provisional) until then, the later ones need the previous quarter's statements (the equity estimate)
    assert [s[0] for s in summary(found)] == ["4Q 2017 consolidated financial statements", "1Q 2018 earnings call presentation"]
    err = capsys.readouterr().err
    assert err.count("ERROR") == 1 and "2018Q1 DART filing time cannot be looked up" in err and dart.asked == [(2018, 1)]


def test_a_refused_dart_request_takes_the_filing_time_from_the_mirror(tmp_path, decks_read):
    class Mirror:
        def read_json(self, symbol, name):
            return [{"year": 2018, "quarter": q, "kind": "statements", "dart": DartFiling(f"x{q}", "quarterly report", pd.Timestamp(DART_TIMES[(2018, q)]), True).record()} for q in (1, 2)]

    p = SamsungIrProvider(FakeSite(), tmp_path, mirror=Mirror(), dart=FakeDart(error=DartError("the DART list failed (HTTPError, HTTP 403)", 403)))
    p.now = lambda: pd.Timestamp("2018-11-10")
    found = p.results_announcements("005930.KS", SINCE)
    assert ("1Q 2018 consolidated financial statements", "2018-05-15 16:32", False, True) in summary(found)


def test_an_unreadable_deck_is_recorded_and_its_statements_keep_the_call_time(tmp_path, decks_read, capsys):
    decks_read.add("2018_1Q_conference")
    site = FakeSite()
    found = provider(tmp_path, FakeDart(DART_TIMES), site).results_announcements("005930.KS", SINCE)
    assert summary(found)[1] == ("1Q 2018 consolidated financial statements", "2018-04-26 10:00", False, False)
    assert found[1].note == CALL_TIME_NOTES["unreadable"]
    assert "2018Q1 earnings call presentation cannot be read" in capsys.readouterr().err
    index = json.loads((tmp_path / "005930.KS" / "index.json").read_text(encoding="utf-8"))
    assert next(e for e in index if (e["year"], e["quarter"], e["kind"]) == (2018, 1, "deck"))["unreadable"]
    site.requests.clear()
    provider(tmp_path, FakeDart(DART_TIMES), site).results_announcements("005930.KS", SINCE)
    assert not any("conference" in u for u in site.requests)  # not downloaded again


def test_a_deck_that_cannot_be_downloaded_is_an_error_and_its_statements_wait(tmp_path, decks_read, capsys):
    site = FakeSite()
    site.fail = {"https://images.samsung.com/is/content/samsung/assets/global/ir/docs/2018_2Q_conference_eng.pdf"}
    found = provider(tmp_path, FakeDart(DART_TIMES), site).results_announcements("005930.KS", SINCE)
    assert "2Q 2018 consolidated financial statements" not in [s[0] for s in summary(found)]
    assert "ERROR 005930.KS: 2018Q2 earnings call presentation cannot be downloaded" in capsys.readouterr().err
    site.fail = set()
    found = provider(tmp_path, FakeDart(DART_TIMES), site).results_announcements("005930.KS", SINCE)
    assert ("2Q 2018 consolidated financial statements", "2018-08-14 15:30", False, True) in summary(found)


def test_the_index_saved_before_kinds_is_read():
    index = [{"year": 2026, "quarter": 2, "published": "2026-07-30T10:00:00", "url": "s", "files": {}},
             {"year": 2026, "quarter": 3, "published": "2026-10-29T10:00:00", "url": "d", "files": {"deck": "x"}, "provisional": True}]
    migrate(index)
    assert [(e["kind"], "provisional" in e) for e in index] == [("statements", False), ("deck", False)]
    assert [role for _, role in uses(index)] == ["alone", "alone"]


@pytestmark_saved
def test_the_statements_correct_the_deck_from_their_dart_time_in_the_history(tmp_path, monkeypatch):
    """Through the parser and build_history, on saved files: the 2026Q2 deck (the real 2026Q3 one stands in for its layout) and statements."""
    index = saved_index()
    q1 = next(e for e in index if (e["year"], e["quarter"], e["kind"]) == (2026, 1, "statements"))
    q2 = next(e for e in index if (e["year"], e["quarter"], e["kind"]) == (2026, 2, "statements"))
    folder = tmp_path / "005930.KS"
    folder.mkdir()
    for e in (q1, q2):
        for name in filter(None, e["files"].values()):
            (folder / name).write_bytes((FOLDER / name).read_bytes())
    (folder / "deck.pdf").write_bytes(b"deck 2Q 2026")
    entries = [
        {**q1, "kind": "statements"},
        {"year": 2026, "quarter": 2, "kind": "deck", "published": "2026-07-30T10:00:00", "url": "https://x/deck.pdf", "files": {"deck": "deck.pdf"}},
        {**q2, "kind": "statements", "dart": DartFiling("20260814000123", "half-year report", pd.Timestamp("2026-08-14 16:54"), True).record()},
    ]
    for e in entries:
        e.pop("provisional", None)
    (folder / "index.json").write_text(json.dumps(entries))

    class Offline:
        def get_bytes(self, url, **kwargs):
            raise OSError("offline")

    deck = kifrs.Parsed("KRW", {"revenue": [74_000_000.0, 74_566_317.0, 79_140_000.0], "profit": [71_000_000.0, 4_934_034.0, 0.0], "eps": [10800.0, 737.0, 0.0],
                                "equity": [560_000_000.0]}, pd.Period("2026Q2"), True)
    monkeypatch.setattr("valuation_monitor.filings.parse_kifrs_deck", lambda title, content, bs, statements: deck)
    found = SamsungIrProvider(Offline(), tmp_path).results_announcements("005930.KS", datetime(2025, 6, 1))
    assert summary(found)[-2:] == [("2Q 2026 earnings call presentation", "2026-07-30 10:00", True, False),
                                   ("2Q 2026 consolidated financial statements", "2026-08-14 16:54", False, True)]
    market = get_market("KR")
    history = build_history([parse_announcement(f, "kifrs_statements", market) for f in found], preliminary_kind=PRELIMINARY_KINDS["kifrs_statements"])
    eps = history.quarters["eps"][pd.Period("2026Q2", freq="Q")]
    assert eps.value == 10849 and eps.available == pd.Timestamp("2026-08-15")  # filed after the 15:30 close: from the next day (the trading day is found later)
    assert eps.note == "from the report published 2026-08-14 16:54; first published as 10,800 (earnings call presentation)"
    assert eps.in_use(pd.Timestamp("2026-08-14")).value == 10800


class Site2018(FakeSite):
    """The statements of 2018Q1-Q3 and the deck of 2018Q4 (as texts, read through the deck_texts fixture)."""

    def get_bytes(self, url, **kwargs):
        self.requests.append(url)
        name = url.rsplit("/", 1)[-1]
        if "events" in url:
            return "".join(f"<li>{q}Q18 Earnings Conference Call</li><li>{d}, 10:00 a.m. KST</li>" for q, d in
                           ((1, "April 26, 2018"), (2, "July 31, 2018"), (3, "October 31, 2018"), (4, "January 31, 2019"))).encode()
        if "audited" in url:
            return " ".join(f"2018_con_quarter0{q}_{k}.pdf" for q in (1, 2, 3) for k in ("soi", "bs")).encode()
        if "earnings-release" in url:
            return b"2018_4Q_conference_eng.pdf"
        if name == "2018_4Q_conference_eng.pdf":
            return b"deck 4Q 2018"
        if name.endswith("_soi.pdf"):
            return STATEMENTS_2018[(2018, int(name[17]))][0]
        return previous_bs(240_000_000, 7_000_000)


def test_a_2018_deck_is_read_with_the_statements_of_the_earlier_quarters(tmp_path, deck_texts, monkeypatch):
    """The deck is checked when it is saved, with the same earlier statements its estimate is made from (an earlier version checked it without
    them and recorded the 2018 decks as unreadable); an index entry recorded so is read again."""
    monkeypatch.setattr(kifrs, "deck_excerpt", lambda pdf: pdf)
    dart = FakeDart({(2018, 1): "2018-05-15 16:32", (2018, 2): "2018-08-14 15:30", (2018, 3): "2018-11-14 16:03"})
    p = provider(tmp_path, dart, Site2018())
    p.now = lambda: pd.Timestamp("2019-02-10")
    found = p.results_announcements("005930.KS", SINCE)
    index = json.loads((tmp_path / "005930.KS" / "index.json").read_text(encoding="utf-8"))
    deck = next(e for e in index if e["kind"] == "deck")
    assert "unreadable" not in deck and deck["files"] == {"deck": "2018Q4_2018_4Q_conference_eng.pdf"}
    q4 = parse_announcement(found[-1], "kifrs_statements", get_market("KR"))
    assert found[-1].title == "Samsung Electronics 4Q 2018 earnings call presentation" and q4.provisional
    assert q4.values["eps"] == pytest.approx([6436.2], rel=1e-4) and q4.series_notes["eps"] == kifrs.ESTIMATE_NOTE

    deck.pop("files")
    deck["unreadable"] = f"{kifrs.MISSING_STATEMENTS} 2018Q3 needed to estimate it are not saved"
    (tmp_path / "005930.KS" / "index.json").write_text(json.dumps(index))
    (tmp_path / "005930.KS" / "2018Q4_2018_4Q_conference_eng.pdf").unlink()
    p.results_announcements("005930.KS", SINCE)
    index = json.loads((tmp_path / "005930.KS" / "index.json").read_text(encoding="utf-8"))
    assert next(e for e in index if e["kind"] == "deck")["files"] == {"deck": "2018Q4_2018_4Q_conference_eng.pdf"}  # read again and saved


# The income statement of 3Q 2026 (the text as extracted from its PDF): the non-controlling interests had a loss in the quarter, so the row is
# "Profit (loss) attributable to:" instead of "Profit attributable to:"
SOI_3Q26 = (
    "INTERIM CONSOLIDATED STATEMENTS OF PROFIT OR LOSS (In millions of Korean won and in thousands of US dollars (Note 2.3)) "
    "For the three-month periods ended September 30, For the nine-month periods ended September 30, Notes 2026 2025 2026 2025 2026 2025 2026 2025 "
    "KRW KRW USD USD KRW KRW USD USD Revenue 27 195,253,209 86,061,747 133,567,220 58,872,417 500,626,123 239,768,567 342,464,228 164,018,922 "
    "Profit for the period 75,136,138 12,225,747 51,398,515 8,363,290 193,985,871 25,565,060 132,700,270 17,488,338 "
    "Profit (loss) attributable to: Owners of the parent company 75,208,134 12,006,461 51,447,766 8,213,282 193,578,792 24,968,902 132,421,798 17,080,523 "
    "Non-controlling interests (71,996) 219,286 (49,251) 150,008 407,079 596,158 278,472 407,815 "
    "Earnings per share (in Korean won and in US dollars) 23 - Basic 11,462 1,802 7.84 1.23 29,381 3,724 20.10 2.55 "
    "- Diluted 11,260 1,801 7.70 1.23 29,012 3,723 19.85 2.55"
)
BS_3Q26 = "Total equity 614,111,577 436,320,337 Non-controlling interests 8,667,593 12,007,082"
# 1Q 2019 has both labels: the owners' row is "Profit attributable to", the row after it "Profit (loss) attributable to non-controlling interests"
SOI_1Q19_EXCERPT = (
    "Profit for the period 5,043,585 11,688,544 4,485,579 10,395,361 Profit attributable to owners of the parent 5,107,490 11,611,833 4,542,414 "
    "10,327,137 Profit (loss) attributable to non-controlling interests (63,905) 76,711 (56,835) 68,224"
)


def test_profit_attributable_to_owners_when_the_non_controlling_interests_have_a_loss(monkeypatch):
    """3Q 2026: "Profit (loss) attributable to: Owners of the parent company": the scheduled run of 2026-12-02 failed on it."""
    assert kifrs.owners_profit(SOI_3Q26) == [75208134, 12006461]
    monkeypatch.setattr(kifrs, "read_text", lambda pdf: pdf.decode())
    p = parse_kifrs("Samsung Electronics 3Q 2026", SOI_3Q26.encode(), BS_3Q26.encode())
    assert p.period == pd.Period("2026Q3") and p.quarterly
    assert p.values == {"revenue": [195253209, 86061747], "profit": [75208134, 12006461], "eps": [11462, 1802], "equity": [605443984, 424313255]}
    figures = kifrs.statement_figures("3Q 2026", SOI_3Q26.encode(), None)  # the same row where a 2018 deck's estimate reads earlier statements
    assert figures["profit"] == 75208134 and figures["total"] == 75136138 and figures["eps"] == 11462


def test_the_owners_row_is_read_before_a_profit_or_loss_row_of_the_non_controlling_interests():
    assert kifrs.owners_profit(SOI_1Q19_EXCERPT) == [5107490, 11611833]
    with pytest.raises(ValueError, match="Not found in the statements: Profit attributable to owners of the parent"):
        kifrs.owners_profit("Profit (loss) attributable to non-controlling interests (63,905) 76,711")  # never the non-controlling interests' row


@pytest.mark.skipif(not (FOLDER / "2026Q3_2026_con_quarter03_soi.pdf").exists(), reason="the 3Q 2026 statements are saved by the first scheduled update")
def test_the_saved_3q26_statements_parse():
    p = parsed(2026, 3)
    assert p.values["profit"] == [75208134, 12006461] and p.values["eps"] == [11462, 1802] and p.values["equity"] == [605443984, 424313255]
