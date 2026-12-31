"""Unit tests for the Gemini conversational assistant (winamax_agent.assistant)."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from winamax_agent.agent import WinamaxBettingAgent
from winamax_agent.assistant import WinamaxAssistant
from winamax_agent.config import AgentConfig
from winamax_agent.database import WinamaxDB


class _FakeModels:
    def __init__(self, responses):
        self._responses = list(responses)

    def generate_content(self, model, contents, config):
        return self._responses.pop(0)


class _FakeGeminiClient:
    def __init__(self, responses):
        self.models = _FakeModels(responses)


class TestWinamaxAssistant(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db = WinamaxDB(Path(self.tmp_dir.name) / "agent.db", default_initial_bankroll=50.0)
        self.config = AgentConfig(
            odds_api_key="",
            simulation_mode=True,
            output_dir=Path(self.tmp_dir.name),
            db_path=Path(self.tmp_dir.name) / "agent.db",
        )

    def tearDown(self):
        self.tmp_dir.cleanup()

    def _make_agent(self):
        return WinamaxBettingAgent(config=self.config, db=self.db)

    def test_fallback_without_api_key(self):
        assistant = WinamaxAssistant(db=self.db, agent_factory=self._make_agent, api_key="")
        reply = assistant.chat(123, "Quelle est ma bankroll ?")
        self.assertIn("GEMINI_API_KEY", reply.text)

    def test_tools_direct(self):
        assistant = WinamaxAssistant(db=self.db, agent_factory=self._make_agent, api_key="")
        bk = assistant.get_bankroll_status()
        self.assertEqual(bk["current_bankroll"], 50.0)

        rec = assistant.record_bet_tool("PSG vs Nice", "Victoire PSG (1)", stake=5.0, odds=1.80)
        self.assertEqual(rec["status"], "recorded")
        bet_id = rec["bet"]["id"]

        listed = assistant.list_bets(status="pending")
        self.assertEqual(listed["count"], 1)

        settled = assistant.settle_bet_tool(bet_id, "win", note="2-0")
        self.assertEqual(settled["status"], "settled")
        self.assertEqual(settled["bankroll"]["current_bankroll"], 54.0)

        analysis = assistant.run_analysis_tool(force_refresh=False)
        self.assertEqual(analysis["status"], "completed")
        self.assertGreater(analysis["matches_analyzed"], 0)
        latest = assistant.get_latest_report()
        self.assertEqual(latest["run_id"], analysis["run_id"])

        decisions = assistant.get_agent_decisions(limit=5)
        self.assertIn("stats", decisions)
        self.assertIn("decisions", decisions)

    def test_chat_tool_calling_loop(self):
        try:
            import google.genai  # noqa: F401
        except ImportError:
            self.skipTest("google-genai non installé dans cet environnement Python")

        fake_client = _FakeGeminiClient(
            [
                SimpleNamespace(
                    function_calls=[
                        SimpleNamespace(
                            name="run_analysis_tool",
                            args={"force_refresh": False},
                        )
                    ],
                    candidates=[SimpleNamespace(content=SimpleNamespace(role="model", parts=[]))],
                    text=None,
                ),
                SimpleNamespace(
                    function_calls=[],
                    candidates=[],
                    text="Analyse terminée, les cartes sont publiées ci-dessous.",
                ),
            ]
        )
        assistant = WinamaxAssistant(
            db=self.db,
            agent_factory=self._make_agent,
            api_key="fake",
            client=fake_client,
        )
        reply = assistant.chat(42, "Lance une analyse")
        self.assertIn("Analyse terminée", reply.text)
        self.assertIsNotNone(reply.generated_report)
        self.assertIsNotNone(reply.rec_ids)


if __name__ == "__main__":
    unittest.main()
