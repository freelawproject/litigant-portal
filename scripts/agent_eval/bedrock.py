"""
Bedrock routes and inference for raw prompts and external grading.
"""

import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

MODEL_LABELS = {
    "auto/openai.luna": "GPT Luna",
    "auto/openai.terra": "GPT Terra",
    "auto/openai.sol": "GPT Sol",
    "auto/anthropic.haiku": "Claude Haiku",
    "auto/zai.glm-flash": "GLM Flash",
}
US_REGIONS = frozenset(
    {
        "us-east-1",
        "us-east-2",
        "us-west-1",
        "us-west-2",
        "us-gov-east-1",
        "us-gov-west-1",
    }
)

# Pricing and saved grades can refer to releases outside the current menu.
_MODEL_IDS = (
    ("openai.", r"openai\.gpt-(?P<version>\d+(?:\.\d+)*)-(?P<family>[a-z]+)"),
    (
        "zai.glm",
        r"zai\.glm-(?P<version>\d+(?:\.\d+)*)(?P<family>(?:-[a-z]+)*)",
    ),
    (
        "anthropic.",
        r"anthropic\.claude-(?P<family>[a-z]+)-(?P<version>\d+(?:-\d{1,2})?)(?:-\d{8})?(?:-v\d+:\d+)?",
    ),
    (
        "anthropic.",
        r"anthropic\.claude-(?P<version>\d+(?:-\d{1,2})?)-(?P<family>[a-z]+)(?:-\d{8})?(?:-v\d+:\d+)?",
    ),
)


def model_class(model_id: str) -> tuple[str, str] | None:
    for prefix, pattern in _MODEL_IDS:
        if match := re.fullmatch(pattern, model_id):
            return prefix + match["family"], match["version"].replace("-", ".")
    return None


def mantle_options(region: str, model_id: str) -> dict[str, str]:
    identity = model_class(model_id)
    if region not in US_REGIONS or identity is None:
        raise ValueError(
            "Select a versioned Mantle model in a reviewed US region."
        )
    if identity[0].startswith("openai."):
        path = "openai/v1"
    elif identity[0].startswith("zai.glm"):
        path = "v1"
    else:
        raise ValueError("Unsupported Mantle model.")
    return {
        "model": f"bedrock_mantle/{region}/{model_id}",
        "api_base": f"https://bedrock-mantle.{region}.api.aws/{path}",
        "aws_region_name": region,
    }


@asynccontextmanager
async def responses(
    options: dict[str, str], **request: Any
) -> AsyncIterator[Any]:
    """
    Keep the HTTP client alive until the caller has consumed the response.
    """
    import litellm
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

    client = AsyncHTTPHandler()
    try:
        yield await litellm.aresponses(
            **options,
            **request,
            api_key=os.environ["AWS_BEARER_TOKEN_BEDROCK"],
            client=client,
            store=False,
            num_retries=0,
            caching=False,
        )
    finally:
        await client.close()
