from __future__ import annotations

import argparse
import contextlib
import json
import mimetypes
import os
import secrets
import threading
import webbrowser
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from model import (COLORS, DIRECTIONS, FILTERS, ISSUES, MODES, OUTCOMES, PICK_METHODS, PLACE_METHODS, QUALITY,
                   ROBOT_HOST, Store, candidates, day_string, filtered, metrics, now, summaries, templates)
from reports import BASE_MIME, build_export
from robot_data import Jobs, LocalSource, RecordSync, download, fetch_photos, robot, robot_snapshot, save_image, yellow_hint, zip_download

STATIC = Path(__file__).resolve().parent / 'static'


class Application:
    def __init__(self, home, replay_root):
        self.store = Store(home)
        self.replay = LocalSource(replay_root) if replay_root else None
        self.jobs = Jobs()
        self.password = None
        self.sync = RecordSync(self.store, self.sync_source)
        self.csrf = secrets.token_urlsafe(32)

    def source(self):
        return contextlib.nullcontext(self.replay) if self.replay else robot(self.password)

    def sync_source(self):
        return contextlib.nullcontext(self.replay) if self.replay else robot_snapshot(self.password)

    def get(self, path, query):
        if path == '/api/health':
            return {'service':'box-test-recorder','replay':bool(self.replay)}
        day = day_string(query.get('day') or date.today().isoformat())
        if path == '/api/state':
            periods = self.store.setup(day)
            rows = self.store.rows(day)
            selected = filtered(rows, query)
            return {'day':day,'now':now(),'robot':ROBOT_HOST,'replay':bool(self.replay),'ssh_configured':self.password is not None,
                    'directory':str(Path.home() / 'Downloads'), 'options':{
                        'colors':COLORS,'picks':PICK_METHODS,'places':PLACE_METHODS,'outcomes': OUTCOMES,'quality':QUALITY,
                        'issues':ISSUES,'directions':DIRECTIONS,'modes':MODES,'tasks':templates()}, **periods,
                    'all_totals':metrics(rows),'stats':metrics(selected),'groups':summaries(selected),'rows':selected,
                    'methods':{k:sorted({r[k] for r in rows if r[k]} | {p[k] for p in periods['phases']})
                               for k in ('pick_method','place_method')}}
        if path.startswith('/api/job/'):
            return self.jobs.get(path.rsplit('/',1)[-1])
        if path.startswith('/api/record/'):
            rid = int(path.rsplit('/',1)[-1]); rows = self.store.rows(day)
            row = next((x for x in rows if x['id']==rid),None)
            if row is None:
                raise ValueError('找不到该记录')
            return {'record':row,'yellow':yellow_hint(self.store,row),
                    'candidates':candidates(rows,row) if not row['source'] else []}
        raise FileNotFoundError

    def post(self, path, payload):
        if path == '/api/connection':
            self.password = None if payload.get('disconnect') else str(payload.get('password',''))
            self.sync.reset()
            return {'connected':self.password is not None,'replay':bool(self.replay)}
        if path == '/api/retry-download':
            return self.jobs.retry_download(payload.get('job',''))
        if path == '/api/zip-raw':
            previous = self.jobs.get(payload.get('job',''))
            if not previous or previous['name'] != '下载原始数据' or previous['state'] not in ('done','partial'):
                raise ValueError('请先完成原始下载')
            return self.jobs.submit('打包原始数据',lambda p:zip_download(previous['path'],p))
        day = day_string(payload['day'])
        if path == '/api/scan':
            return self.sync.refresh(day, manual=bool(payload.get('manual')))
        if path == '/api/period':
            self.store.add_phase(day,payload)
            return {'saved':True}
        if path == '/api/save':
            return {'id':self.store.save(payload,int(payload['id']) if payload.get('id') else None)}
        if path == '/api/link':
            self.store.link(day,int(payload['manual']),int(payload['auto']))
            return {'linked':True}
        if path == '/api/photos':
            row = self.get(f"/api/record/{int(payload['id'])}",{'day':day})['record']
            if not row['source']:
                raise ValueError('该记录尚未关联机器人目录')
            return self.jobs.submit('读取机器人照片',lambda p:self.fetch(row,p),{'day':day,'record':row['id']})
        if path == '/api/download':
            query = {k:str(payload.get('filters',{}).get(k,'')) for k in FILTERS if payload.get('filters',{}).get(k)}
            destination = str(payload.get('destination','')).strip().strip('"')
            if not destination or not Path(destination).expanduser().is_absolute():
                raise ValueError('请输入本机保存目录的绝对路径')
            scope = payload['scope']
            if scope not in ('all','filtered'):
                raise ValueError('无效下载范围')
            rows = self.store.rows(day)
            selected = None if scope=='all' else filtered(rows,query)
            params = {'day':day,'destination':destination,'scope':scope,'filters':query}
            return self.jobs.submit('下载原始数据',lambda p:self.fetch_raw(day,destination,selected,rows,query,p),params)
        raise FileNotFoundError

    def fetch(self, row, progress):
        progress(stage='读取头摄彩色照片')
        with self.source() as source:
            count = fetch_photos(source,self.store,row)
        return {'stage':'照片读取完成','message':f'找到 {count} 张可读照片' if count else '此记录没有可读的头摄照片'}

    def fetch_raw(self, day, destination, selected, rows, query, progress):
        if selected is not None and not any(r['source'] for r in selected):
            return download(None,self.store,day,destination,selected,rows,query,progress)
        with self.source() as source:
            return download(source,self.store,day,destination,selected,rows,query,progress)


class Handler(BaseHTTPRequestHandler):
    server_version = 'BoxRecorder'

    def log_message(self,*args):
        pass

    def reply(self, data, status=200, content_type='application/json; charset=utf-8', filename=None):
        if isinstance(data,(dict,list)) or data is None:
            data = json.dumps(data,ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type',content_type)
        self.send_header('Content-Length',str(len(data)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('Content-Security-Policy',"default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if filename:
            self.send_header('Content-Disposition',f"attachment; filename*=UTF-8''{quote(filename)}")
        self.end_headers()
        self.wfile.write(data)

    def call(self, write):
        app = self.server.app
        try:
            host = f'127.0.0.1:{self.server.server_port}'
            if self.headers.get('Host') != host:
                self.reply({'error':'请使用启动器打开本机地址'},403)
                return
            if write and (self.headers.get('X-Recorder-Token') != app.csrf or
                          self.headers.get('Origin') not in (f'http://{host}',None)):
                self.reply({'error':'请求来源无效，请刷新应用'},403)
                return
            split = urlsplit(self.path)
            path = split.path
            query = {k:v[-1] for k,v in parse_qs(split.query).items()}
            if write:
                size = int(self.headers.get('Content-Length',0))
                limit = 15_000_000 if path == '/api/upload' else 100_000
                if not 0 < size <= limit:
                    raise ValueError('请求大小超出限制')
                body = self.rfile.read(size)
                if path == '/api/upload':
                    return self.reply({'id':save_image(app.store,int(query['id']),body,query.get('name','现场照片'),'现场')})
                return self.reply(app.post(path,json.loads(body)))
            if path == '/':
                page = (STATIC/'index.html').read_text(encoding='utf-8').replace('REPLACE_CSRF',app.csrf)
                return self.reply(page.encode('utf-8'),content_type='text/html; charset=utf-8')
            if path in ('/app.js','/style.css'):
                mime = 'text/javascript' if path.endswith('.js') else 'text/css'
                return self.reply((STATIC/path[1:]).read_bytes(),content_type=mime+'; charset=utf-8')
            if path.startswith('/image/'):
                image = app.store.image(int(path.rsplit('/',1)[-1]))
                if image:
                    file = app.store.images/image['file']
                    return self.reply(file.read_bytes(),content_type=mimetypes.guess_type(file)[0] or 'application/octet-stream')
                raise FileNotFoundError
            if path.startswith('/export/'):
                format_ = path.rsplit('/',1)[-1]
                if format_ not in BASE_MIME:
                    raise FileNotFoundError
                day = day_string(query['day'])
                filters = {k:v for k,v in query.items() if k in FILTERS}
                rows = filtered(app.store.rows(day),filters)
                images = set(int(x) for x in query['images'].split(',') if x) if 'images' in query else None
                data = build_export(format_,app.store,day,rows,filters,images)
                return self.reply(data,content_type=BASE_MIME[format_],filename=f'搬箱测试_{day}.{format_}')
            payload = app.get(path,query)
            if payload is None:
                raise FileNotFoundError
            return self.reply(payload)
        except FileNotFoundError:
            self.reply({'error':'未找到资源'},404)
        except (ValueError,KeyError,TypeError) as error:
            self.reply({'error':str(error)},400)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as error:
            self.reply({'error':f'{type(error).__name__} · {error}'},500)

    def do_GET(self):
        self.call(False)

    def do_POST(self):
        self.call(True)


def main():
    default = Path(os.environ.get('LOCALAPPDATA',str(Path.home()))) / 'FiveAges' / 'BoxTestRecorder'
    parser = argparse.ArgumentParser(description='搬箱稳定性测试记录')
    parser.add_argument('--data-dir',type=Path,default=default)
    parser.add_argument('--replay-root',type=Path,help='本地回放源，目录下放置 YYYY-MM-DD 子目录')
    parser.add_argument('--port',type=int,default=8765)
    parser.add_argument('--no-browser',action='store_true')
    args = parser.parse_args()
    with ThreadingHTTPServer(('127.0.0.1',args.port),Handler) as server:
        server.app = Application(args.data_dir,args.replay_root)
        url = f'http://127.0.0.1:{server.server_port}/'
        print(f'搬箱测试记录工具 {url}\n数据保存于 {server.app.store.home}',flush=True)
        if not args.no_browser:
            threading.Timer(.4,lambda:webbrowser.open(url)).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.app.sync.reset()
            server.app.jobs.executor.shutdown(wait=True,cancel_futures=True)


if __name__=='__main__':
    main()
