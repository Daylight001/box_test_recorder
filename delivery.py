"""Portable, versioned test data. Imported ledgers never share the robot's live store."""
from __future__ import annotations

import hashlib
import io
import json
import re
import zipfile
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from PIL import Image

from model import FILTERS, OUTCOMES, Store, csv_data, day_string, filtered, metrics, outcome_label
from reports import BASE_MIME, build_export, picked_evidence

MAX_UPLOAD = 64 * 1024**2
MAX_UNPACKED = 128 * 1024**2
MANIFEST = '交接数据.json'
FIELDS = ('occurred task_number pick_slot place_slot pick_method place_method color lower_color outcome quality '
          'excluded debug_confirmed issue direction description notes source source_time task_id job_id robot_pallet '
          'robot_station pick_status place_status robot_pick_code robot_place_code robot_message source_warning').split()
PHASE = 'name pick_method place_method conditions started'.split()
OPTIONS = {'xlsx', 'csv', 'pdf', 'photos', 'portable'}
KEY = re.compile(r'[a-f0-9]{32}\Z')
LEGACY_PICTURE = re.compile(r'图片/[0-9]{4}-[0-9]{2}-[0-9]{2}/[0-9]+_[0-9]+_[a-f0-9]{64}\.(?:jpg|png|webp)\Z')

PHOTO_TYPES = {'现场':'现场', 'pick':'抓取', 'place':'放置感知'}
PHOTO_EXTENSIONS = {'jpg':'JPEG','png':'PNG','webp':'WEBP'}
PHOTO_SUFFIX = re.compile(r'\d{2,}\.(?:jpg|png|webp)\Z', re.ASCII)
DIGEST = re.compile(r'[a-f0-9]{64}\Z')


def photo_prefix(day, seq, task, occurred, kind):
    task = re.sub(r'[^0-9A-Za-z\u4e00-\u9fff-]+', '-', task[:24]).strip('-') or '未填'
    time = datetime.fromisoformat(occurred).strftime('%H-%M-%S')
    return f"图片/{day}/记录{seq:03d}_任务{task}_{time}_{PHOTO_TYPES.get(kind, '其他')}_"


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def dates(query):
    first = date.fromisoformat(day_string(query['day']))
    last = date.fromisoformat(day_string(query.get('end') or query['day']))
    distance = (last - first).days
    if not 0 <= distance <= 365:
        raise ValueError('请选择正确日期范围，每次最多 366 天')
    return [(first + timedelta(days=i)).isoformat() for i in range(distance + 1)]


def selection(store, query):
    days = dates(query)
    filters = {k:v for k,v in query.items() if k in FILTERS}
    if len(days) > 1 and any(key in filters for key in ('phase_id','phase_ids')):
        raise ValueError('阶段筛选只能用于单天导出')
    rows = [r for day in days for r in filtered(store.rows(day), filters)]
    return days, filters, rows


def origin(store):
    with store.connect(write=True) as conn:
        conn.execute('CREATE TABLE IF NOT EXISTS delivery_identity (id INTEGER PRIMARY KEY CHECK(id=1), key TEXT NOT NULL)')
        conn.execute('INSERT OR IGNORE INTO delivery_identity VALUES (1,?)', (uuid4().hex,))
        return conn.execute('SELECT key FROM delivery_identity WHERE id=1').fetchone()['key']


def delivery_evidence(rows, query):
    if query.get('all_photos') == '1':
        return [(row, photo) for row in rows for photo in row['evidence']]
    images = {int(i) for i in query['images'].split(',') if i} if 'images' in query else None
    return picked_evidence(rows, images)


def package(store, query, source=None):
    days, filters, rows = selection(store, query)
    parts = set(query['parts'].split(','))
    if not parts or parts - OPTIONS or not rows:
        raise ValueError('请选择要导出的内容和非空记录范围')
    refs = {}
    if source:
        with store.connect() as conn:
            refs = {r['local_id']:r for r in conn.execute('SELECT * FROM delivery_rows')}
        for row in rows:
            row['seq'] = refs[row['id']]['original_seq']
    scope = days[0] if len(days) == 1 else f'{days[0]} 至 {days[-1]}'
    evidence = delivery_evidence(rows, query) if 'photos' in parts or 'pdf' in parts else []
    photo_ids = {photo['id'] for _, photo in evidence}
    if 'portable' in parts and 'photos' in parts:
        photos = [store.images/photo['file'] for _, photo in evidence]
        total_bytes = sum(path.stat().st_size for path in photos if path.is_file())
        if total_bytes > MAX_UNPACKED:
            raise ValueError('交接照片过多，请缩短日期范围或减少照片')

    if len(days) == 1 and len(parts) == 1 and parts <= BASE_MIME.keys():
        ext = next(iter(parts))
        return ext, scope, build_export(ext, store, scope, rows, filters, photo_ids)

    out = io.BytesIO()
    by_row = {}
    photo_rows_by_day = {day: [] for day in days}
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
        if len(days) == 1:
            for ext, name in (('xlsx','测试记录.xlsx'), ('csv','测试明细.csv'), ('pdf','测试报告.pdf')):
                if ext in parts:
                    archive.writestr(name, build_export(ext, store, scope, rows, filters, photo_ids))
        else:
            for ext, name in (('xlsx','测试记录.xlsx'), ('csv','测试明细.csv'), ('pdf','测试报告.pdf')):
                if ext in parts:
                    archive.writestr(f'汇总/{name}', build_export(ext, store, scope, rows, filters, photo_ids))
            for day in days:
                day_rows = [row for row in rows if row['day'] == day]
                day_evidence = [(row, photo) for row, photo in evidence if row['day'] == day]
                day_ids = {photo['id'] for _, photo in day_evidence}
                day_scope = day
                for ext, name in (('xlsx','测试记录.xlsx'), ('csv','测试明细.csv'), ('pdf','测试报告.pdf')):
                    if ext in parts:
                        archive.writestr(f'{day}/{name}', build_export(ext, store, day_scope, day_rows, filters, day_ids))

        if 'photos' in parts:
            ordinals = Counter()
            for row, photo in evidence:
                path = store.images / photo['file']
                metadata = (row['day'], row['seq'], row['task_number'], row['occurred'][:19].replace('T',' '),
                            row['pick_slot'].replace('-', '‑'), row['place_slot'].replace('-', '‑'),
                            PHOTO_TYPES.get(photo['kind'], '其他'), photo['label'])
                if not path.is_file():
                    photo_rows_by_day[row['day']].append((*metadata, '', '本机照片缺失'))
                    continue
                data = path.read_bytes()
                ext = path.suffix.lower().lstrip('.')
                if ext not in PHOTO_EXTENSIONS:
                    raise ValueError('存在不支持的照片格式')
                digest = sha(data)
                prefix = photo_prefix(row['day'], row['seq'], row['task_number'], row['occurred'], photo['kind'])
                key = prefix.casefold()
                ordinals[key] += 1
                filename = f'{prefix}{ordinals[key]:02d}.{ext}'
                if len(days) > 1:
                    marker = f'图片/{row["day"]}/'
                    relative = prefix[len(marker):] if prefix.startswith(marker) else Path(prefix).name
                    filename = f'{row["day"]}/图片/{relative}{ordinals[key]:02d}.{ext}'
                archive.writestr(filename, data)
                photo_rows_by_day[row['day']].append((*metadata, filename, '已收录'))
                by_row.setdefault(row['id'], []).append(dict(path=filename, sha256=digest, label=photo['label'], kind=photo['kind'],
                                                           export_selected=bool(photo['export_selected'])))
            headers = ('日期','序号','任务序号','记录时间','取箱格位（行-列-层）','放箱格位（行-列-层）','照片类型','说明','包内路径','状态')
            if len(days) == 1:
                archive.writestr('图片清单.csv', csv_data(headers, photo_rows_by_day[days[0]]))
            else:
                all_photo_rows = [item for day in days for item in photo_rows_by_day[day]]
                archive.writestr('汇总/图片清单.csv', csv_data(headers, all_photo_rows))
                for day in days:
                    archive.writestr(f'{day}/图片清单.csv', csv_data(headers, photo_rows_by_day[day]))

        if 'portable' in parts:
            label = query.get('label','').strip() or '测试台账'
            with store.connect() as conn:
                phases = {p['id']:dict(p) for p in conn.execute('SELECT * FROM phases WHERE day BETWEEN ? AND ?', (days[0], days[-1]))}
            records = []
            for row in rows:
                ref = refs.get(row['id'])
                fields = {k:row[k] for k in FIELDS}
                phase = {k:phases[row['phase_id']][k] for k in PHASE}
                records.append(dict(id=ref['external_id'] if ref else row['id'], seq=ref['original_seq'] if ref else row['seq'],
                                    day=row['day'], fields=fields, phase=phase, photos=by_row.get(row['id'],[])))
            archive.writestr(MANIFEST, encoded(dict(format='box-test-delivery', version=2,
                                                  origin=source or origin(store), label=label[:100], records=records)))
    if 'portable' in parts and out.tell() > MAX_UPLOAD:
        raise ValueError('交接包超过 64 MiB，请缩短日期范围或减少照片')
    return 'zip', scope, out.getvalue()

def text(value, limit):
    if not isinstance(value,str) or len(value)>limit or '\x00' in value:
        raise ValueError('交接数据的文字字段无效')
    return value


def stamp(value, day=None):
    text(value,40)
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None or 'T' not in value or (day and parsed.date().isoformat()!=day):
        raise ValueError('交接数据的记录时间无效')


def parse(body):
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            infos = archive.infolist()
            names = archive.namelist()
            if len(names)>12000 or len(set(names))!=len(names) or sum(x.file_size for x in infos)>MAX_UNPACKED:
                raise ValueError('交接包过大或包含重复文件')
            if MANIFEST not in names:
                raise ValueError('此 ZIP 没有可导入数据；请重新导出并勾选「可导入数据」')
            doc = json.loads(archive.read(MANIFEST))
            if doc['format']!='box-test-delivery' or type(doc['version']) is not int or doc['version'] not in (1,2):
                raise ValueError('不支持的交接包版本')
            if not KEY.fullmatch(doc['origin']):
                raise ValueError('无效的台账来源')
            text(doc['label'],100)
            records = doc['records']
            if not isinstance(records,list) or not 0<len(records)<=10000:
                raise ValueError('交接记录数量无效')
            ids, blobs = set(), {}
            names = set(names)
            for item in records:
                rid, seq, day = item['id'],item['seq'],day_string(item['day'])
                if type(rid) is not int or not 0<rid<2**63 or rid in ids or type(seq) is not int or not 0<seq<2**63:
                    raise ValueError('交接记录编号无效或重复')
                ids.add(rid)
                fields, phase = item['fields'],item['phase']
                if not isinstance(fields,dict) or not isinstance(phase,dict) or set(fields)!=set(FIELDS) or set(phase)!=set(PHASE):
                    raise ValueError('交接数据字段不完整')
                for key,value in fields.items():
                    if key in ('excluded','debug_confirmed'):
                        if type(value) is not int or value not in (0,1):
                            raise ValueError('记录用途无效')
                    elif key!='source' or value is not None:
                        text(value, 20000 if key=='robot_message' else 5000)
                for value in phase.values():
                    text(value,5000)
                stamp(fields['occurred'],day)
                stamp(phase['started'],day)
                if fields['outcome'] not in OUTCOMES or fields['debug_confirmed']>fields['excluded']:
                    raise ValueError('现场结果或记录用途无效')
                if not isinstance(item['photos'],list):
                    raise ValueError('照片清单无效')
                for photo in item['photos']:
                    path = photo['path']
                    digest = photo['sha256']
                    text(photo['label'],500)
                    text(photo['kind'],30)
                    if type(photo.get('export_selected', True)) is not bool:
                        raise ValueError('照片导出标记无效')
                    if doc['version'] == 1:
                        valid_path = LEGACY_PICTURE.fullmatch(path) and digest == Path(path).stem.rsplit('_',1)[-1]
                    else:
                        prefix = photo_prefix(day, seq, fields['task_number'], fields['occurred'], photo['kind'])
                        relative_prefix = prefix.removeprefix(f'图片/{day}/')
                        dated_prefix = f'{day}/图片/{relative_prefix}'
                        suffix = path[len(dated_prefix):] if path.startswith(dated_prefix) else path[len(prefix):]
                        valid_path = (path.startswith(prefix) or path.startswith(dated_prefix)) and PHOTO_SUFFIX.fullmatch(suffix)
                    if path not in names or not valid_path or not DIGEST.fullmatch(digest):
                        raise ValueError('照片路径或校验码无效')
                    if path in blobs:
                        if sha(blobs[path]) != digest:
                            raise ValueError('照片校验码不一致')
                    else:
                        if not 0 < archive.getinfo(path).file_size <= 15_000_000:
                            raise ValueError('照片过大或照片为空')
                        data = archive.read(path)
                        if sha(data)!=digest:
                            raise ValueError('照片文件校验失败')
                        with Image.open(io.BytesIO(data)) as image:
                            if image.format != PHOTO_EXTENSIONS[Path(path).suffix[1:]] or image.width*image.height>30_000_000:
                                raise ValueError('照片格式或尺寸无效')
                            image.verify()
                        blobs[path] = data
            return doc, blobs
    except (zipfile.BadZipFile, KeyError, TypeError, AttributeError, OSError, RuntimeError, NotImplementedError, Image.DecompressionBombError) as error:
        raise ValueError('交接包不完整、已损坏或格式不受支持') from error


class Deliveries:
    def __init__(self, home):
        self.root = home / 'received'

    def list(self):
        if not self.root.is_dir():
            return []
        return [json.loads(meta.read_text(encoding='utf-8')) for meta in sorted(self.root.glob('*/source.json')) if KEY.fullmatch(meta.parent.name)]

    def store(self, key):
        if not KEY.fullmatch(key) or not (self.root/key/'source.json').is_file():
            raise FileNotFoundError
        return Store(self.root/key)

    def accept(self, body, confirmation, local):
        doc, blobs = parse(body)
        key = doc['origin']
        folder = self.root/key
        result = dict(origin=key,label=doc['label'],days=sorted({x['day'] for x in doc['records']}),
                      total=len(doc['records']),photos=len(blobs),new=0,duplicates=0,conflicts=0,overlap=0,examples=[],token=sha(body))
        if confirmation is not None and confirmation!=result['token']:
            raise ValueError('文件已更换，请重新预览')
        own = False
        with local.connect() as conn:
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='delivery_identity'").fetchone():
                own = conn.execute('SELECT key FROM delivery_identity WHERE id=1').fetchone()['key']==key
        if own:
            raise ValueError('这是从当前本机台账导出的包，无需再次导入')
        local_paths = {(day,r['source']) for day in result['days'] for r in local.rows(day, infer=False) if r['source']}
        known = (folder/'source.json').is_file()
        store = Store(folder) if confirmation is not None else self.store(key) if known else None
        def update(conn):
            if confirmation is not None:
                conn.execute('CREATE TABLE IF NOT EXISTS delivery_rows (external_id INTEGER PRIMARY KEY, local_id INTEGER NOT NULL REFERENCES records(id), original_seq INTEGER NOT NULL, digest TEXT NOT NULL)')
            old = {r['external_id']:r for r in conn.execute('SELECT * FROM delivery_rows')} if conn else {}
            phase_ids = {}
            if conn:
                for p in conn.execute('SELECT * FROM phases'):
                    phase_ids[p['day'], encoded({k:p[k] for k in PHASE})] = p['id']
            for item in doc['records']:
                rid, day, fields, phase = item['id'],item['day'],item['fields'],item['phase']
                digest = sha(encoded([day, fields, phase]))
                if (day,fields['source']) in local_paths:
                    result['overlap'] += 1
                match = old.get(rid)
                same_path = conn.execute('SELECT id,outcome FROM records WHERE day=? AND source=?',(day,fields['source'])).fetchone() if conn and fields['source'] else None
                if (match and match['digest']!=digest) or (same_path and (not match or same_path['id']!=match['local_id'])):
                    result['conflicts'] += 1
                    if len(result['examples'])<8:
                        prior = conn.execute('SELECT outcome FROM records WHERE id=?', (match['local_id'],)).fetchone() if match else same_path
                        result['examples'].append(f"{day} 第 {item['seq']} 条 · 已有：{outcome_label(prior['outcome'])}；来件：{outcome_label(fields['outcome'])}")
                    continue
                result['duplicates' if match else 'new'] += 1
                if confirmation is None:
                    continue
                if match:
                    local_id = match['local_id']
                else:
                    store._setup(conn, day)
                    phase_key = (day, encoded(phase))
                    if phase_key not in phase_ids:
                        phase_ids[phase_key] = conn.execute('INSERT INTO phases(day,name,pick_method,place_method,conditions,started) VALUES (?,?,?,?,?,?)', (day,*(phase[k] for k in PHASE))).lastrowid
                    values = {**fields, 'phase_id':phase_ids[phase_key]}
                    occurred = values.pop('occurred')
                    local_id = store._insert(conn, day, occurred, **values)
                    conn.execute('INSERT INTO delivery_rows VALUES (?,?,?,?)',(rid,local_id,item['seq'],digest))
                for photo in item['photos']:
                    filename = photo['sha256'] + Path(photo['path']).suffix
                    target = store.images/filename
                    if not target.is_file():
                        target.write_bytes(blobs[photo['path']])
                    photo_key = sha(encoded([photo['sha256'],photo['kind'],photo['label']]))
                    conn.execute('INSERT OR IGNORE INTO evidence(record_id,label,file,kind,remote_key,export_selected) VALUES (?,?,?,?,?,?)',
                                 (local_id,photo['label'],filename,photo['kind'],photo_key,int(photo.get('export_selected', True))))
        if store:
            with store.connect(write=confirmation is not None) as conn:
                update(conn)
            if confirmation is not None and not known:
                meta = folder/'source.tmp'
                meta.write_bytes(encoded(dict(id=key,label=doc['label'])))
                meta.replace(folder/'source.json')
        else:
            update(None)
        return result

    def records(self, query):
        store = self.store(query['dataset'])
        _, _, rows = selection(store,query)
        with store.connect() as conn:
            refs = {r['local_id']:r['original_seq'] for r in conn.execute('SELECT local_id,original_seq FROM delivery_rows')}
        for row in rows:
            row['seq'] = refs[row['id']]
        return {'stats':metrics(rows),'rows':rows}
