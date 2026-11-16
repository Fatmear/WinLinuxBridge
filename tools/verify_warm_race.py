"""A/B check: does the reader-race test catch the original defect?

Loads the real module, then a copy whose reader is reverted to reading
`self.proc.stdout` (the old code). The scenario is identical, so a difference in
outcome can only come from the fix.
"""

import importlib.util
import io
import pathlib
import shutil
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class EndlessPipe:
    """Yields one byte per read with no newline, forever.

    This is what a warm shell looks like when a command prints without a line
    break: the reader keeps looping, so every iteration is a chance to touch a
    process that `kill()` may have detached in the meantime.
    """

    def __init__(self, on_read):
        self.on_read = on_read

    def read(self, _n):
        self.on_read()
        return b"x"


class FakeProc:
    def __init__(self, pipe):
        self.stdout = pipe
        self.stdin = io.BytesIO()

    def poll(self):
        return None

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 0


def make_shell(module):
    shell = module._WarmShell.__new__(module._WarmShell)
    shell.kind = "cmd"
    shell.proc = None
    shell.lock = threading.Lock()
    shell.started_at = 0.0
    shell.commands = 0
    return shell


def run(module, label):
    errors = []
    real_hook = module.threading.excepthook
    module.threading.excepthook = lambda args: errors.append(args.exc_value)
    shell = make_shell(module)
    reads = {"n": 0}

    def drop_after_first_read():
        reads["n"] += 1
        if reads["n"] == 1:
            shell.proc = None  # exactly what kill() does

    shell.proc = FakeProc(EndlessPipe(drop_after_first_read))
    try:
        shell._run_locked("ver >nul", 0.3, None)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if not any(t.name.startswith("warm-") for t in threading.enumerate()):
                break
            time.sleep(0.01)
    finally:
        module.threading.excepthook = real_hook
    msgs = [str(e) for e in errors]
    print("%-10s reads=%-5d reader exceptions: %d %s"
          % (label, reads["n"], len(msgs), msgs))
    return msgs


def main():
    fixed = load("jobs_fixed", ROOT / "win" / "winbridge_jobs.py")

    # Build the "before" copy: reader reads self.proc instead of the pinned proc.
    src = (ROOT / "win" / "winbridge_jobs.py").read_text(encoding="utf-8")
    patched = src.replace("piece = proc.stdout.read(1)",
                          "piece = self.proc.stdout.read(1)")
    assert patched != src, "negative variant did not apply - fix text changed?"
    tmp = pathlib.Path(tempfile.mkdtemp()) / "jobs_old.py"
    tmp.write_text(patched, encoding="utf-8")
    old = load("jobs_old", tmp)

    old_msgs = run(old, "BEFORE")
    new_msgs = run(fixed, "AFTER")

    ok = bool(old_msgs) and not new_msgs
    print()
    print("NEGATIVE CONTROL:", "PASS - defect reproduced, fix eliminates it"
          if ok else "FAIL - the scenario does not discriminate the two versions")
    shutil.rmtree(tmp.parent, ignore_errors=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
