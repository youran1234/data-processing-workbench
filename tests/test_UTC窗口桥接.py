# -*- coding: utf-8 -*-
"""v1.42 无头自测：UTC SET 窗口桥接（HEX 文本增量、桥接 worker、读应答抑制误判）。"""
import os
import pathlib
import sys
import tempfile
import threading
import time
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "src"))
os.chdir(HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import utc_bridge as ub
import utc_config as uc
import 采集监控台 as mon

FAIL = 0
CHECKED = 0


def check(name, cond, detail=""):
    global FAIL, CHECKED
    CHECKED += 1
    print(("OK   " if cond else "FAIL ") + name + (("  [" + str(detail) + "]") if detail else ""))
    if not cond:
        FAIL += 1


def make_resp(*, version=(1, 2, 3), freq=433.92):
    b = bytearray(26)
    b[0] = 0x24
    b[1:4] = b"UTC"
    b[4], b[5], b[6] = version
    b[7] = 0x24
    b[12:15] = int(round(freq * 1000)).to_bytes(3, "big")
    b[15], b[16], b[17], b[18] = 0, 7, 2, 0
    b[19], b[20], b[21] = 5, 0, 1
    b[22], b[23], b[24] = 0x3A, 0x3A, 5
    b[25] = 1
    return bytes(b)


def make_sensor_frame(cmd=0x11, payload=b"V1.2.3"):
    """构造一条 64 字节级联协议应答帧（START...0x03 帧尾）。"""
    mod = bytes.fromhex("06 0A 16")
    bid = bytes.fromhex("06 00 00 00 00 00 01")
    # START(5) 00(1) N(1) 02(1) mod(3) bid(7) cmd(1) payload tail(5)
    frame = (b"START\x00\x00\x02" + mod + bid + bytes([cmd]) + payload
             + b"\x00\x0b\x00\x00\x03")
    frame = frame[:6] + bytes([len(frame) - 7]) + frame[7:]
    return frame


def test_memo_tracker():
    check("hex_text standard", ub.hex_text_to_bytes("53 54 41 52 54 ") == b"START")
    t = ub.MemoTextTracker()
    t.seed("AA BB ")
    check("append basic", t.update("AA BB CC ") == b"\xcc")
    check("append another", t.update("AA BB CC DD ") == b"\xdd")
    check("no change", t.update("AA BB CC DD ") == b"")

    t = ub.MemoTextTracker()
    t.seed("")
    got = t.update("AA B")
    check("split token first part", got == b"\xaa", got)
    got += t.update("AA BB ")
    check("split token completed", got == b"\xaa\xbb", got)

    t = ub.MemoTextTracker()
    t.seed("AA BB CC DD ")
    got = t.update("CC DD EE ")          # 模拟 TMemo 头部裁剪
    check("trimmed prefix overlap", got == b"\xee", got)
    got = t.update("CC DD EE FF ")
    check("append after trim", got == b"\xff", got)

    t = ub.MemoTextTracker()
    t.seed("AA BB ")
    got = t.update("11 22 ")          # 被清空/重写且无重叠
    check("cleared window returns new content", got == b"\x11\x22", got)


def test_parser_read_pending():
    r = make_resp(version=(4, 5, 6))
    p = uc.UtcResponseParser()
    noise = b"\x24\x00\x01\x02\x03\x04\x05\x06"   # 模拟传感器数据里的 $
    got = p.feed(noise, read_pending=True)
    check("read_pending skips sensor $ noise", got == [], got)
    got = p.feed(r, read_pending=True)
    check("read_pending parses config frame", len(got) == 1 and got[0]["kind"] == "config" and
          got[0]["version"] == "4.5.6", [(g.get("kind"), g.get("version")) for g in got])

    p = uc.UtcResponseParser()
    got = p.feed(b"$OK", write_pending=True)
    check("write_pending short ack", len(got) == 1 and got[0]["kind"] == "write_ack", got)


def test_bridge_worker():
    events = []
    replies = []
    logs = []

    class FakeBridge:
        text = ""
        open = True
        sent = []
        last = None

        def __init__(self, hwnd=None, *, require_open=True):
            if require_open and not FakeBridge.open:
                raise ub.UtcBridgeError("UTC SET 软件已打开，但它的串口还没有打开")
            self.hwnd = hwnd or 1234
            FakeBridge.last = self

        def prepare(self):
            pass

        def port_name(self):
            return "COM_TEST"

        def baud(self):
            return 38400

        def window_alive(self):
            return FakeBridge.open

        def port_open(self):
            return FakeBridge.open

        def memo_text(self):
            return FakeBridge.text

        def send_bytes(self, payload):
            FakeBridge.sent.append(bytes(payload))
            if bytes(payload) == uc.READ_FRAME2:
                FakeBridge.text += make_resp().hex(" ").upper() + " "

    def ev(level, category, event, message, detail="", **ctx):
        events.append((level, category, event, message, detail, ctx))

    def reply_cb(rep):
        replies.append(rep)

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="ub142_"))
    rec = mon.Recorder(str(tmp / "bridge.csv"), None)
    with mock.patch.object(ub, "UtcBridge", FakeBridge):
        w = mon.UtcBridgeWorker(rec, log=lambda d, b: logs.append((d, bytes(b))),
                                event_cb=ev, reply_cb=reply_cb)
        w.start()
        try:
            check("bridge worker opened", w.opened.wait(3.0))
            check("bridge reports port", w.port == "COM_TEST" and w.baud == 38400,
                  (w.port, w.baud))
            # 模拟 UTC 软件接收显示框出现一帧传感器应答
            frame = make_sensor_frame()
            FakeBridge.text += frame.hex(" ").upper() + " "
            deadline = time.time() + 3.0
            while time.time() < deadline and not rec.replies:
                time.sleep(0.05)
            check("bridge decodes sensor reply", len(rec.replies) == 1 and
                  rec.replies[0].get("cmd") == 0x11, rec.replies)
            check("bridge reply callback", len(replies) == 1, replies)
            check("bridge RX log callback", any(d == "RX" and b == frame for d, b in logs), logs)
            # 发送：经桥接窗口发送一帧，模拟模块应答
            w.send(uc.READ_FRAME2)
            deadline = time.time() + 3.0
            while time.time() < deadline and bytes(uc.READ_FRAME2) not in FakeBridge.sent:
                time.sleep(0.02)
            check("bridge forwards TX bytes", bytes(uc.READ_FRAME2) in FakeBridge.sent)
            # 等应答经 memo 回到 RX，验证读应答可通过桥接拿到
            deadline = time.time() + 3.0
            while time.time() < deadline and not any(b == make_resp() for d, b in logs):
                time.sleep(0.05)
            check("bridge forwards RX response", any(b == make_resp() for d, b in logs),
                  [len(b) for d, b in logs])
            check("bridge worker no error", w.error == "", w.error)
        finally:
            w.stop_flag.set()
            w.join(timeout=3.0)
            rec.close()
    check("bridge closed clean", not w.is_alive())


def test_bridge_info_helpers():
    # 纯函数级：不依赖真实窗口，验证 hex_text_to_bytes 容错
    check("hex text ignores odd tokens", ub.hex_text_to_bytes("AA B ZZ CC") == b"\xaa\xcc")
    check("hex text newline/tab", ub.hex_text_to_bytes("AA \nBB\tCC ") == b"\xaa\xbb\xcc")


if __name__ == "__main__":
    test_memo_tracker()
    test_parser_read_pending()
    test_bridge_worker()
    test_bridge_info_helpers()
    print(f"\n=== v1.42 自测: {CHECKED} 项, 失败 {FAIL} ===")
    sys.exit(1 if FAIL else 0)
