"""Flask 本地演练页：链路切换（make-before-break）模拟。

路由：
  GET  /            演练页面
  POST /api/simulate  提交参数，返回完整确定性时间线
  GET  /api/health    健康检查（容器用）
"""

from __future__ import annotations

from flask import Flask, jsonify, render_template, request

from .simulator import (
    DEFAULT_PACKETS,
    NEW_LINK_CAP,
    run_simulation,
)
from .stall_simulator import (
    BUFFER_CAP as STALL_BUFFER_CAP,
    DEFAULT_STALL_END_MS,
    DEFAULT_STALL_START_MS,
    STALL_END_MAX,
    STALL_START_MIN,
    STALL_START_MAX,
    run_stall_simulation,
)

app = Flask(__name__)

# 参数边界（毫秒）
DELAY_MIN, DELAY_MAX = 50, 3000
DEADLINE_MIN, DEADLINE_MAX = 100, 5000

# 预置演练场景：覆盖 成功 / 回退 / 窗口打满暂停 三种关键路径
PRESETS = {
    "success": {
        "label": "场景A：正常切换成功（新链稍快，时限宽松）",
        "delay_l1_ms": 200,
        "delay_l2_ms": 150,
        "deadline_ms": 1200,
        "moving_stream": 1,
    },
    "rollback": {
        "label": "场景B：旧链拥塞超时 → 回退补发、丢弃新链迟到副本",
        "delay_l1_ms": 900,
        "delay_l2_ms": 100,
        "deadline_ms": 600,
        "moving_stream": 1,
    },
    "cap": {
        "label": "场景C：新链高延时，4 包窗口打满仅暂停迁移流",
        "delay_l1_ms": 100,
        "delay_l2_ms": 1200,
        "deadline_ms": 3000,
        "moving_stream": 1,
    },
}


STALL_PRESETS = {
    "drain-first": {
        "label": "停流1：流2链路快、先写完；恢复后流1用满4位",
        "delay_l1_ms": 300,
        "delay_l2_ms": 50,
        "stall_stream": 1,
        "stall_start_ms": 900,
        "stall_end_ms": 3200,
        "packets_per_stream": 12,
    },
    "parallel": {
        "label": "两路同延时：停写期间另一路持续写盘、缓冲不越界",
        "delay_l1_ms": 200,
        "delay_l2_ms": 200,
        "stall_stream": 1,
        "stall_start_ms": 800,
        "stall_end_ms": 2600,
        "packets_per_stream": 14,
    },
    "short": {
        "label": "短停写：已发额度继续到包，恢复时刻集中补写",
        "delay_l1_ms": 200,
        "delay_l2_ms": 250,
        "stall_stream": 2,
        "stall_start_ms": 1000,
        "stall_end_ms": 1800,
        "packets_per_stream": 14,
    },
}


def _as_int(data: dict, keys: tuple[str, ...], default=None):
    for key in keys:
        if key in data and data[key] is not None:
            return int(data[key])
    return default


def _validate_payload(data: dict) -> tuple[dict | None, str | None]:
    """校验并归一化请求参数。"""
    if not isinstance(data, dict):
        return None, "请求体必须是 JSON 对象"
    try:
        moving_stream = int(data.get("moving_stream", 1))
        delay_l1_ms = int(data.get("delay_l1_ms"))
        delay_l2_ms = int(data.get("delay_l2_ms"))
        deadline_ms = int(data.get("deadline_ms"))
    except (TypeError, ValueError):
        return None, "延时、时限和流编号必须为整数"

    if moving_stream not in (1, 2):
        return None, "只能选择流 1 或流 2"
    for name, val, lo, hi in (
        ("链路 L1 延时", delay_l1_ms, DELAY_MIN, DELAY_MAX),
        ("链路 L2 延时", delay_l2_ms, DELAY_MIN, DELAY_MAX),
        ("切换时限", deadline_ms, DEADLINE_MIN, DEADLINE_MAX),
    ):
        if not (lo <= val <= hi):
            return None, f"{name} 需在 {lo}–{hi} ms 之间（当前 {val}）"

    packets = int(data.get("packets_per_stream", DEFAULT_PACKETS))
    if not (1 <= packets <= 50):
        return None, "每条流的报文数需在 1–50 之间"

    return {
        "moving_stream": moving_stream,
        "delay_l1_ms": delay_l1_ms,
        "delay_l2_ms": delay_l2_ms,
        "deadline_ms": deadline_ms,
        "packets_per_stream": packets,
    }, None


def _validate_stall_payload(data: dict) -> tuple[dict | None, str | None]:
    """校验接收端停写场景参数，并兼容若干直观字段名。"""
    if not isinstance(data, dict):
        return None, "请求体必须是 JSON 对象"

    try:
        delay_l1_ms = _as_int(data, ("delay_l1_ms", "l1_delay_ms"))
        delay_l2_ms = _as_int(data, ("delay_l2_ms", "l2_delay_ms"))
        stall_stream = _as_int(
            data,
            (
                "stall_stream", "stopped_stream", "stop_stream",
                "selected_stream", "write_stopped_stream", "write_stop_stream",
            ),
            1,
        )
        stall_start_ms = _as_int(
            data,
            (
                "stall_start_ms", "stop_start_ms", "write_stop_start_ms",
                "write_stall_start_ms", "start_ms",
            ),
            DEFAULT_STALL_START_MS,
        )
        stall_end_ms = _as_int(
            data,
            (
                "stall_end_ms", "stop_end_ms", "resume_ms", "stall_resume_ms",
                "write_resume_ms", "write_stop_end_ms", "write_stall_end_ms", "end_ms",
            ),
        )
        stall_duration_ms = _as_int(
            data, ("stall_duration_ms", "stop_duration_ms", "duration_ms")
        )
        packets = _as_int(
            data, ("packets_per_stream", "packet_count", "packets"), DEFAULT_PACKETS
        )
    except (TypeError, ValueError):
        return None, "延时、停写时段、流编号和报文数必须为整数"

    if delay_l1_ms is None or delay_l2_ms is None:
        return None, "必须填写 L1/L2 链路延时"
    if stall_stream not in (1, 2):
        return None, "只能选择停写流 1 或流 2"

    for name, val in (
        ("链路 L1 延时", delay_l1_ms),
        ("链路 L2 延时", delay_l2_ms),
    ):
        if not (DELAY_MIN <= val <= DELAY_MAX):
            return None, f"{name} 需在 {DELAY_MIN}–{DELAY_MAX} ms 之间（当前 {val}）"

    if not (STALL_START_MIN <= stall_start_ms <= STALL_START_MAX):
        return None, (
            f"停写开始时刻需在 {STALL_START_MIN}–{STALL_START_MAX} ms 之间"
            f"（当前 {stall_start_ms}）"
        )

    if stall_end_ms is None and stall_duration_ms is None:
        stall_end_ms = DEFAULT_STALL_END_MS
    if stall_duration_ms is not None:
        if not (50 <= stall_duration_ms <= STALL_END_MAX):
            return None, f"停写时长需在 50–{STALL_END_MAX} ms 之间"
        stall_end_ms = stall_start_ms + stall_duration_ms
    if stall_end_ms is None or not (
        stall_start_ms + 50 <= stall_end_ms <= STALL_END_MAX
    ):
        return None, (
            f"恢复时刻需至少比开始时刻晚 50ms，且不超过 {STALL_END_MAX}ms"
            f"（当前开始 {stall_start_ms}ms / 恢复 {stall_end_ms}ms）"
        )

    if not (1 <= packets <= 50):
        return None, "每条流的报文数需在 1–50 之间"

    return {
        "delay_l1_ms": delay_l1_ms,
        "delay_l2_ms": delay_l2_ms,
        "stall_stream": stall_stream,
        "stall_start_ms": stall_start_ms,
        "stall_end_ms": stall_end_ms,
        "packets_per_stream": packets,
    }, None


@app.get("/")
def index():
    return render_template(
        "index.html",
        presets=PRESETS,
        stall_presets=STALL_PRESETS,
        cap=NEW_LINK_CAP,
        stall_buffer_cap=STALL_BUFFER_CAP,
        stall_defaults={
            "start_ms": DEFAULT_STALL_START_MS,
            "end_ms": DEFAULT_STALL_END_MS,
        },
        delay_min=DELAY_MIN,
        delay_max=DELAY_MAX,
        deadline_min=DEADLINE_MIN,
        deadline_max=DEADLINE_MAX,
    )


@app.get("/api/health")
def health():
    return jsonify({"ok": True})


@app.post("/api/simulate")
def simulate():
    data = request.get_json(silent=True)
    scenario = ""
    if isinstance(data, dict):
        scenario = str(data.get("scenario") or data.get("mode") or data.get("type") or "")
    stall_marker_fields = (
        "stall_stream", "stall_start_ms", "stall_end_ms",
        "stopped_stream", "stop_stream", "stop_start_ms", "stop_end_ms",
        "write_stopped_stream", "write_stop_start_ms",
    )
    is_stall_request = (
        scenario in {
            "stall", "receiver_stall", "receiver-stall",
            "stop_write", "stop-write", "write_stall",
        }
        or (isinstance(data, dict) and any(k in data for k in stall_marker_fields))
    )
    if is_stall_request:
        params, err = _validate_stall_payload(data)
        if err:
            return jsonify({"error": err}), 400
        return jsonify(run_stall_simulation(**params))

    params, err = _validate_payload(data)
    if err:
        return jsonify({"error": err}), 400
    result = run_simulation(**params)
    return jsonify(result)


@app.post("/api/simulate-stall")
def simulate_stall():
    data = request.get_json(silent=True)
    params, err = _validate_stall_payload(data)
    if err:
        return jsonify({"error": err}), 400
    return jsonify(run_stall_simulation(**params))


if __name__ == "__main__":
    # 本地开发直接 python -m app.app 启动；容器内由 gunicorn 启动
    app.run(host="0.0.0.0", port=8000, debug=False)
