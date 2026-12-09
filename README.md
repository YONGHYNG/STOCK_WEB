# AI Trading Workspace - 멀티 타임프레임 / Windows / PyCharm용

BTCUSDT 선물 매매 판단 프로그램 기본 구조입니다.

## 멀티에셋 연구 데이터 수집

프로젝트 루트에서 실행한다. 공개 API만 사용하며 기본 저장 경로는 `data/quant_market.db`다. 다른 파일을 사용하려면 명령 앞에 `--db <경로>`를 지정한다.

```powershell
python -m pip install -r requirements.txt
python -m backend.quant universe
python -m backend.quant backfill --symbols BTCUSDT ETHUSDT --days 1 --derivatives --liquidation-pages 2 --fill-pages 2
python -m backend.quant backfill --days 7
python -m backend.quant watch --interval 300
# 체결·호가는 별도 터미널에서 구독한다.
python -m backend.quant stream --symbols BTCUSDT ETHUSDT --liquidations
python -m unittest discover -s tests -v
python -m unittest discover -s frontend/tests -v
```

- `backfill`, `watch`에서 `--symbols`를 생략하면 현재 활성 USDT 무기한 계약 전체를 수집한다. 기본 시간봉은 `1m 5m 15m 1H`이며 `--timeframes`로 선택한다.
- `--days` 기본값은 1일이며 1~3650일로 설정할 수 있다. `watch`는 DB가 비어 있는 종목에서 이 범위를 사용하고, 기존 종목은 마지막 저장 봉을 기준으로 이어받는다. `--interval`은 회차 시작 간 최소 간격이며 기본 300초, 허용 범위 30~86400초다.
- `--retention-days`는 티커·체결·호가·청산에 적용되며 기본 3일, 허용 범위 1~365일이다. 캔들·OI 이력·펀딩 정산은 계속 보존한다. 같은 DB를 사용하는 수집 프로세스는 동일한 보존 기간으로 실행한다.
- `--derivatives`는 펀딩 정산·OI 이력을, `--liquidation-pages`는 청산 이력을 추가한다. 청산 페이지 수는 기본 0, 허용 범위 0~1000이며 페이지당 최대 100건을 조회한다. 청산 이력 페이지는 USDT 전체를 받은 후 선택 종목을 거른다. `stream --liquidations`는 USDT 전체 청산을 구독하고 체결·호가 구독은 지정한 최대 20종목에 적용한다.
- `backfill --fill-pages`는 지정한 1~20종목의 과거 체결을 최신순으로 조회한다. 종목당 기본 0페이지, 최대 1000페이지이며 페이지당 최대 1000건이다. 조회 기간은 요청 일수, 보존 기간, 89일 중 가장 짧은 값으로 제한된다.

[프로젝트 분석 및 수집 설계](docs/멀티에셋_수집기.md) · [연구 데이터베이스 구조](docs/db/데이터베이스.md)

연구 DB에 최근 캔들이 있으면 아래 명령으로 계산된 지표를 JSON Lines로 확인할 수 있다.

```powershell
python -m backend.quant.features BTCUSDT --timeframe 5m --days 1 --limit 10
```

### 백테스트·스캐너·모의투자

```powershell
# 동일한 포트폴리오 조건으로 세 전략 비교
python -m backend.quant.research --symbols BTCUSDT ETHUSDT --days 7 --timeframe 5m --strategies momentum ma_cross pair
# 시점별 종목 이력이 없는 과거 구간을 현재 종목 코호트로 탐색
python -m backend.quant.research --symbols BTCUSDT ETHUSDT --days 7 --walk-forward 2 --present-cohort --strategies momentum probability
# 캔들 수집과 별도로 티커를 최소 30초 간격으로 갱신
python -m backend.quant watch --tickers-only --interval 30
# 로컬 브라우저에서 http://127.0.0.1:8010 접속
python -m backend.quant.dashboard
# 같은 DB에서 별도로 모의투자를 시작할 때 사용
python -m backend.quant.dashboard --paper --settings .\paper-settings.json
```

`paper-settings.json`은 예를 들어 `{"capital": 10000, "leverage": 2, "max_positions": 5, "max_daily_loss": 0.03, "max_exposure": 0.8}`처럼 작성한다. 모의투자 첫 실행에서 설정을 DB에 저장한다. 이후 같은 계좌는 설정 파일 생략 시 저장값을 복구하며, 기존 값과 다른 파일이 지정되면 오류를 반환한다. 백테스트 `--settings`도 같은 설정 키를 사용한다. 전략 진입 기준은 예를 들어 `--strategy-options .\strategies.json`과 `{"momentum":{"threshold":0.004},"ma_cross":{"fast":10,"slow":30}}`으로 바꿀 수 있다.

`--present-cohort` 결과에는 현재까지 생존한 종목을 다시 선택하는 편향이 있다. 기본 모드는 수집 시점에 실제로 관측한 계약 상태부터 진입을 허용한다. 백테스트에는 원하는 전략 이름을 지정하며 `--help`에서 전체 이름을 확인할 수 있다. 기본 선택은 10개 규칙 전략이다. 대시보드 기본값은 `--timeframe 5m --strategy momentum --interval 60`이다. 다종목 캔들을 계속 최신화하려면 별도 수집 터미널에서 `watch`도 실행한다.

---

## 실행 방법

```bash
# 의존성 설치 (최초 1회)
pip install -r requirements.txt

# GUI 실행
python main.py
```

---

## 추가된 기능 (v2)

### 매매 모드 (헤더 콤보박스)

| 모드 | 설명 |
|------|------|
| SIGNAL_ONLY | 신호만 분석, 주문 없음 (기본값) |
| PAPER_TRADING | 실제 주문 없이 모의매매 DB 기록 |
| LIVE_TRADING | Bitget 실제 주문 실행 |

> **기본값은 SIGNAL_ONLY** — 모드 변경 시 확인 팝업이 뜹니다.

### 리스크 설정 탭

`data/risk_settings.json` 에 저장됩니다.

- 1회 주문 수량 (BTC)
- 1회 최대 손실률 / 일일 최대 손실률
- 연속 손실 정지 횟수
- 자동매매 신뢰도 기준 (%)
- 재진입 대기 시간 (초)
- 최대 레버리지
- **실거래 허용 여부** (명시적으로 체크해야 LIVE 자동매매 가능)

### 모의매매 (PAPER_TRADING)

- 실제 Bitget 주문 없이 `trades` 테이블에 `trade_type='PAPER'` 로 기록
- 2초마다 현재가로 TP/SL 자동 감시
- 투자 복기 탭에서 **구분** 컬럼으로 LIVE / PAPER 구분

### 백테스트 탭

- DB에 저장된 캔들 기반 단순 시뮬레이션
- 시작일/종료일/시간봉/초기자본/수수료/슬리피지 설정
- 결과: 총 거래 / 승률 / 누적수익 / MDD / 손익비 / 최종 자본

### 긴급정지 버튼 (헤더 우측)

- 자동매매 즉시 OFF
- 추가 주문 차단
- 포지션이 있으면 **청산 여부를 사용자에게 확인 후** 처리

### 자동매매 안전장치

진입 전 아래 조건을 모두 검사합니다:
1. 자동매매 활성화 여부
2. 모드 확인 (SIGNAL_ONLY 이면 차단)
3. 방향이 LONG/SHORT 인지
4. confidence ≥ 임계값
5. 재진입 대기 시간 경과 여부
6. 일일 손실 한도 초과 여부
7. 연속 손실 한도 초과 여부
8. 거래소 포지션 중복 진입 방지
9. LIVE 모드 시 API 키 + 실거래 허용 체크 확인
10. 긴급정지 여부

---

## 실거래 전 주의사항

> **경고: 실제 자금 손실 위험이 있습니다.**

1. 반드시 `PAPER_TRADING` 모드에서 충분히 테스트 후 실거래 전환
2. `리스크 설정 탭` → **실거래 허용 체크박스**를 명시적으로 활성화해야 LIVE 자동매매 가능
3. `data/credentials.json` 에 API 키가 저장됩니다 — 읽기 전용(Read Only) 키로 먼저 테스트
4. 실거래 자동매매 활성화 시 **반드시 확인 팝업이 뜹니다**
5. 1회 주문 수량은 리스크 설정에서 제어 (기본 0.001 BTC)
6. 시장 상황에 따라 AI 신호가 틀릴 수 있습니다. 100% 신뢰 금지

---

## 파일 구조

```
backend/
  gui.py              - 데스크톱 GUI
  ai_engine.py        - 멀티타임프레임 분석 엔진
  bitget_client.py    - Bitget 공개 API
  bitget_private_client.py - Bitget 인증 API
  backtester.py       - 백테스트 엔진
  paper_trader.py     - 모의매매
  risk_manager.py     - 리스크 안전조건 검사
  risk_settings.py    - 리스크 설정 저장/로드
  trading_modes.py    - 매매 모드 열거형
  database.py         - SQLite CRUD
  credentials.py      - API 자격증명 저장/로드
  config.py           - 설정 상수
api/
  server.py           - FastAPI 라우터/웹소켓/백그라운드 루프
  main.py             - 웹 API 서버 실행 진입점
frontend/
  src/                - React 웹 대시보드
data/
  trading.db          - SQLite DB (캔들, 신호, 거래 기록)
  credentials.json    - API 키 (로컬 저장)
  risk_settings.json  - 리스크 설정
```

--- 실제 주문은 넣지 않으며, Bitget 실시간 캔들 조회·SQLite 저장·규칙 기반 신호 점수·손절가/익절가·역사적 신고가/신저가 처리를 확인하는 용도입니다.

## 포함 기능

### 1. 멀티 타임프레임 분석

기본 시간봉은 5분봉이지만, 판단에는 아래 시간봉을 함께 사용합니다.

```text
5분 / 15분 / 30분 / 1시간 / 6시간 / 일봉 / 주봉 / 월봉
```

역할은 다음과 같습니다.

```text
5분봉   → 단기 진입 타이밍
15분봉  → 단기 추세 확인
30분봉  → 중기 방향 확인
1시간봉 → 큰 흐름 확인
6시간봉 → 주요 추세 확인
일봉    → 장기 추세 확인
주봉    → 큰 사이클 확인
월봉    → 6년 전체 흐름 확인
```

### 2. SQLite DB 구조

DB는 여러 개로 나누지 않고 하나의 SQLite 파일을 사용합니다.

```text
data/trading.db
```

테이블도 시간봉별로 따로 만들지 않고 `candles` 단일 테이블에 `timeframe` 컬럼으로 구분합니다.

```sql
CREATE TABLE candles (
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    timestamp INTEGER NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume REAL NOT NULL,
    PRIMARY KEY (symbol, timeframe, timestamp)
);
```

예시:

```text
BTCUSDT / 5m  / 2026-06-29 10:00 / ...
BTCUSDT / 15m / 2026-06-29 10:00 / ...
BTCUSDT / 1H  / 2026-06-29 10:00 / ...
BTCUSDT / 1D  / 2026-06-29 00:00 / ...
```

### 3. 6년치 데이터와 실시간 분석 구조

6년치 전체 데이터를 버튼 누를 때마다 분석하지 않습니다.

```text
6년치 데이터 → 학습 / 백테스트 / 신고가·신저가 기준값 생성
실시간 판단 → 각 시간봉의 최근 캔들만 조회
```

기본 조회 개수:

```text
1m: 660개
5m: 660개
```

### 4. 기술적 지표

현재 버전에서 계산하는 지표:

```text
RSI 14
MA 90
MA 200
ATR 14
Volume MA20
Volume Ratio
```

### 5. 전략 신호

현재는 딥러닝이 아니라 규칙 기반 분석입니다. 핵심 기준은 거래량, 추세, RSI입니다.

```text
SHORT_REBOUND       → 하락 추세 중 MA90/MA200 반등 실패
WAIT_RETEST_SHORT   → 저점 이탈 후 추격 금지, 리테스트 대기
SHORT_BREAKDOWN     → support_level 리테스트 실패
LONG_BOUNCE         → 최근 저점 지지 후 RSI 반등
WAIT_PULLBACK_LONG  → MA90/MA200 돌파 후 추격 금지, 눌림 대기
LONG_TREND_CHANGE   → 추세 전환 후 눌림 확인
```

나중에 `backend/ai_engine.py`의 `TradingAIEngine` 내부를 PyTorch, LightGBM, XGBoost 모델로 교체하면 됩니다.

### 6. 손절가 / 익절가

ATR 기반으로 계산합니다.

LONG:

```text
손절가 = 진입가 - ATR × 3.0
1차 익절가 = 진입가 + 손절폭 × 1.0
2차 익절가 = 진입가 + 손절폭 × 1.5
```

SHORT:

```text
손절가 = 진입가 + ATR × 3.0
1차 익절가 = 진입가 - 손절폭 × 1.0
2차 익절가 = 진입가 - 손절폭 × 1.5
```

### 7. 역사적 신고가 처리

현재가가 DB의 최고가 이상이면 `all_time_high_mode=True`가 됩니다.

처리 기준:

```text
기존 저항선 기반 목표가 사용 X
ATR 기준 목표가 사용
RSI 80 이상이면 추격매수 위험 반영
거래량이 20봉 평균의 2배 이상이면 변동성 위험 반영
```

GUI 표시:

```text
신고가 모드: ON
```

### 8. 역사적 신저가 처리

현재가가 DB의 최저가 이하이면 `all_time_low_mode=True`가 됩니다.

처리 기준:

```text
기존 지지선 기반 목표가/손절가 신뢰 X
지지선이 무너진 상태로 판단
ATR 기준 목표가/손절가 사용
RSI 20 이하이면 과매도 반등 가능성 표시
EMA 역배열이면 LONG 역추세 진입 위험 증가
거래량이 20봉 평균의 2배 이상이면 투매/변동성 위험 반영
MACD 하락 지속이면 추가 하락 위험 반영
```

GUI 표시:

```text
신저가 모드: ON
```

### 9. PySide6 GUI

화면 표시 항목:

```text
현재가
추천 방향
LONG 점수
SHORT 점수
신뢰도
진입가
손절가
1차 익절가
2차 익절가
손익비
신고가 모드
신저가 모드
시간봉별 방향성
AI 분석 근거 로그
```

## Windows 실행 방법

가장 간단한 실행 방법은 프로젝트 루트의 `Start-Trading-AI.bat`을 더블클릭하는 것입니다. 서버가 꺼져 있으면 자동 실행하고, 이미 실행 중이면 중복 실행하지 않은 채 대시보드만 브라우저로 엽니다.

압축을 풀고 PyCharm에서 폴더를 엽니다.

패키지 설치:

```cmd
scripts\install_windows.bat
```

실행:

```cmd
scripts\run_windows.bat
```

직접 실행:

```cmd
python -m api.main
```

6년치 CSV 다운로드:

```cmd
python -m backend.market.download_bitget_6y 5m 6
python -m backend.market.download_bitget_6y 1H 6
```

CSV 임포트:

```cmd
python -m backend.market.import_csv_to_sqlite data/bitget_BTCUSDT_5m_6y.csv 5m
```

`backend/config.py`의 `USE_DEMO_DATA`가 `False`이면 Bitget API 실패 시 데모 데이터로 조용히 대체하지 않고 GUI에 오류 상태를 표시합니다.

## Gmail 다음 포지션 알림

포지션 방향과 진입 지정가, 손절가, 1·2차 익절가가 모두 확정되면 `a01025932320@gmail.com`으로 메일을 보냅니다.
Google 계정에서 2단계 인증을 켜고 앱 비밀번호를 발급한 다음 아래 설정 도구를 한 번 실행하세요.

```powershell
python -m backend.notifications.gmail_setup
```

발신 Gmail 주소와 16자리 앱 비밀번호를 입력하면 테스트 메일을 보내고 `data/gmail_config.json`에 로컬 저장합니다.
이 파일은 Git에서 제외됩니다. 일반 Gmail 비밀번호를 입력하거나 설정 파일을 Git에 커밋하지 마세요.

## 주요 파일

```text
backend/config.py       멀티 시간봉, DB 경로, 리스크 설정
backend/database.py     SQLite 테이블 생성/조회/저장
backend/indicator.py    RSI, EMA, MACD, ATR 계산
backend/ai_engine.py    LONG/SHORT 점수, 손절/익절, 신고가/신저가 처리
backend/gui.py          PySide6 블랙 대시보드 화면
backend/bitget_client.py Bitget API/데모 모드 분리 구조
docs/CODEX_PROMPT.md Codex에게 시킬 작업 프롬프트
```

## 주의사항

이 프로젝트는 투자 조언이나 실제 수익을 보장하지 않습니다. 실제 주문 기능은 포함되어 있지 않습니다. 자동매매를 붙이기 전에는 반드시 백테스트와 모의투자를 먼저 진행해야 합니다.
