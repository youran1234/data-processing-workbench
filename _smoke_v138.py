# -*- coding: utf-8 -*-
"""v1.38 GUI 冒烟：ExportDialog 高级导出全链路（无头桌面，弹窗全部打桩）。"""
import datetime as dt
import os
import pathlib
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

import 振弦工作台 as work
import 振弦数据库 as db

tmp = pathlib.Path(tempfile.mkdtemp())
conn = db.connect(tmp / "t.db")
conn.execute("INSERT INTO board(board_no, board_type, module, first_ts, last_ts, n_rows)"
             " VALUES ('041234', 4, '04D917', '2026-12-17 08:00:00.000', '2026-12-17 09:00:00.000', 4)")
bid = conn.execute("SELECT id FROM board").fetchone()[0]
for i, ts in enumerate(("2026-12-17 08:01:00.000", "2026-12-17 08:02:00.000",
                        "2026-12-17 08:03:00.000", "2026-12-17 08:04:00.000")):
    conn.execute("INSERT INTO sample(board_id, ts, f1, f2, f3, f4, t1, t2, t3, t4)"
                 " VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (bid, ts, 1000 + i, 1010 + i, None, None, 20.5 + i, None, None, None))
conn.execute("INSERT INTO reply(recv_ts, board_no, type_code, cmd, cmd_name, raw_hex)"
             " VALUES ('2026-12-17 08:05:00.000','041234',4,17,'读版本',"
             "'53 54 41 52 54 00 19 02 04 D9 17 04 00 00 00 01 23 11 56 31 2E 30 00 0B 00 00 03')")
conn.commit()
conn.close()

# 弹窗全部打桩，避免阻塞
work.messagebox.showinfo = lambda *a, **k: None
work.messagebox.showwarning = lambda *a, **k: None
work.messagebox.showerror = lambda *a, **k: None


class FakeApp:
    def say(self, text):
        print("  say:", text)

    def log_event(self, *a, **k):
        pass


class FakeTab:
    db_path = tmp / "t.db"
    app = FakeApp()
    _type_labels = {"全部类型": 0, "04 应力应变": 4}

    def _selected(self):
        return "041234"

    def _current_filter(self):
        return {"t0": None, "t1": None, "conds": []}

    def _filter_text(self, f):
        return ""


root = tk.Tk()
root.withdraw()
tab = FakeTab()
tab.var_type = tk.StringVar(value="全部类型")
dlg = work.ExportDialog(root, tab, {"t0": None, "t1": None, "conds": []})
dlg.var_board.set("041234")
dlg.var_out.set(str(tmp / "out"))
dlg.c_raw.set(True)
dlg.c_wide.set(True)
dlg.c_stat.set(True)
dlg.c_frame.set(True)
dlg.c_chart.set(True)
dlg.var_split.set(True)   # 按板类型分目录
channels = dlg._channels()
captured = {}
dlg._done = lambda made, err, meta: captured.update(made=made, err=err, meta=meta)
dlg._work(pathlib.Path(dlg.var_out.get()), "041234", 4, None, None, [], channels,
          {"board": "041234", "type": 4, "out": dlg.var_out.get()})
for _ in range(20):
    root.update()
print("err:", captured.get("err"))
print("made:", captured.get("made"))

outdir = tmp / "out" / "04_应力应变"
made = sorted(p.name for p in outdir.iterdir()) if outdir.exists() else []
print("files:", made)
need = ["处理数据_宽表_041234_频率CH1.xlsx", "原始数据_041234_频率CH1.xlsx",
        "原始报文_041234.txt", "统计摘要_041234.xlsx", "交互图表_041234.html"]
missing = [n for n in need if n not in made]
html_ok = (outdir / "交互图表_041234.html").exists() and \
    "<html" in (outdir / "交互图表_041234.html").read_text(encoding="utf-8")[:500]
print("html_ok:", html_ok)
dlg.destroy()
root.destroy()
if missing or not html_ok:
    print("SMOKE FAIL", missing, html_ok)
    sys.exit(1)
print("SMOKE OK")
