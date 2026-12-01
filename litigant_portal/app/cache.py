import json
from dataclasses import asdict

from django.conf import settings
from django.utils.crypto import salted_hmac

from litigant_portal.agents import bedrock

# The singleton Site row. Read through site_get, dropped on commit by the
# busts_cache on the site services.
SITE_CACHE_KEY = "site"

# Every Topic in display order. Read through topic_list, dropped on commit
# by the busts_cache on the topic services.
TOPIC_LIST_CACHE_KEY = "topic_list"

# Every enabled TopicFlow with its Topic, in display order. Read through
# topic_flow_list on every page render with tester tools and on every
# chat turn, dropped on commit by the busts_cache on corpus_sync and the
# topic services (a topic write reorders or removes its flows).
TOPIC_FLOW_LIST_CACHE_KEY = "topic_flow_list"

# The court's Contact and Resource rows in display order. Read through
# contact_list and resource_list, dropped on commit by the busts_cache on
# corpus_sync, the only writer.
CONTACT_LIST_CACHE_KEY = "contact_list"
RESOURCE_LIST_CACHE_KEY = "resource_list"

# The QA court switcher's choices (#886), built from the corpus files and
# the court the Topic rows are on. Read through the app_meta context
# processor on every page for FLP Staff on dev and QA, dropped on commit by
# the busts_cache on corpus_sync and the topic services, the only writers of
# either input outside a deploy (whose startup sync busts it too).
COURT_SWITCHER_CHOICES_CACHE_KEY = "court_switcher_choices"

# Keys holding cached model rows.
DATA_MODEL_CACHE_KEYS = [
    SITE_CACHE_KEY,
    TOPIC_LIST_CACHE_KEY,
    TOPIC_FLOW_LIST_CACHE_KEY,
    CONTACT_LIST_CACHE_KEY,
    RESOURCE_LIST_CACHE_KEY,
]


def bedrock_catalog_cache_key(policy: bedrock.BedrockPolicy) -> str:
    """
    Isolate account metadata by credentials, routing policy, and curation.
    """
    fingerprint = salted_hmac(
        "bedrock_catalog_cache_key",
        json.dumps(
            (
                policy.region,
                policy.geography,
                bedrock.MODEL_MAPPING,
                bedrock.MODEL_CHOICES,
                [asdict(definition) for definition in bedrock.MODEL_SERIES],
                settings.BEDROCK_API_KEY,
            ),
            sort_keys=True,
            default=sorted,
        ),
        algorithm="sha256",
    ).hexdigest()
    return f"bedrock:catalog:v4:{fingerprint}"
