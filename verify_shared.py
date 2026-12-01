"""Automated shared-mode regression against isolated, synthetic data only."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from time import monotonic, sleep

from model import RecordConflict, SCHEMA, Store
from robot_data import LocalSource
from shared_jobs import RawQueue

DAY = '2026-11-29'
FOLDER = '12-10-00-000001_1-1-1_to_1-2-1'
MIB = 1024**2


def form(notes=''):
    return {'day': DAY, 'occurred': DAY+'T12:10:00', 'outcome': '放置失败', 'issue':'放偏',
            'pick_slot':'1-1-1', 'place_slot':'1-2-1', 'notes':notes}


def machine(status='运行中'):
    return {'source':FOLDER, 'source_time':DAY+'T12:10:00', 'source_ready':1, 'pick_status':status,
            'task_number':'01', 'pick_slot':'1-1-1', 'place_slot':'1-2-1'}


class RevisionTests(unittest.TestCase):
    def test_old_schema_migrates_and_saves_both_modes(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            with closing(sqlite3.connect(path/'records.sqlite3')) as old:
                old.executescript(SCHEMA)
                with old:
                    old.execute("INSERT INTO rounds(id,day,name,started) VALUES (1,?,'旧轮次',?)", (DAY,DAY+'T00:00:00'))
                    old.execute("INSERT INTO phases(id,day,name,pick_method,place_method,conditions,started) "
                                "VALUES (1,?,'旧阶段','拆','码','',?)", (DAY,DAY+'T00:00:00'))
                    old.execute("INSERT INTO records(day,seq,occurred,round_id,phase_id,pick_method,place_method,notes) VALUES (?,1,?,1,1,'拆','码','旧台账')",
                                (DAY,DAY+'T12:10:00'))
            store = Store(path)
            row = store.rows(DAY)[0]
            self.assertEqual((row['notes'],row['revision'],row['created_by']), ('旧台账',0,''))
            store.save(form('单机兼容'),row['id'])  # Existing callers do not send a revision.
            self.assertEqual(store.rows(DAY)[0]['notes'],'单机兼容')
            store.save({**form('共享编辑'), 'revision':1}, row['id'], actor='pilot-a')
            row = Store(path).rows(DAY)[0]
            self.assertEqual((row['notes'],row['revision'],row['created_by'],row['updated_by']),
                             ('共享编辑',2,'pilot-a','pilot-a'))
            self.assertTrue(row['updated_at'].endswith('+00:00'))

    def test_concurrent_save_and_sync_keep_the_winning_edit(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder))
            store.ingest(DAY, [machine()])
            row = store.rows(DAY)[0]
            barrier = threading.Barrier(2)

            def save(actor):
                barrier.wait(timeout=3)
                try:
                    store.save({**form(actor), 'revision':row['revision']}, row['id'], actor=actor)
                    return actor
                except RecordConflict:
                    return None

            with ThreadPoolExecutor(max_workers=2) as threads:
                winners = [name for name in threads.map(save, ('pilot-a','pilot-b')) if name]
            self.assertEqual(len(winners), 1)
            store.ingest(DAY, [machine('成功')])
            after = store.rows(DAY)[0]
            self.assertEqual((after['notes'],after['updated_by'],after['revision'],after['pick_status']),
                             (winners[0], winners[0], 1, '成功'))
            with self.assertRaises(RecordConflict):
                store.save(form('missing revision'),row['id'],actor='pilot-a')


class ControlledSource(LocalSource):
    def __init__(self, root):
        super().__init__(root)
        self.transferred = threading.Event()
        self.allow_read = threading.Event()
        self.offsets = []
        self.use_gate = True

    def open(self, parts):
        stream = super().open(parts)
        if parts[-1] != '02-big.bin':
            return stream
        source = self

        class Reader:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                stream.close()

            def seek(self, value):
                source.offsets.append(value)
                return stream.seek(value)

            def read(self, count):
                if source.use_gate and stream.tell() >= 512*1024:
                    source.transferred.set()
                    if not source.allow_read.wait(5):
                        raise TimeoutError('controlled test gate')
                return stream.read(count)

        return Reader()


class DurableQueueTests(unittest.TestCase):
    def wait_state(self, queue, jid, states):
        deadline = monotonic()+8
        while monotonic()<deadline:
            state = queue.get('pilot-a', jid)
            if state['state'] in states:
                return state
            sleep(.02)
        self.fail(f'Expected {states}, got {state}')

    def test_paused_partial_transfer_is_reused_after_restart_and_zip_is_sealed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            task = root/'source'/DAY/FOLDER
            task.mkdir(parents=True)
            (task/'01-small.txt').write_text('synthetic')
            (task/'02-big.bin').write_bytes(b'0123456789abcdef'*(MIB//4))  # 4 MiB
            store = Store(root/'ledger')
            store.ingest(DAY, [machine()])
            source = ControlledSource(root/'source')
            params = {'day':DAY,'scope':'all','filters':{},'start':'','end':'','selected_count':None}
            queue = RawQueue(store,source,max_job_mib=16)
            try:
                job = queue.submit('pilot-a',params,None,store.rows(DAY))
                jid = job['id']
                self.assertTrue(source.transferred.wait(5))
                queue.control('pilot-a',jid,'pause')
                source.allow_read.set()
                self.wait_state(queue,jid,{'paused'})
                self.assertTrue(any((root/'ledger'/'raw-jobs'/jid).rglob('*.part')))
                self.assertEqual(queue.list('pilot-b'),[])
                with self.assertRaises(FileNotFoundError):
                    queue.control('pilot-b',jid,'cancel')
            finally:
                source.allow_read.set()
                queue.shutdown()
            source.use_gate = False
            queue = RawQueue(Store(root/'ledger'),source,max_job_mib=16)
            try:
                self.wait_state(queue,jid,{'paused'})
                queue.control('pilot-a',jid,'resume')
                job = self.wait_state(queue,jid,{'done','failed','partial'})
                self.assertEqual(job['state'],'done',job)
                self.assertEqual(job['reused'],1)
                self.assertEqual(source.offsets[0],0)
                self.assertGreater(source.offsets[1],0)
                self.assertLess(job['downloaded'],(task/'02-big.bin').stat().st_size)
                archive = job['archive']
                completed = datetime.fromisoformat(archive['packed_at'])
                self.assertEqual(completed.tzinfo, UTC)
                self.assertLess(abs(datetime.now(UTC)-completed), timedelta(seconds=10))
                path, _ = queue.file('pilot-a',jid,archive['sha256'])
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), archive['sha256'])
                self.assertEqual(path.stat().st_size, archive['size'])
                with zipfile.ZipFile(path) as contents:
                    self.assertIsNone(contents.testzip())
                    self.assertEqual(contents.read(f'{DAY}/{FOLDER}/02-big.bin'),(task/'02-big.bin').read_bytes())
                    self.assertIn('文件清单.csv', contents.namelist())
                with self.assertRaises(FileNotFoundError):
                    queue.file('pilot-b',jid,archive['sha256'])
            finally:
                queue.shutdown()
            queue = RawQueue(Store(root/'ledger'),source,max_job_mib=16)
            try:
                self.assertEqual(queue.get('pilot-a',jid)['archive'], archive)
                self.assertTrue(queue.file('pilot-a',jid,archive['sha256'])[0].is_file())
            finally:
                queue.shutdown()

    def test_existing_archives_show_the_original_completion_time(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = Store(root/'ledger')
            queue = RawQueue(store,LocalSource(root))
            queue.shutdown()
            finished = datetime.now(UTC).replace(microsecond=123000) - timedelta(hours=1)
            legacy = {'state':'done','archive':{'url':'/raw/old','sha256':'abc','size':12}}
            current = {'state':'partial','archive':{**legacy['archive'],
                       'packed_at':finished.isoformat(timespec='milliseconds')}}
            with store.connect(write=True) as connection:
                connection.executemany('INSERT INTO raw_jobs VALUES (?,?,?,?,?)', (
                    ('a'*32,'pilot-a','{}',json.dumps(legacy),finished.timestamp()),
                    ('b'*32,'pilot-a','{}',json.dumps(current),datetime.now(UTC).timestamp()),
                ))
            queue = RawQueue(store,LocalSource(root))
            try:
                expected = {**legacy['archive'],'packed_at':finished.isoformat(timespec='milliseconds')}
                self.assertEqual(queue.get('pilot-a','a'*32)['archive'], expected)
                self.assertEqual([item['archive'] for item in queue.list('pilot-a')], [expected,current['archive']])
                self.assertEqual(queue.list('pilot-b'),[])
            finally:
                queue.shutdown()

    def test_interrupted_process_metadata_becomes_resumable(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            store = Store(root/'ledger')
            queue = RawQueue(store,LocalSource(root))
            queue.shutdown()
            with store.connect(write=True) as connection:
                connection.execute('INSERT INTO raw_jobs VALUES (?,?,?,?,?)',
                                   ('a'*32,'pilot-a','{}',json.dumps({'state':'running'}),0))
            queue = RawQueue(store,LocalSource(root))
            try:
                self.assertEqual(queue.get('pilot-a','a'*32)['state'], 'paused')
            finally:
                queue.shutdown()


class NetworkPolicyTests(unittest.TestCase):
    def test_explicit_lan_subnet_accepts_peers_without_trusting_forwarded_headers(self):
        from starlette.requests import Request
        from server import SharedService, private_subnet
        with self.assertRaises(ValueError):
            private_subnet('0.0.0.0/0')
        with self.assertRaises(ValueError):
            private_subnet('192.0.0.0/8')  # includes public addresses
        service = SharedService.__new__(SharedService)
        service.args = SimpleNamespace(trusted_proxy=None, client_file=None)
        service.clients = set()
        service.subnets = (private_subnet('192.168.8.0/24'),)
        for ip, expected in [('192.168.8.20',True), ('192.168.8.37',True), ('192.168.9.1',False), ('8.8.8.8',False)]:
            request = Request({'type':'http', 'client':(ip,12345), 'headers':[(b'x-forwarded-for',b'192.168.8.20')]})
            self.assertEqual(service.peer_allowed(request),expected)


if __name__ == '__main__':
    unittest.main()
