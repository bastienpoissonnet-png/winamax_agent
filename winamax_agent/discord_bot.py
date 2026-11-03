"""Interactive Discord Bot listener for the Winamax Value Betting Agent."""

from __future__ import annotations
import asyncio
import logging
import os
from typing import Any, List, Optional

from winamax_agent.chatbot import BettingChatbot
from winamax_agent.config import AgentConfig

logger = logging.getLogger(__name__)

MAX_DISCORD_MESSAGE_LEN = 1950


def extract_question_from_message(
    content: str,
    bot_user_id: Optional[int] = None,
    is_mentioned: bool = False,
) -> Optional[str]:
    """Extracts the user question from a Discord message if triggered via '!ask' or bot mention."""
    if not content:
        return None

    stripped = content.strip()
    lower = stripped.lower()

    if lower.startswith("!ask"):
        question = stripped[4:].strip()
        return question if question else None

    if is_mentioned:
        cleaned = stripped
        if bot_user_id is not None:
            cleaned = cleaned.replace(f"<@{bot_user_id}>", "").replace(f"<@!{bot_user_id}>", "").strip()
        return cleaned if cleaned else None

    return None


def chunk_discord_message(text: str, max_len: int = MAX_DISCORD_MESSAGE_LEN) -> List[str]:
    """Splits a long response into chunks that fit within Discord's 2000-character limit."""
    if not text:
        return ["*(Réponse vide)*"]
    if len(text) <= max_len:
        return [text]

    chunks: List[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break
        split_idx = remaining.rfind("\n", 0, max_len)
        if split_idx <= 0:
            split_idx = max_len
        chunks.append(remaining[:split_idx].strip())
        remaining = remaining[split_idx:].strip()
    return chunks


class WinamaxDiscordBotHandler:
    """Core message handler logic bridging Discord messages to BettingChatbot."""

    def __init__(
        self,
        chatbot: Optional[BettingChatbot] = None,
        config: Optional[AgentConfig] = None,
    ) -> None:
        self.config = config or AgentConfig.from_env()
        self.chatbot = chatbot or BettingChatbot(config=self.config)

    async def handle_message(self, message: Any, bot_user: Any = None) -> Optional[str]:
        """Processes a Discord message and replies if triggered by '!ask' or a mention."""
        if getattr(message, "author", None) is not None and getattr(message.author, "bot", False):
            return None

        if bot_user is not None and getattr(message, "author", None) == bot_user:
            return None

        content = str(getattr(message, "content", "") or "")
        mentions = getattr(message, "mentions", []) or []
        bot_id = getattr(bot_user, "id", None) if bot_user is not None else None
        is_mentioned = (bot_user in mentions) if bot_user is not None else False

        question = extract_question_from_message(
            content=content,
            bot_user_id=bot_id,
            is_mentioned=is_mentioned,
        )
        if not question:
            return None

        try:
            answer = await asyncio.to_thread(self.chatbot.ask, question)
        except Exception as exc:
            logger.error("Erreur lors de l'appel à BettingChatbot : %s", exc)
            answer = f"⚠️ Erreur lors de l'analyse de votre question : {exc}"

        for chunk in chunk_discord_message(answer):
            if hasattr(message, "reply"):
                await message.reply(chunk)
            elif hasattr(message, "channel") and hasattr(message.channel, "send"):
                await message.channel.send(chunk)

        return answer


def create_discord_client(
    config: Optional[AgentConfig] = None,
    chatbot: Optional[BettingChatbot] = None,
) -> Any:
    """Creates a configured discord.Client instance listening for '!ask' and mentions."""
    import discord

    cfg = config or AgentConfig.from_env()
    handler = WinamaxDiscordBotHandler(chatbot=chatbot, config=cfg)

    intents = discord.Intents.default()
    intents.message_content = True

    client = discord.Client(intents=intents)

    @client.event
    async def on_ready() -> None:
        logger.info("🤖 Bot Discord Winamax connecté en tant que %s", client.user)

    @client.event
    async def on_message(message: Any) -> None:
        await handler.handle_message(message, bot_user=client.user)

    return client


def run_discord_bot(config: Optional[AgentConfig] = None) -> None:
    """Starts the interactive Discord bot listener blocking loop."""
    cfg = config or AgentConfig.from_env()
    token = cfg.discord_bot_token or os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token or token == "votre_token_bot_discord_ici":
        raise ValueError(
            "Token DISCORD_BOT_TOKEN manquant ou non configuré. "
            "Ajoutez DISCORD_BOT_TOKEN dans votre fichier .env pour utiliser --run-bot."
        )

    client = create_discord_client(config=cfg)
    client.run(token)
