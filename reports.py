from __future__ import annotations

import io
import os
import threading
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from PIL import Image, ImageOps
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont, TTFError
from reportlab.platypus import Image as ReportImage, KeepTogether, LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle

from model import RECORD_USAGES, csv_data, execution_anomaly, metrics, outcome_label, summaries

COLUMNS = {'seq':'序号', 'id':'记录 ID', 'occurred':'测试时间', 'task_number':'任务序号', 'task_id':'机器人任务 ID',
           'pick_slot':'取箱格位（行-列-层）', 'place_slot':'放箱格位（行-列-层）',
           'phase':'阶段', 'conditions':'阶段条件', 'pick_method':'拆垛方式', 'place_method':'码垛方式',
           'color':'当前箱色', 'lower_report':'下层箱色',
           'outcome':'现场结果', 'record_usage':'记录用途', 'issue':'失败原因／异常类型', 'direction':'偏移方向',
           'pick_status':'机器人日志状态（抓）', 'place_status':'机器人日志状态（放）', 'robot_pick_code':'抓取错误码', 'robot_place_code':'放置错误码',
           'robot_message':'机器人日志', 'description':'异常说明', 'notes':'备注', 'source':'机器人执行目录',
           'source_time':'JSON 开始时间', 'source_warning':'来源提示', 'job_id':'机器人作业 ID', 'attachment_count':'图片数'}
BASE_MIME = {'csv':'text/csv; charset=utf-8', 'xlsx':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
             'pdf':'application/pdf','zip':'application/zip'}


COORDINATE_COLUMNS = {'pick_slot', 'place_slot'}


def detail(rows, csv_format=False):
    for row in rows:
        values = []
        for key in COLUMNS:
            value = len(row['evidence']) if key == 'attachment_count' else row[key]
            if key == 'outcome':
                value = outcome_label(value)
            if key == 'record_usage':
                value = RECORD_USAGES[value]
            if csv_format and key in COORDINATE_COLUMNS and value:
                # CSV has no column types. A nonbreaking hyphen prevents Excel date coercion.
                value = value.replace('-', '\u2011')
            values.append('' if value is None else value)
        yield values


def anomalies(rows):
    return [row for row in rows if execution_anomaly(row) or row['issue'] or row['outcome'] == '放置失败']


def table_sheet(sheet, headers, data):
    sheet.append(list(headers))
    widths = [len(str(s)) * 2 + 3 for s in headers]
    for row in data:
        for index, value in enumerate(row, 1):
            cell = sheet.cell(sheet.max_row+1 if index==1 else sheet.max_row, index, value)
            if isinstance(value, str):
                cell.data_type = 's'
                cell.number_format = '@'
                widths[index-1] = max(widths[index-1], min(44, len(value) * (2 if any(ord(c)>127 for c in value) else 1)+2))
    for cell in sheet[1]:
        cell.fill = PatternFill('solid', fgColor='203847')
        cell.font = Font(color='FFFFFF', bold=True)
        cell.alignment = Alignment(vertical='center')
    sheet.row_dimensions[1].height = 24
    sheet.freeze_panes = 'D2' if len(headers)>10 else 'A2'
    sheet.auto_filter.ref = sheet.dimensions
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = max(13, width)


def excel(rows):
    wb = Workbook()
    wb.active.title = '测试明细'
    table_sheet(wb.active, list(COLUMNS.values()), detail(rows))
    stats = metrics(rows)
    totals = [{'dimension':'整体','group':'当前范围', **stats}, *summaries(rows)]
    # The legacy placement-error count now equals the placement-failure count.
    stat_keys = [key for key in stats if key != '放置错误']
    stat_labels = {'到位率': '正式测试放置到位率', '执行异常': '正式测试执行异常',
                   '纳入统计': '正式测试记录', '不计入统计': '调试及历史排除'}
    headers = ['维度', '组别（格位按行-列-层）', *(stat_labels.get(key, outcome_label(key)) for key in stat_keys)]
    table_sheet(wb.create_sheet('统计汇总'), headers,
                ([x['dimension'],x['group'],*(x[k] for k in stat_keys)] for x in totals))
    table_sheet(wb.create_sheet('异常明细'), list(COLUMNS.values()), detail(anomalies(rows)))
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def font_name():
    name = 'RecorderChinese'
    if name in pdfmetrics.getRegisteredFontNames():
        return name
    configured = os.environ.get('BOX_RECORDER_PDF_FONT')
    windir = Path(os.environ.get('WINDIR', 'C:/Windows')) / 'Fonts'
    if configured:
        candidates = [Path(configured).expanduser()]
    elif os.name == 'nt':
        candidates = [windir / filename for filename in ('msyh.ttc', 'simsun.ttc', 'simhei.ttf')]
    else:
        # Use TrueType outlines (Ubuntu's Noto CJK system fonts are CFF).
        candidates = [Path('/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc'),
                      Path.home() / '.local/share/fonts/box-test-recorder/wqy-zenhei.ttc']
    for path in candidates:
        if path.is_file():
            try:
                index = int(os.environ.get('BOX_RECORDER_PDF_FONT_INDEX', '0')) if configured else 0
                if index < 0:
                    raise ValueError('negative font index')
                font = TTFont(name, str(path), subfontIndex=index)
                if not all(font.face.charToGlyph.get(ord(char)) for char in '搬箱测试2026:/%（）'):
                    raise ValueError('font lacks Chinese or Latin glyphs')
                pdfmetrics.registerFont(font)
                return name
            except (OSError, ValueError, IndexError, TTFError) as error:
                if configured:
                    raise ValueError('无法嵌入 BOX_RECORDER_PDF_FONT 指定的中文 TrueType 字体，请检查字体及字面索引。') from error
    raise ValueError('找不到可嵌入 PDF 的中文字体：Ubuntu 请安装 fonts-wqy-zenhei，Windows 请安装简体中文字体，'
                     '或用 BOX_RECORDER_PDF_FONT 指定中文 TrueType 字体。')


def picked_evidence(rows, image_selection):
    if image_selection is not None:
        return [(row, e) for row in rows for e in row['evidence'] if e['id'] in image_selection]
    return [(row, e) for row in rows for e in row['evidence']
            if e['kind'] == '现场' or e.get('export_selected')]


def proof_name(row, evidence):
    return f"图片/{row['seq']:04}_{evidence['id']}.{evidence['file'].rsplit('.',1)[-1]}"


def pdf_issue_detail(row):
    direction = row['direction']
    if direction in ('前', '后', '左', '右'):
        direction = f'向{direction}'
    field_result = ' · '.join(filter(None, (outcome_label(row['outcome']), row['issue'], direction)))
    machine = []
    for label, prefix in (('抓取', 'pick'), ('放置', 'place')):
        status, code = row[f'{prefix}_status'], row[f'robot_{prefix}_code']
        if status or code:
            machine.append(f'{label}{status or "未知"}' + (f'（{code}）' if code else ''))
    lines = [f'现场结果：{field_result}']
    lines.append(f"记录用途：{RECORD_USAGES[row['record_usage']]}")
    if row['description']:
        lines.append(f"现场说明：{row['description']}")
    methods = ' · '.join(filter(None, (row['pick_method'], row['place_method'])))
    if methods:
        lines.append(f'操作方式：{methods}')
    if machine:
        lines.append('机器人日志状态：' + '／'.join(machine))
    if row['robot_message']:
        lines.append(f"机器人日志：{row['robot_message']}")
    return '\n'.join(lines)


_pdf_lock = threading.Lock()


def pdf(store, day, rows, query, evidence):
    with _pdf_lock:
        return _pdf(store, day, rows, query, evidence)


def _pdf(store, day, rows, query, evidence):
    out = io.BytesIO()
    font = font_name()
    doc = SimpleDocTemplate(out, pagesize=A4, leftMargin=43, rightMargin=43, topMargin=38, bottomMargin=41,
                            title=f'{day} 搬箱稳定性测试报告')
    dark, muted, pale = colors.HexColor('#183644'), colors.HexColor('#486273'), colors.HexColor('#eff4f5')
    styles = {
        'title': ParagraphStyle('title',fontName=font,fontSize=24,leading=32,textColor=dark,wordWrap='CJK'),
        'heading': ParagraphStyle('heading',fontName=font,fontSize=13,leading=20,spaceBefore=13,spaceAfter=5,textColor=dark,keepWithNext=True,wordWrap='CJK'),
        'text': ParagraphStyle('text',fontName=font,fontSize=9.5,leading=14.5,textColor=dark,wordWrap='CJK'),
        'muted': ParagraphStyle('muted',fontName=font,fontSize=8.5,leading=13,textColor=muted,wordWrap='CJK'),
        'white': ParagraphStyle('white',fontName=font,fontSize=8.5,leading=12,textColor=colors.white,wordWrap='CJK'),
    }
    def p(value, style='text'):
        return Paragraph(escape(str(value)).replace('\n','<br/>'), styles[style])

    def table(headers, values, widths):
        data = [[p(v,'white') for v in headers]] + [[p(v) for v in line] for line in values]
        item = LongTable(data,colWidths=widths,repeatRows=1,hAlign='LEFT',splitInRow=1)
        item.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),dark),('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,pale]),
                                  ('VALIGN',(0,0),(-1,-1),'TOP'),('BOTTOMPADDING',(0,0),(-1,-1),6),
                                  ('TOPPADDING',(0,0),(-1,-1),6)]))
        return item

    stats = metrics(rows)
    filter_labels = {**COLUMNS, 'phase_id':'阶段 ID', 'route':'取放路线（行-列-层）', 'mode':'结果筛选',
                     'excluded':'统计范围'}
    scope_values = {'excluded': {'0':'正式测试', '1':'调试及历史排除'}, 'record_usage': RECORD_USAGES}
    scope_parts = [f'{filter_labels.get(k,k)} {scope_values.get(k, {}).get(v, outcome_label(v) if k == "mode" else v)}'
                   for k,v in query.items() if v and k != 'omit_debug']
    if query.get('omit_debug') == '1':
        scope_parts.append('不含调试记录')
    scope = ' · '.join(scope_parts) or '所选范围全部记录'
    story = [p('搬箱稳定性测试报告','title'), p(f'{day}　｜　{scope}','muted'), Spacer(1,13),
             p(f"共 {stats['总记录']} 条（正式测试 {stats['纳入统计']} 条，调试 {stats['调试记录']} 条，"
               f"历史排除待核实 {stats['历史排除']} 条）。"),
             p(f"正式测试放置到位率 {stats['到位率']}。"),
             p(f"执行异常合计 {stats['执行异常合计']} 条（正式测试 {stats['执行异常']} 条，"
               f"调试 {stats['调试执行异常']} 条，历史排除待核实 {stats['历史排除执行异常']} 条）。"),
             p('到位率按正式测试的到位次数÷（到位次数＋未到位次数）计算。执行异常和待确认不计入分母。','muted'),
             p('正式测试结果汇总','heading'), table(['抓取成功','抓取失败','已放置','放置到位','放置未到位','未放置','执行异常'],
                   [[stats[k] for k in ('抓取成功','抓取失败','已放置','放置成功','放置失败','未放置','执行异常')]], [72]*7),
             p('测试阶段与条件','heading')]
    phases = sorted({(r['phase'],r['pick_method'],r['place_method'],r['conditions']) for r in rows if not r['excluded']})
    story.append(table(['阶段','拆垛方式','码垛方式','条件／版本'], phases, [86,103,103,212]) if phases else p('本范围无记录。'))
    groups = [g for g in summaries(rows) if g['dimension'] in ('取箱 → 放箱','阶段','当前箱色','问题类别')]
    if groups:
        story += [p('分组复盘','heading'), table(['维度','组别（格位按行-列-层）','样本','抓取成功','已放置','放置未到位','到位率'],
                 ([g[k] for k in ('dimension','group','总记录','抓取成功','已放置','放置错误','到位率')] for g in groups),
                 [102,111,40,57,48,56,90])]
    issues = anomalies(rows)
    row_time = lambda r: r['occurred'][:19].replace('T', ' ') if ' 至 ' in day else r['occurred'][11:19]
    if issues:
        story += [p('异常明细','heading'), table(['序号／任务序号','时间／格位（行-列-层）','箱色／下层','现场结果与机器人信息'],
                  ([f"{r['seq']} / {r['task_number'] or '—'}", f"{row_time(r)}\n{r['pick_slot']} → {r['place_slot']}",
                    f"{r['color']} / {r['lower_report']}",
                    pdf_issue_detail(r)] for r in issues),
                  [63,118,78,245])]
    issue_ids = {r['id'] for r in issues}
    supplemental_rows = [r for r in rows if r['excluded'] and r['id'] not in issue_ids]
    if supplemental_rows:
        story += [p('未纳入正式统计的其他记录','heading'), table(['序号','时间／格位（行-列-层）','现场结果与机器人信息'],
                  ([r['seq'], f"{row_time(r)}\n{r['pick_slot']} → {r['place_slot']}",
                    pdf_issue_detail(r) + (f"\n备注：{r['notes']}" if r['notes'] else '')] for r in supplemental_rows), [55,145,304])]
    photo_groups = {}
    for row, item in evidence:
        photo_groups.setdefault(row['id'], (row, []))[1].append(item)
    if photo_groups:
        story.append(p('照片证据','heading'))
    for row, items in photo_groups.values():
        task = f" · 任务 {row['task_number']}" if row['task_number'] else ''
        caption = p(f"第 {row['seq']} 条{task} · {RECORD_USAGES[row['record_usage']]} · 记录时间 {row['occurred'][:19].replace('T', ' ')}\n"
                    f"取箱 → 放箱（行-列-层）：{row['pick_slot'] or '未填写'} → {row['place_slot'] or '未填写'}\n"
                    f"当前箱色／下层箱色：{row['color']}／{row['lower_report']}", 'muted')
        details = [p(f'{label}：{row[key]}', 'muted')
                   for key, label in (('description', '现场说明'), ('notes', '备注')) if (row.get(key) or '').strip()]
        for index, item in enumerate(items, 1):
            block = [caption, *details] if index == 1 else []
            label = f"{row['day']} · 记录 {row['seq']} · 照片 {index}/{len(items)} · {item['label']}"
            try:
                with Image.open(store.images / item['file']) as source_image:
                    frame = ImageOps.exif_transpose(source_image).convert('RGB')
                    frame.thumbnail((1150,800))
                    compressed = io.BytesIO()
                    frame.save(compressed, 'JPEG',quality=82)
                    compressed.seek(0)
                    scale = min(338/frame.width,199/frame.height)
                    block.extend([p(label, 'muted'),
                                  ReportImage(compressed,width=frame.width*scale,height=frame.height*scale,hAlign='LEFT')])
            except OSError:
                block.append(p(f'图片无法读取 · {label}', 'muted'))
            story.append(KeepTogether([*block, Spacer(1,9)]))

    def footer(canvas, document):
        canvas.setFont(font,8)
        canvas.setFillColor(muted)
        canvas.drawString(43,24,day+'  搬箱测试')
        canvas.drawRightString(A4[0]-43,24,f'第 {document.page} 页')

    doc.build(story,onFirstPage=footer,onLaterPages=footer)
    return out.getvalue()


def build_export(format_, store, day, rows, query, image_selection=None):
    if format_ == 'csv':
        return csv_data(list(COLUMNS.values()), detail(rows, csv_format=True))
    if format_ == 'xlsx':
        return excel(rows)
    evidence = picked_evidence(rows,image_selection)
    if format_ == 'pdf':
        return pdf(store,day,rows,query,evidence)
    if format_ != 'zip':
        raise ValueError('不支持该导出格式')
    out = io.BytesIO()
    manifest = []
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
        archive.writestr('测试明细.csv',csv_data(list(COLUMNS.values()),detail(rows, csv_format=True)))
        archive.writestr('测试记录.xlsx',excel(rows))
        archive.writestr('测试报告.pdf',pdf(store,day,rows,query,evidence))
        for row,item in evidence:
            filename = proof_name(row,item)
            path = store.images / item['file']
            if path.is_file():
                archive.write(path,filename)
            manifest.append((row['seq'],row['task_number'],outcome_label(row['outcome']),item['label'],row['source'] or '',
                             filename if path.is_file() else '', '已收录' if path.is_file() else '图片不可读'))
        archive.writestr('图片清单.csv',csv_data(('序号','任务序号','现场结果','说明','源目录','包内路径','状态'),manifest))
    return out.getvalue()
