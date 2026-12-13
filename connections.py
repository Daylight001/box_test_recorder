from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import re
from ctypes import wintypes
from dataclasses import asdict, dataclass
from pathlib import PurePosixPath

from model import ROBOT_HOST, ROBOT_ROOT, ROBOT_USER
from robot_data import atomic_write


@dataclass(frozen=True)
class Endpoint:
    host: str = ROBOT_HOST
    user: str = ROBOT_USER
    root: str = ROBOT_ROOT
    port: int = 22
    scan_mode: str = 'ssh'
    data_format: str = 'legacy'

    @classmethod
    def parse(cls, payload):
        host = str(payload['host']).strip().strip('[]').lower()
        user = str(payload['user']).strip()
        raw_root = str(payload['root']).strip()
        root = PurePosixPath(raw_root)
        port = int(payload.get('port', 22))
        if not re.fullmatch(r'[a-z0-9][a-z0-9.:-]{0,252}|:[a-f0-9:]+', host):
            raise ValueError('请输入机器人 IP 或主机名')
        if not re.fullmatch(r'[A-Za-z0-9_.@-]{1,80}', user):
            raise ValueError('请输入有效的 SSH 账号')
        if not 1 <= port <= 65535:
            raise ValueError('SSH 端口须在 1–65535 之间')
        if root.anchor != '/' or root == PurePosixPath('/') or '..' in root.parts or len(raw_root)>1500 or any(ord(c)<32 for c in raw_root):
            raise ValueError('请输入 Linux 上执行记录父目录的绝对路径，例如 /data/execution_records')
        scan_mode = payload.get('scan_mode', 'ssh')
        if scan_mode not in ('ssh', 'sftp'):
            raise ValueError('请选择有效的扫描方式')
        data_format = payload.get('data_format', 'legacy')
        if data_format not in ('legacy', 'palletflow'):
            raise ValueError('请选择有效的数据格式')
        if data_format == 'palletflow' and scan_mode != 'ssh':
            raise ValueError('PalletFlow 作业同步需要 SSH 扫描，照片和原始文件通过 SFTP 读取')
        return cls(host, user, str(root), port, scan_mode, data_format)

    @property
    def key(self):
        address = asdict(self)
        del address['scan_mode']
        if self.data_format == 'legacy':
            del address['data_format']
        return hashlib.sha256(json.dumps(address, sort_keys=True).encode()).hexdigest()[:24]


SUPPORTED_PASSWORD_STORAGE = os.name == 'nt'


def protect(data, decrypt=False):
    if not SUPPORTED_PASSWORD_STORAGE:
        raise ValueError('当前系统暂不支持在本机记住密码，可使用 SSH 密钥或每次输入')

    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('pointer', ctypes.POINTER(ctypes.c_char))]

    buffer = ctypes.create_string_buffer(data)
    incoming = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    outgoing = Blob()
    crypto = ctypes.WinDLL('crypt32', use_last_error=True)
    # DPAPI's default user scope binds saved passwords to the current Windows user.
    function = crypto.CryptUnprotectData if decrypt else crypto.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    function.restype = wintypes.BOOL
    if not function(ctypes.byref(incoming), None, None, None, None, 1, ctypes.byref(outgoing)):
        raise ValueError('当前 Windows 用户无法读取或保存密码，请重新输入')
    try:
        return ctypes.string_at(outgoing.pointer, outgoing.size)
    finally:
        release = ctypes.WinDLL('kernel32').LocalFree
        release.argtypes = [ctypes.c_void_p]
        release.restype = ctypes.c_void_p
        release(outgoing.pointer)


class ConnectionSettings:
    def __init__(self, home):
        self.path = home / 'robot_connection.json'
        self.endpoint = Endpoint()
        self.selected = False
        self.saved = {}
        self.profiles = {}
        self.password = None
        self.warning = ''
        try:
            payload = json.loads(self.path.read_text(encoding='utf-8'))
            active = payload['endpoint']
            if active is not None:
                self.endpoint = Endpoint.parse(active)
                self.selected = True
            self.saved = payload.get('passwords', {})
            for item in payload.get('profiles', []):
                profile = Endpoint.parse(item)
                self.profiles[profile.key] = profile
            if self.selected:
                self.profiles[self.endpoint.key] = self.endpoint
                self.password = self.remembered(self.endpoint)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            self.warning = '本机保存的连接设置或密码无法读取，请重新保存连接。'

    def remembered(self, endpoint):
        encoded = self.saved.get(endpoint.key)
        return protect(base64.b64decode(encoded, validate=True), decrypt=True).decode() if encoded else None

    def configure(self, payload):
        endpoint = Endpoint.parse(payload)
        supplied = str(payload.get('password', ''))
        remember = bool(payload.get('remember'))
        saved = dict(self.saved)
        if supplied:
            password = supplied
        elif remember:
            password = self.remembered(endpoint) or (self.password if endpoint.key == self.endpoint.key else '')
        else:
            password = ''
        if remember and password:
            saved[endpoint.key] = base64.b64encode(protect(password.encode())).decode()
        else:
            saved.pop(endpoint.key, None)
        profiles = {**self.profiles, endpoint.key:endpoint}
        self.write(endpoint, saved, profiles)
        self.profiles = profiles
        self.endpoint, self.saved, self.password = endpoint, saved, password or ''
        self.selected = True
        self.warning = ''

    def write(self, endpoint, saved, profiles=None):
        profiles = self.profiles if profiles is None else profiles
        atomic_write(self.path, json.dumps({'endpoint': asdict(endpoint) if endpoint is not None else None, 'passwords': saved,
                                          'profiles':[asdict(profile) for profile in profiles.values()]},
                                         ensure_ascii=False).encode())

    def disconnect(self):
        saved = dict(self.saved)
        saved.pop(self.endpoint.key, None)
        self.write(self.endpoint if self.selected else None, saved)
        self.saved, self.password = saved, None

    def remove(self, key):
        if not isinstance(key, str) or key not in self.profiles:
            raise ValueError('找不到所选连接，请刷新后重试')
        profiles = {k: profile for k, profile in self.profiles.items() if k != key}
        saved = {k: password for k, password in self.saved.items() if k != key}
        current = self.selected and key == self.endpoint.key
        self.write(self.endpoint if self.selected and not current else None, saved, profiles)
        self.profiles, self.saved = profiles, saved
        if current:
            self.endpoint, self.password, self.selected = Endpoint(), None, False
            self.warning = ''
        return current

    def public(self):
        return {**asdict(self.endpoint), 'can_remember': SUPPORTED_PASSWORD_STORAGE,
                'remembered': self.selected and self.endpoint.key in self.saved, 'selected': self.selected, 'warning': self.warning,
                'profiles':[{**asdict(profile),'key':profile.key,'remembered':profile.key in self.saved}
                            for profile in self.profiles.values()]}
