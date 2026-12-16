# 서학개미 TOP10 보드

한국예탁결제원 **SEIBro**(증권정보포털)의 「외화증권예탁결제 → 종목별내역(주식TOP50)」 데이터를
매일 자동으로 받아, **미국 주식·ETF 순매수결제 상위 종목**을 한 화면에 보여주는 정적 웹 보드입니다.
GitHub Pages로 무료 호스팅하고, GitHub Actions가 매일 09:00(KST)에 데이터를 갱신합니다.

- 조회 조건: **결제금액 / 순매수결제 / 미국 / USD**
- 기간: **1주일(기본) · 1개월 · 3개월 · 6개월 · 9개월 · 12개월** — 각 기간마다 **직전 동기간**을 함께 조회해 순위 변화·신규 진입을 계산
- 표시: 개별 종목 TOP10(최대 20) · ETF TOP10(최대 20)

---

## 1. 폴더 구조

```
seohak-top10-board/
├── index.html                        # 대시보드 (GitHub Pages 진입점)
├── data/
│   ├── seibro_data.json              # 기간별 최신 데이터 (Actions가 매일 덮어씀)
│   ├── metadata_catalog.json         # ISIN별 한글명·티커·구분·ETF유형·전략·운용사 공식 URL (119종)
│   ├── funetf_holdings.json          # 개별 종목별 국내 편입 ETF 상위 5개 (FunETF 기준)
│   └── funetf_raw.jsonl              # FunETF 브라우저 수집 원본 (주 1회 수동 보완)
├── scripts/
│   ├── fetch_seibro.py               # SEIBro 수집 스크립트 (XML POST 우선, Playwright 폴백)
│   └── fetch_funetf.py               # funetf_raw.jsonl → funetf_holdings.json 빌드
├── .github/workflows/
│   └── main.yml                      # 매일 09:00 KST 자동 수집·커밋
├── requirements.txt
└── README.md
```

## 2. 데이터 기준 (숫자를 읽는 법)

| 항목 | 의미 |
|---|---|
| 매수결제 | 해당 기간 미국 주식 **매수 결제금액** (USD) |
| 매도결제 | 해당 기간 **매도 결제금액** (USD) |
| 순매수결제 | **매수결제 − 매도결제** (USD). 보드의 순위 기준 |
| 매수 비율 | 매수결제 ÷ (매수결제+매도결제) × 100 (%) |
| 직전 동기간 | 이번 기간 바로 앞의 같은 길이 구간 (예: 1주일 2026.11.28~12.04 → 직전 2026.11.21~11.27, 1개월 2026.11.05~12.04 → 직전 2026.10.05~11.04) |
| 순위 변화 `▲/▼` | 패널(개별·ETF) 안에서의 순위 변화. 직전 동기간 TOP50 실조회 결과와 비교 |
| `NEW` | 직전 동기간 **개별·ETF 각각의 TOP10**에 없던 종목이 이번 TOP10에 새로 진입(진한 배지). 직전 11~50위였다면 드로어에 `11위 → 5위`처럼 근거를 함께 표시 |
| 연한 `NEW` | 직전 동기간 TOP20 밖에서 이번 **11~20위 구간**으로 진입(펼치기 보기에서만 보임) |
| 순매수 증감 | 같은 종목의 직전 동기간 순매수결제 대비 증감액·증감률 |

- SEIBro는 **결제일** 기준으로 집계합니다. 미국은 T+1 결제라서, 한국 조회일 기준
  **이틀 전까지 결제분**이 반영됩니다(화면의 조회기준일과 동일한 규칙).
- 조회기간은 화면 규칙과 같습니다: 종료일 = 직전 영업일(일요일 −2일, 월요일 −3일),
  시작일 = 1주일은 **종료일 − 6일**(7일 포함 구간), N개월은 **종료일 − N개월 + 1일**.
  (예: 2026-12-07 기준 1주일 = 2026.11.28 ~ 2026.12.04, 1개월 = 2026.11.05 ~ 2026.12.04)
- SEIBro는 최대 **1년**까지만 조회를 허용합니다.
- 순위 변화·신규 진입은 **가짜 수치 없이** 직전 동기간을 실제로 한 번 더 조회해 계산합니다
  (기간 6개 × (이번 + 직전) = 하루 12회 호출, 보통 6~8분). 직전 기간 조회가 실패하면
  비교 값을 지어내지 않고 화면에 `비교 불가`로 표시하며, 같은 구간의 기존 계산값이 있으면 그것을 재사용합니다.

## 3. 로컬에서 실행 (1분)

```bash
cd seohak-top10-board
python3 -m http.server 8000
# 브라우저에서 http://localhost:8000 접속
```

`index.html`을 파일로 직접 열면(`file://`) 브라우저가 JSON을 막기 때문에 화면이 비어 보입니다.
반드시 위처럼 **간단한 웹서버**로 열어 주세요.

데이터를 직접 새로 받으려면:

```bash
pip install -r requirements.txt
python -m playwright install chromium   # 폴백용 (없어도 1순위 수집은 동작)
python scripts/fetch_seibro.py           # 6개 기간 + 직전 6개 기간 (12회 호출)
python scripts/fetch_seibro.py --periods 1w
python scripts/fetch_seibro.py --periods 1m
python scripts/fetch_seibro.py --skip-prev       # 직전 기간 없이 (디버그)
python scripts/fetch_seibro.py --force-browser   # Playwright 폴백 경로 테스트
```

## 4. GitHub 배포 — 초보자 5분 가이드

### ① 저장소 만들기
1. <https://github.com/new> 접속
2. **Repository name**: `seohak-top10-board`
3. **Public** 선택 (Pages 무료 사용 조건) → **Create repository**

### ② 파일 올리기
- **가장 쉬운 길**: 아래 git 명령으로 한 번에 올리기.

```bash
cd seohak-top10-board
git init -b main
git add .
git commit -m "feat: 서학개미 TOP10 보드"
git remote add origin https://github.com/<본인계정>/seohak-top10-board.git
git push -u origin main
```

- 웹에서 올릴 때는 **Add file → Upload files** 로 `index.html`, `data/`, `scripts/`, `requirements.txt`, `README.md` 를 올리세요.
  ⚠️ **`Upload files`(드래그&드롭)는 `.github` 폴더를 빠뜨립니다.** 워크플로우는 반드시 따로 넣어야 합니다:
  1. 저장소에서 **Add file → Create new file**
  2. 파일 이름 칸에 `.github/workflows/main.yml` 입력 (슬래시를 치면 폴더가 자동 생성됩니다)
  3. 이 저장소의 `.github/workflows/main.yml` 내용을 그대로 붙여넣고 **Commit changes**

### ③ Actions에 쓰기 권한 주기 (자동 커밋용)
1. 저장소 **Settings → Actions → General**
2. 맨 아래 **Workflow permissions** 에서
   **Read and write permissions** 선택 → **Save**

### ④ GitHub Pages 켜기
1. **Settings → Pages**
2. **Source**: `Deploy from a branch`
3. **Branch**: `main` / **폴더**: `/ (root)` → **Save**
4. 1~2분 뒤 `https://<본인계정>.github.io/seohak-top10-board/` 접속
   (예: `https://jinhocha83-hue.github.io/seohak-top10-board/`)

### ⑤ 첫 수동 실행
1. **Actions → Update SEIBro data → Run workflow → Run workflow**
2. 2~4분 뒤 초록 체크가 뜨면 `data/seibro_data.json`이 최신으로 커밋됩니다.
3. 보드를 새로고침하면 갱신 시각이 바뀝니다.

> 이후로는 **매일 09:00 KST**에 자동 실행됩니다. (`cron: '0 0 * * *'` = UTC 00:00 = KST 09:00)

## 5. 화면 기능

- **기간 요약 스트립(4카드)**
  - ① TOP20 총 순매수 + 개별/ETF 비중 바 + 직전 동기간 대비 증감률
  - ② 신규 진입(NEW) 칩 — 직전 동기간 TOP10 밖 → 이번 TOP10 진입 종목. 누르면 바로 상세 드로어. 11~20위 구간 신규 진입은 `11~20위 +n`으로 따로 표시
  - ③ 순위 급상승(▲) 상위 3종목 — `15→1 ▲14` 형태
  - ④ ETF 성격 비중(레버리지·인버스 / 지수 추종 / 배당·인컴 / 단기채 / 테마)
- **비교 기준 띠**: `직전 1주일(2026.11.21~11.27) 대비` + 이번 기간·갱신 시각
- **행 정보**: 순위 배지 아래 `NEW`(TOP10 진입) / 연한 `NEW`(11~20위 진입) / `▲3` / `▼2` / `—`, 금액 아래 매수 비중 미니 게이지 + 직전 대비 증감률
- **기간 세그먼트**(1주일·1/3/6/9/12개월, 기본 1주일) + 조회기간 날짜 배지
- **검색**: 한글명 · 티커 · 운용사 · ETF 유형
- **정렬**: 순매수순 / 매수결제순 / 매수비율순
- **★ 관심**: `localStorage`에 저장되어 새로고침해도 유지, `관심` 토글로 모아 보기
- **📋 요약 복사**: 개별·ETF TOP10을 `(NEW)` / `(▲3)` / `(▼2)` 순위 변화와 함께 텍스트로 복사
- **개별 종목 드로어의 「이 종목을 많이 담은 국내 ETF」**: FunETF `종목으로 ETF 찾기(국내)`
  기준 보유비중 상위 5개(순자산 100억원 이상). FunETF 구성종목 마스터에 없는 종목은
  `국내 편입 ETF 0건`으로 근거와 함께 표시하고, 수치를 지어내지 않는다.
  FunETF가 데이터센터 IP·헤드리스 브라우저를 403으로 막기 때문에 GitHub Actions에서는 수집할 수 없고,
  주 1회 브라우저에서 `scripts/fetch_funetf.py` 절차대로 보완한다(현재 보드 내 개별 종목 전수 커버).
- **행 클릭 → 상세 드로어**: 매수/매도/순매수결제, 매수 비율, **직전 동기간 순위·순매수 비교**,
  ISIN, 운용 전략, SEIBro 순위, 운용사 공식 페이지 / Yahoo Finance / 네이버 해외주식 / SEIBro 원본 링크
- **ETF 한글명 클릭** → 운용사 공식 ETF 페이지 새 탭
- **더보기** → 11~20위 확장, 기간을 바꾸면 자동으로 TOP10으로 접힘
- 모바일(390px·360px)에서 가로 스크롤 없이 6개 기간 버튼과 2줄 컴팩트 행 유지

## 6. 카탈로그에 종목 추가하기

`data/metadata_catalog.json`은 **ISIN을 키**로 쓰는 사전입니다.
새 종목이 TOP50에 들어왔는데 한글명이 영문으로 보이면, 아래 형식으로 한 줄 추가하면 됩니다.

```json
"US67066G1040": {
  "nameKo": "엔비디아",
  "ticker": "NVDA",
  "type": "STOCK",
  "etfType": null,
  "strategy": "AI 가속기·CUDA 생태계 장악, 데이터센터가 성장 축",
  "issuer": null,
  "officialUrl": null
}
```

ETF라면 `"type": "ETF"`, `"etfType"`(예: `3x 레버리지`, `2x 레버리지`, `3x 인버스`,
`지수 추종`, `월배당`, `배당성장`, `단기채`, `테마 집중`), `"issuer"`, `"officialUrl"`을 채웁니다.

카탈로그에 없는 종목은 영문명 키워드(`ETF`, `TRUST`, `DIREXION`, `PROSHARES`, `ISHARES`,
`VANGUARD`, `INVESCO`, `SPDR`, `SHARES` …)로 **STOCK/ETF를 자동 판별**하고, 한글명 자리에
영문명을 그대로 표시합니다(가짜 이름을 만들지 않습니다).

## 7. 문제 해결

| 증상 | 원인 / 해결 |
|---|---|
| 화면이 비어 있음 | `file://`로 열었거나 `data/seibro_data.json`이 없음 → 웹서버로 열기 / Actions 실행 |
| Actions에서 커밋 실패 | Settings → Actions → Workflow permissions가 **Read and write**인지 확인 |
| Actions 탭이 아예 안 보임 | `.github/workflows/main.yml`이 없음 → ②의 'Create new file' 방법으로 추가 |
| 데이터 갱신이 안 됨 | Actions 로그 확인. 특정 기간만 실패하면 그 기간은 **기존 데이터가 보존**되고 화면에 안내 배지가 뜸 |
| 로그에 `SEIBro가 요청을 거부했습니다(한국예탁결제원 'Error 안내' 페이지)` 또는 `봇 차단 챌린지(FingerprintJS)` | 2026-12-15 실행부터 SEIBro가 해외 데이터센터 IP·헤드리스 브라우저를 막고 있음. 아래 「8. 주의」의 봇 차단 항목 참고 |
| 09:00이 아니라 09:xx에 실행 | GitHub 무료 러너는 예약 시각에 몰리면 몇 분~수십 분 늦게 시작될 수 있음 (정상) |
| 한글명이 영문으로 보임 | `metadata_catalog.json`에 ISIN 추가 |

## 8. 주의

- 본 보드는 공개 정보를 정리한 **참고 자료**이며 매매 권유가 아닙니다.
- **2026-12-15 실행부터 SEIBro 앞단에 봇 차단(FingerprintJS 챌린지)이 붙어 수집이 막혔습니다.**
  (마지막 정상 수집: 2026-12-13 07:52 KST · 12/14 07:53 실행은 성공했으나 직전 구간과 같아 변경 없음)
  - 증상: `Update SEIBro data` 실행이 실패하고 로그에
    `SEIBro가 요청을 거부했습니다(한국예탁결제원 'Error 안내' 페이지)` 또는
    `봇 차단 챌린지(FingerprintJS) 응답` 이 남습니다. (12/14 이전에는 같은 러너에서 정상 수집)
  - GitHub Actions 러너(해외 데이터센터 IP)는 XML POST에 챌린지/거부 페이지를 받고,
    헤드리스 브라우저로도 같은 거부 페이지를 받습니다. 그래서 수집이 되지 않고
    기존 데이터가 `stale` 로 보존됩니다(화면에 안내 배지).
  - 스크립트는 이제 이런 응답을 XML로 착각하지 않고 원인을 그대로 알려주며,
    수집이 안 되면 25분을 기다리지 않고 빠르게 끝냅니다.
  - 복구 경로: ① SEIBro 오픈플랫폼(공식 API, 신청 필요) ② 국내 IP에서 실행
    (`python scripts/fetch_seibro.py` — 브라우저 모드로 챌린지를 통과)
    ③ 국내 IP·실브라우저로 수집을 대행하는 별도 작업.
- **2026-12-16 복구 기록(실 브라우저 대행 수집)**: 한국 IP 실브라우저(Chrome)로 SEIBro 화면을 직접 조회해
  1주·1개월·3개월·6개월·9개월(기준일 2026.12.15) 5개 기간을 갱신했습니다(각 50종).
  - 12개월(2025.12.16~2026.12.15)은 화면에서 조회하면 **빈 결과**가 돌아와(1년 프리셋·364일 구간 모두 동일,
    새로고침 후 재시도 포함) 기존 값(2025.12.12~2026.12.11)을 `stale` 로 보존했습니다. 1주~9개월은 정상 조회.
  - 화면 그리드 값(순위·ISIN·매수/매도/순매수결제)을 그대로 읽어 `data/seibro_data.json` 스키마로 조립했고,
    직전 동기간도 같은 방식으로 조회해 순위 변화·신규 진입을 실제 값으로 계산했습니다.
- 확인 명령: `python scripts/fetch_seibro.py --diagnose` (접근 상태만 출력, 데이터는 안 건드림),
  `python scripts/fetch_seibro.py --check` (한 기간만 수집해 보고 파일은 안 씀).
- SEIBro 화면 개편으로 내부 호출 형식(`PG_END`, `D_TYPE` 등)이 바뀌면 수집이 실패할 수 있습니다.
  그때는 스크립트 상단의 `PAGE_URL`/`ACTION`/`D_TYPE`을 화면 개발자도구에서 다시 확인하세요.
- 수집 간격은 하루 1회로 제한해 두었습니다. 짧은 간격의 반복 호출은 상대 사이트에 부담을 줍니다.
- 단위 테스트: `python -m pytest -q` (실측 차단 HTML·챌린지 HTML·정상 XML 픽스처 사용).

---

문의: SEIBro 원본 <https://seibro.or.kr/websquare/control.jsp?w2xPath=/IPORTAL/user/ovsSec/BIP_CNTS10013V.xml&menuNo=921>
