# -*- coding: utf-8 -*-
"""振弦数据库（v1.44）：按主板号首字节解析传感器类型，每种类型用独立样本表。

存储结构
--------
* board/reply 仍是公共表；board_type 以 7 字节完整主板号首字节为准。
* 每种传感器类型一张样本表（sample_01 … sample_0C），公共列
  board_id / ts / seq / note / src，数据列按协议文档定义：
    01 接力点   raw_value
    02 风压     wind_pressure_pa, raw_value
    03 风速风向 wind_speed_ms, wind_direction_deg
    04 应力应变 freq_ch1..4, temp_ch1..4
    05 加速度   accel_x/y/z
    06 激光位移 distance_m（单通道距离）
    07 超声测距 distance_mm
    08 空气     raw_value
    09 裂缝     freq_ch1..4, temp_ch1..4
    0A 超声风速风向 wind_direction_deg, wind_speed_ms
    0B 温度     temp1_c, temp2_c, temp3_c
    0C 倾角     roll_deg, pitch_deg, yaw_deg
  未知类型落到 sample_00(raw_value)。
* 旧版通用 sample 表在 connect() 时无损迁移到对应类型表；之后不再创建 sample。
* 读取/筛选/导出全部按类型表动态拼装，不再把“频率CH1..温度CH4”套给所有传感器。
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

import 振弦应变解析 as vz
import e22_proto as ep

# 兼容旧模块级常量（部分外部脚本/自测仍引用）
FIELDS = ["F1", "F2", "F3", "F4", "T1", "T2", "T3", "T4"]
PREFIX = {"F": "频率", "T": "温度"}


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    kind: str = "REAL"          # REAL / INTEGER / TEXT


@dataclass(frozen=True)
class TypeSchema:
    code: int
    name: str
    table: str
    fields: tuple[Field, ...]


_LASER_FIELDS = (Field("distance_m", "激光(m)", "REAL"),)
_STRAIN_FIELDS = tuple(
    [Field(f"freq_ch{i}", f"频率CH{i}", "REAL") for i in range(1, 5)]
    + [Field(f"temp_ch{i}", f"温度CH{i}(℃)", "REAL") for i in range(1, 5)]
)

SCHEMAS: dict[int, TypeSchema] = {
    0x01: TypeSchema(0x01, "接力点", "sample_01", (Field("raw_value", "原始值", "TEXT"),)),
    0x02: TypeSchema(0x02, "风压", "sample_02", (Field("wind_pressure_pa", "风压(Pa)"), Field("raw_value", "原始值", "INTEGER"))),
    0x03: TypeSchema(0x03, "风速风向", "sample_03", (Field("wind_speed_ms", "风速(m/s)"), Field("wind_direction_deg", "风向(°)"))),
    0x04: TypeSchema(0x04, "应力应变", "sample_04", _STRAIN_FIELDS),
    0x05: TypeSchema(0x05, "加速度", "sample_05", (Field("accel_x", "X"), Field("accel_y", "Y"), Field("accel_z", "Z"))),
    0x06: TypeSchema(0x06, "激光位移", "sample_06", _LASER_FIELDS),
    0x07: TypeSchema(0x07, "超声测距", "sample_07", (Field("distance_mm", "距离(mm)", "INTEGER"),)),
    0x08: TypeSchema(0x08, "空气", "sample_08", (Field("raw_value", "原始值", "TEXT"),)),
    0x09: TypeSchema(0x09, "裂缝", "sample_09", _STRAIN_FIELDS),
    0x0A: TypeSchema(0x0A, "超声风速风向", "sample_0A", (Field("wind_direction_deg", "风向(°)"), Field("wind_speed_ms", "风速(m/s)"))),
    0x0B: TypeSchema(0x0B, "温度", "sample_0B", (Field("temp1_c", "温度1(℃)"), Field("temp2_c", "温度2(℃)"), Field("temp3_c", "温度3(℃)"))),
    0x0C: TypeSchema(0x0C, "倾角", "sample_0C", (Field("roll_deg", "滚转X(°)"), Field("pitch_deg", "俯仰Y(°)"), Field("yaw_deg", "航向Z(°)"))),
    0x00: TypeSchema(0x00, "未知", "sample_00", (Field("raw_value", "原始值", "TEXT"),)),
}

# 兼容旧常量：默认 04 应变通道名（新代码请用 value_fields(code)）
VALUE_COLS = {
    "频率CH1": "freq_ch1", "频率CH2": "freq_ch2", "频率CH3": "freq_ch3", "频率CH4": "freq_ch4",
    "温度CH1": "temp_ch1", "温度CH2": "temp_ch2", "温度CH3": "temp_ch3", "温度CH4": "temp_ch4",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS board (
    id          INTEGER PRIMARY KEY,
    board_no    TEXT NOT NULL UNIQUE,
    board_type  INTEGER,
    module      TEXT,
    board_full  TEXT,
    first_ts    TEXT,
    last_ts     TEXT,
    n_rows      INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT
);
CREATE TABLE IF NOT EXISTS reply (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    recv_ts     TEXT NOT NULL,
    board_no    TEXT,
    board_full  TEXT,
    module      TEXT,
    type_code   INTEGER,
    type_name   TEXT,
    cmd         INTEGER,
    cmd_name    TEXT,
    payload_hex TEXT,
    summary     TEXT,
    raw_hex     TEXT,
    src         TEXT
);
CREATE INDEX IF NOT EXISTS idx_reply_ts ON reply(recv_ts);
CREATE INDEX IF NOT EXISTS idx_reply_board ON reply(board_no, recv_ts);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def type_schema(code: int | None) -> TypeSchema:
    try:
        return SCHEMAS[int(code or 0)]
    except (KeyError, ValueError, TypeError):
        return SCHEMAS[0]


def value_fields(code: int | None) -> list[tuple[str, str]]:
    """返回某类型的 [(物理列名, 界面标签)]。"""
    return [(f.key, f.label) for f in type_schema(code).fields]


def all_fields() -> list[tuple[int, str, str]]:
    """所有已定义类型的 (类型码, 物理列名, 界面标签)，不含未知兜底表。"""
    return [(s.code, f.key, f.label) for c, s in SCHEMAS.items() if c != 0 for f in s.fields]


def _fields_by_label(code: int) -> dict[str, str]:
    """某类型 显示标签/物理名 → 物理列名 的别名表。"""
    s = type_schema(code)
    out: dict[str, str] = {}
    for f in s.fields:
        out[f.label] = f.key
        out[f.key] = f.key
        if f.key == "raw_value":
            out.setdefault("原始", "raw_value")
        # 旧界面/旧 CSV 去掉 (℃) 后的写法
        if "(℃)" in f.label:
            out[f.label.replace("(℃)", "")] = f.key
            out[f.label.replace("(℃)", "").replace("温度", "温度")] = f.key
    if code in (0x04, 0x09):
        # 旧固定列名 f1..t4，兼容老脚本
        for i in range(1, 5):
            out[f"f{i}"] = f"freq_ch{i}"
            out[f"t{i}"] = f"temp_ch{i}"
            out[f"F{i}"] = f"freq_ch{i}"
            out[f"T{i}"] = f"temp_ch{i}"
    return out


def _global_label_map() -> dict[str, tuple[int, str]]:
    out: dict[str, tuple[int, str]] = {}
    for c, s in SCHEMAS.items():
        if c == 0:
            continue
        for f in s.fields:
            for alias in (f.label, f.key, f.label.replace("(℃)", "")):
                out.setdefault(alias, (c, f.key))
    return out


_GLOBAL_LABELS = _global_label_map()


def _schema_table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _create_type_tables(conn: sqlite3.Connection) -> None:
    for code, s in SCHEMAS.items():
        cols = ["board_id INTEGER NOT NULL REFERENCES board(id)",
                "ts TEXT NOT NULL",
                "seq INTEGER NOT NULL DEFAULT 0"]
        for f in s.fields:
            cols.append(f"{f.key} {f.kind}")
        cols += ["note TEXT", "src TEXT", "PRIMARY KEY (board_id, ts, seq)"]
        conn.execute(f"CREATE TABLE IF NOT EXISTS {s.table} ({', '.join(cols)})")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{s.table}_ts ON {s.table}(ts)")
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{s.table}_board ON {s.table}(board_id, ts)")


def _schema_tables(conn: sqlite3.Connection, include_legacy: bool = False) -> list[TypeSchema]:
    out = []
    for s in SCHEMAS.values():
        if _schema_table_exists(conn, s.table):
            out.append(s)
    if include_legacy and _schema_table_exists(conn, "sample"):
        out.append(TypeSchema(0x04, "应力应变", "sample", _STRAIN_FIELDS))
    return out


# ------------------------------------------------------------------ 类型解析
def board_type_from_full(board_full: str | None) -> int | None:
    """从 7 字节完整主板号（14 位 HEX）解析板类型。首字节即类型码。"""
    s = "".join(str(board_full or "").replace("0x", "").replace("0X", "").split()).upper()
    if len(s) != 14:
        return None
    try:
        code = int(s[:2], 16)
    except ValueError:
        return None
    return code if 0x01 <= code <= 0x0C else None


def _board_kind_expr(alias: str = "board") -> str:
    """SQLite 表达式：按完整主板号首字节解析类型，缺失时才回落到 board_type。"""
    full = (f"UPPER(REPLACE(REPLACE(TRIM(COALESCE({alias}.board_full,'')),"
            f"'0x',''),'0X',''))")
    bno = (f"UPPER(REPLACE(REPLACE(TRIM(COALESCE({alias}.board_no,'')),"
           f"'0x',''),'0X',''))")
    h = f"CASE WHEN LENGTH({full}) = 14 THEN {full} ELSE {bno} END"
    parts = [f"WHEN '{c:02X}' THEN {c}" for c in range(1, 0x0D)]
    return f"CASE SUBSTR({h},1,2) {' '.join(parts)} ELSE COALESCE({alias}.board_type,0) END"


def normalize_board_types(conn: sqlite3.Connection, commit: bool = True) -> int:
    """按完整主板号校正 board.board_type；返回改正条数。"""
    updates: list[tuple[int, int, str | None]] = []
    for r in conn.execute("SELECT id, board_no, board_full, board_type FROM board").fetchall():
        kind = board_type_from_full(r["board_full"])
        new_full = r["board_full"]
        if kind is None:
            kind = board_type_from_full(r["board_no"])
            if kind is not None and not (r["board_full"] or "").strip():
                new_full = str(r["board_no"]).strip().upper()
        if kind is not None and kind != r["board_type"]:
            updates.append((kind, int(r["id"]), new_full))
        elif kind is not None and new_full != r["board_full"]:
            updates.append((kind, int(r["id"]), new_full))
    for kind, bid, new_full in updates:
        conn.execute("UPDATE board SET board_type=?, board_full=? WHERE id=?", (kind, new_full, bid))
    if updates and commit:
        conn.commit()
    return len(updates)


def _kind_of_board(conn: sqlite3.Connection, board_id: int) -> int:
    r = conn.execute("SELECT board_no, board_full, board_type FROM board WHERE id=?", (board_id,)).fetchone()
    if not r:
        return 0
    kind = board_type_from_full(r["board_full"])
    if kind is None:
        kind = board_type_from_full(r["board_no"])
    if kind is not None:
        return kind
    try:
        return int(r["board_type"] or 0)
    except (TypeError, ValueError):
        return 0


# ------------------------------------------------------------------ 连接与迁移
def connect(path: Path | str) -> sqlite3.Connection:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=30)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        _ensure_column(conn, "board", "board_full", "TEXT")
        normalize_board_types(conn, commit=False)
        _create_type_tables(conn)
        _migrate_legacy(conn)
        normalize_board_types(conn, commit=False)
        backfill_samples_from_replies(conn)
        _recompute_board_stats(conn)
        conn.commit()
        return conn
    except Exception:
        try:
            conn.rollback()
        finally:
            conn.close()
        raise


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in have:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        conn.commit()


def _values_same(a, b) -> bool:
    """宽松比较数据库值和待写入值（用于判断同主键是否完全等价）。"""
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        try:
            return float(a) == float(b)
        except (TypeError, ValueError, OverflowError):
            return str(a) == str(b)
    return str(a) == str(b)


def _insert_preserving(conn: sqlite3.Connection, table: str, cols: list[str],
                       values: list) -> tuple[bool, bool]:
    """写入一行，绝不在主键冲突时静默丢数据。

    返回 (inserted, identical)。若 (board_id, ts, seq) 已有完全相同的行，返回
    (False, True)；若同主键但内容不同，则在该板该时间戳末尾追加一个新 seq 再写入；
    写入后无变化则抛出 IntegrityError。
    """
    sql = f"INSERT OR IGNORE INTO {table}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"
    before = conn.total_changes
    conn.execute(sql, values)
    if conn.total_changes > before:
        return True, False
    row = conn.execute(
        f"SELECT {','.join(cols)} FROM {table} WHERE board_id=? AND ts=? AND seq=?",
        (values[0], values[1], values[2])).fetchone()
    if row is not None:
        existing = [row[c] for c in cols] if isinstance(row, sqlite3.Row) else list(row)
        if all(_values_same(a, b) for a, b in zip(existing, values)):
            return False, True
    m = conn.execute(f"SELECT MAX(seq) FROM {table} WHERE board_id=? AND ts=?",
                     (values[0], values[1])).fetchone()
    seq2 = (int(m[0]) if m and m[0] is not None else -1) + 1
    vals2 = list(values)
    vals2[2] = seq2
    before = conn.total_changes
    conn.execute(sql, vals2)
    if conn.total_changes <= before:
        raise sqlite3.IntegrityError(
            f"无法写入 {table}: board_id={values[0]} ts={values[1]} seq={seq2}")
    return True, False


def _get_field_map_from_note(code: int, note: str | None) -> dict[str, object]:
    """从旧 note JSON（以及可能的标签写法）里按当前类型 schema 映射字段。"""
    if not note:
        return {}
    try:
        obj = json.loads(note)
    except Exception:
        return {}
    if not isinstance(obj, dict):
        return {}
    aliases = _fields_by_label(code)
    out: dict[str, object] = {}
    for k, v in obj.items():
        key = aliases.get(str(k))
        if key and key not in out and v is not None:
            out[key] = v
    return out


def _coerce_field(f: Field, v):
    if v is None:
        return None
    if f.kind == "TEXT":
        return str(v)
    try:
        if f.kind == "INTEGER":
            return int(round(float(v)))
        return float(v)
    except (TypeError, ValueError):
        return None


def _migrate_legacy(conn: sqlite3.Connection) -> int:
    """把旧版通用 sample 表按板类型搬迁到 sample_XX，全部安全落表后删除旧表。

    任何一行写入失败都不会删旧表（事务回滚并抛出异常），避免静默丢数据。
    """
    if not _schema_table_exists(conn, "sample"):
        return 0
    cols = _table_columns(conn, "sample")
    if not cols:
        return 0
    want = ["board_id", "ts"]
    for c in ("seq", "note", "src"):
        want.append(c if c in cols else f"NULL AS {c}")
    for c in [f"f{i}" for i in range(1, 5)] + [f"t{i}" for i in range(1, 5)]:
        if c in cols:
            want.append(c)
    rows = conn.execute(f"SELECT {', '.join(want)} FROM sample").fetchall()
    conn.execute("SAVEPOINT migrate_legacy")
    try:
        n = 0
        for r in rows:
            d = {k: r[k] for k in r.keys()}
            bid = int(d["board_id"])
            kind = _kind_of_board(conn, bid)
            s = type_schema(kind)
            values: dict[str, object] = {}
            # 旧固定应变列
            for i in range(1, 5):
                fv = d.get(f"f{i}")
                tv = d.get(f"t{i}")
                if fv is not None:
                    values[f"freq_ch{i}"] = fv
                if tv is not None:
                    values[f"temp_ch{i}"] = tv
            # 旧 note JSON（非应变类型全部保存在 note 中）
            note = d.get("note") or ""
            note_values = _get_field_map_from_note(kind, note)
            for k, v in note_values.items():
                values.setdefault(k, v)
            # 只取目标类型表字段
            clean = {f.key: _coerce_field(f, values.get(f.key)) for f in s.fields}
            try:
                seq = int(d.get("seq") or 0)
            except (TypeError, ValueError):
                seq = 0
            col_names = ["board_id", "ts", "seq"] + [f.key for f in s.fields] + ["note", "src"]
            params = [bid, d["ts"], seq] + [clean[f.key] for f in s.fields] + [note, d.get("src")]
            _insert_preserving(conn, s.table, col_names, params)
            n += 1
        conn.execute("DROP INDEX IF EXISTS idx_sample_ts")
        conn.execute("DROP TABLE sample")
        conn.execute("RELEASE migrate_legacy")
        conn.commit()
        return n
    except Exception as exc:
        conn.execute("ROLLBACK TO migrate_legacy")
        conn.execute("RELEASE migrate_legacy")
        raise RuntimeError(f"旧版 sample 表迁移失败，原表已保留：{exc}") from exc


def _recompute_board_stats(conn: sqlite3.Connection, board_ids: list[int] | None = None) -> None:
    totals: dict[int, list] = {}
    for s in _schema_tables(conn):
        sql = f"SELECT board_id, COUNT(*) AS n, MIN(ts) AS a, MAX(ts) AS z FROM {s.table} GROUP BY board_id"
        for r in conn.execute(sql).fetchall():
            bid = int(r["board_id"])
            t = totals.setdefault(bid, [0, None, None])
            t[0] += int(r["n"])
            if r["a"] and (t[1] is None or r["a"] < t[1]):
                t[1] = r["a"]
            if r["z"] and (t[2] is None or r["z"] > t[2]):
                t[2] = r["z"]
    ids = board_ids if board_ids is not None else [int(r[0]) for r in conn.execute("SELECT id FROM board").fetchall()]
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for bid in ids:
        n, a, z = totals.get(bid, [0, None, None])
        conn.execute("UPDATE board SET n_rows=?, first_ts=?, last_ts=?, updated_at=? WHERE id=?",
                     (n, a, z, now, bid))


def _move_board_rows(conn: sqlite3.Connection, bid: int, old_code: int, new_code: int) -> None:
    """板类型变化时，把旧类型表里该板的行迁移到新类型表（按字段 key/label 映射）。"""
    if old_code == new_code:
        return
    old = type_schema(old_code)
    new = type_schema(new_code)
    if not _schema_table_exists(conn, old.table):
        return
    aliases = _fields_by_label(new_code)
    rows = conn.execute(f"SELECT * FROM {old.table} WHERE board_id=?", (bid,)).fetchall()
    new_cols = ["board_id", "ts", "seq"] + [f.key for f in new.fields] + ["note", "src"]
    for r in rows:
        rd = {k: r[k] for k in r.keys()}
        vals: dict[str, object] = {}
        for f in old.fields:
            v = rd.get(f.key)
            if v is None:
                continue
            k2 = aliases.get(f.label) or aliases.get(f.key)
            if k2:
                vals[k2] = v
        clean = {f.key: _coerce_field(f, vals.get(f.key)) for f in new.fields}
        _insert_preserving(
            conn, new.table, new_cols,
            [bid, rd["ts"], int(rd.get("seq") or 0)]
            + [clean[f.key] for f in new.fields] + [rd.get("note"), rd.get("src")])
    conn.execute(f"DELETE FROM {old.table} WHERE board_id=?", (bid,))


# ------------------------------------------------------------------ 公共记录
def insert_reply(conn: sqlite3.Connection, reply: dict,
                 src: str = "串口实时", commit: bool = True) -> None:
    conn.execute(
        "INSERT INTO reply(recv_ts, board_no, board_full, module, type_code, type_name,"
        " cmd, cmd_name, payload_hex, summary, raw_hex, src)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (reply.get("recv_time") or dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
         reply.get("dev") or reply.get("board_no") or "",
         reply.get("dev_full") or reply.get("board_full") or "",
         reply.get("mod") or reply.get("module") or "",
         reply.get("type_code"), reply.get("type_name") or "",
         reply.get("cmd"), reply.get("cmd_name") or "",
         reply.get("payload_hex") or "", reply.get("summary") or "",
         reply.get("raw_hex") or "", src))
    if commit:
        conn.commit()


def _ensure_board(conn: sqlite3.Connection, dev: str, full: str, mod: str | None,
                  fallback_kind: int | None = None) -> tuple[int, int]:
    """确保 board 存在并校正类型；返回 (board_id, kind)。类型变化时同步搬表。"""
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    full = (full or "").strip().upper()
    kind_from_full = board_type_from_full(full)
    if kind_from_full is None:
        kind_from_full = board_type_from_full(dev)
        if kind_from_full is not None and not full:
            full = str(dev).strip().upper()
    row = conn.execute("SELECT id, board_type, board_full FROM board WHERE board_no=?", (dev,)).fetchone()
    if row is None:
        kind = kind_from_full if kind_from_full is not None else (fallback_kind if fallback_kind is not None else 4)
        cur = conn.execute(
            "INSERT INTO board(board_no, board_type, module, board_full, updated_at) VALUES (?,?,?,?,?)",
            (dev, kind, mod or None, full or None, now))
        return int(cur.lastrowid), kind
    bid = int(row["id"])
    old_kind = _kind_of_board(conn, bid)
    old_full = row["board_full"] or ""
    kind = kind_from_full if kind_from_full is not None else (old_kind or fallback_kind or 4)
    if full or mod:
        conn.execute(
            "UPDATE board SET board_full=COALESCE(NULLIF(?, ''), board_full), "
            "module=COALESCE(NULLIF(?, ''), module), board_type=? WHERE id=?",
            (full, mod or "", kind, bid))
    elif kind != old_kind:
        conn.execute("UPDATE board SET board_type=? WHERE id=?", (kind, bid))
    if kind != old_kind and _schema_table_exists(conn, type_schema(kind).table):
        _move_board_rows(conn, bid, old_kind, kind)
    return bid, kind


def _records_from_legacy_tuple(tup, kind: int):
    """兼容旧 upsert_rows 的 tuple: (ts, f1..f4, t1..t4, note)。返回 (ts, fields, note, seq)。"""
    ts = tup[0]
    vals = list(tup[1:])
    note = ""
    if len(vals) >= 9:
        note = str(vals[8] or "")
    fields: dict[str, object] = {}
    if kind in (0x04, 0x09):
        for i in range(4):
            if i < len(vals) and vals[i] is not None:
                fields[f"freq_ch{i + 1}"] = vals[i]
        for i in range(4):
            if 4 + i < len(vals) and vals[4 + i] is not None:
                fields[f"temp_ch{i + 1}"] = vals[4 + i]
    # 对非应变板，旧 tuple 的 f/t 中没有意义；数据在 note JSON
    if note:
        for k, v in _get_field_map_from_note(kind, note).items():
            fields.setdefault(k, v)
    return ts, fields, note, None


def upsert_records(conn: sqlite3.Connection,
                   per_board: dict[str, list[dict]],
                   src: str = "", module: str | None = None,
                   fulls: dict[str, str] | None = None,
                   modules: dict[str, str] | None = None,
                   kinds: dict[str, int] | None = None,
                   keep_duplicates: bool = False,
                   commit: bool = True) -> dict:
    """按传感器类型分表写入记录。

    per_board: {板号: [{"ts": 时间, "fields": {物理列名或中文标签: 值},
                        "note": 备注(可选), "seq": 序号(可选)}, ...]}
    keep_duplicates=True 时同一板同一时间戳的读数按已有最大 seq+1 追加，
    实时采集不会静默丢掉同时间戳的多条读数；False 时同批次同 ts 从 seq=0 递增，
    重复导入同一数据会被主键幂等去重。
    """
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    fulls = fulls or {}
    modules = modules or {}
    kinds = kinds or {}
    total = new = 0
    conn.execute("SAVEPOINT upsert_records")
    try:
        for dev, recs in per_board.items():
            full = (fulls.get(dev) or "").strip().upper()
            mod = modules.get(dev) or module
            fallback = kinds.get(dev)
            bid, kind = _ensure_board(conn, dev, full, mod, fallback)
            schema = type_schema(kind)
            aliases = _fields_by_label(kind)
            table = schema.table
            # existing seq
            next_seq: dict[str, int] = {}
            if keep_duplicates:
                for r in conn.execute(f"SELECT ts, MAX(seq) AS m FROM {table} WHERE board_id=? GROUP BY ts", (bid,)).fetchall():
                    next_seq[r["ts"]] = int(r["m"] if r["m"] is not None else -1) + 1
            reserved: dict[str, set[int]] = {}
            prepared: list[tuple[str, int | None, dict, str]] = []
            for rec in recs:
                ts = rec["ts"]
                parsed_ts = None
                if isinstance(ts, dt.datetime):
                    ts = _stamp(ts)
                else:
                    parsed_ts = _parse_ts(str(ts))
                    ts = _stamp(parsed_ts) if parsed_ts else str(ts)
                raw_fields = rec.get("fields") or rec.get("values") or {}
                values: dict[str, object] = {}
                extras: dict[str, object] = {}
                for k, v in raw_fields.items():
                    if k == "类型":
                        continue
                    key = aliases.get(str(k))
                    if key:
                        if v is not None:
                            values[key] = v
                    elif v is not None:
                        extras[str(k)] = v
                clean = {f.key: _coerce_field(f, values.get(f.key)) for f in schema.fields}
                note = rec.get("note") or ""
                if extras:
                    extra_txt = json.dumps(extras, ensure_ascii=False)
                    note = (note + " " + extra_txt).strip() if note else extra_txt
                explicit = None
                if rec.get("seq") is not None and not keep_duplicates:
                    try:
                        explicit = int(rec["seq"])
                    except (TypeError, ValueError):
                        explicit = None
                if explicit is not None:
                    reserved.setdefault(ts, set()).add(explicit)
                prepared.append((ts, explicit, clean, note))
            cols = ["board_id", "ts", "seq"] + [f.key for f in schema.fields] + ["note", "src"]
            rows = []
            for ts, explicit, clean, note in prepared:
                if keep_duplicates:
                    seq = next_seq.get(ts, 0)
                    next_seq[ts] = seq + 1
                elif explicit is not None:
                    seq = explicit
                    next_seq[ts] = max(next_seq.get(ts, 0), seq + 1)
                else:
                    seq = next_seq.get(ts, 0)
                    while seq in reserved.get(ts, ()):
                        seq += 1
                    next_seq[ts] = seq + 1
                rows.append([bid, ts, seq] + [clean[f.key] for f in schema.fields] + [note, src])
            before = conn.total_changes
            ph = ",".join("?" * len(cols))
            conn.executemany(f"INSERT OR IGNORE INTO {table}({','.join(cols)}) VALUES ({ph})", rows)
            new += conn.total_changes - before
            total += len(rows)
            _recompute_board_stats(conn, [bid])
        conn.execute("RELEASE upsert_records")
        if commit:
            conn.commit()
    except Exception:
        conn.execute("ROLLBACK TO upsert_records")
        conn.execute("RELEASE upsert_records")
        raise
    return {"boards": len(per_board), "total": total, "new": new, "dup": total - new}


def upsert_rows(conn: sqlite3.Connection, per_board: dict[str, list[tuple]],
                src: str = "", module: str | None = None,
                fulls: dict[str, str] | None = None,
                modules: dict[str, str] | None = None,
                keep_duplicates: bool = False) -> dict:
    """兼容旧接口的元组版 upsert（04/09 应变 tuple 或带 note JSON 的记录）。"""
    fulls = fulls or {}
    per_records: dict[str, list[dict]] = {}
    for dev, rows in per_board.items():
        full = (fulls.get(dev) or "").strip().upper()
        row = conn.execute("SELECT board_type FROM board WHERE board_no=?", (dev,)).fetchone()
        kind = board_type_from_full(full) or (int(row["board_type"]) if row and row["board_type"] is not None else 4)
        recs = []
        for tup in rows:
            ts, fields, note, seq = _records_from_legacy_tuple(tup, kind)
            recs.append({"ts": ts, "fields": fields, "note": note, "seq": seq})
        per_records[dev] = recs
    return upsert_records(conn, per_records, src=src, module=module,
                          fulls=fulls, modules=modules, keep_duplicates=keep_duplicates)


# ------------------------------------------------------------------ 导入
def merge_boards(conn: sqlite3.Connection, sources: list[str], target: str,
                 board_full: str = "", module: str = "") -> dict:
    sources = [s for s in dict.fromkeys(sources) if s]
    if not sources:
        raise ValueError("没有选中要合并的板")
    if len(sources) == 1 and sources[0] == target:
        return {"target": target, "sources": sources, "moved": 0, "dropped": 0, "total": 0}
    conn.execute("SAVEPOINT merge_boards")
    try:
        now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        ids: dict[str, int | None] = {}
        for name in sources + [target]:
            row = conn.execute("SELECT id FROM board WHERE board_no=?", (name,)).fetchone()
            ids[name] = int(row["id"]) if row else None
        # 目标新建时继承源板的完整板号/模块/类型
        src_info = conn.execute("SELECT board_type, board_full, module FROM board WHERE board_no=?",
                                (sources[0],)).fetchone()
        full = (board_full or (src_info["board_full"] if src_info else "") or "").strip().upper()
        mod = module or (src_info["module"] if src_info else "")
        if ids[target] is None:
            kind = board_type_from_full(full)
            if kind is None and src_info:
                kind = int(src_info["board_type"] or 0)
            if not full and board_type_from_full(target) is not None:
                full = str(target).strip().upper()
                kind = board_type_from_full(full)
            cur = conn.execute(
                "INSERT INTO board(board_no, board_type, module, board_full, updated_at) VALUES (?,?,?,?,?)",
                (target, kind, mod or None, full or None, now))
            ids[target] = int(cur.lastrowid)
        tid = int(ids[target])
        # 若目标类型与源类型不同，按类型表逐行搬；同类型直接 SQL 搬
        target_kind = _kind_of_board(conn, tid)
        if full:
            fk = board_type_from_full(full)
            if fk is not None and fk != target_kind:
                # 先把目标原有数据安全迁到新类型表，不能让它孤立在旧表
                _move_board_rows(conn, tid, target_kind, fk)
                conn.execute("UPDATE board SET board_type=? WHERE id=?", (fk, tid))
                target_kind = fk
        moved = dropped = 0
        for name in sources:
            sid = ids[name]
            if sid is None or sid == tid:
                continue
            for s in _schema_tables(conn):
                src_rows = conn.execute(f"SELECT COUNT(*) FROM {s.table} WHERE board_id=?", (sid,)).fetchone()[0]
                if not src_rows:
                    continue
                tschema = type_schema(target_kind)
                aliases = _fields_by_label(target_kind)
                rows = conn.execute(f"SELECT * FROM {s.table} WHERE board_id=?", (sid,)).fetchall()
                cols = ["board_id", "ts", "seq"] + [f.key for f in tschema.fields] + ["note", "src"]
                for r in rows:
                    rd = {k: r[k] for k in r.keys()}
                    vals: dict[str, object] = {}
                    for f in s.fields:
                        v = rd.get(f.key)
                        if v is None:
                            continue
                        k2 = aliases.get(f.label) or aliases.get(f.key)
                        if k2:
                            vals[k2] = v
                    clean = {f.key: _coerce_field(f, vals.get(f.key)) for f in tschema.fields}
                    inserted, identical = _insert_preserving(
                        conn, tschema.table, cols,
                        [tid, rd["ts"], int(rd.get("seq") or 0)]
                        + [clean[f.key] for f in tschema.fields]
                        + [rd.get("note"), rd.get("src")])
                    if inserted:
                        moved += 1
                    elif identical:
                        dropped += 1
                conn.execute(f"DELETE FROM {s.table} WHERE board_id=?", (sid,))
            conn.execute("DELETE FROM board WHERE id=?", (sid,))
        conn.execute("UPDATE board SET board_full=COALESCE(NULLIF(?, ''), board_full), "
                     "module=COALESCE(NULLIF(?, ''), module), updated_at=? WHERE id=?",
                     (full, mod, now, tid))
        normalize_board_types(conn, commit=False)
        _recompute_board_stats(conn)
        row = conn.execute("SELECT n_rows FROM board WHERE id=?", (tid,)).fetchone()
        conn.execute("RELEASE merge_boards")
        conn.commit()
        return {"target": target, "sources": sources, "moved": moved, "dropped": dropped,
                "total": int(row["n_rows"]) if row else 0}
    except Exception:
        conn.execute("ROLLBACK TO merge_boards")
        conn.execute("RELEASE merge_boards")
        raise


def board_key(meta: dict, device: str | None = None) -> str:
    if device:
        return str(device)
    label = vz.board_label(meta)
    return label if label and label != "—" else str(meta.get("name", "未知"))


def import_frames(conn: sqlite3.Connection, df: pd.DataFrame, meta: dict, src: str = "") -> dict:
    if "Device" in df.columns:
        groups = list(df.groupby("Device", sort=False))
    else:
        groups = [(None, df)]
    if len(groups) == 1 and groups[0][0] is None:
        return _import_one(conn, df, board_key(meta), meta, src)
    rows, total, new = [], 0, 0
    for dev, part in groups:
        key = board_key(meta, dev)
        kind = (meta.get("device_types") or {}).get(dev, meta.get("board_type"))
        module = (meta.get("device_modules") or {}).get(dev, meta.get("module"))
        full = (meta.get("device_fulls") or {}).get(dev, meta.get("board_full"))
        r = _import_one(conn, part, key,
                        {"board_type": kind, "module": module, "board_full": full}, src)
        rows.append(r)
        total += r["total"]
        new += r["new"]
    return {"board": "、".join(r["board"] for r in rows), "boards": len(rows),
            "results": rows, "total": total, "new": new, "dup": total - new}


def _import_one(conn: sqlite3.Connection, df: pd.DataFrame, key: str,
                meta: dict, src: str) -> dict:
    full = "".join(str(meta.get("board_full") or "").replace("0x", "")
                   .replace("0X", "").split()).upper()
    kind = board_type_from_full(full) or meta.get("board_type") or 4
    try:
        kind = int(kind)
    except (TypeError, ValueError):
        kind = 4
    if full:
        hit = conn.execute(
            "SELECT board_no FROM board WHERE board_full=? ORDER BY n_rows DESC, id LIMIT 1", (full,)).fetchone()
        if hit and hit["board_no"]:
            key = hit["board_no"]
    aliases = _fields_by_label(kind)
    recs = []
    for row in df.to_dict("records"):
        ts_val = row.get("ts")
        if ts_val is None:
            ts_val = row.get("时间") if row.get("时间") is not None else row.get("Timestamp")
        ts = ts_val if isinstance(ts_val, dt.datetime) else pd.to_datetime(ts_val).to_pydatetime()
        fields: dict[str, object] = {}
        for i in range(1, 5):
            if kind not in (0x04, 0x09):
                break
            fv = _num(row.get(f"Freq_CH{i}"))
            tv = _num(row.get(f"Temp_CH{i}"))
            if fv is not None:
                fields[f"freq_ch{i}"] = fv
            if tv is not None:
                fields[f"temp_ch{i}"] = tv
        skip = {"ts", "Note", "备注", "No", "Interval", "Burst", "BurstIndex",
                "Filler", "ms", "dow", "Timestamp", "Flag", "时间"}
        for k, v in row.items():
            ks = str(k).strip()
            if ks in skip or v is None:
                continue
            try:
                if pd.isna(v):
                    continue
            except (TypeError, ValueError):
                pass
            if ks.startswith("Freq_CH") and kind in (0x04, 0x09):
                continue
            if ks.startswith("Temp_CH") and kind in (0x04, 0x09):
                continue
            field_key = aliases.get(ks)
            if field_key:
                fields[field_key] = v
        note = str(row.get("Note") or row.get("备注") or "")
        for k, v in _get_field_map_from_note(kind, note).items():
            fields.setdefault(k, v)
        recs.append({"ts": _stamp(ts), "fields": fields, "note": note})
    r = upsert_records(conn, {key: recs}, src=src,
                       fulls={key: full} if full else {},
                       modules={key: meta.get("module")} if meta.get("module") else {},
                       kinds={key: int(kind)} if kind else None)
    return {"board": key, "total": r["total"], "new": r["new"], "dup": r["dup"]}


def delete_board(conn: sqlite3.Connection, board_no: str) -> int:
    row = conn.execute("SELECT id FROM board WHERE board_no=?", (board_no,)).fetchone()
    if row is None:
        return 0
    bid = int(row["id"])
    n = 0
    for s in _schema_tables(conn):
        n += int(conn.execute(f"SELECT COUNT(*) FROM {s.table} WHERE board_id=?", (bid,)).fetchone()[0])
        conn.execute(f"DELETE FROM {s.table} WHERE board_id=?", (bid,))
    conn.execute("DELETE FROM board WHERE id=?", (bid,))
    conn.commit()
    return n


def import_monitor_csv(conn: sqlite3.Connection, path: Path | str) -> dict:
    import csv as _csv
    path = Path(path)
    per_board: dict[str, list[dict]] = {}
    fulls: dict[str, str] = {}
    kinds: dict[str, int] = {}
    with open(path, encoding="utf-8-sig") as fh:
        for r in _csv.DictReader(fh):
            dev = (r.get("设备") or "").strip()
            full = (r.get("完整板号") or "").strip().upper()
            key = full if len(full) == 14 else dev
            ts_txt = (r.get("时间") or "").strip()
            if not key or not ts_txt:
                continue
            ts = _parse_ts(ts_txt)
            if ts is None:
                continue
            kind = board_type_from_full(full)
            if kind is None:
                row = conn.execute("SELECT board_type FROM board WHERE board_no=?", (key,)).fetchone()
                kind = int(row["board_type"]) if row and row["board_type"] is not None else 4
            if kind is not None:
                kinds[key] = kind
            if len(full) == 14:
                fulls[key] = full
            fields = {}
            # 旧 CSV 固定 freq/temp 列
            for i in range(1, 5):
                for src_col, dst in ((f"频率CH{i}", f"freq_ch{i}"), (f"温度CH{i}", f"temp_ch{i}")):
                    v = r.get(src_col)
                    if v not in ("", None):
                        num = _num(v)
                        if num is not None:
                            fields[dst] = num
            # 新 CSV 的「数据」列（JSON 值）
            raw_data = (r.get("数据") or "").strip()
            if raw_data:
                try:
                    obj = json.loads(raw_data)
                    if isinstance(obj, dict):
                        for k, v in obj.items():
                            if v is not None:
                                fields[k] = v
                except Exception:
                    pass
            note = (r.get("备注") or "").strip()
            per_board.setdefault(key, []).append({"ts": _stamp(ts), "fields": fields, "note": note})
    return upsert_records(conn, per_board, src=path.name, fulls=fulls, kinds=kinds,
                          modules={k: "" for k in per_board})


def _parse_ts(text: str) -> dt.datetime | None:
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _stamp(ts: dt.datetime) -> str:
    return ts.strftime("%Y-%m-%d %H:%M:%S.") + f"{ts.microsecond // 1000:03d}"


_REPLY_BACKFILL_KEY = "reply_backfill_v1"


def _get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def _bcd_datetime(b: bytes) -> dt.datetime | None:
    """按设备 8 字节 BCD 时间戳（毫秒、秒、分、时、星期、日、月、年）解码。"""
    try:
        ms, sec, minute, hour, _dow, day, month, year = (
            (v >> 4) * 10 + (v & 0x0F) for v in b)
        return dt.datetime(2000 + year, month, day, hour, minute, sec, ms * 10_000)
    except Exception:
        return None


def _reply_groups_as_records(rep: dict, recv_ts: str | None = None) -> list[dict]:
    """把 e22_proto.parse_reply 的采集组还原成 upsert_records 记录列表。"""
    code = int(rep.get("type_code") or 0)
    groups = (rep.get("fields") or {}).get("groups") or []
    out: list[dict] = []
    strain = code in getattr(ep, "STRAIN_TYPES", (0x04, 0x09))
    for g in groups:
        try:
            tb = bytes.fromhex(str(g.get("time_bytes") or "").replace(" ", ""))
        except ValueError:
            tb = b""
        ts = _bcd_datetime(tb) if len(tb) >= 8 else None
        if ts is None and recv_ts:
            ts = _parse_ts(str(recv_ts))
        if ts is None:
            ts = dt.datetime.now()
        parsed = g.get("values") or {}
        if strain:
            values: dict[str, object] = {}
            for k in range(4):
                values[f"频率CH{k + 1}"] = parsed.get(f"频率CH{k + 1}")
                values[f"温度CH{k + 1}(℃)"] = parsed.get(f"温度CH{k + 1}(℃)")
        else:
            values = {k: v for k, v in parsed.items() if k != "类型"}
        out.append({"ts": _stamp(ts), "fields": values})
    return out


def _clean_backfill_record(code: int, rec: dict) -> tuple[tuple, str]:
    """将记录字段按类型 schema 清洗，返回（物理字段元组, 附加字段 note JSON）。"""
    s = type_schema(code)
    aliases = _fields_by_label(code)
    values: dict[str, object] = {}
    extras: dict[str, object] = {}
    for k, v in (rec.get("fields") or {}).items():
        if k == "类型":
            continue
        key = aliases.get(str(k))
        if key:
            if v is not None:
                values[key] = v
        elif v is not None:
            extras[str(k)] = v
    clean = tuple(_coerce_field(f, values.get(f.key)) for f in s.fields)
    note = json.dumps(extras, ensure_ascii=False) if extras else ""
    return clean, note


def backfill_samples_from_replies(conn: sqlite3.Connection, force: bool = False) -> dict:
    """从历史 0x0A 采集应答补齐旧版按 (board_id, ts) 去重时丢掉的同时间戳读数。

    旧版 sample 表主键为 (board_id, ts)，同一时间戳的多组读数只留下首条。
    v1.43 起实时写入已改为按 seq 保留全部读数；这里做一次性的历史回填：
    * 只处理 cmd=10 的采集应答，解析 raw_hex 中的每组读数；
    * 与目标类型表中已有行按 (板号, 时间戳, 物理字段值) 做多重集匹配，只追加缺失读数，
      因此对正常的 v1.43+ 数据库无副作用；
    * 完全重复的 raw 帧只计一次（同一次应答被重复记入 reply 时不重复生成样本）；
    * 回填完成后写入 meta 标记，之后即使用户删除样本也不会在下次打开时"复活"。

    不负责 commit，调用方（connect() 或维护脚本/测试）需自行 commit。
    """
    if not force and _get_meta(conn, _REPLY_BACKFILL_KEY) is not None:
        return {"skipped": True, "added": 0, "replies": 0, "boards": 0, "skipped_replies": 0}
    conn.execute("SAVEPOINT reply_backfill")
    added = skipped_replies = replies = 0
    try:
        boards: dict[int, tuple[str, str, int]] = {}
        by_full: dict[str, int] = {}
        by_no: dict[str, int] = {}
        for r in conn.execute("SELECT id, board_no, board_full, board_type FROM board").fetchall():
            bid = int(r["id"])
            full = (r["board_full"] or "").strip().upper()
            bno = (r["board_no"] or "").strip().upper()
            code = board_type_from_full(full)
            if code is None:
                code = board_type_from_full(bno)
            if code is None:
                try:
                    code = int(r["board_type"] or 0)
                except (TypeError, ValueError):
                    code = 0
            boards[bid] = (full, bno, code)
            if full:
                by_full[full] = bid
            if bno:
                by_no[bno] = bid
        if not boards:
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (_REPLY_BACKFILL_KEY, "1"))
            conn.execute("RELEASE reply_backfill")
            return {"skipped": False, "added": 0, "replies": 0, "boards": 0, "skipped_replies": 0}

        pending: dict[int, list[tuple[int, str, tuple, str]]] = {}
        seen_raw: set[tuple[int, str]] = set()
        rows = conn.execute(
            "SELECT id, recv_ts, board_no, board_full, raw_hex FROM reply "
            "WHERE cmd=10 AND raw_hex IS NOT NULL AND TRIM(raw_hex) <> '' ORDER BY id").fetchall()
        for rr in rows:
            rawhex = "".join(str(rr["raw_hex"] or "").split()).upper()
            if not rawhex:
                continue
            try:
                rep = ep.parse_reply(bytes.fromhex(rawhex))
            except Exception:
                skipped_replies += 1
                continue
            full = (rep.get("dev_full") or rr["board_full"] or "").strip().upper()
            bno = (rep.get("dev") or rr["board_no"] or "").strip().upper()
            row_full = (rr["board_full"] or "").strip().upper()
            row_no = (rr["board_no"] or "").strip().upper()
            bid = (by_full.get(full) or by_full.get(row_full)
                   or by_no.get(bno) or by_no.get(row_no))
            if not bid:
                skipped_replies += 1
                continue
            key = (bid, rawhex)
            if key in seen_raw:
                continue
            seen_raw.add(key)
            code = boards[bid][2]
            if code not in SCHEMAS:
                code = int(rep.get("type_code") or 0)
            recs = _reply_groups_as_records(rep, rr["recv_ts"])
            if not recs:
                continue
            replies += 1
            for rec in recs:
                clean, note = _clean_backfill_record(code, rec)
                pending.setdefault(bid, []).append((code, rec["ts"], clean, note))
        for bid, recs in pending.items():
            code = recs[0][0]
            s = type_schema(code)
            fields = [f.key for f in s.fields]
            existing: dict[str, list[list]] = {}
            next_seq: dict[str, int] = {}
            for er in conn.execute(
                    f"SELECT ts, seq, {','.join(fields)} FROM {s.table} WHERE board_id=?", (bid,)).fetchall():
                ts = er["ts"]
                clean = tuple(er[k] for k in fields)
                seq = int(er["seq"] or 0)
                existing.setdefault(ts, []).append([clean, False, seq])
                next_seq[ts] = max(next_seq.get(ts, 0), seq + 1)
            cols = ["board_id", "ts", "seq"] + fields + ["note", "src"]
            sql = f"INSERT INTO {s.table}({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"
            for _code, ts, clean, note in recs:
                matched = False
                for item in existing.get(ts, []):
                    if not item[1] and all(_values_same(a, b) for a, b in zip(item[0], clean)):
                        item[1] = True
                        matched = True
                        break
                if matched:
                    continue
                seq = next_seq.get(ts, 0)
                next_seq[ts] = seq + 1
                conn.execute(sql, [bid, ts, seq] + list(clean) + [note, "历史应答回填"])
                added += 1
            _recompute_board_stats(conn, [bid])
        conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (_REPLY_BACKFILL_KEY, "1"))
        conn.execute("RELEASE reply_backfill")
        return {"skipped": False, "added": added, "replies": replies,
                "boards": len(pending), "skipped_replies": skipped_replies}
    except Exception:
        conn.execute("ROLLBACK TO reply_backfill")
        conn.execute("RELEASE reply_backfill")
        raise


def _num(v):
    try:
        if v is None or pd.isna(v):
            return None
        f = float(v)
        return f if f == f else None
    except Exception:
        return None


# ------------------------------------------------------------------ 查询
def boards(conn: sqlite3.Connection, type_code: int | None = None) -> pd.DataFrame:
    kind_expr = _board_kind_expr("board")
    q = f"""SELECT board_no AS 主板号, {kind_expr} AS 类型, module AS 通讯模块,
                   COALESCE(board_full, '') AS 完整板号,
                   n_rows AS 记录数, first_ts AS 首条, last_ts AS 末条,
                   updated_at AS 更新时间
            FROM board"""
    args: list = []
    if type_code is not None:
        q += f" WHERE {kind_expr} = ?"
        args.append(int(type_code))
    q += " ORDER BY board_no"
    return pd.read_sql_query(q, conn, params=args)


def type_list(conn: sqlite3.Connection) -> list[int]:
    rows = conn.execute(f"SELECT DISTINCT {_board_kind_expr('board')} AS k FROM board ORDER BY k").fetchall()
    return [int(r["k"]) for r in rows if r["k"] is not None and int(r["k"]) != 0]


def board_full_id(conn: sqlite3.Connection, board_no: str) -> str:
    row = conn.execute("SELECT board_full FROM board WHERE board_no=?", (board_no,)).fetchone()
    if not row:
        return ""
    full = (row["board_full"] or "").strip().upper()
    if not full and board_type_from_full(board_no) is not None:
        return str(board_no).strip().upper()
    return full


def board_code(conn: sqlite3.Connection, board_no: str) -> int:
    """按完整主板号解析板类型；旧库无完整板号时回退到 board.board_type。"""
    row = conn.execute(
        "SELECT id, board_no, board_type, board_full FROM board WHERE board_no=?",
        (board_no,)).fetchone()
    if not row:
        return 0
    kind = board_type_from_full(row["board_full"])
    if kind is None:
        kind = board_type_from_full(row["board_no"])
    if kind is None:
        kind = int(row["board_type"] or 0)
    return int(kind)


def rename_board(conn: sqlite3.Connection, old: str, new: str) -> dict:
    return merge_boards(conn, [old], new)


def _codes_for_query(conn: sqlite3.Connection, board: str | None, type_code: int | None) -> list[int]:
    if type_code is not None:
        return [int(type_code)]
    if board:
        r = conn.execute("SELECT board_type, board_full, board_no FROM board WHERE board_no=?", (board,)).fetchone()
        if not r:
            return []
        k = board_type_from_full(r["board_full"])
        if k is None:
            k = board_type_from_full(r["board_no"])
        return [k if k is not None else int(r["board_type"] or 0)]
    rows = conn.execute(f"SELECT DISTINCT {_board_kind_expr('board')} AS k FROM board").fetchall()
    codes = []
    for r in rows:
        k = int(r["k"] or 0)
        if _schema_table_exists(conn, type_schema(k).table):
            codes.append(k)
    return codes or [4]


def _where(board: str | None, t0: str | None, t1: str | None,
           ch: str | None = None, vmin: float | None = None,
           vmax: float | None = None,
           conds: list[dict] | None = None,
           type_code: int | None = None,
           schema: TypeSchema | None = None,
           alias: str = "b") -> tuple[str, list]:
    """给单个类型表拼 WHERE：板/时间/类型/动态数值条件。"""
    sql, args = "", []
    if board:
        sql += f" AND {alias}.board_no = ?"
        args.append(board)
    if type_code is not None:
        sql += f" AND {_board_kind_expr(alias)} = ?"
        args.append(int(type_code))
    if t0:
        sql += f" AND s.ts >= ?"
        args.append(t0)
    if t1:
        sql += f" AND s.ts <= ?"
        args.append(t1)
    if schema is None:
        schema = type_schema(type_code if type_code is not None else 4)
    aliases = _fields_by_label(schema.code)
    items = list(conds) if conds else []
    if ch:
        items.append({"ch": ch, "vmin": vmin, "vmax": vmax})
    for it in items:
        ch_name = str(it.get("ch") or "")
        if not ch_name:
            continue
        col_key = aliases.get(ch_name)
        if not col_key:
            # 全局也不认识的通道：忽略（兼容旧行为）；认识的但本表没有则跳过本表
            if ch_name in _GLOBAL_LABELS:
                sql += " AND 0"
                continue
            continue
        if ch_name not in _GLOBAL_LABELS and ch_name not in aliases:
            pass
        lo, hi = it.get("vmin"), it.get("vmax")
        col = f"s.{col_key}"
        if lo is None and hi is None:
            sql += f" AND {col} IS NOT NULL"
            continue
        if lo is not None:
            sql += f" AND {col} >= ?"
            args.append(float(lo))
        if hi is not None:
            sql += f" AND {col} <= ?"
            args.append(float(hi))
    return sql, args


def query(conn: sqlite3.Connection, board: str | None = None,
          t0: str | None = None, t1: str | None = None, limit: int | None = None,
          offset: int = 0, ch: str | None = None,
          vmin: float | None = None, vmax: float | None = None,
          conds: list[dict] | None = None,
          type_code: int | None = None) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []
    codes = _codes_for_query(conn, board, type_code)
    for code in codes:
        s = type_schema(code)
        if not _schema_table_exists(conn, s.table):
            continue
        where, args = _where(board, t0, t1, ch, vmin, vmax, conds, type_code, schema=s)
        cols = ", ".join([f'b.board_no AS "主板号"', 's.ts AS "时间"']
                         + [f's.{f.key} AS "{f.label}"' for f in s.fields]
                         + ['s.note AS "备注"', 's.src AS "来源"', 's.seq AS "__seq"'])
        sql = (f"SELECT {cols} FROM {s.table} s JOIN board b ON b.id = s.board_id "
               f"WHERE 1=1 AND {_board_kind_expr('b')} = ?" + where)
        sql += " ORDER BY b.board_no, s.ts, s.seq"
        a = [int(code)] + list(args)
        try:
            df = pd.read_sql_query(sql, conn, params=a)
        except Exception:
            continue
        if not df.empty:
            frames.append(df)
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True, sort=False)
    sort_cols = ["时间", "__seq", "主板号"] if "__seq" in df.columns else ["时间", "主板号"]
    df["__time_sort"] = df["时间"].astype(str)
    df = df.sort_values(["__time_sort", "__seq", "主板号"], kind="mergesort").drop(columns=["__time_sort", "__seq"])
    # 列顺序：主板号、时间、字段…、备注、来源
    base = ["主板号", "时间"]
    tail = [c for c in ("备注", "来源") if c in df.columns]
    mid = [c for c in df.columns if c not in base + tail]
    df = df[base + mid + tail].reset_index(drop=True)
    if limit:
        start = int(offset or 0)
        return df.iloc[start:start + int(limit)].reset_index(drop=True)
    if offset:
        return df.iloc[int(offset):].reset_index(drop=True)
    return df


def count_samples(conn: sqlite3.Connection, board: str | None = None,
                  t0: str | None = None, t1: str | None = None,
                  ch: str | None = None, vmin: float | None = None,
                  vmax: float | None = None,
                  conds: list[dict] | None = None,
                  type_code: int | None = None) -> int:
    total = 0
    for code in _codes_for_query(conn, board, type_code):
        s = type_schema(code)
        if not _schema_table_exists(conn, s.table):
            continue
        where, args = _where(board, t0, t1, ch, vmin, vmax, conds, type_code, schema=s)
        sql = (f"SELECT COUNT(*) FROM {s.table} s JOIN board b ON b.id = s.board_id "
               f"WHERE 1=1 AND {_board_kind_expr('b')} = ?" + where)
        total += int(conn.execute(sql, [int(code)] + list(args)).fetchone()[0])
    return total


def query_page(conn: sqlite3.Connection, board: str | None, page: int, size: int,
               t0: str | None = None, t1: str | None = None,
               ch: str | None = None, vmin: float | None = None,
               vmax: float | None = None,
               conds: list[dict] | None = None,
               type_code: int | None = None) -> tuple[pd.DataFrame, int]:
    total = count_samples(conn, board, t0, t1, ch, vmin, vmax, conds, type_code)
    offset = max(0, (page - 1) * size)
    df = query(conn, board, t0, t1, limit=size, offset=offset,
               ch=ch, vmin=vmin, vmax=vmax, conds=conds, type_code=type_code)
    return df, total


def span(conn: sqlite3.Connection, board: str | None = None,
         type_code: int | None = None) -> tuple[str, str]:
    lo = hi = None
    for code in _codes_for_query(conn, board, type_code):
        s = type_schema(code)
        if not _schema_table_exists(conn, s.table):
            continue
        where, args = _where(board, None, None, type_code=type_code, schema=s)
        row = conn.execute(f"SELECT MIN(s.ts), MAX(s.ts) FROM {s.table} s JOIN board b ON b.id=s.board_id "
                           f"WHERE 1=1 AND {_board_kind_expr('b')} = ?" + where,
                           [int(code)] + list(args)).fetchone()
        if row and row[0] and (lo is None or row[0] < lo):
            lo = row[0]
        if row and row[1] and (hi is None or row[1] > hi):
            hi = row[1]
    return (lo or "", hi or "")


def _value_columns(df: pd.DataFrame) -> list[str]:
    return [c for c in df.columns if c not in ("主板号", "时间", "备注", "来源", "类型")]


def matrix(conn: sqlite3.Connection, board: str, t0: str | None = None,
           t1: str | None = None, ch: str | None = None,
           vmin: float | None = None, vmax: float | None = None,
           conds: list[dict] | None = None) -> tuple[pd.DataFrame, list[str]]:
    df = query(conn, board, t0, t1, ch=ch, vmin=vmin, vmax=vmax, conds=conds)
    if df.empty:
        return pd.DataFrame(), []
    cols = _value_columns(df)
    wide = df[cols].T
    # 时间戳列：保留完整含毫秒时间；同一时间戳多条读数加序号，绝不丢同时间戳数据
    labels: list[str] = []
    seen: dict[str, int] = {}
    for t in df["时间"].astype(str):
        base = t
        n = seen.get(base, 0) + 1
        seen[base] = n
        labels.append(base if n == 1 else f"{base} #{n}")
    wide.columns = labels
    wide.index = cols
    return wide, labels


def _short(ts: str) -> str:
    return ts[:19] if len(ts) >= 19 else ts


def stats(conn: sqlite3.Connection, type_code: int | None = None) -> dict:
    expr = _board_kind_expr("board")
    if type_code is None:
        n_board = conn.execute("SELECT COUNT(*) FROM board").fetchone()[0]
        n_row = 0
        lo = hi = None
        for s in _schema_tables(conn):
            row = conn.execute(f"SELECT COUNT(*), MIN(ts), MAX(ts) FROM {s.table}").fetchone()
            n_row += int(row[0] or 0)
            if row[1] and (lo is None or row[1] < lo):
                lo = row[1]
            if row[2] and (hi is None or row[2] > hi):
                hi = row[2]
        return {"boards": n_board, "rows": n_row, "first": lo, "last": hi}
    n_board = conn.execute(f"SELECT COUNT(*) FROM board WHERE {expr} = ?", (int(type_code),)).fetchone()[0]
    n_row = count_samples(conn, type_code=type_code)
    lo, hi = span(conn, type_code=type_code)
    return {"boards": n_board, "rows": n_row, "first": lo or None, "last": hi or None}


# ------------------------------------------------------------------ 导出
def _fmt_for_label(label: str) -> str:
    if "频率" in label or "计数" in label or label in ("X", "Y", "Z", "原始值"):
        return "0"
    if "℃" in label or "m/s" in label or "激光" in label:
        return "0.00"
    return "General"


def export_matrix_workbook(conn: sqlite3.Connection, out: Path | str,
                           only: list[str] | None = None,
                           t0: str | None = None, t1: str | None = None,
                           ch: str | None = None, vmin: float | None = None,
                           vmax: float | None = None,
                           conds: list[dict] | None = None,
                           type_code: int | None = None) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    out = Path(out)
    wb = Workbook()
    ws0 = wb.active
    ws0.title = "概览"
    title_font = Font(name=vz.FONT_CN, size=14, bold=True, color="1F3864")
    head_font = Font(name=vz.FONT_CN, size=9, bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="1F4E78")
    body_font = Font(name=vz.FONT_CN, size=9)
    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    ws0["A1"] = "振弦数据库 · 导出宽表（以主板号为存储对象，时间戳为列）"
    ws0["A1"].font = title_font
    ws0["A2"] = f"数据库：{conn.execute('PRAGMA database_list').fetchone()[2]}"
    ws0["A2"].font = Font(name=vz.FONT_CN, size=9, color="7F7F7F")
    df = boards(conn, type_code=type_code)
    if only:
        df = df[df["主板号"].isin(only)]
    headers = ["主板号", "类型", "通讯模块", "记录数", "首条", "末条"]
    for c, h in enumerate(headers, start=1):
        cell = ws0.cell(row=4, column=c, value=h)
        cell.font, cell.fill, cell.border = head_font, head_fill, border
        cell.alignment = Alignment(horizontal="center")
    r = 4
    for row in df.itertuples(index=False):
        r += 1
        for c, v in enumerate([row.主板号, row.类型, row.通讯模块, row.记录数, row.首条, row.末条], start=1):
            cell = ws0.cell(row=r, column=c, value=v)
            cell.font, cell.border = body_font, border
    for c, w in enumerate([14, 8, 14, 10, 24, 24], start=1):
        ws0.column_dimensions[get_column_letter(c)].width = w
    for row in df.itertuples(index=False):
        wide, cols = matrix(conn, row.主板号, t0, t1, ch=ch, vmin=vmin, vmax=vmax, conds=conds)
        if wide.empty:
            continue
        name = str(row.主板号).replace("/", "_")[:28]
        ws = wb.create_sheet(name)
        ws["A1"] = f"主板号 {row.主板号}　{len(cols):,} 个时间戳（{cols[0]} … {cols[-1]}）"
        ws["A1"].font = title_font
        ws["A2"] = "通道 \\ 时间"
        ws["A2"].font = head_font
        ws["A2"].fill = head_fill
        ws["A2"].alignment = Alignment(horizontal="center")
        ws.freeze_panes = "B3"
        for j, t in enumerate(cols, start=2):
            cell = ws.cell(row=2, column=j, value=t)
            cell.number_format = "@"
            cell.font, cell.fill, cell.border = head_font, head_fill, border
            cell.alignment = Alignment(horizontal="center")
        for i, (label, series) in enumerate(wide.iterrows(), start=3):
            cell = ws.cell(row=i, column=1, value=str(label))
            cell.font = Font(name=vz.FONT_CN, size=9, bold=True)
            cell.border = border
            fmt = _fmt_for_label(str(label))
            for j, v in enumerate(series.tolist(), start=2):
                if v is None or (isinstance(v, float) and v != v):
                    continue
                cell = ws.cell(row=i, column=j, value=v if isinstance(v, str) else float(v))
                cell.font = body_font
                cell.number_format = "@" if isinstance(v, str) else fmt
                cell.border = border
        ws.column_dimensions["A"].width = 16
    wb.save(out)
    return out


def export_long_csv(conn: sqlite3.Connection, out: Path | str,
                    board: str | None = None, t0: str | None = None,
                    t1: str | None = None, ch: str | None = None,
                    vmin: float | None = None, vmax: float | None = None,
                    keep_src: bool = False,
                    conds: list[dict] | None = None,
                    type_code: int | None = None) -> Path:
    out = Path(out)
    df = query(conn, board, t0, t1, ch=ch, vmin=vmin, vmax=vmax, conds=conds, type_code=type_code)
    if not keep_src and "来源" in df.columns:
        df = df.drop(columns=["来源"])
    df.to_csv(out, index=False, encoding="utf-8-sig")
    return out


def export_rows_workbook(conn: sqlite3.Connection, out: Path | str,
                         board: str | None = None, t0: str | None = None,
                         t1: str | None = None, ch: str | None = None,
                         vmin: float | None = None, vmax: float | None = None,
                         cond_text: str = "",
                         conds: list[dict] | None = None,
                         type_code: int | None = None) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    out = Path(out)
    df = query(conn, board, t0, t1, ch=ch, vmin=vmin, vmax=vmax, conds=conds, type_code=type_code)
    wb = Workbook()
    ws = wb.active
    ws.title = "筛选结果"
    title_font = Font(name=vz.FONT_CN, size=14, bold=True, color="1F3864")
    head_font = Font(name=vz.FONT_CN, size=9, bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="1F4E78")
    body_font = Font(name=vz.FONT_CN, size=9)
    thin = Side(style="thin", color="D9D9D9")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    ws["A1"] = "振弦数据库 · 筛选结果"
    ws["A1"].font = title_font
    ws["A2"] = cond_text or "（未设筛选条件，导出全部）"
    ws["A2"].font = Font(name=vz.FONT_CN, size=9, color="7F7F7F")
    info = [("记录数", f"{len(df):,} 条"),
            ("时间范围", f"{df['时间'].iloc[0][:19]} → {df['时间'].iloc[-1][:19]}" if len(df) else "—"),
            ("涉及主板号", "、".join(sorted(df["主板号"].unique())) if len(df) else "—")]
    r = 4
    for k, v in info:
        ws.cell(row=r, column=1, value=k).font = Font(name=vz.FONT_CN, size=9, bold=True)
        ws.cell(row=r, column=2, value=v).font = body_font
        r += 1
    head_row = r + 1
    cols = list(df.columns) if not df.empty else ["主板号", "时间", "备注"]
    for c, h in enumerate(cols, start=1):
        cell = ws.cell(row=head_row, column=c, value=h)
        cell.font, cell.fill, cell.border = head_font, head_fill, border
        cell.alignment = Alignment(horizontal="center")
    for i, row in enumerate(df.itertuples(index=False), start=head_row + 1):
        for c, h in enumerate(cols, start=1):
            v = getattr(row, h, None)
            if isinstance(v, float) and v != v:
                v = None
            cell = ws.cell(row=i, column=c, value=v)
            cell.font, cell.border = body_font, border
            if h == "时间":
                cell.number_format = "@"
            elif isinstance(v, (int, float)) and not isinstance(v, bool):
                cell.number_format = _fmt_for_label(str(h))
    widths = []
    for h in cols:
        if h == "主板号": widths.append(14)
        elif h == "时间": widths.append(22)
        elif h == "备注": widths.append(40)
        elif h == "来源": widths.append(20)
        else: widths.append(14)
    for c, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(c)].width = w
    ws.freeze_panes = f"A{head_row + 1}"
    wb.save(out)
    return out


# ------------------------------------------------------------------ 数据包（换电脑搬库）
PACKAGE_SUFFIX = ".vwpkg.zip"
PACKAGE_MANIFEST = "manifest.json"
PACKAGE_DB = "振弦库.db"


def _table_counts(conn: sqlite3.Connection) -> dict:
    rows = 0
    tables: dict[str, int] = {}
    for s in _schema_tables(conn, include_legacy=True):
        n = int(conn.execute(f"SELECT COUNT(*) FROM {s.table}").fetchone()[0])
        if n:
            tables[s.table] = n
        rows += n
    boards = conn.execute(
        "SELECT board_no, board_type, module, board_full, n_rows FROM board ORDER BY board_no"
    ).fetchall()
    return {"boards": [{"board_no": b["board_no"], "board_type": b["board_type"], "module": b["module"],
                        "board_full": b["board_full"], "n_rows": b["n_rows"]} for b in boards],
            "rows": rows, "tables": tables}


def export_package(conn: sqlite3.Connection, out: Path | str, note: str = "", app_version: str = "") -> dict:
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    info = _table_counts(conn)
    with tempfile.TemporaryDirectory(prefix="vwpack_") as tmp:
        snap = Path(tmp) / PACKAGE_DB
        conn.commit()
        conn.execute("VACUUM INTO ?", (str(snap),))
        manifest = {"app": "数据处理工作台", "app_version": app_version, "format": 2,
                    "exported_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "note": note, **info}
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.write(snap, PACKAGE_DB)
            zf.writestr(PACKAGE_MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2))
    return {"path": str(out), "size": out.stat().st_size, **info}


def read_package(path: Path | str) -> dict:
    with zipfile.ZipFile(path) as zf:
        names = zf.namelist()
        if PACKAGE_DB not in names:
            raise ValueError("不是本软件的数据包：里面没有 振弦库.db")
        if PACKAGE_MANIFEST in names:
            return json.loads(zf.read(PACKAGE_MANIFEST).decode("utf-8"))
        with tempfile.TemporaryDirectory(prefix="vwpeek_") as tmp:
            snap = Path(tmp) / PACKAGE_DB
            snap.write_bytes(zf.read(PACKAGE_DB))
            c = sqlite3.connect(str(snap))
            c.row_factory = sqlite3.Row
            return {"app": "数据处理工作台", "format": 1, **_table_counts(c)}


def import_package(conn: sqlite3.Connection, path: Path | str, src_label: str = "") -> dict:
    path = Path(path)
    label = src_label or f"数据包 {path.name}"
    with tempfile.TemporaryDirectory(prefix="vwimp_") as tmp:
        with zipfile.ZipFile(path) as zf:
            if PACKAGE_DB not in zf.namelist():
                raise ValueError("不是本软件的数据包：里面没有 振弦库.db")
            zf.extract(PACKAGE_DB, tmp)
        src_path = Path(tmp) / PACKAGE_DB
        # 先把旧包迁移成新结构（临时库）
        sc = connect(src_path)
        try:
            src_rows = int(sum(sc.execute(f"SELECT COUNT(*) FROM {s.table}").fetchone()[0]
                               for s in _schema_tables(sc)))
            now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("ATTACH DATABASE ? AS pack", (src_path.as_posix(),))
            try:
                conn.execute("SAVEPOINT import_package")
                try:
                    id_map: dict[int, int] = {}
                    kind_map: dict[int, int] = {}
                    for b in conn.execute("SELECT id, board_no, board_type, module, board_full FROM pack.board").fetchall():
                        bno = str(b["board_no"] or "").strip()
                        raw_full = str(b["board_full"] or "").strip().upper()
                        pkg_full_kind = board_type_from_full(raw_full)
                        if pkg_full_kind is None:
                            pkg_full_kind = board_type_from_full(bno)
                        try:
                            pkg_type = int(b["board_type"]) if b["board_type"] is not None else 0
                        except (TypeError, ValueError):
                            pkg_type = 0
                        cur = conn.execute(
                            "SELECT id, board_no, board_type, board_full FROM board WHERE board_no=?",
                            (bno,)).fetchone()
                        if cur is None:
                            kind = pkg_full_kind if pkg_full_kind is not None else pkg_type
                            nid = conn.execute(
                                "INSERT INTO board(board_no, board_type, module, board_full, updated_at) VALUES (?,?,?,?,?)",
                                (bno, kind, b["module"], raw_full or None, now)).lastrowid
                            id_map[int(b["id"])] = int(nid)
                        else:
                            cid = int(cur["id"])
                            old_kind = _kind_of_board(conn, cid)
                            existing_full_kind = (board_type_from_full(cur["board_full"])
                                                  or board_type_from_full(cur["board_no"]))
                            if pkg_full_kind is not None:
                                kind = pkg_full_kind
                            elif existing_full_kind is not None:
                                kind = existing_full_kind
                            elif pkg_type:
                                kind = pkg_type
                            else:
                                kind = old_kind
                            if kind != old_kind:
                                # 目标板旧数据先跟着类型一起搬，不能留在旧表变成不可见行
                                _move_board_rows(conn, cid, old_kind, kind)
                            conn.execute(
                                "UPDATE board SET board_type=?, "
                                "module=COALESCE(NULLIF(?, ''), module), "
                                "board_full=COALESCE(NULLIF(?, ''), board_full) WHERE id=?",
                                (kind, b["module"] or "", raw_full, cid))
                            id_map[int(b["id"])] = cid
                        kind_map[int(b["id"])] = kind
                    new_count = 0
                    for s in _schema_tables(sc):
                        rows = sc.execute(f"SELECT * FROM {s.table}").fetchall()
                        for r in rows:
                            old_bid = int(r["board_id"])
                            nid = id_map.get(old_bid)
                            if nid is None:
                                continue
                            target_kind = kind_map.get(old_bid, s.code)
                            target = type_schema(target_kind)
                            vals = {f.key: r[f.key] for f in s.fields if f.key in r.keys()}
                            aliases = _fields_by_label(target_kind)
                            target_keys = {f.key for f in target.fields}
                            tvals = {}
                            for k, v in vals.items():
                                if v is None:
                                    continue
                                if k in target_keys:
                                    tvals[k] = v
                                else:
                                    old_f = next((f for f in s.fields if f.key == k), None)
                                    if old_f and aliases.get(old_f.label):
                                        tvals[aliases[old_f.label]] = v
                            clean = {f.key: _coerce_field(f, tvals.get(f.key)) for f in target.fields}
                            tcols = ["board_id", "ts", "seq"] + [f.key for f in target.fields] + ["note", "src"]
                            inserted, identical = _insert_preserving(
                                conn, target.table, tcols,
                                [nid, r["ts"], int(r["seq"] or 0)]
                                + [clean[f.key] for f in target.fields]
                                + [r["note"], label])
                            if inserted:
                                new_count += 1
                    normalize_board_types(conn, commit=False)
                    _recompute_board_stats(conn)
                    after = sum(int(conn.execute(f"SELECT COUNT(*) FROM {s.table}").fetchone()[0])
                                for s in _schema_tables(conn))
                    conn.execute("RELEASE import_package")
                    conn.commit()
                except Exception:
                    conn.execute("ROLLBACK TO import_package")
                    conn.execute("RELEASE import_package")
                    raise
            finally:
                conn.execute("DETACH DATABASE pack")
        finally:
            sc.close()
    return {"boards": len(id_map), "src_rows": src_rows, "new": new_count,
            "dup": max(0, src_rows - new_count), "total": after}


# ------------------------------------------------------------------ 反导出原始报文（仅 04/09 应变）
_RAW_TAIL = bytes.fromhex("00 0B 00 00 03")
_REC_FREQ_MARKER = bytes.fromhex("6A 30 31 0A 01 02")
_REC_TEMP_MARKER = bytes.fromhex("6A 30 31 0A 01 01")


def _bcd(v: int) -> int:
    if 0 <= v <= 99:
        return ((v // 10) << 4) | (v % 10)
    return 0xFF


def _ts_bcd8(ts: str) -> bytes:
    t = dt.datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")
    ms = 0
    if len(ts) > 20 and ts[19] == ".":
        try:
            ms = int(ts[20:23].ljust(3, "0")[:3])
        except ValueError:
            ms = 0
    return bytes([_bcd(ms // 10), _bcd(t.second), _bcd(t.minute), _bcd(t.hour),
                  _bcd(t.weekday() + 1), _bcd(t.day), _bcd(t.month), _bcd(t.year - 2000)])


def _i16(v) -> bytes:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return b"\xff\xff"
    if f != f or f in (float("inf"), float("-inf")):
        return b"\xff\xff"
    i = int(round(f))
    i = max(-32768, min(32767, i))
    return i.to_bytes(2, "big", signed=True)


def _x16(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f * 16.0


def _record_40(ts: str, f1, f2, f3, f4, t1, t2, t3, t4) -> bytes:
    freq = _REC_FREQ_MARKER + _i16(f1) + _i16(f2) + _i16(f3) + _i16(f4) + b"\x00\x00"
    temp = _REC_TEMP_MARKER + _i16(_x16(t1)) + _i16(_x16(t2)) + _i16(_x16(t3)) + _i16(_x16(t4)) + b"\x00\x00"
    return _ts_bcd8(ts) + freq + temp


def _hex_line(raw: str) -> str:
    t = str(raw or "").replace(" ", "").replace("\n", "")
    if not t or len(t) % 2:
        return ""
    return " ".join(t[i:i + 2].upper() for i in range(0, len(t), 2))


def _frame_155(mod: bytes, bid: bytes, addr: bytes, mirror: bytes) -> bytes:
    head = b"\x00\x00\x02" + mod + bid + b"\x36" + addr
    total = 5 + len(head) + len(mirror) + 5
    return b"START" + b"\x00" + bytes([total - 7, 0x02]) + mod + bid \
        + b"\x36" + addr + mirror + _RAW_TAIL


def export_raw_frames(conn: sqlite3.Connection, out: Path | str,
                      board: str | None = None, t0: str | None = None,
                      t1: str | None = None, conds: list[dict] | None = None,
                      type_code: int | None = None,
                      include_replies: bool = True,
                      include_samples: bool = True,
                      max_frames: int = 50000) -> dict:
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    n_reply = 0
    if include_replies:
        sql = ("SELECT recv_ts, raw_hex, board_no, type_code, board_full FROM reply "
               "WHERE raw_hex IS NOT NULL AND raw_hex != ''")
        args: list = []
        if board:
            sql += " AND board_no = ?"
            args.append(board)
        if t0:
            sql += " AND recv_ts >= ?"
            args.append(t0)
        if t1:
            sql += " AND recv_ts <= ?"
            args.append(t1)
        sql += " ORDER BY recv_ts"
        for r in conn.execute(sql, args).fetchall():
            if type_code is not None:
                k = board_type_from_full(r["board_full"])
                if k is None:
                    k = r["type_code"]
                if k != int(type_code):
                    continue
            line = _hex_line(r["raw_hex"])
            if line:
                lines.append(line)
                n_reply += 1
                if max_frames and len(lines) >= max_frames:
                    break
    n_frame = 0
    if include_samples and (not max_frames or len(lines) < max_frames):
        codes = [int(type_code)] if type_code is not None else [0x04, 0x09]
        codes = [c for c in codes if c in (0x04, 0x09)]
        for code in codes:
            s = type_schema(code)
            if not _schema_table_exists(conn, s.table):
                continue
            where, args = _where(board, t0, t1, conds=conds, type_code=type_code, schema=s)
            sql = (f"SELECT b.board_no, b.board_type, b.module, COALESCE(b.board_full,'') AS board_full, "
                   f"s.ts, s.seq, s.freq_ch1, s.freq_ch2, s.freq_ch3, s.freq_ch4, "
                   f"s.temp_ch1, s.temp_ch2, s.temp_ch3, s.temp_ch4 "
                   f"FROM {s.table} s JOIN board b ON b.id = s.board_id "
                   f"WHERE 1=1 AND {_board_kind_expr('b')} = ?" + where
                   + " ORDER BY b.board_no, s.ts, s.seq")
            buf: list[bytes] = []
            cur_board = None
            cur_mod = b""
            cur_full = b""
            cur_addr = b"\x00\x00\x10"

            def flush():
                nonlocal n_frame
                mirror = b"".join(buf).ljust(128, b"\x45")[:128]
                lines.append(_hex_line(_frame_155(cur_mod, cur_full, cur_addr, mirror).hex()))
                n_frame += 1

            for r in conn.execute(sql, [int(code)] + list(args)).fetchall():
                if max_frames and len(lines) >= max_frames:
                    break
                bno = r["board_no"]
                if bno != cur_board:
                    if buf:
                        flush()
                        buf = []
                    cur_board = bno
                    if len(bno) >= 4 and len(bno) % 2 == 0:
                        try:
                            short = bytes.fromhex(bno[-4:])
                        except ValueError:
                            short = b"\x00\x00"
                    else:
                        short = b"\x00\x00"
                    cur_full = bytes([code]) + b"\x00\x00\x00\x00" + short
                    if r["board_full"]:
                        try:
                            cur_full = bytes.fromhex(str(r["board_full"]).replace(" ", ""))
                        except ValueError:
                            pass
                    cur_mod = b"\x04\xd9\x17"
                    if r["module"]:
                        try:
                            cur_mod = bytes.fromhex(str(r["module"]).replace(" ", ""))
                        except ValueError:
                            pass
                    cur_full = cur_full[:7].ljust(7, b"\x00")
                    cur_mod = cur_mod[:3].ljust(3, b"\x00")
                buf.append(_record_40(str(r["ts"]), r["freq_ch1"], r["freq_ch2"], r["freq_ch3"], r["freq_ch4"],
                                      r["temp_ch1"], r["temp_ch2"], r["temp_ch3"], r["temp_ch4"]))
                if len(buf) >= 3:
                    flush()
                    buf = []
            if buf:
                flush()
    out.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return {"out": str(out), "reply_frames": n_reply, "sample_frames": n_frame, "total": len(lines)}
