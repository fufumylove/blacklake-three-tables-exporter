from __future__ import annotations

import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class DownloadProgressHtmlResponseContractTest(unittest.TestCase):
    def test_progress_handler_accepts_expected_html_result_pages(self) -> None:
        script = (ROOT / "static" / "app.js").read_text(encoding="utf-8")

        self.assertIn('form.dataset.progressHtmlResponse === "1"', script)
        self.assertIn('new DOMParser().parseFromString(String(html || ""), "text/html")', script)
        self.assertIn("document.body.innerHTML = htmlDocument.body.innerHTML", script)
        self.assertIn('document.querySelector("[data-progress-auto-download]")', script)
        self.assertIn("autoDownloadLink.click()", script)

    def test_inspection_partial_result_is_explained_and_downloadable(self) -> None:
        template = (ROOT / "templates" / "inspection_spot_report_result.html").read_text(encoding="utf-8")

        self.assertIn("这不是生成失败", template)
        self.assertIn("只把对应 Summary 行的 I/J 列留空", template)
        self.assertIn("打开验货员编号维护", template)
        self.assertIn("data-progress-auto-download", template)


if __name__ == "__main__":
    unittest.main()
