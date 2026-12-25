"""Participant-facing structural contract only; no organizer implementation or outcomes."""

from __future__ import annotations

# A component must cover every authorized period x every required comparison kind x every cost
# multiplier. The frozen calendar therefore sets a hard floor on this cap: with 8 periods, three
# kinds and two cost views a component needs 48 tests. A cap below that makes the edition
# unsatisfiable, which is exactly what happened when the calendar grew from 4 periods to 8 and
# the cap stayed at 32.
MAXIMUM_COMPONENT_TESTS = 64


def registration_schema():
    text = dict(type="string", minLength=1, maxLength=4096)
    identifier = dict(type="string", pattern="^[a-z][a-z0-9_-]{0,47}$")
    sha = dict(type="string", pattern="^[0-9a-f]{64}$")
    source_digest = dict(
        **sha,
        description=(
            "SHA-256 of the control's source bytes: hashlib.sha256(path.read_bytes()).hexdigest()."
        ),
    )
    configuration_digest = dict(
        **sha,
        description=(
            "SHA-256 of the control's configuration identity: sha256 of "
            'json.dumps(config, sort_keys=True, separators=(",", ":")).encode().'
        ),
    )

    def obj(properties):
        return dict(
            type="object",
            additionalProperties=False,
            required=list(properties),
            properties=properties,
        )

    period = dict(
        **obj(
            dict(
                start=dict(type="string", format="date-time"),
                end=dict(type="string", format="date-time"),
            )
        ),
        description=(
            "The window this comparison is measured over, end-exclusive. Use a training fold "
            "window; the development ladder is measured organizer-side and self-reports over it "
            "are unverifiable. Dates must match the published calendar exactly."
        ),
    )
    control = dict(
        **obj(dict(source=source_digest)),
        description=(
            "The control's source identity. The host runs every comparator with your main "
            "configuration, so a comparison differs only in its signal; comparators.json "
            "therefore carries a source per control and no configuration."
        ),
    )
    uncertainty = obj(
        dict(
            method=dict(const="stationary_paired_mean"),
            samples=dict(type="integer", minimum=100, maximum=100000),
            block_observations=dict(type="integer", minimum=1),
            alpha=dict(type="number", exclusiveMinimum=0, exclusiveMaximum=0.5),
            seed=dict(type="integer", minimum=0),
        )
    )
    test = dict(
        **obj(
            dict(
                id=identifier,
                kind=dict(enum=["ablation", "simple", "negative"]),
                stage=dict(enum=["training", "development"]),
                period=period,
                cost_multiplier=dict(enum=[1.0, 2.0]),
                risk_metric=dict(enum=["return_volatility", "gross_exposure"]),
                control=control,
                maximum_relative_risk_difference=dict(
                    type="number", minimum=0, exclusiveMaximum=1
                ),
                uncertainty=uncertainty,
            )
        ),
        description=(
            "One declared comparison against a control bundle. Every component needs at least "
            "three, one of each kind: 'ablation' runs your own source with one element removed, "
            "'simple' runs a trivial rule, 'negative' runs an information-free or reversed "
            "signal. Give each a unique id. The host will not accept fewer than three."
        ),
    )
    prediction = obj(
        dict(
            metric=dict(
                enum=["mean_net_return", "mean_downside_squared_return", "mean_concentration"]
            ),
            direction=dict(enum=["increase", "decrease"]),
            minimum_effect=dict(type="number", exclusiveMinimum=0),
            outcome_horizon_hours=dict(const=24),
            minimum_information_lag_hours=dict(const=0),
        )
    )
    component = dict(
        **obj(
            dict(
                id=identifier,
                kind=dict(enum=["forecast", "risk_control"]),
                claim=text,
                essential=dict(type="boolean"),
                control=dict(
                    type="string",
                    pattern=r"^[A-Za-z][A-Za-z0-9_]{0,31}(?:\.[A-Za-z][A-Za-z0-9_]{0,31}){0,3}$",
                ),
                prediction=prediction,
                falsifier=text,
                tests=dict(
                    type="array",
                    minItems=3,
                    maxItems=MAXIMUM_COMPONENT_TESTS,
                    items=test,
                ),
            )
        ),
        description=(
            "One falsifiable piece of the mechanism. A 'forecast' claims a mean_net_return "
            "increase; a 'risk_control' claims a downside or concentration decrease. 'control' "
            "names the dotted configuration parameter the claim is about. 'tests' needs at least "
            "three entries covering all three kinds. At least one essential forecast is required."
        ),
    )
    schema = obj(
        dict(
            schema=dict(const="top40-v64-mechanism-v1"),
            mechanism=obj(
                dict(
                    compensation=text,
                    constraint=text,
                    observables=dict(type="array", minItems=1, maxItems=32, items=text),
                    costs=text,
                    failure_regimes=dict(type="array", minItems=1, maxItems=32, items=text),
                )
            ),
            components=dict(
                type="array",
                minItems=1,
                maxItems=16,
                items=component,
                contains=dict(
                    type="object",
                    required=["kind", "essential"],
                    properties=dict(kind=dict(const="forecast"), essential=dict(const=True)),
                ),
                minContains=1,
            ),
        )
    )
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "V64 executable mechanism contract",
        "description": (
            "Preregister the mechanism before any measurement. Every component declares a "
            "falsifiable claim and at least three comparison tests covering one ablation, one "
            "simple control and one negative control. Structural failure returns "
            "error=invalid_request with a reason field naming the first rule broken."
        ),
        **schema,
    }