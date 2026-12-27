"""V65's jail with V66's folders. Teams use the Python that V65 installed, read-only."""

import run_v63_hermes_tournament as v63
from v65_jail import Path, run_agent

STAGE = Path.home() / ".top40v66-stage"
v63.STAGE_ROOT = STAGE  # v65_jail sets it to V65's stage, whose agents have their own memories
v63.TEAM_CONFIG_YAML = v63.TEAM_CONFIG_YAML.replace("V65", "V66")

__all__ = ["STAGE", "run_agent"]
