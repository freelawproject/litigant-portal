from functools import wraps

from django.core.cache import cache
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from psycopg.pq import TransactionStatus


def release_idle_db_connection() -> None:
    """
    Free this thread's connection during inference. The next query reconnects.
    """
    db = connections[DEFAULT_DB_ALIAS]
    if (
        db.connection is not None
        and not db.in_atomic_block
        and db.get_autocommit()
        and db.connection.info.transaction_status == TransactionStatus.IDLE
    ):
        db.close()


def busts_cache(*keys: str):
    """Drop ``keys`` once the surrounding transaction commits.

    Deferring to commit is the point. An immediate delete lets a reader on
    another connection repopulate the key with the pre-commit value, and
    nothing busts it a second time — the stale copy is then permanent,
    because these keys are cached with no timeout.
    """

    def decorator(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            result = fn(*args, **kwargs)
            transaction.on_commit(lambda: cache.delete_many(keys))
            return result

        return wrapped

    return decorator
