"""Minimal, dependency-free Source RCON client for game server console commands."""

from __future__ import annotations

import socket
import struct

PACKET_TYPE_RESPONSE = 0
PACKET_TYPE_COMMAND = 2
PACKET_TYPE_AUTH = 3
MAX_PACKET_SIZE = 1024 * 1024


def _encode_packet(request_id: int, packet_type: int, payload: str) -> bytes:
    body = struct.pack("<ii", request_id, packet_type) + payload.encode("utf-8") + b"\x00\x00"
    return struct.pack("<i", len(body)) + body


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ConnectionError("RCON connection closed unexpectedly.")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_packet(sock: socket.socket) -> tuple[int, int, str]:
    header = _recv_exact(sock, 4)
    (length,) = struct.unpack("<i", header)
    if length < 10 or length > MAX_PACKET_SIZE:
        raise ValueError(f"Invalid RCON packet length: {length}")
    body = _recv_exact(sock, length)
    request_id, packet_type = struct.unpack("<ii", body[:8])
    payload = body[8:-2].decode("utf-8", errors="replace")
    return request_id, packet_type, payload


def send_rcon_command(
    host: str,
    port: int,
    password: str,
    command: str,
    *,
    timeout: float = 10.0,
) -> str:
    """Authenticate over Source RCON and execute a single command."""
    with socket.create_connection((host, int(port)), timeout=timeout) as sock:
        sock.settimeout(timeout)

        # Authenticate
        auth_id = 1
        sock.sendall(_encode_packet(auth_id, PACKET_TYPE_AUTH, password))
        while True:
            resp_id, resp_type, _ = _read_packet(sock)
            if resp_id == -1:
                raise PermissionError("RCON authentication failed.")
            if resp_type == PACKET_TYPE_COMMAND and resp_id == auth_id:
                break
            if resp_type == PACKET_TYPE_RESPONSE and resp_id == auth_id:
                # Some servers emit an empty response packet before auth response; wait for auth ack.
                continue

        # Execute command
        cmd_id = 2
        sock.sendall(_encode_packet(cmd_id, PACKET_TYPE_COMMAND, command))
        parts: list[str] = []
        first_id, _, first_payload = _read_packet(sock)
        if first_id == cmd_id:
            parts.append(first_payload)

        # Read any follow-up fragments for large responses using a short idle timeout.
        if len(first_payload.encode("utf-8")) >= 3800:
            sock.settimeout(0.25)
            while True:
                try:
                    next_id, _, next_payload = _read_packet(sock)
                except (TimeoutError, socket.timeout, ConnectionError):
                    break
                if next_id != cmd_id:
                    break
                parts.append(next_payload)
                if len(next_payload.encode("utf-8")) < 3800:
                    break

        return "".join(parts)
