"""生成"1~4 通道互换传感器一致性测试"的换线排程表（可打印、可填写）。"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

FONT_CN = "Microsoft YaHei"
HEAD_FILL = PatternFill("solid", fgColor="1F4E78")
BAND_FILL = PatternFill("solid", fgColor="F2F6FA")
NOTE_FILL = PatternFill("solid", fgColor="FFF7E0")
THIN = Side(style="thin", color="D9D9D9")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)

CH_COLORS = {"CH1": "1F4E78", "CH2": "C00000", "CH3": "548235", "CH4": "BF8F00"}
SENSORS = ["A", "B", "C", "D"]
ROUND_MIN = 18          # 3 min 静置 + 15 min 采集
SETTLE_MIN = 3


def build(out: str, t0: datetime, rounds: int = 8) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "换线排程"
    ws.sheet_view.showGridLines = False

    last_col = 9
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=last_col)
    c = ws.cell(row=1, column=1, value="1~4 通道互换传感器 · 一致性测试换线排程")
    c.font = Font(name=FONT_CN, size=14, bold=True, color="1F4E78")
    c.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 30

    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=last_col)
    c = ws.cell(row=2, column=1,
                value=f"每轮 {ROUND_MIN} 分钟 = 换线后静置 {SETTLE_MIN} 分钟（丢弃）+ 采集 15 分钟（约 5 个点）；"
                      f"共 {rounds} 轮，每轮四个传感器整体顺移一格，4 轮构成一个完整的 4×4 循环。")
    c.font = Font(name=FONT_CN, size=9, color="595959")
    c.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    ws.row_dimensions[2].height = 30

    head = ["轮次", "建议时段", "CH1 接", "CH2 接", "CH3 接", "CH4 接",
            "实际换线时刻", f"静置{SETTLE_MIN}分钟后", "备注"]
    hr = 4
    for i, h in enumerate(head, start=1):
        cell = ws.cell(row=hr, column=i, value=h)
        cell.font = Font(name=FONT_CN, size=10, bold=True, color="FFFFFF")
        cell.fill = HEAD_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = BORDER
    ws.row_dimensions[hr].height = 26

    for k, ch in enumerate(["CH1", "CH2", "CH3", "CH4"]):
        cell = ws.cell(row=hr, column=3 + k)
        cell.fill = PatternFill("solid", fgColor=CH_COLORS[ch])

    for i in range(rounds):
        r = hr + 1 + i
        start = t0 + timedelta(minutes=ROUND_MIN * i)
        end = start + timedelta(minutes=ROUND_MIN)
        assign = [SENSORS[(k - i) % 4] for k in range(4)]   # 每轮整体顺移一格
        vals = [f"第 {i + 1} 轮"
                , f"{start:%H:%M}–{end:%H:%M}"
                , *assign
                , ""
                , f"{start + timedelta(minutes=SETTLE_MIN):%H:%M}"
                , "重复循环" if i >= 4 else ""]
        for j, v in enumerate(vals, start=1):
            cell = ws.cell(row=r, column=j, value=v)
            cell.font = Font(name=FONT_CN, size=10,
                             bold=(j in (3, 4, 5, 6)),
                             color=(CH_COLORS[["CH1", "CH2", "CH3", "CH4"][j - 3]] if j in (3, 4, 5, 6) else "333333"))
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = BORDER
            if j == 7:
                cell.fill = NOTE_FILL
            elif i % 2 == 1:
                cell.fill = BAND_FILL
        ws.row_dimensions[r].height = 22

    r = hr + rounds + 2
    lines = [
        "操作要点",
        "1. 传感器本体贴 A/B/C/D 标签，别贴在线缆上；每次换线只动接线，不改夹具与张拉状态。",
        "2. 换线时先在通道端做好标记再拆，避免四个一起拆导致接错；接好后把“实际换线时刻”填进表里（解析时要按这些时刻切段）。",
        "3. 刚换完的读数会有 1~3 分钟漂移（接触电阻与激励重新稳定），所以前 3 分钟丢弃不用。",
        "4. 建议至少走完 4 轮（一个完整循环）；8 轮是重复一次，用来判断是系统偏差还是随机波动。",
        "",
        "结果怎么看",
        "· 同一传感器换到某通道后读数就系统性偏离 → 通道问题（激励/采样电路）。",
        "· 某传感器换到哪个通道都偏 → 传感器问题（或该通道的夹具/线长差异）。",
        "· 4 轮里每个传感器在各通道各出现一次，正好可以分离“通道效应”和“传感器差异”。",
        "· 比较时用相对量：同一传感器的读数减去它在 4 个通道的均值，单位是计数（0.1 Hz/计数）。",
    ]
    for k, text in enumerate(lines):
        cell = ws.cell(row=r + k, column=1, value=text)
        cell.font = Font(name=FONT_CN, size=10 if k else 11, bold=(k == 0 or text == "结果怎么看"),
                         color="1F4E78" if k == 0 or text == "结果怎么看" else "404040")
        cell.alignment = Alignment(horizontal="left", vertical="center")

    widths = [8, 14, 10, 10, 10, 10, 16, 16, 14]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A5"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    wb.save(out)
    print(f"✓ {out}")


def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass
    t0 = datetime.now().replace(second=0, microsecond=0) + timedelta(minutes=3)
    t0 += timedelta(minutes=(3 - t0.minute % 3) % 3)     # 对齐到 3 分钟采样节拍
    build("传感器互换测试排程.xlsx", t0)


if __name__ == "__main__":
    main()
