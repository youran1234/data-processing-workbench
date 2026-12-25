# -*- coding: utf-8 -*-
"""v1.44 无头自测：按类型数据库结构、完整主板号解析类型、项目树数据与导出导入。

运行：python test_分类型数据库.py
"""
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

import sqlite3

import e22_proto as proto
import 振弦数据库 as db

CHECKED = 0
FAIL = 0


def check(name: str, cond: bool, detail=None):
    global CHECKED, FAIL
    CHECKED += 1
    print(f"{'OK  ' if cond else 'FAIL'} {name}" + (f"  [{detail}]" if detail is not None else ""))
    if not cond:
        FAIL += 1


tmp = pathlib.Path(tempfile.mkdtemp(prefix="vw144_"))


def _payloads():
    """按协议文档/解析器构造每个已知类型的一条样例 payload。"""
    return {
        0x01: b"",
        0x02: bytes([0x80, 0x00, 0x00]),
        0x03: bytes([0x01, 0x20, 0x00, 0x80]),
        0x04: bytes(range(32)),
        0x05: bytes([0x00, 0x01, 0x00, 0x00, 0x02, 0x00, 0x00, 0x03, 0x00]),
        0x06: b"001.055\x9f",
        0x07: bytes([0x01, 0x2c]),
        0x08: bytes([0x00, 0x01, 0x02, 0x03, 0x04, 0x05]),
        0x09: bytes(range(32)),
        0x0A: bytes([0x00, 0x50, 0x40, 0x03, 0x80, 0xAD]),
        0x0B: bytes([0x00, 0xC8, 0x01, 0x2C, 0x1F, 0xFF]),
        0x0C: bytes([0x00, 0x60, 0x40, 0x00, 0x80, 0x00]),
    }


# 1) schema 覆盖与建表
conn = db.connect(tmp / "all.db")
tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
check("all 12 type tables created",
      all(db.type_schema(c).table in tables for c in range(1, 13)) and "sample_00" in tables,
      sorted(t for t in tables if t.startswith("sample_")))
check("schema covers all protocol types", set(db.SCHEMAS) - {0} == set(proto.SENSORS),
      sorted(set(db.SCHEMAS) - {0}) == sorted(proto.SENSORS))
check("no generic sample table after fresh connect", "sample" not in tables)

# 2) 每个类型：完整板号首字节决定类型，解析器字段落到对应列
payloads = _payloads()
for code, payload in payloads.items():
    full = f"{code:02X}000000000001"
    if code == 0x01:
        fields = {"原始值": "ABC"}
    else:
        fields = proto.parse_payload(full, payload)
    rec = {"ts": "2026-12-24 15:00:00.000", "fields": fields}
    r = db.upsert_records(conn, {full: [rec]}, src="v144",
                          fulls={full: full}, kinds={full: code})
    row = conn.execute("SELECT * FROM board WHERE board_full=?", (full,)).fetchone()
    schema = db.type_schema(code)
    data = conn.execute(f"SELECT * FROM {schema.table} WHERE board_id=?", (row["id"],)).fetchone()
    ok_cols = True
    detail = {}
    for f in schema.fields:
        val = data[f.key]
        # schema 字段必须存在；有解析值时数据库不能为空（09 全 0 是合法的 0）
        if f.label in fields and fields[f.label] is not None:
            expect = fields[f.label]
            if f.kind == "TEXT":
                ok = str(val) == str(expect)
            else:
                try:
                    ok = val is not None and abs(float(val) - float(expect)) < 1e-6
                except Exception:
                    ok = False
            if not ok:
                ok_cols = False
                detail[f"{f.label}:{val}!={expect}"] = 1
    check(f"type {code:02X} parsed fields stored in {schema.table}",
          ok_cols and int(row["board_type"]) == code and r["new"] == 1, detail or "ok")
    col_names = [r[1] for r in conn.execute(f"PRAGMA table_info({schema.table})")]
    check(f"type {code:02X} table schema fields match",
          all(f.key in col_names for f in schema.fields)
          and not (code != 0x04 and code != 0x09 and "freq_ch1" in col_names))

conn.close()

# 3) 查询动态列：06 只有激光位移、0C 只有三轴角度、04 保留 8 通道
conn = db.connect(tmp / "all.db")
q6 = db.query(conn, "06000000000001", type_code=6)
qc = db.query(conn, "0C000000000001", type_code=12)
q4 = db.query(conn, "04000000000001", type_code=4)
check("query 06 dynamic labels",
      "激光(m)" in q6.columns and "频率CH1" not in q6.columns and len(q6) == 1,
      list(q6.columns))
check("query 0C dynamic labels",
      {"滚转X(°)", "俯仰Y(°)", "航向Z(°)"} <= set(qc.columns)
      and "频率CH1" not in qc.columns and len(qc) == 1,
      list(qc.columns))
check("query 04 keeps 8 channel labels",
      {"频率CH1", "温度CH4(℃)"} <= set(q4.columns), list(q4.columns))
check("type filter by full board type",
      db.boards(conn, type_code=6)["主板号"].tolist() == ["06000000000001"]
      and db.boards(conn, type_code=12)["主板号"].tolist() == ["0C000000000001"])

# 4) 同时间戳多条实时读数按 seq 全部保留（非 04 类型）
full = "0C000000000002"
db.upsert_records(conn, {full: [
    {"ts": "2026-12-24 15:00:01.000", "fields": {"滚转X(°)": 1.1}},
    {"ts": "2026-12-24 15:00:01.000", "fields": {"滚转X(°)": 1.2}},
    {"ts": "2026-12-24 15:00:01.000", "fields": {"滚转X(°)": 1.3}},
]}, src="live", fulls={full: full}, keep_duplicates=True)
q = db.query(conn, full, type_code=12)
check("non-04 duplicate ts keeps seq 0..2",
      len(q) == 3 and list(q["滚转X(°)"]) == [1.1, 1.2, 1.3], len(q))

# 5) 导出/导入数据包保留多类型数据与序号
pkg = db.export_package(conn, tmp / "multi.pkg.zip", note="v144")
conn2 = db.connect(tmp / "roundtrip.db")
r = db.import_package(conn2, pkg["path"])
check("package roundtrip imports all boards",
      r["boards"] == 13 and r["new"] == r["total"], r)
n_by_type = {}
for code in range(1, 13):
    s = db.type_schema(code)
    n_by_type[code] = conn2.execute(f"SELECT COUNT(*) FROM {s.table}").fetchone()[0]
check("package roundtrip preserves per-type counts",
      n_by_type[6] == 1 and n_by_type[12] == 4 and all(v >= 1 for v in n_by_type.values()),
      n_by_type)
conn2.close()

# 6) 旧 sample 表迁移：04 固定列与 0C note JSON 均迁移且不丢数据
legacy_path = tmp / "legacy.db"
lc = sqlite3.connect(legacy_path)
lc.row_factory = sqlite3.Row
lc.executescript("""
CREATE TABLE board (
    id INTEGER PRIMARY KEY AUTOINCREMENT, board_no TEXT NOT NULL UNIQUE,
    board_type INTEGER, module TEXT, board_full TEXT, first_ts TEXT, last_ts TEXT,
    n_rows INTEGER DEFAULT 0, updated_at TEXT);
CREATE TABLE sample (
    id INTEGER PRIMARY KEY AUTOINCREMENT, board_id INTEGER NOT NULL, ts TEXT NOT NULL,
    f1 REAL, f2 REAL, f3 REAL, f4 REAL, t1 REAL, t2 REAL, t3 REAL, t4 REAL,
    note TEXT, src TEXT);
CREATE TABLE reply (
    id INTEGER PRIMARY KEY AUTOINCREMENT, recv_ts TEXT, board_no TEXT, board_full TEXT,
    module TEXT, type_code INTEGER, type_name TEXT, cmd INTEGER, cmd_name TEXT,
    payload_hex TEXT, summary TEXT, raw_hex TEXT, src TEXT, updated_at TEXT);
INSERT INTO board(id, board_no, board_type, module, board_full)
VALUES (1, '04000000000001', 4, '04D917', '04000000000001'),
       (2, '0C000000000001', 12, '0CD917', '0C000000000001');
INSERT INTO sample(board_id, ts, f1, f2, t1, note)
VALUES (1, '2026-12-24 10:00:00.000', 1000.5, 2000.5, 20.25, '');
INSERT INTO sample(board_id, ts, note)
VALUES (2, '2026-12-24 10:00:01.000', '{"滚转X(°)": 0.92, "俯仰Y(°)": 0.69, "航向Z(°)": -0.09}');
""")
lc.commit()
lc.close()
leg = db.connect(legacy_path)
lg_tables = {r[0] for r in leg.execute("SELECT name FROM sqlite_master WHERE type='table'")}
check("legacy sample dropped after migration", "sample" not in lg_tables, sorted(lg_tables))
row4 = leg.execute("SELECT f.freq_ch1, f.freq_ch2, f.temp_ch1 FROM sample_04 f").fetchone()
check("legacy 04 values migrated", row4 is not None and float(row4[0]) == 1000.5
      and float(row4[1]) == 2000.5 and float(row4[2]) == 20.25, tuple(row4) if row4 else None)
rowc = leg.execute("SELECT roll_deg, pitch_deg, yaw_deg FROM sample_0C").fetchone()
check("legacy 0C note JSON migrated",
      rowc is not None and abs(rowc[0] - 0.92) < 1e-6 and abs(rowc[1] - 0.69) < 1e-6
      and abs(rowc[2] + 0.09) < 1e-6, tuple(rowc) if rowc else None)
leg.close()

# 7) 监控台 CSV 导入（完整板号 + 数据 JSON）
csvp = tmp / "monitor.csv"
csvp.write_text(
    "设备,时间,类型,数据,完整板号\n"
    "06000000000001,2026-12-24 15:10:00.000,激光位移,\"{\"\"激光(m)\"\": 2.35, \"\"校验字节\"\": \"\"0xA6\"\"}\",06000000000001\n",
    encoding="utf-8-sig")
mc = db.connect(tmp / "monitor.db")
mr = db.import_monitor_csv(mc, csvp)
mq = db.query(mc, "06000000000001", type_code=6)
check("monitor CSV uses per-type schema",
      mr["new"] == 1 and len(mq) == 1 and abs(float(mq["激光(m)"].iloc[0]) - 2.35) < 1e-6
      and "0xA6" in str(mq["备注"].iloc[0]), mr)
mc.close()

# 8) merge_boards 同类型多板保留记录
mc = db.connect(tmp / "merge.db")
for bno, val in (("06000000000011", 1.1), ("06000000000012", 2.2)):
    db.upsert_records(mc, {bno: [{"ts": "2026-12-24 15:20:00.000",
                                 "fields": {"激光(m)": val}}]},
                      src="m", fulls={bno: bno})
res = db.merge_boards(mc, ["06000000000012"], "06000000000011")
qm = db.query(mc, "06000000000011", type_code=6)
check("merge_boards same type", res["moved"] == 1 and len(qm) == 2
      and sorted(round(float(v), 2) for v in qm["激光(m)"]) == [1.1, 2.2],
      (res, list(qm["激光(m)"])))
mc.close()
conn.close()

print(f"\nCHECKED={CHECKED}  FAIL={FAIL}")
sys.exit(0 if FAIL == 0 else 1)
