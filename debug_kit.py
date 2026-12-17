# -*- coding: utf-8 -*-
"""串口调试台的纯逻辑：快捷指令、自动应答、文本标记、自定义变量。

单独拆出来是为了能脱离界面直接测（见 _test_debug_kit.py），
界面只负责把它接到收发回调上。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

# ---------------------------------------------------------------- 快捷指令
DEFAULT_SNIPPETS: list[dict] = [
    {"name": "唤醒（当前设备）",
     "hex": "${mod} 02 ${mod} ${bid} 18 00 0B 00 00 03"},
    {"name": "采集数据（当前设备）",
     "hex": "${mod} 02 ${mod} ${bid} 0A 03 02 00 0B 00 00 03"},
    {"name": "读设备时间",
     "hex": "${mod} 02 ${mod} ${bid} 0B 03 02 00 0B 00 00 03"},
]

# ---------------------------------------------------------------- 文本标记
DEFAULT_MARKS: list[dict] = [
    {"word": "0x45", "color": "#B45309", "desc": "填充帧"},
    {"word": "填充", "color": "#B45309", "desc": "填充帧"},
    {"word": "失败", "color": "#DC2626", "desc": "错误"},
    {"word": "异常", "color": "#DC2626", "desc": "错误"},
    {"word": "重同步", "color": "#DC2626", "desc": "切帧异常"},
    {"word": "OK", "color": "#15803D", "desc": "成功"},
    {"word": "已连接", "color": "#15803D", "desc": "成功"},
]


def _load_json(path: Path, default):
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
    except Exception:
        pass
    return [dict(item) for item in default]


def _save_json(path: Path, items: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def load_snippets(path: Path) -> list[dict]:
    return _load_json(path, DEFAULT_SNIPPETS)


def save_snippets(path: Path, items: list[dict]) -> None:
    _save_json(path, items)


def load_rules(path: Path) -> list[dict]:
    return _load_json(path, [])


def save_rules(path: Path, items: list[dict]) -> None:
    _save_json(path, items)


def load_devices(path: Path) -> list[dict]:
    """常用设备清单：[{name, module, board, note}]，board 是 7 字节完整板号。"""
    return _load_json(path, [])


def save_devices(path: Path, items: list[dict]) -> None:
    _save_json(path, items)


def device_label(d: dict) -> str:
    """下拉里显示的文本：备注/名称 · 短号 · 通讯号。"""
    box = d.get("board", "")
    dev = box[-4:] if len(box) >= 4 else box
    name = d.get("name") or dev or "—"
    mod = d.get("module") or "—"
    return f"{name} · {dev} · {mod}"


def load_marks(path: Path) -> list[dict]:
    return _load_json(path, DEFAULT_MARKS)


def save_marks(path: Path, items: list[dict]) -> None:
    _save_json(path, items)


# ---------------------------------------------------------------- 主页快捷按钮 / 定时采集设置（v1.34）
DEFAULT_HOME_BUTTONS: list[dict] = [
    {"label": "唤醒", "code": "18", "params": ""},
    {"label": "采集数据", "code": "0A", "params": ""},
]


def load_home_buttons(path: Path) -> list[dict]:
    """主页快捷按钮 [{label, code(2位HEX), params(HEX, 空=用协议默认)}。"""
    items = _load_json(path, DEFAULT_HOME_BUTTONS)
    out: list[dict] = []
    for it in items:
        code = str(it.get("code", "")).replace("0x", "").upper()
        try:
            int(code, 16)
        except ValueError:
            continue
        out.append({"label": str(it.get("label") or code), "code": code,
                    "params": str(it.get("params", ""))})
    return out or [dict(b) for b in DEFAULT_HOME_BUTTONS]


def save_home_buttons(path: Path, items: list[dict]) -> None:
    _save_json(path, items)


DEFAULT_TIMER_CFG: dict = {"sensor": "", "board": "", "module": "",
                           "return": True, "save": True, "n": "10",
                           "unit": "分钟", "offset": "2", "count": "1",
                           "freq": "", "sent_at": ""}


def load_timer_cfg(path: Path) -> dict:
    """定时采集设置（单份，按 传感器+板号 匹配则自动套用；发送成功后回写）。"""
    out = dict(DEFAULT_TIMER_CFG)
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k in DEFAULT_TIMER_CFG:
                    if k in data:
                        out[k] = data[k]
    except Exception:
        pass
    return out


def save_timer_cfg(path: Path, cfg: dict) -> None:
    merged = dict(DEFAULT_TIMER_CFG)
    merged.update({k: v for k, v in (cfg or {}).items() if k in DEFAULT_TIMER_CFG})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")


DEFAULT_DISPLAY_CFG: dict = {"win_min": 5, "win_max": 180}


def load_display_cfg(path: Path) -> dict:
    """看板 X 轴固定显示窗口（分钟）：win_min=最小显示，win_max=最大显示。"""
    out = dict(DEFAULT_DISPLAY_CFG)
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k in DEFAULT_DISPLAY_CFG:
                    if k in data:
                        try:
                            out[k] = int(data[k])
                        except (TypeError, ValueError):
                            pass
    except Exception:
        pass
    return out


def save_display_cfg(path: Path, cfg: dict) -> None:
    merged = dict(DEFAULT_DISPLAY_CFG)
    for k in DEFAULT_DISPLAY_CFG:
        if k in (cfg or {}):
            try:
                merged[k] = int(cfg[k])
            except (TypeError, ValueError):
                pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")

# ---------------------------------------------------------------- 变量替换
_VAR = re.compile(r"\$\{(\w+)\}")


def apply_vars(text: str, ctx: dict) -> str:
    """把 ${name} 换成 ctx[name]；未定义的变量原样留着，方便一眼看出漏了什么。"""
    if not text:
        return text

    def repl(m: re.Match) -> str:
        key = m.group(1)
        if key not in ctx:
            return m.group(0)
        val = ctx[key]
        return val if isinstance(val, str) else str(val)

    return _VAR.sub(repl, text)


# ---------------------------------------------------------------- 自动应答
def parse_hex(text: str) -> bytes:
    """宽松 HEX 解析：允许空格/逗号/0x 前缀；变量应先替换掉。"""
    t = text.replace(",", " ").replace("0x", " ").replace("0X", " ")
    t = "".join(t.split())
    if not t:
        return b""
    if len(t) % 2:
        raise ValueError("十六进制位数是奇数")
    return bytes.fromhex(t)


def _as_bytes(rule: dict) -> bytes:
    if rule.get("is_hex", True):
        return parse_hex(rule.get("match", ""))
    return (rule.get("match", "") or "").encode("utf-8", "ignore")


def rule_matches(rule: dict, data: bytes) -> bool:
    """按 match_type 判断一包收到的字节是否命中规则。"""
    if not rule.get("enabled", True):
        return False
    kind = rule.get("match_type", "contains")
    if not data:
        return False
    if kind == "regex":
        pattern = rule.get("match", "")
        if not pattern:
            return False
        try:
            if rule.get("is_hex", True):
                # 按"字节文本"匹配：把收到的数据转成 "53 54 41 ..." 再套正则，
                # 这样 . / .* / .. 这些写法都直观可用
                text = " ".join(f"{b:02X}" for b in data)
                return re.search(pattern, text, re.IGNORECASE) is not None
            return re.search(pattern, data.decode("utf-8", "ignore")) is not None
        except re.error:
            return False
    needle = _as_bytes(rule)
    if not needle:
        return False
    if kind == "prefix":
        return data.startswith(needle)
    return needle in data


def build_reply(rule: dict, ctx: dict | None = None) -> bytes:
    text = apply_vars(rule.get("reply", ""), ctx or {})
    try:
        return parse_hex(text)
    except ValueError:
        return b""


class AutoReply:
    """收到数据就按规则回发。带冷却，避免一条数据触发一串重复应答。"""

    def __init__(self, rules: list[dict], cooldown: float = 1.0):
        self.rules = rules
        self.cooldown = cooldown
        self._last: dict[int, float] = {}

    def feed(self, data: bytes, now: float, ctx: dict | None = None) -> list[tuple[dict, bytes]]:
        hits: list[tuple[dict, bytes]] = []
        for i, rule in enumerate(self.rules):
            if not rule_matches(rule, data):
                continue
            last = self._last.get(i, -1e9)
            if now - last < self.cooldown:
                continue
            reply = build_reply(rule, ctx)
            if not reply:
                continue
            self._last[i] = now
            hits.append((rule, reply))
        return hits


# ---------------------------------------------------------------- 文本标记
def mark_line(line: str, marks: list[dict]) -> tuple[str, str]:
    """返回 (命中的标签名, 颜色)；没命中返回 ("", "")。"""
    for m in marks:
        word = m.get("word") or ""
        if word and word in line:
            return (m.get("desc") or "mark"), (m.get("color") or "#B45309")
    return "", ""
