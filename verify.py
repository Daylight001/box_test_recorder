from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from pathlib import Path
from contextlib import nullcontext
from datetime import datetime, timezone
from threading import Barrier, Event
from time import monotonic, sleep

from app import Application
from delivery import Deliveries, MANIFEST, package, parse
from connections import ConnectionSettings, Endpoint, SUPPORTED_PASSWORD_STORAGE
from openpyxl import load_workbook
from PIL import Image

from model import Store, filtered, metrics, phase_scope, source_record, summaries
from reports import build_export
from robot_data import DownloadInterrupted, Jobs, SftpSource, LocalSource, RecordSync, disk_path, download, photo_color_hint, save_image, scan, zip_download

DAY = '2026-11-19'
TASK5 = '10-00-00-000000_1-2-3_to_1-1-2'
TASK9 = '10-02-00-000000_1-2-2_to_1-1-3'


class Verification(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = Store(self.root/'database')
        self.source_root = self.root/'original'
        self.source_root.mkdir()
        self.source = LocalSource(self.source_root)

    def form(self, time, task, color='黄色', **updates):
        pick, place = {'05':('1-2-3','1-1-2'), '09':('1-2-2','1-1-3')}[task]
        return {'day':DAY,'occurred':f'{DAY}T{time}','task_number':task,'pick_slot':pick,
                'place_slot':place,'pallet':'B/B1','pick_method':'双臂直抓','place_method':'侧推式放',
                'color':color,'outcome':'放置成功',**updates}

    def fixture(self, dirname, task):
        value = self.form('10:00:00' if task=='05' else '10:02:00',task)
        def slot(v):
            a,b,c=map(int,v.split('-'))
            return {'row':a,'col':b,'layer':c,'pallet':'B','station':'B1'}
        doc={'started_at':value['occurred'],'schema_version':5,'task':{'task_id':f'A-B-00{task}',
             'pick_slot':slot(value['pick_slot']),'place_slot':slot(value['place_slot'])},
             'pick':{'status':'成功'},'place':{'status':'成功','result':{'success':True,'message':'码垛完成'}}}
        path=self.source_root/DAY/dirname
        (path/'raw'/'empty').mkdir(parents=True)
        (path/'jpg').mkdir()
        (path/'task.json').write_text(json.dumps(doc,ensure_ascii=False),encoding='utf-8')
        (path/'raw'/'sample.bin').write_bytes(bytes(range(256)) * 5120)
        (path/'jpg'/'nested.jpg').write_bytes(b'fixture evidence')
        return path

    def save_photo(self, rid):
        out=io.BytesIO(); Image.new('RGB',(480,270),(230,180,40)).save(out,'JPEG')
        return save_image(self.store,rid,out.getvalue(),'异常现场.jpg','现场')

    def test_phase_scope_all_single_and_inclusive_range(self):
        self.store.add_phase(DAY, {'name':'阶段二','started':DAY+'T10:00:00',
                                   'pick_method':'双臂直抓','place_method':'侧推式放'})
        self.store.add_phase(DAY, {'name':'阶段三','started':DAY+'T11:00:00',
                                   'pick_method':'双臂直抓','place_method':'侧推式放'})
        phases = self.store.setup(DAY)['phases']
        rows = []
        for second, phase in enumerate(phases):
            rows.append({'id':second+1,'phase_id':phase['id']})
        all_rows, all_label = phase_scope(rows,phases)
        one_row, one_label = phase_scope(rows,phases,'single',phases[1]['id'])
        range_rows, range_label = phase_scope(rows,phases,'range',phases[0]['id'],phases[1]['id'])
        self.assertEqual((len(all_rows),all_label),(3,'全部阶段'))
        self.assertEqual((one_row,one_label),([rows[1]],'阶段：阶段二'))
        self.assertEqual(range_rows,[rows[0],rows[1]])
        self.assertIn('默认阶段 至 阶段二',range_label)
        with self.assertRaisesRegex(ValueError,'起始阶段不能晚于结束阶段'):
            phase_scope(rows,phases,'range',phases[2]['id'],phases[0]['id'])
        with self.assertRaisesRegex(ValueError,'请选择有效的测试阶段'):
            phase_scope(rows,phases,'single','9999')
        self.assertEqual(phase_scope(rows,list(reversed(phases)),'range',phases[0]['id'],phases[1]['id'])[0],range_rows)
        self.assertEqual(filtered(rows,{'phase_ids':f"{phases[0]['id']},{phases[1]['id']}"}),range_rows)
        with self.assertRaisesRegex(ValueError,'无效的阶段范围'):
            filtered(rows,{'phase_ids':'1,invalid'})

    def test_state_phase_scope_drives_summary_and_rows_but_other_filters_only_rows(self):
        app = Application(self.root/'phase-scope-app',None)
        self.addCleanup(app.jobs.shutdown)
        phases = app.store.setup(DAY)['phases']
        app.store.add_phase(DAY, {'name':'阶段二','started':DAY+'T10:00:00',
                                  'pick_method':'双臂直抓','place_method':'侧推式放'})
        app.store.add_phase(DAY, {'name':'阶段三','started':DAY+'T11:00:00',
                                  'pick_method':'双臂直抓','place_method':'侧推式放'})
        phases = app.store.setup(DAY)['phases']
        for index, phase in enumerate(phases):
            app.store.save(self.form(f'{9+index:02}:00:00','05',phase_id=phase['id'],
                                     outcome='放置成功' if index != 1 else '放置失败',
                                     quality='到位' if index != 1 else '未到位'))

        all_state = app.get('/api/state',{'day':DAY,'phase_scope':'all'})
        one_state = app.get('/api/state',{'day':DAY,'phase_scope':'single','phase_start_id':str(phases[1]['id'])})
        range_state = app.get('/api/state',{'day':DAY,'phase_scope':'range',
                                            'phase_start_id':str(phases[0]['id']),
                                            'phase_end_id':str(phases[1]['id']),
                                            'mode':'放置失败'})
        self.assertEqual((all_state['scope_totals']['总记录'],len(all_state['rows'])),(3,3))
        self.assertEqual((one_state['scope_totals']['总记录'],len(one_state['rows'])),(1,1))
        self.assertEqual((range_state['scope_totals']['总记录'],len(range_state['rows'])),(2,1))
        self.assertEqual(range_state['all_totals']['总记录'],3)

    def test_time_scope_after_and_inclusive_minute_range(self):
        app = Application(self.root/'time-scope-app',None)
        self.addCleanup(app.jobs.shutdown)
        phase_id = app.store.setup(DAY)['phases'][0]['id']
        for stamp, outcome, quality in (
            ('09:15:10', '放置成功', '到位'),
            ('10:00:45', '放置失败', '未到位'),
            ('11:30:00', '放置成功', '到位'),
        ):
            app.store.save(self.form(stamp, '05', phase_id=phase_id, outcome=outcome, quality=quality))

        after_state = app.get('/api/state', {'day': DAY, 'phase_scope': 'after', 'time_start': '10:00'})
        self.assertEqual(after_state['stage_scope_label'], '10:00 之后')
        self.assertEqual((after_state['scope_totals']['总记录'], len(after_state['rows'])), (2, 2))
        self.assertEqual(after_state['scope_totals']['放置成功'], 1)
        self.assertEqual(after_state['scope_totals']['放置失败'], 1)

        window_state = app.get('/api/state', {'day': DAY, 'phase_scope': 'time_range',
                                              'time_start': '09:15', 'time_end': '10:00'})
        self.assertEqual(window_state['stage_scope_label'], '时间区间：09:15 至 10:00')
        # 10:00 end includes 10:00:45
        self.assertEqual((window_state['scope_totals']['总记录'], len(window_state['rows'])), (2, 2))
        self.assertEqual(len(filtered(app.store.rows(DAY), {'time_start': '09:15', 'time_end': '10:00'})), 2)
        self.assertEqual(len(filtered(app.store.rows(DAY), {'time_start': '10:01'})), 1)
        with self.assertRaisesRegex(ValueError, '开始时间不能晚于结束时间'):
            app.get('/api/state', {'day': DAY, 'phase_scope': 'time_range',
                                   'time_start': '11:00', 'time_end': '09:00'})

    def test_manual_stop_issue_classification(self):
        cases = [
            # 1. Step interrupted before pick (screenshot 1)
            ({'pick': {'status': '未执行'},
              'place': {'status': '未执行', 'result': {'message': 'advance_to_pick_work: 执行已中断；执行已停止，请检查机器人和料箱状态后再继续执行。'}},
              'step_failed': True},
             '执行异常', '手动停止'),
            # 2. Interrupted during execute_pick with safe_stop (screenshot 2) -> must NOT misclassify as 抓取失败
            ({'pick': {'status': '失败', 'result': {'message': '执行已中断'}},
              'place': {'status': '未执行', 'result': {'message': 'execute_pick: 执行已中断；safe_stop: 工位停止失败：工位动作结束未确认'}},
              'step_failed': True},
             '执行异常', '手动停止'),
            # 3. Station stop request rejected
            ({'pick': {'status': '失败', 'result': {'code': 'EXECUTION', 'message': '抓取连续路径下发失败: 站位动作已收到停止请求'}},
              'place': {'status': '未记录'}},
             '执行异常', '手动停止'),
            # 4. SDK call canceled 0x010E0023
            ({'pick': {'status': '失败', 'result': {'code': 'EXECUTION', 'message': 'grasp path 1/5→5/5 failed: 0x010E0023: The call was canceled'}},
              'place': {'status': '未记录'}},
             '执行异常', '手动停止'),
            # 5. Structured manual_stop flag from palletflow_feed even without message
            ({'pick': {'status': '未执行'}, 'place': {'status': '未执行'}, 'manual_stop': True},
             '执行异常', '手动停止'),
            # 6. Non-manual safe_stop after real place failure -> 放置失败 (NOT 手动停止)
            ({'pick': {'status': '成功'},
              'place': {'status': '失败', 'result': {'code': 'EXECUTION', 'message': 'execute_place: 未确认放箱动作完成；safe_stop: 工位停止失败'}},
              'step_failed': True},
             '执行异常', '放置失败'),
            # 7. Chassis canceled -> 底盘／导航失败
            ({'pick': {'status': '成功'},
              'place': {'status': '未记录', 'result': {'message': '任务在 place_adjust_waist 步骤失败：底盘任务执行失败：底盘任务已取消'}},
              'step_failed': True},
             '执行异常', '底盘／导航失败'),
            # 8. Place perception failure (user screenshot: layer1 occupancy failed + STATION-POST_PROCESS)
            ({'pick': {'status': '成功', 'result': {'message': 'ok；拆垛抓取完成'}},
              'place': {'status': '失败', 'result': {'code': 'POST_PROCESS', 'message': '现场感知失败，请查看本次运行记录：layer1 occupancy failed: far_edge+pallet_side: 补偿前箱底已超出托盘或预留排边界；任务在 execute_place 步骤失败（STATION-POST_PROCESS）'}},
              'step_failed': True},
             '执行异常', '感知／复核异常'),
            # 9. Hold verification failure -> 感知／复核异常 (beats 抓取失败)
            ({'pick': {'status': '失败', 'result': {'code': 'POST_PROCESS', 'message': '持箱复核失败，请查看本次运行记录：箱体特征深度不足或与任务箱规不一致'}},
              'place': {'status': '未执行'},
              'step_failed': True},
             '执行异常', '感知／复核异常'),
            # 10. Empty pick slot error -> 空箱位／目标占用 (beats 抓取失败)
            ({'pick': {'status': '部分执行', 'result': {'code': 'STATION-PICK-EMPTY', 'message': '任务在 execute_pick 步骤失败（STATION-PICK-EMPTY）：未在目标箱位检测到待抓取的箱体'}},
              'place': {'status': '未记录'},
              'step_failed': True},
             '执行异常', '空箱位／目标占用'),
            # 11. Graceful empty-skip (67 robot) must NOT become 执行异常
            ({'pick': {'status': '成功', 'result': {'message': '目标箱位料箱缺失，跳过抓取'}},
              'place': {'status': '未执行'},
              'pick_empty_skipped': True},
             '待确认', ''),
            # 12. Pure pick failure -> 抓取失败
            ({'pick': {'status': '失败', 'result': {'code': 'EXECUTION', 'message': 'execute_pick 步骤失败：0x010C0031: The target FSM state was not confirmed'}},
              'place': {'status': '未执行'},
              'step_failed': True},
             '执行异常', '抓取失败'),
        ]
        for idx, (doc, expected_outcome, expected_issue) in enumerate(cases, 1):
            rec = source_record(DAY, f'10-20-0{idx}-000000_pf_' + 'a' * 32, {'task': {'task_id': f'A-B-000{idx}'}, **doc})
            self.assertEqual((rec['outcome'], rec['issue']), (expected_outcome, expected_issue), f'case {idx} failed: {rec}')

    def test_field_confirmation_and_link(self):
        self.fixture(TASK5,'05'); self.fixture(TASK9,'09')
        import_ = scan(self.source,DAY)
        self.assertEqual(self.store.ingest(DAY,import_)['added'],2)
        self.assertEqual(self.store.ingest(DAY,import_)['added'],0)
        rows=self.store.rows(DAY); id5,id9=[r['id'] for r in rows]
        self.store.save(self.form('10:00:01','05'), id5)
        manual=self.store.save(self.form('10:02:01','09',color='蓝色',outcome='放置失败',quality='未到位',
                                         issue='放偏',direction='前',notes='=1+1',lower_color='灰色'))
        self.save_photo(manual)
        self.store.link(DAY,manual,id9)
        self.store.ingest(DAY,import_)
        rows=self.store.rows(DAY)
        self.assertEqual(len(rows),2)
        self.assertEqual((rows[-1]['outcome'],rows[-1]['place_status'],rows[-1]['lower_report']),('放置失败','成功','灰色'))
        self.assertNotIn('round_id',rows[-1])
        self.assertEqual(len(rows[-1]['evidence']),1)
        self.assertEqual(metrics(rows)['到位率'],'1/2 · 50.00%')
        self.assertEqual([r['id'] for r in filtered(rows,{'mode':'放置错误','color':'蓝色'})],[manual])
        anomaly = self.form('10:06:00','09',outcome='执行异常',issue='放置后执行异常')
        anomaly_id = self.store.save(anomaly)
        with self.store.connect(write=True) as conn:
            self.store._update(conn, anomaly_id, {'quality':'到位'})
        self.store.save(anomaly, anomaly_id)
        rows=self.store.rows(DAY)
        self.assertEqual(rows[-1]['lower_report'],'黄色')
        self.assertEqual(rows[-1]['quality'],'到位')
        self.assertEqual(metrics(rows)['到位率'],'1/2 · 50.00%')
        self.assertEqual(metrics(rows)['执行异常'],1)

    def test_lower_color_uses_confirmed_previous_layer_and_stops_at_rebuild(self):
        lower = self.store.save(self.form('10:00:00','05',color='黄色'))
        upper = self.store.save(self.form('10:01:00','09',outcome='放置失败',quality='未到位',issue='放偏'))
        rows = {row['id']:row for row in self.store.rows(DAY)}
        self.assertEqual(rows[upper]['lower_report'],'黄色')
        self.assertEqual(rows[upper]['lower_hint']['seq'],rows[lower]['seq'])
        self.assertEqual(self.store.preview_lower(DAY,{**rows[upper],'place_slot':'1-1-1'})['status'],'not_applicable')
        rebuild = self.store.save(self.form('10:02:00','05',place_slot='1-1-1',color='灰色'))
        self.assertEqual(next(r for r in self.store.rows(DAY) if r['id']==rebuild)['lower_report'],'不适用')
        after = self.store.save(self.form('10:03:00','09',outcome='放置失败',quality='未到位',issue='放偏'))
        self.assertEqual(next(r for r in self.store.rows(DAY) if r['id']==after)['lower_report'],'未记录')
        self.store.save(self.form('10:04:00','05',color='蓝色',outcome='待确认',quality='未确认'))
        manual = self.store.save(self.form('10:05:00','09',outcome='放置失败',quality='未到位',issue='放偏',lower_color='灰色'))
        row = next(r for r in self.store.rows(DAY) if r['id']==manual)
        self.assertEqual((row['lower_hint'],row['lower_report']),({},'灰色'))

    def test_download_tree_filter_and_recovery(self):
        first=self.fixture(TASK5,'05'); self.fixture(TASK9,'09')
        self.store.ingest(DAY,scan(self.source,DAY))
        rows=self.store.rows(DAY)
        self.store.save(self.form('10:00:00','05',outcome='放置失败',quality='未到位',issue='放错格'),rows[0]['id'])
        manual=self.store.save(self.form('10:04:00','09',outcome='放置失败',quality='未到位',issue='放偏'))
        self.save_photo(manual)
        self.save_photo(rows[0]['id'])
        rows=self.store.rows(DAY)
        target=self.root/'downloads'
        visited=[]
        parent=self.source

        class FailureOnce(LocalSource):
            def open(self, parts):
                actual = parent.open(parts)
                if parts[-1]!='sample.bin' or visited:
                    return actual
                visited.append(parts)
                class Interrupt:
                    def __enter__(self): return self
                    def __exit__(self,*_): actual.close()
                    def seek(self,*args): actual.seek(*args)
                    def read(self,count):
                        if actual.tell(): raise ConnectionResetError('simulated network failure')
                        return actual.read(count)
                return Interrupt()

        opts = {'mode':'放置错误'}
        selected=filtered(rows,opts)
        result=download(FailureOnce(self.source_root),self.store,DAY,target,selected,rows,opts,lambda **_:None)
        path=Path(result['path'])
        self.assertEqual(result['error_count'],1)
        manifest = (path/'记录清单.csv').read_text(encoding='utf-8-sig')
        self.assertIn('缺少机器人原始目录', manifest)
        self.assertNotIn('到位判定', manifest.splitlines()[0])
        attachments = [row for row in csv.DictReader(io.StringIO(manifest)) if row['现场附件']]
        self.assertEqual(len(attachments), 2)
        linked, unlinked = attachments
        self.assertEqual(linked['机器人原始目录（相对路径）'], f'{DAY}/{TASK5}')
        self.assertEqual(unlinked['机器人原始目录（相对路径）'], '')
        for row in attachments:
            photo = path / row['现场附件']
            self.assertTrue(photo.is_file())
            self.assertTrue(photo.name.startswith(f"第{int(row['测试序号']):04}条_{row['时间'][11:19].replace(':', '-')}_照片"))
        self.assertFalse((path/DAY/TASK9).exists())
        self.assertEqual(next((path/'.下载状态').glob('*.part')).stat().st_size,512*1024)
        ready=download(self.source,self.store,DAY,target,selected,rows,opts,lambda **_:None)
        self.assertEqual(ready['error_count'],0)
        self.assertEqual(ready['reused'],2)
        self.assertEqual(ready['downloaded'],(first/'raw'/'sample.bin').stat().st_size-512*1024)
        self.assertEqual((path/DAY/TASK5/'raw'/'sample.bin').read_bytes(),(first/'raw'/'sample.bin').read_bytes())
        archive=zip_download(path,lambda **_:None)
        with zipfile.ZipFile(archive['path']) as z:
            self.assertIsNone(z.testzip()); self.assertIn(f'{DAY}/{TASK5}/raw/empty/',z.namelist())
            self.assertIn('文件清单.csv',z.namelist())
        (first/'raw'/'sample.bin').write_bytes(b'new source version')
        stale=download(self.source,self.store,DAY,target,selected,rows,opts,lambda **_:None)
        self.assertEqual(stale['downloaded'],len(b'new source version'))
        all_result=download(self.source,self.store,DAY,target,None,rows,{},lambda **_:None)
        self.assertEqual(all_result['error_count'],0)
        self.assertTrue((Path(all_result['path'])/DAY/TASK9/'jpg'/'nested.jpg').is_file())

    def test_download_deep_windows_paths(self):
        first = self.fixture(TASK5, '05')
        folder = 'frame-' + 'x'*92
        leaf = first/'raw'/folder/'image.jpg'
        leaf.parent.mkdir()
        leaf.write_bytes(b'preserved deep tree')
        target = self.root/('destination-'+'y'*70)
        result = download(self.source,self.store,DAY,target,None,[],{},lambda **_:None)
        path = disk_path(Path(result['path'])/DAY/TASK5/'raw'/folder/'image.jpg')
        self.addCleanup(path.parent.rmdir)
        self.addCleanup(path.unlink,missing_ok=True)
        self.assertEqual(result['error_count'],0)
        self.assertGreater(len(str(path)),260)
        self.assertEqual(path.read_bytes(),leaf.read_bytes())
        zipped = zip_download(result['path'],lambda **_:None)
        with zipfile.ZipFile(zipped['path']) as contents:
            self.assertEqual(contents.read(f'{DAY}/{TASK5}/raw/{folder}/image.jpg'),leaf.read_bytes())

    def test_two_independent_channels_download_and_resume_the_same_batch(self):
        for name in ('first.bin', 'second.bin'):
            (self.source_root / DAY).mkdir(exist_ok=True)
            (self.source_root / DAY / name).write_bytes((name.encode() * 200000))
        ready = Barrier(2)
        opened, prefetched = [], []
        local = self.source

        class Channel(SftpSource):
            def list(self, parts): return local.list(parts)
            def attr(self, parts): return local.attr(parts)
            def open(self, parts):
                opened.append(self.client)
                ready.wait(timeout=4)
                wrapped = local.open(parts)
                class Buffered:
                    def __enter__(self): return self
                    def __exit__(self, *_): wrapped.close()
                    def seek(self, offset): wrapped.seek(offset)
                    def read(self, size): return wrapped.read(size)
                    def prefetch(self, **options): prefetched.append(options['max_concurrent_requests'])
                return Buffered()

        source = Channel(1, auxiliary=Channel(2))
        target = self.root/'parallel'
        updates = []
        def pause(**update):
            if update.get('downloaded',0) >= 512*1024:
                raise DownloadInterrupted
        with self.assertRaises(DownloadInterrupted):
            download(source,self.store,DAY,target,None,[],{},pause)
        self.assertEqual(sorted(opened),[1,2])
        self.assertEqual(prefetched,[16,16])
        resumed = download(local,self.store,DAY,target,None,[],{},lambda **update: updates.append(update))
        root = Path(resumed['path'])
        total = sum(path.stat().st_size for path in (self.source_root / DAY).iterdir())
        self.assertGreater(resumed['downloaded'],0)
        self.assertLess(resumed['downloaded'],total)
        self.assertEqual(max(u.get('processed_bytes',0) for u in updates),total)
        for path in (self.source_root / DAY).iterdir():
            self.assertEqual((root / DAY / path.name).read_bytes(),path.read_bytes())

    def test_priority_download_resumes_previous_job_automatically(self):
        jobs, entered, proceed = Jobs(), Event(), Event()
        order = []
        def first(progress):
            order.append('long')
            if len(order)==1:
                entered.set()
                if not proceed.wait(4):
                    raise TimeoutError('test queue was not released')
                progress()
        try:
            long_id = jobs.submit('下载原始数据',first)['id']
            self.assertTrue(entered.wait(4))
            small = jobs.submit('下载原始数据',lambda _: order.append('short'))
            jobs.control_download(small['id'],'priority',None)
            proceed.set()
            deadline = monotonic() + 4
            while monotonic() < deadline and jobs.get(long_id)['state']!='done':
                sleep(.01)
            self.assertEqual(jobs.get(long_id)['state'],'done')
            self.assertEqual(order,['long','short','long'])
        finally:
            proceed.set()
            jobs.shutdown()

    def test_download_queue_pauses_mid_file_and_resumes_after_next_task(self):
        sample = self.fixture(TASK5, '05') / 'raw' / 'sample.bin'
        started, release = Event(), Event()
        offsets = []
        source = self.source

        class SlowSource(LocalSource):
            def open(self, parts):
                handle = source.open(parts)
                if parts[-1] != 'sample.bin':
                    return handle

                class WatchRead:
                    def __enter__(self): return self
                    def __exit__(self, *_): handle.close()
                    def seek(self, offset):
                        offsets.append(offset)
                        handle.seek(offset)
                    def read(self, count):
                        chunk = handle.read(count)
                        if len(offsets) == 1:
                            started.set()
                            if not release.wait(4):
                                raise TimeoutError('test read was not released')
                        return chunk

                return WatchRead()

        application = Application(self.root/'queue', self.source_root)
        application.replay = SlowSource(self.source_root)
        payload = {'day': DAY, 'destination':str(self.root/'first'), 'scope':'all'}

        def wait_for(job, state):
            deadline = monotonic() + 5
            while monotonic() < deadline:
                current = application.get(f'/api/job/{job}', {})
                if current['state'] == state:
                    return current
                sleep(.01)
            self.fail(f'Expected {state}: {current}')

        def control(job, action):
            return application.post('/api/download-control', {'job':job, 'action':action})

        try:
            first = application.post('/api/download', payload)['id']
            self.assertTrue(started.wait(4))
            queued = application.post('/api/download', {**payload, 'destination':str(self.root/'second'), 'scope':'selected', 'sources':[TASK5]})
            self.assertEqual(queued['state'], 'queued')
            cancelled = application.post('/api/download', {**payload, 'destination':str(self.root/'third')})
            self.assertEqual(control(cancelled['id'], 'cancel')['state'], 'cancelled')
            self.assertEqual(control(first, 'pause')['state'], 'pausing')
            release.set()
            paused = wait_for(first, 'paused')
            wait_for(queued['id'], 'done')
            root = Path(paused['path'])
            self.assertEqual(next((root/'.下载状态').glob('*.part')).stat().st_size, 512*1024)
            self.assertEqual([job['state'] for job in application.get('/api/jobs', {})['jobs']], ['paused','done','cancelled'])
            control(first, 'resume')
            wait_for(first, 'done')
            self.assertEqual(offsets, [0, 0, 512*1024])
            self.assertEqual((root/DAY/TASK5/'raw'/'sample.bin').read_bytes(), sample.read_bytes())
            self.assertFalse((self.root/'third').exists())
        finally:
            release.set()
            application.jobs.shutdown()

    def test_download_saves_new_manifest_when_old_one_is_locked(self):
        from robot_data import atomic_write

        self.fixture(TASK5, '05')
        self.store.ingest(DAY, scan(self.source, DAY))
        rows = self.store.rows(DAY)
        target = self.root/'downloads'
        first = download(self.source, self.store, DAY, target, None, rows, {}, lambda **_: None)
        path = Path(first['path'])
        previous = (path/'记录清单.csv').read_bytes()

        def blocked_write(destination, data):
            if destination.name == '记录清单.csv':
                raise PermissionError('file is open')
            return atomic_write(destination, data)

        with patch('robot_data.atomic_write', side_effect=blocked_write):
            second = download(self.source, self.store, DAY, target, None, rows, {}, lambda **_: None)
        self.assertEqual(second['error_count'], 0)
        self.assertEqual(second['reused'], first['done'])
        alternate, = path.glob('记录清单_新版_*.csv')
        self.assertIn(alternate.name, second['message'])
        self.assertEqual((path/'记录清单.csv').read_bytes(), previous)
        self.assertIn(TASK5, alternate.read_text(encoding='utf-8-sig'))
        archive = zip_download(path, lambda **_: None)
        with zipfile.ZipFile(archive['path']) as bundle:
            self.assertIn(alternate.name, bundle.namelist())

    def test_export_format_and_missing_attachment(self):
        rid=self.store.save(self.form('10:00:00','05',outcome='放置失败',quality='未到位',issue='放偏',notes='=1+1'))
        image = self.save_photo(rid)
        self.store.save({**self.form('10:00:00','05',outcome='放置失败',quality='未到位',issue='放偏',notes='=1+1'),
                         'lower_color':'黄色','pick_method':'侧拉式抓','place_method':'双臂直放'},rid)
        r=self.store.rows(DAY); dict_={'mode':'放置错误'}
        output={k:build_export(k,self.store,DAY,r,dict_) for k in ('xlsx','csv','pdf','zip')}
        workbook=load_workbook(io.BytesIO(output['xlsx']))
        self.assertEqual(workbook.sheetnames,['测试明细','统计汇总','异常明细'])
        headers,row=list(workbook.active.rows)
        cells={header.value:cell for header,cell in zip(headers,row)}
        for label, expected in {'备注':'=1+1','取箱格位（行-列-层）':'1-2-3','放箱格位（行-列-层）':'1-1-2','拆垛方式':'侧拉式抓',
                                '码垛方式':'双臂直放','下层箱色':'黄色','任务序号':'05'}.items():
            self.assertEqual((cells[label].data_type,cells[label].number_format,cells[label].value),('s','@',expected))
        self.assertNotIn('轮次',cells)
        self.assertNotIn('到位判定', cells)
        self.assertNotIn('到位判定', [cell.value for cell in workbook['异常明细'][1]])
        self.assertEqual(workbook['异常明细'].max_row,2)
        values=list(csv.DictReader(io.StringIO(output['csv'].decode('utf-8-sig'))))
        self.assertNotIn('到位判定', values[0])
        self.assertEqual(values[0]['备注'],"'=1+1")
        self.assertEqual(values[0]['取箱格位（行-列-层）'],'1\u20112\u20113')
        self.assertEqual(values[0]['放箱格位（行-列-层）'],'1\u20111\u20112')
        self.assertEqual(values[0]['码垛方式'],'双臂直放')
        self.assertTrue(output['pdf'].startswith(b'%PDF-'))
        with zipfile.ZipFile(io.BytesIO(output['zip'])) as content:
            self.assertIsNone(content.testzip())
            self.assertEqual(len(content.namelist()),5)
            self.assertNotIn('到位判定', content.read('测试明细.csv').decode('utf-8-sig').splitlines()[0])
            self.assertTrue(any(n.startswith('图片/') for n in content.namelist()))
        empty=build_export('zip',self.store,DAY,r,dict_,set())
        with zipfile.ZipFile(io.BytesIO(empty)) as content:
            self.assertEqual(len(content.namelist()),4)
        (self.store.images/self.store.image(image)['file']).unlink()
        out=build_export('zip',self.store,DAY,r,dict_)
        with zipfile.ZipFile(io.BytesIO(out)) as content:
            self.assertIn('图片不可读',content.read('图片清单.csv').decode('utf-8-sig'))

    def test_incremental_sync_updates_running_task_and_preserves_edits(self):
        folder = self.fixture(TASK5, '05')
        remote = folder/'task.json'
        document = json.loads(remote.read_text(encoding='utf-8'))
        document['pick']['status'] = '执行中'
        document['place']['status'] = '未执行'
        remote.write_text(json.dumps(document),encoding='utf-8')
        reader = RecordSync(self.store, lambda: nullcontext(self.source))
        self.addCleanup(reader.reset)
        self.assertEqual(reader.refresh(DAY)['added'], 1)
        row, = self.store.rows(DAY)
        self.assertEqual(row['pick_status'], '执行中')
        self.store.save(self.form('10:00:01','05',notes='刚才手动补录'),row['id'])
        extra = self.source_root/DAY/TASK9
        extra.mkdir()
        document['pick']['status'] = '成功'
        document['place']['status'] = '执行中'
        remote.write_text(json.dumps(document),encoding='utf-8')
        reader.last_check = 0
        result = reader.refresh(DAY)
        self.assertEqual((result['added'], result['refreshed']), (1,1))
        first, second = self.store.rows(DAY)
        self.assertEqual((first['place_status'],first['notes']),('执行中','刚才手动补录'))
        self.assertIn('task.json 暂不可读', second['source_warning'])
        self.assertEqual((second['pick_slot'],second['place_slot']),('1-2-2','1-1-3'))
        (extra/'task.json').write_text(json.dumps(document),encoding='utf-8')
        reader.last_check = 0
        self.assertEqual(reader.refresh(DAY)['refreshed'],1)
        self.assertEqual(len(self.store.rows(DAY)),2)

    def test_save_synced_placement_without_slots_and_fill_late_slots(self):
        source = '10-00-00-000001_pf_' + 'a' * 32
        initial = source_record(DAY, source, {'palletflow': True})
        self.store.ingest(DAY, [initial])
        row, = self.store.rows(DAY)
        rid = row['id']
        blank = self.form('10:00:00', '05', pick_slot='', place_slot='')
        self.store.save(blank, rid)
        row, = self.store.rows(DAY)
        self.assertEqual((row['outcome'], row['pick_slot'], row['place_slot']), ('放置成功', '', ''))

        self.store.ingest(DAY, [{**initial, 'pick_slot': '1-2-3'}])
        # The first slot was filled by sync while the editor was still open.
        self.store.save({**blank, 'outcome': '放置失败'}, rid)
        row, = self.store.rows(DAY)
        self.assertEqual((row['outcome'], row['pick_slot'], row['place_slot']), ('放置失败', '1-2-3', ''))

        self.store.save({**blank, 'pick_slot': '2-2-1'}, rid)
        self.store.ingest(DAY, [{**initial, 'pick_slot': '1-2-3', 'place_slot': '1-1-2'}])
        self.store.ingest(DAY, [initial])
        row, = self.store.rows(DAY)
        self.assertEqual((row['pick_slot'], row['place_slot']), ('2-2-1', '1-1-2'))
        with self.assertRaisesRegex(ValueError, '格位使用行-列-层'):
            self.store.save({**blank, 'pick_slot': '错误'}, rid)

        with self.assertRaisesRegex(ValueError, '请填写取箱、放箱位置'):
            self.store.save(blank)
        manual = self.store.save({**blank, 'outcome': '待确认'})
        with self.assertRaisesRegex(ValueError, '请填写取箱、放箱位置'):
            self.store.save(blank, manual)

    def test_incomplete_snapshot_does_not_clear_unedited_slots(self):
        source = '10-00-00-000002_pf_' + 'b' * 32
        initial = source_record(DAY, source, {'palletflow': True})
        self.store.ingest(DAY, [{**initial, 'pick_slot': '1-2-3', 'place_slot': '1-1-2'}])
        self.store.ingest(DAY, [{**initial, 'place_slot': '2-2-1'}])
        row, = self.store.rows(DAY)
        self.assertEqual((row['edited'], row['pick_slot'], row['place_slot']), (0, '1-2-3', '2-2-1'))

    def test_method_suggestions_replay_one_tray_batch_and_keep_manual_values(self):
        self.store.add_phase(DAY, {'name':'满盘到空盘','started':DAY+'T09:59:00',
                                   'pick_method':'双臂直抓','place_method':'侧推式放','infer_methods':'on',
                                   'initial_pick':'1×3×1','initial_place':'空盘'})
        phase = self.store.setup(DAY)['phases'][-1]['id']
        def record(second, slot, **updates):
            return self.form(f'10:00:{second:02}','05',phase_id=phase,pick_slot=slot,place_slot=slot,**updates)

        first = record(0,'1-1-1',auto_pick_method=True,auto_place_method=True)
        hints = self.store.preview_methods(DAY,first)
        self.assertEqual((hints['pick']['method'],hints['place']['method']),('侧拉式抓','双臂直放'))
        rid = self.store.save(first)
        saved, = self.store.rows(DAY)
        self.assertEqual((saved['pick_method'],saved['place_method']),('侧拉式抓','双臂直放'))
        second = record(1,'1-2-1',pick_method='双臂直抓',auto_place_method=True)
        hints = self.store.preview_methods(DAY,second)
        self.assertEqual((hints['pick']['method'],hints['place']['method']),('侧拉式抓','侧推式放'))
        self.store.save(second)
        hints = self.store.preview_methods(DAY,record(2,'1-3-1'))
        self.assertEqual((hints['pick']['method'],hints['place']['method']),('双臂直抓','侧推式放'))
        self.assertEqual(self.store.rows(DAY)[1]['pick_method'],'双臂直抓')
        self.store.save({**first,'auto_pick_method':False,'pick_method':'双臂直抓','outcome':'待确认'},rid)
        hints = self.store.preview_methods(DAY,second)
        self.assertNotIn('method',hints['place'])
        self.assertIn('相邻格',hints['pick']['reason'])

    def test_synced_method_suggestions_need_no_log_or_stage_layout(self):
        def synced(second, pick, place):
            directory = f'10-00-{second:02}-000001_pf_' + str(second) * 32
            def slot(value):
                row, col, layer = map(int, value.split('-'))
                return {'row': row, 'col': col, 'layer': layer}
            self.store.ingest(DAY, [source_record(DAY, directory, {'palletflow':True, 'task':{
                'job_id':'same-batch', 'pick_slot':slot(pick), 'place_slot':slot(place)}})])
            return next(row for row in self.store.rows(DAY) if row['source'] == directory)

        first = synced(0,'1-3-3','1-1-1')
        hints = self.store.preview_methods(DAY, first)
        self.assertEqual((hints['pick']['method'],hints['place']['method']),('侧拉式抓','双臂直放'))
        self.store.save({**first, 'outcome':'放置成功', 'auto_pick_method':True, 'auto_place_method':True}, first['id'])
        second = synced(1,'1-2-3','1-2-1')
        hints = self.store.preview_methods(DAY, second)
        self.assertEqual((hints['pick']['method'],hints['place']['method']),('侧拉式抓','侧推式放'))
        self.store.save({**second, 'outcome':'放置成功', 'auto_pick_method':True, 'auto_place_method':True}, second['id'])
        third = synced(2,'1-1-3','1-3-1')
        hints = self.store.preview_methods(DAY, third)
        self.assertEqual((hints['pick']['method'],hints['place']['method']),('双臂直抓','侧推式放'))
        self.store.save({**second, 'outcome':'执行异常'}, second['id'])
        hints = self.store.preview_methods(DAY, third)
        self.assertIn('前序结果待核对',hints['place']['reason'])
        self.assertEqual(self.store.rows(DAY)[-1]['outcome'],'待确认')

        isolated_later = synced(3,'2-1-2','2-2-1')
        self.assertEqual(self.store.preview_methods(DAY, isolated_later)['place']['method'],'侧推式放')

    def test_custom_phase_edit_preserves_records_and_delete_reassigns_them(self):
        default = self.store.setup(DAY)['phases'][0]
        self.store.add_phase(DAY, {'name':'旧阶段名','started':DAY+'T10:00:00',
                                   'pick_method':'双臂直抓','place_method':'侧推式放'})
        phase = self.store.setup(DAY)['phases'][-1]
        rid = self.store.save(self.form('10:01:00','05',phase_id=phase['id']))

        self.store.update_phase(DAY, {'phase_id':phase['id'],'name':'修正后的阶段名',
                                      'started':DAY+'T10:00:00','pick_method':'侧拉式抓',
                                      'place_method':'双臂直放','conditions':'版本已修正',
                                      'tray_rows':'2','tray_cols':'4'})
        row, = self.store.rows(DAY)
        self.assertEqual((row['id'],row['phase_id'],row['phase']), (rid,phase['id'],'修正后的阶段名'))
        self.assertEqual((row['pick_method'],row['place_method']), ('双臂直抓','侧推式放'))
        updated = self.store.setup(DAY)['phases'][-1]
        self.assertEqual((updated['conditions'],updated['tray_rows'],updated['tray_cols'],updated['record_count']),
                         ('版本已修正',2,4,1))

        with self.assertRaisesRegex(ValueError,'请选择其他阶段接收这些记录'):
            self.store.delete_phase(DAY,phase['id'])
        result = self.store.delete_phase(DAY,phase['id'],default['id'])
        self.assertEqual(result, {'deleted':True,'reassigned':1})
        row, = self.store.rows(DAY)
        self.assertEqual((row['id'],row['phase_id'],row['phase']), (rid,default['id'],'默认阶段'))

    def test_unused_custom_phase_can_be_deleted_but_default_is_protected(self):
        default = self.store.setup(DAY)['phases'][0]
        self.store.update_phase(DAY, {'phase_id':default['id'],'name':'上午基准测试',
                                      'started':DAY+'T09:30:00','pick_method':'侧拉式抓',
                                      'place_method':'双臂直放','conditions':'RG75 联调',
                                      'tray_rows':'2','tray_cols':'3'})
        edited_default = self.store.setup(DAY)['phases'][0]
        self.assertEqual((edited_default['name'], edited_default['started'], edited_default['pick_method'],
                          edited_default['place_method'], edited_default['conditions'],
                          edited_default['tray_rows'], edited_default['tray_cols']),
                         ('上午基准测试', DAY+'T00:00:00', '侧拉式抓', '双臂直放', 'RG75 联调', 2, 3))
        self.store.add_phase(DAY, {'name':'待删除阶段','started':DAY+'T10:00:00',
                                   'pick_method':'双臂直抓','place_method':'侧推式放'})
        phase = self.store.setup(DAY)['phases'][-1]
        self.assertEqual(self.store.delete_phase(DAY,phase['id']), {'deleted':True,'reassigned':0})
        with self.assertRaisesRegex(ValueError,'默认阶段不能删除'):
            self.store.delete_phase(DAY,default['id'])

    def test_method_suggestions_use_stage_dimensions_and_restart_repeated_routes(self):
        phase_args = {'name':'按轮码放','started':DAY+'T09:59:00','pick_method':'双臂直抓',
                      'place_method':'侧推式放','tray_rows':'1','tray_cols':'2'}
        default = self.store.setup(DAY)['phases'][0]
        self.assertEqual((default['tray_rows'], default['tray_cols']), (3, 3))
        with self.assertRaisesRegex(ValueError, '行数、列数'):
            self.store.add_phase(DAY, {**phase_args, 'tray_rows':'0'})
        with self.assertRaisesRegex(ValueError, '初始箱位.*超出'):
            self.store.add_phase(DAY, {**phase_args,'infer_methods':'on','initial_pick':'3×3×4','initial_place':'空盘'})
        self.store.add_phase(DAY, phase_args)
        phase = self.store.setup(DAY)['phases'][-1]
        self.assertEqual((phase['tray_rows'], phase['tray_cols']), (1,2))

        def synced(second, task, col, outcome='待确认', issue=''):
            directory = f'10-00-{second:02}-000001_pf_' + str(second) * 32
            self.store.ingest(DAY, [source_record(DAY, directory, {'palletflow':True, 'task':{
                'task_id':f'A-B-{task}', 'job_id':'job', 'pick_slot':{'row':1,'col':3-col,'layer':1},
                'place_slot':{'row':1,'col':col,'layer':4}}})])
            row = next(row for row in self.store.rows(DAY) if row['source'] == directory)
            self.store.save({**row,'outcome':outcome,'issue':issue},row['id'])
            return row

        synced(1,28,1,'放置成功')
        synced(2,29,2,'放置成功')
        first = synced(3,28,1,'放置失败','放偏')
        hints = self.store.preview_methods(DAY,first)
        self.assertEqual((hints['pick']['method'],hints['place']['method']),('侧拉式抓','双臂直放'))
        second = synced(4,29,2)
        hints = self.store.preview_methods(DAY,second)
        self.assertEqual((hints['pick']['method'],hints['place']['method']),('双臂直抓','侧推式放'))
        self.assertIn('邻箱实际位置待核对',hints['place']['reason'])
        for slot in ('2-1-4','1-3-4'):
            self.assertIn('超出托盘',self.store.preview_methods(DAY,{**second,'place_slot':slot})['place']['reason'])
        self.store.save({**first,'outcome':'执行异常','issue':'抓取失败'},first['id'])
        self.assertIn('待核对',self.store.preview_methods(DAY,second)['place']['reason'])

    def test_live_method_log_takes_priority_without_overwriting_confirmed_method(self):
        source = '10-00-00-000001_pf_' + '3' * 32
        incoming = source_record(DAY,source,{'palletflow':True,'pick':{'method':'侧拉式抓','status':'成功'},
                                            'place':{'status':'未执行'}})
        self.store.ingest(DAY,[incoming])
        row, = self.store.rows(DAY)
        self.assertEqual((row['pick_method'],row['place_method']),('',''))
        payload = {**row,'auto_pick_method':True,'auto_place_method':True}
        hints = self.store.preview_methods(DAY,payload)
        self.assertEqual(hints['pick'],{'method':'侧拉式抓','source':'log'})
        self.assertIn('未执行',hints['place']['reason'])
        self.store.save(payload,row['id'])
        self.store.ingest(DAY,[{**incoming,'robot_pick_method':'双臂直抓'}])
        saved, = self.store.rows(DAY)
        self.assertEqual(saved['pick_method'],'侧拉式抓')
        self.assertEqual(self.store.preview_methods(DAY,saved)['pick']['method'],'双臂直抓')

    def test_robot_directory_time_and_custom_color(self):
        dirname = '17-14-58-807159_1-2-3_to_1-1-2'
        folder = self.fixture(dirname, '05')
        task = folder / 'task.json'
        payload = json.loads(task.read_text(encoding='utf-8'))
        payload['started_at'] = f'{DAY}T17:15:00.208254'
        task.write_text(json.dumps(payload), encoding='utf-8')
        self.store.ingest(DAY, scan(self.source, DAY))
        row, = self.store.rows(DAY)
        data = self.form('17:15:01', '05', color='深红色', outcome='异常', quality='未放置', issue='手动停止')
        self.store.save(data, row['id'])
        row, = self.store.rows(DAY)
        self.assertEqual(row['occurred'], f'{DAY}T17:14:58.807159')
        self.assertEqual(row['source_time'], f'{DAY}T17:15:00.208254')
        self.assertEqual(row['issue'], '手动停止')
        self.store.save({**data, 'color':'蓝色'}, row['id'])
        self.assertIn('深红色', self.store.colors())

    def test_connection_settings_and_isolated_records(self):
        application = Application(self.root/'connections', None)
        default = Endpoint()
        manual_id = application.store.save(self.form('10:00:00','05'))
        alternate = {'host':'192.0.2.2','port':2222,'user':'tester','root':'/var/lib/test data','password':'dpapi-verification',
                     'remember':SUPPORTED_PASSWORD_STORAGE}
        application.post('/api/connection', alternate)
        self.assertFalse(application.store.rows(DAY))
        connection = ConnectionSettings(application.home)
        self.assertEqual(connection.endpoint, Endpoint.parse(alternate))
        self.assertNotIn(alternate['password'], connection.path.read_text(encoding='utf-8'))
        self.assertEqual(connection.password, alternate['password'] if SUPPORTED_PASSWORD_STORAGE else None)
        self.assertNotIn('password', connection.public())
        application.post('/api/connection', {'host':default.host,'user':default.user,'root':default.root})
        self.assertEqual(application.store.rows(DAY)[0]['id'], manual_id)
        restored = ConnectionSettings(application.home)
        self.assertEqual({profile['key'] for profile in restored.public()['profiles']},
                         {default.key, Endpoint.parse(alternate).key})
        self.assertTrue(all('password' not in profile for profile in restored.public()['profiles']))
        application.post('/api/connection', {**alternate, 'password':''})
        self.assertEqual(application.connection.password, alternate['password'] if SUPPORTED_PASSWORD_STORAGE else '')

    def test_delete_connection_keeps_records_and_does_not_restore_profile(self):
        application = Application(self.root/'deletion', None)
        default = Endpoint()
        default_payload = {'host':default.host,'user':default.user,'root':default.root}
        alternate = {'host':'192.0.2.2','port':2222,'user':'tester','root':'/var/lib/test data',
                     'password':'dpapi-verification','remember':SUPPORTED_PASSWORD_STORAGE}
        key = Endpoint.parse(alternate).key
        application.post('/api/connection', alternate)
        alternate_store = application.store
        rid = alternate_store.save(self.form('10:00:00','05'))
        application.post('/api/connection', default_payload)
        sync = application.sync
        result = application.post('/api/connection', {'delete_profile':key})
        self.assertFalse(result['disconnected'])
        self.assertIs(application.sync,sync)
        self.assertNotIn(key, ConnectionSettings(application.home).saved)
        self.assertEqual(alternate_store.rows(DAY)[0]['id'],rid)
        result = application.post('/api/connection', {'delete_profile':default.key})
        self.assertTrue(result['disconnected'])
        reloaded = Application(application.home,None)
        self.assertFalse(reloaded.connection.selected)
        self.assertIsNone(reloaded.connection.password)
        self.assertFalse(reloaded.connection.profiles)
        reloaded.post('/api/connection', alternate)
        self.assertNotIn(default.key,reloaded.connection.profiles)
        self.assertEqual(reloaded.store.rows(DAY)[0]['id'],rid)

    def test_photo_color_hints_are_conservative(self):
        rid = self.store.save(self.form('10:00:00','05',color='灰色'))
        def attach(kind, color, index):
            content = io.BytesIO()
            Image.new('RGB',(240,160),color).save(content,format='PNG')
            save_image(self.store,rid,content.getvalue(),'照片',kind,f'{kind}/{index}')
        def hint():
            return photo_color_hint(self.store,self.store.rows(DAY)[0])
        attach('place',(15,50,200),1)
        attach('place',(15,50,200),2)
        self.assertNotIn('color',hint())
        attach('pick',(15,50,200),1)
        self.assertNotIn('color',hint())
        attach('pick',(15,50,200),2)
        self.assertEqual(hint()['color'],'蓝色')
        self.assertEqual(self.store.rows(DAY)[0]['color'],'灰色')

    def test_rate_uses_field_result_and_excludes_execution_anomalies(self):
        for second in range(9):
            self.store.save(self.form(f'10:00:{second:02}','05'))
        self.store.save(self.form('10:01:00','09',outcome='放置失败',issue='放偏'))
        grab = self.store.save(self.form('10:02:00','09',outcome='执行异常',issue='抓取失败'))
        stop = self.store.save(self.form('10:03:00','09',outcome='执行异常',issue='手动停止'))
        with self.store.connect(write=True) as conn:
            self.store._update(conn, grab, {'outcome':'放置失败','quality':'未到位'})
            self.store._update(conn, stop, {'outcome':'放置失败','quality':'未放置'})
        rows = self.store.rows(DAY)
        totals = metrics(rows)
        self.assertEqual(totals['到位率'], '9/10 · 90.00%')
        self.assertEqual((totals['放置成功'],totals['放置失败'],totals['执行异常']), (9,1,2))
        self.assertEqual(len(filtered(rows,{'mode':'放置错误'})),1)
        self.assertEqual([r['id'] for r in filtered(rows,{'mode':'执行异常'})], [grab, stop])
        self.assertEqual(rows[-2]['quality'],'未放置')
        self.assertEqual(rows[-1]['outcome'],'执行异常')
        with self.store.connect() as conn:
            self.assertEqual(conn.execute('SELECT outcome FROM records WHERE id=?', (grab,)).fetchone()[0], '放置失败')

    def test_offset_direction_is_only_saved_for_placement_failures(self):
        failure = self.form('10:01:00', '09', outcome='放置失败', issue='放偏', direction='前')
        rid = self.store.save(failure)
        self.assertEqual(self.store.rows(DAY)[0]['direction'], '前')
        self.store.save({**failure, 'outcome':'执行异常', 'issue':'手动停止'}, rid)
        row = self.store.rows(DAY)[0]
        self.assertEqual((row['outcome'], row['issue'], row['direction']), ('执行异常', '手动停止', ''))

    def test_place_not_executed_is_an_exportable_execution_anomaly(self):
        issue = '放置未执行'
        self.store.save(self.form('10:01:00', '09', outcome='执行异常', issue=issue))
        query = {'mode':'执行异常', 'issue':issue}
        rows = filtered(self.store.rows(DAY), query)
        self.assertEqual(len(rows), 1)
        totals = metrics(rows)
        self.assertEqual((totals['执行异常'], totals['未放置'], totals['放置失败']), (1, 1, 0))
        self.assertEqual(totals['到位率'], '0/0 · —')
        with zipfile.ZipFile(io.BytesIO(build_export('zip', self.store, DAY, rows, query))) as bundle:
            detail = next(csv.DictReader(io.StringIO(bundle.read('测试明细.csv').decode('utf-8-sig'))))
            self.assertEqual(detail['失败原因／异常类型'], issue)
            workbook = load_workbook(io.BytesIO(bundle.read('测试记录.xlsx')))
            self.assertIn(('问题类别', issue), [row[:2] for row in workbook['统计汇总'].values])
            self.assertTrue(bundle.read('测试报告.pdf').startswith(b'%PDF-'))
        result = download(None, self.store, DAY, self.root/'download', rows, rows, query, lambda **_: None)
        with (Path(result['path'])/'记录清单.csv').open(encoding='utf-8-sig') as manifest:
            self.assertEqual(next(csv.DictReader(manifest))['失败原因／异常类型'], issue)

    def test_routes_group_by_slots_independently_of_task_number(self):
        first = self.form('10:00:00','05')
        second = self.form('10:01:00','05',pick_slot='1-1-3',place_slot='1-2-2',outcome='放置失败')
        self.store.save(first)
        rid = self.store.save(second)
        self.store.save(self.form('10:02:00','05',task_number=''), None)
        rows = self.store.rows(DAY)
        groups = [row for row in summaries(rows) if row['dimension'] == '取箱 → 放箱']
        self.assertEqual({row['group']:row['总记录'] for row in groups}, {'1-2-3 → 1-1-2':2,'1-1-3 → 1-2-2':1})
        group = next(row for row in groups if row['group'] == '1-1-3 → 1-2-2')
        self.assertEqual([row['id'] for row in filtered(rows, group['values'])], [rid])
        self.store.save({**second, 'task_number':'07'}, rid)
        row = self.store.rows(DAY)[1]
        self.assertEqual((row['task_number'], row['pick_slot'], row['place_slot']), ('07','1-1-3','1-2-2'))
        workbook = load_workbook(io.BytesIO(build_export('xlsx', self.store, DAY, rows, {})))
        self.assertIn(('取箱 → 放箱','1-1-3 → 1-2-2'), [row[:2] for row in workbook['统计汇总'].values])

    def test_record_usage_preserves_legacy_exclusions_and_reports_all_anomalies(self):
        formal = self.form('10:00:00', '05')
        legacy = self.form('10:01:00', '09', outcome='执行异常', issue='手动停止', excluded=True)
        debug = self.form('10:02:00', '09', outcome='执行异常', issue='步骤超时', record_usage='debug')
        self.store.save(formal)
        legacy_id = self.store.save(legacy)
        with self.store.connect(write=True) as conn:
            conn.execute('ALTER TABLE records DROP COLUMN debug_confirmed')
        self.store = Store(self.store.home)
        self.store.save(debug)
        self.store.save(self.form('10:03:00', '09', outcome='放置失败', record_usage='debug'))
        self.store.save(self.form('10:04:00', '09', outcome='执行异常', issue='抓取失败'))
        rows = self.store.rows(DAY)
        totals = metrics(rows)
        self.assertEqual([totals[key] for key in ('总记录','纳入统计','调试记录','历史排除','执行异常',
                                                  '执行异常合计','调试执行异常','历史排除执行异常','放置失败')],
                         [5, 2, 2, 1, 1, 3, 1, 1, 0])
        self.assertEqual(totals['到位率'], '1/1 · 100.00%')
        kept = filtered(rows, {'omit_debug':'1'})
        self.assertEqual([row['record_usage'] for row in kept], ['formal', 'legacy', 'formal'])
        self.assertEqual(metrics(kept)['到位率'], totals['到位率'])
        self.assertEqual(len(filtered(rows, {'record_usage':'debug'})), 2)
        with zipfile.ZipFile(io.BytesIO(build_export('zip', self.store, DAY, rows, {}))) as bundle:
            detail = list(csv.DictReader(io.StringIO(bundle.read('测试明细.csv').decode('utf-8-sig'))))
            self.assertEqual([row['记录用途'] for row in detail], ['正式测试','历史排除，待核实','调试','调试','正式测试'])
            workbook = load_workbook(io.BytesIO(bundle.read('测试记录.xlsx')))
            header, summary, *_ = workbook['统计汇总'].values
            self.assertEqual(dict(zip(header, summary))['执行异常合计'], 3)
            self.assertEqual(workbook['异常明细'].max_row, 5)
            self.assertTrue(bundle.read('测试报告.pdf').startswith(b'%PDF-'))
        self.store.save({**legacy, 'record_usage':'legacy'}, legacy_id)
        self.assertEqual(metrics(self.store.rows(DAY))['历史排除'], 1)
        self.store.save({**legacy, 'record_usage':'debug'}, legacy_id)
        self.assertEqual(metrics(self.store.rows(DAY))['调试执行异常'], 2)
        self.store.save({**legacy, 'record_usage':'formal'}, legacy_id)
        self.assertEqual(metrics(self.store.rows(DAY))['执行异常'], 2)

    def test_materials_zip_filename_includes_precise_export_time(self):
        app = Application(self.root / 'export-test', None)
        app.store.save(self.form('10:00:00', '05'))
        query = {'day':DAY, 'parts':'xlsx,csv,pdf,photos,portable'}
        stamps = iter(datetime(2026, 12, 12, 16, 5, 12, fraction, tzinfo=timezone.utc)
                      for fraction in (123456, 123457, 123458))
        with patch('app.datetime') as clock:
            clock.now.side_effect = lambda tz: next(stamps).astimezone(tz)
            first = app.read('/export/materials', query, app.csrf)
            second = app.read('/export/materials', query, app.csrf)
            multi_day = app.read('/export/materials', {**query, 'end':'2026-11-20'}, app.csrf)
            csv_export = app.read('/export/materials', {**query, 'parts':'csv'}, app.csrf)
            self.assertEqual(clock.now.call_count, 3)
        prefix = f'搬箱测试_{DAY}_导出_2026-12-13_00-05-12-'
        self.assertEqual(first.filename, prefix + '123456.zip')
        self.assertEqual(second.filename, prefix + '123457.zip')
        self.assertEqual(multi_day.filename, f'搬箱测试_{DAY} 至 2026-11-20_导出_2026-12-13_00-05-12-123458.zip')
        self.assertEqual(csv_export.filename, f'搬箱测试_{DAY}.csv')
        with zipfile.ZipFile(io.BytesIO(first.data)) as archive:
            self.assertIn(MANIFEST, archive.namelist())
            self.assertIn('测试报告.pdf', archive.namelist())

    def test_materials_multi_day_round_trip_conflicts_and_late_photos(self):
        next_day = '2026-11-20'
        first = self.form('10:00:00', '05')
        rid = self.store.save(first)
        self.store.save({**self.form('10:00:00', '09', outcome='执行异常', issue='步骤超时',
                                    record_usage='debug'), 'day':next_day, 'occurred':next_day+'T10:00:00'})
        query = {'day':DAY,'end':next_day,'parts':'portable','label':'测试组 A'}
        ext, _, exported = package(self.store, query)
        self.assertEqual(ext,'zip')
        self.assertEqual(package(self.store,{**query,'parts':'csv'})[0],'csv')
        self.assertEqual(package(self.store,{**query,'parts':'pdf'})[0],'pdf')
        xlsx = package(self.store,{**query,'parts':'xlsx'})[2]
        self.assertEqual(load_workbook(io.BytesIO(xlsx))['测试明细'].max_row,3)
        with self.assertRaisesRegex(ValueError,'阶段'):
            package(self.store,{**query,'phase_id':'1'})
        received = Deliveries(self.root/'receiver')
        local = Store(self.root/'receiver-live')
        preview = received.accept(exported,None,local)
        self.assertEqual((preview['days'],preview['new'],received.list()),([DAY,next_day],2,[]))
        with self.assertRaisesRegex(ValueError,'重新预览'):
            received.accept(exported,'wrong',local)
        applied = received.accept(exported,preview['token'],local)
        key = applied['origin']
        self.assertEqual(applied['new'],2)
        self.assertFalse(local.rows(DAY))
        self.assertEqual(received.records({**query,'dataset':key})['stats']['到位率'],'1/1 · 100.00%')
        self.assertEqual(received.records({**query,'dataset':key,'omit_debug':'1'})['stats']['总记录'],1)
        self.assertEqual(received.accept(exported,None,local)['duplicates'],2)
        image = io.BytesIO()
        Image.new('RGB',(32,32),'yellow').save(image,'PNG')
        save_image(self.store,rid,image.getvalue(),'现场取证','现场')
        _,_,with_photo = package(self.store,{**query,'parts':'xlsx,csv,pdf,photos,portable','all_photos':'1'})
        with zipfile.ZipFile(io.BytesIO(with_photo)) as archive:
            self.assertTrue({MANIFEST,'测试记录.xlsx','测试明细.csv','测试报告.pdf','图片清单.csv'} <= set(archive.namelist()))
        image_preview = received.accept(with_photo,None,local)
        self.assertEqual((image_preview['duplicates'],image_preview['photos']),(2,1))
        received.accept(with_photo,image_preview['token'],local)
        row = received.store(key).rows(DAY)[0]
        self.assertEqual(len(row['evidence']),1)
        self.assertEqual((received.store(key).images / row['evidence'][0]['file']).read_bytes(),image.getvalue())
        self.store.save({**first,'outcome':'放置失败','issue':'放偏'},rid)
        _,_,changed = package(self.store,query)
        review = received.accept(changed,None,local)
        self.assertEqual(review['conflicts'],1)
        self.assertIn('已有：放置到位；来件：放置未到位',review['examples'][0])
        received.accept(changed,review['token'],local)
        self.assertEqual(received.store(key).rows(DAY)[0]['outcome'],'放置成功')
        _,_,round_trip = package(received.store(key),query,source=key)
        self.assertEqual(parse(round_trip)[0]['origin'],key)
        with self.assertRaisesRegex(ValueError,'无需再次导入'):
            received.accept(exported,None,self.store)

    def test_photo_export_marks_are_persistent_and_limit_the_delivery(self):
        form = self.form('10:00:00','05')
        rid = self.store.save(form)
        image = io.BytesIO()
        Image.new('RGB',(16,16),'yellow').save(image,'PNG')
        data = image.getvalue()
        grab = save_image(self.store,rid,data,'抓取照片','pick','pick/1')
        save_image(self.store,rid,data,'放置感知照片','place','place/1')
        save_image(self.store,rid,data,'现场照片','现场')
        with self.store.connect(write=True) as conn:
            conn.execute('ALTER TABLE evidence DROP COLUMN export_selected')
        self.store = Store(self.store.home)
        query = {'day':DAY,'parts':'pdf,photos,portable'}
        def included(**params):
            _, _, body = package(self.store,{**query,**params})
            return [p['label'] for p in parse(body)[0]['records'][0]['photos']]
        self.assertEqual(included(),['现场照片'])
        self.store.save({**form,'photo_flags':{str(grab):True}},rid)
        self.store = Store(self.store.home)
        self.assertEqual(included(),['抓取照片','现场照片'])
        self.assertEqual(included(all_photos='1'),['抓取照片','放置感知照片','现场照片'])
        self.assertEqual(included(images=','),[])
        other = self.store.save(self.form('10:05:00','09'))
        with self.assertRaisesRegex(ValueError,'不属于当前记录'):
            self.store.save({**self.form('10:05:00','09'),'photo_flags':{str(grab):False}},other)
        self.store.save({**form,'photo_flags':{str(grab):False}},rid)
        self.assertEqual(included(),['现场照片'])

    def test_remove_saved_field_photos_on_save_only(self):
        form = self.form('10:00:00', '05')
        rid = self.store.save(form)
        other = self.store.save(self.form('10:05:00', '09'))
        image = io.BytesIO()
        Image.new('RGB', (16, 16), 'yellow').save(image, 'PNG')
        data = image.getvalue()
        unwanted = save_image(self.store, rid, data, '误传照片', '现场')
        keep = save_image(self.store, rid, data, '保留照片', '现场')
        grab = save_image(self.store, rid, data, '机器人抓取', 'pick', 'pick/1')
        unrelated = save_image(self.store, other, data, '其他记录', '现场')
        stored = self.store.images / self.store.image(unwanted)['file']

        self.store.save(form, rid)
        for invalid in (unrelated, grab):
            with self.assertRaisesRegex(ValueError, '不属于当前记录'):
                self.store.save({**form, 'notes':'这次保存应回滚', 'remove_photos':[unwanted, invalid]}, rid)
            self.assertIsNotNone(self.store.image(unwanted))
            self.assertNotEqual(self.store.rows(DAY)[0]['notes'], '这次保存应回滚')

        revision = self.store.rows(DAY)[0]['revision']
        self.store.save({**form, 'revision':revision, 'remove_photos':[unwanted]}, rid, actor='tester')
        self.assertIsNone(self.store.image(unwanted))
        self.assertTrue(stored.is_file())  # Earlier download snapshots can still read it.
        self.assertEqual([photo['id'] for photo in self.store.rows(DAY)[0]['evidence']], [keep, grab])
        self.assertIsNotNone(self.store.image(unrelated))
        _, _, result = package(self.store, {'day':DAY, 'parts':'photos,portable'})
        exported = parse(result)[0]['records'][0]['photos']
        self.assertEqual([photo['label'] for photo in exported], ['保留照片'])

    def test_delivery_photo_names_and_legacy_import(self):
        rid = self.store.save(self.form('11:54:15','05'))
        blank = self.store.save({**self.form('12:03:14','09'), 'task_number':''})
        image = io.BytesIO()
        Image.new('RGB',(16,16),'yellow').save(image,'PNG')
        data = image.getvalue()
        for number in (1,2):
            save_image(self.store,rid,data,f'照片 {number}','现场')
        save_image(self.store,rid,data,'抓取照片','pick','pick/1')
        save_image(self.store,blank,data,'放置感知照片','place','place/1')
        _, _, bundled = package(self.store,{'day':DAY,'parts':'photos,portable','all_photos':'1'})
        document, photos = parse(bundled)
        expected = ('记录001_任务05_11-54-15_现场_01.png','记录001_任务05_11-54-15_现场_02.png',
                    '记录001_任务05_11-54-15_抓取_01.png','记录002_任务未填_12-03-14_放置感知_01.png')
        self.assertEqual(set(photos),{f'图片/{DAY}/{name}' for name in expected})
        with zipfile.ZipFile(io.BytesIO(bundled)) as archive:
            manifest = list(csv.DictReader(io.StringIO(archive.read('图片清单.csv').decode('utf-8-sig'))))
        self.assertEqual((manifest[0]['任务序号'],manifest[0]['记录时间'],manifest[0]['取箱格位（行-列-层）']),
                         ('05',DAY+' 11:54:15','1\u20112\u20113'))
        self.assertEqual({row['包内路径'] for row in manifest},set(photos))

        def repack(legacy=False, corrupt=False):
            copy = json.loads(json.dumps(document))
            copy['version'] = 1 if legacy else 2
            out = io.BytesIO()
            with zipfile.ZipFile(out,'w') as archive:
                for record in copy['records']:
                    for index, photo in enumerate(record['photos'],1):
                        content = photos[photo['path']]
                        if legacy:
                            photo['path'] = f"图片/{record['day']}/{record['seq']}_{index}_{photo['sha256']}.png"
                        archive.writestr(photo['path'],content + (b'changed' if corrupt else b''))
                archive.writestr(MANIFEST,json.dumps(copy))
            return out.getvalue()

        incoming = Deliveries(self.root/'receiver')
        target = Store(self.root/'local')
        old_bundle = repack(legacy=True)
        preview = incoming.accept(old_bundle,None,target)
        incoming.accept(old_bundle,preview['token'],target)
        preview = incoming.accept(bundled,None,target)
        self.assertEqual((preview['duplicates'],preview['conflicts']),(2,0))
        incoming.accept(bundled,preview['token'],target)
        self.assertEqual(sum(len(r['evidence']) for r in incoming.store(preview['origin']).rows(DAY)),4)
        with self.assertRaisesRegex(ValueError,'照片文件校验失败'):
            parse(repack(corrupt=True))

    def test_materials_rejects_read_only_and_invalid_zip(self):
        self.store.save(self.form('10:00:00','05'))
        _,_,bundle = package(self.store,{'day':DAY,'parts':'csv,pdf'})
        with self.assertRaisesRegex(ValueError,'没有可导入数据'):
            parse(bundle)
        with self.assertRaisesRegex(ValueError,'已损坏'):
            parse(b'not a zip')

    def test_historical_records(self):
        original=Path(__file__).resolve().parents[2]/'data'/'原始数据'
        if not (original/DAY).is_dir():
            self.skipTest('仅随完整的工作项目提供历史原始数据')
        records=scan(LocalSource(original),DAY)
        self.assertEqual(len(records),125)
        self.store.ingest(DAY,records)
        rows=self.store.rows(DAY)
        self.assertEqual(len(filtered(rows,{'mode':'机器人放置失败'})),2)
        self.assertEqual(len(filtered(rows,{'mode':'执行异常'})),0)
        self.assertEqual(len(filtered(rows,{'mode':'机器人抓放失败'})),6)
        self.assertFalse(filtered(rows,{'mode':'放置错误'}))
        self.assertEqual(metrics(rows)['待确认'],125)


if __name__ == '__main__':
    unittest.main()
