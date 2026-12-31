"""Run V73's field: the idea draft, then 12 teams and 3 rounds, all teams in step.

To start or resume (grading inside uses TEAM_CPUS):

    nice -n 10 taskset -c 17,18 .venv/bin/python tools/run_v73_field.py
    ... tools/run_v73_field.py --trial --teams team-01,team-02 --rounds 1 --seconds 900

A team is an LLM agent in a closed environment (v73_jail.py). It sees its own folder, the kit and
the visible data, and reaches no address but the model's. Quota waits and gateway checks are V63's.
Grading runs on CPU 19, one book at a time; the teams share CPUs 0 and 19.
A stopped round goes on with the time it had left.

A round is lost only if its files stay invalid after two repairs; then the last valid book stands.
When the gateway or our own code fails, the round is not counted: run the tool again.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import shutil
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd
import run_v63_hermes_tournament as v63
import v73_jail

from crypto_trade.tournament.v9.artifacts import atomic_json
from crypto_trade.tournament.v9.source_review import SourceReviewError
from crypto_trade.tournament.v9.source_review import review as strict_review
from crypto_trade.tournament.v73 import design, exam, feedback, verdict

KIT = design.HOME / "kit"
CONTROLS = design.HOME / "controls/strategy.py"
STATE = design.ROOT / "state/top40v73"
STAGE = v73_jail.STAGE
TEAMS = [f"team-{n:02d}" for n in range(1, design.load()["field"]["teams"] + 1)]
TEAM_CPUS = (17, 18)  # the authorized organizer CPUs; check other editions' fields before launch
REFERENCES = ("long", "short", "momentum", "trend", "carry", "mix")
SHOWN = ("long", "short")  # the others would tell a team how known ideas did
SHARED = tuple(f"random-{seed}" for seed in range(1, 9))  # they show what all books share
REPAIRS, REPAIR_SECONDS = 2, 1200
GRADING_GB = 8
FILES = ("strategy.py", "configuration.json")
KEPT = (*FILES, "NOTES.md", "idea.json", "final.json")
IDEA_KEYS = ("title", "measures", "why", "fails_if")

sys.path.insert(0, str(KIT))
from check_lane import file_problems  # noqa: E402


class RoundInterruptedError(Exception):
    """The gateway or the quota stopped a round. It is not counted: run the tool again."""


def say(text: str) -> None:
    print(f"[{v63.utc_now()}] {text}", flush=True)


def free_gb() -> float:
    lines = Path("/proc/meminfo").read_text().splitlines()
    return next(int(x.split()[1]) for x in lines if x.startswith("MemAvailable")) / 2**20


def wait_for_memory() -> None:
    while free_gb() < GRADING_GB:
        time.sleep(15)


def kit_hash() -> str:
    return v73_jail.digest(KIT)


def draft_order(teams: list[str]) -> list[str]:
    seed = design.load()["field"]["draft_seed"]
    return [
        team for team in np.random.default_rng(seed).permutation(TEAMS).tolist() if team in teams
    ]


def time_left(log: Path) -> int | None:
    """The seconds a session had left when it was stopped from outside, or None without one."""

    if not log.exists():
        return None
    begun, given = re.findall(r"^=== (\S+) model .*, (\d+) s ===$", log.read_text(), re.M)[-1]
    used = log.stat().st_mtime - pd.Timestamp(begun).timestamp()
    return max(REPAIR_SECONDS, int(given) - round(used))


def read_idea(path: Path) -> dict | None:
    """A team's idea if it is complete, otherwise None."""

    try:
        found = json.loads(path.read_text()) if not path.is_symlink() else None
    except (OSError, ValueError):
        return None
    if not isinstance(found, dict):
        return None
    idea = {key: " ".join(str(found.get(key, "")).split())[:1200] for key in IDEA_KEYS}
    return idea if all(idea.values()) else None


def listed(ideas: list[dict]) -> str:
    lines = [f"{n}. **{idea['title']}**: {idea['measures']}" for n, idea in enumerate(ideas, 1)]
    return "\n".join(lines) or "None yet: you choose first."


def draft_prompt(taken: list[dict], minutes: int) -> str:
    return (
        "You are a quantitative research team. You will build a general trading model for crypto "
        "coins around one idea of your own. Every Monday the model chooses long and short "
        "positions among the 40 most traded coins, from hourly prices and volumes and, in one of "
        "two markets, funding payments. It is judged by how consistently it earns across the "
        "visible years — five 36-week blocks, scored as the mean of the blocks' Sharpe ratios "
        "minus their spread after removing the average of the coins — and on dates nobody "
        "has seen.\n\n"
        "Now you only choose the idea. Do not open the data and write no code; reading "
        "/work/kit/docs is fine. Think about who has to trade, why, who pays for it, and why that "
        "goes on in every type of market. Prefer a mechanism that other teams will not think of "
        "over a well-known one, and one that hourly prices and volumes can really show.\n\n"
        f"These ideas are taken. Yours must measure something else, not the same under another "
        f"name:\n\n{listed(taken)}\n\n"
        "Write /work/lane/idea.json, one JSON object with four short texts:\n"
        '- "title": at most ten words\n'
        '- "measures": what you compute from prices and volumes, in one or two sentences\n'
        '- "why": who pays for it and why that will not stop\n'
        '- "fails_if": the result of a direct measurement that would prove you wrong\n\n'
        f"A few minutes of thought are enough; after {minutes} minutes the session ends.\n"
    )


def prompt(
    idea: dict, number: int, minutes: int, problems: list[str] | None = None, stopped: bool = False
) -> str:
    rounds = design.load()["field"]["rounds"]
    check = "/work/kit/py /work/kit/check_lane.py /work/lane"
    if problems:
        found = "\n".join(f"- {problem}" for problem in problems)
        return (
            f"Your files in /work/lane for round {number} of {rounds} cannot be graded yet:\n"
            f"{found}\n\nRepair them, keep your idea, and run `{check}` until it prints CHECK "
            f"PASSED. The rules are in /work/kit/docs/RULES.md. You have {minutes} minutes.\n"
        )
    start = (
        "The organizers stopped your last session in this round, through no fault of yours. What "
        "you wrote is still in /work/lane: look at it first and go on from there. "
        if stopped
        else ""
    )
    if number == 1:
        start += (
            "Read /work/kit/docs/RULES.md and /work/kit/docs/API.md first. "
            "/work/kit/templates/ holds a book that shows the form; it knows nothing. "
            "Before you build a book, measure your effect directly: what do coins (or the market) "
            "do in the week after your signal? Measure it block by block over the deep history - "
            + "; ".join(f"{name} {start} to {end}" for name, start, end in design.ERAS) + " - "
            "and in both markets. The effect must show in most of the five blocks, and if "
            "one block carries more than 60% of it the idea belongs to that season, not to the "
            "market. "
            "If the measurement says no, you may replace the idea "
            "once, now: choose one that is not in /work/lane/taken.md, and write it to "
            "/work/lane/idea.json in the same form."
        )
    else:
        start += (
            "Your folder holds everything you left in it. Read feedback.md first: it is the "
            "official result of your last round, next to simple reference books. If it says that "
            "your book moves like another team's, that comes before everything else. Then read "
            "your NOTES.md. Work on your worst type of market with a better understanding of your "
            "idea, one that should also hold on dates nobody has seen. A new way to measure the "
            "same idea is worth more than more tuning. If the effect is not there, say so in the "
            "notes and look for another side of the same idea. Keeping your book unchanged is "
            "allowed if nothing better survives your tests."
        )
    last = (
        '\nThis is the last round. Write /work/lane/final.json with {"round": n}, the round whose '
        "book you enter in the hidden periods. Choose the one you trust most on unseen dates, "
        "which is not always the one with the highest visible score.\n"
        if number == rounds
        else ""
    )
    return (
        f"You are a quantitative research team. Build a general trading model for crypto coins "
        f"around one idea that no other team has. It will be judged on dates you cannot see. "
        f"This is round {number} of {rounds}.\n\n"
        f"Your idea: {idea['title']}\nWhat it measures: {idea['measures']}\n"
        f"Why it should work: {idea['why']}\nIt is wrong if: {idea['fails_if']}\n\n"
        f"What counts is consistency: the mean of your Sharpe ratios over the five named blocks "
        f"of the visible years minus their spread, after removing the average of the coins. Two "
        f"gates stand beside it: no catastrophic block, and a mean at or above zero when the "
        f"costs are doubled again. Be bold with the mechanism and simple in the code.\n\n"
        f"/work/lane is your folder and the only place that is kept: this conversation is not. "
        f"/work/kit is the kit and /work/data holds the two visible markets, spot and futures, all "
        f"read-only. There is no network, and looking for outside information is not allowed. In "
        f"the terminal, run Python as /work/kit/py; the code tool's own Python has no numpy. A "
        f"program gets at most 2 GB of memory: "
        f"load only the columns you need, as float32, and run one heavy script at a time.\n\n"
        f"{start}\n{last}\n"
        f"You have {minutes} minutes. After that your files are graded as they are.\n"
        f"1. By minute {minutes * 2 // 5}, have a book in /work/lane that passes `{check}`. "
        f"Improve it from there.\n"
        f"2. Test ideas with /work/kit/backtest.py, which follows the official engine closely. "
        f"Look at both markets and at several separate years. Small changes to a parameter "
        f"should not change the result much: an idea that needs one exact number is luck.\n"
        f"3. Write NOTES.md: why the idea should work on unseen dates, what you tried, "
        f"what failed. You will need it next round.\n"
        f"4. Stop experiments by minute {minutes * 4 // 5}, run the check once more and finish.\n"
    )


def problems_in(lane: Path, symbols: frozenset[str]) -> list[str]:
    """The kit's own checks plus the strict review. Nothing here executes the team's code."""

    if links := [name for name in KEPT if (lane / name).is_symlink()]:
        return [f"{name} must be a real file, not a link" for name in links]
    coins = frozenset(symbol.removesuffix("USDT") for symbol in symbols)
    found = file_problems(lane, coins, design.load()["field"]["maximum_parameters"])
    if not found:
        try:
            source = (lane / "strategy.py").read_text()
            for f in strict_review(source, asset_names=symbols, sdk_package=exam.SDK):
                found.append(f"line {f.line}: {f.detail}")
        except SourceReviewError as error:
            found.append(str(error))
    return found


def final_round(measured: dict[int, bool], choice) -> int | None:
    """The round a team enters: its own choice if that replay was valid, else its last valid one."""

    valid = [number for number, is_valid in sorted(measured.items()) if is_valid]
    if isinstance(choice, dict) and choice.get("round") in valid:
        return choice["round"]
    return valid[-1] if valid else None


def closest(own: dict[str, pd.Series], order: list[str], maximum: float) -> dict[str, tuple]:
    """``{team: (earlier team, correlation)}`` for every book too close to an earlier team's."""

    found = {}
    for place, team in enumerate(order):
        earlier = {o: own[team].corr(own[o]) for o in order[:place] if o in own and team in own}
        if earlier and max(earlier.values()) > maximum:
            found[team] = max(earlier.items(), key=lambda item: item[1])
    return found


class Field:
    def __init__(self, trial: bool, teams: list[str], seconds: int, rounds: int):
        self.name = "trial" if trial else "field"
        self.seconds, self.rounds = seconds, rounds
        self.design, self.kit = design.load(), kit_hash()
        self.order = draft_order(teams)
        self.seen = v73_jail.prepare(KIT)
        self.stores = {market: exam.store(market) for market in design.VISIBLE}
        self.symbols = frozenset(s for store in self.stores.values() for s in store.symbols)
        self.averages = {
            market: pd.read_csv(KIT / f"docs/average-{market}.csv", index_col=0, parse_dates=True)[
                "market"
            ]
            for market in design.VISIBLE
        }
        self.grading = threading.Lock()

    def grade(self, strategy: Path, configuration: dict, stress: bool = True) -> dict:
        with self.grading:
            wait_for_memory()
            results = {
                market: exam.replay(strategy, KIT, configuration, store, self.design, market)
                for market, store in self.stores.items()
            }
            stressed = None
            if stress and "futures" in results:
                # the stress floor (law P3-V73): the same book, the same window, at double the
                # graded costs. Futures only — spot carries no gate and would double the bill.
                hard = json.loads(json.dumps(self.design))
                hard["engine"]["cost_multiplier"] = self.design["engine"]["stress_cost_multiplier"]
                replayed = exam.replay(
                    strategy, KIT, configuration, self.stores["futures"], hard, "futures"
                )
                stressed = verdict.by_era(
                    exam.daily(replayed["equity"], hard["calendar"]["futures"]),
                    self.averages["futures"],
                    design.ERAS,
                )
        return feedback.measure(results, self.averages, stressed)

    def references(self) -> dict:
        """The simple books and the random ones, each graded once and kept."""

        found = {}
        for name in (*REFERENCES, *SHARED):
            path = STATE / f"references/{name}.json"
            if not path.exists():
                book, _, seed = name.partition("-")
                atomic_json(path, self.grade(
                    CONTROLS, {"book": book, "seed": int(seed or 0)}, stress=False
                ))
            found[name] = json.loads(path.read_text())
        return found

    def record(self, team: str, number: int) -> Path:
        return STATE / self.name / team / f"r{number}"

    def lane(self, team: str) -> Path:
        return STAGE / self.name / team / "lane"

    def result(self, team: str, number: int) -> dict | None:
        path = self.record(team, number) / "result.json"
        return json.loads(path.read_text()) if path.exists() else None

    def ideas(self) -> dict[str, dict]:
        path = STATE / self.name / "ideas.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def keep_idea(self, team: str, idea: dict) -> None:
        atomic_json(STATE / self.name / "ideas.json", self.ideas() | {team: idea})

    def agent(self, team: str, text: str, seconds: int, log: Path) -> tuple[int, float]:
        home = v63.ensure_team_hermes_home(
            team if self.name == "field" else f"trial-{team}", "kept-outside"
        )
        code, spent, refused = v73_jail.run_agent(
            STAGE / self.name / team,
            kit=self.seen,
            data=STAGE / "data",
            home=home,
            prompt=text,
            model=self.design["field"]["model"],
            cpu=TEAM_CPUS[TEAMS.index(team) % len(TEAM_CPUS)],
            seconds=seconds,
            log=log,
        )
        usual = ("hermes-agent", "models.dev", "openrouter.ai", "githubusercontent", "/models")
        if other := {x for x in refused if not any(name in x for name in usual)}:
            say(f"{team}: refused {sorted(other)}")
        return code, spent

    def draft(self) -> None:
        """One team after another chooses an idea, and sees the ideas already taken."""

        for team in self.order:
            for attempt in range(1, 4):
                if team in (ideas := self.ideas()):
                    break
                lane, log = self.lane(team), STATE / self.name / team / "draft.log"
                lane.mkdir(parents=True, exist_ok=True, mode=0o700)
                log.parent.mkdir(parents=True, exist_ok=True)
                taken = [ideas[t] for t in self.order if t in ideas]
                seconds = self.design["field"]["draft_seconds"]
                code, spent = self.agent(team, draft_prompt(taken, seconds // 60), seconds, log)
                if idea := read_idea(lane / "idea.json"):
                    self.keep_idea(team, idea)
                    say(f"{team} chose after {spent:.0f} s: {idea['title']}")
                else:
                    say(f"{team} has no complete idea (attempt {attempt}, code {code})")
                    time.sleep(0 if code in (0, 124) else 60)
            else:
                raise RoundInterruptedError(f"{team} chose no idea")

    def research(self, team: str, number: int) -> tuple[list[str], int]:
        """Let the team work until its files can be graded. Returns what is still wrong."""

        lane, log = self.lane(team), self.record(team, number) / "session.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        left, ideas = time_left(log), self.ideas()
        others = [ideas[t] for t in self.order if t != team]
        (lane / "taken.md").unlink(missing_ok=True)  # it could be a link to our own files
        if number == 1:  # only then may an idea be replaced; later texts would show results
            (lane / "taken.md").write_text(f"# Ideas of the other teams\n\n{listed(others)}\n")
        problems, attempt, failures, waits, seconds = None, 0, 0, 0, left or self.seconds
        while True:
            before = {n: (lane / n).read_bytes() for n in FILES if (lane / n).is_file()}
            offset = log.stat().st_size if log.exists() else 0
            text = prompt(ideas[team], number, seconds // 60, problems, left is not None)
            code, spent = self.agent(team, text, seconds, log)
            after = {n: (lane / n).read_bytes() for n in FILES if (lane / n).is_file()}
            if code not in (0, 124):  # the service failed, not the team
                if after != before:
                    seconds = max(REPAIR_SECONDS, seconds - round(spent))
                quota, wait, _, reason = v63._detect_quota_reset_seconds(log, offset)
                if quota and wait <= v63.MAX_ROLLING_QUOTA_WAIT_SECONDS and waits < 6:
                    waits += 1
                    say(f"{team} r{number}: quota, waiting {wait} s ({reason})")
                    time.sleep(wait + v63.QUOTA_WAIT_BUFFER_SECONDS)
                    continue
                if quota:
                    raise RoundInterruptedError(f"quota: {reason}")
                failures += 1
                say(f"{team} r{number}: the agent stopped after {spent:.0f} s, code {code}")
                if failures > 2:
                    raise RoundInterruptedError("the agent keeps stopping")
                time.sleep(90)
                continue
            problems = problems_in(lane, self.symbols)
            attempt += 1
            if not problems or attempt > REPAIRS:
                return problems, attempt
            say(f"{team} r{number}: repair {attempt}, {problems[0]}")
            seconds = REPAIR_SECONDS

    def play(self, team: str, number: int) -> None:
        if self.result(team, number):
            return
        say(f"{team} r{number}: starts, {self.ideas()[team]['title']}")
        folder, lane, started = self.record(team, number), self.lane(team), time.time()
        problems, attempts = self.research(team, number)
        spent = round(time.time() - started)
        (folder / "book").mkdir(parents=True, exist_ok=True)
        for name in KEPT:
            if (lane / name).is_file() and not (lane / name).is_symlink():
                place = folder / "book" if name == "strategy.py" else folder
                shutil.copyfile(lane / name, place / name)
        result = {"team": team, "round": number, "problems": problems, "attempts": attempts}
        result |= {"research_seconds": spent, "kit": self.kit, "valid": False}
        if not problems:
            configuration = json.loads((folder / "configuration.json").read_text())
            result |= self.grade(folder / "book/strategy.py", configuration)
        atomic_json(folder / "result.json", result)
        score, kinds = result.get("score", 0), result.get("by_kind", {})
        say(
            f"{team} r{number}: valid {result['valid']}, {spent // 60} min, "
            f"{problems or result['failed']}, score {score:+.2f}, "
            + ", ".join(f"{kind} {value:+.2f}" for kind, value in kinds.items())
        )

    def close(self, number: int) -> None:
        """After all teams: note replaced ideas, compare the books, write every feedback."""

        results = {team: self.result(team, number) for team in self.order}
        if number == 1:
            for team in self.order:
                if idea := read_idea(self.record(team, 1) / "idea.json"):
                    if idea != self.ideas()[team]:
                        say(f"{team} changed its idea: {idea['title']}")
                        self.keep_idea(team, idea)
        references = self.references()
        shared = feedback.shared_part([references[name] for name in SHARED], self.averages)
        simple = {f"always {name}": references[name] for name in SHOWN}
        own = {
            team: feedback.own_returns(result, self.averages, shared)
            for team, result in results.items()
            if result["valid"]
        }
        maximum = self.design["field"]["maximum_overlap"]
        close = closest(own, self.order, maximum) if number < self.rounds else {}
        for team, (other, correlation) in close.items():
            say(f"{team} r{number}: too close to {other}, correlation {correlation:.2f}")
        atomic_json(STATE / self.name / f"overlap-r{number}.json", close)
        for team in self.order:
            found = [self.result(team, n) for n in range(1, number + 1)]
            if results[team]["problems"]:
                wrong = "\n".join(f"- {problem}" for problem in results[team]["problems"])
                text = f"# Round {number} could not be graded\n\n{wrong}\n"
                text += "\nYour last valid book stands.\n"
            else:
                overlap = None
                if team in close:
                    other, correlation = close[team]
                    title = self.ideas()[other]["title"]
                    overlap = dict(correlation=correlation, maximum=maximum, title=title)
                graded = [r for r in found if "score" in r]
                text = feedback.text(graded, simple, overlap)
            (self.lane(team) / "feedback.md").unlink(missing_ok=True)  # it could be a link
            (self.lane(team) / "feedback.md").write_text(text)
            (self.record(team, number) / "feedback.md").write_text(text)


def main() -> None:
    settings = design.load()["field"]
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--teams", default=",".join(TEAMS))
    parser.add_argument("--rounds", type=int, default=settings["rounds"])
    parser.add_argument("--seconds", type=int, default=settings["seconds_per_round"])
    parser.add_argument("--parallel", type=int, default=4)
    parser.add_argument("--trial", action="store_true")
    options = parser.parse_args()
    teams = options.teams.split(",")
    if unknown := set(teams) - set(TEAMS):
        raise SystemExit(f"unknown teams: {sorted(unknown)}")
    if changed := design.changed_since_freeze():
        raise SystemExit(f"changed after the rules were frozen: {changed}")
    wanted = (len(TEAMS), settings["rounds"], settings["seconds_per_round"])
    if not options.trial and (len(teams), options.rounds, options.seconds) != wanted:
        raise SystemExit("every team gets the same rounds and time; only a trial may change them")
    field = Field(options.trial, teams, options.seconds, options.rounds)
    field.references()
    v63.gateway_probe(v63.host_alibaba_key(), [settings["model"]])
    say(f"{field.name}: {len(teams)} teams, {options.rounds} rounds of {options.seconds} s")
    field.draft()
    for number in range(1, options.rounds + 1):
        stopped = 0
        with concurrent.futures.ThreadPoolExecutor(options.parallel) as pool:
            running = {pool.submit(field.play, team, number): team for team in field.order}
            for future in concurrent.futures.as_completed(running):
                if error := future.exception():
                    stopped += 1
                    say(f"{running[future]} stopped: {type(error).__name__}: {error}")
        if stopped:
            raise SystemExit(f"round {number}: {stopped} teams stopped early; run this again")
        field.close(number)
        say(f"round {number} is complete")
    say("finished")


if __name__ == "__main__":
    main()
