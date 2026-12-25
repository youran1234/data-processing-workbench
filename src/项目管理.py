# -*- coding: utf-8 -*-
"""项目管理（v1.40）：多项目工作区。

每个项目有自己的目录，目录下固定包含：
    数据库/振弦库.db   —— 该项目的 SQLite 数据库（打开项目时自动建库）
    数据/              —— 该项目实时采集保存的 CSV

默认项目兼容旧版本：直接使用程序根目录 APP_DIR 作为项目目录，
它的 数据库/ 与 数据/ 保持原样，升级不丢历史数据。
新建项目位于 APP_DIR/项目/<项目名>/。
项目注册表保存在 APP_DIR/配置/项目列表.json。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import uuid
from pathlib import Path

import 振弦数据库 as db

DEFAULT_ID = "default"
DEFAULT_NAME = "默认项目"
PROJECTS_DIR_NAME = "项目"
REGISTRY_SUBDIR = Path("配置")
REGISTRY_FILE = "项目列表.json"
DB_NAME = "振弦库.db"
DATA_DIR_NAME = "数据"
DB_DIR_NAME = "数据库"

_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _now() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _safe_dir_name(name: str) -> str:
    s = _BAD_CHARS.sub("_", str(name or "").strip())
    s = s.strip(" .")
    s = re.sub(r"\s+", " ", s)
    if len(s) > 60:
        s = s[:60].rstrip(" .")
    return s or "项目"


def project_path(app_dir: Path | str, record: dict) -> Path:
    """项目记录 → 绝对目录；默认项目（dir 为空）就是 APP_DIR。"""
    app = Path(app_dir).resolve()
    rel = str(record.get("dir") or "").strip()
    if not rel:
        return app
    p = Path(rel)
    return p if p.is_absolute() else (app / p)


def project_db_path(root: Path | str) -> Path:
    return Path(root) / DB_DIR_NAME / DB_NAME


def project_data_dir(root: Path | str) -> Path:
    return Path(root) / DATA_DIR_NAME


def ensure_project_dirs(root: Path | str, create_db: bool = True) -> Path:
    root = Path(root)
    (root / DB_DIR_NAME).mkdir(parents=True, exist_ok=True)
    (root / DATA_DIR_NAME).mkdir(parents=True, exist_ok=True)
    if create_db:
        conn = db.connect(project_db_path(root))
        conn.close()
    return root


class ProjectStore:
    """项目列表的读写与持久化（JSON 文件，原子替换）。"""

    def __init__(self, app_dir: Path | str):
        self.app_dir = Path(app_dir).resolve()
        self.reg_path = self.app_dir / REGISTRY_SUBDIR / REGISTRY_FILE
        self.projects: list[dict] = []
        self.active_id: str = DEFAULT_ID
        self._load()

    # ---------------- 持久化
    def _default_record(self) -> dict:
        return {"id": DEFAULT_ID, "name": DEFAULT_NAME, "dir": "", "created": _now()}

    def _load(self) -> None:
        projects: list[dict] = []
        active = DEFAULT_ID
        try:
            if self.reg_path.is_file():
                data = json.loads(self.reg_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    active = str(data.get("active") or DEFAULT_ID)
                    for item in data.get("projects") or []:
                        if not isinstance(item, dict):
                            continue
                        pid = str(item.get("id") or "").strip()
                        name = str(item.get("name") or "").strip()
                        if not pid or not name:
                            continue
                        projects.append({
                            "id": pid, "name": name,
                            "dir": str(item.get("dir") or "").strip(),
                            "created": str(item.get("created") or _now()),
                        })
        except Exception:
            projects, active = [], DEFAULT_ID
        if not any(p["id"] == DEFAULT_ID for p in projects):
            projects.insert(0, self._default_record())
        # 按注册顺序保留；过滤重复 id
        seen = set()
        uniq = []
        for p in projects:
            if p["id"] in seen:
                continue
            seen.add(p["id"])
            uniq.append(p)
        self.projects = uniq
        if not any(p["id"] == active for p in self.projects):
            active = DEFAULT_ID
        self.active_id = active

    def save(self) -> None:
        self.reg_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "active": self.active_id,
                   "projects": self.projects}
        tmp = self.reg_path.with_suffix(self.reg_path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(self.reg_path)

    # ---------------- 查询
    def get(self, pid: str) -> dict | None:
        for p in self.projects:
            if p["id"] == pid:
                return p
        return None

    def active_project(self) -> dict:
        rec = self.get(self.active_id)
        if rec is None:
            rec = self.projects[0] if self.projects else self._default_record()
            if not self.projects:
                self.projects = [rec]
            self.active_id = rec["id"]
        return rec

    def path_of(self, record: dict) -> Path:
        return project_path(self.app_dir, record)

    def active_path(self) -> Path:
        return self.path_of(self.active_project())

    def active_db_path(self) -> Path:
        return project_db_path(self.active_path())

    def active_data_dir(self) -> Path:
        return project_data_dir(self.active_path())

    # ---------------- 修改
    def create(self, name: str) -> dict:
        """新建项目：建目录、建空数据库，追加到注册表并保存。"""
        raw = str(name or "").strip()
        if not raw:
            raise ValueError("项目名称不能为空")
        if len(raw) > 60:
            raise ValueError("项目名称最长 60 个字符")
        safe = _safe_dir_name(raw)
        if any(p["name"].strip().lower() == raw.lower() for p in self.projects):
            raise ValueError(f"项目「{raw}」已存在")
        base = self.app_dir / PROJECTS_DIR_NAME
        base.mkdir(parents=True, exist_ok=True)
        folder = base / safe
        if folder.exists() and any(folder.iterdir()):
            i = 2
            while (base / f"{safe}_{i}").exists():
                i += 1
            folder = base / f"{safe}_{i}"
        folder.mkdir(parents=True, exist_ok=True)
        ensure_project_dirs(folder)
        rec = {
            "id": uuid.uuid4().hex[:10],
            "name": raw,
            "dir": folder.relative_to(self.app_dir).as_posix(),
            "created": _now(),
        }
        self.projects.append(rec)
        try:
            self.save()
        except Exception:
            # 注册失败时回滚刚记录的项目（目录保留也无害）
            self.projects.pop()
            raise
        return rec

    def set_active(self, pid: str) -> dict:
        rec = self.get(pid)
        if rec is None:
            raise ValueError(f"项目不存在：{pid}")
        self.active_id = pid
        self.save()
        return rec

    def rename(self, pid: str, name: str) -> dict:
        """只改项目显示名称，不改目录、数据库路径与项目 id。"""
        rec = self.get(pid)
        if rec is None:
            raise ValueError(f"项目不存在：{pid}")
        raw = str(name or "").strip()
        if not raw:
            raise ValueError("项目名称不能为空")
        if len(raw) > 60:
            raise ValueError("项目名称最长 60 个字符")
        if any(p["id"] != pid and p["name"].strip().lower() == raw.lower()
               for p in self.projects):
            raise ValueError(f"项目「{raw}」已存在")
        rec["name"] = raw
        self.save()
        return rec

    def remove(self, pid: str) -> dict:
        """只从列表移除记录，不删除项目目录与数据（防误删）。"""
        if pid == DEFAULT_ID:
            raise ValueError("默认项目不能移除")
        rec = self.get(pid)
        if rec is None:
            raise ValueError(f"项目不存在：{pid}")
        self.projects.remove(rec)
        if self.active_id == pid:
            self.active_id = DEFAULT_ID
        self.save()
        return rec
