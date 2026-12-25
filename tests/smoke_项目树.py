# -*- coding: utf-8 -*-
"""v1.40/v1.44 GUI 冒烟：左侧项目树、新建/切换项目、项目类型展开与点击、数据库随项目切换。"""
import os
import pathlib
import shutil
import sys
import tempfile
import tkinter as tk

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
os.chdir(REPO)

import eventlog
import 振弦数据库 as db
import 数据处理工作台 as work

tmp = pathlib.Path(tempfile.mkdtemp(prefix="vw140gui_")).resolve()
work.APP_DIR = tmp
work.PROJECT_DIR = tmp
work.PROJECT_NAME = "默认项目"
work.EVENT_LOG = eventlog.init(tmp / "事件日志")

work.messagebox.showinfo = lambda *a, **k: None
work.messagebox.showwarning = lambda *a, **k: None
work.messagebox.showerror = lambda *a, **k: None
work.simpledialog.askstring = lambda *a, **k: "验收项目"

app = work.App()
app.update_idletasks()
try:
    roots = app.project_tree.get_children("")
    print("roots:", [(i, app.project_tree.item(i, "text")) for i in roots])
    assert roots == ("proj:default",), roots
    assert app.project_tree.item("proj:default", "text") == "+ 默认项目", app.project_tree.item("proj:default", "text")
    assert work.PROJECT_DIR == tmp
    assert app.tab_db.db_path == tmp / "数据库" / "振弦库.db"

    app.new_project()
    app.update_idletasks()
    roots = app.project_tree.get_children("")
    texts = [app.project_tree.item(i, "text") for i in roots]
    print("roots after new:", texts)
    assert len(roots) == 2 and texts[0] == "+ 默认项目" and texts[1].startswith("- 验收项目"), texts
    new_iid = roots[1]
    new_pid = new_iid.split(":", 1)[1]
    proj_dir = tmp / "项目" / "验收项目"
    assert work.PROJECT_NAME == "验收项目"
    assert work.PROJECT_DIR == proj_dir, work.PROJECT_DIR
    assert (proj_dir / "数据库" / "振弦库.db").is_file()
    assert (proj_dir / "数据").is_dir()
    assert app.tab_db.db_path == proj_dir / "数据库" / "振弦库.db"
    assert app.var_foot_dir.get().find("验收项目") >= 0
    assert tuple(app.project_tree.selection()) == (new_iid,)

    # 采集保存到项目自己的 数据/ 与数据库
    app.tab_mon.var_db.set(True)
    rec = app.tab_mon._new_recorder()
    csv_path = pathlib.Path(rec.csv_path)
    rec_db = rec.db_path
    rec.close()
    print("recorder:", csv_path, rec_db)
    assert csv_path.parent == proj_dir / "数据", csv_path
    assert csv_path.is_file()
    assert pathlib.Path(rec_db) == proj_dir / "数据库" / "振弦库.db", rec_db

    # 项目数据隔离：在项目库里加 08 和 06 两种板；默认库没有
    conn = db.connect(proj_dir / "数据库" / "振弦库.db")
    try:
        db.upsert_records(conn, {
            "08000000000001": [{"ts": "2026-12-18 12:00:00.000", "values": {"原始值": "x"}}],
            "06000000000001": [{"ts": "2026-12-18 12:00:01.000", "values": {"激光(m)": 2.1}}],
        }, src="smoke", fulls={"08000000000001": "08000000000001", "06000000000001": "06000000000001"})
    finally:
        conn.close()

    # 展开项目：根节点文字变成 '-'，下面出现该项目的板类型节点
    app._expanded_projects.add(new_pid)
    app._reload_projects()
    app.update_idletasks()
    assert app.project_tree.item(new_iid, "text").startswith("- "), app.project_tree.item(new_iid, "text")
    kids = app.project_tree.get_children(new_iid)
    kid_texts = [app.project_tree.item(i, "text") for i in kids]
    print("kids:", kids, kid_texts)
    assert any("06 激光位移（1 块）" in t for t in kid_texts), kid_texts
    assert any("08 空气（1 块）" in t for t in kid_texts), kid_texts

    # 点击板类型：切到该类型并只显示该类型板
    app.open_project_type(new_pid, 6)
    app.update_idletasks()
    assert app.tab_db.var_type.get().startswith("06 "), app.tab_db.var_type.get()
    rows = app.tab_db.tree.get_children("")
    board_names = [app.tab_db.tree.item(i, "values")[0] for i in rows]
    assert board_names == ["（全部）", "06000000000001"], board_names
    assert tuple(app.project_tree.selection()) == (f"kind:{new_pid}:6",)
    assert app.nb.index(app.nb.select()) == 2
    vals = app.tab_db.tree.item(rows[1], "values")
    # 选中（全部）后预览表应已加载该类型数据
    app.tab_db.select_board("06000000000001")
    app.tab_db.load_page()
    app.update_idletasks()
    pv_rows = app.tab_db.pv.get_children("")
    assert len(pv_rows) == 1, pv_rows
    pv_vals = app.tab_db.pv.item(pv_rows[0], "values")
    print("pv:", app.tab_db._pv_value_cols, pv_vals)
    assert app.tab_db._pv_value_cols == ["激光(m)"], app.tab_db._pv_value_cols
    assert pv_vals[2] == "2.1", pv_vals

    # 切回默认项目：数据库/目录随之切换，默认 sample_04 为空
    app.switch_project("default")
    app.update_idletasks()
    assert work.PROJECT_NAME == "默认项目"
    assert work.PROJECT_DIR == tmp
    assert app.tab_db.db_path == tmp / "数据库" / "振弦库.db"
    conn = db.connect(app.tab_db.db_path)
    try:
        n = conn.execute("SELECT COUNT(*) FROM sample_04").fetchone()[0]
    finally:
        conn.close()
    assert n == 0, n
    assert app.project_tree.item(new_iid, "text").startswith("- "), app.project_tree.item(new_iid, "text")
    assert app.project_tree.item(new_iid, "open") in (True, 1)

    # 切回项目，数据库/类型树恢复；再收起项目
    app.switch_project(new_pid)
    app.update_idletasks()
    assert work.PROJECT_NAME == "验收项目"
    assert work.PROJECT_DIR == proj_dir
    assert app.tab_db.db_path == proj_dir / "数据库" / "振弦库.db"
    app._expanded_projects.discard(new_pid)
    app._reload_projects()
    app.update_idletasks()
    assert app.project_tree.item(new_iid, "text").startswith("+ "), app.project_tree.item(new_iid, "text")
    assert app.project_tree.get_children(new_iid) == ()
    print("SMOKE OK")
finally:
    app.destroy()
    shutil.rmtree(tmp, ignore_errors=True)
