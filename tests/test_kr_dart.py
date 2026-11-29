"""The DART lookup of when the exact figures of a Korean quarter were filed (providers/dart.py), offline with mocked answers.

The report names are Korean, as OpenDART gives them (fixtures of the source); nothing of them is saved or shown.
"""

import pandas as pd
import pytest
import requests

from valuation_monitor.providers import dart
from valuation_monitor.providers.dart import DartClient, DartError, DartFiling, parse_day_list, pick_audit_submission, pick_periodic

SECRET = "secret-key-0123456789"

LIST_Q1 = [  # SK Hynix 2017: an amendment of the Q1 report and the original
    {"rcept_no": "20170814002171", "rcept_dt": "20170814", "report_nm": "[기재정정]분기보고서 (2017.03)"},
    {"rcept_no": "20170814002182", "rcept_dt": "20170814", "report_nm": "반기보고서 (2017.06)"},
    {"rcept_no": "20170515003473", "rcept_dt": "20170515", "report_nm": "분기보고서 (2017.03)"},
]
LIST_I = [
    {"rcept_no": "20240125800100", "rcept_dt": "20240125", "report_nm": "연결재무제표기준영업(잠정)실적(공정공시)"},
    {"rcept_no": "20240308800632", "rcept_dt": "20240308", "report_nm": "감사보고서제출              "},
    {"rcept_no": "20240310800700", "rcept_dt": "20240310", "report_nm": "[기재정정]감사보고서제출"},
]
DAY_HTML = """<table><tr><th>time</th></tr>
<tr><td class="cen_txt"> 16:34 </td><td><a href="javascript:openReportViewer('x')" onclick="x" id="r_20240516001638" title="">
<a href="/dsaf001/main.do?rcpNo=20240516001638">report</a></td></tr>
<tr><td> 18:40 </td><td><a href="/dsaf001/main.do?rcpNo=20240516009999">other</a></td></tr></table>"""


class FakeHttp:
    def __init__(self, lists=None, day_html="", fail=None):
        self.lists = lists or {}
        self.day_html = day_html
        self.fail = fail
        self.calls = []

    def get_json_uncached(self, url, params=None):
        self.calls.append(("get", url, dict(params)))
        if self.fail:
            raise self.fail
        kind = params.get("pblntf_ty") or params.get("pblntf_detail_ty")
        rows = self.lists.get(kind)
        return {"status": "013", "message": "x"} if rows is None else {"status": "000", "total_page": 1, "list": rows}

    def post_text(self, url, data):
        self.calls.append(("post", url, dict(data)))
        return self.day_html


def test_pick_periodic_takes_the_original_not_the_amendment():
    assert pick_periodic(LIST_Q1, 2017, 1)["rcept_no"] == "20170515003473"
    assert pick_periodic(LIST_Q1, 2017, 2)["rcept_no"] == "20170814002182"
    assert pick_periodic(LIST_Q1, 2017, 3) is None


def test_pick_audit_submission():
    assert pick_audit_submission(LIST_I, 2023)["rcept_no"] == "20240308800632"
    assert pick_audit_submission(LIST_I, 2024) is None
    with_attachment = [{"rcept_no": "20160223800503", "rcept_dt": "20160223", "report_nm": "[첨부추가]감사보고서제출"}]
    assert pick_audit_submission(with_attachment, 2015)["rcept_no"] == "20160223800503"


def test_parse_day_list():
    assert parse_day_list(DAY_HTML) == {"20240516001638": "16:34", "20240516009999": "18:40"}


def test_exact_filing_quarter_with_time():
    http = FakeHttp({"A003": [{"rcept_no": "20240516001638", "rcept_dt": "20240516", "report_nm": "분기보고서 (2024.03)"}]}, DAY_HTML)
    f = DartClient(http, SECRET).exact_filing("00164779", 2024, 1, today=pd.Timestamp("2024-11-29"))
    assert f == DartFiling("20240516001638", "quarterly report", pd.Timestamp("2024-05-16 16:34"), True)
    assert f.record()["filed"] == "2024-05-16T16:34:00"
    assert "16:34 Korea time" in f.note
    post = [c for c in http.calls if c[0] == "post"][0]
    assert post[2]["selectDate"] == "2024.05.16" and post[2]["textCrpCik"] == "00164779"
    get = [c for c in http.calls if c[0] == "get"][0]
    assert get[2]["bgn_de"] == "20240401" and get[2]["pblntf_detail_ty"] == "A003"


def test_exact_filing_fourth_quarter_audit_submission_then_annual_report():
    http = FakeHttp({"I": LIST_I}, "")
    f = DartClient(http, SECRET).exact_filing("00164779", 2023, 4, today=pd.Timestamp("2024-11-29"))
    assert (f.rcept_no, f.kind, f.timed, f.filed) == ("20240308800632", dart.AUDIT_KIND, False, pd.Timestamp("2024-03-08 15:30"))
    assert "next trading day" in f.note
    http = FakeHttp({"A001": [{"rcept_no": "20240319000684", "rcept_dt": "20240319", "report_nm": "사업보고서 (2023.12)"}]}, "")
    f = DartClient(http, SECRET).exact_filing("00164779", 2023, 4, today=pd.Timestamp("2024-11-29"))
    assert (f.rcept_no, f.kind) == ("20240319000684", "annual business report")


def test_exact_filing_not_filed_yet_or_quarter_not_over():
    assert DartClient(FakeHttp({}), SECRET).exact_filing("00164779", 2026, 3, today=pd.Timestamp("2026-10-30")) is None
    http = FakeHttp({})
    assert DartClient(http, SECRET).exact_filing("00164779", 2026, 4, today=pd.Timestamp("2026-11-29")) is None
    assert http.calls == []


def test_errors_never_contain_the_key():
    url = f"{dart.LIST_API}?crtfc_key={SECRET}&corp_code=00164779"
    response = requests.Response()
    response.status_code, response.url = 500, url
    http = FakeHttp(fail=requests.HTTPError(f"500 Server Error for url: {url}", response=response))
    with pytest.raises(DartError) as e:
        DartClient(http, SECRET).exact_filing("00164779", 2024, 1, today=pd.Timestamp("2024-11-29"))
    assert SECRET not in str(e.value) and "HTTP 500" in str(e.value)
    assert e.value.__cause__ is None and e.value.__suppress_context__


def test_status_errors_are_english():
    class Refusing(FakeHttp):
        def get_json_uncached(self, url, params=None):
            return {"status": "010", "message": "등록되지 않은 인증키입니다."}

    with pytest.raises(DartError, match="the API key is not registered"):
        DartClient(Refusing(), SECRET).exact_filing("00164779", 2024, 1, today=pd.Timestamp("2024-11-29"))


def test_from_env(monkeypatch):
    monkeypatch.delenv(dart.KEY_ENV, raising=False)
    assert DartClient.from_env(FakeHttp()) is None
    monkeypatch.setenv(dart.KEY_ENV, " ")
    assert DartClient.from_env(FakeHttp()) is None
    monkeypatch.setenv(dart.KEY_ENV, SECRET)
    assert DartClient.from_env(FakeHttp()) is not None
