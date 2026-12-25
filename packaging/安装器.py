"""数据处理工作台 安装程序（tkinter 向导）。

打包：
    pyinstaller --onefile --noconsole --add-data "_payload.zip;." --name 数据处理工作台_setup_v1.8 安装器.py

做的事：
    欢迎页选目录 → 解压程序 → 建桌面/开始菜单快捷方式 → 写「应用和功能」卸载项 → 可选立即运行
卸载：安装目录里的 数据处理工作台.exe --uninstall，或在「应用和功能」里点卸载。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import zipfile
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

APP_NAME = "数据处理工作台"
APP_VERSION = "1.47"
APP_EXE = "数据处理工作台.exe"
PAYLOAD = "_payload.zip"
UNINSTALL_KEY = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_NAME}"


def res_path(name: str) -> Path:
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / name


def default_dir() -> Path:
    """默认装在 D 盘（用户习惯），没有 D 盘就落到 %LOCALAPPDATA%。"""
    for letter in ("D", "E", "C"):
        drive = Path(f"{letter}:/")
        if drive.exists():
            return drive / APP_NAME
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / APP_NAME


def human(n: float) -> str:
    return f"{n / 1024 / 1024:.1f} MB"


# ------------------------------------------------------------------ 安装动作
def _make_shortcut(lnk: Path, target: Path, workdir: Path) -> None:
    lnk.parent.mkdir(parents=True, exist_ok=True)
    ps = (
        "$ws = New-Object -ComObject WScript.Shell;"
        f"$s = $ws.CreateShortcut('{lnk}');"
        f"$s.TargetPath = '{target}';"
        f"$s.WorkingDirectory = '{workdir}';"
        f"$s.IconLocation = '{target},0';"
        f"$s.Description = '{APP_NAME} —— 实时监测 / 分析 / 数据库 / 阿里云采集';"
        "$s.Save()"
    )
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                   creationflags=0x08000000, check=False)


def _write_registry(target: Path, size_kb: int) -> bool:
    """登记到「设置 → 应用」。权限受限时不算安装失败，只跳过卸载登记。"""
    import winreg
    exe = target / APP_EXE
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as k:
            winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, f"{APP_NAME} {APP_VERSION}")
            winreg.SetValueEx(k, "DisplayVersion", 0, winreg.REG_SZ, APP_VERSION)
            winreg.SetValueEx(k, "Publisher", 0, winreg.REG_SZ, "自用工具")
            winreg.SetValueEx(k, "InstallLocation", 0, winreg.REG_SZ, str(target))
            winreg.SetValueEx(k, "DisplayIcon", 0, winreg.REG_SZ, f"{exe},0")
            winreg.SetValueEx(k, "UninstallString", 0, winreg.REG_SZ, f'"{exe}" --uninstall')
            winreg.SetValueEx(k, "QuietUninstallString", 0, winreg.REG_SZ, f'"{exe}" --uninstall')
            winreg.SetValueEx(k, "NoModify", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(k, "NoRepair", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(k, "EstimatedSize", 0, winreg.REG_DWORD, size_kb)
        return True
    except OSError:
        return False


class Setup(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(f"{APP_NAME} 安装程序  v{APP_VERSION}")
        self.geometry("720x470")
        self.minsize(680, 440)
        self.configure(bg="#FFFFFF")
        try:
            self.iconbitmap(default=str(res_path("icon.ico")))
        except Exception:
            pass

        style = ttk.Style(self)
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 16, "bold"))
        style.configure("Sub.TLabel", font=("Microsoft YaHei UI", 9), foreground="#666666")
        style.configure("Body.TLabel", font=("Microsoft YaHei UI", 10))
        style.configure("Go.TButton", font=("Microsoft YaHei UI", 10, "bold"))

        self.var_dir = tk.StringVar(value=str(default_dir()))
        self.var_desktop = tk.BooleanVar(value=True)
        self.var_startmenu = tk.BooleanVar(value=True)
        self.var_run = tk.BooleanVar(value=True)
        self.var_status = tk.StringVar(value="准备就绪")

        self.page_welcome = self._build_welcome()
        self.page_progress = self._build_progress()
        self.page_done = self._build_done()
        self.page_welcome.pack(fill="both", expand=True)

    # ---------------- 页面
    def _build_welcome(self) -> ttk.Frame:
        f = ttk.Frame(self, padding=(28, 22, 28, 18))
        ttk.Label(f, text=f"安装 {APP_NAME}", style="Title.TLabel").pack(anchor="w")
        ttk.Label(f, text=f"版本 {APP_VERSION} · 实时监测 / 分析 / 数据库 / 阿里云采集",
                  style="Sub.TLabel").pack(anchor="w", pady=(2, 14))

        box = ttk.LabelFrame(f, text=" 安装位置 ", padding=12)
        box.pack(fill="x")
        row = ttk.Frame(box)
        row.pack(fill="x")
        ttk.Entry(row, textvariable=self.var_dir).pack(side="left", fill="x", expand=True)
        ttk.Button(row, text="浏览…", command=self.pick_dir).pack(side="left", padx=(8, 0))
        ttk.Label(box, text="程序（含运行库）约占 105 MB，数据库和采集数据都放在这个目录里。",
                  style="Sub.TLabel").pack(anchor="w", pady=(6, 0))

        box2 = ttk.LabelFrame(f, text=" 选项 ", padding=12)
        box2.pack(fill="x", pady=(12, 0))
        ttk.Checkbutton(box2, text="创建桌面快捷方式", variable=self.var_desktop).pack(anchor="w")
        ttk.Checkbutton(box2, text="创建开始菜单项", variable=self.var_startmenu).pack(anchor="w")
        ttk.Checkbutton(box2, text="安装完成后立即运行", variable=self.var_run).pack(anchor="w")

        ttk.Label(f, text="安装后可在「设置 → 应用」里卸载；数据库不会被删除。",
                  style="Sub.TLabel").pack(anchor="w", pady=(12, 0))

        btns = ttk.Frame(f)
        btns.pack(side="bottom", fill="x", pady=(16, 0))
        ttk.Button(btns, text="退出", command=self.destroy).pack(side="right")
        self.btn_install = ttk.Button(btns, text="安装", style="Go.TButton", command=self.start)
        self.btn_install.pack(side="right", padx=(0, 8))
        return f

    def _build_progress(self) -> ttk.Frame:
        f = ttk.Frame(self, padding=(28, 22, 28, 18))
        ttk.Label(f, text="正在安装…", style="Title.TLabel").pack(anchor="w")
        self.pb = ttk.Progressbar(f, mode="determinate", maximum=100)
        self.pb.pack(fill="x", pady=(18, 6))
        ttk.Label(f, textvariable=self.var_status, style="Body.TLabel").pack(anchor="w")
        self.txt = tk.Text(f, height=9, wrap="word", relief="flat", bg="#F7F7F7",
                           font=("Consolas", 9))
        self.txt.pack(fill="both", expand=True, pady=(10, 0))
        return f

    def _build_done(self) -> ttk.Frame:
        f = ttk.Frame(self, padding=(28, 22, 28, 18))
        ttk.Label(f, text="安装完成", style="Title.TLabel").pack(anchor="w")
        self.lbl_done = ttk.Label(f, text="", style="Body.TLabel", wraplength=640,
                                  justify="left")
        self.lbl_done.pack(anchor="w", pady=(10, 0))
        ttk.Label(f, text="以后从桌面快捷方式启动即可；数据目录就是这个安装目录。",
                  style="Sub.TLabel").pack(anchor="w", pady=(10, 0))
        btns = ttk.Frame(f)
        btns.pack(side="bottom", fill="x", pady=(16, 0))
        ttk.Button(btns, text="关闭", command=self.destroy).pack(side="right")
        ttk.Button(btns, text="打开安装目录", command=self.open_dir).pack(side="right", padx=(0, 8))
        ttk.Button(btns, text="立即运行", style="Go.TButton",
                   command=self.run_app).pack(side="right", padx=(0, 8))
        return f

    # ---------------- 交互
    def pick_dir(self) -> None:
        d = filedialog.askdirectory(title="选择安装位置",
                                    initialdir=str(Path(self.var_dir.get()).parent))
        if d:
            self.var_dir.set(str(Path(d) / APP_NAME))

    def log(self, text: str) -> None:
        self.txt.insert("end", text + "\n")
        self.txt.see("end")
        self.update_idletasks()

    def start(self) -> None:
        target = Path(self.var_dir.get())
        try:
            target.mkdir(parents=True, exist_ok=True)
            probe = target / ".write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError as exc:
            messagebox.showerror("这个目录不能用", f"{target}\n\n{exc}")
            return
        if (target / APP_EXE).exists():
            if not messagebox.askyesno("已经装过",
                                       f"{target} 里已经有 {APP_NAME}。\n覆盖安装（保留数据库）吗？"):
                return
        self.page_welcome.pack_forget()
        self.page_progress.pack(fill="both", expand=True)
        threading.Thread(target=self._install, args=(target,), daemon=True).start()

    def _install(self, target: Path) -> None:
        try:
            payload = res_path(PAYLOAD)
            if not payload.exists():
                raise FileNotFoundError(f"安装包里缺少 {PAYLOAD}")
            with zipfile.ZipFile(payload) as zf:
                members = zf.infolist()
                total = len(members) or 1
                self._ui(lambda: self.var_status.set(f"正在解压程序文件（{total} 个）…"))
                for i, m in enumerate(members, start=1):
                    zf.extract(m, target)
                    if i % 25 == 0 or i == total:
                        pct = int(i * 100 / total)
                        self._ui(lambda p=pct: self.pb.configure(value=p))
                self.log(f"已解压 {total} 个文件到 {target}")

            (target / "安装信息.txt").write_text(
                f"{APP_NAME} {APP_VERSION}\n安装时间：{dt.datetime.now():%Y-%m-%d %H:%M:%S}\n"
                f"安装位置：{target}\n", encoding="utf-8")

            exe = target / APP_EXE
            if self.var_desktop.get():
                self._ui(lambda: self.var_status.set("正在创建桌面快捷方式…"))
                _make_shortcut(Path(os.path.expanduser("~")) / "Desktop" / f"{APP_NAME}.lnk",
                               exe, target)
                self.log("桌面快捷方式已创建")
            if self.var_startmenu.get():
                self._ui(lambda: self.var_status.set("正在创建开始菜单项…"))
                start = (Path(os.environ.get("APPDATA", ""))
                         / "Microsoft/Windows/Start Menu/Programs")
                _make_shortcut(start / f"{APP_NAME}.lnk", exe, target)
                self.log("开始菜单项已创建")

            size_kb = int(sum(p.stat().st_size for p in target.rglob("*") if p.is_file()) / 1024)
            if _write_registry(target, size_kb):
                self.log("已登记到「设置 → 应用」（可从这里卸载）")
            else:
                self.log("跳过卸载登记（当前账号无注册表权限，不影响使用）")
            self._ui(lambda: self.pb.configure(value=100))
            self._ui(lambda: self.finish(target))
        except Exception as exc:
            err = f"{exc}\n\n{traceback.format_exc()}"
            self._ui(lambda: messagebox.showerror("安装失败", err))
            self._ui(lambda: self.var_status.set("安装失败"))
            self.log(err)

    def _ui(self, fn) -> None:
        self.after(0, fn)

    def finish(self, target: Path) -> None:
        self.page_progress.pack_forget()
        self.page_done.pack(fill="both", expand=True)
        self.lbl_done.configure(text=f"已安装到：{target}\n"
                                     f"数据库文件：{target / '数据库' / '振弦库.db'}")
        self._target = target
        if self.var_run.get():
            self.after(400, self.run_app)

    def open_dir(self) -> None:
        os.startfile(str(getattr(self, "_target", Path(self.var_dir.get()))))

    def run_app(self) -> None:
        target = getattr(self, "_target", Path(self.var_dir.get()))
        exe = target / APP_EXE
        if exe.exists():
            subprocess.Popen([str(exe)], cwd=str(target))
        self.destroy()


def silent_install(target: Path) -> int:
    """无人值守：命令行 --silent <目录>。"""
    payload = res_path(PAYLOAD)
    target.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(payload) as zf:
            for m in zf.infolist():
                if m.is_dir():
                    continue
                top = m.filename.replace("\\", "/").split("/", 1)[0]
                if top in {"数据库", "数据", "事件日志", "输出", "升级缓存"}:
                    continue            # 升级时绝不覆盖数据目录
                zf.extract(m, target)
        _make_shortcut(Path(os.path.expanduser("~")) / "Desktop" / f"{APP_NAME}.lnk",
                       target / APP_EXE, target)
        start = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs"
        _make_shortcut(start / f"{APP_NAME}.lnk", target / APP_EXE, target)
        size_kb = int(sum(p.stat().st_size for p in target.rglob("*") if p.is_file()) / 1024)
        _write_registry(target, size_kb)
    except Exception:
        with open(target / "安装器错误.log", "a", encoding="utf-8") as fh:
            fh.write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} target={target}\n")
            fh.write(traceback.format_exc() + "\n")
        raise
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--silent":
        try:
            raise SystemExit(silent_install(Path(sys.argv[2])))
        except Exception:
            msg = traceback.format_exc()
            if sys.stderr is not None:
                sys.stderr.write(msg)
            try:
                target = Path(sys.argv[2])
                target.mkdir(parents=True, exist_ok=True)
                with open(target / "安装器错误.log", "a", encoding="utf-8") as fh:
                    fh.write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} silent fatal\n")
                    fh.write(msg + "\n")
            except Exception:
                pass
            raise
    Setup().mainloop()
