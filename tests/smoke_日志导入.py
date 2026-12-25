# -*- coding: utf-8 -*-
"""v1.39 GUI 冒烟：LogTab 导入旧日志 + 历史重复 seq + 日期下拉。"""
import json
import os
import pathlib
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
import 数据处理工作台 as work

tmp = pathlib.Path(tempfile.mkdtemp())
log_dir = tmp / "事件日志"
log_dir.mkdir()
# 原生历史日志：同一天两条 seq=1（触发旧版 TclError 的场景）
(log_dir / "events_20261218.jsonl").write_text(
    json.dumps({"seq": 1, "time": "2026-12-18T08:00:00+08:00", "level": "INFO",
                "category": "app", "event": "app.started", "message": "第一次启动",
                "detail": {}, "ctx": {}}, ensure_ascii=False) + "\n"
    + json.dumps({"seq": 1, "time": "2026-12-18T09:00:00+08:00", "level": "INFO",
                  "category": "app", "event": "app.started", "message": "第二次启动",
                  "detail": {}, "ctx": {}}, ensure_ascii=False) + "\n",
    encoding="utf-8")
ev = eventlog.init(log_dir)
work.EVENT_LOG = ev

raw_dir = tmp / "输出"
raw_dir.mkdir()
raw = raw_dir / "收发_20261204_155853.log"
raw.write_text(
    "2026-12-04 15:58:53.074943  info 自动落盘：收发_20261204_155853.log\n"
    "2026-12-04 15:58:56.039727  RX   53 54 41 52 54 00 03\n"
    "2026-12-04 15:58:57.000000  reply 回答 0x18 唤醒｜OK\n",
    encoding="utf-8")

messages = []
work.messagebox.showinfo = lambda *a, **k: messages.append(("info",) + a)
work.messagebox.showwarning = lambda *a, **k: messages.append(("warn",) + a)
work.messagebox.showerror = lambda *a, **k: messages.append(("err",) + a)


class FakeApp:
    def say(self, text):
        print("  say:", text)

    def log_event(self, *a, **k):
        pass

    def recent_raw_logs(self, limit=2):
        return []

    def build_event_context(self):
        return {}


root = tk.Tk()
root.withdraw()
tab = work.LogTab(root, FakeApp())
root.update_idletasks()
labels = list(tab.cb_day.cget("values"))
print("labels:", labels)
assert "今天（实时）" in labels
assert any(l.endswith("（历史）") for l in labels), labels

# 原生历史（重复 seq）应能加载
native_label = next(l for l in labels if l.endswith("（历史）"))
tab.var_day.set(native_label)
tab._on_day_changed()
root.update_idletasks()
n_native = len(tab.tree.get_children())
print("native rows:", n_native)
assert n_native == 2, n_native

# 通过 UI 方法导入旧日志（文件对话框打桩）
work.filedialog.askopenfilenames = lambda **k: (str(raw),)
tab.import_logs()
root.update_idletasks()
labels2 = list(tab.cb_day.cget("values"))
print("labels2:", labels2)
assert "2026-12-04（导入）" in labels2, labels2
assert tab.var_day.get() == "2026-12-04（导入）", tab.var_day.get()
assert len(tab.tree.get_children()) == 3, len(tab.tree.get_children())
print("messages:", messages)
assert messages and messages[-1][0] == "info" and "新增 3 条" in messages[-1][2], messages
# 再次导入：重复跳过
tab.import_logs()
root.update_idletasks()
assert "新增 0 条" in messages[-1][2], messages[-1]
# 顶栏请求宽度检查
top = tab.cb_day.master
req = top.winfo_reqwidth()
print("top reqwidth:", req)
tab.destroy()
root.destroy()
print("SMOKE OK")
