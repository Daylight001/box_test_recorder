"""Read PalletFlow evidence without guessing which operation produced it."""
import re
import stat
from datetime import date

from palletflow_feed import (
    ARCHIVE_PHASES,
    DATA_TYPE_LABELS,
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
