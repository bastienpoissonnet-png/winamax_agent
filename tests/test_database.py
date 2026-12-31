"""Unit tests for the SQLite persistence layer (winamax_agent.database)."""

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from winamax_agent.config import AgentConfig
from winamax_agent.database import WinamaxDB
from winamax_agent.models.parlays import ParlayLeg, ParlayOpportunity
from winamax_agent.reporting.reporter import BetRecommendation, DailyReport


class TestWinamaxDatabase(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "agent.db"
        self.db = WinamaxDB(db_path=self.db_path, default_initial_bankroll=100.0)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_initial_bankroll_is_clean_without_importing_json(self):
        data = self.db.get_bankroll()
        self.assertEqual(data["initial_bankroll"], 100.0)
        self.assertEqual(data["current_bankroll"], 100.0)
        self.assertEqual(data["available_bankroll"], 100.0)
        self.assertEqual(data["total_profit"], 0.0)
        self.assertEqual(data["pending_count"], 0)
        self.assertEqual(data["wins"], 0)
        self.assertEqual(data["losses"], 0)
        self.assertEqual(data["voids"], 0)

    def test_record_and_settle_single_bets(self):
        bet1 = self.db.record_bet(
            match_title="PSG vs Nice",
            home_team="Paris Saint-Germain",
            away_team="OGC Nice",
            selection_label="Victoire Paris Saint-Germain (1)",
            selection_key="home",
            stake=10.0,
            odds=2.10,
            status="pending",
        )
        self.assertEqual(bet1["status"], "pending")
        self.assertEqual(self.db.get_bankroll()["pending_exposure"], 10.0)
        self.assertEqual(self.db.get_bankroll()["current_bankroll"], 100.0)
        self.assertEqual(self.db.get_bankroll()["available_bankroll"], 90.0)

        settled1 = self.db.settle_bet(bet1["id"], "win", note="2-0")
        self.assertEqual(settled1["status"], "win")
        self.assertEqual(settled1["net_profit"], 11.0)
        self.assertEqual(self.db.get_bankroll()["current_bankroll"], 111.0)
        self.assertEqual(self.db.get_bankroll()["available_bankroll"], 111.0)

        # Double settlement must raise
        with self.assertRaises(ValueError):
            self.db.settle_bet(bet1["id"], "loss")

        bet2 = self.db.record_bet(
            match_title="Arsenal vs Chelsea",
            selection_label="Victoire Chelsea (2)",
            stake=5.0,
            odds=3.50,
            status="pending",
        )
        self.db.settle_bet(bet2["id"], "loss")
        b = self.db.get_bankroll()
        self.assertEqual(b["current_bankroll"], 106.0)
        self.assertEqual(b["total_profit"], 6.0)
        self.assertEqual(b["wins"], 1)
        self.assertEqual(b["losses"], 1)
        self.assertEqual(b["win_rate_pct"], 50.0)
        self.assertEqual(b["roi_pct"], 40.0)

        bet3 = self.db.record_bet(
            match_title="OM vs OL",
            selection_label="Match Nul (N)",
            stake=4.0,
            odds=3.40,
            status="pending",
        )
        voided = self.db.settle_bet(bet3["id"], "void")
        self.assertEqual(voided["net_profit"], 0.0)
        self.assertEqual(self.db.get_bankroll()["current_bankroll"], 106.0)
        self.assertEqual(self.db.get_bankroll()["available_bankroll"], 106.0)
        self.assertEqual(self.db.get_bankroll()["voids"], 1)

    def test_record_bet_validation(self):
        with self.assertRaises(ValueError):
            self.db.record_bet("A vs B", "1", stake=0.0, odds=1.50)
        with self.assertRaises(ValueError):
            self.db.record_bet("A vs B", "1", stake=5.0, odds=0.90)
        with self.assertRaises(ValueError):
            self.db.record_bet("A vs B", "1", stake=5.0, odds=1.50, status="invalid")

    def test_save_analysis_run_and_recommendations(self):
        rec = BetRecommendation(
            competition="Ligue 1",
            match_title="Paris Saint-Germain vs OGC Nice",
            kickoff="2026-12-30T20:00:00Z",
            market_name="1X2",
            selection_label="Victoire Paris Saint-Germain (1)",
            bookmaker="Winamax",
            winamax_odds=1.65,
            raw_implied_prob_pct=60.6,
            fair_bookmaker_prob_pct=58.0,
            model_true_prob_pct=63.0,
            edge_pct=5.0,
            ev_pct=3.95,
            stake_eur=5.0,
            stake_details="Demi-Kelly",
            point_1_xg="xG",
            point_2_h2h_tactics="H2H",
            point_3_context_form="Form",
            home_team="Paris Saint-Germain",
            away_team="OGC Nice",
            selection_key="home",
        )
        parlay = ParlayOpportunity(
            legs=[
                ParlayLeg(
                    match_title="Arsenal vs Chelsea",
                    competition="Premier League",
                    kickoff="2026-12-31T17:30:00Z",
                    market_type="Double Chance",
                    selection="Arsenal ou Nul (1X)",
                    odds=1.35,
                    model_true_prob=0.80,
                    fair_prob=0.75,
                    home_team="Arsenal",
                    away_team="Chelsea",
                    selection_key="1x",
                ),
                ParlayLeg(
                    match_title="Marseille vs Lyon",
                    competition="Ligue 1",
                    kickoff="2026-12-31T20:00:00Z",
                    market_type="Double Chance",
                    selection="Marseille ou Nul (1X)",
                    odds=1.40,
                    model_true_prob=0.75,
                    fair_prob=0.70,
                    home_team="Marseille",
                    away_team="Lyon",
                    selection_key="1x",
                ),
            ],
            total_odds=1.89,
            combined_true_prob=0.60,
            combined_fair_prob=0.525,
            combined_ev=0.134,
            recommended_stake=3.0,
        )
        report = DailyReport(
            timestamp="2026-12-30 10:00:00",
            total_matches_analyzed=6,
            total_markets_analyzed=60,
            positive_ev_count=4,
            match_of_the_day=rec,
            top_recommendation=rec,
            top_parlay=parlay,
            longshot_recommendation=None,
        )

        run_id, rec_ids = self.db.save_analysis_run(report)
        self.assertGreater(run_id, 0)
        self.assertIn("motd", rec_ids)
        self.assertIn("single", rec_ids)
        self.assertIn("parlay", rec_ids)
        self.assertNotIn("longshot", rec_ids)

        motd_rec = self.db.get_recommendation(rec_ids["motd"])
        self.assertEqual(motd_rec["selection_key"], "home")
        self.assertEqual(motd_rec["home_team"], "Paris Saint-Germain")

        parlay_rec = self.db.get_recommendation(rec_ids["parlay"])
        self.assertEqual(len(parlay_rec["legs"]), 2)
        self.assertEqual(parlay_rec["legs"][0]["selection_key"], "1x")

        latest = self.db.get_latest_analysis()
        self.assertEqual(latest["id"], run_id)
        self.assertEqual(latest["matches_analyzed"], 6)

    def test_odds_cache_ttl_and_quota(self):
        payload = [{"id": "evt_1"}]
        self.db.set_cached_odds("epl_eu_h2h", payload, remaining_requests="412")
        self.assertEqual(self.db.get_cached_odds("epl_eu_h2h", ttl_seconds=3600), payload)

        quota = self.db.get_odds_quota_info()
        self.assertEqual(quota["remaining_requests"], "412")
        self.assertEqual(quota["cached_entries"], 1)

        # Expired TTL returns None
        with patch("winamax_agent.database.time.time", return_value=time.time() + 4000):
            self.assertIsNone(self.db.get_cached_odds("epl_eu_h2h", ttl_seconds=3600))

    def test_config_defaults_to_sqlite_bankroll(self):
        sqlite_path = Path(self.tmp_dir.name) / "cfg.db"
        env = {
            "DB_PATH": str(sqlite_path),
            "TOTAL_BANKROLL": "75.0",
            "DISCORD_CHANNEL_ID": "123456789",
            "ODDS_CACHE_TTL_SECONDS": "3600",
            "DIGEST_HOUR": "11",
            "DIGEST_MINUTE": "30",
        }
        with patch.dict("os.environ", env, clear=False):
            import os
            os.environ.pop("BANKROLL_FILE", None)
            cfg = AgentConfig.from_env(env_path=str(Path(self.tmp_dir.name) / "missing.env"))
            self.assertEqual(cfg.total_bankroll, 75.0)
            self.assertEqual(cfg.discord_channel_id, 123456789)
            self.assertEqual(cfg.odds_cache_ttl_seconds, 3600)
            self.assertEqual(cfg.digest_hour, 11)
            self.assertEqual(cfg.digest_minute, 30)

    def test_agent_decisions_journal_and_stats(self):
        # Record a NO BET decision
        nb = self.db.save_agent_decision(
            run_id=None,
            decision_type="no_bet",
            status="no_bet",
            rationale="Pas d'EV >= +2%",
            decided_by="hard_rule",
        )
        self.assertEqual(nb["status"], "no_bet")

        # Record a bet decision, then place it
        rec_id = self.db.add_recommendation(
            run_id=None,
            section="single",
            match_title="Arsenal vs Chelsea",
            selection_label="Victoire Arsenal (1)",
            odds=1.80,
            recommended_stake=4.0,
            ev_pct=4.5,
            model_prob_pct=58.0,
        )
        dec = self.db.save_agent_decision(
            run_id=None,
            recommendation_id=rec_id,
            decision_type="bet",
            status="pending_confirm",
            section="single",
            match_title="Arsenal vs Chelsea",
            selection_label="Victoire Arsenal (1)",
            odds=1.80,
            ev_pct=4.5,
            kelly_stake=4.0,
            decided_stake=3.0,
            confidence_factor=0.75,
            rationale="Solide à domicile",
        )
        bet = self.db.record_bet(
            "Arsenal vs Chelsea", "Victoire Arsenal (1)", stake=3.0, odds=1.80, source="agent_decision"
        )
        placed = self.db.mark_agent_decision_placed(dec["id"], bet["id"])
        self.assertEqual(placed["status"], "placed")
        self.assertEqual(placed["bet_id"], bet["id"])

        # Already placed cannot be skipped
        with self.assertRaises(ValueError):
            self.db.mark_agent_decision_skipped(dec["id"])

        # Settle agent bet as win and compare vs a radar bet loss
        self.db.settle_bet(bet["id"], "win")
        r_bet = self.db.record_bet("OM vs OL", "1", stake=2.0, odds=2.0, source="discord_button")
        self.db.settle_bet(r_bet["id"], "loss")

        stats = self.db.get_agent_performance_stats()
        self.assertEqual(stats["no_bet_count"], 1)
        self.assertEqual(stats["placed_count"], 1)
        self.assertEqual(stats["agent"]["profit"], 2.4)
        self.assertEqual(stats["radar"]["profit"], -2.0)


if __name__ == "__main__":
    unittest.main()
