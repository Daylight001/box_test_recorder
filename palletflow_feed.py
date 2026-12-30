"""Read-only PalletFlow execution feed, executed on the robot via SSH."""
import hashlib
import json
import math
import re
import sqlite3
import stat
import sys
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path, PurePosixPath

try:
    from PIL import Image, ImageDraw
except Exception:  # pragma: no cover - optional on minimal robots
    Image = ImageDraw = None

CHINA = timezone(timedelta(hours=8))
PHASES = {'perc-grasp': 'pick', 'perc-place': 'place'}
ARCHIVE_PHASES = {
    'perc-grasp': 'pick',
    'perc-place': 'place',
    'grasp-selection': 'pick',
    'place-selection': 'place',
    'hold-verification': 'pick',
    'place-verification': 'place',
    'wrist_capture': 'place',
    'wrist_ibvs': 'place',
    'pallet-corners': 'support',
    'pallet-pattern': 'support',
}
TWO_LEVEL_PHASES = frozenset({'wrist_ibvs'})
DATA_TYPE_LABELS = {
    'perc-grasp': '抓取感知',
    'grasp-selection': '抓取选框',
    'hold-verification': '持箱复核',
    'perc-place': '放置感知',
    'place-selection': '放置选框',
    'place-verification': '放箱复核',
    'wrist_capture': '手腕快拍',
    'wrist_ibvs': '手腕微调',
    'pallet-corners': '托盘角点',
    'pallet-pattern': '托盘纹理',
}
ATTEMPT = re.compile(r'\d{2}-\d{2}-\d{2}-\d{6}_[1-9]\d*-[1-9]\d*-[1-9]\d*')
WRIST_CAPTURE_ATTEMPT = re.compile(r'\d{6}_\d{3}_[1-9]\d*-[1-9]\d*-[1-9]\d*')
WRIST_IBVS_ATTEMPT = re.compile(r'(\d{8})-\d{6}-\d{6}')
DYNAMIC_PHASE = re.compile(r'[a-z0-9][a-z0-9_-]{1,60}')
RECORDING = re.compile(r'\d{8}T\d{12}')
STATION_ACTIONS = {'拆垛抓取': 'pick', '码垛放箱': 'place'}
STATION_EVIDENCE_TAGS = frozenset({'现场感知', '持箱复核', '放箱复核', '腕摄对齐', '腕摄对齐决策'})
SLOT_FIELDS = ('row', 'col', 'column', 'layer', 'pallet', 'station')
MAX_LOG_SIZE = 2_000_000


def instant(value):
    dt = datetime.fromisoformat(value)
    return dt.astimezone(CHINA) if dt.tzinfo else dt.replace(tzinfo=CHINA)


def valid_evidence(parts, allow_dynamic=False):
    if not parts:
        return False
    phase = parts[0]
    if phase not in ARCHIVE_PHASES:
        if not allow_dynamic or not DYNAMIC_PHASE.fullmatch(phase):
            return False
    if phase in TWO_LEVEL_PHASES:
        if len(parts) != 2:
            return False
        match = WRIST_IBVS_ATTEMPT.fullmatch(parts[1])
        if not match:
            return False
        day = match.group(1)
        try:
            date(int(day[:4]), int(day[4:6]), int(day[6:8]))
            return True
        except ValueError:
            return False
    if len(parts) != 3:
        return False
    pattern = WRIST_CAPTURE_ATTEMPT if phase == 'wrist_capture' else ATTEMPT
    if not pattern.fullmatch(parts[2]):
        return False
    try:
        return date.fromisoformat(parts[1]).isoformat() == parts[1]
    except ValueError:
        return False


def _extract_evidence(raw, root, allow_tail=False):
    if not isinstance(raw, str) or not raw or len(raw) >= 2000:
        return None
    path = PurePosixPath(raw)
    all_parts = path.parts
    if '..' in all_parts:
        return None
    try:
        rel = path.relative_to(root).parts
    except ValueError:
        rel = None
    if rel:
        if rel[0] in TWO_LEVEL_PHASES:
            return rel[:2] if valid_evidence(rel[:2]) else None
        return rel[:3] if valid_evidence(rel[:3], allow_dynamic=True) else None
    if not allow_tail:
        return None
    # Tail-based matching tolerates relocated runtime roots (e.g. /tmp vs data/runtime/palletflow)
    # and relative archive roots without relaxing path-traversal or format checks.
    if len(all_parts) >= 3 and valid_evidence(all_parts[-3:]):
        return all_parts[-3:]
    if len(all_parts) >= 2 and valid_evidence(all_parts[-2:]):
        return all_parts[-2:]
    for i in range(len(all_parts) - 3):
        if all_parts[i:i + 2] == ('vision_io', 'palletflow'):
            sub = all_parts[i + 2:]
            if sub and sub[0] in TWO_LEVEL_PHASES and valid_evidence(sub[:2]):
                return sub[:2]
            if valid_evidence(sub[:3], allow_dynamic=True):
                return sub[:3]
    return None


def evidence_paths(value, root):
    if isinstance(value, dict):
        for item in value.values():
            yield from evidence_paths(item, root)
    elif isinstance(value, list):
        for item in value:
            yield from evidence_paths(item, root)
    elif isinstance(value, str):
        extracted = _extract_evidence(value, root, allow_tail=False)
        if extracted:
            yield extracted


def station_evidence(result, root):
    seen = set()
    for key in ('archive_dir', 'artifacts_dir', 'debug_dir'):
        extracted = _extract_evidence(result.get(key), root, allow_tail=True)
        if extracted and extracted not in seen:
            seen.add(extracted)
            yield extracted


def slot_fields(slot):
    return {key: slot[key] for key in SLOT_FIELDS if key in slot} if isinstance(slot, dict) else {}


def station_method(kind, event):
    if event.get('success') is not True:
        return ''
    steps = event.get('executed_steps') or []
    if not isinstance(steps, list):
        return ''
    if kind == 'pick':
        if (event.get('stage') == 'after_pull' and 'box_lift' in steps) or 'handoff_alignment' in steps:
            return '侧拉式抓'
        if not event.get('stage') and all(step in steps for step in ('pre_close_lift', 'gripper_close')):
            return '双臂直抓'
    elif not event.get('stage') and 'release' in steps:
        if 'blocked_retreat_path' in steps and any(step in steps for step in ('push', 'agv_push')):
            return '侧推式放'
        if 'place_retreat_path' in steps:
            return '双臂直放'
    return ''


def event_message(event):
    result = event.get('result') if isinstance(event.get('result'), dict) else {}
    values = [event.get('error'), result.get('message')]
    if not any(values) and event.get('status') not in ('success', 'completed'):
        values.append(event.get('message'))
    return '；'.join(dict.fromkeys(str(value).strip() for value in values if value))[:4000]

def station_document(raw, recording_id, root):
    headers, actions, paths = [], {}, set()
    methods = defaultdict(set)
    for line in raw.splitlines(keepends=True):
        if not line.endswith('\n'):
            break  # An active log may end with a partially written event.
        prefix, _, data = line.partition('{')
        if not data:
            continue
        try:
            event = json.loads('{' + data)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if not prefix:
            if event.get('recording_id') == recording_id and event.get('job_id') and event.get('task_id'):
                headers.append(event)
            continue
        if not headers:
            continue
        _, _, tag = prefix.strip().partition(' ')
        if tag in STATION_EVIDENCE_TAGS:
            paths.update(station_evidence(event, root))
        elif kind := STATION_ACTIONS.get(tag):
            if method := station_method(kind, event):
                methods[kind].add(method)
            success = event.get('success')
            if success is False or (success is True and not event.get('stage') and event.get('executed_steps')):
                actions[kind] = {'status':'成功' if success else '失败',
                                 'result':{'code':event.get('code') or event.get('error_code'),
                                           'message':event_message(event)}}
            elif success is True and event.get('stage') and actions.get(kind, {}).get('status') != '成功':
                actions[kind] = {'status':'部分执行'}
    if not headers:
        return None
    first = headers[0]
    identity = first['job_id'], first['task_id']
    if any((header['job_id'], header['task_id']) != identity for header in headers):
        return None
    task = {'job_id':identity[0], 'task_id':identity[1], 'pick_slot':{}, 'place_slot':{}}
    for header in headers:
        for key in ('pick_slot', 'place_slot'):
            if slot := slot_fields(header.get(key)):
                task[key] = slot
    started = datetime.strptime(recording_id, '%Y%m%dT%H%M%S%f').replace(tzinfo=CHINA)
    return {'started_at': started.isoformat(), 'task':task, 'paths':sorted(paths), 'palletflow':True,
            'station_log':f'grasp_{recording_id}.log', 'recording_ids':[recording_id],
            **{kind: {**actions.get(kind, {'status':'未记录'}),
                      'method': next(iter(methods[kind])) if len(methods[kind]) == 1 else ''}
               for kind in ('pick', 'place')}}


def station_documents(root, day, cache):
    directory = root.parents[1] / 'logs' / 'station'
    prefix = f'grasp_{day.replace("-", "")}T'
    found = {}
    try:
        for path in sorted(item for item in directory.iterdir()
                           if item.name.startswith(prefix) and item.suffix == '.log'):
            recording_id = path.stem.removeprefix('grasp_')
            if not RECORDING.fullmatch(recording_id):
                continue
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_LOG_SIZE:
                    continue
                signature = info.st_size, info.st_mtime_ns
                cached = cache.get(recording_id)
                if cached and cached[0] == signature:
                    found[recording_id] = cached
                    continue
                with path.open('rb') as stream:
                    raw = stream.read(MAX_LOG_SIZE + 1)
                if len(raw) <= MAX_LOG_SIZE:
                    found[recording_id] = (signature, station_document(raw.decode('utf8', errors='replace'), recording_id, root))
            except (FileNotFoundError, ValueError):
                continue
    except FileNotFoundError:
        pass
    cache.clear()
    cache.update(found)
    return {key: doc for key, (_, doc) in found.items() if doc is not None}


def operation(trace, execution_status):
    if not trace:
        return {'status': '未执行' if execution_status in ('completed', 'failed', 'interrupted', 'cancelled', 'stopped') else '未知'}
    statuses = {'success': '成功', 'failed': '失败', 'running': '执行中', 'interrupted': '中断', 'cancelled': '中断'}
    result = trace.get('result') or {}
    if not isinstance(result, dict):
        result = {}
    return {'status': statuses.get(trace.get('status'), '未知'),
            'result': {'code': result.get('code'), 'message': str(trace.get('error') or result.get('message') or '')[:2000]}}


def snapshot(db, day, root):
    start = datetime.combine(date.fromisoformat(day), time.min, CHINA)
    end = start + timedelta(days=1)
    rows = {}
    executions = db.execute('''SELECT id, job_id, payload FROM executions
        WHERE julianday(json_extract(payload, '$.started_at')) < julianday(?)
          AND (julianday(json_extract(payload, '$.finished_at')) >= julianday(?)
            OR (json_extract(payload, '$.finished_at') IS NULL AND
                (status IN ('running', 'stopping') OR julianday(json_extract(payload, '$.started_at')) >= julianday(?))))
        ORDER BY rowid LIMIT 2001''', (end.isoformat(), start.isoformat(), start.isoformat())).fetchall()
    if len(executions) > 2000:
        raise ValueError('当天作业数超出读取上限')
    for execution_id, job_id, payload in executions:
        execution = json.loads(payload)
        traces = db.execute('SELECT payload FROM traces WHERE execution_id=? ORDER BY seq LIMIT 10001', (execution_id,)).fetchall()
        if len(traces) > 10000:
            raise ValueError('作业步骤数超出读取上限')
        tasks = {}
        if execution.get('mode') == 'task' and execution.get('task_id'):
            tasks[execution['task_id']] = []
        for (raw,) in traces:
            trace = json.loads(raw)
            if task_id := trace.get('task_id'):
                tasks.setdefault(task_id, []).append(trace)
        for task_id, events in tasks.items():
            first = (execution['started_at'] if execution.get('mode') == 'task' and task_id == execution.get('task_id')
                     else next((event.get('timestamp') for event in events if event.get('timestamp')), execution['started_at']))
            started = instant(first)
            if not start <= started < end:
                continue
            task = {'task_id': task_id, 'job_id': job_id, 'pick_slot': {}, 'place_slot': {}}
            actions = {}
            paths = set()
            recording_ids = set()
            errors = []
            for event in events:
                params = event.get('params') or {}
                context = params.get('diagnostic_context') if isinstance(params, dict) else None
                if isinstance(context, dict) and context.get('task_id') in (None, task_id):
                    if RECORDING.fullmatch(str(context.get('recording_id', ''))):
                        recording_ids.add(context['recording_id'])
                    for key in ('pick_slot', 'place_slot'):
                        if slot := slot_fields(context.get(key)):
                            task[key] = slot
                name = event.get('step_name')
                if name in ('execute_pick', 'execute_place'):
                    actions[name] = event
                    kind = name.removeprefix('execute_')
                    paths.update(path for path in evidence_paths(event.get('result'), root) if ARCHIVE_PHASES.get(path[0]) == kind)
                if event.get('status') in ('failed', 'interrupted', 'cancelled', 'stopped') and event.get('error'):
                    errors.append(f"{name}: {str(event['error'])[:500]}")
            step_interrupted = any(event.get('status') in ('interrupted', 'cancelled', 'stopped') for event in events)
            status = execution.get('status')
            # Job-level completion cannot establish that an individual action succeeded.
            if status in ('running', 'stopping') and execution.get('current_task_id') not in (None, task_id):
                status = 'completed'
            execution_here = ((execution.get('mode') == 'task' and execution.get('task_id') == task_id)
                              or execution.get('current_task_id') == task_id)
            execution_failed_here = status in ('failed', 'interrupted', 'cancelled', 'stopped') and execution_here
            manual_stop = step_interrupted or (status in ('interrupted', 'cancelled', 'stopped') and execution_here)
            if execution_failed_here and execution.get('error'):
                errors.append(str(execution['error'])[:500])
            pick, place = (operation(actions.get(name), status) for name in ('execute_pick', 'execute_place'))
            pick_trace = actions.get('execute_pick') or {}
            pick_res = pick_trace.get('result') if isinstance(pick_trace.get('result'), dict) else {}
            pick_details = pick_res.get('details') if isinstance(pick_res.get('details'), dict) else {}
            empty_skipped = bool(pick_details.get('pick_empty_skipped') is True
                                 or '料箱缺失，跳过抓取' in str(pick_res.get('message') or ''))
            if empty_skipped:
                result = pick.setdefault('result', {})
                if '料箱缺失，跳过抓取' not in str(result.get('message') or ''):
                    result['message'] = '；'.join(filter(None, ['目标箱位料箱缺失，跳过抓取', result.get('message')]))[:2000]
            if errors:
                result = place.setdefault('result', {})
                result['message'] = '；'.join(dict.fromkeys([result.get('message') or '', *errors]))[:2000].strip('；')
            digest = hashlib.sha256(json.dumps([execution_id, task_id]).encode()).hexdigest()[:32]
            name = f'{started:%H-%M-%S-%f}_pf_{digest}'
            rows[name] = {'started_at': started.isoformat(), 'task': task, 'pick': pick, 'place': place,
                          'paths': sorted(paths), 'palletflow': True, 'recording_ids': sorted(recording_ids),
                          **({'step_failed': True} if errors else {}),
                          **({'manual_stop': True} if manual_stop else {}),
                          **({'pick_empty_skipped': True} if empty_skipped else {})}
    return rows


def merge_action(existing, incoming):
    merged = dict(existing)
    if existing.get('status') in ('未执行', '未知', '未记录') and incoming.get('status') in ('成功', '失败', '部分执行'):
        merged.update(incoming)
    elif incoming.get('method'):
        merged['method'] = incoming['method']
    old_result = existing.get('result') if isinstance(existing.get('result'), dict) else {}
    new_result = incoming.get('result') if isinstance(incoming.get('result'), dict) else {}
    messages = [str(value).strip() for value in (old_result.get('message'), new_result.get('message')) if value]
    merged_result = {**old_result, **new_result}
    if messages:
        unique = []
        for message in sorted(set(messages), key=len, reverse=True):
            if not any(message in kept or kept in message for kept in unique):
                unique.append(message)
        merged_result['message'] = '；'.join(reversed(unique))[:4000]
    if old_result.get('code') and not new_result.get('code'):
        merged_result['code'] = old_result['code']
    merged['result'] = merged_result
    return merged


def merge_station(rows, logs):
    by_recording = defaultdict(list)
    for doc in rows.values():
        for recording_id in doc['recording_ids']:
            by_recording[recording_id, doc['task']['job_id'], doc['task']['task_id']].append(doc)
    for recording_id, station in logs.items():
        task = station['task']
        matches = by_recording.get((recording_id, task['job_id'], task['task_id']), ())
        started = instant(station['started_at'])
        digest = hashlib.sha256(f'station:{recording_id}'.encode()).hexdigest()[:32]
        source = f'{started:%H-%M-%S-%f}_pf_{digest}'
        if not matches:
            rows[source] = {**station}
        elif len(matches) == 1:
            doc = matches[0]
            doc['paths'] = sorted(set(doc['paths']) | set(station['paths']))
            doc['station_log'] = station['station_log']
            doc.setdefault('source_aliases', []).append(source)
            for kind in ('pick', 'place'):
                slot = f'{kind}_slot'
                if not doc['task'][slot]:
                    doc['task'][slot] = task[slot]
                doc[kind] = merge_action(doc[kind], station[kind])
    owners = Counter(tuple(path) for doc in rows.values() for path in doc['paths'])
    for doc in rows.values():
        doc['paths'] = [path for path in doc['paths'] if owners[tuple(path)] == 1]
    return rows


def _order_quad(points):
    cx = sum(p[0] for p in points) / len(points)
    cy = sum(p[1] for p in points) / len(points)
    return sorted(points, key=lambda p: math.atan2(p[1] - cy, p[0] - cx))


def classify_rim_color(image_path, uv):
    """Classify tote box color from the top rim band inside the 4-corner uv polygon."""
    if Image is None or ImageDraw is None or not uv or len(uv) < 4:
        return None
    try:
        pts = [(float(p[0]), float(p[1])) for p in uv[:4]]
        if not all(math.isfinite(x) and math.isfinite(y) for x, y in pts):
            return None
        with Image.open(image_path) as opened:
            im = opened.convert('RGB')
            w, h = im.size
            ordered = _order_quad(pts)
            cx = sum(p[0] for p in ordered) / 4.0
            cy = sum(p[1] for p in ordered) / 4.0
            # Sample the rim ring (70%..98% from center) to exclude adjacent boxes and hollow interior.
            outer = [(cx + (x - cx) * 0.98, cy + (y - cy) * 0.98) for x, y in ordered]
            inner = [(cx + (x - cx) * 0.70, cy + (y - cy) * 0.70) for x, y in ordered]
            xs = [p[0] for p in outer]
            ys = [p[1] for p in outer]
            x0, y0 = max(0, int(min(xs)) - 2), max(0, int(min(ys)) - 2)
            x1, y1 = min(w, int(max(xs)) + 2), min(h, int(max(ys)) + 2)
            if x1 - x0 < 8 or y1 - y0 < 8:
                return None
            crop = im.crop((x0, y0, x1, y1))
            mask = Image.new('L', crop.size, 0)
            draw = ImageDraw.Draw(mask)
            draw.polygon([(x - x0, y - y0) for x, y in outer], fill=255)
            draw.polygon([(x - x0, y - y0) for x, y in inner], fill=0)
            crop_s = crop.resize((96, 96)).convert('HSV')
            mask_s = mask.resize((96, 96), Image.NEAREST)
            hsv_px = crop_s.get_flattened_data() if hasattr(crop_s, 'get_flattened_data') else crop_s.getdata()
            m_px = mask_s.get_flattened_data() if hasattr(mask_s, 'get_flattened_data') else mask_s.getdata()
    except (OSError, ValueError, TypeError):
        return None
    counts = Counter()
    total = 0
    for (hv, sv, vv), mv in zip(hsv_px, m_px):
        if mv < 128:
            continue
        total += 1
        if 22 <= hv <= 50 and sv >= 90 and vv >= 65:
            counts['黄色'] += 1
        elif 140 <= hv <= 185 and sv >= 165 and vv >= 50:
            counts['蓝色'] += 1
        elif (hv >= 205 or hv <= 18) and sv >= 42 and vv >= 115:
            counts['粉色'] += 1
        elif sv < 62 or (135 <= hv <= 185 and sv < 150):
            if vv < 58:
                counts['黑色'] += 1
            elif vv >= 195 and sv < 75:
                counts['白色'] += 1
            else:
                counts['灰色'] += 1
    if total < 20 or not counts:
        return None
    best, hits = counts.most_common(1)[0]
    ratio = hits / total
    return (best, round(ratio, 3)) if ratio >= 0.55 else None


def _attempt_color(root, attempt, cache):
    key = tuple(attempt)
    if key in cache:
        return cache[key]
    result = None
    attempt_dir = root.joinpath(*key)
    run_file = attempt_dir / 'run.json'
    try:
        if run_file.is_file() and run_file.stat().st_size <= 2_000_000:
            doc = json.loads(run_file.read_text(encoding='utf-8', errors='replace'))
            res = doc.get('result') if isinstance(doc, dict) else None
            if isinstance(res, dict):
                data = res.get('data') if isinstance(res.get('data'), dict) else {}
                ev = res.get('vision_evidence') or res.get('occupancy_evidence') or data.get('vision_evidence')
                if isinstance(ev, dict):
                    cands = [c for c in (ev.get('candidates') or [])
                             if isinstance(c, dict) and c.get('passed') is True and c.get('uv')]
                    if cands:
                        cam_id = ev.get('camera_id') or 'head'
                        obs = doc.get('observations') if isinstance(doc.get('observations'), list) else []
                        rgb_name = next((o.get('rgb_file') for o in obs
                                         if isinstance(o, dict) and o.get('camera_id') == cam_id and o.get('rgb_file')),
                                        'head-0.jpg')
                        img_path = attempt_dir / str(rgb_name)
                        if img_path.is_file():
                            result = classify_rim_color(img_path, cands[0]['uv'])
    except (OSError, ValueError, TypeError):
        result = None
    cache[key] = result
    return result


def infer_color_hint(root, paths, cache):
    if Image is None or not paths:
        return {}
    by_phase = {}
    for parts in sorted(paths):
        if len(parts) == 3 and parts[0] in ('hold-verification', 'grasp-selection', 'place-verification'):
            by_phase[parts[0]] = parts
    checks = []
    for phase, label in (('hold-verification', '持箱复核'), ('grasp-selection', '抓取选框')):
        if phase in by_phase:
            detected = _attempt_color(root, by_phase[phase], cache)
            if detected:
                checks.append((label, detected[0], detected[1]))
    if not checks and 'place-verification' in by_phase:
        detected = _attempt_color(root, by_phase['place-verification'], cache)
        if detected:
            checks.append(('放箱复核', detected[0], detected[1]))
    if not checks:
        return {}
    if len(checks) >= 2:
        (l1, c1, r1), (l2, c2, r2) = checks[0], checks[1]
        if c1 == c2:
            return {'color': c1, 'message': f'自动推荐 · 来自{l1}与{l2}箱沿识别'}
        if r1 >= 0.80 and r2 < 0.70:
            return {'color': c1, 'message': f'自动推荐 · 来自{l1}箱沿识别'}
        return {'message': f'{l1}（{c1}）与{l2}（{c2}）箱色不一致，请人工确认'}
    label, color, ratio = checks[0]
    if ratio >= 0.60:
        return {'color': color, 'message': f'自动推荐 · 来自{label}箱沿识别'}
    return {'message': '箱沿颜色特征不明显，请人工确认'}


def attach_color_hints(rows, root, cache):
    if Image is None:
        return rows
    for doc in rows.values():
        hint = infer_color_hint(root, doc.get('paths') or (), cache)
        if hint:
            doc['color_hint'] = hint
    return rows


def main():
    root = Path(sys.argv[1])
    db_path = root.parents[1] / 'jobs.executions.sqlite3'
    log_dir = root.parents[1] / 'logs' / 'station'
    log_cache = {}
    color_cache = {}
    for line in sys.stdin:
        try:
            day = date.fromisoformat(line.strip()).isoformat()
            if not db_path.is_file() and not log_dir.is_dir():
                raise ValueError('未找到作业执行库或站点日志目录，请检查 PalletFlow 数据根目录')
            logs = station_documents(root, day, log_cache)
            rows = {}
            if db_path.exists():
                with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
                    db.execute('BEGIN')
                    rows = snapshot(db, day, root)
            merged = attach_color_hints(merge_station(rows, logs), root, color_cache)
            reply = {'rows': merged}
        except (OSError, ValueError, KeyError, TypeError, IndexError, sqlite3.Error) as error:
            reply = {'error': f'无法读取 PalletFlow 作业记录：{error}'}
        print(json.dumps(reply, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    main()
