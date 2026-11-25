"""Task 36, fix rounds 1 and 2: the strict managed crontab block (rulings R-CRON-BLOCK-STRICT and
R-CRON-MARK-CHECKOUT, review C2-a: the crontab as bytes), the monitor runner's lock and timeout and
its FAILED heartbeat (review M4), atomic state files (M7) and the one benchmark label (M9).

Every crontab here is the bench's fake (``TOP40V8_CRONTAB``, first on a ``PATH`` that holds no real
``claude`` or ``uv``), and the real crontab is guarded by the same autouse fixture (imported below,
so it applies here too): ``crontab -l`` byte-identical before and after the module. Each malformed
case holds V6, metals and portfolio lines, and proves they survive byte for byte.

A case is written with ``{B}``, ``{E}`` (this bench's marks, naming its checkout) and ``{ROOT}``
(its checkout), filled in per bench.
"""

# The bench and the crontab guard are pytest fixtures imported by name, then taken as parameters:
# ruff reads that as a redefinition.
# ruff: noqa: F811

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest
from tests.tournament.test_v8_watchdog import (  # noqa: F401 -- fixtures used by name
    MARK_TEXT,
    NOW,
    REARM,
    RUNNER,
    SCRIPTS,
    TEMPLATE,
    WATCHDOG,
    Bench,
    bench,
    crontab_untouched,
    held_elsewhere,
    marks,
    proxy,
    run_script,
    template_checkout,
)

from crypto_trade.tournament.v8 import kit, paper_monitor

HEALTHCHECK = SCRIPTS / "top40v8_paper_healthcheck.py"
# An older line of THIS checkout's (another schedule): well-formed inside the block, replaced.
V8_LINE = "12 * * * * /bin/bash {ROOT}/scripts/top40v8_paper_watchdog.sh >/dev/null 2>&1\n"
# The same script in ANOTHER checkout (R-CRON-MARK-CHECKOUT, review C2-r1): foreign.
OTHER_V8_LINE = "12 * * * * /bin/bash /old/checkout/scripts/top40v8_paper_watchdog.sh >/dev/null\n"
OTHER_CHECKOUT = "/home/x/.worktrees/top40v8-rehearsal"
PORTFOLIO = "*/5 * * * * /home/x/.worktrees/live-v1-parity/scripts/portfolio_engine_watchdog.sh\n"
V6 = "35 1,9,17 * * * /bin/bash /home/x/v6/scripts/top40v6_paper_watchdog.sh >/dev/null 2>&1\n"
METALS = "0 * * * * /home/x/metals/scripts/metalscup_watchdog.sh\n"
OTHERS = PORTFOLIO + V6 + METALS

MALFORMED = {
    # the reviewer's probe P1: a dangling BEGIN, the other projects after it
    "a missing END": "0 3 * * * /usr/bin/true # before\n{B}\n" + V8_LINE + OTHERS,
    "a second BEGIN": "{B}\n" + V8_LINE + "{B}\n{E}\n" + OTHERS,
    "a second END": "{B}\n" + V8_LINE + "{E}\n" + OTHERS + "{E}\n",
    "END before BEGIN": "{E}\n" + OTHERS + "{B}\n" + V8_LINE,
    "a foreign line inside": "{B}\n" + V8_LINE + PORTFOLIO + "{E}\n" + V6 + METALS,
    "a metals line inside": V6 + "{B}\n" + METALS + "{E}\n" + PORTFOLIO,
    "a line naming V8 and V6 inside": "{B}\n"
    + V8_LINE
    + "0 * * * * {ROOT}/scripts/top40v6_vs_top40v8_compare.sh\n"
    + "{E}\n"
    + OTHERS,
    # review C2-r1: the same script, in another checkout, inside this checkout's marks
    "another checkout's line inside": "{B}\n" + OTHER_V8_LINE + "{E}\n" + OTHERS,
    "a line naming this and another checkout inside": "{B}\n"
    + "0 * * * * cd {ROOT} && /old/checkout/scripts/top40v8_paper_job.sh decide\n"
    + "{E}\n"
    + OTHERS,
    "a V8 line naming no checkout inside": "{B}\n"
    + "0 * * * * bash scripts/top40v8_paper_watchdog.sh\n"
    + "{E}\n"
    + OTHERS,
    "a line inside that is not UTF-8": "{B}\n"
    + V8_LINE.rstrip("\n")
    + " # caf\udce9\n{E}\n"
    + OTHERS,
    "a line inside with a CR": "{B}\n" + V8_LINE.replace("\n", "\r\n") + "{E}\n" + OTHERS,
    "a BEGIN with a trailing space": "{B} \n" + V8_LINE + "{E}\n" + OTHERS,
    "a BEGIN with a trailing CR": "{B}\r\n" + V8_LINE + "{E}\n" + OTHERS,
    "a mark in another case": "{b}\n" + V8_LINE + "{E}\n" + OTHERS,
    "a mark naming no checkout": f"# BEGIN {MARK_TEXT}\n" + V8_LINE + "{E}\n" + OTHERS,
    # the reviewer's probe: a mark quoted in a comment outside the block (conservative)
    "a mark quoted in a comment": V6 + "# was: {B}\n" + METALS,
}
WHY = {
    "a missing END": "1 BEGIN and 0 END marks",
    "a second BEGIN": "2 BEGIN and 1 END marks",
    "a second END": "1 BEGIN and 2 END marks",
    "END before BEGIN": "END (line 1) before BEGIN (line 5)",
    "a foreign line inside": "is not a V8 line of this checkout",
    "a metals line inside": "is not a V8 line of this checkout",
    "a line naming V8 and V6 inside": "is not a V8 line of this checkout",
    "another checkout's line inside": "is not a V8 line of this checkout",
    "a line naming this and another checkout inside": "is not a V8 line of this checkout",
    "a V8 line naming no checkout inside": "is not a V8 line of this checkout",
    "a line inside that is not UTF-8": "is not a V8 line of this checkout",
    "a line inside with a CR": "is not a V8 line of this checkout",
    "a BEGIN with a trailing space": "carries the mark's text without being a mark",
    "a BEGIN with a trailing CR": "carries the mark's text without being a mark",
    "a mark in another case": "carries the mark's text without being a mark",
    "a mark naming no checkout": "carries the mark's text without being a mark",
    "a mark quoted in a comment": "carries the mark's text without being a mark",
}


def fill(bench: Bench, text: str) -> bytes:
    """A case's crontab for this bench: its marks and its checkout filled in; a lone surrogate
    stands for a byte that is not UTF-8."""

    filled = (
        text.replace("{B}", bench.begin)
        .replace("{E}", bench.end)
        .replace("{b}", bench.begin.lower())
        .replace("{ROOT}", bench.checkout)
    )
    return filled.encode("utf-8", errors="surrogateescape")


def crontab(bench: Bench) -> bytes:
    path = Path(bench.env["FAKE_CRONTAB_FILE"])
    return path.read_bytes() if path.exists() else b""


def install(bench: Bench, text: str | bytes) -> None:
    data = text if isinstance(text, bytes) else fill(bench, text)
    Path(bench.env["FAKE_CRONTAB_FILE"]).write_bytes(data)


def writes(bench: Bench) -> list[str]:
    """Every crontab call that wrote a table (anything but ``-l``)."""

    path = Path(bench.env["FAKE_CRONTAB_CALLS"])
    calls = path.read_text().splitlines() if path.exists() else []
    return [call for call in calls if call != "-l"]


def template(bench: Bench) -> bytes:
    return bench.template.encode()


# ==================================================================================================
# R-CRON-BLOCK-STRICT


@pytest.mark.parametrize("case", list(MALFORMED))
def test_install_refuses_a_malformed_block_and_writes_nothing(bench: Bench, case: str) -> None:
    bench.ready()
    install(bench, MALFORMED[case])
    before = crontab(bench)

    with proxy() as url:
        result = bench.run(REARM, "--install", TOP40V8_PROXY_URL=url)

    assert result.returncode == 7, result.stdout + result.stderr
    assert "REARM REFUSED mode=install" in result.stdout
    assert crontab(bench) == before, "every other project's line survives byte for byte"
    assert writes(bench) == [], "nothing was written"
    state = json.loads((bench.logs / "v8_rearm_state.json").read_text())
    assert state["state"] == "REFUSED"
    assert WHY[case] in state["detail"] and "Repair the crontab by hand" in state["detail"]
    assert not list(bench.logs.glob("v8_crontab.before-install.*")), "no write, no backup"
    assert "Traceback" not in result.stdout + result.stderr


@pytest.mark.parametrize("case", list(MALFORMED))
def test_the_check_names_a_malformed_block(bench: Bench, case: str) -> None:
    bench.ready()
    install(bench, MALFORMED[case])

    result = bench.run(REARM)

    assert result.returncode == 4, result.stdout + result.stderr
    assert "REARM CRON-DRIFT mode=check" in result.stdout
    assert "malformed" in result.stdout and "--install refuses it" in result.stdout
    assert WHY[case] in bench.rearm_state["detail"]
    assert writes(bench) == []


@pytest.mark.parametrize("tail", ["\n", ""], ids=["a final newline", "no final newline"])
def test_install_replaces_the_block_in_place(bench: Bench, tail: str) -> None:
    """The template goes where the block was: before it and after it, every line in order, byte
    for byte -- the last line's final newline (or its absence) included."""

    bench.ready()
    before = V6 + METALS + "{B}\n" + V8_LINE + "{E}\n" + PORTFOLIO.rstrip("\n")
    install(bench, before + tail)

    with proxy() as url:
        result = bench.run(REARM, "--install", TOP40V8_PROXY_URL=url)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "installed in place" in result.stdout
    expected = (V6 + METALS).encode() + template(bench) + (PORTFOLIO.rstrip("\n") + tail).encode()
    assert crontab(bench) == expected


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (OTHERS.rstrip("\n"), OTHERS),  # the last line has no newline: the one byte added
        (OTHERS, OTHERS),  # it has one: nothing added, no blank line
        ("", ""),  # no crontab at all
    ],
    ids=["no final newline", "a final newline", "empty"],
)
def test_install_without_a_block_appends_it_after_the_last_line(
    bench: Bench, before: str, after: str
) -> None:
    bench.ready()
    install(bench, before)

    with proxy() as url:
        result = bench.run(REARM, "--install", TOP40V8_PROXY_URL=url)

    assert result.returncode == 0, result.stdout + result.stderr
    assert crontab(bench) == after.encode() + template(bench)


def test_an_install_that_does_not_verify_is_rolled_back(bench: Bench, tmp_path: Path) -> None:
    """The write went wrong (here: crontab lost the table's first line, once). The re-read shows a
    line outside the block changed, so the saved table is restored, and the run is REFUSED."""

    bench.ready()
    install(bench, OTHERS)

    with proxy() as url:
        result = bench.run(
            REARM, "--install", TOP40V8_PROXY_URL=url, FAKE_CRONTAB_MANGLE_ONCE=str(tmp_path / "x")
        )

    assert result.returncode == 7, result.stdout + result.stderr
    assert "did not verify" in result.stdout and "was restored" in result.stdout
    assert crontab(bench) == OTHERS.encode()
    assert len(writes(bench)) == 2, "the install, then the restore"


def test_a_v8_line_inside_the_block_is_replaced_and_a_template_comment_is_kept(
    bench: Bench,
) -> None:
    """An older block of this checkout (its line, a template comment line, a blank line) is
    well-formed."""

    bench.ready()
    comment = bench.template.splitlines()[1] + "\n"
    install(bench, V6 + "{B}\n" + comment + "\n" + V8_LINE + "{E}\n" + METALS)

    with proxy() as url:
        result = bench.run(REARM, "--install", TOP40V8_PROXY_URL=url)

    assert result.returncode == 0, result.stdout + result.stderr
    assert crontab(bench) == V6.encode() + template(bench) + METALS.encode()


@pytest.mark.parametrize(
    ("text", "state"),
    [
        ("", "ABSENT"),
        (OTHERS, "ABSENT"),
        (OTHERS + "{template}", "INSTALLED"),
        (V6 + "{template}" + METALS, "INSTALLED"),
        (V6 + "{B}\n" + V8_LINE + "{E}\n", "DRIFT"),
        ("{OTHER}" + OTHERS, "FOREIGN"),
        ("{template}" + "{OTHER}", "FOREIGN"),
    ],
)
def test_the_block_judgement(text: str, state: str) -> None:
    root = Path(template_checkout())
    body = TEMPLATE.read_text()
    other = body.replace(template_checkout(), OTHER_CHECKOUT)
    begin, end = marks(root)
    filled = (
        text.replace("{template}", body)
        .replace("{OTHER}", other)
        .replace("{B}", begin)
        .replace("{E}", end)
        .replace("{ROOT}", str(root))
    )
    block = paper_monitor.cron_block(filled.encode(), TEMPLATE.read_bytes(), root)

    assert block.state == state
    if state == "FOREIGN":
        assert block.merged is None and block.outside is None
        assert OTHER_CHECKOUT in block.detail
    else:
        assert block.merged is not None and block.merged.count(begin.encode()) == 1


def test_the_checkout_path_neither_makes_nor_breaks_a_v8_line(tmp_path: Path) -> None:
    """A checkout whose own path holds "top40v8" and a foreign word: its own line is still its own,
    and a line that names nothing of V8 but the checkout path is still not a V8 line."""

    root = tmp_path / "portfolio_top40v8_metals" / "checkout"
    root.mkdir(parents=True)
    body = TEMPLATE.read_text().replace(template_checkout(), str(root.resolve()))
    begin, end = marks(root.resolve())

    def judge(line: str) -> str:
        crontab = f"{begin}\n{line}\n{end}\n".encode()
        return paper_monitor.cron_block(crontab, body.encode(), root).state

    assert judge(f"12 * * * * /bin/bash {root.resolve()}/scripts/top40v8_paper_watchdog.sh") == (
        "DRIFT"
    )
    assert judge(f"0 * * * * {root.resolve()}/scripts/backup.sh") == "MALFORMED"


# ==================================================================================================
# review C2-a: the crontab is bytes -- every foreign byte kept, the verify byte-exact

CR_FOREIGN = (V6 + METALS + PORTFOLIO).replace("\n", "\r\n")
EDGES = {
    # (crontab before, the bytes before the template, the bytes after it)
    "CRLF foreign lines, no block": (CR_FOREIGN, CR_FOREIGN, ""),
    "CRLF foreign lines around an LF block": (
        V6.replace("\n", "\r\n") + "{B}\n" + V8_LINE + "{E}\n" + METALS.replace("\n", "\r\n"),
        V6.replace("\n", "\r\n"),
        METALS.replace("\n", "\r\n"),
    ),
    "a lone CR inside a foreign command": (
        "0 1 * * * printf 'a\rb' >/dev/null\n" + METALS,
        "0 1 * * * printf 'a\rb' >/dev/null\n" + METALS,
        "",
    ),
    "a lone CR ending the last line": (
        METALS + "0 2 * * * true\r",
        METALS + "0 2 * * * true\r\n",
        "",
    ),
    "a byte that is not UTF-8 in a foreign line": (
        V6.rstrip("\n") + " # caf\udce9\n" + METALS,
        V6.rstrip("\n") + " # caf\udce9\n" + METALS,
        "",
    ),
    "a U+2028 in a foreign comment": (
        V6.rstrip("\n") + " # x y\n" + METALS,
        V6.rstrip("\n") + " # x y\n" + METALS,
        "",
    ),
    "a NUL in a foreign line": ("0 3 * * * true # \x00\n" + V6, "0 3 * * * true # \x00\n" + V6, ""),
    "no final newline after the block": (
        V6 + "{template}" + METALS.rstrip("\n"),
        V6,
        METALS.rstrip("\n"),
    ),
}


@pytest.mark.parametrize("case", list(EDGES))
def test_install_keeps_every_foreign_byte(bench: Bench, case: str) -> None:
    """The reviewer's probes on the fake crontab: the table after the install is exactly the
    foreign bytes before the block, the template, and the foreign bytes after it -- a CRLF, a lone
    CR, a byte that is not UTF-8, a U+2028, a NUL or a missing final newline untouched."""

    bench.ready()
    before, head, tail = (text.replace("{template}", bench.template) for text in EDGES[case])
    install(bench, before)

    with proxy() as url:
        result = bench.run(REARM, "--install", TOP40V8_PROXY_URL=url)

    assert result.returncode == 0, result.stdout + result.stderr
    assert bench.rearm_state["state"] == "ARMED"
    assert crontab(bench) == fill(bench, head) + template(bench) + fill(bench, tail)
    backup = next(bench.logs.glob("v8_crontab.before-install.*.txt"))
    assert backup.read_bytes() == fill(bench, before), "the saved table is the one read, exactly"


def test_a_verify_sees_a_rewritten_line_ending(bench: Bench, tmp_path: Path) -> None:
    """The write dropped every CR (once): to a text comparison nothing changed, to the byte-exact
    verify a foreign line did. The saved table is restored, byte for byte, and the run REFUSED."""

    bench.ready()
    install(bench, CR_FOREIGN)

    with proxy() as url:
        result = bench.run(
            REARM,
            "--install",
            TOP40V8_PROXY_URL=url,
            FAKE_CRONTAB_STRIP_CR_ONCE=str(tmp_path / "x"),
        )

    assert result.returncode == 7, result.stdout + result.stderr
    assert "did not verify" in result.stdout and "a byte outside the managed block changed" in (
        result.stdout
    )
    assert crontab(bench) == CR_FOREIGN.encode(), "restored with its CRs"
    assert len(writes(bench)) == 2


# ==================================================================================================
# ruling R-CRON-MARK-CHECKOUT: another checkout's block is foreign


def other_block(bench: Bench) -> str:
    """The same template, installed by another checkout: its marks and its paths name it."""

    return bench.template.replace(bench.checkout, OTHER_CHECKOUT)


@pytest.mark.parametrize("ours", [False, True], ids=["theirs alone", "theirs and ours"])
def test_install_never_replaces_another_checkouts_block(bench: Bench, ours: bool) -> None:
    bench.ready()
    text = V6 + other_block(bench) + METALS + (bench.template if ours else "")
    install(bench, text)
    before = crontab(bench)

    with proxy() as url:
        result = bench.run(REARM, "--install", TOP40V8_PROXY_URL=url)

    assert result.returncode == 7, result.stdout + result.stderr
    assert crontab(bench) == before and writes(bench) == []
    state = bench.rearm_state
    assert state["state"] == "REFUSED"
    assert f"the Top-40 V8 block of another checkout: {OTHER_CHECKOUT}" in state["detail"]
    assert (
        "never replaced" in state["detail"]
        and f"this checkout is {bench.checkout}" in (state["detail"])
    )
    assert not list(bench.logs.glob("v8_crontab.before-install.*"))


@pytest.mark.parametrize("ours", [False, True], ids=["theirs alone", "theirs and ours"])
def test_the_check_alerts_on_another_checkouts_block(bench: Bench, ours: bool) -> None:
    bench.ready()
    install(bench, other_block(bench) + (bench.template if ours else "") + OTHERS)

    result = bench.run(REARM)

    assert result.returncode == 4, result.stdout + result.stderr
    assert bench.rearm_state["state"] == "CRON-DRIFT"
    assert OTHER_CHECKOUT in bench.rearm_state["detail"]
    assert "--install refuses it and never replaces it" in bench.rearm_state["detail"]
    assert "REARM CRON-DRIFT mode=check at" in result.stdout and OTHER_CHECKOUT in result.stdout


def test_a_template_copied_to_another_checkout_arms_nothing(bench: Bench) -> None:
    """The bench's template names another checkout (it was copied, or the checkout moved): the
    check cannot judge with it, and the install writes nothing."""

    bench.ready()
    path = bench.root / "tournament" / "top40-v8" / "cron" / "top40v8.crontab"
    path.write_text(other_block(bench))
    install(bench, OTHERS)

    with proxy() as url:
        result = bench.run(REARM, "--install", TOP40V8_PROXY_URL=url)

    assert result.returncode == 6, result.stdout + result.stderr
    assert bench.rearm_state["state"] == "MISSING-SCRIPTS"
    assert f"the template's marks name checkout {OTHER_CHECKOUT}" in bench.rearm_state["detail"]
    assert crontab(bench) == OTHERS.encode() and writes(bench) == []


# ==================================================================================================
# review C2-r2: what cannot be judged is refused with its reason, never a traceback


def _cron_helper(bench: Bench, *args: str) -> tuple[int, str, str]:
    done = run_script(
        [sys.executable, str(HEALTHCHECK), "--root", str(bench.root), "cron", *args], bench.env
    )
    return done.returncode, done.stdout, done.stderr


def test_an_unreadable_crontab_is_refused_without_a_traceback(bench: Bench) -> None:
    code, out, err = _cron_helper(bench, "check", "--current", str(bench.root))  # a directory

    assert code == 3
    assert out.startswith("UNREADABLE\tthe crontab cannot be judged: IsADirectoryError")
    assert "Traceback" not in out + err


UNJUDGEABLE = """import os, subprocess, sys
if "cron" in sys.argv:
    print("UNREADABLE\\tthe crontab cannot be judged: ValueError: a test")
    sys.exit(3)
sys.exit(subprocess.call([sys.executable, os.environ["REAL_HEALTHCHECK"], *sys.argv[1:]]))
"""


@pytest.mark.parametrize("mode", ["--install", "check"])
def test_a_crontab_the_helper_cannot_judge_is_refused(bench: Bench, mode: str) -> None:
    """The helper answers UNREADABLE (here a stand-in for its ``cron`` command; everything else is
    the real healthcheck): the install writes nothing, and the check reports it."""

    bench.ready()
    install(bench, OTHERS)
    helper = bench.root / "unjudgeable.py"
    helper.write_text(UNJUDGEABLE)
    seams = {"TOP40V8_HEALTHCHECK": str(helper), "REAL_HEALTHCHECK": str(HEALTHCHECK)}

    with proxy() as url:
        args = ("--install",) if mode == "--install" else ()
        result = bench.run(REARM, *args, TOP40V8_PROXY_URL=url, **seams)

    state = bench.rearm_state
    assert "the crontab cannot be judged: ValueError: a test" in state["detail"]
    assert crontab(bench) == OTHERS.encode() and writes(bench) == []
    if mode == "--install":
        assert result.returncode == 7 and state["state"] == "REFUSED", result.stdout
        assert "Repair the crontab by hand" in state["detail"]
    else:
        assert result.returncode == 4 and state["state"] == "CRON-DRIFT", result.stdout
        assert "--install refuses it" in state["detail"]


def test_a_template_that_is_not_utf8_is_refused_without_a_traceback(bench: Bench) -> None:
    bad = bench.root / "bad.crontab"
    bad.write_bytes(b"# BEGIN \xff\n")
    install(bench, OTHERS)

    code, out, err = _cron_helper(
        bench, "check", "--current", bench.env["FAKE_CRONTAB_FILE"], "--template", str(bad)
    )

    assert code == 3 and out.startswith("UNUSABLE-TEMPLATE\tthe template is not UTF-8")
    assert "Traceback" not in out + err


def test_the_merge_writes_bytes(bench: Bench, tmp_path: Path) -> None:
    """The helper's ``merge`` writes the merged table as bytes: a foreign byte that is not UTF-8
    and a CRLF come out as they went in."""

    current = tmp_path / "current"
    current.write_bytes(b"0 1 * * * true # caf\xe9\r\n")
    out = tmp_path / "next"

    code, stdout, _ = _cron_helper(bench, "merge", "--current", str(current), "--out", str(out))

    assert code == 0, stdout
    assert out.read_bytes() == b"0 1 * * * true # caf\xe9\r\n" + template(bench)


# ==================================================================================================
# review M4: the monitor runner's lock, its timeout, and a FAILED heartbeat


# The obsolete CLI-session lock/timeout cases are replaced by the Python monitor's actual
# lock, facts-timeout, report-publication and completion-state tests in test_v8_monitor_review.


def _failed_heartbeat(bench: Bench) -> None:
    (bench.logs / "v8_monitor_state.json").write_text(json.dumps({"state": "FAILED", "exit": 127}))


def test_the_watchdog_reports_a_monitor_that_keeps_failing(bench: Bench) -> None:
    """The reviewer's probe P5: a fresh heartbeat that says FAILED is not a healthy monitor."""

    bench.ready()
    _failed_heartbeat(bench)

    result = bench.run()

    assert result.returncode == 0
    assert any(a.startswith("MONITOR-FAILED(") for a in bench.state["alerts"]), bench.state
    (bench.logs / "v8_monitor_state.json").write_text(json.dumps({"state": "RAN", "exit": 0}))
    bench.run()
    assert not any(a.startswith("MONITOR-") for a in bench.state["alerts"])


def test_the_healthcheck_reports_a_monitor_that_keeps_failing(bench: Bench) -> None:
    bench.ready()
    _failed_heartbeat(bench)
    now = pd.Timestamp.now(tz="UTC")

    done = run_script(
        [
            sys.executable,
            str(HEALTHCHECK),
            "--root",
            str(bench.root),
            "--now",
            now.isoformat(),
            "report",
            "--json",
        ],
        bench.env,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    classes = json.loads(done.stdout)["field"]["classes"]
    assert "MONITOR-FAILED(its last run: FAILED, exit 127)" in classes


# ==================================================================================================
# review M7: every state file is written whole (a temporary file and a rename)


@pytest.mark.parametrize(
    ("script", "target"),
    [
        (WATCHDOG, "$STATE_JSON"),
        (SCRIPTS / "top40v8_paper_job.sh", "$STATE_JSON"),
        (REARM, "$STATE_JSON"),
        (WATCHDOG, "$RUNNING_JSON"),
        (SCRIPTS / "top40v8_paper_job.sh", "$RUNNING_JSON"),
    ],
)
def test_state_files_are_written_atomically(script: Path, target: str) -> None:
    text = script.read_text()
    assert f'>"{target}"' not in text and f"> {target}" not in text, "never written in place"
    assert re.search(rf'mv -f "[^"]+" "\{target}"', text), "renamed into place"


RMWORK_CRONTAB = """#!/usr/bin/env bash
# A crontab that fails after taking the re-arm check's scratch directory with it: the check's
# next write there fails, outside any guarded path (an unexpected abort).
rm -rf "$TOP40V8_ROOT"/logs/.v8_rearm.*
exit 1
"""


@pytest.mark.parametrize("runner", ["watchdog", "decide", "rearm"])
def test_an_unexpected_abort_still_publishes_a_failed_state(
    bench: Bench, tmp_path: Path, runner: str
) -> None:
    """Task 36 polish (N1): under set -e an unexpected failure ended a run with no state file at
    all, the previous outcome left ageing. The abort trap publishes FAILED with the run's exit
    code and the failing line, atomically, as every other state."""

    bench.ready()
    if runner == "rearm":
        fake = tmp_path / "rmwork-crontab"
        fake.write_text(RMWORK_CRONTAB)
        fake.chmod(0o755)
        script, args, state, overrides = (
            REARM,
            (),
            "v8_rearm_state.json",
            {"TOP40V8_CRONTAB": str(fake)},
        )
    else:  # the paper directory is not writable: its lock file cannot be opened
        bench.paper.chmod(0o555)
        script = WATCHDOG if runner == "watchdog" else SCRIPTS / "top40v8_paper_job.sh"
        args = () if runner == "watchdog" else ("decide",)
        state = "v8_watchdog_state.json" if runner == "watchdog" else "v8_decide_state.json"
        overrides = {}
    previous = bench.logs / state
    previous.unlink(missing_ok=True)
    try:
        result = bench.run(script, *args, **overrides)
    finally:
        bench.paper.chmod(0o755)
    evidence = f"exit {result.returncode}\nstdout: {result.stdout}\nstderr: {result.stderr}"
    assert result.returncode == FAILED_EXIT[runner], evidence
    body = json.loads(previous.read_text())
    assert body["state"] == "FAILED", evidence
    assert body["exit"] == result.returncode
    assert "aborted before it could publish" in body["detail"] and "line " in body["detail"]
    assert not list(bench.logs.glob(".v8_*")), "no temporary file is left behind"


FAILED_EXIT = {"watchdog": 11, "decide": 5, "rearm": 8}  # each runner's EXIT_FAILED
STATE_FILES = {
    "watchdog": "v8_watchdog_state.json",
    "decide": "v8_decide_state.json",
    "rearm": "v8_rearm_state.json",
}
PREVIOUS_STATE = (
    '{"at": "earlier", "state": "TICKED", "exit": 0, "detail": "the last real outcome"}\n'
)
FAKE_SYNC = """#!/usr/bin/env bash
# A sync that loses the write it should make durable (FAKE_SYNC_MODE): fails, empties the file,
# leaves half a JSON object, or a JSON object that names no state.
file="${@: -1}"
case "$FAKE_SYNC_MODE" in
fail) exit 1 ;;
empty) : >"$file" ;;
garbage) printf '{' >"$file" ;;
nostate) printf '{"at": "x"}' >"$file" ;;
esac
exit 0
"""


def _runner(runner: str) -> tuple[Path, tuple[str, ...]]:
    return {
        "watchdog": (WATCHDOG, ()),
        "decide": (SCRIPTS / "top40v8_paper_job.sh", ("decide",)),
        "rearm": (REARM, ()),
    }[runner]


def _assert_previous_state_kept(bench: Bench, runner: str, result, written_at: float) -> None:
    evidence = f"exit {result.returncode}\nstdout: {result.stdout}\nstderr: {result.stderr}"
    previous = bench.logs / STATE_FILES[runner]
    assert result.returncode == FAILED_EXIT[runner], evidence
    assert "STATE-UNWRITTEN" in result.stderr and "previous state is kept" in result.stderr
    assert previous.read_text() == PREVIOUS_STATE, "the previous state is untouched"
    assert previous.stat().st_mtime == written_at, "no fresh-looking heartbeat"
    assert not list(bench.logs.glob(".v8_*")), "no temporary file is left behind"


def _previous_state(bench: Bench, runner: str) -> float:
    path = bench.logs / STATE_FILES[runner]
    path.write_text(PREVIOUS_STATE)
    os.utime(path, (1_700_000_000, 1_700_000_000))
    return path.stat().st_mtime


@pytest.mark.parametrize("runner", ["watchdog", "decide", "rearm"])
def test_a_full_disk_never_replaces_the_previous_state(bench: Bench, runner: str) -> None:
    """Polish fix round 1 (I1): with every file write failing (``ulimit -f 0``, SIGXFSZ ignored:
    EFBIG, as on a full disk) the run's publish -- and its abort trap's FAILED -- cannot be
    written. The previous state file stays exactly as it was (content and mtime), no temporary
    file is left, and the run exits with its FAILED code, saying so on stderr."""

    bench.ready()
    written_at = _previous_state(bench, runner)
    script, args = _runner(runner)
    full = 'trap "" XFSZ; ulimit -f 0; exec bash "$0" "$@"'
    result = run_script(["bash", "-c", full, str(script), *args], bench.env)
    _assert_previous_state_kept(bench, runner, result, written_at)


@pytest.mark.parametrize("mode", ["fail", "empty", "garbage", "nostate"])
@pytest.mark.parametrize("runner", ["watchdog", "decide", "rearm"])
def test_a_state_write_that_does_not_verify_is_never_published(
    bench: Bench, runner: str, mode: str
) -> None:
    """Polish fix round 1 (I1): the state file is renamed into place only once its temporary file
    is fsynced, non-empty and parses as a JSON object naming a state. A sync that fails or loses
    the bytes is refused at each check: the previous state stays and no temporary is left."""

    bench.ready()
    fake = bench.home / ".local" / "bin" / "sync"
    fake.write_text(FAKE_SYNC)
    fake.chmod(0o755)
    written_at = _previous_state(bench, runner)
    script, args = _runner(runner)
    result = bench.run(script, *args, FAKE_SYNC_MODE=mode)
    _assert_previous_state_kept(bench, runner, result, written_at)


@pytest.mark.parametrize("runner", ["watchdog", "decide", "rearm"])
def test_multibyte_helper_detail_preserves_the_actual_outcome(bench: Bench, runner: str) -> None:
    """Byte clipping a UTF-8 character must not turn MISSING-SCRIPTS into a failed state write."""

    health = bench.root / "utf8-health.py"
    health.write_text('print("x" * 399 + "µ end"); raise SystemExit(1)\n')
    script, args = _runner(runner)
    result = subprocess.run(
        ["bash", str(script), *args],
        # at the bench's clock, inside the watchdog's T+8..T+55 window: at the wall clock the
        # test failed whenever it ran outside it (R-TEST-WALL-CLOCK)
        env={
            **bench.env,
            "TOP40V8_HEALTHCHECK": str(health),
            "TOP40V8_NOW_S": str(int(NOW.timestamp())),
        },
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 6, repr(result.stderr)
    state = json.loads((bench.logs / STATE_FILES[runner]).read_text(encoding="utf-8"))
    assert state["state"] == "MISSING-SCRIPTS" and state["exit"] == 6
    assert "cannot read the field" in state["detail"]
    result.stdout.decode("utf-8")


@pytest.mark.parametrize("runner", ["watchdog", "decide", "rearm"])
def test_unwritten_state_is_visible_in_the_persistent_log(bench: Bench, runner: str) -> None:
    """Cron discards stderr; a failed state publication must also appear in the runner's log."""

    bench.ready()
    fake = bench.home / ".local" / "bin" / "sync"
    fake.write_text(FAKE_SYNC)
    fake.chmod(0o755)
    written_at = _previous_state(bench, runner)
    script, args = _runner(runner)
    result = bench.run(script, *args, FAKE_SYNC_MODE="fail")
    _assert_previous_state_kept(bench, runner, result, written_at)
    log = bench.logs / f"v8_{runner}.log"
    assert "STATE-UNWRITTEN" in log.read_text()


@pytest.mark.parametrize("runner", ["watchdog", "decide", "rearm"])
def test_a_finished_run_leaves_no_running_record_or_scratch(bench: Bench, runner: str) -> None:
    """The one EXIT trap also does what each runner's own did (its CLEANUP list): the running
    record (``logs/v8_<name>_running.json``) and the re-arm check's scratch directory are gone
    when the run ends, whatever its state."""

    bench.ready()
    script = {"watchdog": WATCHDOG, "decide": SCRIPTS / "top40v8_paper_job.sh", "rearm": REARM}
    args = ("decide",) if runner == "decide" else ()
    result = bench.run(script[runner], *args)
    evidence = f"exit {result.returncode}\nstdout: {result.stdout}\nstderr: {result.stderr}"
    assert result.stdout.strip(), evidence  # it ran and said what it found
    assert not list(bench.logs.glob("v8_*_running.json")), evidence
    assert not list(bench.logs.glob(".v8_*")), evidence


def test_a_watchdog_state_is_never_seen_half_written(bench: Bench) -> None:
    """While the watchdog runs over and over, every read of its state file parses."""

    bench.ready()
    reads = 0
    for _ in range(3):
        bench.run()
        reads += 1
        json.loads((bench.logs / "v8_watchdog_state.json").read_text())
    assert reads == 3
    assert not [p for p in bench.logs.iterdir() if p.name.startswith(".v8_watchdog_state.")]


# ==================================================================================================
# review M9: one benchmark label


@pytest.mark.parametrize("name", ["top40v8_paper_digest.py", "top40v8_desk_tearsheets.py"])
def test_the_reports_use_kits_own_benchmark_label(name: str) -> None:
    path = SCRIPTS / name
    spec = importlib.util.spec_from_file_location(f"t36_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]

    assert module.REFERENCE_LABEL is kit.BENCHMARK_LABEL
    assert 'REFERENCE_LABEL = "' not in path.read_text(), "no second literal"


def test_the_digest_writes_only_its_fixed_report(bench: Bench) -> None:
    done = run_script(
        [
            sys.executable,
            str(SCRIPTS / "top40v8_paper_digest.py"),
            "--root",
            str(bench.root),
            "--report",
        ],
        bench.env,
    )

    assert done.returncode == 0, done.stdout + done.stderr
    assert (
        (bench.root / paper_monitor.DIGEST_REPORT).read_text().startswith("Top-40 V8 paper desks")
    )
    bad = run_script(
        [sys.executable, str(SCRIPTS / "top40v8_paper_digest.py"), "--out", str(bench.root / "x")],
        {**bench.env},
    )
    assert bad.returncode == 2 and not (bench.root / "x").exists(), "no --out any more"
