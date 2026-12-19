"""F32: Studio formats the executor usage the Broker sums per task and run."""

from __future__ import annotations

import unittest

from test_coordination_ui import NODE_BIN, _run_node


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class UsageUiTests(unittest.TestCase):
    def test_usage_text_pill_and_snapshot_mapping(self) -> None:
        res = _run_node(
            ["i18n.js", "core.js", "live.js"],
            """
const ctx = makeCtx();
const out = vm.runInContext(`({
  claude: usageSummaryText({ input_tokens: 12, cache_read_tokens: 30000, cache_write_tokens: 2000, output_tokens: 900, cost_usd: 0.0421 }),
  tokensOnly: usageSummaryText({ input_tokens: 1500000, output_tokens: 400000 }),
  small: usageSummaryText({ output_tokens: 42 }),
  empty: usageSummaryText({}),
  emptyPill: usagePillHtml(undefined),
  pill: usagePillHtml({ output_tokens: 42, num_turns: 3, cost_usd: 0.5 }),
  runs: (() => {
    appState.canvases = []; appState.inventory = [];
    try {
      return normalizeBrokerRuns({ project_id: "p1", runs: [{ run_id: "r1", status: "ACTIVE", usage: { output_tokens: 7 },
        tasks: [{ task_id: "t1", status: "QUEUED", usage: { input_tokens: 5 } }] }] });
    } catch (err) { return String(err); }
  })(),
})`, ctx);
console.log(JSON.stringify(out));
""",
        )
        self.assertEqual(res["claude"], "≈$0.04 · 33k token")
        self.assertEqual(res["tokensOnly"], "1.9M token")
        self.assertEqual(res["small"], "42 token")
        self.assertEqual(res["empty"], "")
        self.assertEqual(res["emptyPill"], "")
        self.assertIn("用量 ≈$0.50 · 42 token", res["pill"])
        self.assertIn("轮次：3", res["pill"])
        self.assertIn("订阅账号下是按 API 价格折算的估计值", res["pill"])
        self.assertIsInstance(res["runs"], list, res["runs"])
        self.assertEqual(res["runs"][0]["usage"], {"output_tokens": 7})
        self.assertEqual(res["runs"][0]["tasks"][0]["usage"], {"input_tokens": 5})


if __name__ == "__main__":
    unittest.main()
