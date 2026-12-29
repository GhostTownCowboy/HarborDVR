"""HarborDVR: local IPTV DVR proof of concept, Windows-friendly."""
from __future__ import annotations
import contextlib
import datetime as dt
import hashlib
import hmac
import json
import os
import sys
import getpass
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
from urllib.parse import urljoin
import xml.etree.ElementTree as ET

import requests
from app import updater
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT=Path(os.environ.get('HARBORDVR_DATA', Path.home()/'HarborDVR')).resolve()
ROOT.mkdir(parents=True,exist_ok=True)
(RECORDINGS:=ROOT/'recordings').mkdir(exist_ok=True)
(CACHE:=ROOT/'streams').mkdir(exist_ok=True)
DB=ROOT/'dvr.sqlite3'
STATIC=Path(__file__).resolve().parent/'static'
DEFAULT_FFMPEG=os.environ.get('HARBORDVR_FFMPEG','ffmpeg')
LOCAL_HOSTS={'127.0.0.1','::1','localhost'}
lock=threading.RLock()
active_streams={}
recording_processes={}
source_refreshing=set()
recording_health={}
# Only serialize the recording launch boundary with updater maintenance.
recording_start_lock=threading.RLock()
update_maintenance=threading.Event()
update_stage_lock=threading.Lock()
scheduler_state_lock=threading.Lock()
scheduler_state={'running':False,'last_tick':None,'last_success':None,'last_error':None,
                 'consecutive_errors':0,'startup_repaired':0}
scheduler_thread=None

def connect():
    c=sqlite3.connect(DB, timeout=30,check_same_thread=False)
    c.row_factory=sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    c.execute('PRAGMA busy_timeout=30000')
    return c

# A channel is browseable only when its playlist still exists and is enabled.
# Old one-time imports are not active managed sources and are archived on upgrade.
ACTIVE_CHANNEL_SQL = "EXISTS (SELECT 1 FROM sources src WHERE src.name=ch.source AND src.enabled=1) AND ch.id NOT IN (SELECT channel_id FROM hidden_channels)"

def cleanup_discontinued_channels(c):
    """Remove abandoned provider channels, retaining jobs and recorded files."""
    obsolete="(ch.source='builtin:iptv_org' OR (ch.source NOT LIKE 'archived:%' AND NOT EXISTS (SELECT 1 FROM sources s WHERE s.name=ch.source)))"
    ids=[r['id'] for r in c.execute('SELECT ch.id FROM channels ch WHERE '+obsolete)]
    preserved=removed=0
    for cid in ids:
        if c.execute('SELECT 1 FROM jobs WHERE channel_id=? LIMIT 1',(cid,)).fetchone():
            c.execute('UPDATE channels SET source=? WHERE id=?',('archived:discontinued:'+str(cid),cid))
            c.execute('INSERT OR IGNORE INTO hidden_channels(channel_id) VALUES(?)',(cid,))
            c.execute('DELETE FROM program_feeds WHERE program_id IN (SELECT id FROM programs WHERE channel_id=?)',(cid,))
            c.execute('DELETE FROM programs WHERE channel_id=?',(cid,))
            preserved+=1
        else:
            c.execute('DELETE FROM program_feeds WHERE program_id IN (SELECT id FROM programs WHERE channel_id=?)',(cid,))
            c.execute('DELETE FROM programs WHERE channel_id=?',(cid,))
            for t in ('favorites','profile_favorites','collection_channels','hidden_channels'):
                c.execute('DELETE FROM '+t+' WHERE channel_id=?',(cid,))
            c.execute('DELETE FROM stream_fallbacks WHERE primary_id=? OR alternate_id=?',(cid,cid))
            c.execute('DELETE FROM epg_matches WHERE channel_id=?',(cid,))
            c.execute('DELETE FROM channels WHERE id=?',(cid,))
            removed+=1
    c.execute('DELETE FROM builtin_feeds')
    c.execute("DELETE FROM epg_catalog WHERE feed_key IN ('builtin:iptv_org','builtin:epgtalk')")
    return {'deleted_unused_channels':removed,'archived_recording_channels':preserved}

def setup():
    with connect() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, val TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS viewing_profiles(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
        CREATE TABLE IF NOT EXISTS profile_favorites(profile_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,PRIMARY KEY(profile_id,channel_id));
        CREATE TABLE IF NOT EXISTS builtin_feeds(key TEXT PRIMARY KEY,enabled INTEGER NOT NULL DEFAULT 0,updated INTEGER,last_error TEXT,refresh_hours INTEGER NOT NULL DEFAULT 12,last_attempt INTEGER);
        CREATE TABLE IF NOT EXISTS sources(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, m3u_url TEXT NOT NULL, epg_url TEXT, enabled INTEGER NOT NULL DEFAULT 1, updated INTEGER, last_error TEXT);
        CREATE TABLE IF NOT EXISTS channels(id INTEGER PRIMARY KEY, source TEXT NOT NULL, source_id TEXT NOT NULL, name TEXT NOT NULL, url TEXT NOT NULL, logo TEXT, grp TEXT, tvg_id TEXT, updated INTEGER, UNIQUE(source,source_id));
        CREATE INDEX IF NOT EXISTS idx_chan_name ON channels(name);
        CREATE TABLE IF NOT EXISTS programs(id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, title TEXT NOT NULL, description TEXT, start INTEGER NOT NULL, stop INTEGER NOT NULL, category TEXT, UNIQUE(channel_id,start,stop,title));
        CREATE INDEX IF NOT EXISTS idx_prog_window ON programs(start,stop);
        CREATE INDEX IF NOT EXISTS idx_prog_channel ON programs(channel_id,start);
        CREATE TABLE IF NOT EXISTS epg_catalog(feed_key TEXT NOT NULL,epg_id TEXT NOT NULL,display_name TEXT NOT NULL, PRIMARY KEY(feed_key,epg_id));
        CREATE TABLE IF NOT EXISTS epg_matches(channel_id INTEGER PRIMARY KEY,feed_key TEXT NOT NULL,epg_id TEXT NOT NULL,assigned INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS program_feeds(program_id INTEGER NOT NULL, feed_key TEXT NOT NULL, PRIMARY KEY(program_id,feed_key));
        CREATE INDEX IF NOT EXISTS idx_program_feeds_feed ON program_feeds(feed_key);
        CREATE VIRTUAL TABLE IF NOT EXISTS search_index USING fts5(title,description,content='programs',content_rowid='id');
        CREATE TRIGGER IF NOT EXISTS programs_ai AFTER INSERT ON programs BEGIN INSERT INTO search_index(rowid,title,description) VALUES(new.id,new.title,new.description); END;
        CREATE TRIGGER IF NOT EXISTS programs_ad AFTER DELETE ON programs BEGIN INSERT INTO search_index(search_index,rowid,title,description) VALUES('delete',old.id,old.title,old.description); END;
        CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY,channel_id INTEGER NOT NULL, program_id INTEGER, title TEXT NOT NULL,start INTEGER NOT NULL,stop INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'scheduled',path TEXT,error TEXT,created INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY,expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS favorites(channel_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS user_collections(id INTEGER PRIMARY KEY,name TEXT NOT NULL UNIQUE);
        CREATE TABLE IF NOT EXISTS collection_channels(collection_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,PRIMARY KEY(collection_id,channel_id));
        CREATE TABLE IF NOT EXISTS hidden_channels(channel_id INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS passes(id INTEGER PRIMARY KEY, kind TEXT NOT NULL, query TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, created INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS suppressed_pass_programs(channel_id INTEGER NOT NULL,start INTEGER NOT NULL,stop INTEGER NOT NULL,PRIMARY KEY(channel_id,start,stop));
        CREATE TABLE IF NOT EXISTS stream_fallbacks(primary_id INTEGER PRIMARY KEY, alternate_id INTEGER NOT NULL, FOREIGN KEY(primary_id) REFERENCES channels(id));
        CREATE INDEX IF NOT EXISTS idx_pass_kind ON passes(enabled,kind);
        ''')
        jobcols={r['name'] for r in c.execute('PRAGMA table_info(jobs)')}
        if 'pass_id' not in jobcols:c.execute('ALTER TABLE jobs ADD COLUMN pass_id INTEGER')
        columns={r['name'] for r in c.execute('PRAGMA table_info(sources)')}
        if 'refresh_hours' not in columns:
            c.execute('ALTER TABLE sources ADD COLUMN refresh_hours INTEGER NOT NULL DEFAULT 0')
        if 'last_attempt' not in columns:
            c.execute('ALTER TABLE sources ADD COLUMN last_attempt INTEGER')
        c.execute("INSERT OR IGNORE INTO viewing_profiles(id,name) VALUES(1,'Default')")
        # IPTV-org was removed: no bundled playlist is created or refreshed.
        c.execute("UPDATE builtin_feeds SET enabled=0")
        c.execute("DELETE FROM builtin_feeds")
        # Remove guide entries exclusively imported from the retired bundled feeds.
        c.execute("DELETE FROM programs WHERE id IN (SELECT pf.program_id FROM program_feeds pf WHERE pf.feed_key LIKE 'builtin:%' AND NOT EXISTS (SELECT 1 FROM program_feeds other WHERE other.program_id=pf.program_id AND other.feed_key NOT LIKE 'builtin:%'))")
        c.execute("DELETE FROM program_feeds WHERE feed_key LIKE 'builtin:%'")
        c.execute("DELETE FROM epg_matches WHERE feed_key LIKE 'builtin:%'")
        c.execute("DELETE FROM epg_catalog WHERE feed_key LIKE 'builtin:%'")
        cleanup_discontinued_channels(c)
        if not c.execute("SELECT 1 FROM settings WHERE key='profile_favorites_migrated'").fetchone():
            c.execute("INSERT OR IGNORE INTO profile_favorites(profile_id,channel_id) SELECT 1,channel_id FROM favorites")
            c.execute("INSERT INTO settings(key,val) VALUES('profile_favorites_migrated','1')")
        if not c.execute("SELECT 1 FROM settings WHERE key='salt'").fetchone():
            c.execute("INSERT INTO settings VALUES('salt',?)",(secrets.token_hex(16),))

def setting(key,default=None):
    with connect() as c:
        r=c.execute('SELECT val FROM settings WHERE key=?',(key,)).fetchone()
        return r['val'] if r else default

def set_setting(key,val):
    with connect() as c:c.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET val=excluded.val',(key,str(val)))

def configured_ffmpeg():
    return setting('ffmpeg_path', DEFAULT_FFMPEG).strip() or DEFAULT_FFMPEG

def executable_ffmpeg(value):
    candidate = value.strip().strip('"')
    if not candidate:
        return None
    resolved = shutil.which(candidate)
    if not resolved and Path(candidate).is_file():
        resolved = str(Path(candidate).resolve())
    return resolved

def configured_recordings():
    return Path(setting('recordings_path', str(RECORDINGS))).expanduser().resolve()

def writable_folder(raw):
    path = Path(raw.strip().strip('"')).expanduser()
    if not path.is_dir():
        raise HTTPException(400, f'Recording directory is not visible to HarborDVR: {path}. Server runtime: {sys.platform}, account: {getpass.getuser()}. If mapped drive, use the UNC share path or run HarborDVR as the mapped-drive user.')
    try:
        import tempfile
        with tempfile.NamedTemporaryFile(prefix='.harbordvr-check-',dir=path,delete=True) as tmp:
            tmp.write(b'test')
            tmp.flush()
    except OSError as exc:
        raise HTTPException(400, f'Recording directory cannot be written to by HarborDVR ({getpass.getuser()}): {exc}')
    return path.resolve()

def path_diagnostics(ffmpeg, recordings):
    exe = executable_ffmpeg(ffmpeg)
    rec = Path(recordings.strip().strip('"')).expanduser()
    return {'server_platform': sys.platform, 'server_user': getpass.getuser(),
            'server_python': sys.executable, 'ffmpeg_path': ffmpeg,
            'ffmpeg_found': bool(exe), 'ffmpeg_resolved': exe,
            'recordings_path': str(rec), 'recordings_exists': rec.is_dir(),
            'recordings_writable': rec.is_dir() and os.access(rec, os.W_OK),
            'is_windows': os.name == 'nt'}

class AppSettings(BaseModel):
    ffmpeg_path: str
    recordings_path: str

def pw_hash(password):
    salt=bytes.fromhex(setting('salt'))
    return hashlib.pbkdf2_hmac('sha256',password.encode(),salt,240000).hex()

setup()
app=FastAPI(title='HarborDVR',docs_url=None,redoc_url=None)
app.mount('/static',StaticFiles(directory=STATIC),name='static')

class Login(BaseModel):
    password:str
class Password(BaseModel):
    password:str
class Source(BaseModel):
    url:str
    source:str='m3u'
class SourceConfig(BaseModel):
    name:str
    m3u_url:str
    epg_url:str|None=None
    enabled:bool=True
    refresh_hours:int=0
class JobIn(BaseModel):
    channel_id:int
    title:str
    start:int
    stop:int
    program_id:int|None=None
    pre_minutes:int=0
    post_minutes:int=0

@app.middleware('http')
async def auth(request:Request,call_next):
    path=request.url.path
    if update_maintenance.is_set() and path not in ('/','/api/status','/api/updates/status') and not path.startswith('/static/'):
        return JSONResponse({'error':'HarborDVR is preparing to restart for an update'},status_code=503)
    if path in ('/','/api/status','/api/login','/api/setup') or path.startswith('/static/'):
        return await call_next(request)
    if not setting('password'):
        return JSONResponse({'error':'Setup required'},status_code=403)
    token=request.cookies.get('hd_session','')
    if not token:
        return JSONResponse({'error':'Unauthorized'},status_code=401)
    with connect() as c:
        row=c.execute('SELECT expires FROM sessions WHERE token_hash=?',(hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
    if not row or row['expires']<time.time():
        return JSONResponse({'error':'Unauthorized'},status_code=401)
    return await call_next(request)

@app.get('/')
def index():return FileResponse(STATIC/'index.html')

@app.get('/api/status')
def status():
    with connect() as c:
        count=c.execute('SELECT count(*) n FROM channels ch WHERE '+ACTIVE_CHANNEL_SQL).fetchone()['n']
        prog=c.execute('SELECT count(*) n FROM programs p JOIN channels ch ON ch.id=p.channel_id WHERE '+ACTIVE_CHANNEL_SQL).fetchone()['n']
        sources=[dict(r) for r in c.execute('SELECT s.name,s.enabled,(SELECT COUNT(*) FROM channels ch WHERE ch.source=s.name) channel_rows FROM sources s ORDER BY s.name')]
    return {'version':updater.VERSION,'sources':sources,'ready':bool(setting('password')),'channels':count,'programs':prog,'ffmpeg':bool(executable_ffmpeg(configured_ffmpeg()))}

# Updates are authenticated, opt-in, and executable only from the local portal.
def update_local(request:Request):
    return bool(request.client and request.client.host in ('127.0.0.1','::1') and
                request.url.hostname in LOCAL_HOSTS)

def update_blockers():
    blockers=updater.db_blockers(DB)
    with lock:
        if any(p.poll() is None for p in recording_processes.values()):
            blockers.append('FFmpeg recording process is running')
        if any(x['process'].poll() is None and time.time()-x['last']<120 for x in active_streams.values()):
            blockers.append('Live TV is in use; stop playback and wait up to two minutes')
    return blockers

@app.get('/api/updates/status')
def update_status(request:Request):
    capable=bool(updater.installed_directory() and getattr(app.state,'update_shutdown',None) and update_local(request))
    status=updater.read_json(ROOT/'updates'/'status.json')
    phases=('downloading','backing_up','installing','rolling_back','restarting')
    marker=ROOT/'updates'/'in-progress.json'
    restarting=(status.get('phase')=='restarting' and time.time()-status.get('updated_at',0)<90)
    busy=update_stage_lock.locked() or marker.exists() or restarting
    if status.get('phase') in phases and not busy:
        status={'phase':'failed','message':'An earlier update did not complete; check the updates folder.'}
    return {'current':updater.VERSION,'can_install':capable,'state':status,
            'busy':busy,
            'blockers':update_blockers() if capable else []}

@app.get('/api/updates/check')
def update_check(request:Request,force:bool=False):
    return {**update_status(request),**updater.check_latest(force)}

class UpdateApproval(BaseModel):
    version:str

@app.post('/api/updates/install')
def install_update(body:UpdateApproval,request:Request):
    if not update_local(request) or request.headers.get('X-HarborDVR-Update')!='1':
        raise HTTPException(403,'Open HarborDVR on localhost on the Windows DVR machine to install an update.')
    folder=updater.installed_directory()
    shutdown=getattr(app.state,'update_shutdown',None)
    if not folder or not shutdown:
        raise HTTPException(409,'Automatic installation is offered only by the installed Windows launcher.')
    if not update_stage_lock.acquire(blocking=False):
        raise HTTPException(409,'An update is already in progress.')
    marker=ROOT/'updates'/'in-progress.json'
    try:
        last_state=updater.read_json(ROOT/'updates'/'status.json')
        if marker.exists() or (last_state.get('phase')=='restarting' and time.time()-last_state.get('updated_at',0)<90):
            raise HTTPException(409,'An update is already in progress.')
        latest=updater.check_latest()
        if not latest.get('available') or body.version!=latest.get('version'):
            raise HTTPException(409,'Check for updates and approve the current available version.')
        reasons=update_blockers()
        if reasons:raise HTTPException(409,'; '.join(reasons))
        updater.state(ROOT,'downloading','Preparing verified downloads while HarborDVR remains available.')

        def finish(directory,new_hash,old_hash):
            # Serialize with the scheduler's recording start and HLS process launch.
            with recording_start_lock,lock:
                reasons=update_blockers()
                if reasons:raise RuntimeError('; '.join(reasons))
                # An idle HLS process may remain in memory just before reaping.
                # Do not leave any old live FFmpeg children running during replacement.
                for key,stream in list(active_streams.items()):
                    proc=stream['process']
                    if proc.poll() is None:
                        proc.terminate()
                        proc.wait(timeout=5)
                    active_streams.pop(key,None)
                update_maintenance.set()
                try:
                    startup=Path(os.environ['APPDATA'])/'Microsoft/Windows/Start Menu/Programs/Startup/HarborDVR.lnk'
                    plan={'root':str(ROOT),'install_dir':str(folder),'pid':os.getpid(),
                          'old':updater.VERSION,'new':body.version,'new_hash':new_hash,'old_hash':old_hash,
                          'host':app.state.update_host,'port':app.state.update_port,'autostart':startup.exists()}
                    planfile=directory/'plan.json'
                    updater.atomic_json(planfile,plan)
                    updater.atomic_json(marker,{'plan':str(planfile)})
                    updater.state(ROOT,'restarting','Downloads verified. Stopping idle DVR to back up and install.')
                    subprocess.Popen([str(directory/'worker'/'HarborDVR.exe'),'--update-worker',str(planfile)],
                                     cwd=directory/'worker',creationflags=subprocess.CREATE_NEW_CONSOLE)
                    shutdown()
                except BaseException:
                    marker.unlink(missing_ok=True)
                    update_maintenance.clear()
                    raise

        def background():
            try:updater.stage_update(ROOT,folder,body.version,finish)
            finally:update_stage_lock.release()
        threading.Thread(target=background,daemon=True).start()
        return {'accepted':True,'version':body.version}
    except BaseException:
        update_stage_lock.release()
        raise

@app.get('/api/app-settings')
def read_app_settings():
    return path_diagnostics(configured_ffmpeg(), str(configured_recordings()))

@app.post('/api/path-diagnostics')
def diagnose_app_paths(body: AppSettings):
    return path_diagnostics(body.ffmpeg_path, body.recordings_path)

@app.put('/api/app-settings')
def update_app_settings(body: AppSettings):
    ffmpeg = body.ffmpeg_path.strip().strip('"')
    recordings_raw = body.recordings_path.strip().strip('"')
    problems = []
    exe = executable_ffmpeg(ffmpeg)
    if not exe:
        problems.append(f'FFmpeg path is not visible to the HarborDVR server: {ffmpeg}')
    else:
        try:
            result = subprocess.run([exe, '-version'], capture_output=True, text=True, timeout=8)
            if result.returncode != 0 or 'ffmpeg version' not in result.stdout.lower():
                problems.append(f'FFmpeg did not pass its version check: {ffmpeg}')
        except (OSError, subprocess.TimeoutExpired) as exc:
            problems.append(f'FFmpeg could not start: {exc}')
    try:
        recordings = writable_folder(recordings_raw)
    except HTTPException as exc:
        problems.append(str(exc.detail))
        recordings = None
    if problems:
        raise HTTPException(400, '; '.join(problems) + f' [HarborDVR runs on {sys.platform} as {getpass.getuser()}]')
    with connect() as c:
        c.executemany('INSERT INTO settings(key,val) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET val=excluded.val',
                      [('ffmpeg_path',str(exe)), ('recordings_path',str(recordings))])
    return read_app_settings()

@app.post('/api/setup')
def first_setup(body:Password):
    if setting('password'):raise HTTPException(403,'Already set up')
    if len(body.password)<12:raise HTTPException(400,'Use at least 12 characters')
    set_setting('password',pw_hash(body.password))
    return {'ok':True}

@app.post('/api/login')
def login(body:Login):
    expected=setting('password')
    if not expected or not hmac.compare_digest(expected,pw_hash(body.password)):
        raise HTTPException(401,'Incorrect password')
    token=secrets.token_urlsafe(36)
    with connect() as c:c.execute('INSERT INTO sessions VALUES(?,?)',(hashlib.sha256(token.encode()).hexdigest(),int(time.time())+86400))
    response=JSONResponse({'ok':True})
    # secure cookies enabled when behind TLS termination; host proxy must forward https
    response.set_cookie('hd_session',token,httponly=True,samesite='lax',secure=False,max_age=86400) # Private-network HTTP only; do not expose port 8090 publicly
    return response

@app.post('/api/logout')
def logout(request:Request):
    token=request.cookies.get('hd_session','')
    with connect() as c:c.execute('DELETE FROM sessions WHERE token_hash=?',(hashlib.sha256(token.encode()).hexdigest(),))
    response=JSONResponse({'ok':True});response.delete_cookie('hd_session');return response

@app.post('/api/sources/cleanup-inactive')
def clean_inactive_sources():
    with lock:
        if source_refreshing or builtin_refreshing:
            raise HTTPException(409,'Wait until sources finish refreshing')
        with connect() as c:return cleanup_discontinued_channels(c)

@app.get('/api/channels')
def channels(q:str='',group:str='',offset:int=0,limit:int=100,profile_id:int=1):
    offset=max(0,offset);limit=min(250,max(1,limit))
    where=[ACTIVE_CHANNEL_SQL if group!='__hidden__' else "EXISTS (SELECT 1 FROM sources src WHERE src.name=ch.source AND src.enabled=1)"];args=[]
    if q:where.append('ch.name LIKE ?');args.append('%'+q+'%')
    if group=='__favorites__':where.append('ch.id IN (SELECT channel_id FROM profile_favorites WHERE profile_id=?)');args.append(profile_id)
    elif group=='__hidden__':where.append('ch.id IN (SELECT channel_id FROM hidden_channels)')
    elif group.startswith('__collection_') and group[13:].isdigit():where.append('ch.id IN (SELECT channel_id FROM collection_channels WHERE collection_id=?)');args.append(int(group[13:]))
    elif group:where.append('ch.grp=?');args.append(group)
    clause=' AND '.join(where)
    with connect() as c:
        total=c.execute('SELECT count(*) n FROM channels ch WHERE '+clause,args).fetchone()['n']
        rows=c.execute('SELECT ch.id,ch.name,ch.logo,ch.grp,ch.tvg_id,CASE WHEN ch.id IN (SELECT channel_id FROM profile_favorites WHERE profile_id=?) THEN 1 ELSE 0 END favorite FROM channels ch WHERE '+clause+' ORDER BY favorite DESC,ch.name LIMIT ? OFFSET ?',[profile_id]+args+[limit,offset]).fetchall()
    return {'total':total,'items':[dict(r) for r in rows]}

class FavoriteRequest(BaseModel):
    favorite:bool
    profile_id:int=1

@app.put('/api/channels/{channel_id}/favorite')
def set_favorite(channel_id:int,body:FavoriteRequest):
    with connect() as c:
        if not c.execute('SELECT 1 FROM channels WHERE id=?',(channel_id,)).fetchone():raise HTTPException(404,'No channel')
        if body.profile_id < 1:raise HTTPException(400,'Invalid profile')
        if body.favorite:c.execute('INSERT OR IGNORE INTO profile_favorites(profile_id,channel_id) VALUES(?,?)',(body.profile_id,channel_id))
        else:c.execute('DELETE FROM profile_favorites WHERE profile_id=? AND channel_id=?',(body.profile_id,channel_id))
    return {'ok':True,'favorite':body.favorite}

class CollectionInput(BaseModel):
    name:str
class MembershipInput(BaseModel):
    channel_id:int
    included:bool=True
class VisibilityInput(BaseModel):
    hidden:bool

@app.get('/api/collections')
def list_collections():
    with connect() as c:
        return [dict(x) for x in c.execute('SELECT co.id,co.name,COUNT(cc.channel_id) count FROM user_collections co LEFT JOIN collection_channels cc ON cc.collection_id=co.id GROUP BY co.id ORDER BY co.name').fetchall()]

@app.post('/api/collections')
def create_collection(body:CollectionInput):
    name=body.name.strip()
    if not 1<=len(name)<=60:raise HTTPException(400,'Collection name must be 1–60 characters')
    with connect() as c:
        try:cur=c.execute('INSERT INTO user_collections(name) VALUES(?)',(name,))
        except sqlite3.IntegrityError:raise HTTPException(409,'That collection already exists')
        return {'id':cur.lastrowid,'name':name}

@app.delete('/api/collections/{collection_id}')
def remove_collection(collection_id:int):
    with connect() as c:
        if not c.execute('SELECT 1 FROM user_collections WHERE id=?',(collection_id,)).fetchone():raise HTTPException(404,'Collection not found')
        c.execute('DELETE FROM collection_channels WHERE collection_id=?',(collection_id,))
        c.execute('DELETE FROM user_collections WHERE id=?',(collection_id,))
    return {'ok':True}

@app.put('/api/collections/{collection_id}/channels')
def update_collection_member(collection_id:int,body:MembershipInput):
    with connect() as c:
        if not c.execute('SELECT 1 FROM user_collections WHERE id=?',(collection_id,)).fetchone():raise HTTPException(404,'Collection not found')
        if not c.execute('SELECT 1 FROM channels WHERE id=?',(body.channel_id,)).fetchone():raise HTTPException(404,'Channel not found')
        if body.included:c.execute('INSERT OR IGNORE INTO collection_channels VALUES(?,?)',(collection_id,body.channel_id))
        else:c.execute('DELETE FROM collection_channels WHERE collection_id=? AND channel_id=?',(collection_id,body.channel_id))
    return {'ok':True}

@app.get('/api/channels/{channel_id}/collections')
def channel_collections(channel_id:int):
    with connect() as c:
        if not c.execute('SELECT 1 FROM channels WHERE id=?',(channel_id,)).fetchone():raise HTTPException(404,'Channel not found')
        return [r['collection_id'] for r in c.execute('SELECT collection_id FROM collection_channels WHERE channel_id=?',(channel_id,))]

@app.put('/api/channels/{channel_id}/hidden')
def set_hidden(channel_id:int,body:VisibilityInput):
    with connect() as c:
        if not c.execute('SELECT 1 FROM channels WHERE id=?',(channel_id,)).fetchone():raise HTTPException(404,'Channel not found')
        if body.hidden:c.execute('INSERT OR IGNORE INTO hidden_channels VALUES(?)',(channel_id,))
        else:c.execute('DELETE FROM hidden_channels WHERE channel_id=?',(channel_id,))
    return {'ok':True,'hidden':body.hidden}

@app.get('/api/channels/duplicates')
def duplicate_channels(q:str='',limit:int=30):
    # Recommendations only, never auto-merge or change EPG/stream mappings.
    # Primary groups: same nonempty tvg-id; secondary: exact normalized channel title.
    limit=min(100,max(1,limit))
    with connect() as c:
        rows=c.execute('SELECT ch.id,ch.name,ch.source,ch.tvg_id,ch.grp FROM channels ch WHERE '+ACTIVE_CHANNEL_SQL+' ORDER BY ch.id').fetchall()
    groups={}
    for row in rows:
        name=re.sub(r'[^a-z0-9]+',' ',row['name'].lower()).strip()
        name=re.sub(r'^(us|uk|ca|au|usa|canada|australia)\s+','',name)
        tvg=(row['tvg_id'] or '').lower().strip()
        # Avoid generic single-word group collisions; never propose on numeric-only name.
        key='epg:'+tvg if tvg else ('name:'+name if len(name)>=5 and not name.isdigit() else None)
        if key:groups.setdefault(key,[]).append(dict(row))
    result=[]
    for key,items in groups.items():
        if len(items)<2:continue
        if q and q.lower() not in ' '.join(x['name'] for x in items).lower():continue
        result.append({'match':key,'items':items[:30],'total':len(items)})
    result.sort(key=lambda x:(-x['total'],x['match']))
    return {'groups':result[:limit], 'total_groups':len(result)}

class PassInput(BaseModel):
    kind:str
    query:str

@app.get('/api/passes')
def get_passes():
    with connect() as c:return [dict(x) for x in c.execute('SELECT * FROM passes ORDER BY id DESC').fetchall()]

@app.post('/api/passes')
def create_pass(body:PassInput):
    kind=body.kind.strip().lower();query=body.query.strip()
    if kind not in ('series','team') or len(query)<2 or len(query)>120:raise HTTPException(400,'Choose Series or Team and enter at least 2 characters (max 120)')
    with connect() as c:
        existing=c.execute('SELECT id FROM passes WHERE kind=? AND lower(query)=lower(?)',(kind,query)).fetchone()
        if existing:raise HTTPException(409,'A pass with that name already exists')
        cur=c.execute('INSERT INTO passes(kind,query,created) VALUES(?,?,?)',(kind,query,int(time.time())))
    sync_passes()
    return {'id':cur.lastrowid}

@app.delete('/api/passes/{pass_id}')
def delete_pass(pass_id:int, cancel_upcoming:bool=True):
    # Removing a pass must not keep creating recordings or silently retain its future jobs.
    now=int(time.time())
    with lock:
        with connect() as c:
            r=c.execute('SELECT * FROM passes WHERE id=?',(pass_id,)).fetchone()
            if not r:raise HTTPException(404,'Pass not found')
            # Older releases did not track ownership. For legacy jobs, cancel only
            # explicitly requested matching future titles, not ongoing/completed media.
            jobs=c.execute("SELECT j.id,j.channel_id,j.start,j.stop,j.title,j.pass_id FROM jobs j WHERE j.status='scheduled' AND j.stop>?",(now,)).fetchall()
            cancelled=0
            if cancel_upcoming:
                for job in jobs:
                    if job['pass_id']==pass_id or (job['pass_id'] is None and pass_matches(r['kind'],r['query'],job['title'])):
                        c.execute("UPDATE jobs SET status='cancelled' WHERE id=? AND status='scheduled'",(job['id'],))
                        c.execute('INSERT OR IGNORE INTO suppressed_pass_programs VALUES(?,?,?)',(job['channel_id'],job['start'],job['stop']))
                        cancelled+=1
            if cancel_upcoming:
                running=c.execute("SELECT id,title,pass_id,channel_id,start,stop FROM jobs WHERE status='recording'").fetchall()
                for job in running:
                    if job['pass_id']==pass_id or (job['pass_id'] is None and pass_matches(r['kind'],r['query'],job['title'])):
                        c.execute("UPDATE jobs SET status='cancelled',error='Pass removed' WHERE id=? AND status='recording'",(job['id'],))
                        c.execute('INSERT OR IGNORE INTO suppressed_pass_programs VALUES(?,?,?)',(job['channel_id'],job['start'],job['stop']))
                        proc=recording_processes.get(job['id'])
                        if proc is not None and proc.poll() is None:
                            try:proc.terminate()
                            except OSError:pass
                        cancelled+=1
            c.execute('DELETE FROM passes WHERE id=?',(pass_id,))
    return {'ok':True,'cancelled_upcoming':cancelled,'note':'Matching scheduled and active pass recordings stopped; existing video files preserved'}

def pass_matches(kind,query,title):
    # Conservative matching: all normalized words must appear as complete words.
    # Avoid short-team abbreviations matching unrelated titles.
    words=re.findall(r'\w+',query.casefold())
    title_words=set(re.findall(r'\w+',title.casefold()))
    return len(words)>0 and all(w in title_words for w in words)

def sync_passes():
    now=int(time.time());created=0
    with connect() as c:
        rules=c.execute('SELECT * FROM passes WHERE enabled=1').fetchall()
        if not rules:return {'created':0}
        # Limit to 14 days to avoid runaway scheduling; repeated sync catches new data.
        programs=c.execute(f'SELECT p.id,p.channel_id,p.title,p.start,p.stop FROM programs p JOIN channels ch ON ch.id=p.channel_id WHERE {ACTIVE_CHANNEL_SQL} AND p.stop>? AND p.start<? ORDER BY p.start',(now,now+14*86400)).fetchall()
        for p in programs:
            matching=next((r for r in rules if pass_matches(r['kind'],r['query'],p['title'])),None)
            if matching:
                # Explicit cancellation is permanent for this event, even after a purge.
                if c.execute('SELECT 1 FROM suppressed_pass_programs WHERE channel_id=? AND start=? AND stop=?',(p['channel_id'],p['start'],p['stop'])).fetchone():continue
                exists=c.execute('SELECT 1 FROM jobs WHERE channel_id=? AND program_id=?',(p['channel_id'],p['id'])).fetchone()
                if not exists:
                    c.execute('INSERT INTO jobs(channel_id,program_id,title,start,stop,status,created,pass_id) VALUES(?,?,?,?,?,?,?,?)',(p['channel_id'],p['id'],p['title'],max(now,p['start']-(15*60 if matching['kind']=='team' else 5*60)),p['stop']+(120*60 if matching['kind']=='team' else 15*60),'scheduled',now,matching['id']));created+=1
    return {'created':created}

@app.post('/api/passes/sync')
def sync_passes_api():return sync_passes()

@app.get('/api/passes/preview')
def preview_pass(kind:str,query:str):
    if kind not in ('team','series'):raise HTTPException(400,'Invalid pass type')
    now=int(time.time())
    with connect() as c:
        rows=c.execute(f'SELECT p.id,p.title,p.start,p.stop,p.category,ch.name channel FROM programs p JOIN channels ch ON ch.id=p.channel_id WHERE {ACTIVE_CHANNEL_SQL} AND p.stop>? AND p.start<? ORDER BY p.start LIMIT 50000',(now,now+14*86400)).fetchall()
    results=[dict(r) for r in rows if pass_matches(kind,query,r['title'])]
    return {'total':len(results),'items':results[:25]}

# Explicit fallback mapping: do not guess equivalent streams from similar names.
class FallbackRequest(BaseModel):
    alternate_id:int|None = None

@app.get('/api/fallbacks')
def list_fallbacks():
    with connect() as c:
        return [dict(r) for r in c.execute('''SELECT f.primary_id,f.alternate_id,a.name primary_name,b.name alternate_name
            FROM stream_fallbacks f JOIN channels a ON a.id=f.primary_id
            JOIN channels b ON b.id=f.alternate_id ORDER BY a.name''').fetchall()]

@app.put('/api/fallbacks/{channel_id}')
def update_fallback(channel_id:int,body:FallbackRequest):
    with connect() as c:
        if not c.execute('SELECT 1 FROM channels WHERE id=?',(channel_id,)).fetchone():raise HTTPException(404,'Primary channel not found')
        if body.alternate_id is not None:
            if body.alternate_id==channel_id:raise HTTPException(400,'Alternate cannot be the same channel')
            if not c.execute('SELECT 1 FROM channels WHERE id=?',(body.alternate_id,)).fetchone():raise HTTPException(404,'Alternate channel not found')
            c.execute('INSERT INTO stream_fallbacks(primary_id,alternate_id) VALUES(?,?) ON CONFLICT(primary_id) DO UPDATE SET alternate_id=excluded.alternate_id',(channel_id,body.alternate_id))
        else:c.execute('DELETE FROM stream_fallbacks WHERE primary_id=?',(channel_id,))
    return {'ok':True}

@app.get('/api/sports/search')
def sports_search(q:str='',limit:int=100):
    # Search normalized team aliases as a group, not just a literal phrase.
    q=q.strip()
    if len(q)<2:return []
    aliases={
      'tampa bay lightning':['tampa bay lightning','lightning','tbl','tb lightning'],
      'tampa bay rays':['tampa bay rays','rays','tbr','tb rays'],
      'nhl':['nhl','hockey'], 'mlb':['mlb','baseball'],
      'ahl':['ahl'], 'milb':['milb','minor league baseball'], 'afl':['afl']
    }
    low=q.casefold()
    variations=aliases.get(low,[low])
    # Safe LIKE patterns and limited results; results still must originate in EPG.
    now=int(time.time())
    conditions=' OR '.join(["(lower(p.title) LIKE ? OR lower(coalesce(p.description, '')) LIKE ?)" for _ in variations])
    vals=[]
    for v in variations:vals.extend(['%'+v+'%','%'+v+'%'])
    with connect() as c:
        rows=c.execute(f'''SELECT p.id,p.channel_id,p.title,p.description,p.start,p.stop,ch.name channel
        FROM programs p JOIN channels ch ON ch.id=p.channel_id
        WHERE {ACTIVE_CHANNEL_SQL} AND p.stop>? AND ({conditions}) ORDER BY p.start LIMIT ?''',[now]+vals+[min(200,max(1,limit))]).fetchall()
    return [dict(r) for r in rows]

@app.get('/api/groups')
def groups():
    with connect() as c:rows=c.execute('SELECT ch.grp,count(*) n FROM channels ch WHERE '+ACTIVE_CHANNEL_SQL+' GROUP BY ch.grp ORDER BY n DESC LIMIT 500').fetchall()
    return [dict(r) for r in rows]

@app.get('/api/search')
def search(q:str='',limit:int=100):
    if not q.strip():return []
    words=re.findall(r'[\w]+',q,flags=re.UNICODE)
    if not words:return []
    query=' AND '.join('"'+w.replace('"','')+'"*' for w in words[:12])
    with connect() as c:
        try:
            rows=c.execute(f'''SELECT p.id,p.channel_id,p.title,p.description,p.start,p.stop,ch.name channel
                FROM search_index s JOIN programs p ON p.id=s.rowid JOIN channels ch ON ch.id=p.channel_id
                WHERE {ACTIVE_CHANNEL_SQL} AND search_index MATCH ? AND p.stop>? ORDER BY p.start LIMIT ?''',(query,int(time.time()),min(200,limit))).fetchall()
        except sqlite3.OperationalError:return []
    return [dict(r) for r in rows]

@app.get('/api/guide')
def guide(channel_ids:str,start:int|None=None,hours:int=6):
    ids=[int(x) for x in channel_ids.split(',') if x.isdecimal()][:100]
    if not ids:return []
    start=start or int(time.time())
    end=start+max(1,min(168,hours))*3600
    with connect() as c:
        marks=','.join('?' for _ in ids)
        rows=c.execute(f'''SELECT p.id,p.channel_id,p.title,p.description,p.start,p.stop,p.category,ch.name channel FROM programs p
          JOIN channels ch ON ch.id=p.channel_id WHERE {ACTIVE_CHANNEL_SQL} AND p.channel_id IN ({marks}) AND p.stop>? AND p.start<? ORDER BY p.channel_id,p.start''',ids+[start,end]).fetchall()
    return [dict(r) for r in rows]

@app.get('/api/guide/range')
def guide_range():
    """Report actual stored guide coverage (not an assumed provider horizon)."""
    now=int(time.time())
    with connect() as c:
        row=c.execute(f"""SELECT COUNT(*) AS programs, MIN(p.start) AS earliest,
             MAX(p.stop) AS latest,
             SUM(CASE WHEN p.stop>? THEN 1 ELSE 0 END) AS upcoming,
             COUNT(DISTINCT p.channel_id) AS guide_channels
             FROM programs p JOIN channels ch ON ch.id=p.channel_id
             WHERE {ACTIVE_CHANNEL_SQL}""",(now,)).fetchone()
        sources=[dict(r) for r in c.execute('SELECT name,enabled,updated,last_error FROM sources ORDER BY name')]
    return {'programs':row['programs'],'earliest':row['earliest'],
            'latest':row['latest'],'upcoming':row['upcoming'] or 0,
            'guide_channels':row['guide_channels'],
            'future_hours':round(max(0,(row['latest'] or now)-now)/3600,1),
            'sources':sources}

def download(url,max_bytes=150_000_000):
    if not url.startswith(('http://','https://')):raise HTTPException(400,'HTTP(S) URL required')
    with requests.get(url,timeout=(10,120),stream=True) as r:
        r.raise_for_status()
        result=bytearray()
        for chunk in r.iter_content(256*1024):
            result.extend(chunk)
            if len(result)>max_bytes:raise HTTPException(413,'Source exceeds size limit')
    return bytes(result)

def import_m3u(data:bytes, source_name='m3u'):
    text=data.decode('utf-8-sig',errors='replace')
    lines=text.splitlines()
    if not lines or not lines[0].strip().startswith('#EXTM3U'):raise ValueError('Not an M3U playlist')
    ext=None;rows=[]
    for line in lines[1:]:
        line=line.strip()
        if line.startswith('#EXTINF:'):
            label=line.split(',',1)[-1].strip()
            fields=dict(re.findall(r'([\w-]+)="([^"]*)"',line))
            ext=(label,fields)
        elif ext and line and not line.startswith('#'):
            if line.startswith(('http://','https://')):
                label,fields=ext
                rows.append((label,line,fields.get('tvg-logo',''),fields.get('group-title',''),fields.get('tvg-id','')))
            ext=None
    if not rows:raise ValueError('Playlist contained no valid channels; existing catalog preserved')
    # Stable IDs within each source based on the tvg-id/name/URL, never row index.
    # Duplicate identical entries within one playlist resolve to a single channel.
    imported=int(time.time()*1000)
    with connect() as c:
        c.execute('BEGIN')
        for name,url,logo,grp,tvg in rows:
            ident=hashlib.sha256((tvg+'\0'+name+'\0'+url).encode()).hexdigest()
            c.execute("""INSERT INTO channels(source,source_id,name,url,logo,grp,tvg_id,updated) VALUES(?,?,?,?,?,?,?,?)
              ON CONFLICT(source,source_id) DO UPDATE SET name=excluded.name,url=excluded.url,logo=excluded.logo,grp=excluded.grp,tvg_id=excluded.tvg_id,updated=excluded.updated""",
              (source_name,ident,name,url,logo,grp,tvg,imported))
        stale=[r['id'] for r in c.execute('SELECT id FROM channels WHERE source=? AND (updated IS NULL OR updated!=?)',(source_name,imported))]
        for cid in stale:
            c.execute("UPDATE jobs SET status='cancelled',error='Channel removed from refreshed playlist' WHERE channel_id=? AND status='scheduled'",(cid,))
            c.execute('DELETE FROM program_feeds WHERE program_id IN (SELECT id FROM programs WHERE channel_id=?)',(cid,))
            c.execute('DELETE FROM programs WHERE channel_id=?',(cid,))
            if c.execute('SELECT 1 FROM jobs WHERE channel_id=? LIMIT 1',(cid,)).fetchone():
                c.execute('UPDATE channels SET source=? WHERE id=?',('archived:refresh:'+str(cid),cid))
                c.execute('INSERT OR IGNORE INTO hidden_channels(channel_id) VALUES(?)',(cid,))
            else:
                for tbl in ('favorites','profile_favorites','collection_channels','hidden_channels'):
                    c.execute('DELETE FROM '+tbl+' WHERE channel_id=?',(cid,))
                c.execute('DELETE FROM stream_fallbacks WHERE primary_id=? OR alternate_id=?',(cid,cid))
                c.execute('DELETE FROM epg_matches WHERE channel_id=?',(cid,))
                c.execute('DELETE FROM channels WHERE id=?',(cid,))
    return len(rows)

def xmltime(s):
    # XMLTV date times include an offset; default is UTC for missing zone
    s=s.strip()
    stamp=s[:14]; zone=s[14:].strip()
    value=dt.datetime.strptime(stamp,'%Y%m%d%H%M%S').replace(tzinfo=dt.timezone.utc)
    if zone and re.fullmatch(r'[+-]\d{4}',zone):
        sign=1 if zone[0]=='+' else -1
        mins=sign*(int(zone[1:3])*60+int(zone[3:5]))
        value=value.replace(tzinfo=dt.timezone(dt.timedelta(minutes=mins)))
    return int(value.timestamp())

def import_xmltv(data:bytes, source_name=None):
    import gzip
    if data[:2]==b'\x1f\x8b':data=gzip.decompress(data)
    root=ET.fromstring(data)
    with connect() as c:
        mapping={}
        sql='SELECT id,tvg_id FROM channels WHERE tvg_id IS NOT NULL AND tvg_id!=""'
        args=[]
        if source_name is not None:
            sql+=' AND source=?';args.append(source_name)
        for r in c.execute(sql,args):mapping.setdefault(r['tvg_id'],[]).append(r['id'])
        if source_name is None:
            c.execute('DELETE FROM program_feeds')
            c.execute('DELETE FROM programs')
        else:
            c.execute('DELETE FROM program_feeds WHERE program_id IN (SELECT id FROM programs WHERE channel_id IN (SELECT id FROM channels WHERE source=?))',(source_name,))
            c.execute('DELETE FROM programs WHERE channel_id IN (SELECT id FROM channels WHERE source=?)',(source_name,))
        for r in c.execute("SELECT channel_id,epg_id FROM epg_matches WHERE feed_key='builtin:epgtalk'"):
            mapping.setdefault(r['epg_id'],[]).append(r['channel_id'])
        for key in mapping:mapping[key]=list(set(mapping[key]))
        added=0
        for p in root.iter('programme'):
            channel_ids=mapping.get(p.get('channel'),[])
            if not channel_ids:continue
            try:
                start=xmltime(p.attrib['start']);stop=xmltime(p.attrib['stop'])
                if stop<=start:continue
            except (ValueError,KeyError):continue
            title=p.findtext('title') or 'Untitled'
            desc=p.findtext('desc') or ''
            cat=p.findtext('category') or ''
            for channel_id in channel_ids:
                c.execute('INSERT OR IGNORE INTO programs(channel_id,title,description,start,stop,category) VALUES(?,?,?,?,?,?)',(channel_id,title,desc,start,stop,cat));added+=1
    return added

@app.post('/api/import/m3u')
def ingest_m3u(body:Source):
    try:return {'channels':import_m3u(download(body.url))}
    except (requests.RequestException,ValueError) as exc:raise HTTPException(400,str(exc))

@app.post('/api/import/xmltv')
def ingest_xmltv(body:Source):
    try:return {'programs':import_xmltv(download(body.url,max_bytes=350_000_000))}
    except (requests.RequestException,ValueError,ET.ParseError) as exc:raise HTTPException(400,str(exc))

BUILTIN_FEEDS={}

class EnabledInput(BaseModel):
    enabled:bool

class ProfileInput(BaseModel):
    name:str

@app.get('/api/profiles')
def profiles():
    with connect() as c:return [dict(r) for r in c.execute('SELECT id,name FROM viewing_profiles ORDER BY id')]

@app.post('/api/profiles')
def add_profile(body:ProfileInput):
    name=body.name.strip()
    if not name or len(name)>48:raise HTTPException(400,'Profile name must be 1-48 characters')
    with connect() as c:
        try:row=c.execute('INSERT INTO viewing_profiles(name) VALUES(?)',(name,))
        except sqlite3.IntegrityError:raise HTTPException(409,'Profile name already exists')
        return {'id':row.lastrowid,'name':name}

def dashboard_snapshot():
    now=int(time.time())
    with contextlib.closing(connect()) as c:
        counts=dict(c.execute(f"""SELECT COUNT(*) AS channels,
          (SELECT COUNT(DISTINCT p.channel_id) FROM programs p JOIN channels ch ON ch.id=p.channel_id
           WHERE {ACTIVE_CHANNEL_SQL} AND p.stop>?) AS guide_channels
          FROM channels ch WHERE {ACTIVE_CHANNEL_SQL}""",(now,)).fetchone())
        latest=c.execute(f"""SELECT MAX(p.stop) FROM programs p JOIN channels ch ON ch.id=p.channel_id
                               WHERE {ACTIVE_CHANNEL_SQL} AND p.stop>?""",(now,)).fetchone()[0]
        source=dict(c.execute("""SELECT COUNT(*) AS total,COALESCE(SUM(enabled=1),0) AS enabled,
             COALESCE(SUM(enabled=1 AND last_error IS NOT NULL AND last_error!=''),0) AS errors,
             COALESCE(SUM(enabled=1 AND updated IS NULL),0) AS pending,
             MAX(CASE WHEN enabled=1 THEN updated END) AS last_refresh
             FROM sources""").fetchone())
        scheduled_sql="""FROM jobs j JOIN channels ch ON ch.id=j.channel_id
             JOIN sources src ON src.name=ch.source AND src.enabled=1
             WHERE j.status='scheduled' AND j.stop>?"""
        upcoming=c.execute("SELECT COUNT(*) "+scheduled_sql,(now,)).fetchone()[0]
        next_jobs=[dict(r) for r in c.execute("SELECT j.id,j.title,j.start,j.stop,ch.name AS channel "+scheduled_sql+" ORDER BY j.start,j.id LIMIT 5",(now,))]
    health=get_recording_health()
    # No file paths, FFmpeg URLs or raw errors in the dashboard recording summary.
    active=[{k:j[k] for k in ('id','title','start','stop','bytes_written','ffmpeg_running','seconds_since_growth','health')} for j in health]
    try:
        directory=configured_recordings()
        if not directory.is_dir():raise OSError('Recording directory unavailable')
        usage=shutil.disk_usage(directory)
        storage={'available':True,'total':usage.total,'free':usage.free}
    except (OSError,ValueError):
        storage={'available':False,'total':None,'free':None}
    try:ffmpeg=bool(executable_ffmpeg(configured_ffmpeg()))
    except (OSError,ValueError):ffmpeg=False
    return {'version':updater.VERSION,'now':now,'active_recordings':active,'upcoming_count':upcoming,
            'next_recordings':next_jobs,'guide':dict(counts,latest=latest),
            'sources':source,'storage':storage,'ffmpeg_found':ffmpeg,'scheduler':scheduler_health()}

@app.get('/api/dashboard')
def dashboard():
    return dashboard_snapshot()

@app.get('/api/maintenance/diagnostics')
def diagnostics():
    """Allowlisted diagnostic fields only; deliberately omit all runtime paths and names."""
    d=dashboard_snapshot()
    return {'version':d['version'],'platform':sys.platform,'timestamp':d['now'],
            'scheduler':d['scheduler'],'guide':d['guide'],'sources':d['sources'],
            'storage':d['storage'],'ffmpeg_found':d['ffmpeg_found'],
            'active_recordings':len(d['active_recordings']),
            'recordings_needing_attention':sum(j['health']!='healthy' for j in d['active_recordings']),
            'upcoming_recordings':d['upcoming_count']}

@app.post('/api/maintenance/backup')
def create_database_backup(request:Request):
    if request.headers.get('X-HarborDVR-Backup')!='1':
        raise HTTPException(403,'Explicit backup request required')
    folder=ROOT/'backups'
    folder.mkdir(exist_ok=True)
    name='HarborDVR-'+dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+secrets.token_hex(8)+'.sqlite3'
    destination=folder/name
    partial=destination.with_suffix('.partial')
    try:
        updater.backup_database(DB,partial)
        partial.replace(destination)
    except Exception:
        partial.unlink(missing_ok=True)
        raise HTTPException(500,'Database backup failed. Check available local disk space.')
    return {'name':name,'bytes':destination.stat().st_size,'download_url':'/api/maintenance/backups/'+name}

@app.get('/api/maintenance/backups/{name}')
def download_database_backup(name:str):
    if not re.fullmatch(r'HarborDVR-\d{8}T\d{6}Z-[0-9a-f]{16}\.sqlite3',name):
        raise HTTPException(404,'Backup not found')
    folder=(ROOT/'backups').resolve()
    file=(folder/name).resolve()
    if not file.is_relative_to(folder) or not file.is_file():
        raise HTTPException(404,'Backup not found')
    return FileResponse(file,media_type='application/octet-stream',filename=name,headers={'Cache-Control':'no-store'})

@app.get('/api/storage')
def storage_dashboard():
    directory=configured_recordings()
    try:
        total,used,free=shutil.disk_usage(directory)
        with connect() as c:
            rows=c.execute('SELECT path,status FROM jobs WHERE path IS NOT NULL').fetchall()
        paths=set(r['path'] for r in rows if r['path'])
        tracked=0;count=0
        for path in paths:
            try:tracked+=Path(path).stat().st_size;count+=1
            except OSError:pass
        return {'path':str(directory),'total':total,'used':used,'free':free,'recorded_bytes':tracked,'recorded_files':count,'error':None}
    except OSError as exc:return {'path':str(directory),'error':str(exc)}

@app.get('/api/builtin-feeds')
def list_builtin_feeds():
    return []

def remove_feed_programs(c,feed_key):
    """Remove only guide rows exclusively owned by this EPG source."""
    rows=[r['program_id'] for r in c.execute('SELECT program_id FROM program_feeds WHERE feed_key=?',(feed_key,))]
    c.execute('DELETE FROM program_feeds WHERE feed_key=?',(feed_key,))
    removed=0
    for pid in rows:
        if not c.execute('SELECT 1 FROM program_feeds WHERE program_id=?',(pid,)).fetchone():
            # Legacy imports cannot be attributed retroactively. Explicitly associated
            # rows imported after this update can be removed safely.
            removed+=c.execute('DELETE FROM programs WHERE id=?',(pid,)).rowcount
    return removed

@app.put('/api/builtin-feeds/{key}')
def set_builtin_enabled(key:str,body:EnabledInput):
    if key not in BUILTIN_FEEDS:raise HTTPException(404,'Unknown built-in feed')
    with lock:
        if key in builtin_refreshing:raise HTTPException(409,'Feed is refreshing; try again when it finishes')
        with connect() as c:
            c.execute('UPDATE builtin_feeds SET enabled=? WHERE key=?',(int(body.enabled),key))
            removed=remove_feed_programs(c,'builtin:'+key) if not body.enabled and BUILTIN_FEEDS[key]['kind']=='epg' else 0
    return {'ok':True,'enabled':body.enabled,'removed_feed_programs':removed}

builtin_refreshing=set()
def refresh_builtin(key):
    cfg=BUILTIN_FEEDS[key]
    with connect() as c:row=c.execute('SELECT enabled FROM builtin_feeds WHERE key=?',(key,)).fetchone()
    if not row or not row['enabled']:raise HTTPException(400,'Enable this built-in feed before refreshing')
    raise HTTPException(410,'Bundled feeds removed; use managed sources')
    with connect() as c:c.execute('UPDATE builtin_feeds SET last_attempt=? WHERE key=?',(int(time.time()),key))
    try:
        data=download(cfg['url'],350_000_000 if cfg['kind']=='epg' else 150_000_000)
        if cfg['kind']=='epg':
            # Exact tvg-id matching across sources, without clearing unrelated guide records.
            # Only insert missing guide records; do not rewrite the existing guide.
            result={'programs':import_builtin_epg(data)}
        with connect() as c:c.execute('UPDATE builtin_feeds SET updated=?,last_error=NULL WHERE key=?',(int(time.time()),key))
        return result
    except Exception as exc:
        with connect() as c:c.execute('UPDATE builtin_feeds SET last_error=? WHERE key=?',(str(exc)[:500],key))
        raise HTTPException(400,'Built-in refresh failed: '+str(exc)[:300])

def import_builtin_epg(data:bytes):
    import gzip
    if data[:2]==b'\x1f\x8b':data=gzip.decompress(data)
    root=ET.fromstring(data)
    with connect() as c:
        c.execute("DELETE FROM epg_catalog WHERE feed_key='builtin:epgtalk'")
        for ch in root.findall('channel'):
            epg_id=ch.get('id')
            if epg_id:
                c.execute('INSERT OR REPLACE INTO epg_catalog(feed_key,epg_id,display_name) VALUES(?,?,?)',('builtin:epgtalk',epg_id,ch.findtext('display-name') or epg_id))
        mapping={}
        for r in c.execute("SELECT id,tvg_id FROM channels WHERE tvg_id IS NOT NULL AND tvg_id!=''"):
            mapping.setdefault(r['tvg_id'],[]).append(r['id'])
        for r in c.execute("SELECT channel_id,epg_id FROM epg_matches WHERE feed_key='builtin:epgtalk'"):
            mapping.setdefault(r['epg_id'],[]).append(r['channel_id'])
        for key in mapping:mapping[key]=list(set(mapping[key]))
        added=0
        for p in root.iter('programme'):
            channel_ids=mapping.get(p.get('channel'),[])
            if not channel_ids:continue
            try:
                start=xmltime(p.attrib['start']);stop=xmltime(p.attrib['stop'])
                if stop<=start:continue
            except (ValueError,KeyError):continue
            for cid in channel_ids:
                cur=c.execute('INSERT OR IGNORE INTO programs(channel_id,title,description,start,stop,category) VALUES(?,?,?,?,?,?)',
                    (cid,p.findtext('title') or 'Untitled',p.findtext('desc') or '',start,stop,p.findtext('category') or ''))
                existing=c.execute('SELECT id FROM programs WHERE channel_id=? AND start=? AND stop=? AND title=?',(cid,start,stop,p.findtext('title') or 'Untitled')).fetchone()
                if existing:c.execute('INSERT OR IGNORE INTO program_feeds(program_id,feed_key) VALUES(?,?)',(existing['id'],'builtin:epgtalk'))
                added+=cur.rowcount
    return added

@app.post('/api/builtin-feeds/{key}/refresh')
def manual_builtin_refresh(key:str):
    if key not in BUILTIN_FEEDS:raise HTTPException(404,'Unknown built-in feed')
    with lock:
        if key in builtin_refreshing:raise HTTPException(409,'Feed already refreshing')
        builtin_refreshing.add(key)
    try:return refresh_builtin(key)
    finally:
        with lock:builtin_refreshing.discard(key)

@app.get('/api/sources')
def list_sources():
    with connect() as c:
        return [dict(r) for r in c.execute('SELECT id,name,enabled,updated,last_error,refresh_hours,last_attempt,(SELECT COUNT(*) FROM channels ch WHERE ch.source=sources.name) AS cached_channels,CASE WHEN epg_url IS NOT NULL AND epg_url!="" THEN 1 ELSE 0 END has_epg FROM sources ORDER BY name')]

@app.post('/api/sources')
def add_source(body:SourceConfig):
    name=body.name.strip()
    if body.refresh_hours not in (0,1,3,6,12,24):raise HTTPException(400,'Invalid refresh interval')
    if not name or len(name)>80:raise HTTPException(400,'Enter a source name under 80 characters')
    for url in [body.m3u_url,body.epg_url]:
        if url and not url.startswith(('http://','https://')):raise HTTPException(400,'HTTP(S) URLs only')
    with connect() as c:
        try:
            cursor=c.execute('INSERT INTO sources(name,m3u_url,epg_url,enabled,refresh_hours) VALUES(?,?,?,?,?)',
                (name,body.m3u_url,body.epg_url or None,int(body.enabled),body.refresh_hours))
        except sqlite3.IntegrityError:raise HTTPException(409,'Source name already exists')
        return {'id':cursor.lastrowid,'name':name}

class RefreshInterval(BaseModel):
    hours:int

@app.put('/api/sources/{source_id}/interval')
def set_source_interval(source_id:int,body:RefreshInterval):
    if body.hours not in (0,1,3,6,12,24):raise HTTPException(400,'Invalid refresh interval')
    with connect() as c:
        if not c.execute('UPDATE sources SET refresh_hours=? WHERE id=?',(body.hours,source_id)).rowcount:
            raise HTTPException(404,'No source')
    return {'ok':True,'hours':body.hours}

def refresh_source(source_id:int):
    with connect() as c:row=c.execute('SELECT * FROM sources WHERE id=?',(source_id,)).fetchone()
    if not row:raise HTTPException(404,'No source')
    if not row['enabled']:raise HTTPException(400,'Source disabled')
    with connect() as c:c.execute('UPDATE sources SET last_attempt=? WHERE id=?',(int(time.time()),source_id))
    try:
        count=import_m3u(download(row['m3u_url']),row['name'])
        programs=import_xmltv(download(row['epg_url'],350_000_000),row['name']) if row['epg_url'] else 0
        with connect() as c:c.execute('UPDATE sources SET updated=?,last_error=NULL WHERE id=?',(int(time.time()),source_id))
        with connect() as c:
            span=c.execute('''SELECT MIN(p.start) AS earliest, MAX(p.stop) AS latest
                FROM programs p JOIN channels ch ON ch.id=p.channel_id
                WHERE ch.source=?''',(row['name'],)).fetchone()
        return {'channels':count,'programs':programs,
                'guide_earliest':span['earliest'],'guide_latest':span['latest']}
    except Exception as exc:
        with connect() as c:c.execute('UPDATE sources SET last_error=? WHERE id=?',(str(exc)[:500],source_id))
        raise HTTPException(400,'Refresh failed: '+str(exc)[:300])

class SourceToggle(BaseModel):
    enabled:bool

@app.put('/api/sources/{source_id}/enabled')
def toggle_source(source_id:int, body:SourceToggle):
    with lock:
        with connect() as c:
            row=c.execute('SELECT name FROM sources WHERE id=?',(source_id,)).fetchone()
            if not row:raise HTTPException(404,'Source not found')
            c.execute('UPDATE sources SET enabled=? WHERE id=?',(int(body.enabled),source_id))
            cancelled=0
            if not body.enabled:
                cur=c.execute("UPDATE jobs SET status='cancelled',error='Source disabled' WHERE status='scheduled' AND channel_id IN (SELECT id FROM channels WHERE source=?)",(row['name'],))
                cancelled=cur.rowcount
    return {'ok':True,'enabled':body.enabled,'cancelled_scheduled':cancelled}

class ClearSourceInput(BaseModel):
    confirm:str=''

@app.post('/api/sources/{source_id}/clear-cache')
def clear_source_cache(source_id:int, body:ClearSourceInput):
    if body.confirm!='CLEAR SOURCE CACHE':raise HTTPException(400,'Confirmation required')
    with lock:
        if source_id in source_refreshing:raise HTTPException(409,'Source refresh in progress')
        with connect() as c:
            source=c.execute('SELECT name FROM sources WHERE id=?',(source_id,)).fetchone()
            if not source:raise HTTPException(404,'Source not found')
            name=source['name']
            ids=[r['id'] for r in c.execute('SELECT id FROM channels WHERE source=?',(name,))]
            canceled=c.execute("UPDATE jobs SET status='cancelled',error='Source cache cleared' WHERE status='scheduled' AND channel_id IN (SELECT id FROM channels WHERE source=?)",(name,)).rowcount
            retained=0
            for cid in ids:
                c.execute('DELETE FROM program_feeds WHERE program_id IN (SELECT id FROM programs WHERE channel_id=?)',(cid,))
                c.execute('DELETE FROM programs WHERE channel_id=?',(cid,))
                if c.execute('SELECT 1 FROM jobs WHERE channel_id=? LIMIT 1',(cid,)).fetchone():
                    c.execute('UPDATE channels SET source=? WHERE id=?',('archived:cleared:'+str(cid),cid))
                    c.execute('INSERT OR IGNORE INTO hidden_channels(channel_id) VALUES(?)',(cid,))
                    retained+=1
                else:
                    for table in ('favorites','profile_favorites','collection_channels','hidden_channels'):
                        c.execute('DELETE FROM '+table+' WHERE channel_id=?',(cid,))
                    c.execute('DELETE FROM stream_fallbacks WHERE primary_id=? OR alternate_id=?',(cid,cid))
                    c.execute('DELETE FROM epg_matches WHERE channel_id=?',(cid,))
                    c.execute('DELETE FROM channels WHERE id=?',(cid,))
            # Clearing cache disables the source to prevent immediate reimport.
            c.execute('UPDATE sources SET enabled=0,updated=NULL WHERE id=?',(source_id,))
    return {'ok':True,'cleared':len(ids),'archived':retained,'cancelled_scheduled':canceled,'source_disabled':True,'media_preserved':True}

@app.get('/api/sources/{source_id}/audit')
def source_audit(source_id:int):
    with connect() as c:
        src=c.execute('SELECT * FROM sources WHERE id=?',(source_id,)).fetchone()
        if not src:raise HTTPException(404,'Source not found')
        cached=c.execute('SELECT COUNT(*) FROM channels WHERE source=?',(src['name'],)).fetchone()[0]
        return {'source':src['name'],'cached_channels':cached,'last_success':src['updated'],
                'last_error':src['last_error'],'enabled':bool(src['enabled']),
                'note':'Cached count alone does not verify current provider playlist. Use Refresh to reconcile.'}

@app.post('/api/sources/{source_id}/refresh')
def refresh_source_api(source_id:int):
    with lock:
        if source_id in source_refreshing:raise HTTPException(409,'Source refresh already running')
        source_refreshing.add(source_id)
    try:return refresh_source(source_id)
    finally:
        with lock:source_refreshing.discard(source_id)

@app.delete('/api/sources/{source_id}')
def delete_source(source_id:int):
    '''Remove a managed playlist while retaining channels needed by recording history.

    Historical/queued jobs refer to channel IDs, so keep those channel rows as
    hidden, detached archive records; remove unreferenced channel data and
    source associations. Never remove video files or recording jobs.
    '''
    with lock:
        if source_id in source_refreshing:
            raise HTTPException(409,'Playlist refresh in progress; try removing it when refresh finishes.')
        with connect() as c:
            r=c.execute('SELECT name FROM sources WHERE id=?',(source_id,)).fetchone()
            if not r:raise HTTPException(404,'No source')
            name=r['name']
            cancelled=c.execute("UPDATE jobs SET status='cancelled',error='Source removed' WHERE status='scheduled' AND channel_id IN (SELECT id FROM channels WHERE source=?)",(name,)).rowcount
            kept_ids=[x['id'] for x in c.execute('''SELECT DISTINCT ch.id FROM channels ch
                JOIN jobs j ON j.channel_id=ch.id WHERE ch.source=?''',(name,))]
            # Turn jobs' channel rows into detached historical records so the
            # original source name can be reused by a newly added playlist.
            if kept_ids:
                c.executemany('UPDATE channels SET source=? WHERE source=? AND id=?',
                              [(f'archived:source:{source_id}:{ch_id}',name,ch_id) for ch_id in kept_ids])
                c.executemany('INSERT OR IGNORE INTO hidden_channels(channel_id) VALUES(?)',
                              [(x,) for x in kept_ids])
            removed_ids=[x['id'] for x in c.execute('SELECT id FROM channels WHERE source=?',(name,))]
            if removed_ids:
                for ch_id in removed_ids:
                    c.execute('DELETE FROM program_feeds WHERE program_id IN (SELECT id FROM programs WHERE channel_id=?)',(ch_id,))
                    c.execute('DELETE FROM programs WHERE channel_id=?',(ch_id,))
                    for table in ('favorites','profile_favorites','collection_channels','hidden_channels'):
                        c.execute('DELETE FROM '+table+' WHERE channel_id=?',(ch_id,))
                    c.execute('DELETE FROM stream_fallbacks WHERE primary_id=? OR alternate_id=?',(ch_id,ch_id))
                c.execute('DELETE FROM channels WHERE source=?',(name,))
            c.execute('DELETE FROM sources WHERE id=?',(source_id,))
    return {'ok':True,'removed_channels':len(removed_ids),'preserved_recording_channels':len(kept_ids),'cancelled_scheduled':cancelled}

def normalized_epg_name(value):
    value=value.casefold()
    value=re.sub(r'\b(?:us|usa|ca|uk|au|hd|fhd|uhd|4k|tv|channel|east|west)\b',' ',value)
    return re.sub(r'[^a-z0-9]+','',value)

@app.get('/api/guide/coverage')
def guide_coverage():
    now=int(time.time())
    with connect() as c:
        active=ACTIVE_CHANNEL_SQL
        total=c.execute('SELECT COUNT(*) n FROM channels ch WHERE '+active).fetchone()['n']
        with_epg=c.execute('SELECT COUNT(*) n FROM channels ch WHERE '+active+' AND EXISTS (SELECT 1 FROM programs p WHERE p.channel_id=ch.id AND p.stop>?)',(now,)).fetchone()['n']
        exact=c.execute('SELECT COUNT(*) n FROM epg_matches').fetchone()['n']
        return {'channels':total,'with_upcoming_epg':with_epg,'without_upcoming_epg':total-with_epg,'coverage_percent':round(100*with_epg/total,1) if total else 0,'approved_matches':exact}

@app.get('/api/guide/match-suggestions')
def guide_match_suggestions(limit:int=100):
    from difflib import SequenceMatcher
    limit=max(1,min(200,limit))
    with connect() as c:
        catalog=[dict(r) for r in c.execute('SELECT feed_key,epg_id,display_name FROM epg_catalog')]
        # Only channels without guide data and without an already approved override.
        chs=[dict(r) for r in c.execute(f'''SELECT ch.id,ch.name,ch.tvg_id FROM channels ch
            WHERE {ACTIVE_CHANNEL_SQL}
            AND ch.id NOT IN (SELECT channel_id FROM epg_matches)
            AND NOT EXISTS(SELECT 1 FROM programs p WHERE p.channel_id=ch.id AND p.stop>?)
            ORDER BY ch.name LIMIT 2500''',(int(time.time()),))]
    catalog_norm=[(row,normalized_epg_name(row['display_name'])) for row in catalog]
    exact_names={}
    first_chars={}
    for row,norm in catalog_norm:
        if norm:
            exact_names.setdefault(norm,row)
            first_chars.setdefault(norm[0],[]).append((row,norm))
    suggestions=[]
    for ch in chs:
        key=normalized_epg_name(ch['name'])
        if len(key)<3:continue
        best=exact_names.get(key);score=1.0 if best else 0
        # Candidate narrowing avoids a full catalog scan for every IPTV channel.
        candidates=[] if best else first_chars.get(key[0],[])
        for entry,norm in candidates:
            if abs(len(norm)-len(key))>max(3,int(len(key)*0.3)):continue
            ratio=SequenceMatcher(None,key,norm).ratio()
            if ratio>score:score=ratio;best=entry
        if best and score>=0.78:
            suggestions.append({'channel_id':ch['id'],'channel':ch['name'],'feed_key':best['feed_key'],'epg_id':best['epg_id'],'epg_name':best['display_name'],'confidence':round(score*100)})
        if len(suggestions)>=limit:break
    return {'suggestions':suggestions,'manual_approval_required':True,'note':'Suggestions are never assigned automatically.'}

class EpgMatchRequest(BaseModel):
    channel_id:int
    feed_key:str
    epg_id:str

@app.post('/api/guide/match')
def approve_epg_match(body:EpgMatchRequest):
    with connect() as c:
        ch=c.execute('SELECT id FROM channels WHERE id=?',(body.channel_id,)).fetchone()
        epg=c.execute('SELECT epg_id FROM epg_catalog WHERE feed_key=? AND epg_id=?',(body.feed_key,body.epg_id)).fetchone()
        if not ch or not epg:raise HTTPException(404,'Channel or guide entry not found')
        if c.execute('SELECT 1 FROM epg_matches WHERE channel_id=?',(body.channel_id,)).fetchone():
            raise HTTPException(409,'Channel has an approved guide assignment; remove it before changing')
        c.execute('INSERT INTO epg_matches(channel_id,feed_key,epg_id,assigned) VALUES(?,?,?,?)',(body.channel_id,body.feed_key,body.epg_id,int(time.time())))
    return {'ok':True,'message':'Match saved. Refresh that EPG feed to import its programs.'}

@app.get('/api/guide/cleanup-preview')
def guide_cleanup_preview():
    now=int(time.time())
    with connect() as c:
        return {
            'expired':c.execute('SELECT count(*) n FROM programs WHERE stop<?',(now-86400,)).fetchone()['n'],
            'removed_channels':c.execute('SELECT count(*) n FROM programs p LEFT JOIN channels ch ON ch.id=p.channel_id WHERE ch.id IS NULL').fetchone()['n'],
            'archived_channels':c.execute("SELECT count(*) n FROM programs p JOIN channels ch ON ch.id=p.channel_id WHERE ch.source LIKE 'archived:source:%'").fetchone()['n'],
            'unattributed':c.execute('SELECT count(*) n FROM programs p WHERE NOT EXISTS(SELECT 1 FROM program_feeds pf WHERE pf.program_id=p.id)').fetchone()['n'],
            'note':'Legacy program rows may lack feed attribution. Do not delete them automatically based on feed status.'
        }

class GuideCleanupInput(BaseModel):
    remove_expired:bool=True
    remove_archived:bool=True
    reset_all_guide_data:bool=False
    confirm:str=''

@app.post('/api/guide/cleanup')
def guide_cleanup(body:GuideCleanupInput):
    if body.reset_all_guide_data and body.confirm!='RESET GUIDE DATA':
        raise HTTPException(400,'Type RESET GUIDE DATA to confirm rebuilding all EPG entries. Recordings and channels are not affected.')
    with lock:
        if source_refreshing or builtin_refreshing:
            raise HTTPException(409,'Wait until source refreshes finish before cleaning guide data')
        with connect() as c:
            if body.reset_all_guide_data:
                removed=c.execute('SELECT count(*) n FROM programs').fetchone()['n']
                c.execute('DELETE FROM program_feeds')
                c.execute('DELETE FROM programs')
            else:
                criteria=['NOT EXISTS(SELECT 1 FROM channels ch WHERE ch.id=programs.channel_id)']
                args=[]
                if body.remove_expired:
                    criteria.append('stop<?');args.append(int(time.time())-86400)
                if body.remove_archived:
                    criteria.append("EXISTS(SELECT 1 FROM channels ch WHERE ch.id=programs.channel_id AND ch.source LIKE 'archived:source:%')")
                ids=[r['id'] for r in c.execute('SELECT id FROM programs WHERE '+' OR '.join(criteria),args)]
                removed=len(ids)
                # Use a subquery rather than a large SQL IN clause.
                c.execute('DELETE FROM program_feeds WHERE program_id IN (SELECT id FROM programs WHERE '+' OR '.join(criteria)+')',args)
                c.execute('DELETE FROM programs WHERE '+' OR '.join(criteria),args)
            c.execute('DELETE FROM program_feeds WHERE NOT EXISTS(SELECT 1 FROM programs p WHERE p.id=program_feeds.program_id)')
    return {'ok':True,'removed':removed,'reset':body.reset_all_guide_data,'recordings_untouched':True}

@app.post('/api/record')
def schedule(body:JobIn):
    if not 0 <= body.pre_minutes <= 180 or not 0 <= body.post_minutes <= 360:
        raise HTTPException(400,'Padding exceeds allowed limits (before 0–180, after 0–360 minutes)')
    # EPG program boundaries are not the actual recording boundaries.
    # We cannot recover an already elapsed portion of a live broadcast.
    now=int(time.time())
    start=max(now,body.start-body.pre_minutes*60)
    stop=body.stop+body.post_minutes*60
    if stop<=start:raise HTTPException(400,'Recording end must be after start')
    with connect() as c:
        if not c.execute('SELECT 1 FROM channels ch WHERE ch.id=? AND '+ACTIVE_CHANNEL_SQL,(body.channel_id,)).fetchone():raise HTTPException(404,'Channel is not in an active playlist')
        if c.execute("SELECT 1 FROM jobs WHERE channel_id=? AND status IN ('scheduled','recording') AND start<? AND stop>? LIMIT 1",(body.channel_id,stop,start)).fetchone():raise HTTPException(409,'This channel already has an overlapping recording')
        cur=c.execute('INSERT INTO jobs(channel_id,program_id,title,start,stop,status,created) VALUES(?,?,?,?,?,?,?)',(body.channel_id,body.program_id,body.title,start,stop,'scheduled',now))
        return {'id':cur.lastrowid,'start':start,'stop':stop,'pre_minutes':body.pre_minutes,'post_minutes':body.post_minutes}

@app.get('/api/recording-conflicts')
def recording_conflicts(limit: int = 250):
    """Read-only sweep of overlapping scheduled/active recording windows.

    Does not alter jobs or enforce a provider cap. Set a reference limit in UI
    only, because different IPTV sources can have different connection limits.
    """
    limit = max(1, min(limit, 1000))
    with connect() as c:
        jobs = [dict(r) for r in c.execute("""SELECT j.id,j.title,j.start,j.stop,j.status,j.channel_id,ch.name AS channel
              FROM jobs j LEFT JOIN channels ch ON ch.id=j.channel_id
              WHERE j.status IN ('scheduled','recording') AND j.stop > ?
              ORDER BY j.start,j.id LIMIT ?""", (int(time.time()),limit))]
    # Half-open intervals: a recording ending at 20:00 doesn't overlap one starting at 20:00.
    events=[]
    for job in jobs:
        events.append((job['start'],1,job['id']))
        events.append((job['stop'],-1,job['id']))
    events.sort(key=lambda e:(e[0],e[1]))
    active=set(); windows=[]; previous=None
    for timestamp,kind,jid in events:
        if previous is not None and timestamp>previous and len(active)>1:
            ids=sorted(active)
            if windows and windows[-1]['stop']==previous and windows[-1]['job_ids']==ids:
                windows[-1]['stop']=timestamp
            else:
                windows.append({'start':previous,'stop':timestamp,'count':len(ids),'job_ids':ids})
        if kind<0:active.discard(jid)
        else:active.add(jid)
        previous=timestamp
    return {'jobs':jobs,'windows':windows,'max_concurrent':max([1]+[w['count'] for w in windows]),
            'note':'Review only: no recordings are cancelled or rescheduled. Provider limits may differ by source.'}

@app.get('/api/recording-health')
def get_recording_health():
    with connect() as c:
        jobs=[dict(r) for r in c.execute("SELECT id,title,status,path,error,start,stop FROM jobs WHERE status='recording' ORDER BY start DESC")]
    results=[]
    now=int(time.time())
    for j in jobs:
        with lock:
            h=dict(recording_health.get(j['id'],{}))
            proc=recording_processes.get(j['id'])
        capture_path=h.get('path') or j['path']
        try:size=Path(capture_path).stat().st_size if capture_path else 0
        except OSError:size=0
        alive=(proc is not None and proc.poll() is None)
        last_growth=h.get('last_growth',j['start'])
        status='warning' if size==0 and now-j['start']>90 or size>0 and now-last_growth>90 else 'healthy'
        if not alive:status='warning'
        results.append(dict(j,bytes_written=size,ffmpeg_running=alive,seconds_since_growth=max(0,now-last_growth),health=status))
    return results

def file_present(row):
    if not row['path']:
        return False
    try:
        path=Path(row['path'])
        return path.is_file() and path.stat().st_size>0
    except (OSError, ValueError):
        return False

@app.get('/api/recordings')
def recordings():
    with connect() as c:
        rows=c.execute('SELECT j.*,c.name channel FROM jobs j LEFT JOIN channels c ON c.id=j.channel_id ORDER BY j.start DESC LIMIT 500').fetchall()
    result=[]
    for row in rows:
        item=dict(row)
        item['file_available']=file_present(item) if item['status']=='completed' else False
        item['missing_media']=item['status']=='completed' and not item['file_available']
        result.append(item)
    return result

def safe_missing_ids(rows):
    """A disconnected share is not evidence that recordings have been deleted."""
    base=configured_recordings()
    def verify_folder(folder):
        try:
            if not folder.is_dir():
                raise OSError('Folder unavailable')
            # Listing the actual folder verifies access, not just its drive letter.
            with os.scandir(folder) as entries:
                next(entries,None)
        except (OSError,ValueError):
            raise HTTPException(409,'A recording folder is unavailable. Reconnect the recording storage before purging missing entries.')
    folders={base}
    verify_folder(base)
    missing=[]
    for row in rows:
        if not row['path']:
            missing.append(row['id'])
            continue
        path=Path(row['path'])
        if path.parent not in folders:
            verify_folder(path.parent)
            folders.add(path.parent)
        try:
            info=path.stat()
            if not path.is_file() or info.st_size==0:
                missing.append(row['id'])
        except FileNotFoundError:
            # A vanished parent during the scan is a storage failure, not a missing file.
            verify_folder(path.parent)
            missing.append(row['id'])
        except (OSError,ValueError):
            raise HTTPException(409,'Recording storage could not be checked safely. No entries were removed.')
    for folder in folders:
        verify_folder(folder)
    return missing

@app.get('/api/recordings/missing-preview')
def missing_recordings_preview():
    with contextlib.closing(connect()) as c:
        rows=c.execute("SELECT id,path FROM jobs WHERE status='completed'").fetchall()
    missing=safe_missing_ids(rows)
    return {'missing_count':len(missing),'recording_files_preserved':True}

class PurgeMissingInput(BaseModel):
    confirm:str=''

@app.post('/api/recordings/purge-missing')
def purge_missing_recordings(body:PurgeMissingInput):
    if body.confirm!='PURGE MISSING RECORDINGS':raise HTTPException(400,'Confirmation required')
    with lock:
        with contextlib.closing(connect()) as c,c:
            rows=c.execute("SELECT id,path FROM jobs WHERE status='completed'").fetchall()
            ids=safe_missing_ids(rows)
            for job_id in ids:
                c.execute("DELETE FROM jobs WHERE id=? AND status='completed'",(job_id,))
    return {'ok':True,'deleted_entries':len(ids),'recording_files_preserved':True}


# Purge history entries only; do not delete stored media or active jobs.
PURGE_RECORDING_STATUSES=('missed','skipped','cancelled','canceled','failed')

@app.get('/api/recordings/purge-preview')
def purge_recordings_preview():
    with connect() as c:
        rows=c.execute("SELECT LOWER(status) status,COUNT(*) n FROM jobs WHERE LOWER(status) IN ('missed','skipped','cancelled','canceled','failed') GROUP BY LOWER(status)").fetchall()
    counts={r['status']:r['n'] for r in rows}
    return {'total':sum(counts.values()),'statuses':counts,'recording_files_preserved':True}

class PurgeRecordingsInput(BaseModel):
    confirm:str=''

@app.post('/api/recordings/purge-history')
def purge_recordings_history(body:PurgeRecordingsInput):
    if body.confirm!='PURGE INACTIVE HISTORY':
        raise HTTPException(400,'Confirmation required')
    with lock:
        with connect() as c:
            # Restrict to explicit inactive statuses; never use a negative active-status filter.
            cur=c.execute("DELETE FROM jobs WHERE LOWER(status) IN ('missed','skipped','cancelled','canceled','failed')")
            count=cur.rowcount
    return {'ok':True,'deleted_entries':count,'recording_files_preserved':True}

class ExtendRecordingInput(BaseModel):
    minutes:int=30

@app.post('/api/recordings/{job_id}/extend')
def extend_recording(job_id:int, body:ExtendRecordingInput):
    if not 1 <= body.minutes <= 360:
        raise HTTPException(400,'Extension must be 1–360 minutes')
    with lock:
        with connect() as c:
            j=c.execute("SELECT id,status,stop FROM jobs WHERE id=?",(job_id,)).fetchone()
            if not j:raise HTTPException(404,'Recording not found')
            if j['status'] not in ('recording','scheduled'):
                raise HTTPException(409,'Only active or scheduled recordings can be extended')
            new_stop=max(j['stop'],int(time.time()))+body.minutes*60
            c.execute("UPDATE jobs SET stop=? WHERE id=? AND status IN ('recording','scheduled')",(new_stop,job_id))
    return {'ok':True,'job_id':job_id,'stop':new_stop}

@app.post('/api/recordings/{job_id}/cancel')
def cancel(job_id:int):
    with lock:
        with connect() as c:
            r=c.execute('SELECT channel_id,start,stop,status FROM jobs WHERE id=?',(job_id,)).fetchone()
            if not r:raise HTTPException(404,'No recording')
            if r['status'] not in ('scheduled','recording'):raise HTTPException(400,'Cannot cancel')
            # Persist suppression even if history is purged: pass sync cannot requeue it.
            c.execute('INSERT OR IGNORE INTO suppressed_pass_programs VALUES(?,?,?)',(r['channel_id'],r['start'],r['stop']))
            c.execute("UPDATE jobs SET status='cancelled' WHERE id=? AND status IN ('scheduled','recording')",(job_id,))
            proc=recording_processes.get(job_id)
            if proc is not None and proc.poll() is None:
                try:proc.terminate()
                except OSError:pass
    return {'ok':True,'stop_requested':bool(proc is not None)}

@app.delete('/api/recordings/{job_id}')
def delete_recording(job_id:int, remove_file:bool=False):
    with connect() as c:
        r=c.execute('SELECT status,path FROM jobs WHERE id=?',(job_id,)).fetchone()
        if not r: raise HTTPException(404,'Recording not found')
        if r['status'] in ('scheduled','recording'): raise HTTPException(409,'Cancel an active or scheduled recording first')
        # Only delete a file that belongs to the configured recording directory.
        if remove_file and r['path']:
            target=Path(r['path']).resolve()
            base=configured_recordings().resolve()
            if not target.is_relative_to(base):raise HTTPException(400,'File is outside recording directory')
            if target.is_file():
                try:target.unlink()
                except OSError as e:raise HTTPException(400,'Could not delete file: '+str(e))
        c.execute('DELETE FROM jobs WHERE id=?',(job_id,))
    return {'ok':True}

@app.get('/api/recordings/{job_id}/stream')
def play_recording(job_id:int):
    with connect() as c:r=c.execute('SELECT path FROM jobs WHERE id=?',(job_id,)).fetchone()
    if not r or not r['path']:raise HTTPException(404,'Recording unavailable')
    path=Path(r['path']).resolve()
    if not path.is_file():raise HTTPException(404,'File unavailable')
    # Browser playback of MPEG-TS is browser-dependent; a download remains available.
    return FileResponse(path,media_type=recording_media_type(path),content_disposition_type='inline')

@app.get('/api/recordings/{job_id}/file')
def recording_file(job_id:int):
    with connect() as c:r=c.execute('SELECT path,status FROM jobs WHERE id=?',(job_id,)).fetchone()
    if not r or not r['path']:raise HTTPException(404,'Not available')
    path=Path(r['path']).resolve()
    if not path.is_file():raise HTTPException(404,'Not available')
    return FileResponse(path,media_type=recording_media_type(path),filename=path.name)

# FFmpeg-generated HLS segments served through authenticated routes.
def get_stream(channel_id, alternate=False):
    with connect() as c:
        source_id=channel_id
        if alternate:
            mapping=c.execute('SELECT alternate_id FROM stream_fallbacks WHERE primary_id=?',(channel_id,)).fetchone()
            if not mapping:raise HTTPException(503,'No alternate stream configured for this channel')
            source_id=mapping['alternate_id']
        r=c.execute('SELECT url FROM channels WHERE id=?',(source_id,)).fetchone()
    if not r:raise HTTPException(404,'Unknown channel')
    ffmpeg=executable_ffmpeg(configured_ffmpeg())
    if not ffmpeg:raise HTTPException(503,'FFmpeg not configured. Open Sources → Server settings and set the path to ffmpeg.exe.')
    with lock:
        if update_maintenance.is_set():raise HTTPException(503,'Update restart in progress')
        existing=active_streams.get(channel_id)
        if existing and existing['process'].poll() is None:
            existing['last']=time.time();return
        target=CACHE/str(channel_id)
        target.mkdir(exist_ok=True)
        for item in target.glob('*'):
            if item.is_file():item.unlink()
        # Input URLs are supplied by the user's IPTV provider; process does not invoke a shell.
        cmd=[ffmpeg,'-hide_banner','-loglevel','error','-nostdin','-i',r['url'],
            '-map','0:v:0?','-map','0:a:0?','-c:v','copy','-c:a','aac','-f','hls',
            '-hls_time','4','-hls_list_size','8','-hls_flags','delete_segments+omit_endlist',str(target/'index.m3u8')]
        proc=subprocess.Popen(cmd,stdout=subprocess.DEVNULL,stderr=(target/'ffmpeg.log').open('ab'))
        active_streams[channel_id]={'process':proc,'last':time.time(),'source_id':source_id}

@app.post('/api/live/{channel_id}/fallback')
def switch_to_fallback(channel_id:int):
    # Only switch on explicit user action, avoiding surprise source changes.
    with lock:
        current=active_streams.pop(channel_id,None)
        if current:
            current['process'].terminate()
    get_stream(channel_id,alternate=True)
    return {'ok':True,'message':'Alternate stream started'}

@app.get('/api/live/{channel_id}/index.m3u8')
def live(channel_id:int):
    get_stream(channel_id)
    f=CACHE/str(channel_id)/'index.m3u8'
    for _ in range(50):
        if f.exists() and f.stat().st_size:break
        with lock:
            proc=active_streams.get(channel_id,{}).get('process')
        if proc and proc.poll() is not None:break
        time.sleep(.2)
    if not f.exists() or not f.stat().st_size:
        log=CACHE/str(channel_id)/'ffmpeg.log'
        detail=log.read_text(errors='replace')[-350:] if log.exists() else 'No FFmpeg log'
        raise HTTPException(503,'Unable to create playback manifest. FFmpeg: '+detail)
    return FileResponse(f,media_type='application/vnd.apple.mpegurl',headers={'Cache-Control':'no-store'})

@app.get('/api/live/{channel_id}/{filename}')
def segment(channel_id:int,filename:str):
    if not re.fullmatch(r'[a-zA-Z0-9_.-]+\.ts',filename):raise HTTPException(400,'Invalid segment')
    f=CACHE/str(channel_id)/filename
    if not f.is_file():raise HTTPException(404,'Segment missing')
    with lock:
        if channel_id in active_streams:active_streams[channel_id]['last']=time.time()
    return FileResponse(f,media_type='video/mp2t')

def recording_media_type(path):
    return {'.mkv': 'video/x-matroska', '.mp4': 'video/mp4', '.ts': 'video/mp2t'}.get(Path(path).suffix.lower(), 'application/octet-stream')

def recording_command(ffmpeg, url, duration, destination):
    # Deliberately no fixed -t: a live job reads its current end time from the
    # database. FFmpeg exits gracefully when its monitor sends 'q'.
    return [ffmpeg, '-hide_banner', '-loglevel', 'warning',
            '-i', url, '-c', 'copy', '-f', 'matroska', '-y', str(destination)]


def stop_capture_gracefully(process):
    if process.poll() is not None:return
    try:
        process.stdin.write(b'q\n')
        process.stdin.flush()
    except (OSError,ValueError,AttributeError):
        try:process.terminate()
        except OSError:pass
    try:process.wait(timeout=12)
    except subprocess.TimeoutExpired:
        try:process.terminate();process.wait(timeout=5)
        except (OSError,subprocess.TimeoutExpired):
            try:process.kill()
            except OSError:pass


def monitor_recording(job_id, stream_url, initial_path, ffmpeg, initial_process, initial_log):
    """Supervise an active capture. Retain each partial MKV on retries.

    Each recovery writes a NEW file; never append to or overwrite an earlier
    segment. Recovered segments are visible by filename in the recording folder.
    """
    path=Path(initial_path)
    proc=initial_process
    log=initial_log
    attempts=0
    parts=[path]
    last_size=0
    last_progress=time.monotonic()
    while True:
        with connect() as c:
            job=c.execute('SELECT status,stop FROM jobs WHERE id=?',(job_id,)).fetchone()
        if job is None or job['status']!='recording':
            stop_capture_gracefully(proc)
            break
        remaining=job['stop']-int(time.time())
        if remaining<=0:
            stop_capture_gracefully(proc)
            break
        try:size=parts[-1].stat().st_size
        except OSError:size=0
        if size>last_size:
            last_size=size
            last_progress=time.monotonic()
        rc=proc.poll()
        stalled=(time.monotonic()-last_progress > 120)
        if rc is None and not stalled:
            time.sleep(min(3,max(0.2,remaining)))
            continue
        if rc is None:stop_capture_gracefully(proc)
        try:log.close()
        except OSError:pass
        if attempts>=3:
            with connect() as c:
                c.execute("UPDATE jobs SET status='failed',error=? WHERE id=? AND status='recording'",('Stream stopped; recovery retries exhausted. Existing MKV part files retained.',job_id))
            break
        attempts+=1
        time.sleep(min(5*attempts,max(0,remaining)))
        with connect() as c:
            still=c.execute("SELECT stop FROM jobs WHERE id=? AND status='recording'",(job_id,)).fetchone()
        if not still or still['stop']<=int(time.time()):break
        next_path=path.with_name(path.stem+f'.recovery{attempts:02d}'+path.suffix)
        # Never overwrite any existing media, including after a service restart.
        while next_path.exists():
            attempts+=1
            next_path=path.with_name(path.stem+f'.recovery{attempts:02d}'+path.suffix)
        try:
            log=(ROOT/f'recording_{job_id}_recovery{attempts}.log').open('ab')
            proc=subprocess.Popen(recording_command(ffmpeg,stream_url,0,next_path),stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=log)
            with lock:
                recording_processes[job_id]=proc
                recording_health[job_id]={'size':0,'last_growth':int(time.time()),'path':str(next_path)}
            parts.append(next_path)
            last_size=0
            last_progress=time.monotonic()
        except Exception as exc:
            with connect() as c:c.execute("UPDATE jobs SET status='failed',error=? WHERE id=? AND status='recording'",('Recovery failed: '+str(exc),job_id))
            break
    try:log.close()
    except OSError:pass
    with lock:
        recording_processes.pop(job_id,None)
        recording_health.pop(job_id,None)
    valid=[str(f) for f in parts if f.is_file() and f.stat().st_size>0]
    with connect() as c:
        row=c.execute('SELECT status,stop FROM jobs WHERE id=?',(job_id,)).fetchone()
        if row and row['status']=='recording':
            completed=bool(valid) and int(time.time())>=row['stop']
            error=('Recovered segments: '+', '.join(valid[1:])) if len(valid)>1 else None
            if not completed:error='Capture ended before scheduled stop. '+(error or '')
            c.execute('UPDATE jobs SET status=?,error=? WHERE id=? AND status=\'recording\'',('completed' if completed else 'failed',error,job_id))


def safe_filename(title):
    return re.sub(r'[^a-zA-Z0-9 _.-]','_',title)[:90].strip() or 'Recording'

def reconcile_interrupted_jobs(now=None):
    """Only on real server startup; never attempt to overwrite partial media."""
    now=int(time.time()) if now is None else now
    with recording_start_lock,lock:
        if recording_processes:
            raise RuntimeError('Startup reconciliation cannot run while captures are tracked')
        with contextlib.closing(connect()) as c,c:
            interrupted=c.execute("UPDATE jobs SET status='failed',error='Recording interrupted by previous server shutdown; any partial media retained' WHERE status='recording'").rowcount
            cancelled=c.execute("""UPDATE jobs SET status='cancelled',error='Recording source no longer active'
                 WHERE status='scheduled' AND NOT EXISTS
                 (SELECT 1 FROM channels ch JOIN sources src ON src.name=ch.source AND src.enabled=1 WHERE ch.id=jobs.channel_id)""").rowcount
            missed=c.execute("UPDATE jobs SET status='missed',error='Scheduled recording ended while server was unavailable' WHERE status='scheduled' AND stop<=?",(now,)).rowcount
    return {'interrupted':interrupted,'cancelled':cancelled,'missed':missed}

def scheduler_health():
    with scheduler_state_lock:
        state=dict(scheduler_state)
    alive=bool(scheduler_thread and scheduler_thread.is_alive())
    last=state['last_success']
    state['healthy']=bool(alive and last and time.time()-last<60 and not state['consecutive_errors'])
    state['running']=alive
    return state


def worker():
    last_pass_sync=0
    last_source_check=0
    startup_done=False
    while True:
        try:
            with scheduler_state_lock:
                scheduler_state['last_tick']=int(time.time())
            if not startup_done:
                repaired=reconcile_interrupted_jobs()
                startup_done=True
                with scheduler_state_lock:
                    scheduler_state['startup_repaired']=sum(repaired.values())
            now=int(time.time())
            if now-last_pass_sync>=300:
                try:sync_passes()
                except Exception as exc:print('Pass sync error:',exc)
                last_pass_sync=now
            if now-last_source_check>=60:
                last_source_check=now
                with connect() as c:
                    builtin_due=[r['key'] for r in c.execute("SELECT key FROM builtin_feeds WHERE enabled=1 AND refresh_hours>0 AND (? - COALESCE(last_attempt,updated,0))>=refresh_hours*3600",(now,))]
                for key in builtin_due:
                    with lock:
                        if key in builtin_refreshing:continue
                        builtin_refreshing.add(key)
                    def _run_builtin(k):
                        try:refresh_builtin(k)
                        except Exception as exc:print('Builtin refresh error:',k,exc)
                        finally:
                            with lock:builtin_refreshing.discard(k)
                    threading.Thread(target=_run_builtin,args=(key,),daemon=True).start()
                with connect() as c:
                    due=[r['id'] for r in c.execute("SELECT id FROM sources WHERE enabled=1 AND refresh_hours>0 AND (? - COALESCE(last_attempt,updated,0)) >= refresh_hours*3600",(now,)).fetchall()]
                for sid in due:
                    with lock:
                        if sid in source_refreshing:continue
                        source_refreshing.add(sid)
                    def background_refresh(source_id):
                        try:refresh_source(source_id)
                        except Exception as exc:print('Source refresh error:',source_id,exc)
                        finally:
                            with lock:source_refreshing.discard(source_id)
                    threading.Thread(target=background_refresh,args=(sid,),daemon=True).start()
            with lock:
                for jid,proc in recording_processes.items():
                    with connect() as c: row=c.execute('SELECT path FROM jobs WHERE id=?',(jid,)).fetchone()
                    state=recording_health.setdefault(jid,{'size':0,'last_growth':now})
                    capture_path=state.get('path') or (row['path'] if row else None)
                    try:size=Path(capture_path).stat().st_size if capture_path else 0
                    except OSError:size=0
                    if size>state['size']:state.update(size=size,last_growth=now)
            with recording_start_lock:
                if not update_maintenance.is_set():
                    with connect() as c:
                        pending=c.execute("SELECT j.id,j.title,j.start,j.stop,c.url FROM jobs j JOIN channels c ON c.id=j.channel_id WHERE j.status='scheduled' AND j.start<=? AND EXISTS(SELECT 1 FROM sources src WHERE src.name=c.source AND src.enabled=1)",(now,)).fetchall()
                    for job in pending:
                        jid=job['id']
                        if now>=job['stop']:
                            with connect() as c:c.execute("UPDATE jobs SET status='missed',error='Start time passed' WHERE id=? AND status='scheduled'",(jid,))
                            continue
                        filename=f"{dt.datetime.fromtimestamp(job['start']).strftime('%Y%m%d_%H%M')}_{safe_filename(job['title'])}_{jid}.mkv"
                        dest=configured_recordings()/filename
                        ffmpeg=executable_ffmpeg(configured_ffmpeg())
                        if not ffmpeg:
                            with connect() as c:c.execute("UPDATE jobs SET status='failed',error='FFmpeg not found' WHERE id=?",(jid,))
                            continue
                        with connect() as c:
                            updated=c.execute("UPDATE jobs SET status='recording',path=? WHERE id=? AND status='scheduled' AND EXISTS(SELECT 1 FROM channels ch JOIN sources src ON src.name=ch.source AND src.enabled=1 WHERE ch.id=jobs.channel_id)",(str(dest),jid)).rowcount
                        if not updated:continue
                        duration=max(1,job['stop']-now)
                        cmd=recording_command(ffmpeg, job['url'], duration, dest)
                        try:
                            log=(ROOT/f'recording_{jid}.log').open('ab')
                            proc=subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=log)
                            with lock:
                                recording_processes[jid]=proc
                                recording_health[jid]={'size':0,'last_growth':now,'path':str(dest)}
                            threading.Thread(target=monitor_recording,args=(jid,job['url'],dest,ffmpeg,proc,log),daemon=True).start()
                        except Exception as exc:
                            with connect() as c:c.execute("UPDATE jobs SET status='failed',error=? WHERE id=?",(str(exc),jid))
            with lock:
                for key,value in list(active_streams.items()):
                    if now-value['last']>120:
                        try:
                            if value['process'].poll() is None:value['process'].terminate()
                        except OSError:pass
                        active_streams.pop(key,None)
            with scheduler_state_lock:
                scheduler_state.update(last_success=int(time.time()),last_error=None,consecutive_errors=0)
        except Exception as exc:
            # Do not leak provider URLs, credentials or recording paths into diagnostics.
            with scheduler_state_lock:
                scheduler_state['last_error']=type(exc).__name__
                scheduler_state['consecutive_errors']+=1
            print('HarborDVR scheduler iteration failed:',type(exc).__name__,flush=True)
        time.sleep(5)

@app.on_event('startup')
def startup():
    # Offline update health checks use a disposable database and never run the DVR worker.
    global scheduler_thread
    if os.environ.get('HARBORDVR_UPDATE_PROBE')!='1' and not (scheduler_thread and scheduler_thread.is_alive()):
        scheduler_thread=threading.Thread(target=worker,daemon=True,name='harbordvr-scheduler')
        scheduler_thread.start()
