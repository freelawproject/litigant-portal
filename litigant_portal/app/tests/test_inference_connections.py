from unittest.mock import patch

import pytest
from django.db import DEFAULT_DB_ALIAS, connection, connections, transaction
from django.test import Client, override_settings
from django.urls import reverse
from psycopg_pool import ConnectionPool

from litigant_portal.app.services.utils import release_idle_db_connection

pytestmark = [pytest.mark.postgres, pytest.mark.django_db(transaction=True)]


def test_inference_returns_the_connection_for_reuse(
    single_connection_pool: ConnectionPool,
) -> None:
    connection.ensure_connection()
    raw = connection.connection
    release_idle_db_connection()
    assert connection.connection is None
    with single_connection_pool.connection() as borrowed:
        assert borrowed is raw
    connection.ensure_connection()
    assert connection.connection is raw


@override_settings(DEBUG=True, SITE_PASSWORD="")
def test_pool_timeout_serves_503_then_recovers(
    client: Client, single_connection_pool: ConnectionPool
) -> None:
    home = reverse("pages:home")
    with single_connection_pool.connection():
        response = client.get(home)
        assert response.status_code == 503
        assert b"Error code: 503" in response.content

        response = client.get(reverse("assistant:thread_list"))
        assert response.status_code == 503
        assert response.json()["error"]

    assert client.get(home).status_code == 200


@override_settings(DEBUG=False, SITE_PASSWORD="")
def test_pool_timeout_rendering_a_404_uses_the_database_free_page(
    single_connection_pool: ConnectionPool,
) -> None:
    # Handler500 handles failures in the 404 template outside the view.
    client = Client(raise_request_exception=False)
    with single_connection_pool.connection():
        response = client.get("/no-such-page/")
    assert response.status_code == 503
    assert b"Error code: 503" in response.content


@override_settings(DEBUG=True)
def test_session_lookup_can_time_out_before_the_view(
    client: Client, single_connection_pool: ConnectionPool
) -> None:
    client.session.save()
    connection.close()
    with single_connection_pool.connection():
        response = client.get(reverse("session_status"))
    assert response.status_code == 503
    assert response.json()["error"]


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
