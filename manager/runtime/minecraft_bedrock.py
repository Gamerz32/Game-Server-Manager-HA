"""On-demand Minecraft Bedrock Dedicated Server runtime inside MANAGER_IMAGE.

Downloads and caches Mojang's Bedrock Dedicated Server archive under /runtimes
only when a user actually runs a Bedrock server.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from .common import (
    DATA_DIR,
    RUNTIMES_DIR,
    USER_AGENT,
    detect_arch,
    download_file,
    ensure_https_url,
    is_truthy,
    resolve_public_ip,
    runtime_lock,
    safe_extract_zip,
    update_properties_file,
)

LOG = logging.getLogger("game-server-runtime.minecraft_bedrock")

DOWNLOAD_LINKS_URL = "https://net.web.minecraft-services.net/api/v1.0/download/links"
PROCESSED_DOWNLOAD_LINKS_URL = (
    "https://raw.githubusercontent.com/kittizz/bedrock-server-downloads/refs/heads/main/bedrock-server-downloads.json"
)
RESOLVE_XUID_API_URL = "https://mcprofile.io/api/v1/bedrock/gamertag"
CONSOLE_SOCKET_PATH = Path("/tmp/gsm-bedrock-console.sock")


def _lookup_download_url(platform_key: str) -> str:
    try:
        response = httpx.get(DOWNLOAD_LINKS_URL, timeout=30.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True)
        response.raise_for_status()
        links = ((response.json() or {}).get("result") or {}).get("links") or []
        for entry in links:
            if entry.get("downloadType") == platform_key and entry.get("downloadUrl"):
                return ensure_https_url(str(entry["downloadUrl"]))
    except Exception as err:
        LOG.warning("Minecraft services download lookup failed (%s); falling back to processed index.", err)

    fallback = httpx.get(
        PROCESSED_DOWNLOAD_LINKS_URL,
        timeout=30.0,
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
    )
    fallback.raise_for_status()
    bucket = "preview" if platform_key == "serverBedrockPreviewLinux" else "release"
    entries = (fallback.json() or {}).get(bucket) or {}
    if not isinstance(entries, dict) or not entries:
        raise RuntimeError(f"No Bedrock {bucket} downloads were found.")

    def _ver_key(ver: str) -> tuple[int, ...]:
        return tuple(int(part) for part in re.findall(r"\d+", ver))

    latest_ver = max(entries.keys(), key=_ver_key)
    linux_info = (entries[latest_ver] or {}).get("linux") or {}
    url = str(linux_info.get("url") or "").strip()
    if not url:
        raise RuntimeError(f"No Linux Bedrock download URL found for {latest_ver}.")
    return ensure_https_url(url)


def _extract_version_from_url(url: str) -> str:
    match = re.search(r"bedrock-server-([^/]+)\.zip$", url)
    if not match:
        raise RuntimeError(f"Could not determine Bedrock server version from URL: {url}")
    return match.group(1)


def _find_existing_binary(data_dir: Path) -> Path | None:
    versioned = sorted(data_dir.glob("bedrock_server-*"), key=lambda p: p.name, reverse=True)
    for candidate in versioned:
        if candidate.is_file():
            return candidate
    plain = data_dir / "bedrock_server"
    return plain if plain.is_file() else None


def _backup_builtin_content(data_dir: Path, version: str) -> None:
    backup_dir = data_dir / f"backup-pre-{version}"
    for dirname in ("definitions", "structures", "resource_packs", "behavior_packs"):
        src = data_dir / dirname
        if not src.is_dir():
            continue
        backup_dir.mkdir(parents=True, exist_ok=True)
        if dirname == "resource_packs":
            shutil.copytree(src, backup_dir / dirname, dirs_exist_ok=True)
            for builtin in ("chemistry", "vanilla", "editor"):
                shutil.rmtree(src / builtin, ignore_errors=True)
        elif dirname == "behavior_packs":
            shutil.copytree(src, backup_dir / dirname, dirs_exist_ok=True)
            for child in list(src.iterdir()):
                if child.is_dir() and child.name.startswith(("vanilla", "chemistry", "experimental")):
                    shutil.rmtree(child, ignore_errors=True)
        else:
            dest = backup_dir / dirname
            if dest.exists():
                shutil.rmtree(dest)
            shutil.move(str(src), str(dest))

    backups = sorted(data_dir.glob("backup-pre-*"), key=lambda p: p.stat().st_mtime, reverse=True)
    for stale in backups[2:]:
        shutil.rmtree(stale, ignore_errors=True)


def ensure_bedrock_binary(
    requested_version: str,
    *,
    data_dir: Path | None = None,
    runtimes_dir: Path | None = None,
) -> Path:
    """Download, cache, and install the requested Bedrock Dedicated Server binary."""
    target_data = data_dir or DATA_DIR
    base_runtimes = runtimes_dir or RUNTIMES_DIR
    req = str(requested_version or "LATEST").strip() or "LATEST"
    upper = req.upper()

    if upper == "EXISTING":
        existing = _find_existing_binary(target_data)
        if existing is None:
            raise RuntimeError("VERSION=EXISTING was requested, but no bedrock_server binary exists in /data.")
        os.chmod(existing, 0o755)
        return existing

    platform_key = "serverBedrockPreviewLinux" if upper == "PREVIEW" else "serverBedrockLinux"
    try:
        download_url = _lookup_download_url(platform_key)
        if upper not in {"LATEST", "PREVIEW"}:
            download_url = re.sub(r"(bedrock-server-)[^/]+(\.zip)$", rf"\g<1>{req}\g<2>", download_url)
        version = _extract_version_from_url(download_url)
    except Exception:
        existing = _find_existing_binary(target_data)
        if existing is not None:
            LOG.warning("Could not fetch Bedrock download metadata; using existing binary %s", existing.name)
            os.chmod(existing, 0o755)
            return existing
        raise

    server_bin = target_data / f"bedrock_server-{version}"
    if server_bin.is_file():
        os.chmod(server_bin, 0o755)
        return server_bin

    cache_zip = base_runtimes / "minecraft_bedrock" / "downloads" / f"bedrock-server-{version}.zip"
    with runtime_lock(f"bedrock-{version}", runtimes_dir=base_runtimes):
        if not cache_zip.is_file():
            LOG.info("Downloading Minecraft Bedrock Dedicated Server %s on demand...", version)
            download_file(download_url, cache_zip)

    _backup_builtin_content(target_data, version)
    safe_extract_zip(cache_zip, target_data, overwrite=False)
    extracted = target_data / "bedrock_server"
    if not extracted.is_file():
        raise RuntimeError(f"Bedrock archive for {version} did not contain bedrock_server.")
    os.chmod(extracted, 0o755)
    os.replace(extracted, server_bin)
    return server_bin


def _resolve_xuid(value: str) -> str:
    cleaned = value.strip()
    if cleaned.isdigit() and int(cleaned) >= 10**15:
        return cleaned
    try:
        resp = httpx.get(
            f"{RESOLVE_XUID_API_URL}/{quote(cleaned, safe='')}",
            timeout=10.0,
            headers={"User-Agent": USER_AGENT},
            follow_redirects=True,
        )
        if resp.is_success:
            xuid = str((resp.json() or {}).get("xuid") or "").strip()
            if xuid:
                return xuid
    except Exception:
        pass
    return cleaned


def _format_udp_ports(raw_spec: str) -> str:
    spec = raw_spec.strip()
    if not spec:
        return ""
    if "<public_ip>" in spec:
        public_ip = resolve_public_ip()
        formatted = f"[{public_ip}]" if isinstance(ipaddress.ip_address(public_ip), ipaddress.IPv6Address) else public_ip
        spec = spec.replace("<public_ip>", formatted)
    return spec


def _configure_bedrock(env: dict[str, str], *, data_dir: Path) -> None:
    ops = [line.strip() for line in re.split(r"[\n,]+", str(env.get("OPS") or "")) if line.strip()]
    members = [line.strip() for line in re.split(r"[\n,]+", str(env.get("MEMBERS") or "")) if line.strip()]
    visitors = [line.strip() for line in re.split(r"[\n,]+", str(env.get("VISITORS") or "")) if line.strip()]
    if ops or members or visitors:
        entries = [
            *({"permission": "operator", "xuid": _resolve_xuid(u)} for u in ops),
            *({"permission": "member", "xuid": _resolve_xuid(u)} for u in members),
            *({"permission": "visitor", "xuid": _resolve_xuid(u)} for u in visitors),
        ]
        (data_dir / "permissions.json").write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")

    allow_users_raw = str(env.get("ALLOW_LIST_USERS") or "").strip()
    allow_list_enabled = is_truthy(env.get("ALLOW_LIST", "false"))
    if allow_users_raw:
        allow_entries: list[dict[str, Any]] = []
        for entry in [part.strip() for part in re.split(r"[\n,]+", allow_users_raw) if part.strip()]:
            if ":" in entry:
                name, xuid = entry.split(":", 1)
                allow_entries.append({"ignoresPlayerLimit": False, "name": name.strip(), "xuid": xuid.strip()})
            else:
                allow_entries.append({"ignoresPlayerLimit": False, "name": entry})
        (data_dir / "allowlist.json").write_text(json.dumps(allow_entries, indent=2) + "\n", encoding="utf-8")
        allow_list_enabled = True

    updates: dict[str, str] = {
        "server-name": str(env.get("SERVER_NAME") or "Minecraft Bedrock Server"),
        "server-port": str(env.get("SERVER_PORT") or "19132"),
        "level-name": str(env.get("LEVEL_NAME") or "Bedrock level"),
        "level-seed": str(env.get("LEVEL_SEED") or ""),
        "level-type": str(env.get("LEVEL_TYPE") or "DEFAULT"),
        "gamemode": str(env.get("GAMEMODE") or "survival").lower(),
        "force-gamemode": str(is_truthy(env.get("FORCE_GAMEMODE", "true"))).lower(),
        "difficulty": str(env.get("DIFFICULTY") or "easy").lower(),
        "allow-cheats": str(is_truthy(env.get("ALLOW_CHEATS", "false"))).lower(),
        "max-players": str(env.get("MAX_PLAYERS") or "10"),
        "default-player-permission-level": str(env.get("DEFAULT_PLAYER_PERMISSION_LEVEL") or "member").lower(),
        "allow-list": str(allow_list_enabled).lower(),
    }
    udp_ports = _format_udp_ports(str(env.get("SERVER_UDP_PORTS") or ""))
    if udp_ports:
        updates["server-udp-ports"] = udp_ports
    update_properties_file(data_dir / "server.properties", updates)


class _ConsoleBridge:
    """Streams Bedrock stdout to container logs and exposes a local Unix socket for commands."""

    def __init__(self, proc: subprocess.Popen[str], socket_path: Path = CONSOLE_SOCKET_PATH) -> None:
        self.proc = proc
        self.socket_path = socket_path
        self._lock = threading.Lock()
        self._capture_lines: list[str] | None = None
        self._capture_event = threading.Event()
        self._stop_event = threading.Event()
        self._server_sock: socket.socket | None = None

    def start(self) -> None:
        threading.Thread(target=self._pump_stdout, name="bedrock-stdout", daemon=True).start()
        threading.Thread(target=self._serve_console, name="bedrock-console", daemon=True).start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
        self.socket_path.unlink(missing_ok=True)

    def _pump_stdout(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            print(line, end="", flush=True)
            with self._lock:
                if self._capture_lines is not None:
                    self._capture_lines.append(line)
                    self._capture_event.set()

    def _execute_command(self, command: str) -> str:
        if self.proc.poll() is not None or self.proc.stdin is None:
            raise RuntimeError("Bedrock server is not running.")
        with self._lock:
            self._capture_lines = []
            self._capture_event.clear()
        try:
            self.proc.stdin.write(command.strip() + "\n")
            self.proc.stdin.flush()
            self._capture_event.wait(timeout=0.8)
            time.sleep(0.15)
            with self._lock:
                output = "".join(self._capture_lines or [])
                self._capture_lines = None
            return output
        except Exception:
            with self._lock:
                self._capture_lines = None
            raise

    def _serve_console(self) -> None:
        self.socket_path.unlink(missing_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server_sock = srv
        srv.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        srv.listen(4)
        srv.settimeout(1.0)
        while not self._stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                break
            with conn:
                try:
                    conn.settimeout(5.0)
                    raw = conn.recv(65536).decode("utf-8", errors="replace").strip()
                    reply = self._execute_command(raw) if raw else ""
                    conn.sendall(reply.encode("utf-8", errors="replace"))
                except Exception as err:
                    try:
                        conn.sendall(f"ERROR: {err}\n".encode("utf-8", errors="replace"))
                    except OSError:
                        pass


def run() -> int:
    """Provision Bedrock Dedicated Server on demand and launch it."""
    env = dict(os.environ)
    data_dir = DATA_DIR
    data_dir.mkdir(parents=True, exist_ok=True)

    if not is_truthy(env.get("EULA")):
        LOG.error("EULA must be accepted (EULA=TRUE) before starting Minecraft Bedrock.")
        return 1

    server_bin = ensure_bedrock_binary(str(env.get("VERSION") or "LATEST"), data_dir=data_dir)
    _configure_bedrock(env, data_dir=data_dir)

    arch = detect_arch()
    cmd: list[str]
    if arch == "arm64":
        box64 = shutil.which("box64")
        if not box64:
            LOG.error(
                "Mojang only publishes x86_64 Linux Bedrock Dedicated Server binaries. "
                "Install box64 in the ARM64 add-on image to run Bedrock servers on ARM64."
            )
            return 1
        cmd = [box64, str(server_bin)]
    else:
        cmd = [str(server_bin)]

    run_env = dict(env)
    existing_ld = run_env.get("LD_LIBRARY_PATH", "")
    run_env["LD_LIBRARY_PATH"] = f"{data_dir}:{existing_ld}" if existing_ld else str(data_dir)

    LOG.info("Starting Minecraft Bedrock server (%s)...", server_bin.name)
    proc = subprocess.Popen(
        cmd,
        cwd=str(data_dir),
        env=run_env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    bridge = _ConsoleBridge(proc)
    bridge.start()

    def _graceful_stop(signum: int, _frame: Any) -> None:
        LOG.info("Received signal %s; stopping Bedrock server gracefully...", signum)
        if proc.stdin and not proc.stdin.closed:
            try:
                proc.stdin.write("stop\n")
                proc.stdin.flush()
            except OSError:
                pass

    signal.signal(signal.SIGTERM, _graceful_stop)
    signal.signal(signal.SIGINT, _graceful_stop)

    try:
        return proc.wait()
    finally:
        bridge.stop()


def send_console(command: str, *, socket_path: Path = CONSOLE_SOCKET_PATH) -> str:
    """Send a console command to the running Bedrock server via its local Unix socket."""
    if not socket_path.exists():
        raise RuntimeError("Minecraft Bedrock console is not ready yet.")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(10.0)
        client.connect(str(socket_path))
        client.sendall((command.strip() + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            chunk = client.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace")
