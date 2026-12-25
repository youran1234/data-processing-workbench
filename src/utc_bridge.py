"""UTC SET.exe 窗口桥接（v1.42）。

把“数据处理工作台”和飞拓 UTC SET.exe 的串口调试工具结合起来：
  · 当 UTC SET.exe 已经打开串口时，工作台不再直接占用 COM 口；
  · 从 UTC 软件「串口调试工具」页的 HEX 接收显示框读取数据（增量还原字节流）；
  · 发送时把字节转成 HEX 写入 UTC 软件发送输入框并点击「发送」。

只依赖 Windows 自带 user32，纯 ctypes，方便在无界面测试里做假窗口/假对象。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import re
import time
from dataclasses import dataclass, field


class UtcBridgeError(RuntimeError):
    """UTC 软件窗口连接/收发失败。"""


# ---- UTC SET.exe V4.0 窗口控件资源 ID（见 _utc_controls.json 实测） ----
CID_PAGE = 328900
CID_MEMO = 1246670
CID_SEND_EDIT = 460666
CID_SEND_BTN = 328880
CID_PORT_BTN = 1050482
CID_HEX_SEND = 1048966
CID_HEX_SHOW = 788340
CID_AUTO_SEND = 591736
CID_NEWLINE = 395136
CID_PORT_COMBO = 460034
CID_BAUD_COMBO = 263436
CID_CLEAR_BTN = 2229492
CID_SERIAL_TAB = 263440

WM_GETTEXT = 0x000D
WM_GETTEXTLENGTH = 0x000E
WM_SETTEXT = 0x000C
BM_GETCHECK = 0x00F0
BM_CLICK = 0x00F5
CB_GETCURSEL = 0x0147
CB_GETLBTEXT = 0x0148
CB_GETLBTEXTLEN = 0x0149
SMTO_ABORTIFHUNG = 0x0002
TCM_GETCURSEL = 0x130B
TCM_SETCURSEL = 0x130C

if os.name == "nt":
    _WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.SendMessageTimeoutW.argtypes = [
        wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, wt.UINT, wt.UINT,
        ctypes.POINTER(ctypes.c_size_t)]
    _user32.SendMessageTimeoutW.restype = ctypes.c_size_t
    _user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.IsWindow.argtypes = [wt.HWND]
    _user32.IsWindow.restype = wt.BOOL
    _user32.IsWindowVisible.argtypes = [wt.HWND]
    _user32.IsWindowVisible.restype = wt.BOOL
    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wt.LPARAM]
    _user32.EnumWindows.restype = wt.BOOL
    _user32.EnumChildWindows.argtypes = [wt.HWND, _WNDENUMPROC, wt.LPARAM]
    _user32.EnumChildWindows.restype = wt.BOOL
    _user32.GetDlgCtrlID.argtypes = [wt.HWND]
    _user32.GetDlgCtrlID.restype = ctypes.c_int
    _user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    _user32.PostMessageW.restype = wt.BOOL
else:                                     # 仅在 Windows 上可用；导入不报错方便测试
    _WNDENUMPROC = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    _user32 = None


def _require_win32() -> None:
    if _user32 is None:
        raise UtcBridgeError("UTC 软件桥接只支持 Windows")


def _send(hwnd: int, msg: int, wp: int = 0, lp: int = 0,
          timeout: int = 800) -> int | None:
    """SendMessageTimeoutW 包装；超时/窗口无响应返回 None。"""
    if _user32 is None or not hwnd:
        return None
    res = ctypes.c_size_t(0)
    ok = _user32.SendMessageTimeoutW(int(hwnd), int(msg), int(wp), int(lp),
                                     SMTO_ABORTIFHUNG, int(timeout),
                                     ctypes.byref(res))
    if not ok:
        return None
    return int(res.value)


def _window_text(hwnd: int, limit: int = 4_000_000) -> str:
    """跨进程读取控件文本（优先 WM_GETTEXT，能读 TMemo/TEdit/TButton）。"""
    if not hwnd:
        return ""
    if _user32 is None:
        return ""
    n = _send(hwnd, WM_GETTEXTLENGTH, timeout=800)
    if n is None:
        # 回退：顶层/按钮等缓存标题
        buf = ctypes.create_unicode_buffer(512)
        try:
            _user32.GetWindowTextW(int(hwnd), buf, 512)
        except Exception:                     # noqa: BLE001
            return ""
        return buf.value
    n = max(0, min(int(n), int(limit)))
    buf = ctypes.create_unicode_buffer(n + 2)
    _send(hwnd, WM_GETTEXT, n + 1, ctypes.addressof(buf), timeout=1200)
    return buf.value


def _window_title(hwnd: int) -> str:
    if _user32 is None or not hwnd:
        return ""
    n = _user32.GetWindowTextLengthW(int(hwnd))
    buf = ctypes.create_unicode_buffer(n + 2)
    _user32.GetWindowTextW(int(hwnd), buf, n + 1)
    return buf.value


def _class_name(hwnd: int) -> str:
    if _user32 is None or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(128)
    _user32.GetClassNameW(int(hwnd), buf, 128)
    return buf.value


def _set_text(hwnd: int, text: str) -> bool:
    if not hwnd:
        return False
    buf = ctypes.create_unicode_buffer(text)
    res = _send(hwnd, WM_SETTEXT, 0, ctypes.addressof(buf), timeout=1200)
    return res is not None


def _combo_text(hwnd: int) -> str:
    """读取下拉框当前选中项（跨进程 CB_GETLBTEXT）。"""
    if not hwnd:
        return ""
    idx = _send(hwnd, CB_GETCURSEL, timeout=500)
    if idx is None or idx < 0:
        return _window_text(hwnd, 512).strip()
    n = _send(hwnd, CB_GETLBTEXTLEN, idx, timeout=500)
    if n is None or n < 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 2)
    _send(hwnd, CB_GETLBTEXT, idx, ctypes.addressof(buf), timeout=500)
    return buf.value


def _list_windows() -> list[tuple[int, str]]:
    if _user32 is None:
        return []
    out: list[tuple[int, str]] = []

    def cb(h, _l):
        try:
            if _user32.IsWindowVisible(h) or _window_title(int(h)):
                out.append((int(h), _window_title(int(h))))
        except Exception:                     # noqa: BLE001
            pass
        return True

    ref = _WNDENUMPROC(cb)
    _user32.EnumWindows(ref, 0)
    return out


def _child_handles(hwnd: int) -> dict[int, list[int]]:
    """返回 {控件ID: [hwnd...]}（递归子窗口）。"""
    if _user32 is None or not hwnd:
        return {}
    out: dict[int, list[int]] = {}

    def cb(h, _l):
        try:
            cid = int(_user32.GetDlgCtrlID(h))
            out.setdefault(cid, []).append(int(h))
        except Exception:                     # noqa: BLE001
            pass
        return True

    ref = _WNDENUMPROC(cb)
    _user32.EnumChildWindows(int(hwnd), ref, 0)
    return out


@dataclass
class UtcControls:
    main: int
    memo: int = 0
    send_edit: int = 0
    send_btn: int = 0
    port_btn: int = 0
    hex_send: int = 0
    hex_show: int = 0
    auto_send: int = 0
    newline: int = 0
    port_combo: int = 0
    baud_combo: int = 0
    clear_btn: int = 0
    page: int = 0
    serial_tab: int = 0


@dataclass
class UtcBridgeInfo:
    hwnd: int
    title: str
    port: str
    controls: UtcControls
    baud: int = 0


def find_utc_windows() -> list[tuple[int, str]]:
    """查找可见的 UTC SET.exe V4.0 主窗口。"""
    out = []
    for hwnd, title in _list_windows():
        if ("串口调试工具" in title and
                ("V4" in title or "fytoo" in title.lower())):
            out.append((hwnd, title))
    return out


class UtcBridge:
    """一个 UTC SET.exe 窗口的桥接句柄。"""

    def __init__(self, hwnd: int | None = None, *, require_open: bool = True):
        _require_win32()
        if hwnd is None:
            if require_open:
                info = find_open_bridge()
                if info is None:
                    if find_utc_windows():
                        raise UtcBridgeError("UTC SET 软件已打开，但它的串口还没有打开；"
                                             "请先在 UTC 软件「串口调试工具」点「打开串口」")
                    raise UtcBridgeError("没有找到 UTC SET 软件窗口（UTC SET.exe）")
                hwnd = info.hwnd
            else:
                wins = find_utc_windows()
                if not wins:
                    raise UtcBridgeError("没有找到 UTC SET 软件窗口（UTC SET.exe）")
                hwnd = wins[0][0]
        self.hwnd = int(hwnd)
        self.controls = self._resolve_controls()

    def _resolve_controls(self) -> UtcControls:
        if not _user32.IsWindow(self.hwnd):
            raise UtcBridgeError("UTC SET 软件窗口已关闭")
        ch = _child_handles(self.hwnd)

        def pick(cid: int, expected: str = "") -> int:
            hs = ch.get(cid) or []
            if expected:
                for h in hs:
                    if expected in _class_name(h):
                        return h
            return hs[0] if hs else 0

        c = UtcControls(
            main=self.hwnd,
            memo=pick(CID_MEMO, "TMemo"),
            send_edit=pick(CID_SEND_EDIT, "TEdit"),
            send_btn=pick(CID_SEND_BTN, "TButton"),
            port_btn=pick(CID_PORT_BTN, "TButton"),
            hex_send=pick(CID_HEX_SEND, "TCheckBox"),
            hex_show=pick(CID_HEX_SHOW, "TCheckBox"),
            auto_send=pick(CID_AUTO_SEND, "TCheckBox"),
            newline=pick(CID_NEWLINE, "TCheckBox"),
            port_combo=pick(CID_PORT_COMBO, "TComboBox"),
            baud_combo=pick(CID_BAUD_COMBO, "TComboBox"),
            clear_btn=pick(CID_CLEAR_BTN, "TButton"),
            page=pick(CID_PAGE, "TPageControl"),
            serial_tab=pick(CID_SERIAL_TAB, "TTabSheet"),
        )
        missing = [name for name in
                   ("memo", "send_edit", "send_btn", "port_btn", "hex_send",
                    "hex_show", "auto_send", "newline") if not getattr(c, name)]
        if missing:
            raise UtcBridgeError("UTC SET 控件结构不匹配，缺少：" + ", ".join(missing))
        return c

    # ---- 状态 ----
    def window_alive(self) -> bool:
        return bool(_user32 and _user32.IsWindow(self.hwnd))

    def port_button_text(self) -> str:
        return _window_text(self.controls.port_btn, 64).strip()

    def port_open(self) -> bool:
        txt = self.port_button_text()
        return ("关闭" in txt) or ("close" in txt.lower())

    def port_name(self) -> str:
        txt = _combo_text(self.controls.port_combo).strip()
        return txt or "UTC SET"

    def baud(self) -> int:
        txt = _combo_text(self.controls.baud_combo).strip()
        m = re.search(r"\d+", txt)
        try:
            return int(m.group(0)) if m else 0
        except ValueError:
            return 0

    def _check(self, hwnd: int) -> int | None:
        if not hwnd:
            return None
        v = _send(hwnd, BM_GETCHECK, timeout=400)
        return None if v is None else int(v)

    def _ensure_check(self, hwnd: int, want: bool, name: str) -> None:
        if not hwnd:
            return
        cur = self._check(hwnd)
        if cur is None:
            raise UtcBridgeError(f"读取 UTC 控件 {name} 状态失败")
        if bool(cur) != bool(want):
            if _send(hwnd, BM_CLICK, timeout=600) is None:
                raise UtcBridgeError(f"切换 UTC 控件 {name} 失败")
            # BM_CLICK 同步执行；再查一次
            cur2 = self._check(hwnd)
            if cur2 is not None and bool(cur2) != bool(want):
                # 部分 VCL 控件需要 PostMessage 再等一会
                _user32.PostMessageW(int(hwnd), BM_CLICK, 0, 0)
                time.sleep(0.08)
                cur3 = self._check(hwnd)
                if cur3 is not None and bool(cur3) != bool(want):
                    raise UtcBridgeError(f"切换 UTC 控件 {name} 失败")

    def prepare(self) -> None:
        """保证桥接收发所需的 UTC 软件状态：HEX显示/HEX发送开，定时/新行关。"""
        c = self.controls
        self._ensure_check(c.hex_show, True, "HEX显示")
        self._ensure_check(c.hex_send, True, "HEX发送")
        self._ensure_check(c.auto_send, False, "定时发送")
        self._ensure_check(c.newline, False, "发送新行")

    def hex_display_on(self) -> bool:
        return bool(self._check(self.controls.hex_show))

    def memo_text(self) -> str:
        return _window_text(self.controls.memo)

    # ---- 发送 ----
    def send_bytes(self, payload: bytes) -> None:
        """把字节转成 HEX 写到 UTC 的发送输入框并点击「发送」。"""
        if not payload:
            return
        if not self.window_alive():
            raise UtcBridgeError("UTC SET 软件窗口已关闭")
        if not self.port_open():
            raise UtcBridgeError("UTC 软件串口已关闭")
        self.prepare()
        text = payload.hex(" ").upper()
        c = self.controls
        # 确保发送输入框里的内容确实是我们这一帧；若被用户改了/被 MaxLength 截断，报错而不是发错数据
        if not _set_text(c.send_edit, text):
            raise UtcBridgeError("写入 UTC 软件发送框失败")
        back = _window_text(c.send_edit, len(text) + 64)
        if back.strip() != text:
            raise UtcBridgeError(
                f"UTC 软件发送框内容校验失败（可能要发送 {len(payload)} 字节过长）")
        if _send(c.send_btn, BM_CLICK, timeout=1200) is None:
            # 发送按钮处理超时；为免重复发送，立即报错
            raise UtcBridgeError("UTC 软件「发送」按钮无响应")
        time.sleep(0.02)


def find_open_bridge() -> UtcBridgeInfo | None:
    """找已打开串口的 UTC SET 窗口；没有就返回 None。"""
    if _user32 is None:
        return None
    for hwnd, title in find_utc_windows():
        try:
            b = UtcBridge(hwnd, require_open=False)
            if b.port_open():
                return UtcBridgeInfo(hwnd=hwnd, title=title,
                                     port=b.port_name(), controls=b.controls,
                                     baud=b.baud())
        except UtcBridgeError:
            continue
    return None


def utc_window_info() -> dict | None:
    """诊断用：第一个 UTC SET 窗口当前状态（不抛异常）。"""
    wins = find_utc_windows()
    if not wins or _user32 is None:
        return None
    hwnd, title = wins[0]
    try:
        b = UtcBridge(hwnd, require_open=False)
        return {"hwnd": hwnd, "title": title, "port": b.port_name(),
                "open": b.port_open(), "button": b.port_button_text()}
    except Exception as e:                    # noqa: BLE001
        return {"hwnd": hwnd, "title": title, "error": str(e)}


_HEX_RE = re.compile(r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{2}(?![0-9A-Fa-f])")


def hex_text_to_bytes(text: str) -> bytes:
    """从 UTC TMemo 的 HEX 文本（空格分隔）还原字节流。"""
    return bytes(int(m.group(0), 16) for m in _HEX_RE.finditer(text))


class MemoTextTracker:
    """跟踪 UTC 接收显示框的增量变化，只返回新增字节。

    · 首次 seed() 把当前已有内容当作历史，不重放；
    · UTC 正常时只会向后追加 "XX " 文本，按增量解析；
    · 用户点了「清除窗口」导致文本不再以旧文本开头时，视作新一段全部返回。
    """

    def __init__(self) -> None:
        self._seen = ""
        self._pending = ""

    def seed(self, text: str) -> None:
        self._seen = text
        self._pending = ""

    def update(self, text: str) -> bytes:
        if text == self._seen:
            return b""
        trimmed = False
        if text.startswith(self._seen):
            suffix = text[len(self._seen):]
        else:
            # UTC 的接收显示框到上限后会从头部裁剪旧内容（新文本以旧文本的
            # 后半段开头）。找到“旧文本的后缀 == 新文本的前缀”的最长重叠。
            suffix = None
            max_ov = min(len(self._seen), len(text))
            for k in range(max_ov, 0, -1):
                if self._seen[-k:] == text[:k]:
                    suffix = text[k:]
                    trimmed = True
                    break
            if suffix is None:
                # 文本被清空/重写且无重叠：返回新文本全量
                self._seen = text
                self._pending = ""
                return self._consume_all(text)
        self._seen = text
        combined = ("" if trimmed else self._pending) + suffix
        self._pending = ""
        # 只消费到最后一个空白分隔符为止，防止半个字节 token 被吃掉
        cut = max(combined.rfind(" "), combined.rfind("\n"),
                  combined.rfind("\r"), combined.rfind("\t"))
        if cut < 0:
            self._pending = combined
            return b""
        complete = combined[:cut + 1]
        self._pending = combined[cut + 1:]
        return hex_text_to_bytes(complete)

    @staticmethod
    def _consume_all(text: str) -> bytes:
        cut = max(text.rfind(" "), text.rfind("\n"),
                  text.rfind("\r"), text.rfind("\t"))
        if cut < 0:
            return b""
        return hex_text_to_bytes(text[:cut + 1])
