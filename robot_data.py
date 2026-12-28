from __future__ import annotations

import hashlib
import io
import json
import ntpath
import os
import re
import shlex
import shutil
import sqlite3
import stat
import tempfile
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from threading import Lock
from time import monotonic
from uuid import uuid4

import paramiko
from PIL import Image, ImageOps, UnidentifiedImageError

from model import ROBOT_HOST, ROBOT_ROOT, ROBOT_USER, capture_time, csv_data, day_string, now, outcome_label, source_record


@dataclass(frozen=True)
class Entry:
    name: str
    mode: int
    size: int
    mtime: int

    @property
    def signature(self):
        return self.size, self.mtime


def remote_attr(name, attrs):
    return Entry(name, attrs.st_mode or 0, attrs.st_size or 0, attrs.st_mtime or 0)


def local_attr(path):
    result = path.lstat()
    return Entry(path.name, result.st_mode, result.st_size, result.st_mtime_ns)


def reserved_windows_name(name):
    return ntpath.isreserved(name) if hasattr(ntpath, 'isreserved') else PureWindowsPath(name).is_reserved()


def component(name):
    if (not name or name in ('.', '..') or name[-1] in ' .' or
        re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or reserved_windows_name(name)):
        raise ValueError(f'Windows 不支持的路径名称 {name!r}')
    return name


class SftpSource:
    def __init__(self, client, root=ROBOT_ROOT, auxiliary=None):
        self.client = client
        self.root = root
        self.auxiliary = auxiliary

    def list(self, parts):
        return [remote_attr(x.filename, x) for x in self.client.listdir_attr(self.path(parts))]

    def attr(self, parts):
        return remote_attr(parts[-1], self.client.lstat(self.path(parts)))

    def open(self, parts):
        return self.client.open(self.path(parts), 'rb', bufsize=262144)

    def path(self, parts):
        return str(PurePosixPath(self.root, *(component(p) for p in parts)))


def disk_path(path):
    path = Path(path)
    if os.name != 'nt' or str(path).startswith('\\\\?\\'):
        return path
    absolute = ntpath.abspath(str(path))
    if absolute.startswith('\\\\'):
        return Path('\\\\?\\UNC\\' + absolute[2:])
    return Path('\\\\?\\' + absolute)


def display_path(path):
    value = str(path)
    if value.startswith('\\\\?\\UNC\\'):
        return '\\\\' + value[8:]
    return value[4:] if value.startswith('\\\\?\\') else value


class LocalSource:
    """A replay adapter for previously copied execution records."""
    def __init__(self, root):
        self.root = disk_path(disk_path(root).resolve(strict=True))

    def path(self, parts):
        path = self.root.joinpath(*(component(p) for p in parts))
        if not disk_path(path.resolve()).is_relative_to(self.root):
            raise ValueError('回放路径超出原始数据目录')
        return path

    def list(self, parts):
        return [local_attr(p) for p in self.path(parts).iterdir()]

    def attr(self, parts):
        return local_attr(self.path(parts))

    def open(self, parts):
        return self.path(parts).open('rb')


def ssh_identity_files(host):
    config_path = Path.home() / '.ssh' / 'config'
    if not config_path.is_file():
        return []
    try:
        config = paramiko.SSHConfig.from_path(str(config_path))
        lookup = config.lookup(host)
        files = []
        for item in lookup.get('identityfile', ()):
            path = Path(item).expanduser()
            if path.is_file():
                files.append(str(path))
        return files
    except (OSError, ValueError):
        return []


@contextmanager
def ssh_client(password, endpoint=None):
    with paramiko.SSHClient() as client:
        known = Path.home() / '.ssh' / 'known_hosts'
        if not known.is_file():
            raise ValueError('本机没有 SSH known_hosts，请按公司流程核对并登记机器人主机密钥')
        client.load_system_host_keys(str(known))
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        host = endpoint.host if endpoint else ROBOT_HOST
        key_files = ssh_identity_files(host) if not password else []
        client.connect(host, port=endpoint.port if endpoint else 22,
                       username=endpoint.user if endpoint else ROBOT_USER, password=password or None,
                       key_filename=key_files or None, look_for_keys=not password,
                       allow_agent=not password, timeout=8, auth_timeout=8, banner_timeout=8, channel_timeout=12)
        yield client


REMOTE_PROBE = r"""
import glob, json, os, re, subprocess, sys, time
user = sys.argv[1]
current = sys.argv[2] if len(sys.argv) > 2 else ''
day_re = re.compile(r'^\d{4}-\d{2}-\d{2}$')
pf_phases = ('perc-grasp', 'grasp-selection', 'perc-place', 'place-selection',
             'hold-verification', 'place-verification', 'wrist_capture', 'wrist_ibvs')
SAFE_ENV_KEYS = frozenset({
    'APP_PROJECT_DIR', 'APP_STATION_PERCEPTION_DEBUG_DIR',
    'APP_STATION_WRIST_CAPTURE_DIR', 'APP_GRASP_LOGS_DIR',
})
SKIP_DIRS = frozenset({
    '.git', '.venv', 'venv', 'node_modules', '__pycache__', 'runtime', 'weights',
    'models', 'build', 'dist', 'tmp', 'snap', 'miniconda3', 'anaconda3', 'mambaforge',
    'miniforge3', 'Downloads', 'Videos', 'Music', 'Pictures', 'ros2_ws', 'site-packages',
})

def latest_day_in(dirs):
    days = set()
    for base in dirs:
        if not os.path.isdir(base):
            continue
        try:
            for name in os.listdir(base):
                if day_re.fullmatch(name) and os.path.isdir(os.path.join(base, name)):
                    days.add(name)
        except OSError:
            pass
    return (max(days) if days else ''), len(days)

def resolve_rel(base, val):
    if not val:
        return ''
    return os.path.normpath(val if os.path.isabs(val) else os.path.join(base, val))

def read_env_paths(env_file):
    found = {}
    if not env_file or not os.path.isfile(env_file):
        return found
    try:
        with open(env_file, 'r', encoding='utf-8', errors='ignore') as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, v = line.split('=', 1)
                k = k.strip()
                if k in SAFE_ENV_KEYS:
                    found[k] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return found

active_roots = set()
active_candidates = []
external_dirs = []
seen_external = set()

def note_external(kind, label, path):
    if not path or not os.path.isdir(path):
        return
    norm = os.path.normpath(path)
    if norm in seen_external:
        return
    seen_external.add(norm)
    latest, count = latest_day_in([norm])
    external_dirs.append({'kind': kind, 'label': label, 'path': norm, 'latest_day': latest, 'day_count': count})

def register_project(proj_dir, env_map=None, is_active=False):
    if not proj_dir or not os.path.isdir(proj_dir):
        return
    env_map = env_map or {}
    proj = os.path.normpath(proj_dir)
    if env_map.get('APP_PROJECT_DIR') and os.path.isdir(env_map['APP_PROJECT_DIR']):
        proj = os.path.normpath(env_map['APP_PROJECT_DIR'])
    pf_dir = resolve_rel(proj, env_map.get('APP_STATION_PERCEPTION_DEBUG_DIR') or os.path.join('data', 'vision_io', 'palletflow'))
    legacy_dir = os.path.normpath(os.path.join(proj, 'modules', 'grasp_and_place', 'execution_records'))
    for target in (pf_dir, legacy_dir):
        if os.path.isdir(target):
            active_candidates.append(target)
            if is_active:
                active_roots.add(target)
    wrist = resolve_rel(proj, env_map.get('APP_STATION_WRIST_CAPTURE_DIR') or '')
    if wrist and os.path.isdir(wrist) and not wrist.startswith(pf_dir + os.sep) and wrist != pf_dir:
        note_external('wrist_capture', '手腕快拍外置目录', wrist)

# Level 1: Active service discovery (systemd + live upper-manager processes)
try:
    out = subprocess.check_output(
        ['systemctl', 'show', 'upper-manager', '-p', 'ActiveState', '-p', 'WorkingDirectory',
         '-p', 'EnvironmentFiles', '-p', 'ExecStart', '--no-pager'],
        stderr=subprocess.DEVNULL, timeout=2.0, text=True, encoding='utf-8', errors='ignore'
    )
    props = {}
    for line in out.splitlines():
        if '=' in line:
            k, v = line.split('=', 1)
            props[k.strip()] = v.strip()
    is_running = props.get('ActiveState') == 'active'
    wd = props.get('WorkingDirectory', '')
    env_map = {}
    for token in props.get('EnvironmentFiles', '').split():
        p = token.lstrip('-').split('(', 1)[0]
        if p.startswith('/'):
            env_map.update(read_env_paths(p))
    if wd:
        env_map.update(read_env_paths(os.path.join(wd, '.env')))
        register_project(wd, env_map, is_active=is_running or True)
except Exception:
    pass

for conf in ['/etc/systemd/system/upper-manager.service', *sorted(glob.glob('/etc/systemd/system/upper-manager.service.d/*.conf'))]:
    if not os.path.isfile(conf):
        continue
    try:
        wd = ''
        env_files = []
        with open(conf, 'r', encoding='utf-8', errors='ignore') as fh:
            for line in fh:
                s = line.strip()
                if s.startswith('WorkingDirectory='):
                    wd = s.split('=', 1)[1].strip()
                elif s.startswith('EnvironmentFile='):
                    env_files.append(s.split('=', 1)[1].strip().lstrip('-'))
        env_map = {}
        for ef in env_files:
            env_map.update(read_env_paths(ef))
        if wd:
            env_map.update(read_env_paths(os.path.join(wd, '.env')))
            register_project(wd, env_map, is_active=True)
    except OSError:
        pass

try:
    for pid in os.listdir('/proc'):
        if not pid.isdigit():
            continue
        try:
            with open(f'/proc/{pid}/cmdline', 'rb') as fh:
                cmd = fh.read(2048).replace(b'\x00', b' ').decode('utf-8', errors='ignore')
            if 'upper-manager' not in cmd and 'app.main' not in cmd:
                continue
            cwd = os.readlink(f'/proc/{pid}/cwd')
            env_map = read_env_paths(os.path.join(cwd, '.env'))
            register_project(cwd, env_map, is_active=True)
        except OSError:
            continue
except OSError:
    pass

def inspect(path):
    if not path or not os.path.isdir(path):
        return None
    norm = os.path.normpath(path)
    sub_pf = os.path.join(norm, 'vision_io', 'palletflow')
    if os.path.isdir(sub_pf):
        norm = sub_pf
    elif os.path.isdir(os.path.join(norm, 'data', 'vision_io', 'palletflow')):
        norm = os.path.join(norm, 'data', 'vision_io', 'palletflow')
    phase_dirs = [os.path.join(norm, p) for p in pf_phases if os.path.isdir(os.path.join(norm, p))]
    try:
        for entry in os.listdir(norm):
            full = os.path.join(norm, entry)
            if entry not in pf_phases and not entry.startswith('.') and os.path.isdir(full):
                if latest_day_in([full])[1] > 0:
                    phase_dirs.append(full)
    except OSError:
        pass
    db_file = os.path.normpath(os.path.join(norm, '..', '..', 'jobs.executions.sqlite3'))
    station_dir = os.path.normpath(os.path.join(norm, '..', '..', 'logs', 'station'))
    if phase_dirs or os.path.isfile(db_file) or os.path.isdir(station_dir):
        latest, count = latest_day_in(phase_dirs)
        return {
            'root': norm, 'data_format': 'palletflow', 'scan_mode': 'ssh',
            'latest_day': latest, 'day_count': count, 'active_service': norm in active_roots,
        }
    latest, count = latest_day_in([norm])
    if count > 0 or os.path.basename(norm) == 'execution_records':
        return {
            'root': norm, 'data_format': 'legacy', 'scan_mode': 'ssh',
            'latest_day': latest, 'day_count': count, 'active_service': norm in active_roots,
        }
    return None

# Level 2: Known seeds + bounded shallow fingerprint scan
raw_candidates = []
if current:
    raw_candidates.append(current)
raw_candidates.extend(active_candidates)
raw_candidates.append('/ssd/upper-manager/data/vision_io/palletflow')

home = os.path.expanduser(f'~{user}')
if not os.path.isdir(home):
    home = f'/home/{user}'

deadline = time.monotonic() + 2.0
visited = 0
for scan_root, max_depth in (('/ssd', 4), (home, 5), ('/opt', 3)):
    if not os.path.isdir(scan_root):
        continue
    base_depth = scan_root.rstrip('/').count('/')
    for dirpath, dirnames, filenames in os.walk(scan_root, topdown=True, followlinks=False):
        visited += 1
        if visited > 2500 or time.monotonic() > deadline:
            break
        depth = dirpath.rstrip('/').count('/') - base_depth
        name = os.path.basename(dirpath)
        if 'jobs.executions.sqlite3' in filenames:
            pf = os.path.join(dirpath, 'vision_io', 'palletflow')
            raw_candidates.append(pf if os.path.isdir(pf) else dirpath)
        if name == 'palletflow' and os.path.basename(os.path.dirname(dirpath)) == 'vision_io':
            raw_candidates.append(dirpath)
            dirnames[:] = []
            continue
        if name == 'execution_records':
            raw_candidates.append(dirpath)
            dirnames[:] = []
            continue
        if depth >= max_depth:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if not d.startswith('.') and d not in SKIP_DIRS]

default_ext_wrist = '/ssd/workspace/PalletFlow_Center/plugin_line_x_ibvs/debug/wrist_capture'
if os.path.isdir(default_ext_wrist) and latest_day_in([default_ext_wrist])[1] > 0:
    note_external('wrist_capture', '手腕快拍外置目录', default_ext_wrist)

current_info = inspect(current) if current else None
seen = set()
found = []
for cand in raw_candidates:
    info = inspect(cand)
    if info and info['root'] not in seen:
        seen.add(info['root'])
        found.append(info)

found.sort(
    key=lambda x: (x['active_service'], x['latest_day'], x['day_count'], x['data_format'] == 'palletflow'),
    reverse=True,
)
print(json.dumps({
    'candidates': found,
    'current_valid': bool(current_info),
    'current_candidate': current_info,
    'external_dirs': external_dirs,
}, ensure_ascii=True))
"""


def probe_robot_connection(endpoint, password, current_root=''):
    try:
        with ssh_client(password, endpoint) as client:
            with client.get_transport().open_session(timeout=8) as channel:
                channel.settimeout(12)
                channel.set_combine_stderr(True)
                channel.exec_command(shlex.join(['python3', '-u', '-c', REMOTE_PROBE, endpoint.user, current_root or '']))
                raw = channel.makefile('rb').read(2_000_000).decode('utf-8', errors='replace').strip()
    except paramiko.AuthenticationException as error:
        raise ValueError(
            'SSH 账号或密码验证失败。请核对账号与密码（243 机器人常用账号为 test，220 常用 fiveages）；若留空密码走密钥，请确认本机私钥已授权。'
        ) from error
    except paramiko.SSHException as error:
        msg = str(error)
        if 'not found in known_hosts' in msg.lower() or 'unknown' in msg.lower():
            raise ValueError(
                f'本机尚未登记 {endpoint.host} 的主机密钥。请先在终端执行一次 ssh -p {endpoint.port} {endpoint.user}@{endpoint.host} 核对指纹并输入 yes。'
            ) from error
        raise ValueError(f'SSH 连接失败：{msg}') from error
    except (TimeoutError, OSError) as error:
        raise ValueError(f'无法连接 {endpoint.host}:{endpoint.port}，请检查是否已接入机器人所在局域网及 IP 是否正确（{error}）。') from error
    try:
        lines = [line for line in raw.splitlines() if line.strip().startswith('{')]
        parsed = json.loads(lines[-1]) if lines else {'candidates': []}
    except (ValueError, IndexError) as error:
        raise ValueError(f'已连上 SSH，但自动检测目录失败，可在「高级设置」中手动填写目录（{raw[:120]}）。') from error
    candidates = parsed.get('candidates') or []
    return {
        'ok': True,
        'host': endpoint.host,
        'port': endpoint.port,
        'user': endpoint.user,
        'current_root': current_root or '',
        'current_valid': bool(parsed.get('current_valid')),
        'current_candidate': parsed.get('current_candidate'),
        'candidates': candidates,
        'recommended': candidates[0] if candidates else None,
        'external_dirs': parsed.get('external_dirs') or [],
    }


@contextmanager
def robot(password, endpoint=None, parallel=False):
    with ssh_client(password, endpoint) as client, client.open_sftp() as sftp:
        sftp.get_channel().settimeout(18)
        root = endpoint.root if endpoint else ROBOT_ROOT
        if endpoint and endpoint.scan_mode == 'sftp':
            # The cloud gateway resolves the instance through a path stat before directory enumeration.
            if not stat.S_ISDIR(sftp.stat(root).st_mode or 0):
                raise ValueError('执行记录父路径不是目录')
        with ExitStack() as channels:
            auxiliary = None
            if parallel:
                try:
                    extra = channels.enter_context(client.open_sftp())
                    extra.get_channel().settimeout(18)
                    auxiliary = SftpSource(extra, root)
                except (OSError, EOFError, paramiko.SSHException):
                    pass
            yield SftpSource(sftp, root, auxiliary)


REMOTE_SNAPSHOT = r"""
import datetime, json, os, re, stat, sys
root = sys.argv[1]
pattern = re.compile(r'\d{2}-\d{2}-\d{2}-\d{6}_\d+-\d+-\d+_to_\d+-\d+-\d+')
cache = {}
previous_date = None

def slim(doc):
    task = doc.get('task') or {}
    data = {'started_at': doc.get('started_at'), 'task': {key:task.get(key) for key in ('task_id','job_id')}}
    for name in ('pick', 'place'):
        slot = task.get(name+'_slot') or {}
        data['task'][name+'_slot'] = {key:slot[key] for key in ('row','col','column','layer','pallet','station') if key in slot}
        op = doc.get(name) or {}
        result = op.get('result') or {}
        data[name] = {'status': op.get('status'), 'started_at': op.get('started_at'),
                      'result': {key: result.get(key) for key in ('code','message')}}
    return data

for line in sys.stdin:
    try:
        day = line.strip()
        if datetime.date.fromisoformat(day).isoformat() != day:
            raise ValueError('invalid date')
        if day != previous_date:
            cache.clear()
            previous_date = day
        if not os.path.isdir(root):
            raise ValueError('执行记录父目录不存在或无法读取')
        base = os.path.join(root,day)
        rows = {}
        if os.path.isdir(base) and not os.path.islink(base):
            with os.scandir(base) as entries:
                for entry in entries:
                    if not pattern.fullmatch(entry.name) or not entry.is_dir(follow_symlinks=False):
                        continue
                    path = os.path.join(entry.path,'task.json')
                    try:
                        metadata = os.lstat(path)
                        stamp = (metadata.st_mtime_ns,metadata.st_ino,metadata.st_size)
                        cached = cache.get(entry.name)
                        if cached and cached[0] == stamp:
                            rows[entry.name] = cached[1]
                            continue
                        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 8000000:
                            raise ValueError('invalid record')
                        with open(path,'rb') as record:
                            doc = json.load(record)
                        if not isinstance(doc,dict) or not doc:
                            raise ValueError('empty record')
                        rows[entry.name] = slim(doc)
                        cache[entry.name] = (stamp,rows[entry.name])
                    except (OSError,ValueError,AttributeError,KeyError,TypeError):
                        rows[entry.name] = None
            cache = {key:value for key,value in cache.items() if key in rows}
        reply = {'rows':rows}
    except (OSError,ValueError) as err:
        reply = {'error':str(err)}
    print(json.dumps(reply,ensure_ascii=True),flush=True)
"""


class RobotSnapshot:
    def __init__(self, channel):
        self.channel = channel
        self.output = channel.makefile('rb')

    def snapshot(self, day):
        self.channel.sendall((day_string(day)+'\n').encode('ascii'))
        line = self.output.readline(8_000_001)
        if not line:
            raise OSError('机器人状态读取进程已退出')
        if not line.endswith(b'\n') or len(line)>8_000_000:
            raise ValueError('机器人状态响应超出限制')
        response = json.loads(line)
        if 'error' in response:
            raise OSError(response['error'])
        return response['rows']


@contextmanager
def snapshot_channel(client, endpoint):
    with client.get_transport().open_session(timeout=5) as channel:
        channel.settimeout(5)
        channel.set_combine_stderr(True)
        program = (Path(__file__).with_name('palletflow_feed.py').read_text(encoding='utf-8')
                   if endpoint and endpoint.data_format == 'palletflow' else REMOTE_SNAPSHOT)
        channel.exec_command(shlex.join(['python3','-u','-c',program,endpoint.root if endpoint else ROBOT_ROOT]))
        reader = RobotSnapshot(channel)
        try:
            yield reader
        finally:
            reader.output.close()


@contextmanager
def robot_snapshot(password, endpoint=None):
    with ssh_client(password, endpoint) as client, snapshot_channel(client, endpoint) as reader:
        yield reader


def read_limited(source, parts, limit):
    attr = source.attr(parts)
    if not stat.S_ISREG(attr.mode) or attr.size > limit:
        raise ValueError('文件类型或大小不适合预览')
    with source.open(parts) as handle:
        data = handle.read(limit + 1)
    if len(data) != attr.size or len(data) > limit:
        raise ValueError('文件仍在变化，稍后重读')
    return data


def scan(source, day, progress=lambda **_: None):
    day_string(day)
    tasks = sorted((e.name for e in source.list((day,)) if stat.S_ISDIR(e.mode) and capture_time(day, e.name)))
    records = []
    progress(total=len(tasks), stage='读取 task.json')
    for index, name in enumerate(tasks, 1):
        try:
            doc = json.loads(read_limited(source, (day, name, 'task.json'), 8_000_000))
            records.append(source_record(day, name, doc, unreadable=not doc))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            records.append(source_record(day, name, {}, unreadable=True))
        progress(done=index)
    return records


class RecordSync:
    """Serialize lightweight syncs independently of photo and archive jobs."""
    def __init__(self, store, open_source):
        self.store = store
        self.open_source = open_source
        self.lock = Lock()
        self.connection = ExitStack()
        self.source = None
        self.day = None
        self.cache = {}
        self.last_check = 0.0
        self.last_response = None
        self.probe = 0
        self.revision = 0

    def reset(self):
        with self.lock:
            self.close_source()
            self.last_response = None

    def close_source(self):
        self.source = None
        self.connection.close()

    def refresh(self, day, manual=False):
        with self.lock:
            if self.day != day:
                self.day = day
                self.cache.clear()
                self.last_response = None
                self.probe = 0
            if self.last_response and not manual and monotonic() - self.last_check < .75:
                return self.last_response
            if self.last_response and not self.last_response['ok'] and not manual and monotonic() - self.last_check < 6:
                return self.last_response
            started = monotonic()
            try:
                if self.source is None:
                    self.source = self.connection.enter_context(self.open_source())
                response = self.poll(day)
            except (OSError, ValueError, EOFError, paramiko.SSHException) as error:
                self.close_source()
                response = {'ok': False, 'message': f'{type(error).__name__} · {error}'}
            except Exception:
                self.close_source()
                raise
            self.last_check = started if response['ok'] else monotonic()
            self.last_response = response
            return response

    def poll(self, day):
        if isinstance(self.source, RobotSnapshot):
            return self.poll_snapshot(day)
        return self.poll_files(day)

    def poll_snapshot(self, day):
        documents = self.source.snapshot(day)
        sources = {}
        for name, document in sorted(documents.items()):
            if not capture_time(day, name):
                continue
            prior = self.cache.get(name)
            if document is None and prior and prior[2]['source_ready']:
                sources[name] = prior
                continue
            fields = source_record(day,name,document or {},unreadable=document is None)
            sources[name] = (0,None,fields)
        updates = [value[2] for key,value in sources.items() if self.cache.get(key) != value]
        result = self.store.ingest(day,updates) if updates else {'added':0,'refreshed':0}
        self.cache = sources
        return self.status(sources,result,bool(updates))

    def status(self, names, result, changed):
        if changed:
            self.revision += 1
        latest = capture_time(self.day, max(names)) if names else ''
        return {'ok':True, 'checked_at':now(), 'latest':latest, 'found':len(names), 'revision':self.revision, **result}

    def poll_files(self, day):
        try:
            listed = self.source.list((day,))
        except FileNotFoundError:
            listed = []
        entries = sorted((e for e in listed if stat.S_ISDIR(e.mode) and capture_time(day, e.name)), key=lambda e: e.name)
        names = {e.name for e in entries}
        self.cache = {key: value for key, value in self.cache.items() if key in names}
        hot = {e.name for e in entries[-3:]}
        older = entries[:-3]
        # Revisit at most two older folders per poll to catch late writes without a full scan.
        revisit = {older[(self.probe+j) % len(older)].name for j in range(min(2, len(older)))}
        self.probe += 2
        updates = {}
        for entry in entries:
            previous = self.cache.get(entry.name)
            if previous and entry.mtime == previous[0] and entry.name not in hot and entry.name not in revisit:
                continue
            parts = (day, entry.name, 'task.json')
            fields = None
            signature = None
            try:
                stamp = self.source.attr(parts)
                signature = stamp.signature
                if previous and previous[1] == signature and entry.name not in hot and entry.mtime == previous[0]:
                    continue
                if not stat.S_ISREG(stamp.mode) or stamp.size > 8_000_000:
                    raise ValueError('无效的 task.json 文件')
                with self.source.open(parts) as handle:
                    raw = handle.read(stamp.size + 1)
                if len(raw) != stamp.size:
                    raise ValueError('task.json 正在更新')
                doc = json.loads(raw)
                if not isinstance(doc, dict) or not doc:
                    raise ValueError('task.json 尚未准备好')
                fields = source_record(day, entry.name, doc)
            except (FileNotFoundError, PermissionError, ValueError, KeyError, TypeError, AttributeError):
                signature = None
                if previous and previous[2]['source_ready']:
                    continue
                fields = source_record(day, entry.name, {}, unreadable=True)
            if not previous or previous[2] != fields:
                updates[entry.name] = (entry.mtime, signature, fields)
            else:
                self.cache[entry.name] = (entry.mtime, signature, fields)
        result = self.store.ingest(day, [value[2] for value in updates.values()]) if updates else {'added':0,'refreshed':0}
        self.cache.update(updates)
        return self.status(names,result,bool(updates))


class DownloadInterrupted(Exception):
    pass


class Jobs:
    ACTIVE = ('queued', 'running', 'pausing', 'cancelling')

    def __init__(self):
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='robot')
        self.lock = Lock()
        self.states = {}
        self.operations = {}
        self.worker_queued = False

    def submit(self, name, operation, params=None):
        with self.lock:
            if len(self.states) >= 25:
                oldest = next((jid for jid, state in self.states.items()
                               if state['state'] not in (*self.ACTIVE, 'paused')), None)
                if oldest is None:
                    raise ValueError('任务队列已满，请取消不再需要的任务')
                del self.states[oldest]
                self.operations.pop(oldest, None)
            jid = uuid4().hex
            self.operations[jid] = operation
            self.states[jid] = {'id': jid, 'name': name, 'state': 'queued', 'stage': '', 'total': 0, 'done': 0,
                                'bytes': 0, 'error_count': 0, 'params': params or {}}
            self._schedule()
            return dict(self.states[jid])

    def _schedule(self):
        if not self.worker_queued:
            self.worker_queued = True
            self.executor.submit(self._drain)

    def _drain(self):
        while True:
            with self.lock:
                job = max((state for state in self.states.values() if state['state'] == 'queued'),
                          key=lambda state: (state.get('priority', 0), state.get('resume_after_priority', False)), default=None)
                if job is None:
                    self.worker_queued = False
                    return
                job.pop('resume_after_priority', None)
                job.update(state='running', stage='', found=0, done=0, total=0, bytes=0,
                           downloaded=0, processed_bytes=0, speed=0, priority=0, error_count=0, message='')
                operation = self.operations[job['id']]

            def progress(**values):
                with self.lock:
                    job.update(values)
                    if job['state'] in ('pausing', 'cancelling'):
                        raise DownloadInterrupted

            try:
                payload = operation(progress) or {}
                outcome = 'partial' if payload.get('error_count') else 'done'
            except DownloadInterrupted:
                payload, outcome = {}, 'failed'
            except Exception as error:
                payload, outcome = {'message': f'{type(error).__name__} · {error}'}, 'failed'
            with self.lock:
                if job['state'] in ('pausing', 'cancelling') and outcome not in ('done', 'partial'):
                    if job['state'] == 'pausing' and job.pop('yield_to_priority', False):
                        job.update(state='queued', resume_after_priority=True)
                    else:
                        job.pop('yield_to_priority', None)
                        job['state'] = 'paused' if job['state'] == 'pausing' else 'cancelled'
                else:
                    job.pop('yield_to_priority', None)
                    job.update(state=outcome, speed=0, **payload)
                if job['state'] in ('done', 'cancelled'):
                    self.operations.pop(job['id'], None)

    def control_download(self, jid, action, profile):
        with self.lock:
            job = self.states.get(jid)
            if not job or job['name'] != '下载原始数据':
                raise ValueError('找不到下载任务')
            state = job['state']
            if action == 'priority' and state == 'queued':
                job['priority'] = max((item.get('priority', 0) for item in self.states.values()), default=0) + 1
                for running in self.states.values():
                    if running['state'] == 'running' and running['name'] == '下载原始数据':
                        running.update(state='pausing', yield_to_priority=True)
                        break
            elif action == 'pause' and state in ('queued', 'running'):
                job['state'] = 'paused' if state == 'queued' else 'pausing'
            elif action == 'cancel' and state in ('queued', 'running', 'pausing', 'paused', 'partial', 'failed'):
                job['state'] = 'cancelling' if state in ('running', 'pausing') else 'cancelled'
                if job['state'] == 'cancelled':
                    self.operations.pop(jid, None)
            elif action == 'resume' and state in ('paused', 'partial', 'failed'):
                if job['params'].get('profile') != profile:
                    raise ValueError('请切回此下载任务的机器人连接，再继续下载')
                job['state'] = 'queued'
                self.states[jid] = self.states.pop(jid)
                self._schedule()
            else:
                raise ValueError('任务状态已变化，请查看最新进度')
            return dict(job)

    def busy(self):
        with self.lock:
            return any(job['state'] in self.ACTIVE for job in self.states.values())

    def list(self):
        with self.lock:
            return [dict(job) for job in self.states.values()]

    def get(self, jid):
        with self.lock:
            state = self.states.get(jid)
            return dict(state) if state else None

    def latest(self):
        with self.lock:
            return dict(self.states[next(reversed(self.states))]) if self.states else None

    def shutdown(self):
        with self.lock:
            for job in self.states.values():
                if job['state'] == 'queued':
                    job['state'] = 'cancelled'
                if job['state'] in ('running', 'pausing') and job['name'] == '下载原始数据':
                    job['state'] = 'cancelling'
        self.executor.shutdown(wait=True, cancel_futures=True)


def save_image(store, record_id, content, label, kind, remote_key=None):
    if not content or len(content) > 15_000_000:
        raise ValueError('每张图片大小须在 15 MB 以内')
    try:
        with Image.open(io.BytesIO(content)) as source:
            extensions = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp'}
            extension = extensions.get(source.format)
            if not extension or source.width * source.height > 24_000_000:
                raise ValueError('请使用尺寸合理的 JPG、PNG 或 WebP 图片')
            source.verify()
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as error:
        raise ValueError('图片损坏或格式不支持') from error
    if kind == '现场' and remote_key is None:
        fingerprint = hashlib.sha256(label.encode('utf-8') + b'\0' + content).hexdigest()
        remote_key = '现场:' + fingerprint
    with store.connect(write=True) as conn:
        if not conn.execute('SELECT 1 FROM records WHERE id=?', (record_id,)).fetchone():
            raise ValueError('请先保存测试记录')
        if remote_key:
            existing = conn.execute('SELECT id FROM evidence WHERE record_id=? AND remote_key=?',
                                    (record_id, remote_key)).fetchone()
            if existing:
                return existing['id']
        filename = f'{uuid4().hex}.{extension}'
        path = store.images / filename
        path.write_bytes(content)
        try:
            return conn.execute('INSERT INTO evidence(record_id,label,file,kind,remote_key) VALUES (?,?,?,?,?)',
                                (record_id, label[:150], filename, kind, remote_key)).lastrowid
        except Exception:
            path.unlink(missing_ok=True)
            raise


def photo_candidates(node):
    if isinstance(node, list):
        for value in node:
            yield from photo_candidates(value)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key == 'raw_inputs' and isinstance(value, list):
                for frame in value:
                    if isinstance(frame, dict) and frame.get('camera') == 'head' and frame.get('directory'):
                        yield frame['directory']
            else:
                yield from photo_candidates(value)


def fetch_photos(source, store, row):
    base = (row['day'], row['source'])
    doc = json.loads(read_limited(source, (*base, 'task.json'), 8_000_000))
    count = 0
    for stage, label in (('pick', '抓取照片'), ('place', '放置感知照片')):
        folders = []
        for raw_path in photo_candidates(doc.get(stage, {})):
            path = PurePosixPath(raw_path)
            if path.is_absolute():
                try:
                    path = path.relative_to(PurePosixPath(source.root if isinstance(source, SftpSource) else ROBOT_ROOT, *base))
                except ValueError:
                    continue
            if path.parts[:2] == ('raw', stage) and all(x not in ('..', '.') for x in path.parts):
                folders.append(path)
        stage_count = 0
        for candidate in sorted(set(folders)):
            parts = (*base, *candidate.parts, 'color.jpg')
            try:
                data = read_limited(source, parts, 10_000_000)
                save_image(store, row['id'], data, label, stage, candidate.as_posix())
                count += 1
                stage_count += 1
            except (OSError, ValueError):
                continue
            if stage_count >= 2:
                break
    return count


def photo_color_hint(store, row):
    labels = {'pick': '抓取照片', 'place': '放置感知照片'}
    readable = 0
    guesses = {}
    for kind, label in labels.items():
        frames = [item for item in row['evidence'] if item['kind'] == kind]
        scores = []
        for frame in frames:
            try:
                with Image.open(store.images / frame['file']) as image:
                    image = ImageOps.exif_transpose(image).convert('RGB')
                    w, h = image.size
                    sample = image.crop((int(w*.35), int(h*.30), int(w*.65), int(h*.70))).resize((64, 64)).convert('HSV')
                    pixels = sample.get_flattened_data() if hasattr(sample, 'get_flattened_data') else sample.getdata()
                    counts = Counter()
                    for hue, saturation, value in pixels:
                        if 24 <= hue <= 49 and saturation >= 51 and value >= 39:
                            counts['黄色'] += 1
                        elif 135 <= hue <= 177 and saturation >= 100 and value >= 54:
                            counts['蓝色'] += 1
                    scores.append(counts)
            except (OSError, ValueError):
                continue
            if len(scores) == 2:
                break
        readable = max(readable, len(scores))
        if len(scores) != 2:
            continue
        # Place frames can contain blue fixtures or the box underneath.
        allowed = ('黄色', '蓝色') if kind == 'pick' else ('黄色',)
        for color in allowed:
            if all(score[color] >= 0.85 * 64 * 64 for score in scores):
                guesses[kind] = (color, label)
    if len({color for color, _ in guesses.values()}) > 1:
        return {'message':'抓取和放置照片的颜色提示不一致，请人工确认。'}
    if guesses:
        color, label = next(iter(guesses.values()))
        return {'color':color, 'message':f'两张{label}中心颜色一致，请确认当前搬运箱体。'}
    if readable == 2:
        return {'message':'照片已读取，无法可靠判断箱色，请人工选择。'}
    if any(item['kind'] in labels for item in row['evidence']):
        return {'message':'同一阶段暂无两张可读照片，暂不提示箱色。'}
    return {}


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            out.write(data)
        except Exception:
            out.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def inside(root, pieces):
    root = disk_path(root)
    path = root.joinpath(*(component(p) for p in pieces))
    if not disk_path(path.resolve()).is_relative_to(root) or any(p.is_symlink() or getattr(p, 'is_junction', lambda: False)()
                                                      for p in (path, *path.parents) if p != root and p.is_relative_to(root)):
        raise ValueError('目标路径含链接或超出下载目录')
    return path


def inventory(source, parent, files, problems, directories, progress):
    progress()
    try:
        entries = source.list(parent)
        directories.append(parent)
    except OSError as error:
        problems.append((parent, 0, '无法读取', str(error)))
        return
    used_names = Counter(x.name.casefold() for x in entries)
    for entry in sorted(entries, key=lambda x: x.name):
        progress()
        parts = (*parent, entry.name)
        try:
            component(entry.name)
            if used_names[entry.name.casefold()] > 1:
                raise ValueError('同目录中存在 Windows 下重名的文件')
        except ValueError as error:
            problems.append((parts, entry.size, '路径不支持', str(error)))
            continue
        if stat.S_ISDIR(entry.mode):
            inventory(source, parts, files, problems, directories, progress)
        elif stat.S_ISREG(entry.mode):
            files.append((parts, entry))
            progress(found=len(files))
        else:
            problems.append((parts, entry.size, '已跳过', '符号链接或非常规文件'))


def transfer(source, parts, entry, target, work, journal, progress, transferred):
    key = '/'.join(parts)
    tmp = inside(work, (hashlib.sha256(key.encode()).hexdigest() + '.part',))
    previous = journal.execute('SELECT size,mtime,done,local_time FROM files WHERE key=?', (key,)).fetchone()
    actual = source.attr(parts)
    if not stat.S_ISREG(actual.mode) or actual.signature != entry.signature:
        return '暂未复制', '文件正在写入或已变化', 0
    if previous and previous[:3] == (*entry.signature, 1) and target.is_file():
        snapshot = target.stat()
        if snapshot.st_size == entry.size and snapshot.st_mtime_ns == previous[3]:
            return '已校验，跳过', '', 0
    if not previous or previous[:3] != (*entry.signature, 0) or (tmp.exists() and tmp.stat().st_size > entry.size):
        tmp.unlink(missing_ok=True)
    journal.execute('INSERT OR REPLACE INTO files VALUES (?,?,?,?,NULL)', (key, *entry.signature, 0))
    journal.commit()
    offset = tmp.stat().st_size if tmp.is_file() else 0
    target.parent.mkdir(parents=True, exist_ok=True)
    downloaded = 0
    with source.open(parts) as read, tmp.open('ab') as out:
        read.seek(offset)
        if entry.size - offset > 32 * 1024 and isinstance(source, SftpSource):
            read.prefetch(file_size=entry.size, max_concurrent_requests=16)
        while offset + downloaded < entry.size:
            progress()
            data = read.read(min(512 * 1024, entry.size - offset - downloaded))
            if not data:
                break
            out.write(data)
            downloaded += len(data)
            progress(downloaded=transferred + downloaded)
    if source.attr(parts).signature != entry.signature:
        tmp.unlink(missing_ok=True)
        return '暂未复制', '文件传输期间发生变化', downloaded
    if tmp.stat().st_size != entry.size:
        return '未传完', '可重试补传', downloaded
    tmp.replace(target)
    journal.execute('UPDATE files SET done=1,local_time=? WHERE key=?', (target.stat().st_mtime_ns, key))
    journal.commit()
    return '已下载', '', downloaded


def archive_name(day, rows, query, namespace='', *, legacy_label=False):
    day = f'{day}_{namespace[:12]}' if namespace else day
    if rows is None:
        types = query.get('data_types')
        if types:
            suffix = hashlib.sha256(json.dumps(types, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()[:10]
            return f'execution_records_{day}_自选类型_{suffix}'
        return f'execution_records_{day}_全部'
    identity = json.dumps({'filters': query, 'selection': sorted((r['id'], r['source'] or '') for r in rows)},
                          ensure_ascii=False, sort_keys=True)
    label = {'放置失败':'放置失败','执行异常':'执行异常'}.get(query.get('mode'))
    if label and not legacy_label:
        label = outcome_label(label)
    if query.get('range') in ('时段全部','手动勾选'):
        label = query['range']
    suffix = hashlib.sha256(identity.encode()).hexdigest()[:12]
    return f'execution_records_{day}_{label or "筛选"}_{suffix}'


def download(source, store, day, target_parent, rows, all_rows, query, progress, namespace='', *, include_all_field_photos=False, evidence_paths=None, whole_paths=None, data_types=None):
    day_string(day)
    parent = Path(target_parent).expanduser()
    if not parent.is_absolute():
        raise ValueError('请填写绝对保存路径')
    parent = disk_path(parent)
    if isinstance(source, LocalSource) and disk_path(parent.resolve()).is_relative_to(source.root / day):
        raise ValueError('保存目录不能位于正在回放的日期目录内')
    parent.mkdir(parents=True, exist_ok=True)
    root = inside(parent.resolve(), (archive_name(day, rows, query, namespace),))
    if query.get('mode') == '放置失败' and not root.exists():
        legacy = inside(parent.resolve(), (archive_name(day, rows, query, namespace, legacy_label=True),))
        if (legacy / '.下载状态' / 'transfers.sqlite3').is_file():
            root = legacy
    root.mkdir(exist_ok=True)
    work = inside(root, ('.下载状态',))
    work.mkdir(exist_ok=True)
    journal_path = inside(work, ('transfers.sqlite3',))
    files, directories, problems = [], [], []
    progress(stage='计算文件数和大小', path=display_path(root), found=0)
    if evidence_paths is not None:
        selected = all_rows if rows is None else rows
        accepts = lambda path: data_types is None or bool(path) and path[0] in data_types
        targets = ([path for path in whole_paths if accepts(path)] if rows is None else
                   sorted({path for row in selected for path in evidence_paths.get(row['source'], ()) if accepts(path)}))
        for path in targets:
            try:
                if any(not stat.S_ISDIR(source.attr(path[:end]).mode) for end in range(1, len(path)+1)):
                    raise ValueError('感知记录不是普通目录')
                inventory(source, path, files, problems, directories, progress)
            except (OSError, ValueError) as error:
                problems.append((path, 0, '无法读取', str(error)))
    elif rows is None:
        if not stat.S_ISDIR(source.attr((day,)).mode):
            raise ValueError('所选远端日期不是普通目录')
        inventory(source, (day,), files, problems, directories, progress)
        selected = all_rows
    else:
        selected = rows
        for folder in sorted({row['source'] for row in rows if row['source']}):
            try:
                component(folder)
                if not stat.S_ISDIR(source.attr((day, folder)).mode):
                    raise ValueError('原始记录不是普通目录')
                inventory(source, (day, folder), files, problems, directories, progress)
            except (OSError, ValueError) as error:
                problems.append(((day, folder), 0, '无法读取', str(error)))
    for parts in directories:
        progress()
        try:
            inside(root, parts).mkdir(parents=True, exist_ok=True)
        except (OSError, ValueError) as error:
            problems.append((parts, 0, '无法创建目录', str(error)))
    total_bytes = sum(entry.size for _, entry in files)
    progress(stage='下载原始文件', total=len(files), bytes=total_bytes, error_count=len(problems))
    channels = [source]
    if isinstance(source, SftpSource) and source.auxiliary and len(files) >= 2:
        channels.append(source.auxiliary)
    transferred = 0
    errors = len(problems)
    processed_bytes = 0
    pending = iter(enumerate(files))
    results = {}
    inflight = [0] * len(channels)
    lock = Lock()
    sampled_at, sampled_bytes, speed = monotonic(), 0, 0.0

    with closing(sqlite3.connect(journal_path)) as journal:
        journal.execute('CREATE TABLE IF NOT EXISTS files(key TEXT PRIMARY KEY,size INT,mtime INT,done INT,local_time INT)')
        journal.commit()

    def publish():
        nonlocal sampled_at, sampled_bytes, speed
        current_bytes = transferred + sum(inflight)
        now = monotonic()
        if now - sampled_at >= 1:
            current_rate = max(0, current_bytes - sampled_bytes) / (now - sampled_at)
            speed = current_rate if not speed else speed * 0.65 + current_rate * 0.35
            sampled_at, sampled_bytes = now, current_bytes
        progress(done=len(results), downloaded=current_bytes, error_count=errors,
                 processed_bytes=min(total_bytes, processed_bytes + sum(inflight)), speed=round(speed))

    def copy_files(channel_index, channel):
        nonlocal transferred, errors, processed_bytes
        interrupted = 0
        def report_part(downloaded=None):
            with lock:
                if downloaded is not None:
                    inflight[channel_index] = downloaded
                publish()
        with closing(sqlite3.connect(journal_path, timeout=15)) as journal:
            while True:
                with lock:
                    publish()
                    item = next(pending, None) if interrupted < 3 else None
                if item is None:
                    return
                index, (parts, entry) = item
                try:
                    status, message, amount = transfer(channel, parts, entry, inside(root, parts), work, journal, report_part, 0)
                    interrupted = 0
                except (ConnectionError, TimeoutError, paramiko.SSHException, EOFError) as error:
                    interrupted += 1
                    status, message, amount = '下载失败', str(error), 0
                except (OSError, ValueError) as error:
                    status, message, amount = '下载失败', str(error), 0
                with lock:
                    transferred += max(amount, inflight[channel_index])
                    inflight[channel_index] = 0
                    if status in ('已下载', '已校验，跳过'):
                        processed_bytes += entry.size
                    else:
                        errors += 1
                    results[index] = (parts, entry.size, status, message)
                    publish()

    if len(channels) == 1:
        copy_files(0, channels[0])
    else:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix='sftp') as pool:
            workers = [pool.submit(copy_files, index, channel) for index, channel in enumerate(channels)]
            for worker in workers:
                worker.result()
    for index, (parts, entry) in pending:
        results[index] = (parts, entry.size, '等待补传', '连接已连续出错，重试后继续')
        errors += 1
    publish()
    file_results = [results[index] for index in range(len(files))]
    file_results.extend(problems)
    known = defaultdict(list)

    def evidence_depth(parts):
        return 2 if parts and parts[0] == 'wrist_ibvs' else 3

    for parts, _, status, _ in file_results:
        depth = evidence_depth(parts) if evidence_paths is not None else 2
        if len(parts) >= depth:
            known['/'.join(parts[:depth]) if evidence_paths is not None else parts[1]].append(status)
    for parts in directories:
        depth = evidence_depth(parts) if evidence_paths is not None else 2
        if len(parts) == depth:
            known.setdefault('/'.join(parts) if evidence_paths is not None else parts[1], [])
    linked = set()
    manifest = []
    for row in selected:
        progress()
        source_name = row['source']
        states = known.get(source_name)
        status = '缺少机器人原始目录' if not source_name else '未找到原始目录'
        if states is not None:
            status = '有未完成项' if set(states) - {'已下载', '已校验，跳过'} else '已保存'
        source_path = f'{day}/{source_name}' if source_name else ''
        if evidence_paths is None:
            if source_name:
                linked.add(source_name)
        else:
            all_paths = list(evidence_paths.get(source_name, ()))
            paths = [path for path in all_paths if data_types is None or path and path[0] in data_types]
            linked.update('/'.join(path) for path in paths)
            source_path = '；'.join('/'.join(path) for path in paths)
            if source_name:
                status = ('无所选类型' if all_paths and not paths else '未关联感知目录' if not all_paths
                          else '已保存' if all('/'.join(path) in known and not set(known['/'.join(path)]) - {'已下载', '已校验，跳过'} for path in paths)
                          else '有未完成项')
        record = [row['seq'], row['task_number'], row['occurred'], outcome_label(row['outcome']), row['issue'], source_name or '', source_path]
        if include_all_field_photos or not source_name or rows is not None:
            for evidence in row['evidence']:
                if evidence['kind'] == '现场':
                    progress()
                    try:
                        time_label = row['occurred'][11:19].replace(':', '-')
                        suffix = Path(evidence['file']).suffix
                        name = f"第{row['seq']:04}条_{time_label}_照片{evidence['id']}{suffix}"
                        dest = inside(root, ('现场附件', name))
                        dest.parent.mkdir(exist_ok=True)
                        shutil.copyfile(store.images / evidence['file'], dest)
                        manifest.append([*record, '附现场照片', evidence['label'], f'现场附件/{dest.name}'])
                    except (OSError, ValueError) as error:
                        file_results.append((('现场附件', evidence['file']), 0, '复制失败', str(error)))
                        errors += 1
        manifest.append([*record, status, '', ''])
    if rows is None:
        for unlinked in sorted(set(known) - linked):
            status = '有未完成项' if set(known[unlinked]) - {'已下载', '已校验，跳过'} else '已保存'
            manifest.append(['', '', '', '未关联现场记录', '', unlinked,
                             unlinked if evidence_paths is not None else f'{day}/{unlinked}', status, '', ''])
    progress(stage='保存下载清单')
    manifests = (
        ('记录清单.csv', csv_data(('测试序号', '任务序号', '时间', '现场结果', '失败原因／异常类型', '源目录',
                              '机器人原始目录（相对路径）', '下载状态', '照片原名／说明', '现场附件'), manifest)),
        ('文件清单.csv', csv_data(('相对路径', '字节', '状态', '说明'),
                              (('/'.join(parts), size, status, info) for parts, size, status, info in file_results))),
    )
    manifest_names = []
    replacements = []
    for name, data in manifests:
        path = root / name
        try:
            atomic_write(path, data)
        except PermissionError:
            if not path.is_file():
                raise
            alternate = f'{path.stem}_新版_{uuid4().hex[:8]}{path.suffix}'
            atomic_write(root / alternate, data)
            replacements.append(f'{name}无法覆盖，已另存为 {alternate}')
            name = alternate
        manifest_names.append(name)
    members = [('/'.join(parts)) for parts, _, status, _ in file_results if status in ('已下载', '已校验，跳过')]
    members.extend(manifest_names)
    members.extend(m[-1] for m in manifest if m[-1])
    atomic_write(work / 'members.json', json.dumps({'files': members, 'directories': ['/'.join(p) for p in directories]},
                                                   ensure_ascii=False).encode())
    waiting = sum(row['outcome'] == '待确认' and not row.get('excluded') for row in all_rows)
    missing = sum(not row['source'] for row in selected) if rows is not None else 0
    if evidence_paths is not None:
        unassociated = sum(bool(row['source']) and not evidence_paths.get(row['source']) for row in selected)
        if unassociated:
            replacements.insert(0, f'{unassociated} 条作业未关联感知目录，已列入清单')
    return {'stage': '下载清单已保存', 'path': display_path(root), 'done': len(files), 'error_count': errors,
            'downloaded': transferred, 'reused': sum(r[2] == '已校验，跳过' for r in file_results),
            'message': ' · '.join([f'当天待确认 {waiting} 条 · 筛选结果中无源目录 {missing} 条 · 文件问题 {errors} 项',
                                   *replacements])}


def zip_download(path, progress):
    root = disk_path(disk_path(path).resolve(strict=True))
    members = json.loads((root / '.下载状态' / 'members.json').read_text(encoding='utf-8'))
    archive = root.with_suffix('.zip')
    with tempfile.NamedTemporaryFile(dir=archive.parent, suffix='.part', delete=False) as file:
        temp = Path(file.name)
    progress(stage='正在打包 ZIP', total=len(members['files']), done=0)
    try:
        with zipfile.ZipFile(temp, 'w', zipfile.ZIP_DEFLATED, compresslevel=2) as z:
            for dirname in members['directories']:
                progress()
                if inside(root, dirname.split('/')).is_dir():
                    z.mkdir(dirname)
            for index, filename in enumerate(members['files'], 1):
                # Write in chunks so pausing during a single big file is responsive.
                source = inside(root, filename.split('/'))
                info = zipfile.ZipInfo.from_file(source, filename)
                info.compress_type = z.compression
                info.compress_level = z.compresslevel
                with source.open('rb') as reader, z.open(info, 'w', force_zip64=info.file_size > (2 << 30)) as writer:
                    while chunk := reader.read(1024 * 1024):
                        progress()
                        writer.write(chunk)
                progress(done=index)
        temp.replace(archive)
    finally:
        temp.unlink(missing_ok=True)
    return {'stage': '原始数据 ZIP 已保存', 'path': display_path(archive)}
