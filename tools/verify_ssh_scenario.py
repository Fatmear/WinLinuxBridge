"""A/B check for the two ssh-scenario defects.

Proves the new tests actually discriminate, by re-introducing each defect into a
copy of the module and showing the scenario fails there.

  D1  cmd quote handling: warm path pastes the command after `cmd /c`
  D2  stdin theft:        no guard against stdin-reading programs
"""

import importlib.util
import os
import pathlib
import shutil
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
SRC = ROOT / "win" / "winbridge_jobs.py"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def variant(name, *replacements):
    """Writes a copy of the module with the given (old, new) edits applied."""
    text = SRC.read_text(encoding="utf-8")
    for old, new in replacements:
        if old not in text:
            raise SystemExit("pattern not found for %s: %r" % (name, old[:70]))
        text = text.replace(old, new, 1)
    directory = pathlib.Path(tempfile.mkdtemp())
    path = directory / (name + ".py")
    path.write_text(text, encoding="utf-8")
    return load(name, path), directory


def run_cmd(module, command, timeout=20):
    directory = tempfile.mkdtemp()
    manager = module.JobManager(directory)
    try:
        info = manager.start({"cmd": command, "shell": "cmd", "timeout": timeout})
        final = manager.wait_terminal(info["job_id"], timeout + 20)
        result = manager.read_result(info["job_id"])
        out = (result["stdout"].get("text") or "").strip()
        return final["state"], out
    finally:
        manager.close()


def check_d1():
    """A command that starts with a quote and has another quoted argument.

    cmd /c strips the FIRST and the LAST quote of the text when the text begins
    with a quote. With exactly two quotes that happens to produce a valid
    command line, so the bug is invisible; with four it corrupts everything
    between them:
        "cmd.exe" /c echo "two words"   ->   cmd.exe" /c echo "two words
    ssh was the reported case because its key path is quoted too.

    This deliberately avoids the stdin guard: the point here is quoting, so the
    program must be one that would otherwise use the warm shell.
    """
    exe = os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe")
    command = '"%s" /c echo "two words"' % exe

    before, dir_before = variant(
        "jobs_d1_old",
        # Put the command back on the `cmd /c <text>` command line.
        ('            temp_path = _mkstemp(self.temp_dir, ".cmd")\n'
         '            with open(temp_path, "w", encoding="mbcs", errors="replace",\n'
         '                      newline="") as fh:\n'
         '                fh.write("@echo off\\r\\n" +\n'
         '                         command.replace("\\r\\n", "\\n").replace("\\n", "\\r\\n") + "\\r\\n")\n'
         '            wrapped = \'cmd /c "%s"\' % temp_path',
         '            wrapped = "cmd /c " + command'))

    state_old, out_old = run_cmd(before, command)
    state_new, out_new = run_cmd(sys.modules[__name__].fixed, command)
    shutil.rmtree(dir_before, ignore_errors=True)

    print("D1 quote handling")
    print("   command %r" % command)
    print("   BEFORE  state=%-9s out=%r" % (state_old, out_old[:70]))
    print("   AFTER   state=%-9s out=%r" % (state_new, out_new[:70]))
    ok = ("two words" not in out_old) and ("two words" in out_new)
    print("   ->", "PASS" if ok else "FAIL")
    return ok


def check_d2():
    """ssh must not be fed to the warm shell."""
    manager = None
    results = {}
    for label, module in (("BEFORE", stdin_unguarded), ("AFTER", fixed)):
        directory = tempfile.mkdtemp()
        manager = module.JobManager(directory)
        try:
            eligible = manager._warm_eligible(
                "cmd", {"cmd": "ssh bob@10.55.90.28"}, [])
            results[label] = eligible
        finally:
            manager.close()
    print("D2 stdin theft")
    for label, value in results.items():
        print("   %-7s warm-eligible for ssh: %s" % (label, value))
    ok = results["BEFORE"] is True and results["AFTER"] is False
    print("   ->", "PASS" if ok else "FAIL")
    return ok


def main():
    global fixed, stdin_unguarded
    fixed = load("jobs_fixed", SRC)

    # D2 negative: remove the stdin guard.
    guard = ("        if WARM_STDIN_READER_RE.search(command):\n"
             '            log.info("warm %s skipped: command may read stdin", shell_label)\n'
             "            return False\n")
    stdin_unguarded, dir_d2 = variant("jobs_d2_old", (guard, ""))

    ok1 = check_d1()
    print()
    ok2 = check_d2()
    shutil.rmtree(dir_d2, ignore_errors=True)

    print()
    print("NEGATIVE CONTROL:", "PASS" if (ok1 and ok2) else "FAIL")
    return 0 if (ok1 and ok2) else 1


if __name__ == "__main__":
    raise SystemExit(main())
