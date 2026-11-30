"""Verified capability allowlist; deployment explicitly enables account-accessible models."""
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

MODELS = {}
for version in ('2.6', '2.5'):
    for family, label in [('sunburst', '精细编辑'), ('flare', '快速生成')]:
        key=f'gpt-image-{version}-{family}'
        MODELS[key]=dict(id=key, name=key,
            sizes=['auto','1024x1024','1536x1024','1024x1536','2560x1440','2048x2048','2048x1152','3840x2160','2160x3840'],
            qualities=['auto','low','medium','high','xhigh','max'], max_images=10,max_references=16,
            custom_sizes=True, complexities=['default','low','medium','high'] if version=='2.6' else ['default'],
            formats=['png','jpeg','webp','svg','gif'] if version=='2.6' else ['png','jpeg','webp'],
            backgrounds=['auto','opaque','transparent'],moderations=['auto','low'],partials=[0,1,2,3])
for family in ('flare','sunburst'):
    source=MODELS[f'gpt-image-2.5-{family}']
    key=f'gpt-image-2.5-{family}-2026-09-08'
    MODELS[key]={**source,'id':key,'name':key}
for key in ('gpt-image-2','gpt-image-2-2026-04-21','gpt-image-1.5','gpt-image-1-mini','chatgpt-image-latest'):
    newer=key.startswith('gpt-image-2')
    MODELS[key]={**MODELS['gpt-image-2.5-flare'],'id':key,'name':key,
        'sizes':MODELS['gpt-image-2.5-flare']['sizes'] if newer else ['auto','1024x1024','1024x1536','1536x1024'],
        'qualities':['auto','low','medium','high'],'custom_sizes':newer}
TEMPLATES = {
    '应用界面设计': '设计一张精致的应用界面效果图，信息层级清晰，字体易读，配色协调。应用用途和内容：',
    '真实风景摄影': '生成写实风景摄影，真实自然光，丰富而自然的层次与细节。地点、季节和时段：',
    '信息图': '设计一张信息图，层级明确，图标统一，准确呈现以下数据与文字：',
    '人物头像': '为一位成年人物制作专业头像，自然表情，柔和光线，简洁背景。人物特征：',
    '产品白底图': '以参考产品为主体制作商业白底图，纯白背景、柔和棚拍光线，尽可能保持产品颜色、外形、材质、比例及细节。',
    '产品场景图': '将参考产品自然融入真实生活使用场景，商业摄影，合理比例和接触阴影，尽可能保留产品结构及细节。场景：',
    '模特展示图': '生成成年模特实际使用参考产品的商业摄影，姿态自然、比例合理，尽可能保留产品颜色、形状、材质和细节。具体要求：',
    '产品背景替换': '仅替换参考图片背景，尽可能保持产品本体、标识、颜色、外形及材质不变。新背景：',
}

@dataclass
class Config:
    enabled: bool = False
    key: str = field(default='', repr=False)
    proxy_url: str = ''
    models: tuple = ()
    daily: int = 20
    monthly: int = 200
    concurrency: int = 2
    timeout: int = 300
    max_bytes: int = 10 * 1024 * 1024

    @classmethod
    def from_env(cls):
        if os.getenv('PORTAL_TEST_ISOLATION_ROOT'):
            return cls()
        def number(name, default):
            try: return int(os.getenv(name,str(default)))
            except ValueError: return default
        key=os.getenv('AI_IMAGES_API_KEY', '').strip()
        key_file=os.getenv('AI_IMAGES_API_KEY_FILE', '').strip()
        if not key and key_file:
            try:
                path=Path(key_file)
                if path.stat().st_mode & 0o077: raise ValueError('private key file required')
                with path.open(encoding='utf-8-sig') as stream: key=stream.read(4097).strip()
            except (OSError, ValueError): key=''
        if len(key)>4096 or any(c.isspace() for c in key): key=''
        return cls(enabled=os.getenv('AI_IMAGES_ENABLED', '').lower() in ('true', '1'),
                   key=key,
                   proxy_url=os.getenv('AI_IMAGES_PROXY_URL', '').strip(),
                   models=tuple(x.strip() for x in os.getenv('AI_IMAGES_MODELS', '').split(',') if x.strip() in MODELS),
                   daily=max(0, number('AI_IMAGES_DAILY_LIMIT',20)),
                   monthly=max(0, number('AI_IMAGES_MONTHLY_LIMIT',200)),
                   concurrency=max(1, min(4, number('AI_IMAGES_CONCURRENCY',2))),
                   timeout=max(30, min(600, number('AI_IMAGES_TIMEOUT',300))))

    @property
    def ready(self):
        return bool(self.enabled and self.key and self.models and self.valid_proxy())

    def valid_proxy(self):
        if not self.proxy_url: return True
        match=re.fullmatch(r'http://127\.0\.0\.1:([1-9][0-9]{0,4})', self.proxy_url)
        return bool(match and int(match[1])<=65535)
