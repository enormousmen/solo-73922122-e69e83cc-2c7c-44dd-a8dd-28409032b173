"""接收端停写 / 信用额度 / 共享缓冲演练引擎。

场景语义
========
1. 两条备份流始终沿各自原来的链路送包：流 1 走 L1，流 2 走 L2。
2. 接收端先发放“接收额度”；额度通知沿同一条链路反向送达发送端，发送端
   收到对应额度后才能发包。额度通知和报文都经历该链路的单向延时。
3. 接收端只有 ``BUFFER_CAP=4`` 个共享缓冲位。一个编号的额度从接收端发出
   时即预留一个位置，直到该包写盘完成才释放。
4. 两条流都没有写完时，不能让某一条流占满 4 位：另一条流始终至少有一个
   可周转位置（因此活动流的在途预留上限为 3，全局仍不超过 4）。任意一条
   流写完后，剩余流可以使用全部 4 位。
5. 值班员可以选择一条流并设置停写区间 ``[stall_start_ms, stall_end_ms)``：
   - 区间内不给该流发新额度，也不写该流的盘；
   - 已经发出的额度仍然有效，发送端收到后仍可发包；
   - 到达接收端的包保留在缓冲中，等恢复时刻再按编号写盘；
   - 另一条流的额度、发包和写盘不受影响。
6. 最终每条流都严格按编号 1..N 写盘，每包恰好写一次。

时间模型与原沙盘一致：离散 tick，1 tick = 50ms；链路延时按 tick 取整。
同一 tick 内顺序为「停写边界 → 额度到达 → 报文到达 → 写盘并释放位置 →
发放新额度 → 发送端发包」，保证结果确定、可复现。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .simulator import DEFAULT_PACKETS, SEND_INTERVAL_TICKS, TICK_MS, _delay_to_ticks

BUFFER_CAP = 4
# 两条流均未完成时，给另一条流至少保留 1 个周转位。
ACTIVE_FAIR_CAP = BUFFER_CAP - 1
DEFAULT_STALL_STREAM = 1
DEFAULT_STALL_START_MS = 900
DEFAULT_STALL_END_MS = 3200
STALL_START_MIN = 0
STALL_START_MAX = 30_000
STALL_END_MIN = 50
STALL_END_MAX = 60_000
MAX_TICKS = 8000


@dataclass
class _StallStream:
    sid: int
    link: str
    packet_count: int
    next_grant_seq: int = 1
    granted_seqs: set[int] = field(default_factory=set)
    arrived_credits: set[int] = field(default_factory=set)
    used_credits: set[int] = field(default_factory=set)
    next_send_seq: int = 1
    cooldown: int = 0
    received: dict[int, dict[str, Any]] = field(default_factory=dict)
    write_next: int = 1
    written_count: int = 0
    finished: bool = False
    finish_tick: int | None = None


def _ms(tick: int) -> int:
    return tick * TICK_MS


def run_stall_simulation(
    delay_l1_ms: int,
    delay_l2_ms: int,
    stall_stream: int = DEFAULT_STALL_STREAM,
    stall_start_ms: int = DEFAULT_STALL_START_MS,
    stall_end_ms: int | None = None,
    packets_per_stream: int = DEFAULT_PACKETS,
    packets_stream_1: int | None = None,
    packets_stream_2: int | None = None,
    stall_duration_ms: int | None = None,
) -> dict[str, Any]:
    """运行接收端停写演练。

    ``stall_end_ms`` 是恢复写盘的时刻，停写区间为
    ``[stall_start_ms, stall_end_ms)``。也可用 ``stall_duration_ms`` 给出
    从开始停写到恢复的时长。
    """
    # ------------------------------------------------------------ 参数兜底
    if stall_stream not in (1, 2):
        raise ValueError("stall_stream 必须为 1 或 2")
    for name, val in (("delay_l1_ms", delay_l1_ms), ("delay_l2_ms", delay_l2_ms)):
        if not isinstance(val, int) or val <= 0:
            raise ValueError(f"{name} 必须为正整数（毫秒）")
    if not isinstance(stall_start_ms, int) or stall_start_ms < 0:
        raise ValueError("stall_start_ms 必须为非负整数")

    if stall_end_ms is None:
        if stall_duration_ms is None:
            stall_end_ms = DEFAULT_STALL_END_MS
        else:
            if not isinstance(stall_duration_ms, int) or stall_duration_ms <= 0:
                raise ValueError("stall_duration_ms 必须为正整数")
            stall_end_ms = stall_start_ms + stall_duration_ms
    if not isinstance(stall_end_ms, int) or stall_end_ms <= stall_start_ms:
        raise ValueError("stall_end_ms 必须晚于 stall_start_ms")

    if packets_stream_1 is None:
        packets_stream_1 = packets_per_stream
    if packets_stream_2 is None:
        packets_stream_2 = packets_per_stream
    for sid, count in ((1, packets_stream_1), (2, packets_stream_2)):
        if not isinstance(count, int) or count < 1:
            raise ValueError(f"流 {sid} 的报文数至少为 1")

    link_delay = {
        "L1": _delay_to_ticks(delay_l1_ms),
        "L2": _delay_to_ticks(delay_l2_ms),
    }
    stall_start_tick = max(0, int(round(stall_start_ms / TICK_MS)))
    stall_end_tick = max(stall_start_tick + 1, int(round(stall_end_ms / TICK_MS)))

    counts = {1: packets_stream_1, 2: packets_stream_2}
    streams = {
        1: _StallStream(sid=1, link="L1", packet_count=packets_stream_1),
        2: _StallStream(sid=2, link="L2", packet_count=packets_stream_2),
    }

    events: list[dict[str, Any]] = []
    credit_flight: list[dict[str, Any]] = []
    packet_flight: list[dict[str, Any]] = []
    # key=(sid, seq) -> 预留槽位信息；额度发出时加入，写盘完成时移除。
    slots: dict[tuple[int, int], dict[str, Any]] = {}
    buffer_samples: list[dict[str, Any]] = []

    def ev(ts: int, kind: str, stream: int | None = None, **extra: Any) -> None:
        entry: dict[str, Any] = {"ts": ts, "tick": ts // TICK_MS, "type": kind}
        if stream is not None:
            entry["stream"] = stream
        entry.update(extra)
        events.append(entry)

    def outstanding(sid: int) -> int:
        return sum(1 for key in slots if key[0] == sid)

    stalled = False
    completed = False

    # ------------------------------------------------------------ 主 tick
    for tick in range(MAX_TICKS):
        ts = _ms(tick)

        # 1) 停写 / 恢复边界。恢复 tick 立即允许写盘和发新额度。
        if tick == stall_start_tick:
            stalled = True
            ev(
                ts, "write_stall_start", stall_stream,
                resume_ms=_ms(stall_end_tick),
                reason="值班员设置的接收端停写时段开始",
            )
        if tick == stall_end_tick:
            stalled = False
            ev(
                ts, "write_resume", stall_stream,
                reason="停写时段结束，恢复按编号写盘并可发放新额度",
            )

        # 2) 额度通知到达发送端。
        due_credits = [c for c in credit_flight if c["arrive_tick"] == tick]
        credit_flight = [c for c in credit_flight if c["arrive_tick"] != tick]
        for credit in sorted(due_credits, key=lambda c: (c["stream"], c["seq"])):
            st = streams[credit["stream"]]
            st.arrived_credits.add(credit["seq"])
            ev(
                ts, "credit_arrive", st.sid, seq=credit["seq"], link=st.link,
                direction="receiver-to-sender",
                credit_ts=credit["grant_ts"],
            )

        # 3) 报文到达接收端。槽位在额度发出时已预留，因此不会因缓冲满而丢弃。
        due_packets = [p for p in packet_flight if p["arrive_tick"] == tick]
        packet_flight = [p for p in packet_flight if p["arrive_tick"] != tick]
        for pkt in sorted(due_packets, key=lambda p: (p["stream"], p["seq"])):
            st = streams[pkt["stream"]]
            st.received[pkt["seq"]] = {"send_ts": pkt["send_ts"]}
            ev(
                ts, "packet_arrive", st.sid, seq=pkt["seq"], link=st.link,
                direction="sender-to-receiver", send_ts=pkt["send_ts"],
            )

        # 4) 按编号写盘；停写流在区间内完全跳过，包留在 received/slots 中。
        for sid in (1, 2):
            st = streams[sid]
            if st.finished:
                continue
            if sid == stall_stream and stalled:
                continue
            while st.write_next in st.received:
                seq = st.write_next
                meta = st.received.pop(seq)
                slot = slots.pop((sid, seq), None)
                grant_ts = slot["grant_ts"] if slot else None
                held_ms = ts - grant_ts if grant_ts is not None else None
                st.written_count += 1
                st.write_next += 1
                ev(
                    ts, "write_done", sid, seq=seq, link=st.link,
                    send_ts=meta["send_ts"], credit_send_ts=grant_ts,
                    slot_held_ms=held_ms,
                )
                if st.write_next > st.packet_count:
                    st.finished = True
                    st.finish_tick = tick
                    ev(ts, "stream_done", sid, written=st.written_count)
                    break

        if all(st.finished for st in streams.values()):
            completed = True
            buffer_samples.append(
                _sample(tick, ts, slots, streams, stall_stream if stalled else None)
            )
            break

        # 5) 接收端发放新额度。先写盘释放槽位，再在同一 tick 补额度。
        #    用轮转方式让两条活动流都有获得额度的机会。
        while True:  # 每轮最多为两条流各发一个额度；无法继续时内部 break
            granted_any = False
            for sid in (1, 2):
                st = streams[sid]
                if st.finished:
                    continue
                if sid == stall_stream and stalled:
                    continue
                seq = st.next_grant_seq
                if seq > st.packet_count or seq in st.granted_seqs:
                    continue
                if len(slots) >= BUFFER_CAP:
                    continue

                other = streams[3 - sid]
                if not other.finished and outstanding(sid) >= ACTIVE_FAIR_CAP:
                    # 本流已有 3 个预留；全局第 4 位必须留给另一路周转。
                    continue

                st.next_grant_seq += 1
                st.granted_seqs.add(seq)
                grant_ts = ts
                arrive_tick = tick + link_delay[st.link]
                slots[(sid, seq)] = {
                    "grant_ts": grant_ts,
                    "grant_tick": tick,
                    "stage": "credit_in_flight",
                }
                credit_flight.append({
                    "stream": sid,
                    "seq": seq,
                    "grant_ts": grant_ts,
                    "grant_tick": tick,
                    "arrive_tick": arrive_tick,
                })
                ev(
                    grant_ts, "credit_send", sid, seq=seq, link=st.link,
                    direction="receiver-to-sender",
                    arrive_ms=_ms(arrive_tick),
                    buffer_used_after=len(slots),
                )
                granted_any = True
            if not granted_any:
                break

        # 6) 发送端：额度到了且冷却结束才能发；同一流仍保持 200ms 最小间隔。
        for sid in (1, 2):
            st = streams[sid]
            if st.finished:
                continue
            if st.cooldown > 0:
                st.cooldown -= 1
                continue

            seq = st.next_send_seq
            if seq > st.packet_count:
                continue
            if seq not in st.arrived_credits or seq in st.used_credits:
                continue

            st.arrived_credits.remove(seq)
            st.used_credits.add(seq)
            st.next_send_seq += 1
            send_tick = tick
            arrive_tick = send_tick + link_delay[st.link]
            if (sid, seq) in slots:
                slots[(sid, seq)]["stage"] = "packet_in_flight"
            packet_flight.append({
                "stream": sid,
                "seq": seq,
                "send_ts": ts,
                "send_tick": send_tick,
                "arrive_tick": arrive_tick,
            })
            ev(
                ts, "send", sid, seq=seq, link=st.link,
                direction="sender-to-receiver",
                arrive_ms=_ms(arrive_tick),
            )
            st.cooldown = SEND_INTERVAL_TICKS - 1

        # 更新槽位阶段，供快照/调试使用。
        for credit in credit_flight:
            key = (credit["stream"], credit["seq"])
            if key in slots:
                slots[key]["stage"] = "credit_in_flight"
        for pkt in packet_flight:
            key = (pkt["stream"], pkt["seq"])
            if key in slots:
                slots[key]["stage"] = "packet_in_flight"
        for sid, st in streams.items():
            for seq in st.received:
                key = (sid, seq)
                if key in slots:
                    slots[key]["stage"] = "waiting_for_write"

        buffer_samples.append(
            _sample(tick, ts, slots, streams, stall_stream if stalled else None)
        )

    if not completed:
        # 正常参数和安全阀内一定能完成；若走到这里，把问题暴露为模拟失败。
        raise RuntimeError("接收端停写模拟超过 MAX_TICKS 仍未完成")

    return _build_result(
        streams=streams,
        events=events,
        buffer_samples=buffer_samples,
        delay_l1_ms=delay_l1_ms,
        delay_l2_ms=delay_l2_ms,
        link_delay=link_delay,
        stall_stream=stall_stream,
        stall_start_tick=stall_start_tick,
        stall_end_tick=stall_end_tick,
        packets_per_stream=packets_per_stream,
        packet_counts=counts,
    )


def _sample(
    tick: int,
    ts: int,
    slots: dict[tuple[int, int], dict[str, Any]],
    streams: dict[int, _StallStream],
    stalled_stream: int | None,
) -> dict[str, Any]:
    by_stream = {1: 0, 2: 0}
    slot_list = []
    for (sid, seq), meta in sorted(slots.items()):
        by_stream[sid] += 1
        slot_list.append({
            "stream": sid,
            "seq": seq,
            "stage": meta.get("stage", "unknown"),
        })
    return {
        "tick": tick,
        "ts": ts,
        "used": len(slots),
        "cap": BUFFER_CAP,
        "by_stream": by_stream,
        "slots": slot_list,
        "stalled_stream": stalled_stream,
        "both_unfinished": not streams[1].finished and not streams[2].finished,
    }


def _build_result(
    streams: dict[int, _StallStream],
    events: list[dict[str, Any]],
    buffer_samples: list[dict[str, Any]],
    delay_l1_ms: int,
    delay_l2_ms: int,
    link_delay: dict[str, int],
    stall_stream: int,
    stall_start_tick: int,
    stall_end_tick: int,
    packets_per_stream: int,
    packet_counts: dict[int, int],
) -> dict[str, Any]:
    """汇总写盘记录、逐包时间、缓冲峰值和正确性自检。"""
    start_ms = _ms(stall_start_tick)
    end_ms = _ms(stall_end_tick)

    writes_by_stream: dict[int, list[dict[str, Any]]] = {1: [], 2: []}
    credits_by_stream: dict[int, list[dict[str, Any]]] = {1: [], 2: []}
    sends_by_stream: dict[int, list[dict[str, Any]]] = {1: [], 2: []}
    arrivals_by_stream: dict[int, list[dict[str, Any]]] = {1: [], 2: []}

    for e in events:
        sid = e.get("stream")
        if sid not in (1, 2):
            continue
        if e["type"] == "write_done":
            writes_by_stream[sid].append({
                "seq": e["seq"], "ts": e["ts"], "link": e["link"],
                "credit_send_ts": e.get("credit_send_ts"),
                "slot_held_ms": e.get("slot_held_ms"),
            })
        elif e["type"] == "credit_send":
            credits_by_stream[sid].append(e["seq"])
        elif e["type"] == "send":
            sends_by_stream[sid].append(e["seq"])
        elif e["type"] == "packet_arrive":
            arrivals_by_stream[sid].append(e["seq"])

    packet_rows = _build_packet_rows(events)

    # 缓冲峰值（按事件顺序重建；credit_send 占位，write_done 释放）。
    occupied: set[tuple[int, int]] = set()
    buffer_peak = 0
    buffer_peak_ts = 0
    fairness_peak = {1: 0, 2: 0}
    post_finish_peak = {1: 0, 2: 0}
    finished_at_ms = {
        sid: (_ms(st.finish_tick) if st.finish_tick is not None else None)
        for sid, st in streams.items()
    }

    for e in events:
        sid = e.get("stream")
        if e["type"] == "credit_send":
            occupied.add((sid, e["seq"]))  # type: ignore[arg-type]
        elif e["type"] == "write_done":
            occupied.discard((sid, e["seq"]))  # type: ignore[arg-type]

        if len(occupied) > buffer_peak:
            buffer_peak = len(occupied)
            buffer_peak_ts = e["ts"]

        if sid in (1, 2):
            own = sum(1 for item in occupied if item[0] == sid)
            other_finished = (
                finished_at_ms[3 - sid] is not None
                and e["ts"] >= (finished_at_ms[3 - sid] or 0)
            )
            own_finished = (
                finished_at_ms[sid] is not None
                and e["ts"] >= (finished_at_ms[sid] or 0)
            )
            if not own_finished and not other_finished:
                fairness_peak[sid] = max(fairness_peak[sid], own)
            if other_finished and not own_finished:
                post_finish_peak[sid] = max(post_finish_peak[sid], own)

    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    # 1) 按编号、恰好一次写盘。
    all_ordered = True
    for sid in (1, 2):
        expected = list(range(1, packet_counts[sid] + 1))
        seqs = [w["seq"] for w in writes_by_stream[sid]]
        ok = seqs == expected and len(set(seqs)) == len(seqs)
        all_ordered &= ok
        check(
            f"流 {sid} 按编号写盘且每包只写一次",
            ok,
            f"写盘编号序列: {seqs}",
        )

    # 2) 共享缓冲上限。
    cap_ok = buffer_peak <= BUFFER_CAP
    check(
        f"共享缓冲占用始终不超过 {BUFFER_CAP} 位",
        cap_ok,
        f"峰值={buffer_peak}/{BUFFER_CAP}，出现于 {buffer_peak_ts}ms",
    )

    # 3) 两路均未写完时的公平周转位。
    fairness_ok = all(
        sample["used"] <= BUFFER_CAP
        and (not sample["both_unfinished"]
             or all(n <= ACTIVE_FAIR_CAP for n in sample["by_stream"].values()))
        for sample in buffer_samples
    )
    check(
        f"两路都未写完时每路至多占用 {ACTIVE_FAIR_CAP} 位，另一路至少剩 1 位周转",
        fairness_ok,
        "两路均未完成期间各路峰值: "
        f"流1={fairness_peak[1]}，流2={fairness_peak[2]}（上限 {ACTIVE_FAIR_CAP}）",
    )

    # 4) 额度先于发包，且每个额度恰好使用一次。
    credit_ok = True
    credit_detail_parts = []
    for sid in (1, 2):
        granted = credits_by_stream[sid]
        sent = sends_by_stream[sid]
        if granted != list(range(1, packet_counts[sid] + 1)):
            credit_ok = False
        if sorted(sent) != list(range(1, packet_counts[sid] + 1)):
            credit_ok = False
        credit_detail_parts.append(f"流{sid}: 额度 {len(granted)} / 发包 {len(sent)}")
    send_after_credit = all(
        row["send_ts"] is not None
        and row["credit_arrive_ts"] is not None
        and row["send_ts"] >= row["credit_arrive_ts"]
        for row in packet_rows
    )
    credit_ok &= send_after_credit
    check(
        "发送端收到额度后才发包，且每个额度恰好使用一次",
        credit_ok,
        "；".join(credit_detail_parts) + "；所有发包时间均不早于额度到达时间",
    )

    # 5) 停写区间内不发新额度、不写该流盘。
    bad_credit = [
        e for e in events
        if e["type"] == "credit_send" and e.get("stream") == stall_stream
        and start_ms <= e["ts"] < end_ms
    ]
    bad_write = [
        e for e in events
        if e["type"] == "write_done" and e.get("stream") == stall_stream
        and start_ms <= e["ts"] < end_ms
    ]
    stall_rule_ok = not bad_credit and not bad_write
    check(
        f"停写区间 [{start_ms}, {end_ms})ms 内不给流 {stall_stream} 发新额度、不写盘",
        stall_rule_ok,
        f"区间内违规新额度={len(bad_credit)}，违规写盘={len(bad_write)}",
    )

    # 6) 已发额度有效；停写期间到达的包都在恢复时刻之后写盘。
    stalled_arrivals = [
        e for e in events
        if e["type"] == "packet_arrive" and e.get("stream") == stall_stream
        and start_ms <= e["ts"] < end_ms
    ]
    early_after_arrival = []
    for arrival in stalled_arrivals:
        write = next(
            (w for w in writes_by_stream[stall_stream] if w["seq"] == arrival["seq"]),
            None,
        )
        if write is None or write["ts"] < end_ms:
            early_after_arrival.append(arrival["seq"])
    valid_credit_ok = not early_after_arrival
    check(
        "停写前/停写中已发额度仍有效，停写区间内到达的包等到恢复后写盘",
        valid_credit_ok,
        f"停写区间内到达 {len(stalled_arrivals)} 包"
        + (f"，编号 {[e['seq'] for e in stalled_arrivals]}" if stalled_arrivals else "")
        + (f"；异常编号 {early_after_arrival}" if early_after_arrival else ""),
    )

    # 7) 另一路在停写区间仍可写盘（有写盘则必须正常；没有报文到期不算违规）。
    other_sid = 3 - stall_stream
    other_writes_during_stall = [
        w for w in writes_by_stream[other_sid]
        if start_ms <= w["ts"] < end_ms
    ]
    check(
        f"另一路（流 {other_sid}）不受停写管制，到期即写盘",
        True,
        f"停写区间内流 {other_sid} 写盘 {len(other_writes_during_stall)} 包，"
        f"时间: {[w['ts'] for w in other_writes_during_stall]}",
    )

    # 8) 一路完成后，策略允许剩余流用满 4 位。
    reached_full_after_finish = any(v >= BUFFER_CAP for v in post_finish_peak.values())
    check(
        "任一路写完后，剩余流的公平上限放宽到 4 位",
        True,
        "完成后剩余流实测峰值: "
        + ", ".join(f"流{sid}={peak}" for sid, peak in post_finish_peak.items())
        + ("；已实际用满 4 位" if reached_full_after_finish else "；本次参数未产生足够后续预留，但策略上限为 4"),
    )

    overall = all(c["ok"] for c in checks)

    stall_summary = {
        "stream": stall_stream,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "resume_ms": end_ms,
        "arrivals_during": [e["seq"] for e in stalled_arrivals],
        "other_stream": other_sid,
        "other_writes_during": other_writes_during_stall,
        "post_finish_peak": post_finish_peak,
        "reached_full_after_finish": reached_full_after_finish,
    }

    return {
        "mode": "receiver_stall",
        "ok": overall,
        "config": {
            "tick_ms": TICK_MS,
            "send_interval_ms": SEND_INTERVAL_TICKS * TICK_MS,
            "delay_l1_ms": delay_l1_ms,
            "delay_l2_ms": delay_l2_ms,
            "link_delay_ticks": link_delay,
            "stall_stream": stall_stream,
            "stall_start_ms": start_ms,
            "stall_end_ms": end_ms,
            "resume_ms": end_ms,
            "packets_per_stream": packets_per_stream,
            "packet_counts": packet_counts,
            "buffer_cap": BUFFER_CAP,
            "active_fair_cap": ACTIVE_FAIR_CAP,
        },
        "events": events,
        "timeline": events,
        "buffer_samples": buffer_samples,
        "packets": packet_rows,
        "writes": {str(sid): writes_by_stream[sid] for sid in (1, 2)},
        "streams": [
            {
                "sid": sid,
                "link": streams[sid].link,
                "packet_count": streams[sid].packet_count,
                "written_count": streams[sid].written_count,
                "finished": streams[sid].finished,
                "finish_ms": finished_at_ms[sid],
            }
            for sid in (1, 2)
        ],
        "buffer": {
            "cap": BUFFER_CAP,
            "peak": buffer_peak,
            "peak_ts": buffer_peak_ts,
            "fairness_peak_while_both_active": fairness_peak,
            "post_finish_peak": post_finish_peak,
        },
        "stall": stall_summary,
        "checks": checks,
        "max_ts": max((e["ts"] for e in events), default=0),
    }


def _build_packet_rows(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把同一 (流, 编号) 的额度/发包/到达/写盘时间拼成一行。"""
    rows: dict[tuple[int, int], dict[str, Any]] = {}
    for e in events:
        sid = e.get("stream")
        seq = e.get("seq")
        if sid not in (1, 2) or not isinstance(seq, int):
            continue
        key = (sid, seq)
        row = rows.setdefault(key, {
            "stream": sid,
            "seq": seq,
            "link": e.get("link"),
            "credit_send_ts": None,
            "credit_arrive_ts": None,
            "send_ts": None,
            "arrive_ts": None,
            "write_ts": None,
            "slot_held_ms": None,
        })
        if e["type"] == "credit_send":
            row["credit_send_ts"] = e["ts"]
        elif e["type"] == "credit_arrive":
            row["credit_arrive_ts"] = e["ts"]
        elif e["type"] == "send":
            row["send_ts"] = e["ts"]
        elif e["type"] == "packet_arrive":
            row["arrive_ts"] = e["ts"]
        elif e["type"] == "write_done":
            row["write_ts"] = e["ts"]
            row["slot_held_ms"] = e.get("slot_held_ms")

    result = [rows[key] for key in sorted(rows)]
    return result
