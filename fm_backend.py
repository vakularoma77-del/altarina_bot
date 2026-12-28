"""Двухпанельный файловый менеджер (Local + Altare U3 via u3cli)."""

from __future__ import annotations

import base64
import grp
import hashlib
import hmac
import json
import mimetypes
import os
import pwd
import re
import secrets
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path

U3CLI_PYTHON = "/usr/bin/python3"
U3CLI_SCRIPT = "/root/.local/bin/u3cli"
U3_CACHE_TTL_SECONDS = 3.0

UPLOAD_STAGING_DIR = "/tmp/fm_uploads"
UPLOAD_CHUNK_SIZE = 96 * 1024  # 96 KiB < 128k nginx client_max_body_size
UPLOAD_MAX_BYTES = 100 * 1024 * 1024  # 100 MiB per file (disk quota safety)
UPLOAD_TTL_SECONDS = 3600

MAX_TEXT_READ_BYTES = 512 * 1024  # 512 KiB
MAX_IMAGE_READ_BYTES = 1536 * 1024  # 1.5 MiB
MAX_ARCHIVE_LIST_ENTRIES = 500
MAX_ARCHIVE_EXTRACT_BYTES = 512 * 1024 * 1024  # 512 MiB

ARCHIVE_EXTENSIONS = (
    ".tar.gz",
    ".tgz",
    ".tar.bz2",
    ".tbz2",
    ".tar.xz",
    ".txz",
    ".tar",
    ".zip",
)

IMAGE_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".ico",
    ".svg",
}

PROTECTED_LOCAL_DELETE = {"/", "/root", "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/sbin", "/sys", "/usr", "/var"}
VALID_UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{24}$")


class FMError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _validate_fs(fs: str) -> str:
    fs_clean = (fs or "").strip().lower()
    if fs_clean not in ("local", "u3"):
        raise FMError(f"Неизвестный тип хранилища: {fs}", 400)
    return fs_clean


def _validate_single_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not cleaned or cleaned in (".", ".."):
        raise FMError("Недопустимое имя", 400)
    if "/" in cleaned or "\\" in cleaned or "\x00" in cleaned:
        raise FMError("Имя не должно содержать слеши или нулевые символы", 400)
    if len(cleaned) > 255:
        raise FMError("Имя слишком длинное (макс. 255 символов)", 400)
    return cleaned


def _norm_local(raw_path: str) -> str:
    if raw_path is None or "\x00" in str(raw_path):
        raise FMError("Некорректный локальный путь", 400)
    p = str(raw_path).strip() or "/root"
    if not p.startswith("/"):
        p = os.path.join("/root", p)
    return os.path.normpath(p)


def _norm_u3(raw_path: str, is_dir: bool | None = None) -> str:
    if raw_path is None or "\x00" in str(raw_path):
        raise FMError("Некорректный путь U3", 400)
    p = str(raw_path).strip()
    if p.startswith("u3:"):
        p = p[3:]
    p = p.replace("\\", "/").lstrip("/")
    while "//" in p:
        p = p.replace("//", "/")
    parts = [part for part in p.split("/") if part != ""]
    if any(part in (".", "..") for part in parts):
        raise FMError("Недопустимые сегменты '.' или '..' в пути U3", 400)
    joined = "/".join(parts)
    if not joined:
        return ""
    if is_dir is True:
        return joined + "/"
    if is_dir is False:
        return joined
    if p.endswith("/"):
        return joined + "/"
    return joined


def _local_parent(path: str) -> str | None:
    norm = os.path.normpath(path)
    if norm == "/":
        return None
    parent = os.path.dirname(norm)
    return parent or "/"


def _u3_parent(prefix: str) -> str | None:
    p = prefix.strip("/")
    if not p:
        return None
    if "/" not in p:
        return ""
    return p.rsplit("/", 1)[0] + "/"


def _is_archive_name(name: str) -> bool:
    low = name.lower()
    return any(low.endswith(ext) for ext in ARCHIVE_EXTENSIONS)


def _is_image_name(name: str) -> bool:
    return Path(name).suffix.lower() in IMAGE_EXTENSIONS


def _is_probably_binary(sample: bytes) -> bool:
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    try:
        sample.decode("utf-8")
        return False
    except UnicodeDecodeError:
        # Allow a partial multibyte char at the boundary of sample
        for trim in (1, 2, 3):
            if len(sample) > trim:
                try:
                    sample[:-trim].decode("utf-8")
                    return False
                except UnicodeDecodeError:
                    continue
        return True


def _format_mode(mode: int) -> str:
    return stat.filemode(mode)


def _safe_extract_tar(tf: tarfile.TarFile, dest_dir: Path) -> int:
    dest_root = dest_dir.resolve()
    total_size = 0
    safe_members = []
    for member in tf.getmembers():
        if member.issym() or member.islnk() or member.isdev():
            continue
        if member.name.startswith("/") or ".." in Path(member.name).parts:
            raise FMError(f"Небезопасный путь в архиве: {member.name}", 400)
        target = (dest_root / member.name).resolve()
        if target != dest_root and dest_root not in target.parents:
            raise FMError(f"Выход за пределы целевой папки: {member.name}", 400)
        total_size += max(0, int(member.size))
        if total_size > MAX_ARCHIVE_EXTRACT_BYTES:
            raise FMError("Распакованный размер превышает лимит 512 МБ", 400)
        safe_members.append(member)
    for member in safe_members:
        tf.extract(member, path=dest_root)
    return len(safe_members)


def _safe_extract_zip(zf: zipfile.ZipFile, dest_dir: Path) -> int:
    dest_root = dest_dir.resolve()
    total_size = 0
    extracted = 0
    for info in zf.infolist():
        name = info.filename
        if name.startswith("/") or ".." in Path(name).parts:
            raise FMError(f"Небезопасный путь в архиве: {name}", 400)
        # Skip symlinks stored inside zip
        unix_mode = (info.external_attr >> 16) & 0o170000
        if unix_mode == 0o120000:
            continue
        target = (dest_root / name).resolve()
        if target != dest_root and dest_root not in target.parents:
            raise FMError(f"Выход за пределы целевой папки: {name}", 400)
        total_size += max(0, int(info.file_size))
        if total_size > MAX_ARCHIVE_EXTRACT_BYTES:
            raise FMError("Распакованный размер превышает лимит 512 МБ", 400)
        if info.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst, length=65536)
            extracted += 1
    return extracted


def _list_archive_local(archive_path: Path) -> dict:
    low = archive_path.name.lower()
    entries = []
    total_count = 0
    total_size = 0
    if low.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                total_count += 1
                total_size += int(info.file_size)
                if len(entries) < MAX_ARCHIVE_LIST_ENTRIES:
                    entries.append({
                        "name": info.filename,
                        "size": int(info.file_size),
                        "is_dir": info.is_dir(),
                    })
    elif any(low.endswith(ext) for ext in (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")):
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf.getmembers():
                total_count += 1
                total_size += int(member.size)
                if len(entries) < MAX_ARCHIVE_LIST_ENTRIES:
                    entries.append({
                        "name": member.name,
                        "size": int(member.size),
                        "is_dir": member.isdir(),
                    })
    else:
        raise FMError("Неподдерживаемый формат архива", 400)
    return {
        "entries": entries,
        "total_count": total_count,
        "total_size": total_size,
        "truncated": total_count > MAX_ARCHIVE_LIST_ENTRIES,
    }


def _extract_archive_local(archive_path: Path, dest_dir: Path) -> int:
    dest_dir.mkdir(parents=True, exist_ok=True)
    low = archive_path.name.lower()
    if low.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            return _safe_extract_zip(zf, dest_dir)
    if any(low.endswith(ext) for ext in (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")):
        with tarfile.open(archive_path, "r:*") as tf:
            return _safe_extract_tar(tf, dest_dir)
    raise FMError("Неподдерживаемый формат архива (zip, tar, tar.gz, tar.bz2, tar.xz)", 400)


def _create_archive_local(source_paths: list[tuple[Path, str]], out_path: Path, fmt: str) -> None:
    fmt = (fmt or "zip").strip().lower()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "zip":
        with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for src, arcname in source_paths:
                if src.is_dir():
                    for p in sorted(src.rglob("*")):
                        rel = p.relative_to(src).as_posix()
                        if p.is_dir():
                            zf.writestr(f"{arcname}/{rel}/", "")
                        elif p.is_file() and not p.is_symlink():
                            zf.write(p, arcname=f"{arcname}/{rel}")
                elif src.is_file():
                    zf.write(src, arcname=arcname)
    elif fmt in ("tar", "tar.gz", "tgz"):
        mode = "w:gz" if fmt in ("tar.gz", "tgz") else "w"
        with tarfile.open(out_path, mode) as tf:
            for src, arcname in source_paths:
                tf.add(src, arcname=arcname, recursive=True)
    else:
        raise FMError(f"Неподдерживаемый формат архива: {fmt}", 400)


class FileManagerBackend:
    """Backend файлового менеджера поверх локальной ФС и U3 через u3cli."""

    def __init__(self, secret_key: bytes | None = None):
        self.secret_key = secret_key or secrets.token_bytes(32)
        self._u3_lock = threading.Lock()
        self._u3_cache: dict = {"ts": 0.0, "items": []}
        self._local_usage_lock = threading.Lock()
        self._local_usage_measure_lock = threading.Lock()
        self._local_usage_cache: dict = {"ts": 0.0, "used_bytes": None, "inodes": None}
        self._local_usage_refreshing = False
        self._uploads_lock = threading.Lock()
        self._uploads: dict[str, dict] = {}
        os.makedirs(UPLOAD_STAGING_DIR, exist_ok=True)
        self._cleanup_stale_uploads()

    # ── u3cli wrapper ─────────────────────────────────────────────
    def _run_u3(self, args: list[str], timeout: float = 120.0) -> subprocess.CompletedProcess:
        if not os.path.exists(U3CLI_SCRIPT):
            raise FMError(f"Не найден {U3CLI_SCRIPT}", 500)
        try:
            proc = subprocess.run(
                [U3CLI_PYTHON, U3CLI_SCRIPT, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise FMError("Превышено время ожидания u3cli", 504)
        except Exception as exc:
            raise FMError(f"Ошибка запуска u3cli: {exc}", 500)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise FMError(f"Ошибка U3: {err}", 502)
        return proc

    def _u3_invalidate(self) -> None:
        with self._u3_lock:
            self._u3_cache = {"ts": 0.0, "items": []}

    def invalidate_local_usage(self) -> None:
        with self._local_usage_lock:
            self._local_usage_cache["ts"] = 0.0

    def _run_container_info_du(self, limit_gb: float) -> tuple[int | None, int | None]:
        with self._local_usage_measure_lock:
            try:
                proc = subprocess.run(
                    [U3CLI_PYTHON, "/root/container_info.py", "--disk-limit", f"{limit_gb:g}G", "--json"],
                    capture_output=True,
                    text=True,
                    timeout=25.0,
                )
                if proc.returncode == 0 and proc.stdout:
                    data = json.loads(proc.stdout)
                    cu = (data.get("storage") or {}).get("container_usage") or {}
                    used = cu.get("used_bytes")
                    inodes = cu.get("inodes")
                    if used is not None and int(used) > 0:
                        with self._local_usage_lock:
                            self._local_usage_cache = {
                                "ts": time.time(),
                                "used_bytes": int(used),
                                "inodes": int(inodes) if inodes is not None else None,
                            }
                        return int(used), (int(inodes) if inodes is not None else None)
            except Exception:
                pass
        with self._local_usage_lock:
            return self._local_usage_cache.get("used_bytes"), self._local_usage_cache.get("inodes")

    def warm_local_usage_async(self, limit_gb: float) -> None:
        with self._local_usage_lock:
            if self._local_usage_refreshing:
                return
            self._local_usage_refreshing = True

        def _worker():
            try:
                self._run_container_info_du(limit_gb)
            finally:
                with self._local_usage_lock:
                    self._local_usage_refreshing = False

        threading.Thread(target=_worker, name="fm-local-usage", daemon=True).start()

    def get_cached_local_usage(self, limit_gb: float, max_age: float = 30.0) -> tuple[int | None, int | None]:
        now = time.time()
        with self._local_usage_lock:
            used = self._local_usage_cache.get("used_bytes")
            inodes = self._local_usage_cache.get("inodes")
            age = now - float(self._local_usage_cache.get("ts") or 0.0)
        if used is None or age >= max_age:
            self.warm_local_usage_async(limit_gb)
        return used, inodes

    def _measure_local_used_bytes(self, limit_gb: float, force: bool = False) -> int | None:
        now = time.time()
        with self._local_usage_lock:
            cached = self._local_usage_cache.get("used_bytes")
            age = now - float(self._local_usage_cache.get("ts") or 0.0)
        if not force and cached is not None:
            if age >= 30.0:
                self.warm_local_usage_async(limit_gb)
            return int(cached)
        used, _ = self._run_container_info_du(limit_gb)
        return used

    def get_usage(self, local_limit_gb: float, u3_limit_gb: float, force: bool = False) -> dict:
        local_limit_bytes = int(round(local_limit_gb * (1024 ** 3)))
        u3_limit_bytes = int(round(u3_limit_gb * (1024 ** 3)))

        local_used = self._measure_local_used_bytes(local_limit_gb, force=force)
        u3_items = self._u3_all_objects(force=force)
        u3_used = sum(int(obj.get("size", 0)) for obj in u3_items)

        return {
            "local": {
                "used_bytes": local_used,
                "limit_bytes": local_limit_bytes,
                "free_bytes": max(0, local_limit_bytes - local_used) if local_used is not None else None,
                "limit_gb": local_limit_gb,
            },
            "u3": {
                "used_bytes": u3_used,
                "limit_bytes": u3_limit_bytes,
                "free_bytes": max(0, u3_limit_bytes - u3_used),
                "limit_gb": u3_limit_gb,
                "count": len(u3_items),
            },
        }

    def _u3_all_objects(self, force: bool = False) -> list[dict]:
        now = time.time()
        with self._u3_lock:
            if not force and self._u3_cache["items"] is not None and (now - self._u3_cache["ts"]) < U3_CACHE_TTL_SECONDS:
                return list(self._u3_cache["items"])
        proc = self._run_u3(["ls", "--json"], timeout=30.0)
        try:
            payload = json.loads(proc.stdout or "{}")
            items = payload.get("items", [])
            if not isinstance(items, list):
                items = []
        except Exception as exc:
            raise FMError(f"Некорректный JSON от u3cli ls --json: {exc}", 502)
        with self._u3_lock:
            self._u3_cache = {"ts": time.time(), "items": items}
        return list(items)

    def _u3_put_file(self, local_file: str | Path, key: str) -> None:
        self._run_u3(["put", str(local_file), key], timeout=300.0)
        self._u3_invalidate()

    def _u3_get_file(self, key: str, local_dest: str | Path) -> None:
        self._run_u3(["get", key, str(local_dest)], timeout=300.0)

    def _u3_rm_key(self, key: str, recursive: bool = False) -> None:
        args = ["rm", key]
        if recursive:
            args.append("--recursive")
        self._run_u3(args, timeout=120.0)
        self._u3_invalidate()

    # ── Listing ───────────────────────────────────────────────────
    def list_entries(self, fs: str, raw_path: str = "", force: bool = False) -> dict:
        fs = _validate_fs(fs)
        if fs == "local":
            path = _norm_local(raw_path or "/root")
            if not os.path.isdir(path):
                raise FMError(f"Директория не найдена: {path}", 404)
            entries = []
            try:
                with os.scandir(path) as it:
                    for entry in it:
                        try:
                            st = entry.stat(follow_symlinks=False)
                            is_link = entry.is_symlink()
                            is_dir = entry.is_dir(follow_symlinks=True) if is_link else stat.S_ISDIR(st.st_mode)
                            size = 0 if is_dir else int(st.st_size)
                            mtime = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                            perms = _format_mode(st.st_mode)
                        except OSError:
                            is_link = False
                            is_dir = False
                            size = 0
                            mtime = ""
                            perms = ""
                        entries.append({
                            "name": entry.name,
                            "path": os.path.join(path, entry.name),
                            "type": "dir" if is_dir else "file",
                            "is_link": is_link,
                            "size": size,
                            "mtime": mtime,
                            "perms": perms,
                            "is_archive": (not is_dir) and _is_archive_name(entry.name),
                            "is_image": (not is_dir) and _is_image_name(entry.name),
                        })
            except PermissionError:
                raise FMError(f"Нет доступа к директории: {path}", 403)
            entries.sort(key=lambda x: (0 if x["type"] == "dir" else 1, x["name"].lower()))
            return {
                "fs": "local",
                "path": path,
                "parent": _local_parent(path),
                "entries": entries,
            }

        # U3 virtual folder listing
        prefix = _norm_u3(raw_path or "", is_dir=True) if (raw_path or "").strip("/") else ""
        items = self._u3_all_objects(force=force)
        dirs: dict[str, dict] = {}
        files: list[dict] = []

        for obj in items:
            key = str(obj.get("key", ""))
            if not key.startswith(prefix):
                continue
            rest = key[len(prefix) :]
            if not rest:
                continue  # folder marker itself
            if "/" in rest:
                dir_name = rest.split("/", 1)[0]
                dir_key = f"{prefix}{dir_name}/"
                entry = dirs.get(dir_key)
                if entry is None:
                    entry = {
                        "name": dir_name,
                        "path": dir_key,
                        "type": "dir",
                        "is_link": False,
                        "size": 0,
                        "mtime": str(obj.get("mtime", "")),
                        "perms": "u3-dir",
                        "is_archive": False,
                        "is_image": False,
                        "count": 0,
                    }
                    dirs[dir_key] = entry
                sub_rest = rest.split("/", 1)[1]
                if sub_rest:
                    entry["size"] += int(obj.get("size", 0))
                    entry["count"] += 1
                m = str(obj.get("mtime", ""))
                if m > entry["mtime"]:
                    entry["mtime"] = m
            else:
                files.append({
                    "name": rest,
                    "path": key,
                    "type": "file",
                    "is_link": False,
                    "size": int(obj.get("size", 0)),
                    "mtime": str(obj.get("mtime", "")),
                    "perms": "u3",
                    "is_archive": _is_archive_name(rest),
                    "is_image": _is_image_name(rest),
                })

        dir_list = sorted(dirs.values(), key=lambda x: x["name"].lower())
        files.sort(key=lambda x: x["name"].lower())
        return {
            "fs": "u3",
            "path": prefix,
            "parent": _u3_parent(prefix),
            "entries": dir_list + files,
        }

    # ── Detailed Info ─────────────────────────────────────────────
    def get_info(self, fs: str, raw_path: str = "", force: bool = False) -> dict:
        fs = _validate_fs(fs)
        if fs == "local":
            path = _norm_local(raw_path or "/root")
            if not os.path.lexists(path):
                raise FMError(f"Не найдено: {path}", 404)
            st = os.lstat(path)
            is_link = stat.S_ISLNK(st.st_mode)
            is_dir = stat.S_ISDIR(st.st_mode)
            is_file = stat.S_ISREG(st.st_mode)
            try:
                owner = pwd.getpwuid(st.st_uid).pw_name
            except KeyError:
                owner = str(st.st_uid)
            try:
                group = grp.getgrgid(st.st_gid).gr_name
            except KeyError:
                group = str(st.st_gid)

            info: dict = {
                "fs": "local",
                "path": path,
                "name": os.path.basename(path) or "/",
                "type": "symlink" if is_link else ("dir" if is_dir else ("file" if is_file else "other")),
                "perms": _format_mode(st.st_mode),
                "mode_octal": oct(stat.S_IMODE(st.st_mode)),
                "owner": owner,
                "group": group,
                "uid": int(st.st_uid),
                "gid": int(st.st_gid),
                "inode": int(st.st_ino),
                "nlink": int(st.st_nlink),
                "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                "atime": datetime.fromtimestamp(st.st_atime).strftime("%Y-%m-%d %H:%M:%S"),
                "ctime": datetime.fromtimestamp(st.st_ctime).strftime("%Y-%m-%d %H:%M:%S"),
            }
            if is_link:
                try:
                    info["link_target"] = os.readlink(path)
                except OSError:
                    pass
                info["size"] = int(st.st_size)
                return info

            if is_dir:
                files_count = 0
                dirs_count = 0
                total_size = 0
                disk_bytes = 0
                truncated = False
                max_walk = 100000
                seen = 0
                for _, dirnames, filenames in os.walk(path, followlinks=False):
                    dirs_count += len(dirnames)
                    seen += len(dirnames) + len(filenames)
                    for fname in filenames:
                        fpath = os.path.join(_, fname)
                        try:
                            fst = os.lstat(fpath)
                            if stat.S_ISREG(fst.st_mode):
                                files_count += 1
                                total_size += int(fst.st_size)
                                disk_bytes += int(getattr(fst, "st_blocks", 0)) * 512
                            elif stat.S_ISLNK(fst.st_mode):
                                files_count += 1
                        except OSError:
                            continue
                    if seen >= max_walk:
                        truncated = True
                        break
                info.update({
                    "size": total_size,
                    "disk_usage_bytes": disk_bytes,
                    "files_count": files_count,
                    "dirs_count": dirs_count,
                    "truncated": truncated,
                })
                return info

            info["size"] = int(st.st_size)
            info["disk_usage_bytes"] = int(getattr(st, "st_blocks", 0)) * 512
            info["mime"] = mimetypes.guess_type(path)[0] or "application/octet-stream"
            if is_file and st.st_size <= 50 * 1024 * 1024:
                h = hashlib.sha256()
                try:
                    with open(path, "rb") as f:
                        for chunk in iter(lambda: f.read(1024 * 1024), b""):
                            h.update(chunk)
                    info["sha256"] = h.hexdigest()
                except OSError:
                    pass
            return info

        # U3 info (root, virtual dir, or single object)
        raw = (raw_path or "").strip()
        is_dir_hint = (raw == "") or raw.endswith("/")
        norm = _norm_u3(raw, is_dir=is_dir_hint)
        items = self._u3_all_objects(force=force)

        if not is_dir_hint:
            match = next((obj for obj in items if obj.get("key") == norm), None)
            if match is None and not force:
                items = self._u3_all_objects(force=True)
                match = next((obj for obj in items if obj.get("key") == norm), None)
            if match is None:
                raise FMError(f"Объект не найден в U3: {norm}", 404)
            return {
                "fs": "u3",
                "path": norm,
                "name": norm.rsplit("/", 1)[-1],
                "type": "file",
                "size": int(match.get("size", 0)),
                "mtime": str(match.get("mtime", "")),
                "etag": str(match.get("etag", "")),
                "mime": mimetypes.guess_type(norm)[0] or "application/octet-stream",
            }

        prefix = norm
        files_count = 0
        subdirs: set[str] = set()
        total_size = 0
        latest = ""
        oldest = ""
        found_any = (prefix == "")
        for obj in items:
            key = str(obj.get("key", ""))
            if not key.startswith(prefix):
                continue
            found_any = True
            rest = key[len(prefix) :]
            if not rest:
                continue  # folder marker
            if "/" in rest:
                subdirs.add(rest.split("/", 1)[0])
                sub_parts = rest.split("/")[:-1]
                for i in range(1, len(sub_parts) + 1):
                    subdirs.add("/".join(sub_parts[:i]))
            if not key.endswith("/"):
                files_count += 1
                total_size += int(obj.get("size", 0))
            m = str(obj.get("mtime", ""))
            if m:
                if not latest or m > latest:
                    latest = m
                if not oldest or m < oldest:
                    oldest = m
        if not found_any:
            raise FMError(f"Папка не найдена в U3: {prefix}", 404)
        return {
            "fs": "u3",
            "path": prefix,
            "name": prefix.rstrip("/").rsplit("/", 1)[-1] if prefix else "/",
            "type": "dir",
            "size": total_size,
            "files_count": files_count,
            "dirs_count": len(subdirs),
            "mtime": latest,
            "oldest_mtime": oldest,
        }

    # ── Disk Usage Map (local + U3) ───────────────────────────────
    def get_disk_map(self, fs: str, raw_path: str = "", top_n: int = 30, force: bool = False) -> dict:
        fs = _validate_fs(fs)
        top_n = max(5, min(100, int(top_n or 30)))

        if fs == "local":
            root_path = _norm_local(raw_path or "/")
            if not os.path.isdir(root_path):
                raise FMError(f"Директория не найдена: {root_path}", 404)
            try:
                root_dev = os.lstat(root_path).st_dev
            except OSError as exc:
                raise FMError(f"Нет доступа к {root_path}: {exc}", 403)

            # Single-pass one-file-system walk (like du -x) accumulating inclusive size per dir
            dir_sizes: dict[str, int] = {root_path: 0}
            dir_files: dict[str, int] = {root_path: 0}
            direct_files_size = 0
            direct_files_count = 0
            seen_inodes: set[tuple[int, int]] = set()
            max_walk = 150000
            walked = 0
            truncated = False

            for dirpath, dirnames, filenames in os.walk(root_path, followlinks=False):
                # Keep strictly on the same filesystem (skips /proc, /sys, /dev, tmpfs mounts)
                kept_dirs = []
                for d in dirnames:
                    full_d = os.path.join(dirpath, d)
                    try:
                        dst = os.lstat(full_d)
                        if dst.st_dev == root_dev and not stat.S_ISLNK(dst.st_mode):
                            kept_dirs.append(d)
                    except OSError:
                        continue
                dirnames[:] = kept_dirs

                walked += len(dirnames) + len(filenames)
                cur_size = 0
                cur_files = 0
                for fname in filenames:
                    fpath = os.path.join(dirpath, fname)
                    try:
                        fst = os.lstat(fpath)
                    except OSError:
                        continue
                    if fst.st_dev != root_dev or not stat.S_ISREG(fst.st_mode):
                        continue
                    key = (fst.st_dev, fst.st_ino)
                    if key in seen_inodes:
                        continue
                    seen_inodes.add(key)
                    cur_size += int(fst.st_size)
                    cur_files += 1

                if dirpath == root_path:
                    direct_files_size = cur_size
                    direct_files_count = cur_files

                # Propagate cur_size / cur_files up to root_path
                p = dirpath
                while True:
                    dir_sizes[p] = dir_sizes.get(p, 0) + cur_size
                    dir_files[p] = dir_files.get(p, 0) + cur_files
                    if p == root_path:
                        break
                    parent = os.path.dirname(p)
                    if parent == p or not (parent == root_path or parent.startswith(root_path.rstrip("/") + "/")):
                        break
                    p = parent

                if walked >= max_walk:
                    truncated = True
                    break

            total_bytes = dir_sizes.get(root_path, 0)
            total_files = dir_files.get(root_path, 0)

            # Direct children (for treemap)
            prefix_slash = "/" if root_path == "/" else root_path.rstrip("/") + "/"
            direct_children = []
            for dpath, sz in dir_sizes.items():
                if dpath == root_path:
                    continue
                if os.path.dirname(dpath) == root_path and sz > 0:
                    direct_children.append({
                        "name": os.path.basename(dpath) or dpath,
                        "path": dpath,
                        "size": sz,
                        "files_count": dir_files.get(dpath, 0),
                        "is_dir": True,
                    })
            direct_children.sort(key=lambda x: x["size"], reverse=True)
            if direct_files_size > 0:
                direct_children.append({
                    "name": "(файлы здесь)",
                    "path": root_path,
                    "size": direct_files_size,
                    "files_count": direct_files_count,
                    "is_dir": False,
                })
                direct_children.sort(key=lambda x: x["size"], reverse=True)

            # Nested heaviest folders (at any depth inside root_path)
            nested = []
            for dpath, sz in dir_sizes.items():
                if dpath == root_path or sz <= 0:
                    continue
                rel = dpath[len(prefix_slash) :] if dpath.startswith(prefix_slash) else dpath
                depth = rel.count("/")
                nested.append({
                    "name": os.path.basename(dpath) or dpath,
                    "rel": rel,
                    "path": dpath,
                    "size": sz,
                    "files_count": dir_files.get(dpath, 0),
                    "depth": depth,
                    "pct": round((sz / max(1, total_bytes)) * 100.0, 1),
                })
            nested.sort(key=lambda x: x["size"], reverse=True)

            return {
                "fs": "local",
                "path": root_path,
                "parent": _local_parent(root_path),
                "total_bytes": total_bytes,
                "files_count": total_files,
                "dirs_count": max(0, len(dir_sizes) - 1),
                "truncated": truncated,
                "children": direct_children[:24],
                "heaviest": nested[:top_n],
            }

        # U3 disk map (instant from cached u3cli ls --json)
        root_prefix = _norm_u3(raw_path or "", is_dir=True) if (raw_path or "").strip("/") else ""
        items = self._u3_all_objects(force=force)
        dir_sizes = {root_prefix: 0}
        dir_files = {root_prefix: 0}
        direct_files_size = 0
        direct_files_count = 0

        for obj in items:
            key = str(obj.get("key", ""))
            if not key.startswith(root_prefix):
                continue
            rest = key[len(root_prefix) :]
            if not rest or key.endswith("/"):
                continue
            sz = int(obj.get("size", 0))
            dir_sizes[root_prefix] += sz
            dir_files[root_prefix] += 1
            if "/" not in rest:
                direct_files_size += sz
                direct_files_count += 1
            else:
                parts = rest.split("/")[:-1]
                cur = root_prefix
                for seg in parts:
                    cur = f"{cur}{seg}/"
                    dir_sizes[cur] = dir_sizes.get(cur, 0) + sz
                    dir_files[cur] = dir_files.get(cur, 0) + 1

        total_bytes = dir_sizes.get(root_prefix, 0)
        total_files = dir_files.get(root_prefix, 0)

        direct_children = []
        for dkey, sz in dir_sizes.items():
            if dkey == root_prefix or sz <= 0:
                continue
            rel = dkey[len(root_prefix) :].rstrip("/")
            if "/" not in rel:
                direct_children.append({
                    "name": rel,
                    "path": dkey,
                    "size": sz,
                    "files_count": dir_files.get(dkey, 0),
                    "is_dir": True,
                })
        if direct_files_size > 0:
            direct_children.append({
                "name": "(файлы здесь)",
                "path": root_prefix,
                "size": direct_files_size,
                "files_count": direct_files_count,
                "is_dir": False,
            })
        direct_children.sort(key=lambda x: x["size"], reverse=True)

        nested = []
        for dkey, sz in dir_sizes.items():
            if dkey == root_prefix or sz <= 0:
                continue
            rel = dkey[len(root_prefix) :].rstrip("/")
            nested.append({
                "name": rel.rsplit("/", 1)[-1],
                "rel": rel,
                "path": dkey,
                "size": sz,
                "files_count": dir_files.get(dkey, 0),
                "depth": rel.count("/"),
                "pct": round((sz / max(1, total_bytes)) * 100.0, 1),
            })
        nested.sort(key=lambda x: x["size"], reverse=True)

        return {
            "fs": "u3",
            "path": root_prefix,
            "parent": _u3_parent(root_prefix),
            "total_bytes": total_bytes,
            "files_count": total_files,
            "dirs_count": max(0, len(dir_sizes) - 1),
            "truncated": False,
            "children": direct_children[:24],
            "heaviest": nested[:top_n],
        }

    # ── Read / Write ──────────────────────────────────────────────
    def read_file(self, fs: str, raw_path: str) -> dict:
        fs = _validate_fs(fs)
        if fs == "local":
            path = _norm_local(raw_path)
            if not os.path.isfile(path):
                raise FMError(f"Файл не найден: {path}", 404)
            file_path = Path(path)
            return self._read_local_path(file_path, display_path=path, fs="local")

        key = _norm_u3(raw_path, is_dir=False)
        if not key:
            raise FMError("Не указан ключ файла U3", 400)
        with tempfile.TemporaryDirectory(prefix="fm_read_") as td:
            tmp_file = Path(td) / (Path(key).name or "file")
            self._u3_get_file(key, tmp_file)
            return self._read_local_path(tmp_file, display_path=key, fs="u3")

    def _read_local_path(self, file_path: Path, display_path: str, fs: str) -> dict:
        name = file_path.name
        size = int(file_path.stat().st_size)

        if _is_archive_name(name):
            try:
                info = _list_archive_local(file_path)
                return {
                    "fs": fs,
                    "path": display_path,
                    "name": name,
                    "size": size,
                    "mode": "archive",
                    "editable": False,
                    **info,
                }
            except Exception as exc:
                return {
                    "fs": fs,
                    "path": display_path,
                    "name": name,
                    "size": size,
                    "mode": "binary",
                    "editable": False,
                    "error": f"Не удалось прочитать архив: {exc}",
                }

        if _is_image_name(name):
            if size > MAX_IMAGE_READ_BYTES:
                return {
                    "fs": fs,
                    "path": display_path,
                    "name": name,
                    "size": size,
                    "mode": "binary",
                    "editable": False,
                    "message": f"Изображение слишком большое для превью ({size} байт, лимит 1.5 МБ).",
                }
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            b64 = base64.b64encode(file_path.read_bytes()).decode("ascii")
            return {
                "fs": fs,
                "path": display_path,
                "name": name,
                "size": size,
                "mode": "image",
                "mime": mime,
                "editable": False,
                "data_url": f"data:{mime};base64,{b64}",
            }

        with file_path.open("rb") as f:
            sample = f.read(8192)
        if _is_probably_binary(sample):
            return {
                "fs": fs,
                "path": display_path,
                "name": name,
                "size": size,
                "mode": "binary",
                "mime": mimetypes.guess_type(name)[0] or "application/octet-stream",
                "editable": False,
                "message": "Бинарный файл (не редактируется как текст).",
            }

        if size > MAX_TEXT_READ_BYTES:
            with file_path.open("rb") as f:
                preview = f.read(MAX_TEXT_READ_BYTES).decode("utf-8", errors="replace")
            return {
                "fs": fs,
                "path": display_path,
                "name": name,
                "size": size,
                "mode": "text",
                "editable": False,
                "truncated": True,
                "content": preview,
                "message": "Файл больше 512 КБ — показан только фрагмент (только чтение).",
            }

        content = file_path.read_bytes().decode("utf-8", errors="replace")
        return {
            "fs": fs,
            "path": display_path,
            "name": name,
            "size": size,
            "mode": "text",
            "editable": True,
            "truncated": False,
            "content": content,
        }

    def write_file(self, fs: str, raw_path: str, content: str) -> dict:
        fs = _validate_fs(fs)
        data = content.encode("utf-8")
        if fs == "local":
            path = _norm_local(raw_path)
            parent = os.path.dirname(path) or "/"
            os.makedirs(parent, exist_ok=True)
            tmp_path = f"{path}.fm_tmp_{secrets.token_hex(4)}"
            try:
                with open(tmp_path, "wb") as f:
                    f.write(data)
                os.replace(tmp_path, path)
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
            return {"ok": True, "fs": "local", "path": path, "size": len(data)}

        key = _norm_u3(raw_path, is_dir=False)
        if not key:
            raise FMError("Не указан ключ файла U3", 400)
        with tempfile.TemporaryDirectory(prefix="fm_write_") as td:
            tmp_file = Path(td) / (Path(key).name or "file")
            tmp_file.write_bytes(data)
            self._u3_put_file(tmp_file, key)
        return {"ok": True, "fs": "u3", "path": key, "size": len(data)}

    # ── Create dir / file / rename / delete ───────────────────────
    def mkdir(self, fs: str, parent_path: str, name: str) -> dict:
        fs = _validate_fs(fs)
        clean_name = _validate_single_name(name)
        if fs == "local":
            parent = _norm_local(parent_path or "/root")
            target = os.path.join(parent, clean_name)
            if os.path.exists(target):
                raise FMError(f"Уже существует: {target}", 409)
            os.makedirs(target, exist_ok=False)
            return {"ok": True, "fs": "local", "path": target}

        prefix = _norm_u3(parent_path or "", is_dir=True) if (parent_path or "").strip("/") else ""
        dir_key = f"{prefix}{clean_name}/"
        with tempfile.TemporaryDirectory(prefix="fm_mkdir_") as td:
            marker = Path(td) / ".empty"
            marker.write_bytes(b"")
            self._u3_put_file(marker, dir_key)
        return {"ok": True, "fs": "u3", "path": dir_key}

    def touch(self, fs: str, parent_path: str, name: str, content: str = "") -> dict:
        fs = _validate_fs(fs)
        clean_name = _validate_single_name(name)
        if fs == "local":
            parent = _norm_local(parent_path or "/root")
            target = os.path.join(parent, clean_name)
            if os.path.exists(target):
                raise FMError(f"Уже существует: {target}", 409)
            os.makedirs(parent, exist_ok=True)
            with open(target, "w", encoding="utf-8") as f:
                f.write(content)
            return {"ok": True, "fs": "local", "path": target}

        prefix = _norm_u3(parent_path or "", is_dir=True) if (parent_path or "").strip("/") else ""
        key = f"{prefix}{clean_name}"
        return self.write_file("u3", key, content)

    def rename(self, fs: str, raw_path: str, new_name: str) -> dict:
        fs = _validate_fs(fs)
        clean_name = _validate_single_name(new_name)
        if fs == "local":
            src = _norm_local(raw_path)
            if src in PROTECTED_LOCAL_DELETE:
                raise FMError("Нельзя переименовать системную директорию", 403)
            if not os.path.lexists(src):
                raise FMError(f"Не найдено: {src}", 404)
            dst = os.path.join(os.path.dirname(src) or "/", clean_name)
            if src == dst:
                return {"ok": True, "fs": "local", "path": dst}
            if os.path.lexists(dst):
                raise FMError(f"Цель уже существует: {dst}", 409)
            os.rename(src, dst)
            return {"ok": True, "fs": "local", "path": dst}

        # U3 rename (single object or virtual directory prefix)
        is_dir = raw_path.endswith("/")
        src_key = _norm_u3(raw_path, is_dir=is_dir)
        if not src_key:
            raise FMError("Нельзя переименовать корень бакета", 400)
        parent = _u3_parent(src_key) or ""
        dst_key = f"{parent}{clean_name}" + ("/" if is_dir else "")
        if src_key == dst_key:
            return {"ok": True, "fs": "u3", "path": dst_key}

        if not is_dir:
            with tempfile.TemporaryDirectory(prefix="fm_ren_") as td:
                tmp_file = Path(td) / clean_name
                self._u3_get_file(src_key, tmp_file)
                self._u3_put_file(tmp_file, dst_key)
            self._u3_rm_key(src_key, recursive=False)
            return {"ok": True, "fs": "u3", "path": dst_key}

        items = [obj for obj in self._u3_all_objects(force=True) if obj["key"].startswith(src_key)]
        if not items:
            raise FMError(f"Папка не найдена в U3: {src_key}", 404)
        with tempfile.TemporaryDirectory(prefix="fm_rendir_") as td:
            for obj in items:
                old_k = obj["key"]
                rel = old_k[len(src_key) :]
                new_k = dst_key + rel
                if old_k.endswith("/"):
                    marker = Path(td) / f"m_{secrets.token_hex(4)}"
                    marker.write_bytes(b"")
                    self._u3_put_file(marker, new_k)
                else:
                    local_tmp = Path(td) / f"f_{secrets.token_hex(4)}"
                    self._u3_get_file(old_k, local_tmp)
                    self._u3_put_file(local_tmp, new_k)
        self._u3_rm_key(src_key, recursive=True)
        return {"ok": True, "fs": "u3", "path": dst_key}

    def delete(self, fs: str, paths: list[str]) -> dict:
        fs = _validate_fs(fs)
        if not paths:
            raise FMError("Не выбраны элементы для удаления", 400)
        deleted = 0
        if fs == "local":
            for raw in paths:
                target = _norm_local(raw)
                if target in PROTECTED_LOCAL_DELETE:
                    raise FMError(f"Запрещено удалять системный путь: {target}", 403)
                if not os.path.lexists(target):
                    continue
                if os.path.islink(target) or os.path.isfile(target):
                    os.unlink(target)
                elif os.path.isdir(target):
                    shutil.rmtree(target)
                deleted += 1
            return {"ok": True, "deleted": deleted}

        for raw in paths:
            is_dir = raw.endswith("/")
            key = _norm_u3(raw, is_dir=is_dir)
            if not key:
                raise FMError("Запрещено удалять корень бакета U3", 403)
            self._u3_rm_key(key, recursive=is_dir)
            deleted += 1
        return {"ok": True, "deleted": deleted}

    # ── Copy / Move (local <-> local, local <-> u3, u3 <-> u3) ────
    def transfer(
        self,
        src_fs: str,
        src_paths: list[str],
        dst_fs: str,
        dst_dir: str,
        mode: str = "copy",
    ) -> dict:
        src_fs = _validate_fs(src_fs)
        dst_fs = _validate_fs(dst_fs)
        if mode not in ("copy", "move"):
            raise FMError("Режим должен быть copy или move", 400)
        if not src_paths:
            raise FMError("Не выбраны элементы", 400)

        done = 0
        if src_fs == "local" and dst_fs == "local":
            target_dir = _norm_local(dst_dir)
            if not os.path.isdir(target_dir):
                raise FMError(f"Целевая папка не найдена: {target_dir}", 404)
            for raw in src_paths:
                src = _norm_local(raw)
                if not os.path.lexists(src):
                    raise FMError(f"Не найдено: {src}", 404)
                if mode == "move" and src in PROTECTED_LOCAL_DELETE:
                    raise FMError(f"Нельзя переместить системный путь: {src}", 403)
                base = os.path.basename(src.rstrip("/"))
                dst = os.path.join(target_dir, base)
                if os.path.normpath(src) == os.path.normpath(dst):
                    continue
                if os.path.isdir(src) and not os.path.islink(src):
                    if target_dir == src or target_dir.startswith(src + "/"):
                        raise FMError("Нельзя скопировать/переместить папку внутрь самой себя", 400)
                if mode == "copy":
                    if os.path.islink(src):
                        if os.path.lexists(dst):
                            os.unlink(dst)
                        os.symlink(os.readlink(src), dst)
                    elif os.path.isdir(src):
                        shutil.copytree(src, dst, dirs_exist_ok=True, symlinks=True)
                    else:
                        shutil.copy2(src, dst)
                else:
                    if os.path.exists(dst) and os.path.isfile(src):
                        os.unlink(dst)
                    shutil.move(src, dst)
                done += 1
            return {"ok": True, "count": done, "mode": mode}

        if src_fs == "local" and dst_fs == "u3":
            dst_prefix = _norm_u3(dst_dir, is_dir=True) if (dst_dir or "").strip("/") else ""
            for raw in src_paths:
                src = _norm_local(raw)
                if not os.path.exists(src):
                    raise FMError(f"Не найдено: {src}", 404)
                if mode == "move" and src in PROTECTED_LOCAL_DELETE:
                    raise FMError(f"Нельзя переместить системный путь: {src}", 403)
                base = os.path.basename(src.rstrip("/"))
                dst_key = f"{dst_prefix}{base}"
                self._u3_put_file(src, dst_key)
                if mode == "move":
                    if os.path.islink(src) or os.path.isfile(src):
                        os.unlink(src)
                    else:
                        shutil.rmtree(src)
                done += 1
            return {"ok": True, "count": done, "mode": mode}

        if src_fs == "u3" and dst_fs == "local":
            target_dir = _norm_local(dst_dir)
            os.makedirs(target_dir, exist_ok=True)
            for raw in src_paths:
                is_dir = raw.endswith("/")
                src_key = _norm_u3(raw, is_dir=is_dir)
                if not src_key:
                    raise FMError("Нельзя копировать корень бакета напрямую таким образом", 400)
                base = src_key.rstrip("/").split("/")[-1]
                dst = os.path.join(target_dir, base)
                self._u3_get_file(src_key, dst)
                if mode == "move":
                    self._u3_rm_key(src_key, recursive=is_dir)
                done += 1
            return {"ok": True, "count": done, "mode": mode}

        # u3 -> u3
        dst_prefix = _norm_u3(dst_dir, is_dir=True) if (dst_dir or "").strip("/") else ""
        for raw in src_paths:
            is_dir = raw.endswith("/")
            src_key = _norm_u3(raw, is_dir=is_dir)
            if not src_key:
                raise FMError("Нельзя копировать корень бакета", 400)
            base = src_key.rstrip("/").split("/")[-1]
            dst_key = f"{dst_prefix}{base}" + ("/" if is_dir else "")
            if src_key == dst_key:
                continue
            if is_dir and dst_key.startswith(src_key):
                raise FMError("Нельзя скопировать папку внутрь самой себя", 400)
            with tempfile.TemporaryDirectory(prefix="fm_u3cp_") as td:
                if not is_dir:
                    tmp_file = Path(td) / base
                    self._u3_get_file(src_key, tmp_file)
                    self._u3_put_file(tmp_file, dst_key)
                else:
                    local_dir = Path(td) / base
                    self._u3_get_file(src_key, local_dir)
                    if local_dir.exists():
                        self._u3_put_file(local_dir, dst_key.rstrip("/"))
            if mode == "move":
                self._u3_rm_key(src_key, recursive=is_dir)
            done += 1
        return {"ok": True, "count": done, "mode": mode}

    # ── Archives ──────────────────────────────────────────────────
    def archive_create(
        self,
        src_fs: str,
        src_paths: list[str],
        dst_fs: str,
        dst_dir: str,
        archive_name: str,
        fmt: str = "zip",
    ) -> dict:
        src_fs = _validate_fs(src_fs)
        dst_fs = _validate_fs(dst_fs)
        if not src_paths:
            raise FMError("Не выбраны файлы для архивации", 400)
        fmt_clean = (fmt or "zip").strip().lower()
        if fmt_clean not in ("zip", "tar.gz", "tar"):
            raise FMError("Поддерживаемые форматы: zip, tar.gz, tar", 400)

        clean_name = _validate_single_name(archive_name)
        expected_ext = f".{fmt_clean}"
        if not clean_name.lower().endswith(expected_ext):
            clean_name += expected_ext

        with tempfile.TemporaryDirectory(prefix="fm_arc_") as td:
            td_path = Path(td)
            source_pairs: list[tuple[Path, str]] = []
            if src_fs == "local":
                for raw in src_paths:
                    p = Path(_norm_local(raw))
                    if not p.exists():
                        raise FMError(f"Не найдено: {p}", 404)
                    source_pairs.append((p, p.name))
            else:
                stage = td_path / "src"
                stage.mkdir()
                for raw in src_paths:
                    is_dir = raw.endswith("/")
                    key = _norm_u3(raw, is_dir=is_dir)
                    base = key.rstrip("/").split("/")[-1]
                    dst = stage / base
                    self._u3_get_file(key, dst)
                    if dst.exists():
                        source_pairs.append((dst, base))

            if dst_fs == "local":
                target_dir = Path(_norm_local(dst_dir))
                target_dir.mkdir(parents=True, exist_ok=True)
                out_path = target_dir / clean_name
                _create_archive_local(source_pairs, out_path, fmt_clean)
                return {
                    "ok": True,
                    "fs": "local",
                    "path": str(out_path),
                    "size": int(out_path.stat().st_size),
                }

            out_tmp = td_path / clean_name
            _create_archive_local(source_pairs, out_tmp, fmt_clean)
            dst_prefix = _norm_u3(dst_dir, is_dir=True) if (dst_dir or "").strip("/") else ""
            dst_key = f"{dst_prefix}{clean_name}"
            self._u3_put_file(out_tmp, dst_key)
            return {
                "ok": True,
                "fs": "u3",
                "path": dst_key,
                "size": int(out_tmp.stat().st_size),
            }

    def archive_extract(self, src_fs: str, src_path: str, dst_fs: str, dst_dir: str) -> dict:
        src_fs = _validate_fs(src_fs)
        dst_fs = _validate_fs(dst_fs)
        with tempfile.TemporaryDirectory(prefix="fm_ext_") as td:
            td_path = Path(td)
            if src_fs == "local":
                arc_path = Path(_norm_local(src_path))
                if not arc_path.is_file():
                    raise FMError(f"Архив не найден: {arc_path}", 404)
            else:
                key = _norm_u3(src_path, is_dir=False)
                arc_path = td_path / (Path(key).name or "archive.zip")
                self._u3_get_file(key, arc_path)

            if dst_fs == "local":
                target_dir = Path(_norm_local(dst_dir))
                count = _extract_archive_local(arc_path, target_dir)
                return {"ok": True, "fs": "local", "path": str(target_dir), "extracted": count}

            stage = td_path / "extracted"
            count = _extract_archive_local(arc_path, stage)
            dst_prefix = _norm_u3(dst_dir, is_dir=True) if (dst_dir or "").strip("/") else ""
            for child in sorted(stage.iterdir()):
                self._u3_put_file(child, f"{dst_prefix}{child.name}")
            return {"ok": True, "fs": "u3", "path": dst_prefix, "extracted": count}

    # ── Chunked Uploads ───────────────────────────────────────────
    def _cleanup_stale_uploads(self) -> None:
        now = time.time()
        try:
            for entry in os.scandir(UPLOAD_STAGING_DIR):
                if entry.is_file() and (now - entry.stat().st_mtime) > UPLOAD_TTL_SECONDS:
                    try:
                        os.unlink(entry.path)
                    except OSError:
                        pass
        except OSError:
            pass
        with self._uploads_lock:
            stale = [k for k, v in self._uploads.items() if (now - v["updated"]) > UPLOAD_TTL_SECONDS]
            for k in stale:
                self._uploads.pop(k, None)

    def upload_init(self, fs: str, dst_dir: str, name: str, size: int) -> dict:
        self._cleanup_stale_uploads()
        fs = _validate_fs(fs)
        clean_name = _validate_single_name(name)
        size = int(size or 0)
        if size < 0 or size > UPLOAD_MAX_BYTES:
            raise FMError(f"Размер файла превышает лимит ({UPLOAD_MAX_BYTES // (1024*1024)} МБ)", 400)
        if fs == "local":
            target_dir = _norm_local(dst_dir)
            if not os.path.isdir(target_dir):
                raise FMError(f"Папка назначения не найдена: {target_dir}", 404)
            target_path = os.path.join(target_dir, clean_name)
        else:
            prefix = _norm_u3(dst_dir, is_dir=True) if (dst_dir or "").strip("/") else ""
            target_path = f"{prefix}{clean_name}"

        upload_id = secrets.token_hex(12)
        stage_file = os.path.join(UPLOAD_STAGING_DIR, f"{upload_id}.part")
        with open(stage_file, "wb"):
            pass
        with self._uploads_lock:
            self._uploads[upload_id] = {
                "fs": fs,
                "target": target_path,
                "name": clean_name,
                "expected_size": size,
                "received": 0,
                "next_index": 0,
                "stage_file": stage_file,
                "updated": time.time(),
            }
        return {"upload_id": upload_id, "chunk_size": UPLOAD_CHUNK_SIZE, "target": target_path}

    def upload_chunk(self, upload_id: str, index: int, chunk: bytes) -> dict:
        if not VALID_UPLOAD_ID_RE.match(upload_id or ""):
            raise FMError("Некорректный upload_id", 400)
        with self._uploads_lock:
            meta = self._uploads.get(upload_id)
            if not meta:
                raise FMError("Сессия загрузки не найдена или истекла", 404)
            if index != meta["next_index"]:
                raise FMError(f"Ожидался чанк {meta['next_index']}, получен {index}", 409)
            if meta["received"] + len(chunk) > UPLOAD_MAX_BYTES:
                raise FMError("Превышен максимальный размер загрузки", 400)
            with open(meta["stage_file"], "ab") as f:
                f.write(chunk)
            meta["received"] += len(chunk)
            meta["next_index"] += 1
            meta["updated"] = time.time()
            return {"ok": True, "received": meta["received"], "next_index": meta["next_index"]}

    def upload_finish(self, upload_id: str) -> dict:
        if not VALID_UPLOAD_ID_RE.match(upload_id or ""):
            raise FMError("Некорректный upload_id", 400)
        with self._uploads_lock:
            meta = self._uploads.pop(upload_id, None)
        if not meta:
            raise FMError("Сессия загрузки не найдена или истекла", 404)
        stage_file = meta["stage_file"]
        try:
            actual_size = os.path.getsize(stage_file)
            if meta["expected_size"] > 0 and actual_size != meta["expected_size"]:
                raise FMError(
                    f"Несовпадение размера файла: ожидалось {meta['expected_size']}, получено {actual_size}",
                    400,
                )
            if meta["fs"] == "local":
                os.makedirs(os.path.dirname(meta["target"]) or "/", exist_ok=True)
                shutil.move(stage_file, meta["target"])
            else:
                self._u3_put_file(stage_file, meta["target"])
            return {"ok": True, "fs": meta["fs"], "path": meta["target"], "size": actual_size}
        finally:
            if os.path.exists(stage_file):
                try:
                    os.unlink(stage_file)
                except OSError:
                    pass

    def upload_abort(self, upload_id: str) -> dict:
        if not VALID_UPLOAD_ID_RE.match(upload_id or ""):
            return {"ok": True}
        with self._uploads_lock:
            meta = self._uploads.pop(upload_id, None)
        if meta and os.path.exists(meta["stage_file"]):
            try:
                os.unlink(meta["stage_file"])
            except OSError:
                pass
        return {"ok": True}

    # ── Signed download tokens ────────────────────────────────────
    def create_download_token(self, fs: str, raw_path: str, ttl: int = 120) -> str:
        fs = _validate_fs(fs)
        norm = _norm_local(raw_path) if fs == "local" else _norm_u3(raw_path, is_dir=False)
        exp = int(time.time()) + ttl
        payload = json.dumps({"fs": fs, "path": norm, "exp": exp}, separators=(",", ":")).encode("utf-8")
        b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
        sig = hmac.new(self.secret_key, b64.encode("ascii"), hashlib.sha256).hexdigest()[:32]
        return f"{b64}.{sig}"

    def verify_download_token(self, token: str) -> tuple[str, str]:
        if not token or "." not in token:
            raise FMError("Недействительный токен скачивания", 401)
        b64, sig = token.rsplit(".", 1)
        expected = hmac.new(self.secret_key, b64.encode("ascii"), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(expected, sig):
            raise FMError("Недействительная подпись токена", 401)
        padded = b64 + "=" * (-len(b64) % 4)
        try:
            data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        except Exception:
            raise FMError("Повреждённый токен скачивания", 401)
        if int(data.get("exp", 0)) < int(time.time()):
            raise FMError("Срок действия ссылки истёк", 401)
        return _validate_fs(data.get("fs", "")), str(data.get("path", ""))

    def prepare_download(self, fs: str, raw_path: str) -> tuple[str, str, bool]:
        """Return (local_file_path, filename, should_delete_after)."""
        fs = _validate_fs(fs)
        if fs == "local":
            p = _norm_local(raw_path)
            if not os.path.isfile(p):
                raise FMError(f"Файл не найден: {p}", 404)
            return p, os.path.basename(p), False
        key = _norm_u3(raw_path, is_dir=False)
        if not key:
            raise FMError("Не указан ключ файла U3", 400)
        fd, tmp_path = tempfile.mkstemp(prefix="fm_dl_", dir=UPLOAD_STAGING_DIR)
        os.close(fd)
        try:
            self._u3_get_file(key, tmp_path)
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise
        return tmp_path, os.path.basename(key), True
