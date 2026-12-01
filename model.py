from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

ROBOT_HOST = '192.168.111.220'
ROBOT_USER = 'fiveages'
ROBOT_ROOT = '/home/fiveages/Project/FiveAges/upper-manager/modules/grasp_and_place/execution_records'
COLORS = ('黄色', '蓝色', '灰色', '未知')
PICK_METHODS = ('双臂直抓', '侧拉式抓')
PLACE_METHODS = ('双臂直放', '侧推式放')
OUTCOMES = ('待确认', '放置成功', '放置失败', '执行异常')
FAILURE_REASONS = ('放偏', '其他')
PLACEMENT_QUALITY = {'放置成功': '到位', '放置失败': '未到位', '待确认': '未确认'}
ISSUES = ('抓取失败', '放置未执行', '放置中断', '目标位置占用', '感知／定位异常', '放置后执行异常', '底盘任务执行失败', '步骤超时', '手动停止', '其他')
DIRECTIONS = ('前', '后', '左', '右', '多方向', '方向未记录')
CAPTURE = re.compile(r'(?P<time>\d{2}-\d{2}-\d{2}-\d{6})_(?P<pick>\d+-\d+-\d+)_to_(?P<place>\d+-\d+-\d+)')
SLOT = re.compile(r'[1-9]\d{0,2}-[1-9]\d{0,2}-[1-9]\d{0,2}')


def now():
    return datetime.now().isoformat(timespec='seconds')


def day_string(value):
    value = str(value)
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        raise ValueError('日期格式应为 YYYY-MM-DD')
    return date.fromisoformat(value).isoformat()


def timestamp(value):
    return datetime.fromisoformat(value).replace(tzinfo=None).isoformat(timespec='microseconds')


def slot_value(slot):
    try:
        value = '-'.join(str(int(v)) for v in (slot['row'], slot.get('col', slot.get('column')), slot['layer']))
        return value if SLOT.fullmatch(value) else ''
    except (KeyError, TypeError, ValueError):
        return ''


def number_from_id(task_id):
    suffix = re.search(r'(?:^|-)(\d+)$', task_id)
    return f'{int(suffix[1]):02}' if suffix else ''


def capture_time(day, directory):
    capture = CAPTURE.fullmatch(directory or '')
    if capture:
        try:
            return datetime.strptime(f'{day} {capture["time"]}', '%Y-%m-%d %H-%M-%S-%f').isoformat(timespec='microseconds')
        except ValueError:
            pass
    return ''


def color_name(value):
    label = str(value).strip()
    if len(label) > 24 or any(not c.isprintable() for c in label) or label == '__custom__':
        raise ValueError('颜色名称最多 24 个可显示字符')
    return label


def source_record(day, directory, doc, unreadable=False):
    capture = CAPTURE.fullmatch(directory)
    task = doc.get('task') or {}
    pick, place = (doc.get(key) or {} for key in ('pick', 'place'))
    start = ''
    if doc.get('started_at') or pick.get('started_at'):
        try:
            start = timestamp(doc.get('started_at') or pick['started_at'])
        except (TypeError, ValueError):
            pass
    pick_slot, place_slot = (task.get(f'{name}_slot') or {} for name in ('pick', 'place'))
    source_warnings = []
    if unreadable:
        source_warnings.append('task.json 暂不可读，时间及格位来自目录名')
    a, b = slot_value(pick_slot), slot_value(place_slot)
    if capture:
        if (a and a != capture['pick']) or (b and b != capture['place']):
            source_warnings.append('JSON 格位与目录名不一致，需核对')
        a, b = a or capture['pick'], b or capture['place']
    result_pick, result_place = (x.get('result') or {} for x in (pick, place))
    return {'source': directory, 'source_time': start, 'task_id': str(task.get('task_id') or ''),
            'task_number': number_from_id(str(task.get('task_id') or '')), 'pick_slot': a, 'place_slot': b,
            'robot_pallet': str(place_slot.get('pallet') or ''), 'robot_station': str(place_slot.get('station') or ''),
            'job_id': str(task.get('job_id') or ''), 'pick_status': str(pick.get('status') or '未知'),
            'place_status': str(place.get('status') or '未知'), 'robot_pick_code': str(result_pick.get('code') or ''),
            'robot_place_code': str(result_place.get('code') or ''),
            'robot_message': ' / '.join(str(x.get('message')) for x in (result_pick, result_place) if x.get('message')),
            'source_warning': '；'.join(source_warnings), 'source_ready': int(bool(doc))}


SCHEMA = '''
CREATE TABLE IF NOT EXISTS box_colors (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS phases (
 id INTEGER PRIMARY KEY, day TEXT NOT NULL, name TEXT NOT NULL, pick_method TEXT NOT NULL,
 place_method TEXT NOT NULL, conditions TEXT NOT NULL, started TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rounds (
 id INTEGER PRIMARY KEY, day TEXT NOT NULL, name TEXT NOT NULL, started TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS records (
 id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, seq INTEGER NOT NULL,
 occurred TEXT NOT NULL, phase_id INTEGER NOT NULL REFERENCES phases(id),
 round_id INTEGER NOT NULL REFERENCES rounds(id),
 task_number TEXT NOT NULL DEFAULT '', pick_slot TEXT NOT NULL DEFAULT '', place_slot TEXT NOT NULL DEFAULT '',
 pallet TEXT NOT NULL DEFAULT '', actual_slot TEXT NOT NULL DEFAULT '',
 occupancy TEXT NOT NULL DEFAULT '', pick_method TEXT NOT NULL, place_method TEXT NOT NULL,
 color TEXT NOT NULL DEFAULT '未知', lower_color TEXT NOT NULL DEFAULT '',
 outcome TEXT NOT NULL DEFAULT '待确认', quality TEXT NOT NULL DEFAULT '未确认',
 excluded INTEGER NOT NULL DEFAULT 0 CHECK(excluded IN (0, 1)),
 debug_confirmed INTEGER NOT NULL DEFAULT 0 CHECK(debug_confirmed IN (0, 1)),
 issue TEXT NOT NULL DEFAULT '', direction TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
 notes TEXT NOT NULL DEFAULT '', incident TEXT NOT NULL DEFAULT '', edited INTEGER NOT NULL DEFAULT 0,
 source TEXT, source_time TEXT NOT NULL DEFAULT '', task_id TEXT NOT NULL DEFAULT '', job_id TEXT NOT NULL DEFAULT '',
 robot_pallet TEXT NOT NULL DEFAULT '', robot_station TEXT NOT NULL DEFAULT '',
 pick_status TEXT NOT NULL DEFAULT '未知', place_status TEXT NOT NULL DEFAULT '未知',
 robot_pick_code TEXT NOT NULL DEFAULT '', robot_place_code TEXT NOT NULL DEFAULT '',
 robot_message TEXT NOT NULL DEFAULT '', source_warning TEXT NOT NULL DEFAULT '', source_ready INTEGER NOT NULL DEFAULT 0,
 UNIQUE(day, seq), UNIQUE(day, source)
);
CREATE TABLE IF NOT EXISTS evidence (
 id INTEGER PRIMARY KEY AUTOINCREMENT, record_id INTEGER NOT NULL REFERENCES records(id), label TEXT NOT NULL,
 file TEXT NOT NULL, kind TEXT NOT NULL, remote_key TEXT,
 export_selected INTEGER NOT NULL DEFAULT 0 CHECK(export_selected IN (0,1)), UNIQUE(record_id, remote_key)
);
'''


def lower_color_hint(history, row):
    slot = row['place_slot']
    if not SLOT.fullmatch(slot):
        return {}
    r, c, layer = slot.split('-')
    if layer == '1':
        return {'status':'not_applicable'}
    prefix = f'{r}-{c}-'
    below = int(layer)-1
    for previous in reversed(history):
        if (previous['phase_id'] != row['phase_id'] or not SLOT.fullmatch(previous['place_slot'])
            or not previous['place_slot'].startswith(prefix)):
            continue
        if any(row.get(key) and previous.get(key) and row[key] != previous[key]
               for key in ('job_id','robot_pallet','robot_station')):
            continue
        prior_layer = int(previous['place_slot'].rsplit('-',1)[1])
        if prior_layer < below:
            break
        if prior_layer != below:
            continue
        if (previous['outcome'] != '待确认' and previous['quality']=='到位' and
            previous['pick_status']!='失败' and previous['place_status']!='未执行' and
            previous['color'] not in ('','未知')):
            return {'status':'inferred','color':previous['color'],'seq':previous['seq'],
                    'task':previous['task_number'],'slot':previous['place_slot']}
        # A newer attempt at this slot leaves prior occupancy uncertain.
        break
    return {}


class RecordConflict(ValueError):
    """A tester is saving a snapshot that is no longer current."""


def check_revision(row, revision):
    if not row or type(revision) is not int or revision != row['revision']:
        raise RecordConflict('这条记录已被其他人修改或关联；你的输入未保存，请先复制草稿，再重新读取记录。')


def audit(actor):
    return {'updated_by': actor, 'updated_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}


class Store:
    def __init__(self, home: Path):
        self.home = home.resolve()
        self.home.mkdir(parents=True, exist_ok=True)
        self.images = self.home / 'evidence'
        self.images.mkdir(exist_ok=True)
        self.db = self.home / 'records.sqlite3'
        with self.connect() as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            conn.executescript(SCHEMA)
        with self.connect(write=True) as conn:
            columns = {column['name'] for column in conn.execute('PRAGMA table_info(records)')}
            for flag in ('excluded', 'debug_confirmed'):
                if flag not in columns:
                    conn.execute(f'ALTER TABLE records ADD COLUMN {flag} INTEGER NOT NULL DEFAULT 0 CHECK({flag} IN (0, 1))')

            for column, definition in (
                ('revision', 'INTEGER NOT NULL DEFAULT 0'),
                ('created_by', "TEXT NOT NULL DEFAULT ''"),
                ('updated_by', "TEXT NOT NULL DEFAULT ''"),
                ('updated_at', "TEXT NOT NULL DEFAULT ''"),
            ):
                if column not in columns:
                    conn.execute(f'ALTER TABLE records ADD COLUMN {column} {definition}')

            columns = {column['name'] for column in conn.execute('PRAGMA table_info(evidence)')}
            if 'export_selected' not in columns:
                conn.execute('ALTER TABLE evidence ADD COLUMN export_selected INTEGER NOT NULL DEFAULT 0 CHECK(export_selected IN (0,1))')

    @contextmanager
    def connect(self, write=False):
        conn = sqlite3.connect(self.db, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        try:
            if write:
                conn.execute('BEGIN IMMEDIATE')
            with conn:
                yield conn
        finally:
            conn.close()

    def _setup(self, conn, day):
        initial = day + 'T00:00:00'
        if not conn.execute('SELECT 1 FROM phases WHERE day=?', (day,)).fetchone():
            conn.execute('INSERT INTO phases(day,name,pick_method,place_method,conditions,started) VALUES (?,?,?,?,?,?)',
                         (day, '默认阶段', PICK_METHODS[0], PLACE_METHODS[1], '', initial))
        if not conn.execute('SELECT 1 FROM rounds WHERE day=?', (day,)).fetchone():
            conn.execute('INSERT INTO rounds(day,name,started) VALUES (?,?,?)', (day, '第 1 轮', initial))

    def _active(self, conn, table, day, occurred):
        return conn.execute(f'SELECT * FROM {table} WHERE day=? AND started<=? ORDER BY started DESC,id DESC LIMIT 1',
                            (day, occurred)).fetchone()

    def _insert(self, conn, day, occurred, **fields):
        self._setup(conn, day)
        phase = self._active(conn, 'phases', day, occurred)
        # Reserve the original foreign key so existing databases can be used as-is.
        legacy_round = conn.execute('SELECT id FROM rounds WHERE day=? ORDER BY id LIMIT 1', (day,)).fetchone()
        seq, = conn.execute('SELECT COALESCE(MAX(seq), 0)+1 FROM records WHERE day=?', (day,)).fetchone()
        values = {'day': day, 'occurred': occurred, 'seq': seq, 'phase_id': phase['id'], 'round_id': legacy_round['id'],
                  'pick_method': phase['pick_method'], 'place_method': phase['place_method'], **fields}
        cols = ','.join(values)
        return conn.execute(f'INSERT INTO records ({cols}) VALUES ({",".join("?" for _ in values)})',
                            tuple(values.values())).lastrowid

    def add_phase(self, day, payload):
        day = day_string(day)
        start = timestamp(payload.get('started') or now())
        if start[:10] != day:
            raise ValueError('阶段生效时间须属于所选日期')
        name = str(payload.get('name', '')).strip()[:80]
        if not name:
            raise ValueError('请填写名称')
        with self.connect(write=True) as conn:
            self._setup(conn, day)
            pick = str(payload.get('pick_method', '')).strip()[:80]
            place = str(payload.get('place_method', '')).strip()[:80]
            if not pick or not place:
                raise ValueError('请填写本阶段的拆垛和码垛方式')
            conn.execute('INSERT INTO phases(day,name,pick_method,place_method,conditions,started) VALUES (?,?,?,?,?,?)',
                         (day, name, pick, place, str(payload.get('conditions', ''))[:2000], start))

    def setup(self, day):
        with self.connect(write=True) as conn:
            self._setup(conn, day)
            return {'phases': [dict(x) for x in conn.execute('SELECT * FROM phases WHERE day=? ORDER BY started,id', (day,))]}

    def ingest(self, day, sources):
        added = updated = 0
        with self.connect(write=True) as conn:
            for fields in sources:
                existing = conn.execute('SELECT id,edited,source_ready FROM records WHERE day=? AND source=?',
                                        (day, fields['source'])).fetchone()
                if existing and existing['source_ready'] and not fields['source_ready']:
                    continue
                if existing:
                    partial = {k: v for k, v in fields.items() if k not in {'source', 'task_number', 'pick_slot', 'place_slot'}}
                    if not existing['edited']:
                        partial.update({k: fields[k] for k in ('task_number', 'pick_slot', 'place_slot')})
                        if captured := capture_time(day,fields['source']):
                            partial['occurred'] = captured
                    self._update(conn, existing['id'], partial)
                    updated += 1
                else:
                    occurred = capture_time(day,fields['source']) or day + 'T00:00:00'
                    self._insert(conn, day, occurred, **fields)
                    added += 1
        return {'added': added, 'refreshed': updated}

    @staticmethod
    def _update(conn, rid, fields):
        conn.execute(f'UPDATE records SET {",".join(k+"=?" for k in fields)} WHERE id=?', (*fields.values(), rid))

    def save(self, payload, rid=None, *, actor=None):
        day = day_string(payload['day'])
        occurred = timestamp(payload['occurred'])
        if occurred[:10] != day:
            raise ValueError('测试时间须属于所选日期')
        fields = {key: str(payload.get(key, '')).strip() for key in (
            'task_number', 'pick_slot', 'place_slot', 'pick_method', 'place_method',
            'color', 'lower_color', 'outcome', 'issue', 'direction', 'description', 'notes')}
        for k in ('pick_slot', 'place_slot'):
            if fields[k] and not SLOT.fullmatch(fields[k]):
                raise ValueError('格位使用行-列-层，例如 1-2-3')
        if fields['outcome'] == '异常':
            fields['outcome'] = '执行异常'
        if fields['outcome'] == '放置失败' and fields['issue'] == '抓取失败':
            fields['outcome'] = '执行异常'
        if fields['outcome'] not in OUTCOMES:
            raise ValueError('请选择现场结果')
        if fields['outcome'] != '放置失败':
            fields['direction'] = ''
        unplaced = fields['issue'] in ('抓取失败', '放置未执行')
        fields['quality'] = PLACEMENT_QUALITY.get(fields['outcome'], '未放置' if unplaced else '未确认')
        fields['color'] = color_name(fields['color']) or '未知'
        fields['lower_color'] = color_name(fields['lower_color'])
        if fields['outcome'] not in ('待确认', '执行异常') and not all(fields[k] for k in ('pick_slot', 'place_slot')):
            raise ValueError('请填写取箱、放箱位置')
        fields = {k: v[:4000] if k in ('description', 'notes') else v[:100] for k, v in fields.items()}
        fields.update(occurred=occurred, edited=1)
        if 'record_usage' in payload:
            usage = payload['record_usage']
            if not isinstance(usage, str) or usage not in RECORD_USAGES or (usage == 'legacy' and rid is None):
                raise ValueError('无效的记录用途')
            fields.update(excluded=int(usage != 'formal'), debug_confirmed=int(usage == 'debug'))
        elif 'excluded' in payload:
            if type(payload['excluded']) is not bool:
                raise ValueError('统计范围必须为勾选或取消勾选')
            fields['excluded'] = int(payload['excluded'])
            if not payload['excluded']:
                fields['debug_confirmed'] = 0
        photo_flags = payload.get('photo_flags', {})
        if not isinstance(photo_flags, dict) or any(not isinstance(key, str) or not key.isascii() or not key.isdecimal() or len(key)>18
                                                   or type(value) is not bool for key,value in photo_flags.items()):
            raise ValueError('照片导出标记无效')
        if rid is None and photo_flags:
            raise ValueError('请先保存照片所属记录')
        with self.connect(write=True) as conn:
            self._setup(conn, day)
            if payload.get('phase_id'):
                phase = conn.execute('SELECT id FROM phases WHERE day=? AND id=?', (day, int(payload['phase_id']))).fetchone()
                if not phase:
                    raise ValueError('无效的阶段')
                fields['phase_id'] = phase['id']
            conn.executemany('INSERT OR IGNORE INTO box_colors(name) VALUES (?)',
                             ((name,) for name in (fields['color'], fields['lower_color']) if name and name not in COLORS))
            if rid is None:
                # The occurrence time is passed separately so offline records get the correct defaults.
                fields.pop('occurred')
                if actor:
                    fields.update(audit(actor), created_by=actor, revision=1)
                return self._insert(conn, day, occurred, **fields)
            previous = conn.execute('SELECT * FROM records WHERE id=? AND day=?', (rid, day)).fetchone()
            if actor:
                check_revision(previous, payload.get('revision'))
            if not previous:
                raise ValueError('本日期没有这条记录')
            if payload.get('record_usage') == 'legacy' and record_usage(previous) != 'legacy':
                raise ValueError('该记录用途已变更，请重新打开编辑窗口')
            if fields['outcome'] == '执行异常' and not unplaced:
                if previous['outcome'] in ('异常', '执行异常') or legacy_unplaced(previous):
                    fields['quality'] = previous['quality']
            for image_id, selected in photo_flags.items():
                changed = conn.execute("UPDATE evidence SET export_selected=? WHERE id=? AND record_id=? AND kind IN ('pick','place')",
                                       (int(selected),int(image_id),rid)).rowcount
                if not changed:
                    raise ValueError('机器人照片不属于当前记录，请重新打开编辑窗口')
            fields['revision'] = previous['revision'] + 1
            if actor:
                fields.update(audit(actor), created_by=previous['created_by'] or actor)
            self._update(conn, rid, fields)
            return rid

    def rows(self, day, infer=True):
        day = day_string(day)
        with self.connect() as conn:
            rows = [dict(x) for x in conn.execute('''SELECT r.*, p.name phase, p.conditions
                    FROM records r JOIN phases p ON p.id=r.phase_id
                    WHERE r.day=? ORDER BY r.occurred,r.seq''', (day,))]
            images = defaultdict(list)
            for item in conn.execute('SELECT e.* FROM evidence e JOIN records r ON r.id=e.record_id WHERE r.day=? ORDER BY e.id', (day,)):
                images[item['record_id']].append(dict(item))
        for row in rows:
            row['evidence'] = images[row['id']]
            row['record_usage'] = record_usage(row)
            if legacy_unplaced(row):
                row['outcome'] = '执行异常'
                row['quality'] = '未放置'
            elif row['outcome'] == '异常':
                row['outcome'] = '执行异常'
            row['occurred'] = capture_time(day,row['source']) or row['occurred']
            for legacy in ('pallet','actual_slot','occupancy','incident'):
                del row[legacy]
            del row['round_id']
        rows.sort(key=lambda row:(row['occurred'],row['seq']))
        if infer:
            history = defaultdict(list)
            for row in rows:
                column = (row['phase_id'],row['place_slot'].rsplit('-',1)[0])
                earlier = history[column]
                hint = lower_color_hint(earlier,row)
                row['lower_hint'] = hint
                row['lower_report'] = ('不适用' if hint.get('status')=='not_applicable'
                                       else row['lower_color'] or hint.get('color','未记录'))
                earlier.append(row)
        return rows

    def preview_lower(self, day, payload):
        rows = self.rows(day,infer=False)
        rid = int(payload.get('id') or 0)
        saved = next((row for row in rows if row['id']==rid),{})
        target = {**saved,'place_slot':str(payload['place_slot']), 'phase_id':int(payload['phase_id'])}
        occurred = saved['occurred'] if saved.get('source') else timestamp(payload['occurred'])
        if occurred[:10] != day:
            return {}
        position = (occurred,saved.get('seq',float('inf')))
        return lower_color_hint([row for row in rows if row['id']!=rid and (row['occurred'],row['seq'])<position],target)

    def colors(self):
        with self.connect() as conn:
            prior = {row[0] for row in conn.execute("SELECT name FROM box_colors UNION SELECT color FROM records UNION SELECT lower_color FROM records") if row[0]}
        return [*COLORS,*sorted(prior.difference(COLORS))]

    def link(self, day, manual_id, auto_id, *, actor=None, revision=None, auto_revision=None):
        with self.connect(write=True) as conn:
            manual = conn.execute('SELECT * FROM records WHERE day=? AND id=?', (day, manual_id)).fetchone()
            auto = conn.execute('SELECT * FROM records WHERE day=? AND id=?', (day, auto_id)).fetchone()
            if actor:
                check_revision(manual, revision)
                check_revision(auto, auto_revision)
            if not manual or manual['source'] or not auto or not auto['source']:
                raise ValueError('请关联手工记录与一条机器人记录')
            if auto['edited'] or auto['outcome'] != '待确认':
                raise ValueError('该机器人记录已有人工填写，请先核对两条记录')
            if (manual['pick_slot'], manual['place_slot']) != (auto['pick_slot'], auto['place_slot']):
                raise ValueError('两条记录的取放位置不一致')
            keys = ('source','source_time','task_id','job_id','robot_pallet','robot_station','pick_status','place_status',
                    'robot_pick_code','robot_place_code','robot_message','source_warning','source_ready')
            updates = {key: auto[key] for key in keys}
            if not manual['task_number']:
                updates['task_number'] = auto['task_number']
            conn.execute('UPDATE evidence SET record_id=? WHERE record_id=?', (manual_id, auto_id))
            conn.execute('DELETE FROM records WHERE id=?', (auto_id,))
            updates['revision'] = manual['revision'] + 1
            if actor:
                updates.update(audit(actor), created_by=manual['created_by'] or actor)
            self._update(conn, manual_id, updates)

    def image(self, evidence_id):
        with self.connect() as conn:
            item = conn.execute('SELECT * FROM evidence WHERE id=?', (evidence_id,)).fetchone()
            return dict(item) if item else None


def candidates(rows, row):
    same = [other for other in rows if other['source'] and not other['edited'] and
            (row['pick_slot'], row['place_slot']) == (other['pick_slot'], other['place_slot']) and
            row['pick_slot'] and row['place_slot']]
    target = datetime.fromisoformat(row['occurred'])
    return sorted(same, key=lambda r: abs((datetime.fromisoformat(r['occurred'])-target).total_seconds()))[:8]


RECORD_USAGES = {'formal': '正式测试', 'debug': '调试', 'legacy': '历史排除，待核实'}


def record_usage(row):
    if not row['excluded']:
        return 'formal'
    return 'debug' if row['debug_confirmed'] else 'legacy'


FILTERS = ('task_number', 'color', 'phase_id', 'issue', 'pick_method', 'place_method', 'route',
           'excluded', 'record_usage', 'omit_debug', 'mode')
MODES = ('放置错误', '放置失败', '待确认', '机器人放置失败', '机器人抓放失败', '执行异常')


def outcome_label(value):
    return {'放置成功': '放置到位', '放置失败': '放置未到位', '放置错误': '放置未到位'}.get(value, value)


def legacy_unplaced(row):
    return row['outcome'] == '放置失败' and (row['quality'] == '未放置' or row['issue'] == '抓取失败')


def is_error(row):
    return row['outcome'] == '放置失败'


def execution_anomaly(row):
    return row['outcome'] in ('执行异常','异常')


def route_label(row):
    return f"{row['pick_slot'] or '未填写'} → {row['place_slot'] or '未填写'}"


def filtered(rows, query):
    if query.get('omit_debug') == '1':
        rows = [row for row in rows if row['record_usage'] != 'debug']
    for key in FILTERS:
        if key in ('mode', 'omit_debug'):
            continue
        if query.get(key):
            wanted = '' if query[key] == '__empty__' else str(query[key])
            if key == 'route':
                rows = [r for r in rows if route_label(r) == wanted]
            else:
                rows = [r for r in rows if str(r[key]) == wanted]
    predicate = {'放置成功': lambda r: r['outcome'] == '放置成功', '放置错误': is_error, '放置失败': lambda r: r['outcome'] == '放置失败',
                 '机器人抓放失败': lambda r: '失败' in (r['pick_status'],r['place_status']), '待确认': lambda r: r['outcome'] == '待确认',
                 '机器人放置失败': lambda r: r['place_status'] == '失败', '执行异常': execution_anomaly}.get(query.get('mode'))
    return [r for r in rows if predicate(r)] if predicate else rows


def metrics(rows):
    total = len(rows)
    debug = [row for row in rows if row['record_usage'] == 'debug']
    legacy = [row for row in rows if row['record_usage'] == 'legacy']
    rows = [row for row in rows if not row.get('excluded')]
    formal_anomalies = sum(execution_anomaly(row) for row in rows)
    debug_anomalies = sum(execution_anomaly(row) for row in debug)
    legacy_anomalies = sum(execution_anomaly(row) for row in legacy)
    confirmed = [r for r in rows if r['outcome'] != '待确认']
    ok = sum(r['quality'] == '到位' for r in confirmed)
    bad = sum(r['quality'] == '未到位' for r in confirmed)
    success = sum(r['outcome']=='放置成功' for r in rows)
    failed = sum(r['outcome']=='放置失败' for r in rows)
    decided = success + failed
    return {'放置成功':success, '放置失败':failed, '总记录': total, '纳入统计': len(rows), '不计入统计': total-len(rows), '待确认': len(rows)-len(confirmed), '抓取成功': sum(r['pick_status']=='成功' for r in rows),
            '抓取失败': sum(r['pick_status']=='失败' for r in rows), '已放置': ok+bad,
            '到位': ok, '未到位': bad, '未放置': sum(r['quality']=='未放置' for r in confirmed),
            '执行异常': formal_anomalies, '放置错误': sum(is_error(r) for r in rows),
            '调试记录': len(debug), '历史排除': len(legacy),
            '执行异常合计': formal_anomalies + debug_anomalies + legacy_anomalies,
            '调试执行异常': debug_anomalies, '历史排除执行异常': legacy_anomalies,
            '到位率': f'{success}/{decided} · {success/decided:.2%}' if decided else '0/0 · —'}


GROUPS = {'取箱 → 放箱': ('route',), '阶段': ('phase',), '拆垛方式': ('pick_method',), '码垛方式': ('place_method',),
          '当前箱色': ('color',),
          '问题类别': ('issue',)}


def summaries(rows):
    rows = [row for row in rows if not row.get('excluded')]
    data = []
    for label, keys in GROUPS.items():
        grouped = defaultdict(list)
        for r in rows:
            group = tuple(route_label(r) if k == 'route' else str(r[k]) for k in keys)
            grouped[group].append(r)
        for group, subset in sorted(grouped.items()):
            data.append({'dimension': label, 'group': ' / '.join(v or '未填写' for v in group), 'values': {k: v or '__empty__' for k, v in zip(keys, group)}, **metrics(subset)})
    return data


def csv_data(headers, rows):
    def safe(value):
        if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
            return "'" + value
        return value
    stream = io.StringIO(newline='')
    writer = csv.writer(stream)
    writer.writerow(headers)
    writer.writerows([safe(v) for v in row] for row in rows)
    return stream.getvalue().encode('utf-8-sig')
