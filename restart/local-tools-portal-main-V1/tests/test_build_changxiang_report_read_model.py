"""Maintenance defaults never write and failures disclose no source or secrets."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from deploy import build_changxiang_report_read_model as command


class ReportReadModelCommandTests(unittest.TestCase):
    def call(self,args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = command.main(args)
        return code,json.loads(output.getvalue())

    def test_default_only_preflights_and_never_builds_or_queries(self):
        with patch.object(command,'preflight',return_value=Path('/unused')), \
             patch.object(command,'build_report_read_model') as build, \
             patch.object(command,'benchmark_report_read_model') as benchmark:
            code,result = self.call([])
        self.assertEqual(code,0); self.assertFalse(result['writes'])
        build.assert_not_called(); benchmark.assert_not_called()

    def test_build_error_does_not_expose_business_values_or_secrets(self):
        with patch.object(command,'preflight',side_effect=RuntimeError('private supplier and token')):
            code,result = self.call(['--build'])
        self.assertEqual(code,1)
        self.assertEqual(result['code'],'report_read_model_failed')
        self.assertNotIn('private',json.dumps(result))

    def test_benchmark_explicit_role_and_bound_passed(self):
        with patch.object(command,'preflight',return_value=Path('/unused')), \
             patch.object(command,'benchmark_report_read_model',return_value={'equal':True}) as benchmark:
            code,result = self.call(['--benchmark','--role','admin','--limit','100'])
        self.assertEqual(code,0)
        benchmark.assert_called_once_with(Path('/unused'),administrator=True,limit=100)
        self.assertFalse(result['canonical_writes'])

    def test_production_mismatched_runtime_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(command.PreflightError):
                command.preflight(temporary)

    def test_automatic_mode_requires_explicit_production_runtime_and_both_roles(self):
        import os
        for args in (['--maintain','--local'],['--maintain','--role','admin']):
            with patch.dict(os.environ,{'PORTAL_RUNTIME_DIR':'/var/lib/local-tools-portal'}):
                code,result=self.call(args)
            self.assertEqual(code,1)
            self.assertEqual(result['code'],'automatic_maintenance_requires_configured_production')
        with patch.dict(os.environ,{'PORTAL_RUNTIME_DIR':''}):
            code,result=self.call(['--maintain'])
        self.assertEqual(code,1)

    def test_maintenance_and_status_are_explicit_cli_modes(self):
        import os
        with patch.dict(os.environ,{'PORTAL_RUNTIME_DIR':'/var/lib/local-tools-portal'}), \
             patch.object(command,'preflight',return_value=Path('/fixture')), \
             patch.object(command,'maintain_report_read_models',return_value={'ok':True,'outcomes':[{'action':'current'}]}) as maintain:
            code,result=self.call(['--maintain'])
        self.assertEqual(code,0);maintain.assert_called_once_with(Path('/fixture'))
        self.assertEqual(result['mode'],'maintain')
        with patch.object(command,'preflight',return_value=Path('/fixture')), \
             patch.object(command,'inspect_report_read_model_maintenance',return_value={}) as inspect:
            code,result=self.call(['--status'])
        self.assertEqual(code,0);self.assertFalse(result['writes'])

    def test_renderer_emits_independent_mount_guarded_resource_bounded_timer(self):
        import os,subprocess
        root=Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temporary:
            env=os.environ.copy();env.update({'APP_DIR':str(root),'SERVICE_NAME':'portal-test','SERVICE_TITLE':'Portal Test',
                'APP_USER':'portal-user','APP_GROUP':'portal-group','ENV_FILE':'/etc/portal-test.env',
                'PORTAL_RUNTIME_DIR':'/var/lib/local-tools-portal','NGINX_ENABLE_HTTPS':'false','SERVER_NAME':'_'})
            result=subprocess.run(['bash',str(root/'deploy/render_server_configs.sh'),temporary],env=env,capture_output=True,text=True,timeout=20)
            self.assertEqual(result.returncode,0,result.stderr)
            service=(Path(temporary)/'portal-test-changxiang-report-read-model.service').read_text()
            timer=(Path(temporary)/'portal-test-changxiang-report-read-model.timer').read_text()
        for required in ('User=portal-user','Group=portal-group','EnvironmentFile=/etc/portal-test.env',
                         'RequiresMountsFor=/var/lib/local-tools-portal','ConditionPathIsMountPoint=/var/lib/local-tools-portal',
                         '--maintain','TimeoutStartSec=600','MemoryMax=768M','CPUQuota=50%','IOSchedulingClass=idle'):
            self.assertIn(required,service)
        self.assertIn('OnUnitInactiveSec=5min',timer)
        self.assertIn('Unit=portal-test-changxiang-report-read-model.service',timer)
        self.assertNotIn('Conflicts=',service);self.assertNotIn('BindsTo=',service)
        self.assertNotRegex(service+timer,r'__[A-Z0-9_]+__')
