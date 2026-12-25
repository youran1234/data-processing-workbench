# -*- coding: utf-8 -*-
"""v1.43 无头自测：同一板同一设备时间戳的多条样本不再被数据库去重吞掉。"""
import json
import os
import pathlib
import sqlite3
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

import 采集监控台 as mon
import 振弦数据库 as db

FAIL = 0
CHECKED = 0


def check(name, cond, detail=""):
    global FAIL, CHECKED
    CHECKED += 1
    print(("OK   " if cond else "FAIL ") + name + (("  [" + str(detail) + "]") if detail else ""))
    if not cond:
        FAIL += 1


BOARD = "0C0000000001A8"
MODULE = "0CA819"


def sample_payload(ts="2026-12-24 10:36:02.310"):
    return [
        (ts, None, None, None, None, None, None, None, None,
         json.dumps({"滚转X(°)": 0.92, "俯仰Y(°)": 0.69, "航向Z(°)": -0.04}, ensure_ascii=False)),
        (ts, None, None, None, None, None, None, None, None,
         json.dumps({"滚转X(°)": 0.92, "俯仰Y(°)": 0.71, "航向Z(°)": -0.05}, ensure_ascii=False)),
        (ts, None, None, None, None, None, None, None, None,
         json.dumps({"滚转X(°)": 0.92, "俯仰Y(°)": 0.74, "航向Z(°)": -0.07}, ensure_ascii=False)),
    ]


tmp = pathlib.Path(tempfile.mkdtemp(prefix="vw143_"))
try:
    # 1) 新库主键包含 seq
    p1 = tmp / "new.db"
    c = db.connect(p1)
    info = c.execute("PRAGMA table_info(sample_0C)").fetchall()
    pk = [r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5])]
    check("sample PK is board_id+ts+seq", pk == ["board_id", "ts", "seq"], pk)
    c.close()

    # 2) 实时 Recorder：同一时间戳 3 条 + 另一时间戳 3 条，全部入库
    live_db = tmp / "live.db"
    csvp = tmp / "live.csv"
    rec = mon.Recorder(str(csvp), db_path=str(live_db))
    ts1 = "2026-12-24 10:36:02.310"
    ts2 = "2026-12-24 10:36:07.480"
    for ts, vals in (
            (ts1, [(0.92, 0.69, -0.04), (0.92, 0.71, -0.05), (0.92, 0.74, -0.07)]),
            (ts2, [(0.84, 0.69, -0.04), (0.84, 0.72, -0.05), (0.84, 0.74, -0.07)])):
        for x, y, z in vals:
            rec.add({
                "dev": "01A8", "dev_full": BOARD, "mod": MODULE,
                "ts": __import__("datetime").datetime.strptime(ts, "%Y-%m-%d %H:%M:%S.%f"),
                "f": [None] * 4, "t": [None] * 4, "type_code": 12, "type_name": "倾角",
                "values": {"滚转X(°)": x, "俯仰Y(°)": y, "航向Z(°)": z},
            })
    rec.close()
    c = db.connect(live_db)
    rows = c.execute("SELECT ts, seq, note FROM sample_0C ORDER BY ts, seq").fetchall()
    check("Recorder keeps all 6 samples with same ts", len(rows) == 6, len(rows))
    check("seq allocated 0,1,2 per timestamp",
          [(r["ts"], r["seq"]) for r in rows] ==
          [(ts1, 0), (ts1, 1), (ts1, 2), (ts2, 0), (ts2, 1), (ts2, 2)],
          [(r["ts"], r["seq"]) for r in rows])
    n_distinct = c.execute(
        "SELECT COUNT(DISTINCT CAST(pitch_deg AS TEXT) || '/' || CAST(yaw_deg AS TEXT)) "
        "FROM sample_0C WHERE ts=?", (ts1,)).fetchone()[0]
    check("values preserved distinct", n_distinct == 3, n_distinct)
    q = db.query(c, board=BOARD)
    check("query returns 6 rows in seq order", len(q) == 6, len(q))
    c.close()

    # 3) 幂等导入：同一批数据导入两次只保留 3 条，不翻倍
    p3 = tmp / "dedupe.db"
    c = db.connect(p3)
    args = dict(src="CSV", fulls={BOARD: BOARD}, modules={BOARD: MODULE})
    r1 = db.upsert_rows(c, {BOARD: sample_payload(ts1)}, **args)
    r2 = db.upsert_rows(c, {BOARD: sample_payload(ts1)}, **args)
    n = c.execute("SELECT COUNT(*) FROM sample_0C").fetchone()[0]
    check("same import twice dedupes", r1["new"] == 3 and r2["new"] == 0 and n == 3,
          (r1, r2, n))
    r3 = db.upsert_rows(c, {BOARD: sample_payload(ts1)}, keep_duplicates=True, **args)
    n = c.execute("SELECT COUNT(*) FROM sample_0C").fetchone()[0]
    check("live append after import adds seq 3,4,5", r3["new"] == 3 and n == 6, (r3, n))
    c.close()

    # 4) 老库自动升级：旧 schema (board_id, ts) -> 新 schema，旧数据 seq=0
    oldp = tmp / "old.db"
    oc = sqlite3.connect(str(oldp))
    oc.executescript("""
        CREATE TABLE board (id INTEGER PRIMARY KEY, board_no TEXT NOT NULL UNIQUE,
            board_type INTEGER, module TEXT, first_ts TEXT, last_ts TEXT,
            n_rows INTEGER NOT NULL DEFAULT 0, updated_at TEXT, board_full TEXT);
        CREATE TABLE sample (board_id INTEGER NOT NULL, ts TEXT NOT NULL,
            f1 REAL, f2 REAL, f3 REAL, f4 REAL, t1 REAL, t2 REAL, t3 REAL, t4 REAL,
            note TEXT, src TEXT, PRIMARY KEY (board_id, ts));
        CREATE INDEX idx_sample_ts ON sample(ts);
        INSERT INTO board(id, board_no, board_type, module, first_ts, last_ts, n_rows, updated_at, board_full)
            VALUES (1, '0C0000000001A8', 12, '0CA819', '2026-12-24 10:36:02.310',
                    '2026-12-24 10:36:07.480', 2, '2026-12-24 10:36:13', '0C0000000001A8');
        INSERT INTO sample(board_id, ts, note, src)
            VALUES (1, '2026-12-24 10:36:02.310', '{"a":1}', '串口实时'),
                   (1, '2026-12-24 10:36:07.480', '{"a":2}', '串口实时');
    """)
    oc.commit()
    oc.close()
    c = db.connect(oldp)
    info = c.execute("PRAGMA table_info(sample_0C)").fetchall()
    pk = [r[1] for r in sorted((r for r in info if r[5]), key=lambda r: r[5])]
    got = c.execute("SELECT ts, seq, note FROM sample_0C ORDER BY ts").fetchall()
    check("old DB migrated to new PK", pk == ["board_id", "ts", "seq"], pk)
    check("old 2 rows kept with seq=0",
          len(got) == 2 and [r["seq"] for r in got] == [0, 0]
          and got[0]["note"] == '{"a":1}', [dict(r) for r in got])
    r = db.upsert_rows(c, {BOARD: sample_payload(ts1)}, keep_duplicates=True,
                       src="串口实时", fulls={BOARD: BOARD}, modules={BOARD: MODULE})
    n = c.execute("SELECT COUNT(*) FROM sample_0C").fetchone()[0]
    check("old DB accepts duplicate timestamp after migration", r["new"] == 3 and n == 5, (r, n))
    check("no leftover migration table",
          c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='_sample_old_v43'").fetchone()[0] == 0)
    c.close()

    # 5) merge_boards 保留不同 seq，只丢弃同 (ts, seq)
    p5 = tmp / "merge.db"
    c = db.connect(p5)
    db.upsert_rows(c, {"A": sample_payload(ts1)}, keep_duplicates=True,
                   fulls={"A": BOARD}, modules={"A": MODULE})
    db.upsert_rows(c, {"B": sample_payload(ts1)}, keep_duplicates=True,
                   fulls={"B": BOARD}, modules={"B": MODULE})
    m = db.merge_boards(c, ["B"], "A")
    n = c.execute("SELECT COUNT(*) FROM sample_0C s JOIN board b ON b.id=s.board_id WHERE b.board_no='A'").fetchone()[0]
    check("merge keeps seq 0,1,2 not 1 per ts", n == 3, (m, n))
    c.close()

    # 6) 数据包导出/导入保留重复时间戳
    p6 = tmp / "pack.db"
    c = db.connect(p6)
    db.upsert_rows(c, {BOARD: sample_payload(ts1)}, keep_duplicates=True,
                   src="串口实时", fulls={BOARD: BOARD}, modules={BOARD: MODULE})
    zp = tmp / "pack.vwpkg.zip"
    db.export_package(c, zp, note="v143")
    c.close()
    p6b = tmp / "pack_import.db"
    cb = db.connect(p6b)
    r = db.import_package(cb, zp)
    n = cb.execute("SELECT COUNT(*) FROM sample_0C").fetchone()[0]
    check("package roundtrip keeps 3 same-ts rows", r["new"] == 3 and n == 3, (r, n))
    cb.close()

    # 7) 旧数据包（sample 没有 seq 列）仍可导入
    oldpkg_db = tmp / "oldpkg.db"
    oc = sqlite3.connect(str(oldpkg_db))
    oc.executescript("""
        CREATE TABLE board (id INTEGER PRIMARY KEY, board_no TEXT NOT NULL UNIQUE,
            board_type INTEGER, module TEXT, first_ts TEXT, last_ts TEXT,
            n_rows INTEGER NOT NULL DEFAULT 0, updated_at TEXT, board_full TEXT);
        CREATE TABLE sample (board_id INTEGER NOT NULL, ts TEXT NOT NULL,
            f1 REAL, f2 REAL, f3 REAL, f4 REAL, t1 REAL, t2 REAL, t3 REAL, t4 REAL,
            note TEXT, src TEXT, PRIMARY KEY (board_id, ts));
        INSERT INTO board(id, board_no, board_type, module, n_rows, board_full)
            VALUES (1, '0C0000000001A8', 12, '0CA819', 1, '0C0000000001A8');
        INSERT INTO sample(board_id, ts, note, src)
            VALUES (1, '2026-12-24 10:36:02.310', '{"old":1}', '旧包');
    """)
    oc.commit()
    oc.close()
    oldzip = tmp / "oldpkg.zip"
    with zipfile.ZipFile(oldzip, "w") as zf:
        zf.write(oldpkg_db, db.PACKAGE_DB)
        zf.writestr(db.PACKAGE_MANIFEST, json.dumps({"app": "数据处理工作台", "format": 1}))
    p7 = tmp / "oldpkg_target.db"
    c7 = db.connect(p7)
    r = db.import_package(c7, oldzip)
    rows = c7.execute("SELECT ts, seq, note FROM sample_0C").fetchall()
    check("old package (no seq) imports as seq=0",
          r["new"] == 1 and len(rows) == 1 and rows[0]["seq"] == 0, (r, [dict(x) for x in rows]))
    c7.close()
finally:
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

print(f"\nCHECKED={CHECKED}  FAIL={FAIL}")
if FAIL:
    sys.exit(1)
print("v1.43 自测全部通过")
