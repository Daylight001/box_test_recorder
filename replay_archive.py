"""Publish archived robot executions one by one without changing their files."""

import argparse
from datetime import date
from pathlib import Path
import re
import shutil
import tempfile
import time


EXECUTION_DIR = re.compile(r'\d{2}-\d{2}-\d{2}-\d{6}_\d+-\d+-\d+_to_\d+-\d+-\d+')


def replay(source: Path, root: Path, interval: float) -> None:
    day = date.fromisoformat(source.name).isoformat()
    source = source.resolve(strict=True)
    root = root.resolve()
    if source == root or root in source.parents or source in root.parents:
        raise ValueError('The archive and replay root must be separate directories.')
    if interval < 0:
        raise ValueError('The interval must be nonnegative.')
    records = sorted(path for path in source.iterdir()
                     if path.is_dir() and EXECUTION_DIR.fullmatch(path.name))
    if not records or any(not (path / 'task.json').is_file() for path in records):
        raise ValueError('Each selected execution directory must contain task.json.')
    destination = root / day
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.replay-', dir=destination) as staging:
        for index, record in enumerate(records, 1):
            target = destination / record.name
            if target.exists():
                print(f'{index}/{len(records)} already published {target.name}', flush=True)
                continue
            temporary = Path(staging) / record.name
            shutil.copytree(record, temporary)
            temporary.rename(target)
            print(f'{index}/{len(records)} published {target.name}', flush=True)
            if index < len(records):
                time.sleep(interval)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path, help='staged archive directory named YYYY-MM-DD')
    parser.add_argument('root', type=Path, help='replay execution_records directory')
    parser.add_argument('--interval', type=float, default=30, help='seconds between records')
    args = parser.parse_args()
    replay(args.source, args.root, args.interval)
