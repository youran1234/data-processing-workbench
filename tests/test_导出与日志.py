# -*- coding: utf-8 -*-
"""v1.38 无头自检：类型筛选 / 高级导出（反导出原始报文）/ 历史日志加载 / 通道筛选。"""
import datetime as dt
import json
import os
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "src"))
os.chdir(HERE)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import 振弦数据库 as db
import eventlog

OK = 0


def check(name, cond, detail=""):
    global OK
    print(f"{'✓' if cond else '✗'} {name}" + (f"  [{detail}]" if detail else ""))
    if not cond:
        OK += 1


tmp = pathlib.Path(tempfile.mkdtemp())
conn = db.connect(tmp / "t.db")

# ---- 两块板、两种类型、各几条数据
conn.execute("INSERT INTO board(board_no, board_type, module, board_full, first_ts, last_ts, n_rows)"
             " VALUES ('04000000000001', 4, '04D917', '04000000000001', '2026-12-17 08:00:00.000', '2026-12-17 09:00:00.000', 2)")
conn.execute("INSERT INTO board(board_no, board_type, module, board_full, first_ts, last_ts, n_rows)"
             " VALUES ('09000000000001', 9, '04D917', '09000000000001', '2026-12-17 08:00:00.000', '2026-12-17 09:00:00.000', 2)")
b1, b2 = [r["id"] for r in conn.execute("SELECT id FROM board ORDER BY id")]
for i, ts in enumerate(("2026-12-17 08:01:00.000", "2026-12-17 08:02:00.000")):
    conn.execute("INSERT INTO sample_04(board_id, ts, freq_ch1, temp_ch1) VALUES (?,?,?,?)",
                 (b1, ts, 1000 + i, 20.5))
    conn.execute("INSERT INTO sample_09(board_id, ts, freq_ch1, temp_ch1) VALUES (?,?,?,?)",
                 (b2, ts, 2000 + i, 25.5))
conn.execute("INSERT INTO reply(recv_ts, board_no, type_code, cmd, cmd_name, payload_hex, summary, raw_hex)"
             " VALUES ('2026-12-17 08:05:00.000', '04000000000001', 4, 17, '读版本', '56 31 2E 30', '版本 V1.0',"
             " '53 54 41 52 54 00 19 02 04 D9 17 04 00 00 00 01 23 11 56 31 2E 30 00 0B 00 00 03')")
conn.commit()

# ---- 类型筛选
check("type_list", db.type_list(conn) == [4, 9], str(db.type_list(conn)))
check("boards(type=4)", db.boards(conn, type_code=4)["主板号"].tolist() == ["04000000000001"])
check("count(type=9)", db.count_samples(conn, None, None, None, type_code=9) == 2)
check("stats(type=4)", db.stats(conn, type_code=4)["rows"] == 2)
df = db.query(conn, None, None, None, type_code=9)
check("query(type=9) board col", set(df["主板号"]) == {"09000000000001"})

# ---- 通道 IS NOT NULL 筛选（ch 不给范围 = 只要该通道有读数）
df = db.query(conn, "04000000000001", None, None, ch="温度CH1(℃)")
check("ch-only IS NOT NULL", len(df) == 2, f"{len(df)}")

# ---- 反导出原始报文
out = tmp / "raw.txt"
r = db.export_raw_frames(conn, out, type_code=4)
lines = [l for l in out.read_text(encoding="utf-8").splitlines() if l.strip()]
check("export_raw counts", r["reply_frames"] == 1 and r["sample_frames"] == 1
      and r["total"] == 2 and len(lines) == 2, str(r))
bts = bytes.fromhex(lines[1].replace(" ", ""))
check("sample frame 155B/0x36", len(bts) == 155 and bts[18] == 0x36,
      f"len={len(bts)} cmd={bts[18]:02X}")
check("sample frame tail", bts[-5:] == bytes.fromhex("000B000003"))
check("sample frame head", bts[:5] == b"START")
# 两块板一起导 → 每板一帧
r2 = db.export_raw_frames(conn, out, type_code=None)
check("export_raw all boards", r2["sample_frames"] == 2, str(r2))

# ---- 历史日志加载
ev = eventlog.init(tmp / "log")
p = tmp / "log" / "events_20261217.jsonl"
p.write_text(json.dumps({"t": "2026-12-17 10:00:00", "cat": "sys", "level": "INFO",
                         "msg": "测试1", "info": {}}, ensure_ascii=False) + "\n"
              + "not-json\n"
              + json.dumps({"t": "2026-12-17 10:00:01", "cat": "db", "level": "DEBUG",
                            "msg": "测试2", "info": {}}, ensure_ascii=False) + "\n",
              encoding="utf-8")
days = ev.list_log_days()
check("list_log_days", len(days) == 1 and days[0][0] == "20261217", str(days))
rows = ev.load_day_file(days[0][1])
check("load_day_file skips bad line", len(rows) == 2, str(len(rows)))
check("load_day_file order", rows[0]["msg"] == "测试1")

print("=" * 44)
print("OK" if OK == 0 else f"FAIL {OK}")
sys.exit(0 if OK == 0 else 1)
