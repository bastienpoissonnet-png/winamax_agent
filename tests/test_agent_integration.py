"""End-to-end integration tests for the Winamax Betting Agent pipeline."""

import shutil
import tempfile
import unittest
from pathlib import Path
from winamax_agent.agent import WinamaxBettingAgent
from winamax_agent.config import AgentConfig
from winamax_agent.reporting.exporters import export_to_json, export_to_markdown


class TestAgentIntegration(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.config = AgentConfig(
            odds_api_key="",
            simulation_mode=True,
            total_bankroll=500.0,
            kelly_fraction=0.50,
            min_stake=1.0,
            max_stake=20.0,
            min_ev_threshold=0.0,
            output_dir=Path(self.temp_dir),
        )
        self.agent = WinamaxBettingAgent(config=self.config)

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_end_to_end_analysis(self):
        report = self.agent.run_daily_analysis()

        # Check report metrics
        self.assertGreater(report.total_matches_analyzed, 0)
        self.assertGreater(report.total_markets_analyzed, 0)

        # Check console rendering does not fail and includes Sections 1, 2, 3, and 4
        console_output = report.render_console()
        self.assertIn("WINAMAX VALUE BETTING AGENT", console_output)
        self.assertIn("SECTION 1 : LE MATCH DU JOUR", console_output)
        self.assertIn("SECTION 2 : LE MEILLEUR PARI SIMPLE", console_output)
        self.assertIn("SECTION 3 : LE MEILLEUR COMBINÉ DU JOUR", console_output)
        self.assertIn("SECTION 4 : LA « COTE OSÉE »", console_output)

        if report.match_of_the_day:
            motd = report.match_of_the_day
            self.assertGreater(motd.stake_eur, 0.0)
            self.assertGreater(motd.ev_pct, 0.0)

        if report.top_recommendation:
            rec = report.top_recommendation
            # Check single bet sweet spot constraints
            self.assertGreaterEqual(rec.stake_eur, 1.0)
            self.assertLessEqual(rec.stake_eur, 20.0)
            self.assertGreaterEqual(rec.winamax_odds, 1.50)
            self.assertLessEqual(rec.winamax_odds, 3.00)
            self.assertGreater(rec.ev_pct, 0.0)

            # Check 3-point analytical justifications are present
            self.assertTrue(len(rec.point_1_xg) > 20)
            self.assertTrue(len(rec.point_2_h2h_tactics) > 20)
            self.assertTrue(len(rec.point_3_context_form) > 20)

        # Check Intelligent Parlay Section 3
        if report.top_parlay:
            parlay = report.top_parlay
            self.assertIn(parlay.legs_count, [2, 3])
            self.assertGreaterEqual(parlay.total_odds, 1.80)
            self.assertLessEqual(parlay.total_odds, 4.00)
            self.assertGreater(parlay.combined_ev, 0.0)
            self.assertGreaterEqual(parlay.recommended_stake, 1.0)
            self.assertLessEqual(parlay.recommended_stake, 15.0)
            self.assertTrue(len(parlay.cross_justification) > 30)

            # Check leg independence (distinct matches)
            match_titles = [leg.match_title for leg in parlay.legs]
            self.assertEqual(len(set(match_titles)), len(match_titles))

        # Check Cote Osée Section 4
        if report.longshot_recommendation:
            ls = report.longshot_recommendation
            self.assertGreaterEqual(ls.winamax_odds, 4.00)
            if not ls.is_fallback:
                self.assertGreater(ls.ev_pct, 0.0)
            self.assertGreaterEqual(ls.stake_eur, 1.0)
            self.assertLessEqual(ls.stake_eur, 5.0)

        # Test Markdown and JSON exports
        md_file = Path(self.temp_dir) / "test_report.md"
        json_file = Path(self.temp_dir) / "test_report.json"

        export_to_markdown(report, md_file)
        export_to_json(report, json_file)

        self.assertTrue(md_file.exists())
        self.assertTrue(json_file.exists())
        self.assertGreater(md_file.stat().st_size, 100)
        self.assertGreater(json_file.stat().st_size, 100)

        md_content = md_file.read_text(encoding="utf-8")
        self.assertIn("Section 1 : Le Match du Jour", md_content)
        self.assertIn("Section 2 : Le Meilleur Pari Simple", md_content)
        self.assertIn("Section 3 : Le Meilleur Combiné", md_content)
        self.assertIn("Section 4 : La « Cote Osée »", md_content)
        self.assertIn("OPPORTUNITÉ VALIDÉE", md_content)

    def test_automatic_fallback_when_no_positive_ev(self):
        """Tests that when market is unfavorable (EV > 0 unreachable), all sections produce fallback choices."""
        harsh_config = AgentConfig(
            odds_api_key="",
            simulation_mode=True,
            total_bankroll=500.0,
            kelly_fraction=0.50,
            min_stake=1.0,
            max_stake=20.0,
            min_ev_threshold=0.99,  # Impossible threshold forcing all sections into fallback
            fallback_stake=1.00,
            output_dir=Path(self.temp_dir),
        )
        harsh_agent = WinamaxBettingAgent(config=harsh_config)
        report = harsh_agent.run_daily_analysis()

        # Section 1 : Match du Jour fallback
        self.assertIsNotNone(report.match_of_the_day)
        self.assertTrue(report.match_of_the_day.is_fallback)
        self.assertIn("CHOIX DE SECOURS", report.match_of_the_day.status_badge)
        self.assertEqual(report.match_of_the_day.stake_eur, 1.00)
        self.assertIn("OPTION DE SECOURS", report.match_of_the_day.warning_message)

        # Section 2 : Pari Simple fallback
        self.assertIsNotNone(report.top_recommendation)
        self.assertTrue(report.top_recommendation.is_fallback)
        self.assertIn("CHOIX DE SECOURS", report.top_recommendation.status_badge)
        self.assertEqual(report.top_recommendation.stake_eur, 1.00)
        self.assertIn("OPTION DE SECOURS", report.top_recommendation.warning_message)

        # Section 3 : Combiné fallback
        self.assertIsNotNone(report.top_parlay)
        self.assertTrue(report.top_parlay.is_fallback)
        self.assertIn("CHOIX DE SECOURS", report.top_parlay.status_badge)
        self.assertEqual(report.top_parlay.recommended_stake, 1.00)
        self.assertIn("OPTION DE SECOURS", report.top_parlay.warning_message)

        # Section 4 : Cote Osée fallback
        self.assertIsNotNone(report.longshot_recommendation)
        self.assertTrue(report.longshot_recommendation.is_fallback)
        self.assertIn("CHOIX DE SECOURS", report.longshot_recommendation.status_badge)
        self.assertEqual(report.longshot_recommendation.stake_eur, 1.00)
        self.assertIn("OPTION DE SECOURS", report.longshot_recommendation.warning_message)

        # Verify console output and markdown export
        console_out = report.render_console()
        self.assertIn("CHOIX DE SECOURS", console_out)
        self.assertIn("OPTION DE SECOURS — SOUS-OPTIMALE", console_out)

        fb_md = Path(self.temp_dir) / "harsh_report.md"
        export_to_markdown(report, fb_md)
        fb_content = fb_md.read_text(encoding="utf-8")
        self.assertIn("CHOIX DE SECOURS (SOUS-OPTIMAL / RECOMMANDATION PAR DÉFAUT)", fb_content)
        self.assertIn("OPTION DE SECOURS — SOUS-OPTIMALE", fb_content)

    def test_strict_odds_bounds_enforcement(self):
        """Tests that absolute floor (>= 1.05) and daring odds ceiling (<= 10.00) are enforced."""
        # 1. Config defaults
        self.assertEqual(self.config.absolute_min_odds, 1.05)
        self.assertEqual(self.config.longshot_max_odds, 10.00)

        # 2. Run analysis and verify no selection has odds < 1.05
        report = self.agent.run_daily_analysis()
        if report.match_of_the_day:
            self.assertGreaterEqual(report.match_of_the_day.winamax_odds, 1.05)
        if report.top_recommendation:
            self.assertGreaterEqual(report.top_recommendation.winamax_odds, 1.05)
        if report.longshot_recommendation:
            self.assertGreaterEqual(report.longshot_recommendation.winamax_odds, 4.00)
            self.assertLessEqual(report.longshot_recommendation.winamax_odds, 10.00)

        # Verify all secondary recommendations are within [1.05, 10.00] and have EV > 0
        for sec in report.secondary_recommendations:
            self.assertGreaterEqual(sec.winamax_odds, 1.05)
            self.assertLessEqual(sec.winamax_odds, 10.00)
            self.assertGreater(sec.ev_pct, 0.0)

        # 3. If absolute_min_odds is set very high (e.g. 10.00), no match of the day is playable
        high_floor_config = AgentConfig(
            odds_api_key="",
            simulation_mode=True,
            absolute_min_odds=10.00,
            output_dir=Path(self.temp_dir),
        )
        high_floor_agent = WinamaxBettingAgent(config=high_floor_config)
        report_high_floor = high_floor_agent.run_daily_analysis()
        self.assertIsNone(report_high_floor.match_of_the_day)

    def test_sporting_realism_and_pitch_dynamics(self):
        """Tests that Section 1 & 2 selections satisfy solid winner criteria and include pitch dynamics."""
        report = self.agent.run_daily_analysis()

        # 1. Section 1 : Match du Jour (solid winner probability)
        if report.match_of_the_day:
            motd = report.match_of_the_day
            self.assertTrue(len(motd.pitch_dynamic) > 10)
            if not motd.is_fallback:
                is_straight = any(k in motd.selection_label for k in ["(1)", "(2)"]) or ("Victoire" in motd.selection_label and "Nul" not in motd.selection_label)
                is_dc = any(k in motd.selection_label for k in ["(1X)", "(X2)", "(12)", "ou Nul"])
                if is_straight:
                    self.assertGreaterEqual(motd.model_true_prob_pct, 48.0)
                elif is_dc:
                    self.assertGreaterEqual(motd.model_true_prob_pct, 60.0)

        # 2. Section 2 : Top Recommendation (solid winner probability)
        if report.top_recommendation:
            top = report.top_recommendation
            self.assertTrue(len(top.pitch_dynamic) > 10)
            if not top.is_fallback:
                is_straight = any(k in top.selection_label for k in ["(1)", "(2)"]) or ("Victoire" in top.selection_label and "Nul" not in top.selection_label)
                is_dc = any(k in top.selection_label for k in ["(1X)", "(X2)", "(12)", "ou Nul"])
                if is_straight:
                    self.assertGreaterEqual(top.model_true_prob_pct, 48.0)
                elif is_dc:
                    self.assertGreaterEqual(top.model_true_prob_pct, 60.0)

        # 3. Console & Markdown reporting include pitch dynamic
        console_out = report.render_console()
        self.assertIn("Dynamique terrain", console_out)

        md_path = Path(self.temp_dir) / "dynamic_report.md"
        export_to_markdown(report, md_path)
        md_text = md_path.read_text(encoding="utf-8")
        self.assertIn("Dynamique concrète de terrain", md_text)

    def test_softened_thresholds_and_pari_simple_priority(self):
        """Tests that 48% (straight win) and 60% (double chance) are accepted, and EV > 0 sweet spot picks prevent fallback."""
        from winamax_agent.reporting.reporter import BetRecommendation

        # 1. Test _is_solid_winner_pick with 50-52% on 2.10 (straight win)
        rec_straight_51 = BetRecommendation(
            competition="La Liga",
            match_title="Atletico Madrid vs Sevilla",
            kickoff="2026-10-10T21:00:00Z",
            market_name="1X2 (Résultat)",
            selection_label="Victoire Atletico Madrid (1)",
            bookmaker="Winamax",
            winamax_odds=2.10,
            raw_implied_prob_pct=47.6,
            fair_bookmaker_prob_pct=45.0,
            model_true_prob_pct=51.0,
            edge_pct=6.0,
            ev_pct=7.1,
            stake_eur=10.0,
            stake_details="Kelly sizing",
            point_1_xg="",
            point_2_h2h_tactics="",
            point_3_context_form="",
        )
        self.assertTrue(self.agent._is_solid_winner_pick(rec_straight_51))

        # Straight win below 48% is rejected as solid
        rec_straight_46 = BetRecommendation(
            competition="La Liga",
            match_title="Valencia vs Betis",
            kickoff="2026-10-10T21:00:00Z",
            market_name="1X2 (Résultat)",
            selection_label="Victoire Valencia (1)",
            bookmaker="Winamax",
            winamax_odds=2.30,
            raw_implied_prob_pct=43.5,
            fair_bookmaker_prob_pct=41.0,
            model_true_prob_pct=46.0,
            edge_pct=5.0,
            ev_pct=5.8,
            stake_eur=5.0,
            stake_details="Kelly sizing",
            point_1_xg="",
            point_2_h2h_tactics="",
            point_3_context_form="",
        )
        self.assertFalse(self.agent._is_solid_winner_pick(rec_straight_46))

        # 2. Test Double Chance with 61% (accepted >= 60%) vs 58% (rejected < 60%)
        rec_dc_61 = BetRecommendation(
            competition="Premier League",
            match_title="Liverpool vs Man City",
            kickoff="2026-10-11T17:30:00Z",
            market_name="Double Chance (Sécurisation)",
            selection_label="Liverpool ou Nul (1X)",
            bookmaker="Winamax",
            winamax_odds=1.72,
            raw_implied_prob_pct=58.1,
            fair_bookmaker_prob_pct=55.0,
            model_true_prob_pct=61.0,
            edge_pct=6.0,
            ev_pct=4.9,
            stake_eur=10.0,
            stake_details="Kelly sizing",
            point_1_xg="",
            point_2_h2h_tactics="",
            point_3_context_form="",
        )
        self.assertTrue(self.agent._is_solid_winner_pick(rec_dc_61))

        rec_dc_58 = BetRecommendation(
            competition="Premier League",
            match_title="Liverpool vs Man City",
            kickoff="2026-10-11T17:30:00Z",
            market_name="Double Chance (Sécurisation)",
            selection_label="Liverpool ou Nul (1X)",
            bookmaker="Winamax",
            winamax_odds=1.80,
            raw_implied_prob_pct=55.5,
            fair_bookmaker_prob_pct=52.0,
            model_true_prob_pct=58.0,
            edge_pct=6.0,
            ev_pct=4.4,
            stake_eur=10.0,
            stake_details="Kelly sizing",
            point_1_xg="",
            point_2_h2h_tactics="",
            point_3_context_form="",
        )
        self.assertFalse(self.agent._is_solid_winner_pick(rec_dc_58))

        # 3. Test that run_daily_analysis chooses a validated top_recommendation (is_fallback == False)
        report = self.agent.run_daily_analysis()
        self.assertIsNotNone(report.top_recommendation)
        self.assertFalse(report.top_recommendation.is_fallback)
        self.assertIn("OPPORTUNITÉ VALIDÉE", report.top_recommendation.status_badge)
        self.assertGreater(report.top_recommendation.ev_pct, 0.0)

    def test_double_chance_disabled_by_default(self):
        """Ensures synthetic Double Chance (1X/X2) markets are disabled by default."""
        self.assertFalse(self.config.enable_double_chance)
        fixtures = self.agent.fetch_fixtures()
        for fix in fixtures:
            opps = self.agent.analyze_fixture(fix)
            dc_opps = [o for o in opps if "Double Chance" in o.market_type or o.selection_key in ("1x", "x2")]
            self.assertEqual(dc_opps, [], f"Double Chance trouvée pour {fix.home_team} vs {fix.away_team}")

    def test_kelly_uses_available_bankroll_and_caps_stakes(self):
        """When pending bets tie up part of the bankroll, Kelly sizing and caps use available cash only."""
        from winamax_agent.database import WinamaxDB

        db_path = Path(self.temp_dir) / "avail.db"
        db = WinamaxDB(db_path=db_path, default_initial_bankroll=50.0)
        db.record_bet("Man City vs Tottenham", "Victoire Man City (1)", stake=45.0, odds=1.64, status="pending")

        cfg = AgentConfig(
            odds_api_key="",
            simulation_mode=True,
            total_bankroll=50.0,
            min_stake=1.0,
            max_stake=20.0,
            min_ev_threshold=0.0,
            output_dir=Path(self.temp_dir),
            db_path=db_path,
        )
        agent = WinamaxBettingAgent(config=cfg, db=db)
        report = agent.run_daily_analysis()
        self.assertEqual(report.current_bankroll, 5.0)
        for rec in [report.match_of_the_day, report.top_recommendation, report.longshot_recommendation, *report.secondary_recommendations]:
            if rec is not None:
                self.assertLessEqual(rec.stake_eur, 5.0)
        for p in [report.top_parlay, *report.secondary_parlays]:
            if p is not None:
                self.assertLessEqual(p.recommended_stake, 5.0)

        # Fully tied up bankroll (0.00 € available) -> all recommended stakes drop to 0.00 €
        db.record_bet("Arsenal vs Chelsea", "Victoire Arsenal (1)", stake=5.0, odds=1.80, status="pending")
        report_zero = agent.run_daily_analysis()
        self.assertEqual(report_zero.current_bankroll, 0.0)
        for rec in [report_zero.match_of_the_day, report_zero.top_recommendation, report_zero.longshot_recommendation, *report_zero.secondary_recommendations]:
            if rec is not None:
                self.assertEqual(rec.stake_eur, 0.0)
        for p in [report_zero.top_parlay, *report_zero.secondary_parlays]:
            if p is not None:
                self.assertEqual(p.recommended_stake, 0.0)


if __name__ == "__main__":
    unittest.main()



