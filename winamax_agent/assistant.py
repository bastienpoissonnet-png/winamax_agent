"""Assistant conversationnel Gemini (gemini-2.5-flash) avec tool-calling SQLite.

Permet d'interagir librement dans le salon Discord dédié :
- Questions sur la bankroll, les paris en cours, l'historique, le dernier rapport xG/EV/cotes
- Actions via outils : enregistrer un pari, régler un pari, lancer une nouvelle analyse
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from winamax_agent.database import WinamaxDB

logger = logging.getLogger(__name__)

MODEL_NAME = "gemini-2.5-flash"
MAX_TOOL_ITERATIONS = 5

SYSTEM_INSTRUCTION = (
    "Tu es l'assistant quantitatif de paris sportifs Winamax (modèle Dixon-Coles/Poisson + Kelly fractionnaire). "
    "Tu réponds en français de façon directe, factuelle, honnête et concise. "
    "Interdiction absolue d'inventer des cotes, probabilités, scores, soldes ou IDs de paris : "
    "appelle toujours les outils disponibles pour lire ou modifier l'état réel en base SQLite. "
    "Quand tu lances une analyse avec run_analysis_tool, résume les points essentiels sans noyer l'utilisateur : "
    "le bot Discord postera automatiquement les cartes interactives avec les boutons [✅ Pari pris]. "
    "Ne pousse jamais à sur-miser ; rappelle brièvement si une option est marquée [SECOURS] (EV <= 0)."
)


@dataclass
class AssistantReply:
    """Réponse produite par l'assistant, avec rapport éventuel généré via tool-calling."""

    text: str
    generated_report: Optional[Any] = None
    run_id: Optional[int] = None
    rec_ids: Optional[Dict[str, int]] = None
    portfolio_decision: Optional[Any] = None


class WinamaxAssistant:
    """Orchestrateur Gemini avec mémoire courte par salon et boucle de function calling."""

    def __init__(
        self,
        db: WinamaxDB,
        agent_factory: Callable[[], Any],
        api_key: Optional[str] = None,
        client: Optional[Any] = None,
        history_size: int = 10,
        portfolio_manager_factory: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.db = db
        self.agent_factory = agent_factory
        self.portfolio_manager_factory = portfolio_manager_factory
        self.api_key = (api_key or "").strip()
        self._client = client
        self._history: Dict[int, Deque[Tuple[str, str]]] = {}
        self._history_size = history_size
        self._chat_lock = threading.RLock()

    def _is_configured(self) -> bool:
        if self._client is not None:
            return True
        return bool(self.api_key and "your_" not in self.api_key and "votre_" not in self.api_key)

    def _get_client(self) -> Any:
        if self._client is None:
            from google import genai

            self._client = genai.Client(api_key=self.api_key)
        return self._client

    # ------------------------------------------------------------------
    # Implémentation des outils exposés à Gemini
    # ------------------------------------------------------------------

    def get_bankroll_status(self) -> Dict[str, Any]:
        """Retourne l'état actuel de la bankroll, le profit net, ROI, winrate et le quota Odds API."""
        data = self.db.get_bankroll()
        data["odds_api_quota"] = self.db.get_odds_quota_info()
        return data

    def get_latest_report(self) -> Dict[str, Any]:
        """Retourne le dernier rapport d'analyse enregistré en base (4 sections + secondaires)."""
        latest = self.db.get_latest_analysis()
        if not latest:
            return {"status": "empty", "message": "Aucune analyse enregistrée pour le moment."}
        return {
            "run_id": latest["id"],
            "created_at": latest["created_at"],
            "matches_analyzed": latest["matches_analyzed"],
            "markets_analyzed": latest["markets_analyzed"],
            "positive_ev_count": latest["positive_ev_count"],
            "report": latest["report"],
        }

    def list_bets(self, status: str = "all", limit: int = 10) -> Dict[str, Any]:
        """Liste les paris enregistrés en base ('all', 'pending', 'win', 'loss', 'void')."""
        try:
            bets = self.db.list_bets(limit=limit, status=status)
            return {"count": len(bets), "bets": bets}
        except ValueError as e:
            return {"error": str(e)}

    def record_bet_tool(
        self,
        match_title: str,
        selection_label: str,
        stake: float,
        odds: float,
        bet_type: str = "single",
        market_name: str = "",
        competition: str = "",
        kickoff: str = "",
    ) -> Dict[str, Any]:
        """Enregistre un nouveau pari en attente ('pending') dans la base SQLite."""
        home_team = ""
        away_team = ""
        if " vs " in match_title:
            parts = match_title.split(" vs ", 1)
            home_team = parts[0].strip()
            away_team = parts[1].strip()
        try:
            bet = self.db.record_bet(
                match_title=match_title,
                selection_label=selection_label,
                stake=float(stake),
                odds=float(odds),
                bet_type=bet_type,
                home_team=home_team,
                away_team=away_team,
                competition=competition,
                kickoff=kickoff,
                market_name=market_name,
                status="pending",
                source="gemini",
            )
            return {"status": "recorded", "bet": bet}
        except Exception as e:
            return {"error": str(e)}

    def settle_bet_tool(self, bet_id: int, status: str, note: str = "") -> Dict[str, Any]:
        """Règle un pari existant ('win', 'loss' ou 'void') et renvoie le nouveau solde."""
        try:
            bet = self.db.settle_bet(int(bet_id), status=status, note=note or "Réglé via Gemini")
            bankroll = self.db.get_bankroll()
            return {"status": "settled", "bet": bet, "bankroll": bankroll}
        except Exception as e:
            return {"error": str(e)}

    def get_agent_decisions(self, limit: int = 10) -> Dict[str, Any]:
        """Retourne le journal des décisions autonomes de l'Agent et les stats Agent vs Radar."""
        return {
            "stats": self.db.get_agent_performance_stats(),
            "decisions": self.db.list_agent_decisions(limit=limit),
        }

    def run_analysis_tool(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Lance une analyse complète Winamax et sauvegarde le rapport en SQLite."""
        try:
            agent = self.agent_factory()
            report = agent.run_daily_analysis(force_refresh=bool(force_refresh))
            run_id, rec_ids = self.db.save_analysis_run(report)
            portfolio_decision = None
            if self.portfolio_manager_factory is not None:
                pm = self.portfolio_manager_factory()
                portfolio_decision = pm.decide_and_record(report=report, run_id=run_id, rec_ids=rec_ids)
            self._pending_report = report
            self._pending_run_id = run_id
            self._pending_rec_ids = rec_ids
            self._pending_portfolio_decision = portfolio_decision
            return {
                "status": "completed",
                "run_id": run_id,
                "matches_analyzed": report.total_matches_analyzed,
                "markets_analyzed": report.total_markets_analyzed,
                "positive_ev_count": report.positive_ev_count,
                "rec_ids": rec_ids,
                "agent_decision": (
                    {
                        "action": portfolio_decision.action,
                        "decided_by": portfolio_decision.decided_by,
                        "survival_mode": portfolio_decision.survival_mode,
                        "summary_rationale": portfolio_decision.summary_rationale,
                        "picks_count": len(portfolio_decision.picks),
                    }
                    if portfolio_decision is not None
                    else None
                ),
                "match_of_the_day": (
                    {
                        "match": report.match_of_the_day.match_title,
                        "selection": report.match_of_the_day.selection_label,
                        "odds": report.match_of_the_day.winamax_odds,
                        "ev_pct": report.match_of_the_day.ev_pct,
                        "stake": report.match_of_the_day.stake_eur,
                        "is_fallback": report.match_of_the_day.is_fallback,
                    }
                    if report.match_of_the_day
                    else None
                ),
                "top_recommendation": (
                    {
                        "match": report.top_recommendation.match_title,
                        "selection": report.top_recommendation.selection_label,
                        "odds": report.top_recommendation.winamax_odds,
                        "ev_pct": report.top_recommendation.ev_pct,
                        "stake": report.top_recommendation.stake_eur,
                        "is_fallback": report.top_recommendation.is_fallback,
                    }
                    if report.top_recommendation
                    else None
                ),
                "top_parlay": (
                    {
                        "legs_count": report.top_parlay.legs_count,
                        "total_odds": report.top_parlay.total_odds,
                        "combined_ev_pct": report.top_parlay.combined_ev_pct,
                        "stake": report.top_parlay.recommended_stake,
                        "is_fallback": report.top_parlay.is_fallback,
                    }
                    if report.top_parlay
                    else None
                ),
                "longshot_recommendation": (
                    {
                        "match": report.longshot_recommendation.match_title,
                        "selection": report.longshot_recommendation.selection_label,
                        "odds": report.longshot_recommendation.winamax_odds,
                        "ev_pct": report.longshot_recommendation.ev_pct,
                        "stake": report.longshot_recommendation.stake_eur,
                        "is_fallback": report.longshot_recommendation.is_fallback,
                    }
                    if report.longshot_recommendation
                    else None
                ),
            }
        except Exception as e:
            logger.error("Erreur run_analysis_tool: %s", e, exc_info=True)
            return {"error": str(e)}

    def _dispatch_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        handlers: Dict[str, Callable[..., Dict[str, Any]]] = {
            "get_bankroll_status": self.get_bankroll_status,
            "get_latest_report": self.get_latest_report,
            "list_bets": self.list_bets,
            "record_bet_tool": self.record_bet_tool,
            "settle_bet_tool": self.settle_bet_tool,
            "run_analysis_tool": self.run_analysis_tool,
            "get_agent_decisions": self.get_agent_decisions,
        }
        fn = handlers.get(name)
        if fn is None:
            return {"error": f"Outil inconnu : {name}"}
        try:
            return fn(**(args or {}))
        except TypeError as e:
            return {"error": f"Paramètres invalides pour {name} : {e}"}

    @staticmethod
    def _build_tool_declarations(types_module: Any) -> Any:
        return [
            types_module.Tool(
                function_declarations=[
                    types_module.FunctionDeclaration(
                        name="get_bankroll_status",
                        description="Retourne le solde de la bankroll, profit net, ROI, winrate, paris en cours et quota The Odds API.",
                    ),
                    types_module.FunctionDeclaration(
                        name="get_latest_report",
                        description="Retourne le dernier rapport d'analyse enregistré (4 sections, cotes, EV, probabilités, justifications xG/H2H/forme).",
                    ),
                    types_module.FunctionDeclaration(
                        name="get_agent_decisions",
                        description="Retourne le journal des décisions autonomes de l'Agent (PRIS / IGNORÉ / NO BET) et la comparaison de performance Agent vs Radar.",
                        parameters=types_module.Schema(
                            type="OBJECT",
                            properties={
                                "limit": types_module.Schema(
                                    type="INTEGER",
                                    description="Nombre maximum de décisions à retourner (1 à 100).",
                                ),
                            },
                        ),
                    ),
                    types_module.FunctionDeclaration(
                        name="list_bets",
                        description="Liste les paris enregistrés en base SQLite.",
                        parameters=types_module.Schema(
                            type="OBJECT",
                            properties={
                                "status": types_module.Schema(
                                    type="STRING",
                                    description="Filtre : all, pending, win, loss ou void.",
                                ),
                                "limit": types_module.Schema(
                                    type="INTEGER",
                                    description="Nombre maximum de paris à retourner (1 à 100).",
                                ),
                            },
                        ),
                    ),
                    types_module.FunctionDeclaration(
                        name="record_bet_tool",
                        description="Enregistre un nouveau pari en attente (pending) dans la base SQLite.",
                        parameters=types_module.Schema(
                            type="OBJECT",
                            properties={
                                "match_title": types_module.Schema(type="STRING", description="Ex: PSG vs Nice"),
                                "selection_label": types_module.Schema(type="STRING", description="Ex: Victoire PSG (1)"),
                                "stake": types_module.Schema(type="NUMBER", description="Mise en euros (> 0)"),
                                "odds": types_module.Schema(type="NUMBER", description="Cote Winamax (>= 1.00)"),
                                "bet_type": types_module.Schema(type="STRING", description="single, motd, parlay ou longshot"),
                                "market_name": types_module.Schema(type="STRING", description="Marché (optionnel)"),
                                "competition": types_module.Schema(type="STRING", description="Compétition (optionnel)"),
                                "kickoff": types_module.Schema(type="STRING", description="Date ISO de coup d'envoi (optionnel)"),
                            },
                            required=["match_title", "selection_label", "stake", "odds"],
                        ),
                    ),
                    types_module.FunctionDeclaration(
                        name="settle_bet_tool",
                        description="Règle un pari existant en base (win, loss ou void) et met à jour la bankroll.",
                        parameters=types_module.Schema(
                            type="OBJECT",
                            properties={
                                "bet_id": types_module.Schema(type="INTEGER", description="ID du pari à régler"),
                                "status": types_module.Schema(type="STRING", description="win, loss ou void"),
                                "note": types_module.Schema(type="STRING", description="Note optionnelle (ex: score final)"),
                            },
                            required=["bet_id", "status"],
                        ),
                    ),
                    types_module.FunctionDeclaration(
                        name="run_analysis_tool",
                        description="Lance une nouvelle analyse complète Winamax et sauvegarde le rapport.",
                        parameters=types_module.Schema(
                            type="OBJECT",
                            properties={
                                "force_refresh": types_module.Schema(
                                    type="BOOLEAN",
                                    description="Si true, ignore le cache The Odds API (consomme du quota).",
                                ),
                            },
                        ),
                    ),
                ]
            )
        ]

    # ------------------------------------------------------------------
    # Boucle conversationnelle
    # ------------------------------------------------------------------

    def chat(self, channel_id: int, user_message: str) -> AssistantReply:
        """Traite un message libre utilisateur via Gemini et exécute les éventuels tool calls."""
        if not self._is_configured():
            return AssistantReply(
                text=(
                    "Assistant Gemini non configuré (`GEMINI_API_KEY` manquante). "
                    "Utilise les commandes slash : `/analyse`, `/bankroll`, `/paris`, `/historique`, `/parier`, `/resultat`, `/reglement`."
                )
            )

        with self._chat_lock:
            return self._chat_locked(channel_id, user_message)

    def _chat_locked(self, channel_id: int, user_message: str) -> AssistantReply:
        self._pending_report = None
        self._pending_run_id = None
        self._pending_rec_ids = None
        self._pending_portfolio_decision = None

        try:
            from google.genai import types

            client = self._get_client()
            tools = self._build_tool_declarations(types)
            config = types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
                tools=tools,
                temperature=0.2,
                automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            )

            history = self._history.setdefault(channel_id, deque(maxlen=self._history_size))
            contents: List[Any] = []
            for past_user, past_model in history:
                contents.append(types.Content(role="user", parts=[types.Part.from_text(text=past_user)]))
                contents.append(types.Content(role="model", parts=[types.Part.from_text(text=past_model)]))
            contents.append(types.Content(role="user", parts=[types.Part.from_text(text=user_message)]))

            final_text = ""
            for _ in range(MAX_TOOL_ITERATIONS):
                response = client.models.generate_content(
                    model=MODEL_NAME,
                    contents=contents,
                    config=config,
                )

                function_calls = getattr(response, "function_calls", None) or []
                if not function_calls:
                    final_text = (getattr(response, "text", None) or "").strip()
                    break

                # Ajoute la réponse modèle contenant les appels d'outils
                candidates = getattr(response, "candidates", None) or []
                if candidates and getattr(candidates[0], "content", None) is not None:
                    contents.append(candidates[0].content)

                response_parts = []
                for call in function_calls:
                    call_name = call.name
                    call_args = dict(call.args or {})
                    logger.info("Gemini tool call: %s(%s)", call_name, call_args)
                    result_payload = self._dispatch_tool(call_name, call_args)
                    response_parts.append(
                        types.Part.from_function_response(
                            name=call_name,
                            response={"result": result_payload},
                        )
                    )
                contents.append(types.Content(role="user", parts=response_parts))

            if not final_text:
                final_text = "Action effectuée. Dis-moi si tu veux plus de détails."

            history.append((user_message, final_text))
            return AssistantReply(
                text=final_text,
                generated_report=self._pending_report,
                run_id=self._pending_run_id,
                rec_ids=self._pending_rec_ids,
                portfolio_decision=self._pending_portfolio_decision,
            )
        except Exception as e:
            logger.error("Erreur Gemini chat: %s", e, exc_info=True)
            return AssistantReply(
                text=(
                    f"Impossible de contacter Gemini pour le moment ({type(e).__name__}). "
                    "Les commandes slash restent pleinement opérationnelles (`/analyse`, `/bankroll`, `/paris`, `/historique`)."
                )
            )
