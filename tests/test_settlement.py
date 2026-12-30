"""Unit tests for the automatic bet settlement engine (winamax_agent.settlement)."""

import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from winamax_agent.database import WinamaxDB
from winamax_agent.settlement import (
    FinishedMatch,
    SettlementEngine,
    evaluate_selection_outcome,
)


class _FakeHttpResp(BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class TestSettlementEngine(unittest.TestCase):

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db = WinamaxDB(Path(self.tmp_dir.name) / "agent.db", default_initial_bankroll=50.0)
        self.engine = SettlementEngine(db=self.db, football_data_api_key="fake_key")

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_evaluate_selection_outcome_all_markets(self):
        # 2-1 score (total = 3)
        self.assertEqual(evaluate_selection_outcome(2, 1, "Victoire PSG (1)", "home"), "win")
        self.assertEqual(evaluate_selection_outcome(2, 1, "Match Nul (N)", "draw"), "loss")
        self.assertEqual(evaluate_selection_outcome(2, 1, "Victoire Nice (2)", "away"), "loss")
        self.assertEqual(evaluate_selection_outcome(2, 1, "PSG ou Nul (1X)", "1x"), "win")
        self.assertEqual(evaluate_selection_outcome(2, 1, "Nul ou Nice (X2)", "x2"), "loss")
        self.assertEqual(evaluate_selection_outcome(2, 1, "12", "12"), "win")
        self.assertEqual(evaluate_selection_outcome(2, 1, "Plus de 1.5 buts", "over_1.5"), "win")
        self.assertEqual(evaluate_selection_outcome(2, 1, "Moins de 1.5 buts", "under_1.5"), "loss")
        self.assertEqual(evaluate_selection_outcome(2, 1, "Plus de 2.5 buts", "over_2.5"), "win")
        self.assertEqual(evaluate_selection_outcome(2, 1, "Moins de 2.5 buts", "under_2.5"), "loss")
        self.assertEqual(evaluate_selection_outcome(2, 1, "Plus de 3.5 buts", "over_3.5"), "loss")
        self.assertEqual(evaluate_selection_outcome(2, 1, "Moins de 3.5 buts", "under_3.5"), "win")

        # Inference without selection_key
        self.assertEqual(evaluate_selection_outcome(1, 1, "Match Nul (N)"), "win")
        self.assertEqual(evaluate_selection_outcome(1, 1, "Arsenal ou Nul (1X)"), "win")
        self.assertEqual(evaluate_selection_outcome(0, 2, "Moins de 2.5 buts"), "win")
        self.assertIsNone(evaluate_selection_outcome(2, 1, "Buteur Mbappé"))

    def test_short_circuits_when_no_pending_bets(self):
        with patch.object(self.engine, "fetch_finished_matches_football_data") as m_fd, \
             patch.object(self.engine, "fetch_finished_matches_fotmob") as m_fm:
            res = self.engine.settle_pending_bets()
            self.assertEqual(res.checked_count, 0)
            m_fd.assert_not_called()
            m_fm.assert_not_called()

    def test_settle_single_and_parlay_bets(self):
        today = datetime.now(timezone.utc)
        kickoff = today.replace(hour=18, minute=0, second=0, microsecond=0).isoformat()

        b_win = self.db.record_bet(
            match_title="Paris SG vs Nice",
            home_team="Paris Saint Germain",
            away_team="Nice",
            selection_label="Victoire Paris Saint Germain (1)",
            selection_key="home",
            kickoff=kickoff,
            stake=10.0,
            odds=1.60,
        )
        b_parlay_win = self.db.record_bet(
            match_title="PSG vs Nice + Arsenal vs Chelsea",
            selection_label="Combiné 2 sélections",
            bet_type="parlay",
            stake=5.0,
            odds=2.20,
            legs=[
                {
                    "match_title": "PSG vs Nice",
                    "home_team": "PSG",
                    "away_team": "Nice",
                    "kickoff": kickoff,
                    "selection": "PSG ou Nul (1X)",
                    "selection_key": "1x",
                },
                {
                    "match_title": "Arsenal vs Chelsea",
                    "home_team": "Arsenal",
                    "away_team": "Chelsea",
                    "kickoff": kickoff,
                    "selection": "Plus de 2.5 buts",
                    "selection_key": "over_2.5",
                },
            ],
        )
        b_parlay_loss = self.db.record_bet(
            match_title="Arsenal vs Chelsea + inconnu",
            selection_label="Combiné 2 sélections",
            bet_type="parlay",
            stake=4.0,
            odds=2.50,
            legs=[
                {
                    "match_title": "Arsenal vs Chelsea",
                    "home_team": "Arsenal",
                    "away_team": "Chelsea",
                    "kickoff": kickoff,
                    "selection": "Moins de 2.5 buts",
                    "selection_key": "under_2.5",
                },
                {
                    "match_title": "Inter vs Milan",
                    "home_team": "Inter",
                    "away_team": "Milan",
                    "kickoff": kickoff,
                    "selection": "Victoire Inter (1)",
                    "selection_key": "home",
                },
            ],
        )
        # Parlay with 1 win leg and 1 unknown leg stays pending
        b_parlay_pending = self.db.record_bet(
            match_title="PSG vs Nice + inconnu",
            selection_label="Combiné 2 sélections",
            bet_type="parlay",
            stake=3.0,
            odds=2.00,
            legs=[
                {
                    "match_title": "PSG vs Nice",
                    "home_team": "PSG",
                    "away_team": "Nice",
                    "kickoff": kickoff,
                    "selection": "PSG ou Nul (1X)",
                    "selection_key": "1x",
                },
                {
                    "match_title": "Inter vs Milan",
                    "home_team": "Inter",
                    "away_team": "Milan",
                    "kickoff": kickoff,
                    "selection": "Victoire Inter (1)",
                    "selection_key": "home",
                },
            ],
        )

        mock_matches = [
            FinishedMatch("Paris Saint-Germain", "OGC Nice", 2, 0, today.date(), "FotMob"),
            FinishedMatch("Arsenal", "Chelsea", 2, 1, today.date(), "Football-Data (PL)"),
        ]

        with patch.object(self.engine, "fetch_finished_matches_football_data", return_value=mock_matches), \
             patch.object(self.engine, "fetch_finished_matches_fotmob", return_value=[]):
            res = self.engine.settle_pending_bets(now_utc=today)

        self.assertEqual(len(res.settled_bets), 3)
        self.assertEqual(self.db.get_bet(b_win["id"])["status"], "win")
        self.assertEqual(self.db.get_bet(b_parlay_win["id"])["status"], "win")
        self.assertEqual(self.db.get_bet(b_parlay_loss["id"])["status"], "loss")
        self.assertEqual(self.db.get_bet(b_parlay_pending["id"])["status"], "pending")
        # 50 + 6.0 (win) + 6.0 (parlay win) - 4.0 (parlay loss) = 58.0
        self.assertEqual(self.db.get_bankroll()["current_bankroll"], 58.0)

    def test_overdue_bet_flagged_once(self):
        old_kickoff = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        bet = self.db.record_bet(
            match_title="Equipe A vs Equipe B",
            selection_label="Buteur inconnu",
            kickoff=old_kickoff,
            stake=2.0,
            odds=3.20,
        )
        with patch.object(self.engine, "fetch_finished_matches_football_data", return_value=[]), \
             patch.object(self.engine, "fetch_finished_matches_fotmob", return_value=[]):
            first = self.engine.settle_pending_bets()
            second = self.engine.settle_pending_bets()

        self.assertEqual(len(first.unresolved_overdue), 1)
        self.assertEqual(first.unresolved_overdue[0]["id"], bet["id"])
        self.assertEqual(len(second.unresolved_overdue), 0)

    def test_parse_fotmob_and_football_data_responses(self):
        fd_payload = {
            "matches": [
                {
                    "utcDate": "2026-12-30T20:00:00Z",
                    "homeTeam": {"name": "Paris Saint-Germain FC"},
                    "awayTeam": {"name": "OGC Nice"},
                    "score": {"fullTime": {"home": 3, "away": 1}},
                }
            ]
        }
        fm_payload = {
            "leagues": [
                {
                    "matches": [
                        {
                            "status": {"finished": True, "scoreStr": "2 - 0", "utcTime": "2026-12-30T19:00:00Z"},
                            "home": {"name": "Arsenal"},
                            "away": {"name": "Chelsea"},
                        },
                        {
                            "status": {"finished": False, "scoreStr": "0 - 0"},
                            "home": {"name": "Lyon"},
                            "away": {"name": "Lille"},
                        },
                    ]
                }
            ]
        }
        target = {date(2026, 12, 30)}
        with patch("urllib.request.urlopen", side_effect=lambda *a, **kw: _FakeHttpResp(json.dumps(fd_payload).encode())):
            fd_matches = self.engine.fetch_finished_matches_football_data(target)
        self.assertGreaterEqual(len(fd_matches), 1)
        self.assertEqual(fd_matches[0].home_goals, 3)

        with patch("urllib.request.urlopen", side_effect=lambda *a, **kw: _FakeHttpResp(json.dumps(fm_payload).encode())):
            fm_matches = self.engine.fetch_finished_matches_fotmob(target)
        self.assertEqual(len(fm_matches), 1)
        self.assertEqual(fm_matches[0].home_team, "Arsenal")
        self.assertEqual(fm_matches[0].home_goals, 2)


if __name__ == "__main__":
    unittest.main()
