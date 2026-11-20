from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from contextlib import nullcontext

from openpyxl import load_workbook
from PIL import Image

from model import Store, filtered, metrics, templates
from reports import build_export
from robot_data import LocalSource, RecordSync, disk_path, download, save_image, scan, zip_download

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
        template = next(t for t in templates() if t['number'] == task)
        return {'day':DAY,'occurred':f'{DAY}T{time}','task_number':task,'pick_slot':template['pick'],
                'place_slot':template['place'],'pallet':'B/B1','pick_method':'双臂直抓','place_method':'侧推式放',
                'color':color,'outcome':'放置成功','quality':'到位',**updates}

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
        self.store.save(self.form('10:06:00','09',outcome='异常',quality='到位',issue='放置后执行异常'))
        rows=self.store.rows(DAY)
        self.assertEqual(rows[-1]['lower_report'],'未记录')
        self.assertEqual(metrics(rows)['到位率'],'2/3 · 66.67%')
        self.assertEqual(metrics(rows)['执行异常'],1)

    def test_download_tree_filter_and_recovery(self):
        first=self.fixture(TASK5,'05'); self.fixture(TASK9,'09')
        self.store.ingest(DAY,scan(self.source,DAY))
        rows=self.store.rows(DAY)
        self.store.save(self.form('10:00:00','05',outcome='放置失败',quality='未到位',issue='放错格'),rows[0]['id'])
        manual=self.store.save(self.form('10:04:00','09',outcome='放置失败',quality='未到位',issue='放偏'))
        self.save_photo(manual)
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
        self.assertIn('缺少机器人原始目录',(path/'记录清单.csv').read_text(encoding='utf-8-sig'))
        self.assertEqual(len(list((path/'现场附件').iterdir())),1)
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
        for label, expected in {'备注':'=1+1','取箱格位':'1-2-3','放箱格位':'1-1-2','拆垛方式':'侧拉式抓',
                                '码垛方式':'双臂直放','下层箱色':'黄色','任务号':'05'}.items():
            self.assertEqual((cells[label].data_type,cells[label].number_format,cells[label].value),('s','@',expected))
        self.assertNotIn('轮次',cells)
        self.assertEqual(workbook['异常明细'].max_row,2)
        values=list(csv.DictReader(io.StringIO(output['csv'].decode('utf-8-sig'))))
        self.assertEqual(values[0]['备注'],"'=1+1")
        self.assertEqual(values[0]['取箱格位'],'1\u20112\u20113')
        self.assertEqual(values[0]['放箱格位'],'1\u20111\u20112')
        self.assertEqual(values[0]['码垛方式'],'双臂直放')
        self.assertTrue(output['pdf'].startswith(b'%PDF-'))
        with zipfile.ZipFile(io.BytesIO(output['zip'])) as content:
            self.assertIsNone(content.testzip())
            self.assertEqual(len(content.namelist()),5)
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

    def test_historical_records(self):
        original=Path(__file__).resolve().parents[2]/'data'/'原始数据'
        if not (original/DAY).is_dir():
            self.skipTest('仅随完整的工作项目提供历史原始数据')
        records=scan(LocalSource(original),DAY)
        self.assertEqual(len(records),125)
        self.store.ingest(DAY,records)
        rows=self.store.rows(DAY)
        self.assertEqual(len(filtered(rows,{'mode':'机器人放置失败'})),2)
        self.assertEqual(len(filtered(rows,{'mode':'执行异常'})),6)
        self.assertFalse(filtered(rows,{'mode':'放置错误'}))
        self.assertEqual(metrics(rows)['待确认'],125)


if __name__ == '__main__':
    unittest.main()
