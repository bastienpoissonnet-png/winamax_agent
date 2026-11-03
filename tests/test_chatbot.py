"""Unit tests for the conversational AI Chatbot (BettingChatbot), CLI --ask, and Discord bot handler."""

from __future__ import annotations
import asyncio
import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from winamax_agent.chatbot import DEFAULT_MODEL, SYSTEM_PROMPT, BettingChatbot
from winamax_agent.config import AgentConfig
from winamax_agent.discord_bot import (
    WinamaxDiscordBotHandler,
    chunk_discord_message,
    extract_question_from_message,
)


def _make_sample_report(timestamp: str | None = None) -> dict:
    """Returns a sample latest_report.json payload."""
    ts = timestamp or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return {
        "timestamp": ts,
        "total_matches_analyzed": 12,
        "total_markets_analyzed": 72,
        "positive_ev_count": 3,
        "match_of_the_day": {
            "match_title": "Arsenal vs Chelsea",
            "competition": "Premier League",
            "kickoff": "2026-11-03 21:00",
            "market_name": "Résultat du Match (1X2)",
            "selection_label": "Victoire Arsenal (1)",
            "winamax_odds": 1.85,
            "model_true_prob_pct": 58.4,
            "ev_pct": 8.04,
            "stake_eur": 11.50,
            "pitch_dynamic": "Arsenal reste sur 4 victoires de rang à l'Emirates.",
        },
        "top_recommendation": {
            "match_title": "Atletico Madrid vs Real Sociedad",
            "competition": "La Liga",
            "kickoff": "2026-11-03 21:00",
            "market_name": "Résultat du Match (1X2)",
            "selection_label": "Victoire Atletico Madrid (1)",
            "winamax_odds": 2.10,
            "model_true_prob_pct": 52.1,
            "ev_pct": 9.41,
            "stake_eur": 10.00,
            "pitch_dynamic": "Atletico Madrid invaincu à domicile sur les 5 derniers matchs.",
        },
    }


def _make_sample_bankroll() -> dict:
    """Returns a sample bankroll.json payload."""
    return {
        "initial_bankroll": 50.0,
        "current_bankroll": 61.0,
        "total_profit": 11.0,
        "history": [
            {
                "selection": "Atlético Madrid",
                "stake": 10.0,
                "odds": 2.10,
                "status": "win",
                "net_profit": 11.0,
            }
        ],
    }


def test_load_context_reads_existing_fresh_files(tmp_path: Path) -> None:
    """Verifies that load_context reads latest_report.json and bankroll.json without refreshing if fresh."""
    report_file = tmp_path / "latest_report.json"
    bankroll_file = tmp_path / "bankroll.json"

    sample_report = _make_sample_report()
    sample_bankroll = _make_sample_bankroll()

    report_file.write_text(json.dumps(sample_report), encoding="utf-8")
    bankroll_file.write_text(json.dumps(sample_bankroll), encoding="utf-8")

    cfg = AgentConfig(
        output_dir=tmp_path,
        bankroll_file=bankroll_file,
        simulation_mode=True,
    )
    chatbot = BettingChatbot(config=cfg)

    with patch.object(chatbot, "refresh_report") as mock_refresh:
        ctx = chatbot.load_context()
        mock_refresh.assert_not_called()

    assert ctx["report"]["match_of_the_day"]["match_title"] == "Arsenal vs Chelsea"
    assert ctx["bankroll"]["current_bankroll"] == 61.0
    assert ctx["bankroll"]["total_profit"] == 11.0


def test_load_context_triggers_refresh_when_missing_or_outdated(tmp_path: Path) -> None:
    """Verifies that load_context triggers refresh_report if latest_report.json is missing or outdated."""
    report_file = tmp_path / "latest_report.json"
    bankroll_file = tmp_path / "bankroll.json"

    # Write an outdated report from 2020
    outdated_report = _make_sample_report(timestamp="2020-01-01 12:00:00")
    report_file.write_text(json.dumps(outdated_report), encoding="utf-8")

    cfg = AgentConfig(
        output_dir=tmp_path,
        bankroll_file=bankroll_file,
        simulation_mode=True,
    )
    chatbot = BettingChatbot(config=cfg)

    fresh_report = _make_sample_report()
    with patch.object(chatbot, "refresh_report", return_value=fresh_report) as mock_refresh:
        ctx = chatbot.load_context()
        mock_refresh.assert_called_once()
        assert ctx["report"]["timestamp"] == fresh_report["timestamp"]


def test_ask_injects_json_context_and_system_prompt(tmp_path: Path) -> None:
    """Verifies that ask() injects both latest_report.json and bankroll.json into the Gemini API call."""
    report_file = tmp_path / "latest_report.json"
    bankroll_file = tmp_path / "bankroll.json"

    report_file.write_text(json.dumps(_make_sample_report()), encoding="utf-8")
    bankroll_file.write_text(json.dumps(_make_sample_bankroll()), encoding="utf-8")

    mock_client = MagicMock()
    mock_interaction = SimpleNamespace(
        id="inter_123",
        output_text=(
            "Le meilleur pari simple aujourd'hui est **Victoire Atletico Madrid (1)** "
            "à la cote de **2.10** (Probabilité modèle : **52.1%**, EV : **+9.41%**, "
            "Mise Kelly recommandée : **10.00 €**)."
        ),
    )
    mock_client.interactions.create.return_value = mock_interaction

    cfg = AgentConfig(
        output_dir=tmp_path,
        bankroll_file=bankroll_file,
        gemini_api_key="fake_gemini_key",
        simulation_mode=True,
    )
    chatbot = BettingChatbot(config=cfg, client=mock_client)

    question = "Quel est le meilleur pari simple aujourd'hui et quelle mise conseilles-tu ?"
    answer = chatbot.ask(question)

    assert "2.10" in answer
    assert "+9.41%" in answer
    assert chatbot.previous_interaction_id == "inter_123"

    mock_client.interactions.create.assert_called_once()
    call_kwargs = mock_client.interactions.create.call_args.kwargs
    assert call_kwargs["model"] == DEFAULT_MODEL
    assert call_kwargs["system_instruction"] == SYSTEM_PROMPT
    sent_prompt = call_kwargs["input"]
    assert "Arsenal vs Chelsea" in sent_prompt
    assert "Atletico Madrid vs Real Sociedad" in sent_prompt
    assert '"current_bankroll": 61.0' in sent_prompt
    assert question in sent_prompt


def test_cli_ask_command_displays_formatted_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Verifies that running the CLI with --ask invokes BettingChatbot.ask and prints the response."""
    from winamax_agent import cli

    report_file = tmp_path / "latest_report.json"
    bankroll_file = tmp_path / "bankroll.json"
    report_file.write_text(json.dumps(_make_sample_report()), encoding="utf-8")
    bankroll_file.write_text(json.dumps(_make_sample_bankroll()), encoding="utf-8")

    monkeypatch.setattr(
        "sys.argv",
        [
            "winamax-agent",
            "--ask",
            "Quelle est ma bankroll actuelle ?",
            "--output-dir",
            str(tmp_path),
            "--bankroll-file",
            str(bankroll_file),
        ],
    )

    with patch("winamax_agent.chatbot.BettingChatbot.ask", return_value="Votre solde actuel est de 61.00 € (+11.00 € de profit).") as mock_ask:
        cli.main()
        mock_ask.assert_called_once_with("Quelle est ma bankroll actuelle ?")

    captured = capsys.readouterr()
    assert "ASSISTANT ANALYTIQUE WINAMAX" in captured.out
    assert "61.00 €" in captured.out


def test_discord_bot_question_extraction_and_handler() -> None:
    """Verifies Discord '!ask' command parsing, bot mention parsing, and message reply handling."""
    assert extract_question_from_message("!ask Analyse Arsenal vs Chelsea") == "Analyse Arsenal vs Chelsea"
    assert extract_question_from_message("<@999> Quel combiné jouer ?", bot_user_id=999, is_mentioned=True) == "Quel combiné jouer ?"
    assert extract_question_from_message("Bonjour tout le monde") is None

    chunks = chunk_discord_message("A" * 2500, max_len=1000)
    assert len(chunks) == 3
    assert all(len(c) <= 1000 for c in chunks)

    mock_chatbot = MagicMock()
    mock_chatbot.ask.return_value = "Arsenal @ 1.85 (EV +8.04%, P=58.4%, Mise=11.50 €)"

    handler = WinamaxDiscordBotHandler(chatbot=mock_chatbot)

    replies: list[str] = []

    async def fake_reply(text: str) -> None:
        replies.append(text)

    fake_message = SimpleNamespace(
        author=SimpleNamespace(bot=False),
        content="!ask Que penses-tu du match d'Arsenal ?",
        mentions=[],
        reply=fake_reply,
    )

    result = asyncio.run(handler.handle_message(fake_message))
    assert result is not None
    assert "1.85" in result
    assert len(replies) == 1
    mock_chatbot.ask.assert_called_once_with("Que penses-tu du match d'Arsenal ?")
