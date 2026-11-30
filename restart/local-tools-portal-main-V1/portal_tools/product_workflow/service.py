from __future__ import annotations

import copy
import hashlib
import json
import math
import uuid
from datetime import datetime, date
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit

from .store import encode
from .permissions import internal, manager, editor

TZ = ZoneInfo('Asia/Shanghai')
TERMINAL = {'completed', 'skipped'}
LABELS = {'waiting': '等待前置', 'ready': '待开始', 'in_progress': '进行中', 'review': '待验收', 'completed': '已完成', 'skipped': '已跳过'}


class Rejected(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def now():
    return datetime.now(TZ).isoformat(timespec='seconds')


def uid():
    return uuid.uuid4().hex


def text(value, limit=2000, required=False):
    result = str(value or '').strip()
    if len(result) > limit or (required and not result):
        raise Rejected('请填写有效内容，且不要超过字数限制。')
    return result


def day(value):
    value = text(value, 10)
    if value:
        try:
            date.fromisoformat(value)
        except ValueError:
            raise Rejected('日期格式应为 YYYY-MM-DD。')
    return value


def example_template():
    specs = [('需求确认','sales',[]),('产品设计','design',[0]),('报价','purchase',[0]),('打样','purchase',[1,2]),('样品确认','sales',[3]),('生产','purchase',[4]),('包装确认','design',[4]),('验货','quality',[5,6]),('出货','sales',[7])]
    return {'id':'example','version':1,'name':'产品开发到出货（示范）','owner_id':None,'created':now(), 'steps':[{'id':str(i),'name':n,'department':d,'depends':[str(j) for j in deps],'fields':[],'requires_review':n in ('样品确认','验货'),'description':'','group':'主流程'} for i,(n,d,deps) in enumerate(specs)]}


def ready(step, steps):
    lookup = {s['id']: s for s in steps}
    return all(lookup[d]['status'] in TERMINAL and not lookup[d].get('needs_recheck') for d in step['depends'])


def summary(project):
    steps = [s for s in project['steps'] if s.get('published', True)]
    active = [s for s in steps if s['status'] != 'skipped']
    return {'completed':sum(s['status']=='completed' and not s.get('needs_recheck') for s in active), 'total':len(active), 'skipped':sum(s['status']=='skipped' for s in steps), 'review':sum(s['status']=='review' for s in steps), 'overdue':sum(bool(s.get('due') and s['due'] < datetime.now(TZ).date().isoformat() and (s['status'] not in TERMINAL or s.get('needs_recheck'))) for s in steps), 'blocked':sum(bool(s.get('blocked') or s.get('needs_recheck')) for s in steps), 'rework':sum(bool(s.get('rework_of')) for s in steps), 'late_completed':sum(bool(s['status']=='completed' and s.get('due') and s.get('completed','')[:10]>s['due']) for s in steps)}


def validate_graph(steps):
    if len(steps) > 300:
        raise Rejected('单个项目最多 300 个步骤。')
    lookup = {s['id']:s for s in steps}
    visiting, done = set(), set()
    def visit(key):
        if key in visiting:
            raise Rejected('前置步骤形成循环，请调整。')
        if key in done:
            return
        if key not in lookup:
            raise Rejected('前置步骤不存在或不属于本项目。')
        visiting.add(key)
        for dep in lookup[key]['depends']:
            visit(dep)
        visiting.remove(key)
        done.add(key)
    for key in lookup:
        visit(key)


def validate_fields(fields):
    if not isinstance(fields, list) or len(fields)>40:
        raise Rejected('每步最多配置 40 个字段。')
    result=[]
    for f in fields:
        if not isinstance(f, dict) or f.get('type') not in ('text','number','date','select','multiselect'):
            raise Rejected('字段类型无效。')
        key=text(f.get('id') or uid(), 64, True)
        options=f.get('options',[])
        if not isinstance(options,list) or len(options)>50:
            raise Rejected('选项格式无效。')
        options=list(dict.fromkeys(text(x,120,True) for x in options))
        if f['type'] in ('select','multiselect') and not options:
            raise Rejected('选择字段需要至少一个选项。')
        result.append({'id':key,'name':text(f.get('name'),100,True),'type':f['type'],'required':bool(f.get('required')),'options':options})
    if len({f['id'] for f in result}) != len(result):
        raise Rejected('字段标识不能重复。')
    return result


def validate_values(step, required=False):
    known={f['id'] for f in step['fields']}
    if set(step['values'])-known:
        raise Rejected('填写了不存在的字段，请刷新。')
    for f in step['fields']:
        v=step['values'].get(f['id'])
        empty=v is None or v=='' or v==[]
        if empty:
            if required and f['required']:
                raise Rejected('请填写必填项：'+f['name'])
            continue
        if f['type']=='number':
            try:
                if isinstance(v,bool) or not math.isfinite(float(v)): raise ValueError()
            except (ValueError,TypeError): raise Rejected(f['name']+'必须是有效数字。')
        elif f['type']=='date': day(v)
        elif f['type']=='select' and v not in f['options']: raise Rejected('请选择有效选项。')
        elif f['type']=='multiselect' and (not isinstance(v,list) or any(x not in f['options'] for x in v)): raise Rejected('请选择有效选项。')
        elif f['type']=='text': text(v,10000)


class Service:
    def __init__(self, store, users):
        self.store, self.users = store, users

    def person(self, value, required=False):
        if not value:
            if required: raise Rejected('请指定负责人。')
            return None
        try: value=int(value)
        except (ValueError,TypeError): raise Rejected('人员无效。')
        if not any(u['id']==value and internal(u) for u in self.users()):
            raise Rejected('请选择有效的内部员工。')
        return value

    def step(self, spec, *, template=False):
        from department_catalog import DEPARTMENT_MAP
        department=spec.get('department','other')
        if department not in DEPARTMENT_MAP: raise Rejected('部门不存在。')
        collaborators=spec.get('collaborators',[])
        if not isinstance(collaborators,list): raise Rejected('协作人员格式无效。')
        return {'id':uid(),'name':text(spec.get('name'),120,True),'department':department,'owner_id':self.person(spec.get('owner_id')), 'collaborators':list(dict.fromkeys(self.person(x,True) for x in collaborators)), 'reviewer_id':self.person(spec.get('reviewer_id')), 'requires_review':bool(spec.get('requires_review')), 'due':day(spec.get('due')), 'depends':list(dict.fromkeys(spec.get('depends',[]))), 'description':text(spec.get('description'),10000), 'fields':validate_fields(spec.get('fields',[])), 'values':{},'notes':[], 'status':'waiting','blocked':'','group':text(spec.get('group') or '主流程',120),'published':not template,'needs_recheck':False,'created':now(),'started':'','completed':''}

    def command(self, actor, request_id, action, payload, project_id=None, expected=None):
        if not internal(actor): raise Rejected('仅内部员工可访问。',403)
        request_id=text(request_id,100,True)
        fingerprint=hashlib.sha256(encode([action,payload,project_id,expected]).encode()).hexdigest()
        with self.store.connect(write=True) as db:
            receipt=db.execute('SELECT * FROM receipts WHERE actor_id=? AND request_id=?',(actor['id'],request_id)).fetchone()
            if receipt:
                if receipt['fingerprint']!=fingerprint: raise Rejected('重复请求内容不一致。',409)
                return json.loads(receipt['result'])
            project=None
            if project_id:
                row=db.execute('SELECT * FROM projects WHERE id=?',(project_id,)).fetchone()
                if not row: raise Rejected('项目不存在。',404)
                project=json.loads(row['body'])
                if expected != row['revision']: raise Rejected('其他同事已更新，请刷新后重试。',409)
                if project['status']=='closed' and action!='save_template': raise Rejected('项目已经结项。')
            before=copy.deepcopy(project)
            result=self.apply(db,actor,action,payload,project)
            project=result.pop('_project', project)
            if project:
                old_steps={s['id']:s for s in (before or {}).get('steps',[])}
                validate_graph(project['steps'])
                published={s['id'] for s in project['steps'] if s['published']}
                if any(s['published'] and set(s['depends'])-published for s in project['steps']): raise Rejected('已发布步骤不能依赖尚未发布的批次。')
                # Propagate invalidated prerequisites to every started descendant, regardless of display order.
                for _ in project['steps']:
                    changed=False
                    for candidate in project['steps']:
                        if candidate['status'] not in ('waiting','ready','skipped') and not candidate['needs_recheck'] and not ready(candidate,project['steps']):
                            candidate['needs_recheck']=True;changed=True
                    if not changed:break
                for s in project['steps']:
                    if s['status'] in ('waiting','ready'):
                        s['status']='ready' if s['published'] and ready(s,project['steps']) else 'waiting'
                    elif s['status']!='skipped' and not ready(s,project['steps']):
                        s['needs_recheck']=True
                    previous=old_steps.get(s['id'],{})
                    assignment=lambda x:(x.get('owner_id'),x.get('reviewer_id') if x.get('status')=='review' else None,x.get('status')=='review',x.get('needs_recheck'),x.get('published'),x.get('due'))
                    if assignment(s)!=assignment(previous) or not s.get('assignment_token'): s['assignment_token']=uid()[:12]
                    if s['status']=='ready' and old_steps.get(s['id'],{}).get('status')!='ready':
                        result.setdefault('unlocked',[]).append(s['id'])
                project['revision']=(before or {}).get('revision',0)+1
                project['updated']=now()
                db.execute('INSERT INTO projects VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,body=excluded.body',(project['id'],project['revision'],encode(project)))
                event_body={'action':action,'payload':payload,'before':before,'after':project,'progress_before':summary(before) if before else None,'progress_after':summary(project),'actor_name':actor.get('display_name') or actor.get('username'),'unlocked':result.get('unlocked',[])}
                event=db.execute('INSERT INTO events(project_id,actor_id,kind,created,body) VALUES(?,?,?,?,?)',(project['id'],actor['id'],action,now(),encode(event_body))).lastrowid
                recipients={project['owner_id']}
                for s in project['steps']:
                    recipients.update(x for x in [s.get('owner_id'),s.get('reviewer_id'),*s['collaborators']] if x)
                for user in recipients: db.execute('INSERT INTO inbox(user_id,event_id) VALUES(?,?)',(user,event))
                self.store.enqueue(db,f'event:{event}','reconcile',{'project_id':project['id'],'event_id':event,'action':action})
                result.update(project_id=project['id'],revision=project['revision'])
            db.execute('INSERT INTO receipts VALUES(?,?,?,?)',(actor['id'],request_id,fingerprint,encode(result)))
            return result

    def apply(self,db,actor,action,data,p):
        if action=='create':
            if p: raise Rejected('无效创建请求。')
            ident=uid()
            p={'id':ident,'number':'PW-'+datetime.now(TZ).strftime('%Y%m%d')+'-'+ident[:8].upper(),'name':text(data.get('name'),160,True),'customer':text(data.get('customer'),160),'product_code':text(data.get('product_code'),120),'description':text(data.get('description'),10000),'owner_id':self.person(data.get('owner_id') or actor['id'],True),'due':day(data.get('due')),'links':self.links(data.get('links',[])),'status':'active','created':now(),'updated':now(),'revision':0,'steps':[]}
            if data.get('template_id'):
                row=db.execute('SELECT body FROM templates WHERE id=? AND version=?',(data['template_id'],data.get('template_version'))).fetchone()
                if not row: raise Rejected('模板版本不存在。')
                t=json.loads(row['body']); mapping={s['id']:uid() for s in t['steps']}
                for spec in t['steps']:
                    s=self.step(spec);s.update(id=mapping[spec['id']],depends=[mapping[x] for x in spec['depends']]);p['steps'].append(s)
                p['template']={'id':t['id'],'version':t['version']}
            return {'_project':p}
        if action=='template_update':
            ident=text(data.get('template_id'),64,True)
            row=db.execute('SELECT version,body FROM templates WHERE id=? ORDER BY version DESC LIMIT 1',(ident,)).fetchone()
            if not row: raise Rejected('模板不存在。',404)
            previous=json.loads(row['body'])
            if actor.get('role')!='admin' and previous['owner_id']!=actor['id']: raise Rejected('仅模板创建人和管理员可编辑模板。',403)
            if data.get('template_expected_version')!=row['version']: raise Rejected('模板已更新，请刷新。',409)
            specs=data.get('steps')
            if not isinstance(specs,list) or not specs: raise Rejected('模板至少需要一个步骤。')
            steps=[]
            for spec in specs:
                cleaned=self.step({**spec,'owner_id':None,'reviewer_id':None,'collaborators':[],'due':''})
                steps.append({k:cleaned[k] for k in ('name','department','description','fields','requires_review','group','depends')}|{'id':text(spec.get('id'),64,True)})
            if len({s['id'] for s in steps})!=len(steps): raise Rejected('步骤标识不能重复。')
            validate_graph(steps)
            t={'id':ident,'version':row['version']+1,'name':text(data.get('name'),160,True),'owner_id':previous['owner_id'],'created':now(),'steps':steps}
            db.execute('INSERT INTO templates VALUES(?,?,?)',(ident,t['version'],encode(t)))
            db.execute('INSERT INTO events(project_id,actor_id,kind,created,body) VALUES(?,?,?,?,?)',('',actor['id'],'template_update',now(),encode({'before':previous,'after':t})))
            return {'template_id':ident,'template_version':t['version']}
        if not p: raise Rejected('请指定项目。')
        manages=manager(actor,p)
        if action in ('project_update','add_step','configure_step','skip','copy_steps','publish_group','close','save_template') and not manages:
            raise Rejected('只有项目负责人和管理员可以调整流程。',403)
        if action=='project_update':
            for k in ('name','customer','product_code','description'):
                if k in data: p[k]=text(data[k],10000 if k=='description' else 160,k=='name')
            if 'owner_id' in data: p['owner_id']=self.person(data['owner_id'],True)
            if 'due' in data: p['due']=day(data['due'])
            if 'links' in data: p['links']=self.links(data['links'])
        elif action=='add_step': p['steps'].append(self.step(data))
        elif action=='copy_steps':
            selected=set(data.get('step_ids',[])); source=[s for s in p['steps'] if s['id'] in selected]
            if not source or len(source)!=len(selected): raise Rejected('请选择本项目中的步骤。')
            mapping={s['id']:uid() for s in source}; group=text(data.get('group'),120,True)
            if any(s['group']==group for s in p['steps']): raise Rejected('轮次／批次名称已存在。')
            for old in source:
                s=self.step(old,template=True);s.update(id=mapping[old['id']],group=group,depends=[mapping[d] for d in old['depends'] if d in mapping],external_candidates=[d for d in old['depends'] if d not in mapping],rework_of=old['id'] if data.get('rework') else None)
                s['due']='';p['steps'].append(s)
        elif action=='publish_group':
            group=[s for s in p['steps'] if s['group']==data.get('group') and not s['published']]
            if not group or not data.get('confirm_external'): raise Rejected('请检查并确认组外前置步骤。')
            for s in group:
                if not s['owner_id'] or (s['requires_review'] and not s['reviewer_id']): raise Rejected('发布前请指定负责人和必要的验收人。')
                s['published']=True;s.pop('external_candidates',None)
        elif action=='close':
            if not p['steps'] or any(not s['published'] or s['status'] not in TERMINAL or s['needs_recheck'] for s in p['steps']): raise Rejected('请先完成所有步骤和待复核项。')
            p['status']='closed';p['closed']=now();p['completion_summary']=summary(p)
        elif action=='save_template':
            if p['status']!='closed': raise Rejected('项目结项后才能沉淀为模板。')
            ident=data.get('template_id') or uid()
            latest=db.execute('SELECT version,body FROM templates WHERE id=? ORDER BY version DESC LIMIT 1',(ident,)).fetchone()
            if latest:
                old=json.loads(latest['body'])
                if actor.get('role')!='admin' and old['owner_id']!=actor['id']: raise Rejected('只有模板创建人或管理员能发布新版本。',403)
                if data.get('template_expected_version')!=latest['version']: raise Rejected('模板已经更新，请刷新。',409)
            selected=[s for s in p['steps'] if s['status']!='skipped']
            if not selected: raise Rejected('没有可保存的执行步骤。')
            selected_ids={s['id'] for s in selected}
            lookup={s['id']:s for s in p['steps']}
            def retained_deps(s):
                result=[]
                for d in s['depends']:
                    result.extend([d] if d in selected_ids else retained_deps(lookup[d]))
                return list(dict.fromkeys(result))
            t={'id':ident,'version':latest['version']+1 if latest else 1,'name':text(data.get('name'),160,True),'owner_id':json.loads(latest['body'])['owner_id'] if latest else actor['id'],'created':now(),'steps':[{k:copy.deepcopy(s[k]) for k in ('id','name','department','description','fields','requires_review','group')} | {'depends':retained_deps(s)} for s in selected]}
            db.execute('INSERT INTO templates VALUES(?,?,?)',(ident,t['version'],encode(t)))
            return {'template_id':ident,'template_version':t['version']}
        else:
            s=next((s for s in p['steps'] if s['id']==data.get('step_id')),None)
            if not s: raise Rejected('步骤不存在。',404)
            if action=='configure_step':
                if s['status'] in TERMINAL: raise Rejected('已结束的步骤请通过新建返工轮次调整。')
                spec=s|data; clean=self.step(spec)
                if s['status']=='review': s['status']='in_progress'
                if any(x['id'] in s['depends'] and not x['published'] for x in p['steps']) and s['published']: raise Rejected('已发布步骤不能依赖尚未发布的批次。')
                for k in ('name','department','owner_id','collaborators','reviewer_id','requires_review','due','depends','description','group','fields'): s[k]=clean[k]
                s['values']={k:v for k,v in s['values'].items() if k in {f['id'] for f in s['fields']}}
                validate_values(s)
            elif action=='skip':
                if s['status']=='completed': raise Rejected('已完成的步骤不能跳过。')
                s.update(status='skipped',skip_reason=text(data.get('reason'),2000,True),needs_recheck=False,completed=now())
            elif action=='update':
                if not editor(actor,p,s): raise Rejected('没有更新此步骤的权限。',403)
                if s['status'] in TERMINAL or s['status']=='review': raise Rejected('当前状态不能更新任务内容。')
                if not s['published'] or not ready(s,p['steps']): raise Rejected('请先完成前置步骤并发布此批次。')
                s['values']=data.get('values',s['values'])
                if not isinstance(s['values'],dict): raise Rejected('字段内容格式无效。')
                validate_values(s)
                s['blocked']=text(data.get('blocked',s['blocked']))
                note=text(data.get('note'),10000)
                if note:s['notes'].append({'actor_id':actor['id'],'created':now(),'text':note})
                s['status']='in_progress';s['started']=s['started'] or now()
            elif action in ('submit','approve','reject','recheck'):
                if action=='submit' and actor['id']!=s['owner_id']: raise Rejected('请由主负责人提交完成。',403)
                if action in ('approve','reject') and actor['id']!=s['reviewer_id']: raise Rejected('请由指定验收人处理。',403)
                if action=='recheck' and not (manages or actor['id']==s['owner_id']): raise Rejected('无复核权限。',403)
                if not s['published'] or not ready(s,p['steps']): raise Rejected('前置步骤尚未完成。')
                if action=='recheck':
                    if not s['needs_recheck']: raise Rejected('此步骤不需要复核。')
                    s['needs_recheck']=False
                    if s['status']=='completed' and s['requires_review']: s['status']='review';s['completed']=''
                elif action=='reject':
                    if s['status']!='review': raise Rejected('步骤不在待验收状态。')
                    reason=text(data.get('reason'),2000,True);s['notes'].append({'actor_id':actor['id'],'created':now(),'text':'验收退回：'+reason});s['status']='in_progress'
                else:
                    if s['blocked'] or s['needs_recheck']: raise Rejected('请先解除阻塞或完成复核。')
                    if action=='submit' and s['status'] not in ('ready','in_progress'): raise Rejected('当前状态不能提交。')
                    if action=='approve' and s['status']!='review': raise Rejected('步骤不在待验收状态。')
                    validate_values(s,True)
                    if s['requires_review'] and not s['reviewer_id']: raise Rejected('请先指定验收人。')
                    s['started']=s['started'] or now()
                    s['status']='review' if action=='submit' and s['requires_review'] else 'completed'
                    if s['status']=='completed':s['completed']=now()
            elif action=='attachment':
                if not editor(actor,p,s): raise Rejected('没有上传权限。',403)
                if s['status'] in TERMINAL or s['status']=='review': raise Rejected('已提交的步骤不能追加附件。')
                db.execute('INSERT INTO attachments VALUES(?,?,?,?,?,?,?)',(data['attachment_id'],p['id'],s['id'],data['name'],data['size'],actor['id'],now()))
            else: raise Rejected('不支持的操作。')
        return {}

    @staticmethod
    def links(values):
        if not isinstance(values,list) or len(values)>30: raise Rejected('关联资料格式无效。')
        result=[]
        for value in values:
            label=text(value.get('label'),160,True);url=text(value.get('url'),2000)
            if url and (urlsplit(url).scheme not in ('https','http') or not urlsplit(url).netloc): raise Rejected('资料链接必须为完整的 http/https 地址；只有单号时可留空。')
            result.append({'label':label,'url':url})
        return result
