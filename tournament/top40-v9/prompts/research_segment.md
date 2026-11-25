# Research segment, round {{round}}

- **Time left in this round:** {{time_left}} (deadline {{deadline_utc}}).
- **Your last submission:** {{last_submission}}.
- **Feedback:** /work/lane/feedback/ holds your thesis status and, after a round, your own scorecard
  and the anonymous leaderboard.

**Directives for your team:**
{{directives}}

Work from your registered thesis (`t9 thesis status`). Transfer implementation and long
evaluations with `t9 handoff engineer "TASK"`, then end the turn. Otherwise, keep notes in /work/lane/handoff/NOTES.md, run
`t9 integrity` before submitting, submit early with `t9 submit RUN`, and re-submit when you improve.
The rank metric is the full-IS net Sharpe at {{rank_multiplier}}× costs, with the
{{min_positive_folds}}-of-{{is_folds}} positive-fold floor. Stay inside /work; there is no web
access. When you are finished, run `t9 done`.
