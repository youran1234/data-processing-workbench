# -*- coding: utf-8 -*-
"""v1.37 无头自测：功能测试 / 定时采集 配置按板类型保存与套用。"""
import json
import pathlib
import sys
import tempfile

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))
import debug_kit as dk

tmp = pathlib.Path(tempfile.mkdtemp())
p_ftest = tmp / "功能测试.json"
p_timer = tmp / "定时采集.json"

# 1) 功能测试配置按板类型分别保存
dk.save_ftest_cfg(p_ftest, 0x04, {"timeout_s": 7.5, "interval_ms": 800, "broadcast": True})
dk.save_ftest_cfg(p_ftest, 0x09, {"timeout_s": 3.0, "interval_ms": 0, "broadcast": False})
a = dk.load_ftest_cfg(p_ftest, 0x04)
b = dk.load_ftest_cfg(p_ftest, 0x09)
c = dk.load_ftest_cfg(p_ftest, 0x06)
assert a == {"timeout_s": 7.5, "interval_ms": 800, "broadcast": True}, a
assert b == {"timeout_s": 3.0, "interval_ms": 0, "broadcast": False}, b
assert c == {"timeout_s": 5.0, "interval_ms": 150, "broadcast": False}, c
print("[OK] 功能测试配置按板类型分别保存/读取；未配置类型回默认")

# 2) 全表写回 + 钳制
m = dk.load_ftest_map(p_ftest)
assert set(m) == {"04", "09"}, m
dk.save_ftest_map(p_ftest, {"0B": {"timeout_s": -1, "interval_ms": 999999, "broadcast": 1}})
v = dk.load_ftest_cfg(p_ftest, 0x0B)
assert v["timeout_s"] == 0.5 and v["interval_ms"] == 60000 and v["broadcast"] is True, v
print("[OK] 全表写回并钳制：超时>=0.5s、间隔<=60000ms、广播布尔化")

# 3) 定时采集按板类型保存/读取（同类型共用）
dk.save_timer_cfg(p_timer, 0x04, {"return": False, "save": True, "n": "20", "unit": "小时",
                                  "offset": "5", "count": "3", "freq": "",
                                  "sent_at": "2026-12-18 10:00:00"})
dk.save_timer_cfg(p_timer, 0x09, {"return": True, "save": False, "n": "1", "unit": "分钟",
                                  "offset": "0", "count": "1", "freq": "",
                                  "sent_at": "2026-12-18 10:05:00"})
t4 = dk.load_timer_cfg(p_timer, 0x04)
t9 = dk.load_timer_cfg(p_timer, 0x09)
t6 = dk.load_timer_cfg(p_timer, 0x06)
assert t4["n"] == "20" and t4["return"] is False and t4["sent_at"], t4
assert t9["n"] == "1" and t9["save"] is False, t9
assert t6["n"] == "10" and not t6["sent_at"], t6
print("[OK] 定时采集按板类型保存/读取；同类型共用、未配置类型回默认")

# 4) 兼容 v1.34 单份旧格式
legacy = {"sensor": "04", "board": "040000000003CF", "module": "04CF17",
          "return": True, "save": True, "n": "33", "unit": "分钟", "offset": "1",
          "count": "2", "freq": "", "sent_at": "2026-12-17 09:00:00"}
p_legacy = tmp / "定时采集旧.json"
p_legacy.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
assert dk.load_timer_cfg(p_legacy, 0x04)["n"] == "33"
assert dk.load_timer_cfg(p_legacy, 0x09)["n"] == "10"
print("[OK] v1.34 旧格式兼容：sensor 匹配才套用，不匹配回默认")

# 5) 坏文件安全回退
bad = tmp / "坏.json"
bad.write_text("{oops", encoding="utf-8")
assert dk.load_timer_cfg(bad, 0x04)["n"] == "10"
assert dk.load_ftest_cfg(bad, 0x04)["timeout_s"] == 5.0
print("[OK] 坏文件安全回退默认")

print("\nv1.37 无头自测全部通过 ✓")
