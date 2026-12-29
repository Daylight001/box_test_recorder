from __future__ import annotations

import argparse
import contextlib
import string
import stat
import subprocess
import sys
import json
import mimetypes
import os
import re
import secrets
import threading
import webbrowser

import paramiko
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from time import monotonic
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from connections import ConnectionSettings, Endpoint
from model import (DIRECTIONS, FAILURE_REASONS, FILTERS, ISSUES, MODES, OUTCOMES, PICK_METHODS, PLACE_METHODS,
                   RecordConflict, Store, candidates, capture_time, day_string, filtered, is_error, metrics, now,
                   phase_scope, route_label, summaries)
from reports import BASE_MIME, build_export
import palletflow
from delivery import MAX_UPLOAD, Deliveries, delivery_evidence, package, selection
from robot_data import (Jobs, LocalSource, RecordSync, download, fetch_photos, photo_color_hint,
                        probe_robot_connection, read_limited, robot, robot_snapshot, save_image)

STATIC = Path(__file__).resolve().parent / 'static'


SECURITY_HEADERS = {
    'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer',
    'Content-Security-Policy': "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
}


@dataclass(frozen=True)
class Content:
    data: bytes
    mime: str
    filename: str | None = None


def body_limit(path):
    return MAX_UPLOAD if path == '/api/import-delivery' else 15_000_000 if path == '/api/upload' else 100_000


def valid_day(value):
    try:
        return day_string(value)
    except ValueError:
        return ''


def within_time(row, start, end):
    minute = row['occurred'][11:16]
    return (not start or minute >= start) and (not end or minute <= end)


def remote_rows(source, day, rows):
    dates = sorted((item.name for item in source.list(()) if stat.S_ISDIR(item.mode) and valid_day(item.name)), reverse=True)
    if day not in dates:
        return dates, []
    local = {row['source']:row for row in rows if row['source']}
    records = []
    for item in source.list((day,)):
        captured = capture_time(day,item.name)
        if not stat.S_ISDIR(item.mode) or not captured:
            continue
        name = item.name
        slots = name.split('_',1)[1].split('_to_')
        row = local.get(name,{})
        records.append({'source':name,'occurred':captured,'pick_slot':slots[0],'place_slot':slots[1],
                        'seq':row.get('seq'),'task_number':row.get('task_number',''),
                        'outcome':row.get('outcome','未同步'),'error':bool(row and is_error(row))})
    return dates, sorted(records,key=lambda row:row['occurred'],reverse=True)


@lru_cache(maxsize=1)
def default_download_dir():
    conventional = Path.home() / 'Downloads'
    if os.name == 'nt':
        return conventional
    try:
        result = subprocess.run(['xdg-user-dir', 'DOWNLOAD'], capture_output=True, text=True, check=True, timeout=1)
        path = Path(result.stdout.strip())
        if path.is_absolute() and path.is_dir():
            return path
    except (OSError, subprocess.SubprocessError):
        pass
    return conventional if conventional.is_dir() else Path.home()


def directory_listing(value):
    if value == 'drives' and os.name == 'nt':
        return {'path':'','parent':None,'folders':[{'name':f'{letter}:','path':f'{letter}:\\'} for letter in string.ascii_uppercase
                                                  if Path(f'{letter}:\\').is_dir()]}
    path = Path(value or default_download_dir()).expanduser()
    if not path.is_absolute():
        raise ValueError('请输入本机绝对路径')
    if not path.is_dir():
        raise ValueError('找不到该目录，可选现有父目录或直接输入新路径下载')
    path = path.resolve()
    with os.scandir(path) as items:
        folders = sorted(({'name':item.name,'path':item.path} for item in items
                          if not item.name.startswith('.') and item.is_dir(follow_symlinks=False)),key=lambda item:item['name'].casefold())
    return {'path':str(path),'parent':str(path.parent) if path.parent != path else 'drives' if os.name == 'nt' else None,
            'folders':folders}


FOLDER_PICKER = """
import json, sys, tkinter as tk
from tkinter import filedialog
root = tk.Tk()
root.withdraw()
root.attributes('-topmost', True)
try:
    path = filedialog.askdirectory(parent=root, title='选择原始数据保存文件夹', initialdir=sys.argv[1], mustexist=True)
    print(json.dumps(path))
finally:
    root.destroy()
"""


def linux_desktop():
    return bool(os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))


def default_data_dir():
    if os.name == 'nt':
        return Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'FiveAges' / 'BoxTestRecorder'
    legacy = Path.home() / 'FiveAges' / 'BoxTestRecorder'
    if legacy.is_dir():
        return legacy
    xdg = Path(os.environ.get('XDG_DATA_HOME', ''))
    return (xdg if xdg.is_absolute() else Path.home() / '.local/share') / 'box-test-recorder'


def native_folder(initial):
    if os.name != 'nt' and not linux_desktop():
        return {'unavailable': True}
    start = Path(initial).expanduser() if initial else default_download_dir()
    if not start.is_absolute() or not start.is_dir():
        start = Path.home()
    options = {'creationflags':subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
    try:
        reply = subprocess.run([sys.executable,'-B','-c',FOLDER_PICKER,str(start)],capture_output=True,
                               timeout=300,check=True,**options)
        path = json.loads(reply.stdout)
        return {'path':path or ''}
    except (OSError, subprocess.SubprocessError, ValueError):
        return {'unavailable':True}


class Application:
    def __init__(self, home, replay_root):
        self.home = home.resolve()
        self.replay = LocalSource(replay_root) if replay_root else None
        self.jobs = Jobs()
        self.deliveries = Deliveries(home.resolve())
        self.delivery_lock = threading.Lock()
        self.connection = ConnectionSettings(self.home)
        self.connection_lock = threading.RLock()
        self.evidence_preview_cache = {}
        self.folder_lock = threading.Lock()
        self.csrf = secrets.token_urlsafe(32)
        self.activate()

    def activate(self):
        endpoint = self.connection.endpoint
        home = self.home if self.replay or endpoint.key == Endpoint().key else self.home / 'robots' / endpoint.key
        self.store = Store(home)
        password = self.connection.password
        if self.replay or endpoint.scan_mode == 'sftp':
            self.sync = RecordSync(self.store, lambda: self.source(endpoint, password))
        else:
            self.sync = RecordSync(self.store, lambda: robot_snapshot(password, endpoint))

    def source(self, endpoint, password):
        return contextlib.nullcontext(self.replay) if self.replay else robot(password, endpoint)

    def robot_endpoint(self):
        return self.connection.endpoint

    def open_snapshot(self, endpoint, password):
        return robot_snapshot(password, endpoint)

    def raw_download_options(self, source, store, endpoint, password, day, selected, data_types=None):
        if self.replay or endpoint.data_format != 'palletflow':
            return {}
        if selected is not None and not any(row['source'] for row in selected):
            return {}
        try:
            with self.open_snapshot(endpoint, password) as feed:
                paths = palletflow.associations(feed.snapshot(day), store.source_aliases(day))
        except (OSError, ValueError, EOFError, paramiko.SSHException):
            if selected is not None:
                raise
            paths = {}
        options = {'evidence_paths': paths}
        if selected is None:
            options['whole_paths'] = palletflow.day_paths(source, day)
            if not options['whole_paths'] and data_types is None:
                raise ValueError('该日期没有可下载的视觉感知归档目录')
        return options

    def get(self, path, query):
        if path == '/api/health':
            return {'service':'box-test-recorder','replay':bool(self.replay)}
        if path == '/api/delivery-sources':
            return {'sources': self.deliveries.list()}
        if path == '/api/delivery-records':
            return self.deliveries.records(query)
        if path == '/api/delivery-preview':
            store = self.deliveries.store(query['dataset']) if query.get('dataset') else self.store
            _, _, rows = selection(store,query)
            photos = [photo for _,photo in delivery_evidence(rows,query) if (store.images/photo['file']).is_file()]
            return {'stats':metrics(rows), 'photos':{'field':sum(photo['kind']=='现场' for photo in photos),
                                                    'robot':sum(photo['kind']!='现场' for photo in photos)}}
        day = day_string(query.get('day') or date.today().isoformat())
        if path == '/api/state':
            periods = self.store.setup(day)
            rows = self.store.rows(day)
            stage_rows, stage_scope_label = phase_scope(
                rows, periods['phases'], query.get('phase_scope') or ('single' if query.get('phase_id') else 'all'),
                query.get('phase_start_id') or query.get('phase_id',''), query.get('phase_end_id', ''),
                query.get('time_start', ''), query.get('time_end', ''))
            other_filters = {key:value for key,value in query.items()
                             if key not in ('phase_scope','phase_start_id','phase_end_id','phase_id','time_start','time_end')}
            selected = filtered(stage_rows, other_filters)
            return {'day':day,'now':now(),'robot':self.connection.endpoint.host,'replay':bool(self.replay),'ssh_configured':self.connection.password is not None,
                    'connection':self.connection.public(), 'profile':self.connection.endpoint.key,
                    'directory':str(default_download_dir()), 'options':{
                        'record_usage':True,
                        'colors':self.store.colors(),'picks':PICK_METHODS,'places':PLACE_METHODS,'outcomes': OUTCOMES,
                        'issues':ISSUES,'failure_reasons':FAILURE_REASONS,'directions':DIRECTIONS,'modes':MODES,
                        'task_numbers':sorted({r['task_number'] for r in rows if r['task_number']}),
                        'routes':sorted({route_label(r) for r in rows})}, **periods,
                    'all_totals':metrics(rows),'scope_totals':metrics(stage_rows),'stage_scope_label':stage_scope_label,
                    'stats':metrics(selected),'groups':summaries(selected),'rows':selected,
                    'methods':{k:sorted({r[k] for r in rows if r[k]} | {p[k] for p in periods['phases']})
                               for k in ('pick_method','place_method')}}
        if path == '/api/jobs':
            return {'jobs': self.jobs.list()}
        if path == '/api/jobs/latest':
            return {'job': self.jobs.latest()}
        if path.startswith('/api/job/'):
            return self.jobs.get(path.rsplit('/',1)[-1])
        if path.startswith('/api/record/'):
            rid = int(path.rsplit('/',1)[-1]); rows = self.store.rows(day)
            row = next((x for x in rows if x['id']==rid),None)
            if row is None:
                raise ValueError('找不到该记录')
            hint = ({'color': row['suggested_color'], 'message': row.get('color_hint') or '自动推荐 · 来自机器人视觉识别', 'source': 'palletflow'}
                    if row.get('suggested_color')
                    else ({'message': row['color_hint'], 'source': 'palletflow'} if row.get('color_hint') else photo_color_hint(self.store, row)))
            return {'record':row,'color_hint':hint,
                    'candidates':candidates(rows,row) if not row['source'] else []}
        raise FileNotFoundError

    def post(self, path, payload, actor=None):
        if path == '/api/download-catalog':
            day = day_string(payload['day'])
            with self.connection_lock:
                store, endpoint, password = self.store, self.robot_endpoint(), self.connection.password
            if not self.replay and password is None:
                raise ValueError('请先在右上角设置机器人连接')
            rows = store.rows(day)
            is_palletflow = not self.replay and endpoint.data_format == 'palletflow'
            perception = []
            try:
                with self.source(endpoint,password) as source:
                    if is_palletflow:
                        dates = palletflow.dates(source)
                        perception = [{'stage': parts[0], 'folder': parts[-1], 'path': '/'.join(parts)}
                                      for parts in palletflow.day_paths(source, day)]
                        records = [{**{key: row[key] for key in ('source', 'occurred', 'pick_slot', 'place_slot',
                                                                'seq', 'task_number', 'outcome')}, 'error':is_error(row)}
                                   for row in reversed(rows) if row['source']]
                    else:
                        dates, records = remote_rows(source,day,rows)
            except (OSError, EOFError) as error:
                raise ValueError(f'读取机器人目录失败：{error}') from error
            return {'dates':dates,'records':records,'profile':endpoint.key,'day':day,'palletflow':is_palletflow,'perception':perception,
                    'unlinked_times':{outcome:[row['occurred'][11:16] for row in filtered(rows,{'mode':outcome}) if not row['source']]
                                      for outcome in ('放置失败','执行异常')},
                    'waiting':sum(r['outcome']=='待确认' for r in rows)}
        if path == '/api/download-native-folder':
            if not self.folder_lock.acquire(blocking=False):
                raise ValueError('已有文件夹选择窗口打开')
            try:
                return native_folder(payload.get('path'))
            finally:
                self.folder_lock.release()
        if path == '/api/download-folders':
            return directory_listing(payload.get('path'))
        if path == '/api/connection-probe':
            if self.replay:
                raise ValueError('回放模式不使用机器人连接')
            raw_root = str(payload.get('root', '')).strip()
            endpoint = Endpoint.parse({
                'host': payload.get('host', ''),
                'user': payload.get('user', ''),
                'port': payload.get('port', 22),
                'root': raw_root if raw_root.startswith('/') and raw_root != '/' else '/tmp',
                'scan_mode': 'ssh',
                'data_format': 'legacy',
            })
            supplied = str(payload.get('password', ''))
            password = supplied
            if not password:
                with self.connection_lock:
                    target_key = str(payload.get('target_profile', '') or '')
                    matched = self.connection.profiles.get(target_key) if target_key else None
                    if matched and matched.host == endpoint.host and matched.user == endpoint.user and matched.port == endpoint.port:
                        password = self.connection.remembered(matched) or ''
                    if not password and self.connection.selected:
                        cur = self.connection.endpoint
                        if cur.host == endpoint.host and cur.user == endpoint.user and cur.port == endpoint.port:
                            password = self.connection.password or ''
            return probe_robot_connection(endpoint, password, raw_root)
        if path == '/api/scan':
            with self.connection_lock:
                if not self.replay and self.connection.password is None:
                    return {'ok':False,'message':'请先通过右上角设置机器人连接'}
                sync = self.sync
            return sync.refresh(day_string(payload['day']), manual=bool(payload.get('manual')))
        with self.connection_lock:
            return self.handle_post(path, payload, actor)

    def handle_post(self, path, payload, actor=None):
        if path == '/api/connection':
            if self.replay:
                raise ValueError('回放模式不使用机器人连接')
            if 'delete_profile' in payload:
                key = payload['delete_profile']
                if self.connection.selected and key == self.connection.endpoint.key and self.jobs.busy():
                    raise ValueError('请等下载或读图结束后再删除当前连接')
                disconnected = self.connection.remove(key)
                if disconnected:
                    self.sync.reset()
                    self.activate()
                return {'disconnected': disconnected, 'connection': self.connection.public()}
            if self.jobs.busy():
                raise ValueError('请等下载或读图结束后再切换连接')
            if payload.get('disconnect'):
                self.connection.disconnect()
            else:
                self.connection.configure(payload)
            self.sync.reset()
            self.activate()
            return {'connected':self.connection.password is not None}
        if path in ('/api/download-control', '/api/retry-download'):
            action = 'resume' if path == '/api/retry-download' else payload.get('action')
            if action == 'resume' and not self.replay and self.connection.password is None:
                job = self.jobs.get(payload.get('job',''))
                if job and job['params'].get('needs_source'):
                    raise ValueError('请先连接此下载任务的机器人，再继续下载')
            return self.jobs.control_download(payload.get('job',''), action, self.connection.endpoint.key)
        if path == '/api/open-download-folder':
            job = self.jobs.get(payload.get('job', ''))
            if not job or job['name'] != '下载原始数据' or job['state'] not in ('done', 'partial', 'paused', 'cancelled', 'failed') or not job.get('path'):
                raise ValueError('请先完成原始数据下载')
            folder = Path(job['path'])
            if not folder.is_absolute() or not folder.is_dir():
                raise ValueError('下载目录已找不到，可能已被移动或删除')
            try:
                if os.name == 'nt':
                    os.startfile(str(folder), 'explore')
                else:
                    if not linux_desktop():
                        raise ValueError('当前没有桌面会话，请复制页面上的路径手动打开')
                    process = subprocess.Popen(['xdg-open', str(folder)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    try:
                        if process.wait(timeout=1):
                            raise ValueError('系统无法打开目录，请复制页面上的路径手动打开')
                    except subprocess.TimeoutExpired:
                        pass  # A running file manager may keep xdg-open alive.
            except OSError as error:
                raise ValueError(f'无法打开下载目录，请复制页面上的路径手动打开：{error}') from error
            return {'opened': True}
        day = day_string(payload['day'])
        if payload.get('profile') and payload['profile'] != self.connection.endpoint.key:
            raise ValueError('机器人连接已切换，请刷新页面后再操作')
        if path == '/api/lower-color':
            return self.store.preview_lower(day,payload)
        if path == '/api/method-hints':
            return self.store.preview_methods(day, payload)
        if path == '/api/period':
            self.store.add_phase(day,payload)
            return {'saved':True}
        if path == '/api/period/update':
            self.store.update_phase(day,payload)
            return {'saved':True}
        if path == '/api/period/delete':
            return self.store.delete_phase(day,payload.get('phase_id'),payload.get('replacement_phase_id'))
        if path == '/api/save':
            return {'id':self.store.save(payload,int(payload['id']) if payload.get('id') else None, actor=actor)}
        if path == '/api/link':
            self.store.link(day,int(payload['manual']),int(payload['auto']), actor=actor,
                            revision=payload.get('revision'), auto_revision=payload.get('auto_revision'))
            return {'linked':True}
        if path == '/api/photos':
            row = self.get(f"/api/record/{int(payload['id'])}",{'day':day})['record']
            if not row['source']:
                raise ValueError('该记录尚未关联机器人目录')
            store, endpoint, password = self.store, self.robot_endpoint(), self.connection.password
            return self.jobs.submit('读取抓取箱体照片',lambda p:self.fetch(store,endpoint,password,row,p),
                                    {'day':day,'record':row['id'],'profile':endpoint.key, **({'owner': actor} if actor else {})})
        if path in ('/api/robot-evidence-catalog', '/api/robot-evidence'):
            row = self.get(f"/api/record/{int(payload['id'])}", {'day':day})['record']
            if not row['source'] or self.replay or self.robot_endpoint().data_format != 'palletflow':
                raise ValueError('该记录尚未关联 PalletFlow 机器人目录')
            with self.open_snapshot(self.robot_endpoint(), self.connection.password) as feed:
                documents = feed.snapshot(day)
            with self.source(self.robot_endpoint(), self.connection.password) as source:
                paths, nearby = palletflow.evidence_paths_for_record(source, day, row, documents, self.store.source_aliases(day))
                if path == '/api/robot-evidence-catalog':
                    items = palletflow.evidence_catalog(source, paths)
                    candidates = palletflow.evidence_catalog(source, nearby) if payload.get('nearby') is True else []
                    for candidate, images in ((False, items), (True, candidates)):
                        key = (self.robot_endpoint(), day, row['id'], row['source'], candidate)
                        self.evidence_preview_cache[key] = (monotonic() + 20, {item['path'] for item in images})
                    if len(self.evidence_preview_cache) > 32:
                        for key in list(self.evidence_preview_cache)[:-32]:
                            del self.evidence_preview_cache[key]
                    return {'items':items, 'nearby':candidates, 'profile':self.connection.endpoint.key}
                count = palletflow.selected_evidence(source, self.store, row, paths, payload.get('paths'))
            return {'saved':count}
        if path == '/api/download':
            destination = str(payload.get('destination','')).strip().strip('"')
            if not destination or not Path(destination).expanduser().is_absolute():
                raise ValueError('请输入本机保存目录的绝对路径')
            params, selected, rows = self.download_selection(day, payload)
            params['destination'] = destination
            needs_source = selected is None or any(r['source'] for r in selected)
            params['needs_source'] = needs_source
            store, endpoint = self.store, self.connection.endpoint
            if not self.replay and self.connection.password is None and needs_source:
                raise ValueError('请先在右上角设置机器人连接')
            return self.jobs.submit('下载原始数据',
                                    lambda p:self.fetch_raw(store,endpoint,self.connection.password,day,destination,selected,rows,params['filters'],p,params.get('data_types')),
                                    params)
        raise FileNotFoundError

    def download_selection(self, day, payload):
        query = {k:str(payload.get('filters',{}).get(k,'')) for k in FILTERS if payload.get('filters',{}).get(k)}
        data_types = payload.get('data_types')
        if data_types is not None:
            if (not isinstance(data_types, list) or not data_types or len(data_types) > len(palletflow.DATA_TYPE_LABELS)
                    or any(not isinstance(name, str) or name not in palletflow.DATA_TYPE_LABELS for name in data_types)):
                raise ValueError('请选择至少一种有效的机器人数据类型')
            if self.replay or self.connection.endpoint.data_format != 'palletflow':
                raise ValueError('数据类型筛选仅适用于 PalletFlow 机器人')
            picked = set(data_types)
            data_types = [name for name in palletflow.DATA_TYPE_LABELS if name in picked]
            query['data_types'] = data_types
        scope = payload['scope']
        if scope not in ('all','filtered','selected','timed'):
            raise ValueError('无效下载范围')
        rows = self.store.rows(day)
        selected = None if scope=='all' else filtered(rows,query)
        if scope in ('selected','timed'):
            query = {'range':'时段全部' if scope=='timed' else '手动勾选'}
            names = payload.get('sources')
            if not isinstance(names,list) or not names or len(names)>10000 or any(not isinstance(name,str) or not capture_time(day,name) for name in names):
                raise ValueError('请选择有效的机器人执行目录')
            indexed = {row['source']:row for row in rows if row['source']}
            selected = [indexed.get(name) or {'id':0,'source':name,'occurred':capture_time(day,name),
                        'seq':'','task_number':'','issue':'','outcome':'未同步','evidence':[]} for name in sorted(set(names))]
        if scope == 'filtered':
            start, end = str(payload.get('start','')), str(payload.get('end',''))
            if any(value and not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',value) for value in (start,end)) or (start and end and start>end):
                raise ValueError('请选择有效的时间范围，开始时间不能晚于结束时间')
            selected = [row for row in selected if within_time(row,start,end)]
            if not selected:
                raise ValueError('这个范围内没有可下载的记录')
        if data_types is not None:
            query['data_types'] = data_types
        params = {'day':day,'scope':scope,'filters':query,'profile':self.connection.endpoint.key,
                  'start':payload.get('start',''),'end':payload.get('end',''),'data_types':data_types,
                  'selected_count':None if selected is None else len(selected)}
        return params, selected, rows

    def read(self, path, query, csrf, shared=False):
        if path == '/':
            page = (STATIC / 'index.html').read_text(encoding='utf-8').replace('REPLACE_CSRF', csrf)
            page = page.replace('REPLACE_MODE', 'shared' if shared else 'local')
            return Content(page.encode('utf-8'), 'text/html; charset=utf-8')
        if path in ('/app.js', '/style.css'):
            mime = 'text/javascript' if path.endswith('.js') else 'text/css'
            return Content((STATIC / path[1:]).read_bytes(), mime + '; charset=utf-8')
        if path == '/robot-image':
            with self.connection_lock:
                if query.get('profile') and not shared and query['profile'] != self.connection.endpoint.key:
                    raise ValueError('机器人连接已切换，请刷新页面后再操作')
                day = day_string(query['day'])
                row = self.get(f"/api/record/{int(query['id'])}", {'day':day})['record']
                requested = str(query.get('path',''))
                endpoint, password = self.robot_endpoint(), self.connection.password
                if not row['source'] or not requested or self.replay or endpoint.data_format != 'palletflow':
                    raise ValueError('无效的机器人图片请求')
                candidate = query.get('nearby') == '1'
                key = (endpoint, day, row['id'], row['source'], candidate)
                expires, allowed = self.evidence_preview_cache.get(key, (0, set()))
                if monotonic() >= expires:
                    with self.open_snapshot(endpoint, password) as feed:
                        documents = feed.snapshot(day)
                    with self.source(endpoint, password) as source:
                        paths, nearby = palletflow.evidence_paths_for_record(source, day, row, documents, self.store.source_aliases(day))
                        allowed = {item['path'] for item in palletflow.evidence_catalog(source, nearby if candidate else paths)}
                    if key in self.evidence_preview_cache or len(self.evidence_preview_cache) < 32:
                        self.evidence_preview_cache[key] = (monotonic() + 20, allowed)
                if requested not in allowed:
                    raise ValueError('图片不属于当前排查范围')
            with self.source(endpoint, password) as source:
                content = palletflow.evidence_image(source, requested)
            return Content(content, mimetypes.guess_type(requested)[0] or 'image/jpeg')
        if path.startswith('/image/'):
            store = self.deliveries.store(query['dataset']) if query.get('dataset') else self.store
            image = store.image(int(path.rsplit('/', 1)[-1]))
            if not image:
                raise FileNotFoundError
            file = store.images / image['file']
            return Content(file.read_bytes(), mimetypes.guess_type(file)[0] or 'application/octet-stream')
        if path == '/export/materials':
            source = query.get('dataset')
            store = self.deliveries.store(source) if source else self.store
            ext, scope, data = package(store, query, source)
            name = f'搬箱测试_{scope}'
            if ext == 'zip':
                exported = datetime.now(timezone(timedelta(hours=8)))
                name += f'_导出_{exported:%Y-%m-%d_%H-%M-%S-%f}'
            return Content(data, BASE_MIME[ext], f'{name}.{ext}')
        if path.startswith('/export/'):
            format_ = path.rsplit('/', 1)[-1]
            if format_ not in BASE_MIME:
                raise FileNotFoundError
            day = day_string(query['day'])
            filters = {k: v for k, v in query.items() if k in FILTERS}
            rows = filtered(self.store.rows(day), filters)
            images = set(int(x) for x in query['images'].split(',') if x) if 'images' in query else None
            return Content(build_export(format_, self.store, day, rows, filters, images),
                           BASE_MIME[format_], f'搬箱测试_{day}.{format_}')
        result = self.get(path, query)
        if result is None:
            raise FileNotFoundError
        return result

    def write(self, path, query, body, actor=None):
        if path == '/api/import-delivery':
            with self.delivery_lock:
                return self.deliveries.accept(body, query.get('confirm'), self.store)
        if path == '/api/upload':
            with self.connection_lock:
                if query.get('profile') and query['profile'] != self.connection.endpoint.key:
                    raise ValueError('机器人连接已切换，请刷新页面后再上传')
                return {'id': save_image(self.store, int(query['id']), body, query.get('name', '现场照片'), '现场')}
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError('请求必须是 JSON 对象')
        return self.post(path, payload, actor)

    def fetch(self, store, endpoint, password, row, progress):
        progress(stage='读取头摄彩色照片')
        with self.source(endpoint,password) as source:
            if not self.replay and endpoint.data_format == 'palletflow':
                with self.open_snapshot(endpoint, password) as feed:
                    documents = feed.snapshot(row['day'])
                paths, _ = palletflow.evidence_paths_for_record(source, row['day'], row, documents, store.source_aliases(row['day']))
                if not paths:
                    return {'stage':'未关联感知目录','message':'此作业没有可确认关联的感知目录，请查看全天原始数据'}
                count = palletflow.grasp_photos(source,store,row,paths)
            else:
                count = fetch_photos(source,store,row)
        return {'stage':'照片读取完成','message':f'找到 {count} 张可读照片' if count else '此记录没有可读的头摄照片'}

    def fetch_raw(self, store, endpoint, password, day, destination, selected, rows, query, progress, data_types=None):
        progress(stage='连接数据源')
        if selected is not None and not any(r['source'] for r in selected):
            return download(None,store,day,destination,selected,rows,query,progress,
                            namespace=endpoint.key if endpoint.key != Endpoint().key else '', data_types=data_types)
        reader = self.source(endpoint,password) if self.replay else robot(password,endpoint,parallel=True)
        with reader as source:
            options = self.raw_download_options(source, store, endpoint, password, day, selected, data_types)
            return download(source,store,day,destination,selected,rows,query,progress,
                            namespace=endpoint.key if endpoint.key != Endpoint().key else '', data_types=data_types, **options)


class Handler(BaseHTTPRequestHandler):
    server_version = 'BoxRecorder'

    def log_message(self,*args):
        pass

    def reply(self, data, status=200, content_type='application/json; charset=utf-8', filename=None):
        if isinstance(data,(dict,list)) or data is None:
            data = json.dumps(data,ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type',content_type)
        self.send_header('Content-Length',str(len(data)))
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        if filename:
            self.send_header('Content-Disposition',f"attachment; filename*=UTF-8''{quote(filename)}")
        self.end_headers()
        self.wfile.write(data)

    def call(self, write):
        app = self.server.app
        try:
            host = f'127.0.0.1:{self.server.server_port}'
            if self.headers.get('Host') != host:
                self.reply({'error':'请使用启动器打开本机地址'},403)
                return
            if write and (self.headers.get('X-Recorder-Token') != app.csrf or
                          self.headers.get('Origin') not in (f'http://{host}',None)):
                self.reply({'error':'请求来源无效，请刷新应用'},403)
                return
            split = urlsplit(self.path)
            path = split.path
            query = {k:v[-1] for k,v in parse_qs(split.query).items()}
            if write:
                size = int(self.headers.get('Content-Length',0))
                if not 0 < size <= body_limit(path):
                    raise ValueError('请求大小超出限制')
                return self.reply(app.write(path, query, self.rfile.read(size)))
            result = app.read(path, query, app.csrf)
            if isinstance(result, Content):
                return self.reply(result.data, content_type=result.mime, filename=result.filename)
            return self.reply(result)
        except RecordConflict as error:
            self.reply({'error': str(error)}, 409)
        except FileNotFoundError:
            self.reply({'error':'未找到资源'},404)
        except (ValueError,KeyError,TypeError) as error:
            self.reply({'error':str(error)},400)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as error:
            self.reply({'error':f'{type(error).__name__} · {error}'},500)

    def do_GET(self):
        self.call(False)

    def do_POST(self):
        self.call(True)


def main():
    parser = argparse.ArgumentParser(description='机器人搬箱测试台')
    parser.add_argument('--data-dir',type=Path,default=default_data_dir())
    parser.add_argument('--replay-root',type=Path,help='本地回放源，目录下放置 YYYY-MM-DD 子目录')
    parser.add_argument('--port',type=int,default=8765)
    parser.add_argument('--no-browser',action='store_true')
    args = parser.parse_args()
    if (args.data_dir / '.lan-recorder').exists():
        parser.error('此目录属于共享模式，请为单机指定独立的 --data-dir')
    with ThreadingHTTPServer(('127.0.0.1',args.port),Handler) as server:
        server.app = Application(args.data_dir,args.replay_root)
        url = f'http://127.0.0.1:{server.server_port}/'
        print(f'机器人搬箱测试台 {url}\n数据保存于 {server.app.store.home}',flush=True)
        if not args.no_browser:
            threading.Timer(.4,lambda:webbrowser.open(url)).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.app.sync.reset()
            server.app.jobs.shutdown()


if __name__=='__main__':
    main()
