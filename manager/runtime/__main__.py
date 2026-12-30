"""Container entrypoint for running managed game servers and console commands."""

from __future__ import annotations

import logging
import sys

from . import get_game_runtime


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 2:
        print("Usage: python -m manager.runtime <run|console> <game_id> [command]", file=sys.stderr)
        return 2

    action = args[0].strip().lower()
    game_id = args[1].strip().lower()
    try:
        runtime = get_game_runtime(game_id)
    except KeyError as err:
        print(str(err), file=sys.stderr)
        return 2

    if action == "run":
        return int(runtime.run() or 0)

    if action == "console":
        command = " ".join(args[2:]).strip()
        if not command:
            print("Console command must not be empty.", file=sys.stderr)
            return 2
        try:
            output = runtime.send_console(command)
        except Exception as err:
            print(str(err), file=sys.stderr)
            return 1
        if output:
            sys.stdout.write(output)
            if not output.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()
        return 0

    print(f"Unsupported runtime action: {action}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
