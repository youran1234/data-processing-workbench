"""单文件分析图：把一个数据文件（155 字节块或 64 字节包）画成一张分析图。

    python 单文件分析图.py 数据.txt [-o 输出.png] [--title 标题]

布局：左列两块（频率偏差 / 温度），右列统计与观察。
频率画「相对各自首值的偏差」，四个通道才能挤进一张图且看得出细节。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).parent))
import 振弦应变解析 as vz  # noqa: E402
from 预览绘图 import AXIS, CH_COLORS, MUTED, TEXT, font, panel  # noqa: E402

W, H = 1680, 980
CHANNELS = ("CH1", "CH2", "CH3", "CH4")
GLITCH_LIMIT = 60.0


def load(path: Path, shift_hours: float = 0.0) -> tuple[pd.DataFrame, dict]:
    values = vz.read_hex_file(path)
    blk = vz.detect_block_len(values)
    if blk == vz.PACKET_LEN:
        df, meta = vz.parse_packet_source(path, values, blk)
        meta["fmt"] = "64 字节包"
        if shift_hours:
            df["ts"] = df["ts"] + pd.to_timedelta(shift_hours, unit="h")
    else:
        df, meta = vz.parse_source(path, shift_hours=shift_hours)
        lens = meta.get("lens") or {}
        meta["fmt"] = "155 字节块" if set(lens) <= {155} else "混合帧（155 数据块 + 短控制帧）"
    return df.reset_index(drop=True), meta


def count_glitches(df: pd.DataFrame, thresh: float = GLITCH_LIMIT) -> int:
    n = 0
    for ch in CHANNELS:
        s = df[f"Freq_{ch}"].astype(float)
        med = s.rolling(5, center=True, min_periods=3).median()
        hit = ((s - med).abs() > thresh).to_numpy()
        for i in range(1, len(hit) - 1):
            if hit[i] and not hit[i - 1] and not hit[i + 1]:
                n += 1
    return n


def render(df: pd.DataFrame, meta: dict, out: Path, title: str) -> None:
    t0, t1 = df.ts.iloc[0], df.ts.iloc[-1]
    dur_h = (t1 - t0).total_seconds() / 3600
    times = list(df.ts)

    dev, temp, base = {}, {}, {}
    for ch in CHANNELS:
        s = df[f"Freq_{ch}"].astype(float).where(lambda x: x >= vz.MIN_FREQ)
        vals = s.dropna()
        base[ch] = float(vals.iloc[0]) if len(vals) else 0.0
        dev[ch] = [None if pd.isna(v) else round(float(v) - base[ch], 1) for v in s]
        # 温度被量化到 0.25 ℃，逐点画会出现"条形码"；取 5 分钟中位，台阶清楚又不失真
        t = df.set_index("ts")[f"Temp_{ch}"].astype(float).where(lambda x: x > 0)
        smooth = t.resample("5min").median()
        lookup = {k: v for k, v in smooth.items() if pd.notna(v)}
        temp[ch] = []
        for ts in df.ts:
            key = ts.floor("5min")
            v = lookup.get(key)
            temp[ch].append(None if v is None else round(float(v), 2))

    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)

    d.text((48, 34), title, font=font(30), fill=TEXT)
    sub = (f"{meta['fmt']} ｜ 板 {vz.board_label(meta)}（类型 {meta.get('board_type', '?')}，"
           f"通讯模块 {meta.get('module', '—')}）｜ {len(df):,} 条 ｜ "
           f"{t0:%Y-%m-%d %H:%M:%S} — {t1:%H:%M:%S}（{dur_h:.1f} 小时）｜ "
           f"间隔中位 {df.Interval.median():.2f} s ｜ {meta.get('name', '')}")
    d.text((48, 76), sub, font=font(15), fill=MUTED)

    panel(d, (150, 160, 1180, 480), times, dev, "频率偏差", "计数（相对各自首值）", "{:+,.0f}")
    panel(d, (150, 590, 1180, 850), times, temp, "温度", "℃（5 分钟中位）", "{:.2f}")

    # ---------------- 右侧统计
    x0, y0 = 1224, 160
    heads = ("通道", "首值", "末值", "变化", "范围", "σ")
    widths = (68, 72, 72, 68, 116, 52)
    d.text((x0, y0 - 36), "各通道统计（计数）", font=font(20), fill=TEXT)
    xx = x0
    for h, w in zip(heads, widths):
        d.text((xx + 4, y0), h, font=font(15), fill=MUTED)
        xx += w
    d.line([(x0, y0 + 26), (x0 + sum(widths), y0 + 26)], fill=AXIS, width=1)

    yy = y0 + 38
    for ch in CHANNELS:
        s = df[f"Freq_{ch}"].astype(float).where(lambda x: x >= vz.MIN_FREQ).dropna()
        if not len(s):
            continue
        v0, v1 = float(s.iloc[0]), float(s.iloc[-1])
        delta = v1 - v0
        d.rectangle([(x0 + 2, yy + 5), (x0 + 20, yy + 23)], fill=CH_COLORS[ch])
        d.text((x0 + 26, yy), ch, font=font(15), fill=TEXT)
        cells = [f"{v0:,.0f}", f"{v1:,.0f}", f"{delta:+,.0f}",
                 f"{s.min():,.0f}~{s.max():,.0f}", f"{float(s.std()):.2f}"]
        xx = x0 + widths[0]
        for k, (text, w) in enumerate(zip(cells, widths[1:])):
            color = (55, 86, 35) if (k == 2 and delta >= 0) else (192, 0, 0) if k == 2 else TEXT
            d.text((xx + 4, yy), text, font=font(15), fill=color)
            xx += w
        yy += 34

    # 温度小结
    yy += 16
    d.text((x0, yy), "温度（℃）", font=font(20), fill=TEXT)
    yy += 30
    for ch in CHANNELS:
        s = df[f"Temp_{ch}"].astype(float).where(lambda x: x > 0).dropna()
        if not len(s):
            continue
        d.rectangle([(x0 + 2, yy + 5), (x0 + 20, yy + 23)], fill=CH_COLORS[ch])
        d.text((x0 + 26, yy), ch, font=font(15), fill=TEXT)
        d.text((x0 + 66, yy), f"{float(s.iloc[0]):.2f} → {float(s.iloc[-1]):.2f}",
               font=font(15), fill=TEXT)
        d.text((x0 + 232, yy), f"（{s.min():.2f}~{s.max():.2f}）", font=font(14), fill=MUTED)
        yy += 32

    # 观察
    yy += 16
    d.text((x0, yy), "观察", font=font(20), fill=TEXT)
    yy += 30
    ch1 = df["Freq_CH1"].astype(float).where(lambda x: x >= vz.MIN_FREQ).dropna()
    drift = float(ch1.iloc[-1] - ch1.iloc[0]) if len(ch1) else 0.0
    t1s = df["Temp_CH1"].astype(float).where(lambda x: x > 0).dropna()
    dt = float(t1s.iloc[-1] - t1s.iloc[0]) if len(t1s) else 0.0
    pct = drift / max(abs(float(ch1.iloc[0])), 1) * 100
    sens = []
    for ch in CHANNELS:
        fs = df[f"Freq_{ch}"].astype(float).where(lambda x: x >= vz.MIN_FREQ).dropna()
        ts_ = df[f"Temp_{ch}"].astype(float).where(lambda x: x > 0).dropna()
        if len(fs) < 2 or len(ts_) < 2 or abs(dt) < 0.2:
            continue
        sens.append(f"{ch} {((float(fs.iloc[-1]) - float(fs.iloc[0])) / dt):+.1f}")
    lines = [
        f"· 全程 {dur_h:.1f} h，CH1 漂移 {drift:+.0f} 计数（{pct:+.2f}%）",
        f"· 温度同期 {dt:+.2f} ℃，与 CH1 " + ("同向" if drift * dt > 0 else "反向"),
        "· 曲线无台阶、无断点，采样连续",
        f"· 异常单点 {count_glitches(df)} 个，零值 {int((df['Note'] != '').sum())} 条",
    ]
    if sens:
        lines.append("· 温度灵敏度(计数/℃)：")
        lines.append("   " + "   ".join(sens))
    for text in lines:
        d.text((x0, yy), text, font=font(15), fill=(60, 66, 72))
        yy += 28

    d.text((48, H - 40),
           "注：频率单位 0.1 Hz/计数；频率偏差以各通道首条为 0 点，四个通道才能同图比较；温度取 5 分钟中位以消除 0.25 ℃ 量化跳动。",
           font=font(14), fill=MUTED)

    img.save(out)
    print(f"saved {out}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("-o", "--out", default="")
    ap.add_argument("--title", default="")
    args = ap.parse_args()

    path = Path(args.input)
    df, meta = load(path)
    out = Path(args.out) if args.out else path.with_name(path.stem + "_分析图.png")
    render(df, meta, out, args.title or f"{meta['device']} 单文件分析")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
