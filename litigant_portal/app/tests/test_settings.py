import importlib
import os
import runpy
from unittest import mock

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

import litigant_portal.settings

SECRET = {"SECRET_KEY": "test-secret-key"}


def test_pool_size_alone_does_not_enable_pooling_for_commands() -> None:
    env = {**SECRET, "POSTGRES_POOL_MAX_SIZE": "4"}
    with mock.patch.dict(os.environ, env, clear=True):
        config = runpy.run_path(litigant_portal.settings.__file__)
    assert "pool" not in config["DATABASES"]["default"].get("OPTIONS", {})


@pytest.mark.parametrize(("size", "expected"), [(None, 12), ("4", 4)])
def test_web_worker_pool_settings(size: str | None, expected: int) -> None:
    env = {**SECRET, "LP_WEB_PROCESS": "1"}
    if size is not None:
        env["POSTGRES_POOL_MAX_SIZE"] = size
    with mock.patch.dict(os.environ, env, clear=True):
        config = runpy.run_path(litigant_portal.settings.__file__)
    db = config["DATABASES"]["default"]
    assert db["CONN_MAX_AGE"] == 0
    assert db["CONN_HEALTH_CHECKS"] is True
    assert db["OPTIONS"]["pool"] == {
        "min_size": 0,
        "max_size": expected,
        "timeout": 3,
    }


@pytest.mark.parametrize("size", ["", "0", "-1", "1.5"])
def test_web_worker_rejects_invalid_pool_size(size: str) -> None:
    env = {**SECRET, "LP_WEB_PROCESS": "1", "POSTGRES_POOL_MAX_SIZE": size}
    with (
        mock.patch.dict(os.environ, env, clear=True),
        pytest.raises(ImproperlyConfigured, match="POSTGRES_POOL_MAX_SIZE"),
    ):
        runpy.run_path(litigant_portal.settings.__file__)


class GitShaSettingTests(SimpleTestCase):
    """Tests for the GIT_SHA deploy-provenance setting."""

    def _reload_settings(self, environ):
        with mock.patch.dict(os.environ, {**SECRET, **environ}, clear=True):
            return importlib.reload(litigant_portal.settings)

    def test_git_sha_defaults_to_unknown(self):
        self.assertEqual(self._reload_settings({}).GIT_SHA, "unknown")

    def test_git_sha_reads_environment(self):
        module = self._reload_settings({"GIT_SHA": "abc1234"})
        self.assertEqual(module.GIT_SHA, "abc1234")


class SecretKeySettingTests(SimpleTestCase):
    def _load(self, environ):
        with mock.patch.dict(os.environ, environ, clear=True):
            return runpy.run_path(litigant_portal.settings.__file__)

    def test_missing_key_raises_when_debug_off(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "SECRET_KEY"):
            self._load({"DEBUG": "false"})

    def test_empty_key_raises_when_debug_off(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "SECRET_KEY"):
            self._load({"DEBUG": "false", "SECRET_KEY": ""})

    def test_blank_key_raises_when_debug_off(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "SECRET_KEY"):
            self._load({"DEBUG": "false", "SECRET_KEY": " \n"})

    def test_key_reads_environment_when_debug_off(self):
        config = self._load({"DEBUG": "false", "SECRET_KEY": "from-env"})
        self.assertEqual(config["SECRET_KEY"], "from-env")

    def test_missing_key_is_generated_when_debug_on(self):
        config = self._load({"DEBUG": "true"})
        self.assertEqual(len(config["SECRET_KEY"]), 50)

    def test_two_factor_key_defaults_to_the_secret_key(self):
        config = self._load({"DEBUG": "false", "SECRET_KEY": "from-env"})
        self.assertEqual(config["TWO_FACTOR_KEY"], "from-env")

    def test_two_factor_key_reads_environment(self):
        config = self._load(
            {
                "DEBUG": "false",
                "SECRET_KEY": "from-env",
                "TWO_FACTOR_KEY": "its-own-key",
            }
        )
        self.assertEqual(config["TWO_FACTOR_KEY"], "its-own-key")

    def test_two_factor_fallback_keys_default_to_none(self):
        config = self._load({"DEBUG": "true"})
        self.assertEqual(config["TWO_FACTOR_KEY_FALLBACKS"], [])

    def test_two_factor_fallback_keys_read_a_comma_separated_list(self):
        config = self._load(
            {"DEBUG": "true", "TWO_FACTOR_KEY_FALLBACKS": "old-one, old-two,"}
        )
        self.assertEqual(
            config["TWO_FACTOR_KEY_FALLBACKS"], ["old-one", "old-two"]
        )


class BedrockSettingTests(SimpleTestCase):
    def test_region_defaults_to_us_east_1_and_preserves_overrides(self):
        for value, expected in (
            (None, "us-east-1"),
            ("", "us-east-1"),
            ("   ", "us-east-1"),
            (" us-west-2 ", "us-west-2"),
            ("eu-west-1", "eu-west-1"),
        ):
            with self.subTest(value=value):
                environ = {} if value is None else {"AWS_REGION": value}
                with mock.patch.dict(
                    os.environ, {**SECRET, **environ}, clear=True
                ):
                    config = runpy.run_path(litigant_portal.settings.__file__)
                self.assertEqual(config["AWS_REGION"], expected)

    def test_geography_is_optional_and_defaults_to_us(self):
        for value in (None, "", "   ", "us"):
            with self.subTest(value=value):
                environ = (
                    {}
                    if value is None
                    else {"BEDROCK_ALLOWED_GEOGRAPHY": value}
                )
                with mock.patch.dict(
                    os.environ, {**SECRET, **environ}, clear=True
                ):
                    config = runpy.run_path(litigant_portal.settings.__file__)
                self.assertEqual(
                    config["BEDROCK_ALLOWED_GEOGRAPHY"],
                    "US",
                )


def _email_config(environ):
    with mock.patch.dict(os.environ, {**SECRET, **environ}, clear=True):
        return runpy.run_path(litigant_portal.settings.__file__)


SMTP_ENV = {
    "EMAIL_HOST": "email-smtp.us-east-1.amazonaws.com",
    "EMAIL_HOST_USER": "smtp-user",
    "EMAIL_HOST_PASSWORD": "smtp-pass",
    "DEFAULT_FROM_EMAIL": "Portal <no-reply@x.org>",
}


def test_debug_without_host_prints_email_to_console():
    config = _email_config({"DEBUG": "true"})

    assert config["MAILERS"]["default"] == {
        "BACKEND": "django.core.mail.backends.console.EmailBackend"
    }
    assert config["EMAIL_ENABLED"] is True


def test_host_sends_over_smtp_when_debug_on():
    config = _email_config({"DEBUG": "true", **SMTP_ENV})

    assert (
        config["MAILERS"]["default"]["BACKEND"]
        == "django.core.mail.backends.smtp.EmailBackend"
    )
    assert config["EMAIL_ENABLED"] is True


def test_smtp_options_read_environment():
    config = _email_config(
        {**SMTP_ENV, "EMAIL_PORT": "2587", "EMAIL_USE_TLS": "false"}
    )

    assert config["MAILERS"]["default"] == {
        "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
        "OPTIONS": {
            "host": "email-smtp.us-east-1.amazonaws.com",
            "port": 2587,
            "username": "smtp-user",
            "password": "smtp-pass",
            "use_tls": False,
            "use_ssl": False,
            "timeout": 10,
        },
    }
    assert config["EMAIL_ENABLED"] is True


@pytest.mark.parametrize(
    "extra",
    [{}, {"EMAIL_PORT": "", "EMAIL_USE_TLS": ""}],
    ids=["unset", "blank"],
)
def test_smtp_defaults_to_port_587_with_tls(extra):
    options = _email_config({**SMTP_ENV, **extra})["MAILERS"]["default"][
        "OPTIONS"
    ]

    assert options["port"] == 587
    assert options["use_tls"] is True


@pytest.mark.parametrize(
    "extra",
    [{}, {"EMAIL_USE_TLS": "true"}],
    ids=["tls-unset", "tls-true"],
)
def test_ssl_flag_uses_implicit_tls_and_turns_starttls_off(extra):
    options = _email_config(
        {**SMTP_ENV, "EMAIL_PORT": "465", "EMAIL_USE_SSL": "true", **extra}
    )["MAILERS"]["default"]["OPTIONS"]

    assert options["use_ssl"] is True
    assert options["use_tls"] is False


@pytest.mark.parametrize("value", ["", "false", "1", "yes"])
def test_ssl_flag_is_on_only_for_true(value):
    options = _email_config({**SMTP_ENV, "EMAIL_USE_SSL": value})["MAILERS"][
        "default"
    ]["OPTIONS"]

    assert options["use_ssl"] is False
    assert options["use_tls"] is True


@pytest.mark.parametrize(
    "host", [None, "", "  "], ids=["unset", "empty", "blank"]
)
def test_missing_host_drops_mail_and_disables_email(host):
    environ = {} if host is None else {"EMAIL_HOST": host}
    config = _email_config(environ)

    assert config["MAILERS"]["default"] == {
        "BACKEND": "django.core.mail.backends.dummy.EmailBackend"
    }
    assert config["EMAIL_ENABLED"] is False


@pytest.mark.parametrize(
    "environ",
    [SMTP_ENV, {"DEBUG": "true", **SMTP_ENV}],
    ids=["host", "debug-with-host"],
)
def test_verification_is_mandatory_when_real_mail_goes_out(environ):
    config = _email_config(environ)

    assert config["ACCOUNT_EMAIL_VERIFICATION"] == "mandatory"
    assert config["MFA_ALLOW_UNVERIFIED_EMAIL"] is True


@pytest.mark.parametrize(
    "environ",
    [{}, {"DEBUG": "true"}],
    ids=["no-host", "debug"],
)
def test_verification_is_off_without_real_mail(environ):
    config = _email_config(environ)

    assert config["ACCOUNT_EMAIL_VERIFICATION"] == "none"
    assert config["MFA_ALLOW_UNVERIFIED_EMAIL"] is True


def test_from_address_reads_environment():
    config = _email_config({"DEFAULT_FROM_EMAIL": "Portal <no-reply@x.org>"})

    assert config["DEFAULT_FROM_EMAIL"] == "Portal <no-reply@x.org>"


@pytest.mark.parametrize(
    "sender", [None, "", "  "], ids=["unset", "empty", "blank"]
)
@pytest.mark.parametrize("debug", ["false", "true"], ids=["prod", "debug"])
def test_host_without_from_address_raises(sender, debug):
    environ = {**SMTP_ENV, "DEFAULT_FROM_EMAIL": sender, "DEBUG": debug}
    if sender is None:
        del environ["DEFAULT_FROM_EMAIL"]

    with pytest.raises(ImproperlyConfigured, match="DEFAULT_FROM_EMAIL"):
        _email_config(environ)


@pytest.mark.parametrize(
    "environ",
    [{}, {"DEBUG": "true"}],
    ids=["no-host", "debug"],
)
def test_from_address_is_optional_without_smtp(environ):
    config = _email_config(environ)

    assert config["DEFAULT_FROM_EMAIL"] == "webmaster@localhost"


def test_email_environment_does_not_leak_into_deprecated_settings():
    config = _email_config({**SMTP_ENV, "EMAIL_PORT": "587"})

    # Django refuses these names as settings once MAILERS is defined.
    assert (
        not {
            "EMAIL_HOST",
            "EMAIL_PORT",
            "EMAIL_HOST_USER",
            "EMAIL_HOST_PASSWORD",
            "EMAIL_USE_TLS",
            "EMAIL_TIMEOUT",
        }
        & config.keys()
    )


@pytest.mark.parametrize(
    ("environ", "required"),
    [
        ({}, False),
        ({"DEBUG": "true"}, False),
        ({"STAFF_TWO_FACTOR_REQUIRED": "true"}, True),
        ({"DEBUG": "true", "STAFF_TWO_FACTOR_REQUIRED": "true"}, True),
        ({"STAFF_TWO_FACTOR_REQUIRED": " True "}, True),
        ({"STAFF_TWO_FACTOR_REQUIRED": "false"}, False),
        ({"STAFF_TWO_FACTOR_REQUIRED": "yes"}, False),
    ],
    ids=[
        "off-by-default",
        "off-by-default-in-debug",
        "true-turns-it-on",
        "true-turns-it-on-in-debug",
        "case-and-spaces-are-ignored",
        "false-keeps-it-off",
        "other-values-keep-it-off",
    ],
)
def test_staff_two_factor_rule_reads_environment(environ, required):
    config = _email_config(environ)

    assert config["STAFF_TWO_FACTOR_REQUIRED"] is required
