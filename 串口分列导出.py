"""把「边收边解析」的 CSV 按设备分列排布（两台设备左右并排，各自独立编号）。

用法：
    python 串口分列导出.py                        # 读 串口实时数据_1511.csv
    python 串口分列导出.py --csv xxx.csv -o out.xlsx
    python 串口分列导出.py --split-csv            # 额外输出一份分列 CSV
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import statistics
import sys

import pandas as pd
from openpyxl import Workbook
from openpyxl.chart import Reference, ScatterChart, Series
from openpyxl.chart.axis import ChartLines
from openpyxl.chart.marker import Marker
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.chart.text import RichText
from openpyxl.drawing.text import (CharacterProperties, Paragraph, ParagraphProperties,
                                   RichTextProperties)
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

# x 轴刻度候选（秒）
TICK_CHOICES = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600)


def pick_tick(span_seconds: float) -> int:
    """让横轴大约 6~10 格。"""
    target = max(span_seconds / 8.0, 0.5)
    for t in TICK_CHOICES:
        if t >= target:
            return t
    return TICK_CHOICES[-1]

CH = ("CH1", "CH2", "CH3", "CH4")
COLORS = {"CH1": "1F4E78", "CH2": "C00000", "CH3": "548235", "CH4": "BF8F00"}
HEAD_FILL = PatternFill("solid", fgColor="1F3864")
SUB_FILL = PatternFill("solid", fgColor="2E5496")
THIN = Side(style="thin", color="BFBFBF")
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


def clock_offsets(log_path: str) -> dict[str, float]:
    """从采集日志里取「到达时刻 − 设备时间戳」，按设备取中位数（秒）。"""
    import re
    pat = re.compile(r"^(\d{2}):(\d{2}):(\d{2}) #\s*\d+ (\d{2}):(\d{2}):(\d{2})\.(\d{3})  (0x[0-9A-Fa-f]{4})")
    got: dict[str, list[float]] = {}
    try:
        with open(log_path, encoding="utf-8") as fh:
            for line in fh:
                m = pat.match(line.strip())
                if not m:
                    continue
                ah, am, asec, ph, pmin, psec, pms, dev = m.groups()
                arrive = int(ah) * 3600 + int(am) * 60 + int(asec)
                pkt = int(ph) * 3600 + int(pmin) * 60 + int(psec) + int(pms) / 1000.0
                d = arrive - pkt
                if d > 43200:      # 跨零点
                    d -= 86400
                elif d < -43200:
                    d += 86400
                got.setdefault(dev.upper(), []).append(d)
    except FileNotFoundError:
        return {}
    return {k: statistics.median(v) for k, v in got.items()}


def load(path: str) -> tuple[dict[str, pd.DataFrame], dict]:
    df = pd.read_csv(path)
    df["时间"] = pd.to_datetime(df["时间"])
    df = df.sort_values("时间", kind="stable")
    meta = {
        "source": path,
        "rows": len(df),
        "t0": df["时间"].min(),
        "t1": df["时间"].max(),
    }
    groups: dict[str, pd.DataFrame] = {}
    for dev, g in df.groupby("设备", sort=False):
        g = g.sort_values("时间", kind="stable").reset_index(drop=True)
        if "序号" in g.columns:
            g = g.drop(columns=["序号"])
        g.insert(0, "序号", range(1, len(g) + 1))
        groups[dev] = g
    return groups, meta


def split_table(groups: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """按设备内序号对齐成一张宽表：每台设备占 序号/时间/F1..F4/T1..T4 十列。"""
    blocks = []
    for dev, g in groups.items():
        part = pd.DataFrame({"序号": g["序号"], "时间": g["时间"]})
        for i, c in enumerate(CH, start=1):
            part[f"F{i}"] = g[f"频率{c}"]
        for i, c in enumerate(CH, start=1):
            part[f"T{i}"] = g[f"温度{c}"]
        part.columns = pd.MultiIndex.from_product([[dev], part.columns])
        blocks.append(part)
    return pd.concat(blocks, axis=1)


def write_sheet(wb: Workbook, wide: pd.DataFrame) -> None:
    ws = wb.create_sheet("分列数据")
    devs = list(dict.fromkeys(wide.columns.get_level_values(0)))
    col = 1
    spans = {}
    for dev in devs:
        sub = wide[dev]
        start = col
        ws.cell(row=1, column=start, value=f"设备 {dev}（{len(sub.dropna(how='all'))} 条）")
        ws.merge_cells(start_row=1, start_column=start, end_row=1, end_column=start + len(sub.columns) - 1)
        c = ws.cell(row=1, column=start)
        c.font = Font(bold=True, size=12, color="FFFFFF")
        c.fill = HEAD_FILL
        c.alignment = Alignment(horizontal="center")
        for j, name in enumerate(sub.columns):
            h = ws.cell(row=2, column=start + j, value=name)
            h.font = Font(bold=True, color="FFFFFF")
            h.fill = SUB_FILL
            h.alignment = Alignment(horizontal="center")
            h.border = BOX
        for r in range(len(sub)):
            ts = sub["时间"].iloc[r]
            seq = sub["序号"].iloc[r]
            cell = ws.cell(row=3 + r, column=start,
                           value=None if pd.isna(seq) else int(seq))
            cell.border = BOX
            cell = ws.cell(row=3 + r, column=start + 1,
                           value=ts.to_pydatetime() if pd.notna(ts) else None)
            cell.number_format = "yyyy-mm-dd hh:mm:ss"
            cell.border = BOX
            for k in range(8):                        # F1..F4 后接 T1..T4
                v = sub.iloc[r, 2 + k]
                cell = ws.cell(row=3 + r, column=start + 2 + k,
                               value=None if pd.isna(v) else (float(v) if k >= 4 else int(v)))
                cell.number_format = "0.00" if k >= 4 else "0"
                cell.border = BOX
        spans[dev] = (start, start + len(sub.columns) - 1)
        ws.column_dimensions[get_column_letter(start)].width = 6
        ws.column_dimensions[get_column_letter(start + 1)].width = 21
        for j in range(2, len(sub.columns)):
            ws.column_dimensions[get_column_letter(start + j)].width = 10
        col = start + len(sub.columns) + 1      # 设备之间空一列
    ws.freeze_panes = "C3"
    ws.sheet_view.zoomScale = 90
    return spans


def add_charts(wb: Workbook, wide: pd.DataFrame, spans: dict) -> None:
    """横轴用「距首条多少分钟」的纯数值：WPS 对日期坐标轴的刻度处理不可靠。"""
    data = wb["分列数据"]
    helper = wb.create_sheet("曲线数据")
    helper.sheet_state = "hidden"
    helper["A1"] = "设备/相对时间"
    ws = wb.create_sheet("曲线")
    ws.sheet_view.showGridLines = False
    ws["B2"] = "两台设备分列时程曲线（左：0x0131，右：0xAA31；横轴为距各设备首条的时间）"
    ws["B2"].font = Font(bold=True, size=12)

    col = 1
    spans_helper = {}
    for dev in spans:
        g = wide[dev]
        ts = g["时间"]
        t0 = ts.dropna().iloc[0]
        helper.cell(row=1, column=col, value=f"{dev} 分钟")
        for i, c in enumerate(CH, start=1):
            helper.cell(row=1, column=col + i, value=f"F{i}")
            helper.cell(row=1, column=col + 4 + i, value=f"T{i}")
        for r in range(len(g)):
            if pd.isna(ts.iloc[r]):
                continue
            helper.cell(row=2 + r, column=col,
                        value=round((ts.iloc[r] - t0).total_seconds() / 60.0, 3))
            for k in range(4):
                v = g.iloc[r, 2 + k]
                helper.cell(row=2 + r, column=col + 1 + k, value=None if pd.isna(v) else int(v))
                v = g.iloc[r, 6 + k]
                helper.cell(row=2 + r, column=col + 5 + k,
                            value=None if pd.isna(v) else float(v))
        spans_helper[dev] = (col, len(g))
        col += 10

    last = 1 + max(n for _, n in spans_helper.values())
    for idx, dev in enumerate(spans):
        a, n = spans_helper[dev]
        for kind, offset, unit in (("频率", 1, "计数"), ("温度", 5, "℃")):
            ch = ScatterChart()
            ch.title = f"{dev} · {kind}（{unit}）"
            ch.style = 13
            ch.x_axis.title = "距首条（分钟）"
            ch.y_axis.title = f"{kind}（{unit}）"
            ch.x_axis.axPos = "b"
            ch.y_axis.axPos = "l"
            ch.x_axis.number_format = "0"
            ch.x_axis.delete = False
            ch.y_axis.delete = False
            ch.x_axis.crosses = "min"
            ch.y_axis.crosses = "min"
            ch.y_axis.majorGridlines = ChartLines()
            ch.y_axis.majorGridlines.spPr = GraphicalProperties()
            ch.y_axis.majorGridlines.spPr.ln.solidFill = "D9D9D9"
            xref = Reference(helper, min_col=a, min_row=2, max_row=last)
            for k, c in enumerate(CH):
                s = Series(Reference(helper, min_col=a + offset + k, min_row=2, max_row=last),
                           xref, title=f"{kind} {c}")
                s.marker = Marker(symbol="circle", size=4)
                s.marker.graphicalProperties = GraphicalProperties(solidFill="FFFFFF")
                s.marker.graphicalProperties.line.solidFill = COLORS[c]
                s.graphicalProperties.line.solidFill = COLORS[c]
                s.graphicalProperties.line.width = 12000
                s.smooth = False
                ch.series.append(s)
            ch.height, ch.width = 8.0, 16.5
            pos = ("B4" if kind == "频率" else "B22") if idx == 0 else ("T4" if kind == "频率" else "T22")
            ws.add_chart(ch, pos)


def write_summary(wb: Workbook, groups: dict[str, pd.DataFrame], meta: dict) -> None:
    ws = wb.create_sheet("概览", 0)
    ws.sheet_view.showGridLines = False
    ws["B2"] = "串口实时采集 · 两台设备分列"
    ws["B2"].font = Font(bold=True, size=16)
    ws["B3"] = (f"源文件 {meta['source']}｜共 {meta['rows']} 条｜"
                f"{meta['t0']:%Y-%m-%d %H:%M:%S} — {meta['t1']:%H:%M:%S}")
    ws["B3"].font = Font(size=10, color="595959")

    rows = [("设备", "条数", "首条时间", "末条时间", "间隔中位(s)", "时钟偏差中位(s)",
             "CH1 范围", "CH2 范围", "CH3 范围", "CH4 范围", "温度范围")]
    offs = clock_offsets(meta.get("log", ""))
    now = dt.datetime.now()
    for dev, g in groups.items():
        ts = g["时间"].tolist()
        gaps = [(b - a).total_seconds() for a, b in zip(ts, ts[1:])]
        rng = []
        for c in CH:
            v = g[f"频率{c}"].dropna()
            rng.append(f"{int(v.min()):,}~{int(v.max()):,}" if len(v) else "—")
        t = pd.concat([g[f"温度{c}"] for c in CH]).dropna()
        if dev.upper() in offs:
            off_txt = f"{offs[dev.upper()]:+.1f}"
        else:
            off_txt = f"{(ts[-1] - now).total_seconds():+.0f}"
        rows.append((dev, len(g), ts[0].strftime("%m-%d %H:%M:%S"), ts[-1].strftime("%H:%M:%S"),
                     f"{statistics.median(gaps):.2f}" if gaps else "—",
                     off_txt,
                     *rng, f"{t.min():.2f}~{t.max():.2f} ℃" if len(t) else "—"))

    r0 = 5
    for j, h in enumerate(rows[0], start=2):
        c = ws.cell(row=r0, column=j, value=h)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = HEAD_FILL
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = BOX
    for i, row in enumerate(rows[1:], start=1):
        for j, v in enumerate(row, start=2):
            c = ws.cell(row=r0 + i, column=j, value=v)
            c.border = BOX
            c.alignment = Alignment(horizontal="center")
    ws.row_dimensions[r0].height = 30
    for j, w in zip(range(2, 13), (12, 8, 14, 11, 14, 14, 17, 17, 17, 17, 18)):
        ws.column_dimensions[get_column_letter(j)].width = w

    note = r0 + len(rows) + 2
    msg = ("说明：两台设备各自用内部 RTC 打时间戳。时钟偏差中位 = 每帧「到达电脑的时刻 − 设备时间戳」"
           "的中位数（取自采集日志），正值表示设备时钟偏慢；-110 s 这类偏差需要先对时，"
           "跨设备比较请以校正后时间为准。")
    if not offs:
        msg = ("说明：没有找到采集日志，最后一列退化为「末条时间 − 当前时刻」，"
               "它会混入传输滞后，只看量级。")
    ws.cell(row=note, column=2, value=msg)
    ws.cell(row=note, column=2).font = Font(size=9, color="C00000")
    ws.merge_cells(start_row=note, start_column=2, end_row=note, end_column=12)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default="串口实时数据_1511.csv")
    ap.add_argument("-o", "--out", default="串口实时_分列.xlsx")
    ap.add_argument("--split-csv", action="store_true")
    ap.add_argument("--log", default="串口实时日志_1511.txt", help="采集日志，用于算时钟偏差")
    args = ap.parse_args()

    groups, meta = load(args.csv)
    if not groups:
        print("CSV 里没有数据")
        return 1
    meta["log"] = args.log
    wide = split_table(groups)

    wb = Workbook()
    wb.remove(wb.active)
    spans = write_sheet(wb, wide)
    write_summary(wb, groups, meta)
    add_charts(wb, wide, spans)
    wb.save(args.out)

    print(f"设备数 {len(groups)}：" + "、".join(f"{d}({len(g)} 条)" for d, g in groups.items()))
    print(f"宽表 {len(wide)} 行 × {len(wide.columns)} 列 → {args.out}")

    if args.split_csv:
        out_csv = args.out.rsplit(".", 1)[0] + ".csv"
        with open(out_csv, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            head1, head2 = [], []
            for dev in groups:
                head1 += [dev] + [""] * 9 + [""]
                head2 += ["序号", "时间", "F1", "F2", "F3", "F4", "T1", "T2", "T3", "T4", ""]
            w.writerow(head1)
            w.writerow(head2)
            for i in range(len(wide)):
                row = []
                for dev in groups:
                    sub = wide[dev].iloc[i]
                    row += [sub["序号"], sub["时间"], *sub["F1":"T4"].tolist(), ""]
                w.writerow(row)
        print(f"分列 CSV → {out_csv}")

    for dev, g in groups.items():
        print(f"\n{dev} 前 3 条：")
        print(g.head(3)[["序号", "时间", "频率CH1", "频率CH2", "频率CH3", "频率CH4",
                         "温度CH1", "温度CH2", "温度CH3", "温度CH4"]].to_string(index=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

