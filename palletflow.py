"""Read PalletFlow evidence without guessing which operation produced it."""
import json
import re
import stat
from datetime import date, datetime, timedelta

from palletflow_feed import (
    ARCHIVE_PHASES,
    DATA_TYPE_LABELS,
    DYNAMIC_PHASE,
    ATTEMPT,
    PHASES,
    RECORDING,
    valid_evidence,
    TWO_LEVEL_PHASES,
    WRIST_CAPTURE_ATTEMPT,
    WRIST_IBVS_ATTEMPT,
)
from robot_data import component, read_limited, save_image


def _ibvs_day(name):
    match = WRIST_IBVS_ATTEMPT.fullmatch(name)
    if not match:
        return None
    raw = match.group(1)
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8])).isoformat()
    except ValueError:
        return None


def _discover_phases(source):
    ordered = list(ARCHIVE_PHASES)
    seen = set(ordered)
    try:
        entries = source.list(())
    except (FileNotFoundError, OSError, ValueError):
        return ordered
    for entry in sorted(entries, key=lambda item: item.name):
        if stat.S_ISDIR(entry.mode) and entry.name not in seen and DYNAMIC_PHASE.fullmatch(entry.name):
            ordered.append(entry.name)
            seen.add(entry.name)
    return ordered


def dates(source):
    found = set()
    for phase in _discover_phases(source):
        try:
            entries = source.list((phase,))
        except FileNotFoundError:
            continue
        for entry in entries:
            if not stat.S_ISDIR(entry.mode):
                continue
            if phase in TWO_LEVEL_PHASES:
                if day := _ibvs_day(entry.name):
                    found.add(day)
            elif re.fullmatch(r'\d{4}-\d{2}-\d{2}', entry.name):
                found.add(entry.name)
    return sorted(found, reverse=True)


def day_paths(source, day):
    paths = []
    compact_prefix = day.replace('-', '') + '-'
    for phase in _discover_phases(source):
        try:
            if not stat.S_ISDIR(source.attr((phase,)).mode):
                continue
            if phase in TWO_LEVEL_PHASES:
                items = source.list((phase,))
                paths.extend((phase, item.name) for item in items
                             if stat.S_ISDIR(item.mode) and item.name.startswith(compact_prefix)
                             and WRIST_IBVS_ATTEMPT.fullmatch(item.name))
                continue
            if not stat.S_ISDIR(source.attr((phase, day)).mode):
                continue
            items = source.list((phase, day))
        except FileNotFoundError:
            continue
        pattern = WRIST_CAPTURE_ATTEMPT if phase == 'wrist_capture' else ATTEMPT
        paths.extend((phase, day, item.name) for item in items
                     if stat.S_ISDIR(item.mode) and pattern.fullmatch(item.name))
    return sorted(paths)


def associations(documents, aliases=None):
    paths = {name: tuple(tuple(path) for path in doc['paths']) for name, doc in documents.items()}
    for alias, source in (aliases or {}).items():
        if alias in paths and source not in paths:
            paths[source] = paths[alias]
    return paths


def _attempt_time(path):
    if len(path) == 3 and ATTEMPT.fullmatch(path[-1]):
        try:
            return datetime.strptime(f'{path[1]} {path[-1].split("_", 1)[0]}', '%Y-%m-%d %H-%M-%S-%f')
        except ValueError:
            pass
    return None


def evidence_paths_for_record(source, day, row, documents, aliases):
    name = row['source']
    paths = associations(documents, aliases)
    same_record = {key for key, doc in documents.items()
                   if key == name or aliases.get(key) == name or name in doc.get('source_aliases', ())}
    confirmed = {tuple(path) for key in same_record | {name} for path in paths.get(key, ())
                 if valid_evidence(path, allow_dynamic=True)}
    owned_elsewhere = {tuple(path) for key, doc in documents.items() if key not in same_record for path in doc['paths']}
    confirmed.difference_update(owned_elsewhere)
    identities = {recording for key in same_record for recording in documents[key].get('recording_ids', ())
                  if RECORDING.fullmatch(recording)}
    if log := re.search(r'站点日志：grasp_(\d{8}T\d{12})\.log', row.get('source_warning', '')):
        identities.add(log[1])
    times = [stamp for path in confirmed if (stamp := _attempt_time(path)) is not None]
    for key in identities:
        try:
            times.append(datetime.strptime(key, '%Y%m%dT%H%M%S%f'))
        except ValueError:
            continue
    if not times:
        return tuple(sorted(confirmed)), ()
    # Time/slot only narrows the search. It never authorizes an attachment.
    begin, end = min(times) - timedelta(seconds=5), max(times) + timedelta(seconds=10)
    slots = {row.get('pick_slot'), row.get('place_slot')}
    slots.update(path[-1].split('_', 1)[1] for path in confirmed if _attempt_time(path))
    candidates = []
    for path in day_paths(source, day):
        stamp = _attempt_time(path)
        if stamp is None or not begin <= stamp <= end or path in confirmed or path in owned_elsewhere:
            continue
        candidates.append((min(abs(stamp - anchor) for anchor in times), path))
    nearby = []
    for _, path in sorted(candidates)[:80]:
        context = {}
        try:
            if not all(stat.S_ISDIR(source.attr(path[:depth]).mode) for depth in range(1, len(path) + 1)):
                continue
            doc = json.loads(read_limited(source, (*path, 'run.json'), 512_000))
            if isinstance(doc, dict) and isinstance(doc.get('context'), dict):
                context = doc['context']
        except (OSError, ValueError):
            pass
        if context.get('task_id') and context['task_id'] != row.get('task_id'):
            continue
        if context.get('job_id') and context['job_id'] != row.get('job_id'):
            continue
        recording = context.get('recording_id')
        if isinstance(recording, str) and recording and identities:
            if recording in identities:
                confirmed.add(path)
            continue
        if path[-1].split('_', 1)[1] in slots or ARCHIVE_PHASES.get(path[0]) == 'support':
            nearby.append(path)
    return tuple(sorted(confirmed)), tuple(nearby)


def evidence_image(source, path):
    parts = tuple(component(part) for part in path.split('/'))
    if not all(stat.S_ISDIR(source.attr(parts[:depth]).mode) for depth in range(1, len(parts))):
        raise ValueError('图片路径不是普通目录')
    return read_limited(source, parts, 15_000_000)


def photos(source, store, row, paths):
    counts = {'pick': 0, 'place': 0}
    label = {'pick': '抓取照片', 'place': '放置感知照片'}
    fallback_phases = {'grasp-selection': 'pick', 'place-selection': 'place'}
    # Decide fallback independently for each action, after trying every primary directory.
    for phases, fallback in ((PHASES, False), (fallback_phases, True)):
        eligible = {phase for phase, kind in phases.items() if not fallback or not counts[kind]}
        for base in paths:
            if len(base) != 3 or base[0] not in eligible:
                continue
            kind = phases[base[0]]
            if counts[kind] >= 2:
                continue
            directory = base if fallback else (*base, 'raw')
            try:
                if not all(stat.S_ISDIR(source.attr(directory[:depth]).mode)
                           for depth in range(1, len(directory) + 1)):
                    continue
                if fallback:
                    names = ['head-0.jpg']
                else:
                    names = sorted(entry.name for entry in source.list(directory)
                                   if stat.S_ISREG(entry.mode) and entry.name.endswith('_color_head.jpg'))
            except (OSError, ValueError):
                continue
            for name in names:
                if counts[kind] >= 2:
                    break
                parts = (*directory, name)
                try:
                    content = read_limited(source, parts, 10_000_000)
                    save_image(store, row['id'], content, label[kind], kind, '/'.join(parts))
                except (OSError, ValueError):
                    continue
                counts[kind] += 1
    return sum(counts.values())


IMAGE_SUFFIXES = frozenset({'.jpg', '.jpeg', '.png', '.webp'})


def _image_entries(source, directory, limit=120):
    """List image files under one associated attempt tree without changing the robot."""
    found = []
    pending = [(tuple(directory), 0)]
    seen = set()
    while pending and len(found) < limit and len(seen) < 150:
        current, depth = pending.pop(0)
        if current in seen or depth > 4:
            continue
        seen.add(current)
        try:
            entries = source.list(current)
        except (OSError, ValueError, FileNotFoundError):
            continue
        for entry in sorted(entries, key=lambda item: item.name):
            parts = (*current, entry.name)
            if stat.S_ISDIR(entry.mode) and depth < 4:
                pending.append((parts, depth + 1))
            elif stat.S_ISREG(entry.mode) and entry.name.lower().endswith(tuple(IMAGE_SUFFIXES)):
                found.append({'path': '/'.join(parts), 'name': entry.name, 'size': entry.size})
                if len(found) >= limit:
                    break
    return found


def evidence_catalog(source, paths, limit=160):
    items = []
    seen = set()
    for base in paths:
        if not valid_evidence(base, allow_dynamic=True) or base in seen:
            continue
        seen.add(base)
        try:
            if not all(stat.S_ISDIR(source.attr(base[:depth]).mode) for depth in range(1, len(base) + 1)):
                continue
        except (OSError, ValueError):
            continue
        for item in _image_entries(source, base, max(1, limit - len(items))):
            item.update(category=base[0], category_label=DATA_TYPE_LABELS.get(base[0], base[0]),
                        attempt='/'.join(base))
            items.append(item)
            if len(items) >= limit:
                return items
    return items


def grasp_photos(source, store, row, paths):
    """Save only the head-camera grasp photos used for box-colour inspection."""
    counts = 0
    primary = [base for base in paths if len(base) == 3 and base[0] == 'perc-grasp']
    fallback = [base for base in paths if len(base) == 3 and base[0] == 'grasp-selection']
    for base in (*primary, *fallback):
        if len(base) != 3 or (base[0] not in ('perc-grasp', 'grasp-selection')):
            continue
        fallback_mode = base[0] == 'grasp-selection'
        directory = (*base, 'raw')
        try:
            if fallback_mode:
                directory = base
                names = ['head-0.jpg']
            else:
                if not all(stat.S_ISDIR(source.attr(directory[:depth]).mode)
                           for depth in range(1, len(directory) + 1)):
                    continue
                names = sorted(entry.name for entry in source.list(directory)
                               if stat.S_ISREG(entry.mode) and entry.name.endswith('_color_head.jpg'))
        except (OSError, ValueError):
            continue
        for name in names:
            try:
                content = read_limited(source, (*directory, name), 10_000_000)
                save_image(store, row['id'], content, '机器人抓取箱体照片', '机器人抓取照片',
                           '/'.join((*directory, name)))
                counts += 1
            except (OSError, ValueError):
                continue
        if counts:
            break
    return counts


def selected_evidence(source, store, row, paths, selected):
    allowed = {item['path']: item for item in evidence_catalog(source, paths)}
    if not isinstance(selected, list) or len(selected) > 30:
        raise ValueError('每次最多选择 30 张机器人排查图片')
    if any(not isinstance(key, str) or key not in allowed for key in selected):
        raise ValueError('所选图片不属于当前测试记录')
    count = 0
    for remote_key in dict.fromkeys(selected):
        item = allowed[remote_key]
        try:
            content = evidence_image(source, item['path'])
            save_image(store, row['id'], content,
                       f"机器人排查图片 · {item['category_label']} · {item['name']}",
                       '机器人排查图片', item['path'])
            count += 1
        except (OSError, ValueError) as error:
            raise ValueError(f"读取图片失败：{item['name']} · {error}") from error
    return count
