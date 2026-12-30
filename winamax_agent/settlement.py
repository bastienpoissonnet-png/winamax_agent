"""Moteur d'auto-règlement des paris en cours (sans consommer The Odds API).

Sources gratuites utilisées :
- Football-Data.org (si FOOTBALL_DATA_API_KEY est configurée) sur FL1, PL, PD, SA, BL1, CL
- FotMob (https://www.fotmob.com/api/matches?date=YYYYMMDD, sans clé API) pour couvrir
  l'ensemble des compétitions, dont Europa League et UEFA Nations League.

Supporte :
- Paris simples / Match du Jour / Cote Osée (1, N, 2, 1X, X2, 12, Over/Under 1.5, 2.5, 3.5)
- Combinés (perdu dès qu'une jambe perd ; gagné uniquement quand toutes les jambes gagnent)
- Fallback manuel : signale une seule fois les paris en cours dont le coup d'envoi est
  dépassé depuis plus de 24 heures et qui n'ont pas pu être réglés automatiquement.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from winamax_agent.database import WinamaxDB
from winamax_agent.ingestion.name_normalizer import canonicalize_team_name

logger = logging.getLogger(__name__)

FOOTBALL_DATA_BASE_URL = "https://api.football-data.org/v4"
FOOTBALL_DATA_COMPETITIONS = ("FL1", "PL", "PD", "SA", "BL1", "CL")
FOTMOB_MATCHES_URL = "https://www.fotmob.com/api/matches?date={yyyymmdd}"
FOTMOB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://www.fotmob.com/",
}


@dataclass
class FinishedMatch:
    """Résultat final normalisé d'une rencontre terminée."""

    home_team: str
    away_team: str
    home_goals: int
    away_goals: int
    kickoff_date: date
    source: str


@dataclass
class SettlementRunResult:
    """Bilan d'un cycle d'auto-règlement."""

    checked_count: int = 0
    settled_bets: List[Dict[str, Any]] = field(default_factory=list)
    unresolved_overdue: List[Dict[str, Any]] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


def _strip_accents_lower(text: str) -> str:
    if not text:
        return ""
    norm = unicodedata.normalize("NFKD", text)
    ascii_text = "".join(ch for ch in norm if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", ascii_text.lower()).strip()


def _parse_iso_datetime(value: str) -> Optional[datetime]:
    if not value or value == "N/A":
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _teams_match(name_a: str, name_b: str) -> bool:
    if not name_a or not name_b:
        return False
    canon_a = canonicalize_team_name(name_a)
    canon_b = canonicalize_team_name(name_b)
    norm_a = _strip_accents_lower(canon_a)
    norm_b = _strip_accents_lower(canon_b)
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    # Tolère des préfixes/suffixes mineurs type "fc", "ogc", "as", "olympique de"
    raw_a = _strip_accents_lower(name_a)
    raw_b = _strip_accents_lower(name_b)
    if raw_a == raw_b:
        return True
    # Evite de confondre "paris saint germain" et "paris fc"
    if len(norm_a) >= 5 and len(norm_b) >= 5:
        if norm_a in norm_b or norm_b in norm_a:
            if ("paris fc" in (norm_a, norm_b)) and (norm_a != norm_b):
                return False
            return True
    return False


def _infer_selection_key(
    selection_label: str,
    selection_key: str = "",
    home_team: str = "",
    away_team: str = "",
) -> str:
    """Déduit une clé de sélection canonique si selection_key n'est pas renseignée."""
    key = (selection_key or "").strip().lower()
    if key in {
        "home",
        "draw",
        "away",
        "1x",
        "x2",
        "12",
        "over_1.5",
        "under_1.5",
        "over_2.5",
        "under_2.5",
        "over_3.5",
        "under_3.5",
    }:
        return key

    label = (selection_label or "").strip()
    label_low = _strip_accents_lower(label)

    # Totaux de buts (Over / Under 1.5, 2.5, 3.5)
    for line in ("1.5", "2.5", "3.5"):
        line_alt = line.replace(".", " ")
        if f"over {line_alt}" in label_low or f"plus de {line_alt}" in label_low or f"+{line}" in label.lower():
            return f"over_{line}"
        if f"under {line_alt}" in label_low or f"moins de {line_alt}" in label_low or f"-{line}" in label.lower():
            return f"under_{line}"

    # Double Chance
    upper = label.upper()
    if "(1X)" in upper or label_low == "1x":
        return "1x"
    if "(X2)" in upper or label_low == "x2":
        return "x2"
    if "(12)" in upper or label_low == "12":
        return "12"
    if "ou nul" in label_low:
        if home_team and _teams_match(home_team, label.split("ou nul")[0]):
            return "1x"
        if away_team and _teams_match(away_team, label.split("nul ou")[-1]):
            return "x2"
        if label_low.startswith("nul ou"):
            return "x2"
        return "1x"

    # 1X2
    if "(1)" in upper or label_low == "1":
        return "home"
    if "(2)" in upper or label_low == "2":
        return "away"
    if "(N)" in upper or "match nul" in label_low or label_low in ("nul", "draw", "x", "n"):
        return "draw"

    if home_team and _teams_match(home_team, label):
        return "home"
    if away_team and _teams_match(away_team, label):
        return "away"

    return ""


def evaluate_selection_outcome(
    home_goals: int,
    away_goals: int,
    selection_label: str,
    selection_key: str = "",
    home_team: str = "",
    away_team: str = "",
) -> Optional[str]:
    """Évalue un pari sur un score final : retourne 'win', 'loss' ou None si marché non supporté."""
    key = _infer_selection_key(
        selection_label=selection_label,
        selection_key=selection_key,
        home_team=home_team,
        away_team=away_team,
    )
    if not key:
        return None

    total_goals = home_goals + away_goals
    if key == "home":
        return "win" if home_goals > away_goals else "loss"
    if key == "draw":
        return "win" if home_goals == away_goals else "loss"
    if key == "away":
        return "win" if away_goals > home_goals else "loss"
    if key == "1x":
        return "win" if home_goals >= away_goals else "loss"
    if key == "x2":
        return "win" if away_goals >= home_goals else "loss"
    if key == "12":
        return "win" if home_goals != away_goals else "loss"

    if key.startswith("over_"):
        threshold = float(key.split("_", 1)[1])
        return "win" if total_goals > threshold else "loss"
    if key.startswith("under_"):
        threshold = float(key.split("_", 1)[1])
        return "win" if total_goals < threshold else "loss"

    return None


def _parse_fotmob_score(score_str: str) -> Optional[Tuple[int, int]]:
    if not score_str or "-" not in score_str:
        return None
    parts = score_str.split("-", 1)
    try:
        return int(parts[0].strip()), int(parts[1].strip())
    except ValueError:
        return None


class SettlementEngine:
    """Orchestre la récupération des scores finaux gratuits et le règlement des paris pending."""

    def __init__(
        self,
        db: WinamaxDB,
        football_data_api_key: str = "",
        timeout: int = 12,
    ) -> None:
        self.db = db
        self.football_data_api_key = (football_data_api_key or "").strip()
        self.timeout = timeout

    def _collect_target_dates(self, pending_bets: List[Dict[str, Any]], now_utc: datetime) -> Set[date]:
        """Collecte les dates pertinentes (J-2 à J + dates des coups d'envoi des paris pending)."""
        today = now_utc.date()
        dates: Set[date] = {today - timedelta(days=2), today - timedelta(days=1), today}

        def _add_kickoff(kickoff_str: str) -> None:
            dt = _parse_iso_datetime(kickoff_str)
            if dt is not None and dt.date() <= today:
                dates.add(dt.date())

        for bet in pending_bets:
            _add_kickoff(bet.get("kickoff", ""))
            for leg in bet.get("legs") or []:
                _add_kickoff(leg.get("kickoff", ""))

        # Borne de sécurité : maximum 7 dates pour limiter le nombre d'appels HTTP
        sorted_dates = sorted(dates, reverse=True)[:7]
        return set(sorted_dates)

    def fetch_finished_matches_football_data(self, target_dates: Set[date]) -> List[FinishedMatch]:
        """Récupère les matchs terminés via Football-Data.org (gratuit, ignore 403/429)."""
        if not self.football_data_api_key or not target_dates:
            return []

        date_from = min(target_dates).isoformat()
        date_to = max(target_dates).isoformat()
        results: List[FinishedMatch] = []

        for comp in FOOTBALL_DATA_COMPETITIONS:
            url = (
                f"{FOOTBALL_DATA_BASE_URL}/competitions/{comp}/matches"
                f"?status=FINISHED&dateFrom={date_from}&dateTo={date_to}"
            )
            req = urllib.request.Request(
                url,
                headers={
                    "X-Auth-Token": self.football_data_api_key,
                    "User-Agent": "WinamaxAgent/2.0",
                    "Accept": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                    for match in payload.get("matches", []):
                        score = (match.get("score") or {}).get("fullTime") or {}
                        h_goals = score.get("home")
                        a_goals = score.get("away")
                        if h_goals is None or a_goals is None:
                            continue
                        dt = _parse_iso_datetime(match.get("utcDate", ""))
                        if dt is None:
                            continue
                        home_name = (match.get("homeTeam") or {}).get("name", "")
                        away_name = (match.get("awayTeam") or {}).get("name", "")
                        if not home_name or not away_name:
                            continue
                        results.append(
                            FinishedMatch(
                                home_team=home_name,
                                away_team=away_name,
                                home_goals=int(h_goals),
                                away_goals=int(a_goals),
                                kickoff_date=dt.date(),
                                source=f"Football-Data ({comp})",
                            )
                        )
            except urllib.error.HTTPError as e:
                if e.code in (403, 429):
                    logger.debug("Football-Data %s ignoré (HTTP %s).", comp, e.code)
                else:
                    logger.warning("Football-Data %s HTTP %s: %s", comp, e.code, e.reason)
            except Exception as e:
                logger.warning("Erreur Football-Data %s: %s", comp, e)

        return results

    def fetch_finished_matches_fotmob(self, target_dates: Set[date]) -> List[FinishedMatch]:
        """Récupère les matchs terminés via FotMob sans clé API."""
        results: List[FinishedMatch] = []
        for target_date in sorted(target_dates):
            url = FOTMOB_MATCHES_URL.format(yyyymmdd=target_date.strftime("%Y%m%d"))
            req = urllib.request.Request(url, headers=FOTMOB_HEADERS)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                    for league in payload.get("leagues", []) or []:
                        for match in league.get("matches", []) or []:
                            status = match.get("status") or {}
                            if not status.get("finished"):
                                continue
                            parsed_score = _parse_fotmob_score(str(status.get("scoreStr") or ""))
                            if parsed_score is None:
                                home_score = (match.get("home") or {}).get("score")
                                away_score = (match.get("away") or {}).get("score")
                                if home_score is not None and away_score is not None:
                                    try:
                                        parsed_score = (int(home_score), int(away_score))
                                    except (TypeError, ValueError):
                                        parsed_score = None
                            if parsed_score is None:
                                continue
                            home_name = (match.get("home") or {}).get("name", "")
                            away_name = (match.get("away") or {}).get("name", "")
                            if not home_name or not away_name:
                                continue
                            dt = _parse_iso_datetime(str(status.get("utcTime") or ""))
                            k_date = dt.date() if dt is not None else target_date
                            results.append(
                                FinishedMatch(
                                    home_team=home_name,
                                    away_team=away_name,
                                    home_goals=parsed_score[0],
                                    away_goals=parsed_score[1],
                                    kickoff_date=k_date,
                                    source="FotMob",
                                )
                            )
            except Exception as e:
                logger.warning("Erreur FotMob pour %s: %s", target_date.isoformat(), e)

        return results

    def _find_matching_result(
        self,
        matches: List[FinishedMatch],
        home_team: str,
        away_team: str,
        match_title: str = "",
        kickoff: str = "",
    ) -> Optional[FinishedMatch]:
        h_name = home_team.strip()
        a_name = away_team.strip()
        if (not h_name or not a_name) and " vs " in match_title:
            parts = match_title.split(" vs ", 1)
            h_name = h_name or parts[0].strip()
            a_name = a_name or parts[1].strip()
        if not h_name or not a_name:
            return None

        kickoff_dt = _parse_iso_datetime(kickoff)
        for m in matches:
            if not (_teams_match(m.home_team, h_name) and _teams_match(m.away_team, a_name)):
                continue
            if kickoff_dt is not None:
                if abs((m.kickoff_date - kickoff_dt.date()).days) > 2:
                    continue
            return m
        return None

    def _is_overdue(self, bet: Dict[str, Any], now_utc: datetime) -> bool:
        """True si le coup d'envoi est passé depuis > 24h (ou créé il y a > 48h sans kickoff)."""
        kickoff_dt = _parse_iso_datetime(bet.get("kickoff", ""))
        legs = bet.get("legs") or []
        if kickoff_dt is None and legs:
            leg_dts = [d for d in (_parse_iso_datetime(l.get("kickoff", "")) for l in legs) if d is not None]
            if leg_dts:
                kickoff_dt = max(leg_dts)

        if kickoff_dt is not None:
            return (now_utc - kickoff_dt) >= timedelta(hours=24)

        created_dt = _parse_iso_datetime(bet.get("created_at", ""))
        if created_dt is not None:
            return (now_utc - created_dt) >= timedelta(hours=48)
        return False

    def settle_pending_bets(
        self,
        now_utc: Optional[datetime] = None,
        mark_overdue: bool = True,
    ) -> SettlementRunResult:
        """Vérifie tous les paris pending, règle ceux dont le résultat est connu et signale les retards."""
        result = SettlementRunResult()
        pending_bets = self.db.list_pending_bets()
        result.checked_count = len(pending_bets)
        if not pending_bets:
            return result

        current_utc = now_utc or datetime.now(timezone.utc)
        target_dates = self._collect_target_dates(pending_bets, current_utc)

        finished_matches: List[FinishedMatch] = []
        try:
            finished_matches.extend(self.fetch_finished_matches_football_data(target_dates))
        except Exception as e:
            result.errors.append(f"Football-Data: {e}")

        try:
            finished_matches.extend(self.fetch_finished_matches_fotmob(target_dates))
        except Exception as e:
            result.errors.append(f"FotMob: {e}")

        for bet in pending_bets:
            bet_id = int(bet["id"])
            legs = bet.get("legs") or []
            is_parlay = (bet.get("bet_type") == "parlay") or bool(legs)

            if is_parlay and legs:
                leg_outcomes: List[Tuple[str, str]] = []
                any_loss = False
                loss_note = ""
                for leg in legs:
                    leg_match = self._find_matching_result(
                        finished_matches,
                        home_team=leg.get("home_team", ""),
                        away_team=leg.get("away_team", ""),
                        match_title=leg.get("match_title", ""),
                        kickoff=leg.get("kickoff", ""),
                    )
                    if leg_match is None:
                        continue
                    outcome = evaluate_selection_outcome(
                        home_goals=leg_match.home_goals,
                        away_goals=leg_match.away_goals,
                        selection_label=leg.get("selection", ""),
                        selection_key=leg.get("selection_key", ""),
                        home_team=leg_match.home_team,
                        away_team=leg_match.away_team,
                    )
                    if outcome is None:
                        continue
                    score_txt = f"{leg_match.home_team} {leg_match.home_goals}-{leg_match.away_goals} {leg_match.away_team}"
                    leg_outcomes.append((outcome, score_txt))
                    if outcome == "loss" and not any_loss:
                        any_loss = True
                        loss_note = f"Auto (Combiné perdu) : {score_txt}"

                if any_loss:
                    settled = self.db.settle_bet(bet_id, "loss", note=loss_note)
                    result.settled_bets.append(settled)
                    continue

                if len(leg_outcomes) == len(legs) and all(o == "win" for o, _ in leg_outcomes):
                    summary = " | ".join(s for _, s in leg_outcomes)
                    settled = self.db.settle_bet(
                        bet_id, "win", note=f"Auto (Combiné gagné) : {summary}"
                    )
                    result.settled_bets.append(settled)
                    continue
            else:
                matched = self._find_matching_result(
                    finished_matches,
                    home_team=bet.get("home_team", ""),
                    away_team=bet.get("away_team", ""),
                    match_title=bet.get("match_title", ""),
                    kickoff=bet.get("kickoff", ""),
                )
                if matched is not None:
                    outcome = evaluate_selection_outcome(
                        home_goals=matched.home_goals,
                        away_goals=matched.away_goals,
                        selection_label=bet.get("selection_label", ""),
                        selection_key=bet.get("selection_key", ""),
                        home_team=matched.home_team,
                        away_team=matched.away_team,
                    )
                    if outcome in ("win", "loss"):
                        note = (
                            f"Auto ({matched.source}) : "
                            f"{matched.home_team} {matched.home_goals}-{matched.away_goals} {matched.away_team}"
                        )
                        settled = self.db.settle_bet(bet_id, outcome, note=note)
                        result.settled_bets.append(settled)
                        continue

            if not bet.get("overdue_notified") and self._is_overdue(bet, current_utc):
                result.unresolved_overdue.append(bet)
                if mark_overdue:
                    self.db.mark_overdue_notified(bet_id)

        return result
