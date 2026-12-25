"""振弦式应变采集监控台：后台读串口存储，前台每 5 秒刷新图表。

    python 采集监控台.py                 # 连 COM4 实时采集
    python 采集监控台.py --port COM3     # 换端口
    python 采集监控台.py --demo 串口实时数据_1511.csv   # 回放已有数据（不用串口）

打包：
    python -m PyInstaller --noconsole --onefile --name 振弦采集监控台 采集监控台.py
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import math
import os
import queue
import statistics
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

START = b"START"
FREQ_MARKER = [0x6A, 0x30, 0x31, 0x0A, 0x01, 0x02]
TEMP_MARKER = [0x6A, 0x30, 0x31, 0x0A, 0x01, 0x01]
MIN_FREQ = 100            # 0.1 Hz/计数，低于此判为失振
GAP_S = 300               # 超过 5 分钟视为断线，不连线（批间静默约 3 分钟）

BG = "#F5F6F8"
CARD = "#FFFFFF"
INK = "#1F2937"
SUB = "#6B7280"
GRID = "#E5E7EB"
CH_COLORS = {"CH1": "#1F4E78", "CH2": "#C00000", "CH3": "#548235", "CH4": "#BF8F00"}
CH_TEMP = "#A9C6A2"

WINDOWS = [("5 分钟", 5), ("15 分钟", 15), ("30 分钟", 30), ("1 小时", 60), ("3 小时", 180), ("全部", 0)]


# ---------------------------------------------------------------- 数据层
def bcd(v: int) -> int:
    return (v >> 4) * 10 + (v & 0x0F)


def decode_ts(b: bytes) -> dt.datetime | None:
    try:
        ms, sec, minute, hour, _dow, day, month, year = (bcd(x) for x in b)
        return dt.datetime(2000 + year, month, day, hour, minute, sec, ms * 10_000)
    except Exception:
        return None


def s16(hi: int, lo: int) -> int:
    v = (hi << 8) | lo
    return v - 65536 if v > 32767 else v


def board_of(pkt: bytes) -> tuple[str, str, str]:
    """从 64/155 帧头取 (完整板号, 短号, 通讯模块)。

    帧头布局（两种帧一样）：8~10 通讯模块，11~17 主板号 7 字节，18 是结束码
    （不同文件/固件不一样，**不属于板号**）。
    短号 = 板号第 6、7 字节，例 04 00 00 00 00 03 AA → 03AA，… 00 01 → 0001。
    """
    module = pkt[8:11].hex().upper()
    full = pkt[11:18].hex().upper()
    short = f"{pkt[16]:02X}{pkt[17]:02X}"
    return full, short, module


def _decode_legacy_single(pkt: bytes, stats: dict | None = None,
                          recv_time: dt.datetime | None = None) -> list[dict]:
    """旧式单组采集帧（例如 64 字节、18 字节处为 0x31 的应变帧）。"""
    if len(pkt) < 27:
        return []
    import e22_proto as ep
    full, short, module = board_of(pkt)
    code = pkt[11] if len(pkt) >= 18 else ep.DEFAULT_TYPE
    name = ep.TYPE_NAMES.get(code, f"未知(0x{code:02X})")
    raw_ts = pkt[19:27]
    ts = decode_ts(raw_ts)
    warnings: list[str] = []
    if ts is None:
        ts = recv_time or dt.datetime.now()
        warnings.append(f"时间戳无效（原始 {raw_ts.hex(' ').upper()}），已改用接收时间")
    strain = code in ep.STRAIN_TYPES
    f = [None] * 4
    t = [None] * 4
    values: dict = {}
    if strain:
        if len(pkt) >= 57:
            f = [s16(pkt[33 + 2 * k], pkt[34 + 2 * k]) for k in range(4)]
            t = [round(s16(pkt[49 + 2 * k], pkt[50 + 2 * k]) / 16.0, 2) for k in range(4)]
            for k in range(4):
                values[f"频率CH{k + 1}"] = f[k]
                values[f"温度CH{k + 1}(℃)"] = t[k]
        else:
            warnings.append(f"帧长度 {len(pkt)} 不足，无法解析应变数据")
        values["类型"] = name
    else:
        n = ep.SENSORS.get(code, {}).get("payload", 0)
        payload = pkt[27:27 + n] if n else pkt[27:max(27, len(pkt) - 5)]
        try:
            parsed = ep.parse_payload(full, payload)
        except Exception as exc:                 # noqa: BLE001
            parsed = {"类型": name, "原始": payload.hex(" ").upper(),
                      "错误": f"{type(exc).__name__}: {exc}"}
        values = {k: v for k, v in parsed.items() if k != "类型"}
    rec = {"dev": short, "dev_full": full, "mod": module, "ts": ts,
           "f": f, "t": t, "type_code": code, "type_name": name, "values": values}
    if warnings:
        rec["warnings"] = warnings
    return [rec]


def _is_legacy_strain_frame(pkt: bytes) -> bool:
    """旧式 64 字节单帧：18 字节固定是 0x31（不是指令码），27 字节起是传感器数据。

    旧式帧不只应变有这种结构，其它类型（风压/激光/裂缝等）的 64 字节帧也一样，
    所以这里不能再按 27 字节的标记字节判断。
    """
    return len(pkt) == 64 and pkt[6] == 0x39 and pkt[18] == 0x31


def _records_from_reply(reply: dict, recv_time: dt.datetime | None = None) -> list[dict]:
    """把采集类应答（0x0A/0x06/0x0E/0x0F）转成图表/数据库用的记录列表。"""
    import e22_proto as ep
    cmd = reply.get("cmd")
    if cmd not in (0x0A, 0x06, 0x0E, 0x0F, 0x31):
        return []
    full = reply.get("dev_full", "")
    short = reply.get("dev", "")
    module = reply.get("mod", "")
    code = reply.get("type_code", ep.DEFAULT_TYPE)
    name = reply.get("type_name") or ep.TYPE_NAMES.get(code, f"未知(0x{code:02X})")
    out: list[dict] = []
    for g in (reply.get("fields") or {}).get("groups", []):
        tb = bytes.fromhex(g.get("time_bytes") or "")
        ts = decode_ts(tb) if len(tb) >= 8 else None
        warnings: list[str] = []
        if ts is None:
            ts = recv_time or dt.datetime.now()
            warnings.append(f"时间戳无效（原始 {g.get('time_hex', '')}），已改用接收时间")
        parsed = g.get("values") or {}
        f = [None] * 4
        t = [None] * 4
        values: dict = {}
        if code in ep.STRAIN_TYPES:
            for k in range(4):
                fv = parsed.get(f"频率CH{k + 1}")
                tv = parsed.get(f"温度CH{k + 1}(℃)")
                f[k] = None if fv is None else fv
                t[k] = None if tv is None else tv
                values[f"频率CH{k + 1}"] = fv
                values[f"温度CH{k + 1}(℃)"] = tv
            values["类型"] = name
        else:
            values = {k: v for k, v in parsed.items() if k != "类型"}
        rec = {"dev": short, "dev_full": full, "mod": module, "ts": ts,
               "f": f, "t": t, "type_code": code, "type_name": name,
               "values": values}
        if warnings:
            rec["warnings"] = warnings
        out.append(rec)
    return out


class Storage36Decoder:
    """把 0x36 按地址区间读回的 128 字节存储块还原成采样记录。

    0x36 一条应答只带一个 128 字节镜像块（字节 19~21 是地址，22~149 是数据），
    一条 40 字节记录经常会被块边界切开，所以要先按地址把相邻块拼起来，
    再用 e22_proto.parse_storage36 扫描「时间戳 + 频率块 + 温度块」。
    """

    CHUNK_LEN = 128

    def __init__(self):
        self._chunks: dict[tuple[str, str], dict[int, bytes]] = {}
        self._emitted: dict[tuple[str, str], set[str]] = {}

    def reset(self) -> None:
        self._chunks.clear()
        self._emitted.clear()

    def feed(self, pkt: bytes, stats: dict | None = None) -> list[dict]:
        import e22_proto as ep
        pkt = bytes(pkt)
        if len(pkt) != 155 or pkt[18] != 0x36:
            return []
        full, short, module = board_of(pkt)
        code = int(full[:2], 16) if len(full) >= 2 else None
        if code not in ep.STRAIN_TYPES:
            return []
        addr = int.from_bytes(pkt[19:22], "big")
        data = pkt[22:150]
        key = (full, module)
        chunks = self._chunks.setdefault(key, {})
        chunks[addr] = data
        if len(chunks) > 512:                  # 防止长期运行无限占内存
            for a in sorted(chunks)[:-512]:
                chunks.pop(a, None)

        # 相邻（地址相差 128）的块拼成一个连续镜像；缺口保留 0xFF 让扫描越过缺口
        addrs = sorted(chunks)
        clusters: list[list[int]] = []
        for a in addrs:
            if clusters and a == clusters[-1][-1] + self.CHUNK_LEN:
                clusters[-1].append(a)
            else:
                clusters.append([a])

        type_name = ep.TYPE_NAMES.get(code, f"未知(0x{code:02X})")
        emitted = self._emitted.setdefault(key, set())
        out: list[dict] = []
        for cl in clusters:
            lo = cl[0]
            hi = cl[-1] + self.CHUNK_LEN
            buf = bytearray([0xFF]) * (hi - lo)
            for a in cl:
                buf[a - lo:a - lo + self.CHUNK_LEN] = chunks[a]
            for item in ep.parse_storage36(bytes(buf)):
                stamp = item["ts"]
                stamp_key = stamp.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                if stamp_key in emitted:
                    continue
                emitted.add(stamp_key)
                f = item["f"]
                t = item["t"]
                flag = item.get("flag") or ""
                values: dict = {}
                for k in range(4):
                    values[f"频率CH{k + 1}"] = f[k]
                    values[f"温度CH{k + 1}(℃)"] = t[k]
                values["类型"] = type_name
                if flag:
                    values["数据说明"] = {
                        "freq_filler": "频率块为0x45填充，频率无效",
                        "temp_filler": "温度块为0x45填充，温度无效",
                        "all_filler": "整条记录为0x45填充，读数无效",
                    }.get(flag, flag)
                out.append({
                    "dev": short, "dev_full": full, "mod": module,
                    "ts": stamp, "f": f, "t": t,
                    "type_code": code, "type_name": type_name,
                    "values": values,
                })
        if len(emitted) > 20000:
            # 只保留最近 1 万条时间戳，避免长时间运行内存持续增长
            for k in sorted(emitted)[:-10000]:
                emitted.discard(k)
        return out


_DEFAULT_36_DECODER = Storage36Decoder()


def decode_all(pkt: bytes, stats: dict | None = None,
               recv_time: dt.datetime | None = None,
               decoder: Storage36Decoder | None = None) -> tuple[dict | None, list[dict]]:
    """解析一帧：返回 (应答信息或 None, 采集记录列表)。

    所有短帧先按设备应答帧解析（唤醒/休眠/读时钟/版本/16 进制/采集…）；
    旧式 155 字节块和旧式 64 字节应变帧仍走原来的代码路径。
    """
    pkt = bytes(pkt)
    if len(pkt) == 155 and pkt[18] == 0x36:
        # 0x36 是存储镜像区间读：返回的是数据块，同时也要保留回答记录
        import e22_proto as ep
        try:
            reply = ep.parse_reply(pkt)
        except Exception:                         # noqa: BLE001
            reply = None
        dec = decoder or _DEFAULT_36_DECODER
        return reply, dec.feed(pkt, stats)
    if len(pkt) == 155:
        return None, decode_155(pkt, stats)
    if len(pkt) < 24:
        return None, _decode_legacy_single(pkt, stats, recv_time)
    import e22_proto as ep
    if _is_legacy_strain_frame(pkt):
        # 旧式 64 字节帧（命令码位固定 0x31）也要留一份回答记录，样本仍按旧逻辑解析
        reply = None
        try:
            reply = ep.parse_reply(pkt)
        except Exception:                         # noqa: BLE001
            reply = None
        return reply, _decode_legacy_single(pkt, stats, recv_time)
    try:
        reply = ep.parse_reply(pkt)
    except Exception:
        return None, _decode_legacy_single(pkt, stats, recv_time)
    recs = _records_from_reply(reply, recv_time)
    return reply, recs


def decode_packet(pkt: bytes, stats: dict | None = None,
                  recv_time: dt.datetime | None = None,
                  decoder: Storage36Decoder | None = None) -> list[dict]:
    """兼容旧接口：解析一帧，返回采集记录（指令应答不会当成采集数据）。"""
    _reply, recs = decode_all(pkt, stats, recv_time=recv_time, decoder=decoder)
    return recs


def decode_64(pkt: bytes, recv_time: dt.datetime | None = None) -> list[dict]:
    """兼容旧接口：解析一帧（64 字节应变帧或其它长度的单组帧）。"""
    return decode_packet(pkt, recv_time=recv_time)


def decode_155(pkt: bytes, stats: dict | None = None) -> list[dict]:
    out = []
    full, short, module = board_of(pkt)
    import e22_proto as ep
    code = int(full[:2], 16) if len(full) >= 2 else None
    type_name = ep.TYPE_NAMES.get(code, f"未知(0x{code:02X})") if code is not None else ""
    data = pkt[22:150]
    for off in range(0, len(data) - 39, 40):
        rec = data[off:off + 40]
        ts = decode_ts(rec[32:40])
        if ts is None:                       # 时间戳解不出来，这条只能丢
            if stats is not None:
                stats["rec_drop"] = stats.get("rec_drop", 0) + 1
            continue
        freq_ok = list(rec[0:6]) == FREQ_MARKER
        temp_ok = list(rec[16:22]) == TEMP_MARKER
        f = [s16(rec[6 + 2 * k], rec[7 + 2 * k]) for k in range(4)] if freq_ok else [None] * 4
        t = ([round(s16(rec[22 + 2 * k], rec[23 + 2 * k]) / 16.0, 2) for k in range(4)]
             if temp_ok else [None] * 4)
        out.append({"dev": short, "dev_full": full, "mod": module,
                    "ts": ts, "f": f, "t": t, "type_code": code,
                    "type_name": type_name, "values": {}})
    return out


def split_frames(buf: bytearray, stats: dict | None = None):
    """从缓冲区里切出完整帧，返回帧列表（缓冲被就地消耗）。

    stats 里会累计：
        frames  切出的帧数
        resync  因为找不到帧头/长度/尾字节不对而丢掉的字节数（越小越好）
    """
    frames = []
    if stats is None:
        stats = {}
    stats.setdefault("frames", 0)
    stats.setdefault("resync", 0)
    while True:
        i = buf.find(START)
        if i < 0:
            stats["resync"] += max(0, len(buf) - 4)
            del buf[:-4]
            break
        if i:
            stats["resync"] += i
            del buf[:i]
        if len(buf) < 7:
            break
        blk = buf[6] + 7
        if blk < 12 or blk > 4096:
            stats["resync"] += 1
            del buf[:1]
            continue
        if len(buf) < blk:
            break
        if buf[blk - 1] != 0x03:      # 尾字节不是 0x03：这个 START 是碰巧出现的
            stats["resync"] += 1
            del buf[:1]
            continue
        pkt = bytes(buf[:blk])
        del buf[:blk]
        frames.append(pkt)
        stats["frames"] += 1
    return frames


class Recorder:
    """所有来源（串口 / 回放）的公共数据容器。"""

    def __init__(self, csv_path: str, db_path: str | None = None):
        self.rows: list[dict] = []
        self.lock = threading.Lock()
        self.csv_path = csv_path
        self.status = "未连接"
        self.started_at = dt.datetime.now()
        self.bytes_in = 0
        self.bad = 0
        self.frames_ok = 0          # 成功切出的完整帧
        self.resync_bytes = 0       # 找不到帧头/校验不过而丢掉的字节
        self.rec_drop = 0           # 155 帧里时间戳解不出、被迫丢掉的记录
        self.max_buf = 0            # 接收缓冲峰值（越大说明越跟不上）
        self.db_path = str(db_path) if db_path else None
        self.db_written = 0
        self.reply_count = 0
        self.replies: list[dict] = []

        # sqlite 连接不能跨线程，按线程各存一个；写库放到后台线程，别卡住读串口
        self._db_conns: dict[int, object] = {}
        self._db_buf: list[dict] = []
        self._reply_buf: list[dict] = []
        self._db_lock = threading.Lock()
        self._db_event = threading.Event()
        self._db_stop = threading.Event()
        self._db_thread = None
        self._csv_pending = 0
        self._bad_dumps = 0
        self._closed = False            # 关掉之后 add() 直接丢弃，避免"停止后线程还在写"
        self._fh = open(csv_path, "a", newline="", encoding="utf-8-sig")
        self._w = csv.writer(self._fh)
        self._reply_csv_path = os.path.join(
            os.path.dirname(os.path.abspath(csv_path)),
            f"回答记录_{dt.datetime.now():%Y%m%d}.csv")
        self._reply_fh = open(self._reply_csv_path, "a", newline="", encoding="utf-8-sig")
        self._reply_w = csv.writer(self._reply_fh)
        self._reply_pending = 0
        if os.path.getsize(self._reply_csv_path) == 0:
            self._reply_w.writerow(["接收时间", "设备", "完整板号", "通讯模块", "类型",
                                    "指令码", "指令名称", "参数HEX", "解析结果", "原始帧"])
        self._base_cols = ["设备", "时间", "频率CH1", "频率CH2", "频率CH3", "频率CH4",
                           "温度CH1", "温度CH2", "温度CH3", "温度CH4"]
        self._extra_cols = ["类型", "数据", "完整板号"]
        if os.path.getsize(csv_path) == 0:
            self._csv_cols = self._base_cols + self._extra_cols
            self._w.writerow(self._csv_cols)
        else:
            try:
                with open(csv_path, encoding="utf-8-sig", newline="") as rf:
                    self._csv_cols = next(csv.reader(rf), self._base_cols + self._extra_cols)
            except Exception:                   # noqa: BLE001
                self._csv_cols = self._base_cols + self._extra_cols
        if self.db_path:
            self._db_thread = threading.Thread(target=self._db_loop, daemon=True)
            self._db_thread.start()

    # ------------------------------------------------------------ 数据库
    def flush_db(self) -> None:
        """把缓冲区并进数据库（实时样本按 主板号+时间戳+seq 全部保留；应答逐条追加）。"""
        if not self.db_path:
            return
        with self._db_lock:
            if not self._db_buf and not self._reply_buf:
                return
            import 振弦数据库 as db
            batch, self._db_buf = self._db_buf, []
            replies, self._reply_buf = self._reply_buf, []
            per_board: dict[str, list[dict]] = {}
            fulls: dict[str, str] = {}
            modules: dict[str, str] = {}
            for rec in batch:
                ts = rec["ts"]
                dev = rec["dev"]
                full = (rec.get("dev_full") or "").strip().upper()
                # 新数据按完整板号分开存：同尾号 0001 的 06 激光板和 09 裂缝板不再合并；
                # 老 CSV 没完整板号时才退回短号（历史混合数据保持原样）
                key = full if len(full) == 14 else dev
                if full:
                    fulls[key] = full
                if rec.get("mod"):
                    modules[key] = rec["mod"]
                vals = rec.get("values") or {}
                fields = {k: v for k, v in vals.items() if v is not None}
                # 兼容只有 f/t 数组、没有 values 标签的旧解码路径
                if not any(k.startswith("频率CH") for k in fields):
                    for k in range(4):
                        fv = (rec.get("f") or [None] * 4)[k]
                        tv = (rec.get("t") or [None] * 4)[k]
                        if fv is not None:
                            fields[f"频率CH{k + 1}"] = fv
                        if tv is not None:
                            fields[f"温度CH{k + 1}(℃)"] = tv
                per_board.setdefault(key, []).append({
                    "ts": db._stamp(ts), "fields": fields,
                    "note": rec.get("note") or "",
                })
            try:
                if batch:
                    r = db.upsert_records(self._db_conn(), per_board, src="串口实时",
                                          fulls=fulls, modules=modules,
                                          keep_duplicates=True)
                    self.db_written += r["new"]
                if replies:
                    conn = self._db_conn()
                    for rep in replies:
                        db.insert_reply(conn, rep, src=rep.get("src") or "串口实时",
                                        commit=False)
                    conn.commit()
            except Exception:
                self._db_buf = batch + self._db_buf      # 失败先留着，下次再试
                self._reply_buf = replies + self._reply_buf
                raise

    def add(self, rec: dict) -> None:
        with self.lock:
            self.rows.append(rec)
            vals = rec.get("values") or {}
            data = json.dumps(vals, ensure_ascii=False) if vals else ""
            rowmap = {
                "设备": rec["dev"],
                "时间": rec["ts"].strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                "类型": rec.get("type_name") or "",
                "数据": data,
                "完整板号": rec.get("dev_full") or "",
            }
            for k in range(4):
                rowmap[f"频率CH{k + 1}"] = "" if rec["f"][k] is None else rec["f"][k]
                rowmap[f"温度CH{k + 1}"] = "" if rec["t"][k] is None else rec["t"][k]
            self._w.writerow([rowmap.get(col, "") for col in self._csv_cols])
            # CSV 先攒着，每 20 条 flush 一次；读串口的线程不该被磁盘拖住
            self._csv_pending += 1
            if self._csv_pending >= 20:
                self._fh.flush()
                self._csv_pending = 0
            if self.db_path:
                self._db_buf.append(rec)
                if len(self._db_buf) >= 30:
                    self._db_event.set()

    def add_reply(self, reply: dict, recv_time: dt.datetime | None = None) -> None:
        """记录一条设备应答（所有指令的回答都走这里，CSV + SQLite）。"""
        recv = recv_time or dt.datetime.now()
        row = {
            "recv_time": recv.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            "dev": reply.get("dev", ""),
            "dev_full": reply.get("dev_full", ""),
            "mod": reply.get("mod", ""),
            "type_code": reply.get("type_code"),
            "type_name": reply.get("type_name", ""),
            "cmd": reply.get("cmd"),
            "cmd_name": reply.get("cmd_name", ""),
            "payload_hex": reply.get("payload_hex", ""),
            "summary": reply.get("summary", ""),
            "raw_hex": reply.get("raw_hex", ""),
            "src": "串口实时",
        }
        with self.lock:
            self.replies.append(row)
            if len(self.replies) > 500:
                self.replies = self.replies[-500:]
            self.reply_count += 1
            try:
                self._reply_w.writerow([
                    row["recv_time"], row["dev"], row["dev_full"], row["mod"],
                    row["type_name"],
                    "" if row["cmd"] is None else f"0x{int(row['cmd']):02X}",
                    row["cmd_name"], row["payload_hex"], row["summary"], row["raw_hex"]])
                self._reply_pending += 1
                if self._reply_pending >= 10:
                    self._reply_fh.flush()
                    self._reply_pending = 0
            except Exception:                         # noqa: BLE001
                pass
        if self.db_path:
            with self._db_lock:
                self._reply_buf.append(row)
            self._db_event.set()

    def dump_bad_frame(self, pkt: bytes) -> None:
        """解码失败的帧留一份原始十六进制，方便事后查是哪种坏帧。"""
        self._bad_dumps += 1
        path = os.path.join(os.path.dirname(os.path.abspath(self.csv_path)), "异常帧.log")
        try:
            if self._bad_dumps % 50 == 1 and os.path.exists(path) \
                    and os.path.getsize(path) > 4 * 1024 * 1024:
                os.replace(path, path + ".old")     # 太长就滚一份，别无限涨
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  {len(pkt)} 字节  "
                         f"{' '.join(f'{b:02X}' for b in pkt)}\n")
        except Exception:
            pass

    def _db_loop(self) -> None:
        """后台写库线程：每 2 秒或被唤醒时落一批。"""
        while not self._db_stop.is_set():
            self._db_event.wait(2.0)
            self._db_event.clear()
            try:
                self.flush_db()
            except Exception:
                pass

    def _db_conn(self):
        """每个线程一个 sqlite 连接（sqlite 不允许跨线程复用）。"""
        tid = threading.get_ident()
        conn = self._db_conns.get(tid)
        if conn is None:
            import 振弦数据库 as db
            conn = db.connect(self.db_path)
            self._db_conns[tid] = conn
        return conn

    def snapshot(self) -> list[dict]:
        with self.lock:
            return list(self.rows)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._db_stop.set()
        self._db_event.set()
        try:
            self.flush_db()
        except Exception:
            pass
        if self._db_thread and self._db_thread.is_alive():
            self._db_thread.join(timeout=3)
        try:
            self._fh.flush()
        except Exception:
            pass
        try:
            self._reply_fh.flush()
        except Exception:
            pass
        for conn in self._db_conns.values():
            try:
                conn.close()
            except Exception:
                pass
        self._db_conns.clear()
        try:
            self._fh.close()
        except Exception:
            pass
        try:
            self._reply_fh.close()
        except Exception:
            pass


class SerialWorker(threading.Thread):
    """收包线程：读串口 → 切帧 → 解码 → 存 Recorder。

    也负责"发"：界面把要发的字节交给 ``send()``，放进队列由本线程写出去
    （pyserial 的 Serial 对象不保证跨线程安全，所有读写都留在同一线程）。
    """

    def __init__(self, rec: Recorder, port: str, baud: int, *,
                 bytesize: int = 8, parity: str = "N", stopbits: float = 1,
                 rtscts: bool = False, xonxoff: bool = False,
                 dtr: bool | None = None, rts: bool | None = None, log=None,
                 event_cb=None, reply_cb=None):
        super().__init__(daemon=True)
        self.rec, self.port, self.baud = rec, port, baud
        self.bytesize, self.parity, self.stopbits = bytesize, parity, stopbits
        self.rtscts, self.xonxoff = rtscts, xonxoff
        # UTC 配置模式（v1.41）：pyserial 构造函数不接受 dtr/rts 关键字，
        # 必须在端口打开后单独设置；None = 保持系统默认、不动控制线。
        self.dtr, self.rts = dtr, rts
        self.stop_flag = threading.Event()
        self.opened = threading.Event()      # 端口打开成功（或失败）都会 set，界面据此回调
        self.error = ""                       # 打开失败的原因，成功时为空
        self._out: queue.Queue[bytes] = queue.Queue()
        self._log = log              # 回调 (方向, 字节) -> None，给界面的收发窗口用
        self._event_cb = event_cb    # 回调 (level, category, event, message, detail, **ctx)
        self._reply_cb = reply_cb    # 回调 (reply_dict) -> None，所有设备应答都用它通知界面
        self.rx_total = 0
        self.tx_total = 0
        self._warned: set[tuple[str, str]] = set()
        self._decode_err_logged = 0
        self._storage36 = Storage36Decoder()

    def _event(self, level: str, category: str, event: str, message: str,
               detail="", **ctx) -> None:
        if self._event_cb is None:
            return
        try:
            self._event_cb(level, category, event, message, detail, **ctx)
        except Exception:                         # noqa: BLE001
            pass

    def send(self, data: bytes) -> None:
        """界面线程调用：把一包字节排进发送队列。"""
        if data:
            self._out.put(bytes(data))

    def _emit(self, direction: str, data: bytes) -> None:
        if self._log:
            try:
                self._log(direction, data)
            except Exception:
                pass

    def _consume_rx(self, buf: bytearray, stats: dict, chunk: bytes) -> None:
        """处理一段收到的字节：计数、记原样收包、切帧、解码并写 Recorder。"""
        self.rec.bytes_in += len(chunk)
        self.rx_total += len(chunk)
        self._emit("RX", chunk)
        buf.extend(chunk)
        # 缓冲太大说明一直在等帧尾：保住最后 4 KB，别的丢掉，避免吃内存
        if len(buf) > 65536:
            stats["resync"] += len(buf) - 4096
            del buf[:-4096]
        self.rec.max_buf = max(self.rec.max_buf, len(buf))
        for pkt in split_frames(buf, stats):
            recv_now = dt.datetime.now()
            try:
                reply, recs = decode_all(pkt, stats, recv_time=recv_now,
                                         decoder=self._storage36)
            except Exception as exc:   # noqa: BLE001
                self.rec.bad += 1
                self.rec.dump_bad_frame(pkt)
                if self._decode_err_logged < 10:
                    self._decode_err_logged += 1
                    self._event("ERROR", "decode", "frame.decode_failed",
                                f"解码失败（第 {self._decode_err_logged} 次）："
                                f"{type(exc).__name__}: {exc}",
                                {"len": len(pkt),
                                 "hex": pkt.hex(" ").upper()},
                                port=self.port)
                continue
            if reply is not None:
                try:
                    self.rec.add_reply(reply, recv_now)
                except Exception:         # noqa: BLE001
                    pass
                if self._reply_cb:
                    try:
                        self._reply_cb(reply)
                    except Exception:         # noqa: BLE001
                        pass
                cmd = reply.get("cmd")
                timed_data = bool((reply.get("fields") or {}).get("timed_data"))
                data_cmd = cmd in (0x0A, 0x06, 0x0E, 0x0F) or timed_data
                self._event(
                    "DEBUG" if data_cmd else "INFO", "reply",
                    f"reply.0x{int(cmd):02X}" if cmd is not None else "reply",
                    f"设备 {reply.get('dev_full') or reply.get('dev', '?')} 应答 "
                    f"0x{int(cmd):02X} {reply.get('cmd_name', '')}："
                    f"{reply.get('summary', '')}",
                    {"dev": reply.get("dev"), "dev_full": reply.get("dev_full"),
                     "mod": reply.get("mod"), "type_code": reply.get("type_code"),
                     "type_name": reply.get("type_name"),
                     "cmd": cmd, "cmd_name": reply.get("cmd_name"),
                     "payload_hex": reply.get("payload_hex"),
                     "tail_hex": reply.get("tail_hex"),
                     "summary": reply.get("summary"),
                     "raw_hex": reply.get("raw_hex")},
                    port=self.port)
            for r in recs:
                for warn in (r.get("warnings") or []):
                    key = (r.get("dev", "?"), warn.split("（")[0])
                    if key not in self._warned:
                        self._warned.add(key)
                        self._event("WARNING", "decode", "frame.time_invalid",
                                    f"设备 {r.get('dev')} {warn}", {
                                        "device": r.get("dev"),
                                        "dev_full": r.get("dev_full"),
                                        "type": r.get("type_name"),
                                        "values": r.get("values"),
                                    }, port=self.port)
                    else:
                        self._event("DEBUG", "decode", "frame.time_invalid_repeat",
                                    f"设备 {r.get('dev')} {warn}",
                                    port=self.port)
                self.rec.add(r)

    def run(self) -> None:
        try:
            import serial
        except ImportError:
            self.error = ("缺少 pyserial（安装包不完整）——请用最新的「数据处理工作台_安装程序」"
                          "重新安装一遍；源码目录运行时执行 pip install pyserial")
            self.rec.status = "打开失败：缺少 pyserial"
            self._event("ERROR", "serial", "serial.dependency_missing", self.error,
                        port=self.port)
            self.opened.set()
            return
        try:
            ser = serial.Serial(self.port, self.baud, bytesize=self.bytesize,
                                parity=self.parity, stopbits=self.stopbits,
                                rtscts=self.rtscts, xonxoff=self.xonxoff, timeout=0.2)
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            self.rec.status = f"打开失败：{self.error}"
            self._event("ERROR", "serial", "serial.open_failed", f"打开串口 {self.port} 失败",
                        {"error": self.error, "baud": self.baud,
                         "bytesize": self.bytesize, "parity": self.parity,
                         "stopbits": self.stopbits}, port=self.port)
            self.opened.set()
            return
        if self.dtr is not None or self.rts is not None:
            try:
                if self.dtr is not None:
                    ser.dtr = bool(self.dtr)
                if self.rts is not None:
                    ser.rts = bool(self.rts)
            except Exception as e:            # 某些虚拟串口/驱动不支持控制线
                self._event("WARNING", "serial", "serial.control_failed",
                            f"设置 DTR/RTS 失败：{type(e).__name__}: {e}",
                            {"dtr": self.dtr, "rts": self.rts}, port=self.port)
        self.rec.status = f"已连接 {self.port}"
        self._event("INFO", "serial", "serial.opened", f"串口已打开 {self.port} @ {self.baud}",
                    {"bytesize": self.bytesize, "parity": self.parity,
                     "stopbits": self.stopbits, "dtr": self.dtr, "rts": self.rts},
                    port=self.port)
        self.opened.set()
        buf = bytearray()
        stats = {"frames": 0, "resync": 0}
        try:
            while not self.stop_flag.is_set():
                # 先发后收：发送队列在这里落地
                while True:
                    try:
                        data = self._out.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        ser.write(data)
                        ser.flush()
                        self.tx_total += len(data)
                        self._emit("TX", data)
                    except Exception as e:
                        self.rec.status = f"发送失败：{e}"
                        self._event("ERROR", "serial", "serial.send_failed",
                                    f"发送失败：{type(e).__name__}: {e}",
                                    {"bytes": len(data), "hex": data.hex(" ").upper()},
                                    port=self.port)
                        break

                try:
                    chunk = ser.read(512)
                except Exception as e:            # 拔线 / 驱动报错：通知界面，干净退出
                    self.error = f"{type(e).__name__}: {e}"
                    self.rec.status = f"读取中断：{self.error}"
                    self._event("ERROR", "serial", "serial.read_failed",
                                f"串口读取中断：{self.error}", port=self.port)
                    break
                if chunk:
                    self._consume_rx(buf, stats, chunk)
                self.rec.frames_ok = stats["frames"]
                self.rec.resync_bytes = stats["resync"]
                self.rec.rec_drop = stats.get("rec_drop", 0)
        finally:
            try:
                ser.close()
            except Exception:
                pass
            if self.error and "读取中断" not in self.rec.status:
                self.rec.status = f"已断开：{self.error}"
            elif not self.error:
                self.rec.status = "已停止"
            self._event("INFO" if not self.error else "WARNING", "serial", "serial.closed",
                        f"串口采集结束 {self.port}" + (f"：{self.error}" if self.error else ""),
                        {"frames": stats.get("frames", 0),
                         "resync_bytes": stats.get("resync", 0),
                         "bytes_in": self.rec.bytes_in,
                         "records": len(self.rec.snapshot()),
                         "bad": self.rec.bad}, port=self.port)


class UtcBridgeWorker(SerialWorker):
    """v1.42：通过 UTC SET.exe 的串口调试工具窗口收发，不直接占用 COM 口。

    - 接收：轮询 UTC 软件接收显示框（HEX 文本），增量还原字节后走与 SerialWorker
      完全相同的切帧/解码/入库逻辑；
    - 发送：把数据写进 UTC 软件发送输入框并点「发送」。
    """

    def __init__(self, rec: Recorder, *, log=None, event_cb=None, reply_cb=None):
        super().__init__(rec, "UTC SET", 0, log=log, event_cb=event_cb,
                         reply_cb=reply_cb)
        self.bridge_port = ""
        self._poll_s = 0.06
        self._bridge = None

    def run(self) -> None:
        try:
            import utc_bridge as ub
        except Exception as e:                # noqa: BLE001
            self.error = f"UTC 桥接模块不可用：{e}"
            self.rec.status = f"桥接失败：{self.error}"
            self.opened.set()
            return
        buf = bytearray()
        stats = {"frames": 0, "resync": 0}
        try:
            bridge = ub.UtcBridge(require_open=True)
            bridge.prepare()
            self._bridge = bridge
            self.bridge_port = bridge.port_name()
            self.port = self.bridge_port
            self.baud = bridge.baud()
            self.rec.status = f"已连接 UTC 软件（{self.port}）"
            self._event("INFO", "serial", "serial.opened",
                        f"已连接 UTC 软件 {self.port}（经 UTC 窗口桥接收发）",
                        {"bridge": True, "port": self.port, "baud": self.baud},
                        port=self.port)
            tracker = ub.MemoTextTracker()
            tracker.seed(bridge.memo_text())
            self.opened.set()
            while not self.stop_flag.is_set():
                # 1) 发送：把队列里的每一包转到 UTC 软件的发送框
                while True:
                    try:
                        data = self._out.get_nowait()
                    except queue.Empty:
                        break
                    try:
                        bridge.send_bytes(data)
                        self.tx_total += len(data)
                        self._emit("TX", data)
                    except Exception as e:      # noqa: BLE001
                        self.error = f"{type(e).__name__}: {e}"
                        self.rec.status = f"发送失败：{self.error}"
                        self._event("ERROR", "serial", "serial.send_failed",
                                    f"经 UTC 软件发送失败：{self.error}",
                                    {"bytes": len(data), "hex": data.hex(" ").upper(),
                                     "bridge": True}, port=self.port)
                        return
                # 2) 检查 UTC 窗口/串口还在不在
                if not bridge.window_alive():
                    self.error = "UTC 软件窗口已关闭"
                    self.rec.status = "桥接中断：UTC 软件窗口已关闭"
                    self._event("WARNING", "serial", "serial.bridge_closed",
                                self.rec.status, port=self.port)
                    break
                if not bridge.port_open():
                    self.error = "UTC 软件串口已关闭"
                    self.rec.status = "桥接中断：UTC 软件串口已关闭"
                    self._event("WARNING", "serial", "serial.bridge_port_closed",
                                self.rec.status, port=self.port)
                    break
                try:
                    chunk = tracker.update(bridge.memo_text())
                except Exception as e:      # noqa: BLE001
                    self.error = f"{type(e).__name__}: {e}"
                    self.rec.status = f"桥接读取失败：{self.error}"
                    self._event("ERROR", "serial", "serial.bridge_read_failed",
                                self.rec.status, port=self.port)
                    break
                if chunk:
                    self._consume_rx(buf, stats, chunk)
                self.rec.frames_ok = stats["frames"]
                self.rec.resync_bytes = stats["resync"]
                self.rec.rec_drop = stats.get("rec_drop", 0)
                time.sleep(self._poll_s)
        except Exception as e:                # noqa: BLE001
            self.error = str(e) if str(e) else type(e).__name__
            self.rec.status = f"桥接失败：{self.error}"
            self._event("ERROR", "serial", "serial.bridge_failed",
                        f"连接 UTC 软件失败：{self.error}", port=self.port)
        finally:
            self.opened.set()
            if self.error:
                if not self.rec.status.startswith("桥接"):
                    self.rec.status = f"已断开：{self.error}"
            else:
                self.rec.status = "已停止"
            self._event("INFO" if not self.error else "WARNING", "serial",
                        "serial.closed",
                        f"UTC 桥接结束 {self.port}" + (f"：{self.error}" if self.error else ""),
                        {"bridge": True, "frames": stats.get("frames", 0),
                         "resync_bytes": stats.get("resync", 0),
                         "bytes_in": self.rec.bytes_in,
                         "records": len(self.rec.snapshot()) if hasattr(self.rec, "snapshot") else 0,
                         "bad": self.rec.bad}, port=self.port)


class DemoWorker(threading.Thread):
    """把已有 CSV 按 20 倍速回放进图表，方便离线看效果。"""

    def __init__(self, rec: Recorder, path: str):
        super().__init__(daemon=True)
        self.rec, self.path = rec, path
        self.stop_flag = threading.Event()

    def run(self) -> None:
        try:
            with open(self.path, encoding="utf-8-sig") as fh:
                rows = list(csv.DictReader(fh))
        except Exception as e:
            self.rec.status = f"回放失败：{e}"
            return
        self.rec.status = f"回放 {os.path.basename(self.path)}"
        prev = None
        for row in rows:
            if self.stop_flag.is_set():
                return
            try:
                ts = dt.datetime.strptime(row["时间"], "%Y-%m-%d %H:%M:%S.%f")
            except Exception:
                continue
            if prev is not None:
                time.sleep(min(max((ts - prev).total_seconds() / 40.0, 0.02), 1.5))
            prev = ts
            f = [None if row.get(f"频率CH{k}") in ("", None) else int(float(row[f"频率CH{k}"]))
                 for k in range(1, 5)]
            t = [None if row.get(f"温度CH{k}") in ("", None) else float(row[f"温度CH{k}"])
                 for k in range(1, 5)]
            values: dict = {}
            raw_data = (row.get("数据") or "").strip()
            if raw_data:
                try:
                    values = json.loads(raw_data)
                except Exception:               # noqa: BLE001
                    values = {}
            if not values:
                values = {}
                for k in range(4):
                    if f[k] is not None:
                        values[f"频率CH{k + 1}"] = f[k]
                    if t[k] is not None:
                        values[f"温度CH{k + 1}(℃)"] = t[k]
            full = (row.get("完整板号") or "").strip().upper()
            code = int(full[:2], 16) if len(full) == 14 else None
            self.rec.add({"dev": row["设备"], "dev_full": full, "ts": ts, "f": f, "t": t,
                          "type_code": code,
                          "type_name": row.get("类型") or "",
                          "values": values})


# ---------------------------------------------------------------- 界面
class App(tk.Tk):
    def __init__(self, rec: Recorder, devices: list[str], start_kwargs: dict):
        super().__init__()
        self.rec = rec
        self.devices = devices
        self.title("振弦式应变采集监控台")
        self.geometry("1280x780")
        self.minsize(980, 620)
        self.configure(bg=BG)
        self.worker = None
        self.start_kwargs = start_kwargs

        self.var_dev = tk.StringVar(value=devices[0] if devices else "")
        self.var_win = tk.StringVar(value="30 分钟")
        self.var_ch = {c: tk.BooleanVar(value=True) for c in CH_COLORS}
        self.var_status = tk.StringVar(value="未开始")
        self.var_meta = tk.StringVar(value="")

        self._build()
        self.after(300, self.start)
        self.after(1000, self.refresh)

    # -- 布局
    def _build(self) -> None:
        bar = tk.Frame(self, bg=CARD, height=58)
        bar.pack(side="top", fill="x")
        bar.pack_propagate(False)

        def lab(text):
            return tk.Label(bar, text=text, bg=CARD, fg=SUB, font=("Microsoft YaHei UI", 9))

        lab("设备").pack(side="left", padx=(16, 4), pady=14)
        self.cb_dev = ttk.Combobox(bar, textvariable=self.var_dev, values=self.devices,
                                   width=10, state="readonly")
        self.cb_dev.pack(side="left")

        lab("窗口").pack(side="left", padx=(16, 4))
        ttk.Combobox(bar, textvariable=self.var_win, values=[w[0] for w in WINDOWS],
                     width=9, state="readonly").pack(side="left")

        lab("通道").pack(side="left", padx=(16, 2))
        for c in CH_COLORS:
            tk.Checkbutton(bar, text=c, variable=self.var_ch[c], bg=CARD, fg=CH_COLORS[c],
                           activebackground=CARD, selectcolor=CARD,
                           font=("Microsoft YaHei UI", 9, "bold")).pack(side="left", padx=2)

        self.btn = tk.Button(bar, text="开始采集", command=self.toggle, width=10,
                             bg="#1F4E78", fg="white", relief="flat",
                             font=("Microsoft YaHei UI", 9, "bold"))
        self.btn.pack(side="right", padx=14)

        self.dot = tk.Label(bar, text="●", bg=CARD, fg="#9CA3AF", font=("Microsoft YaHei UI", 12))
        self.dot.pack(side="right", padx=(0, 4))
        self.lbl_status = tk.Label(bar, textvariable=self.var_status, bg=CARD, fg=SUB,
                                   font=("Microsoft YaHei UI", 9))
        self.lbl_status.pack(side="right", padx=(0, 6))

        self.canvas = tk.Canvas(self, bg=CARD, highlightthickness=0)
        self.canvas.pack(side="top", fill="both", expand=True, padx=14, pady=(12, 6))
        self.canvas.bind("<Motion>", self.on_move)
        self.canvas.bind("<Leave>", lambda e: self.redraw())

        foot = tk.Frame(self, bg=BG, height=30)
        foot.pack(side="bottom", fill="x")
        tk.Label(foot, textvariable=self.var_meta, bg=BG, fg=SUB,
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=16)

    # -- 采集开关
    def toggle(self) -> None:
        if self.worker and self.worker.is_alive():
            self.worker.stop_flag.set()
            self.worker = None
            self.btn.configure(text="开始采集", bg="#1F4E78")
            self.rec.status = "已停止"
            return
        self.start()

    def start(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        if self.start_kwargs.get("demo"):
            self.worker = DemoWorker(self.rec, self.start_kwargs["demo"])
        else:
            self.worker = SerialWorker(self.rec, self.start_kwargs["port"], self.start_kwargs["baud"])
        self.worker.start()
        self.btn.configure(text="停止", bg="#C00000")

    # -- 定时刷新
    def refresh(self) -> None:
        try:
            self.redraw()
            self.update_meta()
            if os.environ.get("MONITOR_DEBUG"):
                with open("状态.log", "a", encoding="utf-8") as fh:
                    fh.write(f"{dt.datetime.now():%H:%M:%S} {[k for k, v in self.var_ch.items() if v.get()]}\n")
        except Exception:
            import traceback
            with open("监控台错误.log", "a", encoding="utf-8") as fh:
                fh.write(dt.datetime.now().isoformat() + "\n" + traceback.format_exc() + "\n")
        self.after(5000, self.refresh)

    def update_meta(self) -> None:
        rows = self.rec.snapshot()
        self.var_status.set(self.rec.status)
        self.dot.configure(fg="#16A34A" if "已连接" in self.rec.status else
                           ("#2563EB" if "回放" in self.rec.status else "#9CA3AF"))
        if not rows:
            self.var_meta.set(f"等待数据…（存入 {os.path.basename(self.rec.csv_path)}）")
            return
        last = rows[-1]
        self.var_meta.set(
            f"共 {len(rows)} 条｜最新 {last['ts']:%H:%M:%S} {last['dev']}｜"
            f"接收 {self.rec.bytes_in:,} 字节｜存盘 {os.path.basename(self.rec.csv_path)}"
            f"（每 5 秒刷新）")

    # -- 取数
    def window_rows(self) -> list[dict]:
        rows = [r for r in self.rec.snapshot() if r["dev"] == self.var_dev.get()]
        if not rows:
            return []
        mins = dict(WINDOWS)[self.var_win.get()]
        if mins:
            t_end = rows[-1]["ts"]
            rows = [r for r in rows if (t_end - r["ts"]).total_seconds() <= mins * 60]
        return rows

    def on_move(self, ev) -> None:
        self._hover = (ev.x, ev.y)
        self.redraw()

    # -- 画图
    def redraw(self) -> None:
        c = self.canvas
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        if w < 200 or h < 150:
            return
        rows = self.window_rows()
        L, R, T, B = 74, 78, 52, 46
        x0, x1, y0, y1 = L, w - R, T, h - B

        if not rows:
            c.create_text(w / 2, h / 2, text="还没有数据 —— 点右上角「开始采集」",
                          fill=SUB, font=("Microsoft YaHei UI", 12))
            return

        t0, t1 = rows[0]["ts"], rows[-1]["ts"]
        span = max((t1 - t0).total_seconds(), 1.0)
        fvals = [v for r in rows for v in r["f"] if v is not None and v >= MIN_FREQ]
        tvals = [v for r in rows for v in r["t"] if v is not None]
        if not fvals:
            fvals = [0, 1]
        flo, fhi = self.nice_range(min(fvals), max(fvals))
        tlo, thi = self.nice_range(min(tvals) if tvals else 0, max(tvals) if tvals else 1, pad=0.15)

        def px(ts):
            return x0 + (ts - t0).total_seconds() / span * (x1 - x0)

        def pyf(v):
            return y1 - (v - flo) / (fhi - flo) * (y1 - y0)

        def pyt(v):
            return y1 - (v - tlo) / (thi - tlo) * (y1 - y0)

        # 网格与左轴（频率）
        for i in range(6):
            v = flo + (fhi - flo) * i / 5
            y = pyf(v)
            c.create_line(x0, y, x1, y, fill=GRID)
            c.create_text(x0 - 8, y, text=f"{v:,.0f}", anchor="e", fill=SUB,
                          font=("Microsoft YaHei UI", 8))
        # 右轴（温度）
        for i in range(6):
            v = tlo + (thi - tlo) * i / 5
            y = pyt(v)
            c.create_text(x1 + 8, y, text=f"{v:.1f}", anchor="w", fill="#6E8C63",
                          font=("Microsoft YaHei UI", 8))
        # 时间刻度
        step = self.pick_step(span)
        t = t0
        while t <= t1:
            x = px(t)
            c.create_line(x, y0, x, y1, fill="#F3F4F6")
            c.create_text(x, y1 + 14, text=t.strftime("%H:%M:%S"), fill=SUB,
                          font=("Microsoft YaHei UI", 8))
            t += dt.timedelta(seconds=step)

        # 折线
        for cname, color in CH_COLORS.items():
            if not self.var_ch[cname].get():
                continue
            k = int(cname[-1]) - 1
            for key, ymap, width, stroke in (("f", pyf, 2, color), ("t", pyt, 1, CH_TEMP)):
                pts, prev = [], None
                for r in rows:
                    v = r[key][k]
                    if v is None or (key == "f" and v < MIN_FREQ):
                        prev = None
                        continue
                    if prev is not None and (r["ts"] - prev).total_seconds() > GAP_S:
                        pts.append(None)
                    pts.append((px(r["ts"]), ymap(v)))
                    prev = r["ts"]
                seg = []
                for p in pts + [None]:
                    if p is None:
                        if len(seg) > 1:
                            c.create_line(*[q for xy in seg for q in xy], fill=stroke,
                                          width=width, smooth=False)
                        seg = []
                    else:
                        seg.append(p)
                last_pt = next((p for p in reversed(pts) if p is not None), None)
                if key == "f" and last_pt:
                    lx, ly = last_pt
                    c.create_oval(lx - 3, ly - 3, lx + 3, ly + 3, fill=color, outline="")

        # 轴标题
        c.create_text(x0 - 8, y0 - 10, text="频率（计数）", anchor="sw", fill=INK,
                      font=("Microsoft YaHei UI", 9, "bold"))
        c.create_text(x1 + 8, y0 - 10, text="温度（℃）", anchor="se", fill="#6E8C63",
                      font=("Microsoft YaHei UI", 9, "bold"))
        c.create_text((x0 + x1) / 2, h - 12, text="时间", fill=SUB,
                      font=("Microsoft YaHei UI", 9))

        # 图例
        lx = x0 + 6
        for cname, color in CH_COLORS.items():
            if not self.var_ch[cname].get():
                continue
            c.create_line(lx, y0 - 32, lx + 18, y0 - 32, fill=color, width=2)
            c.create_text(lx + 22, y0 - 32, text=cname, anchor="w", fill=SUB,
                          font=("Microsoft YaHei UI", 8))
            lx += 56
        c.create_line(lx + 4, y0 - 32, lx + 18, y0 - 32, fill=CH_TEMP, width=1)
        c.create_text(lx + 22, y0 - 32, text="温度", anchor="w", fill=SUB,
                      font=("Microsoft YaHei UI", 8))

        # 悬浮读数
        hov = getattr(self, "_hover", None)
        if hov and x0 <= hov[0] <= x1:
            frac = (hov[0] - x0) / max(x1 - x0, 1)
            idx = min(len(rows) - 1, max(0, round(frac * (len(rows) - 1))))
            r = rows[idx]
            x = px(r["ts"])
            c.create_line(x, y0, x, y1, fill="#9CA3AF", dash=(4, 3))
            for cname, color in CH_COLORS.items():
                k = int(cname[-1]) - 1
                v = r["f"][k]
                if v is not None and v >= MIN_FREQ:
                    c.create_oval(x - 4, pyf(v) - 4, x + 4, pyf(v) + 4,
                                  outline=color, width=2, fill=CARD)
            lines = [f"{r['ts']:%m-%d %H:%M:%S}  {r['dev']}"]
            for cname in CH_COLORS:
                k = int(cname[-1]) - 1
                fv, tv = r["f"][k], r["t"][k]
                if fv is None and tv is None:
                    continue
                lines.append(f"{cname}   {fv if fv is not None else '—'} 计数   "
                             f"{tv if tv is not None else '—'} ℃")
            from tkinter import font as tkfont
            fnt = tkfont.Font(family="Microsoft YaHei UI", size=8, weight="bold")
            tw = max(fnt.measure(t) for t in lines) + 24
            th = 20 * len(lines) + 14
            bx = x + 12 if x + 12 + tw < x1 else x - 12 - tw
            c.create_rectangle(bx, y0 + 10, bx + tw, y0 + 10 + th,
                               fill="#FFFFFF", outline="#D1D5DB")
            for i, text in enumerate(lines):
                c.create_text(bx + 12, y0 + 22 + i * 20, text=text, anchor="w", fill=INK,
                              font=("Microsoft YaHei UI", 8, "bold" if i == 0 else "normal"))

    @staticmethod
    def nice_range(lo: float, hi: float, pad: float = 0.08):
        """把 [lo, hi] 撑成整齐的刻度区间。"""
        if hi <= lo:
            hi = lo + max(abs(lo) * 0.01, 1.0)
        span = hi - lo
        lo, hi = lo - span * pad, hi + span * pad
        span = hi - lo
        exp = math.floor(math.log10(span / 5)) if span > 0 else 0
        base = 10 ** exp
        for m in (1, 2, 2.5, 5, 10):
            step = base * m
            if span / step <= 6:
                break
        lo = math.floor(lo / step) * step
        hi = math.ceil(hi / step) * step
        return lo, hi

    @staticmethod
    def pick_step(span_s: float) -> int:
        for s in (5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200):
            if span_s / s <= 8:
                return s
        return 14400


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="COM4")
    ap.add_argument("--baud", type=int, default=38400)
    ap.add_argument("--demo", default="", help="回放已有 CSV，不占串口")
    args = ap.parse_args()

    stamp = dt.datetime.now().strftime("%Y%m%d")
    os.makedirs("数据", exist_ok=True)
    csv_path = os.path.join("数据", f"采集_{stamp}.csv")
    rec = Recorder(csv_path)

    # 先扫一遍已有文件，下拉框里就有历史设备
    devices = sorted({"0x0131", "0xAA31"})
    try:
        with open(csv_path, encoding="utf-8-sig") as fh:
            seen = {r["设备"] for r in csv.DictReader(fh) if r.get("设备")}
        if seen:
            devices = sorted(seen)
    except Exception:
        pass

    app = App(rec, devices, {"port": args.port, "baud": args.baud, "demo": args.demo})
    try:
        app.mainloop()
    finally:
        if app.worker:
            app.worker.stop_flag.set()
        rec.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
