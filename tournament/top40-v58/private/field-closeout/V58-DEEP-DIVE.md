
=== team-01 r3 [trend] gates=FAIL stresses=SKIP isScore=-0.86 id=07634f0c95b3
book Sh 1.11 (dev 1.12) vs ctrl Sh -0.11
ablation pooled +7.865e-05/d (+2.87%/yr) CI [-4.405e-04, +5.858e-04] folds 50% -> evidence against
vol-matched signal_test: verdict=inconclusive ann_excess=+10.59%/yr down_ex=+7.01%/yr lb=-0.00014624002891992148

=== team-02 r2 [neutral_relative_value] gates=FAIL stresses=SKIP isScore=-1.99 id=8d25f51a3efc
book Sh 0.80 (dev -0.64) vs ctrl Sh -0.05
ablation pooled +1.182e-04/d (+4.31%/yr) CI [-3.768e-04, +6.271e-04] folds 60% -> evidence against
vol-matched signal_test: verdict=inconclusive ann_excess=+6.81%/yr down_ex=+7.06%/yr lb=-0.00021890794106930065

=== team-03 r2 [carry] gates=FAIL stresses=SKIP isScore=-3.99 id=d381d18d454e
book Sh 1.65 (dev 0.52) vs ctrl Sh 0.13
ablation pooled +6.262e-04/d (+22.86%/yr) CI [-4.042e-05, +1.351e-03] folds 75% -> inconclusive
vol-matched signal_test: verdict=inconclusive ann_excess=+15.37%/yr down_ex=+15.91%/yr lb=-5.140537323624413e-05

=== team-04 r3 [regime_gated_mean_reversion] gates=FAIL stresses=SKIP isScore=-7.42 id=8d9d6d4afec8
book Sh 1.13 (dev 0.40) vs ctrl Sh 0.18
ablation pooled +4.795e-04/d (+17.50%/yr) CI [-7.114e-05, +1.173e-03] folds 50% -> evidence against
vol-matched signal_test: verdict=inconclusive ann_excess=+6.76%/yr down_ex=+7.57%/yr lb=-0.00010555826694228396

=== team-05 r3 [convex_vol_breakout] gates=FAIL stresses=SKIP isScore=-4.76 id=e315e7a0eb64
book Sh 1.06 (dev -1.15) vs ctrl Sh 0.21
ablation pooled +2.387e-04/d (+8.71%/yr) CI [-2.765e-04, +8.152e-04] folds 50% -> evidence against
vol-matched signal_test: verdict=inconclusive ann_excess=+8.30%/yr down_ex=+4.43%/yr lb=-0.00017783809644632598

=== team-06 r3 [trend] gates=FAIL stresses=SKIP isScore=+0.40 id=4d093730cccd
book Sh 1.69 (dev 1.24) vs ctrl Sh 0.18
ablation pooled +2.979e-04/d (+10.87%/yr) CI [-2.531e-05, +6.847e-04] folds 75% -> inconclusive
vol-matched signal_test: verdict=inconclusive ann_excess=+8.93%/yr down_ex=+7.74%/yr lb=-2.131581135880674e-05

=== team-07 r3 [neutral_relative_value] gates=FAIL stresses=SKIP isScore=-4.50 id=060968631eff
book Sh 0.88 (dev 1.34) vs ctrl Sh -0.17
ablation pooled +1.018e-03/d (+37.14%/yr) CI [-2.374e-04, +2.490e-03] folds 50% -> evidence against
vol-matched signal_test: verdict=inconclusive ann_excess=+11.33%/yr down_ex=+12.14%/yr lb=-0.00022607379884471572

=== team-08 r3 [carry] gates=FAIL stresses=SKIP isScore=-3.65 id=e5a60659d1f8
book Sh 0.85 (dev 0.51) vs ctrl Sh 0.12
ablation pooled -9.085e-05/d (-3.32%/yr) CI [-5.117e-04, +3.107e-04] folds 50% -> evidence against
vol-matched signal_test: verdict=inconclusive ann_excess=+7.27%/yr down_ex=+4.31%/yr lb=-0.00014124322778363344

=== team-09 r1 [regime_gated_mean_reversion] gates=FAIL stresses=SKIP isScore=-5.66 id=7d288a15c55f
book Sh 0.79 (dev 0.05) vs ctrl Sh 0.52
ablation pooled +2.043e-05/d (+0.75%/yr) CI [-1.577e-04, +1.912e-04] folds 38% -> evidence against
vol-matched signal_test: verdict=inconclusive ann_excess=+2.90%/yr down_ex=+1.77%/yr lb=-0.00015561033318160262

=== team-10 r2 [convex_vol_breakout] gates=FAIL stresses=SKIP isScore=-0.32 id=0816b2a4dc48
book Sh 1.21 (dev 0.42) vs ctrl Sh 0.18
ablation pooled +2.371e-04/d (+8.65%/yr) CI [-1.624e-04, +6.478e-04] folds 60% -> evidence against
vol-matched signal_test: verdict=inconclusive ann_excess=+10.29%/yr down_ex=+6.82%/yr lb=-5.619441782253148e-05

=== team-11 r3 [trend] gates=FAIL stresses=SKIP isScore=+0.50 id=bced8e3e5a88
book Sh 2.04 (dev 1.20) vs ctrl Sh 0.70
ablation pooled +3.988e-04/d (+14.56%/yr) CI [+7.292e-05, +7.296e-04] folds 62% -> certified
vol-matched signal_test: verdict=certified ann_excess=+16.27%/yr down_ex=+16.66%/yr lb=0.00013669883165588835

=== team-12 r3 [neutral_relative_value] gates=FAIL stresses=SKIP isScore=-6.65 id=edfcb14e7d8e
book Sh 0.92 (dev -0.40) vs ctrl Sh 0.65
ablation pooled +1.315e-04/d (+4.80%/yr) CI [-2.009e-04, +4.786e-04] folds 50% -> evidence against
vol-matched signal_test: verdict=inconclusive ann_excess=+7.05%/yr down_ex=+5.63%/yr lb=-0.0001450330815640674

=== P1 SEALED-QUALIFICATION-LAYER RANKING (authoritative) ===
   1. team-11 r3 [trend] sealed=+3.42 legacy_isScore=+0.50 materiality=passed sealed_gates=PASS
   2. team-06 r3 [trend] sealed=+3.27 legacy_isScore=+0.40 materiality=passed sealed_gates=PASS
   3. team-03 r2 [carry] sealed=+3.16 legacy_isScore=-3.99 materiality=passed sealed_gates=PASS
   4. team-12 r3 [neutral_relative_value] sealed=+2.73 legacy_isScore=-6.65 materiality=passed sealed_gates=PASS
   5. team-04 r3 [regime_gated_mean_reversion] sealed=+2.21 legacy_isScore=-7.42 materiality=passed sealed_gates=PASS
   6. team-10 r2 [convex_vol_breakout] sealed=+2.01 legacy_isScore=-0.32 materiality=passed sealed_gates=PASS
   7. team-05 r3 [convex_vol_breakout] sealed=+1.74 legacy_isScore=-4.76 materiality=passed sealed_gates=PASS
   8. team-02 r2 [neutral_relative_value] sealed=+1.68 legacy_isScore=-1.99 materiality=passed sealed_gates=PASS
   9. team-08 r3 [carry] sealed=+1.61 legacy_isScore=-3.65 materiality=passed sealed_gates=PASS
  10. team-09 r1 [regime_gated_mean_reversion] sealed=+1.40 legacy_isScore=-5.66 materiality=passed sealed_gates=PASS
  11. team-07 r3 [neutral_relative_value] sealed=+1.10 legacy_isScore=-4.50 materiality=passed sealed_gates=FAIL
  12. team-01 r3 [trend] sealed=+0.70 legacy_isScore=-0.86 materiality=passed sealed_gates=PASS
sealed-vs-legacy rank correlation (Spearman): 0.238

written to /home/roberto/crypto-trade/.worktrees/quant-portfolio-blind-top40-v58/state/top40v58/3257c85b20c067ee139842ba33b585ee33599961b2184b4873ab6af7d7fdbcb0/c13f8c6fe8b20913b92034687587884fd2514bbae532eb88f8e3d609e41b3be7/deep-dive/candidates.json
