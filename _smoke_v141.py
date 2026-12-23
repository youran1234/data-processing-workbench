# -*- coding: utf-8 -*-
"""v1.41 GUI 冒烟：UTC 配置页、共享串口、读/写配置、控制台切换、原始HEX。"""
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
from unittest import mock

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))
os.chdir(REPO)

import serial
import eventlog
import utc_config as uc
import utc_bridge as ub
import 振弦工作台 as work

tmp = pathlib.Path(tempfile.mkdtemp(prefix="vw141gui_")).resolve()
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


class FakeSerial:
    last = None
    lock = threading.Lock()
    rx = bytearray()
    writes = []

    def __init__(self, port, baud, **kw):
        with FakeSerial.lock:
            FakeSerial.rx.clear()
            FakeSerial.writes.clear()
        self.port, self.baud, self.kw = port, baud, kw
        self.dtr = "unset"
        self.rts = "unset"
        self.closed = False
        FakeSerial.last = self

    def read(self, n):
        time.sleep(0.01)
        with FakeSerial.lock:
            out = bytes(FakeSerial.rx[:n])
            del FakeSerial.rx[:n]
        return out

    def write(self, data):
        data = bytes(data)
        with FakeSerial.lock:
            FakeSerial.writes.append(data)
            if data == uc.READ_FRAME2:
                FakeSerial.rx.extend(make_resp())
            elif data.startswith(uc.WRITE_HEADER):
                FakeSerial.rx.extend(b"$OK")     # 短写应答（pending=write 分支）
        return len(data)

    def flush(self):
        pass

    def close(self):
        self.closed = True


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
    # 无 mainloop 的冒烟环境：串口线程跨线程调用 Tk after 会阻塞，这里把共享显示
    # 直接接到 UTC 页的队列（真实程序在 mainloop 中运行，走 _on_serial_io 的 after）。
    app.tab_mon._on_serial_io = lambda direction, data: tab.feed_serial(direction, data)
    assert tab.var_model.get() == "UTC_110L"
    assert tab.var_freq.get() == "433.92"
    assert tab.var_local_hex.get() == "3A"

    tab.var_local.set("255")
    app.update()
    assert tab.var_local_hex.get() == "FF", tab.var_local_hex.get()
    tab.var_local_hex.set("01")
    app.update()
    assert tab.var_local.get() == "1", tab.var_local.get()
    tab._set_cfg(uc.UtcConfig())
    app.update()

    app.tab_mon.var_db.set(False)
    app.tab_mon.var_port.set("COM_FAKE")
    with mock.patch.object(serial, "Serial", FakeSerial), \
            mock.patch.object(ub, "find_open_bridge", return_value=None):
        # UTC 页打开共享端口（9600 8N1 + DTR/RTS）
        assert tab.open_port() is True
        assert app.tab_mon._serial_source == "utc", app.tab_mon._serial_source
        assert app.tab_mon.worker is not None and app.tab_mon.worker.is_alive()
        assert FakeSerial.last.dtr is True and FakeSerial.last.rts is True
        assert FakeSerial.last.baud == 9600
        pump(app, 0.3)
        assert "UTC 配置端口已打开" in tab.var_port_state.get(), tab.var_port_state.get()

        # 读取配置：两帧、300ms 间隔、解析 26B 应答并回填
        tab.read_config()
        pump(app, 2.0, until=lambda: tab._pending == "")
        print("read status:", tab.var_status.get())
        assert tab.var_version.get() == "1.2.3", tab.var_version.get()
        assert tab.var_freq.get() == "433.92", tab.var_freq.get()
        assert tab.cb_air.current() == 2
        assert tab.cb_power.current() == 5
        assert tab.cb_baud_mod.current() == 6
        assert tab.cb_parity.current() == 1
        assert tab.cb_wake.current() == 7
        assert tab.var_delay.get() == "200"
        assert not tab.var_fec.get()
        assert tab.var_local.get() == "1" and tab.var_local_hex.get() == "01"
        assert tab.var_target.get() == "2" and tab.var_target_hex.get() == "02"
        assert tab.var_pktlen.get() == "64"
        assert not tab.var_complete.get() and tab.var_field.get() and tab.var_carrier.get()
        assert (tmp / "配置" / "UTC配置.json").is_file()
        logtxt = tab.log_text.get("1.0", "end")
        assert "读取配置成功" in logtxt and "RX" in logtxt and "TX" in logtxt
        assert any(w == uc.READ_FRAME1 for w in FakeSerial.writes)
        assert any(w == uc.READ_FRAME2 for w in FakeSerial.writes)

        # 修改参数后写配置：短应答 $OK、23B 帧、落盘
        tab.cb_air.current(4)
        tab.cb_power.current(3)
        tab.var_freq.set("434.5")
        tab.var_local.set("10")
        app.update()
        tab.write_config()
        pump(app, 0.8, until=lambda: tab._pending == "")
        print("write status:", tab.var_status.get())
        assert "写入配置成功" in tab.var_status.get(), tab.var_status.get()
        wf = [w for w in FakeSerial.writes if w.startswith(uc.WRITE_HEADER)]
        assert len(wf) == 1 and len(wf[0]) == 23, [len(w) for w in wf]
        saved = uc.load_config_file(tmp / "配置" / "UTC配置.json")
        assert saved.air_rate == 4 and saved.power == 3 and saved.freq_mhz == 434.5
        assert saved.local_addr == 10

        # 原始 HEX 发送
        tab.var_raw.set("AA BB")
        tab.send_raw_click()
        pump(app, 0.3)
        assert b"\xAA\xBB" in FakeSerial.writes, FakeSerial.writes

        # 关闭端口
        tab.close_port()
        pump(app, 0.3)
        assert app.tab_mon.worker is None or not app.tab_mon.worker.is_alive()
        assert "端口未打开" in tab.var_port_state.get()

        # 控制台打开端口（38400）→ UTC 读配置时询问并切换为 UTC 端口
        app.tab_mon.var_port.set("COM_FAKE")
        app.tab_mon.var_baud.set("38400")
        app.tab_mon.var_parity.set("None")
        app.tab_mon.var_dbits.set("8")
        app.tab_mon.var_stop.set("1")
        app.tab_mon.var_flow.set("None")
        assert app.tab_mon.start_serial() is True
        assert app.tab_mon._serial_source == "console"
        pump(app, 0.2)
        assert "控制台打开" in tab.var_port_state.get(), tab.var_port_state.get()
        assert FakeSerial.last.baud == 38400 and FakeSerial.last.dtr == "unset"
        tab.read_config()
        pump(app, 2.0, until=lambda: tab._pending == "")
        assert app.tab_mon._serial_source == "utc", app.tab_mon._serial_source
        assert "读取配置成功" in tab.var_status.get(), tab.var_status.get()
        tab.close_port()
        pump(app, 0.3)
        print("SMOKE OK")
finally:
    try:
        if app.tab_mon.worker is not None:
            app.tab_mon.stop_worker()
    except Exception:
        pass
    app.destroy()
    shutil.rmtree(tmp, ignore_errors=True)
