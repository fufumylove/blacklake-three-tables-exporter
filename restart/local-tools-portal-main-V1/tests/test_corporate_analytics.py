from __future__ import annotations

import csv
import io
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from flask import Flask, g

from portal_tools.site_analytics.corporate import COLLECT_PATH, canonical_page, register_corporate_analytics
from portal_tools.site_analytics.corporate_store import TZ, date_range, initialize, record, report


class CorporateAnalyticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / 'corporate.db'
        initialize(self.db)
        self.now = datetime(2026, 10, 15, 12, tzinfo=TZ).timestamp()
        self.app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / 'templates'))
        self.admin = False
        @self.app.before_request
        def actor():
            g.auth_user = {'role': 'admin'} if self.admin else None
        register_corporate_analytics(self.app, db_path=self.db, secret='test-only-secret',
            admin_path='/test-admin', is_admin=lambda user: bool(user and user['role']=='admin'))
        self.client = self.app.test_client()
        self.headers = {'Origin':'https://orientgrow.com','User-Agent':'Mozilla/5.0 Chrome/140.0 Safari/537.36',
                        'Sec-Fetch-Site':'same-origin'}

    def event(self, **kw):
        return dict(event_id=str(uuid4()), path='/zh/', language='zh', product='', visitor='anonymous',
                    device='电脑', source='直接访问 / 来源未提供', **kw)

    def collect(self, body=None, **kw):
        return self.client.post(COLLECT_PATH, base_url=kw.pop('base_url','https://orientgrow.com'),
            json=body if body is not None else {'path':'/zh/', 'event_id':str(uuid4()),'referrer':'', 'consent':'statistics-v1'},
            headers=kw.pop('headers',self.headers), **kw)

    def test_collector_normalizes_pages_ignores_private_fields_and_deduplicates(self):
        body={'path':'/zh/products/bag-stripe/', 'event_id':str(uuid4()),
              'referrer':'https://example.org/private?email=secret@example.org', 'consent':'statistics-v1'}
        with patch('portal_tools.site_analytics.corporate.time.time',return_value=self.now):
            self.assertEqual(self.collect(body).status_code,204)
            self.assertEqual(self.collect(body).status_code,204)
        data=report(self.db,datetime.fromtimestamp(self.now,TZ).date(),datetime.fromtimestamp(self.now,TZ).date(),now=self.now)
        self.assertEqual((data['views'],data['visitor_days'],data['product_views']),(1,1,1))
        self.assertEqual(data['sources'][0]['name'],'example.org')
        with sqlite3.connect(self.db) as db:
            raw=str(db.execute('SELECT * FROM views').fetchall())
        self.assertNotIn('secret@example.org',raw)
        self.assertNotIn('127.0.0.1',raw)
        self.assertNotIn('Mozilla',raw)

    def test_fail_closed_ingestion(self):
        for headers in [{}, {**self.headers,'Origin':'https://evil.example'},
                        {**self.headers,'Sec-Fetch-Site':'cross-site'}]:
            self.assertEqual(self.collect(headers=headers).status_code,403)
        self.assertEqual(self.collect(base_url='https://wrong.example').status_code,403)
        for path in ['/tools/','/zh/products/missing/','/zh/?q=secret','/static/a.js','/en/about/anything/']:
            self.assertEqual(self.collect({'path':path,'event_id':str(uuid4()),'referrer':'', 'consent':'statistics-v1'}).status_code,400)
        self.assertEqual(self.collect({'path':'/zh/','event_id':str(uuid4()),'referrer':'','price':123, 'consent':'statistics-v1'}).status_code,400)
        self.assertEqual(self.client.post(COLLECT_PATH,base_url='https://orientgrow.com',headers=self.headers,
            data='x'*2049,content_type='application/json').status_code,413)
        self.assertEqual(self.client.post(COLLECT_PATH,base_url='https://orientgrow.com',headers=self.headers,
            data='x',content_type='text/plain').status_code,415)
        self.assertEqual(self.client.get(COLLECT_PATH).status_code,405)

    def test_bot_and_privacy_signals_do_not_count(self):
        for header in [{'User-Agent':'Googlebot'}, {'DNT':'1'}, {'Sec-GPC':'1'}]:
            self.assertEqual(self.collect(headers={**self.headers,**header}).status_code,204)
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM views').fetchone()[0],0)

    def test_daily_uniques_and_date_boundaries(self):
        today=datetime.fromtimestamp(self.now,TZ).date()
        before=datetime.combine(today,datetime.min.time(),TZ).timestamp()-1
        for timestamp in [before,before,self.now,self.now,self.now+86400]:
            record(self.db,self.event(),now=timestamp)
        data=report(self.db,today-timedelta(days=2),today,now=self.now)
        self.assertEqual((data['views'],data['visitor_days']),(4,2))
        self.assertEqual([r['views'] for r in data['daily']],[None,2,2])
        self.assertEqual([r['visitors'] for r in data['daily']],[None,1,1])
        self.assertEqual(sum(r['views'] for r in data['devices']),data['views'])
        yesterday=report(self.db,today-timedelta(days=1),today-timedelta(days=1),now=self.now)
        self.assertEqual(yesterday['views'],2)

    def test_throttle_is_persistent_and_duplicate_does_not_consume_quota(self):
        event=self.event()
        self.assertEqual(record(self.db,event,now=self.now),'recorded')
        self.assertEqual(record(self.db,event,now=self.now),'duplicate')
        for _ in range(59): self.assertEqual(record(self.db,self.event(),now=self.now),'recorded')
        self.assertEqual(record(self.db,self.event(),now=self.now),'limited')
        self.assertEqual(record(self.db,self.event(),now=self.now+61),'recorded')

    def test_report_and_csv_require_administrator_and_match_scope(self):
        self.assertEqual(self.client.get('/test-admin/website').status_code,403)
        self.assertEqual(self.client.get('/test-admin/website?format=csv').status_code,403)
        self.admin=True
        record(self.db,self.event(),now=self.now)
        with patch('portal_tools.site_analytics.corporate_store.time.time',return_value=self.now), patch('portal_tools.site_analytics.corporate.date_range',side_effect=lambda args: date_range(args,today=datetime.fromtimestamp(self.now,TZ).date())):
            response=self.client.get('/test-admin/website?start=2026-10-15&end=2026-10-15&format=csv')
        self.assertEqual(response.status_code,200)
        rows=list(csv.reader(io.StringIO(response.data.decode('utf-8-sig'))))
        self.assertEqual(rows[1][:3],['2026-10-15','1','1'])
        self.assertIn('no-store',response.headers['Cache-Control'])
        self.assertEqual(self.client.get('/test-admin/website?start=bad&format=csv').status_code,400)

    def test_missing_store_is_unavailable_and_retention_is_bounded(self):
        today=datetime.fromtimestamp(self.now,TZ).date()
        missing=Path(self.tmp.name)/'absent.db'
        self.assertFalse(report(missing,today,today)['available'])
        self.assertFalse(missing.exists())
        empty=report(self.db,today,today,now=self.now)
        self.assertTrue(empty['available'])
        self.assertFalse(empty['has_coverage'])
        self.assertIsNone(empty['daily'][0]['views'])
        record(self.db,self.event(),now=self.now-367*86400)
        record(self.db,self.event(),now=self.now)
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM views').fetchone()[0],1)

    def test_allowed_pages_and_dates(self):
        self.assertEqual(canonical_page('/'),('/zh/','zh',''))
        self.assertEqual(canonical_page('/en'),('/en/','en',''))
        today=datetime.fromtimestamp(self.now,TZ).date()
        self.assertEqual((date_range({'days':'7'},today=today)[1]-date_range({'days':'7'},today=today)[0]).days,6)
        for args in [{'days':'0'},{'start':'2027-01-01','end':'2027-01-02'},{'start':'2026-01-02','end':'2026-01-01'}]:
            with self.assertRaises(ValueError): date_range(args,today=today)

    def test_consent_required_and_invalid_inputs_leave_database_unchanged(self):
        for consent in [None, '', 'declined', 'statistics-v0']:
            body = {'path':'/zh/', 'event_id':str(uuid4()), 'referrer':''}
            if consent is not None: body['consent'] = consent
            self.assertEqual(self.collect(body).status_code, 204)
        for change in [{'source_tag':'private@example.org'}, {'source_tag':[]},
                       {'referrer':'https://example.org/\nsecret'}, {'referrer':'https://[invalid'}]:
            body = {'path':'/zh/', 'event_id':str(uuid4()), 'referrer':'', 'consent':'statistics-v1', **change}
            self.assertEqual(self.collect(body).status_code, 400)
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM views').fetchone()[0], 0)

    def test_attribution_context_and_source_export(self):
        from portal_tools.site_analytics.corporate_context import attribution, device_details
        self.assertEqual(attribution('www.baidu.com')['source_label'], '百度')
        self.assertEqual(attribution('baidu.com.evil.example')['channel'], '其他网站')
        self.assertEqual(attribution('google.com', 'wechat')['source_method'], '分享链接标记')
        self.assertEqual(attribution('直接访问 / 来源未提供')['channel'], '来源未提供')
        self.assertEqual(device_details('Mozilla iPhone Safari/1')['device_name'], 'iPhone')
        self.assertEqual(device_details('Windows Chrome/1 Edg/2')['browser'], 'Edge')
        self.assertEqual(device_details('Android Chrome/1 MicroMessenger/2')['browser'], '微信内置浏览器')
        body = {'path':'/en/', 'event_id':str(uuid4()), 'referrer':'https://www.baidu.com/q?secret=1',
                'consent':'statistics-v1', 'source_tag':'wechat'}
        with patch('portal_tools.site_analytics.corporate.time.time', return_value=self.now), patch(
            'portal_tools.site_analytics.corporate.locate_ip', return_value=dict(country='CN',region='Zhejiang',city='Ningbo',geo_status='matched')):
            self.assertEqual(self.collect(body).status_code, 204)
        today = datetime.fromtimestamp(self.now,TZ).date()
        result = report(self.db,today,today,now=self.now)
        self.assertEqual((result['detail_views'], result['geo_views']), (1,1))
        self.assertEqual(result['channels'], [dict(name='社交分享',views=1)])
        self.assertEqual(result['sources'][0]['name'], '微信')
        self.assertEqual(result['recent'][0]['location'], '中国 / Zhejiang / Ningbo')
        self.assertEqual(result['recent'][0]['browser'], 'Chrome')
        self.assertEqual(result['browsers'][0]['views'], 1)
        self.admin = True
        result = self.client.get('/test-admin/website?start=2026-10-15&end=2026-10-15&format=csv&report=sources')
        rows = list(csv.reader(io.StringIO(result.data.decode('utf-8-sig'))))
        self.assertEqual(rows[1], ['社交分享','微信','www.baidu.com','分享链接标记','1','100.0%'])
        with sqlite3.connect(self.db) as db:
            raw = str(db.execute('SELECT * FROM views').fetchall()) + str(db.execute('SELECT * FROM view_context').fetchall())
        for value in ['secret=1','Mozilla/5.0','127.0.0.1']: self.assertNotIn(value, raw)

    def test_legacy_migration_preserves_history_and_marks_uncollected(self):
        old = Path(self.tmp.name)/'old.db'
        with sqlite3.connect(old) as db:
            db.execute('CREATE TABLE views(event_id TEXT PRIMARY KEY, created_at REAL, day TEXT, path TEXT, language TEXT, product TEXT, visitor TEXT, device TEXT, source TEXT)')
            db.execute('INSERT INTO views VALUES (?,?,?,?,?,?,?,?,?)', ('old',self.now,'2026-10-15','/zh/','zh','','v','手机','站内入口'))
        initialize(old)
        initialize(old)
        with sqlite3.connect(old) as db:
            self.assertEqual(len(db.execute('PRAGMA table_info(views)').fetchall()), 9)
        result = report(old,datetime(2026,10,15).date(),datetime(2026,10,15).date(),now=self.now)
        self.assertEqual(result['views'], 1)
        self.assertEqual(result['detail_views'], 0)
        self.assertEqual(result['recent'][0]['location'], '未采集（旧记录）')
        self.assertEqual(result['recent'][0]['source_label'], '官网内跳转')

    def test_real_portal_auth_guard_and_mounted_report(self):
        import app as portal
        initialize(portal.CORPORATE_ANALYTICS_DB_PATH)
        client=portal.app.test_client()
        route=portal.ADMIN_CONSOLE_PATH+'/website'
        with patch.object(portal,'_auth_setup_required',return_value=False), patch.object(portal,'_load_request_user',return_value=None):
            self.assertEqual(client.get(route).status_code,302)
            self.assertEqual(client.get(route+'?format=csv').status_code,302)
            # Collector is public but still enforces its own origin validation.
            self.assertEqual(client.post(COLLECT_PATH,json={}).status_code,403)
            self.assertEqual(client.post(COLLECT_PATH,base_url='https://orientgrow.com',headers=self.headers,
                json={'path':'/zh/','event_id':str(uuid4()),'referrer':'', 'consent':'statistics-v1'}).status_code,204)
        with patch.object(portal,'_auth_setup_required',return_value=False), patch.object(portal,'_load_request_user',return_value={'id':9999,'username':'analytics-test','role':'user'}):
            self.assertEqual(client.get(route).status_code,302)
            self.assertEqual(client.get(route+'?format=csv').status_code,302)
        with patch.object(portal,'_auth_setup_required',return_value=False), patch.object(portal,'_load_request_user',return_value={'id':9999,'username':'analytics-test','role':'admin'}):
            result=client.get(route,base_url='https://orientgrow.com')
            self.assertEqual(result.status_code,200)
            self.assertIn('官网数据',result.get_data(as_text=True))
            self.assertIn('href="//orientgrow.com/zh/"',result.get_data(as_text=True))
            self.assertNotIn('/tools/zh/',result.get_data(as_text=True))
            from portal_tools.path_mount import mounted_url
            self.assertEqual(mounted_url('//orientgrow.com/zh/', '/tools', 'https://orientgrow.com'), '//orientgrow.com/zh/')
            self.assertEqual(client.get(route+'?format=csv').status_code,200)


if __name__=='__main__': unittest.main()
