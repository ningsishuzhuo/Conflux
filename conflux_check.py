"""Fixed local checks. No shell, free-form argv or persistent cache."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time


STABLE_KEYS = ("PATH", "HOME", "USERPROFILE", "PYTHONPATH", "PYTHONHASHSEED", "PYTHONUTF8",
               "PYTHONWARNINGS", "VIRTUAL_ENV", "LANG", "LC_ALL", "TZ", "CONFLUX_POLICY",
               "CONFLUX_LEDGER", "CONFLUX_ROUTING", "CONFLUX_FRICTION_FILE")


def fingerprint(root, args, environment, reasons=None):
    environment = {k: environment[k] for k in STABLE_KEYS if k in environment}
    h = hashlib.sha256()
    def add(value):
        h.update(len(value).to_bytes(8, "big"))
        h.update(value)
    add(json.dumps([str(root), args, sys.version, environment], sort_keys=True).encode())
    for directory, dirs, files in os.walk(root, onerror=lambda err: (_ for _ in ()).throw(err)):
        dirs[:] = sorted(d for d in dirs if d not in {".git", "__pycache__"})
        for name in sorted(files + dirs):
            path = Path(directory) / name
            if path.is_symlink():
                if reasons is not None:
                    reasons.append(f"symlink: {path}")
                return None
            if path.is_dir():
                continue
            if not path.is_file() or path.stat().st_size > 16_000_000:
                if reasons is not None:
                    reasons.append(f"non-regular file or size exceeds 16000000 bytes: {path}")
                return None
            add(str(path.relative_to(root)).encode())
            add(str(path.stat().st_mode).encode())
            add(path.read_bytes())
    return h.hexdigest()


def check(kind, dependencies=None, previous=None):
    args = {"diff": ["git", "diff", "--check"],
            "tests": [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]}[kind]
    root = Path.cwd().resolve()
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    reusable = kind == "tests" and isinstance(dependencies, str) and bool(dependencies.strip())
    reasons = []
    key = lambda: fingerprint(root, args + [dependencies], env, reasons) if reusable else None
    before = key()
    if (before and isinstance(previous, dict) and "summary" in previous and previous.get("key") == before and previous.get("ok") is True
            and 0 <= time.time() - previous["time"] < 300):
        return dict(previous, reused=True)
    result = subprocess.run(args, env=env, timeout=600, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    output = result.stdout
    ok = result.returncode == 0
    if kind == "tests":
        import re
        ok = ok and bool(re.search(rb"^Ran [1-9][0-9]* tests? in ", output, re.M))
    return dict(ok=ok, key=before if ok and before and before == key() else None,
                time=time.time(), reused=False, digest=hashlib.sha256(output).hexdigest(),
                cacheReason=reasons[0] if reasons else None, summary=output.decode(errors="replace")[-500:])


def main():
    import tempfile
    # Only reuse locally generated successful evidence on an explicit deterministic invocation.
    from conflux_state import exclusive_lock
    root = Path.home() / ".local/state/conflux/v2"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    cache = root / "last-check.json"
    deps = os.environ.get("CONFLUX_CHECK_DEPS")
    if sys.argv[1] == "tests" and deps:
        with exclusive_lock(root / "last-check.lock"):
            old = None
            if cache.is_file():
                try:
                    old = json.loads(cache.read_bytes())
                except (ValueError, OSError, UnicodeDecodeError):
                    old = None
            result = check("tests", deps, old if isinstance(old, dict) else None)
            if result["ok"] and result["key"] and not result["reused"]:
                with tempfile.NamedTemporaryFile(dir=root, delete=False) as f:
                    f.write(json.dumps(result).encode())
                os.replace(f.name, cache)
    else:
        result = check(sys.argv[1])
    return result


if __name__ == "__main__":
    try:
        result = main()
    except Exception as error:
        result = dict(ok=False, reused=False, key=None, digest=None, time=time.time(),
                      cacheReason=None, error=type(error).__name__, summary=str(error))
    print(json.dumps(result))
    sys.exit(0 if result["ok"] else 1)
