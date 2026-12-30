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
COLORS = ('黄色', '蓝色', '灰色', '粉色', '黑色', '白色', '未知')
PICK_METHODS = ('双臂直抓', '侧拉式抓')
PLACE_METHODS = ('双臂直放', '侧推式放')
OUTCOMES = ('待确认', '放置成功', '放置失败', '执行异常')
FAILURE_REASONS = ('放偏', '其他')
PLACEMENT_QUALITY = {'放置成功': '到位', '放置失败': '未到位', '待确认': '未确认'}
ISSUES = ('手动停止', '步骤超时', '感知／复核异常', '空箱位／目标占用', '底盘／导航失败', '抓取失败', '放置失败', '其他')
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
    capture = CAPTURE.fullmatch(directory or '') or re.fullmatch(
        r'(?P<time>\d{2}-\d{2}-\d{2}-\d{6})_pf_[a-f0-9]{32}', directory or '')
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
    a, b = slot_value(pick_slot), slot_value(place_slot)
    source_warnings = []
    if doc.get('station_log'):
        source_warnings.append(f'站点日志：{doc["station_log"]}')
    if doc.get('palletflow') and not doc.get('paths'):
        source_warnings.append('暂无可确认关联的感知目录，可通过全天下载查看原始数据')
    if doc.get('palletflow') and (not a or not b):
        source_warnings.append('作业记录缺少取放格位，请现场核对')
    if unreadable:
        source_warnings.append('task.json 暂不可读，时间及格位来自目录名')
    if capture:
        if (a and a != capture['pick']) or (b and b != capture['place']):
            source_warnings.append('JSON 格位与目录名不一致，需核对')
        a, b = a or capture['pick'], b or capture['place']
    result_pick, result_place = (x.get('result') or {} for x in (pick, place))
    pick_status = str(pick.get('status') or '未知')
    place_status = str(place.get('status') or '未知')
    pick_code = str(result_pick.get('code') or '')
    place_code = str(result_place.get('code') or '')
    messages = [str((x.get('result') or {}).get('message') or x.get('message')).strip()
                for x in (pick, place) if (x.get('result') or {}).get('message') or x.get('message')]
    messages = [message for message in messages if message.casefold() not in ('ok', 'success', 'successful')]
    robot_message = ' / '.join(messages)
    failed_step = bool(doc.get('step_failed')) or bool(
        re.search(r'(?:execute_(?:pick|place)|[a-z][a-z0-9_]*)\s*步骤失败', robot_message, re.IGNORECASE))
    explicit_timeout = bool(
        re.search(r'步骤.{0,12}超时|\btimeout\b|timed out|exceeded its deadline|0x010E0011', robot_message, re.IGNORECASE))
    explicit_stop = (
        bool(doc.get('manual_stop'))
        or pick_status == '中断'
        or place_status == '中断'
        or bool(re.search(
            r'手动停止|manual(?:ly)?[_ -]?stop|执行已中断|执行已停止|站位动作已收到停止请求|0x010E0023|the call was canceled',
            robot_message,
            re.IGNORECASE,
        ))
    )
    explicit_chassis = bool(
        re.search(r'底盘任务执行失败|底盘任务已取消|(?:nav_to_|advance_to_)[a-z0-9_]*\s*步骤失败', robot_message, re.IGNORECASE))
    explicit_empty_or_occupied = (
        not doc.get('pick_empty_skipped')
        and (
            pick_code == 'STATION-PICK-EMPTY'
            or bool(re.search(
                r'STATION-PICK-EMPTY|未在目标箱位检测到待抓取的箱体|目标位置占用|目标箱位(?:已被)?占用|slot.?occupied',
                robot_message,
                re.IGNORECASE,
            ))
        )
    )
    explicit_perception = (
        pick_code == 'POST_PROCESS'
        or place_code == 'POST_PROCESS'
        or bool(re.search(
            r'现场感知失败|感知失败|layer1\s+occupancy\s+failed|持箱复核失败|放箱复核失败|放箱后未确认箱体入槽|'
            r'重新感知后.{0,16}没有可用路点|目标下方未检测到支撑箱|目标箱位缺少.{0,12}角点|STATION-POST_PROCESS',
            robot_message,
            re.IGNORECASE,
        ))
    )
    pick_failed = pick_status == '失败' or bool(
        re.search(r'execute_pick\s*步骤失败|拆垛抓取失败', robot_message, re.IGNORECASE))
    place_failed = place_status == '失败' or bool(
        re.search(r'execute_place\s*步骤失败|STATION-PLACE-MOTION|未确认放箱动作完成|放箱结果未确认', robot_message, re.IGNORECASE))
    confirmed_error = (pick_status in ('失败', '中断') or place_status in ('失败', '中断') or failed_step
                       or explicit_timeout or explicit_stop or explicit_chassis
                       or explicit_empty_or_occupied or explicit_perception)
    issue = ''
    if confirmed_error and explicit_stop:
        issue = '手动停止'
    elif confirmed_error and explicit_timeout:
        issue = '步骤超时'
    elif confirmed_error and explicit_chassis:
        issue = '底盘／导航失败'
    elif confirmed_error and explicit_empty_or_occupied:
        issue = '空箱位／目标占用'
    elif confirmed_error and explicit_perception:
        issue = '感知／复核异常'
    elif confirmed_error and pick_failed:
        issue = '抓取失败'
    elif confirmed_error and place_failed:
        issue = '放置失败'
    error_codes = [code for code in (pick_code, place_code) if code]
    description = robot_message
    missing_codes = [code for code in error_codes if code not in description]
    if missing_codes:
        suffix = '错误码：' + '、'.join(missing_codes)
        description = f'{description}（{suffix}）' if description else suffix
    if confirmed_error and not description:
        failed_actions = [label for status, label in ((pick_status, '抓取'), (place_status, '放置'))
                          if status in ('失败', '中断')]
        label = '、'.join(failed_actions) if failed_actions else '机器人作业'
        description = f'{label}执行失败或中断；机器人未提供详细报错。'
    color_hint = doc.get('color_hint') if isinstance(doc.get('color_hint'), dict) else {}
    suggested_color = color_name(color_hint.get('color', ''))
    color_hint_text = str(color_hint.get('message') or '')[:200]
    return {'source': directory, 'source_time': start, 'task_id': str(task.get('task_id') or ''),
            'task_number': number_from_id(str(task.get('task_id') or '')), 'pick_slot': a, 'place_slot': b,
            'robot_pallet': str(place_slot.get('pallet') or ''), 'robot_station': str(place_slot.get('station') or ''),
            'job_id': str(task.get('job_id') or ''), 'pick_status': pick_status,
            'robot_pick_method': pick['method'] if pick.get('method') in PICK_METHODS else '',
            'robot_place_method': place['method'] if place.get('method') in PLACE_METHODS else '',
            'suggested_color': suggested_color, 'color_hint': color_hint_text,
            'place_status': place_status, 'robot_pick_code': pick_code,
            'robot_place_code': place_code,
            'robot_message': robot_message,
            'outcome': '执行异常' if confirmed_error else '待确认',
            'issue': issue, 'description': description if confirmed_error else '',
            'source_warning': '；'.join(source_warnings), 'source_ready': int(bool(doc)),
            **({'source_aliases': doc['source_aliases']} if doc.get('source_aliases') else {})}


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
CREATE TABLE IF NOT EXISTS record_source_aliases (
 day TEXT NOT NULL, alias TEXT NOT NULL, source TEXT NOT NULL, PRIMARY KEY(day, alias)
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


def initial_occupancy(text):
    text = str(text).strip()
    if text == '空盘':
        return []
    if shape := re.fullmatch(r'([1-9]\d?)\s*[xX×]\s*([1-9]\d?)\s*[xX×]\s*([1-9]\d?)', text):
        rows, cols, layers = map(int, shape.groups())
        if rows * cols * layers <= 1000:
            return [f'{r}-{c}-{z}' for r in range(1, rows + 1) for c in range(1, cols + 1)
                    for z in range(1, layers + 1)]
    slots = re.split(r'[\s,，、]+', text)
    if len(slots) <= 1000 and all(SLOT.fullmatch(slot) for slot in slots):
        return sorted(set(slots))
    raise ValueError('初始箱位请填「空盘」、满盘尺寸（如 3×3×4）或各个格位（如 1-1-1，1-2-1），最多 1000 个格位')


def tray_dimension(payload, key):
    value = str(payload.get(key, 3)).strip()
    if not re.fullmatch(r'[1-9]\d?', value):
        raise ValueError('托盘每层行数、列数须为 1 至 99 的整数')
    return int(value)


def current_round(history, target):
    if not target.get('job_id'):
        return []
    same_job = [row for row in history if row['job_id'] == target['job_id']]
    seen = set()
    previous_number = None
    start = 0
    for index, row in enumerate([*same_job, target]):
        number = row['task_number']
        pick, place = row['pick_slot'], row['place_slot']
        if not (re.fullmatch(r'[0-9]{1,12}', number) and SLOT.fullmatch(pick) and SLOT.fullmatch(place)):
            continue
        number = int(number)
        route = number, pick, place
        # A repeated route after the queue wraps bounds a new likely round. Same-task retries stay together.
        if previous_number is not None and number < previous_number and route in seen:
            start = index
        seen.add(route)
        previous_number = number
    return same_job[start:]


def method_hint(side, saved, slot, initial, history, tray_rows, tray_cols):
    direct, lateral = PICK_METHODS if side == 'pick' else PLACE_METHODS
    if logged := saved.get(f'robot_{side}_method'):
        return {'method': logged, 'source': 'log'}
    if saved.get(f'{side}_status') == '未执行':
        return {'reason': '机器人日志显示该动作未执行'}
    if not SLOT.fullmatch(slot):
        return {'reason': '缺少有效格位'}
    r, c, layer = map(int, slot.split('-'))
    standard = initial is None and bool(re.search(r'_pf_[a-f0-9]{32}$', saved.get('source') or ''))
    if standard or initial is not None:
        if r > tray_rows or c > tray_cols:
            return {'reason': f'{slot} 超出托盘每层 {tray_rows} 行 × {tray_cols} 列，请核对格位或阶段设置'}
    if standard:
        # Start with a full pick row and assume placement fills from column 1.
        columns = range(1, tray_cols + 1) if side == 'pick' else range(1, c)
        initial = [f'{r}-{col}-{layer}' for col in columns]
    if initial is None:
        return {'reason': '本阶段未设置初始箱位'}
    occupied = set(initial)
    uncertain = set()
    unverified_neighbors = set()
    batch = saved.get('job_id')
    expected_neighbor = f'{r}-{c - 1}-{layer}' if standard and side == 'place' and c > 1 else None
    for row in history:
        # A stage describes one physical batch. Mixing job lists can indicate a reset.
        if row['job_id']:
            if batch and row['job_id'] != batch:
                return {'reason': '本阶段包含多个作业，初始箱位需重新确认'}
            batch = row['job_id']
        status = row[f'{side}_status']
        if status == '未执行' and row['outcome'] != '放置成功':
            continue
        prior = row[f'{side}_slot']
        if not SLOT.fullmatch(prior):
            if standard:
                continue  # Unknown past positions do not establish which neighbor changed.
            return {'reason': '前序记录缺少格位'}
        confirmed = row['outcome'] == '放置成功' or (side == 'pick' and row['outcome'] == '放置失败'
                                                      and row['issue'] != '抓取失败')
        if standard and row['outcome'] == '待确认' and status == '成功':
            confirmed = True
        unverified_neighbors.discard(prior)
        if confirmed and status not in ('失败', '未执行', '中断', '执行中'):
            uncertain.discard(prior)
            if side == 'pick':
                occupied.discard(prior)
            else:
                occupied.add(prior)
        elif prior == expected_neighbor and (row['outcome'] == '待确认' or
                                              (row['outcome'] == '放置失败' and row['issue'] == '放偏')) and status not in ('失败', '中断', '执行中'):
            occupied.add(prior)
            unverified_neighbors.add(prior)
        else:
            uncertain.add(prior)
    neighbors = [f'{r}-{col}-{layer}' for col in (c - 1, c + 1) if 1 <= col <= tray_cols]
    if uncertain.intersection([slot, *neighbors]):
        return {'reason': '目标格或相邻格的前序结果待核对'}
    if (slot in occupied) != (side == 'pick'):
        return {'reason': '目标格的箱位状态与本次动作不符'}
    occupied_neighbors = [neighbor for neighbor in neighbors if neighbor in occupied]
    if len(occupied_neighbors) == 2:
        return {'reason': '左右相邻格都有箱，需现场确认'}
    neighbor = '、'.join(occupied_neighbors)
    reason = f'{slot} 相邻格 {neighbor} 有箱' if neighbor else f'{slot} 同排同层左右邻格为空'
    if standard:
        reason = (f'按 {tray_cols} 列满排拆垛推测，' if side == 'pick' else '按本轮从第 1 列开始码垛推测，') + reason
        if unverified_neighbors.intersection(neighbors):
            reason = f'按本轮码放顺序推测 {neighbor} 有箱，邻箱实际位置待核对'
    return {'method': lateral if neighbor else direct, 'source': 'layout', 'reason': reason}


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
                ('robot_pick_method', "TEXT NOT NULL DEFAULT ''"),
                ('robot_place_method', "TEXT NOT NULL DEFAULT ''"),
                ('suggested_color', "TEXT NOT NULL DEFAULT ''"),
                ('color_hint', "TEXT NOT NULL DEFAULT ''"),
            ):
                if column not in columns:
                    conn.execute(f'ALTER TABLE records ADD COLUMN {column} {definition}')

            columns = {column['name'] for column in conn.execute('PRAGMA table_info(phases)')}
            if 'initial_slots' not in columns:
                conn.execute("ALTER TABLE phases ADD COLUMN initial_slots TEXT NOT NULL DEFAULT ''")
            for column in ('tray_rows', 'tray_cols'):
                if column not in columns:
                    conn.execute(f'ALTER TABLE phases ADD COLUMN {column} INTEGER NOT NULL DEFAULT 3')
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
            tray_rows, tray_cols = (tray_dimension(payload, key) for key in ('tray_rows', 'tray_cols'))
            initial_slots = ''
            if payload.get('infer_methods') == 'on':
                layout = {side: initial_occupancy(payload.get(f'initial_{side}', '')) for side in ('pick', 'place')}
                for slot in (*layout['pick'], *layout['place']):
                    row, col, _ = map(int, slot.split('-'))
                    if row > tray_rows or col > tray_cols:
                        raise ValueError(f'初始箱位 {slot} 超出托盘每层 {tray_rows} 行 × {tray_cols} 列')
                initial_slots = json.dumps(layout)
            conn.execute('INSERT INTO phases(day,name,pick_method,place_method,conditions,started,initial_slots, tray_rows, tray_cols) '
                         'VALUES (?,?,?,?,?,?,?,?,?)', (day, name, pick, place, str(payload.get('conditions', ''))[:2000],
                         start, initial_slots, tray_rows, tray_cols))

    def update_phase(self, day, payload):
        day = day_string(day)
        phase_id = int(payload.get('phase_id') or 0)
        start = timestamp(payload.get('started') or now())
        if start[:10] != day:
            raise ValueError('阶段生效时间须属于所选日期')
        name = str(payload.get('name', '')).strip()[:80]
        if not name:
            raise ValueError('请填写名称')
        pick = str(payload.get('pick_method', '')).strip()[:80]
        place = str(payload.get('place_method', '')).strip()[:80]
        if not pick or not place:
            raise ValueError('请填写本阶段的拆垛和码垛方式')
        tray_rows, tray_cols = (tray_dimension(payload, key) for key in ('tray_rows', 'tray_cols'))
        initial_slots = ''
        if payload.get('infer_methods') == 'on':
            layout = {side: initial_occupancy(payload.get(f'initial_{side}', '')) for side in ('pick', 'place')}
            for slot in (*layout['pick'], *layout['place']):
                row, col, _ = map(int, slot.split('-'))
                if row > tray_rows or col > tray_cols:
                    raise ValueError(f'初始箱位 {slot} 超出托盘每层 {tray_rows} 行 × {tray_cols} 列')
            initial_slots = json.dumps(layout)
        with self.connect(write=True) as conn:
            phases = conn.execute('SELECT id FROM phases WHERE day=? ORDER BY started,id', (day,)).fetchall()
            if not phases:
                raise ValueError('找不到要编辑的阶段，请刷新后重试')
            is_default = int(phases[0]['id']) == phase_id
            exists = conn.execute('SELECT 1 FROM phases WHERE day=? AND id=?', (day, phase_id)).fetchone()
            if not exists:
                raise ValueError('找不到要编辑的阶段，请刷新后重试')
            if is_default:
                start = day + 'T00:00:00'
            conn.execute('UPDATE phases SET name=?,pick_method=?,place_method=?,conditions=?,started=?,initial_slots=?,tray_rows=?,tray_cols=? '
                         'WHERE day=? AND id=?',
                         (name, pick, place, str(payload.get('conditions', ''))[:2000], start, initial_slots,
                          tray_rows, tray_cols, day, phase_id))

    def delete_phase(self, day, phase_id, replacement_phase_id=None):
        day = day_string(day)
        phase_id = int(phase_id or 0)
        with self.connect(write=True) as conn:
            phases = conn.execute('SELECT id FROM phases WHERE day=? ORDER BY started,id', (day,)).fetchall()
            if not phases or int(phases[0]['id']) == phase_id:
                raise ValueError('默认阶段不能删除')
            phase = conn.execute('SELECT id FROM phases WHERE day=? AND id=?', (day, phase_id)).fetchone()
            if not phase:
                raise ValueError('找不到要删除的阶段，请刷新后重试')
            count, = conn.execute('SELECT COUNT(*) FROM records WHERE day=? AND phase_id=?', (day, phase_id)).fetchone()
            replacement_id = int(replacement_phase_id or 0)
            if count:
                replacement = conn.execute('SELECT id FROM phases WHERE day=? AND id=?', (day, replacement_id)).fetchone()
                if not replacement or replacement_id == phase_id:
                    raise ValueError(f'该阶段已有 {count} 条记录，请选择其他阶段接收这些记录后再删除')
                conn.execute('UPDATE records SET phase_id=? WHERE day=? AND phase_id=?',
                             (replacement_id, day, phase_id))
            conn.execute('DELETE FROM phases WHERE day=? AND id=?', (day, phase_id))
            return {'deleted': True, 'reassigned': count}

    def setup(self, day):
        with self.connect(write=True) as conn:
            self._setup(conn, day)
            return {'phases': [dict(x) for x in conn.execute(
                'SELECT p.*, (SELECT COUNT(*) FROM records r WHERE r.day=p.day AND r.phase_id=p.id) AS record_count '
                'FROM phases p WHERE p.day=? ORDER BY p.started,p.id', (day,))]}

    def ingest(self, day, sources):
        added = updated = 0
        with self.connect(write=True) as conn:
            for fields in sources:
                aliases = fields.get('source_aliases', ())
                source = fields['source']
                if aliases or re.search(r'_pf_[a-f0-9]{32}$', source):
                    names = (source, *aliases)
                    for name in names:
                        candidate = conn.execute('SELECT source FROM record_source_aliases WHERE day=? AND alias=?',
                                                 (day, name)).fetchone()
                        candidate = candidate['source'] if candidate else name
                        if conn.execute('SELECT 1 FROM records WHERE day=? AND source=?', (day, candidate)).fetchone():
                            source = candidate
                            break
                    fields = {k: v for k, v in fields.items() if k != 'source_aliases'}
                    fields['source'] = source
                    if aliases:
                        conn.executemany('INSERT OR IGNORE INTO record_source_aliases VALUES (?, ?, ?)',
                                         ((day, name, source) for name in names if name != source))
                existing = conn.execute('SELECT id,edited,source_ready,pick_slot,place_slot FROM records WHERE day=? AND source=?',
                                        (day, source)).fetchone()
                if existing and existing['source_ready'] and not fields['source_ready']:
                    continue
                if existing:
                    partial = {k: v for k, v in fields.items() if k not in {'source', 'task_number', 'pick_slot', 'place_slot'}}
                    if not partial.get('suggested_color') and not partial.get('color_hint'):
                        partial.pop('suggested_color', None)
                        partial.pop('color_hint', None)
                    for slot in ('pick_slot', 'place_slot'):
                        if fields[slot] and (not existing['edited'] or not existing[slot]):
                            partial[slot] = fields[slot]
                    if existing['edited']:
                        for key in ('outcome', 'issue', 'description'):
                            partial.pop(key, None)
                    if not existing['edited']:
                        partial['task_number'] = fields['task_number']
                        if captured := capture_time(day,fields['source']):
                            partial['occurred'] = captured
                    self._update(conn, existing['id'], partial)
                    updated += 1
                else:
                    occurred = capture_time(day,fields['source']) or day + 'T00:00:00'
                    if re.search(r'_pf_[a-f0-9]{32}$', source):
                        fields = {**fields, 'pick_method': '', 'place_method': ''}
                    self._insert(conn, day, occurred, **fields)
                    added += 1
        return {'added': added, 'refreshed': updated}

    def source_aliases(self, day):
        with self.connect() as conn:
            return dict(conn.execute('SELECT alias, source FROM record_source_aliases WHERE day=?', (day,)).fetchall())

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
        unplaced = fields['issue'] in ('抓取失败', '空箱位／目标占用', '放置未执行')
        fields['quality'] = PLACEMENT_QUALITY.get(fields['outcome'], '未放置' if unplaced else '未确认')
        fields['color'] = color_name(fields['color']) or '未知'
        fields['lower_color'] = color_name(fields['lower_color'])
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
        remove_photos = payload.get('remove_photos', [])
        if not isinstance(remove_photos, list) or any(
                type(photo) is not int or not 0 < photo <= 2**63 - 1 for photo in remove_photos):
            raise ValueError('待移除的照片编号无效')
        if rid is None and (photo_flags or remove_photos):
            raise ValueError('请先保存照片所属记录')
        with self.connect(write=True) as conn:
            previous = None
            if rid is not None:
                previous = conn.execute('SELECT * FROM records WHERE id=? AND day=?', (rid, day)).fetchone()
                if actor:
                    check_revision(previous, payload.get('revision'))
                if not previous:
                    raise ValueError('本日期没有这条记录')
            if previous and previous['source']:
                # Sync may have filled a blank slot after the editor loaded.
                for slot in ('pick_slot', 'place_slot'):
                    if not fields[slot]:
                        fields[slot] = previous[slot]
            elif fields['outcome'] not in ('待确认', '执行异常') and not (fields['pick_slot'] and fields['place_slot']):
                raise ValueError('请填写取箱、放箱位置')
            self._setup(conn, day)
            if payload.get('phase_id'):
                phase = conn.execute('SELECT id FROM phases WHERE day=? AND id=?', (day, int(payload['phase_id']))).fetchone()
                if not phase:
                    raise ValueError('无效的阶段')
                fields['phase_id'] = phase['id']
            automatic = [side for side in ('pick', 'place') if payload.get(f'auto_{side}_method') is True]
            if automatic:
                phase = fields.get('phase_id') or (previous['phase_id'] if previous else self._active(conn, 'phases', day, occurred)['id'])
                hints = self._method_hints(conn, day, {'id': rid, 'occurred': occurred, 'phase_id': phase, **{
                    f'{side}_slot': fields[f'{side}_slot'] for side in ('pick', 'place')}}, previous)
                for side in automatic:
                    fields[f'{side}_method'] = hints.get(side, {}).get('method', '')
            conn.executemany('INSERT OR IGNORE INTO box_colors(name) VALUES (?)',
                             ((name,) for name in (fields['color'], fields['lower_color']) if name and name not in COLORS))
            if rid is None:
                # The occurrence time is passed separately so offline records get the correct defaults.
                fields.pop('occurred')
                if actor:
                    fields.update(audit(actor), created_by=actor, revision=1)
                return self._insert(conn, day, occurred, **fields)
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
            for photo in dict.fromkeys(remove_photos):
                # Remove the attachment in the save transaction. Keep the underlying file
                # available to downloads and exports that already captured an evidence snapshot.
                removed = conn.execute("DELETE FROM evidence WHERE id=? AND record_id=? AND kind='现场'",
                                       (photo, rid)).rowcount
                if not removed:
                    raise ValueError('现场照片已移除或不属于当前记录，请重新打开编辑窗口')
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

    def preview_methods(self, day, payload):
        with self.connect() as conn:
            return self._method_hints(conn, day, payload)

    def _method_hints(self, conn, day, payload, previous=None):
        rid = int(payload.get('id') or 0)
        if rid and previous is None:
            previous = conn.execute('SELECT * FROM records WHERE id=? AND day=?', (rid, day)).fetchone()
        saved = dict(previous) if previous else {}
        when = timestamp(payload['occurred'])
        if saved.get('source'):
            when = capture_time(day, saved['source']) or saved['occurred']
        if when[:10] != day:
            return {}
        phase = conn.execute('SELECT * FROM phases WHERE day=? AND id=?', (day, int(payload['phase_id'] or 0))).fetchone()
        if phase is None:
            return {}
        history = []
        layout = json.loads(phase['initial_slots']) if phase['initial_slots'] and when >= phase['started'] else {}
        if when >= phase['started'] and (layout or re.search(r'_pf_[a-f0-9]{32}$', saved.get('source') or '')):
            history = [dict(row) for row in conn.execute(
                'SELECT * FROM records WHERE day=? AND phase_id=? AND id!=?', (day, phase['id'], rid))]
            for row in history:
                row['occurred'] = capture_time(day, row['source']) or row['occurred']
            position = when, saved.get('seq', float('inf'))
            history = sorted((row for row in history if phase['started'] <= row['occurred']
                              and (row['occurred'], row['seq']) < position),
                             key=lambda row: (row['occurred'], row['seq']))
        slots = {f'{side}_slot': str(payload[f'{side}_slot']).strip() for side in ('pick', 'place')}
        if history and not layout:
            history = current_round(history, {**saved, **slots})
        tray_rows, tray_cols = phase['tray_rows'], phase['tray_cols']
        # Keep custom layouts saved before tray dimensions were introduced usable.
        for slot in (*layout.get('pick', ()), *layout.get('place', ())):
            row, col, _ = map(int, slot.split('-'))
            tray_rows, tray_cols = max(tray_rows, row), max(tray_cols, col)
        return {side: method_hint(side, saved, slots[f'{side}_slot'], layout.get(side), history, tray_rows, tray_cols)
                for side in ('pick', 'place')}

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
                    'robot_pick_code','robot_place_code','robot_message','source_warning','source_ready',
                    'robot_pick_method','robot_place_method')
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


FILTERS = ('task_number', 'color', 'phase_id', 'phase_ids', 'issue', 'pick_method', 'place_method', 'route',
           'excluded', 'record_usage', 'omit_debug', 'mode', 'time_start', 'time_end')
MODES = ('放置错误', '放置成功', '放置失败', '待确认', '机器人放置失败', '机器人抓放失败', '执行异常')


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


CLOCK_TIME = re.compile(r'^(\d{2}):(\d{2})(?::(\d{2}))?$')


def _parse_clock_time(value, label, *, inclusive_end=False):
    text = str(value or '').strip()
    if not text:
        return '', ''
    match = CLOCK_TIME.fullmatch(text)
    if not match:
        raise ValueError(f'{label}格式无效，请使用 HH:MM')
    hour, minute, second = int(match[1]), int(match[2]), int(match[3]) if match[3] is not None else (59 if inclusive_end else 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        raise ValueError(f'{label}超出有效时间范围')
    display = f'{hour:02d}:{minute:02d}' if match[3] is None else f'{hour:02d}:{minute:02d}:{second:02d}'
    return display, f'{hour:02d}:{minute:02d}:{second:02d}'


def filtered(rows, query):
    if query.get('phase_ids'):
        ids = str(query['phase_ids']).split(',')
        if len(ids) > 1000 or not all(value.isascii() and value.isdecimal() and int(value) > 0 for value in ids):
            raise ValueError('无效的阶段范围')
        allowed = {int(value) for value in ids}
        rows = [row for row in rows if int(row['phase_id']) in allowed]
    if query.get('time_start') or query.get('time_end'):
        _, start_cmp = _parse_clock_time(query.get('time_start', ''), '开始时间', inclusive_end=False)
        _, end_cmp = _parse_clock_time(query.get('time_end', ''), '结束时间', inclusive_end=True)
        if start_cmp and end_cmp and start_cmp > end_cmp:
            raise ValueError('开始时间不能晚于结束时间')
        if start_cmp:
            rows = [row for row in rows if str(row.get('occurred', ''))[11:19] >= start_cmp]
        if end_cmp:
            rows = [row for row in rows if str(row.get('occurred', ''))[11:19] <= end_cmp]
    if query.get('omit_debug') == '1':
        rows = [row for row in rows if row['record_usage'] != 'debug']
    for key in FILTERS:
        if key in ('mode', 'omit_debug', 'phase_ids', 'time_start', 'time_end'):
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


def phase_scope(rows, phases, mode='all', start_id='', end_id='', time_start='', time_end=''):
    """Return rows in all phases, one phase, an inclusive phase range, or a time window."""
    ordered = sorted(phases, key=lambda phase: (phase['started'], phase['id']))
    if mode in ('', 'all'):
        return list(rows), '全部阶段'
    if mode == 'after':
        start_label, start_cmp = _parse_clock_time(time_start, '起始时间', inclusive_end=False)
        if not start_cmp:
            return list(rows), '指定时间之后（请选择起始时间）'
        return [row for row in rows if str(row.get('occurred', ''))[11:19] >= start_cmp], f'{start_label} 之后'
    if mode == 'time_range':
        start_label, start_cmp = _parse_clock_time(time_start, '开始时间', inclusive_end=False)
        end_label, end_cmp = _parse_clock_time(time_end, '结束时间', inclusive_end=True)
        if not start_cmp and not end_cmp:
            return list(rows), '指定时间区间（请选择起止时间）'
        if start_cmp and end_cmp and start_cmp > end_cmp:
            raise ValueError('开始时间不能晚于结束时间')
        scoped = list(rows)
        if start_cmp:
            scoped = [row for row in scoped if str(row.get('occurred', ''))[11:19] >= start_cmp]
        if end_cmp:
            scoped = [row for row in scoped if str(row.get('occurred', ''))[11:19] <= end_cmp]
        if start_label and end_label:
            return scoped, f'时间区间：{start_label} 至 {end_label}'
        return scoped, (f'{start_label} 之后' if start_label else f'{end_label} 之前')
    by_id = {str(phase['id']): index for index, phase in enumerate(ordered)}
    if mode == 'single':
        key = str(start_id or '')
        if key not in by_id:
            raise ValueError('请选择有效的测试阶段')
        phase = ordered[by_id[key]]
        return [row for row in rows if str(row['phase_id']) == key], f'阶段：{phase["name"]}'
    if mode == 'range':
        first, last = str(start_id or ''), str(end_id or '')
        if first not in by_id or last not in by_id:
            raise ValueError('请选择有效的起止阶段')
        if by_id[first] > by_id[last]:
            raise ValueError('起始阶段不能晚于结束阶段')
        selected = {str(phase['id']) for phase in ordered[by_id[first]:by_id[last] + 1]}
        return [row for row in rows if str(row['phase_id']) in selected], \
            f'阶段区间：{ordered[by_id[first]]["name"]} 至 {ordered[by_id[last]]["name"]}'
    raise ValueError('无效的阶段筛选方式')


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
