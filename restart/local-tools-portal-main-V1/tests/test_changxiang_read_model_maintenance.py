"""Scheduled maintenance never becomes source authority or a request worker."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from tests import test_changxiang_report_read_model as fixtures
from portal_tools.changxiang_ai_query import report_read_model as model
from portal_tools.changxiang_ai_query.read_model_maintenance import (
    MaintenanceStore, ReadModelMaintenanceError, maintain_report_read_models,
    inspect_report_read_model_maintenance, BACKOFF_MAX_SECONDS,
)


class ReadModelMaintenanceTests(unittest.TestCase):
    setUp=fixtures.ReportReadModelTests.setUp
    publish=fixtures.ReportReadModelTests.publish
    build=fixtures.ReportReadModelTests.build
    authorized=fixtures.ReportReadModelTests.authorized
    cache_path=fixtures.ReportReadModelTests.cache_path

    def run_maintenance(self,now=1000):
        return maintain_report_read_models(self.state,now=now)

    def test_first_pass_builds_both_roles_and_next_pass_authenticates_without_rebuilding(self):
        first=self.run_maintenance()
        self.assertEqual([x['action'] for x in first['outcomes']],['rebuilt','rebuilt'])
        original=model.ReadModelStore.load;reads=[]
        def load(store,binding,metrics):
            reads.append(binding['policy']);return original(store,binding,metrics)
        with patch.object(model,'_build_report_read_model',side_effect=AssertionError('rebuilt current index')),patch.object(model.ReadModelStore,'load',load):
            second=self.run_maintenance(now=1300)
        self.assertEqual([x['action'] for x in second['outcomes']],['current','current'])
        self.assertEqual(len(reads),2)
        self.assertEqual(set(inspect_report_read_model_maintenance(self.state)['roles']),{'admin','standard'})

    def test_generation_and_reader_version_changes_rebuild_both_roles(self):
        self.run_maintenance()
        self.publish('PurchasePlans',self.docs['PurchasePlans'],suffix='2')
        second=self.run_maintenance(now=1300)
        self.assertTrue(all(x['action']=='rebuilt' for x in second['outcomes']))
        with patch.object(model,'READ_MODEL_VERSION','test-next-format'):
            third=self.run_maintenance(now=1600)
        self.assertTrue(all(x['action']=='rebuilt' for x in third['outcomes']))

    def test_generation_change_during_authentication_does_not_mark_old_index_ready(self):
        self.run_maintenance()
        original=model.ReadModelStore.load;changed=False
        def load(store,binding,metrics):
            nonlocal changed
            result=original(store,binding,metrics)
            if not changed:
                changed=True
                self.publish('PurchasePlans',self.docs['PurchasePlans'],suffix='2')
            return result
        with patch.object(model.ReadModelStore,'load',load):
            result=self.run_maintenance(now=1300)
        self.assertEqual(result['outcomes'][0]['action'],'unavailable')
        self.assertEqual(inspect_report_read_model_maintenance(self.state)['roles']['admin']['state'],'unavailable')
        self.assertEqual(self.run_maintenance(now=1301)['outcomes'][0]['action'],'rebuilt')

    def test_deadline_expiring_before_atomic_publication_preserves_previous_image(self):
        self.build()
        before=self.cache_path(False).read_bytes()
        publish=model.ReadModelStore.publish
        def expired(store,binding,image,*,before_publish):
            with patch.object(model.time,'monotonic',return_value=float('inf')):
                return publish(store,binding,image,before_publish=before_publish)
        with patch.object(model.ReadModelStore,'publish',expired):
            with self.assertRaises(TimeoutError):self.build()
        self.assertEqual(self.cache_path(False).read_bytes(),before)
        self.assertFalse(list(self.cache_path(False).parent.glob('*.tmp')))

    def test_corruption_self_heals_even_if_fingerprint_appears_unchanged(self):
        self.run_maintenance()
        status=inspect_report_read_model_maintenance(self.state)
        original=self.cache_path(True).read_bytes()
        self.cache_path(True).write_bytes(original[:-1]+bytes([original[-1]^1]))
        from portal_tools.changxiang_ai_query import read_model_maintenance as maintenance
        fingerprint=maintenance._artifact_fingerprint
        def apparent(store):
            if store.name==self.cache_path(True).name:return status['roles']['admin']['artifact']
            return fingerprint(store)
        with patch.object(maintenance,'_artifact_fingerprint',apparent):
            result=self.run_maintenance(now=1300)
        self.assertEqual(result['outcomes'][0]['action'],'rebuilt')
        self.assertEqual(result['outcomes'][1]['action'],'current')

    def test_failed_rebuild_preserves_old_image_and_backoff_is_durable_bounded(self):
        self.run_maintenance()
        before=self.cache_path(True).read_bytes()
        bad=deepcopy(self.docs['PurchasePlans'])
        bad['dataset']['data']['PurchasePlansLine']['data'][0]['pid']='wrong parent'
        self.publish('PurchasePlans',bad,suffix='2')
        failed=self.run_maintenance(now=1300)
        self.assertFalse(failed['ok'])
        self.assertEqual(self.cache_path(True).read_bytes(),before)
        self.assertTrue(all(x['action']=='failed' for x in failed['outcomes']))
        with patch.object(model,'_build_report_read_model',side_effect=AssertionError('ignored backoff')):
            skipped=self.run_maintenance(now=1330)
        self.assertTrue(all(x['action']=='backoff' for x in skipped['outcomes']))
        later=self.run_maintenance(now=1360)
        self.assertTrue(all(x['action']=='failed' for x in later['outcomes']))
        status=inspect_report_read_model_maintenance(self.state)
        self.assertEqual(status['roles']['admin']['failures'],2)
        self.assertLessEqual(status['roles']['admin']['next_retry_at']-1360,BACKOFF_MAX_SECONDS)
        self.assertNotIn('wrong parent',json.dumps(status))
        self.assertNotIn('43751136',json.dumps(status))

    def test_new_binding_bypasses_old_failed_binding_backoff(self):
        self.run_maintenance()
        self.publish('PurchasePlans',self.docs['PurchasePlans'],suffix='2')
        with patch.object(model,'_build_report_read_model',side_effect=RuntimeError('private failure')):
            self.run_maintenance(now=1300)
        self.publish('PurchasePlans',self.docs['PurchasePlans'],suffix='3')
        result=self.run_maintenance(now=1301)
        self.assertTrue(all(x['action']=='rebuilt' for x in result['outcomes']))

    def test_interrupted_builder_releases_lock_and_next_process_recovers(self):
        with patch.object(model,'_build_report_read_model',side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):self.run_maintenance()
        self.assertEqual(inspect_report_read_model_maintenance(self.state)['roles']['admin']['state'],'building')
        result=self.run_maintenance(now=1300)
        self.assertTrue(result['ok'])
        self.assertTrue(all(x['action']=='rebuilt' for x in result['outcomes']))

    def test_manual_and_scheduled_builds_share_cross_process_mutex(self):
        with MaintenanceStore(self.state).lease():
            self.assertEqual(self.run_maintenance()['outcomes'],[{'action':'busy'}])
            with self.assertRaises(ReadModelMaintenanceError) as error:self.build()
            self.assertEqual(error.exception.code,'report_read_model_busy')
            child=subprocess.run([sys.executable,'-c',
                'import json,sys;from portal_tools.changxiang_ai_query.read_model_maintenance import maintain_report_read_models;print(json.dumps(maintain_report_read_models(sys.argv[1])))',
                str(self.state)],capture_output=True,text=True,timeout=20)
            self.assertEqual(child.returncode,0,child.stderr)
            self.assertEqual(json.loads(child.stdout)['outcomes'],[{'action':'busy'}])
        self.assertTrue(self.run_maintenance()['ok'])

    def test_bad_signed_status_cannot_skip_index_validation(self):
        self.run_maintenance()
        path=self.state/'ai_report_read_model/maintenance/status.json'
        document=json.loads(path.read_text());document['payload']['roles']['admin']['next_retry_at']=999999999
        path.write_text(json.dumps(document))
        self.assertEqual(inspect_report_read_model_maintenance(self.state),{})
        with patch.object(model,'_build_report_read_model',side_effect=AssertionError('rebuilding valid artifact')):
            result=self.run_maintenance(now=1300)
        self.assertTrue(all(x['action']=='current' for x in result['outcomes']))

    def test_timeout_and_low_space_do_not_start_builder_or_destroy_ready_images(self):
        from portal_tools.changxiang_ai_query import read_model_maintenance as maintenance
        with patch.object(maintenance,'BUILD_BUDGET_SECONDS',0),patch.object(model,'_build_report_read_model') as builder:
            result=self.run_maintenance()
        self.assertFalse(result['ok']);builder.assert_not_called()
        self.assertEqual(result['outcomes'][0]['code'],'report_read_model_build_timeout')
        with patch.object(maintenance.shutil,'disk_usage',return_value=type('Usage',(),{'free':0})()),patch.object(model,'_build_report_read_model') as builder:
            result=self.run_maintenance(now=1300)
        self.assertFalse(result['ok']);builder.assert_not_called()
        self.assertEqual(result['outcomes'][0]['code'],'insufficient_cache_disk_space')

    def test_memory_failure_is_propagated_without_retrying_other_role(self):
        with patch.object(model,'_build_report_read_model',side_effect=MemoryError) as builder:
            with self.assertRaises(MemoryError):self.run_maintenance()
        self.assertEqual(builder.call_count,1)

    def test_readonly_status_never_creates_control_files(self):
        self.assertEqual(inspect_report_read_model_maintenance(self.state),{})
        self.assertFalse((self.state/'ai_report_read_model').exists())

    def test_control_symlink_or_hardlinked_lock_fails_without_external_writes(self):
        directory=self.state/'ai_report_read_model';directory.mkdir(mode=0o700)
        outside=self.state/'outside';outside.mkdir()
        (directory/'maintenance').symlink_to(outside,target_is_directory=True)
        with self.assertRaises(OSError):self.run_maintenance()
        self.assertFalse(list(outside.iterdir()))
        (directory/'maintenance').unlink();(directory/'maintenance').mkdir(mode=0o700)
        lock=directory/'maintenance/build.lock';lock.write_bytes(b'');lock.chmod(0o600)
        os.link(lock,outside/'linked')
        with self.assertRaises(ReadModelMaintenanceError) as error:self.run_maintenance()
        self.assertEqual(error.exception.code,'maintenance_lock_unsafe')

    def test_snapshot_queries_never_trigger_a_maintenance_pass(self):
        from portal_tools.changxiang_ai_query import read_model_maintenance as maintenance
        with patch.object(maintenance,'maintain_report_read_models',side_effect=AssertionError('request started maintenance')):
            with self.authorized().detail_snapshot() as view:
                value=view.read_active_detail_projection(self.module,'P1','PurchasePlansLine')
        self.assertEqual(value['detail_payload']['rid'],'P1')
