#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
서학개미 TOP10 보드 — SEIBro 외화증권 결제 데이터 수집기
=========================================================

한국예탁결제원 증권정보포털(SEIBro) 「종목별내역(주식TOP50)」 화면의
내부 WebSquare 서비스(OvsSecIsinPTask / getImptFrcurStkSetlAmtList)를
직접 호출해 '결제금액 · 순매수결제 · 미국' 기준 상위 종목을 수집한다.

수집 방식
  0단계 : 응답 판별 — SEIBro가 XML 대신 HTML(차단·오류 페이지, FingerprintJS 봇 챌린지)을
          돌려주면 XML 파서에 넘기지 않고 종류별 SeibroResponseError 로 끊는다.
          (2026-12-15 실패: 차단 HTML → "mismatched tag: line 13, column 119")
  1순위 : XML POST (requests) — 화면이 실제로 쓰는 callServletService.jsp 를 그대로 호출
  2순위 : Playwright(Chromium) — 헤드리스 브라우저가 사이트 JS 로 봇 챌린지를 통과한 뒤,
          같은 브라우저의 쿠키를 가진 APIRequestContext 로 XML POST 만 보낸다.
          (화면의 WebSquare 객체 a1_radio1 등을 직접 만지지 않는다 — 부팅 전 호출로
           ReferenceError 가 나고 화면 개편마다 깨지던 경로였다. 브라우저는 1회만 띄워
           실행 전체에서 재사용하므로 25분 워크플로우 타임아웃도 늘지 않는다.)
  실패   : 기존 data/seibro_data.json 의 해당 기간 데이터를 그대로 보존 (stale 표시)

직전 동기간 비교
  각 기간마다 '직전 동기간'을 한 번 더 조회해(총 12회 호출)
   · 종목별 직전 순위(prevRank) · 순위 변화(rankDelta, "NEW"/정수)
   · NEW 기준별 신규 진입 여부
       isNewTop10 : 직전 TOP10 밖 → 이번 TOP10 진입 (화면의 굵은 NEW)
       isNewTop20 : 직전 TOP20 밖 → 이번 11~20위 진입 (화면의 연한 NEW)
   · 직전 순매수(prevNetBuy) · 증감액/증감률
  을 실제 데이터로 계산한다. 가짜 수치는 만들지 않는다.

사용 예
  python scripts/fetch_seibro.py                 # 6개 기간 + 직전 6개 기간
  python scripts/fetch_seibro.py --periods 1w    # 한 기간만
  python scripts/fetch_seibro.py --force-browser # 폴백 경로 강제 테스트
  python scripts/fetch_seibro.py --skip-prev     # 직전 기간 없이(디버그)
  python scripts/fetch_seibro.py --check         # 수집만 확인, 데이터 파일은 그대로(안전 점검)
  python scripts/fetch_seibro.py --diagnose      # 접속 상태만 진단 (ready/challenge/blocked)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from typing import Any

KST = timezone(timedelta(hours=9))
BASE = "https://seibro.or.kr"
PAGE_URL = (BASE + "/websquare/control.jsp?"
            "w2xPath=/IPORTAL/user/ovsSec/BIP_CNTS10013V.xml&menuNo=921")
SERVICE_URL = BASE + "/websquare/engine/proworks/callServletService.jsp"
ACTION = "getImptFrcurStkSetlAmtList"
TASK = "ksd.safe.bip.cnts.OvsSec.process.OvsSecIsinPTask"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

PERIODS = [
    {"id": "1w", "label": "1주일", "days": 7},
    {"id": "1m", "label": "1개월", "months": 1},
    {"id": "3m", "label": "3개월", "months": 3},
    {"id": "6m", "label": "6개월", "months": 6},
    {"id": "9m", "label": "9개월", "months": 9},
    {"id": "12m", "label": "12개월", "months": 12},
]
COUNTRY = "US"          # 미국
S_TYPE = "2"            # 현황구분: 결제금액
D_TYPE = "4"            # 세부구분: 순매수결제
LIMIT = 50              # 기간별 수집 개수 (TOP 50)
TOP_N = 20              # 보드 패널(개별 / ETF)의 TOP20 기준
NEW_TOP = 10            # 'NEW'(굵은 배지) = 직전 동기간 TOP10 밖 → 이번 TOP10 진입
                        # 11~20위 구간 신규 진입은 isNewTop20(연한 배지)으로 따로 표시

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_PATH = os.path.join(ROOT, "data", "seibro_data.json")
CATALOG_PATH = os.path.join(ROOT, "data", "metadata_catalog.json")

log = logging.getLogger("seibro")


# --------------------------------------------------------------------------- #
# 응답 판별 — XML 이 아닌 응답(봇 차단·오류 페이지)을 XML 파서에 넘기지 않는다
# --------------------------------------------------------------------------- #
class SeibroResponseError(RuntimeError):
    """SEIBro 응답이 정상 XML 이 아닐 때. kind 로 원인을 구분한다.

    kind: challenge | blocked | html | empty | malformed-xml | no-browser | no-playwright
    """

    def __init__(self, kind: str, detail: str, snippet: str = ""):
        super().__init__(detail)
        self.kind = kind
        self.detail = detail
        self.snippet = snippet

    @property
    def blocking(self) -> bool:
        """재시도·세션갱신으로 풀리지 않는 차단(봇 챌린지·거부 페이지)."""
        return self.kind in ("challenge", "blocked")


CHALLENGE_MARKERS = ("__fingerprintid", "fingerprintjs")
BLOCKED_MARKERS = ("요청하신 페이지를 표시할 수 없습니다", "Error 안내")
PAGE_READY_MARKERS = ("websquare", "w2xpath", "bip_cnts10013v")

KIND_DETAIL = {
    "challenge": "SEIBro 봇 차단 챌린지(FingerprintJS) 응답 — 브라우저 모드로 전환해야 합니다",
    "blocked": "SEIBro가 요청을 거부했습니다(한국예탁결제원 'Error 안내' 페이지)",
    "html": "XML 대신 HTML 페이지가 응답했습니다",
    "empty": "응답 본문이 비어 있습니다",
    "malformed-xml": "SEIBro 응답 XML 형식이 깨졌습니다",
}


def snippet(content: bytes, limit: int = 200) -> str:
    """로그·오류 메시지에 실을 응답 앞부분(한 줄)."""
    try:
        return " ".join(content[:limit].decode("utf-8", "replace").split())
    except Exception:  # noqa: BLE001
        return ""


def classify_non_xml(content: bytes, content_type: str = "") -> str | None:
    """응답이 XML 이 아니면 종류를 돌려준다. None 이면 XML 파싱을 시도해도 된다."""
    if not content or not content.strip():
        return "empty"
    text = content[:5000].decode("utf-8", "replace")
    lowered = text.lower()
    if any(m in lowered for m in CHALLENGE_MARKERS):
        return "challenge"
    if any(m in text for m in BLOCKED_MARKERS):
        return "blocked"
    if ("<html" in lowered or "<!doctype html" in lowered
            or "text/html" in (content_type or "").lower()):
        return "html"
    return None


# --------------------------------------------------------------------------- #
# 기간 계산 — SEIBro 화면과 동일한 규칙
# --------------------------------------------------------------------------- #
def reference_end_date(today: date | None = None) -> date:
    """결제금액 조회기준일: 일요일 -2일, 월요일 -3일, 그 외 -1일 (한국시간 기준)."""
    today = today or datetime.now(KST).date()
    wd = today.weekday()  # 월=0 ... 일=6
    if wd == 6:      # 일
        delta = 2
    elif wd == 0:    # 월
        delta = 3
    else:
        delta = 1
    return today - timedelta(days=delta)


def months_back(d: date, months: int) -> date:
    """달력 기준 n개월 전 (말일 보정) 후 +1일 — 화면의 '1개월=종료일-1개월+1일' 규칙."""
    y, m = d.year, d.month - months
    while m <= 0:
        m += 12
        y -= 1
    day = min(d.day, [31, 29 if (y % 4 == 0 and (y % 100 != 0 or y % 400 == 0)) else 28,
                      31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1])
    return date(y, m, day) + timedelta(days=1)


def period_start(end: date, months: int | None = None, days: int | None = None) -> date:
    """화면 퀵버튼 규칙으로 시작일을 구한다.

    1주일 : 종료일 -6일 (SEIBro getDateTypeObj2SD 의 1주 규칙, 7일 포함 구간)
            2026.12.04 → 2026.11.28
    N개월 : 종료일 -N개월 +1일 (1개월 2026.12.04 → 2026.11.05)
    """
    if days:
        return end - timedelta(days=days - 1)
    return months_back(end, months or 1)


def period_range(months: int | None = None, end: date | None = None,
                 days: int | None = None) -> tuple[str, str]:
    end = end or reference_end_date()
    start = period_start(end, months, days)
    return start.strftime("%Y%m%d"), end.strftime("%Y%m%d")


def prev_period_range(months: int | None = None, end: date | None = None,
                      days: int | None = None) -> tuple[str, str]:
    """직전 동기간: 이번 기간 시작일의 전날을 끝으로 같은 길이를 거슬러 올라간다.

    1주일  2026.11.28~12.04 → 직전 2026.11.21~11.27
    1개월 2026.11.05~12.04 → 직전 2026.10.05~11.04
    12개월 2025.12.05~2026.12.04 → 직전 2024.12.05~2025.12.04
    """
    end = end or reference_end_date()
    start = period_start(end, months, days)
    prev_end = start - timedelta(days=1)
    prev_start = period_start(prev_end, months, days)
    return prev_start.strftime("%Y%m%d"), prev_end.strftime("%Y%m%d")


def pretty_range(start: str, end: str) -> str:
    f = lambda s: f"{s[0:4]}.{s[4:6]}.{s[6:8]}"
    return f"{f(start)} ~ {f(end)}"


def short_range(start: str, end: str) -> str:
    return f"{start[4:6]}.{start[6:8]}~{end[4:6]}.{end[6:8]}"


# --------------------------------------------------------------------------- #
# SEIBro 호출
# --------------------------------------------------------------------------- #
def build_request_xml(start: str, end: str, limit: int = LIMIT) -> str:
    return (
        f'<reqParam action="{ACTION}" task="{TASK}">'
        '<MENU_NO value="921"/>'
        '<CMM_BTN_ABBR_NM value="total_search,openall,print,hwp,word,pdf,seach,"/>'
        '<W2XPATH value="/IPORTAL/user/ovsSec/BIP_CNTS10013V.xml"/>'
        f'<PG_START value="1"/><PG_END value="{limit}"/>'
        f'<START_DT value="{start}"/><END_DT value="{end}"/>'
        f'<S_TYPE value="{S_TYPE}"/><S_COUNTRY value="{COUNTRY}"/><D_TYPE value="{D_TYPE}"/>'
        '</reqParam>'
    )


def headers_for_service() -> dict:
    return {
        "Content-Type": "application/xml; charset=UTF-8",
        "Accept": "*/*",
        "Referer": PAGE_URL,
        "Origin": BASE,
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": UA,
    }


def new_session():
    """세션 하나를 재사용한다 — 10회 호출에서 JSESSIONID 발급(GET)을 한 번만 한다."""
    import requests

    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"})
    s.get(PAGE_URL, timeout=40)
    return s


def session_refresh(session) -> None:
    try:
        session.get(PAGE_URL, timeout=30)
    except Exception:  # noqa: BLE001
        pass


def probe_site(session) -> str:
    """화면 GET 으로 접근 상태를 판별한다 → 'ready' | 'challenge' | 'blocked' | 'html'."""
    r = session.get(PAGE_URL, timeout=40)
    kind = classify_non_xml(r.content, r.headers.get("content-type", ""))
    if kind in ("challenge", "blocked", "html", "empty"):
        return kind
    lowered = r.text.lower()
    if any(m in lowered for m in PAGE_READY_MARKERS):
        return "ready"
    return "html"


def fetch_via_http(start: str, end: str, limit: int = LIMIT,
                   timeout: int = 220, attempts: int = 3,
                   session=None) -> list[dict]:
    """화면이 사용하는 XML POST 서비스를 직접 호출한다. session 전달 시 재사용."""
    import requests

    last_err: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            s = session or requests.Session()
            if session is None:
                s.headers.update({"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"})
                s.get(PAGE_URL, timeout=40)  # JSESSIONID 확보
            r = s.post(SERVICE_URL,
                       data=build_request_xml(start, end, limit).encode("utf-8"),
                       headers=headers_for_service(), timeout=timeout)
            r.raise_for_status()
            rows = parse_service_xml(r.content, r.headers.get("content-type", ""))
            if not rows:
                raise SeibroResponseError("empty", "응답에 데이터 행이 없습니다 (result=0)",
                                          snippet(r.content))
            log.info("  HTTP OK  %s~%s  %d행  %.1fs", start, end, len(rows), r.elapsed.total_seconds())
            return rows
        except SeibroResponseError as e:
            if e.blocking:
                # 봇 차단·거부 페이지 — 같은 요청을 다시 보내도 같은 답이 온다
                raise
            last_err = e
            log.warning("  HTTP 실패(%d/%d) %s~%s : %s", attempt, attempts, start, end, e)
            if attempt < attempts:
                time.sleep(2 * attempt)
                if session is not None:
                    session_refresh(session)
        except Exception as e:  # noqa: BLE001
            last_err = e
            log.warning("  HTTP 실패(%d/%d) %s~%s : %s", attempt, attempts, start, end, e)
            if attempt < attempts:
                time.sleep(2 * attempt)
                if session is not None:
                    session_refresh(session)
    raise RuntimeError(f"HTTP 수집 실패: {last_err}")


def parse_service_xml(content: bytes, content_type: str = "") -> list[dict]:
    """<vector><data><result>...</result></data>...</vector> → dict 리스트.

    XML 이 아닌 응답(차단·오류 HTML)과 깨진 XML 은 ExpatError 대신
    SeibroResponseError(kind=...) 로 바꾸어 던진다.
    """
    kind = classify_non_xml(content, content_type)
    if kind:
        raise SeibroResponseError(kind, KIND_DETAIL[kind], snippet(content))
    try:
        root = ET.fromstring(content)
    except ET.ParseError as e:
        raise SeibroResponseError("malformed-xml", f"{KIND_DETAIL['malformed-xml']} ({e})",
                                  snippet(content)) from e
    rows: list[dict] = []
    for node in root.findall("data"):
        result = node.find("result")
        if result is None:
            continue
        rows.append({child.tag: (child.get("value") or "").strip() for child in result})
    return rows


class BrowserSession:
    """헤드리스 Chromium 세션 — 사이트의 봇 차단 챌린지를 브라우저 JS 가 스스로 통과한다.

    통과한 뒤에는 그 브라우저의 쿠키를 가진 APIRequestContext 로 XML POST 만 보낸다.
    화면의 WebSquare 객체(a1_radio1·getPList 등)를 직접 만지지 않는다 — 부팅 전에 호출해
    `ReferenceError: a1_radio1 is not defined` 가 나고 화면 개편마다 깨지던 경로였다.
    """

    def __init__(self, timeout: int = 180):
        self.timeout = timeout
        self._pw = None
        self.browser = None
        self.ctx = None
        self.page = None

    # -- 수명주기 -------------------------------------------------------- #
    def __enter__(self) -> "BrowserSession":
        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:  # noqa: BLE001
            raise SeibroResponseError(
                "no-playwright",
                "Playwright 미설치 — requirements.txt 와 워크플로우 설치 단계를 확인하세요") from e
        try:
            self._pw = sync_playwright().start()
            self.browser = self._launch(self._pw)
            self.ctx = self.browser.new_context(
                user_agent=UA, locale="ko-KR", viewport={"width": 1600, "height": 1000},
                timezone_id="Asia/Seoul")
            self.ctx.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
            self.page = self.ctx.new_page()
            self._open_site()
        except SeibroResponseError:
            self.close()
            raise
        except Exception as e:  # noqa: BLE001
            self.close()
            raise SeibroResponseError("no-browser", f"Playwright Chromium 실행 실패: {e}") from e
        if not self.wait_ready():
            state = self._page_state()
            self.close()
            raise SeibroResponseError(
                "challenge" if state == "challenge" else "blocked",
                f"브라우저가 SEIBro 봇 차단을 통과하지 못했습니다 (마지막 응답 상태 {state})")
        log.info("  브라우저 세션 준비 완료 (쿠키 %d개)", len(self.cookies()))
        return self

    def _open_site(self) -> None:
        """사람이 들어오는 순서와 같게: 홈 → 화면. 거부 페이지면 한 번 더 시도한다."""
        self.page.goto(BASE + "/", wait_until="domcontentloaded", timeout=90000)
        self._saw_challenge = False
        self.wait_ready(timeout=min(self.timeout, 60))
        for attempt in (1, 2):
            self.page.goto(PAGE_URL, wait_until="domcontentloaded", timeout=90000)
            if self._page_state() != "blocked":
                return
            log.warning("  SEIBro 거부 페이지 응답 (%d/2) — 잠시 뒤 다시 열어 봅니다", attempt)
            self.page.wait_for_timeout(4000)


    @staticmethod
    def _launch(pw):
        """전체 Chromium(new headless) 우선, 없으면 기본 headless shell."""
        args = ["--no-sandbox", "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled"]
        errors: list[Exception] = []
        for extra in ({"channel": "chromium"}, {}):
            try:
                return pw.chromium.launch(headless=True, args=args, **extra)
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        raise errors[-1]

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        try:
            if self.browser is not None:
                self.browser.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._pw is not None:
                self._pw.stop()
        except Exception:  # noqa: BLE001
            pass
        self.browser = self.ctx = self.page = self._pw = None

    # -- 상태 ------------------------------------------------------------ #
    def cookies(self) -> list[dict]:
        try:
            return self.ctx.cookies() if self.ctx is not None else []
        except Exception:  # noqa: BLE001
            return []

    def _html(self) -> str:
        try:
            return self.page.content() if self.page is not None else ""
        except Exception:  # noqa: BLE001
            return ""

    def _page_state(self, html: str | None = None) -> str:
        """현재 화면 상태: 'challenge' | 'blocked' | 'ready'. (테스트 가능한 순수 판별)"""
        html = self._html() if html is None else html
        lowered = html.lower()
        if any(m in lowered for m in CHALLENGE_MARKERS):
            return "challenge"
        if any(m in html for m in BLOCKED_MARKERS):
            return "blocked"
        return "ready"

    def wait_ready(self, timeout: int | None = None) -> bool:
        """챌린지 페이지가 스스로 지문을 POST 하고 새로고침할 때까지 기다린다."""
        deadline = time.time() + (timeout or self.timeout)
        while time.time() < deadline:
            state = self._page_state()
            if state == "challenge":
                if not getattr(self, "_saw_challenge", False):
                    self._saw_challenge = True
                    log.info("  봇 차단 챌린지 감지 — 브라우저 JS 통과 대기")
                self.page.wait_for_timeout(1500)   # 지문 POST → 204 → reload
                continue
            if state == "blocked":
                return False
            try:
                if self.page.evaluate(
                        "() => typeof window.getPList === 'function'"
                        " || !!(window.WebSquare && window.WebSquare.util)"):
                    return True
            except Exception:  # noqa: BLE001
                pass
            if self.cookies():
                # 화면 부팅 전이지만 챌린지는 통과해 쿠키가 생긴 상태 — POST 가능
                return True
            self.page.wait_for_timeout(1000)
        return False

    # -- 조회 ------------------------------------------------------------ #
    def post_xml(self, start: str, end: str, limit: int = LIMIT,
                 timeout: int | None = None) -> list[dict]:
        resp = self.ctx.request.post(
            SERVICE_URL,
            data=build_request_xml(start, end, limit).encode("utf-8"),
            headers=headers_for_service(),
            timeout=int((timeout or self.timeout) * 1000),
        )
        body = resp.body()
        rows = parse_service_xml(body, resp.headers.get("content-type", ""))
        if not rows:
            raise SeibroResponseError("empty", "응답에 데이터 행이 없습니다 (result=0)",
                                      snippet(body))
        log.info("  BROWSER OK  %s~%s  %d행", start, end, len(rows))
        return rows


def transfer_cookies(cookies: list[dict], session) -> int:
    """Playwright 쿠키 → requests.Session. 옴긴 개수를 돌려준다."""
    moved = 0
    for c in cookies or []:
        try:
            kwargs: dict[str, Any] = {"path": c.get("path") or "/"}
            domain = (c.get("domain") or "").lstrip(".")
            if domain:
                kwargs["domain"] = domain
            session.cookies.set(c["name"], c["value"], **kwargs)
            moved += 1
        except Exception:  # noqa: BLE001
            continue
    return moved


def fetch_via_browser(start: str, end: str, limit: int = LIMIT,
                      timeout: int = 180) -> list[dict]:
    """브라우저로 한 번만 조회한다 (--force-browser·단발 확인용)."""
    with BrowserSession(timeout=timeout) as bs:
        return bs.post_xml(start, end, limit, timeout)


class SeibroClient:
    """SEIBro 접근을 한 곳에서 관리한다.

    mode='http'    : requests 세션으로 XML POST (가장 빠름)
    mode='browser' : 헤드리스 브라우저가 챌린지를 통과한 뒤 그 쿠키로 XML POST
    HTTP 가 차단되면 그 실행 동안은 브라우저 모드로 고정한다(브라우저 1회 기동 재사용).
    """

    def __init__(self, *, force_browser: bool = False, timeout: int = 220,
                 attempts: int = 2):
        self.mode = "browser" if force_browser else "http"
        self.timeout = timeout
        self.attempts = attempts
        self.session = None
        self.browser: BrowserSession | None = None
        self.browser_error: Exception | None = None
        self.access = "unknown"

    def __enter__(self) -> "SeibroClient":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def start(self) -> str:
        if self.mode == "http":
            try:
                self.session = new_session()
                self.access = probe_site(self.session)
                log.info("SEIBro 세션 확보 완료 (접근 상태 %s)", self.access)
                if self.access == "ready":
                    return self.mode
                log.warning("SEIBro 화면이 정상 응답하지 않습니다(%s) — 브라우저 모드로 전환",
                            self.access)
            except Exception as e:  # noqa: BLE001
                self.access = "network"
                log.warning("세션 확보 실패(%s) — 브라우저 모드로 시도", e)
        self.open_browser()
        return self.mode

    def open_browser(self) -> None:
        if self.browser is not None:
            return
        if self.browser_error is not None:      # 한 번 실패하면 기간마다 다시 띄우지 않는다
            raise self.browser_error
        bs = BrowserSession(timeout=max(90, min(self.timeout, 240)))
        try:
            bs.__enter__()
        except Exception as e:  # noqa: BLE001
            self.browser_error = e
            raise
        self.browser = bs
        self.mode = "browser"

    def close(self) -> None:
        if self.browser is not None:
            self.browser.close()
            self.browser = None

    def fetch(self, start: str, end: str, limit: int = LIMIT) -> tuple[list[dict], str]:
        """(rows, via) 반환. HTTP 우선 → 실패 시 브라우저 폴백."""
        http_err: Exception | None = None
        if self.mode == "http":
            try:
                return fetch_via_http(start, end, limit, self.timeout,
                                      attempts=self.attempts, session=self.session), "http"
            except Exception as e:  # noqa: BLE001
                http_err = e
                log.warning("  → Playwright 폴백 시도 (%s)", e)
        try:
            self.open_browser()
            return self._fetch_browser(start, end, limit)
        except Exception as e:  # noqa: BLE001
            msg = f"{http_err} → {e}" if http_err else str(e)
            raise RuntimeError(msg) from e

    def _fetch_browser(self, start: str, end: str, limit: int) -> tuple[list[dict], str]:
        last: Exception | None = None
        for attempt in (1, 2):
            try:
                return self.browser.post_xml(start, end, limit, self.timeout), "browser"
            except Exception as e:  # noqa: BLE001
                last = e
                log.warning("  브라우저 조회 실패(%d/2) %s~%s : %s", attempt, start, end, e)
                if attempt < 2:
                    time.sleep(2 * attempt)
        raise RuntimeError(f"브라우저 수집 실패: {last}")


# --------------------------------------------------------------------------- #
# 카탈로그 매핑 / 자동 분류
# --------------------------------------------------------------------------- #
ETF_HINTS = ("ETF", "ETN", "TRUST", "SHARES", "DIREXION", "PROSHARES", "ISHARES",
             "VANGUARD", "INVESCO", "SPDR", "NEOS", "ROUNDHILL", "DEFIANCE",
             "GRANITE", "TEMA", "TRADR", "MICROSECTORS", "T-REX", "TREX",
             "WEBS", "ULTRASHARES", "GLOBAL X")


def clean_name(raw: str) -> str:
    """SEIBro 종목명에 붙는 권리처리 꼬리표(CHAN/SPLR/MRGR/EXOF + 코드)를 제거."""
    name = re.sub(r"\s+", " ", (raw or "").replace("\n", " ")).strip()
    name = re.split(r"\s+(?:CHAN|SPLR|MRGR|EXOF)\s+\d", name)[0]
    return name.strip(" -·")


def guess_etf_type(name: str) -> str:
    n = name.upper()
    if re.search(r"(BEAR|INVERSE|SHORT|SOXS|SQQQ)", n) and re.search(r"3X|300%", n):
        return "3x 인버스"
    if re.search(r"3X|300%|ULTRAPRO|BULL 3", n):
        return "3x 레버리지"
    if re.search(r"2X|200%|ULTRA|DAILY TARGET", n) and not re.search(r"ULTRA\s*(SHORT|PRO)", n):
        return "2x 레버리지"
    if re.search(r"INVERSE|BEAR|SHORT", n):
        return "1x 인버스"
    if re.search(r"INCOME|YIELD|PREMIUM", n):
        return "월배당"
    if re.search(r"DIVIDEND", n):
        return "배당성장"
    if re.search(r"TREASURY|T-BILL|BILL|BOX|MONEY MARKET", n):
        return "단기채"
    if re.search(r"INDEX|S&P|SP 500|NASDAQ|500|SEMICONDUCTOR|RUSSELL|MSCI", n):
        return "지수 추종"
    return "테마 집중"


def classify(isin: str, name_en: str, catalog: dict) -> dict:
    """카탈로그 우선, 없으면 영문명 키워드로 STOCK/ETF 자동 판별."""
    meta = catalog.get(isin)
    if meta:
        return {
            "nameKo": meta.get("nameKo") or name_en,
            "ticker": meta.get("ticker") or "",
            "type": meta.get("type") or "STOCK",
            "etfType": meta.get("etfType"),
            "strategy": meta.get("strategy") or "",
            "issuer": meta.get("issuer"),
            "officialUrl": meta.get("officialUrl"),
            "cataloged": True,
        }
    upper = name_en.upper()
    is_etf = any(h in upper for h in ETF_HINTS)
    return {
        "nameKo": name_en,          # 카탈로그 미등록 → 영문명 그대로 안전 표기
        "ticker": "",
        "type": "ETF" if is_etf else "STOCK",
        "etfType": guess_etf_type(name_en) if is_etf else None,
        "strategy": "카탈로그 미등록 — SEIBro 영문명 기준 자동 분류",
        "issuer": None,
        "officialUrl": None,
        "cataloged": False,
    }


def to_int(v: Any) -> int:
    try:
        return int(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return 0


def build_items(rows: list[dict], catalog: dict, limit: int = LIMIT) -> list[dict]:
    items = []
    for i, r in enumerate(rows[:limit], start=1):
        name_en = clean_name(r.get("KOR_SECN_NM", ""))
        isin = (r.get("ISIN") or "").strip()
        meta = classify(isin, name_en, catalog)
        buy = to_int(r.get("SUM_FRSEC_BUY_AMT"))
        sell = to_int(r.get("SUM_FRSEC_SELL_AMT"))
        total = to_int(r.get("SUM_FRSEC_TOT_AMT")) or (buy + sell)
        net = to_int(r.get("SUM_FRSEC_NET_BUY_AMT"))
        denom = total if total else (buy + sell)
        items.append({
            "rank": to_int(r.get("RNUM")) or i,
            "country": r.get("NATION_NM", "미국"),
            "isin": isin,
            "nameEn": name_en,
            "nameKo": meta["nameKo"],
            "ticker": meta["ticker"],
            "type": meta["type"],
            "etfType": meta["etfType"],
            "strategy": meta["strategy"],
            "issuer": meta["issuer"],
            "officialUrl": meta["officialUrl"],
            "cataloged": meta["cataloged"],
            "buy": buy,
            "sell": sell,
            "total": total,
            "netBuy": net,
            "buyRatio": round(buy / denom * 100, 1) if denom else 0.0,
        })
    return items


def assign_type_ranks(items: list[dict]) -> None:
    """보드 패널(개별 / ETF) 안에서의 순위(typeRank)를 매긴다 — 화면 표시 순서와 동일."""
    by_type: dict[str, list[dict]] = {}
    for it in items:
        by_type.setdefault(it["type"], []).append(it)
    for lst in by_type.values():
        lst.sort(key=lambda x: (-(x["netBuy"] or 0), x.get("rank") or 999))
        for i, it in enumerate(lst, start=1):
            it["typeRank"] = i


ETF_GROUPS = [
    ("레버리지·인버스", {"3x 레버리지", "3x 인버스", "2x 레버리지", "1x 인버스"}),
    ("지수 추종", {"지수 추종"}),
    ("배당·인컴", {"월배당", "배당성장"}),
    ("단기채", {"단기채"}),
    ("테마 집중", {"테마 집중"}),
]


def attach_comparison(items: list[dict], prev_items: list[dict] | None) -> None:
    """직전 동기간 대비 순위·순매수 변화를 실제 값으로 계산해 붙인다."""
    prev_map = {p["isin"]: p for p in (prev_items or [])}
    for it in items:
        p = prev_map.get(it["isin"]) if prev_items is not None else None
        in_panel = it["typeRank"] <= TOP_N
        in_panel10 = it["typeRank"] <= NEW_TOP
        if prev_items is None:
            # 직전 기간 수집 자체가 실패 → 비교 불가 (가짜 값 금지)
            it.update({"prevRank": None, "prevSeibroRank": None, "prevNetBuy": None,
                       "rankDelta": None, "isNewTop10": None, "isNewTop20": None,
                       "netDelta": None, "netDeltaPct": None, "compare": False})
            continue
        if p is None:
            it.update({"prevRank": None, "prevSeibroRank": None, "prevNetBuy": None,
                       "rankDelta": "NEW" if in_panel else None,
                       "isNewTop10": in_panel10,
                       "isNewTop20": in_panel,
                       "netDelta": None, "netDeltaPct": None, "compare": True})
            continue
        prev_net = p.get("netBuy")
        delta = (it["netBuy"] or 0) - (prev_net or 0)
        pct = (delta / abs(prev_net) * 100) if prev_net else None
        it.update({
            "prevRank": p["typeRank"],
            "prevSeibroRank": p.get("rank"),
            "prevNetBuy": prev_net,
            "rankDelta": p["typeRank"] - it["typeRank"],
            "isNewTop10": bool(in_panel10 and p["typeRank"] > NEW_TOP),
            "isNewTop20": bool(in_panel and p["typeRank"] > TOP_N),
            "netDelta": delta,
            "netDeltaPct": round(pct, 1) if pct is not None else None,
            "compare": True,
        })


def panel_sums(items: list[dict] | None) -> dict:
    if not items:
        return {"stock": None, "etf": None, "stockCount": 0, "etfCount": 0}
    sel = [i for i in items if i["typeRank"] <= TOP_N]
    stock = [i for i in sel if i["type"] == "STOCK"]
    etf = [i for i in sel if i["type"] == "ETF"]
    return {
        "stock": sum(i["netBuy"] for i in stock), "stockCount": len(stock),
        "etf": sum(i["netBuy"] for i in etf), "etfCount": len(etf),
    }


def build_summary(items: list[dict], prev_items: list[dict] | None) -> dict:
    now = panel_sums(items)
    prev = panel_sums(prev_items) if prev_items is not None else None
    def pct(a, b):
        if a is None or b is None or not b:
            return None
        return round((a - b) / abs(b) * 100, 1)
    total_now = (now["stock"] or 0) + (now["etf"] or 0)
    total_prev = ((prev["stock"] or 0) + (prev["etf"] or 0)) if prev else None
    etfs = [i for i in items if i["type"] == "ETF" and i["typeRank"] <= TOP_N]
    etf_sum = sum(i["netBuy"] for i in etfs)
    groups = []
    for label, types in ETF_GROUPS:
        sel = [i for i in etfs if (i.get("etfType") or "테마 집중") in types]
        s = sum(i["netBuy"] for i in sel)
        groups.append({"label": label, "netBuy": s, "count": len(sel),
                       "pct": round(s / etf_sum * 100, 1) if etf_sum else 0.0})
    new_sel = [i for i in items if i["typeRank"] <= NEW_TOP and i.get("isNewTop10")]
    new20_sel = [i for i in items
                 if i["typeRank"] <= TOP_N and i.get("isNewTop20") and not i.get("isNewTop10")]
    return {
        "stock": now["stock"], "stockCount": now["stockCount"],
        "etf": now["etf"], "etfCount": now["etfCount"],
        "stockPrev": prev["stock"] if prev else None,
        "etfPrev": prev["etf"] if prev else None,
        "stockChange": pct(now["stock"], prev["stock"]) if prev else None,
        "etfChange": pct(now["etf"], prev["etf"]) if prev else None,
        "total": total_now,
        "totalPrev": total_prev,
        "totalChange": pct(total_now, total_prev) if prev else None,
        "totalChangeAmt": (total_now - total_prev) if prev else None,
        "etfGroups": groups,
        "newCount": len(new_sel),
        "newStock": len([i for i in new_sel if i["type"] == "STOCK"]),
        "newEtf": len([i for i in new_sel if i["type"] == "ETF"]),
        "new20Count": len(new20_sel),
        "new20Stock": len([i for i in new20_sel if i["type"] == "STOCK"]),
        "new20Etf": len([i for i in new20_sel if i["type"] == "ETF"]),
        "compare": prev is not None,
    }


def prev_block(prev_items: list[dict], start: str, end: str, via: str) -> dict:
    return {
        "start": start, "end": end, "range": pretty_range(start, end),
        "short": short_range(start, end),
        "fetchedAt": datetime.now(KST).isoformat(timespec="seconds"),
        "source": f"SEIBro 종목별내역(주식TOP50) · 결제금액/순매수결제/미국 · via {via}",
        "count": len(prev_items),
        "items": [{k: p.get(k) for k in ("isin", "nameKo", "type", "rank", "netBuy")}
                  for p in prev_items],
    }


# --------------------------------------------------------------------------- #
# 저장 / 보존
# --------------------------------------------------------------------------- #
def load_json(path: str, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def reuse_prev_from_existing(existing: dict | None, start: str, end: str,
                             prev_start: str, prev_end: str) -> list[dict] | None:
    """직전 기간 조회만 실패했고 기존 JSON의 기간·직전기간이 똑같으면
    이미 계산해 둔 직전 값(같은 구간)을 그대로 쓴다. (다른 구간이면 쓰지 않는다)"""
    if not existing or existing.get("start") != start or existing.get("end") != end:
        return None
    pv = existing.get("prev") or {}
    if pv.get("failed") or pv.get("start") != prev_start or pv.get("end") != prev_end:
        return None
    items = pv.get("items") or []
    if not items:
        return None
    # 미니 블록에는 typeRank가 없으므로 기존 기간 아이템의 계산값으로 복원
    by_isin = {i["isin"]: i for i in existing.get("items", []) if i.get("isin")}
    restored = []
    for raw in items:
        prev_it = dict(raw)
        prev_it.setdefault("type", by_isin.get(raw["isin"], {}).get("type"))
        restored.append(prev_it)
    assign_type_ranks([r for r in restored if r.get("type")])
    return [r for r in restored if r.get("type")]


def diagnose() -> int:
    """접속 상태 진단: 화면 GET 과 XML POST 응답 종류만 본다 (데이터 파일은 건드리지 않음)."""
    start, end = period_range(days=7)
    try:
        s = new_session()
        state = probe_site(s)
        log.info("화면 GET 상태: %s", state)
        r = s.post(SERVICE_URL, data=build_request_xml(start, end).encode("utf-8"),
                   headers=headers_for_service(), timeout=60)
        kind = classify_non_xml(r.content, r.headers.get("content-type", ""))
        log.info("XML POST: %s · HTTP %d · %d바이트 · %s~%s",
                 kind or "xml", r.status_code, len(r.content), start, end)
        if kind is None:
            rows = parse_service_xml(r.content, r.headers.get("content-type", ""))
            log.info("정상 수집 가능 — %d행 · 1위 %s", len(rows),
                     rows[0].get("KOR_SECN_NM", "-") if rows else "-")
            return 0
        log.warning("차단 응답 — 앞부분: %s", snippet(r.content))
    except Exception as e:  # noqa: BLE001
        log.error("진단 실패: %s", e)
    return 3


def main() -> int:
    ap = argparse.ArgumentParser(description="SEIBro 서학개미 순매수결제 수집")
    ap.add_argument("--periods", default="", help="쉼표 구분 기간 id (1w,1m,3m,6m,9m,12m). 기본 전체")
    ap.add_argument("--limit", type=int, default=LIMIT, help="기간별 수집 개수 (기본 50)")
    ap.add_argument("--out", default=DATA_PATH, help="출력 JSON 경로")
    ap.add_argument("--force-browser", action="store_true", help="HTTP를 건너뛰고 Playwright 폴백만 사용")
    ap.add_argument("--skip-prev", action="store_true", help="직전 동기간 조회를 생략 (디버그)")
    ap.add_argument("--timeout", type=int, default=220, help="기간별 요청 타임아웃(초) — 12개월 구간은 러너에서 120초 안팎 걸린다")
    ap.add_argument("--deadline", type=int, default=1100,
                    help="전체 수집 시간 예산(초). 넘으면 남은 기간은 기존 데이터 보존 (워크플로우 25분 제한 대비)")
    ap.add_argument("--check", action="store_true",
                    help="수집만 확인하고 데이터 파일은 건드리지 않는다 (기간 기본 1w)")
    ap.add_argument("--diagnose", action="store_true",
                    help="접속 상태만 진단하고 종료 (ready/challenge/blocked)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(message)s")

    if args.check and not args.periods:
        args.periods = "1w"        # 안전 점검은 가벼운 한 기간으로

    if args.diagnose:
        return diagnose()

    wanted = [p for p in PERIODS if not args.periods or p["id"] in
              {x.strip() for x in args.periods.split(",") if x.strip()}]
    if not wanted:
        log.error("알 수 없는 기간 지정: %s", args.periods)
        return 2

    catalog = load_json(CATALOG_PATH, {})
    previous = load_json(args.out, {})
    prev_periods = previous.get("periods", {}) if isinstance(previous, dict) else {}
    log.info("카탈로그 %d종 · 기존 데이터 기간 %s", len(catalog), sorted(prev_periods) or "없음")

    periods_out = dict(prev_periods)
    results: dict[str, dict] = {}
    failures: dict[str, str] = {}

    started_at = time.time()
    client = SeibroClient(force_browser=args.force_browser, timeout=args.timeout)
    try:
        client.start()
    except Exception as e:  # noqa: BLE001
        log.warning("접속 준비 실패(%s) — 기간별로 다시 시도합니다", e)

    for p in wanted:
        if time.time() - started_at > args.deadline:
            log.warning("시간 예산(%ds) 초과 — 남은 기간은 건너뜁니다", args.deadline)
            failures[p["id"]] = "시간 예산 초과"
            break
        months, days = p.get("months"), p.get("days")
        start, end = period_range(months, days=days)
        p_start, p_end = prev_period_range(months, days=days)
        log.info("[%s] %s ~ %s 수집 시작 (직전 %s ~ %s)", p["id"], start, end, p_start, p_end)
        rows, via, err = None, None, None

        try:
            rows, via = client.fetch(start, end, args.limit)
        except Exception as e:  # noqa: BLE001
            err = str(e)
            log.error("  → 수집 실패: %s", e)

        if not rows:
            failures[p["id"]] = err or "unknown"
            if p["id"] in prev_periods:
                kept = dict(prev_periods[p["id"]])
                kept["stale"] = True
                kept["staleReason"] = (err or "수집 실패")[:300]
                periods_out[p["id"]] = kept
                log.warning("  기존 데이터 보존 (%s)", kept.get("range"))
            else:
                periods_out[p["id"]] = {
                    "start": start, "end": end, "range": pretty_range(start, end),
                    "short": short_range(start, end),
                    "fetchedAt": None, "source": None, "count": 0, "stale": True,
                    "staleReason": (err or "수집 실패")[:300], "items": [],
                }
            continue

        items = build_items(rows, catalog, args.limit)
        assign_type_ranks(items)

        # ---- 직전 동기간 ----
        prev_items, prev_meta, prev_err = None, None, None
        if args.skip_prev:
            prev_err = "직전 기간 조회 생략(--skip-prev)"
        else:
            time.sleep(0.6)
            try:
                p_rows, p_via = client.fetch(p_start, p_end, args.limit)
                prev_items = build_items(p_rows, catalog, args.limit)
                assign_type_ranks(prev_items)
                prev_meta = prev_block(prev_items, p_start, p_end, p_via)
            except Exception as e:  # noqa: BLE001
                prev_err = str(e)
                log.warning("  직전 기간 수집 실패: %s", e)
                prev_items = reuse_prev_from_existing(prev_periods.get(p["id"]),
                                                      start, end, p_start, p_end)
                if prev_items:
                    log.info("  기존 데이터의 동일 구간 직전 값을 재사용")
                else:
                    prev_meta = {"start": p_start, "end": p_end,
                                 "range": pretty_range(p_start, p_end),
                                 "short": short_range(p_start, p_end),
                                 "failed": True, "reason": prev_err[:300]}

        attach_comparison(items, prev_items)
        summary = build_summary(items, prev_items)

        periods_out[p["id"]] = {
            "start": start,
            "end": end,
            "range": pretty_range(start, end),
            "short": short_range(start, end),
            "fetchedAt": datetime.now(KST).isoformat(timespec="seconds"),
            "source": f"SEIBro 종목별내역(주식TOP50) · 결제금액/순매수결제/미국 · via {via}",
            "count": len(items),
            "stale": False,
            "prev": prev_meta,
            "summary": summary,
            "items": items,
        }
        results[p["id"]] = {
            "count": len(items), "via": via,
            "top": items[0]["nameKo"] if items else "",
            "new": summary["newCount"],
            "compare": summary["compare"],
        }
        log.info("  완료 %d종 / 1위 %s / 신규 %d / 직전비교 %s",
                 len(items), items[0]["nameKo"] if items else "-",
                 summary["newCount"], "OK" if summary["compare"] else "불가")

    client.close()

    if args.check:
        log.info("[check] 수집 확인 모드 — 데이터 파일은 변경하지 않습니다")
        for pid, r in results.items():
            log.info("  %-3s 수집 %d종 via %s · 1위 %s", pid, r["count"], r["via"], r["top"])
        for pid, msg in failures.items():
            log.error("  %-3s 실패: %s", pid, msg)
        return 0 if results and not failures else 1

    ordered_ids = [p["id"] for p in PERIODS if p["id"] in periods_out]
    payload = {
        "updatedAt": datetime.now(KST).isoformat(timespec="seconds"),
        "source": {
            "name": "한국예탁결제원 증권정보포털(SEIBro)",
            "page": PAGE_URL,
            "condition": {"현황구분": "결제금액", "세부구분": "순매수결제",
                          "국가": "미국", "단위": "USD"},
            "note": ("순매수결제 = 매수결제 - 매도결제 (USD). 결제일 기준 집계. "
                     "순위 변화·신규 진입은 각 기간의 직전 동기간 실조회 결과와 비교. "
                     "NEW = 직전 동기간 TOP10 밖 → 이번 TOP10 진입, "
                     "NEW(연한) = 직전 TOP20 밖 → 이번 11~20위 진입."),
        },
        "periodsMeta": PERIODS,
        "periods": {k: periods_out[k] for k in ordered_ids},
    }

    # 데이터가 그대로면 파일을 바꾸지 않는다 → Actions가 실제 변경 때만 커밋한다.
    def sig(p):
        return json.dumps({"items": p.get("items"), "prev": (p.get("prev") or {}).get("items"),
                           "stale": bool(p.get("stale"))},
                          sort_keys=True, ensure_ascii=False)

    fetched_ids = [p["id"] for p in wanted]
    same = bool(prev_periods) and all(pid in prev_periods for pid in fetched_ids) and all(
        sig(prev_periods[pid]) == sig(periods_out[pid]) for pid in fetched_ids)
    if same and previous.get("updatedAt"):
        payload = previous                      # updatedAt·fetchedAt 그대로 유지
        log.info("수집 결과가 기존과 동일 — 파일을 변경하지 않습니다 (커밋 없음)")
    else:
        log.info("데이터 변경 있음 — updatedAt 갱신")

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    tmp = args.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, args.out)

    log.info("저장 완료 → %s (성공 %d · 실패 %d)", args.out, len(results), len(failures))
    for pid in ordered_ids:
        d = periods_out[pid]
        flag = " (stale)" if d.get("stale") else ""
        top = d["items"][0] if d.get("items") else None
        log.info("  %-3s %-23s %3d종 1위 %s%s", pid, d.get("range", ""), d.get("count", 0),
                 top["nameKo"] if top else "-", flag)

    if failures and len(failures) == len(wanted):
        log.error("모든 기간 수집 실패 — 기존 데이터 유지")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
