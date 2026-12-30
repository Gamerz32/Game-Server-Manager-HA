"""Game-agnostic runtime registry for launching managed game servers inside MANAGER_IMAGE."""

from __future__ import annotations

from typing import Callable, NamedTuple

from . import minecraft_bedrock, minecraft_java


class GameRuntime(NamedTuple):
    run: Callable[[], int]
    send_console: Callable[[str], str]


_RUNTIMES: dict[str, GameRuntime] = {
    "minecraft": GameRuntime(run=minecraft_java.run, send_console=minecraft_java.send_console),
    "minecraft_bedrock": GameRuntime(run=minecraft_bedrock.run, send_console=minecraft_bedrock.send_console),
}


def get_game_runtime(game_id: str) -> GameRuntime:
    key = str(game_id or "").strip().lower()
    if key not in _RUNTIMES:
        raise KeyError(f"No runtime runner is registered for game '{key}'.")
    return _RUNTIMES[key]


__all__ = ["GameRuntime", "get_game_runtime"]
