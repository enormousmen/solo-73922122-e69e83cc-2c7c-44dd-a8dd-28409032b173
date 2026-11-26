"""接收端停写 / 额度 / 共享 4 缓冲位场景测试。"""

import pytest

from app.app import app
from app.stall_simulator import (
    ACTIVE_FAIR_CAP,
    BUFFER_CAP,
    run_stall_simulation,
)


DEFAULT = dict(
    delay_l1_ms=300,
    delay_l2_ms=50,
    stall_stream=1,
    stall_start_ms=900,
    stall_end_ms=3200,
    packets_per_stream=12,
)


def write_seqs(result, sid):
    return [w["seq"] for w in result["writes"][str(sid)]]


def test_default_stall_scenario_completes_in_order_once():
    result = run_stall_simulation(**DEFAULT)
    assert result["ok"] is True
    for sid in (1, 2):
        n = DEFAULT["packets_per_stream"]
        assert write_seqs(result, sid) == list(range(1, n + 1))
        assert len(write_seqs(result, sid)) == len(set(write_seqs(result, sid))) == n
    assert all(c["ok"] for c in result["checks"])


def test_credits_arrive_before_sends_and_each_credit_used_once():
    result = run_stall_simulation(**DEFAULT)

    credits = {}
    sends = {}
    for e in result["events"]:
        if e["type"] == "credit_arrive":
            credits[(e["stream"], e["seq"])] = e["ts"]
        if e["type"] == "send":
            sends[(e["stream"], e["seq"])] = e["ts"]

    assert set(credits) == set(sends)
    for key, send_ts in sends.items():
        assert send_ts >= credits[key]

    # 额度通知和报文都使用各自原链路的延时 tick 数。
    cfg = result["config"]
    for row in result["packets"]:
        delay_ticks = cfg["link_delay_ticks"][row["link"]]
        credit_delay = row["credit_arrive_ts"] - row["credit_send_ts"]
        packet_delay = row["arrive_ts"] - row["send_ts"]
        assert credit_delay == delay_ticks * cfg["tick_ms"]
        assert packet_delay == delay_ticks * cfg["tick_ms"]


def test_buffer_slot_is_held_from_credit_send_until_write():
    result = run_stall_simulation(**DEFAULT)

    occupied = set()
    peak = 0
    for e in result["events"]:
        if e["type"] not in ("credit_send", "write_done"):
            continue
        key = (e["stream"], e["seq"])
        if e["type"] == "credit_send":
            assert key not in occupied
            occupied.add(key)
        else:
            assert key in occupied
            occupied.remove(key)
        peak = max(peak, len(occupied))
        assert len(occupied) <= BUFFER_CAP

    assert occupied == set()
    assert peak == BUFFER_CAP

    for row in result["packets"]:
        assert row["credit_send_ts"] is not None
        assert row["write_ts"] >= row["credit_send_ts"]
        assert row["slot_held_ms"] == row["write_ts"] - row["credit_send_ts"]


def test_each_active_stream_keeps_a_turnaround_slot():
    result = run_stall_simulation(**DEFAULT)

    for sample in result["buffer_samples"]:
        assert sample["used"] <= BUFFER_CAP
        if sample["both_unfinished"]:
            assert sample["by_stream"][1] <= ACTIVE_FAIR_CAP
            assert sample["by_stream"][2] <= ACTIVE_FAIR_CAP
            # 对任一路而言，另一路最多占 3，因此至少剩 1 个物理位。
            assert BUFFER_CAP - sample["by_stream"][2] >= 1
            assert BUFFER_CAP - sample["by_stream"][1] >= 1

    assert result["buffer"]["fairness_peak_while_both_active"] == {1: 3, 2: 2}


def test_no_new_credit_or_write_for_stalled_stream_in_window():
    result = run_stall_simulation(**DEFAULT)
    start = DEFAULT["stall_start_ms"]
    end = DEFAULT["stall_end_ms"]
    sid = DEFAULT["stall_stream"]

    assert not [
        e for e in result["events"]
        if e["type"] == "credit_send" and e["stream"] == sid
        and start <= e["ts"] < end
    ]
    assert not [
        e for e in result["events"]
        if e["type"] == "write_done" and e["stream"] == sid
        and start <= e["ts"] < end
    ]

    # 区间内到达的包确实等待，并在恢复时刻或之后写盘。
    arrivals = [
        e["seq"] for e in result["events"]
        if e["type"] == "packet_arrive" and e["stream"] == sid
        and start <= e["ts"] < end
    ]
    assert arrivals
    writes = {w["seq"]: w["ts"] for w in result["writes"][str(sid)]}
    assert all(writes[seq] >= end for seq in arrivals)
    assert writes[arrivals[0]] == end


def test_other_stream_keeps_writing_during_stall():
    result = run_stall_simulation(**DEFAULT)
    other = 3 - DEFAULT["stall_stream"]
    during = result["stall"]["other_writes_during"]
    assert during
    assert all(DEFAULT["stall_start_ms"] <= w["ts"] < DEFAULT["stall_end_ms"]
               for w in during)
    assert all(w["seq"] for w in during)
    assert other == 2


def test_remaining_stream_can_use_all_four_after_other_finishes():
    result = run_stall_simulation(**DEFAULT)
    assert result["stall"]["reached_full_after_finish"] is True
    assert result["buffer"]["post_finish_peak"][1] == BUFFER_CAP
    assert result["streams"][1]["finish_ms"] < result["streams"][0]["finish_ms"]


def test_stall_stream_two_is_symmetric():
    result = run_stall_simulation(
        delay_l1_ms=200,
        delay_l2_ms=250,
        stall_stream=2,
        stall_start_ms=1000,
        stall_end_ms=1800,
        packets_per_stream=14,
    )
    assert result["ok"] is True
    assert write_seqs(result, 1) == list(range(1, 15))
    assert write_seqs(result, 2) == list(range(1, 15))
    assert result["stall"]["stream"] == 2
    assert result["stall"]["other_stream"] == 1


@pytest.mark.parametrize("sid", [1, 2])
@pytest.mark.parametrize("d1,d2", [
    (50, 3000), (3000, 50), (50, 50), (700, 1300), (200, 200),
])
def test_stall_invariants_under_parameters(sid, d1, d2):
    result = run_stall_simulation(
        delay_l1_ms=d1,
        delay_l2_ms=d2,
        stall_stream=sid,
        stall_start_ms=500,
        stall_end_ms=2500,
        packets_per_stream=20,
    )
    assert result["ok"] is True
    for stream in (1, 2):
        assert write_seqs(result, stream) == list(range(1, 21))

    tss = [e["ts"] for e in result["events"]]
    assert tss == sorted(tss)
    assert result["buffer"]["peak"] <= BUFFER_CAP


def test_single_packet_still_completes():
    result = run_stall_simulation(
        delay_l1_ms=100,
        delay_l2_ms=100,
        stall_stream=1,
        stall_start_ms=0,
        stall_end_ms=100,
        packets_per_stream=1,
    )
    assert result["ok"] is True
    assert write_seqs(result, 1) == [1]
    assert write_seqs(result, 2) == [1]


# --------------------------------------------------------------- API / 页面
@pytest.fixture()
def client():
    app.testing = True
    return app.test_client()


def test_stall_api(client):
    resp = client.post("/api/simulate-stall", json=DEFAULT)
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["mode"] == "receiver_stall"
    assert data["ok"] is True
    assert data["config"]["buffer_cap"] == 4
    assert len(data["writes"]["1"]) == 12


def test_unified_simulate_api_branches_by_scenario(client):
    payload = dict(DEFAULT)
    payload["scenario"] = "stall"
    resp = client.post("/api/simulate", json=payload)
    assert resp.status_code == 200
    assert resp.get_json()["mode"] == "receiver_stall"


def test_stall_api_accepts_alias_field_names(client):
    resp = client.post("/api/simulate-stall", json={
        "delay_l1_ms": 200,
        "delay_l2_ms": 100,
        "stopped_stream": 2,
        "stop_start_ms": 400,
        "resume_ms": 900,
        "packets": 5,
    })
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["config"]["stall_stream"] == 2
    assert data["config"]["stall_start_ms"] == 400
    assert data["config"]["stall_end_ms"] == 900


def test_stall_api_rejects_bad_window(client):
    resp = client.post("/api/simulate-stall", json={
        "delay_l1_ms": 200,
        "delay_l2_ms": 100,
        "stall_stream": 1,
        "stall_start_ms": 1200,
        "stall_end_ms": 800,
    })
    assert resp.status_code == 400
    assert "恢复时刻" in resp.get_json()["error"]


def test_index_contains_stall_controls(client):
    html = client.get("/").get_data(as_text=True)
    assert "接收端停写场景" in html
    assert "stall_start_ms" in html
    assert "stall_end_ms" in html
    assert "stall.js" in html
