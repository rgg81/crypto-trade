"""V65's jail with V66's folders and a memory limit. Teams use V65's Python, read-only."""

import run_v63_hermes_tournament as v63
import v65_jail
from v65_jail import Path, run_agent

STAGE = Path.home() / ".top40v66-stage"
v63.STAGE_ROOT = STAGE  # v65_jail sets it to V65's stage, whose agents have their own memories
v63.TEAM_CONFIG_YAML = v63.TEAM_CONFIG_YAML.replace("V65", "V66")

# 2 GB a program; more gives a MemoryError. If memory runs out anyway, a team's program goes first.
LIMIT = ["choom", "-n", "1000", "--", "prlimit", f"--data={2 << 30}", "--"]
_open_jail = v65_jail.jail
v65_jail.jail = lambda *args, **options: [*LIMIT, *_open_jail(*args, **options)]

__all__ = ["STAGE", "run_agent"]
