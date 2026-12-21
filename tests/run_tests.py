"""Memory-bounded runner for the OPView unit tests (used by ctest).

`python -m unittest discover tests` keeps every widget a test leaves behind
alive until the interpreter exits. Each leaked plot view holds a QtWebEngine
page, so the whole suite in one process grew to ~1,200 QtWebEngineProcess
children and was killed by systemd-oomd. This runner:

* limits Chromium to one renderer process (--renderer-process-limit=1),
* closes and deletes the top-level widgets each test leaves behind,
* runs every test module in its own child process, so renderers and leaks
  die with the module, and a crash names the module it happened in.

Usage (from the repository root):
    python tests/run_tests.py                  # all tests/test_*.py, one process each
    python tests/run_tests.py test_heatmap_orientation [test_units ...]  # in-process
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
_RENDERER_FLAG = "--renderer-process-limit=1"


def _limit_renderers() -> None:
    flags = os.environ.get("QTWEBENGINE_CHROMIUM_FLAGS", "")
    if "--renderer-process-limit" not in flags:
        os.environ["QTWEBENGINE_CHROMIUM_FLAGS"] = f"{flags} {_RENDERER_FLAG}".strip()
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _top_level_widgets() -> set:
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError:
        return set()
    if QApplication.instance() is None:
        return set()
    return set(QApplication.topLevelWidgets())


def _delete_widgets(widgets) -> None:
    if not widgets:
        return
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication

    for widget in widgets:
        try:
            widget.close()
            widget.deleteLater()
        except RuntimeError:  # C++ object already gone
            pass
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    QApplication.processEvents()


class _CleanupResult(unittest.TextTestResult):
    """Delete the top-level widgets a test created once it has finished.

    Widgets created in setUpClass exist before startTest and are kept for the
    rest of the class; they are deleted at the end of the module run.
    """

    def startTest(self, test):
        self._widgets_before = _top_level_widgets()
        super().startTest(test)

    def stopTest(self, test):
        super().stopTest(test)
        _delete_widgets(_top_level_widgets() - getattr(self, "_widgets_before", set()))


def _run_in_process(modules: list[str]) -> int:
    _limit_renderers()
    os.chdir(TESTS_DIR.parent)
    sys.path.insert(0, str(TESTS_DIR.parent))
    sys.path.insert(0, str(TESTS_DIR))
    suite = unittest.defaultTestLoader.loadTestsFromNames(modules)
    runner = unittest.TextTestRunner(resultclass=_CleanupResult, verbosity=1)
    result = runner.run(suite)
    _delete_widgets(_top_level_widgets())
    sys.stdout.flush()
    sys.stderr.flush()
    # Skip interpreter teardown: Python's arbitrary destruction order of Qt
    # wrappers (WebEngine profile before its pages) can segfault after all
    # tests have already passed.
    os._exit(0 if result.wasSuccessful() else 1)


def _run_isolated() -> int:
    modules = sorted(p.stem for p in TESTS_DIR.glob("test_*.py"))
    failed = []
    start = time.monotonic()
    for module in modules:
        print(f"=== {module}", flush=True)
        rc = subprocess.call([sys.executable, str(Path(__file__).resolve()), module])
        if rc != 0:
            failed.append(f"{module} (exit {rc})")
    print(f"\n{len(modules) - len(failed)}/{len(modules)} test modules passed "
          f"in {time.monotonic() - start:.0f} s")
    for entry in failed:
        print(f"FAILED: {entry}")
    return 1 if failed else 0


if __name__ == "__main__":
    if len(sys.argv) > 1:
        _run_in_process(sys.argv[1:])
    sys.exit(_run_isolated())
