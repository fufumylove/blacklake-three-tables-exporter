"""Durable delivery, independent settings, cross-worker locking and local-time digests."""
from __future__ import annotations

import fcntl
import json
import threading
import time
from datetime import datetime

from portal_tools.dingtalk.todo import create_todo_task, complete_todo_task
from portal_tools.dingtalk.notifier import DingTalkBotConfig, send_markdown_message
from .service import TZ, TERMINAL, ready
from .permissions import internal


class DeliveryPending(Exception):
    pass


class Notifications:
    def __init__(self, store, users, todo_config, public_url, *, create=create_todo_task, close=complete_todo_task, send=send_markdown_message):
        self.store, self.users, self.todo_config, self.public_url = store, users, todo_config, public_url.rstrip('/')
        self.create, self.close, self.send = create, close, send
        self._lock=threading.Lock()
        self._thread=None

    def start(self):
        if self._thread and self._thread.is_alive(): return
        def loop():
            while True:
                try: self.tick()
                except Exception: pass  # durable attempts/errors remain visible in the admin screen
                time.sleep(30)
        self._thread=threading.Thread(target=loop,name='product-workflow-delivery',daemon=True)
        self._thread.start()

    def desired(self, project):
        result={}
        if project['status']=='closed':return result
        for s in project['steps']:
            if not s['published'] or not ready(s,project['steps']):continue
            if s['status'] in TERMINAL and not s['needs_recheck']:continue
            user=s['reviewer_id'] if s['status']=='review' else s['owner_id']
            if user:
                source=f"pw:{project['id']}:{s['id']}:{s.get('assignment_token','initial')}"
                result[source]={'user_id':user,'name':s['name'],'due':s['due'],'phase':'验收' if s['status']=='review' else '处理'}
        return result

    def tick(self, clock=None):
        if not self._lock.acquire(blocking=False):return
        try:
            with (self.store.root/'delivery.lock').open('a+b') as guard:
                try: fcntl.flock(guard.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:return
                self.schedule_digest(clock or datetime.now(TZ))
                settings=self.store.settings(private=True)
                if not settings['enabled']:return
                with self.store.connect() as db:
                    jobs=[dict(r) for r in db.execute("SELECT * FROM outbox WHERE status='pending' AND next_attempt<=? ORDER BY id LIMIT 30",(time.time(),))]
                for job in jobs:
                    try:
                        payload=json.loads(job['body'])
                        if job['kind']=='reconcile':self.reconcile(payload)
                        elif job['kind']=='group':self.group(payload,settings)
                        elif job['kind']=='digest':self.digest(payload,settings)
                        with self.store.connect(write=True) as db:db.execute("UPDATE outbox SET status='sent',error='' WHERE id=?",(job['id'],))
                    except Exception as exc:
                        # Never persist gateway exception text: it may contain signed URLs or credentials.
                        error=str(exc) if isinstance(exc,DeliveryPending) else '发送失败，稍后重试；请检查账号绑定与通知配置。'
                        with self.store.connect(write=True) as db:db.execute('UPDATE outbox SET attempts=attempts+1,next_attempt=?,error=? WHERE id=?',(time.time()+min(3600,30*2**min(job['attempts'],7)),error,job['id']))
        finally:self._lock.release()

    def reconcile(self,payload):
        p=self.store.project(payload['project_id'])
        if not p:return
        desired=self.desired(p)
        with self.store.connect() as db:
            rows=[dict(r) for r in db.execute('SELECT * FROM todos WHERE project_id=? AND closed=0',(p['id'],))]
        errors=[]
        for r in rows:
            if r['source'] not in desired:
                try:self.close_task(r)
                except DeliveryPending as exc:errors.append(str(exc))
        for source,spec in desired.items():
            try:self.create_task(source,p['id'],spec['user_id'],f"{spec['phase']} · {p['name']} / {spec['name']}",spec.get('due',''))
            except DeliveryPending as exc:errors.append(str(exc))
        with self.store.connect(write=True) as db:
            event=db.execute('SELECT body FROM events WHERE id=?',(payload['event_id'],)).fetchone()
            if event:
                body=json.loads(event['body']);action=payload['action']
                if body.get('unlocked') or action in ('submit','reject','close','configure_step','publish_group','create'):
                    recipients=[x['user_id'] for x in desired.values()]
                    self.store.enqueue(db,'group:'+str(payload['event_id']),'group',{'project_id':p['id'],'title':p['name'],'action':action,'recipients':recipients})

        if errors:raise DeliveryPending(errors[0])

    def close_task(self,row):
        config=self.todo_config()
        if not config.ready:raise DeliveryPending('钉钉应用配置缺失，待办关闭待重试。')
        result=self.close(config,task_id=row['task_id'])
        if result.status!='completed':raise DeliveryPending('钉钉待办关闭失败，等待重试。')
        with self.store.connect(write=True) as db:db.execute('UPDATE todos SET closed=1 WHERE source=?',(row['source'],))

    def create_task(self,source,project_id,user_id,subject,due=''):
        with self.store.connect() as db:
            if db.execute('SELECT 1 FROM todos WHERE source=?',(source,)).fetchone():return
        user=next((u for u in self.users() if u['id']==user_id and internal(u)),None)
        if not user or not user.get('dingtalk_unionid'):raise DeliveryPending('负责人未绑定钉钉 unionId，站内任务仍可处理。')
        config=self.todo_config()
        if not config.ready or not self.public_url.startswith('https://'):raise DeliveryPending('钉钉应用或 HTTPS 站点地址未配置。')
        due_ms=int(datetime.fromisoformat(due+'T23:59:59').replace(tzinfo=TZ).timestamp()*1000) if due else None
        result=self.create(config,source_id=source,subject=subject,detail_url=self.public_url+'/product-workflow'+('/projects/'+project_id if project_id else '?view=mine'),executor_union_ids=[user['dingtalk_unionid']],due_time_ms=due_ms)
        if result.status!='sent' or not result.task_id:raise DeliveryPending('钉钉待办创建未确认成功，等待重试。')
        with self.store.connect(write=True) as db:db.execute('INSERT OR IGNORE INTO todos VALUES(?,?,?,?,0)',(source,result.task_id,project_id,user_id))

    def group(self,payload,settings):
        if not settings['group_enabled']:return
        if not settings['group_webhook']:raise DeliveryPending('尚未配置本工具专用通知群。')
        users={u['id']:u for u in self.users() if internal(u)}
        recipients=set(payload.get('recipients',[])); at=[users[u].get('dingtalk_userid') for u in recipients if u in users and users[u].get('dingtalk_userid')]
        if any(u not in users or not users[u].get('dingtalk_userid') for u in recipients):raise DeliveryPending('群提醒接收人缺少钉钉 userId 绑定。')
        labels={'create':'项目已创建','configure_step':'任务已调整','submit':'任务已提交','reject':'验收已退回','close':'项目已结项','publish_group':'新轮次／批次已发布'}
        title=payload.get('title','逾期汇总');description=payload.get('description',labels.get(payload.get('action'),'新任务可开始'))
        # User text stays plain, not interpreted as Markdown links or mentions.
        clean=lambda s:str(s).replace('\n',' ').replace('[','（').replace(']','）').replace('@','＠').replace('<','').replace('>','')
        link=self.public_url+'/product-workflow'+('/projects/'+payload['project_id'] if payload.get('project_id') else '')
        result=self.send(DingTalkBotConfig(webhook=settings['group_webhook'],secret=settings['group_secret'],enabled=True),title='产品工作流提醒',markdown=f"### 产品工作流\n\n{clean(title)}\n\n{clean(description)}\n\n"+' '.join('@'+x for x in at)+f'\n\n[查看工作流]({link})',at_user_ids=at)
        if result.status!='sent':raise DeliveryPending('群通知发送未确认成功，等待重试。')

    def schedule_digest(self,clock):
        local=clock.astimezone(TZ)
        if local.weekday()>4 or local.hour<9:return
        key=local.date().isoformat()
        with self.store.connect(write=True) as db:self.store.enqueue(db,'digest:'+key,'digest',{'date':key})

    def digest(self,payload,settings):
        today=datetime.now(TZ).date().isoformat()
        if payload['date']!=today:return  # no delayed flood of old digests
        people={}
        for p in self.store.projects():
            if p['status']=='closed':continue
            for step in p['steps']:
                if not step['published'] or (step['status'] in TERMINAL and not step['needs_recheck']):continue
                user_id=(step['reviewer_id'] if step['status']=='review' else step['owner_id']) or p['owner_id']
                if step['due'] and step['due']<today:people.setdefault(user_id,[]).append(p['name']+' / '+step['name'])
        with self.store.connect() as db:
            previous=[dict(r) for r in db.execute("SELECT * FROM todos WHERE source LIKE 'pw-digest:%' AND closed=0") if not r['source'].startswith('pw-digest:'+today+':')]
        for r in previous:self.close_task(r)
        for user,items in people.items():self.create_task(f'pw-digest:{today}:{user}','',user,f'工作流逾期汇总：{len(items)} 项待处理')
        if people:
            with self.store.connect(write=True) as db:self.store.enqueue(db,'digest-group:'+today,'group',{'title':today+' 逾期汇总','description':f'{len(people)} 人，共 {sum(len(v) for v in people.values())} 项任务逾期。','recipients':list(people)})
