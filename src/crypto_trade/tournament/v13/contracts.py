"""Participant-facing structural contract only; no organizer implementation or outcomes."""

from __future__ import annotations


def registration_schema():
    text = dict(type="string", minLength=1, maxLength=4096)
    identifier = dict(type="string", pattern="^[a-z][a-z0-9_-]{0,47}$")
    sha = dict(type="string", pattern="^[0-9a-f]{64}$")

    def obj(properties):
        return dict(
            type="object",
            additionalProperties=False,
            required=list(properties),
            properties=properties,
        )

    period = obj(
        dict(
            start=dict(type="string", format="date-time"),
            end=dict(type="string", format="date-time"),
        )
    )
    control = obj(dict(source=sha, configuration=sha))
    uncertainty = obj(
        dict(
            method=dict(const="stationary_paired_mean"),
            samples=dict(type="integer", minimum=100, maximum=100000),
            block_observations=dict(type="integer", minimum=1),
            alpha=dict(type="number", exclusiveMinimum=0, exclusiveMaximum=0.5),
            seed=dict(type="integer", minimum=0),
        )
    )
    test = obj(
        dict(
            id=identifier,
            kind=dict(enum=["ablation", "simple", "negative"]),
            stage=dict(enum=["training", "development"]),
            period=period,
            cost_multiplier=dict(enum=[1.0, 2.0]),
            risk_metric=dict(enum=["return_volatility", "gross_exposure"]),
            control=control,
            maximum_relative_risk_difference=dict(type="number", minimum=0, exclusiveMaximum=1),
            uncertainty=uncertainty,
        )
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
    component = obj(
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
            tests=dict(type="array", minItems=3, maxItems=32, items=test),
        )
    )
    schema = obj(
        dict(
            schema=dict(const="top40-v13-mechanism-v1"),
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
        "title": "V13 executable mechanism contract",
        **schema,
    }
