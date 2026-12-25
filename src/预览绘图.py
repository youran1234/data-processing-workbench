"""把工作簿「绘图数据」表渲染成 PNG 时程曲线预览（不依赖 matplotlib）。"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
from pathlib import Path

from openpyxl import load_workbook
from PIL import Image, ImageDraw, ImageFont

FONT = "C:/Windows/Fonts/msyh.ttc"
CH_COLORS = {"CH1": (31, 78, 120), "CH2": (192, 0, 0), "CH3": (84, 130, 53), "CH4": (191, 143, 0)}
GRID = (226, 232, 238)
AXIS = (120, 130, 140)
TEXT = (40, 45, 50)
MUTED = (110, 118, 126)


def font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(FONT, size)


def nice_ticks(lo: float, hi: float, n: int = 5) -> list[float]:
    if hi <= lo:
        hi = lo + 1
    span = hi - lo
    raw = span / n
    mag = 10 ** int(f"{raw:e}".split("e")[1])
    step = mag
    for m in (1, 2, 2.5, 5, 10):
        step = m * mag
        if span / step <= n + 1:
            break
    start = (lo // step) * step
    ticks = []
    v = start
    while v <= hi + step * 0.5:
        ticks.append(round(v, 6))
        v += step
    return ticks


def load_series(xlsx: Path):
    wb = load_workbook(xlsx, data_only=True)
    ws = wb["绘图数据"]
    times, freq, temp = [], {ch: [] for ch in CH_COLORS}, {ch: [] for ch in CH_COLORS}
    for r in range(2, ws.max_row + 1):
        times.append(ws.cell(row=r, column=1).value)
        for k, ch in enumerate(CH_COLORS):
            freq[ch].append(ws.cell(row=r, column=2 + k).value)
            temp[ch].append(ws.cell(row=r, column=6 + k).value)
    return times, freq, temp


def _x_ticks(t0: datetime, t1: datetime, width_px: int):
    span_h = max((t1 - t0).total_seconds() / 3600, 0.1)
    want = max(3, min(10, int(width_px / 150)))
    step_h = 1
    for cand in (1, 2, 3, 6, 12, 24, 48, 168):
        step_h = cand
        if span_h / cand <= want:
            break
    step = timedelta(hours=step_h)
    if step_h < 24:
        cur = t0.replace(minute=0, second=0, microsecond=0)
        if cur < t0:
            cur += step
        label = "%H:%M"
    else:
        cur = t0.replace(hour=0, minute=0, second=0, microsecond=0)
        if cur < t0:
            cur += step
        label = "%m-%d"
    out = []
    while cur <= t1:
        out.append((cur, cur.strftime(label)))
        cur += step
    return out


def panel(draw, box, times, series, title, y_unit, tick_fmt="{:,.0f}"):
    x0, y0, x1, y1 = box
    t0, t1 = times[0], times[-1]
    span = (t1 - t0).total_seconds() or 1
    vals = [v for s in series.values() for v in s if v is not None]
    lo, hi = min(vals), max(vals)
    pad = (hi - lo) * 0.08 or 1
    ticks = nice_ticks(lo - pad, hi + pad)
    ylo, yhi = ticks[0], ticks[-1]

    def sx(t):
        return x0 + (t - t0).total_seconds() / span * (x1 - x0)

    def sy(v):
        return y1 - (v - ylo) / (yhi - ylo) * (y1 - y0)

    draw.text((x0, y0 - 36), title, font=font(22), fill=TEXT)
    draw.text((x0 + draw.textlength(title, font=font(22)) + 10, y0 - 30),
              f"（{y_unit}）", font=font(15), fill=MUTED)
    for v in ticks:
        y = sy(v)
        draw.line([(x0, y), (x1, y)], fill=GRID, width=1)
        label = tick_fmt.format(v)
        tw = draw.textlength(label, font=font(14))
        draw.text((x0 - 12 - tw, y - 9), label, font=font(14), fill=MUTED)

    for t, label in _x_ticks(t0, t1, x1 - x0):
        x = sx(t)
        draw.line([(x, y0), (x, y1)], fill=GRID, width=1)
        draw.line([(x, y1), (x, y1 + 6)], fill=AXIS, width=1)
        tw = draw.textlength(label, font=font(14))
        draw.text((x - tw / 2, y1 + 12), label, font=font(14), fill=MUTED)

    draw.rectangle(box, outline=AXIS, width=1)
    for ch, s in series.items():
        color = CH_COLORS[ch]
        prev = None
        for i, v in enumerate(s):
            t = times[i]
            if v is None or t is None:
                prev = None
                continue
            p = (sx(t), sy(v))
            if prev is not None and (t - times[i - 1]).total_seconds() <= 1800:
                draw.line([prev, p], fill=color, width=2)
            prev = p

    lx = x0 + (x1 - x0) - 12
    for ch in reversed(list(series)):
        label = f"{'频率' if '频率' in title else '温度'} {ch}"
        tw = draw.textlength(label, font=font(15))
        lx -= tw + 46
        draw.line([(lx, y0 - 22), (lx + 26, y0 - 22)], fill=CH_COLORS[ch], width=3)
        draw.text((lx + 32, y0 - 33), label, font=font(15), fill=TEXT)


def _clip(series, lo, hi):
    """区间外的点置 None，曲线在该处断开（与表格内 NA 的效果一致）。"""
    if lo is None and hi is None:
        return series
    out = []
    for v in series:
        if v is None or (lo is not None and v < lo) or (hi is not None and v > hi):
            out.append(None)
        else:
            out.append(v)
    return out


def render(xlsx: Path, out: Path, title: str, subtitle: str,
           since: datetime | None = None, until: datetime | None = None,
           channels: list[str] | None = None,
           freq_lim: tuple[float | None, float | None] = (None, None),
           temp_lim: tuple[float | None, float | None] = (None, None)) -> None:
    times, freq, temp = load_series(xlsx)
    if since or until:
        keep = [i for i, t in enumerate(times)
                if t is not None and (since is None or t >= since) and (until is None or t <= until)]
        times = [times[i] for i in keep]
        freq = {ch: [v[i] for i in keep] for ch, v in freq.items()}
        temp = {ch: [v[i] for i in keep] for ch, v in temp.items()}
    if channels:
        freq = {ch: v for ch, v in freq.items() if ch in channels}
        temp = {ch: v for ch, v in temp.items() if ch in channels}
    freq = {ch: _clip(v, *freq_lim) for ch, v in freq.items()}
    temp = {ch: _clip(v, *temp_lim) for ch, v in temp.items()}
    times = [t for t in times]
    W, H = 1680, 1040
    img = Image.new("RGB", (W, H), "white")
    draw = ImageDraw.Draw(img)
    draw.text((70, 34), title, font=font(30), fill=TEXT)
    draw.text((70, 78), subtitle, font=font(17), fill=MUTED)

    act_f = [ch for ch in CH_COLORS if ch in freq and any(v is not None for v in freq[ch])]
    act_t = [ch for ch in CH_COLORS if ch in temp and any(v is not None for v in temp[ch])]
    panel(draw, (100, 155, W - 40, 520), times,
          {ch: freq[ch] for ch in act_f}, "频率", "计数（0.1 Hz/计数）")
    panel(draw, (100, 645, W - 40, 960), times,
          {ch: temp[ch] for ch in act_t}, "温度", "℃", tick_fmt="{:,.1f}")
    draw.text((70, 988), "注：0 值或 <100 计数判为中断/失振，曲线在该处断开。", font=font(15), fill=MUTED)
    img.save(out)
    print(f"saved {out}")


def _dt(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text) if text else None


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="按条件筛选并渲染时程曲线 PNG")
    ap.add_argument("xlsx")
    ap.add_argument("out")
    ap.add_argument("--title", default="振弦式应变传感器时程曲线")
    ap.add_argument("--subtitle", default="")
    ap.add_argument("--since", default=None, help="起始时间，如 2026-11-09T12:00")
    ap.add_argument("--until", default=None, help="结束时间")
    ap.add_argument("--channels", default=None, help="只画这些通道，逗号分隔，如 CH1,CH4")
    ap.add_argument("--freq-min", type=float, default=None, help="频率下限（计数）")
    ap.add_argument("--freq-max", type=float, default=None, help="频率上限（计数）")
    ap.add_argument("--temp-min", type=float, default=None, help="温度下限（℃）")
    ap.add_argument("--temp-max", type=float, default=None, help="温度上限（℃）")
    a = ap.parse_args()
    chans = [c.strip().upper() for c in a.channels.split(",")] if a.channels else None
    render(Path(a.xlsx), Path(a.out), a.title, a.subtitle, _dt(a.since), _dt(a.until),
           chans, (a.freq_min, a.freq_max), (a.temp_min, a.temp_max))
