"""Single-worker, durable raw archive queue for the shared replay service."""
from __future__ import annotations

import hashlib
import json
import logging
import shutil
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Condition, Thread
from time import monotonic, time
from uuid import uuid4

from robot_data import DownloadInterrupted, download, zip_download

LOG = logging.getLogger(__name__)
ACTIVE = {'queued', 'running', 'pausing', 'cancelling'}
RESUMABLE = {'paused', 'partial', 'failed'}
MIB = 1024**2
ORDER_FIELDS = ('id', 'source', 'occurred', 'seq', 'task_number', 'issue', 'outcome')


def download_rows(rows):
    return [{**{key: row[key] for key in ORDER_FIELDS}, 'evidence': [p for p in row['evidence'] if p['kind'] == '现场']}
            for row in rows]


class RawQueue:
    def __init__(self, store, source, *, max_job_mib=1024, retention_days=7, max_jobs=25, profile=None, download_options=None):
        self.store, self.source = store, source
        self.profile = profile
        self.download_options = download_options
        self.root = store.home / 'raw-jobs'
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.limit = max_job_mib * MIB
        self.retention = timedelta(days=retention_days).total_seconds()
        self.max_jobs = max_jobs
        self.changed = Condition()
        self.stopping = False
        self.active = None
        self.command = None
        with store.connect(write=True) as db:
            db.execute('''CREATE TABLE IF NOT EXISTS raw_jobs (
              id TEXT PRIMARY KEY, owner TEXT NOT NULL, request TEXT NOT NULL, state TEXT NOT NULL, touched REAL NOT NULL)''')
            interrupted = db.execute('SELECT id,state FROM raw_jobs').fetchall()
            for row in interrupted:
                state = json.loads(row['state'])
                if state['state'] in ACTIVE:
                    state.update(state='cancelled' if state['state'] == 'cancelling' else 'paused',
                                 stage='', speed=0, message='服务已重启；可继续并复用已校验文件。')
                    self._write(db, row['id'], state)
        self.worker = Thread(target=self._loop, name='raw-archive')
        self.worker.start()

    @staticmethod
    def _write(db, jid, state):
        db.execute('UPDATE raw_jobs SET state=?, touched=? WHERE id=?', (json.dumps(state, ensure_ascii=False), time(), jid))

    def _save(self, jid, state):
        with self.store.connect(write=True) as db:
            self._write(db, jid, state)

    def _items(self, owner=None):
        with self.store.connect() as db:
            if owner is None:
                return db.execute('SELECT * FROM raw_jobs ORDER BY rowid').fetchall()
            return db.execute('SELECT * FROM raw_jobs WHERE owner=? ORDER BY rowid', (owner,)).fetchall()

    @staticmethod
    def _job_state(row):
        state = json.loads(row['state'])
        archive = state.get('archive')
        # Older jobs persisted the final state and its timestamp together, but not a separate archive timestamp.
        if archive and 'packed_at' not in archive:
            archive['packed_at'] = datetime.fromtimestamp(row['touched'], UTC).isoformat(timespec='milliseconds')
        return state

    def _get(self, owner, jid):
        with self.store.connect() as db:
            row = db.execute('SELECT state,touched FROM raw_jobs WHERE id=? AND owner=?', (jid, owner)).fetchone()
            if row is None:
                raise FileNotFoundError
            return self._job_state(row)

    def _prune(self):  # caller holds self.changed
        cutoff = time() - self.retention
        for item in self._items():
            if item['touched'] >= cutoff or json.loads(item['state'])['state'] in ACTIVE - {'queued'}:
                continue
            try:
                work = self.root / item['id']
                if work.exists():
                    shutil.rmtree(work)
                with self.store.connect(write=True) as db:
                    db.execute('DELETE FROM raw_jobs WHERE id=?', (item['id'],))
            except OSError:
                LOG.exception('Unable to prune expired raw ZIP')

    def submit(self, owner, params, selected, rows):
        if max(len(selected or ()), len(rows) if selected is None else 0) > 10_000:
            raise ValueError('此范围记录过多，请缩小筛选范围')
        spec = {'selected': None if selected is None else download_rows(selected),
                'rows': download_rows(rows) if selected is None else [],
                'waiting': sum(row['outcome']=='待确认' and not row.get('excluded') for row in rows)}
        params = {key: params[key] for key in ('day', 'scope', 'filters', 'start', 'end', 'selected_count')}
        if self.profile:
            params['profile'] = self.profile
        jid = uuid4().hex
        state = {'id': jid, 'name': '下载原始数据', 'state': 'queued', 'stage': '等待准备', 'params': params}
        with self.changed:
            self._prune()
            with self.store.connect(write=True) as db:
                if db.execute('SELECT COUNT(*) FROM raw_jobs').fetchone()[0] >= self.max_jobs:
                    raise ValueError('试点任务已达保留上限，请取消不用的任务并联系管理员清理已过期文件')
                db.execute('INSERT INTO raw_jobs VALUES (?,?,?,?,?)',
                           (jid, owner, json.dumps(spec, ensure_ascii=False), json.dumps(state, ensure_ascii=False), time()))
            self.changed.notify_all()
        return state

    def list(self, owner):
        return [self._job_state(row) for row in self._items(owner)]

    def busy(self):
        with self.changed:
            return any(json.loads(row['state'])['state'] in ACTIVE for row in self._items())

    def get(self, owner, jid):
        return self._get(owner, jid)

    def control(self, owner, jid, action):
        with self.changed:
            state = self._get(owner, jid)
            status = state['state']
            if action == 'pause' and status in ('queued', 'running'):
                state.update(state='paused' if status == 'queued' else 'pausing', message='')
            elif action == 'cancel' and status in (RESUMABLE | {'queued', 'running', 'pausing'}):
                state.update(state='cancelling' if status in ('running', 'pausing') else 'cancelled', message='')
                state.pop('archive', None)
            elif action == 'resume' and status in RESUMABLE:
                state.update(state='queued', stage='等待补传', message='')
                state.pop('archive', None)
            else:
                raise ValueError('任务状态已变化，请查看最新进度')
            self._save(jid, state)
            if jid == self.active:
                self.command = state['state']
            self.changed.notify_all()
            return state

    def file(self, owner, jid, digest):
        with self.changed:
            job = self._get(owner, jid)
            archive = job.get('archive')
            if job['state'] not in ('done', 'partial') or not archive or archive['sha256'] != digest:
                raise FileNotFoundError
            path = self.root / jid / f'{digest}.zip'
            if not path.is_file() or path.stat().st_size != archive['size']:
                raise FileNotFoundError
            return path, archive

    def _loop(self):
        while True:
            with self.changed:
                if self.stopping:
                    return
                self._prune()
                item = next((row for row in self._items() if json.loads(row['state'])['state']=='queued'), None)
                if item is None:
                    self.changed.wait(timeout=60)
                    continue
                state = json.loads(item['state'])
                jid = self.active = item['id']
                self.command = None
                state.update(state='running', done=0, total=0, bytes=0, speed=0, message='', error_count=0)
                self._save(jid, state)
            self._run(item, state)

    def _run(self, item, state):
        jid, owner = item['id'], item['owner']
        work = self.root / jid
        last = 0.0
        spec = json.loads(item['request'])
        params = state['params']
        selected, rows = spec['selected'], spec['rows']
        def progress(**values):
            nonlocal last
            with self.changed:
                if self.stopping or self.command in ('pausing', 'cancelling'):
                    raise DownloadInterrupted
                # Only these display fields can cross the HTTP boundary; source paths stay local.
                state.update({k:v for k,v in values.items() if k in
                              ('stage', 'total', 'done', 'found', 'bytes', 'downloaded', 'processed_bytes', 'speed', 'error_count')})
                stamp = monotonic()
                if 'stage' in values or (values and stamp-last >= .4):
                    last = stamp
                    self._save(jid, state)
            if values.get('found', 0) > 100_000:
                raise ValueError('超出单任务文件数限制，请缩小范围')
            if values.get('stage') == '下载原始文件':
                total = values['bytes'] + photo_bytes
                if total > self.limit or shutil.disk_usage(self.root).free < total * 2 + 256 * MIB:
                    raise ValueError('超出单任务容量或服务器可用磁盘空间不足，请缩小范围')

        archive = None
        try:
            photo_bytes = sum((self.store.images / photo['file']).stat().st_size
                              for row in (rows if selected is None else selected) for photo in row['evidence']
                              if (self.store.images / photo['file']).is_file())
            work.mkdir(mode=0o700, exist_ok=True)
            # Previous retries no longer advertise their ZIP; keep the validated source cache.
            for leftover in work.glob('*.zip'):
                leftover.unlink()
            for leftover in (work / 'cache').glob('*.part'):
                leftover.unlink()
            reader = (nullcontext(None) if selected is not None and not any(row['source'] for row in selected)
                      else self.source() if callable(self.source) else nullcontext(self.source))
            with reader as source:
                options = {}
                if source is not None and self.download_options:
                    progress(stage='读取机器人原始目录')
                    options = self.download_options(source, params['day'], selected, params.get('data_types'))
                result = download(source, self.store, params['day'], work / 'cache', selected, rows,
                                  params['filters'], progress, include_all_field_photos=True, data_types=params.get('data_types'), **options)
            packed = zip_download(result['path'], progress)
            target = Path(packed['path'])
            with target.open('rb') as stream:
                sha = hashlib.sha256()
                while chunk := stream.read(MIB):
                    progress()
                    sha.update(chunk)
            digest = sha.hexdigest()
            sealed = target.replace(work / f'{digest}.zip')
            archive = {'sha256': digest, 'size': sealed.stat().st_size,
                       'packed_at': datetime.now(UTC).isoformat(timespec='milliseconds'),
                       'filename': f'机器人原始数据_{params["day"]}' + (f'_自选_{"+".join(params["data_types"])}' if params.get('data_types') else '') + f'_{jid[:8]}' + ('_部分.zip' if result['error_count'] else '.zip'),
                       'url': f'/raw/{self.profile}/{jid}/{digest}' if self.profile else f'/raw/{jid}/{digest}'}
            state.update(reused=result['reused'], downloaded=result['downloaded'], error_count=result['error_count'],
                         message=f'当天待确认 {spec["waiting"]} 条 · 已复用 {result["reused"]} 个文件 · 文件问题 {result["error_count"]} 项')
        except DownloadInterrupted:
            pass
        except ValueError as error:
            state['message'] = str(error) if str(error).startswith('超出单任务') else '准备失败；请联系管理员检查源或缩小范围。'
            LOG.warning('Raw ZIP job rejected: %s (%s)', jid, type(error).__name__)
        except Exception:
            state['message'] = '准备失败；请联系管理员查看服务器日志，再重试。'
            LOG.exception('Raw ZIP failed for job %s', jid)
        with self.changed:
            current = self._get(owner, jid)['state']
            if current == 'cancelling':
                state.update(state='cancelled', message='已取消。')
            elif archive:
                state.update(state='partial' if state['error_count'] else 'done', archive=archive,
                             stage='部分 ZIP 可下载' if state['error_count'] else 'ZIP 可下载')
            elif self.stopping or current == 'pausing':
                state.update(state='paused', message='可继续并复用已校验文件。')
            else:
                state['state'] = 'failed'
            state['speed'] = 0
            self._save(jid, state)
            self.active = self.command = None

    def shutdown(self):
        with self.changed:
            self.stopping = True
            self.changed.notify_all()
        self.worker.join()
