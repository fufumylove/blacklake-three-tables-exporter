import io,json,sqlite3,tempfile,unittest
from pathlib import Path
from werkzeug.security import generate_password_hash
from PIL import Image
from server import create_app
class SelectionTest(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);db=sqlite3.connect(self.root/'auth.db');db.execute("CREATE TABLE users(id INTEGER,username TEXT,password_hash TEXT,is_active INTEGER,account_type TEXT,expires_at REAL,role TEXT DEFAULT 'user',display_name TEXT DEFAULT '')");db.execute('INSERT INTO users(id,username,password_hash,is_active,account_type,expires_at) VALUES(1,?,?,?,?,NULL)',('tester',generate_password_hash('test-password'),1,'internal'));db.commit();db.close()
  self.app=create_app(dict(TESTING=True,SECRET_KEY='test-only',DATA_DIR=str(self.root/'data'),AUTH_DB=str(self.root/'auth.db'),SESSION_COOKIE_SECURE=False));self.c=self.app.test_client();self.c.get('/selection/login')
  with self.c.session_transaction(path='/selection/') as s:self.csrf=s['csrf']
 def tearDown(self):self.tmp.cleanup()
 def login(self):
  r=self.c.post('/selection/login',data={'username':'tester','password':'test-password','csrf':self.csrf});self.assertEqual(r.status_code,302)
  self.csrf=self.c.get('/selection/api/catalog').json['csrf']
 def save(self,data,photos=None):
  payload={'data':json.dumps(data)}
  if photos:payload['photos']=photos
  return self.c.post('/selection/api/products',data=payload,headers={'X-CSRF-Token':self.csrf})
 def test_auth_csrf_and_revocation(self):
  self.assertEqual(self.c.get('/selection/api/catalog').status_code,401);self.assertEqual(self.c.get('/selection/static/style.css').status_code,200)
  self.assertEqual(self.c.get('/favicon.ico').status_code,404)
  self.login();self.assertEqual(self.c.post('/selection/api/series',json={'name_zh':'x'}).status_code,403)
  db=sqlite3.connect(self.root/'auth.db');db.execute('UPDATE users SET is_active=0');db.commit();db.close();self.assertEqual(self.c.get('/selection/api/catalog').status_code,401)
 def test_persistence_uniqueness_conflict_and_series(self):
  self.login();self.assertEqual(self.c.post('/selection/api/series',json={'name_zh':'1180ml杯子系列','name_en':'1180ml tumblers'},headers={'X-CSRF-Token':self.csrf}).status_code,200)
  self.assertEqual(self.save({'keycode':'ABC','name_zh':'杯子','name_en':'Tumbler','series_id':'1'}).status_code,200)
  self.assertEqual(self.save({'keycode':'abc'}).status_code,400)
  p=self.c.get('/selection/api/catalog').json['products'][0];self.assertEqual(p['name_en'],'Tumbler');self.assertEqual(self.save({**p,'color_zh':'绿'}).status_code,200);self.assertEqual(self.save(p).status_code,409)
  self.assertEqual(self.save({'keycode':'x','series_id':'999'}).status_code,400)
 def test_upload_and_order_validation(self):
  self.login();pic=io.BytesIO();Image.new('RGB',(20,20),'green').save(pic,format='PNG');pic.seek(0)
  self.assertEqual(self.save({'keycode':'IMG','photo_order':['new:0']},[(pic,'front.png')]).status_code,200)
  p=self.c.get('/selection/api/catalog').json['products'][0];self.assertEqual(len(p['photos']),1);self.assertEqual(self.c.get('/selection/photos/'+p['photos'][0]['name']).status_code,200)
  self.assertEqual(self.save({'keycode':'BAD'},[(io.BytesIO(b'not-an-image'),'fake.png')]).status_code,400)
  self.assertEqual(self.save({**p,'photos':[{'name':'../escape.jpg'}]}).status_code,400)
  self.assertEqual(len(self.c.get('/selection/api/catalog').json['products']),1)
  other=self.app.test_client();self.assertEqual(other.get('/selection/photos/'+p['photos'][0]['name']).status_code,302)
 def test_optional_keycodes_and_description(self):
  self.login()
  for color in ('green','pink'):
   self.assertEqual(self.save({'keycode':'  ','color_en':color,'description_zh':'通勤杯','description_en':'Commuter cup'}).status_code,200)
  products=self.c.get('/selection/api/catalog').json['products'];self.assertEqual(len(products),2)
  self.assertEqual({p['keycode'] for p in products},{''});self.assertEqual(len({p['id'] for p in products}),2)
  for p in products:self.assertEqual(p['description_en'],'Commuter cup')
  self.assertEqual(self.save({**products[0],'keycode':'ABC'}).status_code,200)
  self.assertEqual(self.save({**products[1],'keycode':'abc'}).status_code,400)
  fresh=self.c.get('/selection/api/catalog').json['products'];numbered=next(p for p in fresh if p['keycode'])
  self.assertEqual(self.save({**numbered,'keycode':''}).status_code,200)
  self.assertEqual({p['keycode'] for p in self.c.get('/selection/api/catalog').json['products']},{''})
 def test_existing_store_migration_preserves_records(self):
  from store import initialize
  path=self.root/'legacy.db';db=sqlite3.connect(path)
  db.execute('CREATE TABLE products(id TEXT PRIMARY KEY,keycode TEXT UNIQUE COLLATE NOCASE NOT NULL,data TEXT NOT NULL,version INTEGER NOT NULL,updated REAL NOT NULL)')
  db.execute('INSERT INTO products VALUES(?,?,?,?,?)',('a'*32,'OLD-1','{"photos":[]}',7,123.0));db.commit();db.close()
  initialize(path);initialize(path)
  db=sqlite3.connect(path);self.assertEqual(db.execute('SELECT * FROM products').fetchone(),('a'*32,'OLD-1','{"photos":[]}',7,123.0))
  db.execute('INSERT INTO products VALUES(?,?,?,?,?)',('b'*32,None,'{}',1,124));db.execute('INSERT INTO products VALUES(?,?,?,?,?)',('c'*32,None,'{}',1,124));db.commit();db.close()
 def admin(self,role='admin'):
  with sqlite3.connect(self.root/'auth.db') as db:db.execute('UPDATE users SET role=?',(role,))
 def test_history_permission_actor_and_changes(self):
  self.assertEqual(self.c.get('/selection/api/history').status_code,401)
  self.login();self.assertEqual(self.c.get('/selection/api/history').status_code,403)
  self.assertNotIn('id="openHistory"',self.c.get('/selection/').text)
  self.save({'keycode':'H','color_zh':'绿色','actor_id':999,'actor_name':'fake'})
  p=self.c.get('/selection/api/catalog').json['products'][0]
  self.assertEqual(self.save({**p,'color_zh':'蓝色'}).status_code,200)
  self.admin();result=self.c.get('/selection/api/history?product_id='+p['id']).json
  self.assertEqual(result['creator']['actor_name'],'tester');self.assertEqual(len(result['records']),2)
  record=result['records'][0];self.assertEqual(record['actor_name'],'tester');self.assertEqual(record['changes']['color_zh'],{'before':'绿色','after':'蓝色'})
  self.assertNotIn('history',self.c.get('/selection/api/catalog').json['products'][0])
  self.assertIn('id="openHistory"',self.c.get('/selection/').text)
  self.assertEqual(self.save(p).status_code,409);self.assertEqual(len(self.c.get('/selection/api/history').json['records']),2)
  self.admin('user');self.assertEqual(self.c.get('/selection/api/history?product_id='+p['id']).status_code,403)
 def test_audit_is_atomic_and_append_only(self):
  from unittest.mock import patch
  self.login()
  with patch('server.append_event',side_effect=RuntimeError('audit unavailable')):
   with self.assertRaises(RuntimeError):self.save({'name_zh':'must rollback'})
  self.assertEqual(self.c.get('/selection/api/catalog').json['products'],[])
  self.save({'name_zh':'recorded'})
  with sqlite3.connect(self.root/'data/catalog.db') as db:
   with self.assertRaises(sqlite3.IntegrityError):db.execute('DELETE FROM operation_history')
   with self.assertRaises(sqlite3.IntegrityError):db.execute("UPDATE operation_history SET actor_name='fake'")
 def test_copy_source_and_invalid_source_rollback(self):
  self.login();self.save({'name_zh':'来源','features_zh':'大容量'})
  source=self.c.get('/selection/api/catalog').json['products'][0]
  origins=[{'kind':'duplicate','id':source['id'],'version':source['version'],'fields':['features_zh']}]
  self.assertEqual(self.save({'name_zh':'副本','sources':origins}).status_code,200)
  self.admin();record=self.c.get('/selection/api/history').json['records'][0]
  self.assertEqual(record['sources'][0]['name'],'来源');self.assertEqual(record['sources'][0]['version'],1)
  origins[0]['version']=99
  self.assertEqual(self.save({'sources':origins}).status_code,400)
  self.assertEqual(len(self.c.get('/selection/api/history').json['records']),2)
 def test_history_pagination_series_and_legacy_creator(self):
  self.login();self.admin()
  for n in range(32):self.save({'name_zh':str(n)})
  first=self.c.get('/selection/api/history').json;self.assertEqual(len(first['records']),30)
  second=self.c.get('/selection/api/history?before='+str(first['next_before'])).json
  self.assertEqual(len(second['records']),2);self.assertFalse({x['id'] for x in first['records']}&{x['id'] for x in second['records']})
  self.c.post('/selection/api/series',json={'name_zh':'系列'},headers={'X-CSRF-Token':self.csrf})
  self.assertEqual(self.c.get('/selection/api/history').json['records'][0]['entity'],'series')
  self.assertEqual(self.c.get('/selection/api/history?before=bad').status_code,400)
  with sqlite3.connect(self.root/'data/catalog.db') as db:db.execute('INSERT INTO products VALUES(?,?,?,?,?)',('f'*32,'LEGACY','{}',1,1))
  self.assertIsNone(self.c.get('/selection/api/history?product_id='+'f'*32).json['creator'])
if __name__=='__main__':unittest.main()
