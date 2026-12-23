"""UTC 无线模块配置协议（v1.41）。

协议来自 UTC SET.exe V4.0（NewMsgSPCommTool_UTC）反汇编与数据手册：

* 配置模式：串口固定 9600 8N1，DTR 与 RTS 均使能（对应模块 SET_A/SET_B 高电平）。
* 读配置：先发 7 字节 ``FF 56 AE 35 A9 55 8A``，等 300 ms，
  再发 9 字节 ``FF 56 AE 35 A9 55 8B 00 0E``。
* 写配置：发送 23 字节 ``FF 56 AE 35 A9 55 8C 00 0E`` +
  3 字节大端频率(kHz) + 11 字节配置域（见 ``build_write_frame``）。
* 响应：读成功帧至少 26 字节，``[0]=='$'``、``[7]=='$'``；
  写成功应答以 ``$`` 开头且 ``[7]!='$'``。

本模块为纯逻辑（无 Tk / 无 GUI），方便自检与回归测试。
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

UTC_CONFIG_BAUD = 9600
UTC_CONFIG_BYTESIZE = 8
UTC_CONFIG_PARITY = "N"
UTC_CONFIG_STOPBITS = 1
UTC_CONFIG_DTR = True
UTC_CONFIG_RTS = True

READ_FRAME1 = bytes.fromhex("FF 56 AE 35 A9 55 8A")
READ_FRAME2 = bytes.fromhex("FF 56 AE 35 A9 55 8B 00 0E")
WRITE_HEADER = bytes.fromhex("FF 56 AE 35 A9 55 8C 00 0E")
READ_GAP_MS = 300
READ_RESPONSE_LEN = 26

MODELS = ["UTC_1212SE", "UTC_903SE", "UTC_4432B1", "UTC_110L"]
AIR_RATES = ["50Kbps", "100Kbps", "150Kbps", "200Kbps", "250Kbps"]
POWERS = ["0(MIN)", "1", "2", "3", "4", "5", "6", "7(MAX)"]
BAUDS = [
    "2400bps", "4800bps", "9600bps", "19200bps", "38400bps",
    "57600bps", "115200bps", "128000bps", "230400bps", "256000bps",
]
PARITIES = ["Disabled", "Odd Parity", "Even Parity"]
WAKE_TIMES = [
    "50ms", "100ms", "200ms", "400ms", "600ms", "1.0s",
    "1.5s", "2.0s", "2.5s", "3.0s", "4.0s", "5.0s",
]
PACKET_LENGTHS = [2, 4, 8, 16, 32, 64]

DEFAULT_MODEL = "UTC_110L"
DEFAULT_FREQ_MHZ = 433.92
DEFAULT_AIR_RATE = 0          # 50Kbps
DEFAULT_POWER = 7             # 7(MAX)
DEFAULT_BAUD = 4              # 38400bps
DEFAULT_PARITY = 0            # Disabled
DEFAULT_WAKE = 5              # 1.0s
DEFAULT_DELAY_MS = 0
DEFAULT_FEC = True
DEFAULT_LOCAL_ADDR = 58       # 0x3A
DEFAULT_TARGET_ADDR = 58      # 0x3A
DEFAULT_PACKET_LEN = 32
DEFAULT_COMPLETE = True
DEFAULT_FIELD_STRENGTH = False
DEFAULT_CARRIER_SENSE = False


@dataclass
class UtcConfig:
    """UTC 模块当前配置；索引类字段对应本模块里的选项列表下标。"""

    model: str = DEFAULT_MODEL
    freq_mhz: float = DEFAULT_FREQ_MHZ
    air_rate: int = DEFAULT_AIR_RATE
    power: int = DEFAULT_POWER
    baud: int = DEFAULT_BAUD
    parity: int = DEFAULT_PARITY
    wake: int = DEFAULT_WAKE
    delay_ms: int = DEFAULT_DELAY_MS
    fec: bool = DEFAULT_FEC
    local_addr: int = DEFAULT_LOCAL_ADDR
    target_addr: int = DEFAULT_TARGET_ADDR
    packet_len: int = DEFAULT_PACKET_LEN
    complete: bool = DEFAULT_COMPLETE
    field_strength: bool = DEFAULT_FIELD_STRENGTH
    carrier_sense: bool = DEFAULT_CARRIER_SENSE


def _check_index(name: str, value: int, seq: list[str]) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value < len(seq):
        raise ValueError(f"{name} 选项下标无效：{value!r}")


def baud_ui_to_wire(index: int) -> int:
    """界面波特率下标 → 配置帧里的 wire 值。

    wire 0..7 对应界面下标 2..9（9600..256000），
    wire 8..9 对应界面下标 0..1（2400/4800）。
    """
    _check_index("串口波特率", index, BAUDS)
    return index + 8 if index < 2 else index - 2


def baud_wire_to_ui(wire: int) -> int | None:
    """配置帧里的 wire 值 → 界面波特率下标；未知值返回 None。"""
    if 0 <= wire < 8:
        return wire + 2
    if 8 <= wire < 10:
        return wire - 8
    return None


def packet_len_to_wire(length: int) -> int:
    """包长（2/4/8/16/32/64 字节）→ wire 值（1..6）。"""
    if length not in PACKET_LENGTHS:
        raise ValueError(f"包长设定只能是 {PACKET_LENGTHS}，当前 {length!r}")
    return {2: 1, 4: 2, 8: 3, 16: 4, 32: 5, 64: 6}[length]


def packet_wire_to_len(wire: int) -> int | None:
    """wire 值（1..6）→ 包长；0 或超界返回 None（原工具不选任何 radio）。"""
    if 1 <= wire <= 6:
        return 1 << wire
    return None


def validate_config(cfg: UtcConfig) -> UtcConfig:
    """校验配置值；返回同一对象，出错抛 ValueError。"""
    if cfg.model not in MODELS:
        raise ValueError(f"无线模块型号无效：{cfg.model!r}")
    try:
        f = float(cfg.freq_mhz)
    except (TypeError, ValueError) as exc:
        raise ValueError("射频工作频率要是数字（MHz），例如 433.92") from exc
    if not (f == f and 1.0 <= f <= 2000.0):  # NaN / 超界
        raise ValueError(f"射频工作频率超出范围：{cfg.freq_mhz!r} MHz")
    _check_index("射频空中速率", cfg.air_rate, AIR_RATES)
    _check_index("射频发射功率", cfg.power, POWERS)
    _check_index("串口波特率", cfg.baud, BAUDS)
    _check_index("串口奇偶校验", cfg.parity, PARITIES)
    _check_index("唤醒时间间隔", cfg.wake, WAKE_TIMES)
    if not isinstance(cfg.delay_ms, int) or isinstance(cfg.delay_ms, bool) \
            or not 0 <= cfg.delay_ms <= 255:
        raise ValueError("延时触发时间要是 0~255 的整数（ms）")
    for name, v in (("本机地址", cfg.local_addr), ("目标地址", cfg.target_addr)):
        if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 255:
            raise ValueError(f"{name}要是 0~255 的整数")
    if cfg.packet_len not in PACKET_LENGTHS:
        raise ValueError(f"包长设定只能是 {PACKET_LENGTHS}")
    return cfg


def build_write_frame(cfg: UtcConfig) -> bytes:
    """按反汇编结果构造 23 字节写配置帧。"""
    validate_config(cfg)
    freq_raw = int(round(float(cfg.freq_mhz) * 1000))
    if not 0 <= freq_raw <= 0xFFFFFF:
        raise ValueError("频率数值过大，无法编码为 3 字节 kHz 值")
    cfg_bytes = bytes([
        cfg.air_rate,
        cfg.power,
        baud_ui_to_wire(cfg.baud),
        cfg.parity,
        cfg.wake,
        cfg.delay_ms,
        1 if cfg.fec else 0,
        cfg.local_addr,
        cfg.target_addr,
        packet_len_to_wire(cfg.packet_len),
        (1 if cfg.complete else 0)
        | (2 if cfg.field_strength else 0)
        | (4 if cfg.carrier_sense else 0),
    ])
    frame = WRITE_HEADER + freq_raw.to_bytes(3, "big") + cfg_bytes
    assert len(frame) == 23
    return frame


def parse_config_response(data: bytes) -> dict[str, Any]:
    """解析一个读配置成功帧（至少 26 字节，[0]=='$' 且 [7]=='$'）。"""
    if len(data) < READ_RESPONSE_LEN:
        raise ValueError(f"读配置应答长度不足：{len(data)} < {READ_RESPONSE_LEN}")
    seg = data[:READ_RESPONSE_LEN]
    if seg[0] != 0x24 or seg[7] != 0x24:
        raise ValueError("不是 UTC 读配置应答（缺少 $ 帧标记）")
    version = f"{seg[4]}.{seg[5]}.{seg[6]}"
    freq_raw = (seg[12] << 16) | (seg[13] << 8) | seg[14]
    baud_ui = baud_wire_to_ui(seg[17])
    return {
        "kind": "config",
        "version": version,
        "freq_mhz": round(freq_raw * 0.001, 6),
        "air_rate": seg[15],
        "power": seg[16],
        "baud_wire": seg[17],
        "baud_ui": baud_ui,
        "parity": seg[18],
        "wake": seg[19],
        "delay_ms": seg[20],
        "fec": bool(seg[21] & 1),
        "local_addr": seg[22],
        "target_addr": seg[23],
        "packet_wire": seg[24],
        "packet_len": packet_wire_to_len(seg[24]),
        "complete": bool(seg[25] & 1),
        "field_strength": bool(seg[25] & 2),
        "carrier_sense": bool(seg[25] & 4),
        "flags_raw": seg[25],
        "raw": seg,
    }


class UtcResponseParser:
    """串口字节流 → UTC 应答。

    支持拆包/粘包：读配置需要 26 字节且 ``[7]=='$'``；写配置应答是
    以 ``$`` 开头、``[7]!='$'`` 的短帧（原工具只检查前 8 字节）。
    解析结果是 dict：``kind`` 为 ``config`` / ``write_ack`` / ``unknown``。
    """

    def __init__(self) -> None:
        self.buf = bytearray()

    def reset(self) -> None:
        self.buf.clear()

    def feed(self, data: bytes, *, write_pending: bool = False,
             read_pending: bool = False) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if data:
            self.buf.extend(data)
        while self.buf:
            # 丢掉帧前的杂散数据
            idx = self.buf.find(b"$")
            if idx < 0:
                self.buf.clear()
                break
            if idx > 0:
                del self.buf[:idx]
            # 写配置后原工具只要求收到 '$' 开头的应答（可能短于 8 字节）；
            # 由调用方在 pending="write" 时告诉解析器，避免等不到 8 字节超时。
            if write_pending:
                out.append({"kind": "write_ack", "raw": bytes(self.buf)})
                self.buf.clear()
                break
            # 读配置应答：需等满 26 字节；若第 8 字节是 $，先等到 26 字节
            if len(self.buf) >= 8 and self.buf[7] == 0x24:
                if len(self.buf) < READ_RESPONSE_LEN:
                    break
                try:
                    rec = parse_config_response(bytes(self.buf[:READ_RESPONSE_LEN]))
                except ValueError:
                    # 不是合法读应答，跳过这个 '$' 继续找下一个
                    del self.buf[:1]
                    continue
                out.append(rec)
                del self.buf[:READ_RESPONSE_LEN]
                continue
            if read_pending:
                # 正在等读配置应答：若第 8 字节不是 $，这个 $ 只是普通传感器
                # 数据里的字节；丢掉它继续找真正的 26 字节配置帧。
                del self.buf[:1]
                continue
            # 写配置成功应答：以 $ 开头，第 8 字节不是 $；
            # 至少收到 8 字节再判定，避免把拆开的读应答误判成写应答。
            if len(self.buf) >= 8:
                raw = bytes(self.buf)
                out.append({"kind": "write_ack", "raw": raw})
                # 短应答后可能紧跟下一帧；留到下一个 '$' 之前全部消费
                nxt = raw.find(b"$", 1)
                if nxt > 0:
                    del self.buf[:nxt]
                    continue
                self.buf.clear()
                break
            break
        return out


def config_to_dict(cfg: UtcConfig) -> dict[str, Any]:
    return asdict(cfg)


def config_from_dict(d: Any) -> UtcConfig:
    """容错读 JSON 配置；缺失/非法字段回退默认。"""
    base = UtcConfig()
    if not isinstance(d, dict):
        return base
    for key in base.__dataclass_fields__:
        if key not in d:
            continue
        val = d[key]
        cur = getattr(base, key)
        try:
            if isinstance(cur, bool):
                setattr(base, key, bool(val))
            elif isinstance(cur, int):
                setattr(base, key, int(val))
            elif isinstance(cur, float):
                setattr(base, key, float(val))
            else:
                setattr(base, key, str(val))
        except (TypeError, ValueError):
            pass
    try:
        validate_config(base)
    except ValueError:
        return UtcConfig()
    return base


def load_config_file(path: Path | str) -> UtcConfig:
    try:
        return config_from_dict(json.loads(Path(path).read_text(encoding="utf-8")))
    except Exception:
        return UtcConfig()


def save_config_file(path: Path | str, cfg: UtcConfig) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(config_to_dict(cfg), ensure_ascii=False, indent=2),
                 encoding="utf-8")


def compose_cfg_from_response(resp: dict[str, Any], current: UtcConfig) -> UtcConfig:
    """把读配置应答合并到当前配置：型号保持 UI 选择（应答里没有型号）。"""
    cfg = UtcConfig(**config_to_dict(current))
    if 0 <= int(resp.get("air_rate", -1)) < len(AIR_RATES):
        cfg.air_rate = int(resp["air_rate"])
    if 0 <= int(resp.get("power", -1)) < len(POWERS):
        cfg.power = int(resp["power"])
    if resp.get("baud_ui") is not None:
        cfg.baud = int(resp["baud_ui"])
    if 0 <= int(resp.get("parity", -1)) < len(PARITIES):
        cfg.parity = int(resp["parity"])
    if 0 <= int(resp.get("wake", -1)) < len(WAKE_TIMES):
        cfg.wake = int(resp["wake"])
    cfg.freq_mhz = float(resp.get("freq_mhz", cfg.freq_mhz))
    cfg.delay_ms = int(resp.get("delay_ms", cfg.delay_ms))
    cfg.fec = bool(resp.get("fec", cfg.fec))
    cfg.local_addr = int(resp.get("local_addr", cfg.local_addr))
    cfg.target_addr = int(resp.get("target_addr", cfg.target_addr))
    if resp.get("packet_len") is not None:
        cfg.packet_len = int(resp["packet_len"])
    cfg.complete = bool(resp.get("complete", cfg.complete))
    cfg.field_strength = bool(resp.get("field_strength", cfg.field_strength))
    cfg.carrier_sense = bool(resp.get("carrier_sense", cfg.carrier_sense))
    return cfg
