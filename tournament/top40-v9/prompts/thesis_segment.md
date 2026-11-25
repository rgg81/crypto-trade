# Thesis phase, round {{round}}

You have **{{time_left}}** for this phase (deadline {{deadline_utc}}). Every `t9` command prints the
time left; `/work/kit/bin/t9 budget` prints only that.

**Goal: register your team's thesis.** Do not build the strategy yet; brief exploration of the IS
data to ground the thesis is fine.

1. Read /work/kit/docs/RULES.md, TAXONOMY.md and PLAYBOOK.md.
2. Explore as needed (`t9 data`, `import t9eda`), staying inside /work.
3. Write the thesis as JSON under /work/lane/thesis/: a primary family from the taxonomy, secondary
   families, direction, mechanism (at most {{mechanism_max_chars}} characters), signals (inputs,
   horizon, transform), data used, selection rule, stop logic, regime expectations and a falsifier.
4. `t9 thesis check FILE`, fix every error, then `t9 thesis register FILE`.
5. Run `t9 done` when the thesis is registered.

Theses are compared without team names; a collision is settled by a salted priority, and the team
that yields receives a directive naming family labels only, with a short credited re-thesis.

**Directives for your team:**
{{directives}}
