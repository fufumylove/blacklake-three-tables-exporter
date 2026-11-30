from __future__ import annotations

import json
import unittest
from datetime import datetime
from pathlib import Path

from portal_tools.changxiang_ai_query.context import requires_previous_context
from portal_tools.changxiang_ai_query.semantic_layer import build_semantic_hints


class ChangxiangAINaturalLanguageCorpusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        path = (
            Path(__file__).resolve().parent
            / "fixtures"
            / "changxiang_ai_natural_language_corpus.json"
        )
        cls.cases = json.loads(path.read_text(encoding="utf-8"))
        cls.now = datetime(2026, 8, 17, 9, 0)

    def test_corpus_is_broad_and_questions_are_unique(self) -> None:
        questions = [str(case["question"]) for case in self.cases]
        self.assertGreaterEqual(len(questions), 80)
        self.assertEqual(len(questions), len(set(questions)))

    def test_deterministic_semantics_cover_expected_business_language(self) -> None:
        for case in self.cases:
            question = str(case["question"])
            with self.subTest(question=question):
                hints = build_semantic_hints(question, now=self.now)
                actual_modules = {item.table for item in hints.module_hints}
                self.assertTrue(
                    set(case.get("expected_modules") or []) <= actual_modules,
                    (question, actual_modules),
                )
                if case.get("time_window"):
                    self.assertTrue(hints.time_windows, question)
                if case.get("metric_hint"):
                    self.assertTrue(hints.metric_hints, question)
                if case.get("status_hint"):
                    self.assertTrue(hints.status_hints, question)
                if case.get("comparison_hint"):
                    self.assertTrue(hints.comparison_hints, question)
                if case.get("requires_context"):
                    self.assertTrue(requires_previous_context(question), question)


if __name__ == "__main__":
    unittest.main()
