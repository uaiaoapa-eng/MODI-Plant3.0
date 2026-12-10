# SWARM 재단 지갑 모니터

구글 시트에 정리된 재단 통제 지갑을 BSC 온체인에서 추적해 텔레그램으로 알린다.

| 알림 | 조건 | 주기 |
|---|---|---|
| 🚨 대량 매도 알림 | 재단 지갑 → 외부 유출이 최근 24시간 누적 10억 원의 새 배수(10억, 20억, …)를 넘을 때. 10억 원 이상 단건은 항상 해당 | 10분마다 점검 |
| 📊 정기 리포트 | 총 보유량, 직전 리포트 대비 변화량, 매도 추정(외부 유출)·매수 추정(외부 유입) 합계 | KST 0·6·12·18시 |

## 판정 기준

- **지갑 목록**: 시트 B열 주소 = 재단 지갑, G열 주소 = 거래소·풀 지갑. 실행할 때마다 시트를 다시 읽으므로
  시트에 지갑을 추가하면 자동 반영된다.
- **매도 추정** = 재단 지갑 → 재단 지갑이 아닌 주소로의 전송. 도착지가 시트 G열에 있으면
  `거래소 입금` / `DEX 매도`, 없으면 `외부 주소 전송`(거래소 개인 입금 주소일 수 있음)으로 표시한다.
- **매수·회수 추정** = 외부 → 재단 지갑 전송.
- 재단 지갑끼리의 이동은 집계에서 제외한다.
- 원화 환산 = MEXC `SWARMUSDT` × 업비트 `KRW-USDT`.

### 한계

- 거래소 **계정 안에서** 일어나는 매매(시트 O~T열의 거래소 계정 잔액)는 온체인에 보이지 않는다.
  잡히는 것은 지갑에서 거래소·풀로 **나가는 시점**이다.
- 시트에 없는 재단 소유 지갑으로 옮기면 외부 유출로 집계된다 → 시트에 추가하면 해결.
- GitHub Actions 스케줄은 수 분~수십 분 지연될 수 있다. 놓친 구간은 다음 실행이 이어서 읽는다.

## 설정 (저장소 Settings → Secrets and variables → Actions)

| Secret | 값 |
|---|---|
| `TELEGRAM_BOT_TOKEN` | 텔레그램 @BotFather 에서 `/newbot` 으로 만든 봇 토큰 |
| `TELEGRAM_CHAT_ID` | 알림 받을 대화 ID (아래 참고) |
| `SWARM_SHEET_CSV_URL` | `https://docs.google.com/spreadsheets/d/<시트ID>/gviz/tq?tqx=out:csv&gid=<탭gid>` |

chat id 확인: 봇에게 아무 메시지나 보낸 뒤 로컬에서

```bash
TELEGRAM_BOT_TOKEN=... python3 swarm_monitor/monitor.py --chat-id
```

시트는 "링크가 있는 모든 사용자 보기 가능"이어야 한다. 이 저장소는 공개 저장소이므로 시트 주소를
코드·이슈·로그에 적지 않는다.

워크플로(`.github/workflows/swarm-monitor.yml`)는 **기본 브랜치**에 있어야 스케줄이 돈다.
Actions 탭에서 수동 실행(`force_report`)하면 즉시 리포트를 받아볼 수 있다.

## 조정 가능한 값 (워크플로 env)

`SELL_ALERT_KRW`(기본 1000000000), `ALERT_WINDOW_HOURS`(24), `REPORT_INTERVAL_HOURS`(6),
`BSC_RPC_URLS`(쉼표 구분, `eth_getLogs` 를 지원하는 노드가 하나 이상 필요).

## 로컬 점검

```bash
SWARM_SHEET_CSV_URL='...' python3 swarm_monitor/monitor.py --dry-run   # 전송·저장 없이 출력
pytest tests/test_swarm_monitor.py
```
