"""Opt-in Windows release updater. Never installs from a client-supplied URL."""
from __future__ import annotations
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
import uuid

import requests

REPO = "GhostTownCowboy/HarborDVR"
API = f"https://api.github.com/repos/{REPO}/releases"
DOWNLOAD = f"https://github.com/{REPO}/releases/download"
VERSION = (Path(__file__).resolve().parent.parent / "VERSION").read_text().strip()
GUARD_SECONDS = 30 * 60
MAX_INSTALLER = 250 * 1024 * 1024
_cache_lock = threading.Lock()
_cache = (0., None)
HEADERS = {"User-Agent": f"HarborDVR/{VERSION}", "Accept": "application/vnd.github+json"}
ALLOWED_HOSTS = {"api.github.com", "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}


def version_tuple(value):
    if not isinstance(value, str) or not re.fullmatch(r"v?\d{1,5}\.\d{1,5}\.\d{1,5}", value):
        raise ValueError("Unsupported version tag")
    return tuple(map(int, value.lstrip("v").split(".")))


def release_info(release):
    tag = release.get("tag_name", "")
    version_tuple(tag)
    if not tag.startswith("v") or release.get("draft") or release.get("prerelease"):
        raise ValueError("Not a stable release")
    name = f"HarborDVR-Setup-{tag}.exe"
    required = {name, "SHA256SUMS.txt"}
    found = {a.get("name"): a for a in release.get("assets", []) if a.get("name") in required}
    if set(found) != required:
        raise ValueError("Release does not include the Windows installer and checksum")
    for filename, asset in found.items():
        if asset.get("browser_download_url") != f"{DOWNLOAD}/{tag}/{filename}":
            raise ValueError("Unexpected release asset URL")
    return {"version": tag[1:], "installer": name, "release_url": f"https://github.com/{REPO}/releases/tag/{tag}"}


def response_for(url):
    """Accept redirects only to known GitHub asset hosts; HTTPS throughout."""
    from urllib.parse import urljoin
    for _ in range(6):
        p = urlsplit(url)
        if p.scheme != "https" or p.hostname not in ALLOWED_HOSTS or p.username or p.password or p.port not in (None, 443):
            raise ValueError("Unexpected download host")
        r = requests.get(url, headers=HEADERS, stream=True, allow_redirects=False, timeout=(10, 40))
        if r.is_redirect:
            location = r.headers.get("Location", "")
            r.close()
            url = urljoin(url, location)
            continue
        try:
            r.raise_for_status()
        except BaseException:
            r.close()
            raise
        return r
    raise ValueError("Too many GitHub redirects")


def fetch_bytes(url, limit):
    data = bytearray()
    with response_for(url) as r:
        for chunk in r.iter_content(65536):
            data.extend(chunk)
            if len(data) > limit:
                raise ValueError("Release metadata exceeds limit")
    return bytes(data)


def get_release(version=None):
    suffix = "/latest" if version is None else f"/tags/v{version}"
    if version is not None:
        version_tuple(version)
    info = release_info(json.loads(fetch_bytes(API + suffix, 2 * 1024 * 1024)))
    if version is not None and info["version"] != version:
        raise ValueError("Release tag changed")
    return info


def check_latest(force=False):
    global _cache
    with _cache_lock:
        now = time.monotonic()
        age = now - _cache[0]
        if _cache[1] is not None and age < (60 if force or _cache[1].get("error") else 6 * 3600):
            return dict(_cache[1])
        try:
            latest = get_release()
            result = dict(latest, available=version_tuple(latest["version"]) > version_tuple(VERSION))
        except (requests.RequestException, ValueError, TypeError, KeyError, OSError):
            result = {"available": False, "error": "GitHub release check unavailable. Retry later."}
        _cache = (now, result)
        return dict(result)


def checksum_for(text, filename):
    matches = []
    for line in text.splitlines():
        m = re.fullmatch(r"([0-9a-fA-F]{64})[ \t]+\*?([^\r\n]+)", line.strip())
        if m and m.group(2) == filename:
            matches.append(m.group(1).lower())
    if len(matches) != 1:
        raise ValueError("Missing or ambiguous installer checksum")
    return matches[0]


def file_hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def stage_installer(version, directory):
    info = get_release(version)
    base = f"{DOWNLOAD}/v{version}/"
    name = info["installer"]
    expected = checksum_for(fetch_bytes(base + "SHA256SUMS.txt", 64 * 1024).decode("ascii"), name)
    target = directory / name
    partial = target.with_suffix(".download")
    size = 0
    digest = hashlib.sha256()
    deadline = time.monotonic() + 300
    try:
        with response_for(base + name) as r, partial.open("xb") as f:
            for chunk in r.iter_content(256 * 1024):
                size += len(chunk)
                if size > MAX_INSTALLER or time.monotonic() > deadline:
                    raise ValueError("Installer exceeds update download limits")
                digest.update(chunk)
                f.write(chunk)
        if digest.hexdigest() != expected:
            raise ValueError("Installer checksum mismatch")
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)
    return expected


def db_blockers(db, now=None):
    """Reject active jobs, including stalled/retrying ones, and imminent schedules."""
    now = int(time.time()) if now is None else now
    with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=10)) as c:
        active = c.execute("SELECT COUNT(*) FROM jobs WHERE status='recording'").fetchone()[0]
        soon = c.execute("SELECT COUNT(*) FROM jobs WHERE status='scheduled' AND start<=? AND stop>?", (now+GUARD_SECONDS, now)).fetchone()[0]
    reasons = []
    if active:
        reasons.append(f"{active} recording(s) active or awaiting recovery")
    if soon:
        reasons.append(f"{soon} recording(s) scheduled within 30 minutes")
    return reasons


def backup_database(db, target):
    """Use SQLite's online backup API, including WAL transactions."""
    with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=15)) as src:
        with contextlib.closing(sqlite3.connect(target)) as dst:
            src.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError("Database backup integrity check failed")


def installed_directory():
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return None
    folder = Path(sys.executable).resolve().parent
    # Portable builds may check releases, but may not overwrite themselves.
    if not (folder / "_internal").is_dir() or not any(folder.glob("unins*.exe")):
        return None
    return folder


def atomic_json(file, data):
    file.parent.mkdir(parents=True, exist_ok=True)
    temp = file.with_name(file.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temp, file)
    finally:
        temp.unlink(missing_ok=True)


def read_json(file):
    try:
        return json.loads(file.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}


def state(root, phase, message, **extra):
    atomic_json(root / "updates" / "status.json", dict(phase=phase, message=message, updated_at=time.time(), **extra))


def wait_for_parent(pid, timeout=120):
    """The installer must not run until Windows confirms the server process exited."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    h = kernel.OpenProcess(0x00100000, False, pid)
    if not h:
        if ctypes.get_last_error() == 87:  # process already exited
            return
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if kernel.WaitForSingleObject(h, timeout * 1000) != 0:
            raise RuntimeError("Server did not stop; installer was not run")
    finally:
        kernel.CloseHandle(h)


def run_installer(file, expected, install_dir, log, env, autostart):
    if file_hash(file) != expected:
        raise ValueError("Installer failed final checksum verification")
    args = [str(file), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
            "/DIR=" + str(install_dir), "/TASKS=" + ("autostart" if autostart else ""), "/LOG=" + str(log)]
    # Don't kill an installer mid-write if Windows is slow. A hung installer
    # requires local operator attention before any rollback can safely begin.
    result = subprocess.run(args, env=env)
    if result.returncode != 0:
        raise RuntimeError(f"Windows Setup returned {result.returncode}")


def probe_installed(exe, version, snapshot, directory, env):
    """Exercise the new server against a disposable DB copy, with worker disabled."""
    import socket
    probe_data = directory / "probe"
    probe_data.mkdir()
    shutil.copy2(snapshot, probe_data / "dvr.sqlite3")
    test_env = dict(env, HARBORDVR_DATA=str(probe_data), HARBORDVR_UPDATE_PROBE="1")
    reported = subprocess.check_output([str(exe), "--version"], env=test_env, text=True, timeout=30).strip()
    if reported != version:
        raise RuntimeError("Installed version verification failed")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with (directory / "probe.log").open("wb") as log:
        proc = subprocess.Popen([str(exe), "--host", "127.0.0.1", "--port", str(port)], env=test_env, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline and proc.poll() is None:
                try:
                    with requests.Session() as session:
                        session.trust_env = False
                        r = session.get(f"http://127.0.0.1:{port}/api/status", timeout=2)
                        if r.ok and r.json().get("version") == version and "channels" in r.json() and "ready" in r.json():
                            page = session.get(f"http://127.0.0.1:{port}/", timeout=2)
                            if page.ok and "HarborDVR" in page.text:
                                return
                except (requests.RequestException, ValueError):
                    pass
                time.sleep(.5)
            raise RuntimeError("Updated server failed offline health check")
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=15)


def restarted_healthy(proc, host, port, version, timeout=60):
    # Use the existing bind address (wildcard binds are reachable by loopback).
    host = {"0.0.0.0":"127.0.0.1","::":"::1"}.get(host,host)
    if ":" in host:host="["+host+"]"
    deadline=time.monotonic()+timeout
    with requests.Session() as session:
        session.trust_env=False
        while time.monotonic()<deadline and proc.poll() is None:
            try:
                response=session.get(f"http://{host}:{port}/api/status",timeout=2)
                if response.ok and response.json().get("version")==version:
                    return True
            except (requests.RequestException,ValueError):
                pass
            time.sleep(.5)
    return False


def run_worker(plan_path):
    """Run from a private copied runtime, not the directory Setup will replace."""
    plan = read_json(plan_path)
    root = Path(plan["root"])
    directory = plan_path.parent
    install_dir = Path(plan["install_dir"])
    db = root / "dvr.sqlite3"
    marker = root / "updates" / "in-progress.json"
    env = dict(os.environ, HARBORDVR_DATA=str(root))
    env.pop("HARBORDVR_UPDATE_PROBE", None)
    old, new = plan["old"], plan["new"]
    snapshot = directory / "dvr.sqlite3"
    attempted = False
    can_restart = False
    restart_version = old
    try:
        wait_for_parent(plan["pid"])
        can_restart = True
        blockers = db_blockers(db)
        if blockers:
            raise RuntimeError("; ".join(blockers))
        state(root, "backing_up", "Backing up DVR database.")
        backup_database(db, snapshot)
        state(root, "installing", f"Installing {new}. Please wait.")
        attempted = True
        run_installer(directory / f"HarborDVR-Setup-v{new}.exe", plan["new_hash"], install_dir, directory / "install.log", env, plan["autostart"])
        probe_installed(install_dir / "HarborDVR.exe", new, snapshot, directory, env)
        restart_version = new
        state(root, "restarting", f"Installed {new}; restarting HarborDVR.", version=new, backup=str(snapshot))
    except Exception as exc:
        if attempted:
            try:
                state(root, "rolling_back", "Installation or isolated health check failed; restoring previous release.")
                run_installer(directory / f"HarborDVR-Setup-v{old}.exe", plan["old_hash"], install_dir, directory / "rollback.log", env, plan["autostart"])
                # The real database has not been opened by the new server.
                state(root, "rolled_back", f"Update failed; restored {old}.", backup=str(snapshot), error=str(exc))
            except Exception as rollback_error:
                can_restart = False
                state(root, "failed", "Automatic rollback failed. Reinstall the prior setup from the update folder; your database was retained.", backup=str(snapshot), error=str(rollback_error))
        else:
            state(root, "failed", f"Update aborted: {exc}")
    finally:
        marker.unlink(missing_ok=True)
    if can_restart:
        try:
            proc = subprocess.Popen([str(install_dir / "HarborDVR.exe"), "--host", plan["host"], "--port", str(plan["port"])],
                                    cwd=install_dir, env=env, creationflags=subprocess.CREATE_NEW_CONSOLE)
            # A failed production start is not auto-rolled-back: actual data may
            # already have changed. Do not overwrite user changes with a snapshot.
            if not restarted_healthy(proc, plan["host"], plan["port"], restart_version):
                state(root, "failed", "The server did not pass the production restart check. Check the local console; the backup is retained.", backup=str(snapshot) if snapshot.exists() else None)
            elif restart_version == new:
                state(root, "installed", f"HarborDVR {new} installed and restarted successfully.", version=new, backup=str(snapshot))

        except OSError as exc:
            state(root, "failed", "Could not restart HarborDVR. Start it from the Start menu.", error=str(exc), backup=str(snapshot))
    return 0


def stage_update(root, install_dir, target, finish):
    """Stage downloads and worker copy while the DVR remains available."""
    directory = root / "updates" / ("update-" + uuid.uuid4().hex)
    directory.mkdir(parents=True)
    try:
        state(root, "downloading", f"Downloading and verifying {target} and rollback installer.")
        new_hash = stage_installer(target, directory)
        old_hash = stage_installer(VERSION, directory)
        runtime = directory / "worker"
        runtime.mkdir()
        shutil.copy2(install_dir / "HarborDVR.exe", runtime / "HarborDVR.exe")
        shutil.copytree(install_dir / "_internal", runtime / "_internal")
        finish(directory, new_hash, old_hash)
    except Exception as exc:
        detail = "GitHub download failed; retry later." if isinstance(exc, requests.RequestException) else str(exc)
        state(root, "failed", f"Update was not installed: {detail}")
        # Keep diagnostics; no user data or installed files were changed.
