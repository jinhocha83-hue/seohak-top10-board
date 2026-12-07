#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
서학개미 TOP10 보드 — SEIBro 외화증권 결제 데이터 수집기
=========================================================

한국예탁결제원 증권정보포털(SEIBro) 「종목별내역(주식TOP50)」 화면의
내부 WebSquare 서비스(OvsSecIsinPTask / getImptFrcurStkSetlAmtList)를
직접 호출해 '결제금액 · 순매수결제 · 미국' 기준 상위 종목을 수집한다.

수집 방식
  1순위 : XML POST (requests) — 화면이 실제로 쓰는 callServletService.jsp 를 그대로 호출
  2순위 : Playwright(Chromium) — 페이지를 띄워 조회 조건을 세팅하고 [조회]를 눌러
          브라우저가 받은 응답(XML)을 그대로 회수 (차단·일시 오류 대비 폴백)
  실패   : 기존 data/seibro_data.json 의 해당 기간 데이터를 그대로 보존 (stale 표시)

사용 예
  python scripts/fetch_seibro.py                 # 5개 기간 전체
  python scripts/fetch_seibro.py --periods 1m    # 한 기간만
  python scripts/fetch_seibro.py --force-browser # 폴백 경로 강제 테스트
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

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_PATH = os.path.join(ROOT, "data", "seibro_data.json")
CATALOG_PATH = os.path.join(ROOT, "data", "metadata_catalog.json")

log = logging.getLogger("seibro")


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


def period_range(months: int) -> tuple[str, str]:
    end = reference_end_date()
    start = months_back(end, months)
    return start.strftime("%Y%m%d"), end.strftime("%Y%m%d")


def pretty_range(start: str, end: str) -> str:
    f = lambda s: f"{s[0:4]}.{s[4:6]}.{s[6:8]}"
    return f"{f(start)} ~ {f(end)}"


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


def fetch_via_http(start: str, end: str, limit: int = LIMIT,
                   timeout: int = 150, attempts: int = 3) -> list[dict]:
    """화면이 사용하는 XML POST 서비스를 직접 호출한다."""
    import requests

    last_err: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            s = requests.Session()
            s.headers.update({"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"})
            s.get(PAGE_URL, timeout=40)  # JSESSIONID 확보
            r = s.post(SERVICE_URL,
                       data=build_request_xml(start, end, limit).encode("utf-8"),
                       headers=headers_for_service(), timeout=timeout)
            r.raise_for_status()
            rows = parse_service_xml(r.content)
            if not rows:
                raise ValueError("응답에 데이터 행이 없습니다 (result=0)")
            log.info("  HTTP OK  %s~%s  %d행", start, end, len(rows))
            return rows
        except Exception as e:  # noqa: BLE001
            last_err = e
            log.warning("  HTTP 실패(%d/%d) %s~%s : %s", attempt, attempts, start, end, e)
            time.sleep(2 * attempt)
    raise RuntimeError(f"HTTP 수집 실패: {last_err}")


def parse_service_xml(content: bytes) -> list[dict]:
    """<vector><data><result>...</result></data>...</vector> → dict 리스트."""
    root = ET.fromstring(content)
    rows: list[dict] = []
    for node in root.findall("data"):
        result = node.find("result")
        if result is None:
            continue
        rows.append({child.tag: (child.get("value") or "").strip() for child in result})
    return rows


def fetch_via_browser(start: str, end: str, limit: int = LIMIT,
                      timeout: int = 180) -> list[dict]:
    """Playwright 폴백: 실제 화면에서 조건을 세팅하고 [조회]를 눌러 응답 XML을 회수한다."""
    from playwright.sync_api import sync_playwright

    captured: dict[str, bytes] = {}

    def on_response(resp):
        try:
            if SERVICE_URL in resp.url and resp.request.method == "POST":
                body = resp.request.post_data or ""
                if ACTION in body:
                    captured["xml"] = resp.body()
        except Exception:  # noqa: BLE001
            pass

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = browser.new_context(user_agent=UA, locale="ko-KR", viewport={"width": 1600, "height": 1000})
        page = ctx.new_page()
        page.on("response", on_response)
        try:
            page.goto(PAGE_URL, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(9000)  # WebSquare 부팅
            page.evaluate(
                """([start, end, limit]) => {
                    a1_radio1.setValue('2');        // 결제금액
                    area_radio_2.setValue('4');     // 순매수결제
                    area_radio.setValue('US');      // 미국
                    sd1_inputCalendar1.setValue(start);
                    sd1_inputCalendar2.setValue(end);
                    pageOnCnt = limit;
                }""",
                [start, end, limit],
            )
            helper = page.evaluate(
                """() => {
                    try { document.querySelectorAll('img[alt="조회"]').forEach(e => e.style.display='inline-block'); } catch(e) {}
                    return document.querySelectorAll('img[alt="조회"]').length;
                }""")
            if helper:
                page.click('img[alt="조회"]', timeout=15000)
            else:  # 이미지가 없으면 스크립트 경로로 직접 호출
                page.evaluate("() => getPList(1)")
            deadline = time.time() + timeout
            while time.time() < deadline and "xml" not in captured:
                page.wait_for_timeout(1000)
        finally:
            browser.close()

    if "xml" not in captured:
        raise RuntimeError("Playwright 폴백: 조회 응답을 받지 못했습니다")
    rows = parse_service_xml(captured["xml"])
    if not rows:
        raise RuntimeError("Playwright 폴백: 응답 행이 비어 있습니다")
    log.info("  BROWSER OK  %s~%s  %d행", start, end, len(rows))
    return rows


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
        "strategy": "카탈로그 미등록 — SEIBro 영문명 기준 자동 분류" if is_etf
                    else "카탈로그 미등록 — SEIBro 영문명 기준 자동 분류",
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


# --------------------------------------------------------------------------- #
# 저장 / 보존
# --------------------------------------------------------------------------- #
def load_json(path: str, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def main() -> int:
    ap = argparse.ArgumentParser(description="SEIBro 서학개미 순매수결제 수집")
    ap.add_argument("--periods", default="", help="쉼표 구분 기간 id (1m,3m,6m,9m,12m). 기본 전체")
    ap.add_argument("--limit", type=int, default=LIMIT, help="기간별 수집 개수 (기본 50)")
    ap.add_argument("--out", default=DATA_PATH, help="출력 JSON 경로")
    ap.add_argument("--force-browser", action="store_true", help="HTTP를 건너뛰고 Playwright 폴백만 사용")
    ap.add_argument("--timeout", type=int, default=150, help="기간별 요청 타임아웃(초)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(message)s")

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

    for p in wanted:
        start, end = period_range(p["months"])
        log.info("[%s] %s ~ %s 수집 시작", p["id"], start, end)
        rows, via, err = None, None, None

        if not args.force_browser:
            try:
                rows, via = fetch_via_http(start, end, args.limit, args.timeout), "http"
            except Exception as e:  # noqa: BLE001
                err = str(e)
                log.warning("  → Playwright 폴백 시도")
        if rows is None:
            try:
                rows, via = fetch_via_browser(start, end, args.limit), "browser"
                err = None
            except Exception as e:  # noqa: BLE001
                err = f"{err} → {e}" if err and str(e) not in err else str(e)
                log.error("  → 수집 실패: %s", e)

        if rows:
            items = build_items(rows, catalog, args.limit)
            periods_out[p["id"]] = {
                "start": start,
                "end": end,
                "range": pretty_range(start, end),
                "fetchedAt": datetime.now(KST).isoformat(timespec="seconds"),
                "source": f"SEIBro 종목별내역(주식TOP50) · 결제금액/순매수결제/미국 · via {via}",
                "count": len(items),
                "stale": False,
                "items": items,
            }
            results[p["id"]] = {"count": len(items), "top": items[0]["nameKo"] if items else "",
                                "netTop": items[0]["netBuy"] if items else 0, "via": via}
            log.info("  완료 %d종 / 1위 %s", len(items), items[0]["nameKo"] if items else "-")
        else:
            failures[p["id"]] = err or "unknown"
            if p["id"] in prev_periods:
                kept = dict(prev_periods[p["id"]])
                kept["stale"] = True
                kept["staleReason"] = (err or "수집 실패")[:300]
                periods_out[p["id"]] = kept
                log.warning("  기존 데이터 보존 (%s)", kept.get("range"))
            else:
                allowed = {"start": start, "end": end, "range": pretty_range(start, end),
                           "fetchedAt": None, "source": None, "count": 0, "stale": True,
                           "staleReason": (err or "수집 실패")[:300], "items": []}
                periods_out[p["id"]] = allowed

    payload = {
        "updatedAt": datetime.now(KST).isoformat(timespec="seconds"),
        "source": {
            "name": "한국예탁결제원 증권정보포털(SEIBro)",
            "page": PAGE_URL,
            "condition": {"현황구분": "결제금액", "세부구분": "순매수결제",
                          "국가": "미국", "단위": "USD"},
            "note": "순매수결제 = 매수결제 - 매도결제 (USD). 결제일 기준 집계.",
        },
        "periodsMeta": PERIODS,
        "periods": {k: periods_out[k] for k in sorted(periods_out, key=lambda x: [q["id"] for q in PERIODS].index(x) if x in [q["id"] for q in PERIODS] else 99)},
    }

    # 데이터가 그대로면 파일을 바꾸지 않는다 → Actions가 실제 변경 때만 커밋한다.
    def sig(p):
        return json.dumps({"items": p.get("items"), "stale": bool(p.get("stale"))},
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
    for pid in [p["id"] for p in PERIODS if p["id"] in periods_out]:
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
