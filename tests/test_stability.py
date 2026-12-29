"""Isolated dashboard and reliability regression tests. No real DVR data or streams."""
from contextlib import closing, ExitStack
import gc
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch


class StabilityTests(unittest.TestCase):
    def setUp(self):
        self.stack=ExitStack()
        self.addCleanup(self.stack.close)
        self.temp=self.stack.enter_context(tempfile.TemporaryDirectory())
        self.root=Path(self.temp).resolve()
        self.stack.enter_context(patch.dict(os.environ,{"HARBORDVR_DATA":str(self.root)}))
        from app import main
        from fastapi.testclient import TestClient
        self.m=main
        self.rec=self.root/"recordings"
        self.rec.mkdir(exist_ok=True)
        self.stack.enter_context(patch.multiple(main, ROOT=self.root, DB=self.root/"dvr.sqlite3", RECORDINGS=self.rec,
            CACHE=self.root/"streams", recording_processes={},recording_health={},active_streams={},
            scheduler_state={'running':False,'last_tick':None,'last_success':None,'last_error':None,'consecutive_errors':0,'startup_repaired':0},
            scheduler_thread=None))
        main.setup()
        self.client=TestClient(main.app)
        self.addCleanup(gc.collect)
        self.addCleanup(self.client.close)
        self.now=int(time.time())
        with closing(main.connect()) as c,c:
            c.execute("INSERT INTO sources(id,name,m3u_url,enabled,updated) VALUES(1,'SECRET source name','http://example.invalid/SECRET-token',1,?)",(self.now,))
            c.execute("INSERT INTO channels(id,source,source_id,name,url) VALUES(1,'SECRET source name','1','SECRET channel','http://example.invalid/SECRET-stream')")
            c.execute("INSERT INTO programs(channel_id,title,start,stop) VALUES(1,'SECRET title',?,?)",(self.now+3600,self.now+7200))
        assert self.client.post('/api/setup',json={'password':'synthetic-secret-password'}).status_code==200
        assert self.client.post('/api/login',json={'password':'synthetic-secret-password'}).status_code==200

    def job(self,status='scheduled',start=None,stop=None,path=None,channel=1):
        with closing(self.m.connect()) as c,c:
            return c.execute("INSERT INTO jobs(channel_id,title,start,stop,status,path,created) VALUES(?, 'SECRET job title',?,?,?,?,?)",
                (channel,self.now+3600 if start is None else start,self.now+7200 if stop is None else stop,status,str(path) if path is not None else None,self.now)).lastrowid

    def status(self,jid):
        with closing(self.m.connect()) as c:
            return c.execute("SELECT status FROM jobs WHERE id=?",(jid,)).fetchone()[0]

    def test_delete_source_cancels_pending_before_archive_and_keeps_media(self):
        pending=self.job()
        media=self.rec/'saved.mkv';media.write_bytes(b'keep')
        completed=self.job('completed',path=media)
        response=self.client.delete('/api/sources/1')
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(response.json()['cancelled_scheduled'],1)
        self.assertEqual(self.status(pending),'cancelled')
        self.assertEqual(self.status(completed),'completed')
        self.assertEqual(media.read_bytes(),b'keep')
        self.assertEqual(self.client.get('/api/channels').json()['total'],0)

    def test_repeated_source_removal_preserves_archives(self):
        first=self.job('completed')
        self.assertEqual(self.client.delete('/api/sources/1').status_code,200)
        with closing(self.m.connect()) as c,c:
            c.execute("INSERT INTO sources(id,name,m3u_url,enabled) VALUES(1,'SECRET source name','http://example.invalid/new',1)")
            c.execute("INSERT INTO channels(id,source,source_id,name,url) VALUES(2,'SECRET source name','1','SECRET channel','http://example.invalid/new')")
        second=self.job('completed',channel=2)
        self.assertEqual(self.client.delete('/api/sources/1').status_code,200)
        self.assertEqual(self.status(first),'completed')
        self.assertEqual(self.status(second),'completed')
        self.assertEqual(self.client.get('/api/channels').json()['total'],0)

    def test_refresh_removed_channel_cancels_pending(self):
        pending=self.job()
        completed=self.job('completed')
        self.m.import_m3u(b'#EXTM3U\n#EXTINF:-1,Replacement\nhttp://example.invalid/new\n','SECRET source name')
        self.assertEqual(self.status(pending),'cancelled')
        self.assertEqual(self.status(completed),'completed')

    def test_startup_reconciliation_keeps_partial_media_and_valid_future_job(self):
        media=self.rec/'partial.mkv';media.write_bytes(b'partial capture')
        interrupted=self.job('recording',start=self.now-3600,stop=self.now-1,path=media)
        expired=self.job(start=self.now-100,stop=self.now-10)
        valid=self.job()
        stranded=self.job(channel=999)
        repaired=self.m.reconcile_interrupted_jobs(self.now)
        self.assertEqual(repaired,{'interrupted':1,'cancelled':1,'missed':1})
        self.assertEqual(self.status(interrupted),'failed')
        self.assertEqual(self.status(expired),'missed')
        self.assertEqual(self.status(stranded),'cancelled')
        self.assertEqual(self.status(valid),'scheduled')
        self.assertEqual(media.read_bytes(),b'partial capture')
        self.assertEqual(self.m.updater.db_blockers(self.m.DB,self.now),[])

    def test_offline_probe_does_not_reconcile(self):
        jid=self.job('recording',start=self.now-60,stop=self.now+60)
        with patch.dict(os.environ,{'HARBORDVR_UPDATE_PROBE':'1'}),patch.object(self.m.threading,'Thread') as spawn:
            self.m.startup()
            spawn.assert_not_called()
        self.assertEqual(self.status(jid),'recording')

    def test_missing_purge_blocks_disconnected_current_and_old_folders(self):
        missing=self.job('completed',path=self.rec/'not-there.mkv')
        old=self.job('completed',path=self.root/'offline-share'/'old.mkv')
        self.assertEqual(self.client.get('/api/recordings/missing-preview').status_code,409)
        p=self.client.post('/api/recordings/purge-missing',json={'confirm':'PURGE MISSING RECORDINGS'})
        self.assertEqual(p.status_code,409)
        self.assertEqual(self.status(missing),'completed')
        self.assertEqual(self.status(old),'completed')
        (self.root/'offline-share').mkdir()
        self.assertEqual(self.client.get('/api/recordings/missing-preview').json()['missing_count'],2)
        self.m.set_setting('recordings_path',str(self.root/'unavailable-current'))
        self.assertEqual(self.client.post('/api/recordings/purge-missing',json={'confirm':'PURGE MISSING RECORDINGS'}).status_code,409)
        self.assertEqual(self.status(old),'completed')

    def test_missing_purge_removes_only_confirmed_missing_history(self):
        media=self.rec/'present.mkv';media.write_bytes(b'keep')
        present=self.job('completed',path=media)
        missing=self.job('completed',path=self.rec/'missing.mkv')
        self.assertEqual(self.client.get('/api/recordings/missing-preview').json()['missing_count'],1)
        result=self.client.post('/api/recordings/purge-missing',json={'confirm':'PURGE MISSING RECORDINGS'})
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(result.json()['deleted_entries'],1)
        self.assertEqual(self.status(present),'completed')
        self.assertEqual(media.read_bytes(),b'keep')
        with closing(self.m.connect()) as c:self.assertIsNone(c.execute('SELECT id FROM jobs WHERE id=?',(missing,)).fetchone())

    def test_dashboard_and_diagnostics_privacy(self):
        self.job()
        d=self.client.get('/api/dashboard')
        self.assertEqual(d.status_code,200,d.text)
        data=d.json()
        self.assertEqual(data['upcoming_count'],1)
        self.assertEqual(data['sources']['enabled'],1)
        self.assertEqual(data['guide']['guide_channels'],1)
        self.assertTrue(data['storage']['available'])
        diag=self.client.get('/api/maintenance/diagnostics')
        self.assertEqual(diag.status_code,200,diag.text)
        self.assertNotIn('SECRET',diag.text)
        self.assertNotIn('password',diag.text)
        self.assertNotIn(str(self.root),diag.text)
        self.assertNotIn('http://',diag.text)
        self.assertIn('scheduler',diag.json())
        self.assertIn('Dashboard',self.client.get('/').text)

    def test_backup_download_auth_and_integrity(self):
        self.assertEqual(self.client.post('/api/maintenance/backup').status_code,403)
        r=self.client.post('/api/maintenance/backup',headers={'X-HarborDVR-Backup':'1'})
        self.assertEqual(r.status_code,200,r.text)
        info=r.json()
        stored=self.root/'backups'/info['name']
        self.assertTrue(stored.is_file())
        downloaded=self.client.get(info['download_url'])
        self.assertEqual(downloaded.status_code,200)
        self.assertEqual(downloaded.content,stored.read_bytes())
        with closing(sqlite3.connect(stored)) as c:
            self.assertEqual(c.execute('PRAGMA quick_check').fetchone()[0],'ok')
            self.assertEqual(c.execute('SELECT COUNT(*) FROM sources').fetchone()[0],1)
        self.client.post('/api/logout')
        self.assertEqual(self.client.get(info['download_url']).status_code,401)
        self.assertEqual(self.client.get('/api/maintenance/diagnostics').status_code,401)

    def test_scheduler_exception_retries_next_iteration(self):
        seen=[]
        real_connect=self.m.connect
        fail_once=[True]
        def connect():
            if fail_once[0]:
                fail_once[0]=False
                raise sqlite3.OperationalError('synthetic transient failure')
            return real_connect()
        class StopLoop(BaseException):pass
        def stop_after_two(_):
            seen.append(dict(self.m.scheduler_state))
            if len(seen)>=2:raise StopLoop()
        with patch.object(self.m,'reconcile_interrupted_jobs',return_value={'interrupted':0,'cancelled':0,'missed':0}),patch.object(self.m,'sync_passes'),patch.object(self.m,'connect',side_effect=connect),patch.object(self.m.time,'sleep',side_effect=stop_after_two):
            with self.assertRaises(StopLoop):self.m.worker()
        self.assertEqual(seen[0]['consecutive_errors'],1)
        self.assertEqual(seen[0]['last_error'],'OperationalError')
        self.assertEqual(seen[1]['consecutive_errors'],0)
        self.assertIsNotNone(seen[1]['last_success'])


if __name__=='__main__':unittest.main()
