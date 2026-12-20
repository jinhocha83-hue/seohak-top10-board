"""scripts/fetch_seibro.py 회귀 테스트.

2026-12-15 실패 (run 49669022582) 를 고정한다.

1. SEIBro 가 XML 대신 HTML(차단·오류·봇 챌린지)을 돌려주면
   `xml.etree.ElementTree.ExpatError: mismatched tag: line 13, column 119` 가
   새어 나오지 않고, 원인이 드러나는 `SeibroResponseError(kind=...)` 로 끝난다.
2. Playwright 경로는 화면의 WebSquare 객체(a1_radio1 등)를 직접 만지지 않는다.
   부팅 전에 호출해 `ReferenceError: a1_radio1 is not defined` 가 나던 경로 제거.
"""
from __future__ import annotations

import json
import re
import sys
import xml.etree.ElementTree as ET
from datetime import date
from pathlib import Path

import pytest
import requests

import fetch_seibro as F

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fetch_seibro.py"


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


ERROR_HTML = fixture_bytes("seibro_error_page.html")
CHALLENGE_HTML = fixture_bytes("seibro_challenge.html")
VALID_XML = fixture_bytes("seibro_valid.xml")


# --------------------------------------------------------------------------- #
# 가짜 HTTP 세션
# --------------------------------------------------------------------------- #
class FakeResponse:
    def __init__(self, content: bytes):
        self.content = content
        self.status_code = 200
        self.headers = {
            "content-type": ("application/xml; charset=UTF-8"
                             if content.lstrip().startswith((b"<?xml", b"<vector"))
                             else "text/html; charset=UTF-8")
        }
        self.elapsed = type("E", (), {"total_seconds": lambda self: 0.1})()

    def raise_for_status(self) -> None:
        return None


class FakeSession:
    """호출 횟수를 세고, 준비된 응답을 차례로 돌려준다(마지막 응답은 반복)."""

    def __init__(self, bodies: list[bytes]):
        self.bodies = bodies
        self.calls = 0
        self.cookies = requests.cookies.RequestsCookieJar()

    def post(self, *args, **kwargs) -> FakeResponse:
        self.calls += 1
        return FakeResponse(self.bodies[min(self.calls - 1, len(self.bodies) - 1)])


# --------------------------------------------------------------------------- #
# 1. 응답 판별 — 비XML 응답을 XML 파서에 넘기지 않는다
# --------------------------------------------------------------------------- #
def test_error_page_classified_as_blocked():
    assert F.classify_non_xml(ERROR_HTML, "text/html;charset=UTF-8") == "blocked"


def test_challenge_page_classified_as_challenge():
    assert F.classify_non_xml(CHALLENGE_HTML, "text/html;charset=UTF-8") == "challenge"


def test_generic_html_classified_as_html():
    assert F.classify_non_xml(b"<html><body>hello</body></html>") == "html"


def test_valid_xml_is_not_classified():
    assert F.classify_non_xml(VALID_XML, "application/xml") is None


def test_empty_body_classified_as_empty():
    assert F.classify_non_xml(b"   ") == "empty"


def test_parse_error_page_raises_typed_error_not_expat():
    """2026-12-15 실패의 정확한 재현: 차단 HTML → mismatched tag 로 죽지 않는다."""
    with pytest.raises(F.SeibroResponseError) as excinfo:
        F.parse_service_xml(ERROR_HTML, "text/html;charset=UTF-8")
    err = excinfo.value
    assert err.kind == "blocked"
    assert err.blocking is True
    assert not isinstance(err, ET.ParseError)
    assert "mismatched tag" not in str(err)
    assert "Error 안내" in str(err)
    assert "요청하신 페이지를 표시할 수 없습니다" in ERROR_HTML.decode("utf-8")   # 원본 차단 페이지
    assert err.snippet.startswith("<!DOCTYPE html")


def test_parse_challenge_page_raises_challenge_kind():
    with pytest.raises(F.SeibroResponseError) as excinfo:
        F.parse_service_xml(CHALLENGE_HTML, "text/html")
    assert excinfo.value.kind == "challenge"
    assert excinfo.value.blocking is True


def test_malformed_xml_raises_typed_error():
    with pytest.raises(F.SeibroResponseError) as excinfo:
        F.parse_service_xml(b"<vector><data><result><RNUM value='1'/></data>")
    assert excinfo.value.kind == "malformed-xml"
    assert excinfo.value.blocking is False


def test_parse_valid_xml_returns_rows():
    rows = F.parse_service_xml(VALID_XML, "application/xml")
    assert len(rows) == 2
    assert rows[0]["ISIN"] == "US67066G1040"
    assert rows[0]["KOR_SECN_NM"] == "NVIDIA CORP"
    assert rows[1]["RNUM"] == "2"


# --------------------------------------------------------------------------- #
# 2. HTTP 수집 — 차단은 재시도하지 않고, 일시 오류만 재시도한다
# --------------------------------------------------------------------------- #
def test_fetch_via_http_does_not_retry_blocked_page():
    session = FakeSession([ERROR_HTML])
    with pytest.raises(F.SeibroResponseError) as excinfo:
        F.fetch_via_http("20261209", "20261215", attempts=3, session=session)
    assert excinfo.value.kind == "blocked"
    assert session.calls == 1          # 차단 응답은 같은 요청을 다시 보내지 않는다


def test_fetch_via_http_retries_transient_then_succeeds(monkeypatch):
    monkeypatch.setattr(F.time, "sleep", lambda *_: None)
    session = FakeSession([b"<vector><data>", VALID_XML])   # 1회차 깨진 XML → 2회차 정상
    rows = F.fetch_via_http("20261209", "20261215", attempts=2, session=session)
    assert len(rows) == 2
    assert session.calls == 2


def test_fetch_via_http_exhausts_attempts_with_clear_message(monkeypatch):
    monkeypatch.setattr(F.time, "sleep", lambda *_: None)
    session = FakeSession([b"<vector><data>"])
    with pytest.raises(RuntimeError) as excinfo:
        F.fetch_via_http("20261209", "20261215", attempts=2, session=session)
    assert "HTTP 수집 실패" in str(excinfo.value)
    assert session.calls == 2


# --------------------------------------------------------------------------- #
# 3. 브라우저 폴백 — 화면 객체 조작 제거, 실행 1회당 브라우저 1개 재사용
# --------------------------------------------------------------------------- #
def test_script_no_longer_plumbs_websquare_objects():
    src = SCRIPT.read_text(encoding="utf-8")
    assert ".setValue(" not in src          # a1_radio1.setValue(...) 류 제거
    assert "getPList(1)" not in src         # 화면 스크립트 직접 호출 제거


def test_browser_session_without_playwright_raises_clear_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    with pytest.raises(F.SeibroResponseError) as excinfo:
        with F.BrowserSession(timeout=1):
            pass
    assert excinfo.value.kind == "no-playwright"
    assert "Playwright" in str(excinfo.value)


def test_browser_page_state_classification():
    """브라우저 모드가 보는 화면 상태 판별 (page 없이도 검증 가능한 순수 함수)."""
    bs = F.BrowserSession(timeout=1)
    assert bs._page_state(CHALLENGE_HTML.decode("utf-8")) == "challenge"
    assert bs._page_state(ERROR_HTML.decode("utf-8")) == "blocked"
    assert bs._page_state("<html><body>종목별내역</body></html>") == "ready"


def test_transfer_cookies_into_requests_session():
    session = requests.Session()
    moved = F.transfer_cookies(
        [{"name": "JSESSIONID", "value": "abc123", "domain": ".seibro.or.kr", "path": "/"}],
        session)
    assert moved == 1
    assert session.cookies.get("JSESSIONID") == "abc123"


def test_client_switches_to_browser_mode_and_keeps_it(monkeypatch):
    calls = {"http": 0, "browser": 0}

    def fake_http(*args, **kwargs):
        calls["http"] += 1
        raise F.SeibroResponseError("challenge", "봇 차단 챌린지")

    class FakeBrowser:
        def __init__(self, timeout: int = 180):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def close(self):
            return None

        def post_xml(self, start, end, limit=F.LIMIT, timeout=None):
            calls["browser"] += 1
            return [{"RNUM": "1", "ISIN": "US67066G1040", "KOR_SECN_NM": "NVIDIA CORP",
                     "SUM_FRSEC_BUY_AMT": "10", "SUM_FRSEC_SELL_AMT": "5",
                     "SUM_FRSEC_NET_BUY_AMT": "5"}]

    monkeypatch.setattr(F, "fetch_via_http", fake_http)
    monkeypatch.setattr(F, "BrowserSession", FakeBrowser)

    client = F.SeibroClient(timeout=5)
    client.session = object
    rows, via = client.fetch("20261209", "20261215")
    assert via == "browser" and client.mode == "browser" and len(rows) == 1

    client.fetch("20261116", "20261215")      # 두 번째 기간은 HTTP 를 다시 시도하지 않는다
    assert calls["http"] == 1
    assert calls["browser"] == 2


# --------------------------------------------------------------------------- #
# 4. 보드 계산 로직 회귀 (수집 경로를 고치면서 값이 틀어지지 않게)
# --------------------------------------------------------------------------- #
def test_build_items_maps_amounts_and_catalog():
    rows = F.parse_service_xml(VALID_XML, "application/xml")
    catalog = {"US67066G1040": {"nameKo": "엔비디아", "ticker": "NVDA", "type": "STOCK"}}
    items = F.build_items(rows, catalog)

    first = items[0]
    assert first["nameKo"] == "엔비디아" and first["ticker"] == "NVDA"
    assert first["buy"] == 1_234_567_890
    assert first["sell"] == 987_654_321
    assert first["netBuy"] == 246_913_569
    assert first["buyRatio"] == pytest.approx(55.6, abs=0.05)
    assert first["cataloged"] is True

    etf = items[1]
    assert etf["type"] == "ETF"                     # 카탈로그 미등록 → 영문명 키워드 분류
    assert etf["etfType"] == "3x 레버리지"
    assert etf["cataloged"] is False


def test_attach_comparison_marks_new_entrants():
    now = [{"isin": f"US{i:010d}", "netBuy": 1000 - i, "type": "STOCK"} for i in range(1, 21)]
    F.assign_type_ranks(now)
    prev = [{"isin": now[0]["isin"], "netBuy": 1, "type": "STOCK"}]
    F.assign_type_ranks(prev)

    F.attach_comparison(now, prev)

    assert now[0]["rankDelta"] == 0 and now[0]["isNewTop10"] is False
    assert now[5]["rankDelta"] == "NEW" and now[5]["isNewTop10"] is True
    assert now[15]["isNewTop10"] is False and now[15]["isNewTop20"] is True


def test_attach_comparison_without_prev_data_writes_no_fake_values():
    items = [{"isin": "US0000000001", "netBuy": 5, "type": "STOCK"}]
    F.assign_type_ranks(items)
    F.attach_comparison(items, None)
    assert items[0]["compare"] is False
    assert items[0]["rankDelta"] is None and items[0]["isNewTop10"] is None


# --------------------------------------------------------------------------- #
# 5. 기간 계산 (화면 퀵버튼 규칙)
# --------------------------------------------------------------------------- #
def test_periods_cover_five_windows_without_12m():
    """2026-12-21 지시로 1년(12개월) 기간을 제외하고 5개 기간만 운영한다."""
    assert [p["id"] for p in F.PERIODS] == ["1w", "1m", "3m", "6m", "9m"]
    assert all(p["id"] != "12m" for p in F.PERIODS)


def test_data_json_has_only_five_periods():
    data = json.loads((Path(__file__).resolve().parents[1] / "data" / "seibro_data.json")
                      .read_text(encoding="utf-8"))
    assert list(data["periods"].keys()) == ["1w", "1m", "3m", "6m", "9m"]
    assert [m["id"] for m in data["periodsMeta"]] == ["1w", "1m", "3m", "6m", "9m"]
    assert "12m" not in data["periods"]


def test_index_period_buttons_are_five():
    html = (Path(__file__).resolve().parents[1] / "index.html").read_text(encoding="utf-8")
    assert re.findall(r'data-period="([^"]+)"', html) == ["1w", "1m", "3m", "6m", "9m"]
    assert "'12m'" not in html and "12개월" not in html


def test_period_ranges_match_screen_rules():
    end = date(2026, 12, 4)
    assert F.period_range(days=7, end=end) == ("20261128", "20261204")
    assert F.period_range(months=1, end=end) == ("20261105", "20261204")
    assert F.prev_period_range(days=7, end=end) == ("20261121", "20261127")
    assert F.prev_period_range(months=1, end=end) == ("20261005", "20261104")


def test_reference_end_date_skips_weekend():
    assert date(2026, 12, 16).weekday() == 2          # 수
    assert F.reference_end_date(date(2026, 12, 16)) == date(2026, 12, 15)
    assert F.reference_end_date(date(2026, 12, 14)) == date(2026, 12, 11)   # 월 → -3
    assert F.reference_end_date(date(2026, 12, 13)) == date(2026, 12, 11)   # 일 → -2


def test_build_request_xml_keeps_screen_parameters():
    xml = F.build_request_xml("20261209", "20261215", 50)
    assert f'action="{F.ACTION}"' in xml
    assert f'task="{F.TASK}"' in xml
    assert '<START_DT value="20261209"/>' in xml
    assert '<END_DT value="20261215"/>' in xml
    assert '<S_COUNTRY value="US"/>' in xml
    assert '<S_TYPE value="2"/>' in xml and '<D_TYPE value="4"/>' in xml
    assert '<PG_END value="50"/>' in xml
    assert ET.fromstring(xml) is not None            # 요청 XML 자체는 정상 XML
