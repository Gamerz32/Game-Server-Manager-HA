from __future__ import annotations

import io
import json
import os
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import uuid
import zipfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from manager import main
from manager.games.minecraft import MINECRAFT_DRIVER
from manager.games.minecraft_bedrock import MINECRAFT_BEDROCK_DRIVER
from manager.runtime import common as rt_common
from manager.runtime import get_game_runtime
from manager.runtime import minecraft_bedrock as rt_bedrock
from manager.runtime import minecraft_java as rt_java
from manager.runtime import rcon as rt_rcon


class ManagerImageContainerTests(unittest.TestCase):
    def test_drivers_use_managed_runtime_entrypoints_and_console(self) -> None:
        self.assertEqual(
            MINECRAFT_DRIVER.entrypoint_for({"server_type": "PAPER"}),
            ["python", "-m", "manager.runtime", "run", "minecraft"],
        )
        self.assertEqual(
            MINECRAFT_BEDROCK_DRIVER.entrypoint_for({"server_type": "BEDROCK"}),
            ["python", "-m", "manager.runtime", "run", "minecraft_bedrock"],
        )
        env = MINECRAFT_DRIVER.environment_for({"java_version": "17", "server_type": "VANILLA"}, {})
        self.assertEqual(env["GSM_JAVA_VERSION"], "17")

        fake_container = Mock()
        fake_container.exec_run.return_value = Mock(output=b"There are 2 of a max of 10 players online")
        out = MINECRAFT_DRIVER.send_console_command(fake_container, "list")
        self.assertIn("2 of a max", out)
        fake_container.exec_run.assert_called_once_with(
            ["python", "-m", "manager.runtime", "console", "minecraft", "list"],
            stdout=True,
            stderr=True,
            demux=False,
        )

        fake_bedrock = Mock()
        fake_bedrock.exec_run.return_value = Mock(output=b"There are 1/10 players online:")
        out_bedrock = MINECRAFT_BEDROCK_DRIVER.send_console_command(fake_bedrock, "list")
        self.assertIn("1/10", out_bedrock)
        fake_bedrock.exec_run.assert_called_once_with(
            ["python", "-m", "manager.runtime", "console", "minecraft_bedrock", "list"],
            stdout=True,
            stderr=True,
            demux=False,
        )

    def test_run_container_uses_manager_image_and_mounts_runtimes_without_pulling(self) -> None:
        server_id = str(uuid.uuid4())
        addon_image = "local/amd64-addon-game_server_manager:3.0.5"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            servers_dir = tmp_path / "servers"
            server_path = servers_dir / server_id
            server_path.mkdir(parents=True)
            (server_path / "server.json").write_text(
                json.dumps({
                    "id": server_id,
                    "name": "Managed Java",
                    "game_id": "minecraft",
                    "server_type": "PAPER",
                    "java_version": "21",
                    "minecraft_version": "1.21.4",
                    "port": 25565,
                    "desired_state": "running",
                    "force_stopped": False,
                }),
                encoding="utf-8",
            )

            created_container = Mock()
            fake_cli = Mock()
            fake_cli.containers.create.return_value = created_container

            with (
                patch.object(main, "DATA_DIR", tmp_path),
                patch.object(main, "SERVERS_DIR", servers_dir),
                patch.object(main, "HOST_DATA_SOURCE", tmp_path),
                patch.object(main, "MANAGER_IMAGE", addon_image),
                patch.object(main, "SHUTTING_DOWN", False),
                patch.object(main, "docker_client", return_value=fake_cli),
                patch.object(main, "get_container", side_effect=main.NotFound("missing")),
                patch.object(main, "settings", return_value={}),
                patch.object(main, "current_curseforge_api_key", return_value=""),
                patch.object(main.threading, "Thread"),
            ):
                main.run_container(server_id)

            fake_cli.images.pull.assert_not_called()
            fake_cli.containers.create.assert_called_once()
            kwargs = fake_cli.containers.create.call_args.kwargs
            self.assertEqual(kwargs["image"], addon_image)
            self.assertEqual(kwargs["entrypoint"], ["python", "-m", "manager.runtime", "run", "minecraft"])
            volumes = kwargs["volumes"]
            self.assertEqual(volumes[str((tmp_path / "servers" / server_id / "data").resolve())], {"bind": "/data", "mode": "rw"})
            self.assertEqual(volumes[str((tmp_path / "runtimes").resolve())], {"bind": "/runtimes", "mode": "rw"})
            created_container.start.assert_called_once()

    def test_migrate_unsupported_containers_replaces_only_legacy_managed_game_containers(self) -> None:
        addon_image = "local/amd64-addon-game_server_manager:3.0.5"

        def make_container(name: str, image: str, status: str, labels: dict[str, str]) -> Mock:
            c = Mock()
            c.name = name
            c.status = status
            c.attrs = {"Config": {"Image": image, "Labels": labels}}
            return c

        legacy_java = make_container(
            "ha-minecraft-111",
            "itzg/minecraft-server:latest",
            "running",
            {main.MANAGER_LABEL: "true", f"{main.MANAGER_LABEL}.server_id": "111"},
        )
        legacy_bedrock = make_container(
            "ha-minecraft-bedrock-222",
            "itzg/minecraft-bedrock-server:latest",
            "exited",
            {main.MANAGER_LABEL: "true", f"{main.MANAGER_LABEL}.server_id": "222"},
        )
        already_migrated = make_container(
            "ha-minecraft-333",
            addon_image,
            "running",
            {main.MANAGER_LABEL: "true", f"{main.MANAGER_LABEL}.server_id": "333"},
        )
        gateway = make_container(
            "ha-minecraft-gateway-111",
            "old-addon-image:3.0.4",
            "running",
            {
                main.LEGACY_MINECRAFT_MANAGER_LABEL: "true",
                main.GATEWAY_LABEL: "true",
                f"{main.LEGACY_MINECRAFT_MANAGER_LABEL}.server_id": "111",
            },
        )
        unrelated = make_container("homeassistant", "ghcr.io/home-assistant/home-assistant:stable", "running", {})

        fake_cli = Mock()
        fake_cli.containers.list.return_value = [legacy_java, legacy_bedrock, already_migrated, gateway, unrelated]

        with patch.object(main, "MANAGER_IMAGE", addon_image):
            migrated = main.migrate_unsupported_containers(fake_cli)

        self.assertEqual(migrated, ["111", "222"])
        legacy_java.stop.assert_called_once_with(timeout=120)
        legacy_java.remove.assert_called_once_with(force=True)
        legacy_bedrock.stop.assert_not_called()
        legacy_bedrock.remove.assert_called_once_with(force=True)
        already_migrated.remove.assert_not_called()
        gateway.remove.assert_not_called()
        unrelated.remove.assert_not_called()


class RuntimeUnitTests(unittest.TestCase):
    def test_runtime_registry_resolves_registered_games(self) -> None:
        self.assertIsNotNone(get_game_runtime("minecraft").run)
        self.assertIsNotNone(get_game_runtime("minecraft_bedrock").run)
        with self.assertRaises(KeyError):
            get_game_runtime("unknown_game")

    def test_rcon_client_authenticates_and_executes_command(self) -> None:
        def encode(req_id: int, ptype: int, payload: str) -> bytes:
            body = struct.pack("<ii", req_id, ptype) + payload.encode("utf-8") + b"\x00\x00"
            return struct.pack("<i", len(body)) + body

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(2)

        def handle_client() -> None:
            for _ in range(2):
                conn, _ = srv.accept()
                with conn:
                    # Read auth
                    hdr = conn.recv(4)
                    (length,) = struct.unpack("<i", hdr)
                    body = conn.recv(length)
                    req_id, ptype = struct.unpack("<ii", body[:8])
                    pw = body[8:-2].decode("utf-8")
                    if ptype == rt_rcon.PACKET_TYPE_AUTH and pw == "secret123":
                        conn.sendall(encode(req_id, rt_rcon.PACKET_TYPE_COMMAND, ""))
                    else:
                        conn.sendall(encode(-1, rt_rcon.PACKET_TYPE_COMMAND, ""))
                        continue
                    # Read command
                    hdr = conn.recv(4)
                    (length,) = struct.unpack("<i", hdr)
                    body = conn.recv(length)
                    req_id, _ = struct.unpack("<ii", body[:8])
                    cmd = body[8:-2].decode("utf-8")
                    conn.sendall(encode(req_id, rt_rcon.PACKET_TYPE_RESPONSE, f"OK:{cmd}"))

        thread = threading.Thread(target=handle_client, daemon=True)
        thread.start()
        try:
            self.assertEqual(rt_rcon.send_rcon_command("127.0.0.1", port, "secret123", "list"), "OK:list")
            with self.assertRaises(PermissionError):
                rt_rcon.send_rcon_command("127.0.0.1", port, "wrong", "list")
        finally:
            srv.close()

    def test_common_security_helpers_block_unsafe_urls_and_archives(self) -> None:
        with self.assertRaises(ValueError):
            rt_common.ensure_https_url("http://example.com/file.tar.gz")
        with self.assertRaises(ValueError):
            rt_common.ensure_https_url("https://user:pass@example.com/file.tar.gz")
        self.assertEqual(rt_common.ensure_https_url("https://example.com/ok.tgz"), "https://example.com/ok.tgz")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bad_zip = tmp_path / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.txt", "nope")
            with self.assertRaises(RuntimeError):
                rt_common.safe_extract_zip(bad_zip, tmp_path / "out")

            bad_tar = tmp_path / "bad.tar.gz"
            with tarfile.open(bad_tar, "w:gz") as tf:
                info = tarfile.TarInfo(name="../escape.txt")
                data = b"nope"
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            with self.assertRaises(RuntimeError):
                rt_common.safe_extract_tar(bad_tar, tmp_path / "out2")

    def test_java_runtime_helpers_and_launch_modes(self) -> None:
        self.assertEqual(rt_java.resolve_java_major("auto"), "21")
        self.assertEqual(rt_java.resolve_java_major("8"), "8")
        with self.assertRaises(RuntimeError):
            rt_java.resolve_java_major("99")

        self.assertEqual(
            rt_java._safe_plugin_filename("https://download.geysermc.org/v2/projects/geyser/versions/latest/builds/latest/downloads/spigot"),
            "geyser-spigot.jar",
        )
        self.assertEqual(
            rt_java._safe_plugin_filename("https://hangarcdn.papermc.io/plugins/Owner/Plugin/versions/1/PAPER/MyPlugin.jar"),
            "MyPlugin.jar",
        )

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            java_bin = Path("/runtimes/java/temurin-21-amd64/bin/java")
            self.assertEqual(
                rt_java._resolve_launch_command("/data/paper.jar", java_bin, "1024M", "4096M", data_dir=data_dir),
                [str(java_bin), "-Xms1024M", "-Xmx4096M", "-jar", "/data/paper.jar", "nogui"],
            )
            self.assertEqual(
                rt_java._resolve_launch_command("/data/run.sh", java_bin, "2048M", "6144M", data_dir=data_dir),
                ["bash", "/data/run.sh", "nogui"],
            )
            self.assertIn("-Xmx6144M", (data_dir / "user_jvm_args.txt").read_text(encoding="utf-8"))

            rt_java._configure_server_properties(
                {
                    "MOTD": "Test World",
                    "MAX_PLAYERS": "12",
                    "ENABLE_RCON": "true",
                    "RCON_PASSWORD": "pw",
                    "ENFORCE_SECURE_PROFILE": "false",
                },
                data_dir=data_dir,
            )
            props = (data_dir / "server.properties").read_text(encoding="utf-8")
            self.assertIn("motd=Test World", props)
            self.assertIn("max-players=12", props)
            self.assertIn("enforce-secure-profile=false", props)
            self.assertIn("rcon.password=pw", props)

    def test_bedrock_config_and_console_bridge(self) -> None:
        self.assertEqual(
            rt_bedrock._extract_version_from_url("https://www.minecraft.net/bedrockdedicatedserver/bin-linux/bedrock-server-1.21.50.07.zip"),
            "1.21.50.07",
        )
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            with patch.object(rt_bedrock, "_resolve_xuid", side_effect=lambda x: f"xuid-{x}"):
                rt_bedrock._configure_bedrock(
                    {
                        "SERVER_NAME": "My Bedrock",
                        "SERVER_PORT": "19132",
                        "SERVER_UDP_PORTS": "192.168.1.50:19140-19155:19140-19155",
                        "OPS": "Alice",
                        "ALLOW_LIST_USERS": "Bob",
                        "ALLOW_LIST": "true",
                    },
                    data_dir=data_dir,
                )
            perms = json.loads((data_dir / "permissions.json").read_text(encoding="utf-8"))
            self.assertEqual(perms, [{"permission": "operator", "xuid": "xuid-Alice"}])
            allowlist = json.loads((data_dir / "allowlist.json").read_text(encoding="utf-8"))
            self.assertEqual(allowlist, [{"ignoresPlayerLimit": False, "name": "Bob"}])
            props = (data_dir / "server.properties").read_text(encoding="utf-8")
            self.assertIn("server-name=My Bedrock", props)
            self.assertIn("server-udp-ports=192.168.1.50:19140-19155:19140-19155", props)

            sock_path = data_dir / "console.sock"
            proc = subprocess.Popen(
                [sys.executable, "-c", "import sys\nfor line in sys.stdin:\n    print('ECHO:' + line.strip(), flush=True)\n    if line.strip() == 'stop': break\n"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            bridge = rt_bedrock._ConsoleBridge(proc, socket_path=sock_path)
            bridge.start()
            try:
                # Wait briefly for socket creation
                for _ in range(50):
                    if sock_path.exists():
                        break
                    import time
                    time.sleep(0.02)
                reply = rt_bedrock.send_console("list", socket_path=sock_path)
                self.assertIn("ECHO:list", reply)
                rt_bedrock.send_console("stop", socket_path=sock_path)
                proc.wait(timeout=5)
            finally:
                bridge.stop()


if __name__ == "__main__":
    unittest.main()
