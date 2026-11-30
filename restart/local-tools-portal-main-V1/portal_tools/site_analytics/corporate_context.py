"""Bounded attribution, coarse devices and offline IP region lookup. No raw identifiers."""
from __future__ import annotations

import ipaddress
import sqlite3
from contextlib import closing
from pathlib import Path

SOURCE_TAGS = {
    'google': ('搜索引擎', 'Google'), 'baidu': ('搜索引擎', '百度'),
    'bing': ('搜索引擎', 'Bing'), 'wechat': ('社交分享', '微信'),
    'xiaohongshu': ('社交分享', '小红书'), 'douyin': ('社交分享', '抖音'),
    'facebook': ('社交分享', 'Facebook'), 'instagram': ('社交分享', 'Instagram'),
    'linkedin': ('社交分享', 'LinkedIn'), 'x': ('社交分享', 'X'),
    'email': ('邮件', '邮件'), 'newsletter': ('邮件', '邮件订阅'),
    'qr': ('二维码', '二维码'), 'catalog': ('产品目录', '产品目录'),
}
REFERRERS = {
    'google.com': ('搜索引擎', 'Google'), 'google.com.hk': ('搜索引擎', 'Google'),
    'baidu.com': ('搜索引擎', '百度'), 'bing.com': ('搜索引擎', 'Bing'),
    'sogou.com': ('搜索引擎', '搜狗'), 'so.com': ('搜索引擎', '360 搜索'),
    'duckduckgo.com': ('搜索引擎', 'DuckDuckGo'), 'yahoo.com': ('搜索引擎', 'Yahoo'),
    'weixin.qq.com': ('社交分享', '微信'), 'xiaohongshu.com': ('社交分享', '小红书'),
    'douyin.com': ('社交分享', '抖音'), 'facebook.com': ('社交分享', 'Facebook'),
    'instagram.com': ('社交分享', 'Instagram'), 'linkedin.com': ('社交分享', 'LinkedIn'),
    't.co': ('社交分享', 'X'), 'x.com': ('社交分享', 'X'),
}
COUNTRIES = {'CN':'中国', 'HK':'中国香港', 'MO':'中国澳门', 'TW':'中国台湾',
    'US':'美国', 'GB':'英国', 'DE':'德国', 'FR':'法国', 'JP':'日本', 'KR':'韩国',
    'SG':'新加坡', 'AU':'澳大利亚', 'CA':'加拿大', 'NL':'荷兰', 'IT':'意大利',
    'ES':'西班牙', 'IN':'印度', 'VN':'越南', 'KH':'柬埔寨', 'TH':'泰国',
    'MY':'马来西亚', 'ID':'印度尼西亚', 'RU':'俄罗斯', 'BR':'巴西', 'AE':'阿联酋'}


def attribution(source: str, tag: str = '') -> dict:
    if tag in SOURCE_TAGS:
        channel, label = SOURCE_TAGS[tag]
        method = '分享链接标记'
    elif source == '站内入口':
        channel, label, method = '站内入口', '官网内跳转', '浏览器来源域名'
    elif not source or source == '直接访问 / 来源未提供':
        channel, label, method = '来源未提供', '直接访问或来源隐藏', '浏览器未提供；无法进一步区分'
    else:
        channel, label = next((v for domain, v in REFERRERS.items()
            if source == domain or source.endswith('.' + domain)), ('其他网站', source))
        method = '浏览器来源域名'
    return dict(channel=channel, source_label=label, source_method=method)


def device_details(user_agent: str) -> dict:
    ua = user_agent.lower()
    os_name = next((name for marker, name in [('android','Android'), ('iphone','iOS'),
        ('ipad','iPadOS'), ('windows','Windows'), ('macintosh','macOS'), ('linux','Linux')]
        if marker in ua), '无法识别')
    browser = next((name for markers, name in [(['micromessenger'], '微信内置浏览器'),
        (['edg/', 'edgios/', 'edga/'], 'Edge'), (['opr/', 'opera'], 'Opera'),
        (['samsungbrowser/'], 'Samsung Internet'), (['firefox/', 'fxios/'], 'Firefox'),
        (['chrome/', 'crios/'], 'Chrome'), (['safari/'], 'Safari')]
        if any(marker in ua for marker in markers)), '无法识别')
    # Deliberately report device families, never guess precise hardware models.
    family = {'iOS':'iPhone', 'iPadOS':'iPad', 'macOS':'Mac', 'Windows':'Windows 设备',
              'Android':'Android 设备', 'Linux':'Linux 设备'}.get(os_name, '无法识别')
    return dict(browser=browser, os=os_name, device_name=family)


def locate_ip(database: Path, address: str) -> dict:
    empty = dict(country='', region='', city='', geo_status='unavailable')
    try:
        ip = ipaddress.ip_address(address)
        if not ip.is_global:
            return {**empty, 'geo_status':'non_public'}
        if not database.is_file():
            return empty
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
            row = db.execute('SELECT end, country, region, city FROM ranges WHERE family=? AND start<=? ORDER BY start DESC LIMIT 1',
                             (ip.version, ip.packed)).fetchone()
        if row and ip.packed <= row[0]:
            return dict(country=row[1], region=row[2], city=row[3], geo_status='matched')
        return {**empty, 'geo_status':'not_found'}
    except (ValueError, OSError, sqlite3.Error):
        return empty


def region_label(row: dict) -> str:
    status = row.get('geo_status', '')
    if not status:
        return '未采集（旧记录）'
    if status != 'matched':
        return {'non_public':'非公网地址', 'not_found':'地区未识别',
                'unavailable':'地区库暂不可用'}.get(status, '地区未识别')
    country = COUNTRIES.get(row['country'], row['country'])
    parts = [country, row.get('region', ''), row.get('city', '')]
    return ' / '.join(dict.fromkeys(p for p in parts if p)) or '地区未识别'
