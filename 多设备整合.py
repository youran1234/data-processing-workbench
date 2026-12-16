"""把多台设备（或多份数据文件）整合成一份对比工作簿。

    python 双设备整合.py 文件A 文件B [文件C ...] [--out 输出.xlsx]

支持 155 字节块与 64 字节包两种格式（按帧头长度字段自动判断）。
产出页签：概览 / 分列数据 / 小时均值 / 曲线 / 说明（+3 个隐藏数据页）
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
from openpyxl import Workbook
from openpyxl.chart import Reference, ScatterChart
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

sys.path.insert(0, str(Path(__file__).parent))
import 振弦应变解析 as vz  # noqa: E402

CHANNELS = ("CH1", "CH2", "CH3", "CH4")
DEV_COLORS = ("#1F4E78", "#C00000", "#548235")
BAND = "F2F6FA"
HEAD_FILL = "1F4E78"
GLITCH_LIMIT = 60.0        # 单点坏值判定：偏离滚动中位 > 60 计数


# ------------------------------------------------------------------ 工具
def _header(ws, row: int, heads, start_col: int = 1) -> None:
    for i, h in enumerate(heads):
        c = ws.cell(row=row, column=start_col + i, value=h)
        c.font = Font(name=vz.FONT_CN, size=10, bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=HEAD_FILL)
        c.alignment = Alignment(horizontal="center", vertical="center")
        c.border = Border(bottom=Side(style="thin", color="BFBFBF"))


def _cell(ws, row: int, col: int, value, fmt: str | None = None, bold: bool = False):
    c = ws.cell(row=row, column=col, value=value)
    c.font = Font(name=vz.FONT_CN, size=10, bold=bold)
    if fmt:
        c.number_format = fmt
    return c


def robust_sigma(s: pd.Series, thresh: float = GLITCH_LIMIT) -> float:
    """先按中位数剔除跳点再算标准差（整数量化数据用 MAD 会退化成常数）。"""
    v = s.dropna()
    if len(v) < 5:
        return float("nan")
    keep = (v - v.median()).abs() <= thresh
    return float(v[keep].std())


def glitches(df: pd.DataFrame, thresh: float = GLITCH_LIMIT) -> list[tuple]:
    """单点坏值：跳出去又在下一个点跳回来。"""
    out = []
    for ch in CHANNELS:
        s = df[f"Freq_{ch}"].astype(float)
        med = s.rolling(5, center=True, min_periods=3).median()
        hit = (s - med).abs() > thresh
        if not hit.any():
            continue
        for i in np.where(hit.to_numpy())[0]:
            if 0 < i < len(s) - 1 and not hit.iloc[i - 1] and not hit.iloc[i + 1]:
                out.append((df.ts.iloc[i], ch, round(float(s.iloc[i])), round(float(med.iloc[i]))))
    return out


# ------------------------------------------------------------------ 载入
def load_one(path: Path, shift_hours: float = 0.0) -> dict:
    values = vz.read_hex_file(path)
    blk = vz.detect_block_len(values)
    if blk == vz.PACKET_LEN:
        df, meta = vz.parse_packet_source(path, values, blk)
        fmt = "64 字节包"
        if shift_hours:
            df["ts"] = df["ts"] + pd.Timedelta(hours=shift_hours)
            meta["shift_hours"] = shift_hours
    else:
        df, meta = vz.parse_source(path, shift_hours=shift_hours)
        lens = meta.get("lens") or {}
        fmt = "155 字节块" if len(lens) <= 1 else "混合帧"
    df = df.reset_index(drop=True)
    if shift_hours:
        df = df.sort_values("ts", kind="stable").reset_index(drop=True)
        df["Interval"] = df["ts"].diff().dt.total_seconds()
        df["Burst"] = ((df["Interval"] > 60).cumsum() + 1).astype(int)
    return {
        "path": path,
        "name": path.name,
        "device": meta.get("device", "—"),
        "fmt": fmt,
        "df": df,
        "meta": meta,
        "bursts": int(df["Burst"].max()) if "Burst" in df else None,
        "start": df.ts.iloc[0],
        "end": df.ts.iloc[-1],
    }


def load(paths: list[Path], shifts: dict[str, float] | None = None) -> list[dict]:
    shifts = shifts or {}
    entries = [load_one(p, shifts.get(p.name, 0.0)) for p in paths]
    entries.sort(key=lambda e: e["start"])
    return entries


def ymd(e: dict) -> str:
    return f"{e['device']}（{e['name'][-20:-4]}）"


# ------------------------------------------------------------------ 主构建
def build(entries: list[dict], out_path: Path) -> Path:
    wb = Workbook()
    wb.remove(wb.active)
    devs = [e["device"] for e in entries]
    gmin = min(e["start"] for e in entries)
    gmax = max(e["end"] for e in entries)
    lo = max(e["start"] for e in entries)
    hi = min(e["end"] for e in entries)
    has_overlap = lo < hi

    # ---------------- 概览
    ws = wb.create_sheet("概览")
    ws.sheet_view.showGridLines = False
    vz._title(ws, 1, "多设备振弦式应变数据整合报告", 11)
    span_txt = (f"整体 {gmin:%Y-%m-%d %H:%M} ~ {gmax:%Y-%m-%d %H:%M}"
                f"（{(gmax - gmin).total_seconds() / 3600:.1f} h）")
    if has_overlap:
        span_txt += f" ｜ 共同重叠 {(hi - lo).total_seconds() / 3600:.1f} h"
    else:
        span_txt += " ｜ 各源时段首尾相接，无共同重叠"
    ws["A2"] = f"数据源 {len(entries)} 份 ｜ 总记录 {sum(len(e['df']) for e in entries):,} 条 ｜ {span_txt}"
    ws["A2"].font = Font(name=vz.FONT_CN, size=9, color="595959")

    glitch_map = {e["device"]: glitches(e["df"]) for e in entries}

    vz._section(ws, 4, "① 各数据源概况", 11)
    _header(ws, 5, ["设备", "板类型", "文件", "格式", "记录数", "首条", "末条", "时长(h)",
                    "批次", "间隔中位(s)", "最大间隔(s)", "零值 / 异常单点"])
    r = 6
    for e in entries:
        df = e["df"]
        vals = [
            e["device"],
            f"{e['meta'].get('board_type', '?')}（{e['meta'].get('module', '—')}）",
            e["name"], e["fmt"], f"{len(df):,}",
            e["start"].strftime("%m-%d %H:%M"), e["end"].strftime("%m-%d %H:%M"),
            round((e["end"] - e["start"]).total_seconds() / 3600, 1),
            e["bursts"] if e["bursts"] else "—",
            round(float(df.Interval.median()), 2),
            round(float(df.Interval.max()), 1),
            f"{int(e['meta'].get('zero_records', 0))} / {len(glitch_map[e['device']])} 个",
        ]
        for j, v in enumerate(vals, start=1):
            c = _cell(ws, r, j, v, "#,##0" if j == 5 else None)
            if j == 1:
                c.font = Font(name=vz.FONT_CN, size=10, bold=True)
            if r % 2 == 0:
                c.fill = PatternFill("solid", fgColor=BAND)
        r += 1

    shifted = [e for e in entries if e["meta"].get("shift_hours")]
    if shifted:
        note = ws.cell(row=r, column=1, value=(
            "时钟校正：" + "；".join(
                f"{e['device']}（{e['name']}）整体平移 {e['meta']['shift_hours']:+.2f} h"
                for e in shifted)
            + "　—— 依据是「文件保存时间 − 末条时间戳」，两块板的时间因此可比。"))
        note.font = Font(name=vz.FONT_CN, size=9, color="C00000")
        r += 1

    # ② 各源全程统计
    r += 1
    vz._section(ws, r, "② 四通道读数（各自全程，未经对齐）", 11)
    hr = r + 1
    _header(ws, hr, ["通道", "项目", *devs])
    row = hr + 1
    for ch in CHANNELS:
        stats = []
        for e in entries:
            s = e["df"][f"Freq_{ch}"].astype(float)
            s = s[s >= vz.MIN_FREQ]
            stats.append((float(s.mean()), float(s.min()), float(s.max()), robust_sigma(s)))
        for label, idx, fmt in (("均值", 0, "#,##0.0"), ("最小", 1, "#,##0"), ("最大", 2, "#,##0"), ("σ", 3, "0.00")):
            c = _cell(ws, row, 1, ch if label == "均值" else "", None, bold=(label == "均值"))
            if label == "均值":
                c.font = Font(name=vz.FONT_CN, size=10, bold=True, color=vz.CH_COLORS[ch])
            _cell(ws, row, 2, label)
            for j, st in enumerate(stats):
                _cell(ws, row, 3 + j, round(st[idx], 2 if idx == 3 else 1), fmt)
            row += 1

    # ③ 接续检查：相邻两源交界处是否跳变
    row += 1
    vz._section(ws, row, "③ 接续检查（前一段末尾 10 条中位 vs 后一段开头 10 条中位）", 11)
    hr = row + 1
    _header(ws, hr, ["前一源 → 后一源", "交界", *[f"{c} 差值" for c in CHANNELS], "判定"])
    row = hr + 1
    for a, b in zip(entries, entries[1:]):
        gap_s = (b["start"] - a["end"]).total_seconds()
        tail = a["df"].tail(10)
        head = b["df"].head(10)
        diffs, ratio = [], []
        for ch in CHANNELS:
            va = float(tail[f"Freq_{ch}"].median())
            vb = float(head[f"Freq_{ch}"].median())
            diffs.append(vb - va)
            own = a["df"][f"Freq_{ch}"].astype(float)
            own = own[own >= vz.MIN_FREQ]
            swing = float(own.max() - own.min()) or 1.0
            ratio.append(abs(vb - va) / swing)
        if gap_s >= 3600:
            gap_txt = f"间隔 {gap_s / 3600:.1f} 小时"
        elif gap_s >= 60:
            gap_txt = f"间隔 {gap_s / 60:.0f} 分钟"
        elif gap_s >= 0:
            gap_txt = f"间隔 {gap_s:.0f} 秒"
        else:
            gap_txt = f"时段重叠 {-gap_s / 3600:.1f} 小时"
        _cell(ws, row, 1, f"{a['device']} → {b['device']}")
        _cell(ws, row, 2, gap_txt)
        for j, d in enumerate(diffs):
            _cell(ws, row, 3 + j, round(d, 1), "+#,##0.0;-#,##0.0")
        worst = max(ratio)
        if gap_s < 0:
            verdict, color = "两段在时间上重叠，不做接续判断", "7F7F7F"
        elif worst < 0.2:
            verdict, color = f"接得上（最大差值占自身幅度 {worst * 100:.0f}%）", "375623"
        elif worst < 0.5:
            verdict, color = f"基本接得上（最大差值占幅度 {worst * 100:.0f}%）", "BF8F00"
        else:
            verdict, color = f"差值偏大（占幅度 {worst * 100:.0f}%），确认是否换过传感器", "C00000"
        c = _cell(ws, row, 7, verdict)
        c.font = Font(name=vz.FONT_CN, size=10, color=color)
        row += 1
    if not entries[1:]:
        _cell(ws, row, 1, "只有一个数据源，无接续可查。")
    else:
        note = ws.cell(row=row, column=1,
                       value="注：交界处接得上的两段，可视为同一测点的连续记录；"
                             "若设备 ID 或包格式不同，多半是换了机器/固件或重新对时，建议现场确认后再合并成一条曲线。")
        note.font = Font(name=vz.FONT_CN, size=9, color="7F7F7F")

    # ④ 异常单点
    row += 1
    vz._section(ws, row, "④ 异常单点（跳出去又在下一个点跳回来，多为瞬时失振/干扰）", 11)
    _header(ws, row + 1, ["设备", "时间", "通道", "读数(计数)", "邻近中位", "偏离"])
    gr = row + 2
    total = 0
    for e in entries:
        for t, ch, v, ref in glitch_map[e["device"]][:20]:
            _cell(ws, gr, 1, e["device"])
            _cell(ws, gr, 2, t.to_pydatetime(), "mm-dd hh:mm:ss")
            _cell(ws, gr, 3, ch)
            _cell(ws, gr, 4, v, "#,##0")
            _cell(ws, gr, 5, ref, "#,##0")
            _cell(ws, gr, 6, v - ref, "+#,##0;-#,##0")
            gr += 1
            total += 1
    if not total:
        _cell(ws, gr, 1, "无")

    # ⑤ 同步相关（仅统计有重叠的源对）
    row = gr + 2
    vz._section(ws, row, "⑤ 同步相关 r（10 min 重采样，仅对有重叠的源对）", 11)
    _header(ws, row + 1, ["源对", *[f"{c} r" for c in CHANNELS], "重叠样本"])
    row += 2
    pair_found = False
    for i in range(len(entries)):
        for j in range(i + 1, len(entries)):
            a, b = entries[i], entries[j]
            lo2, hi2 = max(a["start"], b["start"]), min(a["end"], b["end"])
            if hi2 <= lo2:
                _cell(ws, row, 1, f"{a['device']} ↔ {b['device']}")
                _cell(ws, row, 2, "无时间重叠，不计算")
                row += 1
                continue
            cells = []
            n_obs = 0
            for ch in CHANNELS:
                sa = a["df"].set_index("ts")[f"Freq_{ch}"].astype(float)
                sb = b["df"].set_index("ts")[f"Freq_{ch}"].astype(float)
                sa = sa.where(sa >= vz.MIN_FREQ).resample("10min").mean()
                sb = sb.where(sb >= vz.MIN_FREQ).resample("10min").mean()
                both = pd.concat([sa, sb], axis=1, keys=["a", "b"]).dropna()
                n_obs = len(both)
                cells.append(round(float(both["a"].corr(both["b"])), 3) if n_obs > 3 else None)
            _cell(ws, row, 1, f"{a['device']} ↔ {b['device']}")
            for k, v in enumerate(cells):
                _cell(ws, row, 2 + k, v, "0.000")
            _cell(ws, row, 6, n_obs, "#,##0")
            row += 1
            pair_found = True
    if not pair_found:
        _cell(ws, row, 1, "三份数据时段首尾相接，没有任何一对存在时间重叠，无法计算相关性。")
        row += 1

    row += 1
    note = ws.cell(row=row, column=1,
                   value="说明：不同设备 = 不同传感器 + 不同标定，绝对频率不能直接相减；"
                         "同一台设备跨时段的变化才代表结构或受力变化。CH2~CH4 曲线已改为「相对各自中位的偏差」，"
                         "否则量级差几千计数会压成两条直线。")
    note.font = Font(name=vz.FONT_CN, size=9, color="C00000")
    for i, w in enumerate([13, 30, 11, 10, 12, 12, 10, 8, 12, 12, 18], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    # ---------------- 分列数据
    ws = wb.create_sheet("分列数据")
    ws.sheet_view.showGridLines = False
    vz._title(ws, 1, "分列数据（每台设备一块，按各自序号对齐）", 20)
    block_w = 10
    for j, e in enumerate(entries[:3]):
        c0 = 1 + j * (block_w + 1)
        title = ws.cell(row=2, column=c0,
                        value=f"设备 {str(e['device']).replace('0x', '')}"
                              f"（类型 {e['meta'].get('board_type', '?')}，{len(e['df']):,} 条）")
        title.font = Font(name=vz.FONT_CN, size=11, bold=True, color="FFFFFF")
        title.fill = PatternFill("solid", fgColor=HEAD_FILL)
        title.alignment = Alignment(horizontal="center", vertical="center")
        ws.merge_cells(start_row=2, start_column=c0, end_row=2, end_column=c0 + block_w - 1)
        heads = ["序号", "时间", *[f"F{c[-1]}" for c in CHANNELS], *[f"T{c[-1]}" for c in CHANNELS]]
        _header(ws, 3, heads, start_col=c0)
        for i, row_t in enumerate(e["df"].itertuples(index=False), start=4):
            _cell(ws, i, c0, int(row_t.No))
            _cell(ws, i, c0 + 1, row_t.ts.to_pydatetime(), "yyyy-mm-dd hh:mm:ss")
            for k, ch in enumerate(CHANNELS):
                v = getattr(row_t, f"Freq_{ch}")
                _cell(ws, i, c0 + 2 + k, int(v) if pd.notna(v) else None, "#,##0")
            for k, ch in enumerate(CHANNELS):
                v = getattr(row_t, f"Temp_{ch}")
                _cell(ws, i, c0 + 6 + k, round(float(v), 2) if pd.notna(v) else None, "0.00")
    for j in range(len(entries[:3])):
        c0 = 1 + j * (block_w + 1)
        ws.column_dimensions[get_column_letter(c0)].width = 7
        ws.column_dimensions[get_column_letter(c0 + 1)].width = 19
        for k in range(2, block_w):
            ws.column_dimensions[get_column_letter(c0 + k)].width = 10
        ws.column_dimensions[get_column_letter(c0 + block_w)].width = 3
    ws.freeze_panes = "A4"

    # ---------------- 小时均值
    ws = wb.create_sheet("小时均值")
    ws.sheet_view.showGridLines = False
    vz._title(ws, 1, "逐小时均值（看趋势是否一致）", 14)
    hourly = []
    for e in entries:
        d = e["df"].set_index("ts")
        agg = {f"Freq_{ch}": "mean" for ch in CHANNELS}
        agg["Temp_CH1"] = "mean"
        hourly.append(d.resample("1h").agg(agg))
    idx = sorted(set().union(*[h.index for h in hourly]))
    heads = ["时段"]
    for e in entries:
        heads += [f"{e['device']} F{c[-1]}" for c in CHANNELS] + [f"{e['device']} T1"]
    _header(ws, 3, heads)
    for i, t in enumerate(idx, start=4):
        _cell(ws, i, 1, t.to_pydatetime(), "mm-dd hh:00")
        col = 2
        for h in hourly:
            if t in h.index and not np.isnan(h.loc[t, "Freq_CH1"]):
                for ch in CHANNELS:
                    _cell(ws, i, col, round(float(h.loc[t, f"Freq_{ch}"]), 1), "#,##0.0")
                    col += 1
                _cell(ws, i, col, round(float(h.loc[t, "Temp_CH1"]), 2), "0.00")
                col += 1
            else:
                for _ in range(5):
                    _cell(ws, i, col, None)
                    col += 1
    ws.column_dimensions["A"].width = 13
    for j in range(2, 2 + 5 * len(entries)):
        ws.column_dimensions[get_column_letter(j)].width = 12
    ws.freeze_panes = "B4"

    # ---------------- 曲线
    h = wb.create_sheet("绘图数据")
    h.sheet_state = "hidden"
    heads = []
    for j in range(len(entries)):
        heads += [f"时间{j + 1}"] + [f"F{j + 1}-{c}" for c in CHANNELS]
    h.append(heads)
    med = {}
    for j, e in enumerate(entries):
        c0 = 1 + j * 5
        for ch in CHANNELS:
            s = e["df"][f"Freq_{ch}"].astype(float)
            med[(j, ch)] = float(s[s >= vz.MIN_FREQ].median())
        for i, row_t in enumerate(e["df"].itertuples(index=False), start=2):
            h.cell(row=i, column=c0, value=row_t.ts.to_pydatetime())
            for k, ch in enumerate(CHANNELS):
                v = getattr(row_t, f"Freq_{ch}")
                if pd.notna(v) and v >= vz.MIN_FREQ:
                    h.cell(row=i, column=c0 + 1 + k, value=float(v))

    hd = wb.create_sheet("偏差数据")
    hd.sheet_state = "hidden"
    heads = []
    for j in range(len(entries)):
        heads += [f"时间{j + 1}"] + [f"D{j + 1}-{c}" for c in CHANNELS]
    hd.append(heads)
    for j, e in enumerate(entries):
        c0 = 1 + j * 5
        for i, row_t in enumerate(e["df"].itertuples(index=False), start=2):
            hd.cell(row=i, column=c0, value=row_t.ts.to_pydatetime())
            for k, ch in enumerate(CHANNELS):
                v = getattr(row_t, f"Freq_{ch}")
                if pd.notna(v) and v >= vz.MIN_FREQ:
                    dev = float(v) - med[(j, ch)]
                    if abs(dev) <= GLITCH_LIMIT:      # 坏点留空，别撑开纵轴
                        hd.cell(row=i, column=c0 + 1 + k, value=round(dev, 1))

    h2 = wb.create_sheet("温度10min")
    h2.sheet_state = "hidden"
    h2.append(["时间"] + [f"{e['device']} 温度" for e in entries])
    res = []
    for e in entries:
        d = e["df"].set_index("ts")["Temp_CH1"].astype(float)
        res.append(d.where(d > 0).resample("10min").mean())
    idx2 = sorted(set().union(*[x.index for x in res]))
    for i, t in enumerate(idx2, start=2):
        h2.cell(row=i, column=1, value=t.to_pydatetime())
        for j, x in enumerate(res):
            if t in x.index and pd.notna(x.loc[t]):
                h2.cell(row=i, column=2 + j, value=round(float(x.loc[t]), 3))
    n2 = len(idx2) + 1

    ws = wb.create_sheet("曲线")
    ws.sheet_view.showGridLines = False
    vz._title(ws, 1, "四通道对比曲线（每通道一张）", 12)
    ws["A2"] = ("注：CH1 各台量级接近，画绝对值；CH2~CH4 量级差几千计数，画「相对各自中位的偏差」。"
                "绝对值见「概览」与「分列数据」。")
    ws["A2"].font = Font(name=vz.FONT_CN, size=9, color="595959")

    span_days = (gmax - gmin).total_seconds() / 86400
    anchor = 4
    for k, ch in enumerate(CHANNELS):
        series = []
        raw = ch == "CH1"
        for j, e in enumerate(entries):
            n = len(e["df"]) + 1
            if raw:
                xref = Reference(h, min_col=1 + j * 5, min_row=2, max_row=n)
                yref = Reference(h, min_col=2 + j * 5 + k, min_row=2, max_row=n)
            else:
                xref = Reference(hd, min_col=1 + j * 5, min_row=2, max_row=n)
                yref = Reference(hd, min_col=2 + j * 5 + k, min_row=2, max_row=n)
            series.append((f"{e['device']} {ch}", DEV_COLORS[j % len(DEV_COLORS)], xref, yref))
        chart = vz._scatter(f"频率 {ch}（计数）" if raw else f"频率 {ch} 偏差（计数，相对各自中位）",
                            "频率 (计数)" if raw else "偏差 (计数)",
                            series, height=8.0, width=24, span_days=span_days)
        for s in chart.series:
            s.marker.symbol = "none"
            s.graphicalProperties.line.width = 18000
        vals = []
        for j, e in enumerate(entries):
            for v in e["df"][f"Freq_{ch}"].dropna():
                if v >= vz.MIN_FREQ:
                    d = float(v) if raw else float(v) - med[(j, ch)]
                    if raw or abs(d) <= GLITCH_LIMIT:
                        vals.append(d)
        if vals:
            vz._fix_axis(chart, min(vals), max(vals))
        ws.add_chart(chart, f"A{anchor}")
        anchor += 17

    series = []
    for j, e in enumerate(entries):
        series.append((f"{e['device']} 温度", DEV_COLORS[j % len(DEV_COLORS)],
                       Reference(h2, min_col=1, min_row=2, max_row=n2),
                       Reference(h2, min_col=2 + j, min_row=2, max_row=n2)))
    chart = vz._scatter("温度 CH1（℃，10 min 均值）", "温度 (℃)", series,
                        height=8.0, width=24, span_days=span_days)
    for s in chart.series:
        s.marker.symbol = "none"
        s.graphicalProperties.line.width = 18000
    ws.add_chart(chart, f"A{anchor}")

    # ---------------- 说明
    ws = wb.create_sheet("说明")
    ws.sheet_view.showGridLines = False
    vz._title(ws, 1, "整合说明", 10)
    ws.column_dimensions["A"].width = 118
    lines = [
        "一、数据来源",
        *[f"{e['device']}（{e['fmt']}）：{e['name']}，{len(e['df']):,} 条，"
          f"{e['start']:%Y-%m-%d %H:%M} ~ {e['end']:%Y-%m-%d %H:%M}" for e in entries],
        "",
        "二、整合方式",
        "「分列数据」每台设备一块（序号 / 时间 / 频率 CH1~CH4 / 温度 CH1~CH4），按各自序号对齐；",
        "各设备采样互相独立（各 10.52 s 一条，相位不同），行号对齐只用于并排查看，不代表同一时刻。",
        "「小时均值」按整点聚合；「曲线」每个通道一张图，各台同通道画在一起。",
        "「接续检查」比较相邻两段在交界处的读数差，用来看换设备/换线后是否接得上。",
        "",
        "三、可比性提醒",
        "不同设备 = 不同传感器 + 不同标定，绝对频率不可直接相减；",
        "只有同一台设备、同一通道、前后时段的变化才代表结构或受力变化。",
        "",
        "四、单位与换算",
        "频率 0.1 Hz/计数；温度 原始值/16 = ℃；应变 ε = k(f² − f0²) 需厂家标定系数 k 与初始频率 f0。",
        "",
        "五、生成信息",
        f"生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}；工具：双设备整合.py（复用 振弦应变解析.py）。",
    ]
    r = 3
    for text in lines:
        c = ws.cell(row=r, column=1, value=text)
        head = text[:2] in ("一、", "二、", "三、", "四、", "五、")
        c.font = Font(name=vz.FONT_CN, size=11 if head else 10, bold=head,
                      color=vz.COLOR_TITLE if head else "262626")
        c.alignment = Alignment(vertical="center", wrap_text=False)
        r += 1

    wb.calculation.fullCalcOnLoad = True
    wb.save(out_path)
    return out_path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("inputs", nargs="+", help="两份及以上数据文件（155 字节块或 64 字节包均可）")
    ap.add_argument("-o", "--out", default="", help="输出 xlsx 路径")
    ap.add_argument("--shift", action="append", default=[], metavar="文件名=小时",
                    help="按文件名给该源做时钟校正，可重复，例如 --shift SAVE2026-11-16_09-29-43.txt=18.41")
    args = ap.parse_args()

    shifts: dict[str, float] = {}
    for item in args.shift:
        if "=" not in item:
            ap.error(f"--shift 需要 文件名=小时 的形式：{item}")
        name, hours = item.rsplit("=", 1)
        shifts[name.strip()] = float(hours)

    entries = load([Path(p) for p in args.inputs], shifts)
    if args.out:
        out = Path(args.out)
    else:
        gmin = min(e["start"] for e in entries)
        gmax = max(e["end"] for e in entries)
        out = Path(f"{gmin:%m%d}-{gmax:%m%d}多设备整合数据.xlsx")
    build(entries, out)
    print(f"✓ 工作簿: {out.resolve()}")
    for e in entries:
        print(f"   {e['device']}  {e['fmt']}  {len(e['df']):,} 条  "
              f"{e['start']:%m-%d %H:%M} → {e['end']:%m-%d %H:%M}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
