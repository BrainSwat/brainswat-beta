"""F31: the dispatch dialog sends review_of only for a REVIEW task with both fields filled in."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import ma_studio

from test_chat_quota_ui import NODE_BIN
from test_node_hub_duplicate_names import _extract_function

STATIC = Path(ma_studio.__file__).resolve().parent / "static"


@unittest.skipIf(NODE_BIN is None, "needs Node.js 16+")
class ReviewDispatchTests(unittest.TestCase):
    def run_review_of(self, task_type: str, task_id: str, head: str):
        i18n_js = (STATIC / "js" / "i18n.js").read_text(encoding="utf-8")
        fn = _extract_function((STATIC / "js" / "dispatch-modal.js").read_text(encoding="utf-8"), "dispatchReviewOf")
        script = f"""
const values = {{"dm-review-task": {json.dumps(task_id)}, "dm-review-head": {json.dumps(head)}}};
const document = {{ getElementById: (id) => ({{ value: values[id] }}) }};
const toasts = [];
const showToast = (msg) => toasts.push(msg);
{i18n_js}
{fn}
console.log(JSON.stringify({{ result: dispatchReviewOf({json.dumps(task_type)}), toasts }}));
"""
        proc = subprocess.run([NODE_BIN], input=script, capture_output=True, encoding="utf-8", timeout=15, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_review_of_only_for_complete_review_input(self) -> None:
        ok = self.run_review_of("REVIEW", " impl-1 ", "ABCDEF0123")
        self.assertEqual(ok["result"], {"task_id": "impl-1", "head_commit": "abcdef0123"})
        self.assertIsNone(self.run_review_of("REVIEW", "", "")["result"])
        self.assertIsNone(self.run_review_of("IMPLEMENT", "impl-1", "abcdef0")["result"])
        bad = self.run_review_of("REVIEW", "impl-1", "abc")
        self.assertIs(bad["result"], False)
        self.assertTrue(bad["toasts"])

    def test_dialog_has_the_fields_and_toggles_them(self) -> None:
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        for element_id in ("dm-review-wrap", "dm-review-task", "dm-review-head"):
            self.assertIn(f'id="{element_id}"', html)
        self.assertIn("syncDispatchReviewFields", (STATIC / "js" / "dispatch-modal.js").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
