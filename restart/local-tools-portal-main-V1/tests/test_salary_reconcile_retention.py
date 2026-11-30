from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from portal_tools.salary_reconcile.routes import _create_salary_reconcile_job


class SalaryReconcileRetentionTests(unittest.TestCase):
    def test_new_job_keeps_seven_days_and_only_cleans_older_directories(self) -> None:
        now = 1_800_000_000
        with tempfile.TemporaryDirectory(prefix="salary-retention-") as directory:
            state_dir = Path(directory)
            deps = SimpleNamespace(state_dir=state_dir)
            jobs = {}
            for label, age in (("two_days", 2 * 86400), ("seven_days", 7 * 86400), ("expired", 7 * 86400 + 1)):
                job = state_dir / label
                job.mkdir()
                (job / "employee_salary_editor.json").write_text('{"saved": true}', encoding="utf-8")
                os.utime(job, (now - age, now - age))
                jobs[label] = job
            roster = state_dir / "employee_roster.json"
            roster.write_text('{"employees": []}', encoding="utf-8")
            os.utime(roster, (now - 30 * 86400, now - 30 * 86400))

            with patch("portal_tools.salary_reconcile.routes.time.time", return_value=now):
                _, new_job = _create_salary_reconcile_job(deps)

            self.assertTrue(new_job.is_dir())
            for label in ("two_days", "seven_days"):
                self.assertEqual((jobs[label] / "employee_salary_editor.json").read_text(encoding="utf-8"), '{"saved": true}')
            self.assertFalse(jobs["expired"].exists())
            self.assertEqual(roster.read_text(encoding="utf-8"), '{"employees": []}')


if __name__ == "__main__":
    unittest.main()
