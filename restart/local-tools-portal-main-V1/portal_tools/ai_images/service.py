"""Provider interface and bounded image validation. No API secrets in persisted jobs."""
import base64
import hashlib
import io
import json
import time
import warnings
from contextlib import ExitStack
import httpx
from PIL import Image
from .config import MODELS
from .store import ImageError


def validate_image(content, max_bytes):
    if not content or len(content) > max_bytes:
        raise ImageError('每张参考图最多 10 MB。')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(content)) as image:
                if image.format not in ('PNG','JPEG','WEBP') or image.width * image.height > 16_777_216 or getattr(image,'n_frames',1) != 1:
                    raise ValueError('unsupported image')
                image.verify()
            with Image.open(io.BytesIO(content)) as image:
                output=io.BytesIO(); image.convert('RGBA').save(output, format='PNG')
                result=output.getvalue()
                if len(result) > 49 * 1024 * 1024:
                    raise ValueError('normalized image too large')
                return result
    except Exception as exc:
        raise ImageError('文件不是有效的 PNG、JPEG 或 WebP 静态图片，或像素超过 1677 万。') from exc


def parameters(payload, config):
    model=payload.get('model')
    if model not in config.models or model not in MODELS:
        raise ImageError('请选择管理员已启用的模型。')
    spec=MODELS[model]
    def integer(name, default, low, high):
        try: value=int(payload.get(name,default))
        except (TypeError,ValueError): raise ImageError(f'{name} 必须为整数。')
        if not low<=value<=high: raise ImageError(f'{name} 超过允许范围。')
        return value
    prompt=str(payload.get('prompt','')).strip()
    if not prompt or len(prompt)>32000: raise ImageError('请填写 1–32000 字的图片描述。')
    result=dict(model=model,prompt=prompt,n=integer('n',1,1,10))
    for field, values, default in [('size',spec['sizes'],'auto'),('quality',spec['qualities'],'auto'),
            ('output_format',spec['formats'],'png'),('background',spec['backgrounds'],'auto'),
            ('moderation',spec['moderations'],'auto'),('complexity',spec['complexities'],'default')]:
        value=payload.get(field,default)
        if field=='size' and value=='custom' and spec.get('custom_sizes'):
            width=integer('width',1024,16,3840);height=integer('height',1024,16,3840)
            if width%16 or height%16 or max(width,height)>3*min(width,height) or not 655360<=width*height<=8294400:
                raise ImageError('自定义尺寸边长须为 16 的倍数、比例不超过 3:1、总像素在 655360–8294400 之间。')
            value=f'{width}x{height}'
        elif value not in values: raise ImageError(f'{field} 不受当前模型支持。')
        if value!='default': result[field]=value
    fmt=result['output_format']
    partial=integer('partial_images',0,0,3)
    if result['background']=='transparent' and fmt not in ('png','webp'):
        raise ImageError('透明背景请选择 PNG 或 WebP。')
    if fmt in ('svg','gif') and partial: raise ImageError('SVG / GIF 不支持生成过程预览。')
    if fmt=='svg' and result['n']!=1: raise ImageError('SVG 每次仅生成一张。')
    if fmt=='gif':
        if result['size']!='auto': raise ImageError('GIF 请使用自动尺寸，以满足动画总像素限制。')
        result['frame_count']=integer('frame_count',9,2,16)
        result['frame_duration_ms']=integer('frame_duration_ms',200,20,2000)
    if fmt in ('webp','jpeg'): result['output_compression']=integer('output_compression',100,0,100)
    if partial: result.update(partial_images=partial,stream=True)
    return result


def validate_output(raw, fmt):
    if len(raw)>50*1024*1024: raise ImageError('生成文件过大。')
    if fmt=='svg':
        from lxml import etree
        parser=etree.XMLParser(resolve_entities=False,no_network=True,load_dtd=False)
        tree=etree.fromstring(raw,parser)
        if tree.getroottree().docinfo.doctype or etree.QName(tree).localname!='svg': raise ImageError('SVG 格式无效。')
        allowed={'svg','g','path','rect','circle','ellipse','line','polyline','polygon','text','tspan','defs','linearGradient','radialGradient','stop','clipPath','mask','title','desc','use'}
        for element in tree.iter():
            if not isinstance(element.tag,str) or etree.QName(element).localname not in allowed: raise ImageError('SVG 包含不支持的内容。')
            for key,value in element.attrib.items():
                name=etree.QName(key).localname.lower()
                if name.startswith('on') or name=='style' or (name=='href' and not value.startswith('#')) or ('url(' in value.lower() and not value.lower().startswith('url(#')):
                    raise ImageError('SVG 包含不安全的外部引用。')
        return
    if fmt=='gif':
        with Image.open(io.BytesIO(raw)) as im:
            if im.format!='GIF' or im.n_frames>16 or im.width*im.height>16777216: raise ImageError('动画格式无效。')
            for index in range(im.n_frames): im.seek(index); im.load()
    else:
        validate_image(raw,50*1024*1024)
        with Image.open(io.BytesIO(raw)) as im:
            if im.format.lower()!=fmt: raise ImageError('返回格式与请求不一致。')


class OpenAIProvider:
    def __init__(self, config):
        self.config=config
        self.on_call=lambda: None

    def client(self):
        if not self.config.valid_proxy(): raise ImageError('图片服务转接配置无效，请联系管理员。')
        return httpx.Client(timeout=httpx.Timeout(self.config.timeout,connect=15),
                            proxy=self.config.proxy_url or None, trust_env=False, follow_redirects=False)

    def generate(self, params, refs, user_id, on_partial=None):
        if params.get("stream"):
            return self.stream_images(params,refs,user_id,on_partial)
        args=dict(params)
        args['safety_identifier']=hashlib.sha256(('portal-images:'+str(user_id)).encode()).hexdigest()
        # Only explicit 429 rejection is retried; timeouts/5xx may already have incurred cost.
        for attempt in range(3):
            with ExitStack() as stack:
                client=stack.enter_context(self.client())
                headers={'Authorization':'Bearer '+self.config.key}
                self.on_call()
                if refs:
                    files=[('image[]',(p.name,stack.enter_context(p.open('rb')),'image/png')) for p in refs]
                    response=client.post('https://api.openai.com/v1/images/edits',headers=headers,data=args,files=files)
                else:
                    response=client.post('https://api.openai.com/v1/images/generations',headers=headers,json=args)
                if response.status_code==429 and attempt<2:
                    time.sleep(2**attempt); continue
                if response.status_code != 200:
                    messages={400:'图片要求或参考图未被接受，请修改后重试。',401:'服务凭据无效，请联系管理员。',403:'当前账号、模型或服务地区不可用，请联系管理员。',429:'模型调用额度或频率受限，请稍后重试。'}
                    raise ImageError(messages.get(response.status_code,'图片服务暂时失败；请稍后手动重试。'))
                result=response.json()
                data=result.get('data',[])
                if len(data)!=params['n']:
                    raise ImageError('返回图片数量不完整，请联系管理员核查调用记录。')
                images=[]
                for item in data:
                    raw=base64.b64decode(item['b64_json'],validate=True)
                    validate_output(raw,params.get('output_format','png'))
                    images.append(raw)
                return images,result.get('usage') or {}


    def stream_images(self, params, refs, user_id, on_partial):
        images=[]; total={'input_tokens':0,'output_tokens':0,'total_tokens':0,'input_tokens_details':{'text_tokens':0,'image_tokens':0}}
        for image_index in range(params['n']):
            args=dict(params,n=1)
            args['safety_identifier']=hashlib.sha256(('portal-images:'+str(user_id)).encode()).hexdigest()
            with ExitStack() as stack:
                client=stack.enter_context(self.client())
                kwargs={'headers':{'Authorization':'Bearer '+self.config.key}}
                endpoint='generations'
                if refs:
                    endpoint='edits'; kwargs['data']={k:('true' if v is True else str(v)) for k,v in args.items()}
                    kwargs['files']=[('image[]',(p.name,stack.enter_context(p.open('rb')),'image/png')) for p in refs]
                else: kwargs['json']=args
                self.on_call()
                response=stack.enter_context(client.stream('POST','https://api.openai.com/v1/images/'+endpoint,**kwargs))
                if response.status_code!=200: raise ImageError('流式生成请求失败，请检查模型权限或稍后重试。')
                completed=False;started=time.monotonic()
                for line in response.iter_lines():
                    if time.monotonic()-started>self.config.timeout: raise ImageError('生成过程超时，请核查后手动重试。')
                    if len(line)>75*1024*1024: raise ImageError('生成数据超过上限。')
                    if not line.startswith('data:'): continue
                    payload=line[5:].strip()
                    if payload=='[DONE]': continue
                    event=json.loads(payload);kind=event.get('type','')
                    if kind.endswith('.partial_image'):
                        raw=base64.b64decode(event['b64_json'],validate=True)
                        validate_output(raw,params['output_format'])
                        if on_partial: on_partial(image_index,raw,params['output_format'])
                    elif kind.endswith('.completed'):
                        raw=base64.b64decode(event['b64_json'],validate=True);validate_output(raw,params['output_format'])
                        images.append(raw);completed=True
                        usage=event.get('usage') or {}
                        if not usage: total={}
                        if total:
                            for key in ('input_tokens','output_tokens','total_tokens'): total[key]+=usage.get(key,0)
                            for key in ('text_tokens','image_tokens'): total['input_tokens_details'][key]+=(usage.get('input_tokens_details') or {}).get(key,0)
                    elif kind=='error' or kind.endswith('.error'): raise ImageError('生成过程被服务中止，请修改要求或稍后重试。')
                if not completed: raise ImageError('生成连接中断，未收到最终图片。')
        return images,total


def estimate_cost(usage):
    # Direct Images API GPT-Image-2.5 rates; estimate, never an invoice.
    details=usage.get('input_tokens_details') or {}
    if not all(k in details for k in ('text_tokens','image_tokens')) or 'output_tokens' not in usage:
        return None
    return (details['text_tokens']*5 + details['image_tokens']*8 + usage['output_tokens']*30)/1_000_000


def process(store, provider, row):
    outputs=[]
    try:
        directory=store.directory(row['id'])
        if isinstance(provider,OpenAIProvider): provider.on_call=lambda: store.count_call(row['id'])
        params=json.loads(row['params'])
        args=(params,[directory/name for name in json.loads(row['refs'])],row['user_id'])
        if params.get('stream'):
            images,usage=provider.generate(*args,on_partial=lambda index,raw,fmt: store.preview(row['id'],index,raw,fmt))
        else:
            images,usage=provider.generate(*args)
        for i,content in enumerate(images):
            name=f"output-{i}.{params.get('output_format','png')}"; path=directory/name
            path.write_bytes(content); outputs.append(name)
        store.finish(row['id'],outputs=outputs,usage=usage,estimate=estimate_cost(usage) if params['model'].startswith(('gpt-image-2.5-','gpt-image-2.6-')) and params.get('output_format')!='svg' else None)
    except Exception as exc:
        for name in outputs:
            (store.directory(row['id'])/name).unlink(missing_ok=True)
        error=str(exc) if isinstance(exc,ImageError) else '调用超时或结果保存失败，未确认的调用不会自动重发；请联系管理员后重试。'
        store.finish(row['id'],error=error)
