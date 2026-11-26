/* 接收端停写场景：额度通知、4 位共享缓冲、两路写盘时间的确定性回放。 */
"use strict";

const s$ = (sel, root = document) => root.querySelector(sel);
const S_CAP = window.STALL_BUFFER_CAP || 4;

let stallResult = null;
let sRafId = null;
let sSpeed = 4;
let sStartWall = 0;
let sStartVirt = 0;
let sEvIndex = 0;
let activeSlots = new Map();
let creditMarkers = new Map();
let packetMarkers = new Map();

const STALL_TYPE_TEXT = {
  credit_send: "发放额度并预留缓冲位",
  credit_arrive: "额度通知到达发送端",
  send: "发送报文",
  packet_arrive: "报文到达接收端",
  write_done: "写盘完成并释放槽位",
  write_stall_start: "开始停写",
  write_resume: "恢复写盘",
  stream_done: "该流全部写完",
};

const SLOT_STAGE_TEXT = {
  credit: "额度通知在途 / 待发送",
  ready: "额度已到发送端，等待发包",
  packet: "报文沿链路传送中",
  waiting: "已到接收端，等待写盘",
};

// ------------------------------------------------------------ 模式页签
// 新版设计为两个场景同页展示；也兼容旧模板里 stall-panel 带 hidden 的情况。
const initialStallPanel = s$("#stall-panel");
if (initialStallPanel) initialStallPanel.hidden = false;

document.querySelectorAll(".mode-tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".mode-tab").forEach((b) => {
      b.classList.toggle("active", b === btn);
    });
    // 两个场景在同一页连续展示；顶部按钮用于快速跳转，避免隐藏控件影响核对。
    const targetId = btn.dataset.mode === "stall" ? "#stall-panel" : "#handover-panel";
    const target = s$(targetId);
    if (target) {
      target.hidden = false;
      if (typeof target.scrollIntoView === "function") {
        target.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    }
  });
});

// 支持 /?mode=stall 直接定位到新场景，便于演练和自动化核对。
if (new URLSearchParams(window.location.search).get("mode") === "stall") {
  const stallTab = document.querySelector('.mode-tab[data-mode="stall"]');
  if (stallTab) stallTab.click();
}

// ------------------------------------------------------------ 预置与速度
document.querySelectorAll(".stall-preset-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const p = window.STALL_PRESETS[btn.dataset.preset];
    s$("#stall_delay_l1_ms").value = p.delay_l1_ms;
    s$("#stall_delay_l2_ms").value = p.delay_l2_ms;
    s$("#stall_stream").value = String(p.stall_stream);
    s$("#stall_start_ms").value = p.stall_start_ms;
    s$("#stall_end_ms").value = p.stall_end_ms;
    s$("#stall_packets").value = p.packets_per_stream;
  });
});

document.querySelectorAll(".stall-speed-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".stall-speed-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    sSpeed = Number(btn.dataset.speed);
    if (stallResult) {
      sStartVirt = stallCurrentVirtual();
      sStartWall = performance.now();
      cancelAnimationFrame(sRafId);
      if (sSpeed === 0) {
        stallSeek(stallResult.max_ts);
      } else {
        stallPlayLoop();
      }
    }
  });
});

s$("#stall-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const errBox = s$("#stall-form-error");
  errBox.hidden = true;

  const payload = {
    scenario: "stall",
    delay_l1_ms: Number(s$("#stall_delay_l1_ms").value),
    delay_l2_ms: Number(s$("#stall_delay_l2_ms").value),
    stall_stream: Number(s$("#stall_stream").value),
    stall_start_ms: Number(s$("#stall_start_ms").value),
    stall_end_ms: Number(s$("#stall_end_ms").value),
    packets_per_stream: Number(s$("#stall_packets").value),
  };

  s$("#stall-run-btn").disabled = true;
  try {
    const resp = await fetch("/api/simulate-stall", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (!resp.ok) {
      errBox.textContent = data.error || "模拟失败";
      errBox.hidden = false;
      return;
    }
    stallResult = data;
    setupStallScene();
    stallPlay();
    s$("#stall-replay-btn").disabled = false;
  } catch (err) {
    errBox.textContent = "请求失败：" + err.message;
    errBox.hidden = false;
  } finally {
    s$("#stall-run-btn").disabled = false;
  }
});

s$("#stall-replay-btn").addEventListener("click", () => {
  if (stallResult) {
    setupStallScene();
    stallPlay();
  }
});

// ------------------------------------------------------------ 场景搭建
function setupStallScene() {
  cancelAnimationFrame(sRafId);
  sEvIndex = 0;
  activeSlots = new Map();
  creditMarkers = new Map();
  packetMarkers = new Map();

  ["#stall-overview-card", "#stall-writes-card", "#stall-lanes-card",
   "#stall-table-card", "#stall-log-card", "#stall-checks-card"]
    .forEach((sel) => { s$(sel).hidden = false; });

  const cfg = stallResult.config;
  s$("#stall-clock-total").textContent = stallResult.max_ts + " ms";
  s$("#stall-clock").textContent = "0 ms";
  s$("#stall-progress").style.width = "0%";
  s$("#stall-cap-meter").textContent = `0/${cfg.buffer_cap}`;

  const selected = stallResult.streams.find((x) => x.sid === cfg.stall_stream);
  const other = stallResult.streams.find((x) => x.sid !== cfg.stall_stream);
  s$("#stall-overview").innerHTML = `
    <div class="metric">
      <b>停写流 ${selected.sid}（${selected.link}）</b>
      <span>停写区间 ${cfg.stall_start_ms}–${cfg.stall_end_ms}ms；期间不发新额度、不写盘</span>
    </div>
    <div class="metric">
      <b>另一路：流 ${other.sid}（${other.link}）</b>
      <span>额度、报文、写盘均照常；完成于 ${other.finish_ms ?? "—"}ms</span>
    </div>
    <div class="metric">
      <b>缓冲峰值 ${stallResult.buffer.peak}/${cfg.buffer_cap}</b>
      <span>两路均未完成时各路 ≤ ${cfg.active_fair_cap}；一路完成后可用满 ${cfg.buffer_cap}</span>
    </div>
    <div class="metric">
      <b>流1写完 ${stallResult.streams[0].finish_ms ?? "—"}ms / 流2写完 ${stallResult.streams[1].finish_ms ?? "—"}ms</b>
      <span>最终均按编号写盘，每包一次</span>
    </div>`;

  // 四个槽位
  const slots = s$("#stall-slots");
  slots.innerHTML = "";
  for (let i = 0; i < cfg.buffer_cap; i += 1) {
    const box = document.createElement("div");
    box.className = "slot empty";
    box.textContent = "空位";
    slots.appendChild(box);
  }

  // 泳道：每条流只有其原来的一条链路
  const lanes = s$("#stall-lanes");
  lanes.innerHTML = "";
  stallResult.streams.forEach((st) => {
    const block = document.createElement("div");
    block.className = "stall-stream-block";
    block.innerHTML = `
      <h3>流 ${st.sid} · 原链路 ${st.link} · 共 ${st.packet_count} 包</h3>
      <div class="stall-lane-grid">
        <div class="endpoint sender-end">发送端<br><small>收到额度后发包</small></div>
        <div class="lane-track ${st.link.toLowerCase()} stall-track" id="stall-track-${st.sid}"></div>
        <div class="endpoint receiver-end">接收端<br><small>共享缓冲 / 写盘</small></div>
      </div>`;
    lanes.appendChild(block);
  });

  // 写盘时间区
  const writes = s$("#stall-write-timelines");
  writes.innerHTML = "";
  stallResult.streams.forEach((st) => {
    const box = document.createElement("div");
    box.className = "write-stream";
    box.innerHTML = `
      <h3>流 ${st.sid}（${st.link}）写盘顺序
        <span class="write-count" id="stall-write-count-${st.sid}">0/${st.packet_count}</span>
      </h3>
      <div class="write-chips" id="stall-write-chips-${st.sid}"></div>`;
    writes.appendChild(box);
  });

  renderStallChecks();
  renderStallPacketTable();
  renderStallBufferChart();
  s$("#stall-log").innerHTML = "";
  renderStallBuffer();
}

function renderStallChecks() {
  const ul = s$("#stall-checks");
  ul.innerHTML = "";
  stallResult.checks.forEach((c) => {
    const li = document.createElement("li");
    li.className = c.ok ? "ok" : "fail";
    li.innerHTML = `<span class="mark">${c.ok ? "✔" : "✖"}</span>${c.name}
      <span class="detail">${c.detail}</span>`;
    ul.appendChild(li);
  });
}

function renderStallPacketTable() {
  const tbody = s$("#stall-packet-table tbody");
  tbody.innerHTML = "";
  stallResult.packets.forEach((p) => {
    const tr = document.createElement("tr");
    const cells = [
      `流${p.stream}`, `#${p.seq}`, p.link,
      p.credit_send_ts ?? "—", p.credit_arrive_ts ?? "—",
      p.send_ts ?? "—", p.arrive_ts ?? "—", p.write_ts ?? "—",
      p.slot_held_ms === null ? "—" : `${p.slot_held_ms} ms`,
    ];
    cells.forEach((text, i) => {
      const td = document.createElement("td");
      td.textContent = i >= 3 && i <= 7 && typeof text === "number" ? `${text} ms` : text;
      if (i === 2) td.className = String(text).toLowerCase();
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  });
}

// ------------------------------------------------------------ 播放
function stallCurrentVirtual() {
  if (!stallResult) return 0;
  if (sSpeed === 0) return stallResult.max_ts;
  return Math.min(
    stallResult.max_ts,
    sStartVirt + (performance.now() - sStartWall) * sSpeed,
  );
}

function stallPlay() {
  sStartWall = performance.now();
  sStartVirt = 0;
  cancelAnimationFrame(sRafId);
  if (sSpeed === 0) {
    stallSeek(stallResult.max_ts);
    return;
  }
  stallPlayLoop();
}

function stallPlayLoop() {
  const loop = () => {
    const now = stallCurrentVirtual();
    stallSeek(now);
    if (now < stallResult.max_ts) {
      sRafId = requestAnimationFrame(loop);
    }
  };
  sRafId = requestAnimationFrame(loop);
}

function stallSeek(nowMs) {
  while (
    sEvIndex < stallResult.timeline.length
    && stallResult.timeline[sEvIndex].ts <= nowMs
  ) {
    applyStallEvent(stallResult.timeline[sEvIndex]);
    sEvIndex += 1;
  }
  renderStallMotion(nowMs);
  renderStallBuffer();
  renderStallMeters(nowMs);
}

function stallKey(ev) {
  return `${ev.stream}-${ev.seq}`;
}

// ------------------------------------------------------------ 事件状态
function applyStallEvent(ev) {
  const key = stallKey(ev);

  switch (ev.type) {
    case "credit_send":
      activeSlots.set(key, { stream: ev.stream, seq: ev.seq, stage: "credit" });
      creditMarkers.set(key, {
        stream: ev.stream,
        seq: ev.seq,
        link: ev.link,
        sendMs: ev.ts,
        arriveMs: ev.arrive_ms,
        state: "flight",
        el: null,
      });
      break;

    case "credit_arrive": {
      const slot = activeSlots.get(key);
      if (slot) slot.stage = "ready";
      const marker = creditMarkers.get(key);
      if (marker) marker.state = "ready";
      break;
    }

    case "send": {
      const slot = activeSlots.get(key);
      if (slot) slot.stage = "packet";
      const credit = creditMarkers.get(key);
      if (credit) credit.state = "used";
      packetMarkers.set(key, {
        stream: ev.stream,
        seq: ev.seq,
        link: ev.link,
        sendMs: ev.ts,
        arriveMs: ev.arrive_ms,
        state: "flight",
        el: null,
      });
      break;
    }

    case "packet_arrive": {
      const slot = activeSlots.get(key);
      if (slot) slot.stage = "waiting";
      const pkt = packetMarkers.get(key);
      if (pkt) pkt.state = "waiting";
      break;
    }

    case "write_done": {
      activeSlots.delete(key);
      const pkt = packetMarkers.get(key);
      if (pkt) pkt.state = "written";
      addWriteChip(ev);
      break;
    }

    default:
      break;
  }

  addStallLogRow(ev);
}

function addWriteChip(ev) {
  const box = s$(`#stall-write-chips-${ev.stream}`);
  if (box && !box.querySelector(`[data-seq="${ev.seq}"]`)) {
    const chip = document.createElement("span");
    chip.className = `write-chip show ${ev.link.toLowerCase()}`;
    chip.dataset.seq = String(ev.seq);
    chip.innerHTML = `<b>#${ev.seq}</b><small>${ev.ts} ms</small>`;
    box.appendChild(chip);
  }
  const count = s$(`#stall-write-count-${ev.stream}`);
  if (count) {
    const used = box ? box.querySelectorAll(".write-chip").length : 0;
    const total = stallResult.streams.find((x) => x.sid === ev.stream).packet_count;
    count.textContent = `${used}/${total}`;
  }
}

function addStallLogRow(ev) {
  const log = s$("#stall-log");
  if (!log) return;
  const row = document.createElement("div");
  row.className = `log-row stall-event-${ev.type}`;
  const who = ev.stream ? `流${ev.stream} ` : "";
  let msg = STALL_TYPE_TEXT[ev.type] || ev.type;

  if (ev.type === "credit_send") {
    msg += ` #${ev.seq}（${ev.link}），通知预计 ${ev.arrive_ms}ms 到发送端；发放后占用 ${ev.buffer_used_after}/${S_CAP} 位`;
  } else if (ev.type === "credit_arrive" || ev.type === "packet_arrive") {
    msg += ` #${ev.seq}（${ev.link}）`;
  } else if (ev.type === "send") {
    msg += ` #${ev.seq}（${ev.link}），报文预计 ${ev.arrive_ms}ms 到接收端`;
  } else if (ev.type === "write_done") {
    msg += ` #${ev.seq}：额度 ${ev.credit_send_ts}ms 发出，${ev.ts}ms 写盘完成，占槽 ${ev.slot_held_ms}ms`;
  } else if (ev.type === "write_stall_start") {
    msg += `：${who}恢复时刻 ${ev.resume_ms}ms；停写期间不发新额度，已发额度继续有效`;
  } else if (ev.type === "write_resume") {
    msg += `：${who}恢复按编号写盘，并按空槽发放新额度`;
  } else if (ev.type === "stream_done") {
    msg += `：共 ${ev.written} 包全部写完`;
  }

  row.innerHTML = `<span class="t">${ev.ts}ms</span><span>${msg}</span>`;
  log.appendChild(row);
  log.scrollTop = log.scrollHeight;
}

// ------------------------------------------------------------ 动画渲染
function ensureMarkerEl(marker, kind) {
  const track = s$(`#stall-track-${marker.stream}`);
  if (!track) return null;
  if (!marker.el || !marker.el.isConnected) {
    const el = document.createElement("div");
    el.dataset.kind = kind;
    if (kind === "credit") {
      el.className = `credit-marker ${marker.link.toLowerCase()}`;
      el.innerHTML = `<span>${marker.seq}</span>`;
      el.title = `流${marker.stream} #${marker.seq} 额度通知`;
    } else {
      el.className = `pkt stall-pkt ${marker.link.toLowerCase()}`;
      el.textContent = marker.seq;
      el.title = `流${marker.stream} #${marker.seq} 报文`;
    }
    track.appendChild(el);
    marker.el = el;
  }
  return marker.el;
}

function travelLeft(ratio) {
  const r = Math.max(0, Math.min(1, ratio));
  return `calc(4px + ${r} * (100% - 30px))`;
}

function renderStallMotion(nowMs) {
  // 给在发送端排队的已到额度一个稳定横向序号。
  const readyCredits = [...creditMarkers.values()]
    .filter((m) => m.state === "ready")
    .sort((a, b) => a.stream - b.stream || a.seq - b.seq);
  const readyIndex = new Map(
    readyCredits.map((m, i) => [`${m.stream}-${m.seq}`, i % 4]),
  );

  creditMarkers.forEach((m) => {
    const el = ensureMarkerEl(m, "credit");
    if (!el) return;
    el.className = `credit-marker ${m.link.toLowerCase()}`;
    if (m.state === "used") el.classList.add("used");
    if (m.state === "ready") el.classList.add("ready");

    if (m.state === "flight") {
      const ratio = (nowMs - m.sendMs) / Math.max(1, m.arriveMs - m.sendMs);
      el.style.left = travelLeft(1 - ratio);
      el.style.top = "5px";
      el.style.opacity = "1";
    } else {
      const idx = readyIndex.get(`${m.stream}-${m.seq}`) || 0;
      el.style.left = `calc(4px + ${idx * 31}px)`;
      el.style.top = "5px";
      el.style.opacity = m.state === "used" ? ".18" : "1";
    }
  });

  const waitingPackets = [...packetMarkers.values()]
    .filter((m) => m.state === "waiting")
    .sort((a, b) => a.stream - b.stream || a.seq - b.seq);
  const waitingIndex = new Map();
  const perStream = { 1: 0, 2: 0 };
  waitingPackets.forEach((m) => {
    waitingIndex.set(`${m.stream}-${m.seq}`, perStream[m.stream] % 3);
    perStream[m.stream] += 1;
  });

  packetMarkers.forEach((m) => {
    const el = ensureMarkerEl(m, "packet");
    if (!el) return;
    el.className = `pkt stall-pkt ${m.link.toLowerCase()}`;
    let ratio = 1;
    if (m.state === "flight") {
      ratio = (nowMs - m.sendMs) / Math.max(1, m.arriveMs - m.sendMs);
    }
    el.style.left = travelLeft(ratio);
    el.style.top = "43px";

    if (m.state === "waiting") {
      const idx = waitingIndex.get(`${m.stream}-${m.seq}`) || 0;
      el.classList.add("waiting");
      el.style.top = `${43 + idx * 7}px`;
    } else if (m.state === "written") {
      el.classList.add("written");
      el.style.opacity = ".5";
    }
  });
}

function renderStallBufferChart() {
  const chart = s$("#stall-buffer-chart");
  const endLabel = s$("#buffer-chart-end");
  if (!chart) return;
  chart.innerHTML = "";
  if (endLabel) endLabel.textContent = `${stallResult.max_ts}ms`;

  stallResult.buffer_samples.forEach((sample) => {
    const col = document.createElement("div");
    col.className = "buffer-col";
    if (sample.stalled_stream !== null && sample.stalled_stream !== undefined) {
      col.classList.add("stall-tick");
    }
    col.title = `${sample.ts}ms：占用 ${sample.used}/4；流1=${sample.by_stream[1]}，流2=${sample.by_stream[2]}`;

    const seg2 = document.createElement("i");
    seg2.className = "buffer-seg stream-2";
    seg2.style.height = `${sample.by_stream[2] * 25}%`;
    const seg1 = document.createElement("i");
    seg1.className = "buffer-seg stream-1";
    seg1.style.height = `${sample.by_stream[1] * 25}%`;
    col.appendChild(seg2);
    col.appendChild(seg1);
    chart.appendChild(col);
  });
}

function renderStallBuffer() {
  const cap = stallResult.config.buffer_cap;
  const slotsEl = s$("#stall-slots");
  if (!slotsEl || slotsEl.children.length !== cap) return;

  const entries = [...activeSlots.entries()];
  const byStream = { 1: 0, 2: 0 };

  for (let i = 0; i < cap; i += 1) {
    const box = slotsEl.children[i];
    const entry = entries[i];
    if (!entry) {
      box.className = "slot empty";
      box.innerHTML = "<b>空位</b><span>可预留给新额度</span>";
      continue;
    }
    const [key, slot] = entry;
    byStream[slot.stream] += 1;
    box.className = `slot occupied stream-${slot.stream} stage-${slot.stage}`;
    box.innerHTML = `<b>S${slot.stream} #${slot.seq}</b>
      <span>${SLOT_STAGE_TEXT[slot.stage] || slot.stage}</span>
      <small>${key}</small>`;
  }

  s$("#stall-cap-meter").textContent = `${entries.length}/${cap}`;
  s$("#stall-cap-meter").style.color = entries.length >= cap ? "var(--bad)" : "";
  const fill = s$("#stall-buffer-fill");
  if (fill) fill.style.width = `${(entries.length / cap) * 100}%`;

  const fairness = s$("#stall-fairness");
  if (fairness) {
    fairness.textContent =
      `当前占用：流1 ${byStream[1]} 位、流2 ${byStream[2]} 位，共 ${entries.length}/${cap}。`
      + "两路均未写完时另一路至少保留 1 个周转位；一路写完后，剩余流最多可用 4 位。";
  }
}

function renderStallMeters(nowMs) {
  const cfg = stallResult.config;
  s$("#stall-clock").textContent = `${Math.round(nowMs)} ms`;
  s$("#stall-progress").style.width =
    `${(100 * nowMs / Math.max(1, stallResult.max_ts))}%`;

  const status = s$("#stall-status");
  if (nowMs < cfg.stall_start_ms) {
    status.textContent = `正常发放额度/写盘；${cfg.stall_start_ms - Math.round(nowMs)}ms 后流${cfg.stall_stream} 停写`;
    status.style.color = "var(--held)";
  } else if (nowMs < cfg.stall_end_ms) {
    status.textContent = `流${cfg.stall_stream} 停写中：不发新额度、不写盘；另一路照常`;
    status.style.color = "var(--bad)";
  } else {
    status.textContent = `流${cfg.stall_stream} 已于 ${cfg.stall_end_ms}ms 恢复写盘/额度`;
    status.style.color = "var(--ok)";
  }
}
