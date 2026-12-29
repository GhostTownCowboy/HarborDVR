"""Run on Windows CI only, against a disposable install and data directory."""
from pathlib import Path
import os
import socket
import subprocess
import sys
import tempfile
import time

import requests

ROOT = Path(__file__).resolve().parents[1]
VERSION = (ROOT / "VERSION").read_text().strip()
SETUP = ROOT / "installer" / "output" / f"HarborDVR-Setup-v{VERSION}.exe"
PASSWORD = "installer-test-only-password"


def run(*args, env, expected=0):
    proc = subprocess.run([str(x) for x in args], env=env, timeout=180, capture_output=True, text=True)
    if proc.returncode != expected:
        raise AssertionError(f"{args[0]} returned {proc.returncode}: {proc.stdout}\n{proc.stderr}")
    return proc.stdout


def wait_for(predicate, description, timeout=40):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except (requests.RequestException, OSError):
            pass
        time.sleep(0.4)
    raise AssertionError(f"Timed out waiting for {description}")


def exercise(exe, env, new):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    log_path = Path(env["HARBORDVR_DATA"]).parent / "server.log"
    with log_path.open("wb") as log:
        proc = subprocess.Popen([str(exe), "--host", "127.0.0.1", "--port", str(port)],
                                env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            with requests.Session() as session:
                status = wait_for(
                    lambda: session.get(base + "/api/status", timeout=1).json(),
                    "installed server",
                )
                assert status["ready"] is not new, status
                assert status["version"] == VERSION
                assert "Software updates" in session.get(base + "/", timeout=4).text
                if new:
                    session.post(base + "/api/setup", json={"password":PASSWORD}, timeout=5).raise_for_status()
                session.post(base + "/api/login", json={"password":PASSWORD}, timeout=5).raise_for_status()
                dashboard = session.get(base + "/api/dashboard", timeout=10)
                dashboard.raise_for_status()
                assert dashboard.json()["version"] == VERSION
                diagnostics = session.get(base + "/api/maintenance/diagnostics", timeout=5)
                diagnostics.raise_for_status()
                assert PASSWORD not in diagnostics.text and str(env["HARBORDVR_DATA"]) not in diagnostics.text
                d = session.get(base + "/api/updates/status", timeout=5)
                d.raise_for_status()
                assert d.json()["can_install"] and d.json()["current"] == VERSION
                refused = session.post(base + "/api/updates/install", json={"version":"999.0.0"}, timeout=5)
                assert refused.status_code == 403
                if new:
                    session.post(base + "/api/sources", json={
                        "name":"Synthetic retained source", "m3u_url":"http://example.invalid/list.m3u",
                        "enabled":False, "refresh_hours":0,
                    }, timeout=5).raise_for_status()
                sources = session.get(base + "/api/sources", timeout=5)
                sources.raise_for_status()
                assert [x["name"] for x in sources.json()] == ["Synthetic retained source"]
                response = session.get(base + "/api/channels", timeout=5)
                response.raise_for_status()
                assert response.json()["total"] == 0
                # No provider streams are opened; only a synthetic database is used.
                duplicate = subprocess.run([str(exe),"--host","127.0.0.1","--port",str(port)],
                                           env=env, capture_output=True, text=True, timeout=20)
                assert duplicate.returncode != 0, "Duplicate launcher unexpectedly succeeded"
        finally:
            # Only this isolated, idle test process is killed. Never do this to a recording server.
            proc.terminate()
            proc.wait(timeout=20)
            log.flush()
            print(log_path.read_text(errors="replace"))


def main():
    if os.name != "nt":
        raise SystemExit("Windows smoke test requires Windows.")
    with tempfile.TemporaryDirectory(prefix="HarborDVR smoke ") as tmp:
        temp = Path(tmp).resolve()
        app = temp / "Application Files"
        data = temp / "Persistent DVR Data"
        env = dict(os.environ, HARBORDVR_DATA=str(data))
        exe = app / "HarborDVR.exe"
        flags = ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", f"/DIR={app}", "/TASKS=autostart",
                 f"/LOG={temp / 'setup.log'}"]
        uninstall = app / "unins000.exe"
        startup = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup/HarborDVR.lnk"
        if startup.exists():
            raise AssertionError("Smoke test expects a clean Windows runner.")
        try:
            run(SETUP, *flags, env=env)
            assert startup.exists(), "Startup shortcut was not installed"
            assert run(exe, "--version", env=env).strip() == VERSION
            check = run(exe, "--check", env=env)
            reported = next(line.removeprefix("Data directory: ") for line in check.splitlines()
                            if line.startswith("Data directory: "))
            assert Path(reported).resolve() == data.resolve() and not data.exists(), check
            exercise(exe, env, new=True)
            assert (data / "dvr.sqlite3").exists()
            sys.path.insert(0,str(ROOT))
            from app.updater import backup_database, probe_installed
            probe_dir = temp / "Offline update probe"
            probe_dir.mkdir()
            snapshot = probe_dir / "snapshot.sqlite3"
            backup_database(data / "dvr.sqlite3", snapshot)
            probe_installed(exe, VERSION, snapshot, probe_dir, env)
            assert snapshot.exists() and (data / "dvr.sqlite3").exists()
            # Test a retained user media file and password across repair/reinstall.
            sentinel = data / "recordings" / "keep-this-test-media.mkv"
            sentinel.write_bytes(b"synthetic retained file")
            run(SETUP, *flags, env=env)
            assert sentinel.read_bytes() == b"synthetic retained file"
            exercise(exe, env, new=False)
            run(uninstall, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", env=env)
            wait_for(lambda: not exe.exists(), "uninstall")
            assert not startup.exists(), "Startup shortcut survived uninstall"
            assert (data / "dvr.sqlite3").exists() and sentinel.exists(), "User data was removed"
            print("Windows install, sign-in startup shortcut, frozen HTTP app, duplicate guard, reinstall and uninstall: PASS")
        except Exception:
            setup_log = temp / "setup.log"
            if setup_log.is_file():
                print(setup_log.read_text(errors="replace"))
            raise
        finally:
            if uninstall.exists():
                subprocess.run([str(uninstall),"/VERYSILENT","/SUPPRESSMSGBOXES","/NORESTART"], env=env, timeout=60)


if __name__ == "__main__":
    main()
