"""振弦数据库：以采集板号为主键，把每次解析出来的读数并进一个 SQLite 库。

设计取舍
--------
* 存储用「长表」：一行 = 一块板 + 一个时间戳 + 8 个读数。
  好处是去重简单（主键 board_id + ts）、追加便宜、按时间查快；
  几千条到几百万条都不用改结构。
* 出报表要「时间戳为列」时，再 piv​ot 成宽表（`matrix()`），
  一块板一个区块、表头就是时间戳，方便横向对比同一时刻的四通道。
* 同一个板号在多个文件里出现时，按时间戳去重（INSERT OR IGNORE），
  重复导入不会翻倍。
"""
from __future__ import annotations

import datetime as dt
import json
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path

import pandas as pd

import 振弦应变解析 as vz

FIELDS = ["F1", "F2", "F3", "F4", "T1", "T2", "T3", "T4"]
PREFIX = {"F": "频率", "T": "温度"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS board (
    id          INTEGER PRIMARY KEY,
    board_no    TEXT NOT NULL UNIQUE,   -- 03AA36 这种「类型+编号」
    board_type  INTEGER,
    module      TEXT,
    first_ts    TEXT,
    last_ts     TEXT,
    n_rows      INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT
);
CREATE TABLE IF NOT EXISTS sample (
    board_id INTEGER NOT NULL REFERENCES board(id),
    ts       TEXT NOT NULL,             -- 'YYYY-MM-DD HH:MM:SS.mmm'，按字符串排序即按时间排序
    seq      INTEGER NOT NULL DEFAULT 0, -- 同一板同一时间戳内的序号（设备可能一帧/timestamp 多条读数）
    f1 REAL, f2 REAL, f3 REAL, f4 REAL,
    t1 REAL, t2 REAL, t3 REAL, t4 REAL,
    note     TEXT,
    src      TEXT,
    PRIMARY KEY (board_id, ts, seq)
);
CREATE INDEX IF NOT EXISTS idx_sample_ts ON sample(ts);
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
"""


def insert_reply(conn: sqlite3.Connection, reply: dict,
                 src: str = "串口实时", commit: bool = True) -> None:
    """记录一条设备应答（唤醒/休眠/读时钟/采集等），同一帧不去重，按发生顺序追加。"""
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


def board_type_from_full(board_full: str | None) -> int | None:
    """从 7 字节完整主板号（14 位 HEX）解析板类型。

    主板号首字节就是传感器类型（04 应力应变、06 激光位移、09 裂缝、0C 倾角…），
    所以数据库分组/筛选以主板号为准，而不是各导入入口带来的元数据。
    短号（如 03AA / 0001）只是尾号，不能用来判断类型。
    """
    s = "".join(str(board_full or "").replace("0x", "").replace("0X", "").split())
    s = s.upper()
    if len(s) != 14:
        return None
    try:
        code = int(s[:2], 16)
    except ValueError:
        return None
    return code if 0x01 <= code <= 0x0C else None


def normalize_board_types(conn: sqlite3.Connection, commit: bool = True) -> int:
    """按主板号重新校正库里所有板的 board_type；返回改正的条数。"""
    updates: list[tuple[int, int]] = []
    for r in conn.execute("SELECT id, board_full, board_type FROM board").fetchall():
        kind = board_type_from_full(r["board_full"])
        if kind is not None and kind != r["board_type"]:
            updates.append((kind, int(r["id"])))
    for kind, bid in updates:
        conn.execute("UPDATE board SET board_type=? WHERE id=?", (kind, bid))
    if updates and commit:
        conn.commit()
    return len(updates)


# ------------------------------------------------------------------ 连接
def connect(path: Path | str) -> sqlite3.Connection:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    _ensure_column(conn, "board", "board_full", "TEXT")
    _ensure_sample_seq(conn)
    normalize_board_types(conn)
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    """老库升级：缺列就补上（board.board_full 是 v1.6 加的）。"""
    have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in have:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
        conn.commit()


def _ensure_sample_seq(conn: sqlite3.Connection) -> None:
    """v1.43：老库样本主键 (board_id, ts) 升级为 (board_id, ts, seq)。

    设备的应答有时会给出同一时间戳但数值不同的多条读数（例如 0x0A 连续三组
    共用同一个 10ms 精度时间戳）。老主键会把它们静默去重掉，seq 用来区分同一
    时间戳内的第几条读数；已有数据全部补 seq=0，不丢旧数据。
    """
    info = conn.execute("PRAGMA table_info(sample)").fetchall()
    cols = [r[1] for r in info]
    pk = [r[1] for r in sorted((r for r in info if r[5]),
                               key=lambda r: r[5])]
    if "seq" in cols and pk == ["board_id", "ts", "seq"]:
        return
    conn.commit()
    conn.execute("DROP INDEX IF EXISTS idx_sample_ts")
    conn.execute("ALTER TABLE sample RENAME TO _sample_old_v43")
    conn.execute("""
        CREATE TABLE sample (
            board_id INTEGER NOT NULL REFERENCES board(id),
            ts       TEXT NOT NULL,
            seq      INTEGER NOT NULL DEFAULT 0,
            f1 REAL, f2 REAL, f3 REAL, f4 REAL,
            t1 REAL, t2 REAL, t3 REAL, t4 REAL,
            note     TEXT,
            src      TEXT,
            PRIMARY KEY (board_id, ts, seq)
        )
    """)
    seq_expr = "seq" if "seq" in cols else "0"
    conn.execute(
        "INSERT INTO sample(board_id, ts, seq, f1, f2, f3, f4, t1, t2, t3, t4, note, src) "
        f"SELECT board_id, ts, {seq_expr}, f1, f2, f3, f4, t1, t2, t3, t4, note, src "
        "FROM _sample_old_v43")
    conn.execute("DROP TABLE _sample_old_v43")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sample_ts ON sample(ts)")
    conn.commit()


def merge_boards(conn: sqlite3.Connection, sources: list[str], target: str,
                 board_full: str = "", module: str = "") -> dict:
    """把若干块板的数据并到 target 名下（时间戳重复的只留一条）。

    用于「同一块板换了通讯模块/固件，板号写法不一致」的情况：
    选 2..N 行 → 合并 → 样本的 board_id 全部指向 target，其它板行删除。
    """
    sources = [s for s in dict.fromkeys(sources) if s]
    if not sources:
        raise ValueError("没有选中要合并的板")
    if len(sources) == 1 and sources[0] == target:
        return {"target": target, "sources": sources, "moved": 0, "dropped": 0, "total": 0}

    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ids = {}
    for name in sources + [target]:
        row = conn.execute("SELECT id FROM board WHERE board_no=?", (name,)).fetchone()
        ids[name] = row["id"] if row else None

    if ids[target] is None:
        kind = conn.execute(
            "SELECT board_type FROM board WHERE board_no=?", (sources[0],)).fetchone()
        conn.execute(
            "INSERT INTO board(board_no, board_type, module, board_full, updated_at) "
            "VALUES (?,?,?,?,?)",
            (target, kind["board_type"] if kind else None, module or None,
             board_full or None, now))
        ids[target] = conn.execute(
            "SELECT id FROM board WHERE board_no=?", (target,)).fetchone()["id"]
    tid = ids[target]

    moved = dropped = 0
    for name in sources:
        sid = ids[name]
        if sid is None or sid == tid:
            continue
        src_rows = conn.execute(
            "SELECT COUNT(*) FROM sample WHERE board_id=?", (sid,)).fetchone()[0]
        before = conn.total_changes
        # 按 (board_id, ts, seq) 并入 target；只有同时间戳且同 seq 的重复项才丢弃
        conn.execute(
            "INSERT OR IGNORE INTO sample"
            "(board_id, ts, seq, f1, f2, f3, f4, t1, t2, t3, t4, note, src) "
            "SELECT ?, ts, seq, f1, f2, f3, f4, t1, t2, t3, t4, note, src "
            "FROM sample WHERE board_id=?", (tid, sid))
        ins = conn.total_changes - before
        moved += ins
        dropped += int(src_rows) - ins
        conn.execute("DELETE FROM sample WHERE board_id=?", (sid,))
        conn.execute("DELETE FROM board WHERE id=?", (sid,))

    conn.execute(
        """UPDATE board SET n_rows=(SELECT COUNT(*) FROM sample WHERE board_id=?),
                            first_ts=(SELECT MIN(ts) FROM sample WHERE board_id=?),
                            last_ts=(SELECT MAX(ts) FROM sample WHERE board_id=?),
                            board_full=COALESCE(NULLIF(?, ''), board_full),
                            module=COALESCE(NULLIF(?, ''), module),
                            updated_at=? WHERE id=?""",
        (tid, tid, tid, board_full, module, now, tid))
    normalize_board_types(conn, commit=False)
    row = conn.execute("SELECT n_rows FROM board WHERE id=?", (tid,)).fetchone()
    conn.commit()
    return {"target": target, "sources": sources, "moved": moved,
            "dropped": dropped, "total": int(row["n_rows"]) if row else 0}


def board_key(meta: dict, device: str | None = None) -> str:
    """统一的主板号写法：类型低字节 + 号尾字节，例如 03AA / 0001。

    解析器给出的 device（大包里的 Device 列）已经是这个形式，直接用；
    一份文件里可能有多块板（64 字节包交替上传），必须用 device 指定是哪块，
    否则会把两块板并成一个「03AA、0001」的假板号。
    """
    if device:
        return str(device)
    label = vz.board_label(meta)
    return label if label and label != "—" else str(meta.get("name", "未知"))


# ------------------------------------------------------------------ 导入
def import_frames(conn: sqlite3.Connection, df: pd.DataFrame, meta: dict,
                  src: str = "") -> dict:
    """把一份解析结果并入库；返回 {board, total, new, dup}。

    若 df 里有多个 Device（同一文件交替上传），按设备拆开分别入库。
    """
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
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 同一块板的 155 文件解析（短号）与实时/64 字节（完整板号）可能写法不同；
    # 若库中已有完整板号对应的板，沿用它的 board_no，避免再建一个「0004」。
    full = "".join(str(meta.get("board_full") or "").replace("0x", "")
                   .replace("0X", "").split()).upper()
    kind = board_type_from_full(full) or meta.get("board_type")
    if full:
        hit = conn.execute(
            "SELECT board_no FROM board WHERE board_full=? ORDER BY n_rows DESC, id LIMIT 1",
            (full,)).fetchone()
        if hit and hit["board_no"]:
            key = hit["board_no"]
    row = conn.execute("SELECT id, n_rows FROM board WHERE board_no=?", (key,)).fetchone()
    if row is None:
        cur = conn.execute(
            "INSERT INTO board(board_no, board_type, module, board_full, updated_at) "
            "VALUES (?,?,?,?,?)",
            (key, kind, meta.get("module"),
             full or None, now))
        board_id = cur.lastrowid
    else:
        board_id = row["id"]
        if full:
            # 同 upsert_rows：完整板号以最近一次导入为准，不保留首次看到的旧值
            conn.execute(
                "UPDATE board SET board_full=?, "
                "module=COALESCE(NULLIF(?, ''), module), "
                "board_type=COALESCE(?, board_type) WHERE id=?",
                (full, meta.get("module") or "", kind, board_id))
            conn.commit()

    cols = ["ts", "f1", "f2", "f3", "f4", "t1", "t2", "t3", "t4", "note"]
    payload = []
    for r in df.itertuples(index=False):
        ts = r.ts if isinstance(r.ts, dt.datetime) else pd.to_datetime(r.ts).to_pydatetime()
        note = getattr(r, "Note", "") or ""
        payload.append((
            ts.strftime("%Y-%m-%d %H:%M:%S.") + f"{ts.microsecond // 1000:03d}",
            _num(getattr(r, "Freq_CH1", None)), _num(getattr(r, "Freq_CH2", None)),
            _num(getattr(r, "Freq_CH3", None)), _num(getattr(r, "Freq_CH4", None)),
            _num(getattr(r, "Temp_CH1", None)), _num(getattr(r, "Temp_CH2", None)),
            _num(getattr(r, "Temp_CH3", None)), _num(getattr(r, "Temp_CH4", None)),
            str(note), ))

    before = conn.total_changes
    seen_seq: dict[str, int] = {}
    rows = []
    for p in payload:
        seq = seen_seq.get(p[0], 0)
        seen_seq[p[0]] = seq + 1
        rows.append((board_id, *p, src, seq))
    conn.executemany(
        f"INSERT OR IGNORE INTO sample(board_id,{','.join(cols)},src,seq) "
        f"VALUES (?,{','.join('?' * len(cols))},?,?)", rows)
    new = conn.total_changes - before
    conn.execute(
        """UPDATE board SET n_rows=(SELECT COUNT(*) FROM sample WHERE board_id=?),
                            first_ts=(SELECT MIN(ts) FROM sample WHERE board_id=?),
                            last_ts=(SELECT MAX(ts) FROM sample WHERE board_id=?),
                            updated_at=? WHERE id=?""",
        (board_id, board_id, board_id, now, board_id))
    conn.commit()
    return {"board": key, "total": len(payload), "new": new, "dup": len(payload) - new}


def delete_board(conn: sqlite3.Connection, board_no: str) -> int:
    """整块板连样本一起删掉（导入错了、板号合并错了时用）；返回删掉的样本条数。"""
    row = conn.execute("SELECT id FROM board WHERE board_no=?", (board_no,)).fetchone()
    if row is None:
        return 0
    bid = row["id"]
    n = conn.execute("SELECT COUNT(*) FROM sample WHERE board_id=?", (bid,)).fetchone()[0]
    conn.execute("DELETE FROM sample WHERE board_id=?", (bid,))
    conn.execute("DELETE FROM board WHERE id=?", (bid,))
    conn.commit()
    return int(n)


def upsert_rows(conn: sqlite3.Connection, per_board: dict[str, list[tuple]],
                src: str = "", module: str | None = None,
                fulls: dict[str, str] | None = None,
                modules: dict[str, str] | None = None,
                keep_duplicates: bool = False) -> dict:
    """把 {设备: [(ts, f1..f4, t1..t4, note), ...]} 并入库。

    fulls / modules 可选：这块板对应的 7 字节完整板号、通讯模块号
    （实时采集时每帧都带着，顺手补进 board 表）。
    keep_duplicates=True：实时采集追加模式，同一板同一时间戳的多条读数按到达
    顺序分配递增 seq 全部保留；False（默认）：导入/合并幂等模式，同一批次的
    同时间戳按第 0/1/2… 条分配 seq，同一文件再导入一次会被主键去重。
    """
    now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    fulls = fulls or {}
    modules = modules or {}
    total = new = 0
    for dev, payload in per_board.items():
        full = fulls.get(dev) or ""
        mod = modules.get(dev) or module
        r = conn.execute("SELECT id FROM board WHERE board_no=?", (dev,)).fetchone()
        if r is None:
            # 板号 7 字节的首字节就是传感器类型（04 应力应变、09 裂缝…）
            kind = board_type_from_full(full)
            cur = conn.execute(
                "INSERT INTO board(board_no, board_type, module, board_full, updated_at) "
                "VALUES (?,?,?,?,?)",
                (dev, kind, mod, full, now))
            bid = cur.lastrowid
        else:
            bid = r["id"]
            if full or mod:
                # 完整板号/模块以「最近一帧」为准：同一块板换了固件后，
                # 7 字节板号的首字节会变（04… → 09…），只补空不覆盖会一直显示旧值。
                conn.execute(
                    "UPDATE board SET board_full=COALESCE(NULLIF(?, ''), board_full), "
                    "module=COALESCE(NULLIF(?, ''), module), "
                    "board_type=COALESCE(?, board_type) WHERE id=?",
                    (full, mod, board_type_from_full(full), bid))
        before = conn.total_changes
        next_seq: dict[str, int] = {}
        if keep_duplicates:
            for r in conn.execute(
                    "SELECT ts, MAX(seq) AS m FROM sample WHERE board_id=? GROUP BY ts",
                    (bid,)).fetchall():
                next_seq[r["ts"]] = int(r["m"] if r["m"] is not None else -1) + 1
        rows = []
        for p in payload:
            ts = p[0]
            seq = next_seq.get(ts, 0)
            next_seq[ts] = seq + 1
            rows.append((bid, *p, src, seq))
        conn.executemany(
            "INSERT OR IGNORE INTO sample"
            "(board_id, ts, f1,f2,f3,f4,t1,t2,t3,t4, note, src, seq) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        new += conn.total_changes - before
        total += len(payload)
        conn.execute(
            """UPDATE board SET n_rows=(SELECT COUNT(*) FROM sample WHERE board_id=?),
                                first_ts=(SELECT MIN(ts) FROM sample WHERE board_id=?),
                                last_ts=(SELECT MAX(ts) FROM sample WHERE board_id=?),
                                updated_at=? WHERE id=?""",
            (bid, bid, bid, now, bid))
    conn.commit()
    return {"boards": len(per_board), "total": total, "new": new, "dup": total - new}


def import_monitor_csv(conn: sqlite3.Connection, path: Path | str) -> dict:
    """把实时监测页存下来的 CSV（设备/时间/频率CH1..4/温度CH1..4）并入库。"""
    import csv as _csv
    path = Path(path)
    per_board: dict[str, list[tuple]] = {}
    fulls: dict[str, str] = {}
    with open(path, encoding="utf-8-sig") as fh:
        for r in _csv.DictReader(fh):
            dev = (r.get("设备") or "").strip()
            full = (r.get("完整板号") or "").strip().upper()
            key = full if len(full) == 14 else dev
            ts_txt = (r.get("时间") or "").strip()
            if not key or not ts_txt:
                continue
            if len(full) == 14:
                fulls[key] = full
            ts = _parse_ts(ts_txt)
            if ts is None:
                continue
            vals = []
            for k in range(1, 5):
                v = r.get(f"频率CH{k}")
                vals.append(_num(v) if v not in ("", None) else None)
            for k in range(1, 5):
                v = r.get(f"温度CH{k}")
                vals.append(_num(v) if v not in ("", None) else None)
            per_board.setdefault(key, []).append(
                (_stamp(ts), *vals, (r.get("备注") or "").strip()))
    return upsert_rows(conn, per_board, src=path.name, module=None, fulls=fulls)


def _parse_ts(text: str) -> dt.datetime | None:
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _stamp(ts: dt.datetime) -> str:
    return ts.strftime("%Y-%m-%d %H:%M:%S.") + f"{ts.microsecond // 1000:03d}"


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
    q = """SELECT board_no AS 主板号, board_type AS 类型, module AS 通讯模块,
                  COALESCE(board_full, '') AS 完整板号,
                  n_rows AS 记录数, first_ts AS 首条, last_ts AS 末条,
                  updated_at AS 更新时间
           FROM board"""
    args: list = []
    if type_code is not None:
        q += " WHERE board_type = ?"
        args.append(int(type_code))
    q += " ORDER BY board_no"
    return pd.read_sql_query(q, conn, params=args)


def type_list(conn: sqlite3.Connection) -> list[int]:
    """库里出现过的采集板类型（大方向），升序。"""
    rows = conn.execute(
        "SELECT DISTINCT board_type FROM board "
        "WHERE board_type IS NOT NULL AND board_type != 0 ORDER BY board_type").fetchall()
    return [int(r["board_type"]) for r in rows]


def board_full_id(conn: sqlite3.Connection, board_no: str) -> str:
    row = conn.execute("SELECT board_full FROM board WHERE board_no=?",
                       (board_no,)).fetchone()
    return (row["board_full"] or "") if row else ""


def rename_board(conn: sqlite3.Connection, old: str, new: str) -> dict:
    """只改板名（不并数据）；等价于把一块板合并到它自己的新名字。"""
    return merge_boards(conn, [old], new)


# 可筛选的通道 → sample 表列名
VALUE_COLS = {
    "频率CH1": "s.f1", "频率CH2": "s.f2", "频率CH3": "s.f3", "频率CH4": "s.f4",
    "温度CH1": "s.t1", "温度CH2": "s.t2", "温度CH3": "s.t3", "温度CH4": "s.t4",
}


def _where(board: str | None, t0: str | None, t1: str | None,
           ch: str | None = None, vmin: float | None = None,
           vmax: float | None = None,
           conds: list[dict] | None = None,
           type_code: int | None = None) -> tuple[str, list]:
    """拼 WHERE 片段：板 + 时间段 + 若干条数值条件（条件之间是 AND）。

    conds 里每一项形如 {"ch": "频率CH1", "vmin": 1000, "vmax": 2000}，
    通道为 None/未知则跳过；只给下限=≥，只给上限=≤，都给=区间。
    为兼容旧调用，ch/vmin/vmax 仍可单独传一条。
    type_code：采集板类型（大方向）筛选，None 表示不筛。
    """
    sql, args = "", []
    if board:
        sql += " AND b.board_no = ?"
        args.append(board)
    if type_code is not None:
        sql += " AND b.board_type = ?"
        args.append(int(type_code))
    if t0:
        sql += " AND s.ts >= ?"
        args.append(t0)
    if t1:
        sql += " AND s.ts <= ?"
        args.append(t1)

    items = list(conds) if conds else []
    if ch:
        items.append({"ch": ch, "vmin": vmin, "vmax": vmax})
    for it in items:
        col = VALUE_COLS.get(str(it.get("ch") or ""))
        if not col:
            continue
        lo, hi = it.get("vmin"), it.get("vmax")
        if lo is None and hi is None:
            # 只选通道没给范围 = 只要这条通道有读数（v1.38 高级导出用）
            sql += f" AND {col} IS NOT NULL"
            continue
        if lo is not None:
            sql += f" AND {col} >= ?"
            args.append(float(lo))
        if hi is not None:
            sql += f" AND {col} <= ?"
            args.append(float(hi))
    return sql, args


SELECT_COLS = """SELECT b.board_no AS 主板号, s.ts AS 时间,
                        s.f1 AS 频率CH1, s.f2 AS 频率CH2, s.f3 AS 频率CH3, s.f4 AS 频率CH4,
                        s.t1 AS 温度CH1, s.t2 AS 温度CH2, s.t3 AS 温度CH3, s.t4 AS 温度CH4,
                        s.note AS 备注, s.src AS 来源
                 FROM sample s JOIN board b ON b.id = s.board_id WHERE 1=1"""


def query(conn: sqlite3.Connection, board: str | None = None,
          t0: str | None = None, t1: str | None = None, limit: int | None = None,
          offset: int = 0, ch: str | None = None,
          vmin: float | None = None, vmax: float | None = None,
          conds: list[dict] | None = None,
          type_code: int | None = None) -> pd.DataFrame:
    where, args = _where(board, t0, t1, ch, vmin, vmax, conds, type_code)
    sql = SELECT_COLS + where
    # 按时间升序排（分页浏览时"全部"也是时间顺序）；同一时刻再按板号
    sql += " ORDER BY s.ts, s.seq, b.board_no"
    if limit:
        sql += f" LIMIT {int(limit)}"
        if offset:
            sql += f" OFFSET {int(offset)}"
    elif offset:
        sql += f" LIMIT -1 OFFSET {int(offset)}"
    return pd.read_sql_query(sql, conn, params=args)


def count_samples(conn: sqlite3.Connection, board: str | None = None,
                  t0: str | None = None, t1: str | None = None,
                  ch: str | None = None, vmin: float | None = None,
                  vmax: float | None = None,
                  conds: list[dict] | None = None,
                  type_code: int | None = None) -> int:
    """按同样的筛选条件统计条数，用于分页的总页数。"""
    where, args = _where(board, t0, t1, ch, vmin, vmax, conds, type_code)
    sql = "SELECT COUNT(*) FROM sample s JOIN board b ON b.id = s.board_id WHERE 1=1" + where
    return int(conn.execute(sql, args).fetchone()[0])


def query_page(conn: sqlite3.Connection, board: str | None, page: int, size: int,
               t0: str | None = None, t1: str | None = None,
               ch: str | None = None, vmin: float | None = None,
               vmax: float | None = None,
               conds: list[dict] | None = None) -> tuple[pd.DataFrame, int]:
    """分页取数：返回（本页数据, 满足条件的总条数）。page 从 1 开始。"""
    total = count_samples(conn, board, t0, t1, ch, vmin, vmax, conds)
    offset = max(0, (page - 1) * size)
    return query(conn, board, t0, t1, limit=size, offset=offset,
                 ch=ch, vmin=vmin, vmax=vmax, conds=conds), total


def span(conn: sqlite3.Connection, board: str | None = None,
         type_code: int | None = None) -> tuple[str, str]:
    """某块板（或全部/某类型）的时间范围，用来预填筛选框。"""
    where, args = _where(board, None, None, type_code=type_code)
    sql = "SELECT MIN(s.ts), MAX(s.ts) FROM sample s JOIN board b ON b.id = s.board_id WHERE 1=1" + where
    row = conn.execute(sql, args).fetchone()
    return (row[0] or "", row[1] or "")


def matrix(conn: sqlite3.Connection, board: str, t0: str | None = None,
           t1: str | None = None, ch: str | None = None,
           vmin: float | None = None, vmax: float | None = None,
           conds: list[dict] | None = None) -> tuple[pd.DataFrame, list[str]]:
    """宽表：行=8 个通道，列=时间戳（用户要的「时间戳为列」）。"""
    df = query(conn, board, t0, t1, ch=ch, vmin=vmin, vmax=vmax, conds=conds)
    if df.empty:
        return pd.DataFrame(), []
    df = df.drop_duplicates("时间").set_index("时间")
    cols = [f"频率CH{i}" for i in range(1, 5)] + [f"温度CH{i}" for i in range(1, 5)]
    wide = df[cols].T
    wide.columns = [_short(t) for t in wide.columns]
    wide.index = [f"F{i + 1}" if i < 4 else f"T{i - 3}" for i in range(8)]
    return wide, list(wide.columns)


def _short(ts: str) -> str:
    """列名用完整的「年-月-日 时:分:秒」，少一段都会被人误读成只剩时间。"""
    return ts[:19] if len(ts) >= 19 else ts


def stats(conn: sqlite3.Connection, type_code: int | None = None) -> dict:
    if type_code is None:
        n_board = conn.execute("SELECT COUNT(*) FROM board").fetchone()[0]
        n_row = conn.execute("SELECT COUNT(*) FROM sample").fetchone()[0]
        span = conn.execute("SELECT MIN(ts), MAX(ts) FROM sample").fetchone()
    else:
        n_board = conn.execute("SELECT COUNT(*) FROM board WHERE board_type = ?",
                               (int(type_code),)).fetchone()[0]
        n_row = conn.execute(
            "SELECT COUNT(*) FROM sample s JOIN board b ON b.id = s.board_id "
            "WHERE b.board_type = ?", (int(type_code),)).fetchone()[0]
        span = conn.execute(
            "SELECT MIN(s.ts), MAX(s.ts) FROM sample s JOIN board b ON b.id = s.board_id "
            "WHERE b.board_type = ?", (int(type_code),)).fetchone()
    return {"boards": n_board, "rows": n_row, "first": span[0], "last": span[1]}


# ------------------------------------------------------------------ 导出
def export_matrix_workbook(conn: sqlite3.Connection, out: Path | str,
                           only: list[str] | None = None,
                           t0: str | None = None, t1: str | None = None,
                           ch: str | None = None, vmin: float | None = None,
                           vmax: float | None = None,
                           conds: list[dict] | None = None) -> Path:
    """导出「时间戳为列」的宽表工作簿：一块板一个页签。"""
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
    df = boards(conn)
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
            # 表头写「YYYY-MM-DD HH:MM:SS」纯文本：WPS/Excel 若按日期解析会
            # 显示成 2026/10/13 20:29 这种丢秒的样子，所以锁成文本格式
            cell = ws.cell(row=2, column=j, value=t)
            cell.number_format = "@"
            cell.font = head_font
            cell.fill = head_fill
            cell.alignment = Alignment(horizontal="center")
        for i, (ch, series) in enumerate(wide.iterrows(), start=3):
            cell = ws.cell(row=i, column=1, value=f"{ch} · {PREFIX[ch[0]]}")
            cell.font = Font(name=vz.FONT_CN, size=9, bold=True)
            cell.border = border
            for j, v in enumerate(series.tolist(), start=2):
                if v is None or (isinstance(v, float) and v != v):
                    continue
                cell = ws.cell(row=i, column=j, value=float(v))
                cell.font = body_font
                cell.number_format = "0" if ch[0] == "F" else "0.00"
                cell.border = border
        ws.column_dimensions["A"].width = 12
    wb.save(out)
    return out


def export_long_csv(conn: sqlite3.Connection, out: Path | str,
                    board: str | None = None, t0: str | None = None,
                    t1: str | None = None, ch: str | None = None,
                    vmin: float | None = None, vmax: float | None = None,
                    keep_src: bool = False,
                    conds: list[dict] | None = None) -> Path:
    """长表 CSV：一行一条读数。默认不带「来源」列（用户要求）。"""
    out = Path(out)
    df = query(conn, board, t0, t1, ch=ch, vmin=vmin, vmax=vmax, conds=conds)
    if not keep_src and "来源" in df.columns:
        df = df.drop(columns=["来源"])
    df.to_csv(out, index=False, encoding="utf-8-sig")
    return out


def export_rows_workbook(conn: sqlite3.Connection, out: Path | str,
                         board: str | None = None, t0: str | None = None,
                         t1: str | None = None, ch: str | None = None,
                         vmin: float | None = None, vmax: float | None = None,
                         cond_text: str = "",
                         conds: list[dict] | None = None) -> Path:
    """把筛选后的结果导成工作簿：概览（筛选条件 + 条数 + 极值）+ 明细（长表）。"""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    out = Path(out)
    df = query(conn, board, t0, t1, ch=ch, vmin=vmin, vmax=vmax, conds=conds)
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

    info = [
        ("记录数", f"{len(df):,} 条"),
        ("时间范围", f"{df['时间'].iloc[0][:19]} → {df['时间'].iloc[-1][:19]}" if len(df) else "—"),
        ("涉及主板号", "、".join(sorted(df["主板号"].unique())) if len(df) else "—"),
    ]
    r = 4
    for k, v in info:
        ws.cell(row=r, column=1, value=k).font = Font(name=vz.FONT_CN, size=9, bold=True)
        ws.cell(row=r, column=2, value=v).font = body_font
        r += 1

    head_row = r + 1
    cols = ["主板号", "时间", "频率CH1", "频率CH2", "频率CH3", "频率CH4",
            "温度CH1", "温度CH2", "温度CH3", "温度CH4", "备注"]
    for c, h in enumerate(cols, start=1):
        cell = ws.cell(row=head_row, column=c, value=h)
        cell.font, cell.fill, cell.border = head_font, head_fill, border
        cell.alignment = Alignment(horizontal="center")

    for i, row in enumerate(df.itertuples(index=False), start=head_row + 1):
        vals = [row.主板号, row.时间, row.频率CH1, row.频率CH2, row.频率CH3, row.频率CH4,
                row.温度CH1, row.温度CH2, row.温度CH3, row.温度CH4, row.备注]
        for c, v in enumerate(vals, start=1):
            cell = ws.cell(row=i, column=c, value=None if (isinstance(v, float) and v != v) else v)
            cell.font = body_font
            cell.border = border
            if c == 2:
                # 时间列锁文本，避免 WPS 按日期解析后把秒/毫秒吃掉
                cell.number_format = "@"
            elif c in (3, 4, 5, 6):
                cell.number_format = "0"
            elif c in (7, 8, 9, 10):
                cell.number_format = "0.00"

    for c, w in enumerate([12, 21, 10, 10, 10, 10, 9, 9, 9, 9, 40], start=1):
        ws.column_dimensions[get_column_letter(c)].width = w
    ws.freeze_panes = f"A{head_row + 1}"
    wb.save(out)
    return out


# ------------------------------------------------------------------ 数据包（换电脑搬库）
PACKAGE_SUFFIX = ".vwpkg.zip"      # 建议的文件名后缀
PACKAGE_MANIFEST = "manifest.json"
PACKAGE_DB = "振弦库.db"


def _table_counts(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT COUNT(*) AS n FROM sample").fetchone()
    boards = conn.execute(
        "SELECT board_no, board_type, module, board_full, n_rows FROM board ORDER BY board_no"
    ).fetchall()
    return {
        "boards": [
            {"board_no": b["board_no"], "board_type": b["board_type"], "module": b["module"],
             "board_full": b["board_full"], "n_rows": b["n_rows"]}
            for b in boards
        ],
        "rows": int(row["n"] if row else 0),
    }


def export_package(conn: sqlite3.Connection, out: Path | str, note: str = "",
                   app_version: str = "") -> dict:
    """把整库打成一个可搬走的 zip（内含一份干净的 振弦库.db + manifest.json）。

    用 ``VACUUM INTO`` 导出快照：即使此刻正在实时采集写库，导出的也是一致副本，
    而且不含 WAL 文件，另一台电脑解开即可用。
    """
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    info = _table_counts(conn)
    with tempfile.TemporaryDirectory(prefix="vwpack_") as tmp:
        snap = Path(tmp) / PACKAGE_DB
        conn.commit()
        conn.execute("VACUUM INTO ?", (str(snap),))
        manifest = {
            "app": "振弦工作台",
            "app_version": app_version,
            "format": 1,
            "exported_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "note": note,
            **info,
        }
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.write(snap, PACKAGE_DB)
            zf.writestr(PACKAGE_MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2))
    return {"path": str(out), "size": out.stat().st_size, **info}


def read_package(path: Path | str) -> dict:
    """只读地看一眼数据包：返回 manifest（板列表、条数、导出时间、版本）。"""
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
            return {"app": "振弦工作台", "format": 1, **_table_counts(c)}


def import_package(conn: sqlite3.Connection, path: Path | str, src_label: str = "") -> dict:
    """把数据包并进当前库：板按 board_no 合并，样本按 (board, ts) 去重。

    不会清空现有数据 —— 新电脑上空库导入＝完整恢复；同一台机器再导一次只补新记录。
    返回 {boards, src_rows, new, dup, total}。
    """
    path = Path(path)
    label = src_label or f"数据包 {path.name}"
    with tempfile.TemporaryDirectory(prefix="vwimp_") as tmp:
        with zipfile.ZipFile(path) as zf:
            if PACKAGE_DB not in zf.namelist():
                raise ValueError("不是本软件的数据包：里面没有 振弦库.db")
            zf.extract(PACKAGE_DB, tmp)
        src = (Path(tmp) / PACKAGE_DB).as_posix()

        conn.execute("ATTACH DATABASE ? AS pack", (src,))
        try:
            src_rows = conn.execute("SELECT COUNT(*) FROM pack.sample").fetchone()[0]
            now = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            id_map: dict[str, int] = {}
            for b in conn.execute(
                    "SELECT board_no, board_type, module, board_full FROM pack.board").fetchall():
                cur = conn.execute("SELECT id FROM board WHERE board_no=?",
                                   (b["board_no"],)).fetchone()
                if cur is None:
                    kind = board_type_from_full(b["board_full"]) or b["board_type"]
                    nid = conn.execute(
                        "INSERT INTO board(board_no, board_type, module, board_full, updated_at) "
                        "VALUES (?,?,?,?,?)",
                        (b["board_no"], kind, b["module"], b["board_full"], now)
                    ).lastrowid
                    id_map[b["board_no"]] = int(nid)
                else:
                    id_map[b["board_no"]] = int(cur["id"])
                    kind = board_type_from_full(b["board_full"]) or b["board_type"]
                    conn.execute(
                        "UPDATE board SET board_type=COALESCE(board_type, ?), "
                        "module=COALESCE(module, ?), board_full=COALESCE(board_full, ?) "
                        "WHERE id=?",
                        (kind, b["module"], b["board_full"], cur["id"]))

            before = conn.execute("SELECT COUNT(*) FROM sample").fetchone()[0]
            pack_cols = {r[1] for r in conn.execute("PRAGMA pack.table_info(sample)")}
            pack_seq = "s.seq" if "seq" in pack_cols else "0"
            for board_no, new_id in id_map.items():
                conn.execute(
                    "INSERT OR IGNORE INTO sample"
                    "(board_id, ts, f1, f2, f3, f4, t1, t2, t3, t4, note, src, seq) "
                    f"SELECT ?, s.ts, s.f1, s.f2, s.f3, s.f4, s.t1, s.t2, s.t3, s.t4, s.note, ?, {pack_seq} "
                    "FROM pack.sample s JOIN pack.board b ON b.id = s.board_id "
                    "WHERE b.board_no = ?",
                    (new_id, label, board_no))
            after = conn.execute("SELECT COUNT(*) FROM sample").fetchone()[0]
            normalize_board_types(conn, commit=False)
            conn.commit()
        finally:
            conn.execute("DETACH DATABASE pack")

    conn.execute(
        "UPDATE board SET "
        " n_rows = (SELECT COUNT(*) FROM sample s WHERE s.board_id = board.id),"
        " first_ts = (SELECT MIN(ts) FROM sample s WHERE s.board_id = board.id),"
        " last_ts  = (SELECT MAX(ts) FROM sample s WHERE s.board_id = board.id),"
        " updated_at = ?", (dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),))
    conn.commit()
    new = after - before
    return {"boards": len(id_map), "src_rows": int(src_rows), "new": new,
            "dup": max(0, int(src_rows) - new), "total": after}


# ------------------------------------------------------------------ 反导出原始报文（v1.38）
_RAW_TAIL = bytes.fromhex("00 0B 00 00 03")
_REC_FREQ_MARKER = bytes.fromhex("6A 30 31 0A 01 02")
_REC_TEMP_MARKER = bytes.fromhex("6A 30 31 0A 01 01")


def _bcd(v: int) -> int:
    """0~99 → BCD 字节；越界回 0xFF（无效）。"""
    if 0 <= v <= 99:
        return ((v // 10) << 4) | (v % 10)
    return 0xFF


def _ts_bcd8(ts: str) -> bytes:
    """'YYYY-MM-DD HH:MM:SS[.mmm]' → 8 字节 BCD（10ms,S,M,H,W,D,MON,Y）。"""
    t = dt.datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")
    ms = 0
    if len(ts) > 20 and ts[19] == ".":
        try:
            ms = int(ts[20:23].ljust(3, "0")[:3])
        except ValueError:
            ms = 0
    return bytes([_bcd(ms // 10), _bcd(t.second), _bcd(t.minute), _bcd(t.hour),
                  _bcd(t.weekday() + 1), _bcd(t.day), _bcd(t.month),
                  _bcd(t.year - 2000)])


def _i16(v) -> bytes:
    """数值 → 大端 int16；缺测/非数回 0xFFFF。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return b"\xff\xff"
    if f != f or f in (float("inf"), float("-inf")):
        return b"\xff\xff"
    i = int(round(f))
    if i < -32768:
        i = -32768
    if i > 32767:
        i = 32767
    return i.to_bytes(2, "big", signed=True)


def _x16(v):
    """温度 ℃ → 1/16℃ 计数；缺测返回 None。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f * 16.0


def _record_40(ts: str, f1, f2, f3, f4, t1, t2, t3, t4) -> bytes:
    """一条读数 → 40 字节存储记录（8B 时间 + 16B 频率块 + 16B 温度块）。

    频率/温度块各 16 字节：6B 标记 + 8B 数据（4 通道 int16）+ 2B 保留 0x00，
    与 0x36 存储回读的 40 字节记录布局一致（解析端 ep.parse_storage36）。
    """
    freq = _REC_FREQ_MARKER + _i16(f1) + _i16(f2) + _i16(f3) + _i16(f4) + b"\x00\x00"
    temp = _REC_TEMP_MARKER + _i16(_x16(t1)) + _i16(_x16(t2)) + _i16(_x16(t3)) + _i16(_x16(t4)) + b"\x00\x00"
    return _ts_bcd8(ts) + freq + temp


def _hex_line(raw: str) -> str:
    t = str(raw or "").replace(" ", "").replace("\n", "")
    if not t or len(t) % 2:
        return ""
    return " ".join(t[i:i + 2].upper() for i in range(0, len(t), 2))


def _frame_155(mod: bytes, bid: bytes, addr: bytes, mirror: bytes) -> bytes:
    """155 字节 0x36 存储回读帧：START 00 N 02 mod bid 0x36 addr mirror TAIL。

    长度字段 N = 总长 - 7（帧头 START+00+N 不算），帧尾 5 字节固定。
    """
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
    """把库里的原始报文反导出成十六进制文本（与原始 .txt 同格式，可再次导入/解析）。

    两个来源：
    ① reply 表 raw_hex —— 串口真实收到的原始帧（应答、采集、0x36 存储回读等）；
    ② sample 表 —— 按解析值重编码成 155 字节 0x36 存储帧（3 条记录一帧）。
    board/t0/t1/conds/type_code 与查询页一致；max_frames 防爆内存。
    """
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    n_reply = 0
    if include_replies:
        sql = ("SELECT recv_ts, raw_hex, board_no FROM reply "
               "WHERE raw_hex IS NOT NULL AND raw_hex != ''")
        args: list = []
        if board:
            sql += " AND board_no = ?"
            args.append(board)
        if type_code is not None:
            sql += " AND type_code = ?"
            args.append(int(type_code))
        if t0:
            sql += " AND recv_ts >= ?"
            args.append(t0)
        if t1:
            sql += " AND recv_ts <= ?"
            args.append(t1)
        sql += " ORDER BY recv_ts"
        for r in conn.execute(sql, args).fetchall():
            line = _hex_line(r["raw_hex"])
            if line:
                lines.append(line)
                n_reply += 1
                if max_frames and len(lines) >= max_frames:
                    break

    n_frame = 0
    if include_samples and (not max_frames or len(lines) < max_frames):
        where, args = _where(board, t0, t1, conds=conds, type_code=type_code)
        sql = ("SELECT b.board_no, b.board_type, b.module, "
               "COALESCE(b.board_full,'') AS board_full, "
               "s.ts, s.f1, s.f2, s.f3, s.f4, s.t1, s.t2, s.t3, s.t4 "
               "FROM sample s JOIN board b ON b.id = s.board_id WHERE 1=1" + where
                + " ORDER BY b.board_no, s.ts, s.seq")
        buf: list[bytes] = []
        cur_board: str | None = None
        cur_mod = b""
        cur_full = b""
        cur_addr = b"\x00\x00\x10"

        def flush() -> None:
            nonlocal n_frame
            mirror = b"".join(buf).ljust(128, b"\x45")[:128]
            lines.append(_hex_line(_frame_155(cur_mod, cur_full, cur_addr, mirror).hex()))
            n_frame += 1

        for r in conn.execute(sql, args).fetchall():
            if max_frames and len(lines) >= max_frames:
                break
            bno = r["board_no"]
            if bno != cur_board:
                if buf:
                    flush()
                    buf = []
                cur_board = bno
                code = int(r["board_type"]) if r["board_type"] not in (None, 0) else 0x04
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
            buf.append(_record_40(str(r["ts"]), r["f1"], r["f2"], r["f3"], r["f4"],
                                  r["t1"], r["t2"], r["t3"], r["t4"]))
            if len(buf) >= 3:
                flush()
                buf = []
        if buf:
            flush()

    out.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return {"out": str(out), "reply_frames": n_reply, "sample_frames": n_frame,
            "total": len(lines)}
