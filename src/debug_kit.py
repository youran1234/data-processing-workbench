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


DEFAULT_TIMER_CFG: dict = {"sensor": "", "return": True, "save": True, "n": "10",
                           "unit": "分钟", "offset": "2", "count": "1",
                           "freq": "", "sent_at": ""}

_TIMER_KEYS = set(DEFAULT_TIMER_CFG)


def _cfg_key(sensor_code) -> str:
    """板类型 → 两位大写类型码（例 04）；解析不了返回空串。"""
    try:
        return f"{int(sensor_code):02X}"
    except (TypeError, ValueError):
        return ""


def load_timer_cfg(path: Path, sensor_code=None) -> dict:
    """取某板类型上次的定时采集设置（v1.37：按类型保存，同类型所有板共用）。

    兼容 v1.34 的单份旧格式：文件还是 {sensor, board, ...} 时，
    仅当旧记录的类型码与查询类型一致才返回，否则回退默认值。
    """
    out = dict(DEFAULT_TIMER_CFG)
    key = _cfg_key(sensor_code)
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                picked = None
                if key and isinstance(data.get(key), dict):
                    picked = data[key]
                elif isinstance(data.get("return"), bool) or "n" in data:
                    # v1.34 旧格式：单份 dict，sensor 匹配才当作该类型的历史配置
                    if not key or str(data.get("sensor") or "").upper() == key:
                        picked = data
                if isinstance(picked, dict):
                    for k in _TIMER_KEYS:
                        if k in picked:
                            out[k] = picked[k]
    except Exception:
        pass
    if key:
        out["sensor"] = key
    return out


def save_timer_cfg(path: Path, sensor_code, cfg: dict) -> None:
    """按板类型写回定时采集设置：文件 = {"04": {…}, "09": {…}, …}。"""
    key = _cfg_key(sensor_code) or str(cfg.get("sensor") or "").upper()[:2] or "00"
    merged = dict(DEFAULT_TIMER_CFG)
    merged.update({k: v for k, v in (cfg or {}).items() if k in _TIMER_KEYS})
    merged["sensor"] = key
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    data[key] = merged
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


DEFAULT_FTEST_CFG: dict = {"timeout_s": 5.0, "interval_ms": 150, "broadcast": False}

_FTEST_KEYS = set(DEFAULT_FTEST_CFG)


def load_ftest_map(path: Path) -> dict:
    """功能测试配置全表：{类型码: {timeout_s, interval_ms, broadcast}}。"""
    out: dict = {}
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in data.items():
                    if isinstance(k, str) and len(k) == 2 and isinstance(v, dict):
                        out[k.upper()] = {fk: v[fk] for fk in _FTEST_KEYS if fk in v}
    except Exception:
        pass
    return out


def save_ftest_map(path: Path, m: dict) -> None:
    """写回功能测试配置全表（对每个类型做类型强转与钳制）。"""
    data: dict = {}
    for k, v in (m or {}).items():
        key = _cfg_key(k) or str(k).upper()[:2]
        if not key:
            continue
        merged = dict(DEFAULT_FTEST_CFG)
        for fk in _FTEST_KEYS:
            if fk in (v or {}):
                try:
                    if fk == "timeout_s":
                        merged[fk] = max(0.5, float(v[fk]))
                    elif fk == "interval_ms":
                        merged[fk] = max(0, min(60000, int(v[fk])))
                    else:
                        merged[fk] = bool(v[fk])
                except (TypeError, ValueError):
                    pass
        data[key] = merged
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def load_ftest_cfg(path: Path, sensor_code=None) -> dict:
    """某板类型上次的功能测试设置（检测超时秒 / 步间发送间隔 ms / 广播模式）。"""
    out = dict(DEFAULT_FTEST_CFG)
    key = _cfg_key(sensor_code)
    try:
        if path.exists() and key:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get(key), dict):
                for fk in _FTEST_KEYS:
                    if fk in data[key]:
                        out[fk] = data[key][fk]
    except Exception:
        pass
    try:
        out["timeout_s"] = max(0.5, float(out["timeout_s"]))
        out["interval_ms"] = max(0, min(60000, int(out["interval_ms"])))
        out["broadcast"] = bool(out["broadcast"])
    except (TypeError, ValueError):
        out = dict(DEFAULT_FTEST_CFG)
    return out


def save_ftest_cfg(path: Path, sensor_code, cfg: dict) -> None:
    """把某板类型本次功能测试用到的设置写回（对话框点「开始测试」时调用）。"""
    m = load_ftest_map(path)
    key = _cfg_key(sensor_code) or "00"
    merged = dict(DEFAULT_FTEST_CFG)
    for fk in _FTEST_KEYS:
        if fk in (cfg or {}):
            merged[fk] = cfg[fk]
    m[key] = merged
    save_ftest_map(path, m)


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


# ---------------------------------------------------------------- 命令间隔（v1.36）
# 默认间隔（毫秒）：一条指令发完后、下一条指令发出前等待的时间。
DEFAULT_CMD_INTERVAL_MS = 150
DEFAULT_CMD_INTERVALS: dict = {
    "default": DEFAULT_CMD_INTERVAL_MS,
    0x18: 300,   # 唤醒
    0x0A: 600,   # 采集
    0x0F: 600,   # 采集(加速)
    0x2C: 350,   # 对时
    0x31: 400,   # 设定时采集
}


def _int_nonneg(v, fallback: int) -> int:
    try:
        return max(0, int(float(v)))
    except (TypeError, ValueError):
        return fallback


def load_cmd_intervals(path: Path) -> dict:
    """读取 配置\\命令间隔.json → {"default": ms, 0x18: ms, ...}；缺项用默认值。"""
    out = dict(DEFAULT_CMD_INTERVALS)
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for raw_k, raw_v in data.items():
                    k = str(raw_k).strip().lower()
                    if k in ("default", "默认", ""):
                        out["default"] = _int_nonneg(raw_v, DEFAULT_CMD_INTERVAL_MS)
                        continue
                    ks = k.replace("0x", "")
                    try:
                        out[int(ks, 16)] = _int_nonneg(raw_v, DEFAULT_CMD_INTERVAL_MS)
                    except ValueError:
                        pass
    except Exception:
        pass
    return out


def save_cmd_intervals(path: Path, cfg: dict) -> None:
    """把命令间隔配置写回 JSON（default 用 "default"，指令码用 "0xNN"）。"""
    data = {"default": _int_nonneg((cfg or {}).get("default"), DEFAULT_CMD_INTERVAL_MS)}
    for k, v in (cfg or {}).items():
        if isinstance(k, int):
            data[f"0x{k:02X}"] = _int_nonneg(v, DEFAULT_CMD_INTERVAL_MS)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def cmd_interval_ms(cfg: dict | None, code: int | None) -> int:
    """取某条指令「发完后到下一条前」的等待毫秒数；未单独配置则回退默认值。"""
    cfg = cfg or {}
    default = _int_nonneg(cfg.get("default"), DEFAULT_CMD_INTERVAL_MS)
    if code is None:
        return default
    try:
        c = int(code)
    except (TypeError, ValueError):
        return default
    return _int_nonneg(cfg.get(c), default)


def split_command_frames(data: bytes, tail: bytes | None = None) -> list[bytes]:
    """把一次要发送的字节流按协议帧尾切成若干条指令帧；切不出 2 帧以上就原样返回。

    只用于「一次粘贴/多条拼接」的下发帧；单帧程序发出的字节流（如定时设置先发
    0x2C 再发 0x31）由调用方逐帧调用，不受影响。
    """
    data = bytes(data)
    if tail is None:
        tail = bytes.fromhex("00 0B 00 00 03")
    frames: list[bytes] = []
    start = 0
    pos = data.find(tail, start)
    while pos >= 0:
        end = pos + len(tail)
        chunk = data[start:end]
        if len(chunk) >= 20:
            frames.append(chunk)
            start = end
            pos = data.find(tail, start)
        else:
            pos = data.find(tail, end)
    if start < len(data):
        frames.append(data[start:])
    if len(frames) >= 2 and all(len(f) >= 20 for f in frames):
        return frames
    return [data]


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
