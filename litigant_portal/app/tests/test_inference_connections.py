from unittest.mock import patch

import pytest
from django.db import DEFAULT_DB_ALIAS, connection, connections, transaction

from litigant_portal.app.services.utils import release_idle_db_connection

pytestmark = [pytest.mark.postgres, pytest.mark.django_db(transaction=True)]


def test_release_without_a_connection_does_not_open_one() -> None:
    db = connections[DEFAULT_DB_ALIAS]
    db.close()
    with patch.object(db, "connect", wraps=db.connect) as connect:
        release_idle_db_connection()
    connect.assert_not_called()


def test_release_preserves_django_and_driver_transactions() -> None:
    connection.ensure_connection()
    raw = connection.connection
    with transaction.atomic():
        release_idle_db_connection()
        assert not raw.closed

    with raw.transaction():
        release_idle_db_connection()
        assert not raw.closed


def test_release_preserves_manual_transactions_before_first_query() -> None:
    transaction.set_autocommit(False)
    try:
        release_idle_db_connection()
        assert not transaction.get_autocommit()
    finally:
        transaction.set_autocommit(True)
