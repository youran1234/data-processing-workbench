# -*- coding: utf-8 -*-
"""功能测试 —— 纯逻辑引擎：自动组帧 → 发送 → 解析 → 判定 → 归档。

不依赖 Tk，可无头自测（见 test_功能测试引擎.py / FakeDevice）。
界面（数据处理工作台.py）只负责把它接到真实的串口收发通道上。

核心接口：
    build_plan(mod, bid, sensor_code, broadcast, preset, include_time_sync)
        → list[Step]                     组装一组安全的测试步骤（含组好的帧）
    TestRunner(steps, transport, timeout, on_step, on_done, now_fn)
        .start()  发第 0 步          .poll()  轮询应答/超时、推进
        .stop()   提前终止          .results  结果列表        .finished
    FakeDevice(mod, bid, sensor_code, silent_cmds)
        实现 send(frame)/drain()，按帧里的指令码造 canned 应答，供无头测试
    make_reply_row(frame)  用 ep.parse_reply 把一帧应答变成「应答行」dict
    report_to_txt(meta, rows, path)      写人类可读报告
    archive_report(meta, rows, out_dir)  写 .txt（并把应答行一并记到 meta["replies"]）

transport 协议（真机/假设备都满足）：
    send(frame: bytes) -> None          发一帧
    drain()    -> list[dict]            返回自上次 drain 以来新增的「应答行」
应答行 = ep.parse_reply 的输出 dict（含 cmd / summary / fields / payload_hex / raw_hex）。
"""
from __future__ import annotations

import datetime as dt
import time

import e22_proto as ep


# ---------------------------------------------------------------- 常量
_FREQ_MARKER = bytes([0x6A, 0x30, 0x31, 0x0A, 0x01, 0x02])
_TEMP_MARKER = bytes([0x6A, 0x30, 0x31, 0x0A, 0x01, 0x01])
_FRAME_CMD_IDX = 14          # 下发帧里指令码的下标：mod(3) 02 mod(3) bid(7) cmd


# ---------------------------------------------------------------- 步骤
class Step:
    """一个测试步骤：要发的帧 + 期望收到的指令码 + 判定函数。"""

    __slots__ = ("label", "frame", "expected_cmd", "judge", "params_hex")

    def __init__(self, label: str, frame: bytes, expected_cmd: int,
                 judge=None, params_hex: str = "") -> None:
        self.label = label
        self.frame = bytes(frame)
        self.expected_cmd = int(expected_cmd)
        self.judge = judge          # (row, ctx) -> (ok: bool, detail: str)
        self.params_hex = params_hex

    def to_dict(self) -> dict:
        return {"label": self.label, "cmd": f"0x{self.expected_cmd:02X}",
                "frame_hex": self.frame.hex(" ").upper(), "params_hex": self.params_hex}


# ---------------------------------------------------------------- 判定函数
def judge_ack(row: dict, ctx=None) -> tuple[bool, str]:
    s = (row.get("summary") or "").strip()
    if s.lower().startswith("ok") or "成功" in s or "OK" in s:
        return True, f"应答：{s}"
    return False, f"应答异常：{s or '(空)'}"


def judge_text(row: dict, ctx=None) -> tuple[bool, str]:
    p = (row.get("payload_hex") or "").strip()
    if p:
        ver = row.get("fields", {}).get("版本") or p
        return True, f"版本：{ver}"
    return False, "版本为空"


def judge_clock(row: dict, ctx=None) -> tuple[bool, str]:
    t = row.get("fields", {}).get("时间")
    if t:
        return True, f"时钟：{t}"
    return False, "时钟无有效值"


def judge_groups(row: dict, ctx=None) -> tuple[bool, str]:
    gs = row.get("fields", {}).get("groups")
    if not gs:
        return False, "无数据组"
    for g in gs:
        if "错误" in (g.get("values") or {}):
            return False, f"解析错误：{g['values']}"
    return True, f"{len(gs)} 组数据"


def judge_addr(row: dict, ctx=None) -> tuple[bool, str]:
    a = row.get("fields", {}).get("地址")
    if a:
        return True, f"当前地址 {a}"
    return False, "地址为空"


def judge_timer_read(row: dict, ctx=None) -> tuple[bool, str]:
    s = (row.get("summary") or "").strip()
    return (True, s) if s else (True, "未设置定时采集（正常）")


# ---------------------------------------------------------------- 组帧辅助
def _bcd8(when: dt.datetime | None = None) -> bytes:
    """8 字节 BCD 时间：10ms值, 秒, 分, 时, 星期, 日, 月, 年。"""
    w = when or dt.datetime.now()
    ms10 = (w.microsecond // 10_000) % 100
    vals = [ms10, w.second, w.minute, w.hour, w.isoweekday() % 7,
            w.day, w.month, w.year % 100]
    return bytes(((v // 10) << 4) | (v % 10) for v in vals)


def _i16(v: int) -> bytes:
    return (v & 0xFFFF).to_bytes(2, "big")


def _strain_block(freqs=(13654, 17195, 0, 0), temps=(380, 346, 380, 0)) -> bytes:
    """32 字节应变/裂缝数据块 = 16B 频率帧 + 16B 温度帧（温度以 1/16 ℃ 计）。"""
    freq_sub = _FREQ_MARKER + b"".join(_i16(v) for v in freqs) + b"\x00\x00"
    temp_sub = _TEMP_MARKER + b"".join(_i16(v) for v in temps) + b"\x00\x00"
    return freq_sub + temp_sub


def _group(sensor_code: int) -> bytes:
    """一组的 payload：8B BCD 时间 + N 字节传感器数据。"""
    n = ep.SENSORS.get(sensor_code, {}).get("payload", 0)
    data = _strain_block() if sensor_code in ep.STRAIN_TYPES else b"\x00" * n
    return _bcd8() + data[:n] if n else _bcd8()


# ---------------------------------------------------------------- 组计划
def build_plan(mod: bytes, bid, sensor_code: int | None = None,
               broadcast: bool = False, preset: str = "full",
               include_time_sync: bool = False) -> list[Step]:
    """组装一组安全的测试步骤。

    preset="quick"：唤醒 → 读版本 → 读时钟 → 读最近一组(0x06) → 读当前地址(0x03)。
    preset="full" ：quick 基础上再加 采集(0x0A) → 读最近三组(0x0E) → 读定时参数(0x32)。
    include_time_sync：追加 对时(0x2C 本机) → 读时钟(0x2B) 验证；默认关闭（属状态改动）。
    """
    mod = bytes(mod)
    preset = (preset or "full").lower()

    steps: list[Step] = []

    def add(label, frame, cmd, judge=None, params_hex=""):
        steps.append(Step(label, frame, cmd, judge, params_hex))

    add("唤醒", ep.wake(mod, bid, sensor_type=sensor_code, broadcast=broadcast),
        0x18, judge_ack)
    add("读版本", ep.build_command(mod, bid, 0x11, sensor_type=sensor_code,
                                   broadcast=broadcast), 0x11, judge_text)
    add("读时钟", ep.read_clock(mod, bid, sensor_code, broadcast), 0x2B, judge_clock)

    if preset == "full":
        f = ep.sample(mod, bid, 0x03, 0x02, sensor_code, broadcast)
        add("采集", f, 0x0A, judge_groups, "03 02")
        add("读最近三组", ep.build_command(mod, bid, 0x0E, sensor_type=sensor_code),
            0x0E, judge_groups)
        add("读当前地址", ep.build_command(mod, bid, 0x03, sensor_type=sensor_code),
            0x03, judge_addr)
        add("读定时参数", ep.build_command(mod, bid, 0x32, sensor_type=sensor_code),
            0x32, judge_timer_read)
    else:
        add("读最近一组", ep.build_command(mod, bid, 0x06, sensor_type=sensor_code),
            0x06, judge_groups)
        add("读当前地址", ep.build_command(mod, bid, 0x03, sensor_type=sensor_code),
            0x03, judge_addr)

    if include_time_sync:
        add("对时(本机)", ep.set_clock(mod, bid, dt.datetime.now(),
                                       sensor_type=sensor_code), 0x2C, judge_ack,
            ep.default_params_for(0x2C).hex(" ").upper())
        add("对时验证", ep.read_clock(mod, bid, sensor_code), 0x2B, judge_clock)

    return steps


# ---------------------------------------------------------------- 运行器
class TestRunner:
    """串行跑完一组步骤：发帧 → 等匹配指令码的应答 → 判定 → 推进/超时。

    由外部轮询驱动（Tk 用 after(200) 调 .poll()；无头用循环调）。
    """

    def __init__(self, steps: list[Step], transport, timeout: float = 5.0,
                 on_step=None, on_done=None, now_fn=None,
                 interval_ms=None) -> None:
        self.steps = list(steps)
        self.transport = transport
        self.timeout = timeout
        self.on_step = on_step
        self.on_done = on_done
        self._now = now_fn or time.monotonic
        self._interval_ms = interval_ms          # code -> 该命令后到下一条前的等待(ms)
        self._idx = -1
        self._t0 = 0.0
        self._wait_until = 0.0
        self._finished = False
        self._stopped = False
        self.results: list[dict] = []

    @property
    def finished(self) -> bool:
        return self._finished

    @property
    def running(self) -> bool:
        return not self._finished

    def start(self) -> None:
        if not self.steps:
            self._finish()
            return
        self._idx = 0
        self._send_current()

    def stop(self) -> None:
        if not self._finished:
            self._stopped = True
            self._finish()

    def poll(self) -> bool:
        """推进一步；返回是否已结束。调用方在 finished 为真时停止轮询。"""
        if self._finished:
            return True
        if self._wait_until:
            if self._now() < self._wait_until:
                return False
            self._wait_until = 0.0
            self._send_current()
        step = self.steps[self._idx]
        matched = self._match(step)
        if matched is not None:
            ok, detail = self._judge(step, matched)
            self._record(step, "pass" if ok else "fail", detail, matched)
            if self.on_step:
                self.on_step(self._idx, step, "pass" if ok else "fail")
            self._advance()
            return self._finished
        if self._now() - self._t0 >= self.timeout:
            self._record(step, "timeout", f"{self.timeout:g}s 内无应答", None)
            if self.on_step:
                self.on_step(self._idx, step, "timeout")
            self._advance()
            return self._finished
        return self._finished

    # -- 内部
    def _delay_ms(self, code: int | None) -> float:
        """该指令发出后、下一条指令前的等待毫秒数（可配置，默认 0）。"""
        if self._interval_ms is None:
            return 0.0
        try:
            return max(0.0, float(self._interval_ms(code)))
        except Exception:                                  # noqa: BLE001
            return 0.0

    def _send_current(self) -> None:
        step = self.steps[self._idx]
        self._t0 = self._now()
        self.transport.send(step.frame)

    def _match(self, step: Step) -> dict | None:
        for row in self.transport.drain():
            if row.get("cmd") == step.expected_cmd:
                return row
        return None

    def _judge(self, step: Step, row: dict) -> tuple[bool, str]:
        if step.judge:
            try:
                return step.judge(row)
            except Exception as exc:                       # noqa: BLE001
                return False, f"判定异常 {exc}"
        return True, "收到应答"

    def _advance(self) -> None:
        prev = self.steps[self._idx]
        delay = self._delay_ms(prev.expected_cmd)
        self._idx += 1
        if self._idx >= len(self.steps):
            self._finish()
            return
        if delay > 0:
            self._wait_until = self._now() + delay / 1000.0
        else:
            self._wait_until = 0.0
            self._send_current()

    def _record(self, step: Step, status: str, detail: str, row: dict | None) -> None:
        self.results.append({
            "step": step.label, "cmd": f"0x{step.expected_cmd:02X}",
            "frame_hex": step.frame.hex(" ").upper(), "params_hex": step.params_hex,
            "status": status, "detail": detail,
            "reply": (row.get("summary") if row else None),
            "reply_hex": (row.get("payload_hex") if row else ""),
        })

    def _finish(self) -> None:
        if self._finished:
            return
        self._finished = True
        if self.on_done:
            self.on_done(self.results)


# ---------------------------------------------------------------- 无头假设备
def fake_reply_frame(mod: bytes, bid, cmd: int, payload: bytes,
                     type_code: int = 0x04, rfm: int = 0x02) -> bytes:
    """构造一帧可被 ep.parse_reply 解析的设备应答帧。

    帧布局：START(5) 00 N(1) rfm(1) mod(3) bid(7) cmd(1) payload(n) 帧尾(5)
    N = 总长 - 7。
    """
    full = bytes(bid) if len(bytes(bid)) == 7 else bytes([type_code]) + b"\x00" * 6 + bytes(bid)
    n = 17 + len(payload)
    return (ep.START + b"\x00" + bytes([n]) + bytes([rfm])
            + bytes(mod) + full + bytes([cmd]) + bytes(payload) + ep.FRAME_TAIL)


def make_reply_row(frame: bytes) -> dict:
    return ep.parse_reply(frame)


class FakeDevice:
    """按下发帧里的指令码造 canned 应答，满足 send/drain 协议，供无头自测。

    silent_cmds：这些指令不回包（用来验证超时分支）。
    """

    def __init__(self, mod: bytes, bid, sensor_code: int = 0x04,
                 silent_cmds=()) -> None:
        self.mod = bytes(mod)
        self.bid = bid
        self.sensor_code = int(sensor_code)
        self.silent = set(silent_cmds)
        self.sent: list[bytes] = []
        self._pending: list[dict] = []

    def send(self, frame: bytes) -> None:
        self.sent.append(bytes(frame))
        cmd = int(frame[_FRAME_CMD_IDX])
        if cmd in self.silent:
            return
        self._pending.append(make_reply_row(
            fake_reply_frame(self.mod, self.bid, cmd,
                             self._canned(cmd), self.sensor_code)))

    def drain(self) -> list[dict]:
        out, self._pending = self._pending, []
        return out

    def _canned(self, cmd: int) -> bytes:
        if cmd == 0x18:
            return b"OK"
        if cmd == 0x11:
            return b"V1.0.3"
        if cmd == 0x2B:
            return _bcd8()
        if cmd == 0x06:
            return _group(self.sensor_code)
        if cmd == 0x0E:
            return b"".join(_group(self.sensor_code) for _ in range(3))
        if cmd in (0x0A, 0x0F):
            return b"".join(_group(self.sensor_code) for _ in range(2))
        if cmd == 0x03:
            return (0x000010).to_bytes(3, "big")
        if cmd == 0x32:
            return bytes(9)
        if cmd == 0x2C:
            return b"OK"
        return b""


# ---------------------------------------------------------------- 报告
def report_to_txt(meta: dict, rows: list[dict], path) -> str:
    passed = sum(1 for r in rows if r["status"] == "pass")
    lines = [
        "数据处理工作台 功能测试报告",
        f"时间：{meta.get('time', '')}",
        f"设备：{meta.get('device', '')}   类型：{meta.get('type', '')}   "
        f"广播：{'是' if meta.get('broadcast') else '否'}   "
        f"预设：{meta.get('preset', '')}",
        "",
        "序号  步骤        指令    结果     详情",
        "----  ---------   -----   -------   ----------------------------",
    ]
    for i, r in enumerate(rows, 1):
        lines.append(f"{i:02d}   {r['step']:<9} {r['cmd']:<7} "
                     f"{r['status']:<8} {r.get('detail', '')}")
        if r.get("reply_hex"):
            lines.append(f"        应答：{r['reply'] or ''}   （{r['reply_hex']}）")
    lines += ["", f"通过 {passed}/{len(rows)}",
              f"报告文件：{path}"]
    text = "\n".join(lines)
    p = str(path)
    import pathlib
    pathlib.Path(p).parent.mkdir(parents=True, exist_ok=True)
    pathlib.Path(p).write_text(text, encoding="utf-8")
    return p


def archive_report(meta: dict, rows: list[dict], out_dir) -> str:
    """写 输出/功能测试_YYYYmmdd_HHMMSS.txt；meta 里附带应答行供界面/DB 复用。"""
    import pathlib
    out_dir = pathlib.Path(out_dir)
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    path = out_dir / f"功能测试_{ts}.txt"
    return report_to_txt(meta, rows, path)


def summarize(rows: list[dict]) -> dict:
    """给事件日志/界面用的一句话汇总。"""
    total = len(rows)
    passed = sum(1 for r in rows if r["status"] == "pass")
    failed = [r for r in rows if r["status"] in ("fail", "timeout")]
    return {"total": total, "passed": passed,
            "failed": total - passed,
            "failed_names": [f"{r['step']}({r['status']})" for r in failed]}
