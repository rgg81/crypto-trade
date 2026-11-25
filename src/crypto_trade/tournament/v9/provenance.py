"""Complete data-build provenance, bound to executed stage receipts and one code identity.

Production activation requires every stage in build_chain.STAGES. A final restamp or a partial
rebuild cannot obtain a valid manifest. The organizer retains authority over its own machine.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from crypto_trade.tournament.v9 import kit_build, snapshot, store
from crypto_trade.tournament.v9.policy import POLICY, Policy, policy_sha256
from crypto_trade.tournament.v9.windows import utc

SCHEMA = "top40-v9-build-v2"
SUFFIX = ".build.json"
KEYS = frozenset({"schema", "generation_id", "policy_sha256", "commit", "built_at", "stage_chain"})
POLICY_FILE = Path("src") / "crypto_trade" / "tournament" / "v9" / "policy.py"
BUILD_SCRIPT = Path("scripts") / "top40v9_build.py"
# what a build runs, which must be clean when its manifest is recorded
CLEAN_PATHS = (Path("src"), BUILD_SCRIPT, Path("pyproject.toml"), Path("uv.lock"))
# the build code, which must not differ between the build commit and HEAD
BUILD_CODE = CLEAN_PATHS
_COMMIT = re.compile(r"[0-9a-f]{40}")


class ProvenanceError(RuntimeError):
    """A build manifest that cannot be written or read as asked."""


def manifest_path(generation_dir: Path) -> Path:
    """Where ``generation_dir``'s build manifest lies: beside it, ``<generation>.build.json``."""

    generation_dir = Path(generation_dir)
    return generation_dir.with_name(generation_dir.name + SUFFIX)


def write_build_manifest(
    generation_dir: Path,
    *,
    commit: str,
    built_at: str | None = None,
    stage_chain: dict | None = None,
) -> Path:
    """Write ``generation_dir``'s build manifest once (0444): the generation must verify, and is
    named by its own id and policy. ``ProvenanceError`` on an existing manifest or a bad commit."""

    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise ProvenanceError(f"a build commit is 40 lowercase hex digits, not {commit!r}")
    try:
        manifest = snapshot.verify_generation(Path(generation_dir))
    except (store.GenerationError, OSError, ValueError) as error:
        raise ProvenanceError(f"{generation_dir} does not verify: {error}") from None
    if manifest.get("kind") != "generation":
        raise ProvenanceError(f"{generation_dir} is a {manifest.get('kind')}, not a generation")
    body = {
        "schema": SCHEMA,
        "generation_id": manifest["id"],
        "policy_sha256": manifest["policy_sha256"],
        "commit": commit,
        "stage_chain": stage_chain,
        "built_at": built_at or dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    path = manifest_path(generation_dir)
    data = (json.dumps(body, indent=2, sort_keys=True) + "\n").encode()
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o444)
    except FileExistsError:
        raise ProvenanceError(f"{path} exists: a build manifest is written once") from None
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    return path


def unclean(repo: Path) -> list[str]:
    """Every line ``git status --porcelain=v1 --untracked-files=all`` prints over
    :data:`CLEAN_PATHS` in the checkout ``repo``: a file modified, staged, deleted, renamed or
    untracked there. ``ProvenanceError`` when git cannot say."""

    done = _git(
        repo,
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--",
        *(path.as_posix() for path in CLEAN_PATHS),
    )
    if done.returncode != 0:
        raise ProvenanceError(
            f"git status cannot read the checkout {repo}: {done.stderr.decode(errors='replace')}"
        )
    return [line for line in done.stdout.decode(errors="replace").splitlines() if line.strip()]


def record_build(
    generation_dir: Path, *, src: Path = kit_build.SRC_ROOT, chain: Path | None = None
) -> Path:
    """The build pipeline's last step: the build manifest naming ``HEAD``, refused unless the
    checkout ``src`` belongs to is clean (:func:`unclean` prints nothing)."""

    repo = Path(src).parent
    dirty = unclean(repo)
    if dirty:
        raise ProvenanceError(
            f"the build code is not committed ({len(dirty)} not clean): "
            + "; ".join(line.strip() for line in dirty[:20])
            + (" ..." if len(dirty) > 20 else "")
        )
    head = _git(repo, "rev-parse", "HEAD")
    if head.returncode != 0:
        raise ProvenanceError(f"{repo} has no commit to name: {head.stderr.decode().strip()}")
    from crypto_trade.tournament.v9 import build_chain

    if chain is None:
        raise ProvenanceError("a complete executed stage chain is required; use build pipeline")
    try:
        proof = build_chain.verify(
            chain, generation=generation_dir, identity=build_chain.current_identity(repo)
        )
    except (build_chain.BuildChainError, OSError, ValueError) as error:
        raise ProvenanceError(str(error)) from None
    return write_build_manifest(
        generation_dir, commit=head.stdout.decode().strip(), stage_chain=proof
    )


def read_build_manifest(generation_dir: Path) -> dict:
    """The build manifest beside ``generation_dir``; ``ProvenanceError`` when it is missing or
    malformed."""

    path = manifest_path(generation_dir)
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ProvenanceError(
            f"{Path(generation_dir).name} has no build manifest ({path.name}): build it with the "
            "build pipeline, then record its provenance (R-REBUILD-PROVENANCE)"
        ) from None
    except (OSError, ValueError) as error:
        raise ProvenanceError(f"{path} does not read: {error}") from None
    if not isinstance(body, dict) or set(body) != KEYS or body.get("schema") != SCHEMA:
        raise ProvenanceError(f"{path} is not a {SCHEMA} build manifest")
    if not isinstance(body.get("commit"), str) or not _COMMIT.fullmatch(body["commit"]):
        raise ProvenanceError(f"{path} names no commit")
    return body


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603 - fixed argv
        ["git", "-C", str(repo), *args],  # noqa: S607
        capture_output=True,
        timeout=60,
        check=False,
    )


def scoring_window_problems(
    generation_dir: Path, *, policy: Policy = POLICY, manifest: dict | None = None
) -> list[str]:
    """Production scoring needs the exact warmup-to-holdout-end grid; calibration may use less.

    ``manifest`` may be supplied only by a caller that has already verified the generation.
    No observations or performance statistics are read by this metadata check.
    """
    try:
        body = snapshot.verify_generation(generation_dir) if manifest is None else manifest
        if body.get("kind") != "generation":
            return ["scoring data must be a generation"]
        if store.parse_time(body.get("start")) != utc(
            policy.windows.warmup_start
        ) or store.parse_time(body.get("end")) != utc(policy.windows.catchup_start):
            return [
                "the scoring generation must cover the complete policy window "
                f"[{policy.windows.warmup_start}, {policy.windows.catchup_start}); "
                f"got [{body.get('start')}, {body.get('end')})"
            ]
    except (store.GenerationError, OSError, ValueError, KeyError, TypeError) as error:
        return [f"the scoring generation does not verify: {error}"]
    return []


def provenance_problems(
    generation_dir: Path,
    *,
    policy: Policy = POLICY,
    repo: Path = kit_build.REPO_ROOT,
    check_commit: bool = True,
) -> list[str]:
    """Why ``generation_dir`` may not be bound by an amendment (empty: it may) -- see the module
    docstring. ``check_commit`` false skips the git checks (a scratch tree that is no checkout:
    tests only, as ``require_committed`` does)."""

    try:
        body = read_build_manifest(generation_dir)
    except ProvenanceError as error:
        return [str(error)]
    try:
        manifest = snapshot.verify_generation(Path(generation_dir))
    except (store.GenerationError, OSError, ValueError) as error:
        return [f"{generation_dir} does not verify: {error}"]
    problems = []
    sources = manifest.get("sources")
    if not isinstance(sources, dict):
        problems.append("the generation has malformed source metadata")
    elif "rehearsal" in sources:
        problems.append("synthetic rehearsal data never qualifies as a production build")
    from .oi_scope import metadata_problems

    problems.extend(
        metadata_problems(
            manifest.get("oi_scope"), start=manifest.get("start"), end=manifest.get("end")
        )
    )
    if body["generation_id"] != manifest.get("id"):
        problems.append("the build manifest names another generation")
    wanted = policy_sha256(policy)
    if body["policy_sha256"] != manifest.get("policy_sha256") or body["policy_sha256"] != wanted:
        problems.append(
            "the build manifest, the generation and the policy in force do not agree on the policy"
        )
    if not check_commit:
        return problems
    from crypto_trade.tournament.v9 import build_chain

    held = body.get("stage_chain")
    try:
        if not isinstance(held, dict):
            raise build_chain.BuildChainError("missing complete stage chain")
        actual_chain = build_chain.verify(Path(held["path"]), generation=generation_dir)
        if actual_chain != held or held["identity"]["commit"] != body["commit"]:
            raise build_chain.BuildChainError("stage chain is not bound to this build manifest")
        current = build_chain.current_identity(repo)
        frozen = held["identity"]
        if {k: v for k, v in current.items() if k != "commit"} != {
            k: v for k, v in frozen.items() if k != "commit"
        }:
            raise build_chain.BuildChainError(
                "current source, lock, project or policy differs from build"
            )
    except (build_chain.BuildChainError, OSError, ValueError, KeyError, TypeError) as error:
        problems.append(f"stage provenance: {error}")
    commit = body["commit"]
    if _git(repo, "cat-file", "-e", f"{commit}^{{commit}}").returncode != 0:
        return [*problems, f"the build commit {commit[:12]} is not in this repository"]
    if _git(repo, "merge-base", "--is-ancestor", commit, "HEAD").returncode != 0:
        problems.append(f"the build commit {commit[:12]} is not in this branch (not before HEAD)")
    built = _git(repo, "show", f"{commit}:{POLICY_FILE.as_posix()}")
    try:
        now = (Path(repo) / POLICY_FILE).read_bytes()
    except OSError as error:
        return [*problems, f"the policy in force cannot be read: {error}"]
    if built.returncode != 0 or built.stdout != now:
        problems.append(
            f"the build commit {commit[:12]} does not contain the policy in force (its "
            f"{POLICY_FILE.name} is another): rebuild at or after the policy change"
        )
    changed = _git(
        repo, "diff", "--name-only", commit, "HEAD", "--", *(path.as_posix() for path in BUILD_CODE)
    )
    names = changed.stdout.decode(errors="replace").split()
    if changed.returncode != 0 or names:
        problems.append(
            f"the build code changed since the build commit {commit[:12]} -- "
            + (", ".join(names) if names else "git diff failed")
            + ": rebuild the generation at HEAD"
        )
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    """``record <generation>``: the build pipeline's last step (:func:`record_build`)."""

    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 3 or args[0] != "record":
        print(
            "usage: python -m crypto_trade.tournament.v9.provenance record <generation> "
            "<stage-chain>"
        )
        return 2
    try:
        path = record_build(Path(args[1]), chain=Path(args[2]))
    except ProvenanceError as error:
        print(f"REFUSED: {error}", file=sys.stderr)
        return 3
    print(f"recorded {path}")
    return 0


__all__ = [
    "BUILD_CODE",
    "BUILD_SCRIPT",
    "CLEAN_PATHS",
    "KEYS",
    "POLICY_FILE",
    "SCHEMA",
    "SUFFIX",
    "ProvenanceError",
    "manifest_path",
    "provenance_problems",
    "read_build_manifest",
    "record_build",
    "scoring_window_problems",
    "unclean",
    "write_build_manifest",
]


if __name__ == "__main__":
    sys.exit(main())
