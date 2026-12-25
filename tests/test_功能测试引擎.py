# -*- coding: utf-8 -*-
"""无头自测 功能测试.py 的纯逻辑引擎（quick/full 预设 + FakeDevice）。

用法：python test_功能测试引擎.py
通过标准：打印每步结果且 SUMMARY 中 failed==0（quick/full 两轮都全过）。
"""
import sys, time, pathlib

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))
try:
    sys.stdout.reconfigure(encoding="utf-8")   # GBK 控制台打不出 ✓/✗
except Exception:
    pass
import 功能测试 as ft


def run(mod, bid, preset, sensor_code=0x04):
    steps = ft.build_plan(mod, bid, sensor_code=sensor_code, preset=preset)
    dev = ft.FakeDevice(mod, bid, sensor_code=sensor_code)
    runner = ft.TestRunner(steps, dev, timeout=0.5)
    runner.start()
    t0 = time.time()
    while not runner.finished and time.time() - t0 < 30:
        runner.poll()
        time.sleep(0.005)
    for r in runner.results:
        print(f"  [{r['status']:>7}] {r['step']:<8} {r['cmd']:<6} {r['detail']}")
    s = ft.summarize(runner.results)
    print(f"  → {preset}: 通过 {s['passed']}/{s['total']}"
          + (f"（失败：{s['failed_names']}）" if s['failed'] else ""))
    return s['failed'] == 0 and runner.finished


def main():
    mod = b'\x04\xaa\x17'
    bid = [0x04, 0, 0, 0, 0, 0, 0x17]
    ok_q = run(mod, bid, 'quick')
    ok_f = run(mod, bid, 'full')
    # 超时分支：让 0x03（读当前地址）不回包
    silent_dev = ft.FakeDevice(mod, bid, silent_cmds=(0x03,))
    steps = ft.build_plan(mod, bid, preset='quick')
    r2 = ft.TestRunner(steps, silent_dev, timeout=0.2)
    r2.start()
    t0 = time.time()
    while not r2.finished and time.time() - t0 < 10:
        r2.poll()
        time.sleep(0.005)
    timed_out = [r for r in r2.results if r['status'] == 'timeout']
    print(f"  超时分支：{timed_out[0]['step'] if timed_out else '无'} → "
          f"{'正确超时' if timed_out else '未触发'}")
    ok_t = bool(timed_out)
    ok = ok_q and ok_f and ok_t
    print("\n自测" + ("全部通过 ✓" if ok else "未通过 ✗"))
    raise SystemExit(0 if ok else 1)


if __name__ == '__main__':
    main()
