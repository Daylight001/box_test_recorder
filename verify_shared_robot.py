"""Loopback-only SSH/SFTP integration with synthetic execution data."""
import asyncio
import hashlib
import json
import os
import shlex
import socket
import tempfile
import time
import unittest
import zipfile
from contextlib import contextmanager, suppress
from pathlib import Path, PurePosixPath
from threading import Event, Thread

import paramiko
from PIL import Image

from palletflow_feed import merge_station, station_documents

from server import RobotOperatorRequired, SharedService, SourceChanged, parser, password_hash
from verify_shared import DAY, FOLDER

SSH_SECRET = 'synthetic-sftp-password'
PALLET_ROOT = '/data/vision_io/palletflow'
FEED = Path(__file__).with_name('palletflow_feed.py').read_text(encoding='utf8')


class Auth(paramiko.ServerInterface):
    def __init__(self, client_key, pallet_root):
        self.client_key = client_key
        self.pallet_root = pallet_root

    def check_auth_password(self, username, password):
        return paramiko.AUTH_SUCCESSFUL if (username,password) == ('reader',SSH_SECRET) else paramiko.AUTH_FAILED

    def check_auth_publickey(self, username, key):
        return paramiko.AUTH_SUCCESSFUL if username == 'reader' and key == self.client_key else paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == 'session' else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED


    def check_channel_exec_request(self, channel, command):
        if not self.pallet_root or shlex.split(command.decode()) != ['python3','-u','-c',FEED,PALLET_ROOT]:
            return False

        def serve():
            cache = {}
            try:
                with channel.makefile('rb') as lines:
                    for line in lines:
                        day = line.decode('ascii').strip()
                        rows = merge_station({}, station_documents(self.pallet_root, day, cache))
                        channel.sendall(json.dumps({'rows':rows}).encode() + b'\n')
            except (OSError, EOFError):
                pass
            finally:
                with suppress(OSError, EOFError):
                    channel.close()

        Thread(target=serve, daemon=True).start()
        return True


class ReadSource(paramiko.SFTPServerInterface):
    def __init__(self, server, root, remote_root):
        super().__init__(server)
        self.root = root
        self.remote_root = remote_root

    def local(self, path):
        remote = PurePosixPath(path)
        if not remote.is_relative_to(self.remote_root):
            raise FileNotFoundError(2,'not found')
        resolved = (self.root / remote.relative_to(self.remote_root)).resolve()
        if not resolved.is_relative_to(self.root):
            raise PermissionError(13,'not permitted')
        return resolved

    def stat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(self.local(path).stat())
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    lstat = stat

    def list_folder(self, path):
        try:
            return [paramiko.SFTPAttributes.from_stat(p.stat(),p.name) for p in self.local(path).iterdir()]
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    def open(self, path, flags, attr):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            return paramiko.SFTP_PERMISSION_DENIED
        try:
            handle = paramiko.SFTPHandle(flags)
            handle.readfile = self.local(path).open('rb')
            return handle
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)


@contextmanager
def fixture(root, key, client_key=None, *, remote_root='/records', allow_exec=False):
    listener = socket.socket()
    stop = Event()
    transports = []
    listener.bind(('127.0.0.1',0))
    listener.listen()
    listener.settimeout(.15)
    def accept():
        while not stop.is_set():
            try:
                client,_ = listener.accept()
            except TimeoutError:
                continue
            transport = paramiko.Transport(client)
            transports.append(transport)
            transport.add_server_key(key)
            transport.set_subsystem_handler('sftp',paramiko.SFTPServer,ReadSource,root,remote_root)
            transport.start_server(event=Event(),server=Auth(client_key, root if allow_exec else None))
    thread = Thread(target=accept)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        stop.set()
        thread.join()
        listener.close()
        for transport in transports:
            transport.close()


async def wait_for(predicate, timeout=10):
    cutoff = time.monotonic()+timeout
    while time.monotonic() < cutoff:
        result = predicate()
        if result:
            return result
        await asyncio.sleep(.04)
    raise AssertionError('Timed out waiting for synthetic SFTP')


class RobotModeTests(unittest.IsolatedAsyncioTestCase):
    async def test_live_sftp_switch_isolates_ledgers_and_preserves_old_zip(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ('A','B'):
                task = root/name/DAY/FOLDER
                task.mkdir(parents=True)
                (task/'task.json').write_text('{"test":true}')
                (task/'origin.txt').write_text(name)
            key_a,key_b = (paramiko.RSAKey.generate(2048) for _ in range(2))
            client_key = paramiko.RSAKey.generate(2048)
            client_key.write_private_key_file(str(root/'client.key'))
            with fixture(root/'A',key_a,client_key) as a, fixture(root/'B',key_b,client_key) as b, fixture(root/'A',key_a,client_key) as moved:
                await self.exercise(root,(a,b,moved),(key_a,key_b,key_a))

    async def exercise(self, root, ports, keys):
        a,b,moved = ports
        allowed = root/'robot-allow.txt'
        allowed.touch(mode=0o600)
        allowed.write_text(''.join(f'127.0.0.1:{p}\n' for p in ports))
        known = root/'known_hosts'
        known.touch(mode=0o600)
        # Wrong host key for B on the first pass, then replace it with the independently known key.
        def trust(hostkeys):
            known.write_text(''.join(f'[127.0.0.1]:{p} {k.get_name()} {k.get_base64()}\n' for p,k in zip(ports,hostkeys)))
        trust((keys[0],keys[0],keys[2]))
        accounts = root/'accounts.json'
        salt = bytes(16)
        accounts.touch(mode=0o600)
        accounts.write_text(json.dumps({'operator':{'salt':salt.hex(),'scrypt':password_hash('local-test-password',salt).hex()}}))
        args = parser().parse_args(['serve','--data-dir',str(root),'--robot-targets',str(allowed),'--robot-known-hosts',str(known),
                                    '--origin','https://127.0.0.1:18443','--accounts',str(accounts),'--day',DAY,'--sync-seconds','1',
                                    '--robot-key-file',str(root/'client.key')])
        service = SharedService(args)
        def connection(kind, active, port, **override):
            body = dict(host='127.0.0.1',port=port,user='reader',root='/records',password=SSH_SECRET,day=DAY)
            body.update(override)
            return service.write(f'/api/server-connection/{kind}',{'robot_profile':active},json.dumps(body).encode(),'operator')
        def state():
            return service.read('/api/state',{'day':DAY},'operator','csrf')
        async with service.lifespan(None):
            self.assertFalse(state()['connection']['selected'])
            with self.assertRaisesRegex(ValueError,'未获准'):
                connection('test','',1)
            self.assertTrue(connection('test','',a)['ok'])
            self.assertFalse(state()['connection']['selected'])
            id_a = connection('save','',a)['profile']
            await wait_for(lambda: state()['rows'])
            self.assertEqual(len(state()['rows']),1)
            with self.assertRaisesRegex(ValueError,'主机密钥不匹配'):
                connection('save',id_a,b)
            with self.assertRaisesRegex(ValueError,'认证失败'):
                connection('save',id_a,a,target_profile=id_a,password='incorrect')
            self.assertEqual(state()['profile'],id_a)
            self.assertEqual(state()['sync']['count'],1)
            catalog = service.write('/api/download-catalog',{'robot_profile':id_a},json.dumps({'day':DAY}).encode(),'operator')
            self.assertEqual(catalog['profile'],id_a)
            self.assertEqual(len(catalog['records']),1)
            submitted = service.write('/api/download',{'robot_profile':id_a},json.dumps({'day':DAY,'scope':'all'}).encode(),'operator')
            archived = await wait_for(lambda: next((j.get('archive') for j in service.jobs('operator') if j['id']==submitted['id']),None))
            zip_path, _ = service.archive_file('operator',id_a,submitted['id'],archived['sha256'])
            original = zip_path.read_bytes()
            with zipfile.ZipFile(zip_path) as package:
                self.assertEqual(package.read(f'{DAY}/{FOLDER}/origin.txt'),b'A')
            row_a = state()['rows'][0]
            service.app.store.save({**row_a,'notes':'belongs to A','revision':row_a['revision']},row_a['id'],actor='operator')
            trust(keys)
            id_b = connection('save',id_a,b)['profile']
            self.assertNotEqual(id_b,id_a)
            await wait_for(lambda: state()['rows'])
            self.assertNotEqual(state()['rows'][0]['notes'],'belongs to A')
            with self.assertRaises(SourceChanged):
                service.write('/api/save',{'robot_profile':id_a},b'{}','operator')
            with self.assertRaises(SourceChanged):
                service.read('/image/1',{'robot_profile':id_a},'operator','csrf')
            self.assertEqual(service.archive_file('operator',id_a,submitted['id'],archived['sha256'])[0].read_bytes(),original)
            self.assertEqual(connection('save',id_b,moved,target_profile=id_a,password='')['profile'],id_a)
            self.assertEqual(state()['rows'][0]['notes'],'belongs to A')
            self.assertNotIn(SSH_SECRET,(root/'server_robots.json').read_text())
            self.assertNotIn(SSH_SECRET,json.dumps(state()))
        service = SharedService(args)
        async with service.lifespan(None):
            self.assertEqual(state()['profile'],id_a)
            self.assertEqual(state()['rows'][0]['notes'],'belongs to A')
            self.assertEqual(service.robots.profiles[id_a].password,'')
            await wait_for(lambda: state()['sync'] and state()['sync']['ok'])
            self.assertEqual(hashlib.sha256(service.archive_file('operator',id_a,submitted['id'],archived['sha256'])[0].read_bytes()).hexdigest(),archived['sha256'])


    async def test_palletflow_operator_sync_photos_and_zip(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            source = base / 'robot' / 'data' / 'vision_io' / 'palletflow'
            home = base / 'shared'
            home.mkdir(mode=0o700)
            for phase, time_part in (('perc-grasp','10-00-00-000001'), ('perc-place','10-01-00-000001'),
                                     ('perc-place','10-02-00-000001')):
                name = time_part + '_1-2-3'
                raw = source / phase / DAY / name / 'raw'
                raw.mkdir(parents=True)
                Image.new('RGB', (12, 12)).save(raw / f'{time_part}_color_head.jpg')
            log_dir = source.parents[1] / 'logs' / 'station'
            log_dir.mkdir(parents=True)
            recording_id = DAY.replace('-','') + 'T100000000001'
            header = {'recording_id':recording_id,'job_id':'job','task_id':'A-B-0010',
                      'pick_slot':{'row':1,'col':2,'layer':1},'place_slot':{'row':2,'col':1,'layer':1}}
            def event(tag, result):
                return f'{DAY}T10:00:00 {tag} {json.dumps(result)}\n'
            log = json.dumps(header) + '\n'
            for phase, action, time_part in (('perc-grasp','拆垛抓取','10-00-00-000001'),
                                             ('perc-place','码垛放箱','10-01-00-000001')):
                log += event('现场感知', {'archive_dir':f'data/vision_io/palletflow/{phase}/{DAY}/{time_part}_1-2-3'})
                log += event(action, {'success':True,'executed_steps':['done']})
            (log_dir / f'grasp_{recording_id}.log').write_text(log,encoding='utf8')
            keys = [paramiko.RSAKey.generate(2048) for _ in range(2)]
            with fixture(source, keys[0], remote_root=PALLET_ROOT, allow_exec=True) as good, \
                    fixture(source, keys[1], remote_root=PALLET_ROOT) as sftp_only:
                await self.exercise_palletflow(home, (good,sftp_only), keys)

    async def exercise_palletflow(self, home, ports, keys):
        targets, known, accounts = (home/name for name in ('targets','known_hosts','accounts.json'))
        for path in (targets, known, accounts):
            path.touch(mode=0o600)
        targets.write_text(''.join(f'127.0.0.1:{port}\n' for port in ports))
        known.write_text(''.join(f'[127.0.0.1]:{port} {key.get_name()} {key.get_base64()}\n'
                                 for port,key in zip(ports,keys)))
        salt = bytes(16)
        accounts.write_text(json.dumps({name:{'salt':salt.hex(),'scrypt':password_hash('fixture-password',salt).hex()}
                                       for name in ('operator','tester')}))
        args = parser().parse_args(['serve','--data-dir',str(home),'--robot-targets',str(targets),
                                    '--robot-known-hosts',str(known),'--robot-operator','operator',
                                    '--origin','https://127.0.0.1:18443','--accounts',str(accounts),
                                    '--day',DAY,'--sync-seconds','1'])
        service = SharedService(args)

        def state(user='tester'):
            return service.read('/api/state', {'day':DAY}, user, 'csrf')

        def connect(action, port, user='operator', active='', **extra):
            data = dict(host='127.0.0.1',port=port,user='reader',root=PALLET_ROOT,password=SSH_SECRET,
                        day=DAY,data_format='palletflow',**extra)
            return service.write(f'/api/server-connection/{action}',{'robot_profile':active},json.dumps(data).encode(),user)

        async with service.lifespan(None):
            self.assertTrue(state('operator')['can_manage_robot'])
            self.assertFalse(state()['can_manage_robot'])
            with self.assertRaises(RobotOperatorRequired):
                connect('test', ports[0], user='tester')
            self.assertTrue(connect('test', ports[0])['ok'])
            profile = connect('save', ports[0])['profile']
            await wait_for(lambda: state()['rows'])
            row, = state()['rows']
            self.assertEqual((row['task_number'],row['pick_status'],row['place_status'],row['outcome']),
                             ('10','成功','成功','待确认'))
            with self.assertRaisesRegex(ValueError, '无法读取 PalletFlow'):
                connect('save', ports[1], active=profile)
            self.assertEqual(state()['profile'],profile)

            def post(path, **data):
                return service.write(path,{'robot_profile':profile},json.dumps({'day':DAY,**data}).encode(),'tester')

            self.assertEqual(len(post('/api/download-catalog')['perception']),3)
            photo = post('/api/photos',id=row['id'])
            photo_job = await wait_for(lambda: next((job for job in service.jobs('tester')
                                                    if job['id']==photo['id'] and job['state'] in ('done','failed')),None))
            self.assertEqual(photo_job['state'],'done',photo_job)
            self.assertEqual(len(state()['rows'][0]['evidence']),2)
            self.assertFalse(service.jobs('operator'))
            for selection, count in (({'scope':'selected','sources':[row['source']]},2), ({'scope':'all'},3)):
                job = post('/api/download', **selection)
                task = await wait_for(lambda: next((task for task in service.jobs('tester')
                                                   if task['id']==job['id'] and task['state'] in ('done','partial','failed')),None))
                self.assertEqual(task['state'],'done',task)
                digest = task['archive']['sha256']
                with self.assertRaises(FileNotFoundError):
                    service.archive_file('operator',profile,job['id'],digest)
                archive, _ = service.archive_file('tester',profile,job['id'],digest)
                with zipfile.ZipFile(archive) as package:
                    self.assertEqual(sum(name.endswith('_color_head.jpg') for name in package.namelist()),count)
                    self.assertIsNone(package.testzip())
            self.assertNotIn(SSH_SECRET,(home/'server_robots.json').read_text())
            self.assertEqual(service.app.sync.refresh(DAY,manual=True)['added'],0)


if __name__ == '__main__':
    unittest.main()
