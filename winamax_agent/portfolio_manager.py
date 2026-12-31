"""Gestionnaire de portefeuille autonome hybride (Expérience 50 €).

Architecture en 2 couches :
1. Filtres quantitatifs durs (inviolables) :
   - EV >= agent_min_ev (+2.0 % par défaut), zéro [SECOURS] (EV <= 0)
   - Tous marchés EV > 0 autorisés (Simples, Combinés, Cote Osée <= 5 % de bankroll)
   - Anti-doublon strict sur les matchs déjà en cours (pending)
   - Budget d'exposition simultanée max : 35 % (25 % en mode survie < 15 €)
   - Si 0 candidat qualifié ou budget restant < min_stake -> décision directe NO BET
2. Arbitrage final par Gemini (gemini-2.5-flash, JSON structuré) :
   - Choisit 0 à agent_max_bets_per_day (2) paris max (ou NO BET)
   - Peut moduler la mise UNIQUEMENT à la baisse (confidence_factor dans [0.5, 1.0])
   - Post-validation dure sur chaque mise, anti-doublon inter-picks et budget restant
   - Fallback déterministe si Gemini est absent ou renvoie une réponse invalide.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from winamax_agent.config import AgentConfig
from winamax_agent.database import WinamaxDB
from winamax_agent.ingestion.name_normalizer import canonicalize_team_name
from winamax_agent.reporting.reporter import BetRecommendation, DailyReport

logger = logging.getLogger(__name__)

MODEL_NAME = "gemini-2.5-flash"

PORTFOLIO_SYSTEM_PROMPT = (
    "Tu es un gestionnaire de bankroll autonome gérant un petit capital réel (expérience 50 €) sur Winamax FR. "
    "Tu reçois une shortlist d'opportunités qui ont DÉJÀ passé tous les filtres quantitatifs durs "
    "(EV >= +2.0%, cotes réelles, pas de doublon, plafonds Kelly). "
    "Tu as le droit — et le devoir quand le contexte est douteux — de répondre NO BET. "
    "Règles strictes : "
    "- Choisis 0, 1 ou 2 paris maximum sur des matchs STRICTEMENT distincts. "
    "- Tu peux moduler la mise UNIQUEMENT à la baisse via confidence_factor entre 0.5 et 1.0 (jamais > 1.0). "
    "- Réponds STRICTEMENT en JSON valide au format : "
    '{"action": "bet"|"no_bet", "picks": [{"candidate_index": int, "confidence_factor": float, "rationale": str}], "summary_rationale": str}. '
    "- Sois concis, factuel et honnête en français (1 à 2 phrases par rationale)."
)


def _match_signature(home_team: str, away_team: str, match_title: str = "") -> str:
    h = (home_team or "").strip()
    a = (away_team or "").strip()
    if (not h or not a) and " vs " in (match_title or ""):
        parts = match_title.split(" vs ", 1)
        h = h or parts[0].strip()
        a = a or parts[1].strip()
    if not h or not a:
        return (match_title or "").strip().lower()
    return f"{canonicalize_team_name(h).lower()}__{canonicalize_team_name(a).lower()}"


@dataclass
class QualifiedCandidate:
    """Opportunité qualifiée par les filtres quantitatifs durs (Couche 1)."""

    section: str  # motd | single | secondary | parlay | longshot
    match_title: str
    home_team: str
    away_team: str
    competition: str
    kickoff: str
    market_name: str
    selection_label: str
    selection_key: str
    odds: float
    ev_pct: float
    model_prob_pct: float
    kelly_stake: float
    max_allowed_stake: float
    rationale_hint: str
    rec_id: Optional[int] = None
    legs_json: Optional[str] = None
    match_signatures: List[str] = field(default_factory=list)


@dataclass
class AgentPickDecision:
    """Décision individuelle de pari retenue par l'Agent et enregistrée en SQLite."""

    decision_id: int
    recommendation_id: int
    candidate: QualifiedCandidate
    decided_stake: float
    confidence_factor: float
    rationale: str
    decided_by: str


@dataclass
class PortfolioDecisionResult:
    """Résultat complet de la session de décision quotidienne de l'Agent."""

    action: str  # "bet" | "no_bet"
    picks: List[AgentPickDecision] = field(default_factory=list)
    summary_rationale: str = ""
    decided_by: str = "hard_rule"  # hard_rule | gemini | quantitative_fallback
    no_bet_decision_id: Optional[int] = None
    survival_mode: bool = False
    remaining_budget_eur: float = 0.0
    max_exposure_eur: float = 0.0
    pending_exposure_eur: float = 0.0
    candidates_considered: int = 0


class AutonomousPortfolioManager:
    """Arbitre hybride (filtres durs + Gemini) gérant la cagnotte autonome de l'Agent."""

    def __init__(
        self,
        db: WinamaxDB,
        config: AgentConfig,
        gemini_api_key: str = "",
        client: Optional[Any] = None,
    ) -> None:
        self.db = db
        self.config = config
        self.api_key = (gemini_api_key or "").strip()
        self._client = client

    def _has_gemini(self) -> bool:
        if self._client is not None:
            return True
        return bool(self.api_key and "your_" not in self.api_key and "votre_" not in self.api_key)

    def _get_client(self) -> Any:
        if self._client is None:
            from google import genai

            self._client = genai.Client(api_key=self.api_key)
        return self._client

    def _collect_pending_signatures(self) -> Set[str]:
        sigs: Set[str] = set()
        for bet in self.db.list_pending_bets():
            legs = bet.get("legs") or []
            if legs:
                for leg in legs:
                    sigs.add(
                        _match_signature(
                            leg.get("home_team", ""),
                            leg.get("away_team", ""),
                            leg.get("match_title", ""),
                        )
                    )
            else:
                sigs.add(
                    _match_signature(
                        bet.get("home_team", ""),
                        bet.get("away_team", ""),
                        bet.get("match_title", ""),
                    )
                )
        return {s for s in sigs if s}

    def _section_cap_eur(self, section: str, current_bankroll: float, survival_mode: bool) -> float:
        if section == "longshot":
            cap = min(self.config.longshot_max_stake, current_bankroll * self.config.agent_max_longshot_pct)
            if survival_mode:
                cap = min(cap, 1.0)
        elif section == "parlay":
            cap = min(self.config.parlay_max_stake, current_bankroll * self.config.agent_max_parlay_pct)
            if survival_mode:
                cap = min(cap, 2.0)
        else:
            cap = min(self.config.max_stake, current_bankroll * self.config.agent_max_single_pct)
            if survival_mode:
                cap = min(cap, 2.0)
        return round(max(0.0, cap), 2)

    def _build_qualified_candidates(
        self,
        report: DailyReport,
        rec_ids: Dict[str, int],
        pending_sigs: Set[str],
        current_bankroll: float,
        remaining_budget: float,
        survival_mode: bool,
    ) -> List[QualifiedCandidate]:
        min_ev_pct = self.config.agent_min_ev * 100.0
        min_stake = self.config.min_stake
        candidates: List[QualifiedCandidate] = []
        seen_keys: Set[Tuple[str, str]] = set()

        def _try_add_single(section: str, rec: Optional[BetRecommendation], existing_rec_id: Optional[int]) -> None:
            if rec is None or rec.is_fallback:
                return
            if rec.ev_pct < min_ev_pct or rec.stake_eur < min_stake:
                return
            key = (rec.match_title, rec.selection_label)
            if key in seen_keys:
                return
            sig = _match_signature(rec.home_team, rec.away_team, rec.match_title)
            if sig in pending_sigs:
                return
            sec_cap = self._section_cap_eur(section, current_bankroll, survival_mode)
            max_allowed = round(min(sec_cap, remaining_budget), 2)
            if max_allowed < min_stake:
                return
            kelly_stake = round(min(float(rec.stake_eur), max_allowed), 2)
            seen_keys.add(key)
            candidates.append(
                QualifiedCandidate(
                    section=section,
                    match_title=rec.match_title,
                    home_team=rec.home_team,
                    away_team=rec.away_team,
                    competition=rec.competition,
                    kickoff=rec.kickoff,
                    market_name=rec.market_name,
                    selection_label=rec.selection_label,
                    selection_key=rec.selection_key,
                    odds=float(rec.winamax_odds),
                    ev_pct=float(rec.ev_pct),
                    model_prob_pct=float(rec.model_true_prob_pct),
                    kelly_stake=kelly_stake,
                    max_allowed_stake=max_allowed,
                    rationale_hint=rec.pitch_dynamic or rec.point_1_xg[:160],
                    rec_id=existing_rec_id,
                    legs_json=None,
                    match_signatures=[sig],
                )
            )

        _try_add_single("motd", report.match_of_the_day, rec_ids.get("motd"))
        _try_add_single("single", report.top_recommendation, rec_ids.get("single"))
        _try_add_single("longshot", report.longshot_recommendation, rec_ids.get("longshot"))
        for sec_rec in report.secondary_recommendations or []:
            _try_add_single("secondary", sec_rec, None)

        parlay = report.top_parlay
        if parlay is not None and not parlay.is_fallback and parlay.legs:
            if parlay.combined_ev_pct >= min_ev_pct and parlay.recommended_stake >= min_stake:
                leg_sigs = [
                    _match_signature(leg.home_team, leg.away_team, leg.match_title)
                    for leg in parlay.legs
                ]
                if not any(s in pending_sigs for s in leg_sigs):
                    sec_cap = self._section_cap_eur("parlay", current_bankroll, survival_mode)
                    max_allowed = round(min(sec_cap, remaining_budget), 2)
                    if max_allowed >= min_stake:
                        legs_payload = [
                            {
                                "match_title": leg.match_title,
                                "home_team": leg.home_team,
                                "away_team": leg.away_team,
                                "competition": leg.competition,
                                "kickoff": leg.kickoff,
                                "market_type": leg.market_type,
                                "selection": leg.selection,
                                "selection_key": leg.selection_key,
                                "odds": float(leg.odds),
                                "model_true_prob": float(leg.model_true_prob),
                            }
                            for leg in parlay.legs
                        ]
                        match_summary = " + ".join(l.match_title for l in parlay.legs)
                        candidates.append(
                            QualifiedCandidate(
                                section="parlay",
                                match_title=match_summary,
                                home_team="",
                                away_team="",
                                competition="Multi-compétitions",
                                kickoff="",
                                market_name="Combiné",
                                selection_label=f"Combiné {len(parlay.legs)} sélections",
                                selection_key="parlay",
                                odds=float(parlay.total_odds),
                                ev_pct=float(parlay.combined_ev_pct),
                                model_prob_pct=float(parlay.combined_prob_pct),
                                kelly_stake=round(min(float(parlay.recommended_stake), max_allowed), 2),
                                max_allowed_stake=max_allowed,
                                rationale_hint=parlay.cross_justification[:180],
                                rec_id=rec_ids.get("parlay"),
                                legs_json=json.dumps(legs_payload, ensure_ascii=False),
                                match_signatures=leg_sigs,
                            )
                        )

        # Priorise par EV * probabilité (équilibre valeur / variance)
        candidates.sort(key=lambda c: c.ev_pct * max(0.1, c.model_prob_pct / 100.0), reverse=True)
        return candidates

    def _call_gemini_arbitrator(
        self,
        candidates: List[QualifiedCandidate],
        bankroll: Dict[str, Any],
        remaining_budget: float,
        max_exposure_eur: float,
        survival_mode: bool,
    ) -> Optional[Dict[str, Any]]:
        if not self._has_gemini():
            return None

        shortlist_payload = [
            {
                "candidate_index": idx,
                "section": c.section,
                "match": c.match_title,
                "competition": c.competition,
                "selection": c.selection_label,
                "odds": c.odds,
                "ev_pct": round(c.ev_pct, 2),
                "model_prob_pct": round(c.model_prob_pct, 1),
                "kelly_stake_eur": c.kelly_stake,
                "max_allowed_eur": c.max_allowed_stake,
                "context": c.rationale_hint,
            }
            for idx, c in enumerate(candidates)
        ]
        user_prompt = json.dumps(
            {
                "bankroll": {
                    "current_total_eur": bankroll["current_bankroll"],
                    "available_cash_eur": bankroll["available_bankroll"],
                    "pending_exposure_eur": bankroll["pending_exposure"],
                    "max_exposure_eur": max_exposure_eur,
                    "remaining_budget_eur": remaining_budget,
                    "survival_mode": survival_mode,
                    "max_bets_today": self.config.agent_max_bets_per_day,
                },
                "recent_bets_count": len(self.db.list_bets(limit=5)),
                "candidates": shortlist_payload,
            },
            ensure_ascii=False,
        )

        try:
            from google.genai import types

            client = self._get_client()
            config = types.GenerateContentConfig(
                system_instruction=PORTFOLIO_SYSTEM_PROMPT,
                response_mime_type="application/json",
                temperature=0.1,
            )
            response = client.models.generate_content(
                model=MODEL_NAME,
                contents=user_prompt,
                config=config,
            )
            raw_text = (getattr(response, "text", None) or "").strip()
            # Retire éventuels fences markdown
            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.DOTALL).strip()
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict) and parsed.get("action") in ("bet", "no_bet"):
                return parsed
            logger.warning("Réponse JSON Gemini inattendue pour portfolio manager : %s", raw_text[:200])
            return None
        except Exception as e:
            logger.warning("Arbitrage Gemini indisponible (%s) — fallback déterministe.", e)
            return None

    def _quantitative_fallback_selection(
        self,
        candidates: List[QualifiedCandidate],
        remaining_budget: float,
    ) -> Dict[str, Any]:
        selected: List[Dict[str, Any]] = []
        used_sigs: Set[str] = set()
        budget_left = remaining_budget

        for idx, c in enumerate(candidates):
            if len(selected) >= self.config.agent_max_bets_per_day:
                break
            if any(s in used_sigs for s in c.match_signatures):
                continue
            if min(c.kelly_stake, budget_left) < self.config.min_stake:
                continue
            selected.append(
                {
                    "candidate_index": idx,
                    "confidence_factor": 1.0,
                    "rationale": (
                        f"Sélection quantitative (EV {c.ev_pct:+.1f}%, P={c.model_prob_pct:.1f}%) "
                        "respectant les plafonds Kelly et d'exposition."
                    ),
                }
            )
            used_sigs.update(c.match_signatures)
            budget_left = round(budget_left - min(c.kelly_stake, budget_left), 2)

        if not selected:
            return {
                "action": "no_bet",
                "picks": [],
                "summary_rationale": "Budget restant insuffisant ou conflits de matchs après filtrage strict.",
            }
        return {
            "action": "bet",
            "picks": selected,
            "summary_rationale": f"{len(selected)} pari(s) retenu(s) par le moteur quantitatif.",
        }

    def decide_and_record(
        self,
        report: DailyReport,
        run_id: int,
        rec_ids: Dict[str, int],
    ) -> PortfolioDecisionResult:
        """Exécute la décision autonome hybride et journalise le résultat dans agent_decisions."""
        bankroll = self.db.get_bankroll()
        current_cap = float(bankroll["current_bankroll"])
        available_cash = float(bankroll.get("available_bankroll", current_cap))
        pending_exp = float(bankroll["pending_exposure"])

        survival_mode = current_cap < self.config.agent_survival_threshold
        exposure_pct = (
            self.config.agent_survival_exposure_pct if survival_mode else self.config.agent_max_exposure_pct
        )
        max_exposure_eur = round(current_cap * exposure_pct, 2)
        remaining_budget = round(min(available_cash, max(0.0, max_exposure_eur - pending_exp)), 2)

        # Couche 1 : budget épuisé
        if remaining_budget < self.config.min_stake:
            reason = (
                f"Budget d'exposition maximal atteint ({pending_exp:.2f} € en cours / "
                f"plafond {max_exposure_eur:.2f} € — cash dispo {available_cash:.2f} €). "
                "L'Agent attend le règlement de ses paris en cours."
            )
            saved = self.db.save_agent_decision(
                run_id=run_id,
                decision_type="no_bet",
                status="no_bet",
                rationale=reason,
                decided_by="hard_rule",
                survival_mode=survival_mode,
            )
            return PortfolioDecisionResult(
                action="no_bet",
                summary_rationale=reason,
                decided_by="hard_rule",
                no_bet_decision_id=int(saved["id"]),
                survival_mode=survival_mode,
                remaining_budget_eur=remaining_budget,
                max_exposure_eur=max_exposure_eur,
                pending_exposure_eur=pending_exp,
                candidates_considered=0,
            )

        pending_sigs = self._collect_pending_signatures()
        candidates = self._build_qualified_candidates(
            report=report,
            rec_ids=rec_ids,
            pending_sigs=pending_sigs,
            current_bankroll=current_cap,
            remaining_budget=remaining_budget,
            survival_mode=survival_mode,
        )

        # Couche 1 : aucun candidat >= agent_min_ev
        if not candidates:
            reason = (
                f"Aucune opportunité réelle n'atteint le seuil minimal "
                f"(EV >= +{self.config.agent_min_ev * 100:.1f}%) hors matchs déjà en cours. "
                "Zéro pari [SECOURS] pris par l'Agent."
            )
            saved = self.db.save_agent_decision(
                run_id=run_id,
                decision_type="no_bet",
                status="no_bet",
                rationale=reason,
                decided_by="hard_rule",
                survival_mode=survival_mode,
            )
            return PortfolioDecisionResult(
                action="no_bet",
                summary_rationale=reason,
                decided_by="hard_rule",
                no_bet_decision_id=int(saved["id"]),
                survival_mode=survival_mode,
                remaining_budget_eur=remaining_budget,
                max_exposure_eur=max_exposure_eur,
                pending_exposure_eur=pending_exp,
                candidates_considered=0,
            )

        # Couche 2 : arbitrage Gemini (ou fallback déterministe)
        raw_decision = self._call_gemini_arbitrator(
            candidates=candidates,
            bankroll=bankroll,
            remaining_budget=remaining_budget,
            max_exposure_eur=max_exposure_eur,
            survival_mode=survival_mode,
        )
        if raw_decision is not None:
            decided_by = "gemini"
        else:
            raw_decision = self._quantitative_fallback_selection(candidates, remaining_budget)
            decided_by = "quantitative_fallback"

        summary_rationale = str(raw_decision.get("summary_rationale") or "").strip()

        # Post-validation dure des picks
        valid_picks: List[Tuple[QualifiedCandidate, float, float, str]] = []
        if raw_decision.get("action") == "bet":
            budget_left = remaining_budget
            used_sigs: Set[str] = set()
            for item in (raw_decision.get("picks") or []):
                if len(valid_picks) >= self.config.agent_max_bets_per_day:
                    break
                if not isinstance(item, dict):
                    continue
                try:
                    idx = int(item["candidate_index"])
                except (KeyError, TypeError, ValueError):
                    continue
                if idx < 0 or idx >= len(candidates):
                    continue
                cand = candidates[idx]
                if any(s in used_sigs for s in cand.match_signatures):
                    continue
                try:
                    raw_cf = float(item.get("confidence_factor", 1.0))
                except (TypeError, ValueError):
                    raw_cf = 1.0
                confidence = round(max(0.5, min(1.0, raw_cf)), 2)

                stake = round(min(cand.max_allowed_stake, cand.kelly_stake * confidence, budget_left), 2)
                if stake < self.config.min_stake:
                    continue
                rationale = str(item.get("rationale") or cand.rationale_hint or "Opportunité à EV positive validée.").strip()
                valid_picks.append((cand, stake, confidence, rationale))
                used_sigs.update(cand.match_signatures)
                budget_left = round(budget_left - stake, 2)

        if not valid_picks:
            reason = summary_rationale or "Arbitrage final : aucune prise de risque retenue aujourd'hui."
            saved = self.db.save_agent_decision(
                run_id=run_id,
                decision_type="no_bet",
                status="no_bet",
                rationale=reason,
                decided_by=decided_by,
                survival_mode=survival_mode,
            )
            return PortfolioDecisionResult(
                action="no_bet",
                summary_rationale=reason,
                decided_by=decided_by,
                no_bet_decision_id=int(saved["id"]),
                survival_mode=survival_mode,
                remaining_budget_eur=remaining_budget,
                max_exposure_eur=max_exposure_eur,
                pending_exposure_eur=pending_exp,
                candidates_considered=len(candidates),
            )

        pick_decisions: List[AgentPickDecision] = []
        for cand, stake, confidence, rationale in valid_picks:
            rec_id = cand.rec_id
            if rec_id is None:
                rec_id = self.db.add_recommendation(
                    run_id=run_id,
                    section=cand.section,
                    match_title=cand.match_title,
                    selection_label=cand.selection_label,
                    odds=cand.odds,
                    recommended_stake=stake,
                    home_team=cand.home_team,
                    away_team=cand.away_team,
                    competition=cand.competition,
                    kickoff=cand.kickoff,
                    market_name=cand.market_name,
                    selection_key=cand.selection_key,
                    ev_pct=cand.ev_pct,
                    model_prob_pct=cand.model_prob_pct,
                    is_fallback=False,
                    legs_json=cand.legs_json,
                )
            saved = self.db.save_agent_decision(
                run_id=run_id,
                recommendation_id=rec_id,
                decision_type="bet",
                status="pending_confirm",
                section=cand.section,
                match_title=cand.match_title,
                selection_label=cand.selection_label,
                odds=cand.odds,
                ev_pct=cand.ev_pct,
                kelly_stake=cand.kelly_stake,
                decided_stake=stake,
                confidence_factor=confidence,
                rationale=rationale,
                decided_by=decided_by,
                survival_mode=survival_mode,
            )
            pick_decisions.append(
                AgentPickDecision(
                    decision_id=int(saved["id"]),
                    recommendation_id=int(rec_id),
                    candidate=cand,
                    decided_stake=stake,
                    confidence_factor=confidence,
                    rationale=rationale,
                    decided_by=decided_by,
                )
            )

        return PortfolioDecisionResult(
            action="bet",
            picks=pick_decisions,
            summary_rationale=summary_rationale or f"{len(pick_decisions)} pari(s) sélectionné(s) par l'Agent.",
            decided_by=decided_by,
            survival_mode=survival_mode,
            remaining_budget_eur=remaining_budget,
            max_exposure_eur=max_exposure_eur,
            pending_exposure_eur=pending_exp,
            candidates_considered=len(candidates),
        )
