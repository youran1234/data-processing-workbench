# -*- coding: utf-8 -*-
"""分级事件日志：线程安全落盘 + 内存缓存 + 诊断包导出。

日志文件按天存放在 <数据目录>/事件日志/events_YYYYMMDD.jsonl，一行一个 JSON 对象：
    time      ISO 时间（含毫秒和时区）
    seq       进程内递增序号
    level     DEBUG / INFO / WARNING / ERROR / CRITICAL
    category  模块类别，如 serial / decode / db / parse / ai / app
    event     事件码，如 serial.open_failed / frame.time_invalid
    message   一句话说明（界面和纯文本里显示这句）
    detail    附加信息（dict 或字符串，原样保留）
    ctx       其他上下文字段（设备、端口、字节等）

导出的诊断包是一个 zip，包含：
    events.jsonl       原始事件（按级别筛选后，供程序或人读）
    events_readable.txt 纯文本版（可直接粘贴发给 AI）
    system.json        运行环境
    context.json       调用方给的现场状态（串口、设备、库统计等，已去掉 API Key）
    raw_tail.log       最近收发原始日志的尾部（TX/RX 十六进制）
"""
from __future__ import annotations

import datetime as dt
import json
import os
import platform
import sys
import threading
import traceback
import zipfile
from collections import deque
from pathlib import Path
from typing import Any, Callable, Iterable

LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
LEVEL_NUM = {name: i * 10 for i, name in enumerate(LEVELS)}
LEVEL_COLORS = {
    "DEBUG": "#6B7280",
    "INFO": "#1F4E78",
    "WARNING": "#B45309",
    "ERROR": "#DC2626",
    "CRITICAL": "#7F1D1D",
}


def normalize_level(level: str | int) -> str:
    if isinstance(level, int):
        for name in reversed(LEVELS):
            if level >= LEVEL_NUM[name]:
                return name
        return "DEBUG"
    text = str(level or "INFO").strip().upper()
    aliases = {"WARN": "WARNING", "ERR": "ERROR", "FATAL": "CRITICAL", "INFORMATION": "INFO"}
    text = aliases.get(text, text)
    return text if text in LEVELS else "INFO"


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, bytes):
        return value.hex(" ").upper()
    if isinstance(value, (int, float, str, bool)) or value is None:
        return value
    return str(value)


def redact(obj: Any) -> Any:
    """去掉疑似密钥字段（API Key / token / password）。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(t in kl for t in ("api_key", "apikey", "key", "token", "password", "secret")):
                out[k] = "***" if v else ""
            else:
                out[k] = redact(v)
        return out
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


class EventLogger:
    def __init__(self, log_dir: str | os.PathLike, *, app_name: str = "振弦工作台",
                 version: str = "", max_memory: int = 8000):
        self.log_dir = Path(log_dir)
        self.app_name = app_name
        self.version = version
        self.max_memory = max_memory
        self._lock = threading.RLock()
        self._buffer: deque[dict] = deque(maxlen=max_memory)
        self._seq = 0
        self._subs: list[Callable[[dict], None]] = []
        self._write_error = ""
        try:
            self.log_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:                  # noqa: BLE001
            self._write_error = f"日志目录建不了：{exc}"

    # ------------------------------------------------------------ 写事件
    def log(self, level: str, category: str, event: str, message: str,
            detail: Any = "", **ctx: Any) -> dict:
        lvl = normalize_level(level)
        now = dt.datetime.now().astimezone()
        clean_ctx = redact({k: v for k, v in ctx.items() if v is not None and v != ""})
        rec_loc = {
            "time": now.isoformat(timespec="milliseconds"),
            "level": lvl,
            "category": str(category or "app"),
            "event": str(event or "event"),
            "message": str(message or ""),
            "detail": _jsonable(detail) if detail != "" else "",
            "ctx": _jsonable(clean_ctx),
        }
        with self._lock:
            self._seq += 1
            rec = {"seq": self._seq, **rec_loc}
            self._buffer.append(rec)
            self._append_disk(now, rec)
            subs = list(self._subs)
        for cb in subs:
            try:
                cb(rec)
            except Exception:                     # noqa: BLE001
                pass
        return rec

    def _append_disk(self, now: dt.datetime, rec: dict) -> None:
        if self._write_error:
            return
        path = self.log_dir / f"events_{now:%Y%m%d}.jsonl"
        try:
            line = json.dumps(rec, ensure_ascii=False, default=str)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception as exc:                  # noqa: BLE001
            self._write_error = f"写日志失败：{exc}"

    def debug(self, category: str, event: str, message: str, detail: Any = "", **ctx: Any) -> dict:
        return self.log("DEBUG", category, event, message, detail, **ctx)

    def info(self, category: str, event: str, message: str, detail: Any = "", **ctx: Any) -> dict:
        return self.log("INFO", category, event, message, detail, **ctx)

    def warning(self, category: str, event: str, message: str, detail: Any = "", **ctx: Any) -> dict:
        return self.log("WARNING", category, event, message, detail, **ctx)

    def error(self, category: str, event: str, message: str, detail: Any = "", **ctx: Any) -> dict:
        return self.log("ERROR", category, event, message, detail, **ctx)

    def critical(self, category: str, event: str, message: str, detail: Any = "", **ctx: Any) -> dict:
        return self.log("CRITICAL", category, event, message, detail, **ctx)

    # ------------------------------------------------------------ 订阅 / 查询
    def subscribe(self, callback: Callable[[dict], None]) -> None:
        with self._lock:
            self._subs.append(callback)

    def unsubscribe(self, callback: Callable[[dict], None]) -> None:
        with self._lock:
            if callback in self._subs:
                self._subs.remove(callback)

    def snapshot(self) -> list[dict]:
        with self._lock:
            return list(self._buffer)

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    @property
    def write_error(self) -> str:
        return self._write_error

    @staticmethod
    def filter_events(events: Iterable[dict], *, min_level: str = "DEBUG",
                      levels: Iterable[str] | None = None, category: str = "",
                      search: str = "", since_seq: int = 0) -> list[dict]:
        min_lvl = normalize_level(min_level)
        min_num = LEVEL_NUM[min_lvl]
        level_set = {normalize_level(x) for x in levels} if levels else None
        cat = (category or "").strip()
        q = (search or "").strip().lower()
        out = []
        for rec in events:
            if int(rec.get("seq") or 0) <= since_seq:
                continue
            lvl = normalize_level(rec.get("level", "INFO"))
            if level_set is not None:
                if lvl not in level_set:
                    continue
            elif LEVEL_NUM[lvl] < min_num:
                continue
            if cat and rec.get("category") != cat:
                continue
            if q:
                hay = json.dumps(rec, ensure_ascii=False).lower()
                if q not in hay:
                    continue
            out.append(rec)
        return out

    def recent(self, limit: int = 1000, **filters: Any) -> list[dict]:
        recs = self.filter_events(self.snapshot(), **filters)
        return recs[-limit:] if limit and len(recs) > limit else recs

    # ------------------------------------------------------------ 导出
    @staticmethod
    def format_record(rec: dict) -> str:
        ctx = rec.get("ctx") or {}
        ctx_txt = ""
        if ctx:
            ctx_txt = "  " + " ".join(f"{k}={v}" for k, v in ctx.items())
        detail = rec.get("detail")
        detail_txt = ""
        if detail not in ("", None):
            if isinstance(detail, (dict, list)):
                detail_txt = "\n      详情: " + json.dumps(detail, ensure_ascii=False)
            else:
                txt = str(detail)
                if "\n" in txt:
                    detail_txt = "\n      " + "\n      ".join(txt.splitlines())
                else:
                    detail_txt = "\n      详情: " + txt
        return (f"[{rec.get('time', '')}] {rec.get('level', ''):<8} "
                f"[{rec.get('category', '')}] {rec.get('event', '')}: "
                f"{rec.get('message', '')}{ctx_txt}{detail_txt}")

    @classmethod
    def to_text(cls, events: Iterable[dict]) -> str:
        return "\n".join(cls.format_record(r) for r in events)

    def export_text(self, path: str | os.PathLike, events: Iterable[dict]) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(self.to_text(events) + "\n", encoding="utf-8")
        return p

    def system_info(self) -> dict:
        return {
            "app": self.app_name,
            "version": self.version,
            "time": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "platform": platform.platform(),
            "python": sys.version,
            "executable": sys.executable,
            "frozen": bool(getattr(sys, "frozen", False)),
            "cwd": os.getcwd(),
            "log_dir": str(self.log_dir),
            "write_error": self._write_error,
        }

    def export_bundle(self, path: str | os.PathLike, *, context: dict | None = None,
                      raw_logs: Iterable[str | os.PathLike] = (),
                      min_level: str = "DEBUG", raw_tail_lines: int = 400,
                      max_events: int = 5000) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        events = self.recent(limit=max_events, min_level=min_level)
        ctx = redact(context or {})
        with zipfile.ZipFile(p, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("events.jsonl",
                        "\n".join(json.dumps(r, ensure_ascii=False, default=str) for r in events) + "\n")
            zf.writestr("events_readable.txt", self.to_text(events) + "\n")
            zf.writestr("system.json", json.dumps(self.system_info(), ensure_ascii=False, indent=2))
            zf.writestr("context.json", json.dumps(ctx, ensure_ascii=False, indent=2, default=str))
            raw_parts = []
            for raw in raw_logs:
                rp = Path(raw)
                if not rp.is_file():
                    continue
                try:
                    lines = rp.read_text(encoding="utf-8", errors="replace").splitlines()
                    tail = lines[-raw_tail_lines:]
                    raw_parts.append(f"===== {rp.name}（共 {len(lines)} 行，取最后 {len(tail)} 行）=====\n"
                                     + "\n".join(tail))
                except Exception as exc:          # noqa: BLE001
                    raw_parts.append(f"===== {rp.name} 读取失败：{exc} =====")
            if raw_parts:
                zf.writestr("raw_tail.log", "\n\n".join(raw_parts) + "\n")
        return p


    # ------------------------------------------------------------ 历史日志（v1.38）
    def list_log_days(self) -> list[tuple[str, Path]]:
        """列出日志目录里已有的 events_YYYYMMDD.jsonl，升序返回 [(YYYYMMDD, 路径)]。"""
        days: list[tuple[str, Path]] = []
        try:
            for p in sorted(self.log_dir.glob("events_*.jsonl")):
                if p.is_file():
                    days.append((p.stem.split("_", 1)[-1], p))
        except Exception:                          # noqa: BLE001
            pass
        return days

    @staticmethod
    def load_day_file(path: str | os.PathLike, limit: int = 20000) -> list[dict]:
        """读历史某天的 events_YYYYMMDD.jsonl，返回记录列表（时间升序，超限取尾部）。"""
        recs: list[dict] = []
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        recs.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except OSError:
            return []
        if limit and len(recs) > limit:
            recs = recs[-limit:]
        return recs


_GLOBAL: EventLogger | None = None


def init(log_dir: str | os.PathLike, *, app_name: str = "振弦工作台",
         version: str = "", max_memory: int = 8000) -> EventLogger:
    global _GLOBAL
    _GLOBAL = EventLogger(log_dir, app_name=app_name, version=version, max_memory=max_memory)
    return _GLOBAL


def get_logger() -> EventLogger:
    global _GLOBAL
    if _GLOBAL is None:
        base = Path(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"))
        _GLOBAL = EventLogger(base / "振弦工作台" / "事件日志")
    return _GLOBAL


def log(level: str, category: str, event: str, message: str, detail: Any = "", **ctx: Any) -> dict:
    return get_logger().log(level, category, event, message, detail, **ctx)
