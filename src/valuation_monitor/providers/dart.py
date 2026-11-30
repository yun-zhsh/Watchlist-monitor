"""DART, the electronic disclosure system of the Korean Financial Supervisory Service: when the exact figures of a Korean quarter were filed.

The English statements on the IR websites of Samsung and SK Hynix carry no publication time and are uploaded some weeks after the results.
Their figures are those of the Korean statements filed on DART, so the exact figures of a quarter count from the time that Korean filing
was made (the maintainer's decision):
  - first, second and third quarter: the quarterly or half-year report (with the auditors' review report);
  - fourth quarter: the submission of the audit report to the Korea Exchange (the audited annual statements, filed some weeks before the
    annual business report), or the annual business report when no such submission is listed.
Later amendments of a report ("correction of entries") are new filings and are not used: the first filing is the one that published the figures.

Two official sources are read:
  1. OpenDART (opendart.fss.or.kr/api/list.json, with the API key) lists the filings of a company: receipt number, receipt date, report name.
     It gives no time of day.
  2. The DART list of the day's disclosures (dart.fss.or.kr/dsac001/search.ax, the page "today's disclosures" for a chosen date and company)
     gives the time (HH:MM, Korea time) of each filing on that day, also for past days. No key is needed.
When the time cannot be found the standing rule applies: a date without a time is taken as after the close (15:30), so the figures count
from the next trading day.

The key comes from the environment variable DART_API_KEY (a GitHub Actions secret and a Google Cloud Secret Manager secret in production).
It is never printed, logged or saved: the errors of the requests (whose messages contain the full address with the key) are replaced by
messages without it.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

import pandas as pd
import requests

from valuation_monitor.kr_patterns import AUDIT_SUBMISSION_RE, PERIODIC_RE
from valuation_monitor.providers.http import HttpClient

KEY_ENV = "DART_API_KEY"
LIST_API = "https://opendart.fss.or.kr/api/list.json"
DAY_LIST = "https://dart.fss.or.kr/dsac001/search.ax"
VIEWER = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={}"
DATE_ONLY_TIME = "15:30"  # the close of the Korea Exchange: a filing known only by its date counts from the next trading day
SEARCH_DAYS = 150  # the reports are due 45 days (quarters) and 90 days (year) after the period; the audit report comes before the annual report
STATUS = {  # OpenDART status codes (its own messages are Korean and are not shown)
    "000": "ok",
    "010": "the API key is not registered",
    "011": "the API key is not usable",
    "012": "the address is not allowed for this API key",
    "013": "no filing found",
    "020": "the daily request limit is exceeded",
    "100": "a request parameter is wrong",
    "800": "the system is under maintenance",
    "900": "unknown error",
    "901": "the API key has expired",
}
KINDS = {1: "quarterly report", 2: "half-year report", 3: "quarterly report", 4: "annual business report"}
AUDIT_KIND = "audit report submission to the Korea Exchange"
DETAIL_TYPE = {1: "A003", 2: "A002", 3: "A003", 4: "A001"}  # OpenDART pblntf_detail_ty: A001 annual, A002 half-year, A003 quarterly report
ROW_RE = re.compile(r"<tr>(.*?)</tr>", re.S)
RCPNO_RE = re.compile(r"rcpNo=(\d{14})")
TIME_RE = re.compile(r">\s*(\d\d):(\d\d)\s*<")


class DartError(RuntimeError):
    """A request to DART failed; the message never contains the API key. `status` is the HTTP status of a refused request, if any."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status

    @property
    def refused(self) -> bool:
        """Whether DART refused the request (HTTP 403 Forbidden): then the repository mirror may give the saved filing time."""
        return self.status == 403


@dataclass(frozen=True)
class DartFiling:
    rcept_no: str  # DART receipt number
    kind: str  # what was filed (English), e.g. "quarterly report"
    filed: pd.Timestamp  # Korea time; DATE_ONLY_TIME on the receipt day when the time is not known
    timed: bool  # whether the time of day comes from DART

    @property
    def url(self) -> str:
        return VIEWER.format(self.rcept_no)

    @property
    def note(self) -> str:
        if self.timed:
            return f"the exact figures count from the filing of the Korean {self.kind} on DART ({self.filed:%Y-%m-%d %H:%M} Korea time, receipt number {self.rcept_no})"
        return (
            f"the exact figures count from the filing of the Korean {self.kind} on DART (receipt number {self.rcept_no}); DART gives only its date "
            f"{self.filed:%Y-%m-%d}, taken as after the 15:30 close, so they count from the next trading day"
        )

    def record(self) -> dict:
        """What is saved in a provider's index.json."""
        return {"rcept_no": self.rcept_no, "filed": f"{self.filed:%Y-%m-%dT%H:%M:%S}", "timed": self.timed, "kind": self.kind, "note": self.note}


def period_end(year: int, quarter: int) -> pd.Timestamp:
    return pd.Timestamp(year=year, month=quarter * 3, day=1) + pd.offsets.MonthEnd(0)


def pick_periodic(rows: list[dict], year: int, quarter: int) -> dict | None:
    """The first filing of the periodic report of the quarter (not an amendment) among OpenDART list rows."""
    month = quarter * 3
    found = [r for r in rows if (m := PERIODIC_RE.match(r.get("report_nm", "").strip())) and (int(m["year"]), int(m["month"])) == (year, month)]
    return min(found, key=lambda r: r["rcept_no"], default=None)


def pick_audit_submission(rows: list[dict], year: int) -> dict | None:
    """The first submission of the audit report of the fiscal year among OpenDART list rows of the following months."""
    found = [r for r in rows if AUDIT_SUBMISSION_RE.match(r.get("report_nm", "").strip()) and r.get("rcept_dt", "")[:4] == str(year + 1)]
    return min(found, key=lambda r: r["rcept_no"], default=None)


def parse_day_list(html: str) -> dict[str, str]:
    """The DART list of a day's disclosures: {receipt number: "HH:MM"}."""
    out = {}
    for row in ROW_RE.findall(html):
        n, t = RCPNO_RE.search(row), TIME_RE.search(row)
        if n and t:
            out.setdefault(n.group(1), f"{t.group(1)}:{t.group(2)}")
    return out


def _fail(what: str, error: requests.RequestException) -> DartError:
    status = error.response.status_code if getattr(error, "response", None) is not None else None
    return DartError(f"{what} failed ({type(error).__name__}{f', HTTP {status}' if status else ''})", status)


class DartClient:
    def __init__(self, http: HttpClient, key: str):
        self.http = http
        self._key = key

    @classmethod
    def from_env(cls, http: HttpClient) -> DartClient | None:
        """A client with the key of the environment, or None when no key is set (then the providers keep their earlier rule)."""
        key = os.environ.get(KEY_ENV, "").strip()
        return cls(http, key) if key else None

    def _list(self, corp_code: str, begin: pd.Timestamp, end: pd.Timestamp, **kind) -> list[dict]:
        rows, page = [], 1
        while True:
            params = {"crtfc_key": self._key, "corp_code": corp_code, "bgn_de": f"{begin:%Y%m%d}", "end_de": f"{end:%Y%m%d}", "page_no": page, "page_count": 100, **kind}
            try:
                answer = self.http.get_json_uncached(LIST_API, params)
            except requests.RequestException as e:
                raise _fail("the OpenDART filing list", e) from None
            status = answer.get("status")
            if status == "013":
                return rows
            if status != "000":
                raise DartError(f"the OpenDART filing list answered status {status} ({STATUS.get(status, 'unknown status')})")
            rows += answer.get("list", [])
            if page >= int(answer.get("total_page", 1)):
                return rows
            page += 1

    def filing_time(self, corp_code: str, rcept_no: str, day: pd.Timestamp) -> str | None:
        """The time (HH:MM, Korea time) of a filing on the DART list of that day's disclosures; None when it is not on it."""
        data = {"currentPage": 1, "maxResults": 100, "maxLinks": 10, "sort": "", "series": "", "pageGrouping": "Y", "mdayCnt": 0,
                "selectDate": f"{day:%Y.%m.%d}", "textCrpCik": corp_code}
        try:
            html = self.http.post_text(DAY_LIST, data)
        except requests.RequestException as e:
            raise _fail("the DART list of the day's disclosures", e) from None
        return parse_day_list(html).get(rcept_no)

    def exact_filing(self, corp_code: str, year: int, quarter: int, today: pd.Timestamp | None = None) -> DartFiling | None:
        """The Korean filing that published the exact figures of the quarter (see the module docstring); None when it is not filed yet."""
        begin = period_end(year, quarter) + pd.Timedelta(days=1)
        end = min(begin + pd.Timedelta(days=SEARCH_DAYS), (today or pd.Timestamp.now()).normalize())
        if end < begin:
            return None  # the quarter has not ended yet
        row, kind = None, KINDS[quarter]
        if quarter == 4:
            row = pick_audit_submission(self._list(corp_code, begin, end, pblntf_ty="I"), year)
            kind = AUDIT_KIND if row else kind
        if row is None:
            row = pick_periodic(self._list(corp_code, begin, end, pblntf_detail_ty=DETAIL_TYPE[quarter]), year, quarter)
        if row is None:
            return None
        day = pd.Timestamp(row["rcept_dt"])
        time = self.filing_time(corp_code, row["rcept_no"], day)
        return DartFiling(row["rcept_no"], kind, pd.Timestamp(f"{day:%Y-%m-%d} {time or DATE_ONLY_TIME}"), time is not None)
