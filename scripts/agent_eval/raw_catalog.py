"""
Resolve raw-only runs without the portal's tool requirements or model menu.
"""

import logging
import os
from contextlib import closing
from datetime import datetime
from typing import Any, NamedTuple

from pydantic import AwareDatetime, TypeAdapter, ValidationError

from .bedrock import US_REGIONS, mantle_options, model_class

_RELEASE = TypeAdapter(AwareDatetime)
# Prefer regional inference when the same release has several routes.
_REGIONAL, _MANTLE, _US_PROFILE = range(3)


class _Route(NamedTuple):
    released: datetime
    version: str
    priority: int
    model: str


def _profiles(client: Any, region: str) -> dict[str, list[str]]:
    """
    Only accept US profiles whose destinations all name the same release.
    """
    partition = "aws-us-gov" if region.startswith("us-gov-") else "aws"
    routes: dict[str, list[str]] = {}
    pages = client.get_paginator("list_inference_profiles").paginate(
        typeEquals="SYSTEM_DEFINED"
    )
    for page in pages:
        for profile in page["inferenceProfileSummaries"]:
            name = profile["inferenceProfileId"]
            if (
                profile["status"] != "ACTIVE"
                or profile["type"] != "SYSTEM_DEFINED"
                or not name.startswith("us.")
                or not profile["models"]
            ):
                continue
            targets = {item["modelArn"] for item in profile["models"]}
            model = profile["models"][0]["modelArn"].rsplit("/", 1)[-1]
            if targets <= {
                f"arn:{partition}:bedrock:{dest}::foundation-model/{model}"
                for dest in US_REGIONS
            }:
                routes.setdefault(model, []).append(name)
    return routes


def _authorized(client: Any, model: str) -> bool:
    access = client.get_foundation_model_availability(modelId=model)
    return (
        access.get("authorizationStatus") == "AUTHORIZED"
        and access.get("entitlementAvailability") == "AVAILABLE"
        and access.get("regionAvailability") == "AVAILABLE"
        and access.get("agreementAvailability", {}).get("status")
        == "AVAILABLE"
    )


def _select(
    alias: str,
    region: str,
    client: Any,
    native: list[dict],
    profiles: dict[str, list[str]],
    mantle: list[dict],
) -> dict[str, str]:
    family = alias.removeprefix("auto/")
    routes: list[_Route] = []
    releases: dict[str, set[datetime]] = {}
    for entry in native:
        model = entry["modelId"]
        identity = model_class(model)
        lifecycle = entry.get("modelLifecycle", {})
        if (
            not identity
            or identity[0] != family
            or not lifecycle.get("startOfLifeTime")
        ):
            continue
        version = identity[1]
        date = _RELEASE.validate_python(lifecycle["startOfLifeTime"])
        releases.setdefault(version, set()).add(date)
        if (
            lifecycle.get("status") != "ACTIVE"
            or "TEXT" not in entry.get("inputModalities", [])
            or "TEXT" not in entry.get("outputModalities", [])
            or entry.get("responseStreamingSupported") is not True
        ):
            continue
        if "ON_DEMAND" in entry.get("inferenceTypesSupported", []):
            if _authorized(client, model):
                routes.append(_Route(date, version, _REGIONAL, model))
        elif model in profiles and _authorized(client, model):
            routes.extend(
                _Route(date, version, _US_PROFILE, name)
                for name in profiles[model]
            )

    for entry in mantle:
        model = entry["id"]
        identity = model_class(model)
        if (
            not identity
            or identity[0] != family
            or not family.startswith(("openai.", "zai.glm"))
            or entry.get("status", "available") != "available"
        ):
            continue
        version = identity[1]
        dates = releases.get(version) or {
            _RELEASE.validate_python(entry["created"])
        }
        if len(dates) != 1:
            raise ValueError("Ambiguous model release metadata.")
        routes.append(_Route(next(iter(dates)), version, _MANTLE, model))

    if not routes:
        raise ValueError(
            f"No streaming Bedrock route is available for {alias}."
        )
    newest = max(route.released for route in routes)
    latest = [route for route in routes if route.released == newest]
    if len({route.version for route in latest}) != 1:
        raise ValueError(f"Cannot distinguish the newest release for {alias}.")
    selected = min(latest, key=lambda route: (route.priority, route.model))
    if selected.priority == _MANTLE:
        return mantle_options(region, selected.model)
    return {
        "model": f"bedrock/converse/{region}/{selected.model}",
        "aws_region_name": region,
    }


def resolve(aliases: list[str]) -> dict[str, dict[str, str]]:
    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError
    from openai import APIError, OpenAI

    region = os.environ.get("AWS_REGION", "us-east-1")
    if (
        region not in US_REGIONS
        or os.environ.get("BEDROCK_ALLOWED_GEOGRAPHY", "US") != "US"
    ):
        raise ValueError("Select a reviewed US Bedrock region and geography.")
    token = os.environ.get("AWS_BEARER_TOKEN_BEDROCK", "")
    if not token.strip():
        raise ValueError("Set AWS_BEARER_TOKEN_BEDROCK for model discovery.")
    config = Config(
        signature_version="bearer",
        connect_timeout=3,
        read_timeout=5,
        retries={"mode": "standard", "total_max_attempts": 2},
    )
    try:
        with closing(
            boto3.Session().client(
                "bedrock", region_name=region, config=config
            )
        ) as client:
            native = client.list_foundation_models()["modelSummaries"]
            profiles = _profiles(client, region)
            try:
                with OpenAI(
                    api_key=token,
                    base_url=f"https://bedrock-mantle.{region}.api.aws/v1",
                    timeout=5,
                    max_retries=1,
                ) as mantle:
                    models = [
                        model.model_dump() for model in mantle.models.list()
                    ]
            except APIError:
                logging.getLogger(__name__).warning(
                    "Mantle catalog unavailable."
                )
                models = []
            return {
                alias: _select(alias, region, client, native, profiles, models)
                for alias in aliases
            }
    except (BotoCoreError, ClientError, KeyError, ValidationError) as error:
        raise RuntimeError(
            f"Bedrock discovery failed ({type(error).__name__}). Check model access and configuration."
        ) from None
