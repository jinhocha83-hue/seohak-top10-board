#!/usr/bin/env python3
"""FunETF '종목으로 ETF 찾기(국내)' 편입 현황 수집/빌드.

FunETF(https://www.funetf.co.kr/product/etf/stockItem)는 Cloudflare가
데이터센터 IP·헤드리스 브라우저를 403으로 막습니다. 그래서 GitHub Actions
러너에서는 직접 수집이 불가능하고, 실제 브라우저 세션에서 **한 종목씩**
조회한 결과를 `data/funetf_raw.jsonl` 에 남긴 뒤 이 스크립트로
`data/funetf_holdings.json` 을 만듭니다.

수집 절차(수동, 브라우저):
  1) https://www.funetf.co.kr/product/etf/stockItem 접속 → '국내' 탭
  2) 검색창에 `<TICKER> US` 입력 → 자동완성 첫 항목 선택(엔터) → 조회하기
  3) 결과 표에서 '보유비율(%)' 내림차순 상위 5개를
     data/funetf_raw.jsonl 한 줄로 기록:
     {"isin":"US67066G1040","ticker":"NVDA","name":"엔비디아","total":144,
      "etfs":[["448540","ACE 엔비디아채권혼합",59.93,1854,-0.02], ...]}
     (etfs = [종목코드, ETF명, 보유비율%, 순자산억원, 1주 수익률%])
  4) 편입 ETF가 0건인 종목은 total=0, etfs=[] 로 남기고 note 에 근거를 적는다.
     · 자동완성에 종목이 없으면 FunETF 구성종목 마스터에 없는 종목이다
       (= 국내 ETF 편입 0건) → note="FunETF 구성종목 마스터에 없음"
     · 자동완성은 되는데 조회 결과가 "원하시는 상품을 찾을 수 없습니다"면
       note="순자산 100억원 이상 기준 0건"

사용:
  python scripts/fetch_funetf.py --targets   # seibro_data.json의 개별 종목 목록
  python scripts/fetch_funetf.py --build     # raw.jsonl → funetf_holdings.json
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEIBRO = os.path.join(ROOT, "data", "seibro_data.json")
RAW = os.path.join(ROOT, "data", "funetf_raw.jsonl")
OUT = os.path.join(ROOT, "data", "funetf_holdings.json")
AS_OF = "2026-12-08"          # FunETF 화면 표기 기준일
FILTER = "순자산 100억원 이상"


def stock_targets():
    """seibro_data.json 의 모든 기간에서 개별 종목(type=STOCK)을 중복 없이."""
    with open(SEIBRO, encoding="utf-8") as f:
        d = json.load(f)
    seen, out = {}, []
    for pid in d.get("periods", {}):
        for it in d["periods"][pid].get("items", []):
            if it.get("type") != "STOCK":
                continue
            key = it.get("isin") or it.get("ticker")
            if not key or key in seen:
                continue
            seen[key] = 1
            out.append({"isin": it.get("isin"), "ticker": (it.get("ticker") or "").strip(),
                        "name": it.get("nameKo") or it.get("nameEn")})
    return out


def build():
    if not os.path.exists(RAW):
        sys.exit("data/funetf_raw.jsonl 이 없습니다.")
    items, n_raw, n_etf = {}, 0, 0
    with open(RAW, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            n_raw += 1
            etfs = sorted(r.get("etfs") or [], key=lambda e: -float(e[2]))[:5]
            items[r["isin"]] = {
                "t": r.get("ticker", ""),
                "n": r.get("name", ""),
                "total": r.get("total", 0),
                "etfs": [{"c": str(e[0]), "n": e[1], "w": float(e[2]),
                          "aum": int(e[3]), "r1w": float(e[4])} for e in etfs],
            }
            if r.get("note"):
                items[r["isin"]]["note"] = r["note"]
            if etfs:
                n_etf += 1
    kst = timezone(timedelta(hours=9))
    doc = {
        "source": {"name": "FunETF 종목으로 ETF 찾기(국내)",
                   "url": "https://www.funetf.co.kr/product/etf/stockItem"},
        "asOf": AS_OF,
        "asOfLabel": f"{AS_OF[2:4]}.{AS_OF[5:7]}.{AS_OF[8:10]} 기준",
        "filter": FILTER,
        "fetchedAt": datetime.now(kst).strftime("%Y-%m-%d"),
        "note": "FunETF가 공시 구성종목 기준으로 집계한 국내 ETF 편입비율. 상위 5개만 수록. 편입 0건 종목은 total=0으로 근거(note)와 함께 기록.",
        "stats": {"stocks": len(items), "withEtfs": n_etf},
        "items": items,
    }
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    print(f"built {OUT}: {len(items)} 종목 (편입 ETF 있음 {n_etf}) / raw {n_raw}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--targets", action="store_true", help="개별 종목 목록 출력")
    ap.add_argument("--build", action="store_true", help="raw.jsonl → holdings.json")
    a = ap.parse_args()
    if a.build:
        build()
        return
    targets = stock_targets()
    if a.targets:
        print(json.dumps(targets, ensure_ascii=False, indent=1))
        print(f"# {len(targets)} 종목", file=sys.stderr)
        return
    print(__doc__)


if __name__ == "__main__":
    main()
