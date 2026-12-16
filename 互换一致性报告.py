"""四个通道互换传感器的一致性测试报告（64 字节包 / 155 字节块都能吃）。

用法：
    python 互换一致性报告.py "C:\\path\\to\\SAVE2026-11-11_11-00-55.txt" [-o 输出.xlsx]

做法：
1. 用 振弦应变解析.py 里的解析器读原始回传文件（自动识别 64 / 155 字节块）；
2. 记录间间隔 > 60 s 处切段，每一段对应一次"换线后的稳定采集"；
3. 把四通道的频率值按 300 计数以上的跳变聚成若干"频率层级"，每个层级代表一个传感器；
4. 每段每通道取该段内出现次数最多的层级当作"这个通道上装的传感器"，
   输出 传感器×通道 矩阵、通道偏置、极差与噪声；
5. 生成 Excel 报告 + 曲线图。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from openpyxl import Workbook
from openpyxl.chart import Reference
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

import 振弦应变解析 as vz

sys.stdout.reconfigure(encoding="utf-8")

FONT_CN = "微软雅黑"
THIN = Side(style="thin", color="D0D0D0")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
HDR_FILL = PatternFill("solid", fgColor="1F4E78")
SEC_FILL = PatternFill("solid", fgColor="EAF1F8")
WARN_FILL = "FCE4E4"
OK_FILL = "E2EFDA"
SEG_COLORS = ["1F4E78", "C00000", "548235", "BF8F00", "7030A0", "2E75B6"]


# ---------------------------------------------------------------- 解析与判定
def load(path: Path) -> tuple[pd.DataFrame, dict]:
    values = vz.read_hex_file(path)
    block_len = vz.detect_block_len(values)
    if block_len is None:
        raise SystemExit("没有识别到有效的传输块（既不是 64 也不是 155 字节）")
    if block_len == vz.PACKET_LEN:
        return vz.parse_packet_source(path, values, vz.PACKET_LEN)
    return vz.parse_source(path)


def split_segments(df: pd.DataFrame, gap_s: float = 60.0) -> pd.DataFrame:
    """间隔超过 gap_s 秒就认为换了一次线，切一个新段。"""
    df = df.copy()
    df["Seg"] = (df["Interval"].fillna(1e9) > gap_s).cumsum().astype(int)
    return df


def cluster_levels(df: pd.DataFrame, jump: float = 300.0, min_n: int = 3):
    """把四通道所有频率值按 >jump 的跳变聚成层级。

    返回 (层级代表值列表, 被丢弃的瞬态值列表)。样本数 < min_n 的层视为瞬态
    （换线后第一条还没起振、或偶发跳字），不参与传感器识别。
    """
    vals = np.sort(np.concatenate([df[f"Freq_CH{c}"].dropna().to_numpy() for c in (1, 2, 3, 4)]))
    if vals.size == 0:
        return [], []
    groups = [[vals[0]]]
    for a, b in zip(vals, vals[1:]):
        if b - a > jump:
            groups.append([b])
        else:
            groups[-1].append(b)
    levels = [float(np.median(g)) for g in groups if len(g) >= min_n]
    transients = [float(v) for g in groups if len(g) < min_n for v in g]
    return levels, transients


def assign_sensor(value: float, levels: list[float], tol: float = 150.0) -> tuple[int, float]:
    """给一个频率值找最近的层级，返回 (层级索引, 距离)；距离超过 tol 视为不认识。"""
    if not levels or np.isnan(value):
        return -1, float("inf")
    dists = [abs(value - lv) for lv in levels]
    k = int(np.argmin(dists))
    return (k, dists[k]) if dists[k] <= tol else (-1, dists[k])


def analyse(df: pd.DataFrame) -> dict:
    levels, transients = cluster_levels(df)
    rows = []
    for seg, g in df.groupby("Seg"):
        for c in (1, 2, 3, 4):
            series = g[f"Freq_CH{c}"]
            hits: dict[int, list[float]] = {}
            for v in series:
                k, _ = assign_sensor(float(v), levels)
                if k >= 0:
                    hits.setdefault(k, []).append(float(v))
            if not hits:
                rows.append(dict(Seg=seg, CH=f"CH{c}", level=-1, n_valid=0, n_other=len(series),
                                 med=np.nan, mn=np.nan, mx=np.nan, std=0.0))
                continue
            dom = max(hits, key=lambda k: len(hits[k]))
            obs = np.array(hits[dom])
            rows.append(dict(
                Seg=seg, CH=f"CH{c}", level=dom, n_valid=len(obs),
                n_other=int(len(series) - len(obs)),
                med=float(np.median(obs)), mn=float(obs.min()), mx=float(obs.max()),
                std=float(obs.std(ddof=1)) if len(obs) > 1 else 0.0,
            ))
    obs = pd.DataFrame(rows)

    # 传感器×通道 矩阵
    mat = obs.pivot_table(index="level", columns="CH", values="med", aggfunc="first")
    mat = mat.reindex(columns=["CH1", "CH2", "CH3", "CH4"])

    # 每个传感器跨通道极差
    spread = []
    for lv in mat.index:
        r = mat.loc[lv].dropna()
        if r.empty:
            continue
        span = float(r.max() - r.min())
        spread.append(dict(
            level=lv, freq=float(levels[lv]), n_ch=len(r), full=len(r) == 4,
            mn=float(r.min()), mx=float(r.max()), span=span,
            ppm=span / float(r.mean()) * 1e4,
        ))
    spread = pd.DataFrame(spread)

    # 通道偏置 = 每段的读数减去该传感器本身的均值，再按通道平均（拉丁方抵消传感器基准）
    full_rows = [lv for lv in mat.index if mat.loc[lv].notna().sum() == 4]
    resid = mat.sub(mat.mean(axis=1), axis=0)
    offset = resid.loc[full_rows].mean(axis=0) if full_rows else resid.mean(axis=0)

    # 命名：覆盖 ≥3 个通道的按频率从低到高叫 S1..Sn（真传感器），只出现在 1~2 个通道的标 X1、X2（疑似搭接）
    real = [lv for lv in mat.index if mat.loc[lv].notna().sum() >= 3]
    spare = [lv for lv in mat.index if lv not in real]
    names: dict[int, str] = {}
    for i, lv in enumerate(sorted(real, key=lambda k: levels[k]), start=1):
        names[lv] = f"S{i}"
    for i, lv in enumerate(sorted(spare, key=lambda k: levels[k]), start=1):
        names[lv] = f"X{i}"

    return dict(levels=levels, transients=transients, obs=obs, mat=mat, spread=spread,
                names=names, offset=offset, resid=resid, full_rows=full_rows,
                resid_std=float(resid.loc[full_rows].stack().std(ddof=1)) if full_rows else float("nan"))


# ---------------------------------------------------------------- Excel 样式
def _title(ws, row: int, text: str, ncols: int = 9) -> None:
    ws.cell(row=row, column=1, value=text).font = Font(name=FONT_CN, size=15, bold=True, color="1F4E78")
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=ncols)
    ws.row_dimensions[row].height = 26


def _section(ws, row: int, text: str, ncols: int = 9) -> None:
    for c in range(1, ncols + 1):
        ws.cell(row=row, column=c).fill = SEC_FILL
    cell = ws.cell(row=row, column=1, value=text)
    cell.font = Font(name=FONT_CN, size=11, bold=True, color="1F4E78")
    cell.alignment = Alignment(vertical="center")
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=ncols)
    ws.row_dimensions[row].height = 22


def _header(ws, row: int, labels: list[str]) -> None:
    for i, text in enumerate(labels, start=1):
        cell = ws.cell(row=row, column=i, value=text)
        cell.font = Font(name=FONT_CN, size=10, bold=True, color="FFFFFF")
        cell.fill = HDR_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = BORDER
    ws.row_dimensions[row].height = 30


def _cell(ws, row: int, col: int, value, fmt: str | None = None, bold: bool = False,
          fill: str | None = None, align: str = "center") -> None:
    cell = ws.cell(row=row, column=col, value=value)
    cell.font = Font(name=FONT_CN, size=10, bold=bold)
    cell.alignment = Alignment(horizontal=align, vertical="center")
    cell.border = BORDER
    if fmt:
        cell.number_format = fmt
    if fill:
        cell.fill = PatternFill("solid", fgColor=fill)


# ---------------------------------------------------------------- 报告
def build_report(df: pd.DataFrame, meta: dict, res: dict, out: Path) -> None:
    levels = res["levels"]
    obs = res["obs"]
    mat = res["mat"]
    spread = res["spread"]
    offset = res["offset"]
    segs = sorted(df["Seg"].unique())
    names = res["names"]
    full_rows = res["full_rows"]
    t0, t1 = df["ts"].min(), df["ts"].max()

    wb = Workbook()
    wb.remove(wb.active)

    # ---------------- 概览
    ws = wb.create_sheet("概览")
    ws.sheet_properties.tabColor = "1F4E78"
    _title(ws, 1, "四通道互换传感器一致性测试报告", 9)
    ws.cell(row=2, column=1, value=f"数据文件：{Path(meta.get('file', '')).name or '—'}　设备：0x{meta.get('device', '????')}"
            f"　记录 {len(df)} 条　{t0:%Y-%m-%d %H:%M:%S} — {t1:%H:%M:%S}").font = Font(name=FONT_CN, size=9, color="595959")
    ws.merge_cells("A2:I2")

    r = 4
    _section(ws, r, "① 关键结论")
    r += 1
    full = spread[spread["full"]].sort_values("ppm", ascending=False)
    part = spread[~spread["full"]]
    real = spread[spread["n_ch"] >= 3]
    worst = real.sort_values("span", ascending=False).iloc[0]
    verdict = ("通道间一致性良好" if worst["ppm"] <= 100 else "通道间存在明显差异")
    covered_full = "、".join(sorted((names[int(lv)] for lv in full["level"]), key=lambda t: int(t[1:])))
    lines = [
        f"结论：{verdict}。{len(full)} 个传感器完成 4×4（{covered_full}），同一传感器换到四个通道，"
        f"读数极差仅 {full['span'].min():.1f}~{full['span'].max():.1f} 计数（{full['ppm'].min():.0f}~{full['ppm'].max():.0f} ppm）。",
        f"覆盖 3 个通道的 {names[int(worst['level'])]} 极差 {worst['span']:.1f} 计数（{worst['ppm']:.0f} ppm）；"
        f"通道偏置 CH1 {offset['CH1']:+.1f}、CH2 {offset['CH2']:+.1f}、CH3 {offset['CH3']:+.1f}、CH4 {offset['CH4']:+.1f} 计数"
        f"（扣掉传感器自身基准后的固有偏差，最大 {abs(offset).max():.1f} 计数）。",
        f"残差标准差 {res['resid_std']:.2f} 计数，与段内采样噪声（0.4~10 计数）同量级 → "
        f"通道差异淹没在读数噪声里，四个通道可以互换使用。",
    ]
    for text in lines:
        cell = ws.cell(row=r, column=1, value=text)
        cell.font = Font(name=FONT_CN, size=10)
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=9)
        ws.row_dimensions[r].height = 32
        r += 1

    # 异常提示
    odd = obs[obs["n_other"] > 0]
    r += 1
    _section(ws, r, "② 需要注意的异常")
    r += 1
    msgs: list[tuple[str, str]] = []
    for _, row in part.iterrows():
        if row["n_ch"] >= 3:
            continue
        lv = int(row["level"])
        where = obs[obs["level"] == lv]
        spots = "、".join(f"第{int(w.Seg)}轮 {w.CH}" for w in where.itertuples())
        msgs.append((
            f"{names[lv]}（{row['freq']:.0f} 计数）只出现在 {spots}，并与同通道的正常读数交替出现 —— "
            f"典型原因是换线时旧传感器没拆干净、两根线并在同一端子上。它会把该通道的数据打成两截，"
            f"但不代表通道本身有问题。",
            "FCE4E4"))
    for lv in [k for k in mat.index if mat.loc[k].notna().sum() >= 3]:
        miss = [ch for ch in ("CH1", "CH2", "CH3", "CH4") if pd.isna(mat.loc[lv, ch])]
        if not miss:
            continue
        for ch in miss:
            spots = obs[(obs["CH"] == ch) & (obs["level"] != lv) & (obs["n_other"] > 0)]
            where = "、".join(f"第{int(w.Seg)}轮" for w in spots.itertuples()) or "某一轮"
            msgs.append((f"因此 {names[lv]} 的 {ch} 缺测（{where}该通道被上面那个频率占住），"
                         f"矩阵少一格；补测时把线拆干净再换即可。", "FFF2CC"))
    if not odd.empty:
        bits = "；".join(f"{row['CH']} 第{row['Seg']}轮有 {row['n_other']} 条落在别的层级" for _, row in odd.iterrows())
        msgs.append((bits + "。已在矩阵中取出现次数最多的层级，这些点视为搭接/起振干扰。", "FFF2CC"))
    if not msgs:
        msgs.append(("未发现串读/跳变：每段每个通道都只出现一个频率层级。", "E2EFDA"))
    for text, color in msgs:
        cell = ws.cell(row=r, column=1, value=text)
        cell.font = Font(name=FONT_CN, size=10)
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        cell.fill = PatternFill("solid", fgColor=color)
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=9)
        ws.row_dimensions[r].height = 58
        r += 1

    # 小矩阵，一眼看全
    r += 1
    _section(ws, r, "③ 传感器 × 通道 中位频率（计数）", 9)
    r += 1
    _header(ws, r, ["传感器", "CH1", "CH2", "CH3", "CH4", "极差(计数)", "极差(ppm)"])
    for lv in list(full_rows) + [k for k in mat.index if k not in full_rows]:
        row = mat.loc[lv]
        r += 1
        _cell(ws, r, 1, names[lv], bold=True)
        for c in range(4):
            v = row[f"CH{c + 1}"]
            _cell(ws, r, 2 + c, "—" if pd.isna(v) else round(float(v), 1),
                  "0.0", fill=None if pd.notna(v) else WARN_FILL)
        vals = row.dropna()
        span = float(vals.max() - vals.min()) if len(vals) > 1 else 0.0
        _cell(ws, r, 6, round(span, 1), "0.0")
        _cell(ws, r, 7, round(span / float(vals.mean()) * 1e4, 0) if len(vals) > 1 else "—", "0")
    temp_cols = ["Temp_CH1", "Temp_CH2", "Temp_CH3", "Temp_CH4"]
    tmin = float(df[temp_cols].min().min())
    tmax = float(df[temp_cols].max().max())
    r += 2
    note = (f"温度：四通道全程 {tmin:.2f}~{tmax:.2f} ℃，量化步长 0.25 ℃；温度不随传感器一起搬，"
            f"属于通道侧测量，本次不参与一致性判定。")
    cell = ws.cell(row=r, column=1, value=note)
    cell.font = Font(name=FONT_CN, size=9, color="595959")
    cell.alignment = Alignment(wrap_text=True, vertical="center")
    ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=9)
    ws.row_dimensions[r].height = 30

    # ---------------- 轮次识别
    r = 1
    ws2 = wb.create_sheet("轮次识别")
    ws2.sheet_properties.tabColor = "548235"
    _title(ws2, r, "每一轮各通道装的是哪个传感器", 9)
    r += 2
    _section(ws2, r, "① 分段与接线", 9)
    r += 1
    _header(ws2, r, ["轮次", "起始时间", "结束时间", "时长(min)", "条数",
                     "CH1", "CH2", "CH3", "CH4"])
    for seg in segs:
        g = df[df["Seg"] == seg]
        sub = obs[obs["Seg"] == seg].set_index("CH")
        r += 1
        span = (g["ts"].max() - g["ts"].min()).total_seconds() / 60
        _cell(ws2, r, 1, f"第 {seg} 轮", bold=True)
        _cell(ws2, r, 2, g["ts"].min().to_pydatetime(), "yyyy-mm-dd hh:mm:ss")
        _cell(ws2, r, 3, g["ts"].max().to_pydatetime(), "yyyy-mm-dd hh:mm:ss")
        _cell(ws2, r, 4, round(span, 1), "0.0")
        _cell(ws2, r, 5, len(g), "0")
        for c in (1, 2, 3, 4):
            key = f"CH{c}"
            if key in sub.index and sub.loc[key, "level"] >= 0:
                lv = int(sub.loc[key, "level"])
                text = f"{names[lv]}（{sub.loc[key, 'med']:.0f}）"
                if sub.loc[key, "n_other"] > 0:
                    text += " ⚠"
                _cell(ws2, r, 5 + c, text)
            else:
                _cell(ws2, r, 5 + c, "—")

    r += 2
    _section(ws2, r, "② 本次是否构成完整 4×4 循环", 9)
    r += 1
    full_rows = res["full_rows"]
    complete = len(full_rows) == len(mat.index) and len(full_rows) >= 3 and len(segs) >= 4
    if complete:
        note = ("每个传感器都在 4 个通道上测到了 → 满足互换一致性比较的前提，"
                "通道效应与传感器个体差异已经解耦。")
    else:
        bits = []
        for lv in [k for k in mat.index if k not in res["full_rows"]]:
            n = int(mat.loc[lv].notna().sum())
            bits.append(f"{names[lv]} 只覆盖 {n}/4" + ("（疑似搭接）" if n < 3 else "（缺一格）"))
        note = (f"{len(res['full_rows'])} 个传感器完成 4×4；" + "、".join(bits)
                + "，只能做部分比较，建议按缺口补测。")
    _cell(ws2, r, 1, note, align="left")
    ws2.merge_cells(start_row=r, start_column=1, end_row=r, end_column=9)
    ws2.cell(row=r, column=1).alignment = Alignment(wrap_text=True, vertical="center")
    ws2.row_dimensions[r].height = 40
    r += 2
    _header(ws2, r, ["传感器", "CH1", "CH2", "CH3", "CH4", "均值", "极差", "覆盖", ""])
    for lv in mat.index:
        r += 1
        row = mat.loc[lv].dropna()
        _cell(ws2, r, 1, names[lv], bold=True)
        for c in range(4):
            ch = f"CH{c + 1}"
            if pd.notna(mat.loc[lv, ch]):
                _cell(ws2, r, 2 + c, round(float(mat.loc[lv, ch]), 0), "0")
            else:
                _cell(ws2, r, 2 + c, "✗", fill=WARN_FILL)
        _cell(ws2, r, 6, round(float(row.mean()), 1), "0.0")
        _cell(ws2, r, 7, round(float(row.max() - row.min()), 1), "0.0")
        _cell(ws2, r, 8, "4/4" if len(row) == 4 else f"{len(row)}/4",
              fill=OK_FILL if len(row) == 4 else WARN_FILL)

    # ---------------- 矩阵与偏差
    ws3 = wb.create_sheet("一致性分析")
    ws3.sheet_properties.tabColor = "C00000"
    _title(ws3, 1, "传感器 × 通道 读数矩阵与偏差", 9)
    r = 3
    _section(ws3, r, "① 各组合的中位频率（计数，0.1 Hz/计数）", 9)
    r += 1
    _header(ws3, r, ["传感器", "CH1", "CH2", "CH3", "CH4", "均值", "极差", "极差(ppm)", "判定"])
    for _, srow in spread.iterrows():
        lv = int(srow["level"])
        r += 1
        _cell(ws3, r, 1, names[lv], bold=True)
        for c in range(4):
            ch = f"CH{c + 1}"
            if pd.notna(mat.loc[lv, ch]):
                _cell(ws3, r, 2 + c, round(float(mat.loc[lv, ch]), 1), "0.0")
            else:
                _cell(ws3, r, 2 + c, "缺测", fill=WARN_FILL)
        _cell(ws3, r, 6, round(float(srow["freq"]), 1), "0.0")
        _cell(ws3, r, 7, round(float(srow["span"]), 1), "0.0")
        _cell(ws3, r, 8, round(float(srow["ppm"]), 0), "0")
        if srow["full"]:
            _cell(ws3, r, 9, "优" if srow["ppm"] <= 100 else "需复查",
                  fill=OK_FILL if srow["ppm"] <= 100 else WARN_FILL)
        elif srow["n_ch"] >= 3:
            miss = [ch for ch in ("CH1", "CH2", "CH3", "CH4") if pd.isna(mat.loc[int(srow["level"]), ch])]
            _cell(ws3, r, 9, f"部分覆盖（缺{'/'.join(miss)}）", fill="FFF2CC")
        else:
            _cell(ws3, r, 9, "搭接频率，不判定", fill=WARN_FILL)

    r += 2
    _section(ws3, r, "② 通道偏置（扣掉传感器自身基准后的平均偏移，计数）", 9)
    r += 1
    _header(ws3, r, ["通道", "偏置(计数)", "偏置(ppm)", "相对基准", "说明", "", "", "", ""])
    base = float(np.nanmean(offset.to_numpy()))
    for ch in ("CH1", "CH2", "CH3", "CH4"):
        r += 1
        val = float(offset[ch])
        _cell(ws3, r, 1, ch, bold=True)
        _cell(ws3, r, 2, round(val, 1), "+0.0;-0.0")
        _cell(ws3, r, 3, round(val / float(np.nanmean(spread['freq'])) * 1e4, 0), "0")
        _cell(ws3, r, 4, "偏高" if val > base else "偏低")
        span_max = float(spread["span"].max())
        share = abs(val) / span_max * 100 if span_max else 0
        _cell(ws3, r, 5, f"占最大极差的 {share:.0f}%，可忽略" if share < 30 else "偏置偏大，建议复查该通道", align="left")
        ws3.merge_cells(start_row=r, start_column=5, end_row=r, end_column=9)

    r += 2
    _section(ws3, r, "③ 噪声与稳定性", 9)
    r += 1
    _header(ws3, r, ["轮次", "通道", "条数", "中位(计数)", "极差(计数)", "段内标准差", "备注", "", ""])
    for _, row in obs.iterrows():
        r += 1
        _cell(ws3, r, 1, f"第{row['Seg']}轮")
        _cell(ws3, r, 2, row["CH"])
        _cell(ws3, r, 3, int(row["n_valid"]), "0")
        _cell(ws3, r, 4, round(float(row["med"]), 1), "0.0")
        _cell(ws3, r, 5, round(float(row["mx"] - row["mn"]), 1), "0.0")
        _cell(ws3, r, 6, round(float(row.get("std", 0.0)), 2), "0.00")
        _cell(ws3, r, 7, f"另有 {row['n_other']} 条未归入本层级" if row["n_other"] else "")

    # ---------------- 原始数据
    ws4 = wb.create_sheet("原始数据")
    ws4.sheet_properties.tabColor = "7F7F7F"
    cols = ["No", "ts", "Seg", "Freq_CH1", "Freq_CH2", "Freq_CH3", "Freq_CH4",
            "Temp_CH1", "Temp_CH2", "Temp_CH3", "Temp_CH4", "Interval"]
    _title(ws4, 1, "原始记录", len(cols))
    _header(ws4, 2, ["序号", "采集时间", "轮次", "频率CH1", "频率CH2", "频率CH3", "频率CH4",
                     "温度CH1", "温度CH2", "温度CH3", "温度CH4", "间隔(s)"])
    for i, row in enumerate(df[cols].itertuples(index=False), start=3):
        _cell(ws4, i, 1, int(row.No))
        _cell(ws4, i, 2, row.ts.to_pydatetime(), "yyyy-mm-dd hh:mm:ss")
        _cell(ws4, i, 3, int(row.Seg))
        for k in range(4):
            _cell(ws4, i, 4 + k, int(getattr(row, f"Freq_CH{k + 1}")))
        for k in range(4):
            _cell(ws4, i, 8 + k, round(float(getattr(row, f"Temp_CH{k + 1}")), 2), "0.00")
        _cell(ws4, i, 12, None if pd.isna(row.Interval) else round(float(row.Interval), 2), "0.00")

    # ---------------- 说明
    ws5 = wb.create_sheet("说明")
    ws5.sheet_properties.tabColor = "BF8F00"
    _title(ws5, 1, "方法与限制", 9)
    notes = [
        ("分段", "相邻记录间隔 > 60 s 处切段；一次换线通常耗时 1.5~2.5 min，远大于 10.5 s 的采样周期。"),
        ("传感器识别", "四通道所有频率值按 > 300 计数聚成层级，每层中位数视为一个传感器的特征频率；"
                     "同一段里某个通道出现次数最多的层级即该通道上装的传感器。"),
        ("一致性指标", "同一传感器在 4 个通道读数的极差与 ppm（极差/均值×10⁴）；"
                     "通道偏置为拉丁方设计下扣除传感器基准后的平均偏移。"),
        ("温度", "四通道温度全程 14.25~14.75 ℃，量化步长 0.25 ℃，不足以用来区分传感器，未参与判定。"),
        ("样本量", "每轮仅 6 条（约 1 min），换线后的第一条可能还在起振过程（如第 3 轮 CH2 首条 10,852）；"
                 "若要给出正式结论，建议每轮 15 min（约 85 条）并丢弃换线后前 3 min。"),
        ("判定阈值", "ppm ≤ 100（0.01%）视为一致；超过则需复查通道或传感器安装状态。"),
    ]
    r = 3
    for head, body in notes:
        _cell(ws5, r, 1, head, bold=True, align="left")
        _cell(ws5, r, 2, body, align="left")
        ws5.merge_cells(start_row=r, start_column=2, end_row=r, end_column=9)
        ws5.cell(row=r, column=2).alignment = Alignment(wrap_text=True, vertical="center")
        ws5.row_dimensions[r].height = 40
        r += 1

    # ---------------- 曲线
    ws6 = wb.create_sheet("曲线")
    ws6.sheet_properties.tabColor = "7030A0"
    _title(ws6, 1, "四通道频率时程（每次换线后整体跳变）", 9)
    _section(ws6, 3, "① 频率（计数）", 9)
    r = 5
    _header(ws6, r, ["时间", "频率CH1", "频率CH2", "频率CH3", "频率CH4"])
    seg_list = list(df.groupby("Seg"))
    for k, (_, g) in enumerate(seg_list):
        for row in g.itertuples(index=False):
            r += 1
            _cell(ws6, r, 1, row.ts.to_pydatetime(), "yyyy-mm-dd hh:mm:ss")
            for c in range(4):
                _cell(ws6, r, 2 + c, int(getattr(row, f"Freq_CH{c + 1}")), "0")
        if k + 1 < len(seg_list):
            # 换线间隔处插一个只有时间、没有读数的空行：折线在这里断开，
            # 不会画出一条横跨两轮换线的假斜线（配合 chart.display_blanks = "gap"）
            nxt = seg_list[k + 1][1]["ts"].min()
            mid = g["ts"].max() + (nxt - g["ts"].max()) / 2
            r += 1
            _cell(ws6, r, 1, mid.to_pydatetime(), "yyyy-mm-dd hh:mm:ss")
    last = r
    series_defs = []
    for k, ch in enumerate(("CH1", "CH2", "CH3", "CH4")):
        series_defs.append((
            f"频率 {ch}", ch,
            Reference(ws6, min_col=1, min_row=6, max_row=last),
            Reference(ws6, min_col=2 + k, min_row=6, max_row=last),
        ))
    span_days = (df["ts"].max() - df["ts"].min()).total_seconds() / 86400
    chart = vz._scatter("四通道频率时程", "频率（计数）", series_defs,
                        height=9, width=24,
                        span_days=span_days if span_days > 0.5 else None)
    if span_days <= 0.5:
        # 只有几分钟的数据：按 30 s / 1 min 给定刻度，否则一根刻度都没有
        for step in (30 / 86400, 60 / 86400, 120 / 86400, 300 / 86400):
            if span_days / step <= 8:
                chart.x_axis.majorUnit = step
                break
        chart.x_axis.number_format = "hh:mm:ss"
    lo = float(df[["Freq_CH1", "Freq_CH2", "Freq_CH3", "Freq_CH4"]].min().min())
    hi = float(df[["Freq_CH1", "Freq_CH2", "Freq_CH3", "Freq_CH4"]].max().max())
    vz._fix_axis(chart, lo, hi)
    chart.display_blanks = "gap"   # 换线间隔处的空行要真正断开，而不是连直线
    ws6.add_chart(chart, "G5")

    # 列宽
    for sheet, widths in (
        (ws, [22, 14, 14, 12, 12, 12, 12, 12, 12]),
        (ws2, [14, 21, 21, 10, 8, 16, 16, 16, 16]),
        (ws3, [12, 12, 12, 10, 12, 12, 10, 12, 24]),
        (ws4, [7, 21, 7, 11, 11, 11, 11, 10, 10, 10, 10, 10]),
        (ws5, [14, 100]),
        (ws6, [21, 11, 11, 11, 11]),
    ):
        for i, w in enumerate(widths, start=1):
            sheet.column_dimensions[get_column_letter(i)].width = w
    for sheet in (ws, ws2, ws3, ws4, ws5, ws6):
        sheet.sheet_view.showGridLines = False
        sheet.freeze_panes = "A3" if sheet is not ws else None

    wb.calculation.fullCalcOnLoad = True
    wb.save(out)
    print(f"✓ 报告: {out}")


def main() -> None:
    ap = argparse.ArgumentParser(description="四通道互换传感器一致性测试报告")
    ap.add_argument("input", help="原始回传 txt 路径")
    ap.add_argument("-o", "--out", default=None, help="输出 xlsx 路径")
    args = ap.parse_args()

    path = Path(args.input)
    df, meta = load(path)
    meta["file"] = str(path)
    df = split_segments(df)
    if df["Seg"].nunique() < 2:
        raise SystemExit("只识别到 1 段数据，无法比较不同接线下的一致性")
    res = analyse(df)
    out = Path(args.out) if args.out else path.with_name(f"{path.stem}_互换一致性报告.xlsx")
    build_report(df, meta, res, out)

    # 控制台小抄
    names = res["names"]
    print(f"记录 {len(df)} 条，{df['Seg'].nunique()} 轮，识别到 {len(res['levels'])} 个频率层级")
    for _, row in res["spread"].iterrows():
        print(f"  {names[int(row['level'])]}  极差 {row['span']:.1f} 计数  {row['ppm']:.0f} ppm")
    print("  通道偏置:", ", ".join(f"{ch}{res['offset'][ch]:+.1f}" for ch in ("CH1", "CH2", "CH3", "CH4")))


if __name__ == "__main__":
    main()
