"""V36: generic-model tournament improvements over V27.

V27 measured generalization honestly but rewarded development fit, so the field overfit development
and no book generalized. V36 implements the seven priorities from the V27 reflection
(``tournament/top40-v16/NEXT-EDITION.md`` section 3):

1. walk-forward regime feedback during research (``walkforward``),
2. generalization scoring — worst-regime and forward-decay penalty (``generalization``),
3. strategy-family diversity (``templates``),
4. a mandatory pooled signal test for certification (``signal_test``),
5. structural anti-overfitting (``anti_overfit``),
6. per-regime alpha versus the basket (``generalization``),
7. a robustness-first research clock (design).

This namespace builds on the V27 regime engine and the V9 core; it is not a full namespace copy.
"""