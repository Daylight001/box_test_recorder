"""Operator-managed connections for the shared server; standalone settings are unchanged."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from uuid import uuid4

import paramiko

from app import Application
from connections import Endpoint
from model import Store
from robot_data import RecordSync, SftpSource, atomic_write

PROFILE_ID = r'[a-f0-9]{32}'
MAX_ROBOTS = 16
PRIVATE = tuple(ipaddress.IPv4Network(n) for n in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16'))


def robot_address(host, loopback=False):
    try:
        ip = ipaddress.IPv4Address(host)
    except ValueError:
        raise ValueError('请输入获准的机器人私网 IPv4 地址，不使用主机名') from None
    if not ((loopback and ip.is_loopback) or any(ip in net for net in PRIVATE)):
        raise ValueError('机器人地址不在许可范围')
    return str(ip)


@dataclass(frozen=True)
class Binding:
    endpoint: Endpoint
    password: str = field(default='', repr=False)


class RobotConnections:
    def __init__(self, home, targets, known_hosts, key_file=None, *, loopback=False):
        self.path = home / 'server_robots.json'
        self.targets, self.known_hosts, self.key_file = targets, known_hosts, key_file
        self.loopback = loopback
        self.profiles, self.active = {}, ''
        self.allowed()
        self.trusted_file(known_hosts)
        if key_file:
            st = key_file.stat()
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
                raise ValueError('服务器 SSH 私钥必须属于服务用户且仅该用户可读')
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding='utf-8'))
            self.active = data['active']
            for key, endpoint in data['profiles'].items():
                if not re.fullmatch(PROFILE_ID, key):
                    raise ValueError('机器人连接档案无效')
                self.profiles[key] = Binding(self.endpoint(endpoint))
            if self.active not in self.profiles or len(self.profiles) > MAX_ROBOTS:
                raise ValueError('机器人连接档案无效')

    def allowed(self):
        self.trusted_file(self.targets)
        result = set()
        for line in self.targets.read_text(encoding='utf-8').splitlines():
            line = line.split('#', 1)[0].strip()
            if not line:
                continue
            host, sep, port = line.partition(':')
            if not sep or not port.isascii() or not port.isdecimal() or not 1 <= int(port) <= 65535:
                raise ValueError('机器人白名单每行必须是私网 IPv4 地址和 SSH 端口')
            result.add((robot_address(host, self.loopback), int(port)))
        return result

    @staticmethod
    def trusted_file(path):
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid not in (0,os.geteuid()) or st.st_mode & 0o022:
            raise ValueError('机器人白名单及主机密钥文件须属于服务用户或 root，并禁止其他用户写入')

    def endpoint(self, payload):
        return Endpoint.parse({**payload, 'host':robot_address(payload['host'], self.loopback), 'scan_mode':'sftp'})

    def candidate(self, payload):
        endpoint = self.endpoint(payload)
        key = payload.get('target_profile', '')
        if not isinstance(key, str) or key and key not in self.profiles:
            raise ValueError('连接档案已变化，请重新打开设置')
        if any(other != key and binding.endpoint.key == endpoint.key for other, binding in self.profiles.items()):
            raise ValueError('相同连接已保存，请从列表选择原档案')
        if not key and len(self.profiles) >= MAX_ROBOTS:
            raise ValueError('机器人连接档案数量已达上限')
        previous = self.profiles.get(key)
        password = payload.get('password', '')
        if not isinstance(password, str) or len(password.encode()) > 512:
            raise ValueError('SSH 密码格式无效')
        if not password and previous and previous.endpoint == endpoint:
            password = previous.password
        return key, Binding(endpoint, password)

    def save(self, key, binding):
        key = key or uuid4().hex
        profiles = {**self.profiles, key:binding}
        data = {'active':key,'profiles':{ident:asdict(entry.endpoint) for ident,entry in profiles.items()}}
        atomic_write(self.path, json.dumps(data, ensure_ascii=False, indent=2).encode())
        self.profiles, self.active = profiles, key
        return key

    def public(self):
        current = self.profiles.get(self.active)
        return {**(asdict(current.endpoint) if current else {'host':'','port':22,'user':'','root':'','scan_mode':'sftp'}),
                'selected':bool(current), 'warning':'', 'can_remember':False,
                'profiles':[{**asdict(entry.endpoint),'key':key} for key,entry in self.profiles.items()]}

    @contextmanager
    def connect(self, binding):
        endpoint = binding.endpoint
        with paramiko.SSHClient() as client:
            try:
                if (endpoint.host,endpoint.port) not in self.allowed():
                    raise ValueError('这个机器人地址和端口未获准，请在服务器上核对机器人白名单')
                self.trusted_file(self.known_hosts)
                client.load_host_keys(str(self.known_hosts))
                peer = endpoint.host if endpoint.port == 22 else f'[{endpoint.host}]:{endpoint.port}'
                if not client.get_host_keys().lookup(peer):
                    raise ValueError('服务器尚未登记这个机器人的主机密钥，请核对后登记')
                if not (binding.password or self.key_file):
                    raise ValueError('请输入机器人 SSH 密码，或在服务器配置专用密钥')
                client.set_missing_host_key_policy(paramiko.RejectPolicy())
                client.connect(endpoint.host, port=endpoint.port, username=endpoint.user,
                               password=binding.password or None, key_filename=str(self.key_file) if self.key_file and not binding.password else None,
                               look_for_keys=False, allow_agent=False, timeout=5, banner_timeout=5, auth_timeout=5, channel_timeout=5)
                with client.open_sftp() as sftp:
                    sftp.get_channel().settimeout(8)
                    if not stat.S_ISDIR(sftp.stat(endpoint.root).st_mode or 0):
                        raise ValueError('指定的执行记录父目录不是目录')
                    yield SftpSource(sftp, endpoint.root)
            except paramiko.BadHostKeyException:
                raise ValueError('机器人的 SSH 主机密钥不匹配，未建立连接') from None
            except paramiko.AuthenticationException:
                raise ValueError('机器人 SSH 认证失败，请核对账号和凭据') from None
            except (paramiko.SSHException, OSError, EOFError):
                raise ValueError('无法通过只读 SFTP 访问机器人，请核对网络和执行记录目录') from None

    def test(self, binding):
        with self.connect(binding) as source:
            # Listing, not only stat, confirms the operator can enumerate the chosen root.
            try:
                source.list(())
            except (OSError, EOFError, paramiko.SSHException):
                raise ValueError('机器人执行记录父目录无法列出，请核对读取权限') from None


class RobotApplication(Application):
    def __init__(self, home, connections, profile):
        self.connections, self.profile = connections, profile
        super().__init__(home, None)
        # Application uses None as 'no connection'. Real credentials live only in RobotConnections.
        if profile:
            self.connection.password = ''

    def activate(self):
        self.store = Store(self.home)
        self.reset_reader()

    def reset_reader(self):
        self.sync = RecordSync(self.store, lambda: self.source(None,None))

    def source(self, endpoint, password):
        binding = self.connections.profiles.get(self.profile)
        if not binding:
            raise ValueError('请先在右上角设置机器人连接')
        return self.connections.connect(binding)
