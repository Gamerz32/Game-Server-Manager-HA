"""Shared runtime utilities for game server runners inside MANAGER_IMAGE containers."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import ipaddress
import logging
import os
import platform
import shutil
import tarfile
import tempfile
import zipfile
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit

import httpx

LOG = logging.getLogger("game-server-runtime")

DATA_DIR = Path(os.environ.get("GSM_DATA_DIR", "/data"))
RUNTIMES_DIR = Path(os.environ.get("GSM_RUNTIMES_DIR", "/runtimes"))
USER_AGENT = "Game-Server-Manager-HA/runtime"


def is_truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def detect_arch() -> str:
    machine = platform.machine().strip().lower()
    if machine in {"x86_64", "amd64"}:
        return "amd64"
    if machine in {"aarch64", "arm64"}:
        return "arm64"
    raise RuntimeError(f"Unsupported CPU architecture: {machine}")


def adoptium_arch() -> str:
    return {"amd64": "x64", "arm64": "aarch64"}[detect_arch()]


@contextlib.contextmanager
def runtime_lock(name: str, runtimes_dir: Path | None = None) -> Iterator[None]:
    """Serialize concurrent shared-runtime downloads across server containers."""
    base = runtimes_dir or RUNTIMES_DIR
    lock_dir = base / ".locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    safe_name = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in name)
    lock_path = lock_dir / f"{safe_name}.lock"
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def ensure_https_url(url: str) -> str:
    parsed = urlsplit(str(url or "").strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError(f"Only clean HTTPS download URLs are allowed: {url!r}")
    return str(url).strip()


def download_file(
    url: str,
    dest: Path,
    *,
    expected_sha256: str | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 300.0,
) -> Path:
    """Download an HTTPS resource atomically with optional SHA-256 verification."""
    clean_url = ensure_https_url(url)
    dest.parent.mkdir(parents=True, exist_ok=True)
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".part", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    os.close(fd)
    hasher = hashlib.sha256()
    try:
        with httpx.Client(follow_redirects=True, timeout=timeout, headers=req_headers) as client:
            with client.stream("GET", clean_url) as response:
                response.raise_for_status()
                final_url = str(response.url)
                ensure_https_url(final_url)
                with tmp_path.open("wb") as out:
                    for chunk in response.iter_bytes(chunk_size=1024 * 256):
                        if not chunk:
                            continue
                        hasher.update(chunk)
                        out.write(chunk)
        if expected_sha256:
            expected = expected_sha256.strip().lower().split()[0]
            actual = hasher.hexdigest().lower()
            if actual != expected:
                raise RuntimeError(
                    f"Checksum mismatch downloading {clean_url}: expected {expected}, got {actual}"
                )
        os.replace(tmp_path, dest)
        return dest
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _validate_archive_target(dest_root: Path, member_name: str) -> Path:
    if not member_name or member_name.startswith("/") or member_name.startswith("\\"):
        raise RuntimeError(f"Archive contains unsafe absolute path: {member_name!r}")
    normalized = Path(member_name)
    if ".." in normalized.parts:
        raise RuntimeError(f"Archive contains path traversal entry: {member_name!r}")
    target = (dest_root / normalized).resolve()
    root_resolved = dest_root.resolve()
    if target != root_resolved and root_resolved not in target.parents:
        raise RuntimeError(f"Archive entry escapes destination directory: {member_name!r}")
    return target


def safe_extract_tar(archive_path: Path, dest_dir: Path) -> None:
    """Safely extract a tar/tgz archive while blocking path traversal and unsafe links."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    root_resolved = dest_dir.resolve()
    with tarfile.open(archive_path, "r:*") as archive:
        members = archive.getmembers()
        for member in members:
            target = _validate_archive_target(root_resolved, member.name)
            if member.isdev() or member.isfifo():
                raise RuntimeError(f"Archive contains unsupported special file: {member.name!r}")
            if member.issym():
                link_target = (target.parent / member.linkname).resolve()
                if link_target != root_resolved and root_resolved not in link_target.parents:
                    raise RuntimeError(f"Archive symlink escapes destination: {member.name!r} -> {member.linkname!r}")
            elif member.islnk():
                link_target = _validate_archive_target(root_resolved, member.linkname)
                if link_target != root_resolved and root_resolved not in link_target.parents:
                    raise RuntimeError(f"Archive hardlink escapes destination: {member.name!r}")
        for member in members:
            archive.extract(member, path=root_resolved, set_attrs=True)


def safe_extract_zip(archive_path: Path, dest_dir: Path, *, overwrite: bool = True) -> None:
    """Safely extract a ZIP archive while blocking path traversal and symlinks."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    root_resolved = dest_dir.resolve()
    with zipfile.ZipFile(archive_path, "r") as archive:
        for info in archive.infolist():
            mode = info.external_attr >> 16
            if (mode & 0o170000) == 0o120000:
                raise RuntimeError(f"ZIP archive contains unsupported symlink: {info.filename!r}")
            target = _validate_archive_target(root_resolved, info.filename)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not overwrite and target.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info, "r") as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            unix_perms = mode & 0o777
            if unix_perms:
                os.chmod(target, unix_perms)


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines emitted by mc-image-helper --results-file."""
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key:
            result[key] = value
    return result


def update_properties_file(path: Path, updates: dict[str, str]) -> None:
    """Merge key=value properties into a server.properties file atomically."""
    lines: list[str] = []
    if path.is_file():
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    remaining = {str(k): str(v) for k, v in updates.items()}
    output: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in remaining:
                output.append(f"{key}={remaining.pop(key)}")
                continue
        output.append(line)
    for key, value in remaining.items():
        output.append(f"{key}={value}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(output) + "\n")
        os.replace(tmp_name, path)
    except Exception:
        Path(tmp_name).unlink(missing_ok=True)
        raise


def resolve_public_ip(timeout: float = 15.0) -> str:
    """Resolve the host's public IPv4 address for <public_ip> placeholders."""
    response = httpx.get("https://api.ipify.org", timeout=timeout, headers={"User-Agent": USER_AGENT})
    response.raise_for_status()
    ip_text = response.text.strip()
    ipaddress.ip_address(ip_text)
    return ip_text
