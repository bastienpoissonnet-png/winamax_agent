"""Couche de persistance SQLite thread-safe pour Winamax Betting Agent.

Stocke dans un seul fichier SQLite (volume Docker nommé /app/data/agent.db en production) :
- bankroll_state : capital initial, solde courant, profit net cumulé
- bets           : paris enregistrés (simples, Match du Jour, combinés, Cote Osée)
- analysis_runs  : historique des rapports complets sérialisés en JSON
- recommendations: recommandations indexées par ID (pour les boutons persistants Discord)
- odds_cache     : cache persistant The Odds API (+ suivi du quota x-requests-remaining)

La bankroll est initialisée vierge à partir de TOTAL_BANKROLL (.env) au premier démarrage,
sans importer l'ancien fichier reports/bankroll.json.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

VALID_BET_STATUSES = ("pending", "win", "loss", "void")


def resolve_default_db_path() -> Path:
    """Résout le chemin par défaut de la base SQLite selon l'environnement."""
    env_path = os.getenv("DB_PATH", "").strip()
    if env_path:
        return Path(env_path)
    if Path("/app/data").exists():
        return Path("/app/data/agent.db")
    return Path(__file__).resolve().parent.parent / "data" / "agent.db"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class WinamaxDB:
    """Gestionnaire SQLite thread-safe (WAL, foreign keys, transactions atomiques)."""

    def __init__(
        self,
        db_path: Optional[str | Path] = None,
        default_initial_bankroll: float = 50.0,
    ) -> None:
        self.db_path = Path(db_path) if db_path else resolve_default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._default_initial_bankroll = float(default_initial_bankroll)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS bankroll_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    initial_bankroll REAL NOT NULL,
                    current_bankroll REAL NOT NULL,
                    total_profit REAL NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    bet_type TEXT NOT NULL,
                    match_title TEXT NOT NULL,
                    home_team TEXT DEFAULT '',
                    away_team TEXT DEFAULT '',
                    competition TEXT DEFAULT '',
                    kickoff TEXT DEFAULT '',
                    market_name TEXT DEFAULT '',
                    selection_label TEXT NOT NULL,
                    selection_key TEXT DEFAULT '',
                    stake REAL NOT NULL,
                    odds REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    net_profit REAL NOT NULL DEFAULT 0.0,
                    settled_at TEXT,
                    settlement_note TEXT DEFAULT '',
                    legs_json TEXT,
                    source TEXT DEFAULT 'discord',
                    overdue_notified INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS analysis_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    matches_analyzed INTEGER DEFAULT 0,
                    markets_analyzed INTEGER DEFAULT 0,
                    positive_ev_count INTEGER DEFAULT 0,
                    report_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS recommendations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER REFERENCES analysis_runs(id) ON DELETE CASCADE,
                    section TEXT NOT NULL,
                    match_title TEXT NOT NULL,
                    home_team TEXT DEFAULT '',
                    away_team TEXT DEFAULT '',
                    competition TEXT DEFAULT '',
                    kickoff TEXT DEFAULT '',
                    market_name TEXT DEFAULT '',
                    selection_label TEXT NOT NULL,
                    selection_key TEXT DEFAULT '',
                    odds REAL NOT NULL,
                    recommended_stake REAL NOT NULL,
                    ev_pct REAL DEFAULT 0.0,
                    model_prob_pct REAL DEFAULT 0.0,
                    is_fallback INTEGER DEFAULT 0,
                    legs_json TEXT
                );

                CREATE TABLE IF NOT EXISTS odds_cache (
                    cache_key TEXT PRIMARY KEY,
                    fetched_at REAL NOT NULL,
                    remaining_requests TEXT,
                    payload_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS agent_decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    run_id INTEGER REFERENCES analysis_runs(id) ON DELETE SET NULL,
                    recommendation_id INTEGER REFERENCES recommendations(id) ON DELETE SET NULL,
                    bet_id INTEGER REFERENCES bets(id) ON DELETE SET NULL,
                    decision_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    section TEXT DEFAULT '',
                    match_title TEXT DEFAULT '',
                    selection_label TEXT DEFAULT '',
                    odds REAL DEFAULT 0.0,
                    ev_pct REAL DEFAULT 0.0,
                    kelly_stake REAL DEFAULT 0.0,
                    decided_stake REAL DEFAULT 0.0,
                    confidence_factor REAL DEFAULT 1.0,
                    rationale TEXT DEFAULT '',
                    decided_by TEXT DEFAULT 'gemini',
                    survival_mode INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            row = conn.execute("SELECT id FROM bankroll_state WHERE id = 1").fetchone()
            if row is None:
                now = _utc_now_iso()
                conn.execute(
                    """
                    INSERT INTO bankroll_state (id, initial_bankroll, current_bankroll, total_profit, updated_at)
                    VALUES (1, ?, ?, 0.0, ?)
                    """,
                    (self._default_initial_bankroll, self._default_initial_bankroll, now),
                )
                logger.info(
                    "Bankroll SQLite initialisée à %.2f € dans %s",
                    self._default_initial_bankroll,
                    self.db_path,
                )

    # ------------------------------------------------------------------
    # Bankroll & Statistiques
    # ------------------------------------------------------------------

    def get_bankroll(self) -> Dict[str, Any]:
        """Retourne l'état complet de la bankroll et les KPI de performance."""
        with self._connect() as conn:
            state = conn.execute(
                "SELECT initial_bankroll, current_bankroll, total_profit, updated_at FROM bankroll_state WHERE id = 1"
            ).fetchone()
            if state is None:
                raise RuntimeError("Table bankroll_state non initialisée.")

            agg = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending_count,
                    COALESCE(SUM(CASE WHEN status = 'pending' THEN stake ELSE 0.0 END), 0.0) AS pending_exposure,
                    SUM(CASE WHEN status = 'win' THEN 1 ELSE 0 END) AS wins,
                    SUM(CASE WHEN status = 'loss' THEN 1 ELSE 0 END) AS losses,
                    SUM(CASE WHEN status = 'void' THEN 1 ELSE 0 END) AS voids,
                    COALESCE(SUM(CASE WHEN status IN ('win', 'loss') THEN stake ELSE 0.0 END), 0.0) AS settled_staked,
                    COALESCE(SUM(CASE WHEN status IN ('win', 'loss') THEN net_profit ELSE 0.0 END), 0.0) AS settled_profit
                FROM bets
                """
            ).fetchone()

            wins = int(agg["wins"] or 0)
            losses = int(agg["losses"] or 0)
            voids = int(agg["voids"] or 0)
            pending_count = int(agg["pending_count"] or 0)
            pending_exposure = round(float(agg["pending_exposure"] or 0.0), 2)
            settled_staked = float(agg["settled_staked"] or 0.0)
            settled_profit = float(agg["settled_profit"] or 0.0)

            decided = wins + losses
            win_rate_pct = round((wins / decided) * 100.0, 1) if decided > 0 else 0.0
            roi_pct = round((settled_profit / settled_staked) * 100.0, 2) if settled_staked > 0 else 0.0
            current_bankroll = round(float(state["current_bankroll"]), 2)
            available_bankroll = round(max(0.0, current_bankroll - pending_exposure), 2)

            return {
                "initial_bankroll": round(float(state["initial_bankroll"]), 2),
                "current_bankroll": current_bankroll,
                "available_bankroll": available_bankroll,
                "total_profit": round(float(state["total_profit"]), 2),
                "updated_at": state["updated_at"],
                "pending_count": pending_count,
                "pending_exposure": pending_exposure,
                "wins": wins,
                "losses": losses,
                "voids": voids,
                "total_settled": decided + voids,
                "settled_staked": round(settled_staked, 2),
                "win_rate_pct": win_rate_pct,
                "roi_pct": roi_pct,
            }

    # ------------------------------------------------------------------
    # Paris (enregistrement, consultation, règlement atomique)
    # ------------------------------------------------------------------

    @staticmethod
    def _compute_net_profit(status: str, stake: float, odds: float) -> float:
        if status == "win":
            return round(stake * (odds - 1.0), 2)
        if status == "loss":
            return round(-stake, 2)
        return 0.0

    @staticmethod
    def _row_to_bet_dict(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        raw_legs = d.get("legs_json")
        if raw_legs:
            try:
                d["legs"] = json.loads(raw_legs)
            except Exception:
                d["legs"] = []
        else:
            d["legs"] = []
        d["overdue_notified"] = bool(d.get("overdue_notified", 0))
        return d

    def record_bet(
        self,
        match_title: str,
        selection_label: str,
        stake: float,
        odds: float,
        bet_type: str = "single",
        home_team: str = "",
        away_team: str = "",
        competition: str = "",
        kickoff: str = "",
        market_name: str = "",
        selection_key: str = "",
        status: str = "pending",
        settlement_note: str = "",
        legs: Optional[List[Dict[str, Any]]] = None,
        legs_json: Optional[str] = None,
        source: str = "discord",
    ) -> Dict[str, Any]:
        """Enregistre un pari et met à jour la bankroll si déjà réglé ('win'/'loss')."""
        norm_status = status.strip().lower()
        if norm_status not in VALID_BET_STATUSES:
            raise ValueError(
                f"Statut invalide '{status}'. Valeurs autorisées : {', '.join(VALID_BET_STATUSES)}."
            )

        stake_f = round(float(stake), 2)
        odds_f = round(float(odds), 2)
        if stake_f <= 0:
            raise ValueError(f"La mise doit être strictement positive (reçu : {stake_f:.2f} €).")
        if odds_f < 1.0:
            raise ValueError(f"La cote doit être >= 1.00 (reçu : {odds_f:.2f}).")

        if legs_json is None and legs is not None:
            legs_json = json.dumps(legs, ensure_ascii=False)

        now = _utc_now_iso()
        net_profit = self._compute_net_profit(norm_status, stake_f, odds_f)
        settled_at = now if norm_status in ("win", "loss", "void") else None

        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO bets (
                    created_at, bet_type, match_title, home_team, away_team,
                    competition, kickoff, market_name, selection_label, selection_key,
                    stake, odds, status, net_profit, settled_at, settlement_note,
                    legs_json, source, overdue_notified
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    now,
                    bet_type.strip().lower() or "single",
                    match_title.strip(),
                    home_team.strip(),
                    away_team.strip(),
                    competition.strip(),
                    kickoff.strip(),
                    market_name.strip(),
                    selection_label.strip(),
                    selection_key.strip(),
                    stake_f,
                    odds_f,
                    norm_status,
                    net_profit,
                    settled_at,
                    settlement_note.strip(),
                    legs_json,
                    source.strip() or "discord",
                ),
            )
            bet_id = int(cursor.lastrowid)

            if norm_status in ("win", "loss"):
                conn.execute(
                    """
                    UPDATE bankroll_state
                    SET current_bankroll = ROUND(current_bankroll + ?, 2),
                        total_profit = ROUND(total_profit + ?, 2),
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (net_profit, net_profit, now),
                )

            row = conn.execute("SELECT * FROM bets WHERE id = ?", (bet_id,)).fetchone()
            return self._row_to_bet_dict(row)

    def settle_bet(self, bet_id: int, status: str, note: str = "") -> Dict[str, Any]:
        """Règle atomiquement un pari 'pending' en 'win', 'loss' ou 'void'."""
        norm_status = status.strip().lower()
        if norm_status not in ("win", "loss", "void"):
            raise ValueError(
                f"Statut de règlement invalide '{status}'. Valeurs autorisées : win, loss, void."
            )

        now = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM bets WHERE id = ?", (int(bet_id),)).fetchone()
            if row is None:
                raise ValueError(f"Pari #{bet_id} introuvable.")
            if row["status"] != "pending":
                raise ValueError(
                    f"Le pari #{bet_id} est déjà réglé (statut actuel : '{row['status']}')."
                )

            stake = float(row["stake"])
            odds = float(row["odds"])
            net_profit = self._compute_net_profit(norm_status, stake, odds)

            conn.execute(
                """
                UPDATE bets
                SET status = ?, net_profit = ?, settled_at = ?, settlement_note = ?
                WHERE id = ?
                """,
                (norm_status, net_profit, now, note.strip(), int(bet_id)),
            )

            if net_profit != 0.0:
                conn.execute(
                    """
                    UPDATE bankroll_state
                    SET current_bankroll = ROUND(current_bankroll + ?, 2),
                        total_profit = ROUND(total_profit + ?, 2),
                        updated_at = ?
                    WHERE id = 1
                    """,
                    (net_profit, net_profit, now),
                )

            updated = conn.execute("SELECT * FROM bets WHERE id = ?", (int(bet_id),)).fetchone()
            return self._row_to_bet_dict(updated)

    def get_bet(self, bet_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM bets WHERE id = ?", (int(bet_id),)).fetchone()
            return self._row_to_bet_dict(row) if row else None

    def list_pending_bets(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM bets WHERE status = 'pending' ORDER BY id ASC"
            ).fetchall()
            return [self._row_to_bet_dict(r) for r in rows]

    def list_bets(self, limit: int = 15, status: Optional[str] = None) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(100, int(limit)))
        with self._connect() as conn:
            if status and status.strip().lower() != "all":
                norm = status.strip().lower()
                if norm not in VALID_BET_STATUSES:
                    raise ValueError(f"Filtre de statut invalide : '{status}'.")
                rows = conn.execute(
                    "SELECT * FROM bets WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (norm, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM bets ORDER BY id DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
            return [self._row_to_bet_dict(r) for r in rows]

    def mark_overdue_notified(self, bet_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE bets SET overdue_notified = 1 WHERE id = ?",
                (int(bet_id),),
            )

    # ------------------------------------------------------------------
    # Historique des analyses & Recommandations (boutons persistants)
    # ------------------------------------------------------------------

    def save_analysis_run(self, report: Any) -> Tuple[int, Dict[str, int]]:
        """Sauvegarde un DailyReport complet et indexe ses 4 recommandations principales."""
        report_dict = asdict(report)
        report_json = json.dumps(report_dict, ensure_ascii=False, default=str)
        now = _utc_now_iso()

        rec_ids: Dict[str, int] = {}
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO analysis_runs (created_at, matches_analyzed, markets_analyzed, positive_ev_count, report_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    now,
                    int(getattr(report, "total_matches_analyzed", 0)),
                    int(getattr(report, "total_markets_analyzed", 0)),
                    int(getattr(report, "positive_ev_count", 0)),
                    report_json,
                ),
            )
            run_id = int(cursor.lastrowid)

            single_sections = [
                ("motd", getattr(report, "match_of_the_day", None)),
                ("single", getattr(report, "top_recommendation", None)),
                ("longshot", getattr(report, "longshot_recommendation", None)),
            ]
            for section_key, rec in single_sections:
                if rec is None:
                    continue
                home_team = getattr(rec, "home_team", "") or ""
                away_team = getattr(rec, "away_team", "") or ""
                if (not home_team or not away_team) and " vs " in rec.match_title:
                    parts = rec.match_title.split(" vs ", 1)
                    home_team = home_team or parts[0].strip()
                    away_team = away_team or parts[1].strip()
                c_rec = conn.execute(
                    """
                    INSERT INTO recommendations (
                        run_id, section, match_title, home_team, away_team, competition,
                        kickoff, market_name, selection_label, selection_key,
                        odds, recommended_stake, ev_pct, model_prob_pct, is_fallback, legs_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        run_id,
                        section_key,
                        rec.match_title,
                        home_team,
                        away_team,
                        rec.competition,
                        rec.kickoff,
                        rec.market_name,
                        rec.selection_label,
                        getattr(rec, "selection_key", "") or "",
                        float(rec.winamax_odds),
                        float(rec.stake_eur),
                        float(rec.ev_pct),
                        float(rec.model_true_prob_pct),
                        1 if rec.is_fallback else 0,
                    ),
                )
                rec_ids[section_key] = int(c_rec.lastrowid)

            parlay = getattr(report, "top_parlay", None)
            if parlay is not None and getattr(parlay, "legs", None):
                legs_payload: List[Dict[str, Any]] = []
                for leg in parlay.legs:
                    l_home = getattr(leg, "home_team", "") or ""
                    l_away = getattr(leg, "away_team", "") or ""
                    if (not l_home or not l_away) and " vs " in leg.match_title:
                        parts = leg.match_title.split(" vs ", 1)
                        l_home = l_home or parts[0].strip()
                        l_away = l_away or parts[1].strip()
                    legs_payload.append(
                        {
                            "match_title": leg.match_title,
                            "home_team": l_home,
                            "away_team": l_away,
                            "competition": leg.competition,
                            "kickoff": leg.kickoff,
                            "market_type": leg.market_type,
                            "selection": leg.selection,
                            "selection_key": getattr(leg, "selection_key", "") or "",
                            "odds": float(leg.odds),
                            "model_true_prob": float(leg.model_true_prob),
                        }
                    )
                summary_label = f"Combiné {len(legs_payload)} sélections"
                match_summary = " + ".join(l["match_title"] for l in legs_payload)
                c_parlay = conn.execute(
                    """
                    INSERT INTO recommendations (
                        run_id, section, match_title, home_team, away_team, competition,
                        kickoff, market_name, selection_label, selection_key,
                        odds, recommended_stake, ev_pct, model_prob_pct, is_fallback, legs_json
                    ) VALUES (?, 'parlay', ?, '', '', 'Multi-compétitions', '', 'Combiné', ?, 'parlay', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        match_summary,
                        summary_label,
                        float(parlay.total_odds),
                        float(parlay.recommended_stake),
                        float(parlay.combined_ev_pct),
                        float(parlay.combined_prob_pct),
                        1 if parlay.is_fallback else 0,
                        json.dumps(legs_payload, ensure_ascii=False),
                    ),
                )
                rec_ids["parlay"] = int(c_parlay.lastrowid)

        return run_id, rec_ids

    def get_recommendation(self, rec_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM recommendations WHERE id = ?", (int(rec_id),)
            ).fetchone()
            if row is None:
                return None
            d = dict(row)
            raw_legs = d.get("legs_json")
            if raw_legs:
                try:
                    d["legs"] = json.loads(raw_legs)
                except Exception:
                    d["legs"] = []
            else:
                d["legs"] = []
            d["is_fallback"] = bool(d.get("is_fallback", 0))
            return d

    def get_latest_analysis(self) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM analysis_runs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            d = dict(row)
            try:
                d["report"] = json.loads(d["report_json"])
            except Exception:
                d["report"] = {}
            return d

    def get_analysis_run(self, run_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM analysis_runs WHERE id = ?", (int(run_id),)
            ).fetchone()
            if row is None:
                return None
            d = dict(row)
            try:
                d["report"] = json.loads(d["report_json"])
            except Exception:
                d["report"] = {}
            return d

    def get_run_recommendations(self, run_id: int) -> Dict[str, int]:
        """Retourne le mapping section -> rec_id pour un run d'analyse donné."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, section FROM recommendations WHERE run_id = ? ORDER BY id ASC",
                (int(run_id),),
            ).fetchall()
            out: Dict[str, int] = {}
            for r in rows:
                out.setdefault(str(r["section"]), int(r["id"]))
            return out

    def add_recommendation(
        self,
        run_id: Optional[int],
        section: str,
        match_title: str,
        selection_label: str,
        odds: float,
        recommended_stake: float,
        home_team: str = "",
        away_team: str = "",
        competition: str = "",
        kickoff: str = "",
        market_name: str = "",
        selection_key: str = "",
        ev_pct: float = 0.0,
        model_prob_pct: float = 0.0,
        is_fallback: bool = False,
        legs_json: Optional[str] = None,
    ) -> int:
        if (not home_team or not away_team) and " vs " in match_title:
            parts = match_title.split(" vs ", 1)
            home_team = home_team or parts[0].strip()
            away_team = away_team or parts[1].strip()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO recommendations (
                    run_id, section, match_title, home_team, away_team, competition,
                    kickoff, market_name, selection_label, selection_key,
                    odds, recommended_stake, ev_pct, model_prob_pct, is_fallback, legs_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    section,
                    match_title,
                    home_team,
                    away_team,
                    competition,
                    kickoff,
                    market_name,
                    selection_label,
                    selection_key,
                    float(odds),
                    float(recommended_stake),
                    float(ev_pct),
                    float(model_prob_pct),
                    1 if is_fallback else 0,
                    legs_json,
                ),
            )
            return int(cursor.lastrowid)

    # ------------------------------------------------------------------
    # Journal des décisions autonomes de l'Agent (Expérience 50 €)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_decision_dict(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["survival_mode"] = bool(d.get("survival_mode", 0))
        return d

    def save_agent_decision(
        self,
        run_id: Optional[int],
        decision_type: str,
        status: str,
        rationale: str = "",
        recommendation_id: Optional[int] = None,
        section: str = "",
        match_title: str = "",
        selection_label: str = "",
        odds: float = 0.0,
        ev_pct: float = 0.0,
        kelly_stake: float = 0.0,
        decided_stake: float = 0.0,
        confidence_factor: float = 1.0,
        decided_by: str = "gemini",
        survival_mode: bool = False,
    ) -> Dict[str, Any]:
        now = _utc_now_iso()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO agent_decisions (
                    created_at, run_id, recommendation_id, bet_id, decision_type, status,
                    section, match_title, selection_label, odds, ev_pct, kelly_stake,
                    decided_stake, confidence_factor, rationale, decided_by, survival_mode
                ) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    run_id,
                    recommendation_id,
                    decision_type,
                    status,
                    section,
                    match_title,
                    selection_label,
                    round(float(odds), 2),
                    round(float(ev_pct), 2),
                    round(float(kelly_stake), 2),
                    round(float(decided_stake), 2),
                    round(float(confidence_factor), 2),
                    rationale.strip(),
                    decided_by,
                    1 if survival_mode else 0,
                ),
            )
            row = conn.execute(
                "SELECT * FROM agent_decisions WHERE id = ?", (int(cursor.lastrowid),)
            ).fetchone()
            return self._row_to_decision_dict(row)

    def get_agent_decision(self, decision_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM agent_decisions WHERE id = ?", (int(decision_id),)
            ).fetchone()
            return self._row_to_decision_dict(row) if row else None

    def mark_agent_decision_placed(self, decision_id: int, bet_id: int) -> Dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM agent_decisions WHERE id = ?", (int(decision_id),)
            ).fetchone()
            if row is None:
                raise ValueError(f"Décision #{decision_id} introuvable.")
            if row["status"] != "pending_confirm":
                raise ValueError(
                    f"La décision #{decision_id} a déjà été traitée (statut : '{row['status']}')."
                )
            conn.execute(
                "UPDATE agent_decisions SET status = 'placed', bet_id = ? WHERE id = ?",
                (int(bet_id), int(decision_id)),
            )
            updated = conn.execute(
                "SELECT * FROM agent_decisions WHERE id = ?", (int(decision_id),)
            ).fetchone()
            return self._row_to_decision_dict(updated)

    def mark_agent_decision_skipped(self, decision_id: int) -> Dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM agent_decisions WHERE id = ?", (int(decision_id),)
            ).fetchone()
            if row is None:
                raise ValueError(f"Décision #{decision_id} introuvable.")
            if row["status"] == "placed":
                raise ValueError(f"La décision #{decision_id} est déjà placée.")
            if row["status"] == "no_bet":
                raise ValueError(f"La décision #{decision_id} est un NO BET.")
            conn.execute(
                "UPDATE agent_decisions SET status = 'skipped' WHERE id = ?",
                (int(decision_id),),
            )
            updated = conn.execute(
                "SELECT * FROM agent_decisions WHERE id = ?", (int(decision_id),)
            ).fetchone()
            return self._row_to_decision_dict(updated)

    def list_agent_decisions(self, limit: int = 15) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(100, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_decisions ORDER BY id DESC LIMIT ?", (safe_limit,)
            ).fetchall()
            return [self._row_to_decision_dict(r) for r in rows]

    def get_agent_performance_stats(self) -> Dict[str, Any]:
        """Compare les statistiques du journal de l'Agent (agent_decision) vs les paris Radar/manuels."""
        with self._connect() as conn:
            d_agg = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN status = 'no_bet' THEN 1 ELSE 0 END) AS no_bet_count,
                    SUM(CASE WHEN status = 'placed' THEN 1 ELSE 0 END) AS placed_count,
                    SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS skipped_count,
                    SUM(CASE WHEN status = 'pending_confirm' THEN 1 ELSE 0 END) AS pending_confirm_count
                FROM agent_decisions
                """
            ).fetchone()

            def _bucket_stats(where_clause: str) -> Dict[str, Any]:
                row = conn.execute(
                    f"""
                    SELECT
                        SUM(CASE WHEN status = 'win' THEN 1 ELSE 0 END) AS wins,
                        SUM(CASE WHEN status = 'loss' THEN 1 ELSE 0 END) AS losses,
                        SUM(CASE WHEN status = 'void' THEN 1 ELSE 0 END) AS voids,
                        SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                        COALESCE(SUM(CASE WHEN status IN ('win', 'loss') THEN stake ELSE 0.0 END), 0.0) AS staked,
                        COALESCE(SUM(CASE WHEN status IN ('win', 'loss') THEN net_profit ELSE 0.0 END), 0.0) AS profit
                    FROM bets
                    WHERE {where_clause}
                    """
                ).fetchone()
                staked = float(row["staked"] or 0.0)
                profit = float(row["profit"] or 0.0)
                return {
                    "wins": int(row["wins"] or 0),
                    "losses": int(row["losses"] or 0),
                    "voids": int(row["voids"] or 0),
                    "pending": int(row["pending"] or 0),
                    "staked": round(staked, 2),
                    "profit": round(profit, 2),
                    "roi_pct": round((profit / staked) * 100.0, 2) if staked > 0 else 0.0,
                }

            return {
                "no_bet_count": int(d_agg["no_bet_count"] or 0),
                "placed_count": int(d_agg["placed_count"] or 0),
                "skipped_count": int(d_agg["skipped_count"] or 0),
                "pending_confirm_count": int(d_agg["pending_confirm_count"] or 0),
                "agent": _bucket_stats("source = 'agent_decision'"),
                "radar": _bucket_stats("source != 'agent_decision'"),
            }

    # ------------------------------------------------------------------
    # Cache persistant The Odds API & suivi de quota
    # ------------------------------------------------------------------

    def get_cached_odds(self, cache_key: str, ttl_seconds: int) -> Optional[List[Dict[str, Any]]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT fetched_at, payload_json FROM odds_cache WHERE cache_key = ?",
                (cache_key,),
            ).fetchone()
            if row is None:
                return None
            if (time.time() - float(row["fetched_at"])) >= ttl_seconds:
                return None
            try:
                return json.loads(row["payload_json"])
            except Exception:
                return None

    def set_cached_odds(
        self,
        cache_key: str,
        payload: Any,
        remaining_requests: Optional[str] = None,
    ) -> None:
        now_ts = time.time()
        payload_json = json.dumps(payload, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO odds_cache (cache_key, fetched_at, remaining_requests, payload_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    fetched_at = excluded.fetched_at,
                    remaining_requests = COALESCE(excluded.remaining_requests, odds_cache.remaining_requests),
                    payload_json = excluded.payload_json
                """,
                (cache_key, now_ts, remaining_requests, payload_json),
            )

    def get_odds_quota_info(self) -> Dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT remaining_requests, fetched_at
                FROM odds_cache
                WHERE remaining_requests IS NOT NULL AND remaining_requests != ''
                ORDER BY fetched_at DESC
                LIMIT 1
                """
            ).fetchone()
            count_row = conn.execute("SELECT COUNT(*) AS cnt FROM odds_cache").fetchone()
            if row is None:
                return {
                    "remaining_requests": None,
                    "last_fetched_at": None,
                    "cached_entries": int(count_row["cnt"] if count_row else 0),
                }
            last_dt = datetime.fromtimestamp(float(row["fetched_at"]), tz=timezone.utc).isoformat(
                timespec="seconds"
            )
            return {
                "remaining_requests": row["remaining_requests"],
                "last_fetched_at": last_dt,
                "cached_entries": int(count_row["cnt"] if count_row else 0),
            }
