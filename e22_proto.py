# -*- coding: utf-8 -*-
"""E22 / RFM 测点协议：指令注册表 + 传感器类型注册表 + 各种数据解析。

协议来自两份文档：
  《风速_应变_激光_超声_裂缝_超声风向E22ToECU_20241028测试.doc》
  《MPFlashLoRa风压加速度E22ToECU_20241114.doc》

指令帧结构（按现场设备实测的帧反推）：
    <通讯号 3B> 02 <通讯号 3B> <主板号 7B> <指令码 1B> <参数 nB> 00 0B 00 00 03
  主板号 7B = [类型 1B][顺序号 6B]；类型字节同时决定传感器数据解析方式。
  例：唤醒  04 D9 17 02 04 D9 17 04 00 00 00 00 03 D9 18 00 0B 00 00 03   （20 字节）
      采集  04 D9 17 02 04 D9 17 04 00 00 00 00 03 D9 0A 03 02 00 0B 00 00 03（22 字节）

模块化说明（新增传感器/指令直接改注册表）：
  · 传感器：SENSORS 增加 {"name":..., "payload":...}，解析器放 PARSERS[类型码]；
  · 指令：COMMANDS/CMDS 增加一条 CommandSpec（或原四元组），可带 default_params、
    quick（快捷按钮文字）、sensors（限定适用类型，None=全部）；
  · 组帧：build_frame 接 sensor_type（短板号时按它补首字节），build_command 自动带默认参数。
"""
from __future__ import annotations

import datetime as dt
import struct
from dataclasses import dataclass
from typing import Callable

FRAME_TAIL = bytes.fromhex("00 0B 00 00 03")
START = b"START"
DEFAULT_TYPE = 0x04          # 简写板号且没有指定传感器类型时的兼容默认值

# 0x31 定时采集参数按文档分两种格式：
#   普通板（其它类型）：MON,D,H,M,S,RPT,N,M,C                 = 9 字节
#   特殊板（风压 0x02 / 加速度 0x05）：MON,D,H,M,S,RPT,N,CJF(2B),CJCH/M/L(3B),M = 13 字节
TIMER_SPECIAL_TYPES = (0x02, 0x05)
TIMER_RPT_ONCE = 0x01
TIMER_RPT_MINUTE = 0x1C
TIMER_RPT_HOUR = 0x18
# 加速度板 CJF 频率档位（doc2 附3）
ACC_FREQ_TABLE = {
    0x0001: 3.906, 0x0002: 7.813, 0x0003: 15.625, 0x0004: 31.25, 0x0005: 62.5,
    0x0006: 125.0, 0x0007: 250.0, 0x0008: 500.0, 0x0009: 1000.0,
}


# ---------------------------------------------------------------- 指令注册表
@dataclass(frozen=True)
class CommandSpec:
    code: int
    name: str
    params: str = "无"
    note: str = ""
    default_params: bytes = b""
    quick: str = ""                         # 快捷按钮文字（空=不上快捷栏）
    sensors: tuple[int, ...] | None = None  # 适用传感器类型，None=全部

    def label(self) -> str:
        return f"0x{self.code:02X}  {self.name}"


def _to_bcd(n: int) -> int:
    """十进制数 → 按十进制位写成两位十六进制（2026 年 → 0x26，12 月 → 0x12）。"""
    return ((n // 10) << 4) | (n % 10)


def _clock_params(when: dt.datetime | None = None) -> bytes:
    """设置时钟 0x2C 的 7 字节参数：S M H W D MON Y。

    文档虽写“二进制值”，实际按十进制数字逐字节写（用户 2026-12-16 09:06:46 样例）：
    46 06 09 03 16 12 26 → 字节 0x46 0x06 0x09 0x03 0x16 0x12 0x26；
    即 2 位十进制数直接当作 2 位十六进制（BCD 形式），不是把 26 写成 0x1A。
    """
    w = when or dt.datetime.now()
    fields = (w.second, w.minute, w.hour, w.isoweekday() % 7,
              w.day, w.month, w.year % 100)
    return bytes(_to_bcd(v) for v in fields)


def timer_param_len(sensor_type: int | None) -> int:
    """0x31 参数长度：风压/加速度 13 字节，其余 9 字节。"""
    return 13 if sensor_type in TIMER_SPECIAL_TYPES else 9


def timer_clear_params(sensor_type: int | None) -> bytes:
    return bytes(timer_param_len(sensor_type))


def timer_mode(return_data: bool, save_data: bool) -> int:
    """把界面上的两个开关映射成 0x31 的 M 参数。"""
    return (0x01 if return_data else 0x00) | (0x02 if save_data else 0x00)


def build_timer_params(sensor_type: int | None, start: dt.datetime, rpt: int,
                       interval_n: int, mode: int, count: int = 1,
                       freq: int | None = None) -> bytes:
    """构造 0x31 参数。

    start      : 定时开始时刻（MON,D,H,M,S 按 BCD 写，与 0x2C 时钟一致）
    rpt        : 0x01=只采一次；0x1C=每 N 分钟；0x18=每 N 小时
    interval_n : RPT 对应的 N（0..255）
    mode       : 采集模式 0x00 不保存不返回 / 0x01 不保存返回 /
                 0x02 保存不返回 / 0x03 保存并返回
    count      : 普通板 = 定时次数 C（1 字节，每次 3 条，共 3C 条）；
                 风压/加速度 = 采集次数（3 字节，CJCH/CJCM/CJCL）
    freq       : 仅风压/加速度：CJF 2 字节。风压=采集间隔 ms（×0.001 s），
                 加速度=频率档位 0x0001..0x0009；None 时用默认 1000 / 1
    """
    if rpt not in (TIMER_RPT_ONCE, TIMER_RPT_MINUTE, TIMER_RPT_HOUR):
        raise ValueError("RPT 只能是 0x01（一次）/ 0x1C（每N分钟）/ 0x18（每N小时）")
    if not 0 <= interval_n <= 99:
        raise ValueError("间隔数量 N 要在 0..99 之间（按十进制两位写，即 BCD 编码）")
    if not 0 <= mode <= 0xFF:
        raise ValueError("采集模式 M 要在 0..255 之间")
    head = bytes([_to_bcd(start.month), _to_bcd(start.day), _to_bcd(start.hour),
                  _to_bcd(start.minute), _to_bcd(start.second), rpt,
                  _to_bcd(int(interval_n))])
    if sensor_type in TIMER_SPECIAL_TYPES:
        if freq is None:
            freq = 1000 if sensor_type == 0x02 else 1
        if not 0 <= freq <= 0xFFFF:
            raise ValueError("采集频率 CJF 要在 0..65535 之间")
        if not 0 <= count <= 0xFFFFFF:
            raise ValueError("采集次数要在 0..16777215 之间")
        return head + int(freq).to_bytes(2, "big") + int(count).to_bytes(3, "big") + bytes([mode])
    if not 0 <= count <= 0xFF:
        raise ValueError("普通板定时采集次数 C 要在 0..255 之间")
    return head + bytes([mode, count])


COMMAND_LIST: list[CommandSpec] = [
    CommandSpec(0x00, "格式化", "无", "存储芯片清 0xFF，起始地址复位到 0x000010"),
    CommandSpec(0x03, "读当前地址", "无", "返回存储器当前写入地址", quick="读当前地址"),
    CommandSpec(0x04, "读起止时间", "无", "起始/结束的 10ms、秒、分、时"),
    CommandSpec(0x05, "读广播时钟值", "无", "ms, s, m, h"),
    CommandSpec(0x06, "读最近一组", "无", "8B 时间 + N 字节传感器数据，只能读一次",
                quick="读最近一组"),
    CommandSpec(0x0A, "采集", "模式(1B), 次数N(1B)", "模式 01=不保存返回 / 02=保存不返回 / 03=保存并返回 / 其它=不保存不返回；每次采集 3 组，N 次共 3N 组",
                default_params=bytes([0x03, 0x02]), quick="采集"),
    CommandSpec(0x0B, "开采集电源", "无", "返回 OK"),
    CommandSpec(0x0C, "关采集电源", "无", "返回 OK"),
    CommandSpec(0x0D, "休眠", "无", "返回 OK"),
    CommandSpec(0x0E, "读最近三组", "无", "3 组数据，每组 8B 时间 + N 字节", quick="读最近三组"),
    CommandSpec(0x0F, "采集(加速)", "模式, 次数", "仅风压/加速度文档",
                default_params=bytes([0x03, 0x02]), sensors=(0x02, 0x05)),
    CommandSpec(0x11, "读版本", "无", "返回软件版本字符串", quick="读版本"),
    CommandSpec(0x18, "唤醒", "无", "返回 OK；其实直接发操作指令也会自动唤醒", quick="唤醒"),
    CommandSpec(0x1B, "激光分辨率", "01=1mm / 02=0.1mm", "仅激光传感器有效", sensors=(0x06,)),
    CommandSpec(0x23, "开外部存储电源", "无", "返回 OK"),
    CommandSpec(0x24, "关外部存储电源", "无", "返回 OK"),
    CommandSpec(0x27, "按地址读 1 字节", "AH8 AM8 AL8", "24 位地址"),
    CommandSpec(0x28, "按地址写 1 字节", "AH8 AM8 AL8 DATA", "24 位地址"),
    CommandSpec(0x29, "连续读", "AH8 AM8 AL8 N", "读 N+1 字节"),
    CommandSpec(0x2B, "读时钟", "无", "10ms值, 秒, 分, 时, 星期, 日, 月, 年", quick="读时钟"),
    CommandSpec(0x2C, "设置时钟", "S M H W D MON Y（留空=本机时间）",
                "按十进制位逐字节写：12 月=0x12、2026 年=0x26（不是 0x1A）",
                quick="对时(本机)"),
    CommandSpec(0x2E, "开时钟", "无", ""),
    CommandSpec(0x2F, "关时钟", "无", ""),
    CommandSpec(0x31, "设定时采集",
                "普通板: MON D H M S RPT N M C (9B) / 风压·加速度: MON D H M S RPT N CJF(2B) CJCH/M/L(3B) M (13B)",
                "RPT: 01=一次 / 1C=每N分钟 / 18=每N小时；M: 01不保存返回 / 02保存不返回 / 03保存并返回；"
                "特殊板 CJF=采集频率或间隔，CJCH/M/L=采集次数"),
    CommandSpec(0x32, "读定时参数", "无", ""),
    CommandSpec(0x34, "连续读时钟", "4B 次数", "起止时间存 000003~00000a"),
    CommandSpec(0x35, "格式化存储", "无", "返回 OK"),
    CommandSpec(0x36, "按地址区间读", "SH8 SM8 SL8 EH8 EM8 EL8", "128 字节分包"),
]

COMMANDS: dict[int, CommandSpec] = {c.code: c for c in COMMAND_LIST}
# 协议文档表 2：只有这些指令支持广播；广播时 ID=FFFFFFFFFFFFFF、RFM地址信道=FFFFCH
BROADCAST_CODES = {0x00, 0x0A, 0x0B, 0x0C, 0x0D, 0x18, 0x2B, 0x2C, 0x31, 0x34, 0x35}
# 兼容旧接口（四元组列表）
CMDS: list[tuple[int, str, str, str]] = [(c.code, c.name, c.params, c.note) for c in COMMAND_LIST]


def command(code: int) -> CommandSpec | None:
    return COMMANDS.get(code)


def command_label(code: int) -> str:
    spec = COMMANDS.get(code)
    return spec.label() if spec else f"0x{code:02X}  (未定义)"


def command_code_of_label(label: str) -> int | None:
    text = (label or "").strip()
    if len(text) >= 4 and text[:2].lower() == "0x":
        try:
            return int(text[2:4], 16)
        except ValueError:
            return None
    return None


def broadcast_module(mod: bytes) -> bytes:
    """广播地址：RFM 地址信道 = FF FF CH（CH 为通讯号最后一个字节）。"""
    mod = bytes(mod)
    if len(mod) != 3:
        raise ValueError("通讯号必须是 3 字节")
    return b"\xff\xff" + mod[2:3]


def commands_for(sensor_code: int | None, broadcast: bool = False) -> list[CommandSpec]:
    """返回该传感器类型可用的指令；broadcast=True 时只返回文档允许广播的指令。"""
    if sensor_code is None:
        out = list(COMMAND_LIST)
    else:
        out = [c for c in COMMAND_LIST if c.sensors is None or sensor_code in c.sensors]
    if broadcast:
        out = [c for c in out if c.code in BROADCAST_CODES]
    return out


def default_params_for(code: int) -> bytes:
    """指令的默认参数；0x2C 设置时钟默认取本机当前时间。"""
    if code == 0x2C:
        return _clock_params()
    spec = COMMANDS.get(code)
    return spec.default_params if spec else b""


def quick_commands(sensor_code: int | None, broadcast: bool = False) -> list[CommandSpec]:
    """快捷栏按钮：按传感器类型筛选后的、带 quick 文字的指令。"""
    return [c for c in commands_for(sensor_code, broadcast=broadcast) if c.quick]


_PARAM_LEN = {0x0A: 2, 0x0F: 2, 0x1B: 1, 0x2C: 7, 0x31: 9,
              0x27: 3, 0x28: 4, 0x29: 4, 0x34: 4, 0x36: 6}
_MODE_TEXT = {0x01: "采集不保存、返回数据",
              0x02: "采集保存、不返回数据",
              0x03: "采集保存并返回数据"}


def param_error(code: int, params: bytes | None, sensor_type: int | None = None) -> str:
    """检查参数长度/取值范围；没问题返回空串。"""
    p = default_params_for(code) if params is None else bytes(params)
    if code == 0x31:
        if sensor_type in TIMER_SPECIAL_TYPES:
            if len(p) != 13:
                return f"0x31（类型 0x{sensor_type:02X} 特殊板）需要 13 字节参数，当前 {len(p)} 字节"
        elif sensor_type is not None:
            if len(p) != 9:
                return f"0x31 需要 9 字节参数，当前 {len(p)} 字节"
        elif len(p) not in (9, 13):
            return f"0x31 需要 9 字节（普通板）或 13 字节（风压/加速度），当前 {len(p)} 字节"
        return ""
    need = _PARAM_LEN.get(code)
    if need is not None and len(p) != need:
        return f"0x{code:02X} 需要 {need} 字节参数，当前 {len(p)} 字节"
    if code == 0x1B and len(p) == 1 and p[0] not in (0x01, 0x02):
        return "0x1B 分辨率只能是 01（1mm）或 02（0.1mm）"
    return ""


def _bcd_byte(v: int) -> int:
    hi, lo = v >> 4, v & 0x0F
    return hi * 10 + lo if hi <= 9 and lo <= 9 else v


def describe_timer_readback(sensor_type: int | None, payload: bytes) -> str:
    """0x32 读取到的定时参数（普通 9B / 特殊 8B）翻译。"""
    p = bytes(payload)
    if len(p) >= 8:
        mon, d, h, mi, s, rpt, n = (_bcd_byte(x) for x in p[:7])
        rtext = ("只采一次" if rpt == TIMER_RPT_ONCE else
                 ("每 N 分钟" if rpt == TIMER_RPT_MINUTE else
                  ("每 N 小时" if rpt == TIMER_RPT_HOUR else f"RPT=0x{rpt:02X}")))
        if sensor_type in TIMER_SPECIAL_TYPES:
            m = p[7] if len(p) > 7 else 0
            mtext = _MODE_TEXT.get(m, "不保存不返回")
            return (f"读取定时参数：{mon}月{d:02d}日 {h:02d}:{mi:02d}:{s:02d}，{rtext}（N={n}），"
                    f"模式 0x{m:02X}={mtext}（完整参数另见原始 HEX）")
        if len(p) >= 9:
            m, c = p[7], p[8]
            mtext = _MODE_TEXT.get(m, "不保存不返回")
            return (f"读取定时参数：{mon}月{d:02d}日 {h:02d}:{mi:02d}:{s:02d}，{rtext}（N={n}），"
                    f"模式 0x{m:02X}={mtext}，次数 C={c}（每次 3 条，共 {3 * c} 条）")
    return f"读取定时参数（原始 HEX）：{p.hex(' ').upper()}"


def describe_params(code: int, params: bytes | None = None,
                    sensor_type: int | None = None) -> str:
    """把指令参数翻译成人话（用于界面提示、日志）。"""
    p = default_params_for(code) if params is None else bytes(params)
    err = param_error(code, p, sensor_type=sensor_type)
    if err:
        return err
    if code in (0x0A, 0x0F):
        mode, n = p[0], p[1]
        mtext = _MODE_TEXT.get(mode, "采集不保存、不返回数据（文档中的“其它”模式）")
        extra = "（加速采集，仅风压/加速度）" if code == 0x0F else ""
        return (f"模式 0x{mode:02X}={mtext}；次数 N={n} → 采集 {n} 次，"
                f"每次 3 组，共 {3 * n} 组{extra}")
    if code == 0x1B:
        return "激光分辨率：" + {0x01: "01=1 mm", 0x02: "02=0.1 mm"}.get(p[0], f"0x{p[0]:02X}")
    if code == 0x2C:
        s, mi, h, w, d, mo, y = (_bcd_byte(x) for x in p)
        return (f"设置时钟：20{y:02d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d} "
                f"（BCD 字节；例 2026-12-16 09:06:46 → 46 06 09 03 16 12 26）")
    if code == 0x31:
        if all(b == 0 for b in p):
            return f"清除定时采集设置（{len(p)} 个 0x00）"
        special = len(p) >= 13 or sensor_type in TIMER_SPECIAL_TYPES and len(p) >= 8
        mon, d, h, mi, s = (_bcd_byte(x) for x in p[:5])
        rpt, n = p[5], _bcd_byte(p[6])
        rtext = ("只采一次" if rpt == TIMER_RPT_ONCE else
                 ("每 N 分钟" if rpt == TIMER_RPT_MINUTE else
                  ("每 N 小时" if rpt == TIMER_RPT_HOUR else f"RPT=0x{rpt:02X}")))
        if special and len(p) >= 13:
            freq = int.from_bytes(p[7:9], "big")
            cnt = int.from_bytes(p[9:12], "big")
            m = p[12]
            mtext = _MODE_TEXT.get(m, "不保存不返回")
            if sensor_type == 0x02:
                ftxt = f"采集间隔 {freq} ms（{freq * 0.001:.3f} s）"
            elif sensor_type == 0x05:
                hz = ACC_FREQ_TABLE.get(freq)
                ftxt = (f"采集频率档位 0x{freq:04X}={hz} Hz" if hz is not None
                        else f"采集频率档位 0x{freq:04X}")
            else:
                ftxt = f"采集频率 CJF=0x{freq:04X}"
            return (f"定时采集：{mon}月{d:02d}日 {h:02d}:{mi:02d}:{s:02d}，{rtext}（N={n}），"
                    f"{ftxt}，采集次数={cnt}，模式 0x{m:02X}={mtext}")
        if len(p) >= 9:
            m, c = p[7], p[8]
            mtext = _MODE_TEXT.get(m, "不保存不返回")
            return (f"定时采集：{mon}月{d:02d}日 {h:02d}:{mi:02d}:{s:02d}，{rtext}（N={n}），"
                    f"模式 0x{m:02X}={mtext}，次数 C={c}（每次 3 条，共 {3 * c} 条）")
    if code in (0x27, 0x28, 0x29, 0x36):
        addr = p[:3].hex().upper()
        if code == 0x27:
            return f"按地址读 1 字节：地址 0x{addr}"
        if code == 0x28:
            return f"按地址写 1 字节：地址 0x{addr}，数据 0x{p[3]:02X}"
        if code == 0x29:
            return f"连续读：地址 0x{addr}，读取 N+1={p[3] + 1} 字节"
        return f"按区间读：起始 0x{p[:3].hex().upper()}，结束 0x{p[3:6].hex().upper()}，128 字节分包"
    if code == 0x34:
        cnt = int.from_bytes(p, "big")
        return f"连续读时钟次数：{cnt} 次（32 位二进制：{p.hex(' ').upper()}）"
    if p:
        return f"参数（HEX）：{p.hex(' ').upper()}"
    return "无参数"


# ---------------------------------------------------------------- 传感器注册表
SENSORS: dict[int, dict] = {
    0x01: {"name": "接力点", "payload": 0},
    0x02: {"name": "风压", "payload": 3},
    0x03: {"name": "风速风向", "payload": 4},
    0x04: {"name": "应力应变", "payload": 32},
    0x05: {"name": "加速度", "payload": 9},
    0x06: {"name": "激光位移", "payload": 8},
    0x07: {"name": "超声测距", "payload": 2},
    0x08: {"name": "空气", "payload": 6},
    0x09: {"name": "裂缝", "payload": 32},
    0x0A: {"name": "超声风速风向", "payload": 6},
    0x0B: {"name": "温度", "payload": 6},
    0x0C: {"name": "倾角", "payload": 6},
}

TYPE_NAMES = {k: v["name"] for k, v in SENSORS.items()}
STRAIN_TYPES = (0x04, 0x09)


@dataclass(frozen=True)
class SensorSpec:
    code: int
    name: str
    payload: int
    parser: Callable[[bytes], dict] | None = None
    strain_like: bool = False


def type_label(code: int) -> str:
    """给下拉框用的标签，例 "09 裂缝"。"""
    return f"{code:02X} {TYPE_NAMES.get(code, '未知')}"


def sensor_choices(include_auto: bool = True) -> list[str]:
    out = ["自动识别"] if include_auto else []
    out += [type_label(c) for c in sorted(SENSORS)]
    return out


def type_code_of_label(label: str) -> int | None:
    """从 "09 裂缝" 反推类型码；解析不了返回 None。"""
    text = (label or "").strip()
    if len(text) >= 2 and all(c in "0123456789ABCDEFabcdef" for c in text[:2]):
        try:
            return int(text[:2], 16)
        except ValueError:
            return None
    return None


def board_hex(raw: bytes) -> str:
    """板号字节转成 7 字节的十六进制串（不足补 0）。"""
    return (bytes(raw) + b"\x00" * 7)[:7].hex().upper()


def normalize_board(bid: str | bytes, default_type: int = DEFAULT_TYPE,
                    sensor_type: int | None = None) -> bytes:
    """把板号规整成 7 字节；短号（只写尾号）按 sensor_type 或 default_type 补首字节。"""
    if isinstance(bid, str):
        raw = bytes.fromhex(bid)
    else:
        raw = bytes(bid)
    if len(raw) < 7:
        typ = default_type if sensor_type is None else sensor_type
        raw = bytes([typ & 0xFF]) + b"\x00" * (6 - len(raw)) + raw
    if len(raw) != 7:
        raise ValueError("主板号必须是 7 字节")
    return raw


def _type_code(bid: str | bytes, sensor_type: int | None = None,
               default: int = DEFAULT_TYPE) -> int:
    if isinstance(bid, str):
        try:
            raw = bytes.fromhex(bid)
        except ValueError:
            raw = b""
    else:
        raw = bytes(bid)
    if len(raw) >= 7:
        return raw[0]
    if sensor_type is not None:
        return int(sensor_type)
    return default


def type_of(bid: str | bytes, default: int = DEFAULT_TYPE,
            sensor_type: int | None = None) -> tuple[int, str]:
    """从主板号取类型字节与名称。

    板号是 7 字节 = [类型 1 字节][顺序号 6 字节]；短号（1~6 字节）没有类型，
    优先用显式 sensor_type，其次 default（兼容旧调用）。
    """
    code = _type_code(bid, sensor_type, default)
    return code, TYPE_NAMES.get(code, f"未知(0x{code:02X})")


def payload_len(bid: str | bytes, default: int = DEFAULT_TYPE,
                sensor_type: int | None = None) -> int:
    code = _type_code(bid, sensor_type, default)
    return SENSORS.get(code, {}).get("payload", 0)


# ---------------------------------------------------------------- 帧组装
def build_frame(mod: bytes, bid: bytes, cmd: int, params: bytes = b"", tail: bool = True,
                default_type: int = DEFAULT_TYPE, sensor_type: int | None = None,
                broadcast: bool = False) -> bytes:
    """组一帧下发指令。mod 3 字节、bid 7 字节（短号自动补全）。

    broadcast=True：按协议把 RFM 地址信道改成 FF FF CH、主板 ID 改成 FF*7。
    """
    mod = bytes(mod)
    if len(mod) != 3:
        raise ValueError("通讯号必须是 3 字节")
    if broadcast:
        mod = broadcast_module(mod)
        bid = b"\xff" * 7
    else:
        bid = normalize_board(bid, default_type=default_type, sensor_type=sensor_type)
    frame = mod + b"\x02" + mod + bid + bytes([cmd]) + bytes(params)
    return frame + FRAME_TAIL if tail else frame


def build_command(mod: bytes, bid: bytes, cmd: int, params: bytes | None = None,
                  tail: bool = True, default_type: int = DEFAULT_TYPE,
                  sensor_type: int | None = None, broadcast: bool = False) -> bytes:
    """按指令注册表组帧；params=None 时用该指令的默认参数（0x2C=本机时间）。"""
    if params is None:
        params = default_params_for(cmd)
    if broadcast and cmd not in BROADCAST_CODES:
        raise ValueError(f"指令 0x{cmd:02X} 不支持广播")
    return build_frame(mod, bid, cmd, params, tail=tail,
                       default_type=default_type, sensor_type=sensor_type,
                       broadcast=broadcast)


def wake(mod: bytes, bid: bytes, sensor_type: int | None = None,
         broadcast: bool = False) -> bytes:
    return build_frame(mod, bid, 0x18, sensor_type=sensor_type, broadcast=broadcast)


def sample(mod: bytes, bid: bytes, mode: int = 0x03, n: int = 0x02,
           sensor_type: int | None = None, broadcast: bool = False) -> bytes:
    return build_frame(mod, bid, 0x0A, bytes([mode & 0xFF, n & 0xFF]),
                       sensor_type=sensor_type, broadcast=broadcast)


def read_clock(mod: bytes, bid: bytes, sensor_type: int | None = None,
               broadcast: bool = False) -> bytes:
    return build_frame(mod, bid, 0x2B, sensor_type=sensor_type, broadcast=broadcast)


def set_clock(mod: bytes, bid: bytes, when, sensor_type: int | None = None,
              broadcast: bool = False) -> bytes:
    """when 为 datetime，按 S M H W D MON Y（十进制位 BCD 形式，星期 1=周一）。"""
    params = _clock_params(when)
    return build_frame(mod, bid, 0x2C, params, sensor_type=sensor_type,
                       broadcast=broadcast)


# ---------------------------------------------------------------- 数据解析
def _bcd_time(raw: bytes) -> str:
    """8 字节时间：10ms值, 秒, 分, 时, 星期, 日, 月, 年（都按 BCD 处理）。"""

    def dec(b: int) -> int:
        if b <= 0x99 and (b >> 4) <= 9 and (b & 0x0F) <= 9:
            return (b >> 4) * 10 + (b & 0x0F)
        return b

    ms, s, mi, h, wd, d, mo, y = [dec(b) for b in raw[:8]]
    return f"20{y:02d}-{mo:02d}-{d:02d} {h:02d}:{mi:02d}:{s:02d}.{ms * 10:03d}"


_STORAGE_FREQ_MARKER = bytes((0x6A, 0x30, 0x31, 0x0A, 0x01, 0x02))
_STORAGE_TEMP_MARKER = bytes((0x6A, 0x30, 0x31, 0x0A, 0x01, 0x01))


def _storage_time(raw: bytes) -> tuple[dt.datetime, int, int] | None:
    """0x36 存储记录里的 8 字节时间：ms(10ms), 秒, 分, 时, 星期, 日, 月, 年。"""
    if len(raw) < 8:
        return None
    vals: list[int] = []
    for b in raw[:8]:
        hi, lo = b >> 4, b & 0x0F
        if hi > 9 or lo > 9:
            return None
        vals.append(hi * 10 + lo)
    ms, sec, minute, hour, dow, day, month, year = vals
    if not (0 <= ms <= 99 and sec < 60 and minute < 60 and hour < 24
            and 1 <= dow <= 7 and 1 <= day <= 31 and 1 <= month <= 12):
        return None
    try:
        stamp = dt.datetime(2000 + year, month, day, hour, minute, sec, ms * 10_000)
    except ValueError:
        return None
    return stamp, ms, dow


def _storage_i16(hi: int, lo: int) -> int:
    value = (hi << 8) | lo
    return value - 65536 if value > 32767 else value


def parse_storage36(stream: bytes) -> list[dict]:
    """解析 0x36 按地址区间读回的存储镜像。

    每条记录固定 40 字节，布局与 0x31 回传的 payload 一致：
        8B 时间戳(BCD) + 16B 频率块 + 16B 温度块
    频率块/温度块各自可能是正常帧（6 字节 marker + 8 字节数据 + 2 字节 CRC）
    或软件填充的整块 0x45（该半帧读数无效）。镜像里还有空闲/头部字节，
    所以逐字节扫描，找到完整的「时间戳 + 频率块 + 温度块」才算一条。
    """
    data = bytes(stream)
    out: list[dict] = []
    n = len(data)
    if n < 40:
        return out
    time_limit = n - 40 + 1
    off = 0
    while off < time_limit:
        ts_info = _storage_time(data[off:off + 8])
        if ts_info is None:
            off += 1
            continue
        freq = data[off + 8:off + 24]
        temp = data[off + 24:off + 40]
        f_mark = freq[:6] == _STORAGE_FREQ_MARKER
        t_mark = temp[:6] == _STORAGE_TEMP_MARKER
        f_fill = all(x == 0x45 for x in freq)
        t_fill = all(x == 0x45 for x in temp)
        if not ((f_mark or f_fill) and (t_mark or t_fill)):
            off += 1
            continue
        if f_mark:
            f: list[int | None] = [
                _storage_i16(freq[6 + 2 * k], freq[7 + 2 * k]) for k in range(4)
            ]
        else:
            f = [None] * 4
        if t_mark:
            t: list[float | None] = [
                round(_storage_i16(temp[6 + 2 * k], temp[7 + 2 * k]) / 16.0, 2)
                for k in range(4)
            ]
        else:
            t = [None] * 4
        if f_fill and t_fill:
            flag = "all_filler"
        elif f_fill:
            flag = "freq_filler"
        elif t_fill:
            flag = "temp_filler"
        else:
            flag = ""
        stamp, ms, dow = ts_info
        out.append({
            "ts": stamp, "ms": ms, "dow": dow, "offset": off,
            "f": f, "t": t, "flag": flag,
        })
        off += 40
    return out


def _bcd(b: int) -> int:
    """字节按 BCD 解释（文档样例 0x20 → 20、0x80 → 80）；非法 BCD 就按原值。"""
    hi, lo = b >> 4, b & 0x0F
    return hi * 10 + lo if hi <= 9 and lo <= 9 else b


def parse_wind_speed_dir(data: bytes) -> dict:
    """附1 风速风向 4B（BCD）：风速整数 + 小数(0.01) + 风向(度)。

    文档样例：01 20 00 80 → 1.20 m/s、80°；10 30 02 30 → 10.30 m/s、230°。
    """
    d = bytes(data)
    speed = _bcd(d[0]) + _bcd(d[1]) / 100.0
    direction = _bcd(d[2]) * 100 + _bcd(d[3])
    return {"风速(m/s)": round(speed, 2), "风向(°)": direction % 360}


def parse_wind_pressure(data: bytes) -> dict:
    """附1(风压) 3B → Pa：p=(data-16777215*0.1)/(16777215*0.8/103421.355)。"""
    d = bytes(data)
    val = d[0] * 65536 + d[1] * 256 + d[2]
    p = (val - 16777215 * 0.1) / (16777215 * 0.8 / 103421.355)
    return {"风压(Pa)": round(p, 1), "原始值": val}


def parse_accel(data: bytes) -> dict:
    """附2 加速度 9B：X/Y/Z 各 20 位（高 8 + 中 8 + 低 4 在 bit7-4）。"""
    d = bytes(data)

    def axis(i: int) -> int:
        v = (d[i] << 12) | (d[i + 1] << 4) | (d[i + 2] >> 4)
        return v - (1 << 20) if v & (1 << 19) else v

    return {"X": axis(0), "Y": axis(3), "Z": axis(6)}


def parse_laser(data: bytes) -> dict:
    """附3 激光 8B：完整 ASCII 如 125.7285，或 7 位 ASCII + 1 字节累加校验。

    现场 06 设备回传形如 ``30 30 31 2E 30 35 35 9F``（"001.055" + 0x9F，8 字节和为 504）
    或 ``30 30 32 2E 37 34 31 9C``（"002.741" + 0x9C）。先尝试整 8 字节 ASCII 数值，
    失败则尝试前 7 字节 ASCII；仍不行就原样返回文本/错误。
    """
    d = bytes(data)
    if not any(d):
        return {"激光(m)": None, "错误": "全 0（采集失败）"}
    # 1) 完整 8 字节 ASCII（文档样例 125.7285）
    try:
        full_text = d.decode("ascii").strip()
        if full_text.upper().startswith("ERR"):
            return {"激光(m)": None, "错误": full_text}
        return {"激光(m)": round(float(full_text), 4)}
    except (UnicodeDecodeError, ValueError):
        pass
    # 2) 7 字节 ASCII 数值 + 末字节校验/状态
    try:
        head = d[:7].decode("ascii").strip()
        if head.upper().startswith("ERR"):
            return {"激光(m)": None, "错误": head}
        if head and all(c in "0123456789.+- " for c in head):
            return {"激光(m)": round(float(head), 4),
                    "校验字节": f"0x{d[7]:02X}" if len(d) >= 8 else ""}
    except (UnicodeDecodeError, ValueError):
        pass
    text = d.decode("ascii", errors="replace")
    return {"激光(m)": None, "错误": text, "原始": d.hex(" ").upper()}


def parse_ultrasonic(data: bytes) -> dict:
    """附4 超声 2B → 毫米。"""
    d = bytes(data)
    return {"距离(mm)": d[0] * 256 + d[1]}


def parse_strain(data: bytes) -> dict:
    """附2 应力应变 / 裂缝：32B = 16B 频率帧 + 16B 温度帧（与既有设备同格式）。"""
    from 振弦应变解析 import int16  # 复用大端 int16 解释

    d = bytes(data)
    out: dict = {}
    for k in range(4):
        out[f"频率CH{k + 1}"] = int16(d[6 + 2 * k], d[7 + 2 * k])
    for k in range(4):
        out[f"温度CH{k + 1}(℃)"] = round(int16(d[22 + 2 * k], d[23 + 2 * k]) / 16.0, 2)
    return out


def parse_ultrasonic_wind(data: bytes) -> dict:
    """附5 超声风向风速 6B：风向 = b1b2（度），风速 = 4 字节浮点。

    文档样例给的是「0x400380AD = 2.05 m/s」，但表格列序写成 b3..b6 = 80 AD 40 03，
    两者字节序对不上；这里把几种可能的拼法都试一遍，取落在 0~75 m/s 的那个，
    并保留原始字节，方便现场核对。
    """
    d = bytes(data)
    direction = d[0] * 256 + d[1]
    cands = [
        ("b5b6b3b4", bytes([d[4], d[5], d[2], d[3]])),   # 文档里写的是 0x400380AD
        ("b3b4b5b6", d[2:6]),
        ("b6b5b4b3", d[2:6][::-1]),
        ("b4b3b6b5", bytes([d[3], d[2], d[5], d[4]])),
    ]
    speed = None
    used = ""
    for name, raw in cands:
        try:
            v = struct.unpack(">f", raw)[0]
        except Exception:                      # noqa: BLE001
            continue
        # 排除 NaN、负值、非规格化小数（字节序猜错时经常落到 1e-38 这种）
        if v == v and 1e-3 <= v <= 75:
            speed, used = v, name
            break
    return {
        "风向(°)": direction % 360,
        "风速(m/s)": None if speed is None else round(speed, 2),
        "风速原始": d[2:6].hex(" ").upper(),
        "字节序": used or "无法判定",
    }


def parse_temperature(data: bytes) -> dict:
    """附6 温度 6B：3 路，0.1 ℃，0x1FFF 表示坏。"""
    d = bytes(data)
    out: dict = {}
    for k in range(3):
        raw = d[2 * k] * 256 + d[2 * k + 1]
        if raw == 0x1FFF:
            out[f"温度{k + 1}(℃)"] = None
            continue
        val = raw - 0x10000 if raw & 0x8000 else raw
        out[f"温度{k + 1}(℃)"] = round(val / 10.0, 1)
    return out


def parse_tilt(data: bytes) -> dict:
    """附7 倾角 6B：X/Y/Z 各 16 位补码，除以 32768 再乘 180°。"""
    d = bytes(data)
    out: dict = {}
    for k, name in enumerate(("滚转X(°)", "俯仰Y(°)", "航向Z(°)")):
        raw = d[2 * k] * 256 + d[2 * k + 1]
        val = raw - 0x10000 if raw & 0x8000 else raw
        out[name] = round(val / 32768 * 180, 2)
    return out


PARSERS: dict[int, Callable[[bytes], dict]] = {
    0x02: parse_wind_pressure,
    0x03: parse_wind_speed_dir,
    0x04: parse_strain,
    0x05: parse_accel,
    0x06: parse_laser,
    0x07: parse_ultrasonic,
    0x09: parse_strain,
    0x0A: parse_ultrasonic_wind,
    0x0B: parse_temperature,
    0x0C: parse_tilt,
}

SENSOR_SPECS: dict[int, SensorSpec] = {
    code: SensorSpec(code=code, name=s["name"], payload=s["payload"],
                     parser=PARSERS.get(code), strain_like=code in STRAIN_TYPES)
    for code, s in SENSORS.items()
}


def sensor_spec(code: int | None) -> SensorSpec | None:
    return SENSOR_SPECS.get(code) if code is not None else None


def parse_payload(bid: str | bytes, data: bytes, sensor_type: int | None = None) -> dict:
    """按主板号里的类型字节解析传感器数据段；短号可用 sensor_type 指定类型。"""
    code = _type_code(bid, sensor_type)
    _, name = type_of(bid, sensor_type=sensor_type)
    fn = PARSERS.get(code)
    if fn is None:
        return {"类型": name, "原始": bytes(data).hex(" ").upper()}
    out = {"类型": name}
    out.update(fn(data))
    return out


def parse_sample(bid: str | bytes, data: bytes, with_time: bool = True,
                 sensor_type: int | None = None) -> dict:
    """解析 0x06 / 0x0E 里的「8B 时间 + N 字节传感器数据」，也支持 0x0A 的整组。"""
    d = bytes(data)
    n = payload_len(bid, sensor_type=sensor_type)
    out: dict = {}
    if with_time and len(d) >= 8 + n:
        out["时间"] = _bcd_time(d[:8])
        d = d[8:8 + n]
    elif with_time and len(d) == n:
        pass
    out.update(parse_payload(bid, d, sensor_type=sensor_type))
    return out


def split_groups(data: bytes, bid: str | bytes, sensor_type: int | None = None) -> list[bytes]:
    """0x0E 返回的是 3 组拼在一起，按 8+payload 切开。"""
    d = bytes(data)
    step = 8 + payload_len(bid, sensor_type=sensor_type)
    if step <= 8:
        return [d]
    return [d[i:i + step] for i in range(0, len(d) - step + 1, step)]


# ---------------------------------------------------------------- 应答帧解析
def _ascii_or_hex(data: bytes) -> str:
    """短文本优先按 ASCII 显示（如 OK / 版本号），否则转 HEX。"""
    d = bytes(data)
    if not d:
        return ""
    try:
        s = d.decode("ascii").strip("\x00\r\n ")
        if s and all(32 <= ord(ch) < 127 for ch in s):
            return s
    except UnicodeDecodeError:
        pass
    return d.hex(" ").upper()


def _hms_text(b: bytes) -> str:
    if len(b) < 4:
        return b.hex(" ").upper()
    ms, s, mi, h = (_bcd(x) for x in b[:4])
    return f"{h:02d}:{mi:02d}:{s:02d}.{ms * 10:03d}"


def parse_reply(pkt: bytes) -> dict:
    """解析设备应答帧（唤醒/休眠/读时钟/版本/采集等所有指令的回答）。

    应答帧结构：
        0..4 START | 5 00 | 6 长度N | 7 rfm号(02) |
        8..10 通讯模块 | 11..17 主板号(首字节类型) | 18 指令码 |
        19..(尾前5字节) 回答参数/数据 | 最后 5 字节帧尾
    """
    pkt = bytes(pkt)
    if len(pkt) < 24 or not pkt.startswith(START) or pkt[-1] != 0x03:
        raise ValueError("不是完整的设备应答帧")
    declared = pkt[6] + 7
    if declared > len(pkt):
        raise ValueError(f"应答帧不完整：声明 {declared} 字节，实际 {len(pkt)} 字节")
    module = pkt[8:11]
    full = pkt[11:18]
    cmd = pkt[18]
    payload = pkt[19:-5]
    tail = pkt[-5:]
    code = full[0] if full else 0
    short = full[5:7].hex().upper() if len(full) >= 7 else ""
    spec = COMMANDS.get(cmd)
    cmd_name = spec.name if spec else "未定义指令"
    fields: dict = {}
    groups: list[dict] = []
    summary = ""

    if cmd in (0x0A, 0x06, 0x0E, 0x0F, 0x31):
        n = SENSORS.get(code, {}).get("payload", 0)
        step = 8 + n
        chunks: list[bytes] = []
        ack_ok = cmd == 0x31 and payload[:2].upper() == b"OK"
        if not ack_ok and payload:
            if step > 8 and cmd == 0x0E:
                chunks = [payload[i:i + step] for i in range(0, len(payload) - step + 1, step)]
                if not chunks:
                    chunks = [payload]
            elif step > 8 and len(payload) > step and len(payload) % step == 0:
                chunks = [payload[i:i + step] for i in range(0, len(payload), step)]
            elif cmd == 0x31 and n and len(payload) >= step:
                # 定时采集回传：长度可能按单组 step 对齐；不足 step 才当作普通应答
                if len(payload) % step == 0:
                    chunks = [payload[i:i + step] for i in range(0, len(payload), step)]
                else:
                    chunks = [payload[:step]]
            else:
                chunks = [payload]
        for chunk in chunks:
            g = {
                "time_hex": chunk[:8].hex(" ").upper() if len(chunk) >= 8 else "",
                "time_bytes": chunk[:8].hex() if len(chunk) >= 8 else "",
                "time_text": "",
                "values": {},
                "raw_hex": chunk.hex(" ").upper(),
            }
            if len(chunk) >= 8:
                try:
                    g["time_text"] = _bcd_time(chunk[:8])
                except Exception:                 # noqa: BLE001
                    g["time_text"] = ""
            if len(chunk) >= 8 and n:
                try:
                    g["values"] = parse_payload(full, chunk[8:8 + n])
                except Exception as exc:          # noqa: BLE001
                    g["values"] = {"错误": f"{type(exc).__name__}: {exc}"}
            groups.append(g)
        if groups:
            fields["groups"] = groups
            parts = []
            for g in groups:
                t = g["time_text"] or g["time_hex"]
                vals = {k: v for k, v in g["values"].items()
                        if k != "类型" and v is not None}
                vtxt = "，".join(f"{k}={v}" for k, v in vals.items())
                if not vtxt:
                    vtxt = "无有效读数" if n else ""
                parts.append((t + " " + vtxt).strip())
            prefix = "定时采集数据" if cmd == 0x31 else "采集数据"
            if cmd == 0x31:
                cmd_name = "定时采集数据"
                fields["timed_data"] = True
            summary = f"{prefix} {len(groups)} 组：" + "；".join(parts)
        elif cmd == 0x31:
            if ack_ok:
                fields["结果"] = "OK"
                summary = "定时采集设置成功（OK）"
            else:
                text = _ascii_or_hex(payload)
                summary = f"定时采集应答 {text}" if text else "定时采集应答（空）"
    elif cmd == 0x2B:
        if len(payload) >= 8:
            try:
                t = _bcd_time(payload[:8])
                fields["时间"] = t
                summary = f"时钟 {t}"
                if len(payload) > 8:
                    summary += f"（其余 {payload[8:].hex(' ').upper()}）"
            except Exception:                      # noqa: BLE001
                summary = f"时钟原始 {payload.hex(' ').upper()}"
        else:
            summary = f"时钟数据 {_ascii_or_hex(payload)}"
    elif cmd == 0x03:
        if payload:
            addr = int.from_bytes(payload[:3], "big") if len(payload) >= 3 else int.from_bytes(payload, "big")
            fields["地址"] = f"0x{addr:06X}"
            summary = f"当前地址 {fields['地址']}"
        else:
            summary = "当前地址（无数据）"
    elif cmd == 0x04:
        if len(payload) >= 8:
            st, en = _hms_text(payload[:4]), _hms_text(payload[4:8])
            fields["起始"] = st
            fields["结束"] = en
            summary = f"起止时间 起始 {st} / 结束 {en}"
        else:
            summary = f"起止时间 {_ascii_or_hex(payload)}"
    elif cmd == 0x05:
        if len(payload) >= 4:
            fields["时钟"] = _hms_text(payload[:4])
            summary = f"广播时钟 {fields['时钟']}"
        else:
            summary = f"广播时钟 {_ascii_or_hex(payload)}"
    elif cmd == 0x11:
        text = _ascii_or_hex(payload)
        fields["版本"] = text
        summary = f"版本 {text}" if text else "版本（空）"
    elif cmd == 0x27:
        if payload:
            fields["数据"] = payload.hex(" ").upper()
            summary = (f"读出 0x{payload[0]:02X}" if len(payload) == 1
                       else f"读出 {fields['数据']}")
        else:
            summary = "读出（无数据）"
    elif cmd == 0x36:
        if len(payload) >= 3:
            addr = int.from_bytes(payload[:3], "big")
            data = payload[3:]
            fields["地址"] = f"0x{addr:06X}"
            fields["长度"] = len(data)
            summary = f"区间读 地址 0x{addr:06X}，{len(data)} 字节"
        else:
            summary = f"区间读数据 {payload.hex(' ').upper()}"
    elif cmd == 0x29:
        if len(payload) >= 3:
            addr = payload[:3].hex().upper()
            data = payload[3:]
            fields["地址"] = f"0x{addr}"
            fields["数据"] = data.hex(" ").upper()
            summary = f"地址 0x{addr}，{len(data)} 字节：{fields['数据']}"
        else:
            summary = f"数据 {payload.hex(' ').upper()}"
    elif cmd == 0x32 and len(payload) >= 8:
        fields["原始"] = payload.hex(" ").upper()
        try:
            if code in TIMER_SPECIAL_TYPES and len(payload) < 13:
                summary = describe_timer_readback(code, payload)
            elif len(payload) >= 9:
                summary = describe_params(0x31, payload[:9], sensor_type=code)
            else:
                summary = describe_timer_readback(code, payload)
        except Exception:                          # noqa: BLE001
            summary = fields["原始"]
    else:
        text = _ascii_or_hex(payload)
        summary = text if text else "(空)"

    return {
        "rfm": pkt[7],
        "type_code": code,
        "type_name": TYPE_NAMES.get(code, f"未知(0x{code:02X})"),
        "dev_full": full.hex().upper(),
        "dev": short,
        "mod": module.hex().upper(),
        "cmd": cmd,
        "cmd_name": cmd_name,
        "payload_hex": payload.hex(" ").upper(),
        "tail_hex": tail.hex(" ").upper(),
        "raw_hex": pkt.hex(" ").upper(),
        "summary": summary,
        "fields": fields,
    }


# ---------------------------------------------------------------- 采集帧解析
def parse_packet(pkt: bytes) -> dict:
    """解析一帧 64 字节采集帧：类型 / 板号 / 模块 / 时间 / 传感器字段。"""
    pkt = bytes(pkt)
    if len(pkt) < 27:
        raise ValueError("帧太短，不足 27 字节")
    full = pkt[11:18]
    module = pkt[8:11]
    short = full[5:7]
    code = full[0] if len(full) == 7 else DEFAULT_TYPE
    n = SENSORS.get(code, {}).get("payload", 0)
    ts = _bcd_time(pkt[19:27]) if len(pkt) >= 27 else ""
    out: dict = {
        "类型码": code,
        "类型": TYPE_NAMES.get(code, f"未知(0x{code:02X})"),
        "完整板号": full.hex().upper(),
        "短号": short.hex().upper(),
        "通讯模块": module.hex(" ").upper(),
        "时间": ts,
    }
    if n:
        payload = pkt[27:27 + n]
        out.update(parse_payload(full, payload))
    else:
        out["原始"] = pkt[27:min(len(pkt) - 5, 59)].hex(" ").upper()
    return out


def parse_frames(stream: bytes) -> list[dict]:
    """从任意字节流里扫描 64 字节采集帧并解析（跳过坏帧/155 帧）。"""
    data = bytes(stream)
    out: list[dict] = []
    i = 0
    while True:
        j = data.find(START, i)
        if j < 0 or j + 7 > len(data):
            break
        blk = data[j + 6] + 7
        if 12 <= blk <= 4096 and j + blk <= len(data) and data[j + blk - 1] == 0x03:
            try:
                out.append(parse_packet(data[j:j + blk]))
            except Exception:                  # noqa: BLE001
                pass
            i = j + blk
        else:
            i = j + 1
    return out
