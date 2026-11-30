from __future__ import annotations

import io
import json
import tempfile
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from flask import Flask, session
from portal_tools.product_workflow.store import Store, encode
from portal_tools.product_workflow.service import Service, Rejected, summary, TZ
from portal_tools.product_workflow.routes import create_blueprint
from portal_tools.product_workflow.notifications import Notifications
from portal_tools.dingtalk.todo import DingTalkTodoConfig, DingTalkTodoResult
from portal_tools.dingtalk.notifier import DingTalkNotifyResult


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=Store(Path(self.tmp.name));self.store.initialize()
        self.users=[{'id':i,'username':'user'+str(i),'display_name':'员工'+str(i),'role':'admin' if i==1 else 'user','account_type':'internal','is_active':True,'department_id':'sales','dingtalk_unionid':'test-union-'+str(i),'dingtalk_userid':'test-user-'+str(i)} for i in range(1,5)]
        self.actor=self.users[1];self.service=Service(self.store,lambda:self.users)
        self.project_id=None
        self.call('create',{'name':'验收项目','owner_id':2})

    def p(self):return self.store.project(self.project_id)

    def call(self,action,data=None,actor=None,**kw):
        p=self.p() if self.project_id else None
        result=self.service.command(actor or self.actor,kw.pop('request_id',uuid.uuid4().hex),action,data or {},p['id'] if p else None,kw.pop('expected',p['revision'] if p else None))
        if result.get('project_id'):self.project_id=result['project_id']
        return result

    def step(self,name='任务',**kw):
        self.call('add_step',{'name':name,'department':'sales','owner_id':2}|kw)
        return self.p()['steps'][-1]['id']

    def finish(self,s,actor=None):self.call('submit',{'step_id':s},actor)

    def test_parallel_dependencies_and_cycle_atomicity(self):
        a=self.step('设计');b=self.step('报价');c=self.step('打样',depends=[a,b])
        self.finish(a)
        with self.assertRaises(Rejected):self.finish(c)
        self.finish(b);self.assertEqual(self.p()['steps'][-1]['status'],'ready')
        p=self.p()
        with self.assertRaises(Rejected):self.call('configure_step',{'step_id':c,'depends':[c]})
        self.assertEqual(p,self.p())
        with self.assertRaises(Rejected):self.call('configure_step',{'step_id':c,'depends':['foreign-step']})

    def test_review_required_fields_and_history(self):
        s=self.step(fields=[{'id':'n','name':'样品数量','type':'number','required':True}],requires_review=True,reviewer_id=3,collaborators=[4])
        with self.assertRaises(Rejected):self.finish(s)
        self.call('update',{'step_id':s,'values':{'n':2},'note':'初样'},self.users[3])
        with self.assertRaises(Rejected):self.finish(s,self.users[3])
        self.finish(s)
        with self.assertRaises(Rejected):self.call('approve',{'step_id':s})
        with self.assertRaises(Rejected):self.call('reject',{'step_id':s,'reason':''},self.users[2])
        self.call('reject',{'step_id':s,'reason':'尺寸需修正'},self.users[2]);self.finish(s)
        self.call('approve',{'step_id':s},self.users[2]);self.assertEqual(self.p()['steps'][0]['status'],'completed')
        self.assertIn('尺寸需修正',self.p()['steps'][0]['notes'][-1]['text'])

    def test_conflicts_and_idempotency(self):
        revision=self.p()['revision'];request_id=uuid.uuid4().hex
        a=self.call('add_step',{'name':'一次'},request_id=request_id)
        b=self.call('add_step',{'name':'一次'},request_id=request_id,expected=revision)
        self.assertEqual(a,b);self.assertEqual(len(self.p()['steps']),1)
        with self.assertRaises(Rejected):self.call('add_step',{'name':'另一次'},request_id=request_id,expected=revision)
        with self.assertRaises(Rejected):self.call('add_step',{'name':'过时'},expected=revision)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone()[0],2)

    def test_permissions_and_inactive_guest(self):
        s=self.step()
        with self.assertRaises(Rejected):self.call('skip',{'step_id':s,'reason':'无须执行'},self.users[2])
        with self.assertRaises(Rejected):self.call('update',{'step_id':s},self.users[2])
        with self.assertRaises(Rejected):self.call('create',{'name':'访客'},self.actor|{'account_type':'guest'})
        with self.assertRaises(Rejected):self.call('create',{'name':'停用'},self.actor|{'is_active':False})
        with self.assertRaises(Rejected):self.call('configure_step',{'step_id':s,'owner_id':999})

    def test_copy_external_dependencies_drafts_and_rework(self):
        a=self.step('前置');b=self.step('打样',depends=[a]);c=self.step('样品确认',depends=[b]);self.finish(a);self.finish(b);self.finish(c)
        self.call('copy_steps',{'step_ids':[b,c],'group':'第二轮打样','rework':True})
        x,y=self.p()['steps'][-2:]
        self.assertEqual(x['external_candidates'],[a]);self.assertEqual(y['depends'],[x['id']]);self.assertFalse(x['published']);self.assertEqual(x['values'],{})
        with self.assertRaises(Rejected):self.finish(x['id'])
        with self.assertRaises(Rejected):self.call('publish_group',{'group':'第二轮打样'})
        self.call('configure_step',{'step_id':x['id'],'depends':[a]})
        self.call('publish_group',{'group':'第二轮打样','confirm_external':True})
        self.finish(x['id']);self.finish(y['id']);self.assertEqual(summary(self.p())['rework'],2)

    def test_started_descendants_require_recheck(self):
        a=self.step('打样');b=self.step('生产',depends=[a]);self.finish(a)
        self.call('update',{'step_id':b,'note':'已准备'})
        c=self.step('返工')
        self.call('configure_step',{'step_id':b,'depends':[a,c]})
        self.assertTrue(self.p()['steps'][1]['needs_recheck'])
        with self.assertRaises(Rejected):self.finish(b)
        self.finish(c)
        with self.assertRaises(Rejected):self.finish(b)
        self.call('recheck',{'step_id':b});self.finish(b)
        self.assertEqual(self.p()['steps'][1]['notes'][0]['text'],'已准备')

    def test_template_versions_isolation_and_skip_dependency(self):
        a=self.step('需求');b=self.step('可选',depends=[a]);c=self.step('出货',depends=[b],requires_review=True,reviewer_id=3)
        self.finish(a);self.call('skip',{'step_id':b,'reason':'客户免做'});self.finish(c);self.call('approve',{'step_id':c},self.users[2]);self.call('close')
        result=self.call('save_template',{'name':'标准流程'});t=self.store.templates()[0]
        t=next(t for t in self.store.templates() if t['id']==result['template_id'])
        self.assertEqual(t['steps'][1]['depends'],[a]);self.assertNotIn('owner_id',t['steps'][1]);self.assertNotIn('values',t['steps'][1])
        self.call('save_template',{'name':'标准流程 v2','template_id':t['id'],'template_expected_version':1})
        with self.assertRaises(Rejected):self.call('save_template',{'name':'冲突','template_id':t['id'],'template_expected_version':1})
        self.project_id=None;self.call('create',{'name':'新项目','template_id':t['id'],'template_version':1})
        self.assertIsNone(self.p()['steps'][0]['owner_id']);self.assertTrue(self.p()['steps'][1]['requires_review']);self.assertEqual(self.p()['steps'][0]['values'],{})
        self.call('configure_step',{'step_id':self.p()['steps'][0]['id'],'name':'仅本项目'})
        self.assertEqual(next(x for x in self.store.templates() if x['id']==t['id'] and x['version']==1)['steps'][0]['name'],'需求')

    def test_retrospective_keeps_late_completion(self):
        step=self.step(due='2000-01-01');self.finish(step);self.call('close')
        self.assertEqual(summary(self.p())['overdue'],0)
        self.assertEqual(self.p()['completion_summary']['late_completed'],1)

    def test_skip_and_close(self):
        s=self.step()
        with self.assertRaises(Rejected):self.call('close')
        with self.assertRaises(Rejected):self.call('skip',{'step_id':s})
        self.call('skip',{'step_id':s,'reason':'客户免验'});self.assertEqual(summary(self.p())['total'],0)
        self.call('close');self.assertEqual(self.p()['status'],'closed')
        with self.assertRaises(Rejected):self.call('add_step',{'name':'不能追加'})

    def test_field_types_and_draft_required(self):
        s=self.step(fields=[{'id':'x','name':'必填','type':'text','required':True},{'id':'d','name':'日期','type':'date'},{'id':'n','name':'数','type':'number'},{'id':'m','name':'多选','type':'multiselect','options':['A','B']},{'id':'c','name':'单选','type':'select','options':['C']}])
        self.call('update',{'step_id':s,'values':{}})
        for values in ({'d':'2026-13-01'},{'n':'NaN'},{'m':['Z']},{'c':'D'},{'unknown':1}):
            with self.assertRaises(Rejected):self.call('update',{'step_id':s,'values':values})
        self.call('update',{'step_id':s,'values':{'x':'完整','d':'2026-11-03','n':0,'m':['A'],'c':'C'}});self.finish(s)

    def test_full_sample_two_rounds_two_shipments(self):
        a=self.step('设计',owner_id=3);b=self.step('报价',owner_id=4);c=self.step('初样',depends=[a,b],requires_review=True,reviewer_id=3)
        self.finish(a,self.users[2]);self.finish(b,self.users[3]);self.finish(c);self.call('reject',{'step_id':c,'reason':'返修'},self.users[2]);self.finish(c);self.call('approve',{'step_id':c},self.users[2])
        self.call('copy_steps',{'step_ids':[c],'group':'第二轮打样','rework':True});r=self.p()['steps'][-1]['id'];self.call('configure_step',{'step_id':r,'depends':[c]});self.call('publish_group',{'group':'第二轮打样','confirm_external':True});self.finish(r);self.call('approve',{'step_id':r},self.users[2])
        optional=self.step('额外测试');self.call('skip',{'step_id':optional,'reason':'客户确认免做'})
        shipment=self.step('第一批出货',depends=[r],group='第一批');self.finish(shipment)
        self.call('copy_steps',{'step_ids':[shipment],'group':'第二批'});second=self.p()['steps'][-1]['id'];self.call('configure_step',{'step_id':second,'depends':[r]});self.call('publish_group',{'group':'第二批','confirm_external':True});self.finish(second);self.call('close')
        self.assertEqual(summary(self.p()),{'completed':6,'total':6,'skipped':1,'review':0,'overdue':0,'blocked':0,'rework':1,'late_completed':0})
        self.call('save_template',{'name':'验收沉淀模板'})

    def test_template_edit_revision_cycle_and_existing_project_isolation(self):
        original=self.store.templates()[0]
        payload={'template_id':'example','template_expected_version':1,'name':'改版模板','steps':original['steps']}
        with self.assertRaises(Rejected):self.service.command(self.actor,uuid.uuid4().hex,'template_update',payload)
        payload['steps'][0]['name']='需求评审'
        result=self.service.command(self.users[0],uuid.uuid4().hex,'template_update',payload)
        self.assertEqual(result['template_version'],2)
        self.assertEqual(next(t for t in self.store.templates() if t['id']=='example' and t['version']==1)['steps'][0]['name'],'需求确认')
        with self.assertRaises(Rejected):self.service.command(self.users[0],uuid.uuid4().hex,'template_update',payload)
        payload['template_expected_version']=2;payload['steps'][0]['depends']=['8']
        with self.assertRaises(Rejected):self.service.command(self.users[0],uuid.uuid4().hex,'template_update',payload)

    def test_simultaneous_edits_only_one_commits(self):
        import concurrent.futures
        revision=self.p()['revision']
        def edit(i):
            try:return self.service.command(self.actor,uuid.uuid4().hex,'add_step',{'name':str(i)},self.project_id,revision)
            except Rejected as exc:return exc.status
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(edit,[1,2]))
        self.assertEqual(sum(isinstance(x,dict) for x in results),1)
        self.assertEqual(results.count(409),1)
        self.assertEqual(len(self.p()['steps']),1)

    def test_review_configuration_returns_to_execution_and_field_removal(self):
        step=self.step(requires_review=True,reviewer_id=3,fields=[{'id':'x','name':'旧字段','type':'text'}])
        self.call('update',{'step_id':step,'values':{'x':'旧值'}});self.finish(step)
        self.call('configure_step',{'step_id':step,'fields':[],'reviewer_id':4})
        self.assertEqual(self.p()['steps'][0]['status'],'in_progress')
        self.assertEqual(self.p()['steps'][0]['values'],{})
        self.finish(step);self.call('approve',{'step_id':step},self.users[3])
        self.assertTrue(any(e['body'].get('before',{}).get('steps',[{}])[0].get('values')=={'x':'旧值'} for e in self.store.history(self.project_id) if e['body'].get('before',{}).get('steps')))

    def test_draft_group_cannot_unlock_published_step(self):
        a=self.step('原步骤');self.finish(a);self.call('copy_steps',{'step_ids':[a],'group':'草稿批次'})
        draft=self.p()['steps'][-1]['id']
        with self.assertRaises(Rejected):self.step('不能依赖草稿',depends=[draft])

    def test_notification_failure_is_independent_and_retries_safe(self):
        self.step('任务甲',owner_id=2);self.step('任务乙',owner_id=3)
        self.users[1]['dingtalk_unionid']=''
        n=self.notifier();self.enable();n.tick();self.assertEqual(self.create.call_count,1)
        self.assertEqual(self.create.call_args.kwargs['executor_union_ids'],['test-union-3'])
        self.users[1]['dingtalk_unionid']='test-union-2'
        with self.store.connect(write=True) as db:db.execute('UPDATE outbox SET next_attempt=0')
        n.tick();self.assertEqual(self.create.call_count,2)
        n.tick();self.assertEqual(self.create.call_count,2)

    def notifier(self):
        self.create=Mock(return_value=DingTalkTodoResult(status='sent',task_id='remote-task'))
        self.close=Mock(return_value=DingTalkTodoResult(status='completed'))
        self.send=Mock(return_value=DingTalkNotifyResult(status='sent'))
        return Notifications(self.store,lambda:self.users,lambda:DingTalkTodoConfig(app_key='test',app_secret='test',creator_union_id='test',enabled=True),'https://test.example',create=self.create,close=self.close,send=self.send)

    def enable(self):
        with self.store.connect(write=True) as db:db.execute('UPDATE settings SET body=?',(encode({'enabled':True,'group_enabled':True,'group_webhook':'https://oapi.dingtalk.com/robot/send?access_token=test','group_secret':''}),))

    def test_notifications_disabled_and_turnover_idempotent(self):
        s=self.step(requires_review=True,reviewer_id=3);n=self.notifier();n.tick();self.create.assert_not_called();self.enable();n.tick();n.tick();self.assertEqual(self.create.call_count,1)
        self.call('configure_step',{'step_id':s,'owner_id':4});n.tick();self.assertEqual(self.close.call_count,1);self.assertEqual(self.create.call_count,2)
        self.finish(s,self.users[3]);n.tick();self.assertEqual(self.close.call_count,2);self.assertEqual(self.create.call_count,3)
        self.call('approve',{'step_id':s},self.users[2]);n.tick();n.tick();self.assertEqual(self.close.call_count,3);self.assertEqual(self.create.call_count,3)

    def test_notification_failure_does_not_rollback_business(self):
        self.users[1]['dingtalk_unionid']='';s=self.step();n=self.notifier();self.enable();n.tick();self.assertEqual(self.p()['steps'][0]['status'],'ready');self.create.assert_not_called()
        with self.store.connect() as db:self.assertTrue(db.execute("SELECT 1 FROM outbox WHERE error<>''").fetchone())
        self.users[1]['dingtalk_unionid']='fixed'
        with self.store.connect(write=True) as db:db.execute('UPDATE outbox SET next_attempt=0')
        n.tick();self.assertEqual(self.create.call_count,1)

    def test_daily_digest_one_per_person_and_one_group_with_waiting_tasks(self):
        root=self.step('尚未完成前置',owner_id=3)
        self.step('已逾期等待步骤',owner_id=2,depends=[root],due='2000-01-01')
        self.step('另一个逾期步骤',owner_id=2,due='2000-01-02')
        notifier=self.notifier();self.enable()
        today=datetime.now(TZ).date().isoformat()
        notifier.digest({'date':today},self.store.settings(private=True))
        notifier.digest({'date':today},self.store.settings(private=True))
        self.assertEqual(self.create.call_count,1)
        self.assertIn('2 项',self.create.call_args.kwargs['subject'])
        with self.store.connect() as db:self.assertEqual(db.execute("SELECT count(*) FROM outbox WHERE dedupe=?",('digest-group:'+today,)).fetchone()[0],1)

    def test_digest_schedule_weekday_timezone_dedupe(self):
        n=self.notifier()
        for date_value in ('2026-11-03T08:59:00+08:00','2026-11-07T09:00:00+08:00'):n.schedule_digest(datetime.fromisoformat(date_value))
        with self.store.connect() as db:self.assertEqual(db.execute("SELECT count(*) FROM outbox WHERE kind='digest'").fetchone()[0],0)
        n.schedule_digest(datetime.fromisoformat('2026-11-03T01:00:00+00:00'));n.schedule_digest(datetime.fromisoformat('2026-11-03T18:00:00+08:00'))
        with self.store.connect() as db:self.assertEqual(db.execute("SELECT count(*) FROM outbox WHERE kind='digest'").fetchone()[0],1)


class WorkflowHttpTest(WorkflowTest):
    def setUp(self):
        super().setUp()
        root=Path(__file__).resolve().parents[1]
        self.app=Flask(__name__,template_folder=str(root/'templates'),static_folder=str(root/'static'));self.app.secret_key='test-only'
        self.app.add_url_rule('/favicon.ico', 'favicon', lambda: ('',204))
        self.app.register_blueprint(create_blueprint(self.store,lambda:self.users,lambda:self.users[int(session.get('test_user',2))-1] if session.get('test_user') else None))
        self.client=self.app.test_client()
        with self.client.session_transaction() as s:s['test_user']=2;s['product_workflow_csrf']='csrf-test'

    def test_http_guard_csrf_attachments_and_download(self):
        self.assertEqual(self.client.get('/product-workflow').status_code,200)
        self.assertEqual(self.client.post('/product-workflow/api/commands',json={}).status_code,403)
        with self.client.session_transaction() as session_value:session_value['test_user']=None
        self.assertEqual(self.client.get('/product-workflow/api/overview').status_code,403)
        with self.client.session_transaction() as session_value:session_value['test_user']=2
        self.users[1]['account_type']='guest';self.assertEqual(self.client.get('/product-workflow').status_code,403);self.users[1]['account_type']='internal'
        step=self.step();revision=self.p()['revision'];request_id=uuid.uuid4().hex
        def upload(name,body=b'proof'):
            return self.client.post('/product-workflow/api/projects/'+self.project_id+'/attachments',headers={'X-CSRF-Token':'csrf-test'},data={'request_id':request_id,'step_id':step,'expected_revision':str(revision),'file':(io.BytesIO(body),name)})
        self.assertEqual(upload('bad.html').status_code,400)
        response=upload('../../test.txt');self.assertEqual(response.status_code,200);self.assertEqual(upload('../../test.txt').status_code,200)
        files=self.store.files(self.project_id);self.assertEqual(len(files),1);self.assertEqual(files[0]['name'],'test.txt')
        with self.client.get('/product-workflow/attachments/'+files[0]['id']) as downloaded:self.assertEqual(downloaded.data,b'proof')
        self.assertEqual(upload('../../test.txt',b'changed').status_code,409)
        self.assertEqual(self.client.get('/product-workflow/attachments/not-a-path').status_code,404)

    def test_notification_settings_admin_only_and_masked(self):
        self.assertEqual(self.client.get('/product-workflow/api/settings').status_code,403)
        with self.client.session_transaction() as s:s['test_user']=1
        response=self.client.post('/product-workflow/api/settings',headers={'X-CSRF-Token':'csrf-test'},json={'revision':0,'enabled':False,'group_webhook':'https://evil.example/robot/send?access_token=test'})
        self.assertEqual(response.status_code,400)
        response=self.client.post('/product-workflow/api/settings',headers={'X-CSRF-Token':'csrf-test'},json={'revision':0,'enabled':False,'group_webhook':'https://oapi.dingtalk.com/robot/send?access_token=test','group_secret':'test-secret'})
        self.assertEqual(response.status_code,200);self.assertNotIn('test-secret',response.text);self.assertNotIn('access_token',response.text)
        self.assertTrue(response.json['settings']['group_webhook_configured'])
