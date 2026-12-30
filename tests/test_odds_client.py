"""Unit tests for TheOddsApiClient FR ANJ bookmaker mapping, Pinnacle sharp anchor & totals."""

import unittest

from winamax_agent.ingestion.odds_client import (
    TheOddsApiClient,
    get_bookmaker_display_name,
    normalize_bookmaker_key,
)


class TestOddsClient(unittest.TestCase):

    def test_bookmaker_aliases_and_display_names(self):
        self.assertEqual(normalize_bookmaker_key("winamax"), "winamax_fr")
        self.assertEqual(normalize_bookmaker_key("winamax_fr"), "winamax_fr")
        self.assertEqual(normalize_bookmaker_key("betclic"), "betclic_fr")
        self.assertEqual(normalize_bookmaker_key("unibet"), "unibet_fr")
        self.assertEqual(normalize_bookmaker_key("parionssport"), "parionssport_fr")
        self.assertEqual(get_bookmaker_display_name("winamax_fr"), "Winamax FR")
        self.assertEqual(get_bookmaker_display_name("betclic_fr"), "Betclic FR")

    def test_prefers_winamax_fr_and_extracts_pinnacle_sharp_odds(self):
        client = TheOddsApiClient(api_key="fake", preferred_bookmaker="winamax")
        raw_events = [
            {
                "id": "evt_1",
                "home_team": "Liverpool",
                "away_team": "Arsenal",
                "commence_time": "2026-12-30T20:00:00Z",
                "bookmakers": [
                    {
                        "key": "pinnacle",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Liverpool", "price": 2.00},
                                    {"name": "Draw", "price": 3.60},
                                    {"name": "Arsenal", "price": 3.90},
                                ],
                            },
                            {
                                "key": "totals",
                                "outcomes": [
                                    {"name": "Over", "point": 2.5, "price": 1.80},
                                    {"name": "Under", "point": 2.5, "price": 2.08},
                                ],
                            },
                        ],
                    },
                    {
                        "key": "winamax_fr",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Liverpool", "price": 1.88},
                                    {"name": "Draw", "price": 3.40},
                                    {"name": "Arsenal", "price": 3.70},
                                ],
                            },
                            {
                                "key": "totals",
                                "outcomes": [
                                    {"name": "Over", "point": 1.5, "price": 1.24},
                                    {"name": "Under", "point": 1.5, "price": 3.75},
                                    {"name": "Over", "point": 2.5, "price": 1.72},
                                    {"name": "Under", "point": 2.5, "price": 1.98},
                                    {"name": "Over", "point": 3.5, "price": 2.75},
                                    {"name": "Under", "point": 3.5, "price": 1.40},
                                    {"name": "Over", "point": 4.5, "price": 5.00},
                                ],
                            },
                        ],
                    },
                ],
            }
        ]
        fixtures = client._parse_fixtures(raw_events, "soccer_epl")
        self.assertEqual(len(fixtures), 1)
        f = fixtures[0]
        self.assertEqual(f.bookmaker_name, "Winamax FR")
        self.assertEqual(f.winamax_odds["h2h"].outcomes["home"], 1.88)
        self.assertEqual(f.winamax_odds["totals"].outcomes["over_1.5"], 1.24)
        self.assertEqual(f.winamax_odds["totals"].outcomes["under_3.5"], 1.40)
        self.assertNotIn("over_4.5", f.winamax_odds["totals"].outcomes)
        self.assertIn("h2h", f.sharp_odds)
        self.assertEqual(f.sharp_odds["h2h"].outcomes["home"], 2.00)

    def test_skips_event_without_fr_anj_bookmaker(self):
        client = TheOddsApiClient(api_key="fake", preferred_bookmaker="winamax_fr")
        raw_events = [
            {
                "id": "evt_offshore",
                "home_team": "Team A",
                "away_team": "Team B",
                "commence_time": "2026-12-30T20:00:00Z",
                "bookmakers": [
                    {
                        "key": "pinnacle",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Team A", "price": 2.10},
                                    {"name": "Draw", "price": 3.40},
                                    {"name": "Team B", "price": 3.50},
                                ],
                            }
                        ],
                    }
                ],
            }
        ]
        fixtures = client._parse_fixtures(raw_events, "soccer_epl")
        self.assertEqual(fixtures, [])

    def test_fallback_uses_only_fr_anj_bookmaker(self):
        client = TheOddsApiClient(api_key="fake", preferred_bookmaker="winamax_fr")
        raw_events = [
            {
                "id": "evt_fr_fallback",
                "home_team": "Lyon",
                "away_team": "Lille",
                "commence_time": "2026-12-30T20:00:00Z",
                "bookmakers": [
                    {
                        "key": "pinnacle",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Lyon", "price": 2.50},
                                    {"name": "Draw", "price": 3.30},
                                    {"name": "Lille", "price": 2.90},
                                ],
                            }
                        ],
                    },
                    {
                        "key": "betclic_fr",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Lyon", "price": 2.35},
                                    {"name": "Draw", "price": 3.15},
                                    {"name": "Lille", "price": 2.75},
                                ],
                            }
                        ],
                    },
                ],
            }
        ]
        fixtures = client._parse_fixtures(raw_events, "soccer_france_ligue_one")
        self.assertEqual(len(fixtures), 1)
        self.assertEqual(fixtures[0].bookmaker_name, "Betclic FR")
        self.assertEqual(fixtures[0].winamax_odds["h2h"].outcomes["home"], 2.35)
        self.assertEqual(fixtures[0].sharp_odds["h2h"].outcomes["home"], 2.50)


if __name__ == "__main__":
    unittest.main()
