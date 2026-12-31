"""Bot Discord interactif Winamax Value Agent (NAS UGREEN / 24/7).

Fonctionnalités :
- Cloisonnement strict par salon (DISCORD_CHANNEL_ID / DISCORD_CHANNEL_IDS)
- Slash commands synchronisées par serveur au démarrage :
  /analyse, /bankroll, /paris, /historique, /parier, /resultat, /reglement
- Boutons persistants [✅ Pari pris] (discord.ui.DynamicItem) survivant aux redémarrages
  + Modal pré-rempli (mise Kelly + cote Winamax)
- Chat libre Gemini (gemini-2.5-flash) avec tool-calling sur SQLite et pipeline d'analyse
- Digest quotidien automatique à 10h00 (Europe/Paris)
- Auto-règlement des paris pending toutes les 2h (Football-Data / FotMob, 0 requête Odds API)
"""

from __future__ import annotations

import asyncio
import logging
import re
import sys
from datetime import datetime, time as dt_time
from typing import Any, Dict, List, Literal, Optional, Set, Tuple
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from winamax_agent.agent import WinamaxBettingAgent
from winamax_agent.assistant import WinamaxAssistant
from winamax_agent.config import AgentConfig
from winamax_agent.database import WinamaxDB
from winamax_agent.reporting.discord_notifier import (
    DISCORD_COLOR_GRAY,
    DISCORD_COLOR_GREEN,
    DISCORD_COLOR_YELLOW,
    _format_parlay_table,
    _format_secondary_table,
    _format_single_table,
)
from winamax_agent.reporting.reporter import BetRecommendation, DailyReport
from winamax_agent.settlement import SettlementEngine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("winamax_bot")

PARIS_TZ = ZoneInfo("Europe/Paris")
DISCORD_COLOR_RED = 0xE74C3C
DISCORD_COLOR_BLUE = 0x3498DB

STATUS_BADGES: Dict[str, str] = {
    "pending": "⏳ En cours",
    "win": "🟢 Gagné",
    "loss": "🔴 Perdu",
    "void": "⚪ Annulé",
}

BET_TYPE_LABELS: Dict[str, str] = {
    "motd": "Match du Jour",
    "single": "Pari Simple",
    "parlay": "Combiné",
    "longshot": "Cote Osée",
}


# ---------------------------------------------------------------------------
# Helpers purs (testables sans connexion Discord)
# ---------------------------------------------------------------------------

def split_discord_message(text: str, limit: int = 1950) -> List[str]:
    """Découpe proprement un message dépassant la limite Discord de 2000 caractères."""
    cleaned = (text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= limit:
        return [cleaned]

    chunks: List[str] = []
    remaining = cleaned
    while len(remaining) > limit:
        split_idx = remaining.rfind("\n", 0, limit)
        if split_idx < limit // 3:
            split_idx = remaining.rfind(" ", 0, limit)
        if split_idx < limit // 3:
            split_idx = limit
        chunks.append(remaining[:split_idx].strip())
        remaining = remaining[split_idx:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks


def compute_real_ev_pct(model_prob_pct: Optional[float], actual_odds: float) -> Optional[float]:
    """Recalcule l'EV (%) réelle pour une probabilité modèle (%) et la cote réelle saisie."""
    if model_prob_pct is None:
        return None
    prob = float(model_prob_pct) / 100.0
    if prob <= 0.0 or actual_odds < 1.0:
        return None
    return round(((prob * float(actual_odds)) - 1.0) * 100.0, 2)


def _parse_float_input(raw: str, field_name: str) -> float:
    cleaned = (raw or "").strip().replace(",", ".").replace("€", "").strip()
    try:
        return float(cleaned)
    except ValueError as e:
        raise ValueError(f"{field_name} invalide : '{raw}'.") from e


def build_report_card_specs(
    report: DailyReport,
    rec_ids: Optional[Dict[str, int]] = None,
    bankroll_snapshot: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Construit la liste ordonnée des cartes (embed_dict, rec_id optionnel pour le bouton)."""
    rec_ids = rec_ids or {}
    date_display = report.timestamp.split()[0] if " " in report.timestamp else report.timestamp

    has_fallback = any([
        report.match_of_the_day and report.match_of_the_day.is_fallback,
        report.top_recommendation and report.top_recommendation.is_fallback,
        report.top_parlay and report.top_parlay.is_fallback,
        report.longshot_recommendation and report.longshot_recommendation.is_fallback,
    ])

    header_color = (
        DISCORD_COLOR_YELLOW
        if has_fallback
        else (
            DISCORD_COLOR_GREEN
            if (report.top_recommendation or report.match_of_the_day)
            else DISCORD_COLOR_GRAY
        )
    )

    if bankroll_snapshot:
        current_val = float(bankroll_snapshot.get("current_bankroll", 0.0))
        available_val = float(bankroll_snapshot.get("available_bankroll", current_val))
        pending_exp = float(bankroll_snapshot.get("pending_exposure", 0.0))
        pending_cnt = int(bankroll_snapshot.get("pending_count", 0))
        profit_val = float(bankroll_snapshot.get("total_profit", 0.0))
    else:
        current_val = float(report.current_bankroll if report.current_bankroll is not None else 0.0)
        available_val = current_val
        pending_exp = 0.0
        pending_cnt = 0
        profit_val = float(report.total_profit if report.total_profit is not None else 0.0)

    if pending_exp > 0:
        bankroll_line = (
            f"💼 **Solde dispo :** {available_val:.2f} € "
            f"({pending_exp:.2f} € en cours sur {pending_cnt} pari(s) • "
            f"Total : {current_val:.2f} € | Profit : {profit_val:+.2f} €)"
        )
    else:
        bankroll_line = f"💼 **Solde dispo :** {available_val:.2f} € ({profit_val:+.2f} €)"

    specs: List[Dict[str, Any]] = [
        {
            "embed": {
                "title": f"🎯 Winamax Value Agent — Rapport du {date_display}",
                "description": (
                    f"📊 **Marchés scannés :** {report.total_markets_analyzed} sur {report.total_matches_analyzed} rencontres\n"
                    f"✨ **Opportunités EV > 0 :** {report.positive_ev_count}\n"
                    f"{bankroll_line}\n"
                    f"📌 **Statut global :** {'🟡 *Présence d’options de secours*' if has_fallback else '🟢 *Sélections validées (EV > 0)*'}"
                ),
                "color": header_color,
            },
            "rec_id": None,
        }
    ]

    def _single_card(title_prefix: str, section_key: str, rec: Optional[BetRecommendation], empty_text: str) -> Dict[str, Any]:
        if rec is None:
            return {
                "embed": {
                    "title": f"{title_prefix} [AUCUN PARI JOUABLE]",
                    "description": f"{empty_text}\n💰 **Mise : 0.00 €**",
                    "color": DISCORD_COLOR_GRAY,
                },
                "rec_id": None,
            }
        status_tag = "[SECOURS]" if rec.is_fallback else "[VALIDÉ]"
        color = DISCORD_COLOR_YELLOW if rec.is_fallback else DISCORD_COLOR_GREEN
        table = _format_single_table(
            selection=rec.selection_label,
            odds=rec.winamax_odds,
            ev_pct=rec.ev_pct,
            prob_pct=rec.model_true_prob_pct,
        )
        lines = [f"**{rec.match_title}**", f"*{rec.competition} • {rec.bookmaker} — {rec.kickoff}*", table]
        if rec.is_fallback:
            lines.append(f"💰 **Mise conseillée : {rec.stake_eur:.2f} €** *(Option de secours)*")
        else:
            lines.append(f"💰 **Mise conseillée : {rec.stake_eur:.2f} €**")
        if rec.pitch_dynamic:
            lines.append(f"🏟️ *{rec.pitch_dynamic}*")
        return {
            "embed": {
                "title": f"{title_prefix} {status_tag}",
                "description": "\n".join(lines),
                "color": color,
            },
            "rec_id": rec_ids.get(section_key),
        }

    specs.append(
        _single_card(
            "MATCH DU JOUR",
            "motd",
            report.match_of_the_day,
            "Aucun pari jouable aujourd'hui (cotes < 1.05 ou calendrier vide).",
        )
    )
    specs.append(
        _single_card(
            "PARI SIMPLE",
            "single",
            report.top_recommendation,
            "Aucun pari simple éligible cette semaine.",
        )
    )

    if report.top_parlay is None:
        specs.append({
            "embed": {
                "title": "COMBINÉ [AUCUN COMBINÉ]",
                "description": "Nombre insuffisant de sélections pour un combiné.\n💰 **Mise : 0.00 €**",
                "color": DISCORD_COLOR_GRAY,
            },
            "rec_id": None,
        })
    else:
        p = report.top_parlay
        status_tag = "[SECOURS]" if p.is_fallback else "[VALIDÉ]"
        color = DISCORD_COLOR_YELLOW if p.is_fallback else DISCORD_COLOR_GREEN
        table = _format_parlay_table(
            legs=p.legs,
            total_odds=p.total_odds,
            ev_pct=p.combined_ev_pct,
            is_fallback=p.is_fallback,
            prob_pct=p.combined_prob_pct,
        )
        lines = [table, f"💰 **Mise conseillée : {p.recommended_stake:.2f} €**"]
        if p.cross_justification:
            lines.append(f"🏟️ *{p.cross_justification[:350]}*")
        specs.append({
            "embed": {
                "title": f"COMBINÉ {status_tag}",
                "description": "\n".join(lines),
                "color": color,
            },
            "rec_id": rec_ids.get("parlay"),
        })

    specs.append(
        _single_card(
            "COTE OSÉE",
            "longshot",
            report.longshot_recommendation,
            "Aucune cote comprise entre 4.00 et 10.00 disponible.",
        )
    )

    valid_secondary = [r for r in report.secondary_recommendations if not r.is_fallback and r.ev_pct > 0]
    if valid_secondary:
        table = _format_secondary_table(valid_secondary[:7])
        specs.append({
            "embed": {
                "title": "AUTRES OPPORTUNITÉS (EV > 0)",
                "description": f"{table}\n*Sélections secondaires à espérance mathématique positive.*",
                "color": DISCORD_COLOR_GREEN,
            },
            "rec_id": None,
        })

    specs[-1]["embed"]["footer"] = {
        "text": "Winamax Value Agent • Kelly Fractionnaire • Jouer comporte des risques"
    }
    return specs


def build_bankroll_embed(bankroll: Dict[str, Any], quota: Dict[str, Any]) -> discord.Embed:
    """Construit l'embed de synthèse bankroll + quota API."""
    profit = float(bankroll["total_profit"])
    current_val = float(bankroll["current_bankroll"])
    available_val = float(bankroll.get("available_bankroll", current_val))
    color = DISCORD_COLOR_GREEN if profit >= 0 else DISCORD_COLOR_RED
    embed = discord.Embed(title="💼 Bankroll & Performance", color=color)
    embed.add_field(name="Solde dispo (cash)", value=f"**{available_val:.2f} €**", inline=True)
    embed.add_field(
        name="En cours",
        value=f"{bankroll['pending_count']} pari(s) ({bankroll['pending_exposure']:.2f} €)",
        inline=True,
    )
    embed.add_field(name="Capital total", value=f"{current_val:.2f} €", inline=True)
    embed.add_field(name="Capital initial", value=f"{bankroll['initial_bankroll']:.2f} €", inline=True)
    embed.add_field(name="Profit net", value=f"**{profit:+.2f} €**", inline=True)
    embed.add_field(name="ROI", value=f"{bankroll['roi_pct']:+.2f}%", inline=True)
    embed.add_field(name="Winrate", value=f"{bankroll['win_rate_pct']:.1f}% ({bankroll['wins']}V / {bankroll['losses']}D / {bankroll['voids']}N)", inline=False)
    remaining = quota.get("remaining_requests")
    quota_txt = f"**{remaining}** req. restantes" if remaining is not None else "Non connu (aucun appel live)"
    if quota.get("last_fetched_at"):
        quota_txt += f"\n*(MAJ : {quota['last_fetched_at']})*"
    embed.add_field(name="Quota The Odds API", value=quota_txt, inline=False)
    embed.set_footer(text=f"Base SQLite • Dernière MAJ : {bankroll['updated_at']}")
    return embed


def build_bets_embed(title: str, bets: List[Dict[str, Any]], empty_message: str) -> discord.Embed:
    """Construit un embed listant des paris (en cours ou historique)."""
    if not bets:
        return discord.Embed(title=title, description=empty_message, color=DISCORD_COLOR_GRAY)

    lines: List[str] = []
    for b in bets:
        badge = STATUS_BADGES.get(b["status"], b["status"])
        stake = float(b["stake"])
        odds = float(b["odds"])
        if b["status"] == "pending":
            pot_win = round(stake * (odds - 1.0), 2)
            tail = f"gain pot. **+{pot_win:.2f} €**"
        elif b["status"] == "void":
            tail = "remboursé (**0.00 €**)"
        else:
            tail = f"net **{float(b['net_profit']):+.2f} €**"

        kickoff_info = f" • {b['kickoff'][:16].replace('T', ' ')}" if b.get("kickoff") else ""
        lines.append(
            f"**#{b['id']}** {badge} — {b['match_title']}\n"
            f"↳ `{b['selection_label']}` @ **{odds:.2f}** | Mise **{stake:.2f} €** | {tail}{kickoff_info}"
        )
        if b.get("settlement_note"):
            lines.append(f"   *{b['settlement_note']}*")

    description = "\n".join(lines)
    if len(description) > 3950:
        description = description[:3940] + "\n…"
    return discord.Embed(title=title, description=description, color=DISCORD_COLOR_BLUE)


def build_settlement_embed(bet: Dict[str, Any], bankroll: Dict[str, Any]) -> discord.Embed:
    """Construit l'embed d'annonce d'un pari réglé automatiquement ou manuellement."""
    status = bet["status"]
    if status == "win":
        title = f"🎉 Pari #{bet['id']} GAGNÉ !"
        color = DISCORD_COLOR_GREEN
    elif status == "loss":
        title = f"❌ Pari #{bet['id']} PERDU"
        color = DISCORD_COLOR_RED
    else:
        title = f"⚪ Pari #{bet['id']} ANNULÉ (remboursé)"
        color = DISCORD_COLOR_GRAY

    current_val = float(bankroll["current_bankroll"])
    available_val = float(bankroll.get("available_bankroll", current_val))
    pending_exp = float(bankroll.get("pending_exposure", 0.0))
    if pending_exp > 0:
        solde_line = (
            f"💼 Solde dispo : **{available_val:.2f} €** "
            f"({pending_exp:.2f} € encore en cours • Total : {current_val:.2f} € | profit : {bankroll['total_profit']:+.2f} €)"
        )
    else:
        solde_line = f"💼 Solde dispo : **{available_val:.2f} €** (profit : {bankroll['total_profit']:+.2f} €)"

    desc = (
        f"**{bet['match_title']}**\n"
        f"Sélection : `{bet['selection_label']}` @ **{float(bet['odds']):.2f}**\n"
        f"Mise : **{float(bet['stake']):.2f} €** | Résultat net : **{float(bet['net_profit']):+.2f} €**\n"
        f"{solde_line}"
    )
    if bet.get("settlement_note"):
        desc += f"\n*{bet['settlement_note']}*"
    return discord.Embed(title=title, description=desc, color=color)


# ---------------------------------------------------------------------------
# UI persistante Discord : Modal + DynamicItem Button
# ---------------------------------------------------------------------------

class ConfirmBetModal(discord.ui.Modal, title="Enregistrer le pari pris"):
    """Modal pré-rempli avec la mise Kelly et la cote Winamax avant insertion en SQLite."""

    def __init__(self, db: WinamaxDB, recommendation: Dict[str, Any]) -> None:
        super().__init__()
        self.db = db
        self.rec = recommendation

        self.stake_input = discord.ui.TextInput(
            label="Mise réelle (€)",
            default=f"{float(recommendation['recommended_stake']):.2f}",
            required=True,
            max_length=16,
        )
        self.odds_input = discord.ui.TextInput(
            label="Cote Winamax réelle",
            default=f"{float(recommendation['odds']):.2f}",
            required=True,
            max_length=16,
        )
        self.note_input = discord.ui.TextInput(
            label="Note optionnelle",
            placeholder="Ex: prise en live / cote boostée",
            required=False,
            max_length=150,
        )
        self.add_item(self.stake_input)
        self.add_item(self.odds_input)
        self.add_item(self.note_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            stake = _parse_float_input(self.stake_input.value, "Mise")
            odds = _parse_float_input(self.odds_input.value, "Cote")
            if stake <= 0:
                raise ValueError("La mise doit être strictement positive.")
            if odds < 1.0:
                raise ValueError("La cote doit être >= 1.00.")

            note = (self.note_input.value or "").strip()
            loop = asyncio.get_running_loop()
            bet = await loop.run_in_executor(
                None,
                lambda: self.db.record_bet(
                    match_title=self.rec["match_title"],
                    selection_label=self.rec["selection_label"],
                    stake=stake,
                    odds=odds,
                    bet_type=self.rec.get("section", "single"),
                    home_team=self.rec.get("home_team", ""),
                    away_team=self.rec.get("away_team", ""),
                    competition=self.rec.get("competition", ""),
                    kickoff=self.rec.get("kickoff", ""),
                    market_name=self.rec.get("market_name", ""),
                    selection_key=self.rec.get("selection_key", ""),
                    status="pending",
                    settlement_note=note,
                    legs_json=self.rec.get("legs_json"),
                    source="discord_button",
                ),
            )
            pot_win = round(stake * (odds - 1.0), 2)
            real_ev_pct = compute_real_ev_pct(self.rec.get("model_prob_pct"), odds)
            desc_lines = [
                f"**{bet['match_title']}**",
                f"Sélection : `{bet['selection_label']}` @ **{odds:.2f}**",
                f"Mise : **{stake:.2f} €** | Gain net potentiel : **+{pot_win:.2f} €**",
            ]
            color = DISCORD_COLOR_GREEN
            title = f"✅ Pari #{bet['id']} enregistré (en cours)"
            if real_ev_pct is not None:
                if real_ev_pct > 0:
                    desc_lines.append(f"EV réelle à **{odds:.2f}** : **{real_ev_pct:+.2f}%** *(reste positive)*")
                else:
                    color = DISCORD_COLOR_YELLOW
                    title = f"⚠️ Pari #{bet['id']} enregistré (EV négative à cette cote)"
                    desc_lines.append(
                        f"⚠️ **À cette cote réelle ({odds:.2f}), l'EV devient négative ({real_ev_pct:+.2f}%).**"
                    )
            embed = discord.Embed(
                title=title,
                description="\n".join(desc_lines),
                color=color,
            )
            if note:
                embed.set_footer(text=f"Note : {note}")
            await interaction.response.send_message(embed=embed)
        except Exception as e:
            await interaction.response.send_message(f"❌ Impossible d'enregistrer le pari : {e}", ephemeral=True)


class TakeBetButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"winamax:bet:(?P<rec_id>\d+)",
):
    """Bouton persistant [✅ Pari pris] survivant aux redémarrages du conteneur Docker."""

    def __init__(self, rec_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Pari pris",
                emoji="✅",
                style=discord.ButtonStyle.success,
                custom_id=f"winamax:bet:{rec_id}",
            )
        )
        self.rec_id = rec_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> "TakeBetButton":
        return cls(rec_id=int(match["rec_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = interaction.client
        if not isinstance(bot, WinamaxDiscordBot):
            await interaction.response.send_message("❌ Bot non initialisé.", ephemeral=True)
            return
        if not bot.is_allowed_channel(interaction.channel_id):
            await interaction.response.send_message("⛔ Salon non autorisé.", ephemeral=True)
            return

        loop = asyncio.get_running_loop()
        rec = await loop.run_in_executor(None, bot.db.get_recommendation, self.rec_id)
        if rec is None:
            await interaction.response.send_message(
                f"❌ Recommandation #{self.rec_id} introuvable en base.", ephemeral=True
            )
            return

        await interaction.response.send_modal(ConfirmBetModal(db=bot.db, recommendation=rec))


# ---------------------------------------------------------------------------
# Classe principale du Bot Discord
# ---------------------------------------------------------------------------

class WinamaxDiscordBot(commands.Bot):
    """Bot Discord 24/7 pour Winamax Value Agent."""

    def __init__(self, config: AgentConfig) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)

        self.config = config
        self.db = WinamaxDB(
            db_path=config.db_path,
            default_initial_bankroll=config.total_bankroll,
        )
        self.settlement_engine = SettlementEngine(
            db=self.db,
            football_data_api_key=config.football_data_api_key,
        )
        self.assistant = WinamaxAssistant(
            db=self.db,
            agent_factory=self.create_agent,
            api_key=config.gemini_api_key,
        )
        self.allowed_channel_ids: Set[int] = set(config.discord_channel_ids)
        if config.discord_channel_id:
            self.allowed_channel_ids.add(config.discord_channel_id)
        self.primary_channel_id: Optional[int] = (
            config.discord_channel_id
            if config.discord_channel_id
            else (next(iter(self.allowed_channel_ids)) if self.allowed_channel_ids else None)
        )
        self._analysis_lock = asyncio.Lock()
        self._register_commands()

    def create_agent(self) -> WinamaxBettingAgent:
        return WinamaxBettingAgent(config=self.config, db=self.db)

    def is_allowed_channel(self, channel_id: Optional[int]) -> bool:
        if channel_id is None:
            return False
        if not self.allowed_channel_ids:
            return False
        return channel_id in self.allowed_channel_ids

    async def setup_hook(self) -> None:
        self.add_dynamic_items(TakeBetButton)
        # Reconfigure les horaires de boucle selon la config (.env)
        digest_time = dt_time(
            hour=self.config.digest_hour,
            minute=self.config.digest_minute,
            tzinfo=PARIS_TZ,
        )
        self.daily_digest_task.change_interval(time=digest_time)
        self.auto_settlement_task.change_interval(hours=max(1, int(self.config.settlement_interval_hours)))

    async def on_ready(self) -> None:
        logger.info("Connecté en tant que %s (ID: %s)", self.user, self.user.id if self.user else "?")
        for guild in self.guilds:
            try:
                self.tree.copy_global_to(guild=guild)
                synced = await self.tree.sync(guild=guild)
                logger.info("Slash commands synchronisées sur '%s' : %d commande(s).", guild.name, len(synced))
            except Exception as e:
                logger.warning("Impossible de synchroniser les commandes sur '%s': %s", guild.name, e)

        if not self.daily_digest_task.is_running():
            self.daily_digest_task.start()
        if not self.auto_settlement_task.is_running():
            self.auto_settlement_task.start()

    async def publish_report(
        self,
        channel: discord.abc.Messageable,
        report: DailyReport,
        rec_ids: Dict[str, int],
    ) -> None:
        """Publie toutes les cartes d'un rapport avec leurs boutons persistants."""
        loop = asyncio.get_running_loop()
        bankroll_snap = await loop.run_in_executor(None, self.db.get_bankroll)
        specs = build_report_card_specs(report, rec_ids=rec_ids, bankroll_snapshot=bankroll_snap)
        for spec in specs:
            embed = discord.Embed.from_dict(spec["embed"])
            rec_id = spec.get("rec_id")
            if rec_id is not None:
                view = discord.ui.View(timeout=None)
                view.add_item(TakeBetButton(rec_id=int(rec_id)))
                await channel.send(embed=embed, view=view)
            else:
                await channel.send(embed=embed)

    async def run_and_save_analysis(self, force_refresh: bool = False) -> Tuple[DailyReport, Dict[str, int]]:
        """Exécute le pipeline quantitatif et persiste le rapport dans SQLite (non-bloquant)."""
        async with self._analysis_lock:
            loop = asyncio.get_running_loop()

            def _worker() -> Tuple[DailyReport, Dict[str, int]]:
                agent = self.create_agent()
                report = agent.run_daily_analysis(force_refresh=force_refresh)
                _, rec_ids = self.db.save_analysis_run(report)
                return report, rec_ids

            return await loop.run_in_executor(None, _worker)

    async def run_settlement_cycle(self, target_channel: Optional[discord.abc.Messageable] = None) -> Dict[str, Any]:
        """Exécute un cycle d'auto-règlement non-bloquant et notifie les résultats."""
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, self.settlement_engine.settle_pending_bets)

        if target_channel is not None and (result.settled_bets or result.unresolved_overdue):
            bankroll = await loop.run_in_executor(None, self.db.get_bankroll)
            for bet in result.settled_bets:
                await target_channel.send(embed=build_settlement_embed(bet, bankroll))
            for bet in result.unresolved_overdue:
                embed = discord.Embed(
                    title=f"⚠️ Pari #{bet['id']} à régler manuellement (> 24h)",
                    description=(
                        f"**{bet['match_title']}** — `{bet['selection_label']}` @ **{float(bet['odds']):.2f}** "
                        f"(mise **{float(bet['stake']):.2f} €**)\n"
                        f"Score final introuvable ou marché non résoluble automatiquement.\n"
                        f"Utilise `/resultat bet_id:{bet['id']} statut:win|loss|void`."
                    ),
                    color=DISCORD_COLOR_YELLOW,
                )
                await target_channel.send(embed=embed)

        return {
            "checked": result.checked_count,
            "settled": len(result.settled_bets),
            "overdue": len(result.unresolved_overdue),
        }

    # ------------------------------------------------------------------
    # Tâches planifiées 24/7
    # ------------------------------------------------------------------

    @tasks.loop(time=dt_time(hour=10, minute=0, tzinfo=PARIS_TZ))
    async def daily_digest_task(self) -> None:
        if not self.primary_channel_id:
            return
        channel = self.get_channel(self.primary_channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(self.primary_channel_id)
            except Exception as e:
                logger.warning("Impossible d'accéder au salon principal %s : %s", self.primary_channel_id, e)
                return

        logger.info("Lancement du digest quotidien automatique...")
        try:
            report, rec_ids = await self.run_and_save_analysis(force_refresh=False)
            await self.publish_report(channel, report, rec_ids)
        except Exception as e:
            logger.error("Erreur lors du digest quotidien : %s", e, exc_info=True)
            await channel.send(f"⚠️ Erreur lors du digest quotidien : `{e}`")

    @daily_digest_task.before_loop
    async def _before_digest(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(hours=2)
    async def auto_settlement_task(self) -> None:
        if not self.primary_channel_id:
            return
        channel = self.get_channel(self.primary_channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(self.primary_channel_id)
            except Exception as e:
                logger.warning("Impossible d'accéder au salon principal pour auto-règlement : %s", e)
                return
        try:
            summary = await self.run_settlement_cycle(target_channel=channel)
            if summary["checked"] > 0:
                logger.info(
                    "Auto-règlement terminé : %d vérifié(s), %d réglé(s), %d en retard.",
                    summary["checked"],
                    summary["settled"],
                    summary["overdue"],
                )
        except Exception as e:
            logger.error("Erreur auto_settlement_task : %s", e, exc_info=True)

    @auto_settlement_task.before_loop
    async def _before_settlement(self) -> None:
        await self.wait_until_ready()

    # ------------------------------------------------------------------
    # Messages libres (chat Gemini)
    # ------------------------------------------------------------------

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if not self.is_allowed_channel(message.channel.id):
            return
        content = (message.content or "").strip()
        if not content:
            return

        loop = asyncio.get_running_loop()
        async with message.channel.typing():
            reply = await loop.run_in_executor(
                None, self.assistant.chat, message.channel.id, content
            )

        for chunk in split_discord_message(reply.text):
            await message.channel.send(chunk)

        if reply.generated_report is not None and reply.rec_ids is not None:
            await self.publish_report(message.channel, reply.generated_report, reply.rec_ids)

    # ------------------------------------------------------------------
    # Slash Commands
    # ------------------------------------------------------------------

    def _register_commands(self) -> None:
        @self.tree.command(name="analyse", description="Lance une analyse Winamax complète (cache 2h par défaut).")
        @app_commands.describe(force="Forcer le rafraîchissement des cotes (consomme le quota The Odds API)")
        async def cmd_analyse(interaction: discord.Interaction, force: bool = False) -> None:
            if not self.is_allowed_channel(interaction.channel_id):
                await interaction.response.send_message("⛔ Commande réservée au salon dédié.", ephemeral=True)
                return
            await interaction.response.defer(thinking=True)
            try:
                report, rec_ids = await self.run_and_save_analysis(force_refresh=force)
                await interaction.followup.send(
                    f"✅ Analyse terminée ({report.total_matches_analyzed} matchs, {report.positive_ev_count} EV > 0)."
                )
                await self.publish_report(interaction.channel, report, rec_ids)
            except Exception as e:
                logger.error("Erreur /analyse: %s", e, exc_info=True)
                await interaction.followup.send(f"❌ Erreur pendant l'analyse : `{e}`")

        @self.tree.command(name="bankroll", description="Affiche l'état de la bankroll, ROI, winrate et quota API.")
        async def cmd_bankroll(interaction: discord.Interaction) -> None:
            if not self.is_allowed_channel(interaction.channel_id):
                await interaction.response.send_message("⛔ Commande réservée au salon dédié.", ephemeral=True)
                return
            loop = asyncio.get_running_loop()
            bankroll = await loop.run_in_executor(None, self.db.get_bankroll)
            quota = await loop.run_in_executor(None, self.db.get_odds_quota_info)
            await interaction.response.send_message(embed=build_bankroll_embed(bankroll, quota))

        @self.tree.command(name="paris", description="Liste les paris actuellement en cours (pending).")
        async def cmd_paris(interaction: discord.Interaction) -> None:
            if not self.is_allowed_channel(interaction.channel_id):
                await interaction.response.send_message("⛔ Commande réservée au salon dédié.", ephemeral=True)
                return
            loop = asyncio.get_running_loop()
            pending = await loop.run_in_executor(None, self.db.list_pending_bets)
            embed = build_bets_embed("⏳ Paris en cours", pending, "Aucun pari en cours actuellement.")
            await interaction.response.send_message(embed=embed)

        @self.tree.command(name="historique", description="Affiche les derniers paris enregistrés.")
        @app_commands.describe(limite="Nombre de paris à afficher (1 à 25)")
        async def cmd_historique(interaction: discord.Interaction, limite: int = 10) -> None:
            if not self.is_allowed_channel(interaction.channel_id):
                await interaction.response.send_message("⛔ Commande réservée au salon dédié.", ephemeral=True)
                return
            safe_limit = max(1, min(25, limite))
            loop = asyncio.get_running_loop()
            bets = await loop.run_in_executor(None, lambda: self.db.list_bets(limit=safe_limit))
            embed = build_bets_embed(f"📜 Historique ({len(bets)} derniers)", bets, "Aucun pari enregistré.")
            await interaction.response.send_message(embed=embed)

        @self.tree.command(name="parier", description="Enregistre manuellement un pari libre (en cours).")
        @app_commands.describe(
            match="Ex: PSG vs Nice",
            selection="Ex: Victoire PSG (1) ou +2.5 buts",
            mise="Mise en euros",
            cote="Cote Winamax",
        )
        async def cmd_parier(
            interaction: discord.Interaction,
            match: str,
            selection: str,
            mise: float,
            cote: float,
        ) -> None:
            if not self.is_allowed_channel(interaction.channel_id):
                await interaction.response.send_message("⛔ Commande réservée au salon dédié.", ephemeral=True)
                return
            home_team = ""
            away_team = ""
            if " vs " in match:
                parts = match.split(" vs ", 1)
                home_team, away_team = parts[0].strip(), parts[1].strip()
            try:
                loop = asyncio.get_running_loop()
                bet = await loop.run_in_executor(
                    None,
                    lambda: self.db.record_bet(
                        match_title=match,
                        selection_label=selection,
                        stake=mise,
                        odds=cote,
                        home_team=home_team,
                        away_team=away_team,
                        status="pending",
                        source="slash_parier",
                    ),
                )
                pot_win = round(float(bet["stake"]) * (float(bet["odds"]) - 1.0), 2)
                embed = discord.Embed(
                    title=f"✅ Pari #{bet['id']} enregistré",
                    description=(
                        f"**{bet['match_title']}** — `{bet['selection_label']}` @ **{float(bet['odds']):.2f}**\n"
                        f"Mise : **{float(bet['stake']):.2f} €** | Gain net potentiel : **+{pot_win:.2f} €**"
                    ),
                    color=DISCORD_COLOR_GREEN,
                )
                await interaction.response.send_message(embed=embed)
            except Exception as e:
                await interaction.response.send_message(f"❌ Erreur : {e}", ephemeral=True)

        @self.tree.command(name="resultat", description="Règle manuellement un pari en cours (win/loss/void).")
        @app_commands.describe(bet_id="ID du pari", statut="Résultat", note="Note optionnelle (score)")
        async def cmd_resultat(
            interaction: discord.Interaction,
            bet_id: int,
            statut: Literal["win", "loss", "void"],
            note: str = "",
        ) -> None:
            if not self.is_allowed_channel(interaction.channel_id):
                await interaction.response.send_message("⛔ Commande réservée au salon dédié.", ephemeral=True)
                return
            try:
                loop = asyncio.get_running_loop()
                bet = await loop.run_in_executor(
                    None, lambda: self.db.settle_bet(bet_id, statut, note=note or "Réglé manuellement")
                )
                bankroll = await loop.run_in_executor(None, self.db.get_bankroll)
                await interaction.response.send_message(embed=build_settlement_embed(bet, bankroll))
            except Exception as e:
                await interaction.response.send_message(f"❌ Erreur : {e}", ephemeral=True)

        @self.tree.command(name="reglement", description="Force une vérification immédiate des scores finaux.")
        async def cmd_reglement(interaction: discord.Interaction) -> None:
            if not self.is_allowed_channel(interaction.channel_id):
                await interaction.response.send_message("⛔ Commande réservée au salon dédié.", ephemeral=True)
                return
            await interaction.response.defer(thinking=True)
            try:
                summary = await self.run_settlement_cycle(target_channel=interaction.channel)
                await interaction.followup.send(
                    f"🔎 Vérification terminée : **{summary['checked']}** pari(s) en cours, "
                    f"**{summary['settled']}** réglé(s), **{summary['overdue']}** signalé(s) pour règlement manuel."
                )
            except Exception as e:
                logger.error("Erreur /reglement: %s", e, exc_info=True)
                await interaction.followup.send(f"❌ Erreur pendant la vérification : `{e}`")


def main() -> None:
    config = AgentConfig.from_env()
    if not config.discord_token or "your_" in config.discord_token:
        logger.error("DISCORD_TOKEN manquant ou invalide dans l'environnement (.env).")
        sys.exit(1)
    if not config.discord_channel_id and not config.discord_channel_ids:
        logger.error("DISCORD_CHANNEL_ID (ou DISCORD_CHANNEL_IDS) manquant dans l'environnement (.env).")
        sys.exit(1)

    bot = WinamaxDiscordBot(config=config)
    bot.run(config.discord_token)


if __name__ == "__main__":
    main()
