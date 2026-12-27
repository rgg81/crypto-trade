"""Run V66's field: 12 teams, 3 rounds each, graded by the same exam as the hidden tests.

To start or resume, and a separate dry run:

    systemd-run --user --scope --unit=v66-field -p MemoryMax=7G -p MemorySwapMax=0 -- \\
        choom -n 500 -- nice -n 10 taskset -c 19 .venv/bin/python tools/run_v66_field.py
    taskset -c 19 uv run python tools/run_v66_field.py --trial --teams team-01 --rounds 2 \\
        --seconds 900

A team is an LLM agent in a sealed jail (v66_jail.py). It sees its own folder, the kit and the
visible data, and reaches no address but the model's. Quota waits and gateway checks are V63's.
Grading runs on CPU 19, one book at a time; the teams share CPUs 0 and 19.
The memory limits (7 GB in all, 2 GB for a team's program) matter: a team's script once took 41 GB,
which starves the paper desks. Grading needs 5 GB for a minute and waits until 8 GB are free.
A stopped round goes on with the time it had left.

A round is lost only if its files stay invalid after two repairs; then the last valid book stands.
When the gateway or our own code fails, the round is not counted: run the tool again.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path

import pandas as pd
import run_v63_hermes_tournament as v63
import v66_jail

from crypto_trade.tournament.v9.source_review import SourceReviewError
from crypto_trade.tournament.v9.source_review import review as strict_review
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v66 import design, exam, feedback
from crypto_trade.tournament.v66.ideas import IDEAS

ROOT = design.ROOT
KIT = ROOT / "tournament/top40-v66/kit"
CONTROLS = ROOT / "tournament/top40-v65/controls/strategy.py"
STATE = ROOT / "state/top40v66"
STAGE = v66_jail.STAGE
IDEA = design.load()["field"]["ideas"]
TEAMS = list(IDEA)
TEAM_CPUS = (0, 19)  # with the grading on 19, V66 uses two CPUs in all
REFERENCES = ("long", "momentum", "trend", "carry", "mix")
REPAIRS, REPAIR_SECONDS = 2, 1200
GRADING_GB = 8
FILES = ("strategy.py", "configuration.json")
KEPT = (*FILES, "NOTES.md", "final.json")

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
    digest = hashlib.sha256()
    for path in sorted(p for p in KIT.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        digest.update(str(path.relative_to(KIT)).encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def time_left(log: Path) -> int | None:
    """The seconds a session had left when it was stopped from outside, or None without one."""

    if not log.exists():
        return None
    begun, given = re.findall(r"^=== (\S+) model .*, (\d+) s ===$", log.read_text(), re.M)[-1]
    used = log.stat().st_mtime - pd.Timestamp(begun).timestamp()
    return max(REPAIR_SECONDS, int(given) - round(used))


def prompt(
    team: str, number: int, minutes: int, problems: list[str] | None = None, stopped: bool = False
) -> str:
    rounds, name = design.load()["field"]["rounds"], IDEA[team]
    check = f"/work/kit/py /work/kit/check_lane.py /work/lane --idea {name}"
    if problems:
        listed = "\n".join(f"- {problem}" for problem in problems)
        return (
            f"Your files in /work/lane for round {number} of {rounds} cannot be graded yet:\n"
            f"{listed}\n\nRepair them, keep your idea, and run `{check}` until it prints CHECK "
            f"PASSED. The rules are in /work/kit/docs/RULES.md. You have {minutes} minutes.\n"
        )
    start = (
        "The organizers stopped your last session in this round, through no fault of yours. What "
        "you wrote is still in /work/lane: look at it first and go on from there. The score has "
        "become simpler since you began: only the average of the coins is removed from your "
        "returns, no longer a trend book (see RULES.md and docs/common.csv). "
        if stopped
        else ""
    )
    if number == 1:
        start += "" if stopped else "Your folder is empty. "
        start += (
            "Read /work/kit/docs/RULES.md and /work/kit/docs/API.md first. "
            "/work/kit/templates/ holds a book that shows the form; its signal is not yours. "
            "Before you build a book, measure your effect directly: what do coins (or the market) "
            "do in the week after your signal, and is it there in most years and in both halves of "
            "the coins?"
        )
    else:
        start += (
            "Your folder holds everything you left in it. Read feedback.md first: it is the "
            "official result of your last round, next to simple reference books. Then read your "
            "NOTES.md. Work on your unique Sharpe with a better understanding of your idea, one "
            "that should also hold for coins and dates nobody has seen. A new way to measure the "
            "same idea is worth more than more tuning. If the effect is not there, say so in the "
            "notes and look for another side of the same idea. Keeping your book unchanged is "
            "allowed if nothing better survives your tests."
        )
    last = (
        '\nThis is the last round. Write /work/lane/final.json with {"round": n}, the round whose '
        "book you enter in the hidden tests. Choose the one you trust most on unseen coins and "
        "dates, which is not always the one with the highest visible number.\n"
        if number == rounds
        else ""
    )
    return (
        f"You are a quantitative research team. Build a general trading model for crypto coins "
        f"around one idea that no other team has. It will be judged on coins and on dates you "
        f"cannot see. This is round {number} of {rounds}.\n\n"
        f"Your idea: {name}\n{IDEAS[name]}\n\n"
        f"What counts is your unique Sharpe: what is left of your returns after removing "
        f"the average of the coins. Simply holding coins earns nothing. Be bold with the "
        f"mechanism and simple in the code.\n\n"
        f"/work/lane is your folder and the only place that is kept: this conversation is not. "
        f"/work/kit is the kit and /work/data/training the visible data, both read-only. There is "
        f"no network. In the terminal, run Python as /work/kit/py: any other Python here, the code "
        f"tool's too, has no numpy. A program gets at most 2 GB of memory: load only the columns "
        f"you need, as float32, and run one heavy script at a time.\n\n{start}\n{last}\n"
        f"You have {minutes} minutes. After that your files are graded as they are.\n"
        f"1. By minute {minutes * 2 // 5}, have a book in /work/lane that passes `{check}`. "
        f"Improve it from there.\n"
        f"2. Test ideas with /work/kit/backtest.py, which follows the official engine closely, "
        f"also with --no-funding. Look at several separate years. Small changes to a parameter "
        f"should not change the result much: an idea that needs one exact number is luck.\n"
        f"3. Write NOTES.md: why the idea should work on unseen coins and dates, what you tried, "
        f"what failed. You will need it next round.\n"
        f"4. Stop experiments by minute {minutes * 4 // 5}, run the check once more and finish.\n"
    )


def problems_in(lane: Path, team: str, store: CausalStore) -> list[str]:
    """The kit's own checks plus the strict review. Nothing here executes the team's code."""

    if links := [name for name in KEPT if (lane / name).is_symlink()]:
        return [f"{name} must be a real file, not a link" for name in links]
    symbols = frozenset(store.symbols)
    coins = frozenset(symbol.removesuffix("USDT") for symbol in symbols)
    maximum = design.load()["field"]["maximum_parameters"]
    found = file_problems(lane, IDEA[team], coins, maximum)
    if not found:
        try:
            source = (lane / "strategy.py").read_text()
            for f in strict_review(source, asset_names=symbols, sdk_package="t62sdk"):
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


class Field:
    def __init__(self, trial: bool, seconds: int, rounds: int):
        self.name = "trial" if trial else "field"
        self.seconds, self.rounds = seconds, rounds
        self.design, self.kit = design.load(), kit_hash()
        self.period = self.design["calendar"]["visible"]
        self.store = exam.store(json.loads((design.HOME / "data.json").read_text())["visible"])
        self.common = pd.read_csv(KIT / "docs/common.csv", index_col=0, parse_dates=True)
        self.grading = threading.Lock()
        end = design.interval(self.period)[1]
        mounts = [
            path.parent
            for path in (STAGE / "training").glob("is-*/manifest.json")
            if pd.Timestamp(json.loads(path.read_text())["end"]) == end
        ]
        if len(mounts) != 1:
            raise SystemExit(f"expected one copy of the data up to {end}, found {len(mounts)}")
        self.mount = mounts[0]

    def grade(self, strategy: Path, configuration: dict) -> tuple[dict, list[str]]:
        with self.grading:
            wait_for_memory()
            result = exam.replay(strategy, KIT, configuration, self.store, self.design, "visible")
        return feedback.measure(result, self.common), result["errors"]

    def references(self) -> dict:
        path = STATE / f"references-{self.period['end'][:10]}.json"
        if not path.exists():
            found = {name: self.grade(CONTROLS, {"book": name})[0] for name in REFERENCES}
            path.write_text(json.dumps(found, indent=1))
        return json.loads(path.read_text())

    def record(self, team: str, number: int) -> Path:
        return STATE / self.name / team / f"r{number}"

    def results(self, team: str) -> list[dict]:
        paths = (self.record(team, n) / "result.json" for n in range(1, self.rounds + 1))
        return [json.loads(path.read_text()) for path in paths if path.exists()]

    def research(self, team: str, number: int, home: Path) -> tuple[list[str], int]:
        """Let the team work until its files can be graded. Returns what is still wrong."""

        stage = STAGE / self.name / team
        lane, log = stage / "lane", self.record(team, number) / "session.log"
        lane.mkdir(parents=True, exist_ok=True, mode=0o700)
        log.parent.mkdir(parents=True, exist_ok=True)
        left = time_left(log)
        problems, attempt, failures, waits, seconds = None, 0, 0, 0, left or self.seconds
        while True:
            before = {n: (lane / n).read_bytes() for n in FILES if (lane / n).is_file()}
            offset = log.stat().st_size if log.exists() else 0
            code, spent, refused = v66_jail.run_agent(
                stage,
                kit=KIT,
                data=self.mount,
                home=home,
                prompt=prompt(team, number, seconds // 60, problems, left is not None),
                model=self.design["field"]["model"],
                cpu=TEAM_CPUS[TEAMS.index(team) % len(TEAM_CPUS)],
                seconds=seconds,
                log=log,
            )
            if refused:
                say(f"{team} r{number}: refused {sorted(set(refused))}")
            after = {n: (lane / n).read_bytes() for n in FILES if (lane / n).is_file()}
            if code not in (
                0,
                124,
            ):  # neither done nor out of time: the service failed, not the team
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
            problems = problems_in(lane, team, self.store)
            attempt += 1
            if not problems or attempt > REPAIRS:
                return problems, attempt
            say(f"{team} r{number}: repair {attempt}, {problems[0]}")
            seconds = REPAIR_SECONDS

    def play(self, team: str, number: int, home: Path) -> dict:
        folder, lane = self.record(team, number), STAGE / self.name / team / "lane"
        started = time.time()
        problems, attempts = self.research(team, number, home)
        spent = time.time() - started
        result = {"team": team, "round": number, "problems": problems, "attempts": attempts}
        result |= {"research_seconds": round(spent), "kit": self.kit, "valid": False}
        (folder / "book").mkdir(parents=True, exist_ok=True)
        for name in KEPT:
            if (lane / name).is_file() and not (lane / name).is_symlink():
                place = folder / "book" if name == "strategy.py" else folder
                shutil.copyfile(lane / name, place / name)
        if problems:
            listed = "\n".join(f"- {problem}" for problem in problems)
            text = f"# Round {number} could not be graded\n\n{listed}\n"
            text += "\nYour last valid book stands.\n"
        else:
            configuration = json.loads((folder / "configuration.json").read_text())
            measured, errors = self.grade(folder / "book/strategy.py", configuration)
            result |= measured | {"errors": errors[:20]}
            graded = [r for r in self.results(team) if "sharpe" in r] + [result]
            text = feedback.text(graded, self.references(), errors)
        (lane / "feedback.md").unlink(missing_ok=True)  # it could be a link to our own files
        (lane / "feedback.md").write_text(text)
        (folder / "feedback.md").write_text(text)
        part = folder / "result.json.part"
        part.write_text(json.dumps(result, indent=1))
        os.replace(part, folder / "result.json")
        return result

    def run_team(self, team: str) -> None:
        done = {r["round"] for r in self.results(team)}
        home = v63.ensure_team_hermes_home(
            team if self.name == "field" else f"trial-{team}", v63.host_alibaba_key()
        )
        for number in range(1, self.rounds + 1):
            if number in done:
                continue
            say(f"{team} r{number}: starts, {IDEA[team]}")
            result = self.play(team, number, home)
            wrong = result["problems"] or result["failed"]
            say(
                f"{team} r{number}: valid {result['valid']}, "
                f"{result['research_seconds'] // 60} min, {wrong}, "
                f"unique {result.get('unique', 0):+.2f}, Sharpe {result.get('sharpe', 0):+.2f}"
            )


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
    if not options.trial and options.seconds != settings["seconds_per_round"]:
        raise SystemExit("every team gets the same time; only a trial may change it")
    field = Field(options.trial, options.seconds, options.rounds)
    field.references()
    v63.gateway_probe(v63.host_alibaba_key(), [settings["model"]])
    say(f"{field.name}: {len(teams)} teams, {options.rounds} rounds of {options.seconds} s")
    stopped = 0
    with concurrent.futures.ThreadPoolExecutor(options.parallel) as pool:
        running = {pool.submit(field.run_team, team): team for team in teams}
        for future in concurrent.futures.as_completed(running):
            if error := future.exception():
                stopped += 1
                say(f"{running[future]} stopped: {type(error).__name__}: {error}")
    say(f"finished; {stopped} teams stopped early" if stopped else "finished")
    raise SystemExit(bool(stopped))


if __name__ == "__main__":
    main()
