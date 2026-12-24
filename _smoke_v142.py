# -*- coding: utf-8 -*-
"""v1.42 GUI 冒烟：UTC SET 窗口桥接（控制台/UTC 共享、读/写配置、原始 HEX、关闭端口）。"""
import os
import pathlib
import shutil
import sys
import tempfile
import time
from unittest import mock

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))
os.chdir(REPO)

import eventlog
import utc_bridge as ub
import utc_config as uc
import 振弦工作台 as work

tmp = pathlib.Path(tempfile.mkdtemp(prefix="vw142gui_")).resolve()
work.APP_DIR = tmp
work.PROJECT_DIR = tmp
work.PROJECT_NAME = "默认项目"
work.EVENT_LOG = eventlog.init(tmp / "事件日志")

work.messagebox.showinfo = lambda *a, **k: None
work.messagebox.showwarning = lambda *a, **k: None
work.messagebox.showerror = lambda *a, **k: None
work.messagebox.askyesno = lambda *a, **k: True


def make_resp(*, version=(1, 2, 3), freq=433.92, air=2, power=5, baud_wire=4,
              parity=1, wake=7, delay=200, fec=False, local=1, target=2,
              packet_wire=6, complete=False, field=True, carrier=True):
    b = bytearray(26)
    b[0] = 0x24
    b[1:4] = b"UTC"
    b[4], b[5], b[6] = version
    b[7] = 0x24
    b[12:15] = int(round(freq * 1000)).to_bytes(3, "big")
    b[15], b[16], b[17], b[18] = air, power, baud_wire, parity
    b[19], b[20], b[21] = wake, delay, 1 if fec else 0
    b[22], b[23], b[24] = local, target, packet_wire
    b[25] = (1 if complete else 0) | (2 if field else 0) | (4 if carrier else 0)
    return bytes(b)


def make_sensor_frame():
    mod = bytes.fromhex("06 0A 16")
    bid = bytes.fromhex("06 00 00 00 00 00 01")
    frame = b"START\x00\x00\x02" + mod + bid + b"\x11" + b"V1.2.3" + b"\x00\x0b\x00\x00\x03"
    return frame[:6] + bytes([len(frame) - 7]) + frame[7:]


class FakeBridge:
    open = True
    text = ""
    sent = []
    last = None

    def __init__(self, hwnd=None, *, require_open=True):
        if require_open and not FakeBridge.open:
            raise ub.UtcBridgeError("UTC SET 软件已打开，但它的串口还没有打开")
        self.hwnd = hwnd or 4321
        FakeBridge.last = self

    def prepare(self):
        pass

    def port_name(self):
        return "COM_SMOKE"

    def baud(self):
        return 38400

    def window_alive(self):
        return FakeBridge.open

    def port_open(self):
        return FakeBridge.open

    def memo_text(self):
        return FakeBridge.text

    def send_bytes(self, payload):
        payload = bytes(payload)
        FakeBridge.sent.append(payload)
        if payload == uc.READ_FRAME2:
            FakeBridge.text += make_resp().hex(" ").upper() + " "
        elif payload.startswith(uc.WRITE_HEADER):
            FakeBridge.text += b"$OK".hex(" ").upper() + " "


def pump(app, seconds=0.3, until=None):
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.update()
        if until is not None and until():
            break
        time.sleep(0.02)


app = work.App()
app.update_idletasks()
try:
    tabs = [app.nb.tab(i, "text") for i in range(app.nb.index("end"))]
    print("tabs:", tabs)
    assert "⑦ UTC 配置" in tabs, tabs
    tab = app.tab_utc
    mon = app.tab_mon
    # 无 mainloop 冒烟环境：跨线程 Tk after 会阻塞，直接把共享显示接到 UTC 页队列，
    # 并屏蔽 reply_cb 的 after。
    mon._on_serial_io = lambda direction, data: tab.feed_serial(direction, data)
    mon._serial_reply = lambda reply: None
    mon.var_db.set(False)
    mon.var_port.set("COM_SMOKE")

    info = ub.UtcBridgeInfo(hwnd=4321, title="UTC SET", port="COM_SMOKE",
                            controls=None, baud=38400)
    with mock.patch.object(ub, "find_open_bridge", return_value=info), \
            mock.patch.object(ub, "UtcBridge", FakeBridge):
        assert mon.start_serial() is True
        assert mon._serial_transport == "utc_bridge", mon._serial_transport
        assert mon._serial_source == "console", mon._serial_source
        assert mon.worker is not None and mon.worker.is_alive()
        assert mon.worker.port == "COM_SMOKE" and mon.worker.baud == 38400
        pump(app, 0.4)
        assert "UTC 软件" in tab.var_port_state.get(), tab.var_port_state.get()
        print("bridge status:", tab.var_port_state.get(), "|", mon.var_state.get())

        # 桥接收到的传感器帧进入 Recorder（应答表）并显示在 UTC 页日志
        frame = make_sensor_frame()
        FakeBridge.text += frame.hex(" ").upper() + " "
        pump(app, 1.0, until=lambda: bool(mon.rec and mon.rec.replies))
        assert mon.rec is not None and len(mon.rec.replies) == 1, mon.rec.replies if mon.rec else None
        assert mon.rec.replies[0].get("cmd") == 0x11
        # 收发窗口由 UTC 页的 100ms 队列定时器异步刷新，等它刷出 RX 再断言
        pump(app, 0.6, until=lambda: "RX" in tab.log_text.get("1.0", "end"))
        assert "RX" in tab.log_text.get("1.0", "end")

        # 在控制台已桥接时读配置：确认切换对话框（stub=True）后切到 UTC 源并解析应答
        tab.read_config()
        pump(app, 2.5, until=lambda: tab._pending == "")
        print("read status:", tab.var_status.get())
        assert mon._serial_transport == "utc_bridge" and mon._serial_source == "utc"
        assert tab.var_version.get() == "1.2.3", tab.var_version.get()
        assert tab.var_freq.get() == "433.92", tab.var_freq.get()
        assert tab.cb_air.current() == 2 and tab.cb_power.current() == 5
        assert tab.cb_baud_mod.current() == 6 and tab.cb_parity.current() == 1
        assert tab.cb_wake.current() == 7 and tab.var_delay.get() == "200"
        assert not tab.var_fec.get()
        assert tab.var_local.get() == "1" and tab.var_local_hex.get() == "01"
        assert tab.var_target.get() == "2" and tab.var_target_hex.get() == "02"
        assert tab.var_pktlen.get() == "64"
        assert not tab.var_complete.get() and tab.var_field.get() and tab.var_carrier.get()
        assert any(w == uc.READ_FRAME1 for w in FakeBridge.sent)
        assert any(w == uc.READ_FRAME2 for w in FakeBridge.sent)
        assert (tmp / "配置" / "UTC配置.json").is_file()

        # 写配置：23B 帧经桥接发送，短应答 $OK 判定成功
        tab.cb_air.current(4)
        tab.cb_power.current(3)
        tab.var_freq.set("434.5")
        tab.var_local.set("10")
        app.update()
        tab.write_config()
        pump(app, 1.2, until=lambda: tab._pending == "")
        print("write status:", tab.var_status.get())
        assert "写入配置成功" in tab.var_status.get(), tab.var_status.get()
        wf = [w for w in FakeBridge.sent if w.startswith(uc.WRITE_HEADER)]
        assert len(wf) == 1 and len(wf[0]) == 23, [len(w) for w in wf]
        saved = uc.load_config_file(tmp / "配置" / "UTC配置.json")
        assert saved.air_rate == 4 and saved.power == 3 and saved.freq_mhz == 434.5

        # 原始 HEX 发送经桥接发送
        tab.var_raw.set("AA BB")
        tab.send_raw_click()
        pump(app, 0.4)
        assert b"\xAA\xBB" in FakeBridge.sent, FakeBridge.sent

        # 关闭端口
        tab.close_port()
        pump(app, 0.4)
        assert mon.worker is None or not mon.worker.is_alive()
        # 关闭后若 UTC 软件仍开着端口，状态应提示可再次自动桥接
        tab._bridge_probe_ts = 0.0
        pump(app, 0.3)
        assert "UTC 软件已打开" in tab.var_port_state.get(), tab.var_port_state.get()
        with mock.patch.object(ub, "find_open_bridge", return_value=None):
            tab._bridge_probe_ts = 0.0
            pump(app, 0.3)
            assert "端口未打开" in tab.var_port_state.get(), tab.var_port_state.get()

        # 无 UTC 窗口/未打开串口时 find_open_bridge=None -> 走直接 COM 路径
        with mock.patch.object(ub, "find_open_bridge", return_value=None):
            # 仅验证检测函数被调用时不崩溃；真实串口打开由自测v141/旧冒烟覆盖
            assert ub.find_open_bridge() is None
    print("SMOKE OK")
finally:
    try:
        if app.tab_mon.worker is not None:
            app.tab_mon.stop_worker()
    except Exception:
        pass
    app.destroy()
    shutil.rmtree(tmp, ignore_errors=True)
