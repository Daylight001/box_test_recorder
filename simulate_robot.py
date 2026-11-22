"""Generate synthetic execution records for recorder testing, using only the Python standard library."""

import argparse
import base64
import json
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


JPEG = (
    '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',
)


TASKS = ((5,'1-2-3','1-1-2'),(9,'1-2-2','1-1-3'),(13,'1-2-1','1-1-4'),
         (6,'2-2-3','2-1-2'),(10,'2-2-2','2-1-3'),(14,'2-2-1','2-1-4'))
ZONE = timezone(timedelta(hours=8))


def slot(value):
    row, col, layer = map(int,value.split('-'))
    return dict(row=row,col=col,layer=layer,pallet='SIM',station=f'SIM-{row}')


def write_task(folder, document):
    temporary = folder/'task.json.tmp'
    temporary.write_text(json.dumps(document,ensure_ascii=False),encoding='utf-8')
    temporary.replace(folder/'task.json')


def generate(root, index, instant, delay):
    number, pick, place = TASKS[index % len(TASKS)]
    day = instant.date().isoformat()
    folder = root/day/(instant.strftime('%H-%M-%S-%f')+f'_{pick}_to_{place}')
    folder.mkdir(parents=True,exist_ok=False)
    doc = {'schema_version':5,'simulation':True,'started_at':instant.replace(tzinfo=None).isoformat(),
           'task':{'task_id':f'SIM-AB-{number:04}','job_id':'synthetic-test','pick_slot':slot(pick),'place_slot':slot(place)},
           'pick':{'status':'执行中'},'place':{'status':'未执行'}}
    write_task(folder,doc)
    print(f'{day}/{folder.name}',flush=True)
    time.sleep(delay)
    failure = index % 7 == 6
    for stage in ('pick','place'):
        if stage=='place' and failure:
            break
        frames=[]
        for frame in (1,2):
            directory = Path('raw')/stage/('failed' if failure else 'success')/day/f'模拟头摄_{frame}'
            target = folder/directory
            target.mkdir(parents=True)
            (target/'color.jpg').write_bytes(base64.b64decode(JPEG[index % len(JPEG)]))
            frames.append({'camera':'head','directory':directory.as_posix()})
        status = '失败' if failure else '成功'
        doc[stage] = {'status':status,'result':{'success':not failure,'code':'SIM_PICK' if failure else '',
                     'message':f'模拟{stage} {status}'},'stages':{'simulation':{'raw_inputs':frames}}}
        if stage=='pick' and not failure:
            doc['place']['status']='执行中'
        write_task(folder,doc)
        if stage=='pick' and not failure:
            time.sleep(delay)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root',type=Path,help='单独的模拟执行记录父目录')
    parser.add_argument('--day',type=date.fromisoformat,help='指定回放日期，默认北京时间当前日期')
    parser.add_argument('--count',type=int,default=12)
    parser.add_argument('--step-seconds',type=float,default=2,help='每个模拟阶段的等待秒数')
    args=parser.parse_args()
    if not 1<=args.count<=1000 or not 0<=args.step_seconds<=60:
        parser.error('count 须为 1–1000，step-seconds 须为 0–60')
    for index in range(args.count):
        instant=datetime.now(ZONE)
        if args.day:
            instant=instant.replace(year=args.day.year,month=args.day.month,day=args.day.day)
        generate(args.root,index,instant,args.step_seconds)


if __name__=='__main__':
    main()
