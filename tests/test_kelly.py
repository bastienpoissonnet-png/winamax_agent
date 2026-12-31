"""Unit tests for proportional Fractional Kelly staking calculations, bounds, and survival mode."""

import unittest
from winamax_agent.staking.kelly import (
    calculate_fallback_stake,
    calculate_kelly_stake,
    calculate_micro_kelly_stake,
    calculate_parlay_kelly_stake,
)


class TestKellyStaking(unittest.TestCase):

    def test_ev_negative_or_zero_returns_zero_stake(self):
        res = calculate_kelly_stake(true_prob=0.50, odds=1.80, bankroll=500.0, kelly_multiplier=0.50)
        self.assertEqual(res.final_stake_eur, 0.0)
        self.assertTrue(res.is_rejected)

    def test_rejection_of_odds_out_of_bounds(self):
        res_21 = calculate_kelly_stake(true_prob=0.60, odds=21.00, bankroll=500.0)
        self.assertEqual(res_21.final_stake_eur, 0.0)
        self.assertTrue(res_21.is_rejected)

        res_7 = calculate_kelly_stake(true_prob=0.60, odds=7.70, bankroll=500.0)
        self.assertEqual(res_7.final_stake_eur, 0.0)
        self.assertTrue(res_7.is_rejected)

        res_low = calculate_kelly_stake(true_prob=0.85, odds=1.35, bankroll=500.0)
        self.assertEqual(res_low.final_stake_eur, 0.0)
        self.assertTrue(res_low.is_rejected)

    def test_rejection_of_low_probability(self):
        res = calculate_kelly_stake(true_prob=0.35, odds=2.20, bankroll=500.0)
        self.assertEqual(res.final_stake_eur, 0.0)
        self.assertTrue(res.is_rejected)

        res_low_odds = calculate_kelly_stake(true_prob=0.55, odds=1.55, bankroll=500.0)
        self.assertEqual(res_low_odds.final_stake_eur, 0.0)
        self.assertTrue(res_low_odds.is_rejected)

    def test_proportional_kelly_on_50_eur_bankroll(self):
        # Man City @ 1.64, EV=+6.14% -> true_prob = 1.0614 / 1.64 = 0.6472
        # Half-Kelly = 0.5 * (0.0614 / 0.64) = 0.04797 -> ~2.40 € on 50 € (NO MORE 10 € floor!)
        res = calculate_kelly_stake(
            true_prob=1.0614 / 1.64,
            odds=1.64,
            bankroll=50.0,
            kelly_multiplier=0.50,
            max_bankroll_pct=0.12,
        )
        self.assertFalse(res.is_rejected)
        self.assertAlmostEqual(res.final_stake_eur, 2.40, delta=0.15)
        self.assertLessEqual(res.final_stake_eur, 6.00)

    def test_proportional_cap_12pct_on_50_and_max_20_on_500(self):
        # Huge edge on 50 € -> capped at 12% = 6.00 €
        res_50 = calculate_kelly_stake(
            true_prob=0.75,
            odds=1.65,
            bankroll=50.0,
            kelly_multiplier=0.50,
            max_bankroll_pct=0.12,
        )
        self.assertFalse(res_50.is_rejected)
        self.assertEqual(res_50.final_stake_eur, 6.00)
        self.assertTrue(res_50.is_capped)

        # On 500 € -> capped at max_stake_eur = 20.00 €
        res_500 = calculate_kelly_stake(
            true_prob=0.75,
            odds=1.65,
            bankroll=500.0,
            kelly_multiplier=0.50,
            max_bankroll_pct=0.12,
            max_stake_eur=20.0,
        )
        self.assertFalse(res_500.is_rejected)
        self.assertEqual(res_500.final_stake_eur, 20.00)
        self.assertTrue(res_500.is_capped)

    def test_survival_mode_and_insufficient_capital(self):
        # Capital 12 € (< 15 € survival mode): max 2.00 € on single, 1.00 € on longshot
        res_surv = calculate_kelly_stake(
            true_prob=0.75,
            odds=1.80,
            bankroll=12.0,
            survival_mode=True,
        )
        self.assertFalse(res_surv.is_rejected)
        self.assertLessEqual(res_surv.final_stake_eur, 2.00)

        # Bankroll 5 € with 12% cap = 0.60 € < 1.00 € min_stake -> rejected
        res_tiny = calculate_kelly_stake(
            true_prob=0.75,
            odds=1.80,
            bankroll=5.0,
            max_bankroll_pct=0.12,
            min_stake=1.0,
        )
        self.assertTrue(res_tiny.is_rejected)
        self.assertEqual(res_tiny.final_stake_eur, 0.0)

        # Longshot in survival mode capped at 1.00 €
        res_ls = calculate_micro_kelly_stake(
            true_prob=0.35,
            odds=5.00,
            bankroll=12.0,
            max_bankroll_pct=0.10,
            survival_mode=True,
        )
        self.assertFalse(res_ls.is_rejected)
        self.assertEqual(res_ls.final_stake_eur, 1.00)

    def test_parlay_kelly_staking(self):
        # 50 € * 10% = 5.00 € cap
        res_50 = calculate_parlay_kelly_stake(
            parlay_true_prob=0.52,
            parlay_odds=2.40,
            bankroll=50.0,
            max_stake=15.0,
            max_bankroll_pct=0.10,
        )
        self.assertFalse(res_50.is_rejected)
        self.assertGreaterEqual(res_50.final_stake_eur, 1.0)
        self.assertLessEqual(res_50.final_stake_eur, 5.0)

        res_500 = calculate_parlay_kelly_stake(
            parlay_true_prob=0.52,
            parlay_odds=2.40,
            bankroll=500.0,
            max_stake=15.0,
            max_bankroll_pct=0.10,
        )
        self.assertFalse(res_500.is_rejected)
        self.assertLessEqual(res_500.final_stake_eur, 15.0)

        res_high = calculate_parlay_kelly_stake(parlay_true_prob=0.30, parlay_odds=4.50, bankroll=500.0)
        self.assertTrue(res_high.is_rejected)
        self.assertEqual(res_high.final_stake_eur, 0.0)

    def test_micro_kelly_staking(self):
        # Raw Micro-Kelly (15%) on 50 € at prob=0.35, odds=4.60 -> 1.27 € (<= 5% cap of 2.50 €)
        res_50 = calculate_micro_kelly_stake(
            true_prob=0.35,
            odds=4.60,
            bankroll=50.0,
            kelly_multiplier=0.15,
            max_stake=5.00,
            max_bankroll_pct=0.05,
        )
        self.assertFalse(res_50.is_rejected)
        self.assertAlmostEqual(res_50.final_stake_eur, 1.27, delta=0.05)

        # Very strong EV hits the 5% cap = 2.50 €
        res_50_cap = calculate_micro_kelly_stake(
            true_prob=0.55,
            odds=4.60,
            bankroll=50.0,
            kelly_multiplier=0.15,
            max_stake=5.00,
            max_bankroll_pct=0.05,
        )
        self.assertFalse(res_50_cap.is_rejected)
        self.assertEqual(res_50_cap.final_stake_eur, 2.50)

        res_low = calculate_micro_kelly_stake(true_prob=0.35, odds=3.20, bankroll=500.0)
        self.assertTrue(res_low.is_rejected)

        res_extreme = calculate_micro_kelly_stake(true_prob=0.10, odds=13.50, bankroll=500.0)
        self.assertTrue(res_extreme.is_rejected)

    def test_fallback_staking(self):
        res = calculate_fallback_stake(fallback_amount=1.00, max_fallback=2.00, reason_prefix="Secours test")
        self.assertFalse(res.is_rejected)
        self.assertEqual(res.final_stake_eur, 1.00)
        self.assertTrue(res.is_capped)
        self.assertIn("Mise symbolique de secours", res.reason)

        res_capped = calculate_fallback_stake(fallback_amount=5.00, max_fallback=2.00)
        self.assertEqual(res_capped.final_stake_eur, 2.00)


if __name__ == "__main__":
    unittest.main()
