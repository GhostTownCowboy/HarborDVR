"""Windows distribution entry point; uses the unchanged DVR application."""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import multiprocessing
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import sys

VERSION = (Path(__file__).resolve().parent / "VERSION").read_text(encoding="utf-8").strip()
MUTEX_NAME = r"Local\HarborDVR.Server.v1"


def data_directory():
    return Path(os.environ.get("HARBORDVR_DATA", Path.home() / "HarborDVR")).resolve()


def ffmpeg_diagnostic(root):
    candidate = os.environ.get("HARBORDVR_FFMPEG", "ffmpeg")
    db = root / "dvr.sqlite3"
    if db.is_file():
        try:
            with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
                row = conn.execute("SELECT val FROM settings WHERE key='ffmpeg_path'").fetchone()
                if row and row[0].strip():
                    candidate = row[0]
        except sqlite3.Error:
            # App startup is responsible for reporting database errors.
            pass
    candidate = candidate.strip().strip('"')
    return shutil.which(candidate) or (
        str(Path(candidate).resolve()) if candidate and Path(candidate).is_file() else None
    )


@contextlib.contextmanager
def instance_guard():
    """Hold the mutex checked by Inno Setup for the server lifetime."""
    if os.name != "nt":
        yield
        return
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateMutexW(None, False, MUTEX_NAME)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    already_running = ctypes.get_last_error() == 183
    try:
        if already_running:
            raise RuntimeError("HarborDVR is already running in this Windows session.")
        yield
    finally:
        kernel.CloseHandle(handle)


def listening_socket(host, port):
    """Reserve the port before importing the application (which opens SQLite)."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if os.name == "nt":
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(2048)
        return sock
    except BaseException:
        sock.close()
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description="HarborDVR server")
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--update-worker", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--check", action="store_true", help="Show data and FFmpeg paths without starting or changing the DVR.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args(argv)
    root = data_directory()
    if args.update_worker:
        from app.updater import run_worker
        return run_worker(args.update_worker.resolve())
    if args.check:
        print(f"HarborDVR {VERSION}")
        print(f"Data directory: {root}")
        print(f"Existing database: {'yes' if (root / 'dvr.sqlite3').is_file() else 'no'}")
        print(f"FFmpeg: {ffmpeg_diagnostic(root) or 'Not found; configure the executable in Sources > Server settings.'}")
        return 0
    if (root / "updates" / "in-progress.json").exists():
        print("An update is in progress. Wait for it to finish before starting HarborDVR.", file=sys.stderr)
        return 1
    try:
        with instance_guard(), contextlib.closing(listening_socket(args.host, args.port)) as sock:
            print(f"HarborDVR {VERSION} | Data: {root}", flush=True)
            print(f"FFmpeg: {ffmpeg_diagnostic(root) or 'Not found; configure it in Sources > Server settings.'}", flush=True)
            # Direct import ensures PyInstaller sees the app and its dependencies.
            import uvicorn
            from app.main import app
            config = uvicorn.Config(app, host=args.host, port=args.port, log_level="info", workers=1)
            server = uvicorn.Server(config)
            app.state.update_shutdown = lambda: setattr(server, "should_exit", True)
            app.state.update_host = args.host
            app.state.update_port = args.port
            server.run(sockets=[sock])
            return 0 if server.started else 1
    except KeyboardInterrupt:
        return 0
    except (OSError, RuntimeError) as exc:
        print(f"HarborDVR could not start: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
