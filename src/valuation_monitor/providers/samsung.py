"""Samsung Electronics IR website (samsung.com/global/ir): English consolidated financial statements, the earnings call presentations and the call schedule;
DART for when the statements were filed.

What is saved for each quarter in data/filings/<symbol>/, one index entry per document ("kind"):
  - statements  the consolidated statement of income (soi) and of financial position (bs), and the page of the notes with the earnings per share
                note: the exact figures (reviewed or audited);
  - deck        from 2018 on, an excerpt of the earnings call presentation (the income statement and the financial position pages): the early
                figures, before the auditors' review (see kifrs.parse_kifrs_deck). A deck that cannot be read is recorded without a file
                ("unreadable": why), so that it is not downloaded again.

Publication times, strictly point in time (see base.early_and_exact):
  - the deck counts from the quarter's Earnings Conference Call announced on the IR "Events" page (recorded for every quarter since 2009, e.g.
    "3Q26 Earnings Conference Call, October 29, 2026, 10:00 a.m. KST"; up to 2014 only the date is given and 10:00 is assumed). The calls are all
    before the Korea Exchange close (15:30), so the effective trading day is the day of the call.
  - the statements carry no publication time; the English version is uploaded about three weeks after the call and is a translation of the Korean
    statements filed on DART. From 2018 on their exact figures count only from the time of that Korean filing (providers/dart.py: the quarterly or
    half-year report, or for the full year the submission of the audit report to the Korea Exchange), and from then on replace the deck's figures,
    each changed one noting "first published as X (earnings call presentation)". With the DART API key (DART_API_KEY) new statements are saved once
    their Korean filing is found on DART, with the filing time ("dart" in the index); saved statements without it are looked up.
  - exceptions, where the statements keep the time of the call (a slight look-ahead, noted with the figures): 2014 to 2017 (the maintainer's
    decision: their decks are not read), the quarters whose deck cannot be read, and statements saved without their DART filing time (an update
    without the key prints a WARNING; a later update with the key looks the time up and they then count from it).
  - the deck of a quarter whose statements are not out yet is provisional, as before.
A DART filing time the update cannot look up itself because DART refuses the request is taken from the repository mirror's index (providers/mirror.py,
only on the Cloud Run update job), when it has one.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd
from bs4 import BeautifulSoup

from valuation_monitor import kifrs
from valuation_monitor.kifrs import DECK_FROM_YEAR, eps_note_pages
from valuation_monitor.providers.base import Filing, Release, early_and_exact, save_index
from valuation_monitor.providers.dart import KEY_ENV, SEARCH_DAYS, DartClient, DartError, period_end
from valuation_monitor.providers.http import HttpClient
from valuation_monitor.providers.mirror import FilingsMirror

BASE = "https://images.samsung.com/is/content/samsung/assets/global/ir/docs/"
STATEMENT_PAGES = [
    "https://www.samsung.com/global/ir/financial-information/audited-financial-statements/",
    "https://www.samsung.com/global/ir/financial-information/earnings-release/",
]
EVENTS_PAGE = "https://www.samsung.com/global/ir/ir-events-presentations/events/"
STATEMENT_RE = re.compile(r"(?P<year>20\d\d)_con_quarter0(?P<q>[1-4])_(?P<kind>soi|bs|note)(?P<variant>_[a-z0-9]+)?\.pdf")
CALL_RE = re.compile(r"^(?P<q>[1-4])Q ?(?:FY)?(?P<year>\d{2}|\d{4}) Earnings Conference Call")
CALL_TIME_RE = re.compile(r"^(?P<date>[A-Z][a-z]+ \d{1,2}, \d{4})(?:, (?P<hour>\d{1,2}):(?P<minute>\d\d) a\.m\. KST)?")
DECK_RE = re.compile(r"(?P<year>20\d\d)_(?P<q>[1-4])Q_conference_eng\w*\.pdf")
DECK_LINK_RE = re.compile(r"(?:https:)?//images\.samsung\.com/[\w/.-]*?/(?P<name>[\w.-]+\.pdf)")  # the decks of 2018 to 2020 are in another folder than BASE
DEFAULT_CALL_TIME = "10:00"
STATEMENTS_LAG_DAYS = 60  # the English statements have been seen 2 to 5 weeks after the call; after this many days they are taken to be public
CORP_CODE = "00126380"  # Samsung Electronics on DART
EARLY_KIND = "earnings call presentation"
EARLIER_RULE_NOTE = (
    "the figures of these statements count from the earnings call, before the English statements were uploaded (the rule kept for 2014 to 2017, "
    "whose call presentations are not read: the maintainer's decision)"
)
REPLACED_NOTE = "its figures are replaced by those of the statements filed on DART {filed:%Y-%m-%d %H:%M} (Korea time)"
CALL_TIME_NOTES = {
    "unreadable": "the earnings call presentation of this quarter cannot be read, so the figures of these statements count from the earnings call, before they were uploaded",
    "no_dart": "the DART filing time of the Korean statements is not recorded (no API key when they were saved), so their figures count from the earnings call, before they were uploaded",
}


def parse_calls(html: str) -> dict[tuple[int, int], pd.Timestamp]:
    """Time of each quarter's earnings call on the Events page (Korea time): {(fiscal year, quarter): time}."""
    lines = [" ".join(t.split()) for t in BeautifulSoup(html, "lxml").get_text("\n").split("\n") if t.strip()]
    calls: dict[tuple[int, int], pd.Timestamp] = {}
    for line, nxt in zip(lines, lines[1:]):
        c, t = CALL_RE.match(line), CALL_TIME_RE.match(nxt)
        if not (c and t):
            continue
        year = int(c.group("year")) + (2000 if len(c.group("year")) == 2 else 0)
        quarter = int(c.group("q"))
        when = pd.Timestamp(f"{t.group('date')} {t.group('hour') or DEFAULT_CALL_TIME.split(':')[0]}:{t.group('minute') or DEFAULT_CALL_TIME.split(':')[1]}")
        quarter_end = pd.Timestamp(year=year, month=quarter * 3, day=1) + pd.offsets.MonthEnd(0)
        if not pd.Timedelta(days=15) <= when - quarter_end <= pd.Timedelta(days=60):  # a few entries on the page have a wrong year
            continue
        calls[(year, quarter)] = when
    return calls


def discover(html_pages: list[str]) -> dict[tuple[int, int], dict[str, str]]:
    """Find the financial statement file links of each quarter on the page: {(year, quarter): {"soi": link, "bs": link}}."""
    statements: dict[tuple[int, int], dict[str, str]] = {}
    for html in html_pages:
        for name in sorted(set(re.findall(r"[\w.-]+\.pdf", html))):
            if m := STATEMENT_RE.fullmatch(name):
                kinds = statements.setdefault((int(m.group("year")), int(m.group("q"))), {})
                # when the same statement has several versions (_new, _1), take the suffixed one: it is a corrected re-upload
                if m.group("kind") not in kinds or m.group("variant"):
                    kinds[m.group("kind")] = BASE + name
    return statements


def discover_decks(html_pages: list[str]) -> dict[tuple[int, int], str]:
    """Links of the earnings call presentations: {(year, quarter): link}."""
    decks = {}
    for html in html_pages:
        links = {m["name"]: "https:" + m.group(0).removeprefix("https:") for m in DECK_LINK_RE.finditer(html)}
        for name in sorted(set(re.findall(r"[\w.-]+\.pdf", html))):
            if m := DECK_RE.fullmatch(name):
                decks[(int(m.group("year")), int(m.group("q")))] = links.get(name, BASE + name)
    return decks


def earlier_statements(folder: Path, year: int, quarter: int, statements: dict[tuple[int, int], dict]) -> dict[tuple[int, int], tuple[bytes, bytes | None]]:
    """The saved statements (soi, EPS note) of the earlier quarters an estimate of a deck's attributable net profit and EPS needs
    (kifrs.estimate_from_net_profit): the previous quarter, the first three quarters of its year when it is a fourth quarter, and those of the
    deck's own year for a fourth-quarter deck."""
    previous = previous_quarter(year, quarter)
    needed = [previous] + ([(previous[0], q) for q in (1, 2, 3)] if previous[1] == 4 else []) + ([(year, q) for q in (1, 2, 3)] if quarter == 4 else [])
    out = {}
    for y, q in needed:
        if (s := statements.get((y, q))) is not None:
            out[(y, q)] = ((folder / s["files"]["soi"]).read_bytes(), (folder / s["files"]["note"]).read_bytes() if s["files"].get("note") else None)
    return out


def migrate(index: list[dict]) -> None:
    """Index entries saved before the "kind" field: a provisional entry was the deck of a quarter without statements."""
    for e in index:
        if "kind" not in e:
            e["kind"] = "deck" if e.pop("provisional", False) else "statements"


def index_order(e: dict) -> tuple[str, bool]:
    """The order of the index: by the time of the call, the deck before the statements of the same quarter."""
    return e["published"], e["kind"] != "deck"


def uses(index: list[dict]) -> list[tuple[dict, str]]:
    """How each saved document is used, in the order of the index: (entry, role), the role being
      "early"  the deck of a quarter whose statements have their DART filing time: provisional, from the call until that time;
      "exact"  those statements: a correction of the deck, from their DART filing time (see base.early_and_exact);
      "alone"  a document used on its own from the time of the call: the deck of a quarter without statements (provisional), or statements
               that keep the time of the call (2014 to 2017, no readable deck, or no DART filing time; the deck is then not used).
    """
    saved = {(e["year"], e["quarter"], e["kind"]): e for e in index}
    out = []
    for e in index:
        y, q = e["year"], e["quarter"]
        deck = saved.get((y, q, "deck"))
        readable = deck is not None and not deck.get("unreadable")
        if e["kind"] == "deck":
            statements = saved.get((y, q, "statements"))
            if not readable:
                continue
            if statements is None:
                out.append((e, "alone"))
            elif statements.get("dart"):
                out.append((e, "early"))
        else:
            out.append((e, "exact" if e.get("dart") and readable else "alone"))
    return out


def previous_quarter(year: int, quarter: int) -> tuple[int, int]:
    return (year - 1, 4) if quarter == 1 else (year, quarter - 1)


class SamsungIrProvider:
    def __init__(self, http: HttpClient | None, archive_dir: str | Path = "data/filings", mirror: FilingsMirror | None = None, dart: DartClient | None = None):
        self.http = http
        self.archive_dir = Path(archive_dir)
        self.mirror = mirror  # only for DART filing times DART refuses to give (see the module docstring)
        self.dart = dart  # DART with the API key (providers/dart.py); None without a key: new statements keep the time of the call
        self._mirrored: list[dict] | None = None
        self._dart_failed = False  # a DART request failed in this update: no more are made until the next one
        self._without_key: list[str] = []  # the quarters whose DART filing time could not be looked up for want of a key, in this update
        self.now = pd.Timestamp.now  # (only bounds how long statements wait for their DART filing)

    def _index(self, symbol: str) -> tuple[Path, list[dict]]:
        folder = self.archive_dir / symbol.upper()
        path = folder / "index.json"
        index = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        migrate(index)
        return folder, index

    def release_info(self, symbol: str) -> dict[str, Release]:
        """For statements that keep the time of the call: their figures were public at the call, the statements came out later (url -> Release).

        Statements counted from their DART filing time are a record of their own (the deck before them is another), so they have none. The upload day
        of the statements is not recorded (the file dates on the website are unreliable), so `public_by` is an upper bound: STATEMENTS_LAG_DAYS after
        the call. Reads only the saved index.
        """
        _, index = self._index(symbol)
        out = {}
        for e, role in uses(index):
            if e["kind"] == "statements" and role == "alone":
                called = pd.Timestamp(e["published"])
                out[e["url"]] = Release(called, "earnings call presentation", None, None, called + pd.Timedelta(days=STATEMENTS_LAG_DAYS))
        return out

    def results_announcements(self, symbol: str, since: datetime) -> list[Filing]:
        """All quarterly results whose call is after `since`, in ascending order of publication time."""
        folder, index = self._index(symbol)
        path = folder / "index.json"
        before = json.dumps(index, sort_keys=True)  # (an index saved before the "kind" field is read as migrated, and written only with a real change)
        self._mirrored = None
        self._dart_failed = False
        self._without_key = []
        try:
            self._fetch_new(symbol, since, folder, index)
        except Exception as e:
            if not index:
                raise
            print(f"{symbol}: cannot reach the Samsung IR website ({e}); using the {len(index)} saved documents", file=sys.stderr)
        if self._without_key:
            print(
                f"WARNING {symbol}: no DART API key ({KEY_ENV} is not set), so the filing time of the Korean statements of {', '.join(self._without_key)} "
                "is not known; their English statements keep the time of the call until an update with the key looks it up",
                file=sys.stderr,
            )
        if json.dumps(index, sort_keys=True) != before:
            index.sort(key=index_order)
            save_index(path, index)

        since_ts = pd.Timestamp(since)
        statements = {(e["year"], e["quarter"]): e for e in index if e["kind"] == "statements"}
        early: dict[tuple[int, int], Filing] = {}
        filings = []
        for e, role in uses(index):
            if pd.Timestamp(e["published"]) < since_ts:
                continue
            if e["kind"] == "deck":
                prev = statements.get(previous_quarter(e["year"], e["quarter"]))
                if prev is None:
                    continue  # the equity estimate needs the previous quarter's statements
                f = self._deck_filing(folder, e, prev, statements)
                if role == "early":
                    exact = statements[(e["year"], e["quarter"])]
                    f.note = REPLACED_NOTE.format(filed=pd.Timestamp(exact["dart"]["filed"]))
                    early[(e["year"], e["quarter"])] = f
                else:
                    filings.append(f)
                continue
            f = self._statements_filing(folder, e, role)
            if role == "exact" and (e["year"], e["quarter"]) in early:
                filings += early_and_exact(early.pop((e["year"], e["quarter"])), f, EARLY_KIND)  # the deck from the call, the statements from their DART time
            else:
                filings.append(f)
        return sorted(filings + list(early.values()), key=lambda f: f.published)

    @staticmethod
    def _deck_filing(folder: Path, e: dict, prev: dict, statements: dict) -> Filing:
        """The deck, with the previous quarter's statement of financial position (the equity estimate) and the statements of the earlier quarters
        that an estimate of its attributable net profit and EPS needs (kifrs.estimate_from_net_profit: only the 2018 decks use them)."""
        attachments = {"previous_bs": (folder / prev["files"]["bs"]).read_bytes()}
        for (y, q), (soi, note) in earlier_statements(folder, e["year"], e["quarter"], statements).items():
            attachments[f"soi {y}Q{q}"] = soi
            if note is not None:
                attachments[f"note {y}Q{q}"] = note
        return Filing(
            title=f"Samsung Electronics {e['quarter']}Q {e['year']} {EARLY_KIND}",
            published=pd.Timestamp(e["published"]),
            url=e["url"],
            content=(folder / e["files"]["deck"]).read_bytes(),
            attachments=attachments,
            provisional=True,
        )

    @staticmethod
    def _statements_filing(folder: Path, e: dict, role: str) -> Filing:
        if role == "exact":
            published, note = pd.Timestamp(e["dart"]["filed"]), e["dart"]["note"]
        else:
            published = pd.Timestamp(e["published"])
            if e["year"] < DECK_FROM_YEAR:
                note = EARLIER_RULE_NOTE
            elif e.get("dart"):
                note = CALL_TIME_NOTES["unreadable"]
            else:
                note = CALL_TIME_NOTES["no_dart"]
        attachments = {"bs": (folder / e["files"]["bs"]).read_bytes()}
        if e["files"].get("note"):
            attachments["note"] = (folder / e["files"]["note"]).read_bytes()  # EPS note page: weighted average shares
        return Filing(
            title=f"Samsung Electronics {e['quarter']}Q {e['year']} consolidated financial statements",
            published=published,
            url=e["url"],
            content=(folder / e["files"]["soi"]).read_bytes(),
            attachments=attachments,
            note=note,
        )

    def _save_eps_note(self, folder: Path, year: int, quarter: int, kinds: dict[str, str]) -> str | None:
        """Download the note PDF and save only the page with the EPS note; return None if the file is missing or the note cannot be found (shares are then implied)."""
        if "note" not in kinds:
            return None
        cut = eps_note_pages(self.http.get_bytes(kinds["note"], cache=False))
        if cut is None:
            return None
        name = f"{year}Q{quarter}_{kinds['note'].rsplit('/', 1)[-1].replace('.pdf', '')}_eps.pdf"
        (folder / name).write_bytes(cut)
        return name

    def _fetch_new(self, symbol, since, folder, index) -> None:
        pages = [self.http.get_bytes(url).decode("utf-8", "replace") for url in STATEMENT_PAGES]
        statements = discover(pages)
        decks = discover_decks(pages)
        calls = parse_calls(self.http.get_bytes(EVENTS_PAGE).decode("utf-8", "replace"))
        for e in [e for e in index if e["kind"] == "deck" and str(e.get("unreadable", "")).startswith(kifrs.MISSING_STATEMENTS)]:
            index.remove(e)  # recorded as unreadable by an earlier version that did not give the deck the earlier statements: read again
        saved = {(e["year"], e["quarter"], e["kind"]): e for e in index}

        def too_old(year, quarter):
            return period_end(year, quarter) + pd.Timedelta(days=60) < pd.Timestamp(since)  # the call cannot be inside the lookback range

        for year, quarter in sorted(set(statements) | set(decks)):
            published = calls.get((year, quarter))
            if too_old(year, quarter) or (published is not None and published < pd.Timestamp(since)):
                continue
            period = f"{year}Q{quarter}"
            kinds = statements.get((year, quarter), {})
            if published is None:
                if (year, quarter, "statements") not in saved and not {"soi", "bs"} - kinds.keys():
                    print(f"{symbol}: {year}Q{quarter} has no earnings call date on the IR Events page, so the publication time is unknown; skipped", file=sys.stderr)
                continue
            folder.mkdir(parents=True, exist_ok=True)
            if year >= DECK_FROM_YEAR and (year, quarter) in decks and (year, quarter, "deck") not in saved:
                try:
                    saved[(year, quarter, "deck")] = self._fetch_deck(symbol, folder, year, quarter, decks[(year, quarter)], published, saved)
                    index.append(saved[(year, quarter, "deck")])
                except Exception as e:
                    print(f"ERROR {symbol}: {period} earnings call presentation cannot be downloaded ({type(e).__name__}: {e}); tried again on the next update", file=sys.stderr)
                    continue  # (the statements wait for it: the figures of the quarter are first those of the call)
            if (year, quarter, "statements") not in saved and not {"soi", "bs"} - kinds.keys():
                entry = self._fetch_statements(symbol, folder, year, quarter, kinds, published, saved)
                if entry is not None:
                    saved[(year, quarter, "statements")] = entry
                    index.append(entry)
            e = saved.get((year, quarter, "statements"))
            if e is not None and year >= DECK_FROM_YEAR and not e.get("dart"):
                record = self._dart_filing(symbol, year, quarter)
                if record is not None:
                    e["dart"] = record
                    print(f"{symbol}: {period} statements count from the DART filing time {record['filed']} ({record['kind']})", file=sys.stderr)

        # statements saved earlier have no EPS note yet (the weighted average shares disclosed in the filing): fetch it
        for e in index:
            if e["kind"] == "statements" and "note" not in e["files"] and (e["year"], e["quarter"]) in statements:
                e["files"]["note"] = self._save_eps_note(folder, e["year"], e["quarter"], statements[(e["year"], e["quarter"])])

    def _fetch_deck(self, symbol: str, folder: Path, year: int, quarter: int, link: str, published: pd.Timestamp, saved: dict) -> dict:
        """Download the deck and save its excerpt (the pages read); returns its index entry, with "unreadable" and no file when it cannot be read."""
        entry = {"year": year, "quarter": quarter, "kind": "deck", "published": f"{published:%Y-%m-%dT%H:%M:%S}", "url": link}
        pdf = self.http.get_bytes(link, cache=False)  # (a failed download raises: an ERROR, tried again on the next update)
        try:
            cut = kifrs.deck_excerpt(pdf)
            why = None if cut is not None else "its income statement or financial position page is not found"
        except Exception as e:
            cut, why = None, f"not a readable PDF: {type(e).__name__}: {e}"
        prev = saved.get((*previous_quarter(year, quarter), "statements"))
        if why is None and prev is not None:
            statements = {(y, q): e for (y, q, kind), e in saved.items() if kind == "statements"}
            try:
                kifrs.parse_kifrs_deck(f"Samsung Electronics {quarter}Q {year}", cut, (folder / prev["files"]["bs"]).read_bytes(),
                                       earlier_statements(folder, year, quarter, statements))
            except kifrs.MissingStatements:
                pass  # (read once those statements are saved; not unreadable)
            except ValueError as e:
                why = str(e)
        if why is not None:
            print(f"{symbol}: {year}Q{quarter} earnings call presentation cannot be read ({why}); its statements keep the time of the call", file=sys.stderr)
            return {**entry, "unreadable": why}
        name = f"{year}Q{quarter}_{link.rsplit('/', 1)[-1]}"
        (folder / name).write_bytes(cut)
        print(f"{symbol}: {year}Q{quarter} earnings call presentation saved (earnings call {published})", file=sys.stderr)
        return {**entry, "files": {"deck": name}}

    def _fetch_statements(self, symbol: str, folder: Path, year: int, quarter: int, kinds: dict, published: pd.Timestamp, saved: dict) -> dict | None:
        """Download the quarter's statements; returns their index entry, or None when nothing is saved yet.

        From 2018 on, with the DART API key, they are saved once the Korean statements are filed on DART (they then count from that time); before
        that the deck stays in use."""
        period = f"{year}Q{quarter}"
        record = None
        if year >= DECK_FROM_YEAR:
            record = self._dart_filing(symbol, year, quarter)
            if record is None and self.dart is not None and self._dart_failed:
                return None  # (the ERROR above): tried again on the next update
            if record is None and self.dart is not None and self.now() <= period_end(year, quarter) + pd.Timedelta(days=SEARCH_DAYS):
                print(f"{symbol}: the {period} English statements are out but the Korean statements are not on DART yet; the earnings call presentation stays in use", file=sys.stderr)
                return None
            if record is None and self.dart is not None:
                print(f"WARNING {symbol}: no DART filing of the {period} statements was found; the English statements keep the time of the call", file=sys.stderr)
        files = {}
        for kind in ("soi", "bs"):
            files[kind] = f"{year}Q{quarter}_{kinds[kind].rsplit('/', 1)[-1]}"
            (folder / files[kind]).write_bytes(self.http.get_bytes(kinds[kind], cache=False))
        files["note"] = self._save_eps_note(folder, year, quarter, kinds)
        entry = {"year": year, "quarter": quarter, "kind": "statements", "published": f"{published:%Y-%m-%dT%H:%M:%S}", "url": kinds["soi"], "files": files}
        if record is not None:
            entry["dart"] = record
        print(f"{symbol}: new statements {period} (earnings call {published}" + (f", DART filing {record['filed']})" if record else ")"), file=sys.stderr)
        return entry

    def _dart_filing(self, symbol: str, year: int, quarter: int) -> dict | None:
        """The DART filing record of the quarter's statements (see DartFiling.record), from DART, else (refused) from the repository mirror; None when unknown."""
        period = f"{year}Q{quarter}"
        if self.dart is None:
            if period not in self._without_key:
                self._without_key.append(period)
            return None
        if self._dart_failed:
            return None
        try:
            filing = self.dart.exact_filing(CORP_CODE, year, quarter)
            return filing.record() if filing is not None else None
        except DartError as e:
            if e.refused and self.mirror is not None:
                try:
                    if self._mirrored is None:
                        self._mirrored = self.mirror.read_json(symbol, "index.json")
                    migrate(self._mirrored)
                    mirrored = next((m for m in self._mirrored if (m["year"], m["quarter"], m["kind"]) == (year, quarter, "statements") and m.get("dart")), None)
                    if mirrored is not None:
                        print(f"{symbol}: {period} DART filing time taken from the repository mirror", file=sys.stderr)
                        return dict(mirrored["dart"])
                except Exception as m:
                    print(f"{symbol}: cannot read the repository mirror for the {period} DART filing time ({type(m).__name__}: {m})", file=sys.stderr)
            print(f"ERROR {symbol}: {period} DART filing time cannot be looked up ({e}); tried again on the next update", file=sys.stderr)
            self._dart_failed = True
            return None
