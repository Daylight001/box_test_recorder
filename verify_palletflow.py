import hashlib
import json
from pathlib import Path, PurePosixPath
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from PIL import Image

from connections import Endpoint
from model import Store, source_record
from palletflow import associations, dates, day_paths, photos
from palletflow_feed import merge_station, snapshot, station_document
from robot_data import LocalSource, download

DAY = '2026-12-05'
GRASP = ('perc-grasp', DAY, '09-00-00-000001_3-2-1')
PLACE = ('perc-place', DAY, '09-01-00-000001_2-1-1')
GRASP_SEL = ('grasp-selection', DAY, '09-00-01-000002_3-2-1')
HOLD_VER = ('hold-verification', DAY, '09-00-20-000003_3-2-1')
PLACE_SEL = ('place-selection', DAY, '09-01-02-000004_2-1-1')
PLACE_VER = ('place-verification', DAY, '09-01-30-000005_2-1-1')
WRIST_CAP = ('wrist_capture', DAY, '090125_123_2-1-1')
WRIST_IBVS = ('wrist_ibvs', '20261205-090120-654321')


class PalletFlowTests(unittest.TestCase):
    def test_evidence_association_does_not_require_identical_archive_timestamp(self):
        from palletflow import evidence_catalog, evidence_paths_for_record, selected_evidence

        recording = '20261205T090000000001'
        pick = ('perc-grasp', DAY, '09-00-00-500000_3-2-1')
        nearby = ('perc-place', DAY, '09-00-01-100000_3-2-1')
        wrong_run = ('perc-place', DAY, '09-00-01-200000_3-2-1')
        other = ('perc-place', DAY, '09-00-01-300000_3-2-1')
        docs = {'source': {'paths': [GRASP_SEL], 'recording_ids': [recording]},
                'other': {'paths': [other], 'recording_ids': []}}
        row = {'source': 'source', 'task_id': 'task1', 'job_id': 'job1', 'pick_slot': '1-2-3'}
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for attempt, context in ((pick, {'recording_id': recording, 'task_id': 'task1'}), (nearby, {}),
                                     (wrong_run, {'recording_id': '20261205T090001200000'}), (other, {}),
                                     (GRASP_SEL, {})):
                dest = root.joinpath(*attempt, 'process', 'visual', 'view')
                dest.mkdir(parents=True)
                (dest / 'result.jpg').write_bytes(b'test')
                root.joinpath(*attempt, 'run.json').write_text(json.dumps({'context': context}), encoding='utf-8')
            source = LocalSource(root)
            confirmed, candidates = evidence_paths_for_record(source, DAY, row, docs, {})
            self.assertEqual(set(confirmed), {GRASP_SEL, pick})
            self.assertEqual(candidates, (nearby,))
            items = evidence_catalog(source, confirmed)
            self.assertEqual({item['category'] for item in items}, {'grasp-selection', 'perc-grasp'})
            with self.assertRaisesRegex(ValueError, '不属于当前测试记录'):
                selected_evidence(source, None, row, confirmed, [items[0]['path'], evidence_catalog(source, candidates)[0]['path']])

    def test_photos_fall_back_per_action_to_linked_selection_frames(self):
        with TemporaryDirectory() as folder:
            base = Path(folder)
            (base / 'source').mkdir()
            source = LocalSource(base / 'source')
            store = Store(base / 'store')
            rid = store.save({'day': DAY, 'occurred': DAY + 'T09:00:00', 'outcome': '待确认'})
            files = ((*GRASP, 'raw', 'preferred_color_head.jpg'), (*GRASP_SEL, 'head-0.jpg'),
                     (*PLACE_SEL, 'head-0.jpg'), (*PLACE_VER, 'head-0.jpg'))
            for parts in files:
                file = source.root.joinpath(*parts)
                file.parent.mkdir(parents=True, exist_ok=True)
                Image.new('RGB', (16, 16)).save(file)
            raw_place = source.root.joinpath(*PLACE, 'raw')
            raw_place.mkdir(parents=True)
            (raw_place / 'broken_color_head.jpg').write_bytes(b'invalid image')
            self.assertEqual(photos(source, store, {'id': rid}, (GRASP_SEL, GRASP, PLACE)), 1)
            paths = (GRASP_SEL, GRASP, PLACE, PLACE_SEL)
            self.assertEqual(photos(source, store, {'id': rid}, paths), 2)
            self.assertEqual(photos(source, store, {'id': rid}, paths), 2)
            evidence = store.rows(DAY)[0]['evidence']
            self.assertEqual({(photo['kind'], photo['remote_key']) for photo in evidence},
                             {('pick', '/'.join(files[0])), ('place', '/'.join(files[2]))})
            self.assertEqual(len(evidence), 2)

    def test_legacy_identity_and_new_format(self):
        from dataclasses import asdict
        legacy = Endpoint()
        address = {k: v for k, v in asdict(legacy).items() if k not in ('scan_mode', 'data_format')}
        expected = hashlib.sha256(json.dumps(address, sort_keys=True).encode()).hexdigest()[:24]
        self.assertEqual(legacy.key, expected)
        self.assertNotEqual(Endpoint.parse({**address, 'data_format': 'palletflow'}).key, legacy.key)

    def test_same_task_retries_and_separate_download_ranges(self):
        root = PurePosixPath('/ssd/upper-manager/data/vision_io/palletflow')
        with TemporaryDirectory() as folder, sqlite3.connect(':memory:') as db:
            db.executescript('CREATE TABLE executions(id, job_id, status, payload);'
                             'CREATE TABLE traces(seq INTEGER PRIMARY KEY, execution_id, payload);')
            db.executemany('INSERT INTO executions VALUES (?, ?, ?, ?)', [
                (identifier, 'job', status, json.dumps({'mode':'task', 'task_id':'A-B-0005',
                    'status':status, 'started_at':f'{DAY}T01:{minute}:00+00:00'}))
                for identifier, status, minute in [('first','completed','00'), ('retry','failed','04')]])
            slot = {'row':1,'col':2,'layer':3}
            trace = {'task_id':'A-B-0005', 'status':'success', 'step_name':'execute_pick',
                     'params':{'diagnostic_context':{'pick_slot':slot,'place_slot':slot}},
                     'result':{'archive_dir': (root / PurePosixPath(*GRASP)).as_posix(),
                               'other': (root / '../perc-grasp' / PurePosixPath(*GRASP[1:])).as_posix()}}
            db.execute('INSERT INTO traces(execution_id,payload) VALUES (?,?)',('first',json.dumps(trace)))
            db.execute('INSERT INTO traces(execution_id,payload) VALUES (?,?)',('first',json.dumps({**trace,'step_name':'execute_place','result':{}})))
            rows = snapshot(db, DAY, root)
            first, retry = sorted(rows)
            self.assertTrue(first.startswith('09-00-00-'))
            self.assertEqual(associations(rows), {first:(GRASP,), retry:()})
            self.assertEqual(rows[retry]['place']['status'], '未执行')
            base = Path(folder)
            for parts in (GRASP, PLACE):
                path = base / 'source' / Path(*parts)
                path.mkdir(parents=True)
                (path/'run.log').write_text('fixture')
            store = Store(base/'store')
            self.assertEqual(store.ingest(DAY,[source_record(DAY,k,v) for k,v in rows.items()])['added'],2)
            records = store.rows(DAY)
            self.assertEqual([r['task_number'] for r in records], ['05','05'])
            self.assertEqual(records[0]['pick_slot'],'1-2-3')
            self.assertEqual(records[0]['outcome'],'待确认')
            raw = base / 'source' / Path(*GRASP) / 'raw'
            raw.mkdir()
            Image.new('RGB', (16,16), '#eeee44').save(raw/'sample_color_head.jpg')
            source = LocalSource(base/'source')
            self.assertEqual(photos(source,store,records[0],(GRASP,)),1)
            self.assertEqual(len(store.rows(DAY)[0]['evidence']),1)
            for selected, expected in ((None, (GRASP,PLACE)), (records, (GRASP,))):
                result = download(source,store,DAY,str(base/'out'),selected,records,{},lambda **_:None,
                                  evidence_paths=associations(rows),whole_paths=day_paths(source,DAY))
                target = Path(result['path'])
                self.assertEqual({x.relative_to(target).parts[:-1] for x in target.rglob('run.log')}, set(expected))
                manifest = (target/'记录清单.csv').read_text(encoding='utf-8-sig')
                self.assertIn('未关联感知目录',manifest)
                self.assertEqual('未关联现场记录' in manifest, selected is None)

    def test_station_log_preserves_record_on_database_overlap(self):
        root = PurePosixPath('/ssd/upper-manager/data/vision_io/palletflow')
        recording_id = '20261205T090000000001'
        slot = {'row':1, 'col':2, 'layer':3}
        header = {'recording_id':recording_id, 'job_id':'job', 'task_id':'A-B-0005',
                  'pick_slot':slot, 'place_slot':slot}
        debug_path = '/tmp/upper-manager-palletflow-demo/plugin_perception/debug/' + '/'.join(PLACE)
        def line(tag, value):
            return f'{DAY}T09:00:00 {tag} {json.dumps(value)}\n'
        raw = json.dumps(header) + '\n' + line('现场感知', {'success':True, 'debug_dir':debug_path})
        raw += line('码垛放箱', {'success':True, 'stage':'after_shift'})
        station = station_document(raw + line('码垛放箱', {'success':True, 'executed_steps':['release']}).rstrip(),
                                   recording_id, root)
        self.assertEqual(station['place']['status'], '部分执行')
        self.assertEqual(station['pick']['status'], '未记录')
        self.assertEqual(station['paths'], [PLACE])
        raw += line('码垛放箱', {'success':True, 'executed_steps':['release']})
        station = station_document(raw, recording_id, root)
        self.assertEqual(station['place']['status'], '成功')
        with TemporaryDirectory() as folder, sqlite3.connect(':memory:') as db:
            store = Store(Path(folder))
            db.executescript('CREATE TABLE executions(id, job_id, status, payload);'
                             'CREATE TABLE traces(seq INTEGER PRIMARY KEY, execution_id, payload);')
            db.execute('INSERT INTO executions VALUES (?,?,?,?)', ('exec','job','completed',json.dumps({
                'mode':'task','task_id':header['task_id'],'started_at':f'{DAY}T01:00:00+00:00','status':'completed'})))
            trace = {'task_id':header['task_id'],'step_name':'execute_place','status':'success',
                     'params':{'diagnostic_context':header}}
            db.execute('INSERT INTO traces(execution_id,payload) VALUES (?,?)', ('exec',json.dumps(trace)))

            def ingest(documents):
                return store.ingest(DAY, [source_record(DAY,k,v) for k,v in documents.items()])

            logs = {recording_id: station}
            self.assertEqual(ingest(merge_station({},logs))['added'],1)
            row, = store.rows(DAY)
            store.save({**row, 'notes':'现场记录保留'}, row['id'])
            combined = merge_station(snapshot(db,DAY,root),logs)
            self.assertEqual(len(combined),1)
            self.assertEqual(ingest(combined)['added'],0)
            self.assertEqual(ingest(snapshot(db,DAY,root))['added'],0)
            updated, = store.rows(DAY)
            self.assertEqual((updated['id'],updated['notes'],updated['outcome']), (row['id'],'现场记录保留','待确认'))
            self.assertEqual(associations(combined,store.source_aliases(DAY))[updated['source']],(PLACE,))

    def test_station_method_uses_completed_motion_steps(self):
        root = PurePosixPath('/ssd/upper-manager/data/vision_io/palletflow')
        recording_id = '20261205T090000000001'
        header = json.dumps({'recording_id':recording_id,'job_id':'job','task_id':'A-B-0001'}) + '\n'
        def line(tag, **event):
            return f'{DAY}T09:00:00 {tag} {json.dumps(dict(success=True, **event))}\n'
        pick = line('拆垛抓取', stage='after_pull', executed_steps=['box_lift'])
        shifted = line('码垛放箱', stage='after_shift')
        pushed = line('码垛放箱', executed_steps=['release','blocked_retreat_path','push'])
        station = station_document(header + pick + shifted, recording_id, root)
        self.assertEqual(station['pick']['method'], '侧拉式抓')
        self.assertEqual(station['place']['method'], '')
        station = station_document(header + pick + shifted + pushed, recording_id, root)
        self.assertEqual(station['place']['method'], '侧推式放')
        direct = line('拆垛抓取', executed_steps=['pre_close_lift','gripper_close'])
        station = station_document(header + pick + direct, recording_id, root)
        self.assertEqual(station['pick']['method'], '')

    def test_all_vision_io_archive_dirs_and_station_tags(self):
        root = PurePosixPath('/ssd/upper-manager/data/vision_io/palletflow')
        recording_id = '20261205T090000000001'
        slot = {'row': 1, 'col': 2, 'layer': 3}
        header = {'recording_id': recording_id, 'job_id': 'job', 'task_id': 'A-B-0005',
                  'pick_slot': slot, 'place_slot': slot}
        def line(tag, value):
            return f'{DAY}T09:00:00 {tag} {json.dumps(value, ensure_ascii=False)}\n'
        raw = json.dumps(header) + '\n'
        raw += line('现场感知', {
            'success': True,
            'debug_dir': '/tmp/upper-manager-palletflow-demo/plugin_perception/debug/' + '/'.join(GRASP),
            'archive_dir': 'data/vision_io/palletflow/' + '/'.join(GRASP_SEL),
        })
        raw += line('拆垛抓取', {'success': True, 'executed_steps': ['box_lift']})
        raw += line('持箱复核', {'success': True, 'archive_dir': 'data/vision_io/palletflow/' + '/'.join(HOLD_VER)})
        raw += line('现场感知', {
            'success': True,
            'debug_dir': '/tmp/upper-manager-palletflow-demo/plugin_perception/debug/' + '/'.join(PLACE),
            'archive_dir': 'data/vision_io/palletflow/' + '/'.join(PLACE_SEL),
        })
        raw += line('码垛放箱', {'success': True, 'executed_steps': ['release']})
        raw += line('放箱复核', {'success': True, 'archive_dir': 'data/vision_io/palletflow/' + '/'.join(PLACE_VER)})
        station = station_document(raw, recording_id, root)
        expected_linked = sorted([GRASP, GRASP_SEL, HOLD_VER, PLACE, PLACE_SEL, PLACE_VER])
        self.assertEqual(station['paths'], expected_linked)

        with TemporaryDirectory() as folder:
            base = Path(folder)
            all_dirs = [GRASP, GRASP_SEL, HOLD_VER, PLACE, PLACE_SEL, PLACE_VER, WRIST_CAP, WRIST_IBVS]
            for parts in all_dirs:
                path = base / 'source' / Path(*parts)
                path.mkdir(parents=True)
                (path / 'run.json').write_text('{"ok":true}')
            # Unrelated other day wrist_ibvs should not appear for DAY
            other_ibvs = base / 'source' / 'wrist_ibvs' / '20261206-100000-000001'
            other_ibvs.mkdir(parents=True)
            (other_ibvs / 'run.log').write_text('other')
            source = LocalSource(base / 'source')
            self.assertEqual(dates(source), ['2026-12-06', DAY])
            self.assertEqual(day_paths(source, DAY), sorted(all_dirs))

            store = Store(base / 'store')
            docs = merge_station({}, {recording_id: station})
            self.assertEqual(store.ingest(DAY, [source_record(DAY, k, v) for k, v in docs.items()])['added'], 1)
            records = store.rows(DAY)
            # Archives without the supported head-camera files are skipped.
            self.assertEqual(photos(source, store, records[0], tuple(expected_linked)), 0)

            # Single-record download gets all 6 linked archive dirs
            r_sel = download(source, store, DAY, str(base / 'out_sel'), records, records, {}, lambda **_: None,
                             evidence_paths=associations(docs), whole_paths=day_paths(source, DAY))
            t_sel = Path(r_sel['path'])
            self.assertEqual({x.relative_to(t_sel).parts[:-1] for x in t_sel.rglob('run.json')}, set(expected_linked))

            # Whole-day download gets all 8 dirs (including 2-level wrist_ibvs and 3-level wrist_capture)
            r_all = download(source, store, DAY, str(base / 'out_all'), None, records, {}, lambda **_: None,
                             evidence_paths=associations(docs), whole_paths=day_paths(source, DAY))
            t_all = Path(r_all['path'])
            self.assertEqual({x.relative_to(t_all).parts[:-1] for x in t_all.rglob('run.json')}, set(all_dirs))
            manifest = (t_all / '记录清单.csv').read_text(encoding='utf-8-sig')
            self.assertIn('/'.join(WRIST_IBVS), manifest)
            self.assertIn('/'.join(WRIST_CAP), manifest)
            self.assertIn('/'.join(GRASP_SEL), manifest)
            self.assertIn('/'.join(HOLD_VER), manifest)
            self.assertIn('/'.join(PLACE_VER), manifest)

    def test_intermediate_step_failure_and_deadline_auto_capture_anomaly(self):
        root = PurePosixPath('/ssd/upper-manager/data/vision_io/palletflow')
        with sqlite3.connect(':memory:') as db:
            db.executescript('CREATE TABLE executions(id, job_id, status, payload);'
                             'CREATE TABLE traces(seq INTEGER PRIMARY KEY, execution_id, payload);')
            # Case 1: place_adjust_waist fails with deadline exceeded + execution error has chassis cancel
            db.execute('INSERT INTO executions VALUES (?,?,?,?)', (
                'exec-deadline', 'job', 'failed', json.dumps({
                    'mode': 'queue', 'status': 'failed', 'current_task_id': 'A-B-0010',
                    'started_at': f'{DAY}T08:07:06+00:00', 'finished_at': f'{DAY}T08:08:02+00:00',
                    'error': '外部服务调用失败。\n原因：任务在 place_adjust_waist 步骤失败（external_service_error）：底盘任务执行失败：底盘任务已取消',
                })))
            db.execute('INSERT INTO traces(execution_id,payload) VALUES (?,?)', ('exec-deadline', json.dumps({
                'task_id': 'A-B-0010', 'step_name': 'execute_pick', 'status': 'success',
                'timestamp': f'{DAY}T08:07:10+00:00', 'result': {'message': '拆垛抓取完成'},
            })))
            db.execute('INSERT INTO traces(execution_id,payload) VALUES (?,?)', ('exec-deadline', json.dumps({
                'task_id': 'A-B-0010', 'step_name': 'place_adjust_waist', 'status': 'failed',
                'timestamp': f'{DAY}T08:07:50+00:00',
                'error': '持箱调腰失败：持箱联动 双臂 failed: Command execution exceeded its deadline',
            })))

            # Case 2: transit_to_place fails with chassis cancellation only
            db.execute('INSERT INTO executions VALUES (?,?,?,?)', (
                'exec-chassis', 'job', 'failed', json.dumps({
                    'mode': 'queue', 'status': 'failed', 'current_task_id': 'A-B-0011',
                    'started_at': f'{DAY}T08:09:00+00:00', 'finished_at': f'{DAY}T08:09:20+00:00',
                })))
            db.execute('INSERT INTO traces(execution_id,payload) VALUES (?,?)', ('exec-chassis', json.dumps({
                'task_id': 'A-B-0011', 'step_name': 'execute_pick', 'status': 'success',
                'timestamp': f'{DAY}T08:09:05+00:00', 'result': {'message': '拆垛抓取完成'},
            })))
            db.execute('INSERT INTO traces(execution_id,payload) VALUES (?,?)', ('exec-chassis', json.dumps({
                'task_id': 'A-B-0011', 'step_name': 'transit_to_place', 'status': 'failed',
                'timestamp': f'{DAY}T08:09:18+00:00',
                'error': '底盘任务执行失败：底盘任务已取消',
            })))

            rows = snapshot(db, DAY, root)
            records = sorted((source_record(DAY, k, v) for k, v in rows.items()), key=lambda r: r['task_number'])
            self.assertEqual(len(records), 2)
            self.assertEqual(records[0]['pick_status'], '成功')
            self.assertEqual(records[0]['place_status'], '未执行')
            self.assertEqual(records[0]['outcome'], '执行异常')
            self.assertEqual(records[0]['issue'], '步骤超时')
            self.assertIn('place_adjust_waist', records[0]['description'])
            self.assertIn('底盘任务执行失败', records[0]['description'])

            self.assertEqual(records[1]['outcome'], '执行异常')
            self.assertEqual(records[1]['issue'], '底盘任务执行失败')
            self.assertIn('transit_to_place', records[1]['description'])

    def test_generic_tail_debug_dir_dynamic_phase_post_place_error_and_empty_skip(self):
        from palletflow import evidence_catalog, evidence_paths_for_record

        root = PurePosixPath('/home/fiveages/box_handing/upper-manager-merged-20261220/data/vision_io/palletflow')
        recording_id = '20261205T090000000001'
        slot = {'row': 1, 'col': 2, 'layer': 3}
        header = {'recording_id': recording_id, 'job_id': 'job', 'task_id': 'A-B-0008',
                  'pick_slot': slot, 'place_slot': slot}
        custom_phase = ('custom-box-check', DAY, '09-00-02-000001_3-2-1')

        def line(tag, value):
            return f'{DAY}T09:00:00 {tag} {json.dumps(value, ensure_ascii=False)}\n'

        relocated_debug = (
            '/home/fiveages/box_handing/upper-manager-merged-20261220/data/runtime/palletflow/'
            'upper-manager-palletflow-xyz123/plugin_perception/debug/' + '/'.join(GRASP)
        )
        traversal_debug = '/tmp/upper-manager-palletflow-xyz/../perc-place/' + '/'.join(PLACE[1:])
        raw = json.dumps(header) + '\n'
        raw += line('现场感知', {
            'success': True,
            'debug_dir': relocated_debug,
            'archive_dir': 'data/vision_io/palletflow/' + '/'.join(custom_phase),
            'artifacts_dir': traversal_debug,
        })
        station = station_document(raw, recording_id, root)
        self.assertEqual(station['paths'], sorted([custom_phase, GRASP]))

        # Dynamic subdirectory discovery in dates(), day_paths(), and evidence_catalog()
        with TemporaryDirectory() as folder:
            base = Path(folder)
            for parts in (GRASP, custom_phase):
                p = base / 'source' / Path(*parts)
                p.mkdir(parents=True)
                Image.new('RGB', (12, 12)).save(p / 'preview.jpg')
            source = LocalSource(base / 'source')
            self.assertEqual(dates(source), [DAY])
            self.assertEqual(day_paths(source, DAY), sorted([custom_phase, GRASP]))
            docs = merge_station({}, {recording_id: station})
            key = next(iter(docs))
            confirmed, _ = evidence_paths_for_record(source, DAY, {'source': key, 'task_id': 'A-B-0008', 'job_id': 'job'}, docs, {})
            self.assertEqual(set(confirmed), {GRASP, custom_phase})
            items = evidence_catalog(source, confirmed)
            self.assertEqual({item['category'] for item in items}, {'perc-grasp', 'custom-box-check'})

        # Post-place failure (verify_placement fails after execute_place succeeds) + empty-slot skip
        with sqlite3.connect(':memory:') as db:
            db.executescript('CREATE TABLE executions(id, job_id, status, payload);'
                             'CREATE TABLE traces(seq INTEGER PRIMARY KEY, execution_id, payload);')
            db.execute('INSERT INTO executions VALUES (?,?,?,?)', (
                'exec-verify-fail', 'job', 'failed', json.dumps({
                    'mode': 'queue', 'status': 'failed', 'current_task_id': 'A-B-0020',
                    'started_at': f'{DAY}T08:10:00+00:00', 'finished_at': f'{DAY}T08:11:00+00:00',
                })))
            db.execute('INSERT INTO traces(execution_id,payload) VALUES (?,?)', ('exec-verify-fail', json.dumps({
                'task_id': 'A-B-0020', 'step_name': 'execute_pick', 'status': 'success',
                'timestamp': f'{DAY}T08:10:10+00:00', 'result': {'message': '拆垛抓取完成'},
            })))
            db.execute('INSERT INTO traces(execution_id,payload) VALUES (?,?)', ('exec-verify-fail', json.dumps({
                'task_id': 'A-B-0020', 'step_name': 'execute_place', 'status': 'success',
                'timestamp': f'{DAY}T08:10:40+00:00', 'result': {'message': '码垛放箱完成'},
            })))
            db.execute('INSERT INTO traces(execution_id,payload) VALUES (?,?)', ('exec-verify-fail', json.dumps({
                'task_id': 'A-B-0020', 'step_name': 'verify_placement', 'status': 'failed',
                'timestamp': f'{DAY}T08:10:55+00:00', 'error': '放箱后未确认箱体入槽和高度',
            })))

            db.execute('INSERT INTO executions VALUES (?,?,?,?)', (
                'exec-empty-skip', 'job', 'completed', json.dumps({
                    'mode': 'queue', 'status': 'completed', 'current_task_id': 'A-B-0021',
                    'started_at': f'{DAY}T08:12:00+00:00', 'finished_at': f'{DAY}T08:12:20+00:00',
                })))
            db.execute('INSERT INTO traces(execution_id,payload) VALUES (?,?)', ('exec-empty-skip', json.dumps({
                'task_id': 'A-B-0021', 'step_name': 'execute_pick', 'status': 'success',
                'timestamp': f'{DAY}T08:12:05+00:00',
                'result': {'message': '目标箱位料箱缺失，跳过抓取', 'details': {'pick_empty_skipped': True}},
            })))

            rows = snapshot(db, DAY, root)
            records = sorted((source_record(DAY, k, v) for k, v in rows.items()), key=lambda r: r['task_number'])
            self.assertEqual(len(records), 2)
            # verify_placement failure preserves message even though execute_place succeeded
            self.assertEqual(records[0]['place_status'], '成功')
            self.assertEqual(records[0]['outcome'], '执行异常')
            self.assertIn('verify_placement', records[0]['description'])
            self.assertIn('未确认箱体入槽和高度', records[0]['description'])
            # empty skip is preserved in pick message without false error
            self.assertEqual(records[1]['pick_status'], '成功')
            self.assertEqual(records[1]['place_status'], '未执行')
            self.assertEqual(records[1]['outcome'], '待确认')
            self.assertIn('目标箱位料箱缺失，跳过抓取', records[1]['robot_message'])

    def test_rim_band_six_colors_cross_validation_and_option_a_preservation(self):
        from PIL import ImageDraw
        from palletflow_feed import attach_color_hints, classify_rim_color

        uv = [[100, 100], [300, 100], [300, 260], [100, 260]]
        samples = [
            ('黄色', (205, 185, 26), (20, 65, 175)),     # yellow rim on blue background/interior
            ('蓝色', (20, 68, 175), (205, 185, 26)),     # blue rim on yellow background/interior
            ('灰色', (45, 57, 89), (20, 68, 175)),       # cool-cast site grey rim on blue background
            ('灰色', (128, 128, 128), (205, 185, 26)),   # neutral grey rim
            ('粉色', (242, 148, 178), (20, 68, 175)),    # pink rim
            ('黑色', (24, 24, 28), (240, 240, 240)),     # black rim on white background
            ('白色', (236, 238, 242), (24, 24, 28)),     # white rim on black background
        ]
        with TemporaryDirectory() as folder:
            base = Path(folder)
            for idx, (expected, rim_rgb, bg_rgb) in enumerate(samples):
                img_path = base / f'sample_{idx}.jpg'
                im = Image.new('RGB', (400, 360), bg_rgb)
                draw = ImageDraw.Draw(im)
                # Draw rim box filled with rim_rgb, then overwrite hollow interior with bg_rgb
                draw.rectangle([100, 100, 300, 260], fill=rim_rgb)
                draw.rectangle([136, 130, 264, 230], fill=bg_rgb)
                im.save(img_path, quality=95)
                got = classify_rim_color(img_path, uv)
                self.assertIsNotNone(got, f'failed for {expected}')
                self.assertEqual(got[0], expected, f'expected {expected}, got {got}')

            # Cross-validation: grasp-selection + hold-verification agree -> recommend; disagree -> conservative conflict
            pf_root = base / 'vision_io' / 'palletflow'
            def make_attempt(parts, rim_rgb, evidence_key):
                d = pf_root.joinpath(*parts)
                d.mkdir(parents=True, exist_ok=True)
                im = Image.new('RGB', (400, 360), (240, 240, 240))
                draw = ImageDraw.Draw(im)
                draw.rectangle([100, 100, 300, 260], fill=rim_rgb)
                draw.rectangle([136, 130, 264, 230], fill=(40, 40, 40))
                im.save(d / 'head-0.jpg', quality=95)
                run_doc = {
                    'observations': [{'camera_id': 'head', 'rgb_file': 'head-0.jpg'}],
                    'result': {evidence_key: {'camera_id': 'head', 'candidates': [{'id': 0, 'passed': True, 'uv': uv}]}},
                }
                (d / 'run.json').write_text(json.dumps(run_doc), encoding='utf-8')

            make_attempt(GRASP_SEL, (20, 68, 175), 'occupancy_evidence')
            make_attempt(HOLD_VER, (20, 68, 175), 'vision_evidence')
            conflict_hold = ('hold-verification', DAY, '09-00-25-000003_3-2-1')
            make_attempt(conflict_hold, (205, 185, 26), 'vision_evidence')

            docs = {
                '09-00-01-000001_pf_' + 'a' * 32: {'started_at': f'{DAY}T09:00:01+08:00', 'task': {'task_id': 'A-B-0001'},
                                                    'pick': {'status': '成功'}, 'place': {'status': '成功'},
                                                    'paths': [GRASP_SEL, HOLD_VER]},
                '09-00-02-000001_pf_' + 'b' * 32: {'started_at': f'{DAY}T09:00:02+08:00', 'task': {'task_id': 'A-B-0002'},
                                                    'pick': {'status': '成功'}, 'place': {'status': '成功'},
                                                    'paths': [GRASP_SEL, conflict_hold]},
            }
            cache = {}
            attach_color_hints(docs, pf_root, cache)
            k1, k2 = sorted(docs)
            self.assertEqual(docs[k1]['color_hint']['color'], '蓝色')
            self.assertIn('持箱复核与抓取选框', docs[k1]['color_hint']['message'])
            self.assertNotIn('color', docs[k2]['color_hint'])
            self.assertIn('不一致', docs[k2]['color_hint']['message'])

            # Option A guarantee: ingest stores suggested_color without overwriting record.color
            store = Store(base / 'store')
            store.ingest(DAY, [source_record(DAY, k, v) for k, v in docs.items()])
            rows = store.rows(DAY)
            self.assertEqual(rows[0]['color'], '未知')
            self.assertEqual(rows[0]['suggested_color'], '蓝色')
            # Once tester manually saves '粉色', subsequent ingest never overwrites saved color
            store.save({**rows[0], 'color': '粉色', 'outcome': '放置成功'}, rows[0]['id'])
            store.ingest(DAY, [source_record(DAY, k, v) for k, v in docs.items()])
            updated = store.rows(DAY)[0]
            self.assertEqual(updated['color'], '粉色')
            self.assertEqual(updated['suggested_color'], '蓝色')


