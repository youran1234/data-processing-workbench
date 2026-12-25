# -*- coding: utf-8 -*-
"""阿里云物联网平台日志拉取（v1.47）。

通过本机 Chrome 的 CDP 调试端口复用控制台登录会话，**不保存**账号密码/令牌到配置；
定时调用控制台日志接口（GetCustomerLog + QueryMessageInfo），原始报文留档，
解析后写入独立项目「阿里云采集」的分类型样本表。
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import e22_proto as ep
import 振弦数据库 as db
import 项目管理 as pm


CONFIG_FILE_NAME = "阿里云采集.json"
CLOUD_PROJECT_NAME = "阿里云采集"
RAW_DIR_NAME = "阿里云原始"
RAW_SOURCE = "阿里云"
LOG_URL = "https://iot.console.aliyun.com/lk/monitor/log"
API_URL = "https://iot.console.aliyun.com/data/api.json"

_CONNECTION_KEYS = ("instance_id", "region_id", "port", "profile_dir", "chrome_path", "max_rps")


class CloudError(RuntimeError):
    """阿里云采集失败（可展示给用户）。"""


class LoginRequired(CloudError):
    """需要用户在专用 Chrome 窗口重新登录阿里云。"""


class CloudParseError(ValueError):
    """云端原始报文格式不合法。"""


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

def default_profile_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return str(Path(base) / "DataProcessingWorkbench" / "aliyun_browser")


def default_config() -> dict:
    return {
        "instance_id": "",
        "region_id": "cn-shanghai",
        "product_key": "",
        "product_name": "",
        "device_name": "",
        "chrome_path": "",
        "profile_dir": default_profile_dir(),
        "port": 9222,
        "concurrency": 2,
        "max_rps": 2.0,
        "auto_start": False,
        "interval_sec": 300,
        "lookback_min": 15,
        "devices": [],
    }


def config_path(app_dir: str | Path) -> Path:
    return Path(app_dir) / "配置" / CONFIG_FILE_NAME


def _to_int(value: Any, default: int, low: int | None = None, high: int | None = None) -> int:
    try:
        v = int(float(value))
    except (TypeError, ValueError):
        v = default
    if low is not None:
        v = max(low, v)
    if high is not None:
        v = min(high, v)
    return v


def _to_float(value: Any, default: float, low: float | None = None, high: float | None = None) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        v = default
    if low is not None:
        v = max(low, v)
    if high is not None:
        v = min(high, v)
    return v


def _normalize_device(raw: dict, defaults: dict | None = None) -> dict:
    defaults = defaults or {}
    d = dict(raw or {})
    d["device"] = str(d.get("device") or d.get("device_name") or "").strip().lower()
    d["product_key"] = str(d.get("product_key") or defaults.get("product_key") or "").strip()
    d["product_name"] = str(d.get("product_name") or defaults.get("product_name") or "").strip()
    d["enabled"] = bool(d.get("enabled", True))
    d["interval_sec"] = _to_int(d.get("interval_sec"), _to_int(defaults.get("interval_sec"), 300), 5, 86400)
    d["lookback_min"] = _to_int(d.get("lookback_min"), _to_int(defaults.get("lookback_min"), 15), 1, 1440)
    for key in ("last_pull", "last_success", "last_error", "last_note"):
        d[key] = str(d.get(key) or "")
    d["last_added"] = _to_int(d.get("last_added"), 0, 0)
    d["last_fetched"] = _to_int(d.get("last_fetched"), 0, 0)
    return d


def _device_key(d: dict) -> str:
    return f"{str(d.get('product_key') or '').strip()}|{str(d.get('device') or '').strip().lower()}"


def normalize_config(raw: dict | None) -> dict:
    cfg = default_config()
    if isinstance(raw, dict):
        cfg.update({k: v for k, v in raw.items() if k != "devices"})
    cfg["instance_id"] = str(cfg.get("instance_id") or "").strip()
    cfg["region_id"] = str(cfg.get("region_id") or "cn-shanghai").strip() or "cn-shanghai"
    cfg["product_key"] = str(cfg.get("product_key") or "").strip()
    cfg["product_name"] = str(cfg.get("product_name") or "").strip()
    cfg["device_name"] = str(cfg.get("device_name") or "").strip().lower()
    cfg["chrome_path"] = str(cfg.get("chrome_path") or "").strip()
    cfg["profile_dir"] = str(cfg.get("profile_dir") or default_profile_dir()).strip() or default_profile_dir()
    cfg["port"] = _to_int(cfg.get("port"), 9222, 1024, 65535)
    cfg["concurrency"] = _to_int(cfg.get("concurrency"), 2, 1, 8)
    cfg["max_rps"] = _to_float(cfg.get("max_rps"), 2.0, 0.1, 20.0)
    cfg["auto_start"] = bool(cfg.get("auto_start", False))
    cfg["interval_sec"] = _to_int(cfg.get("interval_sec"), 300, 5, 86400)
    cfg["lookback_min"] = _to_int(cfg.get("lookback_min"), 15, 1, 1440)

    devices_raw = raw.get("devices") if isinstance(raw, dict) else None
    devices: list[dict] = []
    seen: set[str] = set()
    if isinstance(devices_raw, list):
        for item in devices_raw:
            if not isinstance(item, dict):
                continue
            dev = _normalize_device(item, cfg)
            if not dev["device"] or not dev["product_key"]:
                continue
            key = _device_key(dev)
            if key in seen:
                continue
            seen.add(key)
            devices.append(dev)
    if not devices and cfg["device_name"] and cfg["product_key"]:
        devices.append(_normalize_device({"device": cfg["device_name"],
                                          "product_key": cfg["product_key"]}, cfg))
    cfg["devices"] = devices
    return cfg


def load_config(app_dir: str | Path) -> dict:
    path = config_path(app_dir)
    raw: dict | None = None
    try:
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        raw = None
    return normalize_config(raw)


def save_config(app_dir: str | Path, cfg: dict) -> None:
    path = config_path(app_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = normalize_config(cfg)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def ensure_cloud_project(app_dir: str | Path, store: pm.ProjectStore | None = None) -> tuple[pm.ProjectStore, dict]:
    """取得或创建独立项目「阿里云采集」，不切换当前项目。"""
    store = store or pm.ProjectStore(Path(app_dir))
    rec = next((p for p in store.projects if p.get("name") == CLOUD_PROJECT_NAME), None)
    if rec is None:
        rec = store.create(CLOUD_PROJECT_NAME)
    return store, rec


# ---------------------------------------------------------------------------
# 最小 WebSocket/CDP 客户端（仅使用标准库，免安装 Playwright/websocket-client）
# ---------------------------------------------------------------------------

class _WebSocket:
    def __init__(self, url: str, timeout: float = 15.0):
        u = urllib.parse.urlparse(url)
        if u.scheme != "ws" or not u.hostname:
            raise CloudError(f"不支持的 CDP 地址: {url}")
        self.host = u.hostname
        self.port = u.port or 80
        path = u.path or "/"
        if u.query:
            path += "?" + u.query
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self._buf = bytearray()
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        head = bytearray()
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise CloudError("CDP WebSocket 握手时连接断开")
            head.extend(chunk)
            if len(head) > 65536:
                raise CloudError("CDP WebSocket 握手响应过长")
        idx = head.index(b"\r\n\r\n")
        header = bytes(head[:idx])
        self._buf.extend(head[idx + 4:])
        first = header.split(b"\r\n", 1)[0]
        if b" 101 " not in first:
            raise CloudError(f"CDP WebSocket 握手失败: {first.decode('latin1', 'replace')}")

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        n = len(payload)
        hdr = bytearray([0x80 | opcode])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", n))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", n))
        mask = os.urandom(4)
        hdr.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(hdr) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def _read_exact(self, n: int, deadline: float) -> bytes:
        while len(self._buf) < n:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("CDP 超时")
            self.sock.settimeout(max(0.05, rem))
            try:
                chunk = self.sock.recv(max(4096, n - len(self._buf)))
            except socket.timeout as exc:
                raise TimeoutError("CDP 超时") from exc
            if not chunk:
                raise CloudError("CDP 连接已断开")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def recv_text(self, timeout: float = 30.0) -> str:
        deadline = time.monotonic() + timeout
        data = bytearray()
        msg_op: int | None = None
        while True:
            b1, b2 = self._read_exact(2, deadline)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2, deadline))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8, deadline))[0]
            mask = self._read_exact(4, deadline) if masked else b""
            payload = self._read_exact(length, deadline) if length else b""
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x9:  # ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode == 0x8:  # close
                raise CloudError("CDP 连接已关闭")
            if opcode in (0x1, 0x2):
                msg_op = opcode
                data = bytearray(payload)
            elif opcode == 0x0 and msg_op is not None:
                data.extend(payload)
            else:
                continue
            if fin:
                return data.decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


class _Cdp:
    def __init__(self, ws_url: str):
        self.ws = _WebSocket(ws_url)
        self._id = 0

    def send(self, method: str, params: dict | None = None) -> int:
        self._id += 1
        mid = self._id
        self.ws.send_text(json.dumps({"id": mid, "method": method, "params": params or {}}))
        return mid

    def recv(self, timeout: float = 30.0) -> dict:
        raw = self.ws.recv_text(timeout)
        return json.loads(raw)

    def call(self, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        mid = self.send(method, params)
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"CDP {method} 超时")
            msg = self.recv(rem)
            if msg.get("id") != mid:
                continue
            if "error" in msg:
                raise CloudError(f"CDP {method} 失败: {msg['error']}")
            return msg.get("result") or {}

    def close(self) -> None:
        self.ws.close()


def _find_chrome_exe(config: dict) -> str:
    direct = str(config.get("chrome_path") or "").strip().strip('"')
    if direct:
        p = Path(os.path.expandvars(os.path.expanduser(direct)))
        if p.is_file():
            return str(p)
        raise CloudError(f"Chrome 路径不存在: {direct}")
    candidates = [
        shutil.which("chrome"),
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return str(c)
    raise CloudError("未找到 Chrome；请在配置中填写 chrome.exe 路径")


def _json_get(url: str, timeout: float = 3.0, method: str = "GET") -> Any:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, method=method)
    with opener.open(req, timeout=timeout) as resp:
        raw = resp.read()
    return json.loads(raw.decode("utf-8", "replace"))


# ---------------------------------------------------------------------------
# 阿里云控制台 CDP 会话网关
# ---------------------------------------------------------------------------

class AliyunGateway:
    """调用运行中专用 Chrome 的 IoT 控制台接口。"""

    def __init__(self, config: dict):
        cfg = normalize_config(config)
        self.config = cfg
        self.port = int(cfg["port"])
        self.profile_dir = Path(cfg["profile_dir"])
        self.region = cfg["region_id"]
        self.instance_id = cfg["instance_id"]
        self._lock = threading.RLock()
        self._cdp: _Cdp | None = None
        self._template: dict | None = None
        self._page_url = ""
        self._last_req = 0.0

    # ---- Chrome / CDP management ----
    def _base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _chrome_up(self) -> bool:
        try:
            _json_get(self._base() + "/json/version", timeout=1.5)
            return True
        except Exception:
            return False

    def _target_url(self) -> str:
        url = LOG_URL
        if self.instance_id:
            url += "?iotInstanceId=" + urllib.parse.quote(self.instance_id)
        return url

    def _launch_chrome(self) -> None:
        exe = _find_chrome_exe(self.config)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        args = [
            exe,
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-popup-blocking",
            "--disable-background-timer-throttling",
            "--disable-renderer-backgrounding",
            "--disable-backgrounding-occluded-windows",
            "--disable-features=CalculateNativeWinOcclusion",
            "--remote-allow-origins=*",
            self._target_url(),
        ]
        flags = 0
        if os.name == "nt":
            flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
                     | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        try:
            subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=flags)
        except Exception as exc:
            raise CloudError(f"启动 Chrome 失败: {exc}") from exc
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self._chrome_up():
                return
            time.sleep(0.4)
        raise CloudError(
            f"Chrome 调试端口 {self.port} 未就绪；请关闭占用该专用配置目录的 Chrome 窗口后重试"
        )

    def _ensure_chrome(self) -> None:
        if not self._chrome_up():
            self._launch_chrome()

    def _list_pages(self) -> list[dict]:
        try:
            pages = _json_get(self._base() + "/json/list", timeout=5)
        except Exception as exc:
            raise CloudError(f"读取 Chrome 页面列表失败: {exc}") from exc
        return [p for p in (pages or []) if isinstance(p, dict) and p.get("type") == "page"]

    @staticmethod
    def _is_login_url(url: str) -> bool:
        u = str(url or "").lower()
        return "signin.aliyun.com" in u or "passport.aliyun.com" in u or "login.aliyun.com" in u

    def _attach(self) -> None:
        self._ensure_chrome()
        pages = self._list_pages()
        target = None
        for p in pages:
            if str(p.get("url") or "").startswith("https://iot.console.aliyun.com"):
                target = p
                break
        if target is None:
            for p in pages:
                if self._is_login_url(str(p.get("url") or "")):
                    target = p
                    break
        if target is None:
            url = self._base() + "/json/new?" + urllib.parse.quote(self._target_url(), safe="")
            try:
                target = _json_get(url, timeout=10, method="PUT")
            except Exception:
                target = None
        if not target or not target.get("webSocketDebuggerUrl"):
            # 最后再取一次列表（/json/new 在部分版本需要先有窗口）
            pages = self._list_pages()
            target = pages[0] if pages else None
        if not target or not target.get("webSocketDebuggerUrl"):
            raise CloudError("无法创建阿里云控制台浏览器标签页")
        ws_url = target["webSocketDebuggerUrl"]
        if self._cdp is not None:
            try:
                self._cdp.close()
            except Exception:
                pass
        self._cdp = _Cdp(ws_url)
        self._page_url = str(target.get("url") or "")
        self._template = None
        try:
            self._cdp.call("Network.enable", {"maxPostDataSize": 65536})
            self._cdp.call("Page.enable")
            self._cdp.call("Runtime.enable")
        except Exception:
            self._close_cdp()
            raise

    def _close_cdp(self) -> None:
        if self._cdp is not None:
            try:
                self._cdp.close()
            except Exception:
                pass
        self._cdp = None
        self._template = None

    def _eval(self, expr: str, timeout: float = 30.0) -> Any:
        if self._cdp is None:
            raise CloudError("阿里云控制台会话未连接")
        res = self._cdp.call("Runtime.evaluate", {
            "expression": expr, "awaitPromise": True, "returnByValue": True,
        }, timeout=timeout)
        if res.get("exceptionDetails"):
            desc = (res["exceptionDetails"].get("exception") or {}).get("description") \
                or res["exceptionDetails"].get("text") or "JS 执行失败"
            raise CloudError(f"阿里云页面脚本错误: {desc}")
        return (res.get("result") or {}).get("value")

    def _location(self) -> dict:
        try:
            raw = self._eval(
                "JSON.stringify({href:location.href,title:document.title,ready:document.readyState})",
                timeout=8.0,
            )
            return json.loads(raw or "{}")
        except Exception:
            return {}

    def _navigate(self, url: str, timeout: float = 25.0) -> dict:
        if self._cdp is None:
            raise CloudError("阿里云控制台会话未连接")
        self._cdp.call("Page.navigate", {"url": url}, timeout=20.0)
        deadline = time.monotonic() + timeout
        info: dict = {}
        while time.monotonic() < deadline:
            if self._cdp is None:
                break
            info = self._location()
            href = str(info.get("href") or "")
            if self._is_login_url(href):
                return info
            if href.startswith("https://iot.console.aliyun.com") and info.get("ready") in ("interactive", "complete"):
                return info
            time.sleep(0.4)
        return info

    def _refresh_template(self) -> None:
        """重新加载控制台页面并抓取带登录令牌的请求表单模板。"""
        if self._cdp is None:
            self._attach()
        info = self._location()
        href = str(info.get("href") or self._page_url or "")
        if not href.startswith("https://iot.console.aliyun.com"):
            info = self._navigate(self._target_url())
            href = str(info.get("href") or "")
        if self._is_login_url(href):
            raise LoginRequired("阿里云未登录或登录已失效；请点击「登录阿里云」完成登录")
        if self._cdp is None:
            raise CloudError("阿里云控制台会话已断开")
        self._cdp.send("Page.reload", {"ignoreCache": False})
        deadline = time.monotonic() + 25.0
        captured: dict | None = None
        while time.monotonic() < deadline:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            try:
                msg = self._cdp.recv(min(rem, 2.0))
            except TimeoutError:
                continue
            method = msg.get("method") or ""
            params = msg.get("params") or {}
            if method == "Page.frameNavigated":
                url = str((params.get("frame") or {}).get("url") or "")
                if self._is_login_url(url):
                    raise LoginRequired("阿里云未登录或登录已失效；请点击「登录阿里云」完成登录")
            elif method == "Network.requestWillBeSent":
                req = params.get("request") or {}
                url = str(req.get("url") or "")
                if self._is_login_url(url):
                    raise LoginRequired("阿里云未登录或登录已失效；请点击「登录阿里云」完成登录")
                post = req.get("postData") or ""
                if "/data/api.json" in url and post:
                    try:
                        pairs = urllib.parse.parse_qsl(post, keep_blank_values=True)
                    except Exception:
                        pairs = []
                    d = dict(pairs)
                    if d.get("sec_token"):
                        captured = {"fields": d, "url": url}
                        break
        if captured is None:
            info = self._location()
            if self._is_login_url(str(info.get("href") or "")):
                raise LoginRequired("阿里云未登录或登录已失效；请点击「登录阿里云」完成登录")
            raise CloudError("未能从阿里云控制台获取会话令牌；请点击「登录阿里云」确认已登录")
        self._template = captured

    def _ensure_template(self) -> None:
        if self._cdp is None:
            self._attach()
        if self._template is None:
            self._refresh_template()

    def _rate_wait(self) -> None:
        min_gap = 1.0 / max(0.1, float(self.config.get("max_rps") or 2.0))
        wait = min_gap - (time.monotonic() - self._last_req)
        if wait > 0:
            time.sleep(wait)
        self._last_req = time.monotonic()

    def _api_post(self, action: str, product: str, params: dict, allow_refresh: bool = True) -> dict:
        with self._lock:
            self._ensure_template()
            self._rate_wait()
            fields = dict((self._template or {}).get("fields") or {})
            fields["action"] = action
            fields["product"] = product
            fields["params"] = json.dumps(params, ensure_ascii=False, separators=(",", ":"))
            fields.setdefault("region", self.region)
            pairs = [[k, v] for k, v in fields.items() if v is not None]
            expr = (
                "(async()=>{"
                f"const pairs={json.dumps(pairs, ensure_ascii=False)};"
                "const body=new URLSearchParams();"
                "for(const [k,v] of pairs) body.append(k, String(v));"
                f"const r=await fetch({json.dumps(API_URL)} + '?_action=' + encodeURIComponent({json.dumps(action)}),"
                "{method:'POST',credentials:'include',headers:{'content-type':'application/x-www-form-urlencoded;charset=UTF-8'},body:body.toString()});"
                "const text=await r.text();"
                "return JSON.stringify({status:r.status,text:text});"
                "})()"
            )
            try:
                raw = self._eval(expr, timeout=60.0)
            except (TimeoutError, OSError, CloudError) as exc:
                # 连接坏了就重连一次
                self._close_cdp()
                if allow_refresh:
                    self._attach()
                    return self._api_post(action, product, params, allow_refresh=False)
                raise CloudError(f"调用阿里云接口失败({action}): {exc}") from exc
            if not raw:
                raise CloudError("阿里云控制台无响应")
            resp = json.loads(raw)
            status = int(resp.get("status") or 0)
            text = str(resp.get("text") or "")
            try:
                body = json.loads(text)
            except Exception as exc:
                raise CloudError(f"阿里云接口返回非 JSON（HTTP {status}）: {text[:200]}") from exc
            code = str(body.get("code") or "")
            message = str(body.get("message") or "")
            auth_bad = code in ("PostonlyOrTokenError", "InvalidSessionId", "InvalidSessionId.Expired",
                                "SessionExpired", "InvalidSecurityToken.Expired")
            if auth_bad or status == 401 or (body.get("successResponse") is False and
                                             ("登录" in message or "token" in message.lower() or "过期" in message)):
                if allow_refresh:
                    self._template = None
                    self._refresh_template()
                    return self._api_post(action, product, params, allow_refresh=False)
                info = self._location()
                if self._is_login_url(str(info.get("href") or "")):
                    raise LoginRequired("阿里云登录已失效；请点击「登录阿里云」重新登录")
                raise CloudError(f"阿里云登录状态已失效，请点击「登录阿里云」重新登录（{code or message}）")
            if status >= 400:
                raise CloudError(f"阿里云接口 HTTP {status}：{code} {message}".strip())
            if body.get("successResponse") is False:
                raise CloudError(f"阿里云接口错误({action})：{code} {message}".strip())
            if "data" not in body:
                raise CloudError(f"阿里云接口缺少 data（{action}）：{code} {message}".strip())
            return body.get("data") or {}

    # ---- public operations ----
    def open_login(self) -> dict:
        with self._lock:
            self._attach()
            info = self._navigate(self._target_url())
            try:
                if self._cdp is not None:
                    self._cdp.call("Page.bringToFront", timeout=5.0)
            except Exception:
                pass
            return info

    def check_login(self) -> bool:
        with self._lock:
            self._template = None
            self._refresh_template()
            return True

    def fetch_logs(self, instance_id: str, region_id: str, product_key: str,
                   device: str, start_ts: int, end_ts: int, page_size: int = 50) -> list[dict]:
        """分页拉取 GetCustomerLog，返回全部日志项（列表项不含原始 MessageContent）。"""
        items: list[dict] = []
        page = 1
        total_pages = 1
        while page <= total_pages:
            params = {
                "RegionId": region_id,
                "AcceptLanguage": "zh-CN",
                "IotInstanceId": instance_id,
                "PageNo": page,
                "PageSize": int(page_size),
                "ProductKey": product_key,
                "Status": "",
                "BizCode": "uplink",
                "DeviceName": str(device).strip().lower(),
                "StartTime": str(int(start_ts)),
                "EndTime": str(int(end_ts)),
            }
            data = self._api_post("GetCustomerLog", "iotprivate", params)
            cl = data.get("CustomerLog") or {}
            total_pages = _to_int(cl.get("TotalPage"), total_pages, 1, 5000)
            logs = cl.get("Logs") or {}
            chunk = logs.get("CustomerLogItem") if isinstance(logs, dict) else None
            if isinstance(chunk, dict):
                chunk = [chunk]
            if not chunk:
                break
            items.extend(x for x in chunk if isinstance(x, dict))
            if page >= total_pages:
                break
            page += 1
        return items

    def fetch_message(self, instance_id: str, region_id: str, message_id: str) -> dict:
        """按 MessageId 取完整原始报文（MessageContent 为 Base64）。"""
        params = {
            "RegionId": region_id,
            "AcceptLanguage": "zh-CN",
            "IotInstanceId": instance_id,
            "UniMsgId": str(message_id),
        }
        data = self._api_post("QueryMessageInfo", "iot", params)
        msg = data.get("Message") or {}
        if not isinstance(msg, dict):
            raise CloudError("QueryMessageInfo 返回结构异常")
        return msg

    def close(self) -> None:
        with self._lock:
            self._close_cdp()

# ---------------------------------------------------------------------------
# 原始报文解析
# ---------------------------------------------------------------------------

def parse_cloud_frame(raw: bytes) -> dict:
    """解析阿里云下发的 0x31 定时采集二进制帧。

    帧结构：02 + 7B完整主板号 + 31 + N×(8B设备BCD时间 + payload) + 5B帧尾(末字节03)。
    """
    raw = bytes(raw or b"")
    if len(raw) < 14:
        raise CloudParseError(f"报文过短（{len(raw)} 字节）")
    if raw[0] != 0x02:
        raise CloudParseError(f"报文头不是 0x02（实际 0x{raw[0]:02X}）")
    full = raw[1:8].hex().upper()
    code = int(full[:2], 16)
    cmd = raw[8]
    if cmd != 0x31:
        raise CloudParseError(f"非定时采集帧（命令 0x{cmd:02X}），当前仅解析 0x31")
    if code not in ep.SENSORS:
        raise CloudParseError(f"未知板类型 0x{code:02X}（完整板号 {full}）")
    payload_len = int(ep.payload_len(full) or 0)
    if payload_len <= 0:
        raise CloudParseError(f"类型 0x{code:02X} 缺少协议 payload 定义")
    if raw[-1] != 0x03:
        raise CloudParseError(f"帧尾不是 0x03（实际 0x{raw[-1]:02X}）")
    step = 8 + payload_len
    body = raw[9:-5]
    if not body or len(body) % step != 0:
        raise CloudParseError(f"payload 长度 {len(body)} 不是单组 {step} 字节的整数倍")
    records: list[dict] = []
    for off in range(0, len(body), step):
        chunk = body[off:off + step]
        ts = ep._bcd_time(chunk[:8])
        try:
            dt.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S.%f")
        except Exception as exc:
            raise CloudParseError(f"设备时间戳无效: {ts}") from exc
        values = ep.parse_payload(full, chunk[8:8 + payload_len])
        if not isinstance(values, dict):
            raise CloudParseError("协议解析结果不是字典")
        if values.get("错误"):
            raise CloudParseError(str(values["错误"]))
        records.append({
            "ts": ts,
            "fields": values,
            "payload_hex": chunk[8:].hex().upper(),
        })
    return {
        "board_full": full,
        "board_no": full[-4:],
        "board_type": code,
        "cmd": cmd,
        "records": records,
        "raw_hex": raw.hex().upper(),
    }


def _board_hint(raw: bytes) -> tuple[str, str, int, str]:
    """出错时尽量从原始字节提取板号/类型。"""
    raw = bytes(raw or b"")
    if len(raw) >= 8 and raw[0] == 0x02:
        full = raw[1:8].hex().upper()
        try:
            code = int(full[:2], 16)
        except Exception:
            code = 0
        return full, full[-4:], code, raw[8:9].hex().upper()
    return "", "", 0, ""


def _write_raw_archive(raw_dir: Path, entry: dict) -> None:
    """一条云端消息一个 JSON 文件；重复拉取时幂等覆盖/保留。"""
    raw_dir.mkdir(parents=True, exist_ok=True)
    mid = str(entry.get("message_id") or "")
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", mid)[:120]
    if not safe:
        safe = "unknown_" + str(int(time.time() * 1000))
    path = raw_dir / f"{safe}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


_AUDIT_COLUMNS = (
    "message_id", "trace_id", "device_name", "product_key", "topic",
    "generate_time_ms", "generate_time_utc", "message_ts",
    "raw_base64", "raw_hex", "parse_status", "parse_error",
    "board_full", "board_no", "board_type", "sample_count", "inserted_count",
    "parsed_json", "fetched_at",
)


def _ensure_cloud_table(conn) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS aliyun_message (
            message_id TEXT PRIMARY KEY,
            trace_id TEXT,
            device_name TEXT,
            product_key TEXT,
            topic TEXT,
            generate_time_ms INTEGER,
            generate_time_utc TEXT,
            message_ts TEXT,
            raw_base64 TEXT,
            raw_hex TEXT,
            parse_status TEXT NOT NULL,
            parse_error TEXT,
            board_full TEXT,
            board_no TEXT,
            board_type INTEGER,
            sample_count INTEGER DEFAULT 0,
            inserted_count INTEGER DEFAULT 0,
            parsed_json TEXT,
            fetched_at TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_aliyun_msg_dev_time "
                 "ON aliyun_message(device_name, generate_time_ms)")
    conn.commit()


def _existing_message_ids(conn, ids: list[str]) -> set[str]:
    found: set[str] = set()
    for i in range(0, len(ids), 300):
        chunk = ids[i:i + 300]
        q = ",".join("?" * len(chunk))
        for row in conn.execute(f"SELECT message_id FROM aliyun_message WHERE message_id IN ({q})", chunk):
            found.add(str(row[0]))
    return found


def _local_now() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _utc_from_ms(ms: int) -> str:
    if ms <= 0:
        return ""
    try:
        return dt.datetime.fromtimestamp(ms / 1000.0, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


class AliyunCollector:
    """配置、调度、拉取、解析入库与原始留档的统一控制器。"""

    def __init__(self, app_dir: str | Path, store: pm.ProjectStore | None = None,
                 gateway_factory: Callable[[dict], AliyunGateway] | None = None):
        self.app_dir = Path(app_dir)
        self._store = store
        self._gateway_factory = gateway_factory or (lambda cfg: AliyunGateway(cfg))
        self._lock = threading.RLock()
        self.config = load_config(self.app_dir)
        self._gateway: AliyunGateway | None = None
        self._project_rec: dict | None = None
        self._db_path: Path | None = None
        self._raw_dir: Path | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._worker: threading.Thread | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._next_due: dict[str, float] = {}
        self._inflight: set[str] = set()
        self._running = False
        self._events: list[dict] = []
        self._event_seq = 0

    # ---- events/status ----
    def add_event(self, text: str) -> None:
        with self._lock:
            self._event_seq += 1
            self._events.append({
                "seq": self._event_seq,
                "time": _local_now(),
                "text": str(text),
            })
            if len(self._events) > 300:
                self._events = self._events[-200:]

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "config": json.loads(json.dumps(self.config, ensure_ascii=False)),
                "running": self._running,
                "events": list(self._events[-120:]),
                "inflight": sorted(self._inflight),
                "db_path": str(self._db_path or ""),
                "raw_dir": str(self._raw_dir or ""),
            }

    # ---- config ----
    def _reset_gateway_locked(self) -> None:
        gw = self._gateway
        self._gateway = None
        if gw is not None:
            try:
                gw.close()
            except Exception:
                pass

    def update_config(self, new_config: dict) -> dict:
        with self._lock:
            old = self.config
            cfg = normalize_config(new_config)
            conn_changed = any(old.get(k) != cfg.get(k) for k in _CONNECTION_KEYS)
            self.config = cfg
            save_config(self.app_dir, cfg)
            if conn_changed:
                self._reset_gateway_locked()
            # 新设备立即到期；删除的设备清掉调度状态
            keys = {_device_key(d) for d in cfg["devices"]}
            for k in list(self._next_due):
                if k not in keys:
                    self._next_due.pop(k, None)
            for d in cfg["devices"]:
                self._next_due.setdefault(_device_key(d), time.time())
        return cfg

    def _get_gateway(self) -> AliyunGateway:
        with self._lock:
            if self._gateway is None:
                self._gateway = self._gateway_factory(self.config)
            return self._gateway

    def ensure_project(self) -> tuple[Path, Path]:
        with self._lock:
            store = self._store or pm.ProjectStore(self.app_dir)
            store, rec = ensure_cloud_project(self.app_dir, store)
            self._store = store
            self._project_rec = rec
            root = store.path_of(rec)
            self._db_path = root / "数据库" / "振弦库.db"
            self._raw_dir = root / "数据" / RAW_DIR_NAME
            self._raw_dir.mkdir(parents=True, exist_ok=True)
            return self._db_path, self._raw_dir

    # ---- scheduler ----
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self.ensure_project()
            if not any(d.get("enabled", True) for d in self.config["devices"]):
                raise CloudError("没有启用的设备，请先添加并勾选启用设备")
            self._stop.clear()
            self._inflight.clear()
            now = time.time()
            self._next_due = {_device_key(d): now for d in self.config["devices"]
                              if d.get("enabled", True)}
            conc = _to_int(self.config.get("concurrency"), 2, 1, 8)
            self._executor = ThreadPoolExecutor(max_workers=conc, thread_name_prefix="aliyun")
            self._worker = threading.Thread(target=self._sched_loop, name="aliyun-sched", daemon=True)
            self._running = True
            self._worker.start()
        self.add_event("定时采集已启动")

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._lock:
            if not self._running and self._worker is None:
                return
            self._running = False
            w = self._worker
            ex = self._executor
            self._worker = None
            self._executor = None
            self._inflight.clear()
        if w is not None and w.is_alive():
            w.join(timeout=2.0)
        if ex is not None:
            ex.shutdown(wait=False, cancel_futures=True)
        self.add_event("定时采集已停止")

    def _sched_loop(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            due: list[dict] = []
            next_wake = now + 1.0
            with self._lock:
                for d in self.config["devices"]:
                    if not d.get("enabled", True):
                        continue
                    key = _device_key(d)
                    if key in self._inflight:
                        continue
                    nxt = self._next_due.get(key, now)
                    next_wake = min(next_wake, nxt)
                    if nxt <= now:
                        due.append(dict(d))
                for d in due:
                    key = _device_key(d)
                    self._inflight.add(key)
                    self._next_due[key] = now + _to_int(d.get("interval_sec"), 300, 5, 86400)
                ex = self._executor
            for d in due:
                if ex is not None:
                    try:
                        ex.submit(self._run_device_task, d)
                    except RuntimeError:
                        with self._lock:
                            self._inflight.discard(_device_key(d))
            timeout = max(0.1, min(1.0, next_wake - time.time()))
            self._wake.wait(timeout)
            self._wake.clear()

    def _run_device_task(self, dev: dict) -> None:
        key = _device_key(dev)
        try:
            self.poll_device(key)
        except Exception as exc:
            self.add_event(f"{dev.get('device')}: 拉取失败 {exc}")
        finally:
            with self._lock:
                self._inflight.discard(key)

    def trigger_now(self) -> bool:
        """非阻塞立即拉取所有启用设备（即使调度器未启动）。"""
        self.ensure_project()
        with self._lock:
            keys = [_device_key(d) for d in self.config["devices"] if d.get("enabled", True)]
        if not keys:
            self.add_event("没有启用的设备，无法拉取")
            return False

        def run() -> None:
            for k in keys:
                if self._stop.is_set():
                    break
                try:
                    self.poll_device(k)
                except Exception as exc:
                    self.add_event(f"{k.split('|')[-1]}: 手动拉取失败 {exc}")

        threading.Thread(target=run, name="aliyun-manual", daemon=True).start()
        self.add_event("已提交手动拉取任务")
        return True

    def trigger_device(self, dev_key: str) -> bool:
        """非阻塞立即拉取单台设备（即使调度器未启动）。"""
        if self._find_device(dev_key) is None:
            raise CloudError("设备不存在或已删除")
        self.ensure_project()

        def run() -> None:
            try:
                self.poll_device(dev_key)
            except Exception as exc:
                self.add_event(f"{dev_key.split('|')[-1]}: 手动拉取失败 {exc}")

        threading.Thread(target=run, name="aliyun-manual-one", daemon=True).start()
        self.add_event(f"已提交手动拉取任务：{dev_key.split('|')[-1]}")
        return True

    # ---- polling ----
    def _find_device(self, dev_key: str) -> dict | None:
        with self._lock:
            for d in self.config["devices"]:
                if _device_key(d) == dev_key:
                    return d
        return None

    def _update_device_fields(self, key: str, **fields) -> None:
        with self._lock:
            for d in self.config["devices"]:
                if _device_key(d) == key:
                    d.update(fields)
                    break
            try:
                save_config(self.app_dir, self.config)
            except Exception:
                pass

    def _build_audit_row(self, mid: str, trace_id: str, device_name: str, product_key: str,
                         topic: str, gen_ms: int, raw_b64: str, raw_hex: str,
                         parse_status: str, parse_error: str, parsed: dict | None,
                         sample_count: int, inserted_count: int, fetched_at: str) -> dict:
        parsed = parsed or {}
        hint_full, hint_short, hint_code, _ = _board_hint(
            bytes.fromhex(raw_hex) if raw_hex and len(raw_hex) % 2 == 0 else b"")
        board_full = parsed.get("board_full") or hint_full
        board_no = parsed.get("board_no") or hint_short
        board_type = parsed.get("board_type") or hint_code
        records = parsed.get("records") or []
        message_ts = records[0]["ts"] if records else ""
        return {
            "message_id": mid,
            "trace_id": str(trace_id or ""),
            "device_name": str(device_name or "").lower(),
            "product_key": str(product_key or ""),
            "topic": str(topic or ""),
            "generate_time_ms": int(gen_ms or 0),
            "generate_time_utc": _utc_from_ms(int(gen_ms or 0)),
            "message_ts": message_ts,
            "raw_base64": raw_b64,
            "raw_hex": raw_hex,
            "parse_status": parse_status,
            "parse_error": str(parse_error or ""),
            "board_full": board_full,
            "board_no": board_no,
            "board_type": int(board_type or 0),
            "sample_count": int(sample_count),
            "inserted_count": int(inserted_count),
            "parsed_json": json.dumps(records, ensure_ascii=False) if parsed else "",
            "fetched_at": fetched_at,
        }

    @staticmethod
    def _insert_audit(conn, row: dict) -> None:
        cols = ",".join(_AUDIT_COLUMNS)
        ph = ",".join("?" * len(_AUDIT_COLUMNS))
        conn.execute(f"INSERT INTO aliyun_message({cols}) VALUES ({ph})",
                     [row.get(c) for c in _AUDIT_COLUMNS])

    def poll_device(self, dev_key: str, gateway: AliyunGateway | None = None) -> dict:
        """拉取一个设备的一轮回溯窗口，返回统计；异常会记录到设备并抛出。"""
        dev = self._find_device(dev_key)
        if dev is None:
            raise CloudError("设备不存在或已删除")
        cfg = dict(self.config)
        device = str(dev.get("device") or "").lower()
        product_key = str(dev.get("product_key") or "").strip()
        instance = str(cfg.get("instance_id") or "").strip()
        region = str(cfg.get("region_id") or "cn-shanghai").strip()
        if not instance or not product_key or not device:
            raise CloudError("实例 ID / ProductKey / 设备号 不完整，请先保存配置")
        db_path, raw_dir = self.ensure_project()
        gw = gateway or self._get_gateway()
        now = time.time()
        lookback = _to_int(dev.get("lookback_min"), 15, 1, 1440)
        start_ts = int(now - lookback * 60)
        end_ts = int(now) + 1
        fetched = new_ids = skipped_dup = parse_errors = samples_new = 0
        error_text = ""
        note_parts: list[str] = []
        conn = None
        try:
            conn = db.connect(str(db_path))
            _ensure_cloud_table(conn)
            logs = gw.fetch_logs(instance, region, product_key, device, start_ts, end_ts, 50)
            logs = [x for x in logs if isinstance(x, dict)]
            # 只处理本设备日志，防止接口返回旁路设备数据
            filtered = []
            for item in logs:
                dn = str(item.get("DeviceName") or item.get("deviceName") or "").lower()
                if dn and dn != device:
                    continue
                filtered.append(item)
            logs = filtered
            fetched = len(logs)
            mids: list[str] = []
            for item in logs:
                mid = str(item.get("MessageId") or item.get("messageId") or "").strip()
                if mid and mid not in mids:
                    mids.append(mid)
            existing = _existing_message_ids(conn, mids) if mids else set()
            for item in logs:
                mid = str(item.get("MessageId") or item.get("messageId") or "").strip()
                if not mid:
                    skipped_dup += 1
                    continue
                if mid in existing:
                    skipped_dup += 1
                    continue
                existing.add(mid)
                # 列表项不含原始内容；必须按 MessageId 取详情
                detail = gw.fetch_message(instance, region, mid)
                raw_b64 = str(detail.get("MessageContent") or "").strip()
                gen_ms = _to_int(detail.get("GenerateTime") or item.get("GenerateTime"), 0, 0)
                trace_id = str(detail.get("TraceId") or item.get("TraceId") or "")
                topic = str(detail.get("TopicFullName") or item.get("TopicFullName") or "")
                dn = str(detail.get("DeviceName") or item.get("DeviceName") or device).lower()
                fetched_at = _local_now()
                raw = b""
                decode_err = ""
                if raw_b64:
                    try:
                        raw = base64.b64decode(raw_b64, validate=False)
                    except Exception as exc:
                        decode_err = f"MessageContent Base64 解码失败: {exc}"
                else:
                    decode_err = "云端未返回 MessageContent"
                raw_hex = raw.hex().upper()
                archive = {
                    "message_id": mid,
                    "trace_id": trace_id,
                    "device_name": dn,
                    "product_key": product_key,
                    "instance_id": instance,
                    "topic": topic,
                    "generate_time_ms": gen_ms,
                    "generate_time_utc": _utc_from_ms(gen_ms),
                    "message_content_base64": raw_b64,
                    "raw_hex": raw_hex,
                    "fetched_at": fetched_at,
                }
                _write_raw_archive(raw_dir, archive)
                parsed = None
                parse_err = decode_err
                if not parse_err:
                    try:
                        parsed = parse_cloud_frame(raw)
                    except Exception as exc:
                        parse_err = f"{type(exc).__name__}: {exc}"
                if parse_err or parsed is None:
                    parse_errors += 1
                    row = self._build_audit_row(
                        mid, trace_id, dn, product_key, topic, gen_ms,
                        raw_b64, raw_hex, "error", parse_err or "解析失败", None,
                        0, 0, fetched_at)
                    try:
                        self._insert_audit(conn, row)
                        conn.commit()
                    except Exception:
                        conn.rollback()
                    continue
                board_no = parsed["board_no"]
                full = parsed["board_full"]
                code = int(parsed["board_type"])
                records = parsed["records"]
                per_board = {
                    board_no: [
                        {"ts": r["ts"], "fields": r["fields"], "note": f"阿里云消息 {mid}"}
                        for r in records
                    ]
                }
                inserted = 0
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    res = db.upsert_records(
                        conn, per_board, src=RAW_SOURCE,
                        fulls={board_no: full}, modules={board_no: full[:6]},
                        kinds={board_no: code}, keep_duplicates=True, commit=False)
                    inserted = int(res.get("new") or 0)
                    samples_new += inserted
                    row = self._build_audit_row(
                        mid, trace_id, dn, product_key, topic, gen_ms,
                        raw_b64, raw_hex, "ok", "", parsed,
                        len(records), inserted, fetched_at)
                    self._insert_audit(conn, row)
                    conn.commit()
                    new_ids += 1
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        pass
                    raise
            note_parts.append(f"拉取 {fetched}，新增消息 {new_ids}，样本新增 {samples_new}，"
                              f"跳过重复 {skipped_dup}，解析错误 {parse_errors}")
            self._update_device_fields(
                dev_key, last_pull=_local_now(), last_success=_local_now(),
                last_fetched=fetched, last_added=samples_new, last_error="",
                last_note="；".join(note_parts))
            self.add_event(f"{device}: {'；'.join(note_parts)}")
            return {"fetched": fetched, "new_messages": new_ids, "samples_new": samples_new,
                    "skipped_dup": skipped_dup, "parse_errors": parse_errors}
        except LoginRequired as exc:
            error_text = str(exc)
            self._update_device_fields(dev_key, last_pull=_local_now(), last_error=error_text)
            self.add_event(f"{device}: {error_text}")
            raise
        except Exception as exc:
            error_text = str(exc)
            self._update_device_fields(dev_key, last_pull=_local_now(), last_error=error_text)
            self.add_event(f"{device}: 拉取异常 {error_text}")
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def check_login(self) -> bool:
        gw = self._get_gateway()
        return gw.check_login()

    def open_login(self) -> dict:
        gw = self._get_gateway()
        return gw.open_login()

    def shutdown(self) -> None:
        self.stop()
        with self._lock:
            self._reset_gateway_locked()
