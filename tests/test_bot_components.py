"""Unit tests for Discord bot embed builders and helpers (winamax_agent.bot)."""

import tempfile
import unittest
from pathlib import Path

try:
    from winamax_agent.bot import (
        WinamaxDiscordBot,
        build_agent_decision_specs,
        build_bankroll_embed,
        build_bets_embed,
        build_compact_radar_embed,
        build_decisions_embed,
        build_report_card_specs,
        build_settlement_embed,
        compute_real_ev_pct,
        reconstruct_daily_report,
        split_discord_message,
    )
    HAS_DISCORD = True
except ImportError:
    HAS_DISCORD = False

from winamax_agent.agent import WinamaxBettingAgent
from winamax_agent.config import AgentConfig
from winamax_agent.database import WinamaxDB


class TestBotComponents(unittest.TestCase):

    def setUp(self):
        if not HAS_DISCORD:
            self.skipTest("discord.py non installé dans cet environnement Python")
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "agent.db"
        self.db = WinamaxDB(self.db_path, default_initial_bankroll=50.0)
        self.config = AgentConfig(
            odds_api_key="",
            simulation_mode=True,
            output_dir=Path(self.tmp_dir.name),
            db_path=self.db_path,
            discord_channel_id=111222333,
            discord_channel_ids=[111222333],
        )

    def tearDown(self):
        if hasattr(self, "tmp_dir"):
            self.tmp_dir.cleanup()

    def test_split_discord_message(self):
        short = "Bonjour"
        self.assertEqual(split_discord_message(short), ["Bonjour"])
        long_text = ("Ligne de test " * 40 + "\n") * 10
        chunks = split_discord_message(long_text, limit=500)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertLessEqual(len(c), 500)

    def test_report_card_specs_include_rec_ids(self):
        agent = WinamaxBettingAgent(config=self.config, db=self.db)
        report = agent.run_daily_analysis()
        _, rec_ids = self.db.save_analysis_run(report)

        specs = build_report_card_specs(report, rec_ids=rec_ids, bankroll_snapshot=self.db.get_bankroll())
        self.assertGreaterEqual(len(specs), 5)
        self.assertIsNone(specs[0]["rec_id"])
        self.assertIn("50.00 €", specs[0]["embed"]["description"])
        attached_ids = [s["rec_id"] for s in specs if s["rec_id"] is not None]
        self.assertEqual(len(attached_ids), len(rec_ids))

    def test_bankroll_bets_and_settlement_embeds(self):
        bet = self.db.record_bet("PSG vs Nice", "Victoire PSG (1)", stake=5.0, odds=2.0)
        bk_embed = build_bankroll_embed(self.db.get_bankroll(), self.db.get_odds_quota_info())
        self.assertIn("Bankroll", bk_embed.title)

        bets_embed = build_bets_embed("Paris en cours", [bet], "Vide")
        self.assertIn("PSG vs Nice", bets_embed.description)

        settled = self.db.settle_bet(bet["id"], "win", note="3-0")
        settle_embed = build_settlement_embed(settled, self.db.get_bankroll())
        self.assertIn("GAGNÉ", settle_embed.title)
        self.assertIn("55.00 €", settle_embed.description)

    def test_bot_channel_isolation_and_commands_registered(self):
        bot = WinamaxDiscordBot(config=self.config)
        self.assertTrue(bot.is_allowed_channel(111222333))
        self.assertFalse(bot.is_allowed_channel(999888777))
        self.assertFalse(bot.is_allowed_channel(None))

        cmd_names = {cmd.name for cmd in bot.tree.get_commands()}
        expected = {"analyse", "bankroll", "decisions", "paris", "historique", "parier", "resultat", "reglement"}
        self.assertTrue(expected.issubset(cmd_names))

    def test_compute_real_ev_pct_and_bookmaker_label(self):
        # 67% prob @ 1.54 -> +3.18%, @ 1.43 -> -4.19%
        self.assertEqual(compute_real_ev_pct(67.0, 1.54), 3.18)
        self.assertEqual(compute_real_ev_pct(67.0, 1.43), -4.19)
        self.assertIsNone(compute_real_ev_pct(None, 1.50))

        agent = WinamaxBettingAgent(config=self.config, db=self.db)
        report = agent.run_daily_analysis()
        _, rec_ids = self.db.save_analysis_run(report)
        specs = build_report_card_specs(report, rec_ids=rec_ids, bankroll_snapshot=self.db.get_bankroll())
        if report.top_recommendation:
            self.assertIn(report.top_recommendation.bookmaker, specs[2]["embed"]["description"])

    def test_pending_bet_shows_available_balance_in_header_and_bankroll_embed(self):
        self.db.record_bet("Manchester City vs Tottenham Hotspur", "Victoire Manchester City (1)", stake=10.0, odds=1.64, status="pending")
        bk = self.db.get_bankroll()
        self.assertEqual(bk["available_bankroll"], 40.0)
        self.assertEqual(bk["pending_exposure"], 10.0)

        agent = WinamaxBettingAgent(config=self.config, db=self.db)
        report = agent.run_daily_analysis()
        _, rec_ids = self.db.save_analysis_run(report)
        specs = build_report_card_specs(report, rec_ids=rec_ids, bankroll_snapshot=bk)
        header_desc = specs[0]["embed"]["description"]
        self.assertIn("40.00 €", header_desc)
        self.assertIn("10.00 € en cours", header_desc)
        self.assertIn("Total : 50.00 €", header_desc)

        bk_embed = build_bankroll_embed(bk, self.db.get_odds_quota_info(), agent_stats=self.db.get_agent_performance_stats())
        fields = {f.name: f.value for f in bk_embed.fields}
        self.assertIn("40.00 €", fields["Solde dispo (cash)"])
        self.assertIn("10.00 €", fields["En cours"])
        self.assertIn("50.00 €", fields["Capital total"])
        self.assertIn("🤖 Agent Autonome vs 📊 Radar", fields)

    def test_agent_decision_cards_compact_radar_and_reconstruction(self):
        from winamax_agent.portfolio_manager import AutonomousPortfolioManager

        agent = WinamaxBettingAgent(config=self.config, db=self.db)
        report = agent.run_daily_analysis()
        run_id, rec_ids = self.db.save_analysis_run(report)

        pm = AutonomousPortfolioManager(self.db, self.config)
        decision = pm.decide_and_record(report, run_id, rec_ids)
        d_specs = build_agent_decision_specs(decision)
        self.assertGreaterEqual(len(d_specs), 1)

        radar = build_compact_radar_embed(report)
        self.assertIn("Radar", radar["title"])

        run_row = self.db.get_analysis_run(run_id)
        rebuilt = reconstruct_daily_report(run_row["report"])
        self.assertEqual(rebuilt.total_matches_analyzed, report.total_matches_analyzed)
        all_recs = self.db.get_run_recommendations(run_id)
        for sec, r_id in rec_ids.items():
            self.assertEqual(all_recs.get(sec), r_id)

        dec_embed = build_decisions_embed(self.db.list_agent_decisions())
        self.assertIn("Journal des décisions", dec_embed.title)


if __name__ == "__main__":
    unittest.main()
