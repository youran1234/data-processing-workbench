# -*- coding: utf-8 -*-
"""v1.40 无头自检：项目管理（每项目独立目录/数据库/采集数据）+ 主板号解析板类型。"""
import json
import os
import pathlib
import shutil
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "src"))
os.chdir(HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import pandas as pd
import 项目管理 as pm
import 振弦数据库 as db
import 数据处理工作台 as work

FAIL = 0


def check(name, cond, detail=""):
    global FAIL
    print(f"{'✓' if cond else '✗'} {name}" + (f"  [{detail}]" if detail else ""))
    if not cond:
        FAIL += 1


tmp = pathlib.Path(tempfile.mkdtemp(prefix="vw140_"))
try:
    # ---- 1) 默认项目兼容旧目录与老库
    st = pm.ProjectStore(tmp)
    dft = st.active_project()
    check("default project record", dft["id"] == "default" and dft["name"] == "默认项目"
          and dft["dir"] == "", str(dft))
    check("default path == app_dir", st.active_path() == tmp.resolve(), str(st.active_path()))
    check("default db path", st.active_db_path() == tmp.resolve() / "数据库" / "振弦库.db")
    check("default data dir", st.active_data_dir() == tmp.resolve() / "数据")

    # ---- 2) 新建项目：目录/数据库/数据目录 + 注册表落盘
    rec = st.create("项目甲")
    root = st.path_of(rec)
    check("project name", rec["name"] == "项目甲", str(rec))
    check("project dir under 项目/", root.parent == tmp.resolve() / "项目", str(root))
    check("project db exists", (root / "数据库" / "振弦库.db").is_file())
    check("project data dir", (root / "数据").is_dir())
    check("registry saved", (tmp / "配置" / "项目列表.json").is_file())
    st2 = pm.ProjectStore(tmp)
    check("reload projects", any(p["name"] == "项目甲" for p in st2.projects),
          str([p["name"] for p in st2.projects]))
    try:
        st.create("项目甲")
        check("duplicate rejected", False)
    except ValueError:
        check("duplicate rejected", True)
    try:
        st.create("   ")
        check("empty rejected", False)
    except ValueError:
        check("empty rejected", True)

    # ---- 3) 项目间数据库完全隔离（样本 + 应答）
    root2 = st2.path_of(next(p for p in st2.projects if p["name"] == "项目甲"))
    conn_def = db.connect(st2.active_db_path())
    conn_a = db.connect(pm.project_db_path(root2))
    try:
        db.upsert_rows(conn_def, {"0001": [("2026-12-18 10:00:00.000", 1000, 2000, 3000, 4000,
                                            20.0, 21.0, 22.0, 23.0, "")]},
                       src="t", fulls={"0001": "04000000000001"})
        db.upsert_rows(conn_a, {"0001": [("2026-12-18 10:00:00.000", 1100, 2100, 3100, 4100,
                                          24.0, 25.0, 26.0, 27.0, "")]},
                       src="t", fulls={"0001": "04000000000001"})
        db.insert_reply(conn_a, {"cmd": 0x18, "payload_hex": "4F 4B",
                                 "summary": "OK", "raw_hex": "00"}, src="t")
        n_def = conn_def.execute("SELECT COUNT(*) FROM sample_04").fetchone()[0]
        n_a = conn_a.execute("SELECT COUNT(*) FROM sample_04").fetchone()[0]
        r_a = conn_a.execute("SELECT COUNT(*) FROM reply").fetchone()[0]
        f_def = conn_def.execute("SELECT freq_ch1 FROM sample_04").fetchone()[0]
        f_a = conn_a.execute("SELECT freq_ch1 FROM sample_04").fetchone()[0]
        check("sample counts isolated", n_def == 1 and n_a == 1, f"{n_def}/{n_a}")
        check("sample values isolated", f_def == 1000 and f_a == 1100, f"{f_def}/{f_a}")
        check("reply isolated", r_a == 1)
    finally:
        conn_def.close()
        conn_a.close()

    # ---- 4) 切换/移除
    st.set_active(rec["id"])
    st3 = pm.ProjectStore(tmp)
    check("active persisted", st3.active_id == rec["id"], st3.active_id)
    rem = st3.remove(rec["id"])
    check("remove keeps data dir", root.is_dir() and (root / "数据库" / "振弦库.db").is_file())
    check("remove switches active to default", st3.active_id == "default" and rem["id"] == rec["id"])
    try:
        st3.remove("default")
        check("default not removable", False)
    except ValueError:
        check("default not removable", True)

    # ---- 5) 主板号解析板类型
    check("board_type 14位 HEX 首字节", db.board_type_from_full("06000000000001") == 6)
    check("board_type 去空格/0x/小写", db.board_type_from_full("0x 0c 00 00 00 00 00 1a") == 12)
    check("board_type 短号不分析", db.board_type_from_full("0001") is None)
    check("board_type 非14位返回 None", db.board_type_from_full("0400000000000199") is None)
    check("board_type 非法类型返回 None", db.board_type_from_full("FF000000000001") is None)

    type_db = tmp / "类型测试" / "振弦库.db"
    conn = db.connect(type_db)
    try:
        conn.execute(
            "INSERT INTO board(board_no, board_type, module, board_full, updated_at) "
               "VALUES (?,?,?,?,?)", ("T001", 9, "060118", "06000000000001", "2026-12-18"))
        conn.commit()
        n_fix = db.normalize_board_types(conn)
        kind = conn.execute("SELECT board_type FROM board WHERE board_no='T001'").fetchone()[0]
        check("normalize existing wrong type", n_fix == 1 and kind == 6, f"{n_fix}/{kind}")
        # upsert 新板：按完整板号解析
        db.upsert_rows(conn, {"0C00000000019A": [("2026-12-18 10:00:00.000", 1, 2, 3, 4,
                                                 5.0, 6.0, 7.0, 8.0, "")]},
                       src="t", fulls={"0C00000000019A": "0C00000000019A"})
        k2 = conn.execute("SELECT board_type FROM board WHERE board_no='0C00000000019A'").fetchone()[0]
        check("upsert derives type from full", k2 == 12, str(k2))
        # 已有板 full 变化后类型同步变化
        db.upsert_rows(conn, {"0C00000000019A": [("2026-12-18 10:00:01.000", 1, 2, 3, 4,
                                                 5.0, 6.0, 7.0, 8.0, "")]},
                       src="t", fulls={"0C00000000019A": "0900000000001A"})
        k3 = conn.execute("SELECT board_type FROM board WHERE board_no='0C00000000019A'").fetchone()[0]
        check("upsert re-derives on full change", k3 == 9, str(k3))
    finally:
        conn.close()
    # connect 自动校正
    conn = db.connect(type_db)
    try:
        conn.execute("UPDATE board SET board_type=4 WHERE board_no='T001'")
        conn.commit()
    finally:
        conn.close()
    conn = db.connect(type_db)
    try:
        kind = conn.execute("SELECT board_type FROM board WHERE board_no='T001'").fetchone()[0]
        check("connect auto-normalizes", kind == 6, str(kind))
    finally:
        conn.close()

    # ---- 6) 工作台路径助手跟随当前项目根
    old_dir, old_name = work.PROJECT_DIR, work.PROJECT_NAME
    try:
        work.PROJECT_DIR = tmp / "项目" / "测试"
        check("work._project_db", work._project_db() == tmp / "项目" / "测试" / "数据库" / "振弦库.db")
    finally:
        work.PROJECT_DIR, work.PROJECT_NAME = old_dir, old_name

    # ---- 7) CSV 导入也按完整板号解析类型
    csv_path = tmp / "mon.csv"
    pd.DataFrame([{"设备": "0002", "完整板号": "0B000000000002",
                   "时间": "2026-12-18 10:00:00", "温度1(℃)": 20.0}]).to_csv(
        csv_path, index=False, encoding="utf-8-sig")
    conn = db.connect(tmp / "CSV测试" / "振弦库.db")
    try:
        db.import_monitor_csv(conn, csv_path)
        r = conn.execute("SELECT board_type FROM board WHERE board_no='0B000000000002'").fetchone()
        check("monitor csv full -> type", r is not None and r[0] == 11, str(dict(r) if r else None))
    finally:
        conn.close()
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print("FAIL =", FAIL)
sys.exit(1 if FAIL else 0)
