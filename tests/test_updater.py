"""Offline synthetic updater tests; never downloads or executes real installers."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch, MagicMock

from app import updater as u


def make_db(path, jobs=()):
    with closing(sqlite3.connect(path)) as c, c:
        c.execute("CREATE TABLE jobs(status TEXT,start INTEGER,stop INTEGER)")
        c.executemany("INSERT INTO jobs VALUES(?,?,?)", jobs)
        c.execute("CREATE TABLE settings(key TEXT,val TEXT)")
        c.execute("INSERT INTO settings VALUES('password','synthetic-hash')")


def release(tag="v0.16.0"):
    names = [f"HarborDVR-Setup-{tag}.exe", "SHA256SUMS.txt"]
    return {"tag_name":tag,"draft":False,"prerelease":False,
            "assets":[{"name":n,"browser_download_url":f"{u.DOWNLOAD}/{tag}/{n}"} for n in names]}


class UpdateLogicTests(unittest.TestCase):
    def test_versions_and_release_validation(self):
        self.assertGreater(u.version_tuple("0.15.10"),u.version_tuple("0.15.2"))
        self.assertEqual(u.release_info(release())["version"],"0.16.0")
        for bad in ("v0.16.0-rc1","../bad","1.2","1.2.3.4"):
            with self.assertRaises(ValueError):u.version_tuple(bad)
        bad=release()
        bad["assets"][0]["browser_download_url"]="https://example.invalid/payload.exe"
        with self.assertRaises(ValueError):u.release_info(bad)
        bad=release()
        bad["prerelease"]=True
        with self.assertRaises(ValueError):u.release_info(bad)

    def test_checksum_exact_match_and_duplicates(self):
        filename="HarborDVR-Setup-v0.16.0.exe"
        checksum="1"*64
        self.assertEqual(u.checksum_for(f"{checksum}  portable.zip\n{checksum}  {filename}\n",filename),checksum)
        for text in ("bad", f"{checksum}  {filename}.exe", f"{checksum}  {filename}\n{checksum}  {filename}"):
            with self.assertRaises(ValueError):u.checksum_for(text,filename)

    def test_download_rejects_other_hosts_and_http(self):
        for url in ("http://github.com/path","https://github.com.example.invalid/path","https://user@github.com/path"):
            with patch.object(u.requests,"get") as get:
                with self.assertRaises(ValueError):u.response_for(url)
                get.assert_not_called()

    def test_checksum_mismatch_does_not_leave_installer(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)
            info=u.release_info(release())
            fake=MagicMock()
            fake.__enter__.return_value=fake
            fake.iter_content.return_value=[b"not the verified executable"]
            with patch.object(u,"get_release",return_value=info),patch.object(u,"fetch_bytes",return_value=(("0"*64)+"  "+info["installer"]).encode()),patch.object(u,"response_for",return_value=fake):
                with self.assertRaises(ValueError):u.stage_installer(info["version"],path)
            self.assertEqual(list(path.iterdir()),[])

    def test_db_blockers_recording_and_imminent(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=Path(tmp).resolve()/"test.sqlite3"
            now=10000
            make_db(db,[("recording",now-60,now+60),("scheduled",now+1799,now+3600),("scheduled",now+1801,now+3600),("completed",now-100,now)])
            self.assertEqual(len(u.db_blockers(db,now)),2)
            with closing(sqlite3.connect(db)) as c,c:
                c.execute("DELETE FROM jobs WHERE status='recording' OR start<=?",(now+1800,))
            self.assertEqual(u.db_blockers(db,now),[])

    def test_backup_includes_wal_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            db=root/"source.sqlite3"; snap=root/"backup.sqlite3"
            make_db(db)
            with closing(sqlite3.connect(db)) as c:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("INSERT INTO settings VALUES('source','private synthetic')")
                c.commit()
                u.backup_database(db,snap)
                with closing(sqlite3.connect(snap)) as backup:
                    self.assertEqual(backup.execute("SELECT val FROM settings WHERE key='source'").fetchone()[0],"private synthetic")
                self.assertEqual(c.execute("SELECT count(*) FROM settings").fetchone()[0],2)

    def test_worker_rollback_does_not_restore_or_overwrite_actual_db(self):
        self.exercise_worker(fail_probe=True)

    def test_worker_success_keeps_database(self):
        self.exercise_worker(fail_probe=False)

    def exercise_worker(self,fail_probe):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve(); directory=root/"updates"/"attempt";directory.mkdir(parents=True)
            db=root/"dvr.sqlite3";make_db(db)
            marker=root/"updates"/"in-progress.json";marker.write_text("{}")
            plan=directory/"plan.json"
            plan.write_text(json.dumps({"root":str(root),"install_dir":str(root/"program"),"pid":123,"old":"0.15.1","new":"0.16.0","old_hash":"old","new_hash":"new","host":"0.0.0.0","port":8090,"autostart":True}))
            proc=MagicMock();proc.poll.return_value=None
            with patch.object(u,"wait_for_parent"),patch.object(u,"run_installer") as installer,patch.object(u,"probe_installed",side_effect=RuntimeError("bad probe") if fail_probe else None),patch.object(u.subprocess,"Popen",return_value=proc),patch.object(u.subprocess,"CREATE_NEW_CONSOLE",0,create=True),patch.object(u,"restarted_healthy",return_value=True):
                self.assertEqual(u.run_worker(plan),0)
            self.assertFalse(marker.exists())
            self.assertTrue((directory/"dvr.sqlite3").exists())
            self.assertEqual(installer.call_count,2 if fail_probe else 1)
            phase=u.read_json(root/"updates"/"status.json")["phase"]
            self.assertEqual(phase,"rolled_back" if fail_probe else "installed")
            with closing(sqlite3.connect(db)) as c:
                self.assertEqual(c.execute("SELECT val FROM settings WHERE key='password'").fetchone()[0],"synthetic-hash")

    def test_stale_maintenance_marker_prevents_server_start(self):
        import subprocess,sys
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()
            (root/"updates").mkdir()
            (root/"updates"/"in-progress.json").write_text("{}")
            p=subprocess.run([sys.executable,str(Path(__file__).resolve().parents[1]/"launcher.py")],env=dict(os.environ,HARBORDVR_DATA=str(root)),capture_output=True,text=True,timeout=15)
            self.assertNotEqual(p.returncode,0)
            self.assertIn("update is in progress",p.stderr)
            self.assertFalse((root/"dvr.sqlite3").exists())
