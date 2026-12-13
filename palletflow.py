"""Read PalletFlow evidence without guessing which operation produced it."""
import re
import stat
from datetime import date

from palletflow_feed import (
    ARCHIVE_PHASES,
    ATTEMPT,
    PHASES,
    TWO_LEVEL_PHASES,
    WRIST_CAPTURE_ATTEMPT,
    WRIST_IBVS_ATTEMPT,
)
from robot_data import read_limited, save_image


def _ibvs_day(name):
    match = WRIST_IBVS_ATTEMPT.fullmatch(name)
    if not match:
        return None
    raw = match.group(1)
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:8])).isoformat()
    except ValueError:
        return None


def dates(source):
    found = set()
    for phase in ARCHIVE_PHASES:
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
    for phase in ARCHIVE_PHASES:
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


def photos(source, store, row, paths):
    counts = {'pick': 0, 'place': 0}
    for base in paths:
        kind = PHASES.get(base[0])
        if kind is None or len(base) != 3 or counts[kind] >= 2:
            continue
        try:
            if not all(stat.S_ISDIR(source.attr(path).mode) for path in (base[:1], base[:2], base, (*base, 'raw'))):
                continue
            frames = source.list((*base, 'raw'))
            for entry in sorted(frames, key=lambda item: item.name):
                if counts[kind] >= 2:
                    break
                if not stat.S_ISREG(entry.mode) or not entry.name.endswith('_color_head.jpg'):
                    continue
                parts = (*base, 'raw', entry.name)
                content = read_limited(source, parts, 10_000_000)
                save_image(store, row['id'], content, '抓取照片' if kind == 'pick' else '放置感知照片', kind, '/'.join(parts))
                counts[kind] += 1
        except (OSError, ValueError):
            continue
    return sum(counts.values())
