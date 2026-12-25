# -*- coding: utf-8 -*-
"""v1.47 GUI 冒烟：阿里云采集页可创建、配置保存、设备列表、事件区与独立项目。"""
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

tmp = pathlib.Path(tempfile.mkdtemp(prefix="vw147gui_")).resolve()
work.APP_DIR = tmp
work.PROJECT_DIR = tmp
work.PROJECT_NAME = "默认项目"
work.EVENT_LOG = eventlog.init(tmp / "事件日志")

shown = []
work.messagebox.showinfo = lambda *a, **k: shown.append(("info", a))
work.messagebox.showwarning = lambda *a, **k: shown.append(("warn", a))
work.messagebox.showerror = lambda *a, **k: shown.append(("error", a))

app = work.App()
app.update()
try:
    tabs = [app.nb.tab(i, "text") for i in range(app.nb.index("end"))]
    assert tabs == ["① 实时监测", "② 分析", "③ 数据库", "④ 阿里云采集"], tabs
    assert not any(p.get("name") == "阿里云采集" for p in app.project_store.projects), \
        "未打开云页前不应自动创建阿里云采集项目"
    app.select_tab(3)
    app.update()
    tab = app.tab_cloud
    assert app.nb.index(app.nb.select()) == 3
    assert hasattr(tab, "tree") and hasattr(tab, "log_text")
    assert hasattr(tab, "_on_save") and hasattr(tab, "_on_trigger_all")
    assert any(p.get("name") == "阿里云采集" for p in app.project_store.projects)

    # 配置保存与设备列表刷新（不实际连接 Chrome/不触发网络）
    tab.var_instance.set("iot-060a02ah")
    tab.var_region.set("cn-shanghai")
    tab.var_product_key.set("g4mtQ5bcBrI")
    tab.var_product_name.set("pd04")
    tab.var_port.set("9222")
    tab.var_conc.set("2")
    tab.var_rps.set("2")
    cfg = tab._build_config()
    cfg["devices"] = [{"device": "04000000000341", "product_key": "g4mtQ5bcBrI",
                       "product_name": "pd04", "enabled": True,
                       "interval_sec": 300, "lookback_min": 15}]
    tab.aliyun.update_config(cfg)
    tab._refresh_tree(force=True)
    app.update()
    kids = tab.tree.get_children("")
    assert len(kids) == 1 and tab.tree.item(kids[0], "values")[1] == "04000000000341", kids
    assert "尚未拉取" in tab.tree.item(kids[0], "values")[7]
    tab._on_save()
    assert any(kind == "info" for kind, _ in shown), shown
    assert tab.var_login_status.get() == "配置已保存"
    assert tab.log_text.get("1.0", "end").strip()
    print("tab:", tabs)
    print("tree:", tab.tree.item(kids[0], "values"))
    print("projects:", [p.get("name") for p in app.project_store.projects])
    print("SMOKE v147 OK")
finally:
    try:
        app._on_close()
    except Exception:
        try:
            app.destroy()
        except Exception:
            pass
