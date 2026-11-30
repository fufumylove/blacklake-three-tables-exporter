import io
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from flask import Flask
from PIL import Image
from portal_tools.ai_images.config import Config
from portal_tools.ai_images.store import Store,ImageError
from portal_tools.ai_images.routes import create_blueprint
from portal_tools.ai_images.service import process,validate_image,OpenAIProvider,parameters,validate_output


class ImageTests(unittest.TestCase):
    def test_dedicated_credentials_and_loopback_proxy(self):
        with patch.dict('os.environ', {'OPENAI_API_KEY':'other-service', 'AI_IMAGES_ENABLED':'true',
                'AI_IMAGES_MODELS':'gpt-image-2.6-flare'},clear=True):
            self.assertFalse(Config.from_env().ready)
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'key';path.write_text('test-image-key');path.chmod(0o600)
            with patch.dict('os.environ', {'AI_IMAGES_API_KEY_FILE':str(path), 'AI_IMAGES_ENABLED':'true',
                    'AI_IMAGES_MODELS':'gpt-image-2.6-flare','AI_IMAGES_PROXY_URL':'http://127.0.0.1:18888'},clear=True):
                config=Config.from_env();self.assertTrue(config.ready)
                self.assertNotIn('test-image-key',repr(config))
                with patch('portal_tools.ai_images.service.httpx.Client') as client:
                    OpenAIProvider(config).client()
                    self.assertEqual(client.call_args.kwargs['proxy'],'http://127.0.0.1:18888')
                    self.assertFalse(client.call_args.kwargs['trust_env'])
                for proxy in ['http://example.com:80','http://127.0.0.1:65536','https://127.0.0.1:18888','http://' + 'user:pass' + '@127.0.0.1:18888']:
                    config.proxy_url=proxy;self.assertFalse(config.ready)
                    with self.assertRaises(ImageError): OpenAIProvider(config).client()
                path.chmod(0o644);self.assertFalse(Config.from_env().ready)

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.config=Config(enabled=True,key='test-only',models=('gpt-image-2.5-flare',),daily=2,monthly=3)
        self.store=Store(Path(self.temp.name),self.config);self.store.initialize()
        self.user={'id':1,'username':'甲','account_type':'internal','role':'user'}
        self.other={**self.user,'id':2,'username':'乙'}
        self.admin={**self.user,'id':3,'role':'admin'}
        self.active=self.user
        app=Flask(__name__,template_folder=str(Path(__file__).resolve().parents[1]/'templates'))
        app.secret_key='test-session'
        app.register_blueprint(create_blueprint(self.store,lambda:self.active,lambda:{},lambda:'csrf-test',lambda:[self.user,self.other,self.admin]))
        self.client=app.test_client()
        self.params=dict(model='gpt-image-2.5-flare',prompt='商品白底图',size='1024x1024',quality='low',n=1)
        out=io.BytesIO();Image.new('RGB',(8,8),'red').save(out,format='PNG');self.png=out.getvalue()

    def submit(self,key='abcdefghijklmnop',**extra):
        return self.client.post('/ai-images/api/tasks',data={**self.params,**extra},headers={'X-CSRF-Token':'csrf-test','Idempotency-Key':key})

    def completed(self):
        ident=self.submit().json['id'];row=self.store.claim()
        class Provider:
            def generate(_,params,refs,uid):return [self.png],{'input_tokens_details':{'text_tokens':10,'image_tokens':0},'output_tokens':20}
        process(self.store,Provider(),row)
        return ident

    def test_owner_admin_and_other_user_all_paths(self):
        ident=self.completed();self.active=self.other
        self.assertEqual(self.client.get('/ai-images/api/history?scope=all').json['items'],[])
        for path in [f'/api/tasks/{ident}',f'/files/{ident}/0',f'/files/{ident}/0?download=1']:
            self.assertEqual(self.client.get('/ai-images'+path).status_code,404)
        self.assertEqual(self.submit(source_id=ident).status_code,404)
        self.assertEqual(self.client.delete('/ai-images/api/tasks/'+ident,headers={'X-CSRF-Token':'csrf-test'}).status_code,404)
        self.active=self.admin
        self.assertEqual(len(self.client.get('/ai-images/api/history?scope=all').json['items']),1)
        response=self.client.get('/ai-images/files/'+ident+'/0');self.assertEqual(response.status_code,200);response.close()
        self.assertEqual(self.submit(source_id=ident).status_code,202)
        self.assertEqual(self.client.delete('/ai-images/api/tasks/'+ident,headers={'X-CSRF-Token':'csrf-test'}).status_code,404)

    def test_reference_history_preview_download_and_privacy(self):
        ident=self.submit(images=[(io.BytesIO(self.png),'one.png'),(io.BytesIO(self.png),'two.png')]).json['id']
        item=self.client.get('/ai-images/api/history').json['items'][0]
        self.assertEqual(len(item['references']),2)
        self.assertEqual(item['images'],[])
        url=item['references'][1]['url']
        for user in (self.user,self.admin):
            self.active=user
            for suffix in ('','&download=1'):
                response=self.client.get(url+suffix)
                self.assertEqual(response.status_code,200)
                self.assertEqual(response.mimetype,'image/png')
                self.assertEqual(response.data,validate_image(self.png,self.config.max_bytes))
                self.assertEqual(response.headers['Cache-Control'],'private, no-store')
                if suffix:self.assertIn('attachment;',response.headers['Content-Disposition'])
                response.close()
        self.active=self.other
        self.assertEqual(self.client.get(url).status_code,404)
        self.assertEqual(self.client.get('/ai-images/api/history?scope=all').json['items'],[])
        self.active=None
        self.assertEqual(self.client.get(url).status_code,403)
        self.active=self.user
        self.assertEqual(self.client.get(url.replace('/1?', '/2?')).status_code,404)
        self.assertEqual(self.client.get(url.replace('reference','unknown')).status_code,400)
        self.store.claim();self.store.finish(ident,error='synthetic failure')
        self.assertEqual(len(self.client.get('/ai-images/api/tasks/'+ident).json['references']),2)
        (self.store.directory(ident)/'ref-1.png').unlink()
        self.assertEqual(self.client.get(url).status_code,404)
        self.client.delete('/ai-images/api/tasks/'+ident,headers={'X-CSRF-Token':'csrf-test'})
        self.assertEqual(self.client.get(item['references'][0]['url']).status_code,404)

    def test_references_empty_edit_source_and_path_boundary(self):
        ident=self.completed()
        self.assertEqual(self.client.get('/ai-images/api/tasks/'+ident).json['references'],[])
        edited=self.submit('editabcdefghijklmnop',source_id=ident).json['id']
        url=self.client.get('/ai-images/api/tasks/'+edited).json['references'][0]['url']
        response=self.client.get(url);self.assertEqual(response.status_code,200);response.close()
        with self.store.connect() as db:
            db.execute('UPDATE tasks SET refs=? WHERE id=?',(json.dumps(['../images.db']),edited))
        self.assertEqual(self.client.get(url).status_code,404)

    def test_idempotency_quota_failure_release(self):
        first=self.submit();self.assertEqual(first.status_code,202)
        self.assertEqual(self.submit().json,first.json)
        self.assertEqual(self.submit(prompt='changed').status_code,409)
        self.assertEqual(self.submit('abcdefghijklmnop2').status_code,202)
        self.assertEqual(self.submit('abcdefghijklmnop3').status_code,429)
        row=self.store.claim();self.store.finish(row['id'],error='test failed')
        self.assertEqual(self.submit('abcdefghijklmnop3').status_code,202)

    def test_csrf_admin_disabled_limits(self):
        self.assertEqual(self.client.post('/ai-images/api/tasks',data=self.params).status_code,403)
        self.assertEqual(self.client.get('/ai-images/api/admin').status_code,403)
        self.active=self.admin
        result=self.client.post('/ai-images/api/admin',json={'user_id':1,'daily':0,'monthly':0},headers={'X-CSRF-Token':'csrf-test'})
        self.assertEqual(result.status_code,200)
        self.active=self.user;self.assertEqual(self.submit().status_code,429)
        self.config.enabled=False;self.assertEqual(self.submit().status_code,503)
        self.active=None;self.assertEqual(self.client.get('/ai-images/api/models').status_code,403)

    def test_invalid_upload_and_parameters(self):
        self.assertEqual(self.submit(images=(io.BytesIO(b'not image'),'a.png')).status_code,400)
        self.assertEqual(self.submit(size='100x100').status_code,400)
        self.assertEqual(self.submit(model='invented').status_code,400)
        self.assertEqual(self.submit(n=0).status_code,400)
        self.assertEqual(self.submit(images=(io.BytesIO(self.png),'../../evil.jpg')).status_code,202)
        with self.assertRaises(ImageError):self.store.directory('../etc')
        with self.assertRaises(ImageError):validate_image(self.png,2)

    def test_delete_files_keeps_quota_and_usage(self):
        ident=self.completed()
        self.assertEqual(self.client.delete('/ai-images/api/tasks/'+ident,headers={'X-CSRF-Token':'csrf-test'}).status_code,200)
        self.assertFalse(self.store.directory(ident).exists())
        self.assertEqual(self.client.get('/ai-images/files/'+ident+'/0').status_code,404)
        self.assertEqual(self.client.get('/ai-images/api/models').json['quota']['daily_remaining'],1)

    def test_atomic_quota_concurrent_submissions(self):
        def submit(i):
            try:return self.store.submit(self.user,str(i),'fp',self.params,[])
            except ImageError:return None
        with ThreadPoolExecutor(max_workers=8) as pool:results=list(pool.map(submit,range(8)))
        self.assertEqual(sum(r is not None for r in results),2)
        with ThreadPoolExecutor(max_workers=4) as pool:claimed=list(pool.map(lambda _:self.store.claim(),range(4)))
        ids=[r['id'] for r in claimed if r];self.assertEqual(len(ids),len(set(ids)))

    def test_worker_failure_restart_and_secret_redaction(self):
        ident=self.submit().json['id'];row=self.store.claim()
        class Bad:
            def generate(*args):raise RuntimeError('secret-provider-key')
        process(self.store,Bad(),row)
        result=self.client.get('/ai-images/api/tasks/'+ident)
        self.assertEqual(result.json['state'],'failed');self.assertNotIn('secret-provider-key',result.text)
        self.submit('abcdefghijklmnop2');self.store.claim();self.store.recover()
        self.assertEqual(self.client.get('/ai-images/api/models').json['quota']['daily_remaining'],2)

    def test_provider_generate_edit_and_bounded_retry(self):
        import base64,httpx
        result={'data':[{'b64_json':base64.b64encode(self.png).decode()}]}
        provider=OpenAIProvider(self.config)
        with patch('portal_tools.ai_images.service.httpx.Client') as client:
            http=client.return_value.__enter__.return_value
            http.post.side_effect=[httpx.Response(429),httpx.Response(200,json=result)]
            with patch('portal_tools.ai_images.service.time.sleep'):
                images,usage=provider.generate(self.params,[],1)
            self.assertEqual(images,[self.png]);self.assertEqual(http.post.call_count,2)
            http.post.side_effect=None;http.post.return_value=httpx.Response(200,json=result)
            ref=Path(self.temp.name)/'ref.png';ref.write_bytes(self.png)
            provider.generate(self.params,[ref],1)
            self.assertIn('/images/edits',http.post.call_args.args[0])
            self.assertIn('files',http.post.call_args.kwargs)

    def test_playground_parameters_and_formats(self):
        self.config.models=('gpt-image-2.6-sunburst',)
        base={**self.params,'model':self.config.models[0]}
        args=parameters({**base,'quality':'max','complexity':'high','background':'transparent','output_format':'webp','output_compression':'80','partial_images':'3','n':'10'},self.config)
        self.assertTrue(args['stream']);self.assertEqual(args['complexity'],'high');self.assertEqual(args['n'],10)
        for extra in [{'output_format':'jpeg','background':'transparent'},{'output_format':'svg','n':2},{'output_format':'gif','partial_images':1},{'size':'custom','width':100,'height':100}]:
            with self.assertRaises(ImageError):parameters({**base,**extra},self.config)
        self.assertEqual(parameters({**base,'output_format':'gif','size':'auto'},self.config)['frame_count'],9)
        self.assertEqual(parameters({**base,'size':'custom','width':1536,'height':864},self.config)['size'],'1536x864')
        self.assertNotIn('complexity',parameters(base,self.config))
        with self.assertRaises(ImageError):validate_output(b'<svg xmlns="http://www.w3.org/2000/svg"><script>1</script></svg>','svg')
        validate_output(b'<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0"/></svg>','svg')
        for fmt in ('jpeg','webp','gif'):
            out=io.BytesIO();Image.new('RGB',(8,8)).save(out,format=fmt.upper());validate_output(out.getvalue(),fmt)

    def test_partial_image_privacy_and_stream(self):
        import base64,httpx
        ident=self.submit(partial_images='1').json['id'];row=self.store.claim()
        encoded=base64.b64encode(self.png).decode()
        events=[{'type':'image_generation.partial_image','b64_json':encoded,'partial_image_index':0},
                {'type':'image_generation.completed','b64_json':encoded,'usage':{'input_tokens':5,'output_tokens':10,'total_tokens':15,'input_tokens_details':{'text_tokens':5,'image_tokens':0}}}]
        with patch('portal_tools.ai_images.service.httpx.Client') as cls:
            client=cls.return_value.__enter__.return_value
            response=client.stream.return_value.__enter__.return_value
            response.status_code=200;response.iter_lines.return_value=['data: '+json.dumps(e) for e in events]
            process(self.store,OpenAIProvider(self.config),row)
        self.assertEqual(self.client.get('/ai-images/api/tasks/'+ident).json['state'],'completed')
        self.active=self.other
        self.assertEqual(self.client.get('/ai-images/previews/'+ident+'/0').status_code,404)
        self.active=self.admin
        response=self.client.get('/ai-images/previews/'+ident+'/0')
        self.assertEqual(response.status_code,200);self.assertEqual(response.headers['Cache-Control'],'private, no-store');response.close()

    def test_second_initialize_keeps_records_and_preview_schema(self):
        ident=self.submit().json['id'];self.store.initialize()
        with self.store.connect() as db:
            self.assertEqual(db.execute('PRAGMA user_version').fetchone()[0],2)
            self.assertEqual(self.store.require(db,ident,self.user)['state'],'pending')

if __name__=='__main__':unittest.main()
