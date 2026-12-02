"""Extract earnings data from the original earnings filings and arrange it into per-period (quarter or half year) and TTM data.

Extracted data: revenue, net profit attributable to owners (millions), basic EPS (per share), Non-IFRS/Non-GAAP basic EPS (some companies have none),
equity attributable to owners (millions), shares disclosed in the filing (millions). The filing layout differs by company, so different parse functions handle them:

  highlights (Tencent, PDF, verified on all filings since 2014)
    - Financial highlights table on page 1: revenue, net profit attributable to owners, basic EPS, Non-IFRS basic EPS.
        Quarterly format: three numbers per row: this quarter, same quarter last year, previous quarter;
        cumulative format (interim, Q3 and annual filings before mid-2016): two numbers: this year to date,
        same period last year to date.
    - Balance sheet: equity attributable to owners, for the end of this period and the end of last year. EPS note: weighted average shares.
  statements (Sunny Optical, PDF, verified on all interim and annual filings since 2014)
    - Consolidated income statement: revenue, net profit attributable to owners, basic EPS (unit "RMB cents"), each with two numbers:
      this period to date, same period last year to date; amounts are in thousands and converted to millions when read.
    - Balance sheet: same as above. EPS note: weighted average shares.
  travelsky_statements (TravelSky, PDF; IFRS until the 2020 interim results, CASBE from the 2020 annual results) is in travelsky.py.
  press_release (JD, Alibaba, PDD; HTML) is in press_release.py; us_press_release and us_gaap_statements (Meta, Cognizant, Dynatrace, Sea, ASML) in us_release.py;
  ifrs_statements (XP, HTML) in ifrs.py; sap_ifrs (SAP, HTML) in sap_ifrs.py; kifrs_statements (Samsung, PDF) in kifrs.py;
  cn_report (Hikvision, Glodon, PDF) in cn_report.py; tifrs_statements (Advantech, PDF) in tifrs.py; tesla_update (Tesla's Update decks, and the Form 10-Q or 10-K of a quarter whose deck has
  its statements as page images only) in tesla_update.py; jp_tanshin (SHIFT's Japanese Kessan Tanshin, PDF) in jp_tanshin.py; cvm_statements (TOTVS, extracts of the statements delivered to
  Brazil's CVM, JSON) in cvm_statements.py;
  baidu_release (Baidu's 6-K press releases, HTML) in baidu_release.py;
  skhynix_statements (SK Hynix's English statements and earnings presentations, PDF) in skhynix.py. These parse
  functions return the common Parsed (see parsed.py).

A company may publish results every quarter (4 periods a year) or only interim and annual (2 periods a year; the second half is obtained as full year minus first half).
The number of periods is inferred from the existing filings, and the TTM is the sum of the periods in the last year (4 quarters or 2 half years).

The same value appears in several filings (this period, the next period's sequential comparison, next year's year-over-year comparison, the balance sheet's end of last year),
and the program compares them one by one; on disagreement the first published value is used and a notice is given.

Shares: the number disclosed in the filing is used (the basic EPS weighted average shares; period-end total shares for A-shares); where Q4 only discloses the full year (Sea's Q2 and Q3 only the year to date) it is derived by day-weighting;
only if none is disclosed is it implied as "net profit attributable to owners / basic EPS" of the period. The data available after each filing and how it is calculated are in _ttm_row and audit.py.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field, replace

import pandas as pd
from pypdf import PdfReader

from valuation_monitor.market_calendar import HK, Market, effective_trading_day, get_market
from valuation_monitor.cn_report import parse_cn_express, parse_cn_report
from valuation_monitor.cvm_statements import parse_cvm_statements
from valuation_monitor.audit import DILUTED_SHARES_LABEL, Component, num, shares_formula, split_notes, sum_formula
from valuation_monitor.baidu_release import parse_baidu_filing
from valuation_monitor.ifrs import parse_ifrs_statements
from valuation_monitor.jp_tanshin import parse_jp_tanshin
from valuation_monitor.nse_indas import is_press_release as nse_is_press_release, parse_press_release as parse_nse_press_release
from valuation_monitor.nse_indas import parse_press_release_results as parse_nse_press_release_results, parse_statement as parse_nse_statement
from valuation_monitor.nse_indas import parse_xbrl as parse_nse_xbrl, title_period as nse_title_period
from valuation_monitor.kifrs import parse_kifrs, parse_kifrs_deck
from valuation_monitor.press_release import parse_press_release
from valuation_monitor.release_eps import parse_adjusted_eps_release
from valuation_monitor.sap_ifrs import parse_sap_statement
from valuation_monitor.skhynix import parse_deck as parse_skhynix_deck, parse_report as parse_skhynix_report
from valuation_monitor.tesla_update import parse_tesla_filing
from valuation_monitor.tifrs import parse_tifrs
from valuation_monitor.tsmc_release import CURRENCY as TSMC_CURRENCY, EQUITY_NOTE as TSMC_EQUITY_NOTE, STATEMENTS_EQUITY_NOTE as TSMC_STATEMENTS_EQUITY_NOTE
from valuation_monitor.tsmc_release import STATEMENTS_NOTE as TSMC_STATEMENTS_NOTE, parse_release as parse_tsmc_release, parse_slides as parse_tsmc_slides
from valuation_monitor.tsmc_release import parse_statements as parse_tsmc_statements
from valuation_monitor.infosys import IMPLIED_SHARES_NOTE as INFOSYS_IMPLIED_SHARES_NOTE, STATEMENTS_NOTE as INFOSYS_STATEMENTS_NOTE
from valuation_monitor.infosys import parse_release as parse_infosys_release, parse_statements as parse_infosys_statements
from valuation_monitor.travelsky import parse_travelsky_statements
from valuation_monitor.us_release import parse_us_release
from valuation_monitor.providers.base import Filing

MONTH_TO_QUARTER = {"MARCH": 1, "JUNE": 2, "SEPTEMBER": 3, "DECEMBER": 4}
PERIOD_RE = re.compile(r"ENDED (\d{1,2}) (MARCH|JUNE|SEPTEMBER|DECEMBER) (\d{4})", re.I)
PERIOD_MONTH_FIRST_RE = re.compile(r"ENDED (MARCH|JUNE|SEPTEMBER|DECEMBER) (\d{1,2}), (\d{4})", re.I)  # TravelSky: "ENDED JUNE 30, 2026"; only read when PERIOD_RE finds nothing
EPS_RE = re.compile(
    r"(?P<non_ifrs>Non-IFRS |Non-GAAP )?EPS[\s()\d]*\((?P<ccy>[A-Z]{3}) per share\)[\s*]*\S?[–-] ?basic (?P<body>.*?)\S?[–-] ?diluted"
)
NUMBER_RE = re.compile(r"\(?\d+\.\d+\)?")
# Labels of the amount rows in the highlights table: only count when followed by a number (possibly with a footnote marker), to avoid matching the same words in the body text
REVENUE_RE = re.compile(r"\bRevenues? (?=[(*\d])")
PROFIT_RE = re.compile(r"(?<!IFRS )(?<!GAAP )Profit attributable to (?:the Company.s )?equity holders of the Company (?=[(*\d])")
EQUITY_RE = re.compile(
    r"EQUITY Equity attributable to (?:the Company.s )?equity holders(?: of the Company)?(?P<body>.*?)Non-controlling interests"
)
AMOUNT_RE = re.compile(r"\(?\d{1,3}(?:,\d{3})*(?:\.\d+)?\)?")
FOOTNOTE_RE = re.compile(r"\(\d\)|\*+")
CURRENCY_CODES = {"RMB": "CNY", "HK$": "HKD", "HKD": "HKD", "US$": "USD", "USD": "USD"}  # spelling in the filing -> ISO currency code

# Tencent: weighted average shares row in the EPS note (millions), two numbers each for three months and cumulative: this period, same period last year
WA_SHARES_RE = re.compile(
    r"Weighted average number of ordinary shares in issue(?: excluding [^()]*?)?(?:\s*\([^)]*\))*\s*((?:[\d,]+(?:\.\d+)?\s+){1,4})(?=[A-Z])", re.I
)
# Sunny: weighted average shares row in the EPS note (thousands), this period to date, same period last year to date
WA_SHARES_STMT_RE = re.compile(
    r"Weighted average number of ordinary shares for the purpose of basic earnings per share(?: \(Note\))? (?P<a>[\d,]+) (?P<b>[\d,]+)", re.I
)

# statements layout: rows in the consolidated income statement and balance sheet
AMT = r"\(?\d{1,3}(?:,\d{3})*(?:\.\d+)?\)?(?![\d,])"  # amounts with thousands separators; note numbers such as "3," do not count
NOTE = r"\d{1,2}[A-Za-z]?(?:, ?\d{1,2}[A-Za-z]?)*"  # note numbers: 3, 3A, 3, 4, 3,4
OWNERS = r"(?:owners|equity holders|shareholders) of the Company"
REVENUE_STMT_RE = re.compile(rf"\bRevenue (?:{NOTE} )?(?P<a>{AMT}) (?P<b>{AMT})")
PROFIT_STMT_RE = re.compile(rf"attributable to:? {OWNERS} (?P<a>{AMT}) (?P<b>{AMT})", re.I)
EQUITY_STMT_RE = re.compile(rf"Equity attributable to {OWNERS} (?P<a>{AMT}) (?P<b>{AMT})", re.I)
EPS_STMT_RE = re.compile(
    rf"Earnings per share\s*[–-]\s*Basic \((?P<ccy>RMB|HK\$|HKD|US\$|USD)(?P<cents> cents)?\) (?:{NOTE} )?(?P<a>\(?-?[\d.]+\)?) (?P<b>\(?-?[\d.]+\)?)",
    re.I,
)
# Labels before the net profit row. The total comprehensive income row is written exactly like the net profit row, so they can only be told apart by the label
PROFIT_LABEL_RE = re.compile(r"\bprofit(?: \(loss\))? for the (?:period|year)\s*$", re.I)
UNIT_RE = re.compile(r"RMB\W{0,2}(?P<unit>000|million)", re.I)  # amount unit in the header: RMB’000 or RMB million

PER_SHARE = ("eps", "non_ifrs_eps")  # per-share data, which must be adjusted for splits
AMOUNTS = ("revenue", "profit")  # amounts (millions)
FLOWS = PER_SHARE + AMOUNTS  # period data: can be split into quarters and summed into the TTM
BALANCES = ("equity",)  # point-in-time data (millions)
SHARE_COUNTS = ("wa_shares",)  # weighted average shares used for basic EPS as disclosed in the filing (millions; millions of ADS for ADRs), multiplied by the split ratio on a split
SERIES = FLOWS + BALANCES + SHARE_COUNTS
SERIES_LABELS = {
    "eps": "EPS",
    "non_ifrs_eps": "Non-IFRS EPS",
    "revenue": "Revenue",
    "profit": "Net profit attributable to owners",
    "equity": "Equity attributable to owners",
    "wa_shares": "Weighted average shares",
}
PARSER_VERSIONS = {"highlights": 5, "statements": 3, "press_release": 5, "us_press_release": 9, "us_gaap_statements": 5, "ifrs_statements": 1, "sap_ifrs": 2, "kifrs_statements": 7, "cn_report": 9, "tesla_update": 1, "jp_tanshin": 1, "travelsky_statements": 1, "tifrs_statements": 2, "cvm_statements": 1, "tsmc_release": 1, "baidu_release": 1, "skhynix_statements": 3, "infosys_ifrs": 1, "nse_indas": 1}  # add 1 when the parsing rules change; saved parse results are then re-parsed automatically
SUPPLEMENT_FORMAT = "adjusted_eps_release"  # the layout of a supplementary document (XP's press release, see release_eps.py); its parse results carry their own version
SUPPLEMENT_PARSER_VERSION = 1  # add 1 when the rules of release_eps.py change (or those of tsmc_release.parse_slides, which reads TSMC's supplementary slides); and of infosys.parse_statements (Infosys's IFRS statements)
SUPPLEMENT_SERIES = ("non_ifrs_eps", "equity")  # what a supplementary document may add: XP's press release its Non-GAAP EPS, TSMC's slides (until 2019) the equity
# A supplementary document that repeats the figures of its quarter (Infosys's IFRS statements, 4-7 days after its press release): it adds what the
# filing lacks (the weighted average shares) and replaces a figure that differs, both from its own publication time (see build_history)
SUPPLEMENT_RESTATED_SERIES = ("revenue", "profit", "eps")  # the series that mark such a supplement; its equity and shares are then treated alike
SHARES_IMPLIED_NOTES: tuple[str, ...] = (INFOSYS_IMPLIED_SHARES_NOTE,)  # filing notes that say the shares are implied until a supplement brings them
SUPPLEMENT_TABLE = "supplement"  # the "table" of a supplementary document's parse result in the stored announcements
CORRECTION_TABLE_SUFFIX = " correction"  # the "table" of a correction's parse result: "cumulative correction" or "quarterly correction"
PER_SHARE_TOLERANCE = 0.005  # allowed difference of the same value between filings: per-share data (rounding, subtraction of cumulative figures)
PER_SHARE_RELATIVE_TOLERANCE = 5e-4
AMOUNT_TOLERANCE = 0.001  # amounts: relative difference
SHARES_CHANGE_LIMIT = 0.05  # notice when the implied shares change by more than 5% between adjacent quarters (possible extraction error)

# Column order of the downloaded TTM file: filing information first, then the raw data of each period -> TTM total -> formula -> per-share data
TTM_FRAME_ORDER = [
    "report_date", "published", "available_date", "effective_date", "provisional",
    *[f"period_{k}" for k in range(1, 5)],
    *[f"eps_{k}" for k in range(1, 5)], "eps_ttm", "eps_ttm_formula",
    *[f"non_ifrs_eps_{k}" for k in range(1, 5)], "non_ifrs_eps_ttm", "non_ifrs_eps_ttm_formula",
    *[f"revenue_{k}" for k in range(1, 5)], "revenue_ttm", "revenue_ttm_formula",
    "profit_latest", "eps_latest", "shares", "shares_source", "shares_implied", "shares_formula",
    "revenue_per_share_ttm", "revenue_per_share_formula",
    "equity", "book_value_per_share", "book_value_per_share_formula", "split_note", "published_note",
]
TTM_COLUMNS = [
    "report_date", "published", "available_date",
    "eps_ttm", "non_ifrs_eps_ttm", "revenue_ttm", "shares",
    "revenue_per_share_ttm", "equity", "book_value_per_share",
]


PROVISIONAL_NOTES = {
    "KR": "comes from the earnings call presentation (before the external review; revenue and net profit are only precise to KRW 0.01 or 0.1 trillion, equity is an estimate, and the presentations of 2018 have no net profit attributable to the owners and no EPS); it is replaced automatically by the figures of the English financial statements, from the time the Korean statements are filed on DART",
    "CN": "comes from the express report (not audited by the accounting firm, so it may differ slightly from the final report numbers); it is replaced automatically when the report is out",
    "*": "is preliminary and is replaced automatically when the official report is out",
}
PRELIMINARY_KINDS = {"cn_report": "express report", "skhynix_statements": "earnings presentation", "kifrs_statements": "earnings call presentation", "nse_indas": "results statement or press release"}  # layouts whose corrections can be the exact figures after a provisional filing: what that filing is called ("first published as X (express report)")
PROVISIONAL_FORMAT_NOTES = {  # a layout whose preliminary data differs from that of the other stocks of its market; used instead of PROVISIONAL_NOTES
    "nse_indas": "comes from the results statement filed with NSE (PDF) or from the press release of the results (its statement of profit and loss); it is replaced automatically by the figures of the Ind AS XBRL of the same results, from the time NSE published the XBRL",
    "skhynix_statements": "comes from the earnings presentation (before the auditors' review; revenue, net profit and equity in KRW billions, net profit and equity including non-controlling interests); it is replaced automatically by the figures of the English report, from the time the Korean statements are filed on DART",
}


def tolerance(series: str, value: float) -> float:
    if series in PER_SHARE:  # per-share data is rounded to the cent or the unit, e.g. Samsung's EPS is a whole KRW figure and a split adjustment leaves a fraction
        return max(PER_SHARE_TOLERANCE, abs(value) * PER_SHARE_RELATIVE_TOLERANCE)
    return max(1.0, abs(value) * AMOUNT_TOLERANCE)


@dataclass
class Announcement:
    period: pd.Period  # reporting quarter of this filing, e.g. 2026Q2
    published: pd.Timestamp  # publication time (Hong Kong time)
    url: str
    currency: str
    is_quarterly_table: bool  # True: the highlights table has single-quarter data; False: year-to-date cumulative data
    values: dict[str, list[float]]  # series -> values of the row (equity: end of this period, end of last year)
    market: str = "HK"  # listing market, decides the closing time
    provisional: bool = False  # preliminary data, replaced when the official report is out
    shares_basis: str = ""  # period the disclosed weighted average shares refer to: empty means this period, "full year" means the full-year figure is disclosed (Q4), "year to date" the six or nine months (Sea)
    shares_label: str = "basic EPS weighted average shares"  # what kind of share count the filing discloses (A-share companies disclose the period-end total shares)
    note: str = ""  # explanation of the publication time etc.
    series_notes: dict[str, str] = field(default_factory=dict)  # series -> note on its figures in this filing (Parsed.notes), carried to each period value
    per_share_factors: tuple[float, float] = (1.0, 1.0)  # set by adjust_for_splits: what per-share figures were divided by (this and the previous period; prior year)
    supplement: bool = False  # a supplementary document of the results (XP's press release; TSMC's slides): it only adds its Non-GAAP EPS (the equity) for its own quarter, see build_history
    correction: bool = False  # a corrected reissue of an earlier filing of the same period: its figures replace the original's from its own publication on, see build_history

    @property
    def available(self) -> pd.Timestamp:
        """The date of the first closing price that can use this filing."""
        return get_market(self.market).available_date(self.published)


@dataclass
class Observation:
    value: float
    url: str
    derived: bool  # whether obtained by subtracting cumulative figures


@dataclass
class QuarterValue:
    value: float
    available: pd.Timestamp
    published: pd.Timestamp  # publication time of the earliest filing that published this value
    observations: list[Observation] = field(default_factory=list)
    factor: float = 1.0  # what the filing's figure was divided by for splits (per-share data), to show the original figure
    note: str = ""  # the note of the filing that first published this value (Announcement.series_notes), shown with the TTM formulas
    replaced: QuarterValue | None = None  # the value a correction replaced (in use until this one is available), for asking what was in use on an earlier day

    def in_use(self, day: pd.Timestamp) -> QuarterValue:
        """The value in use on this day: this one, or the one it replaced if this one was not available yet."""
        q = self
        while q.replaced is not None and q.available > day:
            q = q.replaced
        return q

    @property
    def max_deviation(self) -> float:
        return max(abs(o.value - self.value) for o in self.observations)


def parse_period(title: str) -> pd.Period:
    if m := PERIOD_RE.search(title):
        return pd.Period(year=int(m.group(3)), quarter=MONTH_TO_QUARTER[m.group(2).upper()], freq="Q")
    if m := PERIOD_MONTH_FIRST_RE.search(title):
        return pd.Period(year=int(m.group(3)), quarter=MONTH_TO_QUARTER[m.group(1).upper()], freq="Q")
    raise ValueError(f"Cannot tell the reporting period from the title: {title}")


def period_label(p: pd.Period, periods_per_year: int, fiscal_year_end: int = 12) -> str:
    """Display name of a period: 2025Q4 for quarterly reporters, 2025H2 for half-yearly reporters.

    A company whose fiscal year ends in another month (fiscal_year_end, 1-12) is shown with its own fiscal labels, FY2025Q1, where
    the fiscal year is named after the calendar year it ends in (Alibaba's FY2025 ends in March 2025, Microsoft's in June 2025).
    Inside the program periods stay calendar quarters (`p`): a fiscal quarter is kept under the calendar quarter of its end, or of
    its end minus 45 days when it ends a few weeks after a calendar quarter (NVIDIA's FY2025Q1 ended 2024-04-28: calendar 2024Q1).
    Either way the fiscal quarter shares two of its three months with `p`, so it is the fiscal quarter that holds the middle month
    of `p`, whatever month the fiscal year ends in.
    """
    if fiscal_year_end == 12:
        if periods_per_year == 4:
            return str(p)
        if periods_per_year == 2:
            return f"{p.year}H{p.quarter // 2}"
        return f"{p.year}FY"
    month = p.end_time.month - 1  # the middle month of the calendar quarter
    months = (month - fiscal_year_end - 1) % 12 + 1  # months of the fiscal year up to the end of that month
    year = p.year + (month > fiscal_year_end)
    if periods_per_year == 4:
        return f"FY{year}Q{(months + 2) // 3}"
    if periods_per_year == 2:
        return f"FY{year}H{(months + 5) // 6}"
    return f"FY{year}"


def to_number(token: str) -> float:
    value = float(token.strip("()").replace(",", ""))
    return -value if token.startswith("(") else value


def amounts_after(text: str, start: int, count: int) -> list[float]:
    """Take `count` amounts in turn from `start` (skipping percentages, footnote markers, etc.)."""
    out = []
    for token in text[start:].split():
        if AMOUNT_RE.fullmatch(token) and not FOOTNOTE_RE.fullmatch(token):
            out.append(to_number(token))
            if len(out) == count:
                break
    return out


class Pages:
    """Extract the text of the PDF pages on demand (whitespace collapsed to single spaces); pages not needed are not extracted."""

    def __init__(self, pdf: bytes):
        self._pages = PdfReader(io.BytesIO(pdf)).pages
        self._text: dict[int, str] = {}

    def __len__(self) -> int:
        return len(self._pages)

    def __getitem__(self, i: int) -> str:
        if i not in self._text:
            self._text[i] = " ".join((self._pages[i].extract_text() or "").split())
        return self._text[i]


def parse_summary_table(text: str) -> tuple[str, dict[str, list[float]]]:
    """From the highlights table on page 1 extract EPS, Non-IFRS EPS, revenue and net profit attributable to owners; returns (currency, values of each row)."""
    text = " ".join(text.split())
    values: dict[str, list[float]] = {}
    currency = None
    for m in EPS_RE.finditer(text):
        key = "non_ifrs_eps" if m.group("non_ifrs") else "eps"
        if key in values:
            continue
        values[key] = [to_number(t) for t in m.group("body").split() if NUMBER_RE.fullmatch(t)]
        currency = currency or CURRENCY_CODES.get(m.group("ccy"), m.group("ccy"))
    if "eps" not in values:
        raise ValueError("The EPS row was not found")

    count = len(values["eps"])
    for key, pattern in (("revenue", REVENUE_RE), ("profit", PROFIT_RE)):
        m = pattern.search(text)
        if m:
            values[key] = amounts_after(text, m.end(), count)
    return currency, values


def parse_equity(text: str) -> list[float] | None:
    """From the balance sheet extract equity attributable to owners (end of this period, end of last year)."""
    m = EQUITY_RE.search(" ".join(text.split()))
    if not m:
        return None
    tokens = [t for t in m.group("body").split() if AMOUNT_RE.fullmatch(t)]
    return [to_number(t) for t in tokens[-2:]] if len(tokens) >= 2 else None


def parse_highlights(pages: Pages) -> tuple[str, dict[str, list[float]]]:
    """Highlights table on page 1 + balance sheet (Tencent)."""
    currency, values = parse_summary_table(pages[0])
    for i in range(1, len(pages)):
        equity = parse_equity(pages[i])
        if equity:
            values["equity"] = equity
            break
    for i in range(len(pages)):
        if m := WA_SHARES_RE.search(" ".join(pages[i].split()) + " "):
            values["wa_shares"] = [to_number(t) for t in m.group(1).split()]  # keep all values first; parse_announcement picks the two of the matching period
            break
    return currency, values


def first_profit_match(text: str) -> re.Match | None:
    """Net profit attributable to owners row: only the one immediately preceded by the "Profit for the period/year" label counts."""
    for m in PROFIT_STMT_RE.finditer(text):
        if PROFIT_LABEL_RE.search(text[max(0, m.start() - 45) : m.start()]):
            return m
    return None


def parse_statements(pages: Pages) -> tuple[str, dict[str, list[float]]]:
    """Consolidated income statement and balance sheet (Sunny Optical). Amounts are converted to millions, EPS to yuan.

    In the income statement, next to the net profit attributable to owners there is a "total comprehensive income" row written the same way, and in the balance sheet
    "equity attributable to owners" ends with the same words. So net profit must be inside the income statement area (after the revenue row, before the EPS row)
    and be preceded by the label "Profit for the period/year". If it is not found an error is raised; another row is never taken by mistake.
    """
    start = next((i for i in range(len(pages)) if REVENUE_STMT_RE.search(" ".join(pages[i].split()))), None)
    if start is None:
        raise ValueError("The consolidated income statement was not found")

    values: dict[str, list[float]] = {}
    currency = None
    scale = None  # factor converting amounts to millions

    def amounts(m: re.Match) -> list[float]:
        if scale is None:
            raise ValueError("Cannot find the unit of the amounts")
        return [to_number(m.group("a")) * scale, to_number(m.group("b")) * scale]

    for i in range(start, len(pages)):
        text = " ".join(pages[i].split())
        unit = UNIT_RE.search(text)
        if unit:  # unit in the table header; when the balance sheet spans pages, later pages reuse the earlier unit
            scale = 0.001 if unit.group("unit") == "000" else 1.0

        eps_match = EPS_STMT_RE.search(text) if "eps" not in values else None
        if "revenue" not in values and (m := REVENUE_STMT_RE.search(text)):
            values["revenue"] = amounts(m)
        if "profit" not in values and "eps" not in values:  # only look before the EPS row
            if m := first_profit_match(text[: eps_match.start()] if eps_match else text):
                values["profit"] = amounts(m)
        if eps_match:
            per_unit = 0.01 if eps_match.group("cents") else 1.0
            values["eps"] = [to_number(eps_match.group("a")) * per_unit, to_number(eps_match.group("b")) * per_unit]
            currency = CURRENCY_CODES[eps_match.group("ccy").upper()]
        if "equity" not in values and "eps" in values and (m := EQUITY_STMT_RE.search(text)):
            values["equity"] = amounts(m)  # the balance sheet comes after the income statement
        if {"revenue", "profit", "equity", "eps"} <= values.keys():
            break
    missing = {"revenue", "profit", "equity", "eps"} - values.keys()
    if missing:
        raise ValueError(f"Not found: {sorted(missing)}")
    for i in range(len(pages)):
        if m := WA_SHARES_STMT_RE.search(" ".join(pages[i].split())):
            values["wa_shares"] = [to_number(m.group("a")) / 1000, to_number(m.group("b")) / 1000]  # thousands of shares -> millions
            break
    return currency, values


FORMATS = {"highlights": parse_highlights, "statements": parse_statements, "travelsky_statements": parse_travelsky_statements}  # HKEX PDF announcements; travelsky_statements also returns series notes
FILING_FORMATS = {*FORMATS, "press_release", "us_press_release", "us_gaap_statements", "ifrs_statements", "sap_ifrs", "kifrs_statements", "cn_report", "tesla_update", "jp_tanshin", "tifrs_statements", "cvm_statements", "tsmc_release", "baidu_release", "skhynix_statements", "infosys_ifrs", "nse_indas"}  # plus US HTML press releases (6-K of JD; 8-K of US companies), IFRS statements (6-K of XP and SAP), Samsung English financial statements, A-share reports and Tesla's Update decks; Advantech's Taiwan-IFRS statements; the statements Brazilian companies deliver to CVM (TOTVS); TSMC's earnings releases and slides; Infosys's IFRS USD press releases and statements


def previous_title(title: str) -> str:
    """The title of the report of the quarter before that of an SK Hynix presentation ("SK Hynix 2022 Q4 earnings presentation" -> "SK Hynix 2022 Q3 consolidated financial statements")."""
    m = re.search(r"(20\d\d) Q([1-4])", title)
    year, quarter = (int(m.group(1)) - 1, 4) if m.group(2) == "1" else (int(m.group(1)), int(m.group(2)) - 1)
    return f"SK Hynix {year} Q{quarter} consolidated financial statements"


def deck_statements(attachments: dict[str, bytes]) -> dict[tuple[int, int], tuple[bytes, bytes | None]]:
    """The statements of earlier quarters attached to a Samsung deck ("soi 2017Q4", "note 2017Q4"; see providers/samsung.py): {(year, quarter): (soi, note)}."""
    out = {}
    for key, content in attachments.items():
        if key.startswith("soi "):
            year, quarter = int(key[4:8]), int(key[9])
            out[(year, quarter)] = (content, attachments.get(f"note {key[4:]}"))
    return out


def parse_announcement(filing: Filing, fmt: str = "highlights", market: Market = HK, non_gaap: str | None = None) -> Announcement:
    """Parse one earnings filing; values stay as in the filing (amounts converted to millions, EPS to yuan; not adjusted for splits).

    non_gaap is the EPS basis of the stock's Non-GAAP PE, None without one; only the us_press_release and tesla_update layouts use it (see parse_us_release, parse_tesla_update)."""
    if filing.supplement and fmt == "tsmc_release":  # TSMC's slides in a 6-K of their own (until 2019) or its consolidated statements: only the equity is read
        statements = filing.note == TSMC_STATEMENTS_NOTE
        balance = parse_tsmc_statements(filing.content) if statements else parse_tsmc_slides(filing.content)
        if balance is None:
            raise ValueError(f"{filing.url}: the slides have no text balance sheet")
        return Announcement(
            balance[0], filing.published, filing.url, TSMC_CURRENCY, True, {"equity": [balance[1]]}, market.key, note=filing.note, supplement=True,
            series_notes={"equity": TSMC_STATEMENTS_EQUITY_NOTE if statements else TSMC_EQUITY_NOTE},
        )
    if filing.supplement and fmt == "infosys_ifrs":  # Infosys's IFRS statements: its quarter's figures again, with the weighted average shares
        parsed = parse_infosys_statements(filing.content)
        values = {k: v[:1] for k, v in parsed.values.items()}  # its own quarter only
        return Announcement(
            parsed.period, filing.published, filing.url, parsed.currency, True, values, market.key, note=filing.note or INFOSYS_STATEMENTS_NOTE,
            supplement=True, series_notes=dict(parsed.notes or {}),
        )
    if filing.supplement and fmt == "nse_indas":  # TCS's press release: only the equity at the end of its quarter (its Ind AS balance sheet)
        parsed = parse_nse_press_release(filing.content, nse_title_period(filing.title))
        return Announcement(
            parsed.period, filing.published, filing.url, parsed.currency, True, parsed.values, market.key, note=filing.note,
            supplement=True, series_notes=dict(parsed.notes or {}),
        )
    if filing.supplement:  # a supplementary document whatever the layout of the main filings: only its Non-GAAP EPS is read
        parsed = parse_adjusted_eps_release(filing.content)
        return Announcement(parsed.period, filing.published, filing.url, parsed.currency, True, parsed.values, market.key, note=filing.note, supplement=True)
    if fmt == "cn_report":  # A-shares: periodic report or express report (preliminary)
        parsed = parse_cn_express(filing.title, filing.content) if "express" in filing.title else parse_cn_report(filing.title, filing.content)
        return Announcement(
            parsed.period, filing.published, filing.url, parsed.currency, parsed.quarterly, parsed.values, market.key,
            filing.provisional, "", PERIOD_END_SHARES, filing.note, correction=filing.correction,
        )
    if fmt == "jp_tanshin":  # Japan: Kessan Tanshin (year to date after the first quarter), or a correction of one
        parsed = parse_jp_tanshin(filing.title, filing.content)
        return Announcement(
            parsed.period, filing.published, filing.url, parsed.currency, parsed.quarterly, parsed.values, market.key,
            filing.provisional, "", PERIOD_END_SHARES, filing.note, correction=filing.correction,
        )
    if fmt == "skhynix_statements":  # SK Hynix: review or audit report, or earnings presentation; keeps the explanation of the publication time
        if "presentation" in filing.title:
            parsed = parse_skhynix_deck(filing.title, filing.content)
            if "equity" not in parsed.values and (previous := filing.attachments.get("previous_report")):  # its equity is estimated (skhynix.estimate_equity)
                parsed = parse_skhynix_deck(filing.title, filing.content, parse_skhynix_report(previous_title(filing.title), previous).values["equity"][0])
        else:
            parsed = parse_skhynix_report(filing.title, filing.content)
        return Announcement(
            parsed.period, filing.published, filing.url, parsed.currency, parsed.quarterly, parsed.values, market.key,
            filing.provisional, "" if parsed.quarterly else "full year", note=filing.note, series_notes=dict(parsed.notes or {}),
            correction=filing.correction,
        )
    if fmt == "nse_indas":  # India: the results statement filed with NSE (PDF), the Ind AS XBRL of the same results, or the press release (its P&L)
        if filing.content.lstrip()[:1] == b"<":
            parsed = parse_nse_xbrl(filing.content)
        elif nse_is_press_release(filing.title):
            parsed = parse_nse_press_release_results(filing.content, nse_title_period(filing.title))
        else:
            parsed = parse_nse_statement(filing.content, nse_title_period(filing.title))
        return Announcement(
            parsed.period, filing.published, filing.url, parsed.currency, parsed.quarterly, parsed.values, market.key,
            filing.provisional, "", PERIOD_END_SHARES, filing.note, correction=filing.correction,
        )
    if fmt == "cvm_statements":  # Brazil: ITR (single quarters) and DFP (the year) delivered to CVM, or a later version of one
        parsed = parse_cvm_statements(filing.content)
        return Announcement(
            parsed.period, filing.published, filing.url, parsed.currency, parsed.quarterly, parsed.values, market.key,
            filing.provisional, "", PERIOD_END_SHARES, filing.note, series_notes=dict(parsed.notes or {}),
            correction=filing.correction,
        )
    if fmt in ("press_release", "us_press_release", "us_gaap_statements", "ifrs_statements", "sap_ifrs", "kifrs_statements", "tesla_update", "tifrs_statements", "tsmc_release", "baidu_release", "infosys_ifrs"):  # the parse result carries its own reporting period and whether it is a single quarter
        if fmt == "tesla_update":
            parsed = parse_tesla_filing(filing, non_gaap)
        elif fmt == "press_release":
            parsed = parse_press_release(filing.content, non_gaap)
        elif fmt == "us_press_release":
            parsed = parse_us_release(filing.content, non_gaap)
        elif fmt == "us_gaap_statements":
            parsed = parse_us_release(filing.content)
        elif fmt == "ifrs_statements":
            parsed = parse_ifrs_statements(filing.content)
        elif fmt == "sap_ifrs":
            parsed = parse_sap_statement(filing.content)
        elif fmt == "tifrs_statements":
            parsed = parse_tifrs(filing.title, filing.content)
        elif fmt == "tsmc_release":
            parsed = parse_tsmc_release(filing.content, filing.attachments.get("slides"))
        elif fmt == "baidu_release":
            parsed = parse_baidu_filing(filing.url, filing.content)
        elif fmt == "infosys_ifrs":
            parsed = parse_infosys_release(filing.content)
        elif filing.provisional:
            parsed = parse_kifrs_deck(filing.title, filing.content, filing.attachments["previous_bs"], deck_statements(filing.attachments))
        else:
            parsed = parse_kifrs(filing.title, filing.content, filing.attachments["bs"], filing.attachments.get("note"))
        basis = "" if parsed.quarterly else "full year" if parsed.period.quarter == 4 else YEAR_TO_DATE  # Sea's second- and third-quarter releases: six and nine months
        announcement = Announcement(
            parsed.period, filing.published, filing.url, parsed.currency, parsed.quarterly, parsed.values, market.key,
            filing.provisional, basis, note=filing.note, series_notes=dict(parsed.notes or {}), correction=filing.correction,
        )
        if fmt == "tsmc_release":  # TSMC discloses diluted EPS only, with the diluted weighted average shares
            announcement.shares_label = DILUTED_SHARES_LABEL
        if fmt == "infosys_ifrs" and "wa_shares" not in parsed.values:  # the press release has no share count (since July 2020, and three before)
            announcement.note = "; ".join(x for x in (filing.note, INFOSYS_IMPLIED_SHARES_NOTE) if x)
        return announcement
    period = parse_period(filing.title)
    currency, values, *notes = FORMATS[fmt](Pages(filing.content))  # (currency, values) or, for travelsky_statements, (currency, values, series notes)
    shares = values.pop("wa_shares", None)
    counts = {len(values[k]) for k in FLOWS if k in values}
    if counts == {3}:
        quarterly = True
    elif counts == {2}:
        quarterly = period.quarter == 1  # the "cumulative" figure of a Q1 filing is the single quarter
    else:
        raise ValueError(f"{filing.url}: unexpected number of values per row: {values}")
    basis = ""
    if shares is not None:
        # Tencent's note has two numbers each for three months and cumulative (this period, same period last year): take the three-month ones, matching this quarter;
        # only two numbers means Q1 (three months) or the full year (the Q4 filing does not list Q4 shares separately)
        basis = "full year" if period.quarter == 4 and (len(shares) == 2 or fmt == "statements") else ""
        values["wa_shares"] = shares[:2]
    return Announcement(period, filing.published, filing.url, currency, quarterly, values, market.key, False, basis, note=filing.note, series_notes=dict(notes[0]) if notes else {})


PERIOD_END_SHARES = "period-end total shares"
YEAR_TO_DATE = "year to date"  # shares basis of a year-to-date filing before the fourth quarter
PRIOR_BASIS_TOLERANCE = 0.05  # relative: a prior-year EPS vs the earlier filing's figure for that period (both rounded the same way)
CURRENT_BASIS_TOLERANCE = 0.15  # relative: net profit / EPS vs the filing's share count (period-end shares differ from the weighted average)


def split_factor(after: pd.Timestamp, splits: pd.Series) -> float:
    """The product of the splits that took effect after this time: what a per-share figure on the share basis of that time
    must be divided by (and a share count multiplied by) to be on the current basis of the split-adjusted prices."""
    if splits.empty:
        return 1.0
    later = splits[splits.index > after.normalize()]
    return float(later.prod()) if len(later) else 1.0


def _snap(needed: float, candidates: set[float], usual: float, tolerance: float) -> float:
    """The candidate factor closest to what the evidence needs; the usual one unless another fits clearly better."""
    best = min(candidates, key=lambda c: abs(c / needed - 1))
    if best == usual or abs(best / needed - 1) > tolerance or abs(best / needed - 1) >= abs(usual / needed - 1):
        return usual
    return best


def per_share_basis(a: Announcement, earlier: list[Announcement], splits: pd.Series, shares_factor: float) -> tuple[float, float, str]:
    """The split factors for the per-share figures of a filing: (this period and the previous period, the prior-year column), and a note when one is not the usual.

    Usually per-share figures are on the share basis of the filing's publication (accounting standards restate EPS for splits
    before the report is issued). When a split took effect during the period the filing covers or before it was published,
    the filing's own figures decide, column by column, using only what was published by then:
      this period     profit / EPS gives the shares the EPS was computed on; they must match the filing's share count
                      (Zhongji Innolight's 2024 half-year report: 2,358 / 3.03 = 778 million shares, before the June 2024
                      bonus issue, while its share count is 1,121 million, after it)
      prior year      the figure must match what the earlier filing for that period reported (Innolight's 2019 and 2024
                      half-year reports repeat the earlier 0.67 and 0.77 unchanged, though the 2019 current figure is restated)
    """
    usual = split_factor(a.published, splits)
    if splits.empty:
        return usual, usual, ""
    span_start = a.period.start_time - pd.DateOffset(months=9)  # a year-to-date figure covers up to four quarters
    during = splits[(splits.index > span_start) & (splits.index <= a.published.normalize())]
    eps = a.values.get("eps") or []
    if during.empty or not eps:
        return usual, usual, ""
    candidates = {split_factor(t, splits) for t in [span_start, *during.index, a.published]}
    notes = []

    current = usual
    profit, shares = (a.values.get("profit") or [None])[0], (a.values.get("wa_shares") or [None])[0]
    if eps[0] and profit and shares:
        implied = profit / eps[0]
        current = _snap(shares * shares_factor / implied, candidates, usual, CURRENT_BASIS_TOLERANCE)
        if current != usual:
            notes.append(
                f"the EPS {num(eps[0])} is on the shares before the split (net profit / EPS = {implied:,.1f} million shares, the "
                f"filing's share count is {shares:,.1f} million), so it is divided by a further {num(current / usual)}"
            )

    prior = current
    previous = [
        e for e in earlier
        if e.period == a.period - 4 and e.is_quarterly_table == a.is_quarterly_table and e.published < a.published and (e.values.get("eps") or [0])[0]
    ]
    if len(eps) > 1 and eps[1] and previous:
        before = min(previous, key=lambda e: e.published)
        # On the current basis the prior-year figure must equal the earlier filing's: prior / factor = earlier figure / its factor
        needed = split_factor(before.published, splits) * eps[1] / before.values["eps"][0]
        prior = _snap(needed, candidates, current, PRIOR_BASIS_TOLERANCE)
        if prior != current:
            notes.append(
                f"its prior-year EPS {num(eps[1])} repeats the earlier filing's {num(before.values['eps'][0])} without restating it, "
                f"so it is adjusted like that figure (divided by {num(prior)} in all)"
            )
    note = ("Split basis: " + "; ".join(notes)) if notes else ""
    return current, prior, note


SPLIT_SHARES_JUMP = SHARES_CHANGE_LIMIT  # a disclosed share count this far from the previous filing's, across a split, may be on the old basis
SPLIT_SHARES_FIT = 0.02  # ... and it is when another split factor brings it this close


def shares_before_split(
    a: Announcement, earlier: list[tuple[pd.Timestamp, str, float]], splits: pd.Series, shares_factor: float, current: float
) -> tuple[float, str] | None:
    """A rule appended to per_share_basis, used only when that keeps the usual factor of a filing published while a split took effect.

    per_share_basis compares the filing's EPS with its own share count; when both are still on the shares before the split, they agree
    with each other and the split looks already reflected. Advantech's statements for the second quarter of 2020 were approved on
    2020-07-31, the ex-rights day of its 2020 stock dividend, before the bonus shares were issued: EPS 3.29 on 700.9 million shares,
    restated to 2.99 a year later. Then the share count, on the current basis, falls short of the previous filing's (published earlier)
    by about the split. Returns the split factor that brings it back (within SPLIT_SHARES_FIT) and a note, or None.
    """
    usual = split_factor(a.published, splits)
    shares = (a.values.get("wa_shares") or [None])[0]
    if splits.empty or not shares or a.supplement or a.shares_label == PERIOD_END_SHARES or current != usual or shares_factor != usual:
        return None
    span_start = a.period.start_time - pd.DateOffset(months=9)
    during = splits[(splits.index > span_start) & (splits.index <= a.published.normalize())]
    previous = [(published, s) for published, label, s in earlier if published < a.published and label == a.shares_label]
    if during.empty or not previous:
        return None
    before = max(previous)[1]  # the latest filing published before this one
    if abs(shares * usual / before - 1) <= SPLIT_SHARES_JUMP:
        return None
    candidates = {split_factor(t, splits) for t in [span_start, *during.index, a.published]} - {usual}
    fits = [c for c in candidates if abs(shares * c / before - 1) <= SPLIT_SHARES_FIT]
    if not fits:
        return None
    factor = min(fits, key=lambda c: abs(shares * c / before - 1))
    return factor, (
        f"the filing's EPS and weighted average shares ({shares:,.1f} million) are on the shares before the split (on the current basis they would be "
        f"{shares * usual:,.1f} million against {before:,.1f} million in the previous filing), so they are adjusted by a further {num(factor / usual)}"
    )


def adjust_for_splits(announcements: list[Announcement], splits: pd.Series) -> list[Announcement]:
    """Convert per-share data and share counts to the current share basis (consistent with split-adjusted prices); amounts are not affected by splits.

    Share counts: a weighted average disclosed with EPS is restated like EPS, so its basis is that of the publication; the
    period-end total shares of A-share companies are on the basis of the period end. Per-share figures: see per_share_basis.
    """
    out = []
    adjusted_shares: list[tuple[pd.Timestamp, str, float]] = []  # (publication, share count label, first share count on the current basis) of the filings so far
    for a in announcements:
        shares_factor = split_factor(a.period.end_time if a.shares_label == PERIOD_END_SHARES else a.published, splits)
        current, prior, note = per_share_basis(a, announcements, splits, shares_factor)
        if fix := shares_before_split(a, adjusted_shares, splits, shares_factor, current):
            factor, fix_note = fix
            # the existing rule found nothing on the current figure, so its note can only be about the prior-year EPS: dropped when that is now on the same basis
            prior, note = (factor, "") if prior in (current, factor) else (prior, note)
            current = shares_factor = factor
            note = "Split basis: " + "; ".join(x for x in (fix_note, note.removeprefix("Split basis: ")) if x)
        if (a.values.get("wa_shares") or [None])[0] and not a.supplement:
            adjusted_shares.append((a.published, a.shares_label, a.values["wa_shares"][0] * shares_factor))
        factors = [current, prior, current]  # this period, same period last year, previous period
        values = {
            k: [v / f for v, f in zip(vs, factors)] if k in PER_SHARE else [v * shares_factor for v in vs] if k in SHARE_COUNTS else vs
            for k, vs in a.values.items()
        }
        out.append(replace(a, values=values, per_share_factors=(current, prior), note="; ".join(x for x in (a.note, note) if x)))
    return out


ANNOUNCEMENT_COLUMNS = ["published", "period", "table", "currency", *SERIES, "url", "provisional", "shares_basis", "shares_label", "note", "parser_version"]


SERIES_NOTE_PREFIX = {s: f"{label} of this filing: " for s, label in SERIES_LABELS.items()}  # how Announcement.series_notes are kept in the note column


def _series_note(part: str) -> tuple[str, str] | None:
    """A part of the saved note column that is a series note ("Non-IFRS EPS of this filing: ..."): (series, note); None for any other text."""
    return next(((s, part[len(prefix) :]) for s, prefix in SERIES_NOTE_PREFIX.items() if part.startswith(prefix)), None)


def announcements_to_frame(announcements: list[Announcement], parser_version: int) -> pd.DataFrame:
    """Storage format of parse results: one row per filing, values of a row joined with semicolons (numbers as in the filing).

    A supplementary document is stored with the table "supplement" and the version of its own parser (SUPPLEMENT_PARSER_VERSION)."""
    rows = [
        {
            "published": f"{a.published:%Y-%m-%d %H:%M}",
            "period": str(a.period),
            "table": SUPPLEMENT_TABLE if a.supplement else ("quarterly" if a.is_quarterly_table else "cumulative") + (CORRECTION_TABLE_SUFFIX if a.correction else ""),
            "currency": a.currency,
            **{s: ";".join(f"{v:.10g}" for v in a.values[s]) if s in a.values else "" for s in SERIES},
            "url": a.url,
            "provisional": int(a.provisional),
            "shares_basis": a.shares_basis,
            "shares_label": a.shares_label,
            "note": "; ".join(x for x in (a.note, *(f"{SERIES_NOTE_PREFIX[s]}{t}" for s, t in sorted(a.series_notes.items()))) if x),
            "parser_version": SUPPLEMENT_PARSER_VERSION if a.supplement else parser_version,
        }
        for a in sorted(announcements, key=lambda a: a.published)
    ]
    return pd.DataFrame(rows, columns=ANNOUNCEMENT_COLUMNS)


def announcements_from_frame(df: pd.DataFrame, market: Market = HK) -> list[Announcement]:
    out = []
    for r in df.fillna("").to_dict("records"):
        out.append(
            Announcement(
                period=pd.Period(r["period"], freq="Q"),
                published=pd.Timestamp(r["published"]),
                url=r["url"],
                currency=r["currency"],
                is_quarterly_table=r["table"] in ("quarterly", SUPPLEMENT_TABLE, "quarterly" + CORRECTION_TABLE_SUFFIX),
                values={s: [float(v) for v in str(r[s]).split(";")] for s in SERIES if str(r.get(s, ""))},
                market=market.key,
                provisional=str(r.get("provisional", "")) == "1",
                shares_basis=str(r.get("shares_basis", "")),
                shares_label=str(r.get("shares_label", "")) or "basic EPS weighted average shares",
                note="; ".join(x for x in str(r.get("note", "")).split("; ") if x and not _series_note(x)),
                series_notes=dict(n for x in str(r.get("note", "")).split("; ") if (n := _series_note(x))),
                supplement=r["table"] == SUPPLEMENT_TABLE,
                correction=str(r["table"]).endswith(CORRECTION_TABLE_SUFFIX),
            )
        )
    return out


def implied_shares(quarters: dict[str, dict[pd.Period, QuarterValue]], p: pd.Period) -> float | None:
    """Weighted average shares of the period (millions) = net profit attributable to owners of the period / basic EPS of the period."""
    profit, eps = quarters["profit"].get(p), quarters["eps"].get(p)
    if profit is None or eps is None or eps.value == 0:
        return None
    return profit.value / eps.value


@dataclass
class EarningsHistory:
    currency: str
    quarters: dict[str, dict[pd.Period, QuarterValue]]  # series -> period -> single-period value (equity: period-end value)
    ttm: pd.DataFrame  # data available after each filing, columns see TTM_COLUMNS
    announcements: list[Announcement]
    periods_per_year: int = 4  # earnings periods published per year: 4 (quarterly), 2 (half-yearly), 1 (annual)
    ttm_detail: list[dict] = field(default_factory=list)  # row by row matching ttm: how each item was calculated (see audit.py)
    shares_basis: dict[pd.Period, str] = field(default_factory=dict)  # period the disclosed weighted average shares of each period refer to (empty = this period, "full year", "year to date")
    non_gaap_changes: tuple[pd.Timestamp, ...] = ()  # when the company changed the definition of its Non-GAAP EPS (see build_history)
    fiscal_year_end: int = 12  # the month the company's fiscal year ends: the labels shown (period_label) and where year-to-date figures start (fiscal_quarter)
    provisional_note: str = ""  # what the preliminary data of this layout is, when it differs from the market's PROVISIONAL_NOTES (see PROVISIONAL_FORMAT_NOTES)

    def label(self, p: pd.Period) -> str:
        """The name a period is shown with (see period_label)."""
        return period_label(p, self.periods_per_year, self.fiscal_year_end)

    @property
    def step(self) -> int:
        """How many quarters lie between adjacent periods."""
        return 4 // self.periods_per_year

    def discrepancies(self) -> list[str]:
        out = []
        for series, quarters in self.quarters.items():
            fmt = "{:.3f}" if series in PER_SHARE else "{:,.0f}"
            for p, q in sorted(quarters.items()):
                if q.max_deviation > tolerance(series, q.value):
                    vals = ", ".join(fmt.format(o.value) + (" (derived from cumulative figures)" if o.derived else "") for o in q.observations)
                    out.append(
                        f"{SERIES_LABELS[series]} {self.label(p)} differs between filings (probably a restatement) [{vals}]; "
                        f"using the first published value {fmt.format(q.value)}"
                    )
        corrected = {a.period for a in self.announcements if a.correction}
        for a in self.announcements:
            if a.provisional and a.period not in corrected:  # a provisional filing whose report is out is not preliminary any more
                out.append(f"The {self.label(a.period)} data {self.provisional_note or PROVISIONAL_NOTES.get(a.market, PROVISIONAL_NOTES['*'])}")
        for change in self.non_gaap_changes:
            after = self.ttm[pd.to_datetime(self.ttm["published"]) >= change]
            empty = after["non_ifrs_eps_ttm"].isna()
            resumed = after[~empty]
            out.append(
                f"The company changed the definition of its Non-GAAP EPS with the filing published {change:%Y-%m-%d}: the Non-GAAP EPS TTM is only taken "
                "from four quarters of one definition (the figures published since then; earlier quarters keep their first published figures under the "
                "old one), so it is empty "
                + (f"until the filing published {resumed['published'].iloc[0]}" if len(resumed) and empty.iloc[0] else "for the filings since then" if empty.all() else "for no filing")
            )
        shares = {p: s for p in sorted(self.quarters["eps"]) if (s := implied_shares(self.quarters, p))}
        periods = list(shares)
        label = self.label
        for prev, cur in zip(periods, periods[1:]):
            if cur - prev == self.step and abs(shares[cur] / shares[prev] - 1) > SHARES_CHANGE_LIMIT:
                out.append(
                    f"Implied shares {label(prev)} {shares[prev]:,.0f} -> {label(cur)} {shares[cur]:,.0f} million changed by more than 5%; please check"
                )
        return out

    def periods_frame(self, trading_days: pd.DatetimeIndex | None = None) -> pd.DataFrame:
        """Per-period detail (quarterly or half-yearly). When trading days are given, also lists the trading day each value actually starts to be used."""
        rows = []
        for p in sorted(set().union(*self.quarters.values())):
            row = {"period": self.label(p), "currency": self.currency}
            for series in SERIES:
                q = self.quarters[series].get(p)
                row[series] = round(q.value, 4) if q else None
                row[f"{series}_published"] = f"{q.published:%Y-%m-%d %H:%M}" if q else None
                row[f"{series}_effective"] = effective_day(q.available, trading_days) if q else None
                row[f"{series}_sources"] = len(q.observations) if q else 0
                row[f"{series}_max_deviation"] = round(q.max_deviation, 4) if q else None
            shares = implied_shares(self.quarters, p)
            row["shares"] = round(shares, 1) if shares else None
            row["first_source"] = next(
                (q.observations[0].url for s in SERIES if (q := self.quarters[s].get(p))), None
            )
            rows.append(row)
        return pd.DataFrame(rows)

    def ttm_frame(self, trading_days: pd.DatetimeIndex | None = None) -> pd.DataFrame:
        """The data available after each filing, with the calculation: values of the periods the TTM covers, formulas and intermediate quantities."""
        df = self.ttm.copy()
        df.insert(3, "effective_date", [effective_day(d, trading_days) for d in df["available_date"]])
        slots = 4
        extra = {"provisional": [int(r["provisional"]) for r in self.ttm_detail]}
        for k in range(slots):
            extra[f"period_{k + 1}"] = [r["periods"][k] if k < len(r["periods"]) else None for r in self.ttm_detail]
        for series in ("eps", "non_ifrs_eps", "revenue"):
            for k in range(slots):
                extra[f"{series}_{k + 1}"] = [
                    r[series][k].value if r[series] and k < len(r[series]) else None for r in self.ttm_detail
                ]
        extra["profit_latest"] = [r["profit"] for r in self.ttm_detail]
        extra["eps_latest"] = [r["eps_latest"] for r in self.ttm_detail]
        extra["eps_ttm_formula"] = [sum_formula(r["eps"], r["eps_ttm"]) for r in self.ttm_detail]
        extra["non_ifrs_eps_ttm_formula"] = [sum_formula(r["non_ifrs_eps"], r["non_ifrs_eps_ttm"]) for r in self.ttm_detail]
        extra["revenue_ttm_formula"] = [sum_formula(r["revenue"], r["revenue_ttm"]) for r in self.ttm_detail]
        extra["shares_formula"] = [shares_formula(r) for r in self.ttm_detail]
        extra["shares_source"] = [_shares_source_label(r) for r in self.ttm_detail]
        extra["shares_implied"] = [r["shares_implied"] for r in self.ttm_detail]
        extra["revenue_per_share_formula"] = [
            _division(r["revenue_ttm"], r["shares"], r["revenue_per_share_ttm"]) for r in self.ttm_detail
        ]
        extra["book_value_per_share_formula"] = [
            _division(r["equity"], r["shares"], r["book_value_per_share"]) + (f" ({r['equity_note']})" if r.get("equity_note") else "") for r in self.ttm_detail
        ]
        extra["published_note"] = [r["note"] for r in self.ttm_detail]
        extra["split_note"] = [
            "; ".join(split_notes(r["eps"]) + split_notes(r["non_ifrs_eps"])) for r in self.ttm_detail
        ]
        df = pd.concat([df.reset_index(drop=True), pd.DataFrame(extra)], axis=1)
        return df[[c for c in TTM_FRAME_ORDER if c in df]]


def _division(numerator: float | None, denominator: float | None, result: float | None) -> str:
    if numerator is None or not denominator or result is None:
        return ""
    return f"{num(numerator)} / {num(denominator)} = {num(result)}"


def effective_day(available: pd.Timestamp, trading_days: pd.DatetimeIndex | None):
    """The trading day (date) it actually starts to be used; empty when the price data does not have that day yet (market not yet open) or no trading days were given."""
    if trading_days is None:
        return None
    day = effective_trading_day(available, trading_days)
    return day.date() if day is not None else None


def infer_periods_per_year(periods: list[pd.Period]) -> int:
    """Periods published per year: a filing for Q1 or Q3 means quarterly reporting; only Q2 (interim) means half-yearly."""
    quarters = {p.quarter for p in periods}
    if quarters & {1, 3}:
        return 4
    return 2 if 2 in quarters else 1


def build_history(
    parsed: list[Announcement], splits: pd.Series | None = None, non_gaap_changes: tuple[str | pd.Timestamp, ...] = (), fiscal_year_end: int = 12,
    preliminary_kind: str = "",
) -> EarningsHistory:
    """Arrange the parsed filings into per-period values and the data available after each filing.

    non_gaap_changes are the days the company changed the definition of its Non-GAAP EPS (Cognizant: 2019-02-06, from "Non-GAAP diluted EPS" to
    "Adjusted Diluted EPS"). A Non-GAAP figure belongs to the definition in force when its filing was published, and each definition keeps the first
    published figure of every quarter on its own: a later filing's figure for an earlier quarter under the new definition is not a restatement of the
    old one. A TTM row takes its Non-GAAP EPS only from figures of the definition of its own filing; while the new definition does not yet have four
    quarters, the Non-GAAP EPS TTM is empty. The per-period values (quarters) keep the first published figure of each quarter, whatever its definition.

    Supplementary documents (XP's press release next to its IFRS statements) only add their Non-GAAP EPS, for their own quarter and with their own
    publication time; TSMC's earnings conference slides in a 6-K of their own (until 2019) likewise add the equity at the end of their quarter. One published on the day its quarter's TTM row becomes available (before or after the statements) completes that row; one that
    becomes available later adds a row of its own, a copy of the latest row with the Non-GAAP EPS TTM brought up to date. A supplement without a
    value, or for a quarter that has no filing, changes nothing. Without supplements the result is exactly what it was before they existed.

    A supplementary document that repeats its quarter's figures (Infosys's IFRS statements: revenue, net profit, EPS, equity and the weighted
    average shares, 4-7 days after the press release, which has no share count) adds a figure the filing lacked and replaces one that differs,
    noting "first published as X", both from its own publication time: a row of its own repeats the latest row with them (when they are part of
    it). One that changes nothing adds nothing.

    Corrections (a Japanese company's corrected Kessan Tanshin) reissue an earlier filing of the same period with corrected figures. The original's
    figures are used until the correction is available; from then on its figures replace them (a year-to-date figure: the single period derived
    from it), each replaced value noting the correction, and a row of its own repeats the latest row with them, from the day the correction can
    be used. A correction that changes no figure adds nothing. Without corrections the result is exactly what it was before they existed.
    The exact figures of a report after a provisional filing of its period (an A-share report after its express report, see
    providers.base.early_and_exact) are such a correction: each changed value notes "first published as X (<preliminary_kind>)".

    A supplement or a correction available on the same day as the latest row completes that row instead of adding one: only one row per day
    can be used, and it has everything public by that day's close.

    fiscal_year_end is the month the company's fiscal year ends: year-to-date figures run from the start of the fiscal year (see fiscal_quarter).
    """
    supplements = sorted((a for a in parsed if a.supplement), key=lambda x: (x.available, x.published))
    corrections = sorted((a for a in parsed if a.correction and not a.supplement), key=lambda x: (x.available, x.published))
    parsed = [a for a in parsed if not a.supplement and not a.correction]
    replaced = {c.period for c in corrections}  # periods whose filing a correction replaces
    announcements: dict[pd.Period, Announcement] = {}
    for a in sorted(parsed, key=lambda x: x.available):
        announcements.setdefault(a.period, a)  # for duplicate filings of the same reporting period only the earliest is taken

    currencies = {a.currency for a in announcements.values()}
    if len(currencies) != 1:
        raise ValueError(f"The filings disagree on the EPS currency: {currencies}")
    per_year = infer_periods_per_year(list(announcements))
    step = 4 // per_year

    quarters: dict[str, dict[pd.Period, QuarterValue]] = {s: {} for s in SERIES}
    ytd: dict[str, dict[pd.Period, float]] = {s: {} for s in FLOWS}
    ttm_rows, details = [], []
    shares_basis: dict[pd.Period, str] = {}
    changes = tuple(sorted(pd.Timestamp(c) for c in non_gaap_changes))
    definitions: dict[int, dict[pd.Period, QuarterValue]] = {}  # with non_gaap_changes: definition (0, 1, ...) -> the Non-GAAP EPS of each quarter
    definition_of = lambda a: sum(a.published >= c for c in changes)  # noqa: E731
    first_definition: dict[pd.Period, int] = {}

    def record(series: str, period: pd.Period, value: float, a: Announcement, derived: bool) -> None:
        if a.provisional and a.period in replaced and period != a.period and period in quarters[series]:
            return  # a replaced provisional filing (an express report) does not confirm earlier periods: its definitions may differ (Glodon's revenue)
        factor = (a.per_share_factors[1] if period == a.period - 4 else a.per_share_factors[0]) if series in PER_SHARE else 1.0
        if series == "non_ifrs_eps" and changes:
            if derived:
                raise ValueError(f"{a.url}: a Non-GAAP EPS from cumulative figures cannot be told apart by definition (non_gaap_changes)")
            d = definition_of(a)
            own = definitions.setdefault(d, {}).setdefault(period, QuarterValue(value, a.available, a.published, factor=factor, note=a.series_notes.get(series, "")))
            own.observations.append(Observation(value, a.url, derived))
            if first_definition.setdefault(period, d) != d:
                return  # another definition's figure for a quarter first published under an earlier one: not compared with it
        q = quarters[series].setdefault(period, QuarterValue(value, a.available, a.published, factor=factor, note=a.series_notes.get(series, "")))
        q.observations.append(Observation(value, a.url, derived))

    def row_of(a: Announcement) -> tuple[dict, dict]:
        own = definitions.get(definition_of(a), {}) if changes else None
        return _ttm_row(a, quarters, per_year, splits if splits is not None else pd.Series(dtype=float), shares_basis, own, fiscal_year_end)

    pending = list(supplements)
    rows_of: list[Announcement] = []  # the filing each TTM row is for

    def add_supplements(until: pd.Timestamp | None) -> None:
        """Record the supplements available before `until` (all when None); refresh the rows they change."""
        while pending and (until is None or pending[0].available < until):
            s = pending.pop(0)
            if s.currency not in currencies:
                raise ValueError(f"{s.url}: the supplementary document is in {s.currency}, the filings in {currencies}")
            if any(k in s.values for k in SUPPLEMENT_RESTATED_SERIES):
                add_restating_supplement(s)
                continue
            for series, vals in s.values.items():
                if series not in SUPPLEMENT_SERIES:
                    raise ValueError(f"{s.url}: a supplementary document only adds the Non-GAAP EPS or the equity, got {series}")
                record(series, s.period, vals[0], s, derived=False)
            if not s.values or not rows_of or not 0 <= (rows_of[-1].period - s.period).n < 4:
                continue  # nothing to add, or not part of the latest TTM: its own quarter's row will use it
            if "equity" in s.values and rows_of[-1].period != s.period:
                continue  # the equity of an earlier quarter is not part of the latest row
            latest = rows_of[-1]
            row, detail = row_of(latest)
            if s.available == ttm_rows[-1]["available_date"]:  # available on the same day as the latest row: that row is completed
                ttm_rows[-1], details[-1] = row, detail
            else:  # available later: a row of its own, from the day the press release can be used
                row = {**row, "published": f"{s.published:%Y-%m-%d %H:%M}", "available_date": s.available}
                source = f"Non-GAAP EPS from the press release published {row['published']}" if "equity" not in s.values else f"equity from the {s.note or 'supplementary document'} published {row['published']}"
                detail = {**detail, "published": row["published"], "note": "; ".join(x for x in (detail["note"], source) if x)}
                ttm_rows.append(row)
                details.append(detail)
                rows_of.append(latest)

    def add_restating_supplement(s: Announcement) -> None:
        """A supplement that repeats its quarter's figures (SUPPLEMENT_RESTATED_SERIES): add what is missing, replace what differs."""
        if s.period not in announcements:
            return  # a quarter without a filing: changes nothing
        changed: list[str] = []
        for series, vals in s.values.items():
            if series not in (*SUPPLEMENT_RESTATED_SERIES, *BALANCES, *SHARE_COUNTS):
                raise ValueError(f"{s.url}: a supplementary document that repeats its quarter's figures cannot add {series}")
            old = quarters[series].get(s.period)
            if old is None:
                record(series, s.period, vals[0], s, derived=False)
            elif abs(old.value - vals[0]) <= 1e-9 * max(1.0, abs(vals[0])):
                continue
            else:
                factor = s.per_share_factors[0] if series in PER_SHARE else 1.0
                q = QuarterValue(vals[0], s.available, s.published, factor=factor, note=f"from the {s.note or 'supplementary document'} published {s.published:%Y-%m-%d %H:%M}; first published as {num(old.value)}")
                q.observations.append(Observation(vals[0], s.url, False))
                quarters[series][s.period] = q
            changed.append(series)
        if not changed or not rows_of:
            return
        n = (rows_of[-1].period - s.period).n
        if not any((series in FLOWS and 0 <= n < 4) or (series not in FLOWS and n == 0) for series in changed):
            return  # not part of the latest row: the rows of later quarters use it
        latest = rows_of[-1]
        row, detail = row_of(latest)
        row = {**row, "published": f"{s.published:%Y-%m-%d %H:%M}", "available_date": s.available}
        labels = ", ".join(SERIES_LABELS[x].lower() for x in changed)
        notes = [x for x in detail["note"].split("; ") if x and not (x in SHARES_IMPLIED_NOTES and "wa_shares" in changed)]
        detail = {**detail, "published": row["published"], "note": "; ".join([*notes, f"{labels} from the {s.note or 'supplementary document'} published {row['published']}"])}
        if s.available == ttm_rows[-1]["available_date"]:  # available on the same day as the latest row: that row is completed
            ttm_rows[-1], details[-1] = row, detail
        else:
            ttm_rows.append(row)
            details.append(detail)
            rows_of.append(latest)

    pending_corrections = list(corrections)
    processed: list[pd.Period] = []  # the periods of the filings recorded so far

    def record_comparison_columns(c: Announcement) -> None:
        """The other columns of a report that is a correction of a provisional record (the same period last year, the previous quarter), recorded
        as those of a filing of its own are: the value of a period not known yet (from the report's own time), else one more observation of the
        known value (a cross-check: a restatement is listed). A corrected reissue repeats its original's columns, so they are not recorded again."""
        for series, vals in c.values.items():
            if series in BALANCES:
                for period, value in list(zip([c.period, pd.Period(year=c.period.year - 1, quarter=4, freq="Q")], vals))[1:]:
                    record(series, period, value, c, derived=False)
            elif series in SHARE_COUNTS:
                for period, value in list(zip([c.period, c.period - 4, c.period - 1], vals))[1:]:
                    if c.shares_basis == YEAR_TO_DATE and shares_basis.get(period, YEAR_TO_DATE) != YEAR_TO_DATE:
                        continue
                    record(series, period, value, c, derived=False)
                    shares_basis.setdefault(period, c.shares_basis)
            elif c.is_quarterly_table:
                for period, value in list(zip([c.period, c.period - 4, c.period - 1], vals))[1:]:
                    record(series, period, value, c, derived=False)
            else:
                touched = list(zip([c.period, c.period - 4], vals))[1:]
                for period, value in touched:
                    ytd[series].setdefault(period, value)
                if series in FLOWS:
                    _derive_from_ytd(series, quarters[series], ytd[series], c, record, step, fiscal_year_end)
                    _cross_check_ytd(quarters[series], touched, c, step, fiscal_year_end)

    def correction_note(c: Announcement, old: QuarterValue | None, original: Announcement) -> str:
        """What a replaced value says: corrected by a reissue, or the exact figure of a report after a provisional filing (per kind)."""
        first = f"; first published as {num(old.value)}" if old else ""
        if original.provisional and preliminary_kind:
            return f"from the report published {c.published:%Y-%m-%d %H:%M}" + (f"{first} ({preliminary_kind})" if old else "")
        return f"corrected by the filing published {c.published:%Y-%m-%d %H:%M}" + first

    def apply_corrections(until: pd.Timestamp | None) -> None:
        """Replace the figures of the corrections available before `until` (all when None); add a row with them."""
        while pending_corrections and (until is None or pending_corrections[0].available < until):
            c = pending_corrections.pop(0)
            original = announcements.get(c.period)
            if original is None or original.published >= c.published:
                raise ValueError(f"{c.url}: a correction of the {c.period} filing, which was not published before it")
            later = {c.period + k for k in range(1, 4 - fiscal_quarter(c.period, fiscal_year_end) + 1)}
            late = bool(later & set(processed))  # published after a later quarter of the same fiscal year: only supported when it changes no figure
            changed = False
            for series, vals in c.values.items():
                value, derived = vals[0], False
                if series in FLOWS and not c.is_quarterly_table:
                    ytd[series][c.period] = vals[0]
                    earlier = _earlier_periods(c.period, step, fiscal_year_end)
                    if earlier and (c.period - step) in ytd[series]:
                        value, derived = vals[0] - ytd[series][c.period - step], True
                    elif earlier and all(e in quarters[series] for e in earlier):
                        value, derived = vals[0] - sum(quarters[series][e].value for e in earlier), True
                    elif earlier:
                        continue
                old = quarters[series].get(c.period)
                same_basis = series not in SHARE_COUNTS or shares_basis.get(c.period, "") == c.shares_basis  # (a full-year figure is another figure than the quarter's)
                if old is not None and abs(old.value - value) <= 1e-9 * max(1.0, abs(value)) and same_basis:
                    continue
                if late:  # a restated filing (TOTVS's 2020 and 2021 ITRs, delivered again in 2022 with the same figures) that repeats every figure adds nothing
                    raise ValueError(f"{c.url}: a correction published after a later quarter of the same fiscal year is not supported")
                factor = c.per_share_factors[0] if series in PER_SHARE else 1.0
                if series in SHARE_COUNTS:
                    shares_basis[c.period] = c.shares_basis  # e.g. the full-year shares of an annual report after the quarter's own of an earnings presentation
                q = QuarterValue(value, c.available, c.published, factor=factor, note=correction_note(c, old, original), replaced=old)
                q.observations.append(Observation(value, c.url, derived))
                quarters[series][c.period] = q
                changed = True
            if original.provisional:  # the exact figures after a provisional record (see early_and_exact): its other columns as the report's own
                record_comparison_columns(c)
            if not changed or not rows_of or not 0 <= (rows_of[-1].period - c.period).n < 4:
                continue
            latest = rows_of[-1]
            row, detail = row_of(latest)
            same_day = c.available == ttm_rows[-1]["available_date"]
            published = max(c.published, latest.published) if same_day else c.published  # a completed row shows the later of the two times
            row = {**row, "published": f"{published:%Y-%m-%d %H:%M}", "available_date": c.available}
            detail = {**detail, "published": row["published"], "note": "; ".join(x for x in (detail["note"], c.note) if x)}
            if latest.provisional and latest.period == c.period:  # the exact figures of the latest row's own provisional period
                detail["provisional"] = False
            if same_day:  # available on the same day as the latest row: that row is completed
                ttm_rows[-1], details[-1] = row, detail
            else:
                ttm_rows.append(row)
                details.append(detail)
                rows_of.append(latest)

    for a in sorted(announcements.values(), key=lambda x: x.available):
        add_supplements(a.available)
        apply_corrections(a.available)
        for series, vals in a.values.items():
            touched: list[tuple[pd.Period, float]] = []  # the year-to-date cumulative figures in this filing
            if series in BALANCES:
                prior_year_end = pd.Period(year=a.period.year - 1, quarter=4, freq="Q")
                for period, value in zip([a.period, prior_year_end], vals):
                    record(series, period, value, a, derived=False)
            elif series in SHARE_COUNTS:  # shares disclosed in the filing: the value of that period itself, cannot be obtained by subtracting cumulative figures
                for period, value in zip([a.period, a.period - 4, a.period - 1], vals):
                    if a.shares_basis == YEAR_TO_DATE and shares_basis.get(period, YEAR_TO_DATE) != YEAR_TO_DATE:
                        continue  # a year-to-date average is not comparable with the three-month figure an earlier filing gave for the period (Sea 2017Q3)
                    record(series, period, value, a, derived=False)
                    shares_basis.setdefault(period, a.shares_basis)
            elif a.is_quarterly_table:
                for period, value in zip([a.period, a.period - 4, a.period - 1], vals):
                    record(series, period, value, a, derived=False)
            else:
                for period, value in zip([a.period, a.period - 4], vals):
                    ytd[series].setdefault(period, value)
                    touched.append((period, value))
            if series in FLOWS:
                _derive_from_ytd(series, quarters[series], ytd[series], a, record, step, fiscal_year_end)
                if not (a.provisional and a.period in replaced):  # see record
                    _cross_check_ytd(quarters[series], touched, a, step, fiscal_year_end)

        processed.append(a.period)
        row, detail = row_of(a)
        ttm_rows.append(row)
        details.append(detail)
        rows_of.append(a)
        add_supplements(a.available + pd.Timedelta(days=1))  # those of the same day complete this row
        apply_corrections(a.available + pd.Timedelta(days=1))
    add_supplements(None)
    apply_corrections(None)

    ttm = pd.DataFrame(ttm_rows, columns=TTM_COLUMNS)
    return EarningsHistory(
        currencies.pop(), quarters, ttm, [*announcements.values(), *corrections, *supplements], per_year, details, shares_basis, changes, fiscal_year_end
    )


def _ttm_row(
    a: Announcement, quarters: dict[str, dict[pd.Period, QuarterValue]], per_year: int, splits: pd.Series, shares_basis: dict[pd.Period, str],
    non_gaap: dict[pd.Period, QuarterValue] | None = None, fiscal_year_end: int = 12,
) -> tuple[dict, dict]:
    """The data available after this filing is published: each TTM (sum of the periods in the last year), shares, revenue per share, book value per share.

    Returns (row of values, calculation). The calculation records which values of which periods add up to each TTM, for checking.
    non_gaap, when given, are the Non-GAAP EPS of the definition of this filing (see build_history), used instead of quarters["non_ifrs_eps"].
    fiscal_year_end only changes the labels of the periods (see period_label).
    """

    def label(p: pd.Period) -> str:
        return period_label(p, per_year, fiscal_year_end)

    last_year = [a.period - k * (4 // per_year) for k in range(per_year)]
    periods = list(reversed(last_year))  # oldest to newest

    def components(series: str) -> list[Component] | None:
        qs = non_gaap if series == "non_ifrs_eps" and non_gaap is not None else quarters[series]
        if not all(p in qs for p in periods):
            return None
        out = []
        for p in periods:
            q = qs[p]
            derived = q.observations[0].derived
            factor = q.factor if series in PER_SHARE and not derived else 1.0
            out.append(Component(label(p), q.value, derived, q.value * factor if factor != 1.0 else None, q.note))
        return out

    def total(comps: list[Component] | None) -> float | None:
        return sum(c.value for c in comps) if comps else None

    def rounded(value: float | None, digits: int = 4) -> float | None:
        return round(value, digits) if value is not None else None

    eps, non_ifrs, revenue = components("eps"), components("non_ifrs_eps"), components("revenue")
    implied = implied_shares(quarters, a.period)
    reported = quarters["wa_shares"].get(a.period)
    basis = shares_basis.get(a.period, "") if reported else ""
    shares, source, parts = (reported.value, "reported", None) if reported else (implied, "implied", None)
    if reported and basis:
        # the filing only discloses the full year: the full-year figure is the day-weighted average of the quarters, so this period (Q4 or the second half) = full year x days in year - earlier periods x their days, divided by the days of this period
        parts = _fiscal_year_parts(a.period, reported.value, quarters["wa_shares"], shares_basis, 4 // per_year)
        if parts:
            shares, source = parts["shares"], "derived"
            for x in parts["parts"]:
                # the year to date counts from January (only companies with a December year end disclose year-to-date shares alone)
                x["period"] = f"{x['period'].year}Q1-Q{x['period'].quarter}" if x.get("year_to_date") else label(x["period"])
        else:
            shares, source, basis = implied, "implied", ""  # the earlier periods have no disclosed shares either: fall back to implied
    revenue_ttm = total(revenue)
    equity = quarters["equity"].get(a.period)
    row = {
        "report_date": a.period.end_time.normalize(),
        "published": f"{a.published:%Y-%m-%d %H:%M}",
        "available_date": a.available,
        "eps_ttm": rounded(total(eps)),
        "non_ifrs_eps_ttm": rounded(total(non_ifrs)),
        "revenue_ttm": rounded(revenue_ttm, 1),
        "shares": rounded(shares, 3),
        "revenue_per_share_ttm": rounded(revenue_ttm / shares) if revenue_ttm is not None and shares else None,
        "equity": rounded(equity.value, 1) if equity else None,
        "book_value_per_share": rounded(equity.value / shares) if equity and shares else None,
    }
    profit, eps_now = quarters["profit"].get(a.period), quarters["eps"].get(a.period)
    detail = {
        "period_label": label(a.period),
        "published": f"{a.published:%Y-%m-%d %H:%M}",
        "provisional": a.provisional,
        "periods": [label(p) for p in periods],
        "eps": eps,
        "non_ifrs_eps": non_ifrs,
        "revenue": revenue,
        "eps_ttm": row["eps_ttm"],
        "non_ifrs_eps_ttm": row["non_ifrs_eps_ttm"],
        "revenue_ttm": row["revenue_ttm"],
        "profit": profit.value if profit else None,
        "eps_latest": eps_now.value if eps_now else None,
        "shares": row["shares"],
        "shares_label": a.shares_label,
        "note": a.note,
        "shares_source": source,
        "shares_basis": basis,
        "shares_parts": parts,
        "shares_implied": implied,
        "equity": row["equity"],
        "equity_note": equity.note if equity else "",  # what is special about this equity (Alphabet: the preferred stock left out)
        "revenue_per_share_ttm": row["revenue_per_share_ttm"],
        "book_value_per_share": row["book_value_per_share"],
    }
    return row, detail


def _days(p: pd.Period, step: int) -> int:
    """Days of a period; step is the number of quarters in a period (a half-year period is two quarters)."""
    return (p.end_time.normalize() - (p - (step - 1)).start_time.normalize()).days + 1


def _fiscal_year_parts(
    p: pd.Period, full_year: float, shares: dict[pd.Period, QuarterValue], basis: dict[pd.Period, str], step: int
) -> dict | None:
    """Full-year (or year-to-date) weighted average shares -> weighted average shares of this period (the last period they cover).

    Needs the shares disclosed for the earlier periods of the year: each on its own, or the latest of them as a year-to-date figure that covers the rest
    (Sea's third quarter: nine months x 273 days - six months x 181 days)."""
    earlier = sorted(_earlier_periods(p, step))
    if not earlier:
        return None
    ytd = [e for e in earlier if e in shares and basis.get(e, "") == YEAR_TO_DATE]
    if ytd:  # the latest year-to-date figure covers the periods up to it
        earlier = [e for e in earlier if e > ytd[-1]]
        first = {"period": ytd[-1], "shares": shares[ytd[-1]].value, "days": _ytd_days(ytd[-1]), "year_to_date": True}
    if any(e not in shares or basis.get(e, "") for e in earlier):
        return None
    year_days = (pd.Timestamp(year=p.year, month=12, day=31) - pd.Timestamp(year=p.year, month=1, day=1)).days + 1 if p.quarter == 4 else _ytd_days(p)
    parts = ([first] if ytd else []) + [{"period": e, "shares": shares[e].value, "days": _days(e, step)} for e in earlier]
    days = _days(p, step)
    value = (full_year * year_days - sum(x["shares"] * x["days"] for x in parts)) / days
    return {"shares": value, "full_year": full_year, "year_days": year_days, "days": days, "parts": parts, **({"basis": YEAR_TO_DATE} if basis.get(p) == YEAR_TO_DATE else {})}


def _shares_source_label(detail: dict) -> str:
    if detail["shares_source"] == "derived" and (detail.get("shares_parts") or {}).get("basis") == YEAR_TO_DATE:
        return "derived from the year-to-date figure"
    return {"reported": "reported", "derived": "derived from the full-year figure", "implied": "implied (profit / EPS)"}[detail["shares_source"]]


def _ytd_days(p: pd.Period) -> int:
    """Days from the start of the year to the end of quarter p."""
    return (p.end_time.normalize() - pd.Timestamp(year=p.year, month=1, day=1)).days + 1


def fiscal_quarter(p: pd.Period, fiscal_year_end: int = 12) -> int:
    """The quarter of its fiscal year (1-4) that a calendar quarter is kept for (see period_label); p.quarter for a December year end."""
    if fiscal_year_end == 12:
        return p.quarter
    months = (p.end_time.month - 1 - fiscal_year_end - 1) % 12 + 1  # months of the fiscal year up to the middle month of p
    return (months + 2) // 3


def _earlier_periods(p: pd.Period, step: int, fiscal_year_end: int = 12) -> list[pd.Period]:
    """The periods of the same (fiscal) year before p. step is the number of quarters between adjacent periods."""
    return [p - j * step for j in range(1, fiscal_quarter(p, fiscal_year_end) // step)]


def _derive_from_ytd(series, quarters, ytd, a, record, step: int, fiscal_year_end: int = 12) -> None:
    """Derive a single-period value not yet known from year-to-date cumulative figures: this period = cumulative(this period) - cumulative(previous period), or - the sum of the earlier periods of the year.

    For quarterly reporters the periods within a year are quarters; for half-yearly reporters the cumulative first-half figure is the first half itself,
    and the second half = full year - first half.
    """
    changed = True
    while changed:
        changed = False
        for p, total in ytd.items():
            if p in quarters:
                continue
            earlier = _earlier_periods(p, step, fiscal_year_end)
            if not earlier:
                value = total
            elif (p - step) in ytd:
                value = total - ytd[p - step]
            elif all(e in quarters for e in earlier):
                value = total - sum(quarters[e].value for e in earlier)
            else:
                continue
            record(series, p, value, a, derived=True)
            changed = True


def _cross_check_ytd(quarters, touched, a, step: int, fiscal_year_end: int = 12) -> None:
    """The cumulative figures in this filing (including the same period last year) can also give the values of periods; used as another source of the existing values, for cross-checking."""
    for p, total in touched:
        q = quarters.get(p)
        earlier = _earlier_periods(p, step, fiscal_year_end)
        if q is None or any(o.url == a.url for o in q.observations) or not all(e in quarters for e in earlier):
            continue
        q.observations.append(Observation(total - sum(quarters[e].value for e in earlier), a.url, True))
