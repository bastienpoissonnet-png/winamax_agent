"""Kelly Criterion and proportional bankroll sizing module.

Dimensionnement 100 % proportionnel à la bankroll disponible (finit les paliers fixes en euros
calibrés pour 500 € qui forçaient 10 € sur une cagnotte de 50 €) :
- Paris simples (Sweet Spot [1.50, 3.00]) :
    * Demi-Kelly (50 %), plafonné à max_bankroll_pct (12 % par défaut -> 6.00 € sur 50 €)
    * Plancher min_stake (1.00 €) si EV > 0 et bankroll/plafond suffisants
- Combinés intelligents ([1.80, 4.00]) :
    * Kelly combiné (35 %), plafonné à max_bankroll_pct (10 % par défaut -> 5.00 € sur 50 €)
- Cote Osée ([4.00, 10.00]) :
    * Micro-Kelly (15 %), plafonné à max_bankroll_pct (5 % par défaut -> 2.50 € sur 50 €)
- Mode survie (capital total < 15.00 € par défaut) :
    * Plafond réduit à 2.00 € max par pari simple/combiné et 1.00 € max sur Cote Osée.
"""

from __future__ import annotations
from dataclasses import dataclass
from typing import Optional


@dataclass
class KellyResult:
    """Detailed staking calculation result."""
    full_kelly_fraction: float
    fractional_kelly: float
    raw_stake_eur: float
    final_stake_eur: float
    is_capped: bool
    is_floored: bool
    is_rejected: bool
    reason: str


def calculate_kelly_stake(
    true_prob: float,
    odds: float,
    bankroll: float = 500.0,
    kelly_multiplier: float = 0.50,       # Demi-Kelly (50%)
    min_odds: float = 1.50,               # Plancher de cote (Sweet Spot 1.50)
    max_odds: float = 3.00,               # Plafond de cote (Sweet Spot 3.00)
    min_prob_threshold: float = 0.40,     # Probabilité minimale requise
    min_prob_low_odds: float = 0.60,      # Probabilité requise pour cotes < 1.70
    max_bankroll_pct: float = 0.12,       # Plafond proportionnel (12 % de bankroll)
    min_stake: float = 1.0,               # Plancher absolu
    max_stake_eur: Optional[float] = 20.0,  # Plafond absolu en euros
    survival_mode: bool = False,
    survival_max_stake_eur: float = 2.0,
) -> KellyResult:
    """Calculates proportional Fractional Kelly stake for single bets in [min_odds, max_odds]."""
    if odds <= 1.0 or true_prob <= 0.0 or bankroll <= 0.0:
        return KellyResult(
            full_kelly_fraction=0.0,
            fractional_kelly=0.0,
            raw_stake_eur=0.0,
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason="Paramètres invalides ou probabilité nulle",
        )

    if odds < min_odds:
        return KellyResult(
            full_kelly_fraction=0.0,
            fractional_kelly=0.0,
            raw_stake_eur=0.0,
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason=f"Cote trop basse ({odds:.2f} < {min_odds:.2f}). Marge bookmaker trop forte.",
        )

    if odds > max_odds:
        return KellyResult(
            full_kelly_fraction=0.0,
            fractional_kelly=0.0,
            raw_stake_eur=0.0,
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason=f"Cote hors plage ({odds:.2f} > {max_odds:.2f}). Rejet des cotes trop incertaines.",
        )

    if true_prob < min_prob_threshold:
        return KellyResult(
            full_kelly_fraction=0.0,
            fractional_kelly=0.0,
            raw_stake_eur=0.0,
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason=f"Probabilité trop faible ({true_prob*100:.1f}% < {min_prob_threshold*100:.0f}%).",
        )

    if odds < 1.70 and true_prob < min_prob_low_odds:
        return KellyResult(
            full_kelly_fraction=0.0,
            fractional_kelly=0.0,
            raw_stake_eur=0.0,
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason=f"Probabilité insuffisante pour cote < 1.70 ({true_prob*100:.1f}% < {min_prob_low_odds*100:.0f}%).",
        )

    b = odds - 1.0
    ev = (true_prob * odds) - 1.0

    if ev <= 0.0:
        return KellyResult(
            full_kelly_fraction=0.0,
            fractional_kelly=0.0,
            raw_stake_eur=0.0,
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason=f"EV non positive ({ev*100:.2f}% <= 0). Aucun avantage mathématique.",
        )

    full_kelly = ev / b
    fractional_kelly = max(0.0, full_kelly * kelly_multiplier)
    raw_stake = fractional_kelly * bankroll

    # Plafond proportionnel (plus strict en mode survie et borné par max_stake_eur)
    cap = bankroll * max_bankroll_pct
    if max_stake_eur is not None:
        cap = min(cap, max_stake_eur)
    if survival_mode:
        cap = min(cap, survival_max_stake_eur)
    cap = round(min(cap, bankroll), 2)

    if bankroll < min_stake or cap < min_stake:
        return KellyResult(
            full_kelly_fraction=round(full_kelly, 4),
            fractional_kelly=round(fractional_kelly, 4),
            raw_stake_eur=round(raw_stake, 2),
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason=(
                f"Capital disponible/plafond insuffisant ({cap:.2f} € < plancher {min_stake:.2f} €)."
            ),
        )

    is_capped = False
    is_floored = False
    stake = raw_stake
    if stake > cap:
        stake = cap
        is_capped = True
    elif stake < min_stake:
        stake = min_stake
        is_floored = True

    stake = round(stake, 2)
    mode_txt = " [MODE SURVIE]" if survival_mode else ""
    reason = (
        f"Kelly {kelly_multiplier*100:.0f}% proportionnel{mode_txt} : "
        f"{raw_stake:.2f} € brut (plafond {max_bankroll_pct*100:.0f}% = {cap:.2f} €)."
    )

    return KellyResult(
        full_kelly_fraction=round(full_kelly, 4),
        fractional_kelly=round(fractional_kelly, 4),
        raw_stake_eur=round(raw_stake, 2),
        final_stake_eur=stake,
        is_capped=is_capped,
        is_floored=is_floored,
        is_rejected=False,
        reason=reason,
    )


def calculate_parlay_kelly_stake(
    parlay_true_prob: float,
    parlay_odds: float,
    bankroll: float = 500.0,
    kelly_multiplier: float = 0.35,       # Kelly fractionnaire prudent pour combiné
    min_odds: float = 1.80,
    max_odds: float = 4.00,
    max_stake: float = 15.0,              # Plafond absolu combiné
    min_stake: float = 1.0,
    max_bankroll_pct: float = 0.10,       # Plafond proportionnel (10 % de bankroll)
    survival_mode: bool = False,
    survival_max_stake_eur: float = 2.0,
) -> KellyResult:
    """Calculates proportional Fractional Kelly stake for intelligent parlays (2-3 legs)."""
    if parlay_odds <= 1.0 or parlay_true_prob <= 0.0 or bankroll <= 0.0:
        return KellyResult(
            full_kelly_fraction=0.0,
            fractional_kelly=0.0,
            raw_stake_eur=0.0,
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason="Paramètres combinés invalides",
        )

    if parlay_odds < min_odds or parlay_odds > max_odds:
        return KellyResult(
            full_kelly_fraction=0.0,
            fractional_kelly=0.0,
            raw_stake_eur=0.0,
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason=f"Cote combinée ({parlay_odds:.2f}) hors de la cible [{min_odds:.2f}, {max_odds:.2f}].",
        )

    b = parlay_odds - 1.0
    ev = (parlay_true_prob * parlay_odds) - 1.0

    if ev <= 0.0:
        return KellyResult(
            full_kelly_fraction=0.0,
            fractional_kelly=0.0,
            raw_stake_eur=0.0,
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason=f"EV combinée non positive ({ev*100:.2f}% <= 0). Aucun avantage mathématique.",
        )

    full_kelly = ev / b
    fractional_kelly = max(0.0, full_kelly * kelly_multiplier)
    raw_stake = fractional_kelly * bankroll

    cap = min(max_stake, bankroll * max_bankroll_pct)
    if survival_mode:
        cap = min(cap, survival_max_stake_eur)
    cap = round(min(cap, bankroll), 2)

    if bankroll < min_stake or cap < min_stake:
        return KellyResult(
            full_kelly_fraction=round(full_kelly, 4),
            fractional_kelly=round(fractional_kelly, 4),
            raw_stake_eur=round(raw_stake, 2),
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason=f"Plafond combiné insuffisant ({cap:.2f} € < plancher {min_stake:.2f} €).",
        )

    is_capped = False
    is_floored = False
    stake = raw_stake
    if stake > cap:
        stake = cap
        is_capped = True
    elif stake < min_stake:
        stake = min_stake
        is_floored = True

    stake = round(stake, 2)
    mode_txt = " [MODE SURVIE]" if survival_mode else ""
    reason = (
        f"Combiné à valeur (EV: {ev*100:+.2f}%, cote {parlay_odds:.2f}){mode_txt} : "
        f"Kelly {kelly_multiplier*100:.0f}%, plafonné à {cap:.2f} € ({max_bankroll_pct*100:.0f}%)."
    )

    return KellyResult(
        full_kelly_fraction=round(full_kelly, 4),
        fractional_kelly=round(fractional_kelly, 4),
        raw_stake_eur=round(raw_stake, 2),
        final_stake_eur=stake,
        is_capped=is_capped,
        is_floored=is_floored,
        is_rejected=False,
        reason=reason,
    )


def calculate_micro_kelly_stake(
    true_prob: float,
    odds: float,
    bankroll: float = 500.0,
    kelly_multiplier: float = 0.15,       # Micro-Kelly (15%) pour amortir la variance élevée
    min_odds: float = 4.00,               # Seuil de cote osée (>= 4.00)
    max_odds: float = 10.00,              # Plafond strict de cote osée (10.00 max)
    max_stake: float = 5.00,              # Plafond absolu pour fun bet
    min_stake: float = 1.00,              # Plancher de 1.00 € si EV > 0
    max_bankroll_pct: float = 0.05,       # Plafond proportionnel (5 % de bankroll)
    survival_mode: bool = False,
    survival_max_stake_eur: float = 1.0,
) -> KellyResult:
    """Calculates proportional Micro-Kelly stake for high-odds fun bets (4.00 <= odds <= 10.00)."""
    if odds <= 1.0 or true_prob <= 0.0 or bankroll <= 0.0:
        return KellyResult(
            full_kelly_fraction=0.0,
            fractional_kelly=0.0,
            raw_stake_eur=0.0,
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason="Paramètres invalides",
        )

    if odds < min_odds:
        return KellyResult(
            full_kelly_fraction=0.0,
            fractional_kelly=0.0,
            raw_stake_eur=0.0,
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason=f"Cote inférieure au seuil de Cote Osée ({odds:.2f} < {min_odds:.2f}).",
        )

    if odds > max_odds:
        return KellyResult(
            full_kelly_fraction=0.0,
            fractional_kelly=0.0,
            raw_stake_eur=0.0,
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason=f"Cote trop extrême ({odds:.2f} > {max_odds:.2f}). Risque démesuré rejeté.",
        )

    b = odds - 1.0
    ev = (true_prob * odds) - 1.0

    if ev <= 0.0:
        return KellyResult(
            full_kelly_fraction=0.0,
            fractional_kelly=0.0,
            raw_stake_eur=0.0,
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason=f"EV non positive ({ev*100:.2f}% <= 0). Aucun avantage mathématique sur cette cote élevée.",
        )

    full_kelly = ev / b
    fractional_kelly = max(0.0, full_kelly * kelly_multiplier)
    raw_stake = fractional_kelly * bankroll

    cap = min(max_stake, bankroll * max_bankroll_pct)
    if survival_mode:
        cap = min(cap, survival_max_stake_eur)
    cap = round(min(cap, bankroll), 2)

    if bankroll < min_stake or cap < min_stake:
        return KellyResult(
            full_kelly_fraction=round(full_kelly, 4),
            fractional_kelly=round(fractional_kelly, 4),
            raw_stake_eur=round(raw_stake, 2),
            final_stake_eur=0.0,
            is_capped=False,
            is_floored=False,
            is_rejected=True,
            reason=f"Plafond Cote Osée insuffisant ({cap:.2f} € < plancher {min_stake:.2f} €).",
        )

    is_capped = False
    is_floored = False
    stake = raw_stake
    if stake > cap:
        stake = cap
        is_capped = True
    elif stake < min_stake:
        stake = min_stake
        is_floored = True

    stake = round(stake, 2)
    mode_txt = " [MODE SURVIE]" if survival_mode else ""
    reason = (
        f"Cote Osée à valeur (EV: {ev*100:+.2f}%, cote {odds:.2f}){mode_txt} : "
        f"Micro-Kelly {kelly_multiplier*100:.0f}%, plafonné à {cap:.2f} € ({max_bankroll_pct*100:.0f}%)."
    )

    return KellyResult(
        full_kelly_fraction=round(full_kelly, 4),
        fractional_kelly=round(fractional_kelly, 4),
        raw_stake_eur=round(raw_stake, 2),
        final_stake_eur=stake,
        is_capped=is_capped,
        is_floored=is_floored,
        is_rejected=False,
        reason=reason,
    )


def calculate_fallback_stake(
    fallback_amount: float = 1.00,
    max_fallback: float = 2.00,
    reason_prefix: str = "Choix de secours",
) -> KellyResult:
    """Calculates symbolic minimal stake for fallback recommendations (capped at 1.00 € to 2.00 € max).

    Used when no selection meets strict value betting criteria (EV > 0) to avoid capital exposure.
    """
    stake = min(max_fallback, max(1.00, fallback_amount))
    stake = round(stake, 2)
    reason = (
        f"Mise symbolique de secours ({stake:.2f} €) : {reason_prefix}. "
        "Risque et exposition limités au strict minimum pour préserver le capital."
    )
    return KellyResult(
        full_kelly_fraction=0.0,
        fractional_kelly=0.0,
        raw_stake_eur=stake,
        final_stake_eur=stake,
        is_capped=True,
        is_floored=True,
        is_rejected=False,
        reason=reason,
    )
