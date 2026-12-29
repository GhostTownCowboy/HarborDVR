"""Synthetic regression coverage; never opens the user's data directory."""
from contextlib import closing
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DistributionTests(unittest.TestCase):
    def test_release_version_consistent(self):
        version = (ROOT / "VERSION").read_text().strip()
        self.assertIn(f'#define AppVersion "{version}"', (ROOT / "installer/HarborDVR.iss").read_text())
        self.assertIn(version, (ROOT / "README.md").read_text())
        from launcher import VERSION
        self.assertEqual(VERSION, version)

    def test_check_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = (Path(tmp) / "nonexistent").resolve()
            result = subprocess.run(
                [sys.executable, str(ROOT / "launcher.py"), "--check"],
                env=dict(os.environ, HARBORDVR_DATA=str(directory)),
                capture_output=True, text=True, check=True
            )
            reported = next(line.removeprefix("Data directory: ") for line in result.stdout.splitlines()
                            if line.startswith("Data directory: "))
            self.assertEqual(Path(reported).resolve(), directory)
            self.assertFalse(directory.exists())

    def test_ffmpeg_uses_saved_path(self):
        from launcher import ffmpeg_diagnostic
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            exe = root / "FFmpeg with spaces.exe"
            exe.write_bytes(b"fixture only")
            with closing(sqlite3.connect(root / "dvr.sqlite3")) as c, c:
                c.execute("CREATE TABLE settings(key TEXT, val TEXT)")
                c.execute("INSERT INTO settings VALUES('ffmpeg_path',?)", (str(exe),))
            self.assertEqual(Path(ffmpeg_diagnostic(root)).resolve(), exe.resolve())

    def test_occupied_port_is_rejected_before_data_creation(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            directory = Path(tmp) / "must-not-exist"
            result = subprocess.run(
                [sys.executable, str(ROOT / "launcher.py"), "--host", "127.0.0.1", "--port", str(sock.getsockname()[1])],
                env=dict(os.environ, HARBORDVR_DATA=str(directory)),
                capture_output=True, text=True, timeout=15
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(directory.exists())


class DVRRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.previous = os.environ.get("HARBORDVR_DATA")
        os.environ["HARBORDVR_DATA"] = cls.temp.name
        from app import main
        from fastapi.testclient import TestClient
        cls.main = main
        cls.client = TestClient(main.app)  # no background worker; deterministic
        cls.now = int(time.time())
        with closing(main.connect()) as c, c:
            c.executemany("INSERT INTO sources(id,name,m3u_url,enabled) VALUES(?,?,?,?)", [
                (1, "Active", "http://example.invalid/active", 1),
                (2, "Disabled", "http://example.invalid/inactive", 0),
            ])
            c.executemany("INSERT INTO channels(id,source,source_id,name,url) VALUES(?,?,?,?,?)", [
                (1, "Active", "1", "Test Channel", "http://example.invalid/stream"),
                (2, "Active", "2", "No Guide", "http://example.invalid/stream2"),
                (3, "Disabled", "3", "Disabled Channel", "http://example.invalid/disabled"),
            ])
            c.executemany("INSERT INTO programs(channel_id,title,start,stop) VALUES(?,?,?,?)", [
                (1, "Five days later", cls.now + 5*86400, cls.now + 5*86400 + 3600),
                (3, "Hidden program", cls.now + 5*86400, cls.now + 5*86400 + 3600),
            ])
        assert cls.client.post("/api/setup", json={"password":"synthetic-test-password"}).status_code == 200
        assert cls.client.post("/api/login", json={"password":"synthetic-test-password"}).status_code == 200

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        if cls.previous is None:
            os.environ.pop("HARBORDVR_DATA", None)
        else:
            os.environ["HARBORDVR_DATA"] = cls.previous
        import gc
        gc.collect()
        cls.temp.cleanup()

    def test_active_channels_and_full_week(self):
        c = self.client
        self.assertEqual(c.get("/api/status").json()["channels"], 2)
        self.assertEqual(c.get("/api/channels").json()["total"], 2)
        urls = c.get(f"/api/guide?channel_ids=1,2,3&start={self.now}&hours=168").json()
        self.assertEqual([x["title"] for x in urls], ["Five days later"])
        self.assertEqual(c.get("/api/builtin-feeds").json(), [])
        self.assertGreater(c.get("/api/guide/range").json()["future_hours"], 100)
        self.assertEqual(c.get("/").status_code, 200)
        self.assertIn("Custom start/end", c.get("/").text)

    def test_update_endpoints_and_source_install_guard(self):
        from unittest.mock import patch
        from app import updater
        c=self.client
        with patch.object(updater,"check_latest",return_value={"available":True,"version":"9.9.9"}):
            d=c.get("/api/updates/check").json()
            self.assertEqual(d["current"],updater.VERSION)
            self.assertTrue(d["available"])
            self.assertFalse(d["can_install"])
            self.assertEqual(c.post("/api/updates/install",json={"version":"9.9.9"}).status_code,403)
        self.assertIn("Software updates",c.get("/").text)

    def test_custom_recording_padding_extension_and_purge(self):
        c = self.client
        start = self.now + 1800
        stop = start + 3600
        response = c.post("/api/record", json={"channel_id":2,"title":"Custom timing","start":start,"stop":stop})
        self.assertEqual(response.status_code, 200, response.text)
        job = response.json()
        self.assertEqual((job["start"], job["stop"]), (start, stop))
        jid = job["id"]
        extend = c.post(f"/api/recordings/{jid}/extend", json={"minutes":30})
        self.assertEqual(extend.status_code, 200, extend.text)
        self.assertEqual(extend.json()["stop"], stop + 1800)
        overlap = c.post("/api/record", json={"channel_id":2,"title":"Overlap","start":start,"stop":stop})
        self.assertEqual(overlap.status_code, 409)
        padding = c.post("/api/record", json={"channel_id":1,"title":"Padded","start":start,"stop":stop,"pre_minutes":10,"post_minutes":30}).json()
        self.assertEqual((padding["start"],padding["stop"]), (start-600, stop+1800))
        self.assertEqual(c.post(f"/api/recordings/{jid}/cancel").status_code, 200)
        with closing(self.main.connect()) as db, db:
            db.execute("INSERT INTO jobs(channel_id,title,start,stop,status,created) VALUES(1,'Failed',?,?,'failed',?)", (start, stop, self.now))
        preview = c.get("/api/recordings/purge-preview").json()
        self.assertEqual(preview["statuses"]["failed"], 1)
        self.assertEqual(c.post("/api/recordings/purge-history", json={"confirm":"PURGE INACTIVE HISTORY"}).status_code, 200)
        self.assertEqual([x["title"] for x in c.get("/api/recordings").json()], ["Padded"])
        cmd = self.main.recording_command("ffmpeg","http://example.invalid",60,"test.mkv")
        self.assertIn("matroska",cmd)
        self.assertNotIn("-t",cmd)


if __name__ == "__main__":
    unittest.main()
