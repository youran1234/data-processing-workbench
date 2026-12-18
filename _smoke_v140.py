# -*- coding: utf-8 -*-
"""v1.40 GUI 冒烟：左侧项目列表、新建/切换项目、采集数据与数据库随项目切换。"""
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

REPO = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))
os.chdir(REPO)

import eventlog
import 振弦数据库 as db
import 振弦工作台 as work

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
    names = list(app.lb_projects.get(0, "end"))
    print("projects:", names)
    assert names == ["默认项目"], names
    assert work.PROJECT_DIR == tmp
    assert app.tab_db.db_path == tmp / "数据库" / "振弦库.db"

    app.new_project()
    app.update_idletasks()
    names = list(app.lb_projects.get(0, "end"))
    print("projects after new:", names)
    assert names == ["默认项目", "验收项目"], names
    proj_dir = tmp / "项目" / "验收项目"
    assert work.PROJECT_NAME == "验收项目"
    assert work.PROJECT_DIR == proj_dir, work.PROJECT_DIR
    assert (proj_dir / "数据库" / "振弦库.db").is_file()
    assert (proj_dir / "数据").is_dir()
    assert app.tab_db.db_path == proj_dir / "数据库" / "振弦库.db"
    assert app.var_foot_dir.get().find("验收项目") >= 0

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

    # 项目数据隔离：项目库里加一条，默认库里没有
    conn = db.connect(proj_dir / "数据库" / "振弦库.db")
    try:
        db.upsert_rows(conn, {"0001": [("2026-12-18 12:00:00.000", 1, 2, 3, 4,
                                       5.0, 6.0, 7.0, 8.0, "")]},
                       src="smoke", fulls={"0001": "08000000000001"})
    finally:
        conn.close()
    # 通过列表选择切回默认项目
    app.lb_projects.selection_clear(0, "end")
    app.lb_projects.selection_set(0)
    app._project_selected()
    app.update_idletasks()
    assert work.PROJECT_NAME == "默认项目"
    assert work.PROJECT_DIR == tmp
    assert app.tab_db.db_path == tmp / "数据库" / "振弦库.db"
    conn = db.connect(app.tab_db.db_path)
    try:
        n = conn.execute("SELECT COUNT(*) FROM sample").fetchone()[0]
    finally:
        conn.close()
    assert n == 0, n

    # 切回项目，列表选中/数据库/数据目录都恢复
    app.lb_projects.selection_clear(0, "end")
    app.lb_projects.selection_set(1)
    app._project_selected()
    app.update_idletasks()
    assert work.PROJECT_NAME == "验收项目"
    assert work.PROJECT_DIR == proj_dir
    assert app.tab_db.db_path == proj_dir / "数据库" / "振弦库.db"
    assert tuple(app.lb_projects.curselection()) == (1,)
    print("SMOKE OK")
finally:
    app.destroy()
    shutil.rmtree(tmp, ignore_errors=True)
