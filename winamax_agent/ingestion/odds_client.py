"""Client for fetching sports odds from The Odds API with Winamax focus."""

from __future__ import annotations
import json
import logging
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# Clés officielles The Odds API v4 (regions=eu) pour les bookmakers agréés ANJ (France)
BOOKMAKER_ALIASES: Dict[str, str] = {
    "winamax": "winamax_fr",
    "betclic": "betclic_fr",
    "unibet": "unibet_fr",
    "parionssport": "parionssport_fr",
    "parions_sport": "parionssport_fr",
}
FR_ANJ_BOOKMAKERS = ("winamax_fr", "betclic_fr", "unibet_fr", "parionssport_fr")
BOOKMAKER_DISPLAY_NAMES: Dict[str, str] = {
    "winamax_fr": "Winamax FR",
    "betclic_fr": "Betclic FR",
    "unibet_fr": "Unibet FR",
    "parionssport_fr": "Parions Sport FR",
    "winamax": "Winamax FR",
}
SHARP_BOOKMAKER_KEY = "pinnacle"
SUPPORTED_TOTAL_POINTS = (1.5, 2.5, 3.5)


def normalize_bookmaker_key(key: str) -> str:
    """Normalise une clé bookmaker (ex: 'winamax' -> 'winamax_fr')."""
    cleaned = (key or "").strip().lower()
    return BOOKMAKER_ALIASES.get(cleaned, cleaned or "winamax_fr")


def get_bookmaker_display_name(key: str) -> str:
    """Retourne le nom lisible d'un bookmaker à partir de sa clé The Odds API."""
    cleaned = (key or "").strip().lower()
    return BOOKMAKER_DISPLAY_NAMES.get(cleaned, cleaned or "Winamax FR")


@dataclass
class MarketOdds:
    """Standardized representation of odds for a match market."""
    bookmaker: str
    market_key: str          # "h2h" or "totals"
    outcomes: Dict[str, float]  # e.g. {"home": 2.10, "draw": 3.40, "away": 3.60} or {"over_2.5": 1.85, "under_2.5": 1.95}


@dataclass
class MatchFixture:
    """Fixture with bookmaker odds."""
    id: str
    sport_key: str
    competition_name: str
    commence_time: str
    home_team: str
    away_team: str
    winamax_odds: Dict[str, MarketOdds]
    bookmaker_name: str = "Winamax FR"
    sharp_odds: Dict[str, MarketOdds] = field(default_factory=dict)


class TheOddsApiClient:
    """HTTP client for The Odds API supporting European markets and Winamax."""

    BASE_URL = "https://api.the-odds-api.com/v4/sports"

    def __init__(
        self,
        api_key: str,
        preferred_bookmaker: str = "winamax_fr",
        cache_ttl_seconds: int = 7200,
        db: Optional[Any] = None,
    ):
        self.api_key = api_key
        self.preferred_bookmaker = normalize_bookmaker_key(preferred_bookmaker)
        self.cache_ttl = cache_ttl_seconds
        self.db = db
        self._cache: Dict[str, tuple[float, Any]] = {}

    def fetch_odds_for_sport(
        self,
        sport_key: str,
        regions: str = "eu",
        markets: str = "h2h,totals",
        force_refresh: bool = False,
    ) -> List[MatchFixture]:
        """Fetches upcoming fixtures and odds for a specific sport/league."""
        if not self.api_key:
            raise ValueError("The Odds API key is not configured.")

        cache_key = f"{sport_key}_{regions}_{markets}"
        now = time.time()
        if not force_refresh:
            if cache_key in self._cache:
                timestamp, data = self._cache[cache_key]
                if now - timestamp < self.cache_ttl:
                    logger.info(f"Using memory-cached odds for {sport_key}")
                    return self._parse_fixtures(data, sport_key)

            if self.db is not None:
                try:
                    cached_payload = self.db.get_cached_odds(cache_key, self.cache_ttl)
                    if cached_payload is not None:
                        self._cache[cache_key] = (now, cached_payload)
                        logger.info(f"Using SQLite-cached odds for {sport_key}")
                        return self._parse_fixtures(cached_payload, sport_key)
                except Exception as e:
                    logger.warning(f"Could not read SQLite odds cache for {sport_key}: {e}")

        params = {
            "apiKey": self.api_key,
            "regions": regions,
            "markets": markets,
            "oddsFormat": "decimal",
            "dateFormat": "iso",
        }
        query_string = urllib.parse.urlencode(params)
        url = f"{self.BASE_URL}/{sport_key}/odds/?{query_string}"

        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "WinamaxBettingAgent/1.0",
                "Accept": "application/json",
            },
        )

        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                remaining_requests = response.headers.get("x-requests-remaining")
                if remaining_requests:
                    logger.info(f"The Odds API quota remaining: {remaining_requests}")
                payload = json.loads(response.read().decode("utf-8"))
                self._cache[cache_key] = (now, payload)
                if self.db is not None:
                    try:
                        self.db.set_cached_odds(
                            cache_key=cache_key,
                            payload=payload,
                            remaining_requests=remaining_requests,
                        )
                    except Exception as e:
                        logger.warning(f"Could not save SQLite odds cache for {sport_key}: {e}")
                return self._parse_fixtures(payload, sport_key)
        except urllib.error.HTTPError as e:
            logger.error(f"HTTP Error {e.code} querying The Odds API: {e.reason}")
            raise
        except Exception as e:
            logger.error(f"Failed to fetch odds from The Odds API: {e}")
            raise

    def _parse_fixtures(self, raw_events: List[Dict[str, Any]], sport_key: str) -> List[MatchFixture]:
        """Transforms raw API response into standardized MatchFixture objects."""
        fixtures: List[MatchFixture] = []

        comp_name_map = {
            "soccer_uefa_nations_league": "UEFA Nations League",
            "soccer_france_ligue_one": "Ligue 1 McDonald's",
            "soccer_epl": "Premier League",
            "soccer_spain_la_liga": "La Liga",
            "soccer_italy_serie_a": "Serie A",
            "soccer_germany_bundesliga": "Bundesliga",
            "soccer_uefa_champs_league": "UEFA Champions League",
            "soccer_uefa_europa_league": "UEFA Europa League",
        }
        comp_title = comp_name_map.get(sport_key, sport_key)

        for event in raw_events:
            event_id = event.get("id", "")
            home_team = event.get("home_team", "")
            away_team = event.get("away_team", "")
            commence_time = event.get("commence_time", "")
            bookmakers_list = event.get("bookmakers", [])

            # Sélection stricte : bookmaker préféré, puis uniquement les bookmakers FR agréés ANJ
            chosen_bm = None
            for bm in bookmakers_list:
                if normalize_bookmaker_key(bm.get("key", "")) == self.preferred_bookmaker:
                    chosen_bm = bm
                    break

            if not chosen_bm and bookmakers_list:
                for candidate in FR_ANJ_BOOKMAKERS:
                    for bm in bookmakers_list:
                        if bm.get("key", "").lower() == candidate:
                            chosen_bm = bm
                            break
                    if chosen_bm:
                        break

            if not chosen_bm:
                logger.debug(
                    "Match ignoré (%s vs %s) : aucun bookmaker FR ANJ (%s) disponible.",
                    home_team,
                    away_team,
                    ", ".join(FR_ANJ_BOOKMAKERS),
                )
                continue

            chosen_bm_key = (chosen_bm.get("key") or "").strip().lower()
            parsed_markets = self._parse_bookmaker_markets(chosen_bm, home_team, away_team)

            # Ligne sharp Pinnacle (0 requête API supplémentaire) pour l'ancrage de probabilité réelle
            sharp_markets: Dict[str, MarketOdds] = {}
            for bm in bookmakers_list:
                if (bm.get("key") or "").strip().lower() == SHARP_BOOKMAKER_KEY:
                    sharp_markets = self._parse_bookmaker_markets(bm, home_team, away_team)
                    break

            if parsed_markets:
                fixtures.append(
                    MatchFixture(
                        id=event_id,
                        sport_key=sport_key,
                        competition_name=comp_title,
                        commence_time=commence_time,
                        home_team=home_team,
                        away_team=away_team,
                        winamax_odds=parsed_markets,
                        bookmaker_name=get_bookmaker_display_name(chosen_bm_key),
                        sharp_odds=sharp_markets,
                    )
                )

        return fixtures

    @staticmethod
    def _parse_bookmaker_markets(
        bm: Dict[str, Any],
        home_team: str,
        away_team: str,
    ) -> Dict[str, MarketOdds]:
        """Parse les marchés h2h et totals (lignes 1.5, 2.5, 3.5) d'un bookmaker."""
        parsed_markets: Dict[str, MarketOdds] = {}
        bm_key = bm.get("key", "")
        for market in bm.get("markets", []):
            m_key = market.get("key")
            outcomes: Dict[str, float] = {}

            if m_key == "h2h":
                for out in market.get("outcomes", []):
                    name = out.get("name")
                    price = float(out.get("price", 0.0))
                    if name == home_team:
                        outcomes["home"] = price
                    elif name == away_team:
                        outcomes["away"] = price
                    elif (name or "").lower() in ("draw", "nul", "match nul"):
                        outcomes["draw"] = price

            elif m_key == "totals":
                for out in market.get("outcomes", []):
                    name = (out.get("name") or "").lower()
                    raw_point = out.get("point", 2.5)
                    try:
                        point = float(raw_point)
                    except (TypeError, ValueError):
                        continue
                    price = float(out.get("price", 0.0))
                    if point in SUPPORTED_TOTAL_POINTS and name in ("over", "under"):
                        outcomes[f"{name}_{point:.1f}"] = price

            if outcomes:
                parsed_markets[m_key] = MarketOdds(
                    bookmaker=bm_key,
                    market_key=m_key,
                    outcomes=outcomes,
                )
        return parsed_markets

