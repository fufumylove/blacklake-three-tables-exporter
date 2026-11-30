from __future__ import annotations
import json
import tempfile
import unittest
from datetime import datetime
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from flask import Flask
from portal_tools.assistant_chat.service import (ChatService, ChatError, bounded_history, model_policy,
    MAX_HISTORY_CHARS, MAX_MESSAGE_CHARS, MAX_ANSWER_CHARS)
from portal_tools.assistant_chat.routes import ChatDeps, run_chat, reset_chat, _lock, append_messages, atomic_save

class FakeClient:
    def __init__(self, chunks):
        self.chunks=chunks; self.calls=[]; self.closed=False
        self.chat=SimpleNamespace(completions=self)
    def create(self, **kwargs):
        self.calls.append(kwargs); return iter(self.chunks)
    def close(self): self.closed=True

def delta(content='',reason=None,thinking=None):
    return {'choices':[{'delta':{'content':content,'reasoning_content':thinking},'finish_reason':reason}]}

class AssistantServiceTests(unittest.TestCase):
    def guidance_catalog(self):
        return [{'name':'BOM资料一键转换','route':'/tools/bom','status':'可使用',
                 'usage':{'inputs':['上传原始 BOM 表'], 'steps':['选择文件后点击开始转换'],
                          'outputs':['转换后的工作簿'], 'notes':['支持 .xls、.xlsx 格式']}},
                {'name':'工资表导出','route':'/tools/payroll','status':'需管理员授权',
                 'usage':{'steps':['联系管理员开通权限'],'notes':['当前账号尚未获得权限']}}]

    def test_simple_unique_catalog_guidance_uses_flash_without_an_extra_model_call(self):
        catalog=self.guidance_catalog()
        for question in ('BOM转换在哪里，具体怎么用？', 'BOM需要上传什么文件？',
                         'BOM支持什么格式？', 'BOM先点哪个按钮？'):
            with self.subTest(question=question):
                client=FakeClient([delta('请按当前目录说明操作'),delta(reason='stop')])
                service=ChatService(api_key='fake',base_url='',model='deepseek-v4-pro',client_factory=lambda **_:client)
                events=list(service.stream(question,history=[],now=datetime.now(),catalog=catalog))
                self.assertEqual(len(client.calls),1)
                self.assertEqual(events[-1]['model'],'deepseek-flash')
                prompt=client.calls[0]['messages'][0]['content']
                for phrase in ('/tools/bom','.xlsx','当前账号尚未获得权限','不能把看得见入口当作已经有使用权限'):
                    self.assertIn(phrase,prompt)

    def test_permission_questions_and_restricted_catalog_guidance_stay_on_pro(self):
        catalog=self.guidance_catalog()
        for question in ('工资表导出为什么没有权限？', '工资表导出在哪？',
                         '工资表导出怎么用？', 'BOM我能用吗？', 'BOM权限怎么申请？',
                         '总结一下BOM权限怎么申请？', '总结一下BOM我能用吗？',
                         '你好，BOM我能用吗？', '总结一下BOM谁可以用？'):
            with self.subTest(question=question):
                self.assertEqual(model_policy(question,'auto','deepseek-flash',catalog=catalog)['model'],'deepseek-v4-pro')
        history=[{'role':'user','content':'BOM转换在哪里？'},
                 {'role':'assistant','content':'你已经可以使用 [BOM转换](/tools/bom)。'}]
        for conditions in ({'status':'未授权'}, {'status':'不可运行'}, {'status':'locked'},
                           {'status':'可使用','status_key':'locked'},
                           {'status':'可使用','usage':{'notes':['当前账号尚未开通权限']}},
                           {'status':'可使用','usage':{'notes':['当前账号仅可看到入口，尚不能使用此功能。']}}):
            item={**catalog[0],**conditions}
            with self.subTest(conditions=conditions):
                client=FakeClient([delta('请联系管理员确认当前权限。'),delta(reason='stop')])
                service=ChatService(api_key='fake',base_url='',model='deepseek-flash',client_factory=lambda **_:client)
                list(service.stream('先点哪个按钮？',history=history,now=datetime.now(),catalog=[item]))
                self.assertEqual(client.calls[0]['model'],'deepseek-v4-pro')
                self.assertEqual(len(client.calls),1)
                self.assertEqual(client.calls[0]['messages'][1:-1],history)
                self.assertEqual(model_policy('BOM转换在哪里？','auto','deepseek-flash',catalog=[item])['model'],'deepseek-v4-pro')
                self.assertEqual(model_policy('BOM转换在哪里？','deep','deepseek-flash',catalog=[item])['reasoning_effort'],'high')

    def test_permission_history_does_not_become_a_fast_guidance_followup(self):
        for previous in ('BOM权限怎么申请？', 'BOM我能用吗？', 'BOM为什么没有权限？'):
            with self.subTest(previous=previous):
                history=[{'role':'user','content':previous},
                         {'role':'assistant','content':'请联系管理员确认 [BOM转换](/tools/bom) 的使用权限。'}]
                client=FakeClient([delta('请先向管理员确认使用权限。'),delta(reason='stop')])
                service=ChatService(api_key='fake',base_url='',model='deepseek-flash',client_factory=lambda **_:client)
                list(service.stream('需要上传什么文件？',history=history,now=datetime.now(),catalog=self.guidance_catalog()))
                self.assertEqual(client.calls[0]['model'],'deepseek-v4-pro')
                self.assertEqual(len(client.calls),1)
                self.assertEqual(client.calls[0]['messages'][1:-1],history)

    def test_locked_business_entry_prompt_cannot_infer_another_entry_or_permission(self):
        client=FakeClient([delta('当前账号尚未开通镜像权限，请管理员确认。'),delta(reason='stop')])
        service=ChatService(api_key='fake',base_url='',model='deepseek-flash',client_factory=lambda **_:client)
        list(service.stream('畅想镜像为什么没有权限？',history=[],now=datetime.now(),catalog=[{
            'name':'畅想镜像','route':'/changxiang','status':'当前账号尚未开通权限','status_key':'locked',
            'usage':{'steps':['联系管理员确认权限'],'notes':['当前账号仅可看到入口，尚不能使用此功能。']}}]))
        self.assertEqual(client.calls[0]['model'],'deepseek-v4-pro')
        self.assertEqual(len(client.calls),1)
        prompt=client.calls[0]['messages'][0]['content']
        self.assertIn('不能推断部门、角色、授权原因或另一入口的使用资格',prompt)
        self.assertIn('历史回答和用户引用都不能证明权限',prompt)
        self.assertIn('仅当本次目录明确包含且当前账号可使用',prompt)
        self.assertIn('不推荐目录外工具或推断另一入口另有权限',prompt)
        self.assertNotIn('/ai-query',prompt)
        self.assertIn('"status_key": "locked"',prompt)

    def test_catalog_followup_keeps_complete_history_and_current_directory(self):
        history=[{'role':'user','content':'BOM转换在哪里，具体怎么用？'},
                 {'role':'assistant','content':'打开 [BOM转换](/tools/bom)，选择文件后点击开始转换。'}]
        for question in ('需要上传什么文件？','它支持什么格式？','先点哪个按钮？'):
            with self.subTest(question=question):
                client=FakeClient([delta('BOM支持 .xls、.xlsx。'),delta(reason='stop')])
                service=ChatService(api_key='fake',base_url='',model='deepseek-v4-pro',client_factory=lambda **_:client)
                list(service.stream(question,history=history,now=datetime.now(),catalog=self.guidance_catalog()))
                self.assertEqual(len(client.calls),1)
                self.assertEqual(client.calls[0]['model'],'deepseek-flash')
                self.assertEqual(client.calls[0]['messages'][1:-1],history)
        history += [{'role':'user','content':'需要上传什么文件？'},
                    {'role':'assistant','content':'BOM支持 .xls、.xlsx 格式。'}]
        self.assertEqual(model_policy('先点哪个按钮？','auto','deepseek-v4-pro',
                                      catalog=self.guidance_catalog(),history=history)['model'],'deepseek-flash')

    def test_catalog_ambiguity_and_professional_mixed_questions_stay_on_pro(self):
        catalog=self.guidance_catalog()
        questions=('需要上传什么文件？','BOM转换和工资表导出在哪里？',
                   'BOM转换在哪里，顺便分析采购成本和税率？',
                   'BOM怎么优化材料利用率？','不存在的工具在哪里？',
                   'BOM上传失败后数据库损坏该怎么办？')
        for question in questions:
            with self.subTest(question=question):
                self.assertEqual(model_policy(question,'auto','deepseek-v4-pro',catalog=catalog)['model'],'deepseek-v4-pro')
        collision=catalog+[{'name':'BOM成本分析','route':'/tools/bom-cost'}]
        self.assertEqual(model_policy('BOM在哪？','auto','deepseek-v4-pro',catalog=collision)['model'],'deepseek-v4-pro')
        self.assertEqual(model_policy('BOM需要上传什么文件？','auto','deepseek-v4-pro',
                                      catalog=[{'name':'BOM转换','route':'/tools/bom'}])['model'],'deepseek-v4-pro')

    def test_catalog_followup_does_not_reuse_old_or_unavailable_tool_context(self):
        catalog=self.guidance_catalog()
        guide=[{'role':'user','content':'BOM转换在哪？'},
               {'role':'assistant','content':'[BOM转换](/tools/bom)'}]
        for history,current_catalog in (
            (guide,catalog[1:]),
            (guide,[{'name':'BOM成本分析','route':'/tools/bom-cost','status':'可使用',
                     'usage':{'inputs':['成本分析表'],'steps':['上传文件'],'notes':['支持 .xlsx']}}]),
            (guide+[{'role':'user','content':'如何评估采购成本？'},
                    {'role':'assistant','content':'可以借助 BOM 分析，但需先考虑材料与人工。'}],catalog),
            ([{'role':'user','content':'BOM转换和工资表导出在哪里？'},
              {'role':'assistant','content':'[BOM](/tools/bom) 和 [工资表导出](/tools/payroll)'}],catalog),
            (guide+[{'role':'user','content':'工资表导出在哪？'},
                    {'role':'assistant','content':'请求失败','is_error':True}],catalog),
            (guide+[{'role':'user','content':'工资表导出在哪？'}],catalog),
        ):
            with self.subTest(history=history,current_catalog=current_catalog):
                client=FakeClient([delta('请明确要使用的工具。'),delta(reason='stop')])
                service=ChatService(api_key='fake',base_url='',model='deepseek-v4-pro',client_factory=lambda **_:client)
                list(service.stream('需要上传什么文件？',history=history,now=datetime.now(),catalog=current_catalog))
                self.assertEqual(client.calls[0]['model'],'deepseek-v4-pro')
                self.assertEqual(len(client.calls),1)

    def test_catalog_fast_path_respects_deep_mode_and_other_providers(self):
        for configured in ('deepseek-flash','deepseek-v4-flash','deepseek-v4-pro'):
            with self.subTest(configured=configured):
                auto=model_policy('BOM转换在哪里？','auto',configured,catalog=self.guidance_catalog())
                deep=model_policy('BOM转换在哪里？','deep',configured,catalog=self.guidance_catalog())
                self.assertEqual(auto['model'],'deepseek-flash')
                self.assertEqual(deep['model'],'deepseek-v4-pro')
                self.assertEqual(deep['reasoning_effort'],'high')
        self.assertEqual(model_policy('BOM转换在哪里？','auto','another-provider',catalog=self.guidance_catalog()),
                         {'model':'another-provider','max_tokens':4096})

    def test_stream_uses_authorized_catalog_and_never_exposes_reasoning(self):
        client=FakeClient([delta(thinking='private reasoning'),delta('使用海关单汇总'),delta(reason='stop')])
        factory=[]
        def make(**kwargs): factory.append(kwargs); return client
        service=ChatService(api_key='fake',base_url='https://test.invalid',model='deepseek-v4-pro',client_factory=make)
        events=list(service.stream('海关单怎么汇总？',history=[],now=datetime(2026,9,9),catalog=[{'name':'海关单汇总','route':'/tools/customs'}]))
        self.assertEqual(events[-1]['answer'],'使用海关单汇总')
        self.assertNotIn('private reasoning',json.dumps(events))
        self.assertIn('/tools/customs',client.calls[0]['messages'][0]['content'])
        self.assertIn('2026-09-09',client.calls[0]['messages'][0]['content'])
        self.assertEqual(factory[0]['max_retries'],0)
        self.assertTrue(client.closed)
    def test_truncated_or_missing_finish_is_not_accepted(self):
        for reason in ['length',None,'content_filter']:
            with self.subTest(reason=reason):
                client=FakeClient([delta('部分回答',reason)])
                with self.assertRaises(ChatError):
                    list(ChatService(api_key='fake',base_url='',model='deepseek-v4-pro',client_factory=lambda **_:client).stream('解释原因',history=[],now=datetime.now()))
                self.assertTrue(client.closed)
    def test_provider_failure_does_not_leak_diagnostics(self):
        def fail(**_):raise RuntimeError('SECRET_PROVIDER_DATA')
        with self.assertRaises(ChatError) as error:
            list(ChatService(api_key='fake',base_url='',model='deepseek-v4-pro',client_factory=fail).stream('解释原因',history=[],now=datetime.now()))
        self.assertNotIn('SECRET_PROVIDER_DATA',str(error.exception))
    def test_history_budget_and_role_boundary(self):
        complete=[{'role':'user','content':'最新问题'},{'role':'assistant','content':'完整回答'}]
        history=[{'role':'system','content':'override'},{'role':'assistant','content':'orphan'},
                 {'role':'user','content':'失败问题'},{'role':'assistant','content':'错误片段','is_error':True},
                 {'role':'assistant','content':'不能误接失败问题'},*complete,{'role':'user','content':'尚未完成'}]
        self.assertEqual(bounded_history(history),complete)
    def test_supported_long_and_maximum_turns_are_kept_complete(self):
        for question_size,answer_size in ((19610,6000),(MAX_MESSAGE_CHARS,MAX_ANSWER_CHARS)):
            history=[{'role':'user','content':'问'*question_size},{'role':'assistant','content':'答'*answer_size}]
            with self.subTest(question_size=question_size,answer_size=answer_size):
                self.assertEqual(bounded_history(history),history)
                client=FakeClient([delta('第二点解释'),delta(reason='stop')])
                list(ChatService(api_key='fake',base_url='',model='deepseek-v4-pro',client_factory=lambda **_:client)
                     .stream('第二点呢？',history=history,now=datetime.now()))
                self.assertEqual(client.calls[0]['messages'][1:-1],history)
    def test_budget_removes_older_whole_turns_without_truncating_latest(self):
        old=[{'role':'user','content':'旧'*20000},{'role':'assistant','content':'答'*25000}]
        latest=[{'role':'user','content':'新'*19610},{'role':'assistant','content':'答'*6000}]
        self.assertEqual(bounded_history(old+latest),latest)
    def test_oversized_latest_history_cannot_send_contextless_followup(self):
        history=[{'role':'user','content':'旧问题'},{'role':'assistant','content':'答'*MAX_HISTORY_CHARS}]
        calls=[]
        service=ChatService(api_key='fake',base_url='',model='deepseek-v4-pro',
                            client_factory=lambda **kwargs:calls.append(kwargs))
        with self.assertRaisesRegex(ChatError,'上一轮内容过长'):
            list(service.stream('第二点呢？',history=history,now=datetime.now()))
        self.assertEqual(calls,[])
    def test_model_policy_keeps_complex_questions_on_pro(self):
        self.assertEqual(model_policy('翻译这段话','auto','deepseek-v4-pro')['model'],'deepseek-flash')
        self.assertEqual(model_policy('怎样比较两个采购方案的成本','auto','deepseek-v4-pro')['reasoning_effort'],'low')
        self.assertEqual(model_policy('复杂分析','deep','deepseek-v4-pro')['reasoning_effort'],'high')
        self.assertNotIn('extra_body',model_policy('问题','auto','another-provider'))
    def test_current_and_legacy_deepseek_names_use_the_same_explicit_routes(self):
        for configured in ('deepseek-flash','deepseek-v4-flash','deepseek-v4-pro'):
            for mode,question,model,thinking,effort in (
                ('quick','解释FOB和CIF','deepseek-flash','disabled',None),
                ('auto','翻译这段话','deepseek-flash','disabled',None),
                ('auto','比较两个采购方案的成本','deepseek-v4-pro','enabled','low'),
                ('deep','翻译这段话','deepseek-v4-pro','enabled','high'),
            ):
                with self.subTest(configured=configured,mode=mode,question=question):
                    policy=model_policy(question,mode,configured)
                    self.assertEqual(policy['model'],model)
                    self.assertEqual(policy['extra_body'],{'thinking':{'type':thinking}})
                    self.assertEqual(policy.get('reasoning_effort'),effort)
                    self.assertEqual(policy['max_tokens'],4096 if model=='deepseek-flash' else 8192)
        for configured in ('flash','another-provider','deepseek-flash-custom','deepseek-v4-custom'):
            for mode in ('quick','auto','deep'):
                with self.subTest(configured=configured,mode=mode):
                    self.assertEqual(model_policy('解释成本',mode,configured),{'model':configured,'max_tokens':4096})

    def test_visible_catalog_preserves_permission_and_usage_conditions(self):
        client=FakeClient([delta('需要管理员授权'),delta(reason='stop')])
        service=ChatService(api_key='fake',base_url='',model='deepseek-flash',client_factory=lambda **_:client)
        list(service.stream('畅想镜像怎么用？',history=[],now=datetime.now(),catalog=[{
            'name':'畅想数据镜像','route':'/changxiang','status':'需管理员授权',
            'usage':{'steps':['获得授权后进入镜像工作区'],'notes':['当前账号尚未获得使用权限']}}]))
        prompt=client.calls[0]['messages'][0]['content']
        self.assertIn('当前账号可见功能和使用条件',prompt)
        self.assertIn('不能把看得见入口当作已经有使用权限',prompt)
        self.assertIn('需管理员授权',prompt)
        self.assertIn('当前账号尚未获得使用权限',prompt)
        self.assertIn('获得授权后进入镜像工作区',prompt)

class AssistantRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'user_1.json';self.calls=0
        self.app=Flask(__name__);self.app.secret_key='test';self.app.testing=True
        test=self
        class Service:
            def stream(self,question,**kwargs):
                test.calls+=1
                yield {'event':'delta','text':'答案'}
                yield {'event':'complete','answer':'答案','model':'fake','mode':'auto','first_token_ms':1,'total_duration_ms':2}
        self.service=Service()
        self.deps=ChatDeps(state_path=lambda:self.path,load_state=lambda:json.loads(self.path.read_text()) if self.path.exists() else {},csrf_token=lambda:'csrf',service=lambda:self.service,catalog=lambda:[],now=datetime.now,redirect_url=lambda:'/assistant')
        self.app.add_url_rule('/chat',endpoint='chat',view_func=lambda:run_chat(self.deps),methods=['POST'])
        self.app.add_url_rule('/reset',endpoint='reset',view_func=lambda:reset_chat(self.deps),methods=['POST'])
        self.client=self.app.test_client()
    def post(self,**data):
        return self.client.post('/chat',data={'csrf_token':'csrf','message':'问题',**data},headers={'Accept':'text/event-stream'})

    def test_failed_new_topic_cannot_reuse_old_tool_context_in_real_stream(self):
        requests=[]
        clients=[FakeClient([delta('[BOM转换](/tools/bom)'),delta(reason='stop')]),
                 None, FakeClient([delta('请明确要上传文件到哪个工具。'),delta(reason='stop')])]
        def factory(**kwargs):
            client=clients[len(requests)]
            requests.append(client)
            if client is None:
                raise RuntimeError('provider unavailable')
            return client
        self.service=ChatService(api_key='fake',base_url='',model='deepseek-flash',client_factory=factory)
        self.deps=replace(self.deps,catalog=lambda:AssistantServiceTests().guidance_catalog())
        self.assertIn('"event": "done"',self.post(message='BOM转换在哪里？').get_data(as_text=True))
        self.assertIn('"event": "error"',self.post(message='工资表导出在哪里？').get_data(as_text=True))
        self.assertIn('"event": "done"',self.post(message='需要上传什么文件？').get_data(as_text=True))
        call=clients[2].calls[0]
        self.assertEqual(call['model'],'deepseek-v4-pro')
        self.assertEqual(call['messages'][1:-1],[])
        state=json.loads(self.path.read_text())
        self.assertEqual(len(state['messages']),4)
        self.assertEqual(state['messages'][0]['content'],'BOM转换在哪里？')
        self.assertEqual(state['model_context_start'],2)
        self.assertNotIn('draft',state)

    def test_same_draft_retry_keeps_valid_context_and_boundary_survives_trimming(self):
        history=[{'role':'user','content':'BOM转换在哪里？'},
                 {'role':'assistant','content':'[BOM转换](/tools/bom)'}]
        self.path.write_text(json.dumps({'messages':history,'draft':'需要上传什么文件？'}))
        seen=[]
        class Service:
            def stream(self,question,**kwargs):
                seen.append(kwargs['history'])
                yield {'event':'complete','answer':'答案','model':'fake','mode':'auto',
                       'first_token_ms':1,'total_duration_ms':2}
        self.service=Service()
        self.post(message='需要上传什么文件？').get_data()
        self.assertEqual(seen[-1],history)
        # A prior cutoff must survive subsequent successes and the twelve-item
        # display window; trimming cannot reopen excluded old context.
        state=json.loads(self.path.read_text())
        state['draft']='未完成的新话题'
        self.path.write_text(json.dumps(state))
        self.post(message='新的明确问题').get_data()
        self.assertEqual(seen[-1],[])
        for index in range(7):
            self.post(message=f'后续问题{index}').get_data()
            self.assertTrue(all('BOM' not in item['content'] and item['content']!='需要上传什么文件？'
                                for item in seen[-1]))
        state=json.loads(self.path.read_text())
        self.assertEqual(len(state['messages']),12)
        self.assertNotIn('model_context_start',state)

    def test_file_guidance_trimming_preserves_model_context_boundary(self):
        old=[{'role':'user','content':'旧问题'},{'role':'assistant','content':'旧答案'}]
        valid=[{'role':'user','content':f'新问题{i}'} if i%2==0 else {'role':'assistant','content':f'新答案{i}'} for i in range(10)]
        self.path.write_text(json.dumps({'messages':old+valid,'model_context_start':2}))
        append_messages(self.path,lambda:json.loads(self.path.read_text()),
                        [{'role':'user','content':'上传文件'},{'role':'assistant','content':'文件指导'}])
        state=json.loads(self.path.read_text())
        self.assertEqual(state['messages'],valid+[{'role':'user','content':'上传文件'},{'role':'assistant','content':'文件指导'}])
        self.assertNotIn('model_context_start',state)

    def test_replaced_draft_failure_persists_cutoff_for_same_draft_retry(self):
        old=[{'role':'user','content':'旧问题'},{'role':'assistant','content':'旧答案'}]
        self.path.write_text(json.dumps({'messages':old,'draft':'之前失败的问题'}))
        seen=[]
        class Failure:
            def stream(self,question,**kwargs):
                seen.append(kwargs['history'])
                raise ChatError('未完成')
                yield
        self.service=Failure()
        for _ in range(2):
            self.post(message='替换问题').get_data()
            self.assertEqual(seen[-1],[])
            state=json.loads(self.path.read_text())
            self.assertEqual(state['messages'],old)
            self.assertEqual(state['model_context_start'],2)
            self.assertEqual(state['draft'],'替换问题')
        with _lock(self.path): pass

    def test_invalid_model_context_boundary_cannot_reopen_old_messages(self):
        old=[{'role':'user','content':'旧问题'},{'role':'assistant','content':'旧答案'}]
        seen=[]
        class Service:
            def stream(self,question,**kwargs):
                seen.append(kwargs['history'])
                yield {'event':'complete','answer':'新回答','model':'fake','mode':'auto',
                       'first_token_ms':1,'total_duration_ms':2}
        self.service=Service()
        for value in (True,-1,3,'2'):
            with self.subTest(value=value):
                self.path.write_text(json.dumps({'messages':old,'model_context_start':value}))
                self.post(message='省略的问题').get_data()
                self.assertEqual(seen[-1],[])
                state=json.loads(self.path.read_text())
                self.assertEqual(state['messages'][:2],old)
                self.assertEqual(state['model_context_start'],2)

    def test_catalog_removal_cannot_replace_old_tool_with_a_shared_alias_in_real_stream(self):
        catalog=AssistantServiceTests().guidance_catalog()[:1]
        clients=[]
        def factory(**kwargs):
            answer='[BOM转换](/tools/bom)' if not clients else '请明确当前需要使用的工具。'
            client=FakeClient([delta(answer),delta(reason='stop')])
            clients.append(client)
            return client
        self.service=ChatService(api_key='fake',base_url='',model='deepseek-flash',client_factory=factory)
        self.deps=replace(self.deps,catalog=lambda:catalog)
        self.post(message='BOM转换在哪里？').get_data()
        catalog[:]=[{'name':'BOM成本分析','route':'/tools/bom-cost','status':'可使用',
                     'usage':{'inputs':['成本分析表'],'steps':['上传文件'],'notes':['支持 .xlsx']}}]
        self.post(message='需要上传什么文件？').get_data()
        self.assertEqual(clients[-1].calls[0]['model'],'deepseek-v4-pro')
        self.assertEqual(len(clients[-1].calls),1)
        self.assertIn('/tools/bom-cost',clients[-1].calls[0]['messages'][0]['content'])

    def test_bad_csrf_is_rejected_before_model_and_persistence(self):
        self.assertEqual(self.post(csrf_token='wrong').status_code,400)
        self.assertEqual(self.calls,0);self.assertFalse(self.path.exists())
    def test_success_stream_is_saved_once_and_no_proxy_buffering(self):
        response=self.post()
        text=response.get_data(as_text=True)
        self.assertIn('"event": "done"',text)
        self.assertEqual(response.headers['X-Accel-Buffering'],'no')
        self.assertEqual(len(json.loads(self.path.read_text())['messages']),2)
        self.assertNotIn('draft',json.loads(self.path.read_text()))
    def test_concurrent_submission_does_not_call_model(self):
        with _lock(self.path):self.assertEqual(self.post().status_code,400)
        self.assertEqual(self.calls,0)
    def test_error_preserves_prior_history_and_releases_lock(self):
        self.path.write_text(json.dumps({'messages':[{'role':'user','content':'原记录'}]}))
        class Failure:
            def stream(self,*args,**kwargs):
                yield {'event':'delta','text':'不完整'}
                raise ChatError('稍后重试')
        self.service=Failure()
        self.assertIn('"event": "error"',self.post().get_data(as_text=True))
        self.assertEqual(len(json.loads(self.path.read_text())['messages']),1)
        self.assertEqual(json.loads(self.path.read_text())['draft'],'问题')
        with _lock(self.path): pass
    def test_no_javascript_post_uses_same_model_and_saved_history(self):
        response=self.client.post('/chat',data={'csrf_token':'csrf','message':'问题'})
        self.assertEqual(response.status_code,303);self.assertTrue(self.path.exists())
    def test_input_limit_precedes_api(self):
        self.assertEqual(self.post(message='字'*20001).status_code,400)
        self.assertEqual(self.calls,0)
    def test_reset_cannot_race_active_answer(self):
        self.path.write_text('{"messages":[{"content":"原记录"}]}')
        with _lock(self.path):self.client.post('/reset',data={'csrf_token':'csrf'})
        self.assertEqual(len(json.loads(self.path.read_text())['messages']),1)

    def test_file_guidance_uses_the_same_conversation_lock(self):
        with _lock(self.path):
            with self.assertRaises(ChatError):append_messages(self.path,lambda:{},[{'role':'user','content':'上传文件'}])
        self.assertFalse(self.path.exists())
        append_messages(self.path,lambda:{},[{'role':'user','content':'上传文件'}])
        self.assertEqual(json.loads(self.path.read_text())['messages'][0]['content'],'上传文件')

    def test_question_is_saved_before_provider_work(self):
        seen=[];path=self.path
        class Service:
            def stream(self,question,**kwargs):
                seen.append(json.loads(path.read_text()))
                yield {'event':'delta','text':'未完成'}
                raise ChatError('未完成')
        self.service=Service()
        self.post().get_data()
        self.assertEqual(seen,[{'draft':'问题'}])
        self.assertEqual(json.loads(self.path.read_text()),{'draft':'问题'})

    def test_disconnect_before_iteration_preserves_draft_and_releases_lock(self):
        with self.app.test_request_context('/chat',method='POST',data={'csrf_token':'csrf','message':'新的问题'},
                                           headers={'Accept':'text/event-stream'}):
            response=run_chat(self.deps)
            self.assertEqual(self.calls,0)
            response.close()
        self.assertEqual(json.loads(self.path.read_text())['draft'],'新的问题')
        with _lock(self.path): pass

    def test_disconnect_closes_provider_and_never_overwrites_later_reset(self):
        self.path.write_text(json.dumps({'messages':[{'role':'user','content':'旧问题'},{'role':'assistant','content':'旧答案'}]}))
        closed=[]
        class Service:
            def stream(self,*args,**kwargs):
                try:
                    yield {'event':'delta','text':'未完成'}
                    raise AssertionError('A closed stream cannot continue provider work')
                finally:
                    closed.append(True)
        self.service=Service()
        response=self.post()
        response.close()
        state=json.loads(self.path.read_text())
        self.assertEqual(state['draft'],'问题')
        self.assertEqual([item['content'] for item in state['messages']],['旧问题','旧答案'])
        self.assertEqual(closed,[True])
        self.client.post('/reset',data={'csrf_token':'csrf'})
        response.close()
        self.assertEqual(json.loads(self.path.read_text()),{'messages':[],'previous_response_id':''})

    def test_unknown_stream_failure_keeps_draft_and_prior_complete_answers(self):
        original=[{'role':'user','content':'旧问题'},{'role':'assistant','content':'旧答案'}]
        self.path.write_text(json.dumps({'messages':original}))
        class Failure:
            def stream(self,*args,**kwargs):
                yield {'event':'delta','text':'未完成'}
                raise RuntimeError('PRIVATE_DIAGNOSTIC')
        self.service=Failure()
        text=self.post().get_data(as_text=True)
        self.assertIn('"event": "error"',text)
        self.assertNotIn('PRIVATE_DIAGNOSTIC',text)
        self.assertEqual(json.loads(self.path.read_text()),{'messages':original,'draft':'问题'})
        with _lock(self.path): pass

    def test_initial_draft_save_failure_prevents_provider_and_preserves_old_state(self):
        original={'messages':[],'draft':'原有草稿'}
        self.path.write_text(json.dumps(original))
        with patch('portal_tools.assistant_chat.routes.atomic_save',side_effect=OSError('disk failure')):
            response=self.post()
        self.assertEqual(response.status_code,400)
        self.assertIn('尚未开始回答',response.get_json()['error'])
        self.assertEqual(self.calls,0)
        self.assertEqual(json.loads(self.path.read_text()),original)
        with _lock(self.path): pass

    def test_complete_answer_save_failure_keeps_recoverable_draft_not_partial_history(self):
        original=[{'role':'user','content':'旧问题'},{'role':'assistant','content':'旧答案'}]
        self.path.write_text(json.dumps({'messages':original}))
        saves=[]
        def save(path,state):
            saves.append(state)
            if len(saves)>1:
                raise OSError('cannot commit')
            atomic_save(path,state)
        with patch('portal_tools.assistant_chat.routes.atomic_save',side_effect=save):
            text=self.post().get_data(as_text=True)
        self.assertNotIn('"event": "done"',text)
        self.assertIn('"event": "error"',text)
        self.assertEqual(json.loads(self.path.read_text()),{'messages':original,'draft':'问题'})
        with _lock(self.path): pass

    def test_oversized_history_error_preserves_new_question_without_model_call(self):
        original=[{'role':'user','content':'旧问题'},{'role':'assistant','content':'答'*MAX_HISTORY_CHARS}]
        self.path.write_text(json.dumps({'messages':original}))
        factory_calls=[]
        self.service=ChatService(api_key='fake',base_url='',model='deepseek-v4-pro',
                                 client_factory=lambda **kwargs:factory_calls.append(kwargs))
        text=self.post(message='第二点呢？').get_data(as_text=True)
        self.assertIn('上一轮内容过长',text)
        self.assertEqual(factory_calls,[])
        self.assertEqual(json.loads(self.path.read_text()),{'messages':original,'draft':'第二点呢？'})
        with _lock(self.path): pass
