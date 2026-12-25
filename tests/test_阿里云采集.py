# -*- coding: utf-8 -*-
"""v1.47 阿里云采集自测：配置、报文解析、去重、原始留档、分类型入库、错误留档、调度。"""
import base64
import datetime as dt
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "src"))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import aliyun_cloud as ac
import 振弦数据库 as db
import 项目管理 as pm

REPO = pathlib.Path(__file__).resolve().parent.parent
RAW_HEX = "02040000000003413125201015052512266A30310A01023A643386394B2C8CA00C6A30310A01010124012801240120A00C0030F0BD03"
RAW = bytes.fromhex(RAW_HEX)

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"OK   {name}" + (f"  [{detail}]" if detail else ""))
    else:
        failed += 1
        print(f"FAIL {name}" + (f"  [{detail}]" if detail else ""))


def main():
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="cloud147_")).resolve()

    # 1) 配置保存/归一化
    store = pm.ProjectStore(tmp)
    before_active = store.active_project().get("name")
    cfg = ac.default_config()
    cfg.update({"instance_id": " iot-test ", "region_id": "", "port": "abc",
                "concurrency": 99, "max_rps": "0.01", "devices": [
                    {"device": " 04000000000341 ", "product_key": " G4 ", "interval_sec": 1,
                     "lookback_min": 99999, "enabled": True},
                    {"device": "04000000000341", "product_key": "G4"},
                    {"device": "", "product_key": "G4"},
                ]})
    saved = ac.save_config(tmp, cfg)
    loaded = ac.load_config(tmp)
    check("config file written", ac.config_path(tmp).is_file())
    check("config normalized", loaded["instance_id"] == "iot-test" and loaded["region_id"] == "cn-shanghai"
          and loaded["port"] == 9222 and loaded["concurrency"] == 8 and loaded["max_rps"] == 0.1,
          loaded)
    check("device normalized/dedup", len(loaded["devices"]) == 1
          and loaded["devices"][0]["device"] == "04000000000341"
          and loaded["devices"][0]["product_key"] == "G4"
          and loaded["devices"][0]["interval_sec"] == 5
          and loaded["devices"][0]["lookback_min"] == 1440, loaded["devices"])

    # 2) 独立项目
    store, rec = ac.ensure_cloud_project(tmp, store)
    check("cloud project created", rec.get("name") == "阿里云采集")
    check("active project unchanged", store.active_project().get("name") == before_active)
    check("cloud project own dir", (store.path_of(rec) / "数据库").is_dir())

    # 3) 报文解析（真实云端 04 帧）
    parsed = ac.parse_cloud_frame(RAW)
    rec0 = parsed["records"][0]
    check("frame header/board", parsed["board_full"] == "04000000000341"
          and parsed["board_no"] == "0341" and parsed["board_type"] == 4)
    check("frame sensor timestamp", rec0["ts"] == "2026-12-25 15:10:20.250", rec0["ts"])
    check("frame 04 fields", rec0["fields"]["频率CH1"] == 14948
          and rec0["fields"]["频率CH2"] == 13190
          and rec0["fields"]["温度CH1(℃)"] == 18.25
          and len(parsed["records"]) == 1, rec0["fields"])
    bad = 0
    for label, data in [
        ("bad header", b"\x01" + RAW[1:]),
        ("bad cmd", RAW[:8] + b"\x30" + RAW[9:]),
        ("bad tail", RAW[:-1] + b"\x02"),
        ("too short", RAW[:10]),
        ("bad payload length", RAW[:9] + RAW[9:20] + RAW[-5:]),
    ]:
        try:
            ac.parse_cloud_frame(data)
        except Exception:
            bad += 1
    check("malformed frames rejected", bad == 5, bad)

    # 4) 采集器：假网关、同时间戳两组不同值、坏帧、去重、留档
    app_dir = tmp / "app"
    app_dir.mkdir()
    cfg_dir = app_dir / "配置"
    cfg_dir.mkdir()
    cfg = ac.default_config()
    cfg.update({
        "instance_id": "iot-060a02ah", "region_id": "cn-shanghai",
        "product_key": "g4mtQ5bcBrI", "product_name": "pd04",
        "devices": [{"device": "04000000000341", "product_key": "g4mtQ5bcBrI",
                     "product_name": "pd04", "enabled": True, "interval_sec": 300, "lookback_min": 15}],
    })
    ac.save_config(app_dir, cfg)
    # 同时间戳，改 CH1 频率低字节 3a64 -> 3a65
    raw2 = bytearray(RAW)
    raw2[24] = 0x65
    raw2 = bytes(raw2)
    raw_bad = RAW[:8] + b"\x30" + RAW[9:]
    mids = ["m-good-1", "m-good-2", "m-bad"]
    # 列表项故意只给最小字段（GenerateTime 在详情里）
    logs = [{"MessageId": m, "DeviceName": "04000000000341", "TraceId": "t-" + m} for m in mids]
    details = {
        "m-good-1": {"MessageContent": base64.b64encode(RAW).decode(),
                     "GenerateTime": 1766646611819, "TopicFullName": "/g4mtQ5bcBrI/04000000000341/user/output"},
        "m-good-2": {"MessageContent": base64.b64encode(raw2).decode(),
                     "GenerateTime": 1766646621819, "TopicFullName": "/g4mtQ5bcBrI/04000000000341/user/output"},
        "m-bad": {"MessageContent": base64.b64encode(raw_bad).decode(),
                  "GenerateTime": 1766646631819, "TopicFullName": "/g4mtQ5bcBrI/04000000000341/user/output"},
    }

    class FakeGw:
        def __init__(self):
            self.log_calls = 0
            self.msg_calls = []
        def fetch_logs(self, instance_id, region_id, product_key, device, start_ts, end_ts, page_size=50):
            self.log_calls += 1
            return list(logs)
        def fetch_message(self, instance_id, region_id, message_id):
            self.msg_calls.append(message_id)
            return dict(details[message_id])
        def close(self):
            pass

    fake = FakeGw()
    coll = ac.AliyunCollector(app_dir, gateway_factory=lambda _c: fake)
    key = ac._device_key(coll.config["devices"][0])
    res1 = coll.poll_device(key, gateway=fake)
    check("first poll counts", res1["fetched"] == 3 and res1["new_messages"] == 2
          and res1["samples_new"] == 2 and res1["parse_errors"] == 1, res1)
    db_path, raw_dir = coll.ensure_project()
    check("raw archive files", len(list(raw_dir.glob("*.json"))) == 3,
          sorted(p.name for p in raw_dir.glob("*.json")))
    conn = db.connect(str(db_path))
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT b.board_no, b.board_full, s.ts, s.seq, s.freq_ch1, s.temp_ch1, s.src "
            "FROM sample_04 s JOIN board b ON b.id=s.board_id ORDER BY s.seq")]
        check("same ts kept twice", len(rows) == 2 and rows[0]["seq"] == 0 and rows[1]["seq"] == 1
              and rows[0]["ts"] == "2026-12-25 15:10:20.250", rows)
        check("sensor values persisted", {r["freq_ch1"] for r in rows} == {14948, 14949}
              and all(r["temp_ch1"] == 18.25 and r["src"] == "阿里云" and r["board_no"] == "0341" for r in rows))
        audits = [dict(r) for r in conn.execute(
            "SELECT message_id, parse_status, parse_error, raw_base64, raw_hex, board_full, sample_count "
            "FROM aliyun_message ORDER BY message_id")]
        by_id = {r["message_id"]: r for r in audits}
        check("audit rows saved", len(audits) == 3 and by_id["m-good-1"]["parse_status"] == "ok"
              and by_id["m-good-2"]["parse_status"] == "ok"
              and by_id["m-bad"]["parse_status"] == "error", [(r["message_id"], r["parse_status"]) for r in audits])
        check("error raw kept", by_id["m-bad"]["raw_base64"] == base64.b64encode(raw_bad).decode()
              and by_id["m-bad"]["parse_error"] and by_id["m-bad"]["sample_count"] == 0,
              by_id["m-bad"]["parse_error"])
        check("valid raw/hex/board audit", by_id["m-good-1"]["raw_hex"] == RAW_HEX
              and by_id["m-good-1"]["board_full"] == "04000000000341"
              and by_id["m-good-1"]["sample_count"] == 1)
        # 重复拉取：不再取详情、不再入库
        n_detail = len(fake.msg_calls)
        res2 = coll.poll_device(key, gateway=fake)
        check("second poll dedup", res2["new_messages"] == 0 and res2["samples_new"] == 0
              and res2["skipped_dup"] == 3 and len(fake.msg_calls) == n_detail, res2)
        check("samples still 2", conn.execute("SELECT COUNT(*) FROM sample_04").fetchone()[0] == 2)
        row = raw_dir / "m-good-1.json"
        archived = json.loads(row.read_text(encoding="utf-8"))
        check("raw archive content", archived.get("message_id") == "m-good-1"
              and archived.get("message_content_base64") == details["m-good-1"]["MessageContent"]
              and archived.get("raw_hex") == RAW_HEX)
    finally:
        conn.close()
    check("events recorded", any("新增消息 2" in e["text"] for e in coll.snapshot()["events"]),
          [e["text"] for e in coll.snapshot()["events"][-2:]])

    # 5) 调度器启停（空假网关）
    class EmptyGw(FakeGw):
        def fetch_logs(self, *a, **k):
            return []
    eg = EmptyGw()
    cfg2 = ac.normalize_config(coll.config)
    cfg2["devices"][0]["interval_sec"] = 5
    coll.update_config(cfg2)
    coll._gateway_factory = lambda _c: eg
    coll.start()
    time.sleep(0.35)
    check("scheduler running", coll.is_running())
    coll.stop()
    check("scheduler stopped", not coll.is_running())
    coll.shutdown()

    # 6) 配置更新保留设备状态、不丢已保存配置
    cfg3 = ac.load_config(app_dir)
    check("config persisted devices", len(cfg3["devices"]) == 1
          and cfg3["instance_id"] == "iot-060a02ah"
          and cfg3["product_key"] == "g4mtQ5bcBrI")
    print(f"CHECKED={passed} FAIL={failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
