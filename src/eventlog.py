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
import re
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


_IMPORT_SUBDIR = "导入"
_LEGACY_LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.(\d+))?\s{2,}(\S+)\s+(.*)$")


def _parse_time_text(value: Any) -> dt.datetime | None:
    """把日志里的时间文本解析成带时区 datetime（无时区按本机时区）。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        t = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        t = None
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S",
                    "%Y/%m/%d %H:%M:%S.%f", "%Y/%m/%d %H:%M:%S"):
            try:
                t = dt.datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        if t is None:
            return None
    if t.tzinfo is None:
        t = t.astimezone()
    return t


def _event_key(rec: dict) -> tuple:
    """导入去重键：同一条事件（忽略序号/来源 ctx）。"""
    detail = rec.get("detail", "")
    try:
        detail_s = json.dumps(detail, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:                              # noqa: BLE001
        detail_s = str(detail)
    return (str(rec.get("time", "")), str(rec.get("level", "")),
            str(rec.get("category", "")), str(rec.get("event", "")),
            str(rec.get("message", "")), detail_s)


class EventLogger:
    def __init__(self, log_dir: str | os.PathLike, *, app_name: str = "数据处理工作台",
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
    @property
    def import_dir(self) -> Path:
        """导入的旧日志存放目录：<log_dir>/导入/。"""
        return self.log_dir / _IMPORT_SUBDIR

    def list_log_days(self) -> list[tuple[str, Path]]:
        """列出原有 events_YYYYMMDD.jsonl 和「导入」目录里的历史日志，升序返回 [(YYYYMMDD, 路径)]。"""
        days: list[tuple[str, Path]] = []
        try:
            for p in sorted(self.log_dir.glob("events_*.jsonl")):
                if p.is_file():
                    days.append((p.stem.split("_", 1)[-1], p))
            if self.import_dir.is_dir():
                for p in sorted(self.import_dir.glob("events_*.jsonl")):
                    if p.is_file():
                        days.append((p.stem.split("_", 1)[-1], p))
        except Exception:                          # noqa: BLE001
            pass
        return days

    @staticmethod
    def load_day_file(path: str | os.PathLike, limit: int = 20000) -> list[dict]:
        """读历史某天的 events_YYYYMMDD.jsonl，返回记录列表（超限取尾部）。"""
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

    # ------------------------------------------------------------ 导入旧日志（v1.39）
    @staticmethod
    def _legacy_raw_to_record(match: re.Match, source: str) -> dict | None:
        date_s, time_s, frac, kind, text = match.groups()
        ts = f"{date_s}T{time_s}" + (f".{frac}" if frac else "")
        t = _parse_time_text(ts)
        if t is None:
            return None
        kind_raw = kind.strip()
        k = kind_raw.lower()
        if k == "rx":
            level, category, event = "DEBUG", "serial", "serial.rx"
            message = f"RX {text[:160]}{'…' if len(text) > 160 else ''}"
            detail = text
        elif k == "tx":
            level, category, event = "DEBUG", "serial", "serial.tx"
            message = f"TX {text[:160]}{'…' if len(text) > 160 else ''}"
            detail = text
        elif k == "reply":
            level, category, event = "DEBUG", "reply", "reply.imported"
            message, detail = text, ""
        elif k == "info":
            level, category, event = "INFO", "app", "legacy.info"
            message, detail = text, ""
        elif k in ("warn", "warning"):
            level, category, event = "WARNING", "app", "legacy.warning"
            message, detail = text, ""
        elif k in ("err", "error"):
            level, category, event = "ERROR", "app", "legacy.error"
            message, detail = text, ""
        else:
            level, category, event = "INFO", "app", f"legacy.{k or 'line'}"
            message, detail = (f"{kind_raw} {text}".strip() if kind_raw else text), ""
        return {
            "time": t.isoformat(timespec="milliseconds"),
            "level": level, "category": category, "event": event,
            "message": message,
            "detail": detail if detail != "" else "",
            "ctx": {"imported": True, "source": source},
        }

    @staticmethod
    def _normalize_event_record(obj: dict, source: str) -> dict | None:
        if not isinstance(obj, dict):
            return None
        t = _parse_time_text(obj.get("time") or obj.get("t") or obj.get("timestamp"))
        if t is None:
            return None
        detail = obj.get("detail", obj.get("info", ""))
        ctx = obj.get("ctx") if isinstance(obj.get("ctx"), dict) else {}
        ctx = dict(ctx)
        ctx.setdefault("imported", True)
        ctx.setdefault("source", source)
        return {
            "time": t.isoformat(timespec="milliseconds"),
            "level": normalize_level(obj.get("level", "INFO")),
            "category": str(obj.get("category") or obj.get("cat") or "app"),
            "event": str(obj.get("event") or obj.get("name") or "event"),
            "message": str(obj.get("message") or obj.get("msg") or ""),
            "detail": _jsonable(detail) if detail != "" else "",
            "ctx": _jsonable(ctx),
        }

    @classmethod
    def _read_import_file(cls, path: Path) -> tuple[list[dict], int]:
        """解析一个旧日志/事件日志/事件包，返回 (记录列表, 无法解析行数)。"""
        suffix = path.suffix.lower()
        source = path.name
        if suffix == ".zip":
            with zipfile.ZipFile(path) as zf:
                members = [n for n in zf.namelist() if n.lower().endswith("events.jsonl")]
                if not members:
                    raise ValueError("事件包里没有 events.jsonl")
                text = zf.read(members[0]).decode("utf-8", errors="replace")
            mode = "jsonl"
        else:
            text = path.read_text(encoding="utf-8", errors="replace")
            first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
            mode = "jsonl" if (suffix == ".jsonl" or first.startswith("{")) else "raw"
        recs: list[dict] = []
        skipped = 0
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if mode == "jsonl":
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    skipped += 1
                    continue
                rec = cls._normalize_event_record(obj, source)
            else:
                m = _LEGACY_LINE_RE.match(raw_line.rstrip("\r\n"))
                rec = cls._legacy_raw_to_record(m, source) if m else None
            if rec is None:
                skipped += 1
                continue
            recs.append(rec)
        return recs, skipped

    def import_log_files(self, paths: Iterable[str | os.PathLike],
                         *, progress: Callable[[int, int, Path], None] | None = None) -> dict:
        """导入之前日志到 <log_dir>/导入/events_YYYYMMDD.jsonl（按事件去重、按天合并）。"""
        files: list[Path] = []
        seen_paths: set[Path] = set()
        for raw in paths:
            p = Path(raw)
            if p.is_dir():
                for pat in ("events_*.jsonl", "events.jsonl", "收发_*.log", "*.log"):
                    for q in sorted(p.glob(pat)):
                        if q.is_file():
                            rq = q.resolve()
                            if rq not in seen_paths:
                                seen_paths.add(rq)
                                files.append(q)
            elif p.is_file():
                rp = p.resolve()
                if rp not in seen_paths:
                    seen_paths.add(rp)
                    files.append(p)
        parsed: list[dict] = []
        errors: list[dict] = []
        skipped = 0
        for idx, f in enumerate(files, 1):
            try:
                recs, bad = self._read_import_file(f)
            except Exception as exc:               # noqa: BLE001
                errors.append({"file": str(f), "error": str(exc)})
            else:
                parsed.extend(recs)
                skipped += bad
            if progress:
                try:
                    progress(idx, len(files), f)
                except Exception:                  # noqa: BLE001
                    pass
        by_day: dict[str, list[dict]] = {}
        for rec in parsed:
            t = _parse_time_text(rec.get("time"))
            if t is None:
                skipped += 1
                continue
            by_day.setdefault(t.strftime("%Y%m%d"), []).append(rec)
        added_total = 0
        dup_total = 0
        days: dict[str, int] = {}
        target = self.import_dir
        target.mkdir(parents=True, exist_ok=True)
        epoch = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
        for day, new_recs in sorted(by_day.items()):
            out_file = target / f"events_{day}.jsonl"
            existing = [r for r in self.load_day_file(out_file, limit=0) if isinstance(r, dict)] \
                if out_file.is_file() else []
            keys = {_event_key(r) for r in existing}
            merged = list(existing)
            added = 0
            for rec in new_recs:
                k = _event_key(rec)
                if k in keys:
                    dup_total += 1
                    continue
                keys.add(k)
                merged.append(rec)
                added += 1
            days[day] = added
            if not added:
                continue
            merged.sort(key=lambda r: _parse_time_text(r.get("time")) or epoch)
            for i, rec in enumerate(merged, 1):
                rec["seq"] = i
            tmp_path = out_file.with_name(out_file.name + ".tmp")
            with open(tmp_path, "w", encoding="utf-8") as fh:
                for rec in merged:
                    fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            os.replace(tmp_path, out_file)
            added_total += added
        return {"files": len(files), "records": len(parsed), "added": added_total,
                "duplicate": dup_total, "skipped": skipped, "days": days,
                "errors": errors, "target": str(target)}


_GLOBAL: EventLogger | None = None


def init(log_dir: str | os.PathLike, *, app_name: str = "数据处理工作台",
         version: str = "", max_memory: int = 8000) -> EventLogger:
    global _GLOBAL
    _GLOBAL = EventLogger(log_dir, app_name=app_name, version=version, max_memory=max_memory)
    return _GLOBAL


def get_logger() -> EventLogger:
    global _GLOBAL
    if _GLOBAL is None:
        base = Path(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"))
        _GLOBAL = EventLogger(base / "数据处理工作台" / "事件日志")
    return _GLOBAL


def log(level: str, category: str, event: str, message: str, detail: Any = "", **ctx: Any) -> dict:
    return get_logger().log(level, category, event, message, detail, **ctx)
