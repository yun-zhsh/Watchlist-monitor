"""SK Hynix IR website (skhynix.com/ir): English consolidated financial statements and earnings presentations; DART for when the statements were filed.

The website is a single-page application; its pages are filled from a public JSON API (homeapi.skhynix.com/board/list), one "board" per page:
  - board 105 "Earnings Results": for each quarter since the fourth quarter of 2013, the date of the earnings conference call ("Oct 28, 2026/ 9:00 AM KST";
    the time is given from the first quarter of 2023 on) and the English earnings presentation (PDF).
  - board 101 "Audit (Review) Report": the English review reports (first three quarters) and audit reports (full year) of the consolidated financial
    statements (PDF), uploaded some weeks after the call.
The files are on the website's content delivery network ("filePath" of the API answer). The file names on the website are not used for the saved files
(some contain Korean words); the saved files are named <year>Q<quarter>_report.pdf or <year>Q<quarter>_presentation.pdf in data/filings/<symbol>/.

What is saved for each quarter (see skhynix.py for the parsing), one index entry per document:
  - presentation  an excerpt of the earnings presentation (the income statement summary and the capital structure page), for every quarter whose
                  presentation the parser reads: the early figures, public from the call;
  - report        an excerpt of the review or audit report (the statements and the earnings per share note: about 5-8 of 40-100 pages): the exact
                  figures, unless the report on the website is a scanned image without a text layer (1Q14, 1Q15, 3Q16, FY16, 1Q17, 2Q17, 1Q18 and
                  1Q19), whose presentation is then used for good.

Publication times, strictly point in time (see base.early_and_exact):
  - the presentation counts from the earnings call (the results are published shortly before it, before the market opens; the call is at 9:00 Korea
    time). The time of day comes from, in this order:
      1. the IR website (from the first quarter of 2023 on);
      2. the list of earnings conference call times in CALL_TIMES_FILE, from a FactSet event calendar supplied by the maintainer (every quarter from the
         fourth of 2013; all at 9:00 except 4Q14, 15:30, and 3Q17, 13:00), used only when its date is the website's date;
      3. otherwise only the date is known, and the figures are taken as published after the 15:30 close: they count from the next trading day.
  - the report's exact figures count only from the time the Korean statements were filed on DART (providers/dart.py: the quarterly or half-year
    report, or for the full year the submission of the audit report to the Korea Exchange): the English report carries no time and is a translation
    of them. From then on they replace the presentation's figures, each changed one noting "first published as X (earnings presentation)".
    With the DART API key (DART_API_KEY) a new report is saved once its Korean filing is found on DART, with the filing time ("dart" in the index).
  - exceptions, where the report keeps the time of the call (a slight look-ahead, noted with the figures): the quarters whose presentation the parser
    does not read (4Q14 and 4Q15, an older layout: "presentation_unreadable" in the index), and a report saved without its DART filing time (an update
    without the key prints a WARNING; a later update with the key looks the time up and the report then counts from it).

Cloud data centres: the file server refuses requests from Google Cloud (HTTP 403), while the JSON API answers. With the repository mirror set
(providers/mirror.py, only on the Cloud Run update job), a document whose file is refused is taken from what the scheduled workflow saved: the same
excerpt, byte for byte, with the same index entry (if the workflow has not saved it yet, it is an error for that quarter as before). A DART filing time
the update cannot look up itself (no key, or DART refuses the request) is taken from the mirror's index as well.
"""

from __future__ import annotations

import csv
import io
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
from pypdf import PdfReader, PdfWriter

from valuation_monitor.providers.base import Filing, Release, early_and_exact, save_index
from valuation_monitor.providers.dart import KEY_ENV, SEARCH_DAYS, DartClient, DartError, period_end
from valuation_monitor.providers.http import HttpClient
from valuation_monitor.providers.mirror import FilingsMirror, refused
from valuation_monitor.skhynix import deck_pages, is_deck_capital, is_deck_cash_flow, page_texts, parse_deck_texts, parse_report_texts, statement_pages

API = "https://homeapi.skhynix.com/board/list"
EARNINGS_BOARD = 105
REPORTS_BOARD = 101
FIRST_QUARTER = (2013, 4)  # the first quarter with an earnings call date on the website
CALL_TIMES_FILE = Path(__file__).with_name("skhynix_call_times.csv")
CALL_TIMES_COLUMNS = ["fiscal_year", "quarter", "date", "time", "time_zone", "source"]
SEOUL = ZoneInfo("Asia/Seoul")
DATE_ONLY_TIME = "15:30"  # the close of the Korea Exchange: published at the close counts from the next trading day
STATEMENTS_LAG_DAYS = 120  # the English reports have been seen 3 to 8 weeks after the call; after this many days they are taken to be public
CORP_CODE = "00164779"  # SK Hynix on DART
EARLY_KIND = "earnings presentation"  # what the early figures come from ("first published as X (earnings presentation)")
SCANNED_TEXT_LIMIT = 2000  # characters of text in the whole report: below this, and with no statement found, it is a scanned image without a text layer
CALL_RE = re.compile(r"(?P<date>[A-Z][a-z]{2,8} \d{1,2}, 20\d\d)(?: ?/ ?(?P<hour>\d{1,2}):(?P<minute>\d\d) ?(?P<ampm>AM|PM) KST)?")
TITLE_RE = re.compile(r"FY(?P<year>20\d\d) Q(?P<q>[1-4]) Earnings? Results")
NOTES = {
    "website": "the time of the earnings call on the SK Hynix IR website (the results are published shortly before it, before the market opens)",
    "list": "the time of the earnings conference call from a {source} event calendar supplied by the maintainer (the IR website gives only its date; the results release may come slightly earlier the same day)",
    "date": "the IR website gives only the date of the earnings call; taken as after the 15:30 close, so the figures count from the next trading day",
}
REPORT_NOTE = "the figures come from the English review or audit report, uploaded to the IR website weeks after the call"
REPLACED_NOTE = "its figures are replaced by those of the report, from the filing of its Korean statements on DART {filed:%Y-%m-%d %H:%M} (Korea time)"
EARLY_TIME_NOTES = {  # why a report keeps the time of the call
    "unreadable": "the earnings presentation of this quarter is in a layout the program does not read, so the report's figures keep the time of the call (a slight look-ahead: the reviewed figures were filed weeks later)",
    "no_dart": "the time the Korean statements were filed on DART is not known yet, so the report's figures keep the time of the call for now (a slight look-ahead)",
}
SCANNED_NOTE = "the report on the IR website is a scanned image without a text layer, so the figures come from the earnings presentation"


def board(http: HttpClient, bcode: int) -> dict:
    return json.loads(http.get_bytes(API, params={"bcode": bcode, "lang": "ENG", "page": 1, "pageSize": 200}))


def attachments(entry: dict) -> list[tuple[str, str]]:
    """(file name, link path) of the files of a board entry."""
    return [(entry[f"fileName{i}"], entry[f"fileUrl{i}"]) for i in range(1, 6) if entry.get(f"fileName{i}") and entry.get(f"fileUrl{i}")]


def parse_calls(answer: dict) -> dict[tuple[int, int], dict]:
    """The earnings board: {(fiscal year, quarter): {"date": Timestamp (day), "time": "HH:MM" or None, "presentation": link or None}}."""
    out = {}
    for e in answer.get("list", []):
        title, when = TITLE_RE.search(e.get("title") or ""), CALL_RE.search(e.get("eventDate") or "")
        if not (title and when):
            continue
        time = None
        if when.group("hour"):
            hour = int(when.group("hour")) % 12 + (12 if when.group("ampm") == "PM" else 0)
            time = f"{hour:02d}:{when.group('minute')}"
        decks = [path for name, path in attachments(e) if name.lower().endswith(".pdf") and re.search(r"(?i)presentation", name)]
        out[(int(title.group("year")), int(title.group("q")))] = {
            "date": pd.Timestamp(when.group("date")),
            "time": time,
            "presentation": answer.get("filePath", "") + decks[0] if decks else None,
        }
    return out


def report_period(name: str, year: int) -> int | None:
    """The quarter of a consolidated report file of the reports board (4 = the audit report of the full year), from its name; None for another file."""
    if re.search(r"(?i)separate|non-consolidat", name) or not re.search(r"(?i)consolidat|quarterly.review|audit.report", name):
        return None
    if m := re.search(r"(?:^|[^\d])([1-3])Q(?:[^\d]|$)", name):
        return int(m.group(1))
    if re.search(r"(?i)4Q|audit", name):
        return 4
    return None


def parse_reports(answer: dict) -> dict[tuple[int, int], str]:
    """The reports board: {(fiscal year, quarter): link of the consolidated review or audit report}."""
    out = {}
    for e in answer.get("list", []):
        m = re.match(r"(20\d\d) Audit ?\(Review\) Report", e.get("title") or "")
        if not m:
            continue
        year = int(m.group(1))
        for name, path in attachments(e):
            if name.lower().endswith(".pdf") and (quarter := report_period(name, year)) is not None:
                out[(year, quarter)] = answer.get("filePath", "") + path
    return out


def read_call_times(path: Path = CALL_TIMES_FILE) -> dict[tuple[int, int], tuple[pd.Timestamp, str]]:
    """The maintainer's list of earnings call times: {(fiscal year, quarter): (Korea time, source)}. An empty dict when there is no list."""
    if not path.exists():
        return {}
    rows = list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))))
    out = {}
    for r in rows:
        if list(r) != CALL_TIMES_COLUMNS:
            raise ValueError(f"{path.name}: expected the columns {','.join(CALL_TIMES_COLUMNS)}")
        local = pd.Timestamp(f"{r['date']} {r['time']}").tz_localize(ZoneInfo(r["time_zone"]))
        out[(int(r["fiscal_year"]), int(r["quarter"]))] = (local.tz_convert(SEOUL).tz_localize(None), r["source"])
    return out


def publication(call: dict, listed: tuple[pd.Timestamp, str] | None, symbol: str = "", period: str = "") -> tuple[pd.Timestamp, str]:
    """The publication time of a quarter (Korea time) and its explanation: the website's call time, else the listed one on the same day, else the close."""
    if call["time"]:
        return pd.Timestamp(f"{call['date']:%Y-%m-%d} {call['time']}"), NOTES["website"]
    if listed is not None:
        when, source = listed
        if when.normalize() == call["date"]:
            return when, NOTES["list"].format(source=source)
        print(f"{symbol}: {period} the listed call time {when} is not on the IR website's call date {call['date']:%Y-%m-%d}; ignored", file=sys.stderr)
    return pd.Timestamp(f"{call['date']:%Y-%m-%d} {DATE_ONLY_TIME}"), NOTES["date"]


def excerpt(pdf: bytes, pages: list[int]) -> bytes:
    """Keep only the given pages of the document (unchanged)."""
    reader = PdfReader(io.BytesIO(pdf))
    writer = PdfWriter()
    for i in pages:
        writer.add_page(reader.pages[i])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def title_of(year: int, quarter: int, kind: str) -> str:
    what = {"report": "consolidated financial statements", "presentation": "earnings presentation"}[kind]
    return f"SK Hynix {year} Q{quarter} {what}"


def lacks_equity_page(path: Path) -> bool:
    """Whether a saved presentation excerpt has neither a capital structure page with equity nor a statement of cash flows."""
    try:
        return not any(is_deck_capital(t) or is_deck_cash_flow(t) for t in page_texts(path.read_bytes()))
    except Exception:
        return False  # (not a readable PDF: left as it is)


def entry_key(e: dict) -> tuple[int, int, str]:
    return e["year"], e["quarter"], e["kind"]


def index_order(e: dict) -> tuple[str, bool]:
    """The order of the index: by the time of the call, the presentation before the report of the same quarter."""
    return e["published"], e["kind"] != "presentation"


def uses(index: list[dict]) -> list[tuple[dict, str]]:
    """How each saved document is used, in the order of the index: (entry, role), the role being
      "early"  the presentation of a quarter whose report has its DART filing time: provisional, from the call until that time;
      "exact"  that report: a correction of the presentation, from its DART filing time (see base.early_and_exact);
      "alone"  a document used on its own from the time of the call: the presentation of a quarter without a report (provisional until the report,
               or for good when the report is a scanned image), or a report that keeps the time of the call (no readable presentation, or no
               DART filing time yet; its presentation is then not used).
    """
    saved = {entry_key(e): e for e in index}
    out = []
    for e in index:
        y, q = e["year"], e["quarter"]
        if e["kind"] == "presentation":
            report = saved.get((y, q, "report"))
            if report is None:
                out.append((e, "alone"))
            elif report.get("dart"):
                out.append((e, "early"))
        else:
            out.append((e, "exact" if e.get("dart") and (y, q, "presentation") in saved else "alone"))
    return out


class SkHynixIrProvider:
    def __init__(
        self, http: HttpClient | None, archive_dir: str | Path = "data/filings", call_times: Path = CALL_TIMES_FILE, mirror: FilingsMirror | None = None,
        dart: DartClient | None = None,
    ):
        self.http = http
        self.archive_dir = Path(archive_dir)
        self.call_times = call_times
        self.mirror = mirror  # where the saved documents are taken from when the IR website refuses the request (see providers/mirror.py)
        self.dart = dart  # DART with the API key (providers/dart.py); None without a key: a new report keeps the time of the call
        self._mirrored: list[dict] | None = None  # the mirror's index, read once per update
        self._dart_failed = False  # a DART request failed in this update: no more are made until the next one
        self._without_key: list[str] = []  # the quarters whose DART filing time could not be looked up for want of a key, in this update
        self._unreadable: set[tuple[int, int]] = set()  # the quarters whose presentation the parser does not read, found in this update
        self.now = pd.Timestamp.now  # (Korea time is not needed: it only bounds how long a report waits for its DART filing)

    def _index(self, symbol: str) -> tuple[Path, list[dict]]:
        folder = self.archive_dir / symbol.upper()
        path = folder / "index.json"
        return folder, json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    def release_info(self, symbol: str) -> dict[str, Release]:
        """For each report that keeps the time of the call: its figures were published at the call, the report itself came out later (url -> Release).

        A report counted from its DART filing time is a record of its own (the presentation before it is another), so it has none. The upload day of a
        report is not recorded, so `public_by` is an upper bound: STATEMENTS_LAG_DAYS after the call. Reads only the saved index."""
        _, index = self._index(symbol)
        out = {}
        for e, role in uses(index):
            if e["kind"] == "report" and role == "alone":
                called = pd.Timestamp(e["published"])
                out[e["url"]] = Release(called, "earnings call", e.get("presentation"), None, called + pd.Timedelta(days=STATEMENTS_LAG_DAYS))
        return out

    def results_announcements(self, symbol: str, since: datetime) -> list[Filing]:
        """All saved quarters whose call is after `since`, in ascending order of publication time (new documents are fetched first)."""
        folder, index = self._index(symbol)
        before = json.dumps(index, sort_keys=True)
        self._mirrored = None
        self._dart_failed = False
        self._without_key = []
        self._unreadable = set()
        failed: list[str] = []
        try:
            self._fetch_new(symbol, since, folder, index, failed)
        except Exception as e:
            if self.mirror is not None and refused(e):
                print(f"{symbol}: the SK Hynix IR website refused the request ({e}); taking the saved quarters from the repository mirror", file=sys.stderr)
                try:
                    self._sync_from_mirror(symbol, folder, index, pd.Timestamp(since))
                except Exception as m:
                    if not index:
                        raise RuntimeError(f"the SK Hynix IR website refused the request ({e}) and the repository mirror cannot be read ({type(m).__name__}: {m})") from m
                    print(f"{symbol}: cannot read the repository mirror ({type(m).__name__}: {m}); using the {len(index)} saved quarters", file=sys.stderr)
            elif not index:
                raise
            else:
                print(f"{symbol}: cannot reach the SK Hynix IR website ({e}); using the {len(index)} saved quarters", file=sys.stderr)
        if self._without_key:
            print(
                f"WARNING {symbol}: no DART API key ({KEY_ENV} is not set), so the filing time of the Korean statements of {', '.join(self._without_key)} "
                "is not known; their reports keep the time of the call until an update with the key looks it up",
                file=sys.stderr,
            )
        if not index and failed:
            raise RuntimeError(f"no SK Hynix filing is available: none is saved, and {len(failed)} quarters could not be downloaded or read (see the ERROR lines above)")
        if json.dumps(index, sort_keys=True) != before:  # what was fetched is recorded even when the website failed after it
            index.sort(key=index_order)
            save_index(folder / "index.json", index)

        since_ts = pd.Timestamp(since)
        early: dict[tuple[int, int], Filing] = {}
        filings = []
        exact = {(e["year"], e["quarter"]): e for e, role in uses(index) if role == "exact"}
        reports = {(e["year"], e["quarter"]): e for e in index if e["kind"] == "report"}
        for e, role in uses(index):
            if pd.Timestamp(e["published"]) < since_ts:
                continue
            f = self._filing(folder, e, role)
            if e["kind"] == "presentation" and (previous := reports.get((e["year"] - 1, 4) if e["quarter"] == 1 else (e["year"], e["quarter"] - 1))):
                f.attachments = {"previous_report": (folder / previous["file"]).read_bytes()}  # its equity, for a presentation without one (skhynix.estimate_equity)
            if role == "early":
                f.note = "; ".join(x for x in (f.note, REPLACED_NOTE.format(filed=pd.Timestamp(exact[(e["year"], e["quarter"])]["dart"]["filed"]))) if x)
                early[(e["year"], e["quarter"])] = f
            elif role == "exact" and (e["year"], e["quarter"]) in early:
                filings += early_and_exact(early.pop((e["year"], e["quarter"])), f, EARLY_KIND)  # the presentation from the call, the report from its DART time
            else:
                filings.append(f)
        return sorted(filings + list(early.values()), key=lambda f: f.published)

    def _filing(self, folder: Path, e: dict, role: str) -> Filing:
        if e["kind"] == "presentation":
            published = pd.Timestamp(e["published"])
            notes = [e["time_note"], SCANNED_NOTE if role == "alone" and not e.get("provisional") else ""]
        elif role == "exact":
            published = pd.Timestamp(e["dart"]["filed"])
            notes = [e["dart"]["note"], REPORT_NOTE]
        else:
            published = pd.Timestamp(e["published"])
            notes = [e["time_note"], REPORT_NOTE, EARLY_TIME_NOTES["unreadable" if e.get("presentation_unreadable") else "no_dart"]]
        return Filing(
            title=title_of(e["year"], e["quarter"], e["kind"]),
            published=published,
            url=e["url"],
            content=(folder / e["file"]).read_bytes(),
            provisional=e["kind"] == "presentation" and role == "alone" and bool(e.get("provisional")),
            note="; ".join(n for n in notes if n),
        )

    def _fetch_new(self, symbol: str, since: datetime, folder: Path, index: list[dict], failed: list[str] | None = None) -> None:
        """Fetch the documents not saved yet, appending each to `index` (or completing its entry) as soon as it is written: for each quarter its
        presentation, its report, and the DART filing time of the report. A document that cannot be downloaded or read is an error for that document
        only: it is reported and tried again on the next update, and the others are still fetched; with the repository mirror, a document whose file
        the website refuses is taken from the mirror. The quarters with such an error are added to `failed`. Raises only when the boards of the IR
        website cannot be read."""
        calls = parse_calls(board(self.http, EARNINGS_BOARD))
        reports = parse_reports(board(self.http, REPORTS_BOARD))
        listed = read_call_times(self.call_times)
        since_ts = pd.Timestamp(since)
        saved = {entry_key(e): e for e in index}

        def store(new: dict | None) -> None:
            if new is None:
                return
            old = saved.get(entry_key(new))
            if old is not None:
                index.remove(old)
                if old["file"] != new["file"]:
                    (folder / old["file"]).unlink(missing_ok=True)
            index.append(new)
            saved[entry_key(new)] = new
            presentation = saved.get((new["year"], new["quarter"], "presentation"))
            if new["kind"] == "report" and presentation is not None:
                presentation["provisional"] = False  # (also when the report came from the mirror)

        for (year, quarter), call in sorted(calls.items()):
            period = f"{year}Q{quarter}"
            if (year, quarter) < FIRST_QUARTER:
                continue
            published, time_note = publication(call, listed.get((year, quarter)), symbol, period)
            stamp = f"{published:%Y-%m-%dT%H:%M:%S}"
            changed = False
            for kind in ("presentation", "report"):
                old = saved.get((year, quarter, kind))
                if old is not None and (old["published"], old["time_note"]) != (stamp, time_note):
                    old.update(published=stamp, time_note=time_note)  # e.g. a call time listed since it was saved
                    changed = True
            if changed:
                print(f"{symbol}: {period} publication time changed to {published} ({time_note})", file=sys.stderr)
            if published < since_ts:
                continue
            entry = {"year": year, "quarter": quarter, "published": stamp, "time_note": time_note, "presentation": call["presentation"]}
            report, presentation = saved.get((year, quarter, "report")), saved.get((year, quarter, "presentation"))
            scanned = report is None and presentation is not None and not presentation.get("provisional")  # the report was a scanned image
            unreadable = bool((report or {}).get("presentation_unreadable"))
            if presentation is None and not unreadable:
                self._step(symbol, folder, year, quarter, "presentation", saved, store, failed,
                           lambda: self._fetch_presentation(symbol, folder, entry, report, reports.get((year, quarter)) is not None))
                unreadable = (year, quarter) in self._unreadable
            presentation = saved.get((year, quarter, "presentation"))
            if presentation is not None and not presentation.get("no_equity_page") and lacks_equity_page(folder / presentation["file"]):
                # saved before the statement of cash flows was kept for a presentation without equity (skhynix.estimate_equity): downloaded again
                self._step(symbol, folder, year, quarter, "presentation", saved, store, failed,
                           lambda: self._fetch_presentation(symbol, folder, entry, report, reports.get((year, quarter)) is not None))
                presentation = saved.get((year, quarter, "presentation"))
                if presentation is not None and self.mirror is None and lacks_equity_page(folder / presentation["file"]):
                    presentation["no_equity_page"] = True  # (not downloaded again; with the mirror, asked again until the mirror has the new excerpt)
            if report is None and not scanned and reports.get((year, quarter)) is not None and (presentation is not None or unreadable):
                # (a report waits while its presentation could not be fetched: an ERROR above, tried again on the next update)
                self._step(symbol, folder, year, quarter, "report", saved, store, failed,
                                 lambda: self._fetch_report(symbol, folder, entry, reports[(year, quarter)], saved))
            report = saved.get((year, quarter, "report"))
            if report is not None and not report.get("dart") and (year, quarter, "presentation") in saved:
                record = self._dart_filing(symbol, year, quarter)
                if record is not None:
                    report["dart"] = record
                    print(f"{symbol}: {period} report counts from the DART filing time {record['filed']} ({record['kind']})", file=sys.stderr)

    def _step(self, symbol: str, folder: Path, year: int, quarter: int, kind: str, saved: dict, store, failed: list[str] | None, fetch) -> None:
        """Run one document's fetch; an error is reported for that document only (with the mirror, a refused file is taken from it)."""
        period = f"{year}Q{quarter}"
        try:
            store(fetch())
            return
        except Exception as e:
            if self.mirror is not None and refused(e):
                try:
                    store(self._from_mirror(symbol, folder, year, quarter, kind, e, saved.get((year, quarter, kind))))
                    return
                except Exception as m:
                    print(
                        f"ERROR {symbol}: {period} {kind} cannot be read ({type(e).__name__}: {e}) nor taken from the repository mirror ({type(m).__name__}: {m}); "
                        "not saved, tried again on the next update",
                        file=sys.stderr,
                    )
            else:
                print(f"ERROR {symbol}: {period} {kind} cannot be read ({type(e).__name__}: {e}); not saved, tried again on the next update", file=sys.stderr)
            if failed is not None and period not in failed:
                failed.append(period)

    def _fetch_presentation(self, symbol: str, folder: Path, entry: dict, report: dict | None, report_listed: bool) -> dict | None:
        """Download the quarter's presentation and save its excerpt; returns its index entry. Provisional while the quarter has no report.

        When the quarter has a report (saved, or listed on the website) and its presentation is missing or in a layout the parser does not
        read, the quarter is noted in self._unreadable and the report marked (presentation_unreadable): it keeps the time of the call, and the
        presentation is not tried again. Without a report that is an error: the quarter would have nothing to read."""
        year, quarter = entry["year"], entry["quarter"]
        title = f"SK Hynix {year} Q{quarter}"

        def unreadable(why: str) -> None:
            self._unreadable.add((year, quarter))
            if report is not None:
                report["presentation_unreadable"] = True
            print(f"{symbol}: {year}Q{quarter} {why}; its report keeps the time of the call", file=sys.stderr)

        if entry["presentation"] is None:
            if report is not None or report_listed:
                unreadable("has no earnings presentation on the IR website")
            return None
        pdf = self.http.get_bytes(entry["presentation"], cache=False)
        texts = page_texts(pdf)
        try:
            pages = deck_pages(texts)
            parse_deck_texts(title, [texts[i] for i in pages])
        except ValueError as e:
            if report is None and not report_listed:
                raise
            unreadable(f"earnings presentation cannot be read ({e})")
            return None
        name = f"{year}Q{quarter}_presentation.pdf"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(excerpt(pdf, pages))
        print(f"{symbol}: {year}Q{quarter} earnings presentation saved (earnings call {entry['published']})", file=sys.stderr)
        return {**entry, "kind": "presentation", "url": entry["presentation"], "file": name, "provisional": report is None}

    def _fetch_report(self, symbol: str, folder: Path, entry: dict, link: str, saved: dict) -> dict | None:
        """Download the quarter's report and save its excerpt; returns its index entry, or None when nothing is saved yet.

        With the DART API key the report is saved once the Korean statements are filed on DART (it then counts from that time); before that the
        presentation stays in use. A scanned report (no text layer) is not saved: the presentation is then used for good."""
        year, quarter = entry["year"], entry["quarter"]
        period = f"{year}Q{quarter}"
        presentation = saved.get((year, quarter, "presentation"))
        record = None
        if presentation is not None:
            record = self._dart_filing(symbol, year, quarter)
            if record is None and self.dart is not None and self._dart_failed:
                return None  # (the ERROR above): tried again on the next update
            if record is None and self.dart is not None and self.now() <= period_end(year, quarter) + pd.Timedelta(days=SEARCH_DAYS):
                print(f"{symbol}: the {period} English report is out but its Korean statements are not on DART yet; the earnings presentation stays in use", file=sys.stderr)
                return None
            if record is None and self.dart is not None:
                print(f"WARNING {symbol}: no DART filing of the {period} statements was found; the report keeps the time of the call", file=sys.stderr)
        pdf = self.http.get_bytes(link, cache=False)
        texts = page_texts(pdf)
        pages = statement_pages(texts)
        if sum(len(t) for t in texts) < SCANNED_TEXT_LIMIT and not pages:
            if presentation is not None:
                presentation["provisional"] = False
                print(f"{symbol}: {period} report is a scanned image; keeping the earnings presentation ({entry['published']})", file=sys.stderr)
            else:
                print(f"{symbol}: {period} report is a scanned image and the earnings presentation is not saved; tried again on the next update", file=sys.stderr)
            return None
        parse_report_texts(f"SK Hynix {year} Q{quarter}", [texts[i] for i in pages])  # raises on a layout the parser cannot read: nothing is saved
        name = f"{year}Q{quarter}_report.pdf"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(excerpt(pdf, pages))
        if presentation is not None:
            presentation["provisional"] = False
        print(f"{symbol}: new report {period} (earnings call {entry['published']}" + (f", DART filing {record['filed']})" if record else ")"), file=sys.stderr)
        new = {**entry, "kind": "report", "url": link, "file": name}
        if presentation is None:
            new["presentation_unreadable"] = True  # (the presentation step reported why)
        if record is not None:
            new["dart"] = record
        return new

    def _dart_filing(self, symbol: str, year: int, quarter: int) -> dict | None:
        """The DART filing record of the quarter's statements (see DartFiling.record), from DART, else from the repository mirror; None when unknown."""
        period = f"{year}Q{quarter}"
        if self.dart is not None and not self._dart_failed:
            try:
                filing = self.dart.exact_filing(CORP_CODE, year, quarter)
                return filing.record() if filing is not None else None
            except DartError as e:
                if not (e.refused and self.mirror is not None):
                    print(f"ERROR {symbol}: {period} DART filing time cannot be looked up ({e}); tried again on the next update", file=sys.stderr)
                    self._dart_failed = True
                    return None
        if self.mirror is not None:
            try:
                mirrored = next((e for e in self._mirror_index(symbol) if entry_key(e) == (year, quarter, "report")), None)
            except Exception as m:
                print(f"{symbol}: cannot read the repository mirror for the {period} DART filing time ({type(m).__name__}: {m})", file=sys.stderr)
                return None
            if mirrored is not None and mirrored.get("dart"):
                print(f"{symbol}: {period} DART filing time taken from the repository mirror", file=sys.stderr)
                return dict(mirrored["dart"])
        if self.dart is None and period not in self._without_key:
            self._without_key.append(period)
        return None

    def _mirror_index(self, symbol: str) -> list[dict]:
        if self._mirrored is None:
            self._mirrored = self.mirror.read_json(symbol, "index.json")
        return self._mirrored

    def _take(self, symbol: str, folder: Path, mirrored: dict, old: dict | None) -> dict | None:
        """Save the mirror's record of a document (its file and index entry, unchanged); None when it is what is saved already.
        A DART filing time saved here that the mirror does not have yet is kept."""
        new = dict(mirrored)
        if old is not None and old.get("dart") and not new.get("dart"):
            new["dart"] = old["dart"]
        if old is not None and old == new:
            return None
        if old is None or old["file"] != new["file"] or not (folder / new["file"]).exists():
            self.mirror.copy(symbol, folder, new["file"])
        return new

    def _from_mirror(self, symbol: str, folder: Path, year: int, quarter: int, kind: str, error: Exception, old: dict | None) -> dict | None:
        """The document the website refused to deliver, from the repository mirror (raises when the mirror has not saved it yet)."""
        mirrored = next((e for e in self._mirror_index(symbol) if entry_key(e) == (year, quarter, kind)), None)
        if mirrored is None:
            raise LookupError(f"the repository mirror has not saved the {year}Q{quarter} {kind} yet")
        print(f"{symbol}: {year}Q{quarter} {kind} refused by the IR website ({error}); taking it from the repository mirror", file=sys.stderr)
        return self._take(symbol, folder, mirrored, old)

    def _sync_from_mirror(self, symbol: str, folder: Path, index: list[dict], since: pd.Timestamp) -> None:
        """Every document of the mirror for a call since `since` that is not saved here, or saved differently (e.g. still provisional)."""
        saved = {entry_key(e): e for e in index}
        for mirrored in self._mirror_index(symbol):
            key = entry_key(mirrored)
            old = saved.get(key)
            if pd.Timestamp(mirrored["published"]) < since:
                continue
            try:
                new = self._take(symbol, folder, mirrored, old)
            except Exception as e:
                print(f"ERROR {symbol}: {key[0]}Q{key[1]} {key[2]} cannot be read from the repository mirror ({type(e).__name__}: {e}); not saved, tried again on the next update", file=sys.stderr)
                continue
            if new is None:
                continue
            if old is not None:
                index.remove(old)
                if old["file"] != new["file"]:
                    (folder / old["file"]).unlink(missing_ok=True)
            index.append(new)
            saved[key] = new
