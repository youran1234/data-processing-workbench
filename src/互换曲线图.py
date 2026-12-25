"""把互换测试的四通道频率画成一张对照图（Pillow，无 matplotlib 依赖）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
from PIL import Image, ImageDraw, ImageFont

import 振弦应变解析 as vz

sys.stdout.reconfigure(encoding="utf-8")

W, H = 1600, 720
PAD_L, PAD_R, PAD_T, PAD_B = 96, 150, 124, 78
COLORS = {"CH1": (31, 78, 120), "CH2": (192, 0, 0), "CH3": (84, 130, 53), "CH4": (191, 143, 0)}
FONT = "C:/Windows/Fonts/msyh.ttc"


def font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(FONT, size)


def main() -> None:
    path = Path(sys.argv[1] if len(sys.argv) > 1 else "振弦应变数据.txt")
    values = vz.read_hex_file(path)
    block = vz.detect_block_len(values)
    df, meta = (vz.parse_packet_source(path, values, vz.PACKET_LEN)
                if block == vz.PACKET_LEN else vz.parse_source(path))
    df = df.copy()
    df["Seg"] = (df["Interval"].fillna(1e9) > 60).cumsum().astype(int)

    t0, t1 = df["ts"].min(), df["ts"].max()
    span = (t1 - t0).total_seconds() or 1
    xs = [(t - t0).total_seconds() / span for t in df["ts"]]
    vals = df[["Freq_CH1", "Freq_CH2", "Freq_CH3", "Freq_CH4"]]
    y_lo, y_hi = float(vals.min().min()), float(vals.max().max())
    pad = (y_hi - y_lo) * 0.10
    y_lo, y_hi = y_lo - pad, y_hi + pad

    img = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(img)
    plot_w, plot_h = W - PAD_L - PAD_R, H - PAD_T - PAD_B

    def px(x: float) -> float:
        return PAD_L + x * plot_w

    def py(v: float) -> float:
        return PAD_T + plot_h - (v - y_lo) / (y_hi - y_lo) * plot_h

    d.text((PAD_L, 30), "四通道互换传感器：频率随接线整体跳变", font=font(28), fill=(20, 30, 50))
    d.text((PAD_L, 68), f"{path.name}　设备 0x{meta.get('device', '????')}　{len(df)} 条　"
                        f"{t0:%Y-%m-%d %H:%M:%S} — {t1:%H:%M:%S}　（每轮换线后整体顺移一格）",
           font=font(15), fill=(110, 110, 110))

    # 网格与刻度
    step = 2000
    v = int(y_lo // step * step) + step
    while v < y_hi:
        d.line([(PAD_L, py(v)), (W - PAD_R, py(v))], fill=(226, 230, 236))
        d.text((PAD_L - 12, py(v) - 9), f"{v:,}", font=font(14), fill=(90, 90, 90), anchor="ra")
        v += step
    d.line([(PAD_L, py(y_lo)), (PAD_L, py(y_hi))], fill=(150, 150, 150))
    d.line([(PAD_L, py(y_lo)), (W - PAD_R, py(y_lo))], fill=(150, 150, 150))
    d.text((PAD_L, PAD_T - 26), "频率（计数，0.1 Hz/计数）", font=font(14), fill=(90, 90, 90))

    # 时间刻度
    for i in range(0, 6):
        x = i / 5
        t = t0 + pd.Timedelta(seconds=span * x)
        d.line([(px(x), py(y_lo)), (px(x), py(y_lo) + 6)], fill=(150, 150, 150))
        d.text((px(x), py(y_lo) + 12), f"{t:%H:%M:%S}", font=font(13), fill=(90, 90, 90), anchor="ma")

    # 换线位置
    segs = list(df.groupby("Seg"))
    for k, (seg, g) in enumerate(segs):
        if k > 0:
            x = (g["ts"].min() - t0).total_seconds() / span
            for yy in range(int(py(y_lo)), int(py(y_hi)), 10):
                d.line([(px(x), yy), (px(x), yy + 5)], fill=(199, 199, 199))
        gx0 = (g["ts"].min() - t0).total_seconds() / span
        gx1 = (g["ts"].max() - t0).total_seconds() / span
        d.text((px((gx0 + gx1) / 2), PAD_T - 2), f"第{seg}轮", font=font(15), fill=(70, 70, 70), anchor="ma")

    # 数据线
    for ch, color in COLORS.items():
        for _, g in segs:
            gx = [(px((t - t0).total_seconds() / span), py(float(v)))
                  for t, v in zip(g["ts"], g[f"Freq_{ch}"]) if pd.notna(v)]
            if len(gx) > 1:
                d.line(gx, fill=color, width=3, joint="curve")
            for p in gx:
                d.ellipse([p[0] - 3, p[1] - 3, p[0] + 3, p[1] + 3], fill="white", outline=color, width=2)

    # 图例（右侧）
    ly = PAD_T + 6
    for ch, color in COLORS.items():
        d.line([(W - PAD_R + 18, ly), (W - PAD_R + 48, ly)], fill=color, width=3)
        d.text((W - PAD_R + 56, ly - 9), ch, font=font(15), fill=(60, 60, 60))
        ly += 28

    d.text((PAD_L, H - 40),
           "每个通道的读数在换线时刻整体跳到另一个层级 → 说明频率跟着传感器走；同一通道跨轮次的一致性见报告「一致性分析」。",
           font=font(13), fill=(120, 120, 120))

    out = "互换测试曲线.png"
    img.save(out)
    print("saved", out)


if __name__ == "__main__":
    main()
