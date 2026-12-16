"""把两台设备（或多份 155 格式文件）整合成一份对比工作簿。

    python 双设备整合.py 文件A 文件B [--out 输出.xlsx]

产出页签：概览 / 分列数据 / 通道对比 / 小时均值 / 曲线 / 说明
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


def _sheet_title(ws, text: str, span: int = 10) -> None:
    vz._title(ws, 1, text, span)


def _header(ws, row: int, heads, start_col: int = 1):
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


def load(paths: list[Path]) -> list[dict]:
    out = []
    for p in paths:
        df, meta = vz.parse_source(p)
        df = df.reset_index(drop=True)
        dev = meta.get("device", "—")
        out.append({
            "path": p,
            "name": p.name,
            "device": dev,
            "df": df,
            "meta": meta,
            "label": f"{dev}（{p.stem[-8:]}）",
        })
    return out


def overlap_window(entries: list[dict]) -> tuple[pd.Timestamp, pd.Timestamp]:
    lo = max(e["df"].ts.iloc[0] for e in entries)
    hi = min(e["df"].ts.iloc[-1] for e in entries)
    return lo, hi


def robust_sigma(s: pd.Series, thresh: float = 60.0) -> float:
    """先按中位数剔除跳点再算标准差。

    数据是整数量化（0.1 Hz/计数），纯 MAD 会退化成 1.48 这种没信息量的数；
    去掉极少数坏点后的标准差才能反映真实抖动。
    """
    v = s.dropna()
    if len(v) < 5:
        return float("nan")
    keep = (v - v.median()).abs() <= thresh
    return float(v[keep].std())


def glitches(df: pd.DataFrame, thresh: float = 60.0) -> list[tuple]:
    """找出"单点跳出去又跳回来"的坏点（窗口 5 点中位数 ± thresh 之外，且两侧都正常）。"""
    out = []
    for ch in CHANNELS:
        s = df[f"Freq_{ch}"].astype(float)
        med = s.rolling(5, center=True, min_periods=3).median()
        dev = (s - med).abs()
        hit = dev > thresh
        if not hit.any():
            continue
        for i in np.where(hit.to_numpy())[0]:
            if 0 < i < len(s) - 1 and not hit.iloc[i - 1] and not hit.iloc[i + 1]:
                out.append((df.ts.iloc[i], ch, round(float(s.iloc[i])), round(float(med.iloc[i]))))
    return out


def build(entries: list[dict], out_path: Path) -> Path:
    wb = Workbook()
    wb.remove(wb.active)
    names = [e["device"] for e in entries]
    lo, hi = overlap_window(entries)

    # ---------------- 概览
    ws = wb.create_sheet("概览")
    ws.sheet_view.showGridLines = False
    _sheet_title(ws, "多设备振弦式应变数据整合报告", 10)
    ws["A2"] = (f"数据源 {len(entries)} 份 ｜ 总记录 {sum(len(e['df']) for e in entries):,} 条 ｜ "
                f"重叠时段 {lo:%Y-%m-%d %H:%M} ~ {hi:%Y-%m-%d %H:%M}"
                f"（{(hi - lo).total_seconds() / 3600:.1f} h）")
    ws["A2"].font = Font(name=vz.FONT_CN, size=9, color="595959")

    glitch_map = {}
    for e in entries:
        glitch_map[e["device"]] = glitches(e["df"])

    vz._section(ws, 4, "① 各数据源概况", 10)
    _header(ws, 5, ["设备", "文件", "记录数", "首条", "末条", "时长(h)", "批次", "间隔中位(s)", "最大间隔(s)", "零值 / 异常单点"])
    r = 6
    for e in entries:
        df = e["df"]
        vals = [
            e["device"], e["name"], f"{len(df):,}",
            df.ts.iloc[0].strftime("%m-%d %H:%M"), df.ts.iloc[-1].strftime("%m-%d %H:%M"),
            round((df.ts.iloc[-1] - df.ts.iloc[0]).total_seconds() / 3600, 1),
            int(df.Burst.max()), round(float(df.Interval.median()), 2),
            round(float(df.Interval.max()), 1),
            f"{int(e['meta'].get('zero_records', 0))} / {len(glitch_map[e['device']])} 个",
        ]
        for j, v in enumerate(vals, start=1):
            c = _cell(ws, r, j, v, "#,##0" if j == 3 else None)
            if j == 1:
                c.font = Font(name=vz.FONT_CN, size=10, bold=True)
            if r % 2 == 0:
                c.fill = PatternFill("solid", fgColor=BAND)
        r += 1

    # 通道对比（重叠期内）
    vz._section(ws, r + 1, "② 四通道读数对比（重叠期内）", 10)
    hr = r + 2
    _header(ws, hr, ["通道", *[f"{n} 均值" for n in names], "极差(计数)",
                     *[f"{n} σ" for n in names], "同步相关 r"])
    r = hr + 1
    sub = [e["df"][(e["df"].ts >= lo) & (e["df"].ts <= hi)] for e in entries]
    glitch_count = {e["device"]: len(glitches(e["df"])) for e in entries}

    def tenmin(s: pd.DataFrame, ch: str) -> pd.Series:
        d = s.set_index("ts")[f"Freq_{ch}"].astype(float)
        d = d.where(d >= vz.MIN_FREQ)
        return d.resample("10min").mean()

    for ch in CHANNELS:
        series = [s[f"Freq_{ch}"].astype(float) for s in sub]
        series = [s.where(s >= vz.MIN_FREQ) for s in series]
        means = [float(s.mean()) for s in series]
        vals = [ch, *[round(m, 1) for m in means], round(max(means) - min(means), 1),
                *[round(robust_sigma(s), 2) for s in series], ""]
        for j, v in enumerate(vals, start=1):
            c = _cell(ws, r, j, v, "#,##0.0" if 2 <= j <= 2 + len(names) else None)
            if j == 1:
                c.font = Font(name=vz.FONT_CN, size=10, bold=True, color=vz.CH_COLORS[ch])
            if r % 2 == 0:
                c.fill = PatternFill("solid", fgColor=BAND)
        if len(sub) > 1:
            a, b = tenmin(sub[0], ch), tenmin(sub[1], ch)
            both = pd.concat([a, b], axis=1, keys=["a", "b"]).dropna()
            if len(both) > 3:
                rc = float(both["a"].corr(both["b"]))
                _cell(ws, r, len(vals), round(rc, 3), "0.000")
        r += 1

    ws["A" + str(r + 2)] = ("说明：两台设备的绝对频率不能直接比大小（传感器不同、标定不同），"
                            "这里比的是各自在重叠期内的均值与波动；同一台设备跨时段的变化才代表结构变化。")
    ws["A" + str(r + 2)].font = Font(name=vz.FONT_CN, size=9, color="C00000")

    # ③ 异常单点明细
    nxt = r + 4
    vz._section(ws, nxt, "③ 异常单点（跳出去又在下一个点跳回来，多为瞬时失振/干扰，不是结构变化）", 10)
    _header(ws, nxt + 1, ["设备", "时间", "通道", "读数(计数)", "邻近中位", "偏离"])
    gr = nxt + 2
    total = 0
    for e in entries:
        for t, ch, v, ref in glitches(e["df"])[:20]:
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

    for i, w in enumerate([12, 26, 11, 12, 12, 9, 8, 12, 12, 11, 11], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    # ---------------- 分列数据
    ws = wb.create_sheet("分列数据")
    ws.sheet_view.showGridLines = False
    _sheet_title(ws, "分列数据（左：%s ｜ 右：%s）" % (names[0], names[1] if len(names) > 1 else ""), 20)
    block_w = 10
    for j, e in enumerate(entries[:3]):
        c0 = 1 + j * (block_w + 1)
        # 第 1 行是整页标题（已合并），分块标题放第 2 行
        title = ws.cell(row=2, column=c0, value=f"设备 {e['device']}（{len(e['df']):,} 条）")
        title.font = Font(name=vz.FONT_CN, size=11, bold=True, color="FFFFFF")
        title.fill = PatternFill("solid", fgColor=HEAD_FILL)
        title.alignment = Alignment(horizontal="center", vertical="center")
        ws.merge_cells(start_row=2, start_column=c0, end_row=2, end_column=c0 + block_w - 1)
        heads = ["序号", "时间", *[f"F{c[-1]}" for c in CHANNELS], *[f"T{c[-1]}" for c in CHANNELS]]
        _header(ws, 3, heads, start_col=c0)
        df = e["df"]
        for i, row in enumerate(df.itertuples(index=False), start=4):
            _cell(ws, i, c0, int(row.No))
            _cell(ws, i, c0 + 1, row.ts.to_pydatetime(), "yyyy-mm-dd hh:mm:ss")
            for k, ch in enumerate(CHANNELS):
                v = getattr(row, f"Freq_{ch}")
                _cell(ws, i, c0 + 2 + k, int(v) if pd.notna(v) else None, "#,##0")
            for k, ch in enumerate(CHANNELS):
                v = getattr(row, f"Temp_{ch}")
                _cell(ws, i, c0 + 6 + k, round(float(v), 2) if pd.notna(v) else None, "0.00")
    for j in range(len(entries[:3])):
        c0 = 1 + j * (block_w + 1)
        ws.column_dimensions[get_column_letter(c0)].width = 7
        ws.column_dimensions[get_column_letter(c0 + 1)].width = 19
        for k in range(2, block_w):
            ws.column_dimensions[get_column_letter(c0 + k)].width = 10
        ws.column_dimensions[get_column_letter(c0 + block_w)].width = 3
    ws.freeze_panes = "A4"

    # ---------------- 通道对比（按小时）
    ws = wb.create_sheet("小时均值")
    ws.sheet_view.showGridLines = False
    _sheet_title(ws, "逐小时均值（对比两台的走势）", 14)
    hourly = []
    for e in entries:
        d = e["df"].set_index("ts")
        agg = {f"Freq_{ch}": "mean" for ch in CHANNELS}
        agg.update({f"Temp_{ch}": "mean" for ch in ("CH1",)})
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

    # ---------------- 曲线（每通道一张，两台叠一起）
    h = wb.create_sheet("绘图数据")
    h.sheet_state = "hidden"
    heads = []
    for j in range(len(entries)):
        heads += [f"时间{j + 1}"] + [f"F{j + 1}-{c}" for c in CHANNELS] + [f"T{j + 1}"]
    h.append(heads)
    for j, e in enumerate(entries):
        c0 = 1 + j * 6
        for i, row in enumerate(e["df"].itertuples(index=False), start=2):
            h.cell(row=i, column=c0, value=row.ts.to_pydatetime())
            for k, ch in enumerate(CHANNELS):
                v = getattr(row, f"Freq_{ch}")
                h.cell(row=i, column=c0 + 1 + k, value=(float(v) if pd.notna(v) and v >= vz.MIN_FREQ else None))
            tv = getattr(row, "Temp_CH1")
            h.cell(row=i, column=c0 + 5, value=(float(tv) if pd.notna(tv) and tv else None))

    ws = wb.create_sheet("曲线")
    ws.sheet_view.showGridLines = False
    _sheet_title(ws, "四通道对比曲线（每通道一张）", 12)
    ws["A2"] = ("注：CH1 两台量级接近（差约 10 计数），直接画绝对值；CH2~CH4 两台量级差几千计数，"
                "改画「相对各自中位的偏差」，才看得出走势是否一致。绝对值见「概览」与「分列数据」。")
    ws["A2"].font = Font(name=vz.FONT_CN, size=9, color="595959")

    # 每台设备每通道的中位值，用于 CH2~CH4 的偏差曲线
    med = {}
    for j, e in enumerate(entries):
        for ch in CHANNELS:
            s = e["df"][f"Freq_{ch}"].astype(float)
            med[(j, ch)] = float(s[s >= vz.MIN_FREQ].median())

    # 偏差数据（隐藏）
    hd = wb.create_sheet("偏差数据")
    hd.sheet_state = "hidden"
    heads = []
    for j in range(len(entries)):
        heads += [f"时间{j + 1}"] + [f"D{j + 1}-{c}" for c in CHANNELS]
    hd.append(heads)
    for j, e in enumerate(entries):
        c0 = 1 + j * 5
        for i, row in enumerate(e["df"].itertuples(index=False), start=2):
            hd.cell(row=i, column=c0, value=row.ts.to_pydatetime())
            for k, ch in enumerate(CHANNELS):
                v = getattr(row, f"Freq_{ch}")
                if pd.notna(v) and v >= vz.MIN_FREQ:
                    dev = float(v) - med[(j, ch)]
                    # 单点坏值（|偏差|>60）留空，否则它会把整张图的纵轴撑开
                    if abs(dev) <= 60:
                        hd.cell(row=i, column=c0 + 1 + k, value=round(dev, 1))

    anchor_row = 4
    for k, ch in enumerate(CHANNELS):
        series = []
        raw = ch == "CH1"
        for j, e in enumerate(entries):
            n = len(e["df"]) + 1
            if raw:
                xref = Reference(h, min_col=1 + j * 6, min_row=2, max_row=n)
                yref = Reference(h, min_col=2 + j * 6 + k, min_row=2, max_row=n)
            else:
                xref = Reference(hd, min_col=1 + j * 5, min_row=2, max_row=n)
                yref = Reference(hd, min_col=2 + j * 5 + k, min_row=2, max_row=n)
            series.append((f"{e['device']} {ch}", DEV_COLORS[j % len(DEV_COLORS)], xref, yref))
        title = f"频率 {ch}（计数）" if raw else f"频率 {ch} 偏差（计数，相对各自中位）"
        ytitle = "频率 (计数)" if raw else "偏差 (计数)"
        chart = vz._scatter(title, ytitle, series, height=8.0, width=24,
                            span_days=(hi - lo).total_seconds() / 86400)
        for s in chart.series:      # 几千个点，圆点会糊成一条带，这里只画线
            s.marker.symbol = "none"
            s.graphicalProperties.line.width = 18000
        if raw:
            vals = [float(v) for e in entries for v in e["df"][f"Freq_{ch}"].dropna() if v >= vz.MIN_FREQ]
        else:
            vals = [v - med[(j, ch)] for j, e in enumerate(entries)
                    for v in e["df"][f"Freq_{ch}"].dropna() if v >= vz.MIN_FREQ]
            vals = [v for v in vals if abs(v) <= 60]
        if vals:
            vz._fix_axis(chart, min(vals), max(vals))
        ws.add_chart(chart, f"A{anchor_row}")
        anchor_row += 17

    series = []
    # 温度被量化到 0.25 ℃，4000 个原始点画出来是"条形码"；改用 10 min 均值，
    # 两台设备的走势叠在一起才看得清（原始值仍在「分列数据」里）
    h2 = wb.create_sheet("温度10min")
    h2.sheet_state = "hidden"
    h2.append(["时间"] + [f"{e['device']} 温度" for e in entries])
    resampled = []
    for e in entries:
        d = e["df"].set_index("ts")["Temp_CH1"].astype(float)
        d = d.where(d > 0)
        resampled.append(d.resample("10min").mean())
    idx2 = sorted(set().union(*[s.index for s in resampled]))
    for i, t in enumerate(idx2, start=2):
        h2.cell(row=i, column=1, value=t.to_pydatetime())
        for j, s in enumerate(resampled):
            if t in s.index and pd.notna(s.loc[t]):
                h2.cell(row=i, column=2 + j, value=round(float(s.loc[t]), 3))
    n2 = len(idx2) + 1
    for j, e in enumerate(entries):
        series.append((f"{e['device']} 温度", DEV_COLORS[j % len(DEV_COLORS)],
                       Reference(h2, min_col=1, min_row=2, max_row=n2),
                       Reference(h2, min_col=2 + j, min_row=2, max_row=n2)))
    chart = vz._scatter("温度 CH1（℃，10 min 均值）", "温度 (℃)", series, height=8.0, width=24,
                        span_days=(hi - lo).total_seconds() / 86400)
    for s in chart.series:
        s.marker.symbol = "none"
        s.graphicalProperties.line.width = 18000
    ws.add_chart(chart, f"A{anchor_row}")

    # ---------------- 说明
    ws = wb.create_sheet("说明")
    ws.sheet_view.showGridLines = False
    _sheet_title(ws, "整合说明", 10)
    ws.column_dimensions["A"].width = 118
    lines = [
        "一、数据来源",
        *[f"{e['device']}：{e['name']}，{len(e['df']):,} 条，"
          f"{e['df'].ts.iloc[0]:%Y-%m-%d %H:%M} ~ {e['df'].ts.iloc[-1]:%Y-%m-%d %H:%M}" for e in entries],
        "",
        "二、整合方式",
        "「分列数据」左中右并排：每台设备各一块（序号 / 时间 / 频率 CH1~CH4 / 温度 CH1~CH4），按各自的序号对齐。",
        "两台设备采样互相独立（各 10.52 s 一条，相位不同），行号对齐只用于并排查看，不代表同一时刻。",
        "「小时均值」把两台各自按整点聚合，用于看趋势是否一致。",
        "「曲线」每个通道一张图，两台设备的同通道画在一起，看形状与相关性。",
        "",
        "三、可比性提醒",
        "不同设备 = 不同传感器 + 不同标定，绝对频率不可直接相减；",
        "只有同一台设备、同一通道、前后时段的变化才代表结构或受力变化。",
        "",
        "四、单位与换算",
        "频率 0.1 Hz/计数；温度 原始值/16 = ℃；应变 ε = k(f² − f0²) 需厂家标定系数 k 与初始频率 f0。",
        "",
        "五、生成信息",
        f"生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}；工具：双设备整合.py（复用 振弦应变解析.py 的解析与绘图）。",
    ]
    r = 3
    for text in lines:
        c = ws.cell(row=r, column=1, value=text)
        c.font = Font(name=vz.FONT_CN, size=11 if text[:2] in ("一、", "二、", "三、", "四、", "五、") else 10,
                      bold=text[:2] in ("一、", "二、", "三、", "四、", "五、"),
                      color=vz.COLOR_TITLE if text[:2] in ("一、", "二、", "三、", "四、", "五、") else "262626")
        c.alignment = Alignment(vertical="center", wrap_text=False)
        r += 1

    wb.calculation.fullCalcOnLoad = True
    wb.save(out_path)
    return out_path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("inputs", nargs="+", help="两个及以上 155 格式数据文件")
    ap.add_argument("-o", "--out", default="", help="输出 xlsx 路径")
    args = ap.parse_args()

    paths = [Path(p) for p in args.inputs]
    entries = load(paths)
    if args.out:
        out = Path(args.out)
    else:
        lo = entries[0]["df"].ts.iloc[0]
        hi = max(e["df"].ts.iloc[-1] for e in entries)
        out = Path(f"{lo:%m%d}-{hi:%m%d}双设备整合数据.xlsx")
    build(entries, out)
    print(f"✓ 工作簿: {out.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
