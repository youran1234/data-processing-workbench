"""实时读串口 + 边收边解析（振弦式应变采集器 64/155 字节帧）。

用法（先把串口调试工具里那个「关闭串口」点掉，否则端口被占用）：

    python 串口实时采集.py                       # 默认 COM4 38400，一直收到 Ctrl+C
    python 串口实时采集.py --seconds 120         # 收 2 分钟后自动停
    python 串口实时采集.py --port COM5 --baud 9600

每收到一个完整帧就打印一行，同时把结构化结果追加写入 CSV（默认
`串口实时数据_YYYYmmdd_HHMMSS.csv`）。退出时打印小结。
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import statistics
import sys
import time

import serial

START = b"START"
FREQ_MARKER = [0x6A, 0x30, 0x31, 0x0A, 0x01, 0x02]
TEMP_MARKER = [0x6A, 0x30, 0x31, 0x0A, 0x01, 0x01]
MIN_FREQ = 100  # 0.1 Hz/计数，低于此判为失振


def bcd(v: int) -> int:
    return (v >> 4) * 10 + (v & 0x0F)


def decode_ts(b: bytes) -> dt.datetime | None:
    """8 字节 BCD：毫秒(10ms) 秒 分 时 星期 日 月 年。"""
    try:
        ms, sec, minute, hour, _dow, day, month, year = (bcd(x) for x in b)
        return dt.datetime(2000 + year, month, day, hour, minute, sec, ms * 10_000)
    except Exception:
        return None


def s16(hi: int, lo: int) -> int:
    v = (hi << 8) | lo
    return v - 65536 if v > 32767 else v


def decode_64(pkt: bytes) -> dict | None:
    ts = decode_ts(pkt[19:27])
    if ts is None:
        return None
    f = [s16(pkt[33 + 2 * k], pkt[34 + 2 * k]) for k in range(4)]
    t = [round(s16(pkt[49 + 2 * k], pkt[50 + 2 * k]) / 16.0, 2) for k in range(4)]
    return {
        "设备": f"0x{pkt[17]:02X}{pkt[18]:02X}",
        "时间": ts,
        "频率": f,
        "温度": t,
        "填充": False,
    }


def decode_155(pkt: bytes) -> list[dict]:
    """155 字节传输块：数据区 22..150，按 40 字节切记录（频率+温度+时间戳）。"""
    out = []
    data = pkt[22:150]
    for off in range(0, len(data) - 39, 40):
        rec = data[off:off + 40]
        ts = decode_ts(rec[32:40])
        if ts is None:
            continue
        freq_ok = list(rec[0:6]) == FREQ_MARKER
        temp_ok = list(rec[16:22]) == TEMP_MARKER
        f = [s16(rec[6 + 2 * k], rec[7 + 2 * k]) for k in range(4)] if freq_ok else [None] * 4
        t = [round(s16(rec[22 + 2 * k], rec[23 + 2 * k]) / 16.0, 2) for k in range(4)] if temp_ok else [None] * 4
        out.append({"设备": "—", "时间": ts, "频率": f, "温度": t, "填充": not (freq_ok and temp_ok)})
    return out


def fmt(vals, unit=""):
    return "/".join("—" if v is None else f"{v:g}{unit}" for v in vals)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", default="COM4")
    ap.add_argument("--baud", type=int, default=38400)
    ap.add_argument("--seconds", type=float, default=0, help="0=一直收，直到 Ctrl+C")
    ap.add_argument("--wait-open", type=float, default=0,
                    help="端口被占用时最多等多少秒（每 2 秒重试一次）")
    ap.add_argument("--out", default="")
    ap.add_argument("--log", default="", help="日志文件（默认与 CSV 同名 .log），便于后台运行时查看进度")
    args = ap.parse_args()

    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = args.out or f"串口实时数据_{stamp}.csv"
    log_path = args.log or (out_path.rsplit(".", 1)[0] + ".log")
    log_fh = open(log_path, "w", encoding="utf-8", buffering=1)

    def log(msg: str) -> None:
        log_fh.write(f"{dt.datetime.now():%H:%M:%S} {msg}\n")

    deadline = time.time() + args.wait_open
    while True:
        try:
            ser = serial.Serial(args.port, args.baud, bytesize=8, parity="N", stopbits=1, timeout=0.3)
            break
        except Exception as e:
            if args.wait_open and time.time() < deadline:
                print(f"端口还被占用（{e.__class__.__name__}），2 秒后重试…", flush=True)
                time.sleep(2)
                continue
            print(f"打不开 {args.port}：{e}")
            print("→ 如果提示「拒绝访问」，说明串口被别的程序占用了（比如串口调试工具），"
                  "先在那边点「关闭串口」再运行。")
            return 2

    print(f"已打开 {args.port} @ {args.baud} 8N1，等待数据…（Ctrl+C 结束）")
    log(f"打开 {args.port} @ {args.baud} 8N1")
    buf = bytearray()
    rows: list[dict] = []
    t0 = time.time()
    last_ts: dt.datetime | None = None
    last_rx = time.time()
    gaps: list[float] = []
    raw_bytes = 0
    dropped = 0

    with open(out_path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(["序号", "设备", "时间", "频率CH1", "频率CH2", "频率CH3", "频率CH4",
                         "温度CH1", "温度CH2", "温度CH3", "温度CH4", "备注"])

        try:
            while True:
                if args.seconds and time.time() - t0 > args.seconds:
                    break
                if time.time() - last_rx > 30:
                    log(f"…静默 {time.time() - last_rx:.0f} s（已收 {raw_bytes} 字节 / {len(rows)} 条）")
                    last_rx = time.time()
                try:
                    chunk = ser.read(256)
                except Exception as e:
                    log(f"读取异常：{type(e).__name__} {e}")
                    time.sleep(0.5)
                    continue
                if chunk:
                    raw_bytes += len(chunk)
                    last_rx = time.time()
                    buf.extend(chunk)
                while True:
                    i = buf.find(START)
                    if i < 0:
                        # 没有帧头，留最后 4 字节防止半截帧头被丢掉
                        dropped += max(0, len(buf) - 4)
                        del buf[:-4]
                        break
                    if i > 0:
                        dropped += i
                        del buf[:i]
                    if len(buf) < 7:
                        break
                    blk = buf[6] + 7          # 64 → 0x39=57；155 → 0x94
                    if blk not in (64, 155):
                        dropped += 1
                        del buf[:1]
                        continue
                    if len(buf) < blk:
                        break
                    pkt = bytes(buf[:blk])
                    del buf[:blk]

                    decoded = decode_64(pkt) if blk == 64 else decode_155(pkt)
                    if decoded is None:
                        log(f"丢一帧：时间戳解不出（{blk} 字节）")
                        continue
                    if isinstance(decoded, dict):
                        decoded = [decoded]

                    for rec in decoded:
                        ts = rec["时间"]
                        if last_ts is not None:
                            gaps.append((ts - last_ts).total_seconds())
                        last_ts = ts
                        rec["间隔"] = "" if len(gaps) == 0 else f"{gaps[-1]:.1f}"
                        rows.append(rec)
                        note = "填充帧" if rec["填充"] else ""
                        writer.writerow([len(rows), rec["设备"], ts.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                                         *["" if v is None else v for v in rec["频率"]],
                                         *["" if v is None else v for v in rec["温度"]], note])
                        line = (f"#{len(rows):>4} " + ts.strftime("%H:%M:%S.%f")[:12]
                                + f"  {rec['设备']}  F[{fmt(rec['频率'])}]  T[{fmt(rec['温度'], '°C')}]"
                                + ("  ← 填充帧" if rec["填充"] else ""))
                        print(line)
                        log(line)
                        fh.flush()
        except KeyboardInterrupt:
            print("\n收到 Ctrl+C，结束采集。")
        finally:
            try:
                ser.close()
            except Exception:
                pass
            log(f"结束：{len(rows)} 条，原始 {raw_bytes} 字节，丢弃 {dropped} 字节")
            log_fh.close()

    if not rows:
        print("没收到任何完整帧。检查波特率、接线，或设备是否在上电。")
        return 1

    span = (rows[-1]["时间"] - rows[0]["时间"]).total_seconds()
    print("\n" + "=" * 66)
    print(f"共 {len(rows)} 条，原始 {raw_bytes} 字节，"
          f"{rows[0]['时间']:%m-%d %H:%M:%S} → {rows[-1]['时间']:%m-%d %H:%M:%S}（{span / 60:.1f} 分钟）")

    by_dev: dict[str, list[dict]] = {}
    for r in rows:
        by_dev.setdefault(r["设备"], []).append(r)
    for dev, rs in by_dev.items():
        ts_list = [r["时间"] for r in rs]
        d_gaps = [(b - a).total_seconds() for a, b in zip(ts_list, ts_list[1:])]
        head = f"\n{dev}：{len(rs)} 条"
        if d_gaps:
            head += (f"，间隔中位 {statistics.median(d_gaps):.2f} s"
                     f"，最大 {max(d_gaps):.1f} s"
                     f"，时钟偏移 {(ts_list[-1] - dt.datetime.now()).total_seconds():+.0f} s")
        print(head)
        for k in range(4):
            vals = [r["频率"][k] for r in rs if r["频率"][k] and r["频率"][k] >= MIN_FREQ]
            if vals:
                print(f"   CH{k + 1}  有效 {len(vals):>4}/{len(rs)}  "
                      f"{min(vals):,} ~ {max(vals):,}  均值 {sum(vals) / len(vals):,.0f}")
            else:
                print(f"   CH{k + 1}  无有效读数")
        tvals = [r["温度"][k] for r in rs for k in range(4) if r["温度"][k] is not None]
        if tvals:
            print(f"   温度  {min(tvals):.2f} ~ {max(tvals):.2f} ℃")

    fill = sum(1 for r in rows if r["填充"])
    if fill:
        print(f"\n填充帧 {fill} 条；丢弃字节 {dropped}")
    print(f"CSV：{out_path}\n日志：{log_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
