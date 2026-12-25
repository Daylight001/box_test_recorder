"""Private Ubuntu shared entry point. Never point it at a live single-user data directory."""
from __future__ import annotations

import argparse
import fcntl
import getpass
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
from collections import deque
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from threading import Event, Lock, RLock, Thread
from time import monotonic
from urllib.parse import quote, urlsplit
from uuid import uuid4

import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from app import Application, Content, SECURITY_HEADERS, STATIC, body_limit, default_data_dir
from model import RecordConflict, day_string
from robot_data import atomic_write
from shared_jobs import RawQueue
from shared_robot import PROFILE_ID, RobotApplication, RobotConnections

LOG = logging.getLogger('box-recorder')
COOKIE = '__Host-box_recorder'
ROBOT_COOKIE = '__Host-box_recorder_robot'
SESSION_SECONDS = 8 * 3600
ACCOUNT = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}')
HEX_JOB = r'[a-f0-9]{32}'
READ = {'/api/health', '/api/state', '/api/delivery-sources', '/api/delivery-preview', '/api/delivery-records',
        '/api/jobs', '/api/jobs/latest', '/export/materials', '/export/pdf', '/export/xlsx', '/export/csv', '/export/zip'}
WRITE = {'/api/save', '/api/link', '/api/lower-color', '/api/method-hints', '/api/period', '/api/photos', '/api/upload',
         '/api/scan', '/api/download-catalog', '/api/download', '/api/download-control', '/api/retry-download',
         '/api/import-delivery', '/api/robot-evidence-catalog', '/api/robot-evidence'}
PRIVATE_NETWORKS = tuple(ipaddress.IPv4Network(net) for net in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16'))
CONNECTION_WRITE = {'/api/server-connection/test','/api/server-connection/save'}


class RobotOperatorRequired(PermissionError):
    pass


class SourceChanged(Exception):
    pass


def private_ip(value):
    ip = ipaddress.IPv4Address(value)
    if not ip.is_loopback and not any(ip in net for net in PRIVATE_NETWORKS):
        raise ValueError('仅允许回环或 RFC1918 私网 IPv4')
    return ip


def private_subnet(value):
    network = ipaddress.IPv4Network(value)
    if not any(network.subnet_of(private) for private in PRIVATE_NETWORKS):
        raise ValueError('允许网段必须完全位于 RFC1918 私网 IPv4 范围内')
    return network


def password_hash(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=64*1024**2, dklen=32)


def read_accounts(path, allow_empty=False):
    if not path.exists() and allow_empty:
        return {}
    stats = path.stat()
    if not path.is_file() or stats.st_uid != os.geteuid() or stats.st_mode & 0o077:
        raise ValueError('账号文件须归服务用户所有，且仅该用户有权限（chmod 600）')
    users = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(users, dict) or not users or len(users) > 25:
        raise ValueError('账号文件应包含 1–25 个试点账号')
    for name, item in users.items():
        if not ACCOUNT.fullmatch(name) or not isinstance(item, dict) or not all(
                isinstance(item.get(key), str) and re.fullmatch(f'[0-9a-f]{{{length}}}', item[key])
                for key, length in (('salt', 32), ('scrypt', 64))):
            raise ValueError('账号文件无效，请用 set-password 生成')
    return users


class Sessions:
    def __init__(self, accounts):
        self.users = read_accounts(accounts)
        self.fake = {'salt':secrets.token_hex(16), 'scrypt':secrets.token_hex(32)}
        self.tokens = {}
        self.attempts = deque()
        self.lock = Lock()
        self.kdf = Lock()  # keep simultaneous scrypt memory use bounded

    @staticmethod
    def key(token):
        return hashlib.sha256(token.encode()).digest()

    def get(self, token):
        if not token or not re.fullmatch(r'[a-zA-Z0-9_-]{43}', token):
            return None
        key = self.key(token)
        with self.lock:
            data = self.tokens.get(key)
            if data and data[2] > monotonic():
                return data
            self.tokens.pop(key, None)
        return None

    def discard(self, token):
        if token:
            with self.lock:
                self.tokens.pop(self.key(token), None)

    def login(self, user, password):
        now = monotonic()
        with self.lock:
            while self.attempts and self.attempts[0] < now-60:
                self.attempts.popleft()
            if len(self.attempts) >= 18:
                return 429, None
            self.attempts.append(now)
        if (not isinstance(user, str) or not ACCOUNT.fullmatch(user) or not isinstance(password, str)
                or not 1 <= len(password.encode()) <= 512):
            return 401, None
        item = self.users.get(user, self.fake)
        with self.kdf:
            digest = password_hash(password, bytes.fromhex(item['salt']))
        if not hmac.compare_digest(digest, bytes.fromhex(item['scrypt'])) or user not in self.users:
            return 401, None
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.tokens = {key:value for key,value in self.tokens.items() if value[2] > now}
            if len(self.tokens) >= 256:
                self.tokens.pop(next(iter(self.tokens)))
            self.tokens[self.key(token)] = (user, secrets.token_urlsafe(32), now + SESSION_SECONDS)
        return 200, token


def error_response(message, status):
    return JSONResponse({'error': message}, status)


async def limited_body(request, limit):
    content_length = request.headers.get('content-length')
    if content_length is not None and not 0 < int(content_length) <= limit:
        return None
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            return None
        body.extend(chunk)
    return bytes(body) if body else None


def payload_object(body):
    value = json.loads(body)
    if not isinstance(value, dict):
        raise ValueError('请求必须是 JSON 对象')
    return value


class SharedService:
    def __init__(self, args):
        self.args = args
        self.netloc = urlsplit(args.origin).netloc
        self.clients = {private_ip(value) for value in args.allow_client}
        self.subnets = tuple(private_subnet(value) for value in args.allow_subnet)
        if ipaddress.IPv4Address(args.host).is_loopback:
            self.clients.add(ipaddress.IPv4Address('127.0.0.1'))
        self.sessions = Sessions(args.accounts)
        self.robots = None
        self.robot_operators = set()
        if args.robot_targets:
            self.robot_operators = set(args.robot_operator)
            if not self.robot_operators and len(self.sessions.users) == 1:
                self.robot_operators = set(self.sessions.users)
            if not self.robot_operators or not self.robot_operators <= self.sessions.users.keys():
                raise ValueError('真机服务器的多账号部署须配置有效的机器人操作员（--robot-operator）')
            self.robots = RobotConnections(args.data_dir.resolve(), args.robot_targets, args.robot_known_hosts,
                                           args.robot_key_file, loopback=ipaddress.IPv4Address(args.host).is_loopback)
        self.cookie = ROBOT_COOKIE if self.robots else COOKIE
        self.days = tuple(dict.fromkeys(day_string(day) for day in (args.day or ())))
        self.focus_day = ''
        self.mode_lock, self.probe_lock = RLock(), Lock()
        self.contexts = {}
        self.sync_status = {}
        self.stop = Event()
        self.wakeup = Event()

    def peer_allowed(self, request):
        if not request.client:
            return False
        value = request.client.host
        if self.args.trusted_proxy:
            if value != self.args.trusted_proxy or request.headers.getlist('x-forwarded-proto') != ['https']:
                return False
            chain = request.headers.getlist('x-forwarded-for')
            if len(chain) != 1:
                return False
            value = chain[0]
        try:
            ip = private_ip(value)
            if ip in self.clients or any(ip in network for network in self.subnets):
                return True
            if self.args.client_file:
                # One exact IPv4 per line. Changing the host-only file does not require restarting.
                text = self.args.client_file.read_text(encoding='utf-8')
                return ip in {private_ip(line.split('#', 1)[0].strip()) for line in text.splitlines()
                              if line.split('#', 1)[0].strip()}
        except (OSError, ValueError):
            return False
        return False

    @asynccontextmanager
    async def lifespan(self, _):
        sync = None
        try:
            if self.robots:
                for key in ('', *self.robots.profiles):
                    self.add_robot_context(key)
                self.app, self.raw = self.contexts[self.robots.active]
            else:
                self.app = Application(self.args.data_dir, self.args.replay_root)
                self.raw = self.make_queue(self.app, self.app.replay)
                self.contexts[''] = (self.app,self.raw)
            sync = Thread(target=self.poll, name='shared-source-sync')
            sync.start()
            yield
        finally:
            self.stop.set()
            self.wakeup.set()
            if sync:
                await run_in_threadpool(sync.join)
            for app, raw in self.contexts.values():
                await run_in_threadpool(app.sync.reset)
                if raw:
                    await run_in_threadpool(raw.shutdown)
                await run_in_threadpool(app.jobs.shutdown)

    def make_queue(self, app, source, profile=None):
        def download_options(reader, day, selected, data_types=None):
            return app.raw_download_options(reader, app.store, app.robot_endpoint(), None, day, selected, data_types)

        return RawQueue(app.store, source, max_job_mib=self.args.max_job_mib,
                        retention_days=self.args.retention_days, max_jobs=self.args.max_jobs,
                        profile=profile, download_options=download_options if profile else None)

    def add_robot_context(self, key):
        home = self.args.data_dir / 'robots' / key if key else self.args.data_dir / 'unconfigured'
        app = RobotApplication(home,self.robots,key)
        raw = self.make_queue(app, lambda: app.source(None,None), key) if key else None
        self.contexts[key] = (app,raw)

    def connection_request(self, path, query, body):
        if not self.robots:
            raise FileNotFoundError
        if not self.probe_lock.acquire(blocking=False):
            raise ValueError('已有机器人连接正在检查，请稍候')
        try:
            payload = payload_object(body)
            focus_day = day_string(payload['day']) if payload.get('day') else ''
            with self.mode_lock:
                self.require_profile(query)
                if path.endswith('/save') and ((self.raw and self.raw.busy()) or self.app.jobs.busy()):
                    raise ValueError('请等原始文件打包或读图结束后再切换机器人')
                key, binding = self.robots.candidate(payload)
            self.robots.test(binding, focus_day or date.today().isoformat())
            if path.endswith('/test'):
                return {'ok':True}
            with self.mode_lock:
                self.require_profile(query)
                if (self.raw and self.raw.busy()) or self.app.jobs.busy():
                    raise ValueError('请等原始文件打包或读图结束后再切换机器人')
                # Prepare a store before persisting the active selection; a failed setup must leave it unchanged.
                if not key:
                    key = uuid4().hex
                    self.add_robot_context(key)
                    try:
                        self.robots.save(key,binding)
                    except Exception:
                        app, raw = self.contexts.pop(key)
                        raw.shutdown()
                        app.jobs.shutdown()
                        raise
                else:
                    self.robots.save(key,binding)
                self.app,self.raw = self.contexts[key]
                self.app.reset_reader()
                self.sync_status.clear()
                self.focus_day = focus_day
                self.wakeup.set()
            return {'ok':True,'profile':key}
        finally:
            self.probe_lock.release()

    def require_profile(self, query):
        if self.robots and query.get('robot_profile') != self.robots.active:
            raise SourceChanged('机器人连接已切换，请刷新页面后再操作')

    def poll(self):
        previous = None
        try:
            while not self.stop.is_set():
                self.wakeup.clear()
                with self.mode_lock:
                    reader = self.app.sync if not self.robots or self.robots.active else None
                    days = tuple(dict.fromkeys((*self.days, self.focus_day or date.today().isoformat()))) if self.robots else self.days or (date.today().isoformat(),)
                if previous and previous is not reader:
                    previous.reset()
                previous = reader
                for day in days if reader else ():
                    if self.stop.is_set() or self.wakeup.is_set():
                        break
                    try:
                        info = reader.refresh(day, manual=True)
                        status = {'ok':info['ok'], 'count':info.get('found', 0)}
                        if not info['ok'] and self.robots:
                            status['message'] = '请由操作员测试机器人连接并核对读取权限'
                    except Exception:
                        LOG.exception('Shared source sync failed')
                        status = {'ok':False,'count':0}
                    with self.mode_lock:
                        if self.app.sync is reader:
                            prior = self.sync_status.get(day, {})
                            status['last_success'] = info.get('checked_at') if status['ok'] else prior.get('last_success')
                            self.sync_status[day] = status
                self.wakeup.wait(self.args.sync_seconds)
        finally:
            if previous:
                previous.reset()

    def jobs(self, user):
        return [*(self.raw.list(user) if self.raw else []),
                *(self.public_job(job) for job in self.app.jobs.list() if job['params'].get('owner') == user)]

    def public_job(self, job):
        return {**job,'params':{**job['params'],'profile':self.robots.active}} if self.robots else job

    def read(self, path, query, user, csrf):
        with self.mode_lock:
            if path not in ('/', '/app.js','/style.css','/api/state','/api/health'):
                self.require_profile(query)
            return self.read_current(path,query,user,csrf)

    def read_current(self, path, query, user, csrf):
        if path == '/api/jobs':
            return {'jobs': self.jobs(user)}
        if path == '/api/jobs/latest':
            owned = self.jobs(user)
            return {'job': owned[-1] if owned else None}
        if re.fullmatch('/api/job/' + HEX_JOB, path):
            jid = path.rsplit('/', 1)[-1]
            job = self.app.jobs.get(jid)
            if job and job['params'].get('owner') == user:
                return self.public_job(job)
            if not self.raw:
                raise FileNotFoundError
            return self.raw.get(user, jid)
        if (path in READ or path in ('/', '/app.js', '/style.css', '/robot-image')
                or re.fullmatch(r'/(?:image/|api/record/)[0-9]{1,18}', path)):
            result = self.app.read(path, query, csrf, shared=True)
            if path == '/api/state':
                result.pop('directory', None)
                if self.robots:
                    connection = self.robots.public()
                    result.update(user=user,server_robot=True,connection=connection,profile=self.robots.active,
                                  can_manage_robot=user in self.robot_operators,
                                  robot=f'机器人 {connection["host"]}:{connection["port"]}' if connection['selected'] else '未配置机器人 SSH 连接',
                                  sync=self.sync_status.get(result['day']))
                else:
                    result.pop('connection', None)
                    result.update(user=user, robot='管理员配置的合成回放', sync=self.sync_status.get(result['day']))
            return result
        raise FileNotFoundError

    def write(self, path, query, body, user):
        if path in CONNECTION_WRITE:
            if user not in self.robot_operators:
                raise RobotOperatorRequired('只有指定的机器人操作员可以配置或切换机器人')
            return self.connection_request(path,query,body)
        with self.mode_lock:
            self.require_profile(query)
            if self.robots and not self.robots.active:
                raise ValueError('请先在右上角设置机器人连接')
            return self.write_current(path,query,body,user)

    def write_current(self, path, query, body, user):
        if path in ('/api/download', '/api/download-control', '/api/retry-download', '/api/scan'):
            payload = payload_object(body)
            if path == '/api/scan':
                day = day_string(payload['day'])
                if self.robots:
                    self.focus_day = day
                    self.wakeup.set()
                    return {'ok':True, 'message':'已请求服务器同步，状态将在页面更新'}
                status = self.sync_status.get(day)
                if status is None:
                    return {'ok':False, 'message':'服务器未同步此日期或正在初始化'}
                return {**status, 'message':'服务器集中同步；页面显示已入库记录'}
            if path == '/api/download':
                if 'destination' in payload:
                    raise ValueError('共享模式不接收客户端保存目录，请由浏览器保存 ZIP')
                day = day_string(payload['day'])
                params, selected, rows = self.app.download_selection(day, payload)
                return self.raw.submit(user, params, selected, rows)
            return self.raw.control(user, payload.get('job', ''), 'resume' if path == '/api/retry-download' else payload.get('action'))
        if not self.robots:
            return self.app.write(path, query, body, actor=user)
        # The outer guard uses a stable robot ID, not the standalone endpoint hash.
        if path == '/api/import-delivery':
            return self.app.write(path,query,body,actor=user)
        if path == '/api/upload':
            return self.app.write(path,{k:v for k,v in query.items() if k!='profile'},body,actor=user)
        payload = payload_object(body)
        payload.pop('profile',None)
        result = self.app.post(path,payload,actor=user)
        if path in ('/api/download-catalog', '/api/robot-evidence-catalog'):
            result['profile'] = self.robots.active
        return result

    def archive_file(self, user, profile, jid, digest):
        with self.mode_lock:
            context = self.contexts.get(profile)
            if not context or not context[1]:
                raise FileNotFoundError
            return context[1].file(user,jid,digest)

    async def dispatch(self, request):
        path = request.scope['path']
        if request.headers.getlist('host') != [self.netloc] or not self.peer_allowed(request):
            return error_response('仅允许指定试点设备和站点地址访问', 403)
        token = request.cookies.get(self.cookie)
        session = self.sessions.get(token)
        try:
            if request.method == 'POST':
                if request.headers.getlist('origin') != [self.args.origin]:
                    return error_response('请求来源无效', 403)
                if path == '/api/login':
                    body = await limited_body(request, 2048)
                    if body is None:
                        return error_response('登录请求不符合大小限制', 413)
                    payload = payload_object(body)
                    code, new = await run_in_threadpool(self.sessions.login, payload.get('username'), payload.get('password'))
                    if not new:
                        return error_response('登录尝试过多，请稍候重试' if code == 429 else '账号或密码不正确', code)
                    self.sessions.discard(token)
                    response = JSONResponse({'ok': True})
                    response.set_cookie(self.cookie, new, max_age=SESSION_SECONDS, path='/', httponly=True, secure=True, samesite='strict')
                    return response
            if request.method in ('GET', 'HEAD'):
                if path == '/login.js' or path == '/style.css':
                    mime = 'text/javascript' if path.endswith('.js') else 'text/css'
                    return Response((STATIC / path[1:]).read_bytes(), media_type=mime)
                if path == '/' and not session:
                    return Response((STATIC / 'login.html').read_bytes(), media_type='text/html')
            if not session:
                return error_response('请先登录', 401)
            user, csrf, _ = session
            query = dict(request.query_params)
            if request.method == 'POST':
                provided = request.headers.getlist('x-recorder-token')
                if len(provided) != 1 or not provided[0].isascii() or not hmac.compare_digest(provided[0], csrf):
                    return error_response('请求校验失败，请刷新后再试', 403)
                if path == '/api/logout':
                    self.sessions.discard(token)
                    result = JSONResponse({'ok': True})
                    result.delete_cookie(self.cookie, path='/', httponly=True, secure=True, samesite='strict')
                    return result
                if path not in WRITE and (path not in CONNECTION_WRITE or not self.robots):
                    raise FileNotFoundError
                body = await limited_body(request, 4096 if path in CONNECTION_WRITE else body_limit(path))
                if body is None:
                    return error_response('请求超出大小限制或内容为空', 413)
                return JSONResponse(await run_in_threadpool(self.write, path, query, body, user))
            match = re.fullmatch(f'/raw/(?:(?P<profile>{PROFILE_ID})/)?(?P<job>{HEX_JOB})/(?P<digest>[a-f0-9]{{64}})', path)
            if match:
                file, archive = await run_in_threadpool(self.archive_file, user, match['profile'] or '', match['job'], match['digest'])
                # A normal browser resume uses one byte range. Limit multipart overhead.
                ranges = request.headers.getlist('range')
                if len(ranges) > 1 or (ranges and (',' in ranges[0] or len(ranges[0]) > 128)):
                    return Response(status_code=416, headers={'Content-Range': f'bytes */{archive["size"]}'})
                return FileResponse(file, media_type='application/zip', filename=archive['filename'],
                                    headers={'ETag': f'"{archive["sha256"]}"', 'X-Archive-SHA256':archive['sha256']})
            result = await run_in_threadpool(self.read, path, query, user, csrf)
            if isinstance(result, Content):
                headers = {'Content-Disposition': f"attachment; filename*=UTF-8''{quote(result.filename)}"} if result.filename else {}
                return Response(result.data, media_type=result.mime, headers=headers)
            return JSONResponse(result)
        except (RecordConflict, SourceChanged) as error:
            return error_response(str(error), 409)
        except RobotOperatorRequired as error:
            return error_response(str(error), 403)
        except FileNotFoundError:
            return error_response('未找到资源', 404)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
            # Do not expose internal paths or the value of malformed fields to clients.
            if isinstance(error, (KeyError, TypeError, AttributeError, OverflowError, json.JSONDecodeError, UnicodeError)):
                return error_response('请求参数无效', 400)
            message = str(error)
            return error_response(message if re.match(r'[\u4e00-\u9fff]', message) and not any(c in message for c in ('/','\\'))
                                  else '请求参数无效', 400)
        except Exception:
            LOG.exception('Shared request failed')
            return error_response('服务处理失败；请联系管理员查看日志', 500)


class ResponseHeaders:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def secured(message):
            if message['type'] == 'http.response.start':
                headers = MutableHeaders(scope=message)
                headers.update(SECURITY_HEADERS)
            await send(message)
        await self.app(scope, receive, secured)


def parser():
    cli = argparse.ArgumentParser(description='机器人搬箱测试台 · Ubuntu 局域网共享服务')
    parts = cli.add_subparsers(dest='command', required=True)
    pw = parts.add_parser('set-password', help='在本机新增或更新一个试点账号（重启后用新密码）')
    pw.add_argument('--accounts', type=Path, required=True)
    pw.add_argument('username')
    serve = parts.add_parser('serve')
    serve.add_argument('--data-dir', type=Path, required=True)
    source = serve.add_mutually_exclusive_group(required=True)
    source.add_argument('--replay-root', type=Path)
    source.add_argument('--robot-targets', type=Path, help='每行一个已获准的私网 IPv4:端口')
    serve.add_argument('--robot-known-hosts', type=Path, help='预先核对的机器人 SSH 主机密钥文件')
    serve.add_argument('--robot-operator', action='append', default=[], help='有权配置和切换机器人的网页登录账号，可重复指定')
    serve.add_argument('--robot-key-file', type=Path, help='服务用户的机器人专用 SSH 私钥（可选）')
    serve.add_argument('--accounts', type=Path, required=True)
    serve.add_argument('--day', action='append', help='服务器同步日期；可重复，默认仅今天')
    serve.add_argument('--sync-seconds', type=int, default=3, choices=range(1, 61), metavar='1–60')
    serve.add_argument('--host', default='127.0.0.1')
    serve.add_argument('--port', type=int, default=18443)
    serve.add_argument('--origin', required=True, help='客户端地址（HTTPS，结尾无斜杠）')
    serve.add_argument('--allow-client', action='append', default=[], metavar='IPv4')
    serve.add_argument('--allow-subnet', action='append', default=[], metavar='RFC1918-CIDR',
                       help='可选：允许一个私网网段打开登录页；不跳过登录')
    serve.add_argument('--client-file', type=Path, help='每行一个允许访问的私网 IPv4；修改实时生效')
    serve.add_argument('--tls-cert', type=Path)
    serve.add_argument('--tls-key', type=Path)
    serve.add_argument('--trusted-proxy', choices=['127.0.0.1'], help='仅支持同机反代；必须覆盖转发头')
    serve.add_argument('--max-job-mib', type=int, default=1024)
    serve.add_argument('--max-jobs', type=int, default=25)
    serve.add_argument('--retention-days', type=int, default=7)
    serve.add_argument('--adopt-existing-copy', action='store_true', help='首次启动确认数据目录里的旧台账是离线副本')
    return cli


def main():
    os.umask(0o077)
    cli = parser()
    args = cli.parse_args()
    try:
        if args.command == 'set-password':
            if not ACCOUNT.fullmatch(args.username):
                raise ValueError('账号用 1–32 个字母、数字、下划线或连字符，且以字母或数字开头')
            users = read_accounts(args.accounts, allow_empty=True)
            if args.username not in users and len(users) == 25:
                raise ValueError('试点最多 25 个账号')
            pw = getpass.getpass('输入密码（至少 12 个字符）：')
            if len(pw) < 12 or len(pw.encode()) > 512 or pw != getpass.getpass('重复密码：'):
                raise ValueError('密码不符合长度要求或两次输入不同')
            salt = secrets.token_bytes(16)
            users[args.username] = {'salt':salt.hex(), 'scrypt':password_hash(pw, salt).hex()}
            args.accounts.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(args.accounts, json.dumps(users, indent=2).encode())
            print('账号已写入本地文件；重启共享服务使改动生效。')
            return
        host = private_ip(args.host)
        parsed = urlsplit(args.origin)
        if (parsed.scheme != 'https' or not parsed.hostname or not re.fullmatch(r'[a-z0-9][a-z0-9.:-]*', parsed.netloc)
                or args.origin != f'https://{parsed.netloc}' or parsed.port == 0):
            raise ValueError('请输入规范的 HTTPS origin，不含用户、路径、查询或结尾斜杠')
        if not 1 <= args.port <= 65535 or min(args.max_job_mib, args.max_jobs, args.retention_days) < 1:
            raise ValueError('端口和容量／保留配置无效')
        if not host.is_loopback and not (args.allow_client or args.client_file or args.allow_subnet):
            raise ValueError('局域网监听须显式配置允许的客户端 IP 或私有网段')
        if args.trusted_proxy:
            if str(host) != '127.0.0.1' or args.tls_key or args.tls_cert:
                raise ValueError('反代模式只允许 127.0.0.1 后端，不应再传直接 TLS 选项')
        elif not (args.tls_cert and args.tls_key):
            raise ValueError('共享服务仅支持 HTTPS，请配置 TLS 证书和私钥或同机反代')
        if args.robot_targets and not args.robot_known_hosts or args.replay_root and (args.robot_known_hosts or args.robot_key_file):
            raise ValueError('机器人连接模式须显式配置主机密钥文件；回放模式不使用机器人凭据')
        home = args.data_dir.resolve()
        root = args.replay_root.resolve() if args.replay_root else None
        default_home = default_data_dir().resolve()
        if (home.is_relative_to(default_home) or default_home.is_relative_to(home)
                or root and (not root.is_dir() or home.is_relative_to(root) or root.is_relative_to(home))):
            raise ValueError('回放源必须存在；共享数据目录须独立于回放源及单机默认目录')
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        if home.stat().st_uid != os.geteuid() or home.stat().st_mode & 0o077:
            raise ValueError('共享数据目录须归服务用户所有，且仅该用户有权限（chmod 700）')
        service = SharedService(args)
        with (home / '.lan-recorder.lock').open('a') as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ValueError('此共享数据目录已有服务在运行') from error
            marker = home / '.lan-recorder'
            mode = 'robot' if args.robot_targets else 'replay'
            recorded = marker.read_text().strip() if marker.exists() else ''
            if recorded and recorded != mode or mode == 'robot' and (home/'records.sqlite3').exists():
                raise ValueError('真机和合成回放必须使用独立数据目录')
            if (home/'records.sqlite3').exists() and not marker.exists() and not args.adopt_existing_copy:
                raise ValueError('检测到旧台账，复制到独立目录后使用 --adopt-existing-copy 明确接管副本')
            if recorded != mode:
                atomic_write(marker, (mode+'\n').encode())
            web = Starlette(routes=[Route('/{path:path}', service.dispatch, methods=['GET','HEAD','POST'])],
                            lifespan=service.lifespan)
            print(f'共享{ "机器人" if args.robot_targets else "回放" } {args.origin}/ · 集中同步 {", ".join(service.days) or "当天"}', flush=True)
            uvicorn.run(ResponseHeaders(web), host=args.host, port=args.port, access_log=False, server_header=False,
                        proxy_headers=False, ws='none', timeout_keep_alive=5, limit_concurrency=32,
                        ssl_certfile=str(args.tls_cert) if args.tls_cert else None,
                        ssl_keyfile=str(args.tls_key) if args.tls_key else None)
    except (ValueError, OSError) as error:
        cli.exit(2, f'{error}\n')


if __name__ == '__main__':
    main()
