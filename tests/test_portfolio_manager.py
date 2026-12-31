"""Unit tests for AutonomousPortfolioManager (winamax_agent.portfolio_manager)."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from winamax_agent.config import AgentConfig
from winamax_agent.database import WinamaxDB
from winamax_agent.portfolio_manager import AutonomousPortfolioManager
from winamax_agent.reporting.reporter import BetRecommendation, DailyReport


class _FakeModels:
    def __init__(self, text_or_exc):
        self._item = text_or_exc

    def generate_content(self, model, contents, config):
        if isinstance(self._item, Exception):
            raise self._item
        return SimpleNamespace(text=self._item)


class _FakeClient:
    def __init__(self, text_or_exc):
        self.models = _FakeModels(text_or_exc)


def _make_rec(match: str, home: str, away: str, selection: str, odds: float, ev_pct: float, stake: float, is_fallback: bool = False) -> BetRecommendation:
    return BetRecommendation(
        competition="Premier League",
        match_title=match,
        kickoff="2026-12-31T20:00:00Z",
        market_name="1X2",
        selection_label=selection,
        bookmaker="Winamax FR",
        winamax_odds=odds,
        raw_implied_prob_pct=55.0,
        fair_bookmaker_prob_pct=52.0,
        model_true_prob_pct=58.0,
        edge_pct=6.0,
        ev_pct=ev_pct,
        stake_eur=stake,
        stake_details="Kelly",
        point_1_xg="xG ok",
        point_2_h2h_tactics="H2H ok",
        point_3_context_form="Forme ok",
        home_team=home,
        away_team=away,
        selection_key="home",
        is_fallback=is_fallback,
    )


class TestPortfolioManager(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp_dir.name) / "agent.db"
        self.db = WinamaxDB(self.db_path, default_initial_bankroll=50.0)
        self.config = AgentConfig(
            odds_api_key="",
            simulation_mode=True,
            output_dir=Path(self.tmp_dir.name),
            db_path=self.db_path,
            min_stake=1.0,
            agent_min_ev=0.02,
            agent_max_bets_per_day=2,
            agent_max_single_pct=0.12,
            agent_max_parlay_pct=0.10,
            agent_max_longshot_pct=0.05,
            agent_max_exposure_pct=0.35,
            agent_survival_threshold=15.0,
        )

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_no_bet_when_only_fallback_or_low_ev(self):
        fb = _make_rec("Arsenal vs Chelsea", "Arsenal", "Chelsea", "Victoire Arsenal (1)", 1.80, -2.0, 1.0, is_fallback=True)
        low_ev = _make_rec("OM vs OL", "OM", "OL", "Victoire OM (1)", 1.90, 1.2, 2.0, is_fallback=False)
        report = DailyReport("2026-12-31 10:00:00", 2, 10, 1, match_of_the_day=fb, top_recommendation=low_ev)
        run_id, rec_ids = self.db.save_analysis_run(report)

        pm = AutonomousPortfolioManager(self.db, self.config)
        res = pm.decide_and_record(report, run_id, rec_ids)
        self.assertEqual(res.action, "no_bet")
        self.assertEqual(res.decided_by, "hard_rule")
        self.assertEqual(res.candidates_considered, 0)
        self.assertEqual(self.db.list_agent_decisions()[0]["status"], "no_bet")

    def test_no_bet_when_exposure_limit_reached(self):
        # 50 € bankroll * 35% = 17.50 € max exposure. Place 17.00 € -> remaining 0.50 € < 1.00 €
        self.db.record_bet("Match X vs Match Y", "1", stake=17.0, odds=1.80, status="pending")
        rec = _make_rec("Arsenal vs Chelsea", "Arsenal", "Chelsea", "Victoire Arsenal (1)", 1.80, 5.0, 3.0)
        report = DailyReport("2026-12-31 10:00:00", 1, 5, 1, top_recommendation=rec)
        run_id, rec_ids = self.db.save_analysis_run(report)

        pm = AutonomousPortfolioManager(self.db, self.config)
        res = pm.decide_and_record(report, run_id, rec_ids)
        self.assertEqual(res.action, "no_bet")
        self.assertIn("exposition maximal", res.summary_rationale)

    def test_excludes_matches_already_pending(self):
        self.db.record_bet(
            "Manchester City vs Tottenham Hotspur",
            "Victoire Manchester City (1)",
            home_team="Manchester City",
            away_team="Tottenham Hotspur",
            stake=4.0,
            odds=1.64,
            status="pending",
        )
        dup = _make_rec("Man City vs Tottenham", "Man City", "Tottenham", "Victoire Man City (1)", 1.64, 6.0, 3.0)
        fresh = _make_rec("Liverpool vs Arsenal", "Liverpool", "Arsenal", "Victoire Liverpool (1)", 1.85, 5.0, 3.0)
        report = DailyReport(
            "2026-12-31 10:00:00", 2, 10, 2,
            match_of_the_day=dup,
            top_recommendation=fresh,
        )
        run_id, rec_ids = self.db.save_analysis_run(report)

        pm = AutonomousPortfolioManager(self.db, self.config)
        res = pm.decide_and_record(report, run_id, rec_ids)
        self.assertEqual(res.action, "bet")
        self.assertEqual(len(res.picks), 1)
        self.assertEqual(res.picks[0].candidate.match_title, "Liverpool vs Arsenal")

    def test_gemini_arbitration_clamps_confidence_and_pick_count(self):
        r1 = _make_rec("Arsenal vs Chelsea", "Arsenal", "Chelsea", "Victoire Arsenal (1)", 1.80, 5.0, 4.0)
        r2 = _make_rec("Liverpool vs Everton", "Liverpool", "Everton", "Victoire Liverpool (1)", 1.70, 4.5, 4.0)
        r3 = _make_rec("PSG vs Nice", "PSG", "Nice", "Victoire PSG (1)", 1.60, 4.0, 3.0)
        report = DailyReport(
            "2026-12-31 10:00:00", 3, 15, 3,
            match_of_the_day=r1,
            top_recommendation=r2,
            secondary_recommendations=[r3],
        )
        run_id, rec_ids = self.db.save_analysis_run(report)

        # Gemini hallucinates confidence_factor=5.0 and tries to pick 3 bets
        fake_resp = json.dumps({
            "action": "bet",
            "picks": [
                {"candidate_index": 0, "confidence_factor": 5.0, "rationale": "Top pick"},
                {"candidate_index": 1, "confidence_factor": 0.5, "rationale": "Prudent"},
                {"candidate_index": 2, "confidence_factor": 0.8, "rationale": "Should be dropped"},
            ],
            "summary_rationale": "2 paris sélectionnés.",
        })
        pm = AutonomousPortfolioManager(self.db, self.config, client=_FakeClient(fake_resp))
        res = pm.decide_and_record(report, run_id, rec_ids)

        self.assertEqual(res.decided_by, "gemini")
        self.assertEqual(len(res.picks), 2)
        # First pick clamped to 1.0x (not 5.0x)
        self.assertEqual(res.picks[0].confidence_factor, 1.0)
        self.assertEqual(res.picks[0].decided_stake, 4.0)
        # Second pick modulated down to 0.5x = 2.00 €
        self.assertEqual(res.picks[1].confidence_factor, 0.5)
        self.assertEqual(res.picks[1].decided_stake, 2.0)

    def test_fallback_when_gemini_raises(self):
        r1 = _make_rec("Arsenal vs Chelsea", "Arsenal", "Chelsea", "Victoire Arsenal (1)", 1.80, 5.0, 3.0)
        report = DailyReport("2026-12-31 10:00:00", 1, 5, 1, top_recommendation=r1)
        run_id, rec_ids = self.db.save_analysis_run(report)

        pm = AutonomousPortfolioManager(self.db, self.config, client=_FakeClient(RuntimeError("boom")))
        res = pm.decide_and_record(report, run_id, rec_ids)
        self.assertEqual(res.action, "bet")
        self.assertEqual(res.decided_by, "quantitative_fallback")
        self.assertEqual(len(res.picks), 1)

    def test_survival_mode_caps_stake_at_2_eur(self):
        low_db = WinamaxDB(Path(self.tmp_dir.name) / "low.db", default_initial_bankroll=12.0)
        r1 = _make_rec("Arsenal vs Chelsea", "Arsenal", "Chelsea", "Victoire Arsenal (1)", 1.80, 6.0, 5.0)
        report = DailyReport("2026-12-31 10:00:00", 1, 5, 1, top_recommendation=r1)
        run_id, rec_ids = low_db.save_analysis_run(report)

        pm = AutonomousPortfolioManager(low_db, self.config)
        res = pm.decide_and_record(report, run_id, rec_ids)
        self.assertTrue(res.survival_mode)
        self.assertEqual(res.action, "bet")
        # 12 € * 12% = 1.44 € (<= 2.00 €)
        self.assertLessEqual(res.picks[0].decided_stake, 2.00)
        self.assertLessEqual(res.picks[0].decided_stake, res.max_exposure_eur)


if __name__ == "__main__":
    unittest.main()
