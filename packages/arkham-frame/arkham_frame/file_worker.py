"""Single-file RPC to the offline decoder container in Docker Compose.

The socket carries a short JSON request, copied bytes and a bounded JSON
reply. No pickle, application paths, database credentials or shared files.
A broken or missing worker always fails the operation.
"""
from contextlib import nullcontext
import io
import json
import os
from pathlib import Path
import re
import socket
import struct
import sys
import time

from .file_limits import MAX_UPLOAD_BYTES


SOCKET = Path("/run/arkham-worker/jobs.sock")
HEADER_LIMIT = 16 * 1024
RESULT_LIMIT = 32 * 1024 * 1024
CHILD_SECONDS = 150
OPERATIONS = frozenset({
    "classify", "extract", "ocr-page", "ocr-pdf", "packet",
    "ela", "hashes", "exif", "provenance", "hidden",
})


def required():
    """Set in the shipped image. Direct mode is for source tooling/tests only."""
    return bool(os.environ.get("ARKHAM_FILE_WORKER"))


class WorkerError(ValueError):
    """No usable result from the isolated decoder."""


def _remaining(conn, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("File processing timed out")
    conn.settimeout(remaining)


def _receive(conn, count, deadline):
    data = bytearray()
    while len(data) < count:
        _remaining(conn, deadline)
        chunk = conn.recv(min(65536, count - len(data)))
        if not chunk:
            raise EOFError
        data.extend(chunk)
    return data


def _json_in(conn, limit, deadline):
    count, = struct.unpack("!I", _receive(conn, 4, deadline))
    if not 0 < count <= limit:
        raise ValueError("Invalid message size")
    result = json.loads(_receive(conn, count, deadline))
    if not isinstance(result, dict):
        raise ValueError("Invalid message")
    return result


def _json_out(conn, data, limit):
    encoded = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
    if len(encoded) > limit:
        raise ValueError("Message too large")
    conn.sendall(struct.pack("!I", len(encoded)) + encoded)


def process_file(operation, source, **options):
    """Blocking call. Treat every result as untrusted; validate before use."""
    if operation not in OPERATIONS:
        raise WorkerError("Unsupported file operation")
    deadline = time.monotonic() + CHILD_SECONDS + 30
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(5)
            conn.connect(str(SOCKET))
            suffix = ""
            if isinstance(source, bytes):
                stream = io.BytesIO(source)
            elif isinstance(source, io.BytesIO):
                stream = nullcontext(source)
            else:
                path = Path(source)
                suffix = path.suffix.lower()
                stream = path.open("rb")
            with stream as file:
                count = file.seek(0, io.SEEK_END)
                if not 0 < count <= MAX_UPLOAD_BYTES:
                    raise WorkerError("File is empty or exceeds the isolated processing limit")
                file.seek(0)
                _json_out(conn, {"op": operation, "suffix": suffix, "size": count, "options": options},
                          HEADER_LIMIT)
                while count:
                    chunk = file.read(min(count, 65536))
                    if not chunk:
                        raise EOFError
                    _remaining(conn, deadline)
                    conn.sendall(chunk)
                    count -= len(chunk)
            limit = HEADER_LIMIT if operation == "classify" else RESULT_LIMIT
            reply = _json_in(conn, limit, deadline)
            if not isinstance(reply.get("data"), dict):
                raise WorkerError("File is invalid, unsupported or exceeds the isolated processing limits")
            return reply["data"]
    except WorkerError:
        raise
    except (AttributeError, OSError, EOFError, ValueError, RecursionError) as exc:
        raise WorkerError("Isolated file processing failed. Check the file-worker service and retry.") from exc


def _child():
    import resource
    from .file_operations import decode

    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_UPLOAD_BYTES, MAX_UPLOAD_BYTES))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
    with socket.socket(fileno=0) as conn:
        deadline = time.monotonic() + 30
        try:
            header = _json_in(conn, HEADER_LIMIT, deadline)
            count, suffix = header["size"], header["suffix"]
            if (header["op"] not in OPERATIONS or type(count) is not int
                    or not 0 < count <= MAX_UPLOAD_BYTES
                    or not re.fullmatch(r"(\.[a-z0-9]{1,16})?", suffix)):
                raise ValueError("Invalid request")
            path = Path.cwd() / ("input" + suffix)
            with path.open("xb") as file:
                while count:
                    chunk = _receive(conn, min(count, 65536), deadline)
                    file.write(chunk)
                    count -= len(chunk)
            data = decode(header["op"], path, header["options"])
            conn.settimeout(10)
            _json_out(conn, {"data": data}, RESULT_LIMIT)
        except Exception:
            # Do not send arbitrary decoder exceptions or document text.
            _json_out(conn, {"failed": True}, HEADER_LIMIT)


def _serve():
    import signal
    import subprocess
    import tempfile

    if (os.getuid() != 10001 or {name for _, name in socket.if_nameindex()} != {"lo"}
            or os.environ.get("DATABASE_URL") or os.environ.get("AUTH_SECRET_KEY")
            or not (os.statvfs("/").f_flag & os.ST_RDONLY)):
        raise SystemExit("Use the read-only, disconnected file-worker service")
    os.umask(0o077)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        SOCKET.unlink(missing_ok=True)
        listener.bind(str(SOCKET))
        listener.listen(8)
        while True:
            conn, _ = listener.accept()
            with conn, tempfile.TemporaryDirectory(dir="/tmp") as scratch:
                # Fresh interpreter per operation. The child inherits only the
                # accepted connection, never the listener or the app environment.
                job = subprocess.Popen(
                    [sys.executable, "-IB", "-m", "arkham_frame.file_worker", "child"],
                    cwd=scratch, start_new_session=True, stdin=conn,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    env={"HOME": scratch, "TMPDIR": scratch, "LANG": "C.UTF-8",
                         "PATH": "/opt/venv/bin:/usr/bin:/bin", "ARKHAM_OFFLINE_MODE": "true",
                         "HF_HUB_OFFLINE": "1", "OMP_THREAD_LIMIT": "1", "OPENBLAS_NUM_THREADS": "1"},
                )
                try:
                    job.wait(timeout=CHILD_SECONDS)
                except subprocess.TimeoutExpired:
                    print("File operation timed out", file=sys.stderr)
                finally:
                    # Also stop descendants (e.g. a renderer) before cleanup.
                    try:
                        os.killpg(job.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    job.wait()


if __name__ == "__main__":
    if sys.argv[1:] == ["serve"]:
        _serve()
    elif sys.argv[1:] == ["child"]:
        _child()
    elif sys.argv[1:] == ["health"]:
        # A stale file on a persistent volume does not count as a live socket.
        live = str(SOCKET) in Path("/proc/net/unix").read_text()
        sys.exit(0 if SOCKET.is_socket() and live else 1)
    else:
        sys.exit(2)
