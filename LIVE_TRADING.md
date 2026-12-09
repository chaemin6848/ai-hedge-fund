# 실거래 운용 가이드 (`aihf live`)

> **경고.** 이 기능은 실제 계좌에 실제 주문을 냅니다. LLM 에이전트의 판단은 틀릴 수 있고,
> 백테스트 성과는 미래 수익을 보장하지 않습니다. 잃어도 괜찮은 금액으로만, 아래 단계를
> 순서대로 밟아서 쓰세요. 원 프로젝트(virattt/ai-hedge-fund)는 교육용으로 공개되었으며
> MIT 라이선스상 어떤 보증도 없습니다.

## 무엇이 바뀌었나

원래 엔진은 `backtest`(과거 재생)와 `paper`(가상 장부) 두 가지 모드만 있었습니다.
`hedge_fund/live/`가 세 번째 모드를 추가합니다. **판단·사이징·리스크 로직은 백테스트와
완전히 같은 코드(`advance`)를 그대로 쓰고**, 시계와 브로커만 바꿉니다.

| 구성 요소 | paper | live |
|---|---|---|
| 시계 | 장 마감 후, 확정 종가 | 장 마감 직전(기본 15:40 ET), 그 시점 체결가 |
| 브로커 | `PaperBroker` (가상 체결) | `LiveBroker` → Alpaca 실주문 |
| 체결가 | 종가 ± 비용 모델 | 브로커가 보고한 실제 평균 체결가 |
| 위치 | `~/.hedge-fund/paper/<이름>/` | `~/.hedge-fund/live/<이름>/` |

### 안전장치 (모든 주문이 통과해야 함)

1. **배포 시 검사** — 실계좌에 부적합한 운용지침(mandate)은 배포 자체가 거부됩니다.
   - `risk.max_drawdown_pct` 필수 (자동 손절: 고점 대비 X% 하락 시 전량 매도 후 현금 유지)
   - `risk.max_gross_exposure ≤ 0.98` (체결가가 기준가보다 약간 높아도 마진이 필요 없도록)
   - `long_only` 전략만 허용 (`--allow-short` 없이는 공매도 불가)
   - 분 단위(minute) 펀드는 불가
2. **실제 돈 이중 잠금** — `--account live`로 만든 펀드는 실행 프로세스 환경변수에
   `AIHF_REAL_MONEY=yes`가 있어야만 주문합니다.
3. **주문 전 가드** (`LiveConfig`)
   - 장이 열려 있고, 마감 `stop_before_close_minutes`(기본 5분) 전보다 이전일 것
   - 거래 가능 종목일 것, 의도치 않은 공매도 금지
   - 1건당 최대 금액(`--max-order`), 세션당 최대 거래액(`--max-session`)
   - **가격 칼라**: 브로커 최종 체결가가 엔진 기준가와 3% 이상 차이 나면 거부 (데이터 오류·급변 방어)
   - 펀드 자체 현금과 계좌 매수 가능 금액 안에서만 매수
4. **장부 대조** — 매 세션 전, 원장(ledger)↔펀드 장부, 펀드 장부↔실제 계좌를 대조합니다.
   누군가 앱에서 손으로 팔았다면 거래하지 않고 펀드를 정지합니다. 계좌에 펀드 외의
   본인 보유 종목이 있어도 괜찮습니다 (펀드는 자기 몫만 거래).
5. **중복 주문 방지** — 주문마다 결정적인 `client_order_id`를 쓰고, 보내기 **전에**
   `orders.jsonl`에 의도(intent)를 기록합니다. 프로세스가 주문 도중 죽으면 다음 실행은
   그 주문을 확인하기 전까지 아무것도 하지 않습니다.
6. **부분 체결 / 거부** — 체결된 만큼만 장부에 반영하고 펀드를 정지(halt)합니다.
   사람이 확인해야 합니다.
7. **킬 스위치 & 긴급 청산** — `halt`로 즉시 정지, `liquidate`로 전량 시장가 청산 후 펀드 은퇴.
8. **알림** — `AIHF_NOTIFY_WEBHOOK`에 Slack/Discord 웹훅을 넣으면 매 체결·정지·청산을 받습니다.

## 단계별 도입 절차 (권장)

### 0단계: 백테스트
```bash
aihf backtest hedge_fund/fund/live-example.yaml --universe AAPL,MSFT,GOOGL,JNJ,KO
```
샤프 비율, 최대 낙폭, 벤치마크(SPY) 대비 성과를 확인하세요. 백테스트는 LLM 프롬프트에서
종목명·날짜를 가립니다(학습 데이터 기억으로 인한 착시 방지). 그래도 기간이 짧으면 운입니다.

### 1단계: 로컬 페이퍼 트레이딩 (2~4주 이상)
```bash
aihf paper create starter --mandate hedge_fund/fund/live-example.yaml --universe AAPL,MSFT,GOOGL,JNJ,KO
aihf paper tick starter      # 매일 장 마감 후
```

### 2단계: Alpaca 페이퍼 계좌 (가짜 돈, 실제 주문 흐름) — 최소 2주
1. https://alpaca.markets 가입 → Paper Trading → API 키 발급
2. `~/.hedge-fund/.env`에 추가:
   ```
   ALPACA_API_KEY_ID=...
   ALPACA_API_SECRET_KEY=...
   FINANCIAL_DATASETS_API_KEY=...
   ANTHROPIC_API_KEY=...        # LLM 에이전트용 (하나면 됨)
   ```
3. 배포 및 실행:
   ```bash
   aihf live create starter --mandate hedge_fund/fund/live-example.yaml \
        --universe AAPL,MSFT,GOOGL,JNJ,KO --max-order 3000 --max-session 10000
   aihf live preview starter    # 언제든: 오늘 낼 주문을 보여줌, 아무것도 보내지 않음
   aihf live tick starter       # 뉴욕 15:40 이후 (한국시간 새벽 5:40, 서머타임 중엔 4:40)
   aihf live status starter     # 장부, 대기 중 결정, 계좌 대조, 최근 주문
   ```

### 3단계: 실계좌 (소액으로 시작)
```bash
# .env에 실계좌 키 추가: ALPACA_LIVE_API_KEY_ID / ALPACA_LIVE_API_SECRET_KEY
# 운용지침의 capital: 을 잃어도 되는 금액으로 (예: 1000~3000달러)
aihf live create real1 --mandate my-live.yaml --universe AAPL,MSFT --account live \
     --max-order 1000 --max-session 3000
AIHF_REAL_MONEY=yes aihf live tick real1
```

## 자동 실행 (cron)

장 마감 직전에 하루 한 번 돌리면 됩니다. 뉴욕 시간 기준으로 쓰세요 (서머타임 자동 처리):

```cron
CRON_TZ=America/New_York
42 15 * * 1-5  AIHF_REAL_MONEY=yes /path/to/aihf live tick real1 --yes >> ~/.hedge-fund/live/real1/tick.log 2>&1
```

또는 상주 프로세스: `aihf live run real1 --yes` (매 거래일 창이 열리면 한 번 실행, 정지 시 종료).

- 휴장일·주말은 브로커 시계가 "closed"라고 답하므로 아무것도 하지 않습니다.
- 조기 폐장일(13:00 마감)은 실행 창이 자동으로 앞당겨집니다 (12:40 부터).
- 놓친 날은 되돌릴 수 없습니다(지난 종가에는 체결 불가). `events.jsonl`에 `sessions_missed`로
  기록되고, 다음 실행에서 대기 중 결정을 최신 정보로 재평가해 집행합니다.
- LLM 에이전트를 여러 종목에 쓰면 분석에 몇 분이 걸릴 수 있습니다. 종목이 많으면
  `--execute-after 15:30`처럼 창을 넓히세요 (가드는 주문마다 마감 5분 전인지 다시 확인합니다).

## 문제가 생겼을 때

| 증상 | 의미 | 조치 |
|---|---|---|
| `HALTED: ... GuardViolation` | 가드가 주문을 막음 (아무것도 안 보냄) | 원인 확인 후 `aihf live resume <이름>` |
| `HALTED: ... PartialFill` / `OrderRejected` | 일부만 체결/거부됨. 장부≠원장 | `aihf live liquidate <이름> --reason ...` 후 새 펀드 |
| `BookMismatch: the account no longer holds...` | 계좌에서 손으로 팔았음 | 되사거나 청산 |
| `UnsettledOrders` | 주문 도중 프로세스가 죽음 | 브로커 앱에서 확인 → `liquidate`가 정리 후 청산 |
| `RealMoneyLocked` | 실계좌 펀드에 이중 잠금 미해제 | 의도한 것이면 `AIHF_REAL_MONEY=yes` |

`liquidate`는 펀드가 보유한 것만 시장가로 정리하고(계좌의 다른 보유분은 건드리지 않음),
펀드를 영구 정지합니다. 다시 하려면 새 이름으로 `create` 하세요.

## 파일 구조

```
~/.hedge-fund/live/<이름>/
  fund.yaml        운용지침 스냅샷 + 유니버스 + live: 설정(계좌, 가드)
  broker.json      펀드 자체 장부 (현금, 보유 수량) — 실제 체결로만 변경
  ledger/          세션별 기록, 해시 체인 (변조 시 재생 거부)
  orders.jsonl     모든 주문의 의도/결과 감사 로그 (브로커 주문 ID 포함)
  events.jsonl     tick, 실패, 정지, 재개, 놓친 세션, 청산, 알림 실패
  control.json     킬 스위치
```

## NH투자증권 계좌 조회 (`aihf nh`, 읽기 전용)

NH투자증권 PLUG Open API로 계좌를 **읽기만** 합니다. 이 코드는 정해진 조회 경로 3개
(계좌 목록, 국내 잔고, 해외 잔고)만 호출하도록 막혀 있어서 주문을 낼 수 없습니다.

1. https://www.nhplug.com/intro (나무) 또는 https://www.n2plug.com/intro (N2)에서 앱키 신청
2. `~/.hedge-fund/.env`에 추가 (NH 공식 SDK·MCP와 같은 이름이라 기존 설정을 그대로 씁니다):
   ```
   NHPLUG_APP_KEY=...
   NHPLUG_APP_SECRET=...
   NHPLUG_DEFAULT_ACCOUNT=...     # 선택: 계좌가 여러 개일 때
   ```
   N2 고객은 `NHPLUG_BASE_URL`과 `NHPLUG_AUTH_URL`을 `https://api.n2plug.com:8443`으로.
3. 사용:
   ```bash
   aihf nh accounts                     # 계좌 목록 (01·02 실계좌, 03 모의투자)
   aihf nh balance                      # 국내 + 미국 + 일본 잔고, 비중, 손익
   aihf nh balance --market us          # 미국만 (kr, jp도 가능)
   aihf nh review                       # AI 애널리스트가 내 미국 보유종목을 평가
   aihf nh review --mandate my.yaml     # 다른 운용지침의 애널리스트로
   ```

`review`는 내 미국 보유종목을 펀드의 유니버스로 삼아, 최근 종가 기준으로 애널리스트 의견과
펀드라면 담을 비중(리스크 한도 적용 후)을 내 실제 비중 옆에 보여줍니다. 아무것도 매매하지
않는 참고 의견이며, 국내 종목은 데이터 제공처(Financial Datasets)가 다루지 않아 제외됩니다.

- 토큰은 `~/.hedge-fund/cache/nh-token-*.json`(권한 600)에 24시간 캐시됩니다. NH는 토큰을
  새로 발급할 때마다 보안 알림을 보내므로, 캐시 덕분에 하루 한 번만 알림이 옵니다.
- 호출은 초당 4회로 제한합니다 (NH 한도 약 5회).
- 응답 필드명은 NH 공식 OpenAPI 명세에서 가져왔지만, 실제 계좌로는 아직 검증하지 못했습니다.
  값이 이상하면 `aihf nh balance`의 JSON 출력(계좌번호는 가리고)을 보여주세요.

## 알려진 한계

- **브로커**: 현재 Alpaca(미국 주식)만 지원합니다. 다른 브로커(예: 한국투자증권 해외주식 API)는
  `hedge_fund/live/venue.py`의 `ExecutionVenue` 프로토콜(메서드 9개)을 구현하면 그대로 붙습니다.
- **배당·이자·수수료**: 펀드 장부는 체결만 반영합니다. 배당금은 계좌에는 들어오지만 펀드 장부의
  현금에는 반영되지 않습니다(보수적 방향의 오차).
- **세금**: 미국 주식 매매차익은 한국 거주자의 경우 양도소득세 신고 대상입니다. `orders.jsonl`과
  브로커 거래내역을 보관하세요.
- **환율**: 원화 계좌가 아니라 달러 계좌 기준입니다.
- **데이터 출처 이중화**: 엔진 기준가는 Financial Datasets, 가격 칼라는 Alpaca 시세를 씁니다.
  둘이 3% 이상 어긋나면 주문하지 않습니다.
