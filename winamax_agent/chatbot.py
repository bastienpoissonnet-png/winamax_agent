"""Conversational AI Chatbot module for the Winamax Value Betting Agent."""

from __future__ import annotations
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from winamax_agent.agent import WinamaxBettingAgent
from winamax_agent.bankroll import load_or_init_bankroll
from winamax_agent.config import AgentConfig
from winamax_agent.reporting.exporters import export_to_json, export_to_markdown

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-3.8-flash"

SYSTEM_PROMPT = (
    "Tu es l'assistant analytique du Winamax Value Betting Agent. "
    "Réponds aux questions de l'utilisateur (ex: conseils sur la Ligue des Champions, "
    "analyse d'un match précis, explication d'une cote ou gestion de bankroll) "
    "UNIQUEMENT à partir des données mathématiques fournies dans le contexte JSON "
    "(modèle xG, EV+, critère de Kelly). "
    "Ne propose jamais un pari à EV négative sans préciser explicitement qu'il est "
    "mathématiquement perdant. "
    "Sois direct, précis et chiffre toujours tes réponses "
    "(Cote, EV%, Probabilité modèle, Mise Kelly recommandée)."
)


class BettingChatbot:
    """Analytical AI assistant powered by the official google-genai SDK."""

    def __init__(
        self,
        config: Optional[AgentConfig] = None,
        model_name: str = DEFAULT_MODEL,
        client: Optional[Any] = None,
        auto_refresh: bool = True,
    ) -> None:
        self.config = config or AgentConfig.from_env()
        self.model_name = model_name
        self._client = client
        self.auto_refresh = auto_refresh
        self.previous_interaction_id: Optional[str] = None

    def _get_client(self) -> Any:
        """Lazily initializes and returns the google-genai Client."""
        if self._client is not None:
            return self._client

        api_key = self.config.gemini_api_key or os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key or api_key == "votre_cle_gemini_api_ici":
            raise ValueError(
                "Clé GEMINI_API_KEY manquante ou non configurée. "
                "Définissez GEMINI_API_KEY dans votre fichier .env ou dans l'environnement."
            )

        from google import genai

        self._client = genai.Client(api_key=api_key)
        return self._client

    @staticmethod
    def _is_report_fresh(report_data: Dict[str, Any]) -> bool:
        """Checks whether the loaded report JSON was generated today."""
        timestamp_str = str(report_data.get("timestamp", "")).strip()
        if not timestamp_str:
            return False

        report_date = timestamp_str.split(" ")[0].split("T")[0]
        today_local = datetime.now().strftime("%Y-%m-%d")
        today_utc = datetime.utcnow().strftime("%Y-%m-%d")
        return report_date in (today_local, today_utc)

    def refresh_report(self) -> Dict[str, Any]:
        """Triggers a fresh analysis via WinamaxBettingAgent (odds_client + stats_provider) and saves latest_report.json."""
        logger.info("Rafraîchissement des données de paris du jour via WinamaxBettingAgent...")
        agent = WinamaxBettingAgent(config=self.config)
        report = agent.run_daily_analysis()

        out_dir = Path(self.config.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        latest_json = out_dir / "latest_report.json"
        latest_md = out_dir / "latest_report.md"

        export_to_json(report, latest_json)
        export_to_markdown(report, latest_md)

        return json.loads(latest_json.read_text(encoding="utf-8"))

    def load_context(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Dynamically loads reports/latest_report.json and reports/bankroll.json.

        If latest_report.json is missing or dated from another day (and auto_refresh is enabled),
        triggers a refresh via WinamaxBettingAgent.
        """
        report_path = Path(self.config.output_dir) / "latest_report.json"
        report_data: Optional[Dict[str, Any]] = None

        if not force_refresh and report_path.exists():
            try:
                loaded = json.loads(report_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    if not self.auto_refresh or self._is_report_fresh(loaded):
                        report_data = loaded
                    else:
                        logger.info("Le fichier latest_report.json date d'un autre jour, rafraîchissement...")
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning("Impossible de lire %s (%s), rafraîchissement...", report_path, exc)

        if report_data is None:
            if self.auto_refresh or force_refresh:
                report_data = self.refresh_report()
            else:
                report_data = {}

        bankroll_data = load_or_init_bankroll(
            filepath=self.config.bankroll_file,
            default_initial=self.config.total_bankroll,
        )

        return {
            "report": report_data,
            "bankroll": bankroll_data,
        }

    def build_prompt(self, question: str, context: Optional[Dict[str, Any]] = None) -> str:
        """Builds the grounded prompt injecting the JSON context and the user question."""
        ctx = context if context is not None else self.load_context()
        context_json = json.dumps(ctx, ensure_ascii=False, indent=2)
        return (
            "Voici le contexte JSON officiel calculé par l'agent (modèle Poisson xG, cotes Winamax, "
            "EV%, mises Kelly et suivi de bankroll) :\n"
            f"```json\n{context_json}\n```\n\n"
            f"Question de l'utilisateur : {question}"
        )

    def ask(self, question: str, force_refresh: bool = False) -> str:
        """Answers a user question strictly grounded on the agent's JSON data."""
        if not question or not question.strip():
            return "Veuillez poser une question valide sur les paris ou la bankroll."

        context = self.load_context(force_refresh=force_refresh)
        prompt = self.build_prompt(question.strip(), context=context)
        client = self._get_client()

        # Primary path: Interactions API (client.interactions.create)
        if hasattr(client, "interactions") and client.interactions is not None:
            kwargs: Dict[str, Any] = {
                "model": self.model_name,
                "system_instruction": SYSTEM_PROMPT,
                "input": prompt,
            }
            if self.previous_interaction_id:
                kwargs["previous_interaction_id"] = self.previous_interaction_id

            interaction = client.interactions.create(**kwargs)
            if getattr(interaction, "id", None):
                self.previous_interaction_id = interaction.id

            output_text = getattr(interaction, "output_text", None)
            if output_text:
                return str(output_text).strip()
            text_attr = getattr(interaction, "text", None)
            if text_attr:
                return str(text_attr).strip()

        # Fallback path if client only exposes models.generate_content
        if hasattr(client, "models") and client.models is not None:
            response = client.models.generate_content(
                model=self.model_name,
                contents=prompt,
                config={"system_instruction": SYSTEM_PROMPT},
            )
            return str(getattr(response, "text", "") or getattr(response, "output_text", "")).strip()

        raise RuntimeError("Le client Gemini fourni ne supporte ni interactions.create ni models.generate_content.")
