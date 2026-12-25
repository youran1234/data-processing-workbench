# -*- coding: utf-8 -*-
"""v1.41 无头自测：UTC 配置协议、配置持久化、SerialWorker DTR/RTS。"""
import json
import os
import pathlib
import sys
import tempfile
import time
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / "src"))
os.chdir(HERE)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import serial
import 采集监控台 as mon
import utc_config as uc

FAIL = 0
CHECKED = 0


def check(name, cond, detail=""):
    global FAIL, CHECKED
    CHECKED += 1
    print(("OK   " if cond else "FAIL ") + name + (("  [" + str(detail) + "]") if detail else ""))
    if not cond:
        FAIL += 1


def make_resp(*, version=(1, 2, 3), freq=433.92, air=0, power=7, baud_wire=2,
              parity=0, wake=5, delay=0, fec=1, local=0x3A, target=0x3A,
              packet_wire=5, complete=True, field=False, carrier=False,
              lead=0, tail=b""):
    b = bytearray(26)
    b[0] = 0x24
    b[1:4] = b"UTC"
    b[4], b[5], b[6] = version
    b[7] = 0x24
    b[8:12] = b"\x00\x01\x02\x03"
    raw_f = int(round(freq * 1000))
    b[12:15] = raw_f.to_bytes(3, "big")
    b[15] = air
    b[16] = power
    b[17] = baud_wire
    b[18] = parity
    b[19] = wake
    b[20] = delay
    b[21] = 1 if fec else 0
    b[22] = local
    b[23] = target
    b[24] = packet_wire
    b[25] = (1 if complete else 0) | (2 if field else 0) | (4 if carrier else 0)
    return (b"\x00" * lead) + bytes(b) + tail


def test_protocol():
    # 1) 读配置两帧
    check("read frame1", uc.READ_FRAME1 == bytes.fromhex("FF 56 AE 35 A9 55 8A"), uc.READ_FRAME1.hex(" "))
    check("read frame2", uc.READ_FRAME2 == bytes.fromhex("FF 56 AE 35 A9 55 8B 00 0E"), uc.READ_FRAME2.hex(" "))
    check("read gap 300ms", uc.READ_GAP_MS == 300)

    # 2) 默认配置写帧精确字节
    cfg = uc.UtcConfig()
    frame = uc.build_write_frame(cfg)
    expect = bytes.fromhex(
        "FF 56 AE 35 A9 55 8C 00 0E  06 9F 00  00 07 02 00 05 00 01 3A 3A 05 01")
    check("default write frame exact", frame == expect, frame.hex(" ").upper())
    check("write frame len 23", len(frame) == 23)

    # 3) 非默认字段编码
    cfg2 = uc.UtcConfig(model="UTC_903SE", freq_mhz=433.92, air_rate=4, power=3,
                        baud=9, parity=2, wake=11, delay_ms=255, fec=False,
                        local_addr=1, target_addr=254, packet_len=64,
                        complete=False, field_strength=True, carrier_sense=True)
    f2 = uc.build_write_frame(cfg2)
    check("nondefault header", f2[:9] == uc.WRITE_HEADER)
    check("nondefault freq", f2[9:12] == b"\x06\x9F\x00")
    check("nondefault cfg bytes", f2[12:] == bytes([4, 3, 7, 2, 11, 255, 0, 1, 254, 6, 6]),
          f2[12:].hex(" "))

    # 4) 波特率与包长映射
    check("baud mapping all",
          all(uc.baud_wire_to_ui(uc.baud_ui_to_wire(i)) == i for i in range(10)))
    check("baud wire values", [uc.baud_ui_to_wire(i) for i in range(10)] == [8, 9, 0, 1, 2, 3, 4, 5, 6, 7])
    check("packet mapping all",
          all(uc.packet_wire_to_len(uc.packet_len_to_wire(L)) == L for L in uc.PACKET_LENGTHS))
    check("packet wire values", [uc.packet_len_to_wire(L) for L in uc.PACKET_LENGTHS] == [1, 2, 3, 4, 5, 6])
    check("bad baud wire -> None", uc.baud_wire_to_ui(99) is None)
    check("bad packet wire -> None", uc.packet_wire_to_len(0) is None)

    # 5) 解析 26 字节读应答 + 回填
    resp = make_resp(version=(4, 5, 6), freq=433.92, air=2, power=5, baud_wire=4,
                     parity=1, wake=7, delay=200, fec=False, local=1, target=2,
                     packet_wire=6, complete=False, field=True, carrier=True)
    rec = uc.parse_config_response(resp)
    check("parse kind/version", rec["kind"] == "config" and rec["version"] == "4.5.6", rec["version"])
    check("parse freq", abs(rec["freq_mhz"] - 433.92) < 1e-9, rec["freq_mhz"])
    check("parse fields", (rec["air_rate"], rec["power"], rec["baud_wire"], rec["parity"],
                           rec["wake"], rec["delay_ms"], rec["fec"], rec["local_addr"],
                           rec["target_addr"], rec["packet_len"], rec["flags_raw"]) ==
          (2, 5, 4, 1, 7, 200, False, 1, 2, 64, 6))
    cur = uc.UtcConfig()
    filled = uc.compose_cfg_from_response(rec, cur)
    check("compose fills all", (filled.model, filled.freq_mhz, filled.air_rate, filled.power,
                                filled.baud, filled.parity, filled.wake, filled.delay_ms,
                                filled.fec, filled.local_addr, filled.target_addr,
                                filled.packet_len, filled.complete, filled.field_strength,
                                filled.carrier_sense) ==
          ("UTC_110L", 433.92, 2, 5, 6, 1, 7, 200, False, 1, 2, 64, False, True, True))
    check("model kept from current", filled.model == "UTC_110L")

    # 6) 校验错误
    for bad, msg in [
        (uc.UtcConfig(model="BAD"), "model"),
        (uc.UtcConfig(freq_mhz=0), "freq"),
        (uc.UtcConfig(freq_mhz=float("nan")), "nan"),
        (uc.UtcConfig(air_rate=99), "air"),
        (uc.UtcConfig(power=-1), "power"),
        (uc.UtcConfig(baud=99), "baud"),
        (uc.UtcConfig(parity=9), "parity"),
        (uc.UtcConfig(wake=99), "wake"),
        (uc.UtcConfig(delay_ms=256), "delay"),
        (uc.UtcConfig(local_addr=256), "local"),
        (uc.UtcConfig(target_addr=-1), "target"),
        (uc.UtcConfig(packet_len=3), "packet"),
    ]:
        try:
            uc.validate_config(bad)
            ok = False
        except ValueError:
            ok = True
        check("validate rejects " + msg, ok)


def test_parser():
    # 逐字节喂：读应答需等满 26 字节
    resp = make_resp(version=(1, 0, 3), lead=3, tail=b"\xAA\xBB")
    p = uc.UtcResponseParser()
    out = []
    for i in range(len(resp)):
        out += p.feed(resp[i:i + 1])
    check("byte-by-byte reassembly", len(out) == 1 and out[0]["kind"] == "config" and
          out[0]["version"] == "1.0.3", out)
    check("junk tail discarded", bytes(p.buf) == b"", bytes(p.buf))
    out2 = p.feed(b"$XXXXXXX\x00" + resp)
    kinds = [r["kind"] for r in out2]
    check("noise before $ handled", "config" in kinds, kinds)

    # 粘包：两帧一次喂
    p = uc.UtcResponseParser()
    r1 = make_resp(version=(2, 1, 0), freq=433.92)
    r2 = make_resp(version=(2, 1, 1), freq=434.5)
    got = p.feed(r1 + r2)
    check("two config frames in one chunk", len(got) == 2 and got[1]["version"] == "2.1.1" and
          abs(got[1]["freq_mhz"] - 434.5) < 1e-9, [g["version"] for g in got])

    # 写配置短应答：write_pending 时 `$` 立即成功
    p = uc.UtcResponseParser()
    got = p.feed(b"$OK", write_pending=True)
    check("short write ack pending", len(got) == 1 and got[0]["kind"] == "write_ack" and got[0]["raw"] == b"$OK", got)
    # 普通写应答（>=8 字节且第 8 字节非 $）
    p = uc.UtcResponseParser()
    got = p.feed(b"$ACK1234")
    check("normal write ack", len(got) == 1 and got[0]["kind"] == "write_ack", got)
    # 读应答不能被普通模式误判为写应答（前 8 字节 [7]=='$'）
    p = uc.UtcResponseParser()
    check("partial read response not ack", p.feed(r1[:10]) == [])
    check("parse rejects short", False if not _raises(lambda: uc.parse_config_response(r1[:25])) else True)
    check("parse rejects bad marker", _raises(lambda: uc.parse_config_response(b"X" + r1[1:])))

    # 无效帧长度 26 但标记不对：解析器跳过该 $ 找下一帧
    p = uc.UtcResponseParser()
    bad = bytearray(make_resp()); bad[7] = 0x00
    got = p.feed(bytes(bad) + r1)
    check("invalid non-read treated as ack then next frame parsed",
          any(g["kind"] == "config" and g["version"] == "2.1.0" for g in got),
          [(g["kind"], g.get("version")) for g in got])


def _raises(fn):
    try:
        fn()
        return False
    except Exception:
        return True


def test_config_file():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="uc141_"))
    path = tmp / "配置" / "UTC配置.json"
    cfg = uc.UtcConfig(model="UTC_903SE", freq_mhz=434.5, air_rate=3, power=2,
                       baud=1, parity=2, wake=8, delay_ms=15, fec=False,
                       local_addr=7, target_addr=9, packet_len=16, complete=False,
                       field_strength=True, carrier_sense=True)
    uc.save_config_file(path, cfg)
    check("config file saved", path.is_file())
    loaded = uc.load_config_file(path)
    check("config file roundtrip", loaded == cfg, (loaded, cfg))
    (tmp / "配置" / "UTC配置.json").write_text("{bad json", encoding="utf-8")
    check("bad config falls back default", uc.load_config_file(path) == uc.UtcConfig())
    path.write_text("{bad json", encoding="utf-8")
    check("bad file fallback", uc.load_config_file(path) == uc.UtcConfig())
    # 越界值回退默认
    d = uc.config_to_dict(cfg); d["freq_mhz"] = -1
    check("invalid freq fallback", uc.config_from_dict(d) == uc.UtcConfig())
    json.dumps(uc.config_to_dict(cfg), ensure_ascii=False)


class FakeSerial:
    last = None
    def __init__(self, port, baud, **kw):
        self.port, self.baud, self.kw = port, baud, kw
        self.dtr = "unset"
        self.rts = "unset"
        self.writes = []
        self.closed = False
        self.read_calls = 0
        FakeSerial.last = self

    def read(self, n):
        self.read_calls += 1
        time.sleep(0.02)
        return b""

    def write(self, data):
        self.writes.append(bytes(data))
        return len(data)

    def flush(self):
        pass

    def close(self):
        self.closed = True


def test_serial_worker_dtr():
    events = []
    def ev(level, category, event, message, detail="", **ctx):
        events.append((level, category, event, message, detail, ctx))
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="uc141s_"))
    rec = mon.Recorder(str(tmp / "csv.csv"), None)
    worker = mon.SerialWorker(rec, "COM_TEST", 9600, bytesize=8, parity="N",
                              stopbits=1, dtr=True, rts=True, event_cb=ev)
    with mock.patch.object(serial, "Serial", FakeSerial):
        worker.start()
        check("worker opened", worker.opened.wait(3))
        time.sleep(0.15)
        worker.send(b"\x01\x02\x03")
        time.sleep(0.15)
        worker.stop_flag.set()
        worker.join(timeout=3)
    fs = FakeSerial.last
    check("worker no error", worker.error == "", worker.error)
    check("fake serial got dtr/rts True", fs is not None and fs.dtr is True and fs.rts is True,
          None if fs is None else (fs.dtr, fs.rts))
    check("worker sent bytes", fs is not None and fs.writes == [b"\x01\x02\x03"],
          None if fs is None else fs.writes)
    check("worker closed serial", fs is not None and fs.closed)
    check("serial.opened event has dtr/rts", any(e[2] == "serial.opened" and e[4].get("dtr") is True
                                                  and e[4].get("rts") is True for e in events), events)
    try:
        rec.close()
    except Exception:
        pass

    # DTR/RTS=None 时不应触碰控制线
    FakeSerial.last = None
    rec2 = mon.Recorder(str(tmp / "csv2.csv"), None)
    worker2 = mon.SerialWorker(rec2, "COM_TEST", 38400)
    with mock.patch.object(serial, "Serial", FakeSerial):
        worker2.start()
        worker2.opened.wait(3)
        time.sleep(0.1)
        worker2.stop_flag.set()
        worker2.join(timeout=3)
    fs2 = FakeSerial.last
    check("None leaves dtr/rts untouched", fs2 is not None and fs2.dtr == "unset" and fs2.rts == "unset",
          None if fs2 is None else (fs2.dtr, fs2.rts))
    try:
        rec2.close()
    except Exception:
        pass


if __name__ == "__main__":
    test_protocol()
    test_parser()
    test_config_file()
    test_serial_worker_dtr()
    print(f"\n共 {CHECKED} 项，FAIL = {FAIL}")
    sys.exit(1 if FAIL else 0)
