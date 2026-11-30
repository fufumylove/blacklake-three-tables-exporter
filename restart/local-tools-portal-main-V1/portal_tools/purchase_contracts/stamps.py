"""Configured image overlay on the approved version's rendered PDF."""
from io import BytesIO
from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader
from reportlab.lib.units import mm
from .workbooks import encode, digest


def configure_stamp(service, actor, payload, content=None):
    from .service import Rejected, now
    if actor.get('role')!='admin': raise Rejected('仅管理员可配置印章。',403)
    pages=str(payload.get('pages','last')).strip()
    if pages not in ('last','all') and not __import__('re').fullmatch(r'[1-9]\d*(?:,[1-9]\d*)*',pages): raise Rejected('页码请填写 last（末页）、all（全部页）或逗号分隔的正整数。')
    try:
        geom={k:float(payload.get(k,'')) for k in ('x','y','width','height')}
        if any(not 0<=v<=500 for v in geom.values()) or geom['width']<=0 or geom['height']<=0: raise ValueError()
    except (ValueError,TypeError): raise Rejected('印章坐标和尺寸须为有效毫米数，宽高必须大于零。') from None
    if content:
        if len(content)>5*1024*1024: raise Rejected('印章图片不能超过 5 MB。')
        try:
            with Image.open(BytesIO(content)) as img:
                if img.format!='PNG' or img.width*img.height>16000000: raise ValueError()
                img.verify()
        except Exception: raise Rejected('请提供有效的 PNG 印章图片。') from None
    with service.store.connect(True) as db:
        settings=service.settings(db)
        if payload.get('config_revision')!=digest(settings): raise Rejected('配置已变化，请刷新后保存。',409)
        before=settings.get('stamp',{})
        file_id=service._file(db,'','stamp','合同印章.png',content) if content else before.get('file_id')
        if not file_id: raise Rejected('请上传印章 PNG 图片。')
        service.require_file(db,file_id,'stamp')
        stamp=geom|{'file_id':file_id,'pages':pages,'configured_by':actor['id'],'configured_at':now()}
        settings['stamp']=stamp
        db.execute('UPDATE settings SET body=? WHERE id=1',(encode(settings),))
        service.event(db,actor['id'],'合同印章配置已更新',body={'before':before,'after':stamp})


def stamp_pdf(pdf_content, image_content, config):
    from .service import Rejected
    reader=PdfReader(BytesIO(pdf_content)); writer=PdfWriter()
    if reader.is_encrypted or not reader.pages: raise Rejected('合同 PDF 无法盖章。')
    selected=set(range(len(reader.pages))) if config['pages']=='all' else ({len(reader.pages)-1} if config['pages']=='last' else {int(x)-1 for x in config['pages'].split(',')})
    if any(n<0 or n>=len(reader.pages) for n in selected): raise Rejected('印章页码超出合同实际页数。')
    for n,source_page in enumerate(reader.pages):
        page=writer.add_page(source_page)
        if n in selected:
            page.transfer_rotation_to_content()
            left,bottom=float(page.mediabox.left),float(page.mediabox.bottom)
            width,height=float(page.mediabox.width),float(page.mediabox.height)
            x,y,w,h=[config[k]*mm for k in ('x','y','width','height')]
            # Generated contracts reserve a dedicated buyer seal row below both dates.
            if config['pages'] == 'last' and not source_page.rotation:
                anchors = []
                def locate(text, cm, tm, font, size):
                    # LibreOffice may emit the label as separate text runs.
                    anchor_x = tm[4]*cm[0]+tm[5]*cm[2]+cm[4]
                    if '盖章' in ''.join(text.split()) and anchor_x < left + width / 2:
                        anchors.append((anchor_x, tm[4]*cm[1]+tm[5]*cm[3]+cm[5]))
                source_page.extract_text(visitor_text=locate)
                if anchors:
                    x, baseline = min(anchors, key=lambda position: position[0])
                    x += 65
                    y = height - baseline + 10
            if x+w>width or y+h>height: raise Rejected('印章位置或尺寸超出合同页面，请管理员调整。')
            overlay=BytesIO(); sheet=canvas.Canvas(overlay,pagesize=(width,height))
            sheet.drawImage(ImageReader(BytesIO(image_content)),left+x,bottom+height-y-h,width=w,height=h,mask='auto')
            sheet.save(); page.merge_page(PdfReader(BytesIO(overlay.getvalue())).pages[0])
    output=BytesIO(); writer.write(output); return output.getvalue()


def process_pending(integrations):
    service=integrations.service; store=service.store
    with store.connect() as db:
        pending=[service.get_contract(db,r[0]) for r in db.execute("SELECT id FROM contracts WHERE state='stamp_pending'")]
    count=0
    for c in pending:
        try:
            with store.connect() as db:
                config=service.settings(db).get('stamp')
                if not config: raise ValueError('待配置印章：请管理员提供印章图片、页码、位置和尺寸。')
                source=service.require_file(db,c['body']['file_id'],'generated',c['id'])
                stamp=service.require_file(db,config['file_id'],'stamp')
            from .preview import preview_pdf
            pdf=preview_pdf(store.root,store.root/'files'/source['id'],source['hash'])
            result=stamp_pdf(pdf.read_bytes(),(store.root/'files'/stamp['id']).read_bytes(),config)
            integrations.accept_stamped_pdf(c['id'],c['body']['version'],result,source['hash'],stamp_config=config)
            count+=1
        except (ValueError,RuntimeError,OSError) as exc:
            # No send job is created on any preparation failure.
            with store.connect(True) as db:
                current=service.get_contract(db,c['id'])
                if current['state']=='stamp_pending' and current['body']['version']==c['body']['version']:
                    body=current['body']; body['processing_error']=str(exc)[:500]
                    db.execute('UPDATE contracts SET body=? WHERE id=?',(encode(body),c['id']))
    integrations.status('自动盖章',f'本次完成 {count} 份；未配置或准备失败的合同保留在待盖章节点。')
    return count
