"""把振弦应变数据生成为一个自包含的交互式 HTML 图表。

用法：
    python 生成交互图表.py 数据.txt [-o 输出.html]

特性：起止时间选择、通道开关、时间窗快捷按钮、滚轮缩放/拖拽平移、
鼠标悬停标注线同时给出该时刻的频率与温度、点击可钉住标注。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

import 振弦应变解析 as vz

HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>振弦式应变传感器 · 交互时程图</title>
<style>
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 18px 22px 26px;
    font-family: "Microsoft YaHei", "PingFang SC", system-ui, sans-serif;
    color: #1f2d3d; background: #fff;
  }
  h1 { font-size: 20px; margin: 0 0 4px; font-weight: 600; }
  .sub { color: #6b7a8c; font-size: 12.5px; margin-bottom: 14px; }
  .bar { display: flex; flex-wrap: wrap; gap: 10px 16px; align-items: center; margin-bottom: 12px; }
  .grp { display: flex; align-items: center; gap: 6px; font-size: 13px; color: #445; }
  input[type="datetime-local"] {
    font: inherit; font-size: 12.5px; padding: 4px 7px; border: 1px solid #d5dbe3;
    border-radius: 6px; color: #1f2d3d; background: #fff;
  }
  button {
    font: inherit; font-size: 12.5px; padding: 4px 10px; border: 1px solid #d5dbe3;
    background: #fff; border-radius: 6px; cursor: pointer; color: #33475b;
  }
  button:hover { border-color: #8fb3d9; color: #17558f; }
  button.on { background: #eaf3fb; border-color: #8fb3d9; color: #17558f; }
  .chip { display: inline-flex; align-items: center; gap: 5px; cursor: pointer;
          padding: 3px 9px; border: 1px solid #dfe5ec; border-radius: 20px; font-size: 12.5px; }
  .chip input { accent-color: #1F4E78; }
  .chip .dot { width: 9px; height: 9px; border-radius: 50%; display: inline-block; }
  .wrap { position: relative; margin-top: 6px; }
  canvas { display: block; width: 100%; height: 480px; }
  .tip {
    position: absolute; pointer-events: none; opacity: 0;
    background: #fff; border: 1px solid #e2e8f0; border-radius: 8px;
    box-shadow: 0 6px 18px rgba(15, 40, 70, .12); padding: 9px 11px; font-size: 12.5px;
    min-width: 176px; z-index: 5; white-space: nowrap;
  }
  .tip .t { color: #6b7a8c; font-size: 12px; margin-bottom: 6px; }
  .tip .row { display: flex; align-items: center; gap: 7px; line-height: 1.7; }
  .tip .row .dot { width: 8px; height: 8px; border-radius: 50%; }
  .tip .row .k { color: #5b6b7d; }
  .tip .row .v { margin-left: auto; font-weight: 600; font-variant-numeric: tabular-nums; }
  .tip .sep { height: 1px; background: #eef2f6; margin: 5px 0; }
  .hint { color: #8b98a8; font-size: 12px; margin-top: 10px; }
</style>
</head>
<body>
<h1>振弦式应变传感器 · 交互时程图</h1>
<div class="sub" id="meta"></div>

<div class="bar">
  <div class="grp">起始 <input type="datetime-local" id="start" step="1"></div>
  <div class="grp">结束 <input type="datetime-local" id="end" step="1"></div>
  <div class="grp" id="presets"></div>
  <div class="grp"><button id="reset">重置</button></div>
</div>

<div class="bar">
  <div class="grp">频率：<span id="fchips"></span></div>
  <div class="grp">温度：<span id="tchips"></span></div>
</div>

<div class="wrap">
  <canvas id="cv"></canvas>
  <div class="tip" id="tip"></div>
</div>
<div class="hint">滚轮缩放时间轴 · 拖动平移 · 单击钉住/取消标注线 · 双击恢复全程</div>

<script>
const RAW = __DATA__;
const META = __META__;

const CH_COLORS = ["#1F4E78", "#C00000", "#548235", "#BF8F00"];
const TEMP_COLOR = "#A9C6A2";
const CH_TEMP   = [TEMP_COLOR, TEMP_COLOR, TEMP_COLOR, TEMP_COLOR];
const CH_NAMES  = ["CH1", "CH2", "CH3", "CH4"];

const isVal = v => v != null && v !== -1;
const data = {
  t: RAW.t.map(s => new Date(s).getTime()),
  f: RAW.f, p: RAW.p
};
const T0 = data.t[0], T1 = data.t[data.t.length - 1];

const state = {
  start: T0, end: T1,
  showF: [true, true, true, true],
  showP: [true, false, false, false],   // 温度默认只画 CH1，避免四条同色线互相缠绕
  hover: null, pinned: null
};

const cv = document.getElementById("cv");
const ctx = cv.getContext("2d");
const tip = document.getElementById("tip");
const PAD = { l: 76, r: 88, t: 18, b: 46 };

/* ---------- 工具 ---------- */
function fmtTime(ms, withSec) {
  const d = new Date(ms), p = n => String(n).padStart(2, "0");
  const s = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  return withSec ? `${s}:${p(d.getSeconds())}` : s;
}
function pad2(n) { return String(n).padStart(2, "0"); }
function toLocalInput(ms) {
  const d = new Date(ms);
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}T${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
}
function niceNum(range, round) {
  const exp = Math.floor(Math.log10(range));
  const f = range / Math.pow(10, exp);
  let nf;
  if (round) nf = f < 1.5 ? 1 : f < 3 ? 2 : f < 7 ? 5 : 10;
  else nf = f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10;
  return nf * Math.pow(10, exp);
}
function ticks(lo, hi, count) {
  const step = niceNum((hi - lo) / Math.max(1, count), true);
  const first = Math.ceil(lo / step) * step;
  const out = [];
  for (let v = first; v <= hi + step * 1e-6; v += step) out.push(v);
  return { step, vals: out, lo: Math.floor(lo / step) * step, hi: Math.ceil(hi / step) * step };
}
const TIME_STEPS = [1e3, 5e3, 15e3, 3e4, 6e4, 3e5, 9e5, 18e5, 36e5, 108e5, 216e5, 432e5,
                    864e5, 2 * 864e5, 7 * 864e5, 14 * 864e5];
function timeTicks(lo, hi, maxTicks) {
  for (const s of TIME_STEPS) if ((hi - lo) / s <= maxTicks) return s;
  return TIME_STEPS[TIME_STEPS.length - 1];
}

/* ---------- 视图 ---------- */
function visibleIdx() {
  const idx = [];
  for (let i = 0; i < data.t.length; i++) {
    if (data.t[i] >= state.start && data.t[i] <= state.end) idx.push(i);
  }
  return idx;
}
let scale = { x: null, fy: null, py: null };

function computeScales() {
  const W = cv.clientWidth, H = cv.clientHeight;
  const x0 = PAD.l, x1 = W - PAD.r, y0 = PAD.t, y1 = H - PAD.b;
  const sx = ms => x0 + (ms - state.start) / Math.max(1, state.end - state.start) * (x1 - x0);

  let fmin = Infinity, fmax = -Infinity, pmin = Infinity, pmax = -Infinity;
  for (let i = 0; i < data.t.length; i++) {
    if (data.t[i] < state.start || data.t[i] > state.end) continue;
    for (let c = 0; c < 4; c++) {
      if (state.showF[c] && isVal(data.f[c][i])) {
        fmin = Math.min(fmin, data.f[c][i]); fmax = Math.max(fmax, data.f[c][i]);
      }
      if (state.showP[c] && isVal(data.p[c][i])) {
        pmin = Math.min(pmin, data.p[c][i]); pmax = Math.max(pmax, data.p[c][i]);
      }
    }
  }
  if (!isFinite(fmin)) { fmin = 0; fmax = 1; }
  if (!isFinite(pmin)) { pmin = 0; pmax = 1; }
  // 振幅太小时给一个最小跨度，否则 1 个计数的抖动会占满整个高度
  const fMin = Math.min(fmin, fmax - 200), fMax = Math.max(fmax, fMin + 200);
  const pMin = Math.min(pmin, pmax - 1.0), pMax = Math.max(pmax, pMin + 1.0);

  const ft = ticks(fMin, fMax, 6), pt = ticks(pMin, pMax, 6);
  const fscale = v => y1 - (v - ft.lo) / (ft.hi - ft.lo) * (y1 - y0);
  const pscale = v => y1 - (v - pt.lo) / (pt.hi - pt.lo) * (y1 - y0);
  scale = { x: sx, fy: fscale, py: pscale, ft, pt, x0, x1, y0, y1, W, H };
}

/* ---------- 绘制 ---------- */
function draw() {
  const dpr = window.devicePixelRatio || 1;
  const W = cv.clientWidth, H = cv.clientHeight;
  if (cv.width !== W * dpr || cv.height !== H * dpr) {
    cv.width = W * dpr; cv.height = H * dpr;
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, W, H);
  computeScales();
  const { x, fy, py, ft, pt, x0, x1, y0, y1 } = scale;

  // 网格 + 纵轴刻度
  ctx.font = "11.5px 'Microsoft YaHei', sans-serif";
  ctx.textBaseline = "middle";
  ctx.strokeStyle = "#EDF1F6"; ctx.lineWidth = 1;
  ctx.fillStyle = "#7b8794";
  ctx.textAlign = "right";
  for (const v of ft.vals) {
    const yy = Math.round(fy(v)) + 0.5;
    ctx.beginPath(); ctx.moveTo(x0, yy); ctx.lineTo(x1, yy); ctx.stroke();
    ctx.fillText(v.toLocaleString(), x0 - 9, yy);
  }
  ctx.textAlign = "left"; ctx.fillStyle = "#9aa6b4";
  const pdec = pt.step >= 1 ? 0 : pt.step >= 0.1 ? 1 : 2;
  for (const v of pt.vals) ctx.fillText(v.toFixed(pdec), x1 + 9, py(v));

  // 坐标轴标签
  ctx.save();
  ctx.translate(20, (y0 + y1) / 2); ctx.rotate(-Math.PI / 2);
  ctx.textAlign = "center"; ctx.fillStyle = "#5b6b7d";
  ctx.fillText("频率 (计数, 0.1 Hz/计数)", 0, 0);
  ctx.restore();
  ctx.save();
  ctx.translate(W - 16, (y0 + y1) / 2); ctx.rotate(Math.PI / 2);
  ctx.textAlign = "center"; ctx.fillStyle = "#5b6b7d";
  ctx.fillText("温度 (℃)", 0, 0);
  ctx.restore();

  // 时间轴
  const step = timeTicks(state.start, state.end, Math.max(3, Math.floor((x1 - x0) / 96)));
  const first = Math.ceil(state.start / step) * step;
  ctx.textAlign = "center"; ctx.fillStyle = "#7b8794";
  const bigRange = state.end - state.start > 864e5 * 1.5;
  for (let tt = first; tt <= state.end; tt += step) {
    const xx = Math.round(x(tt)) + 0.5;
    ctx.strokeStyle = "#F2F5F9";
    ctx.beginPath(); ctx.moveTo(xx, y0); ctx.lineTo(xx, y1); ctx.stroke();
    ctx.fillStyle = "#8695a6";
    const label = bigRange
      ? `${pad2(new Date(tt).getMonth() + 1)}-${pad2(new Date(tt).getDate())}`
      : fmtTime(tt).slice(11);
    ctx.fillText(label, xx, y1 + 16);
    if (bigRange && new Date(tt).getHours() === 0) {
      ctx.fillStyle = "#b9c4d0";
      ctx.fillText(`${new Date(tt).getMonth() + 1}月${new Date(tt).getDate()}日`, xx, y1 + 30);
    }
  }

  // 数据线（每 30 分钟以上的间断处断开）
  const GAP = 30 * 60 * 1000;
  const drawSeries = (vals, show, color, mapY, width) => {
    for (let c = 0; c < 4; c++) {
      if (!show[c]) continue;
      ctx.beginPath();
      let pen = false, prevT = null;
      for (let i = 0; i < data.t.length; i++) {
        const v = vals[c][i], tt = data.t[i];
        if (tt < state.start || tt > state.end || v === -1) { pen = false; prevT = null; continue; }
        if (v == null) continue;
        if (prevT != null && tt - prevT > GAP) pen = false;
        const px = x(tt), pyv = mapY(v);
        if (!pen) { ctx.moveTo(px, pyv); pen = true; } else ctx.lineTo(px, pyv);
        prevT = tt;
      }
      ctx.strokeStyle = color; ctx.lineWidth = width ?? 1.35;
      ctx.lineJoin = "round"; ctx.lineCap = "round";
      ctx.stroke();
    }
  };
  // 温度：统一绿色细线
  for (let c = 0; c < 4; c++) {
    if (!state.showP[c]) continue;
    ctx.beginPath();
    let pen = false, prevT = null;
    for (let i = 0; i < data.t.length; i++) {
      const v = data.p[c][i], tt = data.t[i];
      if (tt < state.start || tt > state.end || v === -1) { pen = false; prevT = null; continue; }
      if (v == null) continue;
      if (prevT != null && tt - prevT > GAP) pen = false;
      const px = x(tt), pyv = py(v);
      if (!pen) { ctx.moveTo(px, pyv); pen = true; } else ctx.lineTo(px, pyv);
      prevT = tt;
    }
    ctx.strokeStyle = TEMP_COLOR; ctx.lineWidth = 1.05; ctx.globalAlpha = 0.9;
    ctx.stroke(); ctx.globalAlpha = 1;
  }
  for (let c = 0; c < 4; c++) {
    if (!state.showF[c]) continue;
    ctx.beginPath();
    let pen = false, prevT = null;
    for (let i = 0; i < data.t.length; i++) {
      const v = data.f[c][i], tt = data.t[i];
      if (tt < state.start || tt > state.end || v === -1) { pen = false; prevT = null; continue; }
      if (v == null) continue;
      if (prevT != null && tt - prevT > GAP) pen = false;
      const px = x(tt), pyv = fy(v);
      if (!pen) { ctx.moveTo(px, pyv); pen = true; } else ctx.lineTo(px, pyv);
      prevT = tt;
    }
    ctx.strokeStyle = CH_COLORS[c]; ctx.lineWidth = 1.35; ctx.stroke();
  }

  // 标注线
  const mark = state.pinned != null ? state.pinned : state.hover;
  if (mark != null && data.t[mark] >= state.start && data.t[mark] <= state.end) {
    const px = x(data.t[mark]);
    ctx.save();
    ctx.setLineDash([4, 3]); ctx.strokeStyle = "#8fa3b8"; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(px, y0); ctx.lineTo(px, y1); ctx.stroke();
    ctx.restore();
    for (let c = 0; c < 4; c++) {
      if (state.showF[c] && isVal(data.f[c][mark])) {
        ctx.beginPath(); ctx.arc(px, fy(data.f[c][mark]), 3.4, 0, 7);
        ctx.fillStyle = "#fff"; ctx.fill();
        ctx.strokeStyle = CH_COLORS[c]; ctx.lineWidth = 1.7; ctx.stroke();
      }
      if (state.showP[c] && isVal(data.p[c][mark])) {
        ctx.beginPath(); ctx.arc(px, py(data.p[c][mark]), 3.4, 0, 7);
        ctx.fillStyle = "#fff"; ctx.fill();
        ctx.strokeStyle = CH_TEMP[c]; ctx.lineWidth = 1.7; ctx.stroke();
      }
    }
    renderTip(mark, px);
  } else {
    tip.style.opacity = 0;
  }
}

function renderTip(i, px) {
  const rows = [];
  // 标注线一律给出全部通道的读数：即使某条线被隐藏，也能查到该时刻的原始值
  for (let c = 0; c < 4; c++) {
    if (!isVal(data.f[c][i])) continue;
    const dim = state.showF[c] ? "" : "opacity:.42";
    rows.push(`<div class="row" style="${dim}"><span class="dot" style="background:${CH_COLORS[c]}"></span>
      <span class="k">频率 ${CH_NAMES[c]}</span><span class="v">${data.f[c][i].toLocaleString()}</span></div>`);
  }
  rows.push('<div class="sep"></div>');
  for (let c = 0; c < 4; c++) {
    if (!isVal(data.p[c][i])) continue;
    const dim = state.showP[c] ? "" : "opacity:.42";
    rows.push(`<div class="row" style="${dim}"><span class="dot" style="background:${TEMP_COLOR}"></span>
      <span class="k">温度 ${CH_NAMES[c]}</span><span class="v">${data.p[c][i].toFixed(2)} ℃</span></div>`);
  }
  tip.innerHTML = `<div class="t">${fmtTime(data.t[i], true)}</div>` + rows.join("");
  tip.style.opacity = 1;
  const w = tip.offsetWidth, h = tip.offsetHeight;
  const box = cv.getBoundingClientRect();
  let left = px + 14;
  if (left + w > box.width - 6) left = px - w - 14;
  let top = Math.max(6, Math.min(box.height - h - 6, 40));
  tip.style.left = left + "px";
  tip.style.top = top + "px";
}

/* ---------- 交互 ---------- */
function idxAt(clientX) {
  const box = cv.getBoundingClientRect();
  const px = clientX - box.left;
  const ms = state.start + (px - PAD.l) / Math.max(1, box.width - PAD.l - PAD.r) * (state.end - state.start);
  let lo = 0, hi = data.t.length - 1, best = 0, bestD = Infinity;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const d = Math.abs(data.t[mid] - ms);
    if (d < bestD) { bestD = d; best = mid; }
    if (data.t[mid] < ms) lo = mid + 1; else hi = mid - 1;
  }
  return best;
}
cv.addEventListener("mousemove", e => {
  if (dragging) {
    const box = cv.getBoundingClientRect();
    const dx = (e.clientX - dragX) / Math.max(1, box.width - PAD.l - PAD.r) * (dragEnd - dragStart);
    state.start = dragStart - dx; state.end = dragEnd - dx;
    clampView(); syncInputs(); draw(); return;
  }
  state.hover = idxAt(e.clientX); draw();
});
cv.addEventListener("mouseleave", () => { state.hover = null; draw(); });
cv.addEventListener("click", e => {
  const i = idxAt(e.clientX);
  state.pinned = (state.pinned === i) ? null : i;
  draw();
});
cv.addEventListener("dblclick", () => { state.start = T0; state.end = T1; syncInputs(); draw(); });
cv.addEventListener("wheel", e => {
  e.preventDefault();
  const box = cv.getBoundingClientRect();
  const px = Math.min(Math.max(e.clientX - box.left, PAD.l), box.width - PAD.r);
  const ratio = (px - PAD.l) / Math.max(1, box.width - PAD.l - PAD.r);
  const anchor = state.start + ratio * (state.end - state.start);
  const k = e.deltaY > 0 ? 1.18 : 1 / 1.18;
  const span = Math.min(Math.max((state.end - state.start) * k, 60e3), T1 - T0);
  state.start = anchor - ratio * span;
  state.end = state.start + span;
  clampView(); syncInputs(); draw();
}, { passive: false });

let dragging = false, dragX = 0, dragStart = 0, dragEnd = 0;
cv.addEventListener("mousedown", e => {
  dragging = true; dragX = e.clientX; dragStart = state.start; dragEnd = state.end;
  cv.style.cursor = "grabbing";
});
window.addEventListener("mouseup", () => { dragging = false; cv.style.cursor = "crosshair"; });

function clampView() {
  const minSpan = 60e3;
  if (state.end - state.start < minSpan) state.end = state.start + minSpan;
  if (state.start < T0) { const s = state.end - state.start; state.start = T0; state.end = T0 + s; }
  if (state.end > T1) { const s = state.end - state.start; state.end = T1; state.start = T1 - s; }
  if (state.start < T0) state.start = T0;
}

/* ---------- 控件 ---------- */
const startEl = document.getElementById("start"), endEl = document.getElementById("end");
function syncInputs() {
  startEl.value = toLocalInput(state.start);
  endEl.value = toLocalInput(state.end);
}
startEl.addEventListener("change", () => {
  const v = new Date(startEl.value).getTime();
  if (isFinite(v) && v < state.end) { state.start = v; clampView(); syncInputs(); draw(); }
});
endEl.addEventListener("change", () => {
  const v = new Date(endEl.value).getTime();
  if (isFinite(v) && v > state.start) { state.end = v; clampView(); syncInputs(); draw(); }
});

const PRESETS = [["1 小时", 36e5], ["3 小时", 108e5], ["12 小时", 432e5],
                 ["1 天", 864e5], ["3 天", 3 * 864e5], ["7 天", 7 * 864e5]];
const presetBox = document.getElementById("presets");
const allBtn = document.createElement("button");
allBtn.textContent = "全部";
allBtn.onclick = () => { state.start = T0; state.end = T1; markPreset(allBtn); syncInputs(); draw(); };
presetBox.appendChild(allBtn);
let presetBtns = [allBtn];
for (const [label, span] of PRESETS) {
  const b = document.createElement("button");
  b.textContent = label;
  b.onclick = () => {
    state.end = T1;
    state.start = Math.max(T0, T1 - span);
    markPreset(b); syncInputs(); draw();
  };
  presetBox.appendChild(b); presetBtns.push(b);
}
function markPreset(active) { presetBtns.forEach(b => b.classList.toggle("on", b === active)); }

function buildChips(box, show, colors, prefix) {
  CH_NAMES.forEach((name, c) => {
    const lab = document.createElement("label");
    lab.className = "chip";
    lab.innerHTML = `<input type="checkbox" ${show[c] ? "checked" : ""}>
      <span class="dot" style="background:${colors[c]}"></span>${name}`;
    lab.querySelector("input").onchange = e => { show[c] = e.target.checked; draw(); };
    box.appendChild(lab);
  });
}
buildChips(document.getElementById("fchips"), state.showF, CH_COLORS);
buildChips(document.getElementById("tchips"), state.showP, CH_TEMP);

document.getElementById("reset").onclick = () => {
  state.start = T0; state.end = T1; state.pinned = null;
  state.showF = [true, true, true, true]; state.showP = [true, true, true, true];
  document.querySelectorAll(".chip input").forEach((el, i) => { el.checked = true; });
  markPreset(allBtn); syncInputs(); draw();
};

document.getElementById("meta").textContent =
  `${META.file} ｜ 设备 ${META.device} ｜ ${META.n.toLocaleString()} 条 ｜ ` +
  `${fmtTime(T0)} — ${fmtTime(T1)} ｜ 批内 ${META.dt} s，批间 ${META.gap} s`;

syncInputs();
window.addEventListener("resize", draw);

// 支持 ?pin=2026-11-10T09:15:00 直接钉住某时刻（方便出图/核对）
// 支持 ?from=...&to=... 预设观察窗口
const qs = new URLSearchParams(location.search);
const fromParam = qs.get("from"), toParam = qs.get("to");
if (fromParam && toParam) {
  const a = new Date(fromParam).getTime(), b = new Date(toParam).getTime();
  if (isFinite(a) && isFinite(b) && b > a) { state.start = a; state.end = b; clampView(); }
}
const pinParam = qs.get("pin");
if (pinParam) {
  const target = new Date(pinParam).getTime();
  if (isFinite(target)) {
    let best = 0, bd = Infinity;
    data.t.forEach((t, i) => { const d = Math.abs(t - target); if (d < bd) { bd = d; best = i; } });
    state.pinned = best;
  }
}
syncInputs();
draw();
</script>
</body>
</html>
"""


def build(path: Path, out: Path) -> None:
    values = vz.read_hex_file(path)
    block_len = vz.detect_block_len(values)
    if block_len == vz.PACKET_LEN:
        df, meta = vz.parse_packet_source(path, values, block_len)
    else:
        df, meta = vz.parse_source(path)

    df = df.sort_values("ts").reset_index(drop=True)
    t = [f"{x:%Y-%m-%dT%H:%M:%S}.{x.microsecond // 1000:03d}" for x in df.ts]

    def col(kind: str, ch: str) -> list:
        s = df[f"{kind}_{ch}"].astype(float).to_numpy()
        fill = df["Filler"].to_numpy()
        out = []
        for v, is_fill in zip(s, fill):
            if not np.isfinite(v):
                # 0x45 填充帧用 None（跳过、曲线相连），真正的缺测用 -1（断开折线）
                out.append(None if is_fill else -1)
            elif kind == "Freq" and v < vz.MIN_FREQ:
                out.append(-1)
            elif kind == "Temp" and v == 0:
                out.append(-1)
            else:
                out.append(round(float(v), 2))
        return out

    payload = {
        "t": t,
        "f": [col("Freq", ch) for ch in vz.CHANNELS],
        "p": [col("Temp", ch) for ch in vz.CHANNELS],
    }
    intervals = df["Interval"].dropna() if "Interval" in df else None
    dt_txt = f"{intervals.median():.1f}" if intervals is not None and len(intervals) else "—"
    gap_txt = "1800"

    info = {
        "file": path.name,
        "device": meta.get("device", "?"),
        "n": len(df),
        "dt": dt_txt,
        "gap": gap_txt,
    }

    html = (HTML
            .replace("__DATA__", json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            .replace("__META__", json.dumps(info, ensure_ascii=False)))
    out.write_text(html, encoding="utf-8")
    print(f"✓ {out}（{out.stat().st_size / 1024:.0f} KB，{len(df):,} 条）")


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass
    ap = argparse.ArgumentParser(description="生成自包含的交互式时程图 HTML")
    ap.add_argument("input", help="十六进制文本数据文件")
    ap.add_argument("-o", "--out", default=None, help="输出 html 路径")
    args = ap.parse_args()
    src = Path(args.input)
    out = Path(args.out) if args.out else src.with_name(src.stem + "交互图.html")
    build(src, out)


if __name__ == "__main__":
    main()
