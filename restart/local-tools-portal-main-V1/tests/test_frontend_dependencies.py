from __future__ import annotations

import hashlib
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_ROOT = ROOT / "templates"
LUCIDE_ROOT = ROOT / "static" / "vendor" / "lucide"
FRONTEND_BASELINE = ROOT / "tests" / "visual_baseline" / "capture_frontend_baseline.mjs"


class FrontendDependencyTests(unittest.TestCase):
    def test_templates_do_not_execute_external_runtime_scripts(self) -> None:
        external_script = re.compile(r"<script[^>]+src=[\"']https?://", re.IGNORECASE)
        dynamic_external_script = re.compile(r"script\.src\s*=\s*[\"']https?://", re.IGNORECASE)
        violations: list[str] = []
        for template in sorted(TEMPLATE_ROOT.glob("*.html")):
            source = template.read_text(encoding="utf-8")
            if external_script.search(source) or dynamic_external_script.search(source):
                violations.append(template.name)
            self.assertNotIn("unpkg.com/lucide", source)
            self.assertNotIn("lucide@latest", source)
        self.assertEqual(violations, [])

    def test_full_pages_using_lucide_load_the_local_pinned_asset(self) -> None:
        missing: list[str] = []
        for template in sorted(TEMPLATE_ROOT.glob("*.html")):
            source = template.read_text(encoding="utf-8")
            if "<!DOCTYPE html>" not in source or "data-lucide=" not in source:
                continue
            if "vendor/lucide/lucide.min.js" not in source or "v='1.24.0'" not in source:
                missing.append(template.name)
        self.assertEqual(missing, [])

    def test_vendored_lucide_asset_is_pinned_and_licensed(self) -> None:
        asset = LUCIDE_ROOT / "lucide.min.js"
        license_path = LUCIDE_ROOT / "LICENSE"
        notice = LUCIDE_ROOT / "NOTICE.txt"

        self.assertGreater(asset.stat().st_size, 300_000)
        self.assertIn("createIcons", asset.read_text(encoding="utf-8"))
        self.assertIn("ISC License", license_path.read_text(encoding="utf-8"))
        notice_text = notice.read_text(encoding="utf-8")
        self.assertIn("Lucide 1.24.0", notice_text)
        expected_sha256 = "e1ba4977592b388fc61d8c4eafa6c93a05da40ccf793017e2085de71b8bf00a6"
        self.assertEqual(hashlib.sha256(asset.read_bytes()).hexdigest(), expected_sha256)
        self.assertIn(expected_sha256, notice_text)
        self.assertNotIn("sourceMappingURL", asset.read_text(encoding="utf-8")[-200:])

    def test_browser_baseline_blocks_external_requests_and_checks_icons(self) -> None:
        source = FRONTEND_BASELINE.read_text(encoding="utf-8")
        self.assertIn('page.route("**/*"', source)
        self.assertIn('route.abort("blockedbyclient")', source)
        self.assertIn('document.querySelectorAll("svg.lucide")', source)
        self.assertIn('[data-lucide]:not(svg)', source)
        self.assertIn("local Lucide runtime unavailable", source)


if __name__ == "__main__":
    unittest.main()
