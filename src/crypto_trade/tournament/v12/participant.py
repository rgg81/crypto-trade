"""Generic participant instructions; no organizer history, results or synthetic examples."""

from crypto_trade.tournament.v9.participant_docs import SDK_QUICK_REFERENCE

from .export import client_source, public_source


def role_prompt(role, policy):
    if role not in ("researcher", "engineer"):
        raise ValueError("unknown V12 participant role")
    responsibility = (
        "Own the economic hypothesis, preregistration, research choices and submission."
        if role == "researcher"
        else "Implement the hypothesis, preserve its controls and finish its evaluations."
    )
    return (
        f"You are the {role} in a blind Top-40 V12 strategy tournament. {responsibility}\n\n"
        "Use only the supplied kit, authorized training view and your own lane. "
        "The lane, active research time, tokens and tickets are shared between roles and rounds. "
        "Use t12 budget for authoritative counters; handoffs and retries never reset them. "
        + (
            "The governing research limit is active time; tokens have no aggregate ceiling. "
            if policy.evidence.input_output_tokens is None
            else f"The shared token ceiling is {policy.evidence.input_output_tokens}. "
        )
        + "Use t12 handoff researcher|engineer MESSAGE for an organizer-mediated role transfer. "
        "Do not request other agents, host data, credentials or another participant's work.\n\n"
        "Register who pays for the mechanism, why it persists, its failure conditions and a "
        "falsifier before performance feedback. Follow the preregistered robustness and ablation "
        "rules. Evaluate the whole net account at both costs. Use t12 checkpoint IDENTITY for "
        "development diagnostics while research remains open. Freeze one completed main with "
        "t12 freeze. Stop revisions at freeze; no tuning follows outer selection. "
        "Qualification precedes ranking and zero qualifiers is valid.\n\n"
        f"Use {policy.agents.model} with explicit {policy.agents.researcher_effort} reasoning. "
        "Read docs/API.md, "
        "docs/WORKFLOW.md and docs/RULES.md in the kit.\n\n" + public_source(SDK_QUICK_REFERENCE)
    )


def main(argv=None):
    import types

    from .policy import ROOT

    module = types.ModuleType("t12sdk.client")
    source = public_source((ROOT / "src/crypto_trade/tournament/v9/sdk/client.py").read_text())
    exec(compile(client_source(source), "<t12-participant-client>", "exec"), module.__dict__)
    return module.main(argv)
