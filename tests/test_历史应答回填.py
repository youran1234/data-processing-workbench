# -*- coding: utf-8 -*-
"""v1.46 历史应答回填自测：旧版 0C 同时间戳只留首条时，从 reply 补齐缺失读数。"""
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import e22_proto as ep
import 振弦数据库 as db

CHECKED = 0


def check(ok, msg, detail=None):
    global CHECKED
    CHECKED += 1
    print(("OK   " if ok else "FAIL ") + msg + ("  [" + str(detail) + "]" if detail is not None else ""))
    if not ok:
        raise AssertionError(msg + f": {detail}")


def bcd(v):
    return ((v // 10) << 4) | (v % 10)


def ts_bytes(ms=0, sec=0, minute=0, hour=10, dow=1, day=24, month=12, year=26):
    return bytes([bcd(x) for x in (ms, sec, minute, hour, dow, day, month, year)])


def frame(full, payload, module="0C0720"):
    body = b"\x02" + bytes.fromhex(module) + bytes.fromhex(full) + b"\x0a" + payload + b"\x00" * 4 + b"\x03"
    return b"START" + b"\x00" + bytes([len(body)]) + body


def tilt(roll, pitch, yaw):
    return b"".join((x & 0xFFFF).to_bytes(2, "big") for x in (roll, pitch, yaw))


def make_reply(full, payload, recv_ts):
    raw = frame(full, payload)
    rep = ep.parse_reply(raw)
    rep["recv_time"] = recv_ts
    return rep, raw


def insert_existing(c, bid, rec):
    s = db.type_schema(0x0C)
    clean, note = db._clean_backfill_record(0x0C, rec)
    cols = ["board_id", "ts", "seq"] + [f.key for f in s.fields] + ["note", "src"]
    c.execute(f"INSERT INTO {s.table}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
              [bid, rec["ts"], 0] + list(clean) + [note, "串口实时"])


def test_backfill():
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "legacy_v146.db"
        c = sqlite3.connect(path)
        c.row_factory = sqlite3.Row
        c.executescript(db.SCHEMA)
        c.execute("DROP TABLE meta")  # 模拟没有回填标记的旧库
        db._create_type_tables(c)
        boards = [
            (1, "0001", 12, "0C000000000001"),
            (2, "0002", 12, "0C000000000002"),
            (3, "0003", 12, "0C000000000003"),
            (4, "0004", 12, "0C000000000004"),
        ]
        for bid, short, code, full in boards:
            c.execute("INSERT INTO board(id,board_no,board_type,module,board_full,n_rows,updated_at) VALUES (?,?,?,?,?,?,?)",
                      (bid, short, code, "0C0720", full, 0, "2026-12-24 10:00:00"))
        t1 = ts_bytes(ms=0, sec=0, minute=0, hour=10)
        t2 = ts_bytes(ms=0, sec=5, minute=0, hour=10)
        t3 = ts_bytes(ms=0, sec=0, minute=0, hour=11)
        angle_a = tilt(0x005A, 0x003A, 0xFFFC)
        angle_b = tilt(0x005A, 0x003C, 0xFFFB)
        angle_c = tilt(0x005A, 0x003F, 0xFFF9)
        # 板1：两组时间戳，每组3条应答，旧库每组只留首条
        p1 = [
            (t1, angle_a), (t1, angle_b), (t1, angle_c),
            (t2, tilt(0x005B, 0x003A, 0xFFFC)),
            (t2, tilt(0x005B, 0x003D, 0xFFFD)),
            (t2, tilt(0x005B, 0x0040, 0xFFFA)),
        ]
        recs1 = []
        for i, (tsb, ang) in enumerate(p1):
            rep, raw = make_reply("0C000000000001", tsb + ang, f"2026-12-24 10:00:0{i}.000")
            db.insert_reply(c, rep, src="串口实时", commit=False)
            recs1.append(db._reply_groups_as_records(rep, rep["recv_time"])[0])
        insert_existing(c, 1, recs1[0])
        insert_existing(c, 1, recs1[3])
        # 板2：一条重复 raw 应答 + 一条不同读数，旧库只留首条；重复 raw 不应重复生成样本
        a_rep, a_raw = make_reply("0C000000000002", t1 + angle_a, "2026-12-24 10:00:01.000")
        db.insert_reply(c, a_rep, src="串口实时", commit=False)
        dup_rep = dict(a_rep)
        dup_rep["recv_time"] = "2026-12-24 10:00:02.000"
        db.insert_reply(c, dup_rep, src="串口实时", commit=False)
        b_rep, _ = make_reply("0C000000000002", t1 + angle_b, "2026-12-24 10:00:03.000")
        db.insert_reply(c, b_rep, src="串口实时", commit=False)
        insert_existing(c, 2, db._reply_groups_as_records(a_rep, a_rep["recv_time"])[0])
        # 板3：时间戳无效，接收时回退 recv_ts；旧库已有该 recv_ts 的样本，不应再追加
        bad_payload = b"\xff" * 8 + angle_a
        bad_rep, _ = make_reply("0C000000000003", bad_payload, "2025-01-01 00:00:00.000")
        db.insert_reply(c, bad_rep, src="串口实时", commit=False)
        insert_existing(c, 3, db._reply_groups_as_records(bad_rep, bad_rep["recv_time"])[0])
        # 板4：应答只覆盖 t1，旧库另有一条无关且无应答对应的 t3 样本，应保留并补 t1
        c_rep, _ = make_reply("0C000000000004", t1 + angle_c, "2026-12-24 10:00:04.000")
        db.insert_reply(c, c_rep, src="串口实时", commit=False)
        extra = {"ts": "2025-02-02 00:00:00.000",
                 "fields": {"滚转X(°)": 12.34, "俯仰Y(°)": 56.78, "航向Z(°)": -9.99}}
        insert_existing(c, 4, extra)
        c.commit()
        c.close()

        conn = db.connect(path)
        n1 = conn.execute("SELECT COUNT(*) FROM sample_0C WHERE board_id=1").fetchone()[0]
        check(n1 == 6, "旧库同时间戳缺口的 0C 样本补齐到6条", n1)
        rows1 = conn.execute("SELECT ts,seq,src FROM sample_0C WHERE board_id=1 ORDER BY ts,seq").fetchall()
        check([(r["ts"], r["seq"]) for r in rows1] == [
            ("2026-12-24 10:00:00.000", 0), ("2026-12-24 10:00:00.000", 1), ("2026-12-24 10:00:00.000", 2),
            ("2026-12-24 10:00:05.000", 0), ("2026-12-24 10:00:05.000", 1), ("2026-12-24 10:00:05.000", 2)],
              "同时间戳 seq 连续且两组各3条", rows1)
        check(conn.execute("SELECT n_rows FROM board WHERE id=1").fetchone()[0] == 6, "board.n_rows 同步为6")
        n2 = conn.execute("SELECT COUNT(*) FROM sample_0C WHERE board_id=2").fetchone()[0]
        check(n2 == 2, "重复raw帧只计一次，不同读数补为2条", n2)
        n3 = conn.execute("SELECT COUNT(*) FROM sample_0C WHERE board_id=3").fetchone()[0]
        check(n3 == 1, "无效时间戳回退recv_ts并匹配已有样本，不重复追加", n3)
        n4 = conn.execute("SELECT COUNT(*) FROM sample_0C WHERE board_id=4").fetchone()[0]
        check(n4 == 2, "已有无关样本保留并补齐缺失应答样本", n4)
        check(db._get_meta(conn, db._REPLY_BACKFILL_KEY) is not None, "回填标记已写入 meta")
        check(db.backfill_samples_from_replies(conn).get("skipped") is True, "第二次调用直接跳过")

        # 用户手工删除一行后重开，不应被自动回填重新复活
        conn.execute("DELETE FROM sample_0C WHERE board_id=1 AND ts=? AND seq=1", ("2026-12-24 10:00:00.000",))
        conn.commit()
        conn.close()
        conn = db.connect(path)
        n1b = conn.execute("SELECT COUNT(*) FROM sample_0C WHERE board_id=1").fetchone()[0]
        check(n1b == 5, "删除后重开不复活（一次性回填）", n1b)
        conn.close()


if __name__ == "__main__":
    test_backfill()
    print(f"\nCHECKED={CHECKED}  FAIL=0")
