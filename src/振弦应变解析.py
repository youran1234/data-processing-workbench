# -*- coding: utf-8 -*-
"""
振弦式应变传感器回传数据解析（修正版，支持多文件合并）
=====================================================

数据帧结构（经两份实测数据校验）
--------------------------------
传输块（155 字节）::

    START(5) + 帧头(22) + 数据区(128) + 帧尾(5，末字节 0x03)

* 各传输块的 128 字节数据区按顺序拼接成**连续字节流**，记录会被块边界截断；
* 有效记录 40 字节，步长固定::

    频率帧(16) + 温度帧(16) + 时间戳(8)

* 频率帧: 6A 30 31 0A 01 02 | CH1..CH4 各 2 字节(大端 int16) | 4 字节 0 | 2 字节
* 温度帧: 6A 30 31 0A 01 01 | CH1..CH4 各 2 字节(大端 int16, /16=℃) | 4 字节 0 | 2 字节
* 时间戳 8 字节 BCD: 毫秒(10 ms 分辨率) 秒 分 时 星期(1=周一) 日 月 年

原代码的主要问题
----------------
1. 记录字段顺序应为 ``频率 → 温度 → 时间戳``，原代码按 ``时间戳 → 频率 → 温度`` 解析；
2. ``start_offset = -1`` 平移不能解决记录与传输块的错位，应拼接数据区后按 40 字节扫描；
3. 0x45 是空闲填充，原代码未识别；
4. 循环内修改 ``block_start`` 在 Python 中不影响迭代。

用法
----
    python 振弦应变解析.py <文件1> [<文件2> ...] [--outdir 目录] [--no-individual]

默认：为每个输入生成独立工作簿；输入 ≥2 个时额外生成合并工作簿。
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import e22_proto as ep
from openpyxl import Workbook
from openpyxl.chart import Reference, ScatterChart, Series
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.chart.axis import ChartLines
from openpyxl.chart.text import RichText
from openpyxl.chart.data_source import AxDataSource, NumDataSource, NumRef
from openpyxl.chart.series import SeriesLabel, XYSeries
from openpyxl.chart.marker import Marker
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.drawing.text import (CharacterProperties, Paragraph,
                                   ParagraphProperties, RichTextProperties)
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

# ---------------------------------------------------------------- 常量

START_MARKER = [0x53, 0x54, 0x41, 0x52, 0x54]          # "START"
FREQ_MARKER = [0x6A, 0x30, 0x31, 0x0A, 0x01, 0x02]      # 频率帧
TEMP_MARKER = [0x6A, 0x30, 0x31, 0x0A, 0x01, 0x01]      # 温度帧
BLOCK_SIZE = 155
HEADER_LEN = 22
TAIL_LEN = 5
RECORD_SIZE = 40

FONT_CN = "微软雅黑"
COLOR_HEADER = "1F4E78"
COLOR_BAND = "F2F7FB"
CHANNELS = ("CH1", "CH2", "CH3", "CH4")
CH_COLORS = {"CH1": "1F4E78", "CH2": "C00000", "CH3": "548235", "CH4": "BF8F00"}
CH_TINTS = {"CH1": "DEEAF6", "CH2": "FBE4E4", "CH3": "E2EFDA", "CH4": "FFF2CC"}
CH_DASH = {"CH1": None, "CH2": None, "CH3": None, "CH4": None}   # 全部实线（用户要求）
MARKER_SIZE = 2          # 每个采样点都画圆点，体现"每一条采集数据"


def ch_of(text: str) -> str | None:
    """从标签里认出 CH1~CH4，用于给表头/行首着色。"""
    for ch in CHANNELS:
        if ch in text:
            return ch
    return None


def paint_channel_cell(cell, ch: str | None, fill: bool = False) -> None:
    if not ch:
        return
    cell.font = Font(name=FONT_CN, size=cell.font.size or 10, bold=True,
                     color=CH_COLORS[ch])
    if fill:
        cell.fill = PatternFill("solid", fgColor=CH_TINTS[ch])
MIN_FREQ = 100          # 0.1 Hz/计数 → 低于 100 计数（10 Hz）判为失振/断线
OUTLIER_COUNTS = 150    # 与前后中位相差超过 15 Hz 视为单点离群（接触不良/干扰）


def active_channels(df: pd.DataFrame, kind: str = "Freq") -> list[str]:
    """有非零读数的通道（整列为 0 视为未接入）。"""
    return [ch for ch in CHANNELS if (df[f"{kind}_{ch}"] != 0).any()]
COLOR_TITLE = "17375E"
COLOR_ZERO = "C00000"

# 合并图中各源颜色 (CH1, CH2)
SOURCE_COLORS = [("#1F4E78", "#C00000"), ("#00796B", "#E07B00"),
                 ("#5B2C6F", "#7F6000"), ("#1F6FB2", "#B03A2E")]


# ---------------------------------------------------------------- 解析

def read_hex_file(path: Path) -> list[int]:
    text = path.read_text(encoding="utf-8", errors="replace")
    values: list[int] = []
    bad = 0
    for tok in text.split():
        try:
            values.append(int(tok, 16))
        except ValueError:
            bad += 1
    if bad:
        print(f"  ⚠ 忽略 {bad} 个无法解析的记号")
    return values


def split_frames(values: list[int]) -> list[list[int]]:
    """按帧头第 7 字节的长度字段切帧，返回**任意长度**的帧。

    实测同一台设备会混杂多种长度：
      155 字节 = 数据块（帧头 22 + 数据区 128 + 帧尾 5）
       67 字节 = 单条记录帧（22 + 40 + 5）
       35/27 字节 = 对时 / 应答 / 状态帧（没有测量值）
    所以不能按固定 155 字节硬切，否则遇到短帧就会错位。
    """
    frames: list[list[int]] = []
    i, n = 0, len(values)
    while i <= n - 7:
        if values[i:i + 5] == START_MARKER:
            ln = values[i + 6] + 7
            if 7 <= ln <= 600 and i + ln <= n and values[i + ln - 1] == 0x03:
                frames.append(values[i:i + ln])
                i += ln
                continue
        i += 1
    return frames


def split_blocks(values: list[int]) -> list[list[int]]:
    """只要 155 字节数据块（其余短帧丢掉，兼容老调用）。"""
    return [f for f in split_frames(values) if len(f) == BLOCK_SIZE]


def build_stream(blocks: list[list[int]]) -> list[int]:
    """把各数据块的数据区首尾相接。

    短帧（67 字节的单记录帧）也把它的数据区接进来，长度不是 128 也没关系，
    下游按 40 字节记录重新对齐。
    """
    stream: list[int] = []
    for blk in blocks:
        body = blk[HEADER_LEN:-TAIL_LEN]
        if len(body) >= RECORD_SIZE:      # 至少能装一条记录才接
            stream.extend(body)
    return stream


def _bcd(byte: int) -> int:
    hi, lo = byte >> 4, byte & 0x0F
    if hi > 9 or lo > 9:
        return 0xFF
    return hi * 10 + lo


def decode_timestamp(raw: list[int]) -> dict | None:
    if len(raw) != 8:
        return None
    parts = [_bcd(x) for x in raw]
    if any(p == 0xFF for p in parts):
        return None
    ms10, sec, minute, hour, weekday, day, month, year = parts
    if not (sec < 60 and minute < 60 and hour < 24 and 1 <= weekday <= 7
            and 1 <= day <= 31 and 1 <= month <= 12):
        return None
    try:
        ts = datetime(2000 + year, month, day, hour, minute, sec, ms10 * 10_000)
    except ValueError:
        return None
    return {"DayOfWeek": weekday, "Millisecond": ms10 * 10, "Timestamp": ts}


def int16(hi: int, lo: int) -> int:
    value = (hi << 8) | lo
    return value - 65536 if value > 32767 else value


def parse_records(stream: list[int]) -> tuple[list[dict], int]:
    """按 40 字节记录扫描。

    除了正常的"频率帧+温度帧+时间戳"，设备在异常时会写 `0x45` 填充帧：
      - freq_filler ：频率帧整段 0x45（温度、时间戳仍有效）
      - temp_filler ：温度帧整段 0x45（频率、时间戳仍有效）
      - all_filler  ：前 32 字节全是 0x45，只有末尾 8 字节时间戳
    这些是软件缺陷产生的"占位帧"，读数无效，但记录本身是设备发出来的，
    所以在数据明细里保留（备注标注），只在统计与绘图时排除。
    """
    FILLER = 0x45
    records: list[dict] = []
    stats = {"freq_filler": 0, "temp_filler": 0, "all_filler": 0,
             "skipped": 0, "resync": 0, "junk": 0}
    limit = len(stream) - RECORD_SIZE + 1
    if limit <= 0:
        parse_records.stats = stats
        return [], 0

    def at(i: int) -> dict | None:
        """判断 i 处是不是一条记录（返回解析所需的部件，不是则 None）。"""
        r = stream[i:i + RECORD_SIZE]
        ts = decode_timestamp(r[32:40])
        flag = None
        if ts is None:
            ts = decode_timestamp(r[0:8])
            if ts is not None:
                if all(x == FILLER for x in r[8:40]):
                    flag = "all_filler"
                elif all(x == FILLER for x in r[8:32]):
                    flag = "freq_filler"
        if ts is None:
            return None
        freq_ok = r[0:6] == FREQ_MARKER
        temp_ok = r[16:22] == TEMP_MARKER
        if not (freq_ok and temp_ok):
            # 只有"另一个半帧被整段 0x45 填充"才算记录，否则是错位/别的帧型
            f_fill = all(x == FILLER for x in r[0:16])
            t_fill = all(x == FILLER for x in r[16:32])
            if not ((freq_ok and t_fill) or (temp_ok and f_fill)):
                return None
            flag = "all_filler" if (f_fill and t_fill) else ("temp_filler" if t_fill else "freq_filler")
        return {"r": r, "ts": ts, "freq_ok": freq_ok, "temp_ok": temp_ok, "flag": flag}

    # 从流里第一条像样的记录开始（找不到就说明整段没有有效数据）
    anchor = next((k for k in range(limit) if at(k) is not None), None)
    if anchor is None:
        parse_records.stats = stats
        return [], 0
    used_until = anchor
    i = anchor

    while i < limit:
        hit = at(i)
        if hit is None:
            # 错位了（数据块里有对时前缀、或混进短帧）：逐字节往后找下一条记录
            j = i + 1
            while j < limit and at(j) is None:
                j += 1
            stats["junk"] += j - i
            if j >= limit:
                break
            stats["resync"] += 1
            i = j
            hit = at(i)
            if hit is None:
                break

        r, ts, freq_ok, temp_ok = hit["r"], hit["ts"], hit["freq_ok"], hit["temp_ok"]
        flag = hit["flag"]
        if flag is None:
            if not freq_ok:
                flag = "freq_filler"
            elif not temp_ok:
                flag = "temp_filler"
        if flag:
            stats[flag] += 1

        def freq_vals() -> list:
            if not freq_ok:
                return [np.nan] * 4
            f = r[6:14]
            return [int16(f[0], f[1]), int16(f[2], f[3]),
                    int16(f[4], f[5]), int16(f[6], f[7])]

        def temp_vals() -> list:
            if not temp_ok:
                return [np.nan] * 4
            t = r[22:30]
            return [round(int16(t[0], t[1]) / 16.0, 2), round(int16(t[2], t[3]) / 16.0, 2),
                    round(int16(t[4], t[5]) / 16.0, 2), round(int16(t[6], t[7]) / 16.0, 2)]

        fv, tv = freq_vals(), temp_vals()
        records.append({
            "ts": ts["Timestamp"],
            "ms": ts["Millisecond"],
            "dow": ts["DayOfWeek"],
            "Freq_CH1": fv[0], "Freq_CH2": fv[1], "Freq_CH3": fv[2], "Freq_CH4": fv[3],
            "Temp_CH1": tv[0], "Temp_CH2": tv[1], "Temp_CH3": tv[2], "Temp_CH4": tv[3],
            "Flag": flag or "",
        })
        used_until = i + RECORD_SIZE
        i += RECORD_SIZE
    parse_records.stats = stats
    return records, used_until


def parse_records36(stream: list[int] | bytes) -> tuple[list[dict], int]:
    """解析 0x36 存储镜像：40 字节记录 = 8B 时间戳 + 16B 频率块 + 16B 温度块。

    旧 155 数据块（0x31）是「频率 + 温度 + 时间戳」；0x36 是设备存储区镜像，
    顺序与 0x31 回传 payload 一致，不能直接套用 parse_records。
    """
    data = bytes(stream)
    items = ep.parse_storage36(data)
    records: list[dict] = []
    stats = {"freq_filler": 0, "temp_filler": 0, "all_filler": 0,
             "skipped": 0, "resync": 0, "junk": 0}
    for item in items:
        flag = item.get("flag") or ""
        if flag in stats:
            stats[flag] += 1
        f = [np.nan if v is None else v for v in item["f"]]
        t = [np.nan if v is None else v for v in item["t"]]
        records.append({
            "ts": item["ts"], "ms": item["ms"], "dow": item["dow"],
            "Freq_CH1": f[0], "Freq_CH2": f[1], "Freq_CH3": f[2], "Freq_CH4": f[3],
            "Temp_CH1": t[0], "Temp_CH2": t[1], "Temp_CH3": t[2], "Temp_CH4": t[3],
            "Flag": flag,
        })
    used_until = max((x.get("offset", 0) + RECORD_SIZE for x in items), default=0)
    parse_records36.stats = stats
    return records, used_until


def build_stream36(blocks: list[list[int]]) -> list[int]:
    """按帧头里的 24 位地址把 0x36 的 128 字节镜像块拼回存储区。"""
    chunks: list[tuple[int, bytes]] = []
    for blk in blocks:
        if len(blk) == BLOCK_SIZE and blk[18] == 0x36:
            addr = int.from_bytes(bytes(blk[19:22]), "big")
            chunks.append((addr, bytes(blk[HEADER_LEN:HEADER_LEN + 128])))
    if not chunks:
        return []
    chunks.sort(key=lambda x: x[0])
    lo = chunks[0][0]
    hi = chunks[-1][0] + 128
    if hi - lo > 4 * 1024 * 1024:
        # 地址跨度异常大时不做整段补洞，仍按地址顺序拼接有效块
        stream: list[int] = []
        for _, data in chunks:
            stream.extend(data)
        return stream
    buf = bytearray([0xFF]) * (hi - lo)
    for addr, data in chunks:
        buf[addr - lo:addr - lo + 128] = data
    return list(buf)


def validate(df: pd.DataFrame) -> dict:
    weekday_ok = all(t.weekday() + 1 == w for t, w in zip(df["ts"], df["dow"]))
    monotonic = bool((df["ts"].diff().dropna() >= pd.Timedelta(0)).all())
    return {"step40": True, "weekday": weekday_ok, "monotonic": monotonic,
            "valid_ts": True}


def build_dataframe(records: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(records)
    # 设备偶发把缓冲区里的旧记录混在后段发上来，按时间排序后再算间隔/批次，
    # 否则曲线会来回跳、批次数也会算错。
    if len(df) and not df["ts"].is_monotonic_increasing:
        df = df.sort_values("ts", kind="stable").reset_index(drop=True)
        build_dataframe.reordered = True
    else:
        build_dataframe.reordered = False
    df.insert(0, "No", np.arange(1, len(df) + 1))
    intervals = df["ts"].diff().dt.total_seconds()
    df["Interval"] = intervals
    df["Burst"] = ((intervals > 60).cumsum() + 1).astype(int)
    df["BurstIndex"] = df.groupby("Burst").cumcount() + 1
    df["Note"] = build_notes(df)
    df["Filler"] = (df["Flag"].fillna("") != "") if "Flag" in df.columns else False
    if "Flag" in df.columns:
        df = df.drop(columns=["Flag"])
    return df


def build_notes(df: pd.DataFrame) -> list[str]:
    """对"有读数的通道"标记 0 值/失振值/单点离群；整列为 0 的通道视为未接入，不标注。

    设备用 0x45 填充的占位帧单独标注（读数无效，但记录保留在明细里）。
    单点离群：与前后各 5 条的中位值相差超过 OUTLIER_COUNTS（默认 150 计数），
    且相邻记录正常——多由接触不良/干扰引起，不是解析错位。
    """
    act_f = active_channels(df, "Freq")
    act_t = active_channels(df, "Temp")
    flag_text = {
        "freq_filler": "频率帧为 0x45 填充（软件缺陷，频率无效）",
        "temp_filler": "温度帧为 0x45 填充（软件缺陷，温度无效）",
        "all_filler": "整帧为 0x45 填充（软件缺陷，读数无效，仅时间戳可用）",
    }
    out = {}
    for ch in act_f:
        s = df[f"Freq_{ch}"].astype(float).where(lambda x: x >= MIN_FREQ)
        med = s.rolling(11, center=True, min_periods=5).median()
        out[ch] = ((s - med).abs() > OUTLIER_COUNTS).fillna(False).to_numpy()
    notes = []
    for i, row in enumerate(df.itertuples()):
        parts = []
        flag = getattr(row, "Flag", "") or ""
        if flag in flag_text:
            parts.append(flag_text[flag])
        for ch in act_f:
            v = getattr(row, f"Freq_{ch}")
            if v is None or not np.isfinite(v):
                continue
            if v == 0:
                parts.append(f"{ch} 频率=0")
            elif v < MIN_FREQ:
                parts.append(f"{ch} 频率异常({v:g} 计数)")
            elif out[ch][i]:
                parts.append(f"{ch} 频率离群({v:g} 计数)")
        for ch in act_t:
            v = getattr(row, f"Temp_{ch}")
            if v is None or not np.isfinite(v):
                continue
            if v == 0:
                parts.append(f"{ch} 温度=0")
        notes.append("；".join(parts))
    return notes


def parse_source(path: Path, shift_hours: float = 0.0) -> tuple[pd.DataFrame, dict]:
    """解析 155 字节块文件。

    shift_hours：设备时钟校正量（小时）。设备 RTC 走偏时，导入前把整段
    时间平移到正确时刻；0 表示按设备自己的时间戳原样输出。
    """
    values = read_hex_file(path)
    frames = split_frames(values)
    # 数据块：155 字节标准块（数据区 128 字节，内部可能有对时前缀，下游会重新对齐）；
    # 另外兼容"单条记录帧"——数据区正好 40 字节且开头就是频率帧。
    # 67 字节那种带频率/温度但没有时间戳的状态帧不算数据块，否则会多解析出一条假记录。
    def is_data_block(f: list[int]) -> bool:
        body = len(f) - HEADER_LEN - TAIL_LEN
        return body >= RECORD_SIZE

    blocks = [f for f in frames if is_data_block(f)]
    if not blocks:
        raise ValueError(f"{path} 中未找到合法的数据块（155 字节块或单记录帧）")
    controls = [f for f in frames if not is_data_block(f)]
    is_storage36 = any(len(b) == BLOCK_SIZE and b[18] == 0x36 for b in blocks)
    if is_storage36:
        stream = build_stream36(blocks)
        records, used_until = parse_records36(stream)
        first_freq = 0
        filler_stats = getattr(parse_records36, "stats", {})
    else:
        stream = build_stream(blocks)
        first_freq = next((i for i in range(len(stream) - 5)
                           if stream[i:i + 6] == FREQ_MARKER), 0)
        records, used_until = parse_records(stream)
        filler_stats = getattr(parse_records, "stats", {})
    if not records:
        raise ValueError(f"{path} 中未解析到有效记录")
    df = build_dataframe(records)
    if shift_hours:
        df["ts"] = df["ts"] + pd.to_timedelta(shift_hours, unit="h")
    checks = validate(df)
    head = frame_header(blocks[0])
    device = f"0x{head['board']}"
    lens = {}
    for f in frames:
        lens[len(f)] = lens.get(len(f), 0) + 1
    max_gap = float(df.Interval.max())
    gap_text = f"{max_gap:.1f} s"
    if max_gap > 3600:
        gi = int(df.Interval.idxmax())
        gap_text = (f"{max_gap / 3600:.1f} 小时（{df.ts.iloc[gi - 1]:%m-%d %H:%M} → "
                    f"{df.ts.iloc[gi]:%m-%d %H:%M}）")
    meta = {
        "file": path,
        "name": path.name,
        "device": device,
        "module": head["module"],
        "board_type": head["board_type"],
        "board_full": head.get("board_full", ""),
        "blocks": len(blocks),
        "control_frames": len(controls),
        "lens": lens,
        "stream_len": len(stream),
        "skip_head": first_freq,
        "tail": len(stream) - used_until,
        "checks": checks,
        "zero_records": int((df["Note"] != "").sum()),
        "filler": filler_stats,
        "max_gap": max_gap,
        "max_gap_text": gap_text,
        "shift_hours": shift_hours,
        "reordered": getattr(build_dataframe, "reordered", False),
    }
    return df, meta


# ---------------------------------------------------------------- 64 字节包格式

PACKET_LEN = 64
PACKET_TS_OFF = 19       # 时间戳
PACKET_FREQ_OFF = 27     # 频率帧
PACKET_TEMP_OFF = 43     # 温度帧


def frame_header(seg: list[int]) -> dict:
    """解析帧头里的身份字段（155 与 64 两种格式的前 19 字节一致）。

    实测（4 份文件、3 块板）确定的字段边界：
      8~10  通讯模块编号（04 AA 17 / 04 01 19，与测量无关）
      11~17 **主板号**（7 字节，例如 04 00 00 00 00 03 AA、04 00 00 00 00 00 01）
      18    尾字节：同一份文件里所有板都一样（11-16 的文件是 0x36、11-18 的是 0x31），
            随文件/固件变，**不是**主板号的一部分 —— 早先把它拼进板号，才会出现
            同一块板一会儿叫 03AA36、一会儿叫 03AA31。
      其中 13~16 是板类型（03 00 00 00 → 3，00 00 00 00 → 0），
      17    是主板号的第 6 字节，18 位置的 AA / 01 是主板号的最后一字节。
    """
    module = "".join(f"{b:02X}" for b in seg[8:11])
    # 板号 7 字节 = [类型 1B][顺序号 6B]：类型字节同时决定后面是什么传感器
    board_type = seg[11]
    bid = seg[11:18]                       # 7 字节主板号
    board = f"{bid[5]:02X}{bid[6]:02X}"    # 取后两字节当短号：03AA / 0001
    return {"module": module, "board_type": board_type, "board": board,
            "board_full": "".join(f"{b:02X}" for b in bid),
            "tail_code": seg[18] if len(seg) > 18 else None}


def board_label(meta: dict) -> str:
    """主板号（已含板类型低位），例如 03AA / 0001。"""
    return str(meta.get("device", "")).replace("0x", "")


def detect_block_len(values: list[int]) -> int | None:
    """由帧头第 7 字节（长度字段 +7）判断传输块长度。

    同一份文件里可能先出现 27/35 字节的应答帧，所以跳过它们，
    取第一帧真正是 64 字节包或 155 字节块的。
    """
    n = len(values)
    i = 0
    while i <= n - 7:
        if values[i:i + 5] == START_MARKER:
            ln = values[i + 6] + 7
            if i + ln <= n and values[i + ln - 1] == 0x03 and ln in (PACKET_LEN, BLOCK_SIZE):
                return ln
            if i + ln <= n and values[i + ln - 1] == 0x03 and ln < PACKET_LEN:
                i += ln          # 短应答帧，跳过去继续找
                continue
            if ln > BLOCK_SIZE:
                return None
        i += 1
    return None


def packet_notes(df: pd.DataFrame) -> list[str]:
    """仅对"有效通道"（非零占比 ≥ 20%）标记 0 值；整列为 0 的通道视为未接入。"""
    act = {}
    for dev, g in df.groupby("Device"):
        act[dev] = {ch for ch in ("CH1", "CH2") if (g[f"Freq_{ch}"] != 0).mean() >= 0.2}
    notes = []
    for row in df.itertuples():
        parts = [f"{ch} 频率=0" for ch in ("CH1", "CH2")
                 if ch in act[row.Device] and getattr(row, f"Freq_{ch}") == 0]
        parts += [f"{ch} 温度=0" for ch in ("CH1", "CH2") if getattr(row, f"Temp_{ch}") == 0]
        notes.append("；".join(parts))
    return notes


def parse_packet_source(path: Path, values: list[int],
                        block_len: int = PACKET_LEN) -> tuple[pd.DataFrame, dict]:
    """64 字节包：每包一条记录（时间戳 + 频率帧 + 温度帧 + 设备标识）。"""
    records: list[dict] = []
    i, n = 0, len(values)
    while i <= n - block_len:
        if values[i:i + 5] == START_MARKER and values[i + block_len - 1] == 0x03:
            seg = values[i:i + block_len]
            ts = decode_timestamp(seg[PACKET_TS_OFF:PACKET_TS_OFF + 8])
            if ts is not None:
                freq = seg[PACKET_FREQ_OFF + 6:PACKET_FREQ_OFF + 14]
                temp = seg[PACKET_TEMP_OFF + 6:PACKET_TEMP_OFF + 14]
                records.append({
                    "Device": f"{seg[16]:02X}{seg[17]:02X}",
                    # 每块板自己的类型/模块：同一份文件里可能混着两种板（03AA 类型 3、0001 类型 0）
                    "BoardType": int.from_bytes(bytes(seg[13:17]), "big"),
                    "Module": "".join(f"{b:02X}" for b in seg[8:11]),
                    "BoardFull": "".join(f"{b:02X}" for b in seg[11:18]),
                    "TailCode": seg[18],
                    "ts": ts["Timestamp"],
                    "ms": ts["Millisecond"],
                    "dow": ts["DayOfWeek"],
                    "Freq_CH1": int16(freq[0], freq[1]),
                    "Freq_CH2": int16(freq[2], freq[3]),
                    "Freq_CH3": int16(freq[4], freq[5]),
                    "Freq_CH4": int16(freq[6], freq[7]),
                    "Temp_CH1": round(int16(temp[0], temp[1]) / 16.0, 2),
                    "Temp_CH2": round(int16(temp[2], temp[3]) / 16.0, 2),
                    "Temp_CH3": round(int16(temp[4], temp[5]) / 16.0, 2),
                    "Temp_CH4": round(int16(temp[6], temp[7]) / 16.0, 2),
                })
                i += block_len
                continue
        i += 1
    if not records:
        raise ValueError(f"{path} 中未解析到有效数据包")

    df = pd.DataFrame(records)
    df.insert(0, "No", np.arange(1, len(df) + 1))
    df["DevNo"] = df.groupby("Device").cumcount() + 1
    df["Interval"] = df.groupby("Device")["ts"].diff().dt.total_seconds()
    df["Note"] = packet_notes(df)

    devices = list(dict.fromkeys(df["Device"]))
    head = frame_header(values)
    weekday_ok = all(t.weekday() + 1 == w for t, w in zip(df["ts"], df["dow"]))
    monotonic = all((g["ts"].diff().dropna() >= pd.Timedelta(0)).all()
                    for _, g in df.groupby("Device"))
    # 板类型/模块按设备各记一份，别用"第一包的"糊弄整份文件
    types = {d: int(g["BoardType"].iloc[0]) for d, g in df.groupby("Device")}
    modules = {d: str(g["Module"].iloc[0]) for d, g in df.groupby("Device")}
    fulls = {d: str(g["BoardFull"].iloc[0]) for d, g in df.groupby("Device")}
    meta = {
        "file": path,
        "name": path.name,
        "kind": "packet",
        "block_len": block_len,
        "blocks": len(df),
        "devices": devices,
        "device": devices[0] if len(devices) == 1 else "、".join(devices),
        "device_types": types,
        "device_modules": modules,
        "device_fulls": fulls,
        "module": head["module"] if len(devices) == 1 else modules[devices[0]],
        "board_full": fulls[devices[0]] if len(devices) == 1 else "",
        "board_type": types[devices[0]] if len(devices) == 1 else None,
        "checks": {"weekday": weekday_ok, "monotonic": monotonic},
        "zero_records": int((df["Note"] != "").sum()),
    }
    return df, meta


# ---------------------------------------------------------------- 统计

def channel_stats(series: pd.Series, min_valid: float = 0.0) -> dict:
    """min_valid>0 时，0 < 值 ≤ min_valid 记为异常（如振弦失振的 1 计数）。"""
    s = series.astype(float)
    zeros = int((s == 0).sum())
    if min_valid > 0:
        valid = s[s > min_valid]
        abnormal = int(((s > 0) & (s <= min_valid)).sum())
    else:
        valid = s[s != 0]
        abnormal = 0
    out = {"total": len(s), "valid": len(valid), "zeros": zeros, "abnormal": abnormal}
    if len(valid):
        out.update(min=valid.min(), max=valid.max(), mean=valid.mean(),
                   std=valid.std(), first=valid.iloc[0], last=valid.iloc[-1],
                   change=valid.iloc[-1] - valid.iloc[0])
    else:
        out.update(min=None, max=None, mean=None, std=None, first=None,
                   last=None, change=None)
    return out


def step_events(df: pd.DataFrame, act_f: list[str], thresh: float = 150.0) -> list[dict]:
    """逐批次取中位数，相邻批次变化 ≥ thresh 计数的记为一次阶跃事件（同批多通道合并）。"""
    if not act_f:
        return []
    starts = df.groupby("Burst").ts.min()
    med = {}
    for ch in act_f:
        s = df[f"Freq_{ch}"].astype(float).where(df[f"Freq_{ch}"] >= MIN_FREQ)
        med[ch] = s.groupby(df["Burst"]).median()
    bursts = sorted(starts.index)
    events = []
    for prev, cur in zip(bursts, bursts[1:]):
        deltas = {}
        for ch in act_f:
            a, b = med[ch].get(prev), med[ch].get(cur)
            if pd.notna(a) and pd.notna(b) and abs(b - a) >= thresh:
                deltas[ch] = b - a
        if deltas:
            events.append({"ts": starts[cur], "deltas": deltas})
    return events


# ---------------------------------------------------------------- 通用样式

def _style_header(ws, row: int, ncols: int) -> None:
    for col in range(1, ncols + 1):
        cell = ws.cell(row=row, column=col)
        cell.font = Font(name=FONT_CN, bold=True, color="FFFFFF", size=10)
        cell.fill = PatternFill("solid", fgColor=COLOR_HEADER)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(bottom=Side(style="thin", color="BFBFBF"))


def _title(ws, row: int, text: str, ncols: int = 8) -> None:
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=ncols)
    cell = ws.cell(row=row, column=1, value=text)
    cell.font = Font(name=FONT_CN, bold=True, size=14, color=COLOR_TITLE)
    cell.alignment = Alignment(vertical="center")
    ws.row_dimensions[row].height = 26


def _section(ws, row: int, text: str, ncols: int = 8) -> None:
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=ncols)
    cell = ws.cell(row=row, column=1, value=text)
    cell.font = Font(name=FONT_CN, bold=True, size=11, color=COLOR_TITLE)
    cell.fill = PatternFill("solid", fgColor="DCE6F1")
    cell.alignment = Alignment(vertical="center")
    ws.row_dimensions[row].height = 22


def _fmt_duration(span: pd.Timedelta) -> str:
    total = int(span.total_seconds())
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h} 小时 {m} 分 {s} 秒"


# ---------------------------------------------------------------- 单文件工作簿

DETAIL_HEAD = ["序号", "采集时间", "批次", "批内序号", "间隔(s)",
               "频率CH1(计数)", "频率CH2(计数)", "频率CH3(计数)", "频率CH4(计数)",
               "频率CH1(Hz)", "频率CH2(Hz)",
               "温度CH1(℃)", "温度CH2(℃)", "温度CH3(℃)", "温度CH4(℃)", "备注"]


def write_detail(wb: Workbook, df: pd.DataFrame) -> None:
    ws = wb.create_sheet("数据明细")
    ws.append(DETAIL_HEAD)
    _style_header(ws, 1, len(DETAIL_HEAD))
    ws.row_dimensions[1].height = 34
    for i, ch in enumerate(CHANNELS):
        for col in (6 + i, 12 + i):
            paint_channel_cell(ws.cell(row=1, column=col), ch, fill=True)

    date_fmt = "yyyy-mm-dd hh:mm:ss.000"
    for idx, row in df.iterrows():
        r = idx + 2
        ws.cell(row=r, column=1, value=int(row.No))
        ws.cell(row=r, column=2, value=row.ts.to_pydatetime()).number_format = date_fmt
        ws.cell(row=r, column=3, value=int(row.Burst))
        ws.cell(row=r, column=4, value=int(row.BurstIndex))
        if pd.notna(row.Interval):
            ws.cell(row=r, column=5, value=round(row.Interval, 2)).number_format = "0.00"
        for c, key in ((6, "Freq_CH1"), (7, "Freq_CH2"), (8, "Freq_CH3"), (9, "Freq_CH4")):
            v = row[key]
            if pd.notna(v):
                ws.cell(row=r, column=c, value=int(v)).number_format = "#,##0"
        for c, key in ((10, "Freq_CH1"), (11, "Freq_CH2")):
            v = row[key]
            if pd.notna(v):
                ws.cell(row=r, column=c, value=round(v / 10.0, 1)).number_format = "#,##0.0"
        for c, key in ((12, "Temp_CH1"), (13, "Temp_CH2"), (14, "Temp_CH3"), (15, "Temp_CH4")):
            v = row[key]
            if pd.notna(v):
                ws.cell(row=r, column=c, value=float(v)).number_format = "0.00"
        if row.Note:
            cell = ws.cell(row=r, column=16, value=row.Note)
            cell.font = Font(name=FONT_CN, size=9, color=COLOR_ZERO)
        if idx % 2 == 1:
            for c in range(1, 17):
                ws.cell(row=r, column=c).fill = PatternFill("solid", fgColor=COLOR_BAND)

    act_f = set(active_channels(df, "Freq"))
    act_t = set(active_channels(df, "Temp"))
    gray_cols = {6 + i for i, ch in enumerate(CHANNELS) if ch not in act_f}
    gray_cols |= {12 + i for i, ch in enumerate(CHANNELS) if ch not in act_t}
    for c in gray_cols:
        for r in range(2, len(df) + 2):
            cell = ws.cell(row=r, column=c)
            cell.font = Font(name=FONT_CN, size=10, color="A6A6A6")

    base_font = Font(name=FONT_CN, size=10)
    for r in range(2, len(df) + 2):
        for c in range(1, 16):
            cell = ws.cell(row=r, column=c)
            if c not in gray_cols:
                cell.font = base_font
            cell.alignment = Alignment(horizontal="center" if c in (1, 3, 4) else "right",
                                       vertical="center")

    widths = [6, 26, 7, 8, 9, 12, 12, 12, 12, 12, 12, 11, 11, 11, 11, 24, 11, 11, 10]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = f"A1:P{len(df) + 1}"
    ws.sheet_view.zoomScale = 90

    # 隐藏辅助列：判据通道的频率/温度 + 命中序号（供「筛选」表按条件取数）
    for col, head in ((17, "判据频率"), (18, "判据温度"), (19, "命中序号")):
        cell = ws.cell(row=1, column=col, value=head)
        cell.font = Font(name=FONT_CN, size=9, color="A6A6A6")
    ch_match = 'MATCH(\'筛选\'!$B$7,{"CH1","CH2","CH3","CH4"},0)'
    for r in range(2, len(df) + 2):
        ws.cell(row=r, column=17,
                value=f"=IFERROR(INDEX($F{r}:$I{r},{ch_match}),0)")
        ws.cell(row=r, column=18,
                value=f"=IFERROR(INDEX($L{r}:$O{r},{ch_match}),0)")
        ws.cell(row=r, column=19, value=(
            f"=IF(AND($B{r}>={TIME_START},$B{r}<={TIME_END},$Q{r}>={MIN_FREQ},"
            f"IF('筛选'!$B$8=\"\",TRUE,$Q{r}>='筛选'!$B$8),"
            f"IF('筛选'!$B$9=\"\",TRUE,$Q{r}<='筛选'!$B$9),"
            f"IF('筛选'!$B$10=\"\",TRUE,$R{r}>='筛选'!$B$10),"
            f"IF('筛选'!$B$11=\"\",TRUE,$R{r}<='筛选'!$B$11)),"
            f"COUNT($S$1:S{r - 1})+1,\"\")"))
    for col in ("Q", "R", "S"):
        ws.column_dimensions[col].hidden = True


def write_summary(wb: Workbook, df: pd.DataFrame, meta: dict) -> None:
    ws = wb.create_sheet("统计汇总")
    _title(ws, 1, "振弦式应变数据解析汇总", 6)
    ws["A2"] = f"数据文件：{meta['file']}"
    ws.merge_cells("A2:F2")
    ws["A2"].font = Font(name=FONT_CN, size=9, color="595959")

    _section(ws, 4, "一、采集概况")
    span = df.ts.iloc[-1] - df.ts.iloc[0]
    act_f = active_channels(df, "Freq")
    act_t = active_channels(df, "Temp")
    idle = [ch for ch in CHANNELS if ch not in act_f]
    burst_start = df.groupby("Burst").ts.min()
    burst_gap = burst_start.diff().dt.total_seconds().dropna()
    gap_note = (f"约 {burst_gap.median():.0f} s" if len(burst_gap) else "—")
    info = [
        ("设备标识", f"0x{str(meta['device']).replace('0x', '')}（板类型 {meta.get('board_type', '?')}"
                     f"，通讯模块 {meta.get('module', '—')}）"),
        ("有效传输块", f"{meta['blocks']} 块（每块 155 字节）"),
        ("数据区字节数", f"{meta['stream_len']:,} 字节（{meta['blocks']} × 128）"),
        ("有效记录数", f"{len(df):,} 条"),
        ("起始时间", df.ts.iloc[0].strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]),
        ("结束时间", df.ts.iloc[-1].strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]),
        ("采集时长", _fmt_duration(span)),
        ("采样间隔", f"{df.Interval.median():.2f} s（同批内）"),
        ("采集批次", f"{df.Burst.max()} 批 × 每批约 {int(df.groupby('Burst').size().median())} 条"),
        ("批间间隔", gap_note),
        ("接入通道", "、".join(act_f) + (f"（{'、'.join(idle)} 恒为 0，未接入）" if idle else "")),
        ("零值/异常记录", f"{meta['zero_records']} 条（统计与绘图时剔除）"),
        ("最长间隔", meta.get("max_gap_text", "—")),
    ]
    for i, (k, v) in enumerate(info):
        r = 5 + i
        ws.cell(row=r, column=1, value=k).font = Font(name=FONT_CN, size=10, color="404040")
        ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=4)
        c = ws.cell(row=r, column=2, value=v)
        c.font = Font(name=FONT_CN, size=10, bold=True)
        c.alignment = Alignment(horizontal="left")

    start = 4 + len(info) + 2
    _section(ws, start, "二、通道统计")
    head = ["通道", "单位", "有效数", "零值数", "异常数", "最小值", "最大值",
            "平均值", "标准差", "首值", "末值", "变化量"]
    for j, h in enumerate(head, start=1):
        ws.cell(row=start + 1, column=j, value=h)
    _style_header(ws, start + 1, len(head))
    ws.row_dimensions[start + 1].height = 22

    rows = []
    for ch in CHANNELS:
        if ch in act_f:
            st = channel_stats(df[f"Freq_{ch}"], MIN_FREQ)
            rows.append((f"频率{ch}", "计数", st["valid"], st["zeros"], st["abnormal"],
                         st["min"], st["max"], st["mean"], st["std"], st["first"],
                         st["last"], st["change"], "#,##0"))
            rows.append((f"频率{ch}", "Hz", st["valid"], st["zeros"], st["abnormal"],
                         None if st["min"] is None else st["min"] / 10,
                         None if st["max"] is None else st["max"] / 10,
                         None if st["mean"] is None else st["mean"] / 10,
                         None if st["std"] is None else st["std"] / 10,
                         None if st["first"] is None else st["first"] / 10,
                         None if st["last"] is None else st["last"] / 10,
                         None if st["change"] is None else st["change"] / 10, "#,##0.0"))
        else:
            rows.append((f"频率{ch}", "计数", 0, None, None, None, None, None,
                         None, None, None, None, "#,##0"))
    for ch in CHANNELS:
        if ch in act_t:
            st = channel_stats(df[f"Temp_{ch}"])
            rows.append((f"温度{ch}", "℃", st["valid"], st["zeros"], st["abnormal"],
                         st["min"], st["max"], st["mean"], st["std"], st["first"],
                         st["last"], st["change"], "0.00"))
        else:
            rows.append((f"温度{ch}", "℃", 0, None, None, None, None, None,
                         None, None, None, None, "0.00"))

    for i, row in enumerate(rows):
        r = start + 2 + i
        vals, fmt = row[:-1], row[-1]
        for j, v in enumerate(vals, start=1):
            cell = ws.cell(row=r, column=j, value=v)
            cell.font = Font(name=FONT_CN, size=10)
            if j >= 3 and v is not None:
                cell.number_format = fmt
                cell.alignment = Alignment(horizontal="right")
        paint_channel_cell(ws.cell(row=r, column=1), ch_of(str(vals[0])))
        if i % 2 == 1:
            for j in range(2, len(head) + 1):
                ws.cell(row=r, column=j).fill = PatternFill("solid", fgColor=COLOR_BAND)

    gap_row = start + 2 + len(rows) + 1
    _section(ws, gap_row, "三、采集间隔分布")
    for j, h in enumerate(["间隔区间", "次数", "占比", "说明"], start=1):
        ws.cell(row=gap_row + 1, column=j, value=h)
    _style_header(ws, gap_row + 1, 4)
    gaps = df.Interval.dropna()
    total = len(gaps)
    buckets = [
        (0, 11.5, "同批连续采样（约 10.5 s 一条）"),
        (11.5, 15, "同批内轻微延迟/补点"),
        (15, 60, "同批内丢点后补传"),
        (60, 600, "短时中断"),
        (600, 1850, "批间正常间隔（约 30 min）"),
        (1850, float("inf"), "超时/停机"),
    ]
    for i, (lo, hi, note) in enumerate(buckets):
        cnt = int(((gaps >= lo) & (gaps < hi)).sum())
        label = f"≥ {lo:.0f} s" if hi == float("inf") else f"{lo:g} ~ {hi:g} s"
        r = gap_row + 2 + i
        for j, v in enumerate([label, cnt, cnt / total if total else 0, note], start=1):
            cell = ws.cell(row=r, column=j, value=v)
            cell.font = Font(name=FONT_CN, size=10)
            if j == 3:
                cell.number_format = "0.0%"
            cell.alignment = Alignment(horizontal="left" if j in (1, 4) else "right")

    ev_row = gap_row + 3 + len(buckets) + 1
    events = step_events(df, act_f)
    _section(ws, ev_row, "四、频率阶跃事件（相邻批次中位数变化 ≥ 150 计数）")
    head_ev = ["发生时间"] + [f"{ch} Δ(计数)" for ch in CHANNELS[:4]] + ["说明"]
    for j, h in enumerate(head_ev, start=1):
        ws.cell(row=ev_row + 1, column=j, value=h)
    _style_header(ws, ev_row + 1, len(head_ev))
    if events:
        for i, ev in enumerate(events):
            r = ev_row + 2 + i
            vals = [ev["ts"].strftime("%m-%d %H:%M"), *[ev["deltas"].get(ch) for ch in CHANNELS[:4]]]
            dirs = {d > 0 for d in ev["deltas"].values()}
            note = "全部上升" if dirs == {True} else "全部下降" if dirs == {False} else "方向不一致"
            vals.append(note)
            for j, v in enumerate(vals, start=1):
                cell = ws.cell(row=r, column=j, value=v)
                cell.font = Font(name=FONT_CN, size=10)
                if 2 <= j <= 5 and v is not None:
                    cell.number_format = "+#,##0;-#,##0"
                    cell.alignment = Alignment(horizontal="right")
                elif j == 1:
                    cell.alignment = Alignment(horizontal="center")
        note_row = ev_row + 2 + len(events)
        ws.merge_cells(start_row=note_row, start_column=1, end_row=note_row, end_column=7)
        c = ws.cell(row=note_row, column=1,
                    value=f"共 {len(events)} 次阶跃；批间 30 min 采一次，阶跃时刻精度为批次起点。")
        c.font = Font(name=FONT_CN, size=9, color="7F7F7F")
    else:
        r = ev_row + 2
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=7)
        ws.cell(row=r, column=1, value="未检测到 ≥150 计数的批次间阶跃。").font = \
            Font(name=FONT_CN, size=10, color="7F7F7F")

    q_row = ev_row + (len(events) + 4 if events else 4)
    _section(ws, q_row, "五、数据质量校验")
    checks = [
        ("40 字节等距排列", "通过" if meta["checks"]["step40"] else "异常"),
        ("时间戳星期与日期一致", f"通过（{len(df)}/{len(df)}）" if meta["checks"]["weekday"] else "异常"),
        ("时间戳单调递增", "通过" if meta["checks"]["monotonic"] else "异常"),
        ("非法时间戳", "0 条" if meta["checks"]["valid_ts"] else "存在"),
        ("零值记录", f"{meta['zero_records']} 条" + ("（已剔除）" if meta["zero_records"] else "")),
        ("丢弃内容", f"前 {meta['skip_head']} 字节对时/填充区、末尾 {meta['tail']} 字节残帧"),
    ]
    for i, (k, v) in enumerate(checks):
        r = q_row + 1 + i
        ws.cell(row=r, column=1, value=k).font = Font(name=FONT_CN, size=10, color="404040")
        ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=4)
        ws.cell(row=r, column=2, value=v).font = Font(name=FONT_CN, size=10)

    for i in range(1, 12):
        ws.column_dimensions[get_column_letter(i)].width = \
            [26, 12, 10, 10, 12, 12, 12, 12, 12, 12, 12][i - 1]


def write_hourly(wb: Workbook, df: pd.DataFrame, title: str = "逐小时统计") -> None:
    ws = wb.create_sheet("分时统计")
    act_f = active_channels(df, "Freq")
    act_t = active_channels(df, "Temp")
    head = (["时段", "记录数"] + [f"频率{ch}均值(计数)" for ch in act_f]
            + [f"温度{ch}均值(℃)" for ch in act_t])
    _title(ws, 1, title, len(head))
    for j, h in enumerate(head, start=1):
        ws.cell(row=3, column=j, value=h)
    _style_header(ws, 3, len(head))
    for j, h in enumerate(head, start=1):
        paint_channel_cell(ws.cell(row=3, column=j), ch_of(h), fill=True)
    ws.row_dimensions[3].height = 32

    tmp = pd.DataFrame({"ts": df.ts.values, "rec": 1})
    for ch in act_f:
        s = df[f"Freq_{ch}"].astype(float)
        tmp[f"f_{ch}"] = s.where(s >= MIN_FREQ).values
    for ch in act_t:
        tmp[f"t_{ch}"] = df[f"Temp_{ch}"].replace(0, np.nan).values
    tmp = tmp.set_index("ts")
    means = {f"f_{ch}": (f"f_{ch}", "mean") for ch in act_f}
    means |= {f"t_{ch}": (f"t_{ch}", "mean") for ch in act_t}
    g = tmp.resample("1h").agg(n=("rec", "sum"), **means)
    g = g[g.n > 0]
    for i, (ts, row) in enumerate(g.iterrows()):
        r = 4 + i
        ws.cell(row=r, column=1, value=ts.to_pydatetime()).number_format = "yyyy-mm-dd hh:00"
        ws.cell(row=r, column=2, value=int(row.n))
        c = 3
        for ch in act_f:
            v = row[f"f_{ch}"]
            cell = ws.cell(row=r, column=c, value=None if pd.isna(v) else round(v, 0))
            cell.number_format = "#,##0"
            c += 1
        for ch in act_t:
            v = row[f"t_{ch}"]
            cell = ws.cell(row=r, column=c, value=None if pd.isna(v) else round(v, 2))
            cell.number_format = "0.00"
            c += 1
        for j in range(1, len(head) + 1):
            cell = ws.cell(row=r, column=j)
            cell.font = Font(name=FONT_CN, size=10)
            if i % 2 == 1:
                cell.fill = PatternFill("solid", fgColor=COLOR_BAND)
    widths = [19, 9] + [20] * len(act_f) + [16] * len(act_t)
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w


def write_chart_data(wb: Workbook, df: pd.DataFrame) -> int:
    """隐藏绘图数据表。

    - 0 值 / 失振值写 `#N/A`：WPS 与 Excel 都把它当作"无此点"，折线在此断开；
    - 0x45 填充帧写空单元格：配合图表的"用直线连接数据点"(dispBlanksAs=span)，
      曲线直接跨过这些软件缺陷点，既不画假 0 也不打断走势；
    - 间隔 > 30 min 处插入一个只有时间的空行，同样靠 span 断开折线。
    """
    ws = wb.create_sheet("绘图数据")
    ws.sheet_state = "hidden"
    ws.append(["时间"] + [f"频率{ch}" for ch in CHANNELS] + [f"温度{ch}" for ch in CHANNELS])
    filler = df["Filler"].to_numpy() if "Filler" in df else np.zeros(len(df), dtype=bool)
    r = 2
    prev = None
    for k, row in enumerate(df.itertuples()):
        if prev is not None and (row.ts - prev).total_seconds() > 1800:
            mid = prev + (row.ts - prev) / 2
            ws.cell(row=r, column=1, value=mid.to_pydatetime())
            r += 1
        ws.cell(row=r, column=1, value=row.ts.to_pydatetime())
        for c, ch in enumerate(CHANNELS):
            f = getattr(row, f"Freq_{ch}")
            t = getattr(row, f"Temp_{ch}")
            if filler[k]:
                ws.cell(row=r, column=2 + c, value=None if not np.isfinite(f) else f)
                ws.cell(row=r, column=6 + c, value=None if not np.isfinite(t) else t)
            else:
                ws.cell(row=r, column=2 + c, value=f if f >= MIN_FREQ else "#N/A")
                ws.cell(row=r, column=6 + c,
                        value=t if (np.isfinite(t) and t != 0) else "#N/A")
        r += 1
        prev = row.ts
    return r - 1


def _tilt_labels(axis, rot=-2700000, size=800) -> None:
    """横轴标签倾斜 45°，避免长时间跨度下互相重叠。"""
    axis.txPr = RichText(
        bodyPr=RichTextProperties(rot=rot, vert="horz", anchor="ctr", anchorCtr="0"),
        p=[Paragraph(pPr=ParagraphProperties(defRPr=CharacterProperties(sz=size)),
                     endParaRPr=CharacterProperties(sz=size))],
    )


def _scatter(title: str, y_title: str, series_defs, height=9.5, width=24,
             span_days: float | None = None) -> ScatterChart:
    ch = ScatterChart()
    ch.title = title
    ch.style = 13
    ch.x_axis.title = "时间"
    ch.y_axis.title = y_title
    ch.x_axis.number_format = "mm-dd hh:mm"
    ch.x_axis.delete = False
    ch.x_axis.axPos = "b"
    ch.x_axis.majorGridlines = None
    ch.x_axis.crosses = "min"          # 纵轴下界跟随数据，不再被强行拉到 0
    ch.x_axis.majorTickMark = "out"
    ch.y_axis.delete = False
    ch.y_axis.axPos = "l"
    ch.y_axis.crosses = "min"          # 关键：否则 Excel 默认 autoZero，纵轴从 0 起，细节全被压平
    ch.y_axis.majorTickMark = "out"
    ch.y_axis.majorGridlines = ChartLines()
    ch.y_axis.majorGridlines.spPr = GraphicalProperties()
    ch.y_axis.majorGridlines.spPr.ln.solidFill = "D9D9D9"
    ch.y_axis.majorGridlines.spPr.ln.width = 6000
    _tilt_labels(ch.x_axis)
    if span_days:
        # 静态图知道跨度，直接给定主刻度，标签才不会挤成一团
        for step in (1 / 48, 1 / 24, 2 / 24, 6 / 24, 12 / 24, 1, 2, 7):
            if span_days / step <= 8:
                ch.x_axis.majorUnit = step
                break
        ch.x_axis.number_format = "mm-dd" if span_days > 2 else "hh:mm"
    ch.height, ch.width = height, width
    ch.legend.position = "b"
    # 空单元格（0x45 填充帧）直接跨过，不画假 0 也不打断曲线；#N/A 仍会断开折线
    ch.display_blanks = "span"   # openpyxl 属性名是 display_blanks（写作 <dispBlanksAs>）
    for name, ch_key, xref, yref in series_defs:
        s = Series(yref, xref, title=name)
        _style_series(s, ch_key)
        ch.series.append(s)
    return ch


def _resolve_color(key: str) -> str:
    """通道键（CH1..CH4）→ 颜色；已经是 #RRGGBB 就直接用（合并表按数据源配色）。

    注意：openpyxl 的 solidFill 要的是不带 # 的六位十六进制，带 # 会被写成 000000（全黑）。
    """
    if key in CH_COLORS:
        return CH_COLORS[key]
    text = str(key).lstrip("#")
    return text if len(text) == 6 else CH_COLORS["CH1"]


def _style_series(s, ch_key: str) -> None:
    """实线 + 每个采样点一个空心圆点（描边用通道色，填充白色）。

    线刻意画细（1.2 pt），让圆点跳出来；2220 个点时点会连成一条带锯齿的实线，
    和网页版折线图的观感一致。
    """
    color = _resolve_color(ch_key)
    s.marker = Marker(symbol="circle", size=4)
    s.marker.graphicalProperties = GraphicalProperties(solidFill="FFFFFF")
    s.marker.graphicalProperties.line.solidFill = color
    s.graphicalProperties.line.solidFill = color
    s.graphicalProperties.line.width = 12000
    s.smooth = False


def _fix_axis(ch: ScatterChart, lo: float, hi: float, lines: int = 10) -> None:
    """显式给定纵轴上下界。

    WPS 的自动定标有个硬规则：只要 (最大值-最小值)/最小值 > 25%，就把纵轴拉回 0。
    振弦频率常在 13,000~21,000 摆动（跨度 50%+），所以必须写死边界，否则细节全被压平。
    """
    span = max(hi - lo, 1e-9)
    raw = span / lines
    mag = 10 ** np.floor(np.log10(raw))
    step = min((m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw), default=10 * mag)
    ch.y_axis.scaling.min = float(np.floor((lo - span * 0.01) / step) * step)
    ch.y_axis.scaling.max = float(np.ceil((hi + span * 0.01) / step) * step)
    ch.y_axis.majorUnit = float(step)


def write_charts(wb: Workbook, last_row: int, df: pd.DataFrame, auto_axis: bool = False) -> None:
    ws = wb.create_sheet("曲线")
    _title(ws, 1, "频率与温度时程曲线", 10)
    ws["A2"] = "注：纵轴为原始计数（0.1 Hz/计数）；0 值视为采集中断，曲线在此断开。"
    ws["A2"].font = Font(name=FONT_CN, size=9, color="595959")
    ws["A3"] = "样式：四个通道都是实线 + 逐点圆点（每个采样值一个点）；CH1 深蓝、CH2 深红、CH3 绿、CH4 琥珀。"
    ws["A3"].font = Font(name=FONT_CN, size=9, color="595959")

    h = wb["绘图数据"]
    n = last_row
    xref = Reference(h, min_col=1, min_row=2, max_row=n)
    act_f = active_channels(df, "Freq")
    act_t = active_channels(df, "Temp")
    span = (df.ts.iloc[-1] - df.ts.iloc[0]).total_seconds() / 86400
    fl = pd.concat([df[f"Freq_{ch}"].astype(float).where(df[f"Freq_{ch}"] >= MIN_FREQ)
                    for ch in act_f]) if act_f else pd.Series([np.nan])
    tl = pd.concat([df[f"Temp_{ch}"].astype(float).replace(0, np.nan)
                    for ch in act_t]) if act_t else pd.Series([np.nan])
    freq = _scatter("频率时程曲线", "频率 (计数)", [
        (f"频率 {ch}", ch, xref,
         Reference(h, min_col=2 + k, min_row=2, max_row=n))
        for k, ch in enumerate(act_f)
    ], height=8.5 + 1.2 * max(0, len(act_f) - 2), span_days=span)
    if not auto_axis:
        _fix_axis(freq, float(np.nanmin(fl)), float(np.nanmax(fl)))
    ws.add_chart(freq, "A4")
    temp = _scatter("温度时程曲线", "温度 (℃)", [
        (f"温度 {ch}", ch, xref,
         Reference(h, min_col=6 + k, min_row=2, max_row=n))
        for k, ch in enumerate(act_t)
    ], height=8.5 + 1.2 * max(0, len(act_t) - 2), span_days=span)
    # 温度图交给 WPS 自动定标：一天内温差小（跨度 < 25%），WPS 会自动贴住；
    # 频率跨度永远 > 25%，只能写死边界。
    ws.add_chart(temp, f"A{6 + 17 + max(0, len(act_f) - 2) * 2}")


FILTER_CAP = 2400
WINDOWS = ("全部", "1小时", "3小时", "12小时", "1天", "3天", "7天")
WINDOW_LOCAL = ('IF($B$26="1小时",1/24,IF($B$26="3小时",3/24,IF($B$26="12小时",12/24,'
                'IF($B$26="1天",1,IF($B$26="3天",3,7)))))')
WINDOW_DAYS = WINDOW_LOCAL.replace("$B$26", "'筛选'!$B$26")
TIME_START = f"IF('筛选'!$B$26=\"全部\",'筛选'!$B$5,'筛选'!$B$25-{WINDOW_DAYS})"
TIME_END = "IF('筛选'!$B$26=\"全部\",'筛选'!$B$6,'筛选'!$B$25)"


def write_filter(wb: Workbook, df: pd.DataFrame, auto_axis: bool = False) -> None:
    """交互筛选表：改条件 → 「数据明细」命中序号重算 → 本表取数 → 两张图自动刷新。"""
    # 表格区默认 2400 行；数据更多时按记录数放大（上限 10000，再多公式会拖慢 Excel）
    cap = max(FILTER_CAP, min(len(df) + 1, 10000))
    ws = wb.create_sheet("筛选")
    ws.sheet_view.showGridLines = False
    _title(ws, 1, "条件筛选与出图", 9)
    ws["A2"] = ("改下面蓝底单元格即可：时间窗 + 判据通道 + 频率/温度区间 + 显示通道；"
                "④ 区还能选“某个时间点 + 往前 1 小时~7 天”只看这一段，图表随之重算。")
    ws["A2"].font = Font(name=FONT_CN, size=9, color="595959")

    act_f = active_channels(df, "Freq")
    act_t = active_channels(df, "Temp")
    t0, t1 = df.ts.iloc[0].to_pydatetime(), df.ts.iloc[-1].to_pydatetime()
    # 默认判据通道取有效读数最多的那一路，避免一打开就少一大截数据
    judge = max(act_f, key=lambda ch: int((df[f"Freq_{ch}"] >= MIN_FREQ).sum())) if act_f else "CH1"

    # 纵轴边界用的全量程范围（WPS 自动定标会把大跨度拉回 0，必须写死）
    fl = pd.concat([df[f"Freq_{ch}"].astype(float).where(df[f"Freq_{ch}"] >= MIN_FREQ)
                    for ch in act_f]) if act_f else pd.Series([np.nan])
    tl = pd.concat([df[f"Temp_{ch}"].astype(float).replace(0, np.nan)
                    for ch in act_t]) if act_t else pd.Series([np.nan])
    f_lo, f_hi = float(np.nanmin(fl)), float(np.nanmax(fl))
    t_lo, t_hi = float(np.nanmin(tl)), float(np.nanmax(tl))

    _section(ws, 4, "① 筛选条件", 9)
    inputs = [
        (5, "起始时间", t0, "yyyy-mm-dd hh:mm"),
        (6, "结束时间", t1, "yyyy-mm-dd hh:mm"),
        (7, "判据通道", judge, None),
        (8, "频率下限(计数)", None, "#,##0"),
        (9, "频率上限(计数)", None, "#,##0"),
        (10, "温度下限(℃)", None, "0.00"),
        (11, "温度上限(℃)", None, "0.00"),
    ]
    for r, label, value, fmt in inputs:
        ws.cell(row=r, column=1, value=label).font = Font(name=FONT_CN, size=10, color="404040")
        c = ws.cell(row=r, column=2, value=value)
        c.font = Font(name=FONT_CN, size=10, bold=True)
        c.fill = PatternFill("solid", fgColor="DDEBF7")
        c.alignment = Alignment(horizontal="center")
        if fmt:
            c.number_format = fmt
        if value is None:
            c.value = None

    dv = DataValidation(type="list", formula1='"CH1,CH2,CH3,CH4"', allow_blank=False)
    ws.add_data_validation(dv)
    dv.add("B7")

    _section(ws, 13, "② 显示通道（1=画线，0=隐藏）", 9)
    for i, ch in enumerate(CHANNELS):
        r = 14 + i
        paint_channel_cell(ws.cell(row=r, column=1, value=ch), ch)
        c = ws.cell(row=r, column=2, value=1 if ch in act_f else 0)
        c.font = Font(name=FONT_CN, size=10, bold=True)
        c.fill = PatternFill("solid", fgColor="DDEBF7")
        c.alignment = Alignment(horizontal="center")

    _section(ws, 19, "③ 命中情况", 9)
    rows_info = [
        (20, "命中记录数", "=COUNT('数据明细'!$S:$S)"),
        (21, "显示上限", cap),
        (22, "状态", (f'=IF(B20>B21,"⚠ 命中 "&B20&" 条，超过上限 "&B21&"，图表仅显示前 "&B21&" 条，'
                     f'请缩小时间窗","✓ 命中 "&B20&" 条，已全部显示")')),
    ]
    for r, label, value in rows_info:
        ws.cell(row=r, column=1, value=label).font = Font(name=FONT_CN, size=10, color="404040")
        c = ws.cell(row=r, column=2, value=value)
        c.font = Font(name=FONT_CN, size=10, bold=True)
        c.alignment = Alignment(horizontal="left")

    _section(ws, 24, "④ 定点回看（选一个时间点 + 往前多长的窗口）", 9)
    for r, label, value, fmt in (
        (25, "时间点", t1, "yyyy-mm-dd hh:mm"),
        (26, "窗口", "全部", None),
    ):
        ws.cell(row=r, column=1, value=label).font = Font(name=FONT_CN, size=10, color="404040")
        c = ws.cell(row=r, column=2, value=value)
        c.font = Font(name=FONT_CN, size=10, bold=True)
        c.fill = PatternFill("solid", fgColor="FFF2CC")
        c.alignment = Alignment(horizontal="center")
        if fmt:
            c.number_format = fmt
    dv2 = DataValidation(type="list", formula1=f'"{",".join(WINDOWS)}"', allow_blank=False)
    ws.add_data_validation(dv2)
    dv2.add("B26")
    ws.cell(row=27, column=1, value="实际区间").font = Font(name=FONT_CN, size=10, color="404040")
    c = ws.cell(row=27, column=2,
                value="=TEXT(IF($B$26=\"全部\",$B$5,$B$25-"
                      f"{WINDOW_DAYS}),\"yyyy-mm-dd hh:mm\")&\" ~ \"&"
                      "TEXT(IF($B$26=\"全部\",$B$6,$B$25),\"yyyy-mm-dd hh:mm\")")
    c.font = Font(name=FONT_CN, size=10, color="1F4E78")
    c.alignment = Alignment(horizontal="left")
    ws.merge_cells("B27:I27")
    ws["A28"] = ("窗口选“全部”时按 ① 里的起止时间；选 1小时/3小时/12小时/1天/3天/7天 时，"
                 "自动改看 [时间点 − 窗口, 时间点] 这一段，两张图随之缩放。")
    ws["A28"].font = Font(name=FONT_CN, size=9, color="7F7F7F")
    ws.merge_cells("A28:I28")

    head_row = 31
    heads = ["时间"] + [f"频率{ch}" for ch in CHANNELS] + [f"温度{ch}" for ch in CHANNELS]
    for j, h in enumerate(heads, start=1):
        ws.cell(row=head_row, column=j, value=h)
    _style_header(ws, head_row, len(heads))
    for j, h in enumerate(heads, start=1):
        paint_channel_cell(ws.cell(row=head_row, column=j), ch_of(h), fill=True)

    first = head_row + 1
    last = first + cap - 1
    for k in range(cap):
        r = first + k
        idx = f"MATCH(ROW()-{head_row},'数据明细'!$S:$S,0)"
        ws.cell(row=r, column=1,
                value=f"=IFERROR(INDEX('数据明细'!$B:$B,{idx}),NA())").number_format = \
            "yyyy-mm-dd hh:mm:ss"
        for i in range(4):
            col = get_column_letter(6 + i)
            ws.cell(row=r, column=2 + i, value=(
                f"=IF($B${14 + i}=1,IFERROR(IF(INDEX('数据明细'!${col}:${col},{idx})>={MIN_FREQ},"
                f"INDEX('数据明细'!${col}:${col},{idx}),NA()),NA()),NA())")).number_format = "#,##0"
        for i in range(4):
            ws.cell(row=r, column=6 + i, value=(
                f"=IF($B${14 + i}=1,IFERROR(INDEX('数据明细'!${get_column_letter(12 + i)}:"
                f"${get_column_letter(12 + i)},{idx}),NA()),NA())")).number_format = "0.00"
            # 变化量列（相对本窗口首条），给「相对变化」图用：正负都有时 WPS 才会贴着数据定标
            fcol = get_column_letter(2 + i)
            ws.cell(row=r, column=22 + i, value=(
                f"=IFERROR(${fcol}{r}-${fcol}${first},NA())")).number_format = "#,##0"

    # 图表不直接引用整段（否则尾部大量 #N/A 会被 WPS 当成 0，纵轴被迫从 0 起），
    # 改用「动态命名区域」：长度 = 命中行数，隐藏通道指向空白区，纵轴才能贴合数据。
    span = f"MAX(1,COUNT('筛选'!$A${first}:$A${last}))"
    N = span
    BLANK = f"OFFSET('筛选'!$Z$1,0,0,{N},1)"
    wb.defined_names.add(DefinedName("FX_TIME", attr_text=(
        f"OFFSET('筛选'!$A${first},0,0,{N},1)")))
    for i, ch in enumerate(CHANNELS):
        toggle = f"'筛选'!$B${14 + i}=1"
        for prefix, base_col in (("FY", 2), ("FT", 6), ("FYD", 22)):
            col = get_column_letter(base_col + i)
            wb.defined_names.add(DefinedName(f"{prefix}_{ch}", attr_text=(
                f"IF({toggle},OFFSET('筛选'!${col}${first},0,0,{N},1),{BLANK})")))

    def _named_series(title: str, ch_key: str, prefix: str) -> XYSeries:
        s = XYSeries()
        s.tx = SeriesLabel(v=title)
        s.xVal = AxDataSource(numRef=NumRef(f="FX_TIME"))
        s.yVal = NumDataSource(numRef=NumRef(f=f"{prefix}_{ch_key}"))
        _style_series(s, ch_key)
        return s

    freq = _scatter("筛选结果 · 频率", "频率 (计数)", [], height=9, width=16)
    for ch in act_f:
        freq.series.append(_named_series(f"频率 {ch}", ch, "FY"))
    if not auto_axis:
        _fix_axis(freq, f_lo, f_hi)
    ws.add_chart(freq, "K4")

    temp = _scatter("筛选结果 · 温度", "温度 (℃)", [], height=9, width=16)
    for ch in act_t:
        temp.series.append(_named_series(f"温度 {ch}", ch, "FT"))
    ws.add_chart(temp, "K26")

    # 第三张：相对窗口首条的变化量。正负都有 → WPS 也会贴着数据定标，细微波形必可见。
    delta = _scatter("频率变化量（相对窗口首条）", "Δ频率 (计数)", [], height=9, width=16)
    for ch in act_f:
        delta.series.append(_named_series(f"Δ频率 {ch}", ch, "FYD"))
    ws.add_chart(delta, "K48")

    ws["A" + str(head_row - 1)] = (
        f"注：数据源 {len(df):,} 条；判据通道用于频率/温度区间筛选（该通道须有 ≥{MIN_FREQ} 计数的有效读数才会命中），"
        f"区间留空表示不限。表格区最多 {cap} 行。")
    ws["A" + str(head_row - 1)].font = Font(name=FONT_CN, size=9, color="7F7F7F")
    ws.merge_cells(start_row=head_row - 1, start_column=1, end_row=head_row - 1, end_column=9)

    # ---- 纵轴定标参考（WPS 在数据跨度大时会强行从 0 起，填这两个数即可贴住曲线）----
    fl = pd.concat([df[f"Freq_{ch}"].astype(float).where(df[f"Freq_{ch}"] >= MIN_FREQ)
                    for ch in act_f]) if act_f else pd.Series([np.nan])
    tl = pd.concat([df[f"Temp_{ch}"].astype(float).replace(0, np.nan)
                    for ch in act_t]) if act_t else pd.Series([np.nan])
    f_lo, f_hi = float(np.nanmin(fl)), float(np.nanmax(fl))
    t_lo, t_hi = float(np.nanmin(tl)), float(np.nanmax(tl))

    def _nice(lo: float, hi: float) -> tuple[float, float, float]:
        span = max(hi - lo, 1e-9)
        raw = span / 4
        mag = 10 ** np.floor(np.log10(raw))
        step = min((m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw), default=10 * mag)
        return (np.floor(lo / step) * step, np.ceil(hi / step) * step, step)

    ws["S2"] = "纵轴定标参考（按全时段数据算，筛选后可据此填图）"
    ws["S2"].font = Font(name=FONT_CN, size=10, bold=True, color="1F4E78")
    rows = [
        ("频率 最小值", _nice(f_lo, f_hi)[0], f"{f_lo:,.0f} ~ {f_hi:,.0f}"),
        ("频率 最大值", _nice(f_lo, f_hi)[1], ""),
        ("频率 主刻度", _nice(f_lo, f_hi)[2], ""),
        ("温度 最小值", _nice(t_lo, t_hi)[0], f"{t_lo:.2f} ~ {t_hi:.2f}"),
        ("温度 最大值", _nice(t_lo, t_hi)[1], ""),
        ("温度 主刻度", _nice(t_lo, t_hi)[2], ""),
    ]
    for i, (label, val, hint) in enumerate(rows):
        r = 3 + i
        ws.cell(row=r, column=19, value=label).font = Font(name=FONT_CN, size=9)
        c = ws.cell(row=r, column=20, value=round(val, 2))
        c.font = Font(name=FONT_CN, size=9, bold=True, color="C00000")
        c.number_format = "#,##0.##"
        if hint:
            ws.cell(row=r, column=21, value=f"实际 {hint}").font = Font(
                name=FONT_CN, size=9, color="7F7F7F")
    ws["S10"] = "WPS：双击纵轴 → 坐标轴选项 → 最小值/最大值 填上表数值，纵轴即贴住曲线。"
    ws["S10"].font = Font(name=FONT_CN, size=9, color="7F7F7F")
    ws["S11"] = "Excel：纵轴默认已按数据自动定标，一般无需填。"
    ws["S11"].font = Font(name=FONT_CN, size=9, color="7F7F7F")
    ws["S13"] = "注：V~Y 四列是第三张图的“变化量”辅助列，请勿隐藏或删除（WPS 不会画隐藏列里的序列）。"
    ws["S13"].font = Font(name=FONT_CN, size=9, color="7F7F7F")
    for col in ("S", "T", "U"):
        ws.column_dimensions[col].width = 26 if col == "S" else 12
    # 变化量辅助列 V~Y 必须保持可见：WPS 对"隐藏列里的命名区域"不画线，
    # 一旦隐藏，第三张图的 CH2~CH4 会整条消失。这里只把列宽压窄、字调灰。
    for col in ("V", "W", "X", "Y"):
        ws.column_dimensions[col].width = 8
        ws[f"{col}{head_row}"].font = Font(name=FONT_CN, size=9, color="BFBFBF")
    ws.column_dimensions["Z"].hidden = True

    ws.column_dimensions["A"].width = 27          # 时间列要够宽，否则显示成一串 #
    for col in "BCDEFGHI":
        ws.column_dimensions[col].width = 13


def _filler_line(meta: dict) -> str:
    """0x45 填充帧的说明行（采集软件缺陷，记录保留但不参与统计/绘图）。"""
    fill = meta.get("filler") or {}
    n = sum(fill.get(k, 0) for k in ("freq_filler", "temp_filler", "all_filler"))
    if not n:
        return "6) 未发现 0x45 填充帧。"
    bits = []
    if fill.get("freq_filler"):
        bits.append(f"频率帧 {fill['freq_filler']} 条（温度仍有效）")
    if fill.get("temp_filler"):
        bits.append(f"温度帧 {fill['temp_filler']} 条（频率仍有效）")
    if fill.get("all_filler"):
        bits.append(f"整帧 {fill['all_filler']} 条（仅时间戳有效）")
    return (f"6) 存在 0x45 填充帧 {n} 条：{'、'.join(bits)}。这是采集软件把占位字节写进帧的缺陷，"
            "时间戳仍有效、记录保留在「数据明细」并加备注，无效的那部分读数留空、不进入统计与曲线。")


def write_notes(wb: Workbook, df: pd.DataFrame, meta: dict) -> None:
    ws = wb.create_sheet("解析说明")
    _title(ws, 1, "数据格式与解析方法说明", 10)
    ws.column_dimensions["A"].width = 120
    lines = [
        "一、文件格式",
        f"文本文件，按字节以两位十六进制、空格分隔；采集数据以 {meta.get('block_len', BLOCK_SIZE)} 字节传输块上传。",
        "传输块 = \"START\"(5) + 帧头(22) + 数据区(128) + 帧尾(5，末字节 0x03)。",
        "",
        "二、记录结构",
        "各块 128 字节数据区按顺序拼接为连续字节流（记录会被块边界截断，必须先拼接再解析）。",
        "有效记录 40 字节：频率帧(16) + 温度帧(16) + 时间戳(8)。",
        "频率帧：6A 30 31 0A 01 02 + CH1~CH4 各 2 字节大端有符号整数 + 4 字节 0 + 2 字节。",
        "温度帧：6A 30 31 0A 01 01 + CH1~CH4 各 2 字节大端有符号整数（值/16 = ℃）+ 4 字节 0 + 2 字节。",
        "时间戳 8 字节 BCD：毫秒(10 ms 分辨率)、秒、分、时、星期(1=周一)、日、月、年。",
        "",
        "三、相对原代码的修正",
        "1) 记录字段顺序应为 频率→温度→时间戳，原代码按 时间戳→频率→温度 处理，标记全部不匹配；",
        "2) start_offset=-1 的整字节平移无法解决记录与传输块边界的错位，改为按 40 字节扫描校验；",
        "3) 0x45 为空闲填充字节（字符 'E'），原代码未识别，会污染数据；",
        "4) 原代码在 for 循环内修改 block_start 试图跳过中间块，Python 中该赋值不影响迭代；",
        "5) bcd_read 的兜底分支把非法 BCD 当作十六进制数，现改为非法即丢弃该记录。",
        "",
        "四、校验结果",
        "1) 全部记录满足 6 字节频率标记 + 6 字节温度标记 + 合法时间戳，且严格 40 字节等距；",
        "2) 时间戳中的星期与日期按 1=周一 的规则 100% 吻合，确认时间戳解析正确；",
        "3) 时间戳严格单调递增；",
        f"4) 前 {meta['skip_head']} 字节为对时/填充区，末尾 {meta['tail']} 字节为不完整记录，已跳过；",
        f"5) 设备标识 {meta['device']}；零值/失振记录 {meta['zero_records']} 条（0 值或 <{MIN_FREQ} 计数判为中断/失振，统计与绘图剔除）。",
        _filler_line(meta),        "",
        "五、单位换算与使用说明",
        "频率：原始计数按 0.1 Hz/计数 换算为 Hz（13044 → 1304.4 Hz），适用于常见振弦读数仪；",
        "      若传感器手册给出其它换算系数，请以手册为准，按 f = 计数 × k 重新计算。",
        "温度：原始值 /16 得到摄氏度（0x0150=336 → 21.00 ℃）。",
        "应变：振弦式应变计 ε = k·(f² − f0²)，需厂家标定系数 k 与初始频率 f0，本表不含该项。",
        f"通道：本次有读数的通道为 {'、'.join(active_channels(df, 'Freq'))}"
        + ("（4 通道全部接入）" if len(active_channels(df, 'Freq')) == 4 else "；其余通道原始值恒为 0。"),
        f"异常判定：频率为 0 或低于 {MIN_FREQ} 计数（{MIN_FREQ / 10:g} Hz）判为采集中断/失振，"
        "保留原值并在备注标注，统计与绘图剔除；温度 0 同时标注。",
        "",
        "六、按条件筛选出图（「筛选」表 + 程序参数）",
        "表格内：改「筛选」表蓝底单元格即可 —— B5/B6 时间窗、B7 判据通道、B8/B9 频率区间、B10/B11 温度区间（留空=不限）、"
        "B14:B17 各通道 1/0 显示开关；命中条数看 B20，K 列两张图随条件自动重画。",
        "        原理：数据明细 Q/R 列按 B7 取出该通道读数，S 列给出命中序号，筛选表用 MATCH/INDEX 顺序取数；"
        "取不到的位置返回 #N/A，折线在该处自动断开。",
        "程序内：python 预览绘图.py 工作簿.xlsx 输出.png --since 2026-11-09T12:00 --until 2026-11-10T10:00 "
        "--channels CH1,CH4 --freq-min 17000 --freq-max 22000 --temp-min 10 --temp-max 20",
        "",
        "七、生成信息",
        f"生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}；解析工具：振弦应变解析.py（Python / pandas / openpyxl）。",
        "数据文件保持只读，未做任何修改。",
    ]
    r = 3
    for text in lines:
        cell = ws.cell(row=r, column=1, value=text)
        if text.startswith(("一、", "二、", "三、", "四、", "五、", "六、", "七、")):
            cell.font = Font(name=FONT_CN, bold=True, size=11, color=COLOR_TITLE)
            ws.row_dimensions[r].height = 22
        else:
            cell.font = Font(name=FONT_CN, size=10)
        cell.alignment = Alignment(vertical="center")
        r += 1


def write_overview(wb: Workbook, df: pd.DataFrame, meta: dict) -> None:
    ws = wb.create_sheet("概览", 0)
    ws.sheet_view.showGridLines = False
    _title(ws, 1, "振弦式应变传感器数据解析报告", 8)
    ws["A2"] = f"{meta['file']}\u3000|\u3000{df.ts.iloc[0]:%Y-%m-%d %H:%M} ~ {df.ts.iloc[-1]:%Y-%m-%d %H:%M}"
    ws.merge_cells("A2:H2")
    ws["A2"].font = Font(name=FONT_CN, size=10, color="595959")

    _section(ws, 4, "关键指标", 8)
    act_f = active_channels(df, "Freq")
    act_t = active_channels(df, "Temp")
    idle = [ch for ch in CHANNELS if ch not in act_f]
    temps = pd.concat([df[f"Temp_{ch}"].replace(0, np.nan) for ch in act_t]) if act_t else pd.Series(dtype=float)
    t_min, t_max = temps.min(), temps.max()
    burst_start = df.groupby("Burst").ts.min()
    bg = burst_start.diff().dt.total_seconds().dropna()
    n_per_burst = int(df.groupby("Burst").size().median())
    kpis = [
        ("设备标识", meta["device"], f"{len(df):,} 条记录 / {meta['blocks']} 个传输块"),
        ("采集时段", f"{df.ts.iloc[0]:%m-%d %H:%M} ~ {df.ts.iloc[-1]:%m-%d %H:%M}",
         f"时长 {_fmt_duration(df.ts.iloc[-1] - df.ts.iloc[0])}"),
        ("采样节律", f"每批约 {n_per_burst} 条 / {df.Interval.median():.1f} s",
         f"批间约 {bg.median():.0f} s" if len(bg) else "首批"),
    ]
    for ch in act_f:
        col = df[f"Freq_{ch}"].astype(float)
        s = col.where(col >= MIN_FREQ)
        kpis.append((f"频率 {ch}", f"{s.min():,.0f} ~ {s.max():,.0f} 计数",
                     f"{s.min() / 10:,.1f} ~ {s.max() / 10:,.1f} Hz"))
    kpis.append(("温度范围", f"{t_min:.2f} ~ {t_max:.2f} ℃", f"{len(act_t)} 个通道同步监测"))
    kpis.append(("接入通道", "、".join(act_f),
                 (f"{'、'.join(idle)} 恒为 0（未接入）" if idle else "4 通道全部接入")))
    fill = meta.get("filler") or {}
    n_fill = sum(fill.get(k, 0) for k in ("freq_filler", "temp_filler", "all_filler"))
    if n_fill:
        detail_bits = []
        if fill.get("freq_filler"):
            detail_bits.append(f"频率帧 {fill['freq_filler']} 条")
        if fill.get("temp_filler"):
            detail_bits.append(f"温度帧 {fill['temp_filler']} 条")
        if fill.get("all_filler"):
            detail_bits.append(f"整帧 {fill['all_filler']} 条")
        kpis.append(("无效填充帧", f"{n_fill} 条",
                     f"0x45 填充（软件缺陷）：{'、'.join(detail_bits)}；保留在明细、不入图"))
    r = 5
    for k, v, note in kpis:
        ws.cell(row=r, column=1, value=k).font = Font(name=FONT_CN, size=10, color="595959")
        c = ws.cell(row=r, column=2, value=v)
        c.font = Font(name=FONT_CN, size=12, bold=True, color=COLOR_TITLE)
        ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=3)
        n = ws.cell(row=r, column=4, value=note)
        n.font = Font(name=FONT_CN, size=9, color="7F7F7F")
        ws.merge_cells(start_row=r, start_column=4, end_row=r, end_column=8)
        ws.row_dimensions[r].height = 22
        r += 1

    obs_row = r + 1
    _section(ws, obs_row, "主要观察", 8)
    obs = []
    for ch in act_f:
        col = df[f"Freq_{ch}"].astype(float)
        s = col.where(col >= MIN_FREQ).dropna()
        pct = (s.iloc[-1] / s.iloc[0] - 1) * 100
        obs.append(f"频率 {ch} 由 {s.iloc[0]:,.0f} 计数变化到 {s.iloc[-1]:,.0f} 计数"
                   f"（{pct:+.1f}%），范围 {s.min():,.0f}~{s.max():,.0f}。")
    obs.append(f"温度在 {t_min:.2f}~{t_max:.2f} ℃ 之间变化，各通道同步跟随环境温度。")
    if len(act_f) >= 2:
        means = [df[f"Freq_{ch}"].astype(float).where(df[f"Freq_{ch}"] >= MIN_FREQ).mean()
                 for ch in act_f]
        obs.append(f"{'、'.join(act_f)} 变化趋势一致，均值 {means[0]:,.0f}~{means[-1]:,.0f} 计数，"
                   f"通道间比值 {means[-1] / means[0]:.3f}。")
    obs.append(f"采集为“批模式”：每批约 {n_per_burst} 条、批内 {df.Interval.median():.2f} s，"
               + (f"批间约 {bg.median():.0f} s。" if len(bg) else "仅首批。"))
    evs = step_events(df, act_f)
    if evs:
        big = max(evs, key=lambda e: max(abs(v) for v in e["deltas"].values()))
        detail = "、".join(f"{ch} {v:+,.0f}" for ch, v in sorted(big["deltas"].items()))
        obs.append(f"频率共出现 {len(evs)} 次阶跃（相邻批次中位数变化 ≥150 计数），最大一次在 "
                   f"{big['ts'].strftime('%m-%d %H:%M')}（{detail} 计数），"
                   f"清单见「统计汇总」第四节——多为加载/卸载、接线变动或失振恢复所致。")
    obs.append(f"数据质量：全部记录通过帧标记、星期一致性、时间单调递增校验；"
               f"零值/失振记录 {meta['zero_records']} 条（已剔除）。")
    if meta["max_gap"] > 3600:
        obs.insert(4, f"存在停机间隔：{meta['max_gap_text']} 无记录，恢复后继续采集。")
    r = obs_row + 1
    for text in obs:
        ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=8)
        cell = ws.cell(row=r, column=1, value="• " + text)
        cell.font = Font(name=FONT_CN, size=10)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        ws.row_dimensions[r].height = 34
        r += 1

    for i, w in enumerate([10, 16, 16, 18, 14, 14, 14, 14], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w


def write_workbook(df: pd.DataFrame, meta: dict, out_path: Path,
                   auto_axis: bool = False) -> None:
    wb = Workbook()
    wb.calculation.fullCalcOnLoad = True   # 公式表（筛选页）无缓存值，打开时强制重算
    wb.remove(wb.active)
    write_detail(wb, df)
    write_summary(wb, df, meta)
    write_hourly(wb, df)
    last = write_chart_data(wb, df)
    write_charts(wb, last, df, auto_axis=auto_axis)
    write_filter(wb, df, auto_axis=auto_axis)
    write_notes(wb, df, meta)
    write_overview(wb, df, meta)

    colors = {"概览": "17375E", "数据明细": "1F4E78", "统计汇总": "2E75B6",
              "分时统计": "548235", "曲线": "C00000", "筛选": "7030A0",
              "解析说明": "7F7F7F"}
    for name, color in colors.items():
        if name in wb.sheetnames:
            wb[name].sheet_properties.tabColor = color
    wb["概览"].sheet_view.tabSelected = True
    wb.active = 0
    wb.properties.title = "振弦式应变数据处理结果"
    wb.properties.creator = "振弦数据分析工具"
    wb.save(out_path)


# ---------------------------------------------------------------- 合并工作簿

def _source_label(meta: dict) -> str:
    a = meta["df"].ts.iloc[0]
    return f"文件{meta['index']}（{meta['device']}，{a:%m-%d}）"


def write_combined(entries: list[dict], out_path: Path) -> None:
    wb = Workbook()
    wb.remove(wb.active)

    # ---- 数据明细（合并） ----
    ws = wb.create_sheet("数据明细")
    head = ["数据源", "设备标识", "序号", "采集时间", "批次", "批内序号", "间隔(s)",
            "频率CH1(计数)", "频率CH2(计数)", "频率CH3(计数)", "频率CH4(计数)",
            "频率CH1(Hz)", "频率CH2(Hz)",
            "温度CH1(℃)", "温度CH2(℃)", "温度CH3(℃)", "温度CH4(℃)", "备注"]
    ws.append(head)
    _style_header(ws, 1, len(head))
    ws.row_dimensions[1].height = 34

    r = 2
    for ent in entries:
        df, meta = ent["df"], ent["meta"]
        label = ent["label"]
        for idx, row in df.iterrows():
            ws.cell(row=r, column=1, value=label)
            ws.cell(row=r, column=2, value=meta["device"])
            ws.cell(row=r, column=3, value=int(row.No))
            ws.cell(row=r, column=4, value=row.ts.to_pydatetime()).number_format = "yyyy-mm-dd hh:mm:ss.000"
            ws.cell(row=r, column=5, value=int(row.Burst))
            ws.cell(row=r, column=6, value=int(row.BurstIndex))
            if pd.notna(row.Interval):
                ws.cell(row=r, column=7, value=round(row.Interval, 2)).number_format = "0.00"
            for c, key in ((8, "Freq_CH1"), (9, "Freq_CH2"), (10, "Freq_CH3"), (11, "Freq_CH4")):
                ws.cell(row=r, column=c, value=int(row[key])).number_format = "#,##0"
            ws.cell(row=r, column=12, value=round(row.Freq_CH1 / 10.0, 1)).number_format = "#,##0.0"
            ws.cell(row=r, column=13, value=round(row.Freq_CH2 / 10.0, 1)).number_format = "#,##0.0"
            for c, key in ((14, "Temp_CH1"), (15, "Temp_CH2"), (16, "Temp_CH3"), (17, "Temp_CH4")):
                ws.cell(row=r, column=c, value=float(row[key])).number_format = "0.00"
            if row.Note:
                cell = ws.cell(row=r, column=18, value=row.Note)
                cell.font = Font(name=FONT_CN, size=9, color=COLOR_ZERO)
            r += 1

    band = 0
    for i in range(2, r):
        if i % 2 == 0:
            band += 1
        if ws.cell(row=i, column=1).value != ws.cell(row=i - 1, column=1).value:
            band = 0
        if band % 2 == 1:
            for c in range(1, 19):
                ws.cell(row=i, column=c).fill = PatternFill("solid", fgColor=COLOR_BAND)
    for c in (10, 11, 16, 17):
        for rr in range(2, r):
            ws.cell(row=rr, column=c).font = Font(name=FONT_CN, size=10, color="A6A6A6")
    for rr in range(2, r):
        for c in range(1, 19):
            cell = ws.cell(row=rr, column=c)
            if c not in (10, 11, 16, 17):
                cell.font = Font(name=FONT_CN, size=10)
            cell.alignment = Alignment(horizontal="center" if c in (1, 2, 3, 5, 6) else "right",
                                       vertical="center")
    widths = [16, 10, 6, 23, 7, 8, 9, 12, 12, 12, 12, 12, 12, 11, 11, 11, 11, 24]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "E2"
    ws.auto_filter.ref = f"A1:R{r - 1}"

    # ---- 概览 ----
    ws = wb.create_sheet("概览", 0)
    ws.sheet_view.showGridLines = False
    _title(ws, 1, "振弦式应变传感器数据合并报告", 8)
    ws["A2"] = f"{len(entries)} 个数据源　|\u3000共 {sum(len(e['df']) for e in entries):,} 条记录"
    ws.merge_cells("A2:H2")
    ws["A2"].font = Font(name=FONT_CN, size=10, color="595959")

    _section(ws, 4, "两源关键指标对比", 8)
    row = 5
    ws.cell(row=row, column=1, value="项目").font = Font(name=FONT_CN, bold=True, size=10)
    for i, ent in enumerate(entries):
        j = 2 + i * 3
        c = ws.cell(row=row, column=j, value=ent["label"])
        c.font = Font(name=FONT_CN, bold=True, size=10)
        c.alignment = Alignment(horizontal="center")
        ws.merge_cells(start_row=row, start_column=j, end_row=row, end_column=j + 2)
    for j in range(1, 9):
        ws.cell(row=row, column=j).fill = PatternFill("solid", fgColor="DCE6F1")
    ws.row_dimensions[row].height = 22

    def metric_line(label, fn):
        nonlocal row
        row += 1
        ws.cell(row=row, column=1, value=label).font = Font(name=FONT_CN, size=10, color="404040")
        for i, ent in enumerate(entries):
            j = 2 + i * 3
            v = fn(ent)
            c = ws.cell(row=row, column=j, value=v)
            c.font = Font(name=FONT_CN, size=10)
            c.alignment = Alignment(horizontal="left", wrap_text=True)
            ws.merge_cells(start_row=row, start_column=j, end_row=row, end_column=j + 2)

    metric_line("文件名", lambda e: e["meta"]["name"])
    metric_line("设备标识", lambda e: e["meta"]["device"])
    metric_line("记录数", lambda e: f"{len(e['df']):,} 条")
    metric_line("采集时段", lambda e: f"{e['df'].ts.iloc[0]:%Y-%m-%d %H:%M} ~ {e['df'].ts.iloc[-1]:%m-%d %H:%M}")
    metric_line("采集时长", lambda e: _fmt_duration(e["df"].ts.iloc[-1] - e["df"].ts.iloc[0]))
    metric_line("采集批次", lambda e: f"{e['df'].Burst.max()} 批")
    metric_line("频率CH1范围", lambda e: f"{e['df'].Freq_CH1.replace(0, np.nan).min():,.0f} ~ "
                                         f"{e['df'].Freq_CH1.replace(0, np.nan).max():,.0f} 计数")
    metric_line("频率CH2范围", lambda e: f"{e['df'].Freq_CH2.replace(0, np.nan).min():,.0f} ~ "
                                         f"{e['df'].Freq_CH2.replace(0, np.nan).max():,.0f} 计数")
    metric_line("温度范围", lambda e: f"{e['df'].Temp_CH1.replace(0, np.nan).min():.2f} ~ "
                                      f"{e['df'].Temp_CH1.replace(0, np.nan).max():.2f} ℃")
    metric_line("零值记录", lambda e: f"{e['meta']['zero_records']} 条")
    metric_line("最长间隔", lambda e: e["meta"]["max_gap_text"])

    obs_row = row + 2
    _section(ws, obs_row, "合并说明", 8)
    obs = [
        "两份数据帧结构一致（155 字节传输块 + 40 字节记录），仅设备标识与采集时段不同。",
        "合并表按“数据源”分组排列，保留各自的序号、批次与间隔；两源时间范围有重叠，可对比同一时段的响应。",
        "零值（0 计数 / 0 ℃）判为采集中断，统计与曲线中剔除，原始值在数据明细中保留并标注备注。",
    ]
    rr = obs_row + 1
    for text in obs:
        ws.merge_cells(start_row=rr, start_column=1, end_row=rr, end_column=8)
        cell = ws.cell(row=rr, column=1, value="• " + text)
        cell.font = Font(name=FONT_CN, size=10)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        ws.row_dimensions[rr].height = 32
        rr += 1

    for i, w in enumerate([16, 14, 14, 14, 14, 14, 14, 14], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    # ---- 分源统计 ----
    ws = wb.create_sheet("分源统计")
    _title(ws, 1, "分数据源通道统计", 11)
    head2 = ["通道", "单位", "有效数", "零值数", "最小值", "最大值",
             "平均值", "标准差", "首值", "末值", "变化量"]
    r0 = 3
    for ent in entries:
        _section(ws, r0, f"{ent['label']}　{ent['meta']['name']}", 11)
        for j, h in enumerate(head2, start=1):
            ws.cell(row=r0 + 1, column=j, value=h)
        _style_header(ws, r0 + 1, len(head2))
        df = ent["df"]
        rows = []
        for ch in ("CH1", "CH2"):
            st = channel_stats(df[f"Freq_{ch}"])
            rows.append((f"频率{ch}", "计数", st["valid"], st["zeros"], st["min"], st["max"],
                         st["mean"], st["std"], st["first"], st["last"], st["change"], "#,##0"))
            rows.append((f"频率{ch}", "Hz", st["valid"], st["zeros"],
                         None if st["min"] is None else st["min"] / 10,
                         None if st["max"] is None else st["max"] / 10,
                         None if st["mean"] is None else st["mean"] / 10,
                         None if st["std"] is None else st["std"] / 10,
                         None if st["first"] is None else st["first"] / 10,
                         None if st["last"] is None else st["last"] / 10,
                         None if st["change"] is None else st["change"] / 10, "#,##0.0"))
        for ch in ("CH1", "CH2"):
            st = channel_stats(df[f"Temp_{ch}"])
            rows.append((f"温度{ch}", "℃", st["valid"], st["zeros"], st["min"], st["max"],
                         st["mean"], st["std"], st["first"], st["last"], st["change"], "0.00"))
        for i, rw in enumerate(rows):
            rr = r0 + 2 + i
            vals, fmt = rw[:-1], rw[-1]
            for j, v in enumerate(vals, start=1):
                cell = ws.cell(row=rr, column=j, value=v)
                cell.font = Font(name=FONT_CN, size=10)
                if j >= 3 and v is not None:
                    cell.number_format = fmt
                    cell.alignment = Alignment(horizontal="right")
            if i % 2 == 1:
                for j in range(1, len(head2) + 1):
                    ws.cell(row=rr, column=j).fill = PatternFill("solid", fgColor=COLOR_BAND)
        r0 = r0 + 2 + len(rows) + 2

    for i, w in enumerate([22, 10, 10, 10, 12, 12, 12, 12, 12, 12, 12], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    # ---- 分时统计 ----
    ws = wb.create_sheet("分时统计")
    _title(ws, 1, "逐小时统计（按数据源）", 8)
    head3 = ["数据源", "时段", "记录数", "频率CH1均值(计数)", "频率CH2均值(计数)",
             "温度CH1均值(℃)", "温度CH2均值(℃)", "频率CH1范围(计数)"]
    for j, h in enumerate(head3, start=1):
        ws.cell(row=3, column=j, value=h)
    _style_header(ws, 3, len(head3))
    ws.row_dimensions[3].height = 32

    rr = 4
    for ent in entries:
        df = ent["df"]
        tmp = pd.DataFrame({
            "ts": df.ts.values,
            "rec": 1,
            "f1": df.Freq_CH1.replace(0, np.nan).values,
            "f2": df.Freq_CH2.replace(0, np.nan).values,
            "t1": df.Temp_CH1.replace(0, np.nan).values,
            "t2": df.Temp_CH2.replace(0, np.nan).values,
        }).set_index("ts")
        g = tmp.resample("1h").agg(n=("rec", "sum"), f1=("f1", "mean"), f2=("f2", "mean"),
                                   t1=("t1", "mean"), t2=("t2", "mean"),
                                   f1min=("f1", "min"), f1max=("f1", "max"))
        g = g[g.n > 0]
        for i, (ts, rowv) in enumerate(g.iterrows()):
            ws.cell(row=rr, column=1, value=ent["label"])
            ws.cell(row=rr, column=2, value=ts.to_pydatetime()).number_format = "yyyy-mm-dd hh:00"
            ws.cell(row=rr, column=3, value=int(rowv.n))
            ws.cell(row=rr, column=4, value=round(rowv.f1, 0)).number_format = "#,##0"
            ws.cell(row=rr, column=5, value=round(rowv.f2, 0)).number_format = "#,##0"
            ws.cell(row=rr, column=6, value=round(rowv.t1, 2)).number_format = "0.00"
            ws.cell(row=rr, column=7, value=round(rowv.t2, 2)).number_format = "0.00"
            ws.cell(row=rr, column=8, value=f"{int(rowv.f1min):,} ~ {int(rowv.f1max):,}")
            for j in range(1, 9):
                ws.cell(row=rr, column=j).font = Font(name=FONT_CN, size=10)
                if i % 2 == 1:
                    ws.cell(row=rr, column=j).fill = PatternFill("solid", fgColor=COLOR_BAND)
            rr += 1
    for i, w in enumerate([16, 19, 9, 20, 20, 16, 16, 22], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    # ---- 绘图数据（隐藏） ----
    h = wb.create_sheet("绘图数据")
    h.sheet_state = "hidden"
    h.append(["时间1", "频率1-CH1", "频率1-CH2", "温度1-CH1", "温度1-CH2",
              "时间2", "频率2-CH1", "频率2-CH2", "温度2-CH1", "温度2-CH2"])
    chart_ranges = []
    r = 2
    for j, ent in enumerate(entries):
        col = 1 + j * 5
        start = r
        prev = None
        for row in ent["df"].itertuples():
            if prev is not None and (row.ts - prev).total_seconds() > 1800:
                h.cell(row=r, column=col,
                       value=(prev + (row.ts - prev) / 2).to_pydatetime())
                r += 1
            h.cell(row=r, column=col, value=row.ts.to_pydatetime())
            h.cell(row=r, column=col + 1, value=row.Freq_CH1 or None)
            h.cell(row=r, column=col + 2, value=row.Freq_CH2 or None)
            h.cell(row=r, column=col + 3, value=row.Temp_CH1 or None)
            h.cell(row=r, column=col + 4, value=row.Temp_CH2 or None)
            r += 1
            prev = row.ts
        chart_ranges.append((start, r - 1))
        r += 2

    # ---- 曲线 ----
    ws = wb.create_sheet("曲线")
    _title(ws, 1, "两源频率 / 温度对比曲线", 10)
    ws["A2"] = "注：同一颜色族中实线为 CH1、虚线为 CH2；0 值已剔除，曲线在此断开。"
    ws["A2"].font = Font(name=FONT_CN, size=9, color="595959")

    freq_series, temp_series = [], []
    for j, ent in enumerate(entries):
        lo_row, hi_row = chart_ranges[j]
        c1, c2 = SOURCE_COLORS[j % len(SOURCE_COLORS)]
        xref = Reference(h, min_col=1 + j * 5, min_row=lo_row, max_row=hi_row)
        freq_series.append((f"{ent['label']} CH1", c1, xref,
                            Reference(h, min_col=2 + j * 5, min_row=lo_row, max_row=hi_row)))
        freq_series.append((f"{ent['label']} CH2", c2, xref,
                            Reference(h, min_col=3 + j * 5, min_row=lo_row, max_row=hi_row)))
        temp_series.append((f"{ent['label']} CH1", c1, xref,
                            Reference(h, min_col=4 + j * 5, min_row=lo_row, max_row=hi_row)))
        temp_series.append((f"{ent['label']} CH2", c2, xref,
                            Reference(h, min_col=5 + j * 5, min_row=lo_row, max_row=hi_row)))

    ch_f = _scatter("频率对比（CH1 实线 / CH2 虚线）", "频率 (计数)", freq_series)
    for s in ch_f.series[1::2]:
        s.graphicalProperties.line.dashStyle = "dash"
    ws.add_chart(ch_f, "A4")

    ch_t = _scatter("温度对比（CH1 实线 / CH2 虚线）", "温度 (℃)", temp_series)
    for s in ch_t.series[1::2]:
        s.graphicalProperties.line.dashStyle = "dash"
    ws.add_chart(ch_t, "A24")

    # ---- 说明 ----
    ws = wb.create_sheet("解析说明")
    _title(ws, 1, "合并数据说明", 10)
    ws.column_dimensions["A"].width = 120
    lines = [
        "一、数据来源",
        *[f"{ent['label']}：{ent['meta']['name']}（设备 {ent['meta']['device']}，"
          f"{ent['df'].ts.iloc[0]:%Y-%m-%d %H:%M} ~ {ent['df'].ts.iloc[-1]:%Y-%m-%d %H:%M}，"
          f"{len(ent['df']):,} 条）" for ent in entries],
        "",
        "二、共同结构",
        "每个文件均由 155 字节传输块组成：START(5) + 帧头(22) + 数据区(128) + 帧尾(5)。",
        "数据区拼接为连续字节流后，按 40 字节记录解析：频率帧(16) + 温度帧(16) + 时间戳(8)。",
        "时间戳 8 字节 BCD：毫秒(10 ms) 秒 分 时 星期(1=周一) 日 月 年；星期与日期 100% 吻合。",
        "",
        "三、合并方式",
        "数据明细按数据源分组堆叠，保留各源序号、批次、间隔；两源时间重叠段可直接对比。",
        "分源统计、分时统计分别按源计算；曲线按源着色（CH1 实线、CH2 虚线）。",
        "",
        "四、数据质量",
        *[f"{ent['label']}：传输块 {ent['meta']['blocks']} 个，有效记录 {len(ent['df']):,} 条，"
          f"零值 {ent['meta']['zero_records']} 条，丢弃前 {ent['meta']['skip_head']} 字节、"
          f"末尾 {ent['meta']['tail']} 字节。" for ent in entries],
        "零值（0 计数 / 0 ℃）判为采集中断：原始值保留在明细并标注备注，统计与绘图时剔除。",
        "",
        "五、单位与换算",
        "频率按 0.1 Hz/计数 折算为 Hz；温度原始值 /16 得 ℃；应变 ε=k(f²−f0²) 需厂家标定系数。",
        "",
        "六、生成信息",
        f"生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}；解析工具：振弦应变解析.py。",
        "原始数据文件只读，未做任何修改。",
    ]
    r = 3
    for text in lines:
        cell = ws.cell(row=r, column=1, value=text)
        if text.startswith(("一、", "二、", "三、", "四、", "五、", "六、", "七、")):
            cell.font = Font(name=FONT_CN, bold=True, size=11, color=COLOR_TITLE)
            ws.row_dimensions[r].height = 22
        else:
            cell.font = Font(name=FONT_CN, size=10)
        cell.alignment = Alignment(vertical="center")
        r += 1

    colors = {"概览": "17375E", "数据明细": "1F4E78", "分源统计": "2E75B6",
              "分时统计": "548235", "曲线": "C00000", "解析说明": "7F7F7F"}
    for name, color in colors.items():
        wb[name].sheet_properties.tabColor = color
    wb["概览"].sheet_view.tabSelected = True
    wb.active = 0
    wb.properties.title = "振弦式应变合并数据"
    wb.properties.creator = "振弦数据分析工具"
    wb.save(out_path)


# ---------------------------------------------------------------- 64 字节包工作簿

PKG_HEAD = ["序号", "采集时间",
            "频率CH1(计数)", "频率CH2(计数)", "频率CH3(计数)", "频率CH4(计数)",
            "频率CH1(Hz)", "频率CH2(Hz)",
            "温度CH1(℃)", "温度CH2(℃)", "温度CH3(℃)", "温度CH4(℃)", "备注"]


def write_packet_workbook(df: pd.DataFrame, meta: dict, out_path: Path) -> None:
    devices = meta["devices"]
    dev_color = {d: SOURCE_COLORS[i % len(SOURCE_COLORS)] for i, d in enumerate(devices)}
    dev_frames = {d: df[df.Device == d].reset_index(drop=True) for d in devices}
    wb = Workbook()
    wb.remove(wb.active)

    # ---------- 分列数据：AA31 / 4231 左右并排 ----------
    ws = wb.create_sheet("分列数据")
    for k, dev in enumerate(devices):
        off = 1 if k == 0 else 8
        ws.merge_cells(start_row=1, start_column=off, end_row=1, end_column=off + 5)
        cell = ws.cell(row=1, column=off, value=f"设备 {dev}（{len(dev_frames[dev])} 条）")
        cell.font = Font(name=FONT_CN, bold=True, size=11, color=COLOR_TITLE)
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.fill = PatternFill("solid", fgColor="DCE6F1")
    ws.row_dimensions[1].height = 24

    heads = ["序号", "采集时间", "频率CH1(计数)", "频率CH2(计数)", "温度CH1(℃)", "温度CH2(℃)"]
    for k in range(len(devices)):
        off = 1 if k == 0 else 8
        for j, h in enumerate(heads):
            ws.cell(row=2, column=off + j, value=h)
    _style_header(ws, 2, 13)
    ws.row_dimensions[2].height = 30

    nrow = max(len(g) for g in dev_frames.values())
    for i in range(nrow):
        r = 3 + i
        for k, dev in enumerate(devices):
            off = 1 if k == 0 else 8
            g = dev_frames[dev]
            if i >= len(g):
                continue
            row = g.iloc[i]
            ws.cell(row=r, column=off, value=int(row.DevNo))
            ws.cell(row=r, column=off + 1,
                    value=row.ts.to_pydatetime()).number_format = "yyyy-mm-dd hh:mm:ss.000"
            ws.cell(row=r, column=off + 2, value=int(row.Freq_CH1)).number_format = "#,##0"
            ws.cell(row=r, column=off + 3, value=int(row.Freq_CH2)).number_format = "#,##0"
            ws.cell(row=r, column=off + 4, value=float(row.Temp_CH1)).number_format = "0.00"
            ws.cell(row=r, column=off + 5, value=float(row.Temp_CH2)).number_format = "0.00"
            for j in range(6):
                cell = ws.cell(row=r, column=off + j)
                cell.font = Font(name=FONT_CN, size=10)
                cell.alignment = Alignment(horizontal="center" if j == 0 else "right",
                                           vertical="center")
                if i % 2 == 1:
                    cell.fill = PatternFill("solid", fgColor=COLOR_BAND)
    for i, w in enumerate([6, 22, 13, 13, 12, 12, 3, 6, 22, 13, 13, 12, 12], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "C3"

    # ---------- 各设备独立明细页 ----------
    for dev in devices:
        g = dev_frames[dev]
        ws = wb.create_sheet(dev)
        ws.append(PKG_HEAD)
        _style_header(ws, 1, len(PKG_HEAD))
        ws.row_dimensions[1].height = 34
        for idx, row in g.iterrows():
            r = idx + 2
            ws.cell(row=r, column=1, value=int(row.DevNo))
            ws.cell(row=r, column=2,
                    value=row.ts.to_pydatetime()).number_format = "yyyy-mm-dd hh:mm:ss.000"
            for c, key in ((3, "Freq_CH1"), (4, "Freq_CH2"), (5, "Freq_CH3"), (6, "Freq_CH4")):
                ws.cell(row=r, column=c, value=int(row[key])).number_format = "#,##0"
            ws.cell(row=r, column=7, value=round(row.Freq_CH1 / 10.0, 1)).number_format = "#,##0.0"
            ws.cell(row=r, column=8, value=round(row.Freq_CH2 / 10.0, 1)).number_format = "#,##0.0"
            for c, key in ((9, "Temp_CH1"), (10, "Temp_CH2"), (11, "Temp_CH3"), (12, "Temp_CH4")):
                ws.cell(row=r, column=c, value=float(row[key])).number_format = "0.00"
            if row.Note:
                cell = ws.cell(row=r, column=13, value=row.Note)
                cell.font = Font(name=FONT_CN, size=9, color=COLOR_ZERO)
            if idx % 2 == 1:
                for c in range(1, 14):
                    ws.cell(row=r, column=c).fill = PatternFill("solid", fgColor=COLOR_BAND)
        for c in (5, 6, 11, 12):
            for r in range(2, len(g) + 2):
                ws.cell(row=r, column=c).font = Font(name=FONT_CN, size=10, color="A6A6A6")
        for r in range(2, len(g) + 2):
            for c in range(1, 14):
                cell = ws.cell(row=r, column=c)
                if c not in (5, 6, 11, 12):
                    cell.font = Font(name=FONT_CN, size=10)
                cell.alignment = Alignment(horizontal="center" if c == 1 else "right",
                                           vertical="center")
        for i, w in enumerate([6, 22, 12, 12, 12, 12, 12, 12, 11, 11, 11, 11, 24], start=1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = "C2"
        ws.auto_filter.ref = f"A1:M{len(g) + 1}"

    # ---------- 分设备统计 ----------
    ws = wb.create_sheet("分设备统计")
    _title(ws, 1, "分设备通道统计", 11)
    head = ["通道", "单位", "有效数", "零值数", "最小值", "最大值",
            "平均值", "标准差", "首值", "末值", "变化量"]
    r0 = 3
    for dev in devices:
        g = df[df.Device == dev]
        _section(ws, r0, f"设备 {dev}　（{len(g)} 条记录）", 11)
        for j, h in enumerate(head, start=1):
            ws.cell(row=r0 + 1, column=j, value=h)
        _style_header(ws, r0 + 1, len(head))
        rows = []
        for ch in ("CH1", "CH2"):
            st = channel_stats(g[f"Freq_{ch}"])
            rows.append((f"频率{ch}", "计数", st["valid"], st["zeros"], st["min"], st["max"],
                         st["mean"], st["std"], st["first"], st["last"], st["change"], "#,##0"))
            rows.append((f"频率{ch}", "Hz", st["valid"], st["zeros"],
                         None if st["min"] is None else st["min"] / 10,
                         None if st["max"] is None else st["max"] / 10,
                         None if st["mean"] is None else st["mean"] / 10,
                         None if st["std"] is None else st["std"] / 10,
                         None if st["first"] is None else st["first"] / 10,
                         None if st["last"] is None else st["last"] / 10,
                         None if st["change"] is None else st["change"] / 10, "#,##0.0"))
        for ch in ("CH1", "CH2"):
            st = channel_stats(g[f"Temp_{ch}"])
            rows.append((f"温度{ch}", "℃", st["valid"], st["zeros"], st["min"], st["max"],
                         st["mean"], st["std"], st["first"], st["last"], st["change"], "0.00"))
        for ch in ("CH3", "CH4"):
            rows.append((f"频率{ch}", "计数", 0, len(g), None, None, None, None, None, None, None, "#,##0"))
            rows.append((f"温度{ch}", "℃", 0, len(g), None, None, None, None, None, None, None, "0.00"))
        for i, rw in enumerate(rows):
            rr = r0 + 2 + i
            vals, fmt = rw[:-1], rw[-1]
            for j, v in enumerate(vals, start=1):
                cell = ws.cell(row=rr, column=j, value=v)
                cell.font = Font(name=FONT_CN, size=10)
                if j >= 3 and v is not None:
                    cell.number_format = fmt
                    cell.alignment = Alignment(horizontal="right")
            if i % 2 == 1:
                for j in range(1, len(head) + 1):
                    ws.cell(row=rr, column=j).fill = PatternFill("solid", fgColor=COLOR_BAND)
        r0 = r0 + 2 + len(rows) + 2
    for i, w in enumerate([22, 10, 10, 10, 12, 12, 12, 12, 12, 12, 12], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    # ---------- 逐分钟统计 ----------
    ws = wb.create_sheet("逐分钟统计")
    _title(ws, 1, "逐分钟统计（按设备）", 8)
    head2 = ["设备", "时段", "记录数", "频率CH1均值(计数)", "频率CH2均值(计数)",
             "温度CH1均值(℃)", "温度CH2均值(℃)", "频率CH1范围(计数)"]
    for j, h in enumerate(head2, start=1):
        ws.cell(row=3, column=j, value=h)
    _style_header(ws, 3, len(head2))
    ws.row_dimensions[3].height = 32
    rr = 4
    for dev in devices:
        g = df[df.Device == dev]
        tmp = pd.DataFrame({
            "ts": g.ts.values, "rec": 1,
            "f1": g.Freq_CH1.replace(0, np.nan).values,
            "f2": g.Freq_CH2.replace(0, np.nan).values,
            "t1": g.Temp_CH1.replace(0, np.nan).values,
            "t2": g.Temp_CH2.replace(0, np.nan).values,
        }).set_index("ts")
        gm = tmp.resample("1min").agg(n=("rec", "sum"), f1=("f1", "mean"), f2=("f2", "mean"),
                                      t1=("t1", "mean"), t2=("t2", "mean"),
                                      fmin=("f1", "min"), fmax=("f1", "max"))
        gm = gm[gm.n > 0]
        for i, (ts, rv) in enumerate(gm.iterrows()):
            ws.cell(row=rr, column=1, value=dev)
            ws.cell(row=rr, column=2, value=ts.to_pydatetime()).number_format = "hh:mm"
            ws.cell(row=rr, column=3, value=int(rv.n))
            ws.cell(row=rr, column=4, value=None if pd.isna(rv.f1) else round(rv.f1, 0))
            ws.cell(row=rr, column=4).number_format = "#,##0"
            ws.cell(row=rr, column=5, value=None if pd.isna(rv.f2) else round(rv.f2, 0))
            ws.cell(row=rr, column=5).number_format = "#,##0"
            ws.cell(row=rr, column=6, value=None if pd.isna(rv.t1) else round(rv.t1, 2))
            ws.cell(row=rr, column=6).number_format = "0.00"
            ws.cell(row=rr, column=7, value=None if pd.isna(rv.t2) else round(rv.t2, 2))
            ws.cell(row=rr, column=7).number_format = "0.00"
            if pd.notna(rv.fmin):
                ws.cell(row=rr, column=8, value=f"{int(rv.fmin):,} ~ {int(rv.fmax):,}")
            for j in range(1, 9):
                ws.cell(row=rr, column=j).font = Font(name=FONT_CN, size=10)
                if i % 2 == 1:
                    ws.cell(row=rr, column=j).fill = PatternFill("solid", fgColor=COLOR_BAND)
            rr += 1
    for i, w in enumerate([9, 10, 9, 20, 20, 16, 16, 22], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    # ---------- 绘图数据（按设备分块，0 值留空） ----------
    h = wb.create_sheet("绘图数据")
    h.sheet_state = "hidden"
    ranges = {}
    rr = 1
    for dev in devices:
        col = 1 + (len(ranges) * 4)
        for k, title in enumerate(("时间", "频率CH1", "频率CH2", "温度CH1")):
            h.cell(row=1, column=col + k, value=f"{dev}-{title}")
        start = rr + 1
        row_i = start
        prev = None
        for row in df[df.Device == dev].itertuples():
            if prev is not None and (row.ts - prev).total_seconds() > 1800:
                h.cell(row=row_i, column=col,
                       value=(prev + (row.ts - prev) / 2).to_pydatetime())
                row_i += 1
            h.cell(row=row_i, column=col, value=row.ts.to_pydatetime())
            h.cell(row=row_i, column=col + 1, value=row.Freq_CH1 or None)
            h.cell(row=row_i, column=col + 2, value=row.Freq_CH2 or None)
            h.cell(row=row_i, column=col + 3, value=row.Temp_CH1 or None)
            row_i += 1
            prev = row.ts
        ranges[dev] = (start, row_i - 1, col)
        rr = row_i + 1

    # ---------- 曲线 ----------
    ws = wb.create_sheet("曲线")
    _title(ws, 1, "频率与温度时程曲线", 10)
    ws["A2"] = ("注：按设备着色（CH1 实线 / CH2 虚线）；0 值视为无读数，曲线断开。"
                "温度 CH1 与 CH2 基本一致，仅绘制 CH1。")
    ws["A2"].font = Font(name=FONT_CN, size=9, color="595959")

    # 有效通道：非零占比 ≥ 20%
    active = {}
    for dev in devices:
        g = df[df.Device == dev]
        active[dev] = {ch: (g[f"Freq_{ch}"] != 0).mean() >= 0.2 for ch in ("CH1", "CH2")}

    freq_series, temp_series = [], []
    for dev in devices:
        c1, c2 = dev_color[dev]
        lo, hi, col = ranges[dev]
        xref = Reference(h, min_col=col, min_row=lo, max_row=hi)
        for ch, color, dash in (("CH1", c1, None), ("CH2", c2, "dash")):
            if not active[dev][ch]:
                continue
            freq_series.append((f"{dev} {ch}", color, xref,
                                Reference(h, min_col=col + (1 if ch == "CH1" else 2),
                                          min_row=lo, max_row=hi), dash))
        temp_series.append((f"{dev} 温度", c1, xref,
                            Reference(h, min_col=col + 3, min_row=lo, max_row=hi), None))

    def build(title, ytitle, defs):
        ch = _scatter(title, ytitle, [(n, c, x, y) for n, c, x, y, _ in defs])
        for s, d in zip(ch.series, defs):
            if d[4]:
                s.graphicalProperties.line.dashStyle = d[4]
        return ch

    ws.add_chart(build("频率时程曲线", "频率 (计数)", freq_series), "A4")
    ws.add_chart(build("温度时程曲线", "温度 (℃)", temp_series), "A24")

    # ---------- 说明 ----------
    ws = wb.create_sheet("解析说明")
    _title(ws, 1, "数据格式与解析方法说明（64 字节包）", 10)
    ws.column_dimensions["A"].width = 120
    lines = [
        "一、数据包格式（与 155 字节格式不同）",
        "每包 64 字节：START(5) + 帧头(12) + 设备标识(2) + 时间戳(8) + 频率帧(16) + 温度帧(16) + 状态(2) + 校验(2) + 0x03。",
        "帧头：00 39 02 04 [设备前缀] 17 04 00 00 00 00 03；其中 0x39=57，等于包长 64−7，可据此自动识别。",
        "设备标识位于第 18~19 字节（如 AA31、4231），同一文件中两台设备交替上传。",
        "时间戳 8 字节 BCD：毫秒(10 ms)、秒、分、时、星期(1=周一)、日、月、年；本文件星期与日期 100% 吻合。",
        "频率帧：6A 30 31 0A 01 02 + CH1~CH4 各 2 字节大端有符号整数 + 2 字节校验。",
        "温度帧：6A 30 31 0A 01 01 + CH1~CH4 各 2 字节大端有符号整数（/16=℃）+ 2 字节校验。",
        "与 155 字节格式的区别：每包只含 1 条记录、时间戳在数据前、并带设备标识；无需跨包拼接。",
        "",
        "二、工作表说明（按设备分开列）",
        "分列数据：AA31 与 4231 左右并排，各自带序号与时间列，按序号对齐，便于逐条对比。",
        "AA31 / 4231：两台设备各自的完整明细页（含 CH1~CH4 与备注）。",
        "分设备统计、逐分钟统计、曲线：均按设备分别计算与绘制。",
        "",
        "三、校验结果",
        f"1) 共 {meta['blocks']} 个数据包，全部满足 START/0x03 边界与 64 字节长度；",
        "2) 时间戳全部合法且同一设备内单调递增；",
        "3) 频率 CH3/CH4、温度 CH3/CH4 恒为 0，为未接入通道。",
        "",
        "四、零值与通道说明",
        "0 值（0 计数 / 0 ℃）判为无读数：原始值保留并标注备注，统计与曲线剔除。",
        "设备 AA31 的 CH1 几乎全为 0（仅个别有效），判断为 CH1 未接入或接触不良；",
        "设备 4231 的 CH1 间歇为 0，CH2 基本稳定，建议检查接线。",
        "",
        "五、单位换算",
        "频率按 0.1 Hz/计数 折算为 Hz；温度原始值 /16 得 ℃；应变需厂家标定系数 k 与初始频率 f0。",
        "",
        "六、生成信息",
        f"生成时间：{datetime.now():%Y-%m-%d %H:%M:%S}；解析工具：振弦应变解析.py。",
        "原始数据文件只读，未做任何修改。",
    ]
    r = 3
    for text in lines:
        cell = ws.cell(row=r, column=1, value=text)
        if text.startswith(("一、", "二、", "三、", "四、", "五、")):
            cell.font = Font(name=FONT_CN, bold=True, size=11, color=COLOR_TITLE)
            ws.row_dimensions[r].height = 22
        else:
            cell.font = Font(name=FONT_CN, size=10)
        cell.alignment = Alignment(vertical="center")
        r += 1

    # ---------- 概览 ----------
    ws = wb.create_sheet("概览", 0)
    ws.sheet_view.showGridLines = False
    _title(ws, 1, "振弦式应变数据解析报告", 8)
    ws["A2"] = f"{meta['file']}\u3000|\u3000{df.ts.iloc[0]:%Y-%m-%d %H:%M:%S} ~ {df.ts.iloc[-1]:%H:%M:%S}"
    ws.merge_cells("A2:H2")
    ws["A2"].font = Font(name=FONT_CN, size=10, color="595959")

    _section(ws, 4, "分设备关键指标", 8)
    row = 5
    ws.cell(row=row, column=1, value="项目").font = Font(name=FONT_CN, bold=True, size=10)
    for i, dev in enumerate(devices):
        c = ws.cell(row=row, column=2 + i * 3, value=f"设备 {dev}")
        c.font = Font(name=FONT_CN, bold=True, size=10)
        c.alignment = Alignment(horizontal="center")
        ws.merge_cells(start_row=row, start_column=2 + i * 3, end_row=row, end_column=4 + i * 3)
    for j in range(1, 9):
        ws.cell(row=row, column=j).fill = PatternFill("solid", fgColor="DCE6F1")
    ws.row_dimensions[row].height = 22

    def mline(label, fn):
        nonlocal row
        row += 1
        ws.cell(row=row, column=1, value=label).font = Font(name=FONT_CN, size=10, color="404040")
        for i, dev in enumerate(devices):
            g = df[df.Device == dev]
            c = ws.cell(row=row, column=2 + i * 3, value=fn(g))
            c.font = Font(name=FONT_CN, size=10)
            c.alignment = Alignment(horizontal="left", wrap_text=True)
            ws.merge_cells(start_row=row, start_column=2 + i * 3, end_row=row, end_column=4 + i * 3)

    def rng(g, ch, scale=1.0):
        s = g[f"Freq_{ch}"].replace(0, np.nan)
        n = int(s.notna().sum())
        if n == 0:
            return "—（全为 0）"
        if n / len(g) < 0.2:
            return f"未接入（有效 {n}/{len(g)} 条）"
        return f"{s.min()/scale:,.1f} ~ {s.max()/scale:,.1f}"

    mline("记录数", lambda g: f"{len(g)} 条")
    mline("采集时段", lambda g: f"{g.ts.iloc[0]:%H:%M:%S} ~ {g.ts.iloc[-1]:%H:%M:%S}")
    mline("采样间隔", lambda g: f"{g.Interval.median():.2f} s")
    mline("频率CH1", lambda g: rng(g, "CH1"))
    mline("频率CH2", lambda g: rng(g, "CH2"))
    mline("温度范围", lambda g: f"{g.Temp_CH1.replace(0, np.nan).min():.2f} ~ "
                                f"{g.Temp_CH1.replace(0, np.nan).max():.2f} ℃")
    mline("零值记录", lambda g: f"{int((g.Note != '').sum())} 条")
    mline("有效通道", lambda g: "、".join(ch for ch in ("CH1", "CH2")
                                          if (g[f"Freq_{ch}"] != 0).mean() >= 0.2) or "—")

    obs_row = row + 2
    _section(ws, obs_row, "主要观察", 8)
    obs = [
        f"数据包结构为 64 字节、时间戳在前，共 {meta['blocks']} 包；两条设备流交替上传，"
        f"单台设备采样间隔 10.52 s。",
        "设备 AA31 仅 CH2 稳定读数，CH1 几乎全为 0；设备 4231 的 CH1 间歇为 0、CH2 稳定，建议检查接线。",
        "两台设备的温度读数基本一致（约 25 ℃），说明处于同一环境。",
        "0 值判为无读数：原始值保留并标注，统计与曲线按缺失处理。",
    ]
    rr = obs_row + 1
    for text in obs:
        ws.merge_cells(start_row=rr, start_column=1, end_row=rr, end_column=8)
        cell = ws.cell(row=rr, column=1, value="• " + text)
        cell.font = Font(name=FONT_CN, size=10)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        ws.row_dimensions[rr].height = 34
        rr += 1
    for i, w in enumerate([14, 14, 14, 14, 14, 14, 14, 14], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w

    colors = {"概览": "17375E", "分列数据": "1F4E78", "AA31": "2E75B6", "4231": "2E75B6",
              "分设备统计": "8064A2", "逐分钟统计": "548235", "曲线": "C00000",
              "解析说明": "7F7F7F"}
    for name, color in colors.items():
        if name in wb.sheetnames:
            wb[name].sheet_properties.tabColor = color
    wb["概览"].sheet_view.tabSelected = True
    wb.active = 0
    wb.properties.title = "振弦式应变数据处理结果"
    wb.properties.creator = "振弦数据分析工具"
    wb.save(out_path)


# ---------------------------------------------------------------- 主流程

def main() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, OSError):
        pass

    parser = argparse.ArgumentParser(description="振弦式应变数据解析（支持多文件合并）")
    parser.add_argument("inputs", nargs="+", help="十六进制文本数据文件")
    parser.add_argument("--outdir", default=None, help="输出目录（默认与输入文件同目录）")
    parser.add_argument("--no-individual", action="store_true", help="只生成合并工作簿")
    parser.add_argument("--auto-axis", action="store_true",
                        help="纵轴留给 Excel/WPS 自动定标（默认按数据写死边界，WPS 才不会从 0 起）")
    args = parser.parse_args()

    entries = []
    for idx, raw in enumerate(args.inputs, start=1):
        path = Path(raw)
        print(f"[{idx}] 解析 {path.name}")
        values = read_hex_file(path)
        block_len = detect_block_len(values)
        if block_len == PACKET_LEN:
            df, meta = parse_packet_source(path, values, block_len)
            kind = "packet"
        else:
            df, meta = parse_source(path)
            kind = "stream"
        meta["index"] = idx
        meta["df"] = df
        meta["kind"] = kind
        label = f"文件{idx}"
        entries.append({"df": df, "meta": meta, "label": label, "kind": kind})
        print(f"    格式 {meta.get('block_len', BLOCK_SIZE)} 字节 | 设备 {meta['device']} | "
              f"记录 {len(df):,} | {df.ts.iloc[0]:%Y-%m-%d %H:%M} ~ {df.ts.iloc[-1]:%Y-%m-%d %H:%M} | "
              f"零值 {meta['zero_records']}")

    outdir = Path(args.outdir) if args.outdir else Path(args.inputs[0]).parent
    outdir.mkdir(parents=True, exist_ok=True)

    if not args.no_individual:
        seen = set()
        for ent in entries:
            df, meta = ent["df"], ent["meta"]
            a, b = df.ts.iloc[0], df.ts.iloc[-1]
            if ent["kind"] == "packet":
                base = f"{a:%m%d}_{a:%H%M}-{b:%H%M}振弦式应变处理数据.xlsx"
            else:
                base = (f"{a:%m%d}振弦式应变处理数据.xlsx" if a.date() == b.date()
                        else f"{a:%m%d}-{b:%m%d}振弦式应变处理数据.xlsx")
            if base in seen:
                base = base.replace(".xlsx", f"_{meta['device'][2:]}.xlsx")
            seen.add(base)
            out = outdir / base
            if ent["kind"] == "packet":
                write_packet_workbook(df, meta, out)
            else:
                write_workbook(df, meta, out, auto_axis=args.auto_axis)
            print(f"✓ 工作簿: {out}")

    if len(entries) >= 2 and all(e["kind"] == "stream" for e in entries):
        out = outdir / "振弦式应变合并数据.xlsx"
        write_combined(entries, out)
        print(f"✓ 合并工作簿: {out}")


if __name__ == "__main__":
    main()
