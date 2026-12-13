from contextlib import contextmanager, suppress
import argparse, errno, os, re, sys, tempfile
from pathlib import Path


@contextmanager
def exclusive_lock(path):
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            from time import sleep
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                sleep(0.02)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield lock
        finally:
            if os.name == "nt": lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


HANDOFF_FORMAT = "Expected six nonempty UTF-8 handoff lines, each ending in LF:\n# <Title>\nID: <id>\nRun: <run>\nTask: <task>\nDispatch: <dispatch>\nNext: <next>"


def handoff_id(content):
    if "\r" in content: raise ValueError("bare CR is invalid")
    if content and not content.endswith("\n"): raise ValueError("handoff ends without a final LF")
    lines = content.split("\n")[:-1]
    if len(lines) != 6: raise ValueError(f"expected six lines; got {len(lines)}")
    for number, (line, template) in enumerate(zip(lines, HANDOFF_FORMAT.split("\n")[1:]), 1):
        prefix = template.partition("<")[0]
        if not line.startswith(prefix): raise ValueError(f"line {number}: expected field prefix {prefix!r}")
        if not line[len(prefix):].strip(): raise ValueError(f"line {number}: empty value for {prefix.strip()}")
    key = lines[1].removeprefix("ID: ")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", key) or key in (".", ".."):
        raise ValueError("invalid ID: use letters, digits, '.', '_' or '-'; '.' and '..' are reserved")
    return key


def publish(final, data):
    with tempfile.TemporaryDirectory(dir=final.parent) as folder:
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        try:
            os.link(output.name, final)
        except OSError as error:
            if error.errno == errno.EEXIST: return 10 if final.read_bytes() == data else 11
            if error.errno not in (errno.EXDEV, errno.ENOTSUP, errno.ENOSYS, errno.EPERM) and getattr(error, "winerror", 0) not in (1, 50):
                raise
            try:
                fd = os.open(final, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, 'O_BINARY', 0), 0o600)
            except FileExistsError:
                return 10 if final.read_bytes() == data else 11
            try:
                with os.fdopen(fd, "wb") as output: output.write(data)
            except OSError:
                final.unlink(missing_ok=True)
                raise
        return 0 if final.read_bytes() == data else 11


def file_read_error(source, directory, error):
    absolute = source.absolute()
    with suppress(OSError, RuntimeError, ValueError):
        absolute = source.resolve()
    message = f"Cannot read --file: {absolute}\n{error}\n--file is resolved relative to the current working directory. Use an absolute path."
    with suppress(OSError, RuntimeError, ValueError):
        candidate = (directory / source).resolve()
        if not source.is_absolute() and candidate.is_relative_to(directory.resolve()) and candidate.is_file():
            return f"{message}\ncandidate under --dir: {candidate}"
    return message


def handoff(argv):
    parser = argparse.ArgumentParser(prog="conflux.py handoff", allow_abbrev=False, epilog=HANDOFF_FORMAT, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("publish", "verify"))
    parser.add_argument("--dir", required=True, type=Path)
    parser.add_argument("--file", required=True)
    args = parser.parse_args(argv)
    data = None
    try:
        data = sys.stdin.buffer.read() if args.file == "-" else Path(args.file).read_bytes()
        data = data.replace(b"\r\n", b"\n")
        filename = handoff_id(data.decode("utf-8")) + ".md"
        directory = args.dir.resolve(strict=True)
        final = directory / filename
        if not directory.is_dir() or final.resolve().parent != directory:
            raise OSError("invalid handoff directory or destination")
        if args.action == "publish": return publish(final, data)
        return 0 if final.read_bytes() == data else 11
    except (ValueError, OSError, RuntimeError) as error:
        if data is None and args.file != "-":
            parser.error(file_read_error(Path(args.file), args.dir, error))
        parser.error(f"{error}\n{HANDOFF_FORMAT}" if isinstance(error, ValueError) else str(error))
