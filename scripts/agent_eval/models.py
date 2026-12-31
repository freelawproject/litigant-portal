"""
Freeze the candidate routes for a run and preserve the saved grader route.
"""

import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from .bedrock import mantle_options

if TYPE_CHECKING:
    from .schema import Config


def resolve_models(config: "Config") -> dict:
    if config.systems == ["raw"]:
        from .raw_catalog import resolve

        candidates = resolve(config.models)
        return {
            "discovered_at": datetime.now(UTC).isoformat(),
            "models": candidates,
            "judges": {},
            "fast": None,
        }

    # When comparing with chat, freeze one tool-capable route for both systems.
    from litigant_portal.agents import bedrock

    policy = bedrock.BedrockPolicy(
        os.environ.get("AWS_REGION", "us-east-1"),
        os.environ.get("BEDROCK_ALLOWED_GEOGRAPHY", "US"),
    )
    catalog = bedrock.discover_catalog(
        policy, os.environ.get("AWS_BEARER_TOKEN_BEDROCK", "")
    )
    required = bedrock.model_requirements("assistant")
    candidates = {
        model: bedrock.resolve_catalog(
            catalog, policy, model, required
        ).invocation_options()
        for model in config.models
    }
    judges = {
        model: bedrock.resolve_catalog(
            catalog, policy, model, bedrock.model_requirements("judge")
        ).invocation_options(small_task=True)
        for model in config.judges
        if "current" in config.systems
    }
    preference = config.legacy_fast_model
    if preference is None:
        available = {}
        for model in bedrock.model_tiers():
            try:
                available[model] = bedrock.resolve_catalog(
                    catalog,
                    policy,
                    model,
                    bedrock.model_requirements("fast"),
                )
            except bedrock.BedrockModelUnavailable:
                continue
        fast = available[bedrock.default_model("fast", available)]
    else:
        fast = bedrock.resolve_catalog(
            catalog, policy, preference, bedrock.model_requirements("fast")
        )
    return {
        "discovered_at": datetime.now(UTC).isoformat(),
        "models": candidates,
        "judges": judges,
        "fast": fast.invocation_options(small_task=True),
    }


def pinned_evaluator_options(model: str) -> dict[str, str]:
    """
    Keep the evaluator's explicit version, region, and Mantle route fixed.
    """
    parts = model.split("/")
    if len(parts) != 3 or parts[0] != "bedrock_mantle":
        raise ValueError(
            "evaluator_model must be bedrock_mantle/REGION/MODEL_ID."
        )
    _, region, model_id = parts
    return mantle_options(region, model_id)


def evaluator_options(model: str) -> dict[str, str]:
    # Old artifacts retain their original unqualified provider identifiers.
    if model.startswith("bedrock_mantle/") and model.count("/") == 2:
        return pinned_evaluator_options(model)
    return {"model": model}
