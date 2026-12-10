"""SWARM 재단 지갑 모니터 — 대량 매도 알림 + 6시간 주기 보유량 리포트(텔레그램).

표준 라이브러리만 사용한다(추가 설치 불필요). GitHub Actions 에서 10분마다 실행되는 것을
전제로 하며, 실행 사이의 상태는 STATE_PATH 의 JSON 파일 하나로 이어진다.

동작 요약
  1. 구글 시트(CSV)에서 재단 지갑(B열)과 거래소·풀 지갑(G열) 목록을 읽는다.
  2. 직전 실행 이후의 토큰 Transfer 로그를 읽어 재단 지갑의 외부 유출/유입을 집계한다.
     - 재단 지갑 → 재단 지갑 이동은 내부 이동으로 보고 제외한다.
     - 재단 지갑 → 외부 = 매도 추정(거래소 핫월렛 / DEX 풀 / 그 외 외부 주소로 구분).
     - 외부 → 재단 지갑 = 매수·회수 추정.
  3. 최근 24시간 누적 외부 유출이 10억 원의 새 배수를 넘으면 즉시 알림.
  4. 6시간 슬롯(KST 0/6/12/18시)이 바뀌면 전체 보유량·변화량·매수/매도 추정 리포트 전송.

⚠ 이 저장소는 공개 저장소다. 시트 주소·지갑 라벨·메시지 본문을 로그로 찍지 않는다.
"""

from __future__ import annotations

import argparse
import csv
import html
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

TOKEN = os.environ.get("SWARM_TOKEN", "0x57aab42804434c4cb118ee7fe5865859483051f8").lower()
DECIMALS = 18
TOTAL_SUPPLY = 1_000_000_000
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
DEFAULT_RPCS = (
    "https://bsc-rpc.publicnode.com,"
    "https://bsc.drpc.org,"
    "https://bsc-dataseed.bnbchain.org"
)
KST = timezone(timedelta(hours=9))
ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

BLOCK_SECONDS = 0.45          # BSC 평균 블록 시간(2026-12 실측). 조회 범위 추정에만 쓴다.
CONFIRMATIONS = 20            # 재편성 회피용 여유 블록
LOG_CHUNK = 5_000             # eth_getLogs 1회 범위(공개 노드 한도 10,000)
BOOTSTRAP_BLOCKS = 2_000      # 상태가 없을 때 과거 약 15분만 본다
MAX_CATCHUP_BLOCKS = 400_000  # 오래 멈췄다 재개되면 최근 약 2일치만 따라잡는다
EVENT_KEEP_SECONDS = 3 * 86_400


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


SELL_ALERT_KRW = env_float("SELL_ALERT_KRW", 1_000_000_000)
ALERT_WINDOW_HOURS = env_float("ALERT_WINDOW_HOURS", 24)
REPORT_INTERVAL_HOURS = int(env_float("REPORT_INTERVAL_HOURS", 6))


# ───────────────────────── HTTP / RPC ─────────────────────────

def http_json(url: str, payload=None, timeout: int = 30):
    data = None
    headers = {"User-Agent": "wallet-monitor/1.0", "Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


class Rpc:
    """여러 공개 RPC 를 순서대로 시도한다. 한 번 성공한 노드를 메서드별로 기억한다."""

    def __init__(self, urls: list[str], post=http_json):
        self.urls = urls
        self.post = post
        self.preferred: dict[str, str] = {}

    def _order(self, method: str) -> list[str]:
        first = self.preferred.get(method)
        return ([first] if first else []) + [u for u in self.urls if u != first]

    def call(self, method: str, params: list):
        last_err: Exception | None = None
        for url in self._order(method):
            for attempt in range(2):
                try:
                    out = self.post(url, {"jsonrpc": "2.0", "id": 1, "method": method,
                                          "params": params})
                    if "error" in out:
                        raise RuntimeError(f"rpc error: {out['error']}")
                    self.preferred[method] = url
                    return out["result"]
                except Exception as e:  # noqa: BLE001 - 다음 노드로 넘어간다
                    last_err = e
                    time.sleep(0.5 * (attempt + 1))
        raise RuntimeError(f"모든 RPC 에서 {method} 실패: {last_err}")

    def batch(self, calls: list[tuple[str, list]]) -> list:
        """JSON-RPC 배치. 노드가 배치를 거부하면 단건 호출로 내려간다."""
        payload = [{"jsonrpc": "2.0", "id": i, "method": m, "params": p}
                   for i, (m, p) in enumerate(calls)]
        for url in self._order("batch"):
            try:
                out = self.post(url, payload)
                if not isinstance(out, list) or len(out) != len(calls):
                    raise RuntimeError("batch 응답 형식 오류")
                by_id = {o["id"]: o for o in out}
                if any("error" in o for o in out):
                    raise RuntimeError("batch 내 오류")
                self.preferred["batch"] = url
                return [by_id[i]["result"] for i in range(len(calls))]
            except Exception:  # noqa: BLE001
                continue
        return [self.call(m, p) for m, p in calls]


def get_balances(rpc: Rpc, addrs: list[str], block: int) -> dict[str, int]:
    """같은 블록 기준 balanceOf. 반환값은 wei(int)."""
    out: dict[str, int] = {}
    tag = hex(block)
    for i in range(0, len(addrs), 50):
        part = addrs[i:i + 50]
        calls = [("eth_call", [{"to": TOKEN, "data": "0x70a08231" + a[2:].rjust(64, "0")}, tag])
                 for a in part]
        for a, res in zip(part, rpc.batch(calls)):
            out[a] = int(res, 16) if res and res != "0x" else 0
    return out


def get_transfers(rpc: Rpc, start: int, end: int) -> list[dict]:
    """[start, end] 블록의 토큰 Transfer 로그."""
    logs: list[dict] = []
    b = start
    while b <= end:
        e = min(b + LOG_CHUNK - 1, end)
        res = rpc.call("eth_getLogs", [{"address": TOKEN, "fromBlock": hex(b), "toBlock": hex(e),
                                        "topics": [TRANSFER_TOPIC]}])
        for lg in res:
            if len(lg.get("topics", [])) < 3:
                continue
            logs.append({
                "block": int(lg["blockNumber"], 16),
                "tx": lg["transactionHash"],
                "idx": int(lg["logIndex"], 16),
                "from": "0x" + lg["topics"][1][-40:].lower(),
                "to": "0x" + lg["topics"][2][-40:].lower(),
                "value": int(lg["data"], 16) if lg["data"] not in ("0x", "") else 0,
            })
        b = e + 1
    return logs


# ───────────────────────── 시트 / 시세 ─────────────────────────

def parse_wallets(csv_text: str) -> dict:
    """시트 CSV → {'foundation': {addr: label}, 'exchange': {addr: label}}.

    B열(1) 주소 + D열(3) 비고 = 재단 통제 지갑, G열(6) 주소 + I열(8) 비고 = 거래소·풀 지갑.
    """
    foundation: dict[str, str] = {}
    exchange: dict[str, str] = {}
    for row in csv.reader(io.StringIO(csv_text)):
        row = [c.strip() for c in row] + [""] * 9
        if ADDR_RE.match(row[1]):
            foundation.setdefault(row[1].lower(), row[3] or "(비고 없음)")
        if ADDR_RE.match(row[6]):
            exchange.setdefault(row[6].lower(), row[8] or "거래소")
    for a in foundation:
        exchange.pop(a, None)
    return {"foundation": foundation, "exchange": exchange}


def load_wallets(state: dict) -> dict:
    url = os.environ.get("SWARM_SHEET_CSV_URL", "").strip()
    try:
        if not url:
            raise RuntimeError("SWARM_SHEET_CSV_URL 미설정")
        req = urllib.request.Request(url, headers={"User-Agent": "wallet-monitor/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            wallets = parse_wallets(resp.read().decode("utf-8", "replace"))
        if len(wallets["foundation"]) < 5:
            raise RuntimeError("시트에서 지갑을 거의 찾지 못함(공유 설정/탭 확인)")
        state["wallets"] = wallets
        return wallets
    except Exception as e:  # noqa: BLE001
        if state.get("wallets"):
            print(f"[warn] 시트 읽기 실패 → 직전 지갑 목록 사용 ({type(e).__name__})")
            return state["wallets"]
        raise RuntimeError(f"지갑 목록을 읽지 못했습니다: {e}") from e


def get_price(state: dict, get=http_json) -> dict:
    """SWARM/USDT(MEXC) × USDT/KRW(업비트). 실패하면 직전 시세를 쓴다."""
    try:
        usdt = float(get("https://api.mexc.com/api/v3/ticker/price?symbol=SWARMUSDT")["price"])
        krw_per_usdt = float(get("https://api.upbit.com/v1/ticker?markets=KRW-USDT")[0]
                             ["trade_price"])
        if usdt <= 0 or krw_per_usdt <= 0:
            raise ValueError("시세가 0 이하")
        price = {"usdt": usdt, "krw_per_usdt": krw_per_usdt, "krw": usdt * krw_per_usdt,
                 "ts": int(time.time()), "stale": False}
        state["price"] = price
        return price
    except Exception as e:  # noqa: BLE001
        if state.get("price"):
            print(f"[warn] 시세 조회 실패 → 직전 시세 사용 ({type(e).__name__})")
            return {**state["price"], "stale": True}
        raise RuntimeError(f"시세를 조회하지 못했습니다: {e}") from e


# ───────────────────────── 분류 / 집계 ─────────────────────────

def is_pool(label: str) -> bool:
    low = label.lower()
    return any(k in low for k in ("swap", "pool", "dex", "liquidity"))


def classify(logs: list[dict], wallets: dict) -> list[dict]:
    """Transfer 로그 → 재단 지갑 기준 외부 유출(out)/유입(in) 이벤트. 내부 이동은 버린다."""
    f, x = wallets["foundation"], wallets["exchange"]
    events = []
    for lg in logs:
        src_f, dst_f = lg["from"] in f, lg["to"] in f
        if src_f == dst_f or lg["value"] == 0:
            continue  # 내부 이동이거나 재단과 무관
        own, other = (lg["from"], lg["to"]) if src_f else (lg["to"], lg["from"])
        if other in x:
            kind = "dex" if is_pool(x[other]) else "cex"
            other_label = x[other]
        else:
            kind, other_label = "unknown", ""
        events.append({
            "dir": "out" if src_f else "in", "kind": kind,
            "wallet": own, "wallet_label": f[own],
            "other": other, "other_label": other_label,
            "amount": lg["value"] / 10 ** DECIMALS,
            "tx": lg["tx"], "idx": lg["idx"], "block": lg["block"],
        })
    return events


def alert_due(events: list[dict], new_ids: set, now: int, price_krw: float,
              threshold_krw: float = SELL_ALERT_KRW,
              window_h: float = ALERT_WINDOW_HOURS) -> dict | None:
    """최근 window 누적 외부 유출이 threshold 의 새 배수를 넘었으면 알림 정보를 돌려준다.

    이번 실행에서 새로 잡힌 유출을 뺀 누적과 비교하므로 별도 상태 없이 중복 알림을 막는다.
    10억 이상 단건은 항상 배수를 하나 이상 올리므로 이 규칙 하나로 함께 잡힌다.
    """
    cutoff = now - window_h * 3600
    outs = [e for e in events if e["dir"] == "out" and e["ts"] >= cutoff]
    new = [e for e in outs if (e["tx"], e["idx"]) in new_ids]
    if not new:
        return None
    total = sum(e["amount"] for e in outs) * price_krw
    before = total - sum(e["amount"] for e in new) * price_krw
    if int(total // threshold_krw) <= int(before // threshold_krw):
        return None
    return {"new": new, "window_total_amount": sum(e["amount"] for e in outs),
            "window_total_krw": total, "window_count": len(outs)}


def report_slot(now: int, interval_h: int = REPORT_INTERVAL_HOURS) -> int:
    """KST 자정 기준 interval 시간 단위 슬롯 번호."""
    return int((now + 9 * 3600) // (interval_h * 3600))


def flow_summary(events: list[dict], since_block: int) -> dict:
    """since_block 이후(초과) 블록의 유출/유입 합계. 잔액 스냅샷과 같은 블록 기준이다."""
    s = {d: {"amount": 0.0, "count": 0, "cex": 0.0, "dex": 0.0, "unknown": 0.0}
         for d in ("out", "in")}
    for e in events:
        if e["block"] <= since_block:
            continue
        b = s[e["dir"]]
        b["amount"] += e["amount"]
        b["count"] += 1
        b[e["kind"]] += e["amount"]
    return s


# ───────────────────────── 메시지 ─────────────────────────

def fmt_amt(v: float) -> str:
    return f"{v:,.0f}"


def fmt_krw(v: float) -> str:
    sign = "-" if v < 0 else ""
    v = abs(v)
    if v >= 1e8:
        return f"{sign}{v / 1e8:,.2f}억 원"
    if v >= 1e4:
        return f"{sign}{v / 1e4:,.0f}만 원"
    return f"{sign}{v:,.0f}원"


def fmt_signed(v: float) -> str:
    return f"{v:+,.0f}"


def short(addr: str) -> str:
    return f"{addr[:6]}…{addr[-4:]}"


def kst(ts: int) -> str:
    return datetime.fromtimestamp(ts, KST).strftime("%m/%d %H:%M")


KIND_OUT = {"cex": "거래소 입금", "dex": "DEX 매도", "unknown": "외부 주소 전송"}
KIND_IN = {"cex": "거래소 출금", "dex": "DEX 매수", "unknown": "외부 주소 유입"}


def event_line(e: dict, price_krw: float) -> str:
    kinds = KIND_OUT if e["dir"] == "out" else KIND_IN
    other = html.escape(e["other_label"]) if e["other_label"] else short(e["other"])
    arrow = "→" if e["dir"] == "out" else "←"
    return (f"• <b>{fmt_amt(e['amount'])} SWARM</b> (≈{fmt_krw(e['amount'] * price_krw)})\n"
            f"  {html.escape(e['wallet_label'])} <code>{short(e['wallet'])}</code> {arrow} {other}"
            f" · {kinds[e['kind']]} · {kst(e['ts'])}"
            f" · <a href=\"https://bscscan.com/tx/{e['tx']}\">tx</a>")


def build_alert(info: dict, price: dict) -> str:
    new = sorted(info["new"], key=lambda e: -e["amount"])
    new_amt = sum(e["amount"] for e in new)
    lines = [
        "🚨 <b>SWARM 대량 매도(외부 유출) 감지</b>",
        f"신규 유출: <b>{fmt_amt(new_amt)} SWARM</b> (≈{fmt_krw(new_amt * price['krw'])},"
        f" {len(new)}건)",
        f"최근 {ALERT_WINDOW_HOURS:g}시간 누적: <b>{fmt_amt(info['window_total_amount'])} SWARM</b>"
        f" (≈{fmt_krw(info['window_total_krw'])}, {info['window_count']}건)",
        f"기준: 누적 {fmt_krw(SELL_ALERT_KRW)} 단위 · 시세 {price['krw']:,.2f}원"
        + (" (직전 시세)" if price.get("stale") else ""),
        "",
    ]
    lines += [event_line(e, price["krw"]) for e in new[:10]]
    if len(new) > 10:
        lines.append(f"… 외 {len(new) - 10}건")
    lines += ["", "※ 재단 지갑 간 이동은 제외. 외부 주소 전송은 거래소 입금 주소일 수 있어"
              " 매도 추정으로 집계합니다."]
    return "\n".join(lines)


def group_exchange(wallets: dict, balances: dict[str, int]) -> dict[str, float]:
    groups: dict[str, float] = {}
    for a, label in wallets["exchange"].items():
        low = label.lower()
        name = next((n for n in ("Bitget", "KuCoin", "MEXC", "PancakeSwap")
                     if n.lower() in low), label)
        groups[name] = groups.get(name, 0.0) + balances.get(a, 0) / 10 ** DECIMALS
    return groups


def build_report(now: int, price: dict, wallets: dict, balances: dict[str, int],
                 prev: dict | None, events: list[dict]) -> str:
    f = wallets["foundation"]
    total = sum(balances.get(a, 0) for a in f) / 10 ** DECIMALS
    p = price["krw"]
    lines = [
        f"📊 <b>SWARM 재단 지갑 리포트</b> ({kst(now)} KST)",
        f"시세: {p:,.2f}원 (${price['usdt']:.5f} · USDT {price['krw_per_usdt']:,.0f}원)"
        + (" ⚠직전 시세" if price.get("stale") else ""),
        "",
        f"<b>총 보유량</b>: {fmt_amt(total)} SWARM (≈{fmt_krw(total * p)})",
        f"지갑 {len(f)}개 · 총발행량의 {total / TOTAL_SUPPLY * 100:.2f}%",
    ]
    if not prev:
        lines += ["", "최초 실행입니다. 다음 리포트부터 변화량과 매수/매도 추정이 표시됩니다."]
    else:
        hours = (now - prev["ts"]) / 3600
        delta = total - prev["total"]
        lines.append(f"<b>변화량</b>({hours:.1f}시간): {fmt_signed(delta)} SWARM"
                     f" (≈{fmt_krw(delta * p)})")
        flows = flow_summary(events, prev.get("block", 0))
        o, i = flows["out"], flows["in"]
        lines += [
            "",
            f"<b>매도 추정(외부 유출)</b>: {fmt_amt(o['amount'])} SWARM"
            f" (≈{fmt_krw(o['amount'] * p)}, {o['count']}건)",
        ]
        if o["count"]:
            lines.append(f"  거래소 {fmt_amt(o['cex'])} · DEX {fmt_amt(o['dex'])}"
                         f" · 기타 외부 {fmt_amt(o['unknown'])}")
        lines.append(f"<b>매수·회수 추정(외부 유입)</b>: {fmt_amt(i['amount'])} SWARM"
                     f" (≈{fmt_krw(i['amount'] * p)}, {i['count']}건)")
        if i["count"]:
            lines.append(f"  거래소 {fmt_amt(i['cex'])} · DEX {fmt_amt(i['dex'])}"
                         f" · 기타 외부 {fmt_amt(i['unknown'])}")
        net = i["amount"] - o["amount"]
        lines.append(f"<b>순유입</b>: {fmt_signed(net)} SWARM (≈{fmt_krw(net * p)})")

        prev_bal = prev.get("balances", {})
        movers = []
        for a in f:
            d = (balances.get(a, 0) - int(prev_bal.get(a, balances.get(a, 0)))) / 10 ** DECIMALS
            if abs(d) >= 1:
                movers.append((d, a))
        if movers:
            movers.sort(key=lambda m: -abs(m[0]))
            lines += ["", "<b>변동 큰 지갑</b>(내부 이동 포함)"]
            lines += [f"• {html.escape(f[a])} <code>{short(a)}</code>: {fmt_signed(d)}"
                      for d, a in movers[:6]]
            if len(movers) > 6:
                lines.append(f"… 외 {len(movers) - 6}개")
        added = len(set(f) - set(prev_bal))
        if added and prev_bal:
            lines.append(f"※ 시트에 지갑 {added}개가 새로 추가되어 변화량에 반영됐습니다.")

    groups = group_exchange(wallets, balances)
    if groups:
        prev_groups = (prev or {}).get("exchange", {})
        lines += ["", "<b>거래소·풀 지갑(참고)</b>"]
        for name, bal in sorted(groups.items(), key=lambda g: -g[1]):
            d = f" ({fmt_signed(bal - prev_groups[name])})" if name in prev_groups else ""
            lines.append(f"• {html.escape(name)}: {fmt_amt(bal)}{d}")
    return "\n".join(lines)


def send_telegram(text: str) -> None:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        raise RuntimeError("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 가 설정되지 않았습니다.")
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3900:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    for chunk in chunks:
        try:
            out = http_json(f"https://api.telegram.org/bot{token}/sendMessage",
                            {"chat_id": chat, "text": chunk, "parse_mode": "HTML",
                             "disable_web_page_preview": True})
        except urllib.error.HTTPError as e:
            # 예외 메시지에 URL(토큰 포함)이 섞이지 않도록 상태 코드만 남긴다.
            raise RuntimeError(f"텔레그램 전송 실패: HTTP {e.code}") from None
        except urllib.error.URLError:
            raise RuntimeError("텔레그램 전송 실패: 네트워크 오류") from None
        if not out.get("ok"):
            raise RuntimeError("텔레그램 전송 실패: 응답 ok=false")


def print_chat_ids() -> None:
    """봇에게 메시지를 보낸 뒤 실행하면 chat id 후보를 보여준다(로컬에서만 사용)."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN 을 먼저 설정하세요.")
    try:
        out = http_json(f"https://api.telegram.org/bot{token}/getUpdates")
    except urllib.error.URLError:
        raise SystemExit("getUpdates 실패(토큰 확인)") from None
    seen = {}
    for u in out.get("result", []):
        chat = (u.get("message") or u.get("channel_post") or {}).get("chat")
        if chat:
            seen[chat["id"]] = chat.get("title") or chat.get("username") or chat.get("type")
    if not seen:
        print("대화가 없습니다. 텔레그램에서 봇에게 아무 메시지나 보낸 뒤 다시 실행하세요.")
    for cid, name in seen.items():
        print(f"chat_id={cid}  ({name})")


# ───────────────────────── 실행 ─────────────────────────

def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(path: str, state: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False)
    os.replace(tmp, path)


def run(args, rpc: Rpc | None = None, send=send_telegram, now: int | None = None) -> dict:
    now = now or int(time.time())
    state = load_state(args.state)
    rpc = rpc or Rpc([u.strip() for u in os.environ.get("BSC_RPC_URLS", DEFAULT_RPCS).split(",")
                      if u.strip()])
    wallets = load_wallets(state)
    price = get_price(state)

    head = int(rpc.call("eth_blockNumber", []), 16) - CONFIRMATIONS
    last = state.get("last_block")
    if last is None:
        last = head - BOOTSTRAP_BLOCKS
    skipped = 0
    if head - last > MAX_CATCHUP_BLOCKS:
        skipped = head - last - MAX_CATCHUP_BLOCKS
        last = head - MAX_CATCHUP_BLOCKS

    new_events = classify(get_transfers(rpc, last + 1, head), wallets) if head > last else []
    if new_events:
        blocks = sorted({e["block"] for e in new_events})
        stamps = rpc.batch([("eth_getBlockByNumber", [hex(b), False]) for b in blocks])
        ts_by_block = {b: int(s["timestamp"], 16) for b, s in zip(blocks, stamps)}
        for e in new_events:
            e["ts"] = ts_by_block[e["block"]]

    known = {(e["tx"], e["idx"]) for e in state.get("events", [])}
    new_events = [e for e in new_events if (e["tx"], e["idx"]) not in known]
    events = [e for e in state.get("events", []) if e["ts"] >= now - EVENT_KEEP_SECONDS]
    events += new_events
    state["events"] = events
    state["last_block"] = head

    messages: list[str] = []
    info = alert_due(events, {(e["tx"], e["idx"]) for e in new_events}, now, price["krw"])
    if info:
        messages.append(build_alert(info, price))
    if skipped:
        messages.append(f"⚠️ SWARM 모니터가 오래 멈춰 있어 약 {skipped * BLOCK_SECONDS / 3600:.0f}"
                        "시간 구간의 전송 내역은 확인하지 못했습니다.")

    slot = report_slot(now)
    report_sent = False
    if args.force_report or state.get("last_report_slot") != slot:
        addrs = list(wallets["foundation"]) + list(wallets["exchange"])
        balances = get_balances(rpc, addrs, head)
        prev = state.get("last_report")
        messages.append(build_report(now, price, wallets, balances, prev, events))
        state["last_report"] = {
            "ts": now,
            "block": head,
            "total": sum(balances[a] for a in wallets["foundation"]) / 10 ** DECIMALS,
            "balances": {a: str(balances[a]) for a in wallets["foundation"]},
            "exchange": group_exchange(wallets, balances),
        }
        state["last_report_slot"] = slot
        report_sent = True

    for m in messages:
        if args.dry_run:
            print("─" * 60)
            print(m)
        else:
            send(m)
    if not args.dry_run:
        save_state(args.state, state)
    # 공개 저장소의 Actions 로그는 누구나 볼 수 있다 → 건수만 남긴다.
    print(f"[ok] blocks {last + 1}..{head} · 신규 이벤트 {len(new_events)}건 · "
          f"알림 {'발송' if info else '없음'} · 리포트 {'발송' if report_sent else '대기'}")
    return {"alert": bool(info), "report": report_sent, "new_events": len(new_events),
            "messages": messages}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="SWARM 재단 지갑 모니터")
    ap.add_argument("--state", default=os.environ.get("STATE_PATH", ".swarm_state/state.json"))
    ap.add_argument("--dry-run", action="store_true", help="전송·저장 없이 메시지를 출력")
    ap.add_argument("--force-report", action="store_true", help="슬롯과 무관하게 리포트 생성")
    ap.add_argument("--chat-id", action="store_true", help="텔레그램 chat id 확인")
    args = ap.parse_args(argv)
    if args.chat_id:
        print_chat_ids()
        return 0
    try:
        run(args)
    except Exception as e:  # noqa: BLE001
        print(f"[error] {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
