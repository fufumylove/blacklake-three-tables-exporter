from __future__ import annotations

import os
import pwd
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy.release_checks import classify, changed_files, plan, COMMON, FAMILIES
from deploy.reuse_release_environment import INPUTS, REQUIRED_INPUTS, compatible_inputs, copy_environment, reuse


class ReleaseScopeTests(unittest.TestCase):
    def test_sidebar_change_selects_route_and_security_checks(self):
        result = classify({'templates/changxiang_ai_query.html': 'changed',
                           'tests/test_standard_tool_template.py': 'changed'})
        self.assertEqual(result['scope'], 'ui')
        self.assertIn('tests.test_changxiang_ai_query', result['tests'])
        self.assertIn('tests.test_baseline', result['tests'])
        self.assertIn('tests.test_secret_hygiene', result['tests'])

    def test_scoped_business_change_includes_family_checks(self):
        result = classify({'portal_tools/changxiang_ai_query/service.py': 'changed'})
        self.assertEqual(result['scope'], 'business')
        self.assertIn('tests.test_changxiang_ai_general_agent', result['tests'])

    def test_core_dependencies_unknown_and_deletions_force_full(self):
        for name, action in [('app.py','changed'), ('portal_tools/assistant_chat/routes.py','changed'),
                             ('portal_tools/assistant_chat/new.py','added'), ('auth_store.py','changed'),
                             ('requirements.txt','changed'), ('static/app.js','changed'),
                             ('deploy/release_checks.py','changed'),
                             ('tests/test_unmapped.py','changed'),
                             ('templates/changxiang_ai_query.html','removed')]:
            with self.subTest(name=name):
                self.assertEqual(classify({name: action})['scope'], 'full')

    def test_actual_diff_finds_omitted_core_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, candidate = Path(tmp)/'base', Path(tmp)/'candidate'
            for root in (base, candidate):
                root.mkdir(); (root/'app.py').write_text('old')
            (candidate/'app.py').write_text('new')
            self.assertEqual(classify(changed_files(base, candidate))['scope'], 'full')

    def test_missing_test_cannot_produce_fast_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, candidate = Path(tmp)/'base', Path(tmp)/'candidate'
            base.mkdir();candidate.mkdir()
            self.assertEqual(plan(base, candidate)['scope'], 'full')

    def test_server_ui_scope_runs_targeted_checks_and_keeps_startup_probe(self):
        root = Path(__file__).resolve().parents[1]
        node = Path(shutil.which("node"))
        with tempfile.TemporaryDirectory() as tmp:
            base, candidate, log = Path(tmp)/"base", Path(tmp)/"candidate", Path(tmp)/"calls"
            (base/"deploy").mkdir(parents=True)
            (base/"templates").mkdir()
            (base/"templates/changxiang_ai_query.html").write_text("old")
            for name in ("release_checks.py", "verify_release_candidate.py"):
                shutil.copy(root/"deploy"/name, base/"deploy"/name)
            for module in (*COMMON, *FAMILIES["changxiang"], "tests.test_standard_tool_template"):
                path = base/(module.replace(".", "/")+".py")
                path.parent.mkdir(exist_ok=True);path.write_text("# fixture")
            (base/"static").mkdir();(base/"tests/visual_baseline").mkdir()
            (base/".venv/bin").mkdir(parents=True)
            python = base/".venv/bin/python"
            python.write_text(
                "#!/bin/bash\n"
                'if [[ "$1" == */runtime_versions.py ]]; then echo ' + shlex.quote(str(node)) + '; exit 0; fi\n'
                'if [[ "$1" == "-B" && "$2" == */release_checks.py ]]; then exec '
                + shlex.quote(sys.executable) + ' "$@"; fi\n'
                + 'printf "%s\\n" "$*" >> ' + shlex.quote(str(log)) + "\n"
            )
            python.chmod(0o755)
            shutil.copytree(base,candidate)
            (candidate/"templates/changxiang_ai_query.html").write_text("new")
            env = dict(os.environ, APP_DIR=str(candidate), PYTHON_BIN=str(candidate/".venv/bin/python"),
                       PORTAL_BASE_RELEASE_DIR=str(base), PORTAL_RUN_FULL_TESTS="1",
                       PREFLIGHT_USER=pwd.getpwuid(os.getuid()).pw_name, ENV_FILE=str(Path(tmp)/"missing"))
            result = subprocess.run(["bash",str(root/"deploy/run_server_preflight.sh")],
                                    env=env,text=True,capture_output=True)
            self.assertEqual(result.returncode,0,result.stderr)
            calls=log.read_text()
            self.assertIn("tests.test_changxiang_ai_query",calls)
            self.assertIn("staged_gunicorn_preflight.py",calls)
            self.assertIn("check_runtime_dependencies.py",calls)
            self.assertNotIn("office_pdf_preflight.py",calls)
            self.assertNotIn("business_output_preflight.py",calls)
            self.assertIn("scope=ui",result.stdout)


class EnvironmentReuseTests(unittest.TestCase):
    def test_every_install_input_must_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, candidate = Path(tmp)/'base', Path(tmp)/'candidate'
            for root in (base, candidate):
                for name in INPUTS:
                    p=root/name;p.parent.mkdir(parents=True, exist_ok=True);p.write_text('same')
            self.assertTrue(compatible_inputs(base,candidate))
            for name in INPUTS:
                (candidate/name).write_text('different')
                self.assertFalse(compatible_inputs(base,candidate),name)
                (candidate/name).write_text('same')
            (candidate/INPUTS[0]).unlink()
            self.assertFalse(compatible_inputs(base,candidate))

    def test_legacy_release_can_reuse_without_upgrading_dependencies(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, candidate = Path(tmp)/'base', Path(tmp)/'candidate'
            for root in (base, candidate):
                for name in (*REQUIRED_INPUTS, 'deploy/check_runtime_dependencies.py'):
                    p=root/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('same')
            (candidate/'deploy/reuse_release_environment.py').write_text('new helper')
            self.assertTrue(compatible_inputs(base,candidate))
            (candidate/'requirements-hashed.txt').write_text('new dependency recipe')
            self.assertFalse(compatible_inputs(base,candidate))

    def test_clone_runs_after_old_environment_is_removed_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)/'old';target=Path(tmp)/'new'
            subprocess.run([sys.executable,'-m','venv','--copies','--without-pip',str(base)],check=True)
            package=next((base/'lib').glob('python*/site-packages'))/'reuse_probe.py'
            package.write_text('value = 42\n')
            script=base/'bin/probe'
            script.write_text(f'#!{base}/bin/python\nimport reuse_probe;print(reuse_probe.value)\n')
            script.chmod(0o755)
            copy_environment(base,target,Path(sys.executable))
            clone=next((target/'lib').glob('python*/site-packages'))/'reuse_probe.py'
            self.assertNotEqual(package.stat().st_ino,clone.stat().st_ino)
            self.assertEqual(package.read_text(),'value = 42\n')
            shutil.rmtree(base)
            self.assertEqual(subprocess.check_output([str(target/'bin/probe')],text=True).strip(),'42')
            prefix=subprocess.check_output([str(target/'bin/python'),'-c','import sys;print(sys.prefix)'],text=True).strip()
            self.assertEqual(Path(prefix).resolve(),target.resolve())

    def test_external_link_is_rejected_before_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)/'old';target=Path(tmp)/'new'
            (base/'bin').mkdir(parents=True);(base/'bin/python').write_text('stub')
            outside=Path(tmp)/'outside';outside.write_text('private')
            (base/'linked').symlink_to(outside)
            with self.assertRaises(ValueError):copy_environment(base,target,Path(sys.executable))
            self.assertFalse(target.exists())

    def test_broken_clone_is_removed_before_fresh_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)/'old';candidate=Path(tmp)/'candidate';base.mkdir();candidate.mkdir()
            def fail(source,target,seed):
                target.mkdir();(target/'partial').touch();raise ValueError('bad clone')
            with patch('deploy.reuse_release_environment.compatible_inputs',return_value=True), \
                 patch('deploy.reuse_release_environment.identity',return_value={}), \
                 patch('deploy.reuse_release_environment.subprocess.run') as run, \
                 patch('deploy.reuse_release_environment.copy_environment',side_effect=fail):
                run.return_value.returncode=0
                self.assertFalse(reuse(base,candidate,Path(sys.executable)))
            self.assertFalse((candidate/'.venv').exists())
            self.assertTrue(base.exists())


if __name__ == '__main__':
    unittest.main()
