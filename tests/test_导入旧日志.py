# -*- coding: utf-8 -*-
"""v1.39 无头自检：导入之前日志（旧版 收发_*.log / events_*.jsonl / 事件包 *.zip）。"""
import json
import os
import pathlib
import sys
import tempfile
import zipfile

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "src"))
os.chdir(HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import eventlog

OK = 0


def check(name, cond, detail=""):
    global OK
    print(f"{'✓' if cond else '✗'} {name}" + (f"  [{detail}]" if detail else ""))
    if not cond:
        OK += 1


tmp = pathlib.Path(tempfile.mkdtemp())
log_dir = tmp / "log"
ev = eventlog.init(log_dir)

# ---- 1) 旧版原始收发日志
raw_dir = tmp / "输出"
raw_dir.mkdir()
raw = raw_dir / "收发_20261204_155853.log"
raw.write_text(
    "2026-12-04 15:58:53.074943  info 自动落盘：收发_20261204_155853.log\n"
    "2026-12-04 15:58:56.039727  RX   53 54 41 52 54 00 03\n"
    "2026-12-04 15:58:57.000000  reply 回答 0x18 唤醒｜OK\n"
    "2026-12-04 15:58:58.500000  TX   06 01 18 02 06 01 18 00 00 00 00 00 01 18 00\n"
    "这一行不是日志格式\n",
    encoding="utf-8")
res = ev.import_log_files([raw])
check("raw files/records/added", res["files"] == 1 and res["records"] == 4
      and res["added"] == 4, str(res))
check("raw bad line skipped", res["skipped"] == 1, str(res["skipped"]))
check("raw day grouped", res["days"] == {"20261204": 4}, str(res["days"]))
imp = log_dir / "导入" / "events_20261204.jsonl"
check("raw written to 导入/", imp.is_file(), str(imp))
rows = eventlog.EventLogger.load_day_file(imp)
check("raw rows count", len(rows) == 4, str(len(rows)))
by_ev = {r["event"]: r for r in rows}
check("raw RX event", by_ev.get("serial.rx", {}).get("category") == "serial"
      and by_ev["serial.rx"]["detail"] == "53 54 41 52 54 00 03"
      and by_ev["serial.rx"]["level"] == "DEBUG", str(by_ev.get("serial.rx")))
check("raw reply event", by_ev.get("reply.imported", {}).get("category") == "reply"
      and "回答 0x18" in by_ev["reply.imported"]["message"])
check("raw info event", by_ev.get("legacy.info", {}).get("level") == "INFO"
      and "自动落盘" in by_ev["legacy.info"]["message"])
check("raw time has tz", rows[0]["time"].endswith("+08:00"), rows[0]["time"])
check("raw seq unique 1..4", [r.get("seq") for r in rows] == [1, 2, 3, 4],
      str([r.get("seq") for r in rows]))
check("raw ctx imported/source", rows[0]["ctx"].get("imported") is True
      and rows[0]["ctx"].get("source") == raw.name, str(rows[0]["ctx"]))

# ---- 2) 重复导入不产生重复
res2 = ev.import_log_files([raw])
check("reimport dedup", res2["added"] == 0 and res2["duplicate"] == 4,
      f"added={res2['added']} dup={res2['duplicate']}")

# ---- 3) 旧事件 jsonl（别名字段 + 重复 seq + 同日合并）
other = tmp / "old_events"
other.mkdir()
a = other / "events_20261217.jsonl"
a.write_text(
    json.dumps({"seq": 1, "t": "2026-12-17 10:00:00", "cat": "sys",
                "level": "INFO", "msg": "测试1", "info": {}}, ensure_ascii=False) + "\n"
    + "not-json\n"
    + json.dumps({"seq": 1, "t": "2026-12-17 10:00:02", "cat": "db",
                  "level": "debug", "msg": "测试2", "info": {"k": 1}}, ensure_ascii=False) + "\n",
    encoding="utf-8")
b = other / "events_20261217_b.jsonl"
b.write_text(
    json.dumps({"time": "2026-12-17T10:00:01+08:00", "category": "app", "level": "WARN",
                "event": "app.warn", "message": "测试3", "detail": {"x": 2},
                "ctx": {"dev": "0001"}}, ensure_ascii=False) + "\n"
    + json.dumps({"seq": 1, "t": "2026-12-17 10:00:00", "cat": "sys",
                  "level": "INFO", "msg": "测试1", "info": {}}, ensure_ascii=False) + "\n",
    encoding="utf-8")
res3 = ev.import_log_files([a, b])
check("jsonl added/dedup", res3["records"] == 4 and res3["added"] == 3
      and res3["duplicate"] == 1, str(res3))
rows3 = eventlog.EventLogger.load_day_file(log_dir / "导入" / "events_20261217.jsonl")
check("jsonl merged by time", [r["message"] for r in rows3] == ["测试1", "测试3", "测试2"],
      str([r["message"] for r in rows3]))
check("jsonl seq unique", [r["seq"] for r in rows3] == [1, 2, 3], str([r["seq"] for r in rows3]))
check("jsonl WARN normalized", rows3[1]["level"] == "WARNING", rows3[1]["level"])

# ---- 4) 事件包 zip
zp = tmp / "事件包_20261216_104122.zip"
bundle_recs = [
    {"seq": 1, "time": "2026-12-16T10:41:22.986+08:00", "level": "INFO", "category": "app",
     "event": "app.started", "message": "启动", "detail": {"frozen": True}, "ctx": {}},
    {"seq": 2, "time": "2026-12-16T10:41:54.996+08:00", "level": "INFO", "category": "serial",
     "event": "serial.connect_requested", "message": "开始连接串口", "detail": {}, "ctx": {}},
]
with zipfile.ZipFile(zp, "w") as zf:
    zf.writestr("events.jsonl", "\n".join(json.dumps(r, ensure_ascii=False) for r in bundle_recs) + "\n")
    zf.writestr("events_readable.txt", "x")
res4 = ev.import_log_files([zp])
check("zip bundle import", res4["added"] == 2 and res4["days"] == {"20261216": 2}, str(res4))

# ---- 5) 坏 zip / 缺 events.jsonl 不崩
bad_zip = tmp / "坏包.zip"
with zipfile.ZipFile(bad_zip, "w") as zf:
    zf.writestr("其他.txt", "x")
res5 = ev.import_log_files([bad_zip])
check("bad zip recorded error", res5["added"] == 0 and len(res5["errors"]) == 1, str(res5["errors"]))

# ---- 6) 目录导入 + list_log_days 包含导入目录
res6 = ev.import_log_files([raw_dir])
check("dir import dedup", res6["files"] == 1 and res6["added"] == 0, str(res6))
native_day = log_dir / "events_20261218.jsonl"
native_day.write_text(json.dumps({"time": "2026-12-18T08:00:00+08:00", "level": "INFO",
                                  "category": "app", "event": "app.started",
                                  "message": "x", "detail": {}, "ctx": {}}, ensure_ascii=False) + "\n",
                      encoding="utf-8")
days = ev.list_log_days()
names = [p.name for _d, p in days]
check("list_log_days native+import", "events_20261218.jsonl" in names
      and "events_20261204.jsonl" in names and "events_20261217.jsonl" in names, str(names))

# ---- 7) 导入后重设序号也不影响按时间排序
check("imported sorted asc", [r["time"] for r in rows3] == sorted(r["time"] for r in rows3))

print("=" * 44)
print("OK" if OK == 0 else f"FAIL {OK}")
sys.exit(0 if OK == 0 else 1)
