# -*- coding: utf-8 -*-
"""无头自测 v1.36：命令间隔配置 + 多帧拆分 + TestRunner 步间等待。不碰真实串口。

用法：python test_命令间隔与帧解析.py（全过退出码 0）
"""
import pathlib
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import 功能测试 as ft
import debug_kit as dk
import e22_proto as ep

MOD = bytes.fromhex("04 AA 17")
BID = [0x04, 0, 0, 0, 0, 0, 0x17]


def check(cond: bool, name: str, detail: str = "") -> None:
    print(f"  [{'OK' if cond else 'FAIL'}] {name}" + (f"：{detail}" if detail else ""))
    if not cond:
        raise SystemExit(1)


def test_cmd_intervals() -> None:
    print("1) 命令间隔配置读写")
    tmp = pathlib.Path(tempfile.mkdtemp())
    path = tmp / "配置" / "命令间隔.json"
    cfg = dk.load_cmd_intervals(path)
    check(cfg["default"] == dk.DEFAULT_CMD_INTERVAL_MS, "默认配置回退",
          f"default={cfg['default']}")
    check(dk.cmd_interval_ms(cfg, 0x18) == 300 and dk.cmd_interval_ms(cfg, 0x11) == 150,
          "按指令取值 + 未配置回退默认")
    dk.save_cmd_intervals(path, {"default": 200, 0x18: 500, 0x0A: 0})
    raw = path.read_text(encoding="utf-8")
    check('"0x18": 500' in raw and '"0x0A": 0' in raw, "写回 JSON 用 0xNN 键", raw.replace("\n", " "))
    loaded = dk.load_cmd_intervals(path)
    check(loaded["default"] == 200 and loaded[0x18] == 500 and loaded[0x0A] == 0,
          "重新读取一致")
    check(dk.cmd_interval_ms(loaded, 0x0A) == 0, "配置为 0 时立即发送")
    check(dk.cmd_interval_ms(loaded, 0x31) == 400, "未改项保留默认")


def test_split_frames() -> None:
    print("2) 多条指令帧拆分")
    f1 = ep.wake(MOD, BID, sensor_type=0x04)
    f2 = ep.read_clock(MOD, BID, sensor_type=0x04)
    f3 = ep.build_command(MOD, BID, 0x0A, bytes([0x03, 0x02]), sensor_type=0x04)
    joined = f1 + f2 + f3
    frames = dk.split_command_frames(joined)
    check(len(frames) == 3 and frames[0] == f1 and frames[1] == f2 and frames[2] == f3,
          "三帧拼接能按帧尾拆成 3 条", f"len={len(frames)}")
    check(dk.split_command_frames(f1) == [f1], "单帧原样返回")
    junk = b"\x01\x02" * 15
    check(dk.split_command_frames(junk) == [junk], "无帧尾数据原样返回")
    check(dk.split_command_frames(b"") == [b""], "空数据安全")


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class TimedDev(ft.FakeDevice):
    def __init__(self, clock: Clock, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.clock = clock
        self.send_times: list[float] = []

    def send(self, frame: bytes) -> None:
        self.send_times.append(round(self.clock.t, 3))
        super().send(frame)


def test_runner_interval() -> None:
    print("3) TestRunner 按指令间隔等待后再发下一条")
    clock = Clock()
    dev = TimedDev(clock, MOD, BID, sensor_code=0x04)
    steps = ft.build_plan(MOD, BID, sensor_code=0x04, preset="quick")
    # quick 步骤：唤醒 0x18 → 读版本 0x11 → 读时钟 0x2B → 读最近一组 0x06 → 读当前地址 0x03
    table = {0x18: 300, 0x11: 0, 0x2B: 250, 0x06: 100}
    runner = ft.TestRunner(steps, dev, timeout=1.0, now_fn=clock,
                           interval_ms=lambda c: table.get(c, 0))
    runner.start()
    guard = 0
    while not runner.finished and guard < 5000:
        runner.poll()
        clock.t += 0.05
        guard += 1
    check(runner.finished, "测试能跑完")
    check(all(r["status"] == "pass" for r in runner.results),
          "全部步骤通过", f"{ft.summarize(runner.results)}")
    gaps = [round(b - a, 3) for a, b in zip(dev.send_times, dev.send_times[1:])]
    check(len(gaps) == len(steps) - 1, "发送次数等于步骤数", f"times={dev.send_times}")
    check(gaps[0] >= 0.30, "0x18 后等够 300ms", f"gaps={gaps}")
    check(gaps[1] == 0.0, "0x11 配置 0 → 紧接着发", f"gaps={gaps}")
    check(gaps[2] >= 0.25, "0x2B 后等够 250ms", f"gaps={gaps}")
    check(gaps[3] >= 0.10, "0x06 后等够 100ms", f"gaps={gaps}")


def main() -> None:
    test_cmd_intervals()
    test_split_frames()
    test_runner_interval()
    print("\nv1.36 无头自测全部通过 ✓")


if __name__ == "__main__":
    main()
