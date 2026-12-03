import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import dev_reload


class ReloadTests(unittest.TestCase):
    def wait_for(self, condition, message: str) -> None:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.05)
        self.fail(message)

    def test_snapshot_watches_source_config_additions_and_deletions_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "wisest_wizard"
            package.mkdir()
            source = package / "app.py"
            source.write_text("first", encoding="utf-8")
            initial = dev_reload.snapshot(root)
            cache = package / "__pycache__"
            cache.mkdir()
            (cache / "app.py").write_text("ignored", encoding="utf-8")
            (root / "database.sqlite3").write_text("ignored", encoding="utf-8")
            self.assertEqual(dev_reload.snapshot(root), initial)
            source.write_text("second version", encoding="utf-8")
            changed = dev_reload.snapshot(root)
            self.assertNotEqual(changed, initial)
            env = root / ".env"
            env.write_text("TEST=1", encoding="utf-8")
            self.assertIn(env, dev_reload.snapshot(root))
            source.unlink()
            self.assertNotIn(source, dev_reload.snapshot(root))

    def test_watcher_stops_old_process_before_starting_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "wisest_wizard").mkdir()
            source = root / "wisest_wizard" / "app.py"
            source.write_text("first", encoding="utf-8")
            events = root / "events.log"
            code = (
                "import os, pathlib, sys; "
                "p = pathlib.Path(sys.argv[1]); "
                "f = p.open('a'); f.write('start\\n'); f.flush(); "
                "sys.stdin.readline(); f.write('stop\\n'); f.flush(); f.close()"
            )
            stop = threading.Event()
            errors: list[BaseException] = []

            def run_watcher() -> None:
                try:
                    dev_reload.watch(
                        root, [sys.executable, "-u", "-c", code, str(events)],
                        stop, interval=0.05,
                    )
                except BaseException as error:
                    errors.append(error)

            watcher = threading.Thread(target=run_watcher)
            watcher.start()
            try:
                self.wait_for(
                    lambda: events.exists() and events.read_text().count("start") == 1,
                    "Initial child did not start",
                )
                source.write_text("second version", encoding="utf-8")
                self.wait_for(
                    lambda: events.read_text().count("start") == 2,
                    "Replacement child did not start",
                )
            finally:
                stop.set()
                watcher.join(timeout=15)
            self.assertFalse(watcher.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(
                events.read_text().splitlines(), ["start", "stop", "start", "stop"]
            )

    def test_child_shutdown_pipe_interrupts_main_and_runs_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "cleanup.txt"
            code = (
                "import asyncio, pathlib, sys; import dev_reload; "
                "import wisest_wizard.app as app\n"
                "async def main():\n"
                "    try:\n"
                "        print('ready', flush=True)\n"
                "        while True: await asyncio.sleep(0.05)\n"
                "    finally:\n"
                "        pathlib.Path(sys.argv[1]).write_text('clean')\n"
                "def run():\n"
                "    try: asyncio.run(main())\n"
                "    except KeyboardInterrupt: pass\n"
                "app.run = run\n"
                "dev_reload.run_child()\n"
            )
            child = subprocess.Popen(
                [sys.executable, "-u", "-c", code, str(marker)],
                cwd=dev_reload.ROOT,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
            try:
                self.assertEqual(child.stdout.readline().strip(), b"ready")
                dev_reload.stop_child(child)
                self.assertEqual(child.returncode, 0)
                self.assertEqual(marker.read_text(), "clean")
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
                if child.stdout is not None:
                    child.stdout.close()
