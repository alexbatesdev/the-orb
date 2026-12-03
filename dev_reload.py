from __future__ import annotations

import _thread
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Sequence


ROOT = Path(__file__).resolve().parent
WATCHED_SUFFIXES = {".py", ".json", ".sql", ".txt"}
POLL_INTERVAL = 1.0
SHUTDOWN_TIMEOUT = 10.0


def snapshot(root: Path) -> dict[Path, tuple[int, int]]:
    files = [root / "bot.py", root / ".env"]
    package = root / "wisest_wizard"

    def raise_walk_error(error: OSError) -> None:
        raise error

    for directory, subdirectories, names in os.walk(package, onerror=raise_walk_error):
        subdirectories[:] = [
            name for name in subdirectories if name != "__pycache__"
        ]
        files.extend(
            Path(directory) / name
            for name in names
            if Path(name).suffix in WATCHED_SUFFIXES
        )
    result: dict[Path, tuple[int, int]] = {}
    for path in files:
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        result[path] = (stat.st_mtime_ns, stat.st_size)
    return result


def start_child(command: Sequence[str], root: Path) -> subprocess.Popen[bytes]:
    if os.name == "nt":
        return subprocess.Popen(
            command, cwd=root, stdin=subprocess.PIPE,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    return subprocess.Popen(
        command, cwd=root, stdin=subprocess.PIPE, start_new_session=True
    )


def stop_child(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is not None:
        if child.stdin is not None:
            child.stdin.close()
        return
    if child.stdin is None:
        raise RuntimeError("Reloaded bot has no shutdown control pipe.")
    try:
        child.stdin.write(b"stop\n")
        child.stdin.flush()
    except BrokenPipeError:
        pass
    try:
        child.wait(timeout=SHUTDOWN_TIMEOUT)
    except subprocess.TimeoutExpired:
        print("Bot did not shut down in time; terminating it.", file=sys.stderr, flush=True)
        child.terminate()
        try:
            child.wait(timeout=SHUTDOWN_TIMEOUT)
        except subprocess.TimeoutExpired:
            print("Bot did not terminate; killing it.", file=sys.stderr, flush=True)
            child.kill()
            child.wait()
    finally:
        child.stdin.close()


def watch(
    root: Path,
    command: Sequence[str],
    stop: threading.Event,
    *,
    interval: float = POLL_INTERVAL,
) -> None:
    previous = snapshot(root)
    child = start_child(command, root)
    reported_exit = False
    try:
        print("Watching bot files for changes. Press Ctrl+C to stop.", flush=True)
        while not stop.wait(interval):
            current = snapshot(root)
            if current != previous:
                print("Bot files changed; restarting.", flush=True)
                stop_child(child)
                previous = current
                child = start_child(command, root)
                reported_exit = False
            elif child.poll() is not None and not reported_exit:
                print(
                    f"Bot exited with status {child.returncode}; "
                    "waiting for a file change to restart.",
                    file=sys.stderr,
                    flush=True,
                )
                reported_exit = True
    finally:
        stop_child(child)


def run_child() -> None:
    def wait_for_shutdown() -> None:
        sys.stdin.buffer.readline()
        _thread.interrupt_main()

    threading.Thread(target=wait_for_shutdown, daemon=True).start()
    from wisest_wizard.app import run

    run()


if __name__ == "__main__":
    if sys.argv[1:] == ["--child"]:
        run_child()
    elif len(sys.argv) == 1:
        try:
            watch(ROOT, [sys.executable, "-u", __file__, "--child"], threading.Event())
        except KeyboardInterrupt:
            print("Stopping reload watcher.", flush=True)
    else:
        raise SystemExit("Usage: dev_reload.py")
