from __future__ import annotations

import hashlib
import fcntl
import io
import json
import re
import tempfile
import time
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest.mock import patch

from flask import Flask, g, request
from pypdf import PdfReader, PdfWriter

from portal_tools.shared_files.permissions import Access
from portal_tools.shared_files.preview import PreviewService, generation
from portal_tools.shared_files.preview_worker import run as run_preview
from portal_tools.shared_files.routes import create_blueprint
from portal_tools.shared_files.store import FileLibraryError, Store

ROOT = Path(__file__).resolve().parents[1]
DEPARTMENTS = [{"id":"design", "name":"设计"}, {"id":"sales", "name":"营销"}]
USERS = {
    1: {"id":1,"username":"admin","display_name":"总管理员","account_type":"internal","role":"admin","department_id":""},
    2: {"id":2,"username":"owner","display_name":"设计同事","account_type":"internal","role":"user","department_id":"design"},
    3: {"id":3,"username":"sales","display_name":"营销同事","account_type":"internal","role":"user","department_id":"sales"},
    4: {"id":4,"username":"manager","display_name":"部门管理员","account_type":"internal","role":"user","department_id":"design"},
    5: {"id":5,"username":"peer","display_name":"设计同事二","account_type":"internal","role":"user","department_id":"design"},
    6: {"id":6,"username":"guest","display_name":"游客","account_type":"guest","role":"admin","department_id":"design"},
    7: {"id":7,"username":"disabled","account_type":"internal","role":"user","department_id":"design","is_active":False},
    8: {"id":8,"username":"unassigned","account_type":"internal","role":"user","department_id":""},
}


class SharedFilesTests(unittest.TestCase):
    def setUp(self):
        self.worker_start = PreviewService.ensure_worker
        self.worker_patch = patch.object(PreviewService, 'ensure_worker')
        self.worker_mock = self.worker_patch.start()
        self.addCleanup(self.worker_patch.stop)
        self.temp = tempfile.TemporaryDirectory(prefix="shared-files-test-")
        self.store = Store(Path(self.temp.name) / "shared_files")
        self.store.initialize(DEPARTMENTS)
        self.preview = PreviewService(self.store)
        self.app = Flask(__name__, template_folder=str(ROOT / "templates"), static_folder=str(ROOT / "static"))
        self.app.config.update(TESTING=True, SECRET_KEY="shared-files-unit-test", MAX_CONTENT_LENGTH=4*1024*1024)
        self.app.before_request(self.actor)
        for endpoint in ("index","favicon","account_workbench","account_history","admin_users","account_password","logout","login","account_tool_pin"):
            self.app.add_url_rule('/stub/'+endpoint, endpoint, lambda: 'stub')
        self.app.register_blueprint(create_blueprint(store=self.store,current_user=lambda:g.actor,users=lambda:list(USERS.values()),departments=DEPARTMENTS,
            context=lambda:{"company_name":"测试工具站","auth_user":g.actor,"auth_is_admin":g.actor.get("role")=="admin" if g.actor else False,"auth_is_guest":False},
            csrf_token=lambda:'test-csrf',max_upload_bytes=3*1024*1024))
        self.client=self.app.test_client()
        self.folder=self.store.create(USERS[2],"dept-design","设计资料")[0]

    def tearDown(self):
        self.temp.cleanup()

    def actor(self):
        g.actor=USERS.get(int(request.headers.get('X-Test-Actor',2)))

    def get(self,path,uid=2):
        response = self.client.get('/shared-files'+path,headers={'X-Test-Actor':str(uid)}, buffered=True)
        response.close()
        return response

    def post(self,path,payload=None,uid=2):
        return self.client.post('/shared-files'+path,json=payload or {},headers={'X-Test-Actor':str(uid),'X-CSRF-Token':'test-csrf'})

    def upload(self,name='hello.txt',content=b'hello',parent=None,uid=2,token=None):
        return self.client.post('/shared-files/api/upload',data={'file':(io.BytesIO(content),name),'parent_id':parent or self.folder,'upload_token':token or uuid.uuid4().hex},headers={'X-Test-Actor':str(uid),'X-CSRF-Token':'test-csrf'})

    def node(self,nid):
        with self.store.connect() as db:return self.store.snapshot(db,USERS[1]).nodes[nid]

    def acl(self,nid,people=(),departments=(),everyone=False,uid=2):
        return self.post(f'/api/nodes/{nid}/permissions',{'mode':'custom','users':list(people),'departments':list(departments),'all':everyone},uid)

    def converted(self,nid):
        node=self.node(nid)
        with self.store.connect(write=True) as db:
            db.execute("INSERT OR REPLACE INTO previews(node_id,generation,state,updated_at) VALUES(?,?,'queued',?)",(nid,generation(node),time.time()))
        run_preview(self.store.root,nid,generation(node))
        return self.preview.status(self.node(nid))

    def pdf(self):
        buffer=io.BytesIO();writer=PdfWriter();writer.add_blank_page(width=300,height=300);writer.write(buffer);return buffer.getvalue()

    def test_batch_move_tree_and_duplicate_names(self):
        child = self.upload().json['id']
        target = self.store.create(USERS[2], 'public', '目标')[0]
        self.store.create(USERS[2], target, '设计资料')
        result = self.post('/api/batch', {'operation':'move','ids':[self.folder,child,self.folder], 'parent_id':target})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json['count'], 1)
        self.assertEqual(self.node(self.folder)['name'], '设计资料 (2)')
        self.assertEqual(self.node(child)['category'], 'public')
        self.assertEqual(self.node(child)['parent_id'], self.folder)
        self.assertEqual(self.get(f'/files/{child}/download', 3).data, b'hello')
        self.assertEqual(self.post('/api/batch', {'operation':'move','ids':[self.folder], 'parent_id':target}).status_code, 200)

    def test_batch_validation_is_atomic(self):
        child = self.upload().json['id']
        foreign = self.upload(uid=5).json['id']
        for operation in ['move', 'delete']:
            result = self.post('/api/batch', {'operation':operation,'ids':[child,foreign], 'parent_id':'public'})
            self.assertEqual(result.status_code, 404)
            self.assertEqual(self.node(child)['parent_id'], self.folder)
            self.assertIsNone(self.node(child)['deleted_at'])
            result = self.post('/api/batch', {'operation':operation,'ids':[self.folder], 'parent_id':'public'})
            self.assertEqual(result.status_code, 403)
        for ids in [[], ['../private'], ['public'], [child]*201, [3], 'bad']:
            self.assertGreaterEqual(self.post('/api/batch', {'operation':'delete','ids':ids}).status_code,400)
        self.assertEqual(self.client.post('/shared-files/api/batch',json={'operation':'delete','ids':[child]}).status_code,403)
        self.assertEqual(self.post('/api/batch', {'operation':'delete','ids':[child]},6).status_code,403)
        self.assertIsNone(self.node(child)['deleted_at'])

    def test_move_cycle_denied_target_and_preserves_custom_acl(self):
        child = self.store.create(USERS[2], self.folder, '子目录')[0]
        self.acl(child, people=[3])
        for target in [self.folder, child, 'dept-sales', '../private']:
            self.assertGreaterEqual(self.post('/api/batch', {'operation':'move','ids':[self.folder], 'parent_id':target}).status_code,400)
        acl = self.node(child)['acl']
        self.assertEqual(self.post('/api/batch', {'operation':'move','ids':[child], 'parent_id':'public'}).status_code,200)
        self.assertEqual(self.node(child)['acl'],acl)
        folders = self.get('/api/move-folders').json['folders']
        self.assertNotIn('dept-sales', [n['id'] for n in folders])

    def test_batch_delete_restore_independent_groups(self):
        child = self.upload().json['id']
        other = self.store.create(USERS[2], 'dept-design', '另一个')[0]
        result = self.post('/api/batch', {'operation':'delete','ids':[self.folder, child, other]})
        self.assertEqual(result.status_code,200)
        self.assertEqual(result.json['count'],2)
        self.assertEqual(self.post(f'/api/nodes/{self.folder}/restore').status_code,200)
        self.assertIsNone(self.node(child)['deleted_at'])
        self.assertIsNotNone(self.node(other)['deleted_at'])

    def test_bootstrap_is_idempotent(self):
        self.store.initialize(DEPARTMENTS)
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM nodes WHERE is_root=1').fetchone()[0],3)

    def test_department_directory_visible_without_granting_content_access(self):
        private = self.upload(parent='dept-design').json['id']
        for uid in (3, 8):
            response = self.get('/api/entries?folder=dept-design', uid)
            self.assertEqual(response.status_code, 200)
            data = response.json
            self.assertEqual({n['id'] for n in data['roots']}, {'public', 'dept-design', 'dept-sales'})
            self.assertEqual(data['items'], [])
            self.assertEqual(data['total'], 0)
            self.assertFalse(data['folder']['can_upload'])
            self.assertFalse(data['folder']['can_manage'])
            self.assertNotIn('acl', data['folder'])
            self.assertEqual(data['breadcrumbs'], [{'id': 'dept-design', 'name': '设计'}])
            self.assertEqual(self.get('/files/' + private + '/download', uid).status_code, 404)
            self.assertEqual(self.get('/files/dept-design/download', uid).status_code, 404)
            self.assertEqual(self.post('/api/folders', {'parent_id': 'dept-design', 'name': '禁止创建'}, uid).status_code, 404)
            self.assertEqual(self.upload(parent='dept-design', uid=uid).status_code, 404)
            self.assertEqual(self.get('/api/entries?folder=' + self.folder, uid).status_code, 404)
        for uid in (6, 7, 999):
            self.assertEqual(self.get('/api/entries?folder=dept-design', uid).status_code, 403)

    def test_department_listing_includes_only_authorized_children_and_revokes_immediately(self):
        shared = self.upload(name='shared.txt', parent='dept-design').json['id']
        self.upload(name='private.txt', parent='dept-design')
        self.acl(shared, people=[3])
        listing = self.get('/api/entries?folder=dept-design', 3).json
        self.assertEqual([n['id'] for n in listing['items']], [shared])
        self.assertFalse(listing['folder']['can_upload'])
        self.assertFalse(listing['items'][0]['can_manage'])
        self.acl(shared)
        self.assertEqual(self.get('/api/entries?folder=dept-design', 3).json['items'], [])
        self.assertEqual(self.get('/api/entries?folder=dept-design&q=private', 3).json['items'], [])

    def test_department_manager_has_file_management_without_appointment_privilege(self):
        self.post('/api/managers', {'department':'design', 'user_id':4, 'enabled':True}, 1)
        listing = self.get('/api/entries?folder=dept-design', 4).json
        self.assertTrue(listing['folder']['can_manage'])
        self.assertTrue(listing['folder']['can_upload'])
        self.assertTrue(all(n['can_manage'] for n in listing['items']))
        self.assertFalse(listing['is_admin'])
        self.assertEqual(listing['managers'], [])
        self.assertEqual(self.post('/api/managers', {'department':'sales', 'user_id':4, 'enabled':True}, 4).status_code, 403)
        self.assertFalse(self.get('/api/entries?folder=dept-sales', 4).json['folder']['can_manage'])

    def test_employee_page_and_detail_render(self):
        self.assertEqual(self.get('').status_code,200)
        nid=self.upload().json['id']
        response=self.get('/files/'+nid)
        self.assertEqual(response.status_code,200)
        self.assertIn('下载原文件',response.text)

    def test_detail_links_target_lists_and_accessible_parent(self):
        nid = self.upload().json['id']
        page = self.get('/files/' + nid).text
        self.assertIn(f'href="/shared-files?view=folder&amp;folder={self.folder}"', page)
        self.assertIn('返回上一层', page)
        for view in ('shared', 'mine', 'trash'):
            self.assertIn(f'href="/shared-files?view={view}"', page)
        self.acl(nid, people=[3])
        shared = self.get('/files/' + nid, 3).text
        self.assertIn('返回分享给我', shared)
        self.assertNotIn(f'folder={self.folder}', shared)

    def test_folder_upload_retries_reuse_parents_and_keep_names(self):
        token = uuid.uuid4().hex
        data = {'parent_id': self.folder, 'name': '子目录', 'upload_token': token}
        first = self.post('/api/folders', data)
        again = self.post('/api/folders', data)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.json['id'], again.json['id'])
        parent = first.json['id']
        nid = self.upload('中文 #（样张）.txt', parent=parent).json['id']
        self.assertEqual(self.node(nid)['parent_id'], parent)
        self.assertEqual(self.node(nid)['name'], '中文 #（样张）.txt')
        self.assertEqual(self.get(f'/files/{nid}/download', 5).status_code, 200)
        self.assertEqual(self.get(f'/files/{nid}/download', 3).status_code, 404)
        self.assertEqual(self.post('/api/folders', {**data, 'name': '不同目录'}).status_code, 409)

    def test_trash_department_manager_cannot_restore_other_department(self):
        self.post('/api/managers', {'department': 'design', 'user_id': 4, 'enabled': True}, 1)
        own_department = self.upload().json['id']
        other_department = self.upload(parent='dept-sales', uid=3).json['id']
        for nid in (own_department, other_department):
            self.assertEqual(self.post(f'/api/nodes/{nid}/delete', uid=1).status_code, 200)
        items = self.get('/api/entries?view=trash', 4).json['items']
        self.assertEqual([item['id'] for item in items], [own_department])
        self.assertEqual(self.post(f'/api/nodes/{other_department}/restore', uid=4).status_code, 404)
        self.assertEqual(self.post(f'/api/nodes/{own_department}/restore', uid=4).status_code, 200)

    def test_default_department_and_public_access(self):
        nid=self.upload().json['id']
        self.assertEqual(self.get(f'/files/{nid}/download',5).data,b'hello')
        self.assertEqual(self.get(f'/files/{nid}/download',3).status_code,404)
        self.assertEqual(self.get(f'/files/{nid}/download',8).status_code,404)
        public=self.upload(parent='public').json['id']
        self.assertEqual(self.get(f'/files/{public}/download',8).status_code,200)
        self.assertEqual(self.upload(parent='public',uid=8).status_code,201)

    def test_anonymous_guest_invalid_and_disabled_denied(self):
        nid=self.upload(parent='public').json['id']
        for uid in (0,6,7):
            for path in ('','/api/entries',f'/files/{nid}/download',f'/files/{nid}/preview-content'):
                with self.subTest(uid=uid,path=path):self.assertEqual(self.get(path,uid).status_code,403)

    def test_csrf_and_invalid_json_leave_state_unchanged(self):
        self.assertEqual(self.client.post('/shared-files/api/folders',json={'parent_id':self.folder,'name':'bad'}).status_code,403)
        self.assertEqual(self.client.post('/shared-files/api/folders',data='[]',content_type='application/json',headers={'X-CSRF-Token':'test-csrf'}).status_code,400)
        self.assertEqual(self.get('/api/entries?folder='+self.folder).json['total'],0)

    def test_direct_share_hides_parent_and_search_counts(self):
        nid=self.upload('only-me.txt').json['id']
        hidden=self.upload('secret.txt').json['id']
        self.assertEqual(self.acl(nid,people=[3]).status_code,200)
        result=self.get('/api/entries?view=shared',3).json
        self.assertEqual([n['id'] for n in result['items']],[nid])
        self.assertNotIn('设计资料',json.dumps(result,ensure_ascii=False))
        self.assertNotIn(hidden,json.dumps(result))
        self.assertEqual(self.get('/api/entries?folder='+self.folder,3).status_code,404)
        self.assertEqual(self.get('/api/entries?q=secret',3).json['total'],0)
        self.assertEqual(self.get(f'/files/{nid}/download',3).status_code,200)

    def test_folder_share_enables_cross_department_upload(self):
        self.acl(self.folder,departments=['sales'])
        self.assertEqual(self.upload(uid=3).status_code,201)

    def test_inheritance_updates_only_inherited_nodes(self):
        inherited=self.upload('inherited.txt').json['id']; custom=self.upload('custom.txt').json['id']
        self.acl(custom,people=[5]);self.acl(self.folder,people=[3])
        self.assertEqual(self.get(f'/files/{inherited}/download',3).status_code,200)
        self.assertEqual(self.get(f'/files/{custom}/download',3).status_code,404)
        self.assertEqual(self.get(f'/files/{custom}/download',5).status_code,200)
        self.assertEqual(self.post(f'/api/nodes/{custom}/permissions',{'mode':'inherit'}).status_code,200)
        self.assertEqual(self.get(f'/files/{custom}/download',3).status_code,200)

    def test_public_cannot_be_made_private(self):
        nid=self.upload(parent='public').json['id']
        for target in ('public',nid):self.assertEqual(self.acl(target,uid=1).status_code,400)
        self.assertEqual(self.get(f'/files/{nid}/download',3).status_code,200)

    def test_manager_appointment_and_scope_and_revocation(self):
        nid=self.upload().json['id'];self.acl(nid)
        self.assertEqual(self.post('/api/managers',{'department':'design','user_id':4,'enabled':True},2).status_code,403)
        self.assertEqual(self.post('/api/managers',{'department':'design','user_id':4,'enabled':True},1).status_code,200)
        self.assertEqual(self.get(f'/files/{nid}/download',4).status_code,200)
        self.assertEqual(self.acl(nid,people=[3],uid=4).status_code,200)
        sales=self.upload(parent='dept-sales',uid=3).json['id']
        self.assertEqual(self.get(f'/files/{sales}/download',4).status_code,404)
        self.assertEqual(self.acl(sales,uid=4).status_code,404)
        self.post('/api/managers',{'department':'design','user_id':4,'enabled':False},1)
        self.assertEqual(self.get(f'/files/{nid}/download',4).status_code,404)
        self.assertEqual(self.get(f'/files/{nid}/download',1).status_code,200)

    def test_creator_and_managers_cannot_be_excluded(self):
        nid=self.upload().json['id'];self.acl(nid,uid=1)
        self.assertEqual(self.get(f'/files/{nid}/download',2).status_code,200)
        self.assertEqual(self.get(f'/files/{nid}/download',5).status_code,404)

    def test_non_owner_cannot_mutate_file(self):
        nid=self.upload().json['id']
        for action in ('delete','rename','permissions'):
            payload={'name':'new.txt'} if action=='rename' else {'mode':'custom','users':[]} if action=='permissions' else {}
            self.assertEqual(self.post(f'/api/nodes/{nid}/{action}',payload,5).status_code,404)

    def test_delete_folder_with_others_is_atomic(self):
        own=self.upload().json['id'];other=self.upload(uid=5).json['id']
        self.assertEqual(self.post(f'/api/nodes/{self.folder}/delete').status_code,403)
        self.assertIsNone(self.node(own)['deleted_at']);self.assertIsNone(self.node(other)['deleted_at'])
        self.assertEqual(self.post(f'/api/nodes/{self.folder}/delete',uid=1).status_code,200)
        self.assertEqual(self.get(f'/files/{own}/download').status_code,404)

    def test_trash_restore_parent_and_prior_deletion(self):
        nid=self.upload('old.txt').json['id'];self.post(f'/api/nodes/{nid}/delete')
        newer=self.upload('new.txt').json['id'];self.post(f'/api/nodes/{self.folder}/delete')
        self.assertEqual(self.post(f'/api/nodes/{newer}/restore').status_code,400)
        self.assertEqual(self.post(f'/api/nodes/{self.folder}/restore').status_code,200)
        self.assertEqual(self.get(f'/files/{newer}/download').status_code,200)
        self.assertEqual(self.get(f'/files/{nid}/download').status_code,404)
        self.assertEqual(self.post(f'/api/nodes/{nid}/restore').status_code,200)

    def test_ordinary_restore_cannot_restore_someone_else(self):
        nid=self.upload().json['id'];self.post(f'/api/nodes/{nid}/delete',uid=1)
        self.assertEqual(self.post(f'/api/nodes/{nid}/restore',uid=5).status_code,404)
        self.assertEqual(self.get('/api/entries?view=trash',5).json['total'],0)
        self.assertEqual(self.post(f'/api/nodes/{nid}/restore').status_code,200)

    def test_system_roots_cannot_be_deleted_or_renamed(self):
        self.assertEqual(self.post('/api/nodes/public/delete',uid=1).status_code,400)
        self.assertEqual(self.post('/api/nodes/dept-design/rename',{'name':'new'},1).status_code,400)

    def test_duplicate_names_and_upload_retry(self):
        token=uuid.uuid4().hex
        first=self.upload(token=token).json['id'];again=self.upload(token=token)
        self.assertEqual(again.status_code,200);self.assertEqual(first,again.json['id'])
        second=self.upload().json['id'];self.assertEqual(self.node(second)['name'],'hello (2).txt')
        self.assertEqual(self.upload(content=b'changed',token=token).status_code,409)
        self.assertEqual(len(list((self.store.root/'originals').iterdir())),2)

    def test_folder_download_preserves_tree_originals_and_empty_folders(self):
        child = self.post('/api/folders', {'parent_id': self.folder, 'name': '中文 子目录'}).json['id']
        self.post('/api/folders', {'parent_id': child, 'name': '空目录'})
        self.upload('原件 #1.txt', b'original\x00bytes', parent=child)
        response = self.get(f'/files/{self.folder}/download')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'application/zip')
        self.assertEqual(int(response.headers['Content-Length']), len(response.data))
        self.assertIn('no-store', response.headers['Cache-Control'])
        with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
            self.assertEqual(set(archive.namelist()), {'设计资料/', '设计资料/中文 子目录/', '设计资料/中文 子目录/空目录/', '设计资料/中文 子目录/原件 #1.txt'})
            self.assertEqual(archive.read('设计资料/中文 子目录/原件 #1.txt'), b'original\x00bytes')
        self.assertFalse(list((self.store.root/'tmp').glob('folder-download-*')))

    def test_folder_download_filters_hidden_and_deleted_descendants(self):
        visible = self.upload('visible.txt').json['id']
        private = self.upload('private.txt').json['id']; self.acl(private)
        deleted = self.upload('deleted.txt').json['id']; self.post(f'/api/nodes/{deleted}/delete')
        hidden = self.post('/api/folders', {'parent_id': self.folder, 'name': 'secret-folder'}).json['id']
        shared = self.upload('separately-shared.txt', parent=hidden).json['id']
        self.acl(hidden); self.acl(shared, people=[5])
        response = self.get(f'/files/{self.folder}/download', 5)
        with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
            self.assertEqual(archive.namelist(), ['设计资料/', '设计资料/visible.txt'])
        self.assertEqual(self.get(f'/files/{shared}/download', 5).status_code, 200)
        self.assertEqual(self.get(f'/files/{visible}/download', 5).status_code, 200)

    def test_folder_download_checks_every_request_and_rejects_guests(self):
        url = f'/files/{self.folder}/download'
        self.assertEqual(self.get(url, 3).status_code, 404)
        self.acl(self.folder, people=[3])
        self.assertEqual(self.get(url, 3).status_code, 200)
        self.acl(self.folder)
        self.assertEqual(self.get(url, 3).status_code, 404)
        for actor in (0, 6, 7):
            self.assertEqual(self.get('/files/public/download', actor).status_code, 403)
        self.post(f'/api/nodes/{self.folder}/delete')
        self.assertEqual(self.get(url, 1).status_code, 404)

    def test_folder_download_empty_public_and_manager_scope(self):
        with zipfile.ZipFile(io.BytesIO(self.get('/files/public/download', 8).data)) as archive:
            self.assertEqual(archive.namelist(), ['通用文件夹/'])
        self.post('/api/managers', {'department':'design', 'user_id':4, 'enabled':True}, 1)
        self.acl(self.folder)
        self.assertEqual(self.get(f'/files/{self.folder}/download', 4).status_code, 200)
        self.assertEqual(self.get('/files/dept-sales/download', 4).status_code, 404)

    def test_folder_download_missing_blob_does_not_return_partial_zip(self):
        nid = self.upload().json['id']; self.store.path(self.node(nid)['blob']).unlink()
        response = self.get(f'/files/{self.folder}/download')
        self.assertEqual(response.status_code, 409)
        self.assertIn('无法完整打包', response.text)
        self.assertFalse(list((self.store.root/'tmp').glob('folder-download-*')))

    def test_folder_download_rechecks_permissions_after_packaging(self):
        nid = self.upload().json['id']
        write = zipfile.ZipFile.write
        def write_then_revoke(archive, *args, **kwargs):
            result = write(archive, *args, **kwargs)
            self.acl(nid)
            return result
        with patch.object(zipfile.ZipFile, 'write', write_then_revoke):
            response = self.get(f'/files/{self.folder}/download', 5)
        self.assertEqual(response.status_code, 404)
        self.assertFalse(list((self.store.root/'tmp').glob('folder-download-*')))

    def test_path_traversal_invalid_acl_and_oversize(self):
        for name in ('../file.txt','a/b.txt','a\\b.txt'):
            self.assertEqual(self.upload(name).status_code,400)
        for path in ('../library.sqlite3','originals/../../secret','originals/not-an-id'):
            with self.assertRaises(FileLibraryError):self.store.path(path)
        nid=self.upload().json['id']
        for people,deps in (([6],[]),([7],[]),([],['unknown']),(['3'],[])):
            self.assertEqual(self.acl(nid,people=people,departments=deps).status_code,400)
        self.assertEqual(self.upload(content=b'a'*(3*1024*1024+1)).status_code,413)
        self.assertFalse(list((self.store.root/'tmp').glob('upload-*')))

    def test_download_and_previews_private_no_store(self):
        nid=self.upload().json['id']
        for path in (f'/files/{nid}/download',f'/api/files/{nid}/preview'):
            response=self.get(path);self.assertIn('no-store',response.headers['Cache-Control']);self.assertEqual(response.headers['X-Content-Type-Options'],'nosniff')
        self.assertIn('attachment',self.get(f'/files/{nid}/download').headers['Content-Disposition'])

    def test_pdf_ai_text_image_previews(self):
        from PIL import Image
        image=io.BytesIO();Image.new('RGB',(32,32),(120,40,60)).save(image,'PNG')
        for name,payload,kind in [('test.pdf',self.pdf(),'pdf'),('包装.ai',self.pdf(),'pdf'),('中文.txt','你好'.encode('gb18030'),'text'),('photo.png',image.getvalue(),'image')]:
            with self.subTest(name=name):
                nid=self.upload(name,payload).json['id'];result=self.converted(nid)
                self.assertEqual(result['state'],'ready',result);self.assertEqual(result['kind'],kind)
                asset=self.get(f'/files/{nid}/preview-content');self.assertEqual(asset.status_code,200)
                if kind=='pdf':self.assertEqual(len(PdfReader(io.BytesIO(asset.data)).pages),1)
                if kind=='text':self.assertIn('你好',asset.text)

    def test_missing_ai_payload_and_corrupt_file_explain_failure(self):
        for name,content in [('legacy.ai',b'%!PS-Adobe no pdf'),('bad.png',b'not an image'),('bad.pdf',b'%PDF-not-real')]:
            nid=self.upload(name,content).json['id'];result=self.converted(nid)
            self.assertEqual(result['state'],'failed');self.assertTrue(result['message'])
            self.assertEqual(self.get(f'/files/{nid}/download').data,content)

    def test_unsupported_format_does_not_execute(self):
        nid=self.upload('evil.html',b'<script>alert(1)</script>').json['id']
        self.assertEqual(self.get(f'/api/files/{nid}/preview').json['state'],'unsupported')
        self.assertEqual(self.get(f'/files/{nid}/preview-content').status_code,409)

    def test_revoked_access_denies_cached_preview_and_all_links(self):
        nid=self.upload().json['id'];self.converted(nid);self.acl(nid,people=[3])
        self.assertEqual(self.get(f'/files/{nid}/preview-content',3).status_code,200)
        self.acl(nid)
        for path in (f'/files/{nid}',f'/files/{nid}/download',f'/api/files/{nid}/preview',f'/files/{nid}/preview-content'):
            self.assertEqual(self.get(path,3).status_code,404)
        self.assertEqual(self.post(f'/api/files/{nid}/preview',uid=3).status_code,404)

    def test_upload_queues_automatically_and_repeated_requests_are_idempotent(self):
        nid=self.upload().json['id']
        self.worker_mock.assert_called_once()
        original=self.preview.status(self.node(nid))
        self.assertEqual(original['state'],'queued')
        for _ in range(2):
            self.assertEqual(self.post(f'/api/files/{nid}/preview').json['state'],'queued')
        self.assertEqual(self.preview.status(self.node(nid))['updated_at'],original['updated_at'])
        self.assertEqual(self.get('/api/entries?folder='+self.folder).json['items'][0]['preview']['state'],'queued')

    def test_large_jobs_never_expire_due_to_elapsed_time(self):
        nid=self.upload().json['id']
        for state in ('queued','running'):
            with self.store.connect(write=True) as db:
                db.execute('UPDATE previews SET state=?,updated_at=? WHERE node_id=?',(state,time.time()-86400,nid))
            self.assertEqual(self.get(f'/api/files/{nid}/preview').json['state'],state)
            self.assertEqual(self.post(f'/api/files/{nid}/preview',{'retry':True}).json['state'],state)

    def test_failure_requires_explicit_retry(self):
        nid=self.upload('bad.pdf',b'broken').json['id']
        self.assertEqual(self.converted(nid)['state'],'failed')
        self.assertEqual(self.post(f'/api/files/{nid}/preview').json['state'],'failed')
        self.assertEqual(self.post(f'/api/files/{nid}/preview',{'retry':True}).json['state'],'queued')

    def test_active_conversion_lease_prevents_duplicate_consumer(self):
        self.upload()
        with (self.store.root/'tmp/conversion.lock').open('w') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with patch('portal_tools.shared_files.preview.subprocess.Popen') as spawn:
                self.worker_start(self.preview)
                spawn.assert_not_called()

    def test_queue_accepts_more_than_ten_files(self):
        for i in range(12):
            self.assertEqual(self.upload(f'file-{i}.txt').status_code,201)
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM previews WHERE state='queued'").fetchone()[0],12)

    def test_supplement_uses_original_permissions_and_preserves_original(self):
        nid=self.upload('design.ai',b'%!PS old AI').json['id']
        def send(uid):return self.client.post(f'/shared-files/api/files/{nid}/supplement',data={'file':(io.BytesIO(self.pdf()),'preview.pdf')},headers={'X-Test-Actor':str(uid),'X-CSRF-Token':'test-csrf'})
        self.assertEqual(send(5).status_code,404);self.assertEqual(send(2).status_code,200)
        self.assertEqual(self.converted(nid)['state'],'ready')
        self.assertEqual(self.get(f'/files/{nid}/download').data,b'%!PS old AI')
        self.acl(nid)
        self.assertEqual(self.get(f'/files/{nid}/preview-content',5).status_code,404)
        self.assertEqual(self.post(f'/api/files/{nid}/supplement/remove').status_code,200)
        self.assertEqual(self.preview.status(self.node(nid))['state'],'queued')

    def test_model_assets_are_acl_protected(self):
        for suffix,kind in [('3dm','rhino-scene'),('stp','step-scene'),('step','step-scene')]:
            nid=self.upload('model.'+suffix,b'placeholder').json['id'];self.acl(nid)
            self.assertEqual(self.get(f'/api/files/{nid}/preview').json['kind'],kind)
            self.assertEqual(self.get(f'/files/{nid}/preview-content',3).status_code,404)

    def test_audit_records_mutations_without_file_contents(self):
        nid=self.upload().json['id'];self.acl(nid);self.post(f'/api/nodes/{nid}/delete');self.post(f'/api/nodes/{nid}/restore')
        with self.store.connect() as db:rows=[dict(r) for r in db.execute('SELECT * FROM audit WHERE node_id=?',(nid,))]
        self.assertEqual([r['action'] for r in rows],['upload','permissions','delete','restore'])
        self.assertTrue(all(r['actor_id']==2 for r in rows))

    def test_pagination_limits_and_search(self):
        for i in range(42):self.store.create(USERS[2],self.folder,f'Folder {i}')
        first=self.get('/api/entries?folder='+self.folder).json;second=self.get('/api/entries?folder='+self.folder+'&page=2').json
        self.assertEqual((len(first['items']),len(second['items']),first['total']),(40,2,42))

    def test_guest_catalog_cannot_override_employee_only_rule(self):
        from portal_tools.guest_access import can_access_catalog_key
        user={**USERS[6],'allowed_tool_keys':['official:shared_files']}
        self.assertFalse(can_access_catalog_key(user,'official:shared_files'))
        self.assertFalse(can_access_catalog_key(None,'official:shared_files'))

    def test_vendored_viewer_integrity(self):
        vendor=ROOT/'static/vendor/shared-files'
        for package in json.loads((vendor/'manifest.json').read_text()):
            for filename,sha in package['sha256'].items():
                self.assertEqual(hashlib.sha256((vendor/filename).read_bytes()).hexdigest(),sha)

    def test_viewer_module_dependencies_are_deployed(self):
        scripts = [ROOT/'static/shared_files_model.js', *(ROOT/'static/vendor/shared-files/three').rglob('*.js')]
        for script in scripts:
            code = re.sub(r'/\*.*?\*/', '', script.read_text(), flags=re.S)
            for dependency in re.findall(r"^\s*import\s+(?:\{[^}]*\}|\*\s+as\s+\w+|\w+)\s+from\s+['\"]([^'\"]+)['\"]", code, re.M):
                if dependency == 'three':
                    continue  # The page import map resolves this locally.
                self.assertTrue(dependency.startswith('.'), (script, dependency))
                self.assertTrue((script.parent/dependency).is_file(), (script, dependency))

    def test_storage_failure_has_chinese_retry_message(self):
        with patch.object(self.store, 'create', side_effect=OSError('disk full')):
            with self.assertLogs(self.app.logger, level='ERROR'):
                response=self.post('/api/folders',{'parent_id':self.folder,'name':'test'})
        self.assertEqual(response.status_code,503)
        self.assertIn('稍后重试',response.json['message'])

    def test_preview_runs_in_independent_process(self):
        self.worker_patch.stop()
        nid=self.upload('worker.txt','后台转换验证'.encode()).json['id']
        # No preview request or page polling: upload alone must start the job.
        self.wait_for_background_jobs()
        self.assertEqual(self.preview.status(self.node(nid))['state'],'ready')
        self.assertEqual(self.get(f'/files/{nid}/preview-content').data.decode(),'后台转换验证')

    def wait_for_background_jobs(self):
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            with self.store.connect() as db:
                pending=db.execute("SELECT count(*) FROM previews WHERE state IN ('queued','running')").fetchone()[0]
            if not pending:
                with (self.store.root/'tmp/conversion.lock').open('a') as lock:
                    try:
                        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                        return
                    except BlockingIOError:
                        pass
            time.sleep(.1)
        self.fail('Background queue did not drain')

    def test_interrupted_job_recovers_only_after_lease_released(self):
        nid=self.upload().json['id']
        with self.store.connect(write=True) as db:
            db.execute("UPDATE previews SET state='running' WHERE node_id=?",(nid,))
        with (self.store.root/'tmp/conversion.lock').open('w') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            self.worker_start(self.preview)
            self.assertEqual(self.preview.status(self.node(nid))['state'],'running')
        self.worker_start(self.preview)
        self.wait_for_background_jobs()
        self.assertEqual(self.preview.status(self.node(nid))['state'],'ready')

    def test_deleted_queued_file_does_not_block_following_job(self):
        deleted=self.upload('deleted.txt').json['id']
        kept=self.upload('kept.txt').json['id']
        self.post(f'/api/nodes/{deleted}/delete')
        self.worker_start(self.preview)
        self.wait_for_background_jobs()
        self.assertEqual(self.preview.status(self.node(kept))['state'],'ready')
        with self.store.connect() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM previews WHERE node_id=?',(deleted,)).fetchone())
        self.post(f'/api/nodes/{deleted}/restore')
        self.assertEqual(self.preview.status(self.node(deleted))['state'],'queued')


if __name__=='__main__':
    unittest.main()
