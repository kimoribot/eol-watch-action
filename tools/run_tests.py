"""Tiny pytest-free runner (m4/VPS have no pytest module).
Discovers test_* in tests/test_check.py, injects a minimal monkeypatch shim.
Run: python3 tools/run_tests.py"""
import importlib.util
import inspect
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class MonkeyPatch:
    def __init__(self):
        self._undo = []
        self._env = []

    def setattr(self, target, name, value):
        old = getattr(target, name)
        self._undo.append((target, name, old))
        setattr(target, name, value)

    def setenv(self, name, value):
        self._env.append((name, os.environ.get(name)))
        os.environ[name] = value

    def delenv(self, name, raising=True):
        self._env.append((name, os.environ.get(name)))
        os.environ.pop(name, None)

    def undo(self):
        for target, name, old in reversed(self._undo):
            setattr(target, name, old)
        self._undo = []
        for name, old in reversed(self._env):
            if old is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = old
        self._env = []


def main():
    spec = importlib.util.spec_from_file_location(
        "test_check", os.path.join(ROOT, "tests", "test_check.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    tests = [(n, f) for n, f in vars(mod).items()
             if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        mp = MonkeyPatch() if "monkeypatch" in inspect.signature(fn).parameters else None
        try:
            fn(mp) if mp else fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}: {exc}")
        finally:
            if mp:
                mp.undo()
    print(f"{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
