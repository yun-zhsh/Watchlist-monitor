"""NSE (National Stock Exchange of India): the quarterly results Indian listed companies file with the exchange, layout `nse_indas`.

Three public NSE lists are read, as JSON, with the program's own plain requests (no browser headers, no cookies). NSE's website
(www.nseindia.com) refuses cloud data centres, but its API paths answer with a permanent redirect to the same paths on www.nseindia.in,
which serves them; the redirect is followed as any HTTP client does. The files are on NSE's archive host (nsearchives.nseindia.in,
also nsearchives.nseindia.com):
  - corporate-announcements: every announcement of the company since 2004, with the exact time NSE disseminated it (to the second,
    India time) and the attached file. The results statement (PDF, or a zip with the PDF until 2020) is attached to the announcements
    "Financial Result Updates" and "Outcome of Board Meeting" right after the board meeting.
  - corporates-financial-results (until the quarter to December 2024) and integrated-filing-results (the "Integrated Filing -
    Financials", from the quarter to March 2025): the XBRL of the consolidated results of each quarter, with NSE's broadcast and
    dissemination times.

Two records a quarter (see base.early_and_exact): the results statement is the first publication, a provisional record from its own
announcement time; the XBRL's exact figures replace its figures from the XBRL's own time (the same evening, or up to two weeks later).
A statement is only used when its figures are the XBRL's, so the XBRL only adds what the statement lacks (the equity of a balance
sheet that could not be read); when it adds nothing, the statement is the quarter's only record, no longer provisional, and notes that
the XBRL confirmed it.
A statement is only used when its figures pass the checks of nse_indas.read_statement and, where the XBRL of the quarter is saved,
equal the XBRL's figure for figure; a statement that cannot be read so (a scan whose character recognition misread a digit, statement
pages that are images only) is recorded in the index as unreadable, without its file, and the quarter's figures come from the XBRL alone.
A quarter before the first XBRL (2018Q3) keeps its statement as a record of its own (not provisional).
Where NSE's attachment is a scan (the quarters to June 2016 - December 2020), a copy of the same document supplied by the maintainer
is read instead, from NSE's time for the attachment (SUPPLIED below).

Downloaded files are saved in data/filings/<symbol>/ and index.json there records every document checked (title, publication time,
source link, the figures read, or why it is unreadable). Only the pages read are kept of a statement (the consolidated statement of
results and the consolidated balance sheet; pages unchanged); the XBRL is kept whole (60-110 KB).

Partial failure: each document is registered in the index as soon as it is checked; one that cannot be downloaded is an ERROR for that
document only, tried again on the next run. An entry deleted from the index is checked again on the next run (e.g. an unreadable one
after the reader improved).

Cloud data centres: NSE has refused Google Cloud and other cloud data centres before (HTTP 403). With the repository mirror set
(providers/mirror.py, only on the Cloud Run update job), a refusal makes the provider take the files and index entries the scheduled
workflow saved from NSE instead.

Publication time: the later of the two times NSE gives for a document (announcement or broadcast time, and dissemination time). The
results come after the 15:30 close (all of them so far but one, the year to March 2011, before the saved range), so the figures count
from the next trading day.
"""

from __future__ import annotations

import io
import json
import sys
import zipfile
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path, PurePosixPath

import pandas as pd
import requests
from pypdf import PdfReader, PdfWriter

from valuation_monitor import nse_indas as nse
from valuation_monitor.providers.base import Filing, Release, early_and_exact, save_index
from valuation_monitor.providers.http import HttpClient
from valuation_monitor.providers.mirror import FilingsMirror, refused

API = "https://www.nseindia.com/api/"
ANNOUNCEMENTS = API + "corporate-announcements?index=equities&symbol={code}"
FINANCIAL_RESULTS = API + "corporates-financial-results?index=equities&symbol={code}&period=Quarterly"
INTEGRATED_RESULTS = API + "integrated-filing-results?index=equities&symbol={code}&type=Integrated%20Filing-%20Financials"
COMPANIES = {"TCS.NS": "TCS"}  # Yahoo symbol -> NSE symbol
FIRST_QUARTER = {"TCS.NS": pd.Period("2016Q2")}  # the first quarter read: the first of the Ind AS statements (Indian GAAP before, not read)
FIRST_XBRL_QUARTER = pd.Period("2018Q3")  # NSE has the XBRL of the quarterly results from the quarter to September 2018
REQUEST_INTERVAL = 1.0  # seconds between two requests to NSE
RESULTS_CATEGORIES = ("Financial Result Updates", "Outcome of Board Meeting")
RESULTS_WINDOW_DAYS = 75  # a results statement is filed within this many days after its quarter end (Indian listed companies have 45, 60 at the year end)
TIME_FORMAT = "%d-%b-%Y %H:%M:%S"
STATEMENT_NOTE = "results statement filed with NSE"  # what the provisional record is (base.early_and_exact; filings.PRELIMINARY_KINDS)
UNREADABLE_DIFFERS = "differs from the XBRL of the quarter"
PRESS_RELEASE_NOTE = "press release"  # what a supplementary record's equity comes from (filings: "equity from the press release published ...")
PRESS_RELEASE_KIND = "press release filed with NSE"  # what the provisional record is when it is the press release (base.early_and_exact)

# ---- copies supplied by the maintainer -------------------------------------------------------------------------------------------
# NSE's attachments of TCS's results from the quarter to June 2016 to the quarter to December 2020 are scans: the statement pages and the
# press release pages are images, or have a text layer from character recognition that misreads digits. The maintainer downloaded the
# same documents from TCS's website (tcs.com, by hand in a browser) and supplied them; only the pages read are kept, unchanged, in the
# package (src/valuation_monitor/supplied/TCS.NS/; README, "Tata Consultancy Services: copies from tcs.com"). Each copy is tied to NSE's attachment with the same document:
# its figures count from the time NSE published that attachment (the time of the attachment's own index entry, so a copy is only used
# once NSE's attachment is in the index), and the record links to NSE's attachment and the page there. Every figure read was compared
# with the scan by eye (rendered pages); the provider checks again what can be checked: the reader's own checks, equality with the XBRL
# of the quarter where there is one, and the March column of a balance sheet against the March equity known.
# A copy is only used where NSE's own attachment cannot be read: a results statement for a quarter without a readable NSE statement;
# the press release's statement of profit and loss likewise (a record of the press release, with the same pairing with the XBRL as a
# statement); its balance sheet for a quarter without a readable NSE press release.
SUPPLIED_DIR = "supplied"
SUPPLIED_ANCHOR = "supplied-copy-not-in-this-attachment"  # the link of a supplied balance sheet NSE's attachment lacks (the quarter to December 2017)
NSE_ARCHIVE = "https://nsearchives.nseindia.in/corporate/"


@dataclass(frozen=True)
class SuppliedCopy:
    period: str  # quarter end
    reads: str  # "statement" (the results statement), "results" (the press release's P&L), "balance" (the press release's balance sheet)
    file: str  # under src/valuation_monitor/supplied/
    nse_url: str  # NSE's attachment with the same document: publication time and link
    nse_pages: tuple[int, ...]  # the pages in NSE's attachment (from 1) with what is read, compared with the copy by eye; none: not in it


def _copies(symbol: str, rows: list[tuple[str, str, str, tuple[int, ...]]]) -> tuple[SuppliedCopy, ...]:
    out = []
    for period, reads, attachment, pages in rows:
        kind = "results_statement" if reads == "statement" else "press_release"
        out.append(SuppliedCopy(period, reads, f"{symbol}/{period}_{kind}.pdf", NSE_ARCHIVE + attachment, pages))
    return tuple(out)


SUPPLIED = {
    "TCS.NS": _copies("TCS.NS", [
        ("2016-06-30", "statement", "TCSQ1FY17_14072016161204.zip", (2,)),
        ("2016-09-30", "statement", "TCSQ2FY17_13102016163349.zip", (5, 7)),
        ("2016-12-31", "statement", "TCSJan122017_12012017153209.zip", (5,)),
        ("2016-12-31", "balance", "TCSJan122017_12012017153209.zip", (21,)),
        ("2017-03-31", "statement", "TCS_April182017_18042017170235.zip", (5, 7)),
        ("2017-06-30", "statement", "TCS_13072017163639.zip", (7,)),
        ("2017-06-30", "balance", "TCS_13072017163639.zip", (17,)),
        ("2017-09-30", "statement", "TCS_12102017164004.zip", (2, 4)),
        ("2017-12-31", "statement", "TCS_11012018172740.zip", (2,)),
        ("2017-12-31", "balance", "TCS_11012018172740.zip", ()),  # not in NSE's attachment (only the USD IFRS press release): nse_indas.EQUITY_NOT_ON_NSE
        ("2018-06-30", "results", "SEFinancialresults_10072018170455.zip", (19,)),
        ("2018-06-30", "balance", "SEFinancialresults_10072018170455.zip", (19,)),
        ("2018-09-30", "results", "SELETTER_11102018164445.zip", (21,)),
        ("2018-09-30", "balance", "SELETTER_11102018164445.zip", (21,)),
        ("2018-12-31", "results", "SEIntimation_10012019165827.zip", (19,)),
        ("2018-12-31", "balance", "SEIntimation_10012019165827.zip", (19,)),
        ("2019-03-31", "results", "PostBMLetterMarch_12042019164041.zip", (23,)),
        ("2019-03-31", "balance", "PostBMLetterMarch_12042019164041.zip", (24,)),
        ("2019-06-30", "results", "TCSFinancialResultsJune2019_09072019171729.zip", (21,)),
        ("2019-06-30", "balance", "TCSFinancialResultsJune2019_09072019171729.zip", (21,)),
        ("2019-09-30", "results", "TCSfinal_10102019164134.zip", (30,)),
        ("2019-09-30", "balance", "TCSfinal_10102019164134.zip", (30,)),
        ("2019-12-31", "results", "SELetter_17012020160152.zip", (26,)),
        ("2019-12-31", "balance", "SELetter_17012020160152.zip", (26,)),
        ("2020-03-31", "results", "SEIntimation_16042020191313.zip", (32,)),
        ("2020-03-31", "balance", "SEIntimation_16042020191313.zip", (33,)),
        ("2020-06-30", "results", "SEFiling_09072020174941.zip", (25,)),
        ("2020-06-30", "balance", "SEFiling_09072020174941.zip", (25,)),
        ("2020-09-30", "balance", "FinancialResults_07102020183218.zip", (31,)),
        ("2020-12-31", "balance", "SEIntimation_08012021180747.zip", (27,)),
    ]),
}
SUPPLIED_NOTE = (
    "read from the copy of the same document on tcs.com supplied by the maintainer (src/valuation_monitor/supplied/{file}) "
    "because NSE's attachment is a scan, and used from NSE's publication time"
)  # no "; " in a note: the saved note column joins the notes with it
SUPPLIED_NOT_ON_NSE_NOTE = (
    "read from TCS's press release on tcs.com supplied by the maintainer (src/valuation_monitor/supplied/{file}), which NSE's attachment "
    "lacks, and used from the time NSE published the results (the maintainer's decision)"
)


def supplied_content(file: str) -> bytes:
    from importlib.resources import files

    return files("valuation_monitor").joinpath(SUPPLIED_DIR, *file.split("/")).read_bytes()


def check_balance(period: pd.Period, march_value: float, quarter_value: float, known: dict[str, float]) -> None:
    """Raise StatementUnreadable unless a press release's balance sheet agrees with the equity known (see nse_indas.read_press_release_balance)."""
    march, quarter_end = f"{nse.previous_march(period):%Y-%m-%d}", f"{period.end_time:%Y-%m-%d}"
    if quarter_end in known and abs(known[quarter_end] - quarter_value) > 1e-6:
        raise nse.StatementUnreadable(f"its equity {quarter_value:,.0f} is not the {known[quarter_end]:,.0f} of the results statement or XBRL")
    if march in known:
        if abs(known[march] - march_value) > 1e-6:
            raise nse.StatementUnreadable(f"its equity at {march} ({march_value:,.0f}) is not the known {known[march]:,.0f}")
    elif quarter_end not in known:
        raise nse.StatementUnreadable(f"its equity at {march} cannot be checked: no saved document gives it")


def supplied_entries(symbol: str, index: list[dict]) -> list[dict]:
    """Index entries for the supplied copies whose NSE attachment is in the index (its time), checked; a copy that fails is left out
    with a WARNING. In order of publication; a balance sheet is checked against the equity of the index and of the copies before it."""
    published = {e["url"]: e["published"] for e in index}
    copies = sorted((c for c in SUPPLIED.get(symbol.upper(), ()) if c.nse_url in published), key=lambda c: (published[c.nse_url], c.reads != "statement"))
    xbrl = {e["period"]: e for e in index if e["kind"] == "xbrl" and e.get("file")}
    out: list[dict] = []
    for c in copies:
        period = pd.Period(c.period, freq="Q")
        end = nse.period_end_text(period.end_time.normalize())
        entry = {"kind": "press_release" if c.reads == "balance" else "statement", "period": c.period, "published": published[c.nse_url],
                 "url": c.nse_url, "supplied": c.file, "page": c.nse_pages[-1] if c.nse_pages else None, "pages": list(c.nse_pages)}
        try:
            pdf = supplied_content(c.file)
            if c.reads == "balance":
                march_equity, equity, _ = nse.read_press_release_balance(nse.page_texts(pdf), period)
                march_value, quarter_value = march_equity * nse.CRORE, equity * nse.CRORE
                check_balance(period, march_value, quarter_value, known_equity(index + out))
                entry |= {"title": nse.PRESS_RELEASE_TITLE.format(end=end), "figures": {"equity": round(quarter_value, 6)},
                          "march_equity": {f"{nse.previous_march(period):%Y-%m-%d}": round(march_value, 6)}}
            else:
                parsed = nse.parse_statement(pdf, period) if c.reads == "statement" else nse.parse_press_release_results(pdf, period)
                entry |= {"title": (nse.STATEMENT_TITLE if c.reads == "statement" else nse.PRESS_RELEASE_TITLE).format(end=end), "figures": figures(parsed)}
                if c.reads == "statement":
                    found = nse.read_statement(nse.page_texts(pdf))
                    if "march_equity" in found:
                        entry["march_equity"] = {f"{nse.previous_march(period):%Y-%m-%d}": round(found["march_equity"] * nse.CRORE, 6)}
                x = xbrl.get(c.period)
                if x is not None and not same_figures(entry["figures"], x["figures"]):
                    raise nse.StatementUnreadable(f"{UNREADABLE_DIFFERS} ({entry['figures']} against {x['figures']})")
        except (nse.StatementUnreadable, ValueError) as e:
            print(f"WARNING {symbol}: the supplied copy {c.file} is not used ({e})", file=sys.stderr)
            continue
        out.append(entry)
    return out


def nse_time(*texts: str | None) -> pd.Timestamp:
    """The later of the times NSE gives ("08-Oct-2026 15:40:12"; "-" or empty when it gives none)."""
    times = [pd.Timestamp(datetime.strptime(t.strip(), TIME_FORMAT)) for t in texts if t and t.strip() not in ("", "-")]
    if not times:
        raise ValueError("NSE gives no time for the document")
    return max(times)


def results_period(published: pd.Timestamp) -> pd.Period:
    """The quarter whose results an announcement can carry: the last quarter that ended before it."""
    return pd.Period(published, freq="Q") - 1


def statement_pdf(content: bytes) -> bytes:
    """The PDF of an attachment: the file itself, or the PDF inside a zip (until 2020)."""
    if content[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = [n for n in archive.namelist() if n.lower().endswith(".pdf")]
            if len(names) != 1:
                raise ValueError(f"the zip has {len(names)} PDF files")
            return archive.read(names[0])
    if not content.startswith(b"%PDF"):
        raise ValueError("the attachment is not a PDF")
    return content


def excerpt(pdf: bytes, pages: list[int]) -> bytes:
    """Only the given pages of the PDF, unchanged."""
    reader = PdfReader(io.BytesIO(pdf))
    writer = PdfWriter()
    for i in pages:
        writer.add_page(reader.pages[i])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def figures(parsed) -> dict[str, float]:
    """The figures of a parse result as saved in the index (the first value of each series, in millions / INR per share)."""
    return {k: round(v[0], 6) for k, v in sorted(parsed.values.items())}


def missing(error: BaseException) -> bool:
    """Whether the error is NSE's archive answering 404 Not Found."""
    return isinstance(error, requests.HTTPError) and error.response is not None and error.response.status_code == 404


def press_release_entry(period: pd.Period, item: dict) -> dict:
    """The index entry of an attachment checked for the press release's balance sheet of a quarter (without its outcome)."""
    end = period.end_time.normalize()
    return {"kind": "press_release", "period": f"{end:%Y-%m-%d}", "title": nse.PRESS_RELEASE_TITLE.format(end=nse.period_end_text(end)),
            "published": f"{item['published']:%Y-%m-%dT%H:%M:%S}", "url": item["url"], "category": item["category"]}


def statement_entry(period: pd.Period, item: dict) -> dict:
    """The index entry of an attachment checked as the results statement of a quarter (without its outcome)."""
    end = period.end_time.normalize()
    return {"kind": "statement", "period": f"{end:%Y-%m-%d}", "title": nse.STATEMENT_TITLE.format(end=nse.period_end_text(end)),
            "published": f"{item['published']:%Y-%m-%dT%H:%M:%S}", "url": item["url"], "category": item["category"]}


def equity_before(press_release: dict | None, xbrl: dict) -> set[str]:
    """{"equity"} when a press release gave the quarter's equity (checked equal to the XBRL's) no later than the XBRL, else nothing."""
    if press_release is None or pd.Timestamp(press_release["published"]) > pd.Timestamp(xbrl["published"]):
        return set()
    return {"equity"} if same_figures(press_release["figures"], xbrl["figures"]) else set()


def known_equity(index: list[dict]) -> dict[str, float]:
    """Period end -> the equity attributable to the shareholders that a saved statement, XBRL or press release gives for it."""
    out: dict[str, float] = {}
    for e in sorted(index, key=lambda e: e["published"]):
        saved = e.get("file") or e.get("supplied")
        if saved and "equity" in e.get("figures", {}):
            out.setdefault(e["period"], e["figures"]["equity"])
        for end, value in (e.get("march_equity") or {}).items() if saved else ():
            out.setdefault(end, value)
    return out


def same_figures(statement: dict[str, float], xbrl: dict[str, float]) -> bool:
    """Whether the statement's figures are the XBRL's (every figure both have)."""
    return all(abs(statement[k] - xbrl[k]) <= 1e-6 * max(1.0, abs(xbrl[k])) for k in statement if k in xbrl)


class NseProvider:
    def __init__(self, http: HttpClient | None, archive_dir: str | Path = "data/filings", mirror: FilingsMirror | None = None):
        self.http = http
        self.archive_dir = Path(archive_dir)
        self.mirror = mirror  # where the saved documents are taken from when NSE refuses the request (see providers/mirror.py)

    def release_info(self, symbol: str) -> dict[str, Release]:
        """Every record's figures come from the document it links to, published at the record's time: always empty."""
        return {}

    def _load(self, folder: Path) -> list[dict]:
        path = folder / "index.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def _save(self, folder: Path, index: list[dict]) -> None:
        index.sort(key=lambda e: (e["published"], e["kind"], e["url"]))
        save_index(folder / "index.json", index)

    def results_announcements(self, symbol: str, since: datetime) -> list[Filing]:
        """The results statements and XBRL published since `since`, in order of publication (new ones are fetched first)."""
        folder = self.archive_dir / symbol.upper()
        index = self._load(folder)
        try:
            self._fetch_new(symbol, folder, index)
        except Exception as e:
            if self.mirror is not None and refused(e):
                print(f"{symbol}: NSE refused the request ({e}); taking the saved documents from the repository mirror", file=sys.stderr)
                try:
                    self._fetch_from_mirror(symbol, folder, index)
                except Exception as m:
                    if not index:
                        raise RuntimeError(f"NSE refused the request ({e}) and the repository mirror cannot be read ({type(m).__name__}: {m})") from m
                    print(f"{symbol}: cannot read the repository mirror ({type(m).__name__}: {m}); using the {len(index)} saved documents", file=sys.stderr)
            elif not index:
                raise
            else:
                print(f"{symbol}: cannot reach NSE ({e}); using the {len(index)} saved documents", file=sys.stderr)
        return self._filings(folder, index, pd.Timestamp(since))

    def _filings(self, folder: Path, index: list[dict], since: pd.Timestamp) -> list[Filing]:
        """One or two records a quarter: the XBRL, after the statement as its provisional record (see the module docstring)."""
        xbrl = {}
        for e in sorted((e for e in index if e["kind"] == "xbrl" and e.get("file")), key=lambda e: e["published"]):
            xbrl.setdefault(e["period"], e)  # the first XBRL of a quarter (a revised one later is not used)
        supplied = supplied_entries(folder.name, index)
        statements = {}
        for e in sorted((e for e in index if e["kind"] == "statement" and e.get("file")), key=lambda e: e["published"]):
            x = xbrl.get(e["period"])
            if x is not None and not same_figures(e["figures"], x["figures"]):
                print(f"WARNING {e['title']} ({e['url']}): the figures read {e['figures']} are not the XBRL's {x['figures']}; not used", file=sys.stderr)
                continue
            statements.setdefault(e["period"], e)
        for e in supplied:  # where NSE's own statement cannot be read: the supplied statement or press release (checked against the XBRL)
            if e["kind"] == "statement":
                statements.setdefault(e["period"], e)

        press_releases = {}
        for e in sorted((e for e in index if e["kind"] == "press_release" and e.get("file")), key=lambda e: e["published"]):
            press_releases.setdefault(e["period"], e)
        for e in supplied:
            if e["kind"] == "press_release":
                press_releases.setdefault(e["period"], e)

        def filing(e: dict) -> Filing:
            if e.get("supplied"):
                note = (SUPPLIED_NOTE if e.get("pages") else SUPPLIED_NOT_ON_NSE_NOTE).format(file=e["supplied"])
                return Filing(title=e["title"], published=pd.Timestamp(e["published"]), url=e["url"], content=supplied_content(e["supplied"]), note=note)
            return Filing(title=e["title"], published=pd.Timestamp(e["published"]), url=e["url"], content=(folder / e["file"]).read_bytes(), note=e.get("note", ""))

        out: list[Filing] = []
        for period in sorted(set(xbrl) | set(statements)):
            s, x = statements.get(period), xbrl.get(period)
            if x is not None and pd.Timestamp(x["published"]) < since:
                continue
            if x is None:
                if pd.Timestamp(s["published"]) < since:
                    continue
                # a statement whose XBRL is still to come is provisional; one of a quarter before NSE's XBRL is the record itself
                provisional = pd.Period(period, freq="Q") >= FIRST_XBRL_QUARTER
                out.append(replace(filing(s), provisional=provisional))
            elif s is None:
                out.append(filing(x))
            elif set(x["figures"]) <= set(s["figures"]) | equity_before(press_releases.get(period), x):  # the XBRL repeats what was public (checked equal)
                if pd.Timestamp(s["published"]) >= since:
                    early = filing(s)
                    out.append(replace(early, note="; ".join(n for n in (early.note, f"figures confirmed by the {x['title']} published {pd.Timestamp(x['published']):%Y-%m-%d %H:%M}") if n)))
            else:  # the XBRL adds a figure the statement could not give (the equity of a balance sheet that could not be read; the shares)
                out += early_and_exact(filing(s), filing(x), PRESS_RELEASE_KIND if nse.is_press_release(s["title"]) else STATEMENT_NOTE)
        for period, e in press_releases.items():  # the equity at the end of the quarter, from the press release's own time
            if pd.Timestamp(e["published"]) >= since:
                p = filing(e)
                note = "; ".join(n for n in (PRESS_RELEASE_NOTE, p.note if e.get("supplied") else "") if n)
                anchor = f"page={e['page']}" if e.get("page") else SUPPLIED_ANCHOR  # (its own link: the results record links to the attachment itself)
                out.append(replace(p, url=f"{e['url']}#{anchor}", supplement=True, note=note))
        return sorted(out, key=lambda f: (f.published, f.supplement))

    # ---- fetching -------------------------------------------------------------------------------------------------------------------

    def _fetch_new(self, symbol: str, folder: Path, index: list[dict]) -> None:
        code = COMPANIES.get(symbol.upper())
        if code is None:
            raise ValueError(f"{symbol}: no NSE symbol is known (add it to COMPANIES in providers/nse.py)")
        first = FIRST_QUARTER[symbol.upper()]
        known = {e["url"] for e in index if e["kind"] != "press_release"}

        documents = self._xbrl_list(code)  # the XBRL first: a statement is compared with its quarter's XBRL when that is saved
        for d in documents:
            if d["url"] in known or pd.Period(d["period"], freq="Q") < first:
                continue
            try:
                entry = self._save_xbrl(symbol, folder, d)
            except Exception as e:
                if self.mirror is not None and refused(e):
                    raise
                print(f"ERROR {symbol}: XBRL of the quarter ended {d['period']} ({d['url']}) cannot be read ({type(e).__name__}: {e}); not saved, tried again on the next update", file=sys.stderr)
                continue
            index.append(entry)
            known.add(entry["url"])
            self._save(folder, index)  # saved as it grows: a later failure does not lose the documents already fetched

        candidates: dict[pd.Period, list[dict]] = {}
        announcements = self.http_json(ANNOUNCEMENTS.format(code=code))
        for a in announcements:
            if not a.get("attchmntFile") or not (a.get("desc") in RESULTS_CATEGORIES or "financial result" in (a.get("attchmntText") or "").lower()):
                continue
            published = nse_time(a.get("an_dt"), a.get("exchdisstime"))
            period = results_period(published)
            if period < first or (published - period.end_time).days > RESULTS_WINDOW_DAYS:
                continue
            candidates.setdefault(period, []).append({"published": published, "url": a["attchmntFile"], "category": a.get("desc", "")})
        for period, items in sorted(candidates.items()):
            if any(e["kind"] == "statement" and e["period"] == f"{period.end_time:%Y-%m-%d}" and e.get("file") for e in index):
                continue  # the quarter's statement is saved
            for item in sorted(items, key=lambda i: i["published"]):
                if item["url"] in known:
                    continue
                try:
                    entry = self._check_statement(symbol, folder, period, item, index)
                except Exception as e:
                    if self.mirror is not None and refused(e):
                        raise
                    if missing(e):  # the archive does not have the file (one of TCS's attachments of April 2019): recorded, not asked for again
                        entry = {**statement_entry(period, item), "unreadable": f"NSE's archive does not have the file ({e})"}
                        print(f"{symbol}: {item['category']} of {item['published']} ({item['url']}): {entry['unreadable']}", file=sys.stderr)
                        index.append(entry)
                        known.add(entry["url"])
                        self._save(folder, index)
                        continue
                    print(f"ERROR {symbol}: {item['category']} of {item['published']} ({item['url']}) cannot be read ({type(e).__name__}: {e}); tried again on the next update", file=sys.stderr)
                    break  # the later candidates of the quarter wait for this one
                index.append(entry)
                known.add(entry["url"])
                self._save(folder, index)
                if entry.get("file"):
                    break

        # the press releases: inside the results statement's attachment (until 2023), or an announcement of their own the same day
        results_days = {(p, i["published"].normalize()) for p, items in candidates.items() for i in items}
        releases = {p: list(items) for p, items in candidates.items()}
        for a in announcements:
            if a.get("desc") != "Press Release" or not a.get("attchmntFile"):
                continue
            published = nse_time(a.get("an_dt"), a.get("exchdisstime"))
            period = results_period(published)
            if (period, published.normalize()) in results_days:
                releases[period].append({"published": published, "url": a["attchmntFile"], "category": "Press Release"})
        checked = {e["url"] for e in index if e["kind"] == "press_release"}
        for period, items in sorted(releases.items()):
            if any(e["kind"] == "press_release" and e["period"] == f"{period.end_time:%Y-%m-%d}" and e.get("file") for e in index):
                continue
            for item in sorted(items, key=lambda i: i["published"]):
                if item["url"] in checked:
                    continue
                try:
                    entry = self._check_press_release(symbol, folder, period, item, index)
                except Exception as e:
                    if self.mirror is not None and refused(e):
                        raise
                    if missing(e):
                        entry = {**press_release_entry(period, item), "unreadable": f"NSE's archive does not have the file ({e})"}
                    else:
                        print(f"ERROR {symbol}: {item['category']} of {item['published']} ({item['url']}) cannot be read ({type(e).__name__}: {e}); tried again on the next update", file=sys.stderr)
                        break
                index.append(entry)
                checked.add(entry["url"])
                self._save(folder, index)
                if entry.get("file"):
                    break

    def _check_press_release(self, symbol: str, folder: Path, period: pd.Period, item: dict, index: list[dict]) -> dict:
        """Download an attachment that may hold the quarter's press release; its index entry, with the balance sheet page saved when it
        can be read and its figures agree with what is known (see nse_indas.read_press_release_balance)."""
        entry = press_release_entry(period, item)
        content = self.http.get_bytes(item["url"], cache=False)
        end = period.end_time.normalize()
        try:
            pdf = statement_pdf(content)
            march_equity, equity, page = nse.read_press_release_balance(nse.page_texts(pdf), period)
            march = f"{nse.previous_march(period):%Y-%m-%d}"
            march_value, quarter_value = march_equity * nse.CRORE, equity * nse.CRORE
            known = known_equity(index)
            if march not in known and f"{end:%Y-%m-%d}" not in known:  # (the supplied copies only matter then)
                known = known_equity(index + supplied_entries(symbol, index))
            check_balance(period, march_value, quarter_value, known)
        except (nse.StatementUnreadable, ValueError, zipfile.BadZipFile) as e:
            print(f"{symbol}: {item['category']} of {item['published']} ({item['url']}): no readable press release balance sheet ({e})", file=sys.stderr)
            return {**entry, "unreadable": str(e)}
        name = f"{entry['period']}_press_release_{PurePosixPath(item['url']).stem}.pdf"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(excerpt(pdf, [page]))
        print(f"{symbol}: new document {entry['title']}, published {item['published']}", file=sys.stderr)
        return {**entry, "file": name, "page": page + 1, "figures": {"equity": round(quarter_value, 6)}, "march_equity": {march: round(march_value, 6)}}

    def http_json(self, url: str):
        data = json.loads(self.http.get_bytes(url, cache=False))
        return data.get("data", []) if isinstance(data, dict) else data

    def _xbrl_list(self, code: str) -> list[dict]:
        """The XBRL of the consolidated quarterly results NSE lists: {period, published, url}, oldest first."""
        out = []
        for r in self.http_json(FINANCIAL_RESULTS.format(code=code)):
            url = r.get("xbrl") or ""
            if r.get("consolidated") != "Consolidated" or not url.endswith(".xml"):
                continue
            out.append({"period": f"{pd.Timestamp(r['toDate']):%Y-%m-%d}", "published": nse_time(r.get("broadCastDate"), r.get("exchdisstime")), "url": url})
        for r in self.http_json(INTEGRATED_RESULTS.format(code=code)):
            url = r.get("xbrl") or ""
            if r.get("consolidated") != "Consolidated" or not url.endswith(".xml"):
                continue
            out.append({"period": f"{pd.Timestamp(r['qe_Date']):%Y-%m-%d}", "published": nse_time(r.get("broadcast_Date"), r.get("creation_Date")), "url": url})
        return sorted(out, key=lambda d: d["published"])

    def _save_xbrl(self, symbol: str, folder: Path, d: dict) -> dict:
        content = self.http.get_bytes(d["url"], cache=False)
        parsed = nse.parse_xbrl(content)
        if f"{parsed.period.end_time:%Y-%m-%d}" != d["period"]:
            raise ValueError(f"the XBRL is of the quarter ended {parsed.period.end_time:%Y-%m-%d}, NSE lists it under {d['period']}")
        end = pd.Timestamp(d["period"])
        name = f"{d['period']}_xbrl_{PurePosixPath(d['url']).name}"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(content)
        title = nse.XBRL_TITLE.format(end=nse.period_end_text(end))
        print(f"{symbol}: new document {title}, published {d['published']}", file=sys.stderr)
        return {"kind": "xbrl", "period": d["period"], "title": title, "published": f"{d['published']:%Y-%m-%dT%H:%M:%S}", "url": d["url"], "file": name, "figures": figures(parsed)}

    def _check_statement(self, symbol: str, folder: Path, period: pd.Period, item: dict, index: list[dict]) -> dict:
        """Download an attachment that may be the quarter's results statement; its index entry, with the excerpt saved when it can be read."""
        entry = statement_entry(period, item)
        title = entry["title"]
        content = self.http.get_bytes(item["url"], cache=False)  # (a failed download raises: an ERROR, tried again on the next update)
        try:
            pdf = statement_pdf(content)
            texts = nse.page_texts(pdf)
            parsed = nse.parse_statement(pdf, period)
            statement, balance = nse.statement_pages(texts)
            entry["figures"] = figures(parsed)
            x = next((e for e in index if e["kind"] == "xbrl" and e["period"] == entry["period"]), None)
            if x is not None and not same_figures(entry["figures"], x["figures"]):
                raise nse.StatementUnreadable(f"{UNREADABLE_DIFFERS} ({entry['figures']} against {x['figures']})")
        except (nse.StatementUnreadable, ValueError, zipfile.BadZipFile) as e:
            print(f"{symbol}: {item['category']} of {item['published']} ({item['url']}): not a readable results statement ({e})", file=sys.stderr)
            return {**entry, "unreadable": str(e)}
        pages = sorted({p for p in (statement, balance) if p is not None})
        name = f"{entry['period']}_statement_{PurePosixPath(item['url']).stem}.pdf"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(excerpt(pdf, pages))
        print(f"{symbol}: new document {title}, published {item['published']}", file=sys.stderr)
        return {**entry, "file": name, "pages": [p + 1 for p in pages]}

    def _fetch_from_mirror(self, symbol: str, folder: Path, index: list[dict]) -> None:
        """Take the documents the scheduled workflow saved and this folder lacks from the repository mirror: the same files and index entries.
        Each document is registered as soon as its file is written; one that cannot be fetched is an error for that document only."""
        known = {(e["kind"], e["url"]) for e in index}
        for entry in self.mirror.read_json(symbol, "index.json"):
            if (entry["kind"], entry["url"]) in known:
                continue
            if entry.get("file"):
                try:
                    self.mirror.copy(symbol, folder, entry["file"])
                except Exception as e:
                    print(f"ERROR {symbol}: {entry['title']} ({entry['file']}) cannot be read from the repository mirror ({type(e).__name__}: {e}); not saved, tried again on the next update", file=sys.stderr)
                    continue
            index.append(entry)
            known.add((entry["kind"], entry["url"]))
            self._save(folder, index)

