from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain.swaps import DDL as SWAP_DDL
from service.domain.workflow import ACTIONS, configure
from service.scenario import load_steps, play


class SwapScenario(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "swap.sqlite3"
        self.app = Application(self.path, configure, ACTIONS)

    def test_swap_demo_passes_against_real_actions(self):
        steps = load_steps("fixtures/swap.json")
        results = play(self.app, steps)
        self.assertEqual(results["passed"], len(steps))
        self.assertTrue(all(step.action in ACTIONS for step in steps))

    def test_swap_demo_rerun_with_same_run_id_is_idempotent(self):
        steps = load_steps("fixtures/swap.json")
        first = play(self.app, steps, run_id="swap-run")
        # swa-consent re-applies on replay (its inputs are stable), while
        # swap-settle is replay-safe and returns the cached response, so the
        # settlement ring is not transferred twice.
        replay = play(self.app, steps, run_id="swap-run")
        self.assertEqual(replay["passed"], len(steps))
        settlement = [step for step in replay["steps"] if step["action"] == "swap-settle"]
        self.assertTrue(all(step["replayed"] for step in settlement))
        self.assertEqual(replay["steps"][13]["result"], first["steps"][13]["result"])

    def test_swap_actions_are_discoverable(self):
        for name in ("swap-consent", "swap-settle", "swap-plan", "swap-settlements",
                     "swap-credential"):
            self.assertIn(name, ACTIONS)

    def test_swap_tables_are_created_with_the_workflow_schema(self):
        with self.app.storage.connection() as db:
            tables = {row["name"] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"swap_consent", "swap_settlement", "swap_transfer"} <= tables)
        self.assertGreaterEqual(len(SWAP_DDL), 3)
