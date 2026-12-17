from functools import wraps

from django.core.cache import cache
from django.db import (
    DEFAULT_DB_ALIAS,
    OperationalError,
    connections,
    transaction,
)
from psycopg.pq import TransactionStatus


def is_pool_timeout(error: BaseException | None) -> bool:
    """Django wraps psycopg's checkout timeout in an OperationalError."""
    if not isinstance(error, OperationalError):
        return False

    from psycopg_pool import PoolTimeout

    return isinstance(error.__cause__, PoolTimeout)


def release_idle_db_connection() -> None:
    """
    Release this thread's idle connection before inference.

    Web workers return it to the pool. Other processes close it. Django
    acquires a connection on the next query.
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
