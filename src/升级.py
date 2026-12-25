"""数据处理工作台 —— 自升级（本地安装包 / GitHub Release）。

升级只替换程序文件（`数据处理工作台.exe` 与 `_internal/`），
运行数据目录（数据库、数据、事件日志、输出、配置）保持原位置、不覆盖不删除。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

APP_EXE = "数据处理工作台.exe"
PROGRAM_ENTRIES = {APP_EXE, "_internal"}
# 升级包里绝不允许覆盖/删除的数据目录与文件
PROTECTED = {"数据库", "数据", "事件日志", "输出", "升级缓存",
             "ai_config.json", "upgrade_config.json", "安装信息.txt"}
GITHUB_API = "https://api.github.com/repos/{repo}/releases/latest"
# 仓库地址写在底层，界面不暴露，避免用户填错或误改
DEFAULT_REPO = "youran1234/data-processing-workbench"

CFG_NAME = "upgrade_config.json"


def load_config(app_dir: Path) -> dict:
    p = Path(app_dir) / CFG_NAME
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def save_config(app_dir: Path, cfg: dict) -> None:
    p = Path(app_dir) / CFG_NAME
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def version_tuple(text: str) -> tuple[int, ...]:
    """把 v1.30 / 1.30 / 1.30 · 2026-12-16 里的版本数字抠出来比较。

    注意只取第一个“点分版本号”，后面的日期不参与比较。
    """
    s = str(text or "")
    m = re.search(r"v?\d+(?:\.\d+)+", s, re.I) or re.search(r"\d+", s)
    if not m:
        return ()
    return tuple(int(n) for n in re.findall(r"\d+", m.group(0))[:4])


def is_newer(remote: str, local: str) -> bool:
    a, b = version_tuple(remote), version_tuple(local)
    if not a:
        return False
    n = max(len(a), len(b))
    a = a + (0,) * (n - len(a))
    b = b + (0,) * (n - len(b))
    return a > b


def fetch_latest_release(repo: str | None = None, timeout: int = 20) -> dict:
    repo = (repo or DEFAULT_REPO).strip().strip("/")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ValueError("仓库名要写成 owner/repo")
    req = urllib.request.Request(
        GITHUB_API.format(repo=repo),
        headers={"Accept": "application/vnd.github+json",
                 "User-Agent": "zhenxian-workbench-updater"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data


def pick_asset(release: dict) -> dict | None:
    """优先安装程序 exe，其次升级 zip，最后任意 exe。"""
    assets = release.get("assets") or []
    for pred in (
        lambda n: n.lower().endswith(".exe") and "安装" in n,
        lambda n: n.lower().endswith(".exe"),
        lambda n: n.lower().endswith(".zip"),
    ):
        for a in assets:
            if pred(a.get("name", "")):
                return a
    return None


def download_file(url: str, dest: Path, progress=None, expected_sha256: str = "",
                  timeout: int = 120) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "zhenxian-workbench-updater"})
    h = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        got = 0
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            out.write(chunk)
            h.update(chunk)
            got += len(chunk)
            if progress:
                progress(got, total)
    if expected_sha256:
        want = expected_sha256.split(":", 1)[-1].lower()
        if h.hexdigest().lower() != want:
            tmp.unlink(missing_ok=True)
            raise ValueError("下载文件 SHA256 校验不通过")
    tmp.replace(dest)
    return dest


def validate_zip(zip_path: Path) -> list[str]:
    """检查升级 zip 只包含程序文件，绝不碰数据目录。返回顶层文件清单。"""
    with zipfile.ZipFile(zip_path) as zf:
        names = zf.namelist()
        roots = {n.split("/", 1)[0] for n in names}
        bad = sorted(roots & PROTECTED)
        if bad:
            raise ValueError("升级包包含受保护的数据路径：" + "、".join(bad))
        unexpected = sorted(r for r in roots
                            if r not in PROGRAM_ENTRIES and not r.endswith(".txt"))
        if unexpected:
            raise ValueError("升级包包含未知路径：" + "、".join(unexpected[:5]))
        return sorted(roots)


def _ps_quote(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def start_upgrade(package: Path, app_dir: Path, pid: int | None = None,
                  restart: bool = True) -> Path:
    """写一个后台 PowerShell 脚本，等当前进程退出后安装/覆盖程序并重启。

    package 可以是安装程序 exe（`--silent <app_dir>`），也可以是只含
    程序文件的 zip。脚本放在临时目录，数据目录不动。
    """
    package = Path(package).resolve()
    app_dir = Path(app_dir).resolve()
    if not package.exists():
        raise FileNotFoundError(package)
    suffix = package.suffix.lower()
    if suffix == ".zip":
        validate_zip(package)
    elif suffix != ".exe":
        raise ValueError("升级包只能是 .exe（安装程序）或 .zip")

    pid = pid or os.getpid()
    app_dir.mkdir(parents=True, exist_ok=True)
    cache = app_dir / "升级缓存"
    cache.mkdir(exist_ok=True)
    dst = cache / package.name
    if package.resolve() != dst.resolve():
        shutil.copy2(package, dst)
    exe = app_dir / APP_EXE

    fd, script_name = tempfile.mkstemp(prefix="zhenxian_upgrade_", suffix=".ps1")
    os.close(fd)
    script = Path(script_name)
    lines = [
        "$ErrorActionPreference = 'SilentlyContinue'",
        f"$oldPid = {int(pid)}",
        "try { Wait-Process -Id $oldPid -Timeout 90 -ErrorAction SilentlyContinue } catch {}",
        "Start-Sleep -Milliseconds 600",
        f"$target = {_ps_quote(str(app_dir))}",
        f"$exe = Join-Path $target {_ps_quote(APP_EXE)}",
    ]
    if suffix == ".exe":
        lines += [
            f"$installer = {_ps_quote(str(dst))}",
            "Start-Process -FilePath $installer -ArgumentList @('--silent', $target) -Wait",
        ]
    else:
        stage = tempfile.mkdtemp(prefix="zhenxian_stage_")
        with zipfile.ZipFile(dst) as zf:
            for info in zf.infolist():
                top = info.filename.split("/", 1)[0]
                if top not in PROGRAM_ENTRIES:
                    continue
                zf.extract(info, stage)
        lines += [
            f"$stage = {_ps_quote(stage)}",
            "Copy-Item -LiteralPath (Join-Path $stage '*') -Destination $target -Recurse -Force",
            "Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue",
        ]
    if restart:
        lines += [
            "if (Test-Path -LiteralPath $exe) {",
            "    Start-Process -FilePath $exe -WorkingDirectory $target",
            "}",
        ]
    lines += [
        "Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue",
    ]
    # PowerShell 5.1 要 UTF-8 BOM 才能正确读中文路径
    script.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8-sig")

    flags = 0x08000000  # CREATE_NO_WINDOW
    subprocess = __import__("subprocess")
    subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        creationflags=flags, close_fds=True)
    return script


def extract_update_zip_info(zip_path: Path) -> None:
    """占位：保持接口清晰，后续如需读版本说明可扩展。"""
    return None
