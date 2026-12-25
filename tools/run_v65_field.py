"""Run V65's field: 12 teams, 3 rounds each, graded by the same exam as the holdout.

    taskset -c 19 uv run python tools/run_v65_field.py                    # starts or resumes
    taskset -c 19 uv run python tools/run_v65_field.py --trial --teams team-01 --rounds 2 \\
        --seconds 900                                                     # a separate dry run

A team is an LLM agent in a sealed jail (v65_jail.py). It sees its own folder, the kit and the
visible data, and reaches no address but the model's. Quota waits and gateway checks are V63's.
Grading runs on CPU 19, one book at a time; the teams share CPUs 0 and 19.

A round is lost only if its files stay invalid after two repairs; then the last valid book stands.
When the gateway or our own code fails, the round is not counted: run the tool again.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import shutil
import sys
import threading
import time
from pathlib import Path

import pandas as pd
import run_v63_hermes_tournament as v63
import v65_jail

from crypto_trade.tournament.v9 import data_repository as repo
from crypto_trade.tournament.v9.broker import WorkerSpec
from crypto_trade.tournament.v9.source_review import SourceReviewError
from crypto_trade.tournament.v9.source_review import review as strict_review
from crypto_trade.tournament.v9.store import CausalStore
from crypto_trade.tournament.v63.native import RESEARCH_SCOPES
from crypto_trade.tournament.v63.templates import STRATEGY_FAMILIES, assign_families
from crypto_trade.tournament.v65 import design, exam, feedback

ROOT = design.ROOT
KIT = ROOT / "tournament/top40-v65/kit"
CONTROLS = ROOT / "tournament/top40-v65/controls/strategy.py"
STATE = ROOT / "state/top40v65"
STAGE = v65_jail.STAGE
TEAMS = [f"team-{n:02d}" for n in range(1, 13)]
FAMILY = assign_families(TEAMS)
TEAM_CPUS = (0, 19)  # with the grading on 19, V65 uses two CPUs in all
REFERENCES = ("long", "momentum", "trend", "carry", "mix")
REPAIRS, REPAIR_SECONDS = 2, 1200
FILES = ("strategy.py", "configuration.json")
KEPT = (*FILES, "NOTES.md", "final.json")

sys.path.insert(0, str(KIT))
from check_lane import file_problems  # noqa: E402


class RoundInterruptedError(Exception):
    """The gateway or the quota stopped a round. It is not counted: run the tool again."""


def say(text: str) -> None:
    print(f"[{v63.utc_now()}] {text}", flush=True)


def kit_hash() -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in KIT.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        digest.update(str(path.relative_to(KIT)).encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def toolchain() -> None:
    """V65's own copy of the Python that the teams use, made once from V63's."""

    if (STAGE / "venv").exists():
        return
    old = Path.home() / ".top40v63-stage"
    for name in ("python", "venv"):
        shutil.copytree(old / name, STAGE / f"{name}.part", symlinks=True)
    venv = STAGE / "venv.part"
    os.chmod(venv, 0o755)
    os.chmod(venv / "bin", 0o755)
    link = venv / "bin/python"
    target = os.readlink(link).replace(str(old), str(STAGE))
    link.unlink()
    link.symlink_to(target)
    settings = (venv / "pyvenv.cfg").read_text().replace(str(old), str(STAGE))
    (venv / "pyvenv.cfg").unlink()
    (venv / "pyvenv.cfg").write_text(settings)
    os.replace(STAGE / "python.part", STAGE / "python")
    os.replace(venv, STAGE / "venv")


def prompt(team: str, number: int, minutes: int, problems: list[str] | None = None) -> str:
    rounds, name = design.load()["field"]["rounds"], FAMILY[team]
    family = next(f for f in STRATEGY_FAMILIES if f.name == name)
    check = f"/work/kit/py /work/kit/check_lane.py /work/lane --family {name}"
    if problems:
        listed = "\n".join(f"- {problem}" for problem in problems)
        return (
            f"Your files in /work/lane for round {number} of {rounds} cannot be graded yet:\n"
            f"{listed}\n\nRepair them, keep your idea, and run `{check}` until it prints CHECK "
            f"PASSED. The rules are in /work/kit/docs/RULES.md. You have {minutes} minutes.\n"
        )
    if number == 1:
        start = (
            "Your folder is empty. Read /work/kit/docs/RULES.md and /work/kit/docs/API.md first, "
            "then copy the starting point from /work/kit/templates/ or write your own."
        )
    else:
        start = (
            "Your folder holds everything you left in it. Read feedback.md first: it is the "
            "official result of your last round, per market condition, next to simple reference "
            "books. Then read your NOTES.md. Work on your weakest condition with an idea that "
            "should also hold on dates nobody has seen, not with one that only repairs the "
            "visible years. A new idea is worth more than more tuning of the old one. Keeping "
            "your book unchanged is allowed if nothing better survives your tests."
        )
    last = (
        '\nThis is the last round. Write /work/lane/final.json with {"round": n}, the round whose '
        "book you enter in the hidden exam. Choose the one you trust most on unseen dates, which "
        "is not always the one with the highest visible number.\n"
        if number == rounds
        else ""
    )
    return (
        f"You are a quantitative research team. Build a general trading model for crypto perpetual "
        f"futures that earns money in every market condition: crash, rally and flat. It will be "
        f"judged on dates you cannot see. This is round {number} of {rounds}.\n\n"
        f"Your family: {name}\n{family.mechanism}\nYour research direction: "
        f"{RESEARCH_SCOPES[team]}\n\n"
        f"/work/lane is your folder and the only place that is kept: this conversation is not. "
        f"/work/kit is the kit and /work/data/training the visible data, both read-only. There is "
        f"no network. In the terminal, run Python as /work/kit/py: any other Python here, the code "
        f"tool's too, has no numpy.\n\n{start}\n{last}\n"
        f"You have {minutes} minutes. After that your files are graded as they are.\n"
        f"1. By minute {minutes * 2 // 5}, have a book in /work/lane that passes `{check}`. "
        f"Improve it from there.\n"
        f"2. Test ideas with /work/kit/backtest.py, which follows the official engine closely. "
        f"Look at every condition and at several separate years. Small changes to a parameter "
        f"should not change the result much: an idea that needs one exact number is luck.\n"
        f"3. Write NOTES.md: why the idea should work on unseen dates, what you tried, what "
        f"failed. You will need it next round.\n"
        f"4. Stop experiments by minute {minutes * 4 // 5}, run the check once more and finish.\n"
    )


def problems_in(lane: Path, team: str, store: CausalStore) -> list[str]:
    """The kit's own checks plus the strict review. Nothing here executes the team's code."""

    if links := [name for name in KEPT if (lane / name).is_symlink()]:
        return [f"{name} must be a real file, not a link" for name in links]
    symbols = frozenset(store.symbols)
    coins = frozenset(symbol.removesuffix("USDT") for symbol in symbols)
    maximum = design.load()["field"]["maximum_parameters"]
    found = file_problems(lane, FAMILY[team], coins, maximum)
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
        generation = repo.generations_root() / self.design["data"]["visible"]["exam_a"]
        self.store = CausalStore.open(generation, verify=False)
        self.basket = exam.basket_returns(self.store, self.period)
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
        worker = WorkerSpec(
            ROOT / ".venv/bin/python", KIT, "bwrap", cpus=(19,), sdk_package="t62sdk"
        )
        with self.grading, feedback.engine_runs() as runs:
            result = exam.exam(
                strategy, configuration, self.store, self.design, worker=worker, period=self.period
            )
        errors = [
            f"{week.decision_time.date()}: {week.detail or week.status}"
            for week in runs[0].stream.weeks
            if week.status != "valid"
        ]
        return feedback.measure(result, self.basket), errors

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
        problems, attempt, failures, waits, seconds = None, 0, 0, 0, self.seconds
        while True:
            before = {n: (lane / n).read_bytes() for n in FILES if (lane / n).is_file()}
            offset = log.stat().st_size if log.exists() else 0
            code, spent, refused = v65_jail.run_agent(
                stage,
                kit=KIT,
                data=self.mount,
                home=home,
                prompt=prompt(team, number, seconds // 60, problems),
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
            say(f"{team} r{number}: starts, {FAMILY[team]}")
            result = self.play(team, number, home)
            say(
                f"{team} r{number}: valid {result['valid']}, "
                f"{result['research_seconds'] // 60} min, {result['problems'] or result['failed']}"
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
    toolchain()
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
