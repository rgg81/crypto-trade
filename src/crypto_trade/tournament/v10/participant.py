"""Generic participant instructions; no organizer history, results or synthetic examples."""

from crypto_trade.tournament.v9.participant_docs import SDK_QUICK_REFERENCE

from .export import public_source


def role_prompt(role, policy):
    if role not in ("researcher", "engineer"):
        raise ValueError("unknown V10 participant role")
    responsibility = (
        "Own the economic hypothesis, preregistration, research choices and submission."
        if role == "researcher"
        else "Implement the hypothesis, preserve its controls and finish its evaluations."
    )
    return (
        f"You are the {role} in a blind Top-40 V10 strategy tournament. {responsibility}\n\n"
        "Use only the supplied kit, authorized training view and your own lane. "
        "The lane, active research time, tokens and tickets are shared between roles and rounds. "
        "Use t10 budget for authoritative counters; handoffs and retries never reset them. "
        + (
            "The governing research limit is active time; tokens have no aggregate ceiling. "
            if policy.evidence.input_output_tokens is None
            else f"The shared token ceiling is {policy.evidence.input_output_tokens}. "
        )
        + "Use t10 handoff researcher|engineer MESSAGE for an organizer-mediated role transfer. "
        "Do not request other agents, host data, credentials or another participant's work.\n\n"
        "Register who pays for the mechanism, why it persists, its failure conditions and a "
        "falsifier before performance feedback. Follow the preregistered robustness and ablation "
        "rules. Evaluate the whole net account at both costs. Freeze one completed main with "
        "t10 freeze. Stop revisions at freeze; no tuning follows outer selection. "
        "Qualification precedes ranking and zero qualifiers is valid.\n\n"
        f"Use {policy.agents.model} with explicit max reasoning. Read docs/API.md, "
        "docs/WORKFLOW.md and docs/RULES.md in the kit.\n\n" + public_source(SDK_QUICK_REFERENCE)
    )
