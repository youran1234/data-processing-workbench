# -*- coding: utf-8 -*-
"""v1.45 GUI 冒烟：主标签合并（分析）、事件日志移入设置、UTC 配置页移除、实时监测右侧操作面板与可隐藏收发栏。"""
import os
import pathlib
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
os.chdir(REPO)

import eventlog
import 数据处理工作台 as work

tmp = pathlib.Path(tempfile.mkdtemp(prefix="vw145gui_")).resolve()
work.APP_DIR = tmp
work.PROJECT_DIR = tmp
work.PROJECT_NAME = "默认项目"
work.EVENT_LOG = eventlog.init(tmp / "事件日志")

work.messagebox.showinfo = lambda *a, **k: None
work.messagebox.showwarning = lambda *a, **k: None
work.messagebox.showerror = lambda *a, **k: None

app = work.App()
app.update()

# 1) 主标签：实时监测 / 分析 / 数据库 / 阿里云采集
tabs = [app.nb.tab(i, "text") for i in range(app.nb.index("end"))]
print("main tabs:", tabs)
assert tabs == ["① 实时监测", "② 分析", "③ 数据库", "④ 阿里云采集"], tabs
assert not hasattr(app, "tab_utc"), "UTC 配置页应已移除"
assert not hasattr(app, "tab_log"), "事件日志不应留在主标签"
assert app.nb.select() == str(app.tab_mon)
assert app.tab_db.db_path == tmp / "数据库" / "振弦库.db"
assert hasattr(app, "tab_cloud")
app.select_tab(3)
app.update()
assert app.nb.index(app.nb.select()) == 3
assert app.tab_cloud.var_instance.get() == ""
app.tab_cloud.on_shown()
app.update()
assert any(p.get("name") == "阿里云采集" for p in app.project_store.projects)
app.select_tab(0)

# 2) 分析页内部的三个子标签
sub = [app.analysis_nb.tab(i, "text") for i in range(app.analysis_nb.index("end"))]
print("analysis sub tabs:", sub)
assert sub == ["文件解析", "文件对比", "AI 分析"], sub
app.select_analysis_tab(2)
assert app.nb.index(app.nb.select()) == 1
assert app.analysis_nb.index(app.analysis_nb.select()) == 2
app.select_analysis_tab(0)
assert app.nb.index(app.nb.select()) == 1
assert app.analysis_nb.index(app.analysis_nb.select()) == 0

# 3) 数据库页仍可正常通过 app.nb 切换到索引 2
app.select_tab(2)
assert app.nb.index(app.nb.select()) == 2
app.select_tab(0)

# 4) 实时监测：曲线图在左、操作面板在右；收发栏可隐藏/显示
mon = app.tab_mon
assert hasattr(mon, "body_paned") and hasattr(mon, "ops_canvas")
assert str(mon.work) in mon.body_paned.panes()
assert str(mon.bottom) in mon.body_paned.panes()
assert mon.ops_canvas.winfo_rootx() > mon.canvas.winfo_rootx(), (
    mon.ops_canvas.winfo_rootx(), mon.canvas.winfo_rootx())
assert int(mon.log_text.cget("height")) >= 11
mon.var_shown.set(False)
mon._toggle_log()
app.update_idletasks()
assert str(mon.bottom) not in mon.body_paned.panes()
assert not mon.log_frame.winfo_manager()
mon.var_shown.set(True)
mon._toggle_log()
app.update_idletasks()
assert str(mon.bottom) in mon.body_paned.panes()
assert mon.log_frame.winfo_manager()

# 5) 设置中的事件日志页
dlg = work.SettingsDialog(app, tmp / "ai_config.json",
                          on_saved=app._settings_saved, app_dir=tmp)
dlg.update()
try:
    assert "log" in dlg._page_frames
    assert "log" in dlg._nav_btns
    dlg.show_page("log")
    dlg.update()
    assert dlg.log_tab.winfo_ismapped()
    log_tab = dlg.log_tab
    assert hasattr(log_tab, "cleanup")
    log_tab.refresh()
    # 确认两行工具栏 / 并排详情都存在
    assert hasattr(log_tab, "detail") and hasattr(log_tab, "tree")
finally:
    dlg.destroy()
app.update()
assert log_tab._cleaned is True, "关闭设置后事件日志应清理定时器和订阅"
print("SMOKE v145 OK")
