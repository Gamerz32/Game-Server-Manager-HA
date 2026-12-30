"""On-demand Minecraft Java runtime inside the add-on's own container image.

Downloads and caches Adoptium Temurin JREs and mc-image-helper under /runtimes
only when a user actually runs a Minecraft Java server.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import httpx

from .common import (
    DATA_DIR,
    RUNTIMES_DIR,
    USER_AGENT,
    adoptium_arch,
    detect_arch,
    download_file,
    ensure_https_url,
    is_truthy,
    parse_env_file,
    runtime_lock,
    safe_extract_tar,
    update_properties_file,
)
from .rcon import send_rcon_command

LOG = logging.getLogger("game-server-runtime.minecraft")

HELPER_JAVA_VERSION = "21"
DEFAULT_AUTO_JAVA_VERSION = "21"
SUPPORTED_JAVA_VERSIONS = {"8", "17", "21", "25"}

MC_IMAGE_HELPER_VERSION = "1.84.1"
MC_IMAGE_HELPER_URL = (
    f"https://github.com/itzg/mc-image-helper/releases/download/"
    f"{MC_IMAGE_HELPER_VERSION}/mc-image-helper-{MC_IMAGE_HELPER_VERSION}.tgz"
)
MC_IMAGE_HELPER_SHA256_URL = f"{MC_IMAGE_HELPER_URL}.sha256"
MOJANG_MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"

RCON_PORT = 25575
RCON_STATE_FILE = Path("/tmp/gsm-rcon.json")
MANAGED_PLUGINS_INDEX = ".gsm-managed-plugins.json"


def resolve_java_major(requested: str | None) -> str:
    value = str(requested or "auto").strip().lower()
    if value in {"", "auto", "latest"}:
        return DEFAULT_AUTO_JAVA_VERSION
    if value in SUPPORTED_JAVA_VERSIONS:
        return value
    raise RuntimeError(f"Unsupported Java runtime version: {requested!r}")


def _fetch_adoptium_asset(major: str, arch: str) -> tuple[str, str]:
    """Resolve the official Eclipse Adoptium Temurin download URL and SHA-256."""
    for image_type in ("jre", "jdk"):
        url = (
            f"https://api.adoptium.net/v3/assets/latest/{major}/hotspot"
            f"?architecture={arch}&image_type={image_type}&os=linux&vendor=eclipse"
        )
        response = httpx.get(url, timeout=30.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True)
        if response.status_code == 404:
            continue
        response.raise_for_status()
        assets = response.json()
        if not isinstance(assets, list):
            continue
        for asset in assets:
            pkg = (asset.get("binary") or {}).get("package") or {}
            link = str(pkg.get("link") or "").strip()
            checksum = str(pkg.get("checksum") or "").strip()
            name = str(pkg.get("name") or link)
            if link and checksum and name.endswith(".tar.gz"):
                return ensure_https_url(link), checksum
    raise RuntimeError(f"Could not find an Eclipse Temurin Java {major} Linux ({arch}) archive.")


def ensure_java_runtime(major: str, *, runtimes_dir: Path | None = None) -> Path:
    """Download and cache the requested Adoptium Temurin JRE on demand."""
    resolved_major = resolve_java_major(major)
    arch = detect_arch()
    base = runtimes_dir or RUNTIMES_DIR
    target_dir = base / "java" / f"temurin-{resolved_major}-{arch}"
    java_bin = target_dir / "bin" / "java"
    if java_bin.is_file() and os.access(java_bin, os.X_OK):
        return java_bin

    with runtime_lock(f"java-{resolved_major}-{arch}", runtimes_dir=base):
        if java_bin.is_file() and os.access(java_bin, os.X_OK):
            return java_bin

        LOG.info("Downloading Eclipse Temurin Java %s (%s) on demand...", resolved_major, arch)
        link, sha256 = _fetch_adoptium_asset(resolved_major, adoptium_arch())
        java_root = base / "java"
        java_root.mkdir(parents=True, exist_ok=True)

        archive_path = java_root / f".temurin-{resolved_major}-{arch}.tar.gz"
        staging_dir = Path(tempfile.mkdtemp(prefix=f".temurin-{resolved_major}-", dir=str(java_root)))
        try:
            download_file(link, archive_path, expected_sha256=sha256)
            safe_extract_tar(archive_path, staging_dir)
            extracted_java = next(staging_dir.rglob("bin/java"), None)
            if extracted_java is None:
                raise RuntimeError(f"Downloaded Java {resolved_major} archive did not contain bin/java.")
            extracted_home = extracted_java.parent.parent
            if target_dir.exists():
                shutil.rmtree(target_dir)
            os.replace(extracted_home, target_dir)
            os.chmod(java_bin, 0o755)
            LOG.info("Cached Java %s runtime at %s", resolved_major, target_dir)
            return java_bin
        finally:
            archive_path.unlink(missing_ok=True)
            shutil.rmtree(staging_dir, ignore_errors=True)


def ensure_mc_image_helper(*, runtimes_dir: Path | None = None) -> Path:
    """Download and cache mc-image-helper on demand with SHA-256 verification."""
    base = runtimes_dir or RUNTIMES_DIR
    target_dir = base / "minecraft" / f"mc-image-helper-{MC_IMAGE_HELPER_VERSION}"
    helper_bin = target_dir / "bin" / "mc-image-helper"
    if helper_bin.is_file() and os.access(helper_bin, os.X_OK):
        return helper_bin

    with runtime_lock(f"mc-image-helper-{MC_IMAGE_HELPER_VERSION}", runtimes_dir=base):
        if helper_bin.is_file() and os.access(helper_bin, os.X_OK):
            return helper_bin

        LOG.info("Downloading mc-image-helper %s on demand...", MC_IMAGE_HELPER_VERSION)
        sha_resp = httpx.get(
            MC_IMAGE_HELPER_SHA256_URL,
            timeout=30.0,
            headers={"User-Agent": USER_AGENT},
            follow_redirects=True,
        )
        sha_resp.raise_for_status()
        expected_sha = sha_resp.text.strip().split()[0]

        mc_root = base / "minecraft"
        mc_root.mkdir(parents=True, exist_ok=True)
        archive_path = mc_root / f".mc-image-helper-{MC_IMAGE_HELPER_VERSION}.tgz"
        staging_dir = Path(tempfile.mkdtemp(prefix=".mc-image-helper-", dir=str(mc_root)))
        try:
            download_file(MC_IMAGE_HELPER_URL, archive_path, expected_sha256=expected_sha)
            safe_extract_tar(archive_path, staging_dir)
            extracted_bin = next(staging_dir.rglob("bin/mc-image-helper"), None)
            if extracted_bin is None:
                raise RuntimeError("Downloaded mc-image-helper archive did not contain bin/mc-image-helper.")
            extracted_home = extracted_bin.parent.parent
            if target_dir.exists():
                shutil.rmtree(target_dir)
            os.replace(extracted_home, target_dir)
            os.chmod(helper_bin, 0o755)
            LOG.info("Cached mc-image-helper %s at %s", MC_IMAGE_HELPER_VERSION, target_dir)
            return helper_bin
        finally:
            archive_path.unlink(missing_ok=True)
            shutil.rmtree(staging_dir, ignore_errors=True)


def _run_helper(
    helper_bin: Path,
    helper_java: Path,
    args: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
) -> None:
    run_env = dict(env)
    java_home = str(helper_java.parent.parent)
    run_env["JAVA_HOME"] = java_home
    run_env["PATH"] = f"{helper_java.parent}:{run_env.get('PATH', '')}"
    cmd = [str(helper_bin), *args]
    LOG.info("Running mc-image-helper %s", args[0] if args else "")
    subprocess.run(cmd, cwd=str(cwd), env=run_env, check=True)


def _resolve_mojang_version(requested: str) -> str:
    upper = requested.strip().upper()
    if upper not in {"LATEST", "SNAPSHOT"}:
        return requested.strip()
    response = httpx.get(MOJANG_MANIFEST_URL, timeout=20.0, headers={"User-Agent": USER_AGENT})
    response.raise_for_status()
    latest = (response.json() or {}).get("latest") or {}
    key = "snapshot" if upper == "SNAPSHOT" else "release"
    resolved = str(latest.get(key) or "").strip()
    if not resolved:
        raise RuntimeError(f"Could not resolve Mojang {upper} version.")
    return resolved


def _deploy_server_software(
    server_type: str,
    version: str,
    env: dict[str, str],
    *,
    data_dir: Path,
    helper_bin: Path,
    helper_java: Path,
) -> dict[str, str]:
    st = server_type.strip().upper()
    if st == "BUKKIT":
        st = "PAPER"

    if st == "VANILLA":
        results_file = data_dir / ".install-vanilla.env"
        _run_helper(
            helper_bin,
            helper_java,
            [
                "install-vanilla",
                f"--output-directory={data_dir}",
                f"--results-file={results_file}",
                f"--version={version}",
            ],
            cwd=data_dir,
            env=env,
        )
        return parse_env_file(results_file)

    if st == "PAPER":
        results_file = data_dir / ".paper.env"
        _run_helper(
            helper_bin,
            helper_java,
            [
                "install-paper",
                f"--output-directory={data_dir}",
                f"--results-file={results_file}",
                "--project=paper",
                f"--version={version}",
                "--clean-libraries",
            ],
            cwd=data_dir,
            env=env,
        )
        return parse_env_file(results_file)

    if st == "PURPUR":
        results_file = data_dir / ".purpur.env"
        _run_helper(
            helper_bin,
            helper_java,
            [
                "install-purpur",
                f"--output-directory={data_dir}",
                f"--results-file={results_file}",
                f"--version={version}",
                "--build=LATEST",
                "--clean-libraries",
            ],
            cwd=data_dir,
            env=env,
        )
        return parse_env_file(results_file)

    if st == "FABRIC":
        results_file = data_dir / ".install-fabric.env"
        _run_helper(
            helper_bin,
            helper_java,
            [
                "install-fabric-loader",
                f"--output-directory={data_dir}",
                f"--results-file={results_file}",
                f"--minecraft-version={version}",
                "--installer-version=LATEST",
                "--loader-version=LATEST",
            ],
            cwd=data_dir,
            env=env,
        )
        return parse_env_file(results_file)

    if st == "FORGE":
        results_file = data_dir / ".install-forge.env"
        _run_helper(
            helper_bin,
            helper_java,
            [
                "install-forge",
                f"--output-directory={data_dir}",
                f"--results-file={results_file}",
                f"--minecraft-version={version}",
                "--forge-version=RECOMMENDED",
            ],
            cwd=data_dir,
            env=env,
        )
        return parse_env_file(results_file)

    if st == "NEOFORGE":
        results_file = data_dir / ".install-neoforge.env"
        _run_helper(
            helper_bin,
            helper_java,
            [
                "install-neoforge",
                f"--output-directory={data_dir}",
                f"--results-file={results_file}",
                f"--minecraft-version={version}",
                "--neoforge-version=LATEST",
            ],
            cwd=data_dir,
            env=env,
        )
        return parse_env_file(results_file)

    if st == "QUILT":
        results_file = data_dir / ".quilt.env"
        _run_helper(
            helper_bin,
            helper_java,
            [
                "install-quilt",
                f"--output-directory={data_dir}",
                f"--results-file={results_file}",
                f"--minecraft-version={version}",
                "--loader-version=LATEST",
                "--installer-version=LATEST",
            ],
            cwd=data_dir,
            env=env,
        )
        return parse_env_file(results_file)

    if st == "MODRINTH":
        modpack = str(env.get("MODRINTH_MODPACK") or "").strip()
        if not modpack:
            raise RuntimeError("MODRINTH_MODPACK must be set for MODRINTH server type.")
        results_file = data_dir / ".install-modrinth.env"
        args = [
            "install-modrinth-modpack",
            f"--results-file={results_file}",
            f"--project={modpack}",
            f"--output-directory={data_dir}",
        ]
        modrinth_version = str(env.get("MODRINTH_VERSION") or "").strip()
        if modrinth_version:
            args.append(f"--version={modrinth_version}")
        if version.upper() not in {"LATEST", "SNAPSHOT"}:
            args.append(f"--game-version={version}")
        _run_helper(helper_bin, helper_java, args, cwd=data_dir, env=env)
        return parse_env_file(results_file)

    if st == "AUTO_CURSEFORGE":
        results_file = data_dir / ".install-curseforge.env"
        args = [
            "install-curseforge",
            f"--results-file={results_file}",
            f"--output-directory={data_dir}",
            "--use-http2=false",
        ]
        if env.get("CF_MODPACK_MANIFEST"):
            args.append(f"--modpack-manifest={env['CF_MODPACK_MANIFEST']}")
        if env.get("CF_SLUG"):
            args.append(f"--slug={env['CF_SLUG']}")
        if env.get("CF_FILE_ID"):
            args.append(f"--file-id={env['CF_FILE_ID']}")
        _run_helper(helper_bin, helper_java, args, cwd=data_dir, env=env)
        return parse_env_file(results_file)

    raise RuntimeError(f"Unsupported Minecraft Java server type: {server_type!r}")


def _loader_for_content(server_type: str, deploy_results: dict[str, str]) -> str:
    candidate = str(deploy_results.get("TYPE") or server_type or "").strip().lower()
    mapping = {
        "bukkit": "bukkit",
        "paper": "paper",
        "purpur": "purpur",
        "fabric": "fabric",
        "forge": "forge",
        "neoforge": "neoforge",
        "quilt": "quilt",
    }
    return mapping.get(candidate, "")


def _safe_plugin_filename(url: str, content_disposition: str = "") -> str:
    if content_disposition:
        match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', content_disposition, re.IGNORECASE)
        if match:
            candidate = Path(unquote(match.group(1))).name
            cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", candidate).strip("._")
            if cleaned:
                return cleaned if cleaned.lower().endswith(".jar") else f"{cleaned}.jar"
    parsed = urlsplit(url)
    parts = [part for part in parsed.path.split("/") if part]
    if parsed.hostname == "download.geysermc.org" and len(parts) >= 3 and parts[1] == "projects":
        project = re.sub(r"[^A-Za-z0-9_-]+", "", parts[2])
        if project:
            return f"{project}-spigot.jar"
    raw_name = unquote(parts[-1]) if parts else "plugin.jar"
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("._") or "plugin"
    return cleaned if cleaned.lower().endswith(".jar") else f"{cleaned}.jar"


def _sync_direct_plugins(urls_raw: str, *, data_dir: Path) -> None:
    """Download direct HTTPS plugin JARs (e.g. Geyser, Floodgate, Hangar CDN) into /data/plugins."""
    plugins_dir = data_dir / "plugins"
    index_path = data_dir / MANAGED_PLUGINS_INDEX
    previous: dict[str, str] = {}
    if index_path.is_file():
        try:
            loaded = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                previous = {str(k): str(v) for k, v in loaded.items()}
        except (OSError, ValueError):
            previous = {}

    wanted_urls = [line.strip() for line in urls_raw.splitlines() if line.strip()]
    if not wanted_urls and not previous:
        return

    plugins_dir.mkdir(parents=True, exist_ok=True)
    current: dict[str, str] = {}
    for url in wanted_urls:
        clean_url = ensure_https_url(url)
        with httpx.Client(follow_redirects=True, timeout=120.0, headers={"User-Agent": USER_AGENT}) as client:
            with client.stream("GET", clean_url) as response:
                response.raise_for_status()
                ensure_https_url(str(response.url))
                filename = _safe_plugin_filename(str(response.url), response.headers.get("content-disposition", ""))
                dest = plugins_dir / filename
                fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".part", dir=str(plugins_dir))
                tmp_path = Path(tmp_name)
                os.close(fd)
                try:
                    with tmp_path.open("wb") as out:
                        for chunk in response.iter_bytes(chunk_size=1024 * 128):
                            if chunk:
                                out.write(chunk)
                    os.replace(tmp_path, dest)
                except Exception:
                    tmp_path.unlink(missing_ok=True)
                    raise
                current[clean_url] = filename
                LOG.info("Installed plugin %s", filename)

    kept_files = set(current.values())
    for old_filename in set(previous.values()) - kept_files:
        old_path = plugins_dir / Path(old_filename).name
        if old_path.is_file():
            old_path.unlink(missing_ok=True)

    index_path.write_text(json.dumps(current, indent=2), encoding="utf-8")


def _install_additional_content(
    env: dict[str, str],
    server_type: str,
    version: str,
    deploy_results: dict[str, str],
    *,
    data_dir: Path,
    helper_bin: Path,
    helper_java: Path,
) -> None:
    mc_version = str(deploy_results.get("VERSION") or version or "LATEST").strip()
    if mc_version.upper() in {"LATEST", "SNAPSHOT"}:
        try:
            mc_version = _resolve_mojang_version(mc_version)
        except Exception:
            LOG.warning("Could not resolve Mojang version %s; passing as-is.", mc_version)
    loader = _loader_for_content(server_type, deploy_results)

    modrinth_projects = str(env.get("MODRINTH_PROJECTS") or "").strip()
    if modrinth_projects:
        args = [
            "modrinth",
            f"--output-directory={data_dir}",
            f"--world-directory={env.get('LEVEL') or 'world'}",
            f"--projects={modrinth_projects}",
            f"--game-version={mc_version}",
            f"--loader={loader or 'paper'}",
        ]
        _run_helper(helper_bin, helper_java, args, cwd=data_dir, env=env)

    cf_files = [line.strip() for line in str(env.get("CURSEFORGE_FILES") or "").splitlines() if line.strip()]
    if cf_files:
        args = [
            "curseforge-files",
            f"--output-directory={data_dir}",
            f"--game-version={mc_version}",
        ]
        if loader in {"forge", "fabric", "quilt", "neoforge"}:
            args.append(f"--mod-loader={loader}")
        args.extend(cf_files)
        _run_helper(helper_bin, helper_java, args, cwd=data_dir, env=env)

    _sync_direct_plugins(str(env.get("PLUGINS") or ""), data_dir=data_dir)


def _sync_users_and_icon(
    env: dict[str, str],
    *,
    data_dir: Path,
    helper_bin: Path,
    helper_java: Path,
) -> None:
    icon_src = str(env.get("ICON") or "").strip()
    if icon_src and is_truthy(env.get("OVERRIDE_ICON")):
        src_path = Path(icon_src)
        if src_path.is_file():
            shutil.copy2(src_path, data_dir / "server-icon.png")

    ops_entries = [line.strip() for line in str(env.get("OPS") or "").splitlines() if line.strip()]
    existing_ops = str(env.get("EXISTING_OPS_FILE") or "SYNCHRONIZE").strip().upper()
    if ops_entries:
        try:
            _run_helper(
                helper_bin,
                helper_java,
                [
                    "manage-users",
                    f"--output-directory={data_dir}",
                    "--type=JAVA_OPS",
                    f"--existing={existing_ops}",
                    ",".join(ops_entries),
                ],
                cwd=data_dir,
                env=env,
            )
        except subprocess.CalledProcessError:
            LOG.warning("Could not synchronize ops.json via mc-image-helper; continuing with existing ops.")
    elif existing_ops == "SYNCHRONIZE" and "OPS" in env:
        (data_dir / "ops.json").write_text("[]\n", encoding="utf-8")

    wl_entries = [line.strip() for line in str(env.get("WHITELIST") or "").splitlines() if line.strip()]
    existing_wl = str(env.get("EXISTING_WHITELIST_FILE") or "SYNCHRONIZE").strip().upper()
    if wl_entries:
        try:
            _run_helper(
                helper_bin,
                helper_java,
                [
                    "manage-users",
                    f"--output-directory={data_dir}",
                    "--type=JAVA_WHITELIST",
                    f"--existing={existing_wl}",
                    ",".join(wl_entries),
                ],
                cwd=data_dir,
                env=env,
            )
        except subprocess.CalledProcessError:
            LOG.warning("Could not synchronize whitelist.json via mc-image-helper; continuing with existing whitelist.")
    elif existing_wl == "SYNCHRONIZE" and is_truthy(env.get("ENABLE_WHITELIST")):
        (data_dir / "whitelist.json").write_text("[]\n", encoding="utf-8")


def _configure_server_properties(env: dict[str, str], *, data_dir: Path) -> str:
    rcon_password = str(env.get("RCON_PASSWORD") or "").strip()
    updates: dict[str, str] = {
        "server-port": "25565",
        "motd": str(env.get("MOTD") or "Minecraft Server"),
        "online-mode": str(is_truthy(env.get("ONLINE_MODE", "TRUE"))).lower(),
        "level-name": str(env.get("LEVEL") or "world"),
        "level-seed": str(env.get("SEED") or ""),
        "gamemode": str(env.get("MODE") or "survival").lower(),
        "difficulty": str(env.get("DIFFICULTY") or "easy").lower(),
        "max-players": str(env.get("MAX_PLAYERS") or "10"),
        "pvp": str(is_truthy(env.get("PVP", "true"))).lower(),
        "op-permission-level": str(env.get("OP_PERMISSION_LEVEL") or "4"),
        "white-list": str(is_truthy(env.get("ENABLE_WHITELIST", "false"))).lower(),
        "enforce-whitelist": str(is_truthy(env.get("ENFORCE_WHITELIST", "false"))).lower(),
        "enable-rcon": str(is_truthy(env.get("ENABLE_RCON", "true"))).lower(),
        "rcon.port": str(RCON_PORT),
        "rcon.password": rcon_password,
        "resource-pack": str(env.get("RESOURCE_PACK") or ""),
        "resource-pack-sha1": str(env.get("RESOURCE_PACK_SHA1") or ""),
        "require-resource-pack": str(is_truthy(env.get("RESOURCE_PACK_ENFORCE", "false"))).lower(),
    }
    if "ENFORCE_SECURE_PROFILE" in env:
        updates["enforce-secure-profile"] = str(is_truthy(env.get("ENFORCE_SECURE_PROFILE"))).lower()
    update_properties_file(data_dir / "server.properties", updates)
    return rcon_password


def _write_rcon_state(port: int, password: str) -> None:
    payload = json.dumps({"host": "127.0.0.1", "port": port, "password": password})
    fd = os.open(str(RCON_STATE_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
    except Exception:
        RCON_STATE_FILE.unlink(missing_ok=True)
        raise


def _resolve_launch_command(
    server_entry: str,
    server_java: Path,
    init_mem: str,
    max_mem: str,
    *,
    data_dir: Path,
) -> list[str]:
    entry = server_entry.strip()
    if not entry:
        raise RuntimeError("Server deployment did not produce a launchable SERVER entrypoint.")

    if entry.endswith("run.sh") or Path(entry).name == "run.sh":
        user_jvm_args = data_dir / "user_jvm_args.txt"
        user_jvm_args.write_text(f"-Xms{init_mem}\n-Xmx{max_mem}\n", encoding="utf-8")
        return ["bash", entry, "nogui"]

    if entry.startswith("@"):
        return [str(server_java), f"-Xms{init_mem}", f"-Xmx{max_mem}", entry, "nogui"]

    if entry.endswith(".txt") and Path(entry).is_file():
        return [str(server_java), f"-Xms{init_mem}", f"-Xmx{max_mem}", f"@{entry}", "nogui"]

    return [str(server_java), f"-Xms{init_mem}", f"-Xmx{max_mem}", "-jar", entry, "nogui"]


def run() -> int:
    """Provision Java + Minecraft server files on demand and run the JVM."""
    env = dict(os.environ)
    data_dir = DATA_DIR
    data_dir.mkdir(parents=True, exist_ok=True)

    if not is_truthy(env.get("EULA")):
        LOG.error("EULA must be accepted (EULA=TRUE) before starting Minecraft.")
        return 1
    (data_dir / "eula.txt").write_text("eula=true\n", encoding="utf-8")

    requested_java = resolve_java_major(env.get("GSM_JAVA_VERSION", "auto"))
    helper_java = ensure_java_runtime(HELPER_JAVA_VERSION)
    server_java = helper_java if requested_java == HELPER_JAVA_VERSION else ensure_java_runtime(requested_java)
    helper_bin = ensure_mc_image_helper()

    server_type = str(env.get("TYPE") or "VANILLA").strip().upper()
    version = str(env.get("VERSION") or "LATEST").strip() or "LATEST"

    deploy_results = _deploy_server_software(
        server_type,
        version,
        env,
        data_dir=data_dir,
        helper_bin=helper_bin,
        helper_java=helper_java,
    )
    _install_additional_content(
        env,
        server_type,
        version,
        deploy_results,
        data_dir=data_dir,
        helper_bin=helper_bin,
        helper_java=helper_java,
    )
    _sync_users_and_icon(env, data_dir=data_dir, helper_bin=helper_bin, helper_java=helper_java)
    rcon_password = _configure_server_properties(env, data_dir=data_dir)
    if rcon_password:
        _write_rcon_state(RCON_PORT, rcon_password)

    init_mem = str(env.get("INIT_MEMORY") or "1024M").strip()
    max_mem = str(env.get("MAX_MEMORY") or "4096M").strip()
    server_entry = str(deploy_results.get("SERVER") or "").strip()
    if not server_entry:
        # Fallback: locate a jar in /data if a custom/existing deployment omitted SERVER.
        jars = sorted(data_dir.glob("*.jar"))
        if jars:
            server_entry = str(jars[0])
    cmd = _resolve_launch_command(server_entry, server_java, init_mem, max_mem, data_dir=data_dir)

    run_env = dict(env)
    run_env["JAVA_HOME"] = str(server_java.parent.parent)
    run_env["PATH"] = f"{server_java.parent}:{run_env.get('PATH', '')}"

    LOG.info("Starting Minecraft Java server (%s, Java %s)...", server_type, requested_java)
    proc = subprocess.Popen(cmd, cwd=str(data_dir), env=run_env, stdin=subprocess.PIPE)

    def _graceful_stop(signum: int, _frame: Any) -> None:
        LOG.info("Received signal %s; stopping Minecraft server gracefully...", signum)
        stopped_via_rcon = False
        if rcon_password:
            try:
                send_rcon_command("127.0.0.1", RCON_PORT, rcon_password, "stop", timeout=5.0)
                stopped_via_rcon = True
            except Exception:
                pass
        if not stopped_via_rcon and proc.stdin and not proc.stdin.closed:
            try:
                proc.stdin.write(b"stop\n")
                proc.stdin.flush()
            except OSError:
                pass

    signal.signal(signal.SIGTERM, _graceful_stop)
    signal.signal(signal.SIGINT, _graceful_stop)

    try:
        return proc.wait()
    finally:
        RCON_STATE_FILE.unlink(missing_ok=True)


def send_console(command: str) -> str:
    """Execute a console command inside a running Minecraft Java container via RCON."""
    if not RCON_STATE_FILE.is_file():
        raise RuntimeError("Minecraft RCON is not ready yet.")
    state = json.loads(RCON_STATE_FILE.read_text(encoding="utf-8"))
    return send_rcon_command(
        str(state.get("host") or "127.0.0.1"),
        int(state.get("port") or RCON_PORT),
        str(state.get("password") or ""),
        command,
    )
