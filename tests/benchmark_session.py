"""Exercise Tk project switches and recovery writes in an isolated profile."""
import gc
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import threading
import time
import tkinter as tk
import tracemalloc
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import editor_core as core
from editor_ui_v2 import EditorApp


def main():
    with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, LOCALAPPDATA=folder):
        root = tk.Tk()
        root.withdraw()
        app = EditorApp(root)
        try:
            root.update()
            app.media_executor.submit(lambda: None).result(timeout=5)
            workers = threading.active_count()
            project = core.fresh()
            project["texts"] = [dict(id=str(i), text=f"문구 {i}", start=i*30, end=(i+1)*30,
                                     x=960, y=540, width=600, size=32) for i in range(100)]
            path = Path(folder) / "test.json"
            core.save_project(project, path)
            durations, memory = [], []
            tracemalloc.start()
            for index in range(100):
                start = time.perf_counter()
                app._adopt_project(core.load_project(path), path)
                root.update()
                durations.append(1000 * (time.perf_counter() - start))
                if (index+1) % 25 == 0:
                    app.media_executor.submit(lambda: None).result(timeout=5)
                    gc.collect()
                    memory.append(tracemalloc.get_traced_memory()[0])
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            assert app.project == project
            assert threading.active_count() == workers
            app.dirty = True
            with patch.object(app.recovery, "save", wraps=app.recovery.save) as save:
                for _ in range(10):
                    root.after_cancel(app._recovery_timer)
                    app._save_recovery()
                assert save.call_count == 1
                assert core.load_project(app.recovery.path) == project
            print(json.dumps(dict(switches=len(durations), captions=len(project["texts"]),
                                  median_ms=statistics.median(durations),
                                  p95_ms=statistics.quantiles(durations, n=100, method="inclusive")[94],
                                  python_bytes_every_25=memory, peak_python_bytes=peak,
                                  threads_start=workers, threads_end=threading.active_count(),
                                  recovery_checks=10, writes=save.call_count)))
        finally:
            app._dispose_videos()
            app.media_executor.shutdown(wait=True)
            for timer in root.tk.call("after", "info"):
                root.after_cancel(timer)
            root.destroy()


if __name__ == "__main__":
    main()
