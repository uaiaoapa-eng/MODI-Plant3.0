"""swarm_monitor 단위 테스트 — 네트워크 없이 가짜 RPC 로 분류·알림·리포트 흐름을 검증한다."""

import argparse

from swarm_monitor import monitor as m

F1 = "0x" + "a1" * 20
F2 = "0x" + "a2" * 20
CEX = "0x" + "c1" * 20
POOL = "0x" + "d1" * 20
EXT = "0x" + "e1" * 20
WALLETS = {"foundation": {F1: "Team <locked>", F2: "Treasury"},
           "exchange": {CEX: "Bitget", POOL: "pancakeswap"}}
PRICE = {"usdt": 0.1, "krw_per_usdt": 1000.0, "krw": 100.0, "ts": 0, "stale": False}
NOW = 1_800_000_000
WEI = 10 ** 18


def log(src, dst, amount, block=1000, idx=0):
    return {"block": block, "tx": f"0x{block:064x}", "idx": idx, "from": src, "to": dst,
            "value": int(amount * WEI)}


def test_parse_wallets_reads_both_columns():
    csv_text = (
        '"note","Token","SWARM"\n'
        f'"1","{F1.upper().replace("0X", "0x")}","150,000,000.00","Team","","1","{CEX}","1.0","Bitget"\n'
        f'"2","{F2}","1.00","","","2","","",""\n'
        '"3","airdrop","20,000.00","real airdrop"\n'
    )
    w = m.parse_wallets(csv_text)
    assert w["foundation"] == {F1: "Team", F2: "(비고 없음)"}
    assert w["exchange"] == {CEX: "Bitget"}


def test_classify_ignores_internal_and_labels_destination():
    logs = [log(F1, F2, 5_000_000),          # 내부 이동
            log(F1, CEX, 100, idx=1),        # 거래소 입금
            log(F2, POOL, 200, idx=2),       # DEX 매도
            log(F1, EXT, 300, idx=3),        # 외부 주소
            log(POOL, F2, 50, idx=4),        # DEX 매수
            log(EXT, CEX, 999, idx=5)]       # 재단과 무관
    ev = m.classify(logs, WALLETS)
    assert [(e["dir"], e["kind"], e["amount"]) for e in ev] == [
        ("out", "cex", 100), ("out", "dex", 200), ("out", "unknown", 300), ("in", "dex", 50)]


def _ev(amount, ts, idx, direction="out"):
    return {"dir": direction, "kind": "cex", "amount": amount, "ts": ts, "tx": "0x1", "idx": idx,
            "wallet": F1, "wallet_label": "Team", "other": CEX, "other_label": "Bitget",
            "block": 1}


def test_alert_fires_on_single_large_sell():
    ev = [_ev(11_000_000, NOW, 1)]  # 11억 원
    info = m.alert_due(ev, {("0x1", 1)}, NOW, 100.0, 1e9, 24)
    assert info and round(info["window_total_krw"]) == 1_100_000_000


def test_alert_fires_when_cumulative_crosses_and_not_twice():
    old = [_ev(6_000_000, NOW - 3600, 1)]            # 6억(이미 집계됨)
    new = _ev(5_000_000, NOW, 2)                     # +5억 → 누적 11억
    assert m.alert_due(old + [new], {("0x1", 2)}, NOW, 100.0, 1e9, 24)
    # 다음 실행: 새 유출이 없으면 다시 울리지 않는다.
    assert m.alert_due(old + [new], set(), NOW + 600, 100.0, 1e9, 24) is None
    # 배수를 넘지 않는 소액 추가도 울리지 않는다.
    small = _ev(1_000_000, NOW + 600, 3)
    assert m.alert_due(old + [new, small], {("0x1", 3)}, NOW + 600, 100.0, 1e9, 24) is None


def test_alert_ignores_inflows_and_expired_outflows():
    ev = [_ev(20_000_000, NOW, 1, "in"), _ev(9_000_000, NOW - 25 * 3600, 2),
          _ev(2_000_000, NOW, 3)]
    assert m.alert_due(ev, {("0x1", 1), ("0x1", 3)}, NOW, 100.0, 1e9, 24) is None


def test_report_slot_changes_every_six_hours_kst():
    base = 1_796_828_400  # 2026-12-10 00:00 KST
    assert m.report_slot(base) == m.report_slot(base + 6 * 3600 - 1)
    assert m.report_slot(base + 6 * 3600) == m.report_slot(base) + 1


class FakeRpc:
    def __init__(self, head, logs, balances):
        self.head, self.logs, self.balances = head, logs, balances

    def call(self, method, params):
        if method == "eth_blockNumber":
            return hex(self.head + m.CONFIRMATIONS)
        if method == "eth_getLogs":
            lo, hi = int(params[0]["fromBlock"], 16), int(params[0]["toBlock"], 16)
            return [{"blockNumber": hex(lg["block"]), "transactionHash": lg["tx"],
                     "logIndex": hex(lg["idx"]), "data": hex(lg["value"]),
                     "topics": [m.TRANSFER_TOPIC, "0x" + lg["from"][2:].rjust(64, "0"),
                                "0x" + lg["to"][2:].rjust(64, "0")]}
                    for lg in self.logs if lo <= lg["block"] <= hi]
        raise AssertionError(method)

    def batch(self, calls):
        out = []
        for method, params in calls:
            if method == "eth_call":
                out.append(hex(self.balances.get("0x" + params[0]["data"][-40:], 0)))
            else:
                out.append({"timestamp": hex(NOW - 60)})
        return out


def test_run_sends_alert_and_report_then_stays_quiet(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "load_wallets", lambda state: WALLETS)
    monkeypatch.setattr(m, "get_price", lambda state: PRICE)
    state = str(tmp_path / "state.json")
    args = argparse.Namespace(state=state, dry_run=False, force_report=False)
    sent = []

    # 1회차: 상태 없음 → 최초 리포트만.
    rpc = FakeRpc(10_000, [], {F1: 100_000_000 * WEI, F2: 50_000_000 * WEI, CEX: 7 * WEI})
    r = m.run(args, rpc=rpc, send=sent.append, now=NOW)
    assert (r["alert"], r["report"]) == (False, True)
    assert "150,000,000 SWARM" in sent[-1] and "&lt;locked&gt;" not in sent[-1]

    # 2회차(10분 뒤, 같은 슬롯): 12,000,000 SWARM(12억 원) 거래소 입금 → 알림만.
    rpc = FakeRpc(11_000, [log(F1, CEX, 12_000_000, block=10_500)],
                  {F1: 88_000_000 * WEI, F2: 50_000_000 * WEI})
    r = m.run(args, rpc=rpc, send=sent.append, now=NOW + 600)
    assert (r["alert"], r["report"], len(sent)) == (True, False, 2)
    assert "12,000,000 SWARM" in sent[-1] and "12.00억 원" in sent[-1]
    assert "Team &lt;locked&gt;" in sent[-1] and "거래소 입금" in sent[-1]

    # 3회차: 새 전송 없음 → 아무것도 보내지 않는다.
    rpc.head = 12_000
    r = m.run(args, rpc=rpc, send=sent.append, now=NOW + 1200)
    assert (r["alert"], r["report"], len(sent)) == (False, False, 2)

    # 다음 6시간 슬롯: 리포트에 변화량과 매도 추정이 들어간다.
    rpc.head = 13_000
    r = m.run(args, rpc=rpc, send=sent.append, now=NOW + 6 * 3600)
    assert r["report"] and "-12,000,000 SWARM" in sent[-1]
    assert "매도 추정(외부 유출)</b>: 12,000,000 SWARM" in sent[-1]


def test_send_failure_keeps_state_for_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "load_wallets", lambda state: WALLETS)
    monkeypatch.setattr(m, "get_price", lambda state: PRICE)
    args = argparse.Namespace(state=str(tmp_path / "s.json"), dry_run=False, force_report=False)

    def boom(_):
        raise RuntimeError("telegram down")

    rpc = FakeRpc(10_000, [], {F1: WEI})
    try:
        m.run(args, rpc=rpc, send=boom, now=NOW)
    except RuntimeError:
        pass
    assert m.load_state(args.state) == {}  # 전송 실패 시 상태를 전진시키지 않는다
