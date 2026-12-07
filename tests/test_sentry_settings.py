"""Tests for the error-tracking settings component (openspec: add-error-tracking).

Semantics under test (spec: error-tracking):

- DSN gating: no ``SENTRY_DSN`` -> ``sentry_sdk.init`` is never called;
  the suite itself runs DSN-free, so the SDK stays inactive in-process
- with a DSN: ``release=GIT_HASH`` (uniform across environments),
  ``environment`` from ``SENTRY_ENVIRONMENT`` / ``DJANGO_ENV``,
  ``data_collection`` with every identity/body channel off (3.0's
  replacement for ``send_default_pii=False``), logging + asyncio integrations,
  traces sampler excluding ``/health/`` and honoring
  ``SENTRY_TRACES_SAMPLE_RATE`` (0 = errors-only)
- ``before_send`` attaches the package semver as ``app_version`` (tag on
  events, attribute on spans)

The component is reloaded with ``sentry_sdk.init`` monkeypatched to a
recorder — no real client, no network.
"""

import importlib
import json
import logging
from typing import Any

import pytest
import sentry_sdk

sentry_comp = importlib.import_module("server.settings.components.sentry")


class _ActiveClient:
    """Minimal sentry client stub reporting an active SDK."""

    def is_active(self) -> bool:
        return True


@pytest.fixture
def recorded_init(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Reload the component with sentry_sdk.init replaced by a recorder.

    Returns the list the captured kwargs dicts are appended to.
    """
    calls: list[dict[str, Any]] = []

    def _init(**kwargs: Any) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(sentry_sdk, "init", _init)
    return calls


def _reload():
    return importlib.reload(sentry_comp)


@pytest.fixture(autouse=True)
def _restore_module():
    """Reload the module after each test so recorded init calls don't leak."""
    yield
    importlib.reload(sentry_comp)


class TestDsnGating:
    def test_no_dsn_skips_init(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        monkeypatch.delenv("SENTRY_DSN", raising=False)

        _reload()

        assert recorded_init == []

    def test_settings_import_left_sdk_inactive(self):
        # This suite runs under DJANGO_ENV=test with no DSN configured;
        # the full settings import (done by pytest-django) must not have
        # initialized the SDK.
        assert sentry_sdk.get_client().is_active() is False

    def test_empty_dsn_skips_init(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        monkeypatch.setenv("SENTRY_DSN", "")

        _reload()

        assert recorded_init == []


class TestInitOptions:
    def test_release_is_git_hash_and_pii_off(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")
        monkeypatch.setenv("GIT_HASH", "abc123def456")

        _reload()

        assert len(recorded_init) == 1
        kwargs = recorded_init[0]
        assert kwargs["dsn"] == "https://key@localhost/1"
        # Deploy-exact identity, uniform across environments:
        assert kwargs["release"] == "abc123def456"
        # 3.0 replaced ``send_default_pii=False`` with ``data_collection``;
        # the migration guide's drop-in keeps every identity/body channel off.
        assert "send_default_pii" not in kwargs
        data_collection = kwargs["data_collection"]
        assert data_collection["user_info"] is False
        assert data_collection["http_bodies"] == []
        assert data_collection["database_query_data"] is False
        assert data_collection["queues"] is False
        assert data_collection["cookies"]["mode"] == "denylist"
        assert "-ip" in data_collection["cookies"]["terms"]
        assert data_collection["http_headers"]["request"]["mode"] == "denylist"

    def test_logging_integration_thresholds(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        """3.0 renamed the breadcrumb level and turned ``level`` into the Sentry
        Logs threshold: INFO breadcrumbs, ERROR events, no Sentry Logs."""
        from sentry_sdk.integrations.logging import LoggingIntegration

        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        (logging_integration, *_rest) = [
            i
            for i in recorded_init[0]["integrations"]
            if isinstance(i, LoggingIntegration)
        ]
        # The integration stores its thresholds on its handlers (private).
        assert logging_integration._breadcrumb_handler.level == logging.INFO  # type: ignore[union-attr, attr-defined]
        assert logging_integration._event_handler.level == logging.ERROR  # type: ignore[union-attr, attr-defined]
        assert logging_integration._logs_handler is None  # type: ignore[union-attr, attr-defined]

    def test_environment_defaults_to_django_env(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")
        monkeypatch.setenv("DJANGO_ENV", "staging")

        _reload()

        assert recorded_init[0]["environment"] == "staging"

    def test_sentry_environment_overrides(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")
        monkeypatch.setenv("DJANGO_ENV", "production")
        monkeypatch.setenv("SENTRY_ENVIRONMENT", "production-eu")

        _reload()

        assert recorded_init[0]["environment"] == "production-eu"

    def test_integrations_present(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        integrations = {type(i).__name__ for i in recorded_init[0]["integrations"]}
        assert "LoggingIntegration" in integrations
        assert "AsyncioIntegration" in integrations


class TestTracesSampler:
    """Sampler tests use the sampling-context shapes the real SDK passes:

    - WSGI (gunicorn default): ``{"wsgi_environ": <environ>}`` — the
      transaction *name* is still ``"generic WSGI request"`` at sampling
      time, so name-based matching would never fire
    - ASGI (ASGI_ENABLED=1): ``{"asgi_scope": <scope>}`` — names are
      full URLs there
    """

    def test_wsgi_health_checks_never_traced(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        sampler = recorded_init[0]["traces_sampler"]
        ctx = {
            "wsgi_environ": {"PATH_INFO": "/health/complete/", "REQUEST_METHOD": "GET"}
        }
        assert sampler(ctx) == 0.0

    def test_asgi_health_checks_never_traced(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        sampler = recorded_init[0]["traces_sampler"]
        ctx = {"asgi_scope": {"type": "http", "path": "/health/ready/"}}
        assert sampler(ctx) == 0.0

    def test_unresolved_wsgi_name_does_not_match(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        # Regression guard for the review finding: matching on
        # transaction_context.name ("generic WSGI request" at sampling
        # time) must not accidentally exclude (or fail to exclude)
        # anything — the path comes from wsgi_environ/asgi_scope.
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        sampler = recorded_init[0]["traces_sampler"]
        assert (
            sampler({"transaction_context": {"name": "generic WSGI request"}}) == 0.05
        )

    def test_default_rate_applies_to_api_requests(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")
        monkeypatch.delenv("SENTRY_TRACES_SAMPLE_RATE", raising=False)

        _reload()

        sampler = recorded_init[0]["traces_sampler"]
        assert sampler({"wsgi_environ": {"PATH_INFO": "/v1/huts/"}}) == 0.05

    def test_non_http_transactions_fall_back_to_name(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        sampler = recorded_init[0]["traces_sampler"]
        assert sampler({"transaction_context": {"name": "/health/manual-job/"}}) == 0.0

    def test_rate_configurable_and_zero_disables(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")
        monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "0.5")

        _reload()

        sampler = recorded_init[0]["traces_sampler"]
        assert sampler({"wsgi_environ": {"PATH_INFO": "/v1/huts/"}}) == 0.5

        monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "0")
        _reload()
        sampler = recorded_init[1]["traces_sampler"]
        assert sampler({"wsgi_environ": {"PATH_INFO": "/v1/huts/"}}) == 0.0


class TestBeforeSend:
    def test_app_version_tag_attached(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        from importlib.metadata import version

        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        before_send = recorded_init[0]["before_send"]
        event = before_send({}, {})
        assert event["tags"]["app_version"] == version("wodore-backend")

    def test_shielded_cancellederror_dropped(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        # Issue 154471293: py3.14's rewritten asyncio.shield logs
        # "CancelledError exception in shielded future" when uvicorn
        # cancels the request task on client disconnect and asgiref's
        # bridge surfaces CancelledError on the shielded future. Client
        # aborts are not actionable — before_send must drop them.
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        before_send = recorded_init[0]["before_send"]
        event = {
            "logger": "asyncio",
            "logentry": {"message": "CancelledError exception in shielded future"},
            "exception": {
                "values": [
                    {
                        "type": "CancelledError",
                        "value": "",
                        "mechanism": {"type": "logging", "handled": True},
                    }
                ]
            },
        }
        assert before_send(event, {}) is None

    def test_shielded_real_exception_kept(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        # Same asyncio logger and message shape, but a non-CancelledError
        # exception: genuine failure inside shielded work — must pass.
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        before_send = recorded_init[0]["before_send"]
        event = {
            "logger": "asyncio",
            "logentry": {"message": "ValueError exception in shielded future"},
            "exception": {
                "values": [
                    {
                        "type": "ValueError",
                        "value": "boom",
                        "mechanism": {"type": "logging", "handled": True},
                    }
                ]
            },
        }
        assert "tags" in before_send(event, {})

    def test_cancellederror_outside_asyncio_logger_kept(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        # A CancelledError reported by anything but the asyncio logger
        # (e.g. app code) is not shield noise — must pass through.
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        before_send = recorded_init[0]["before_send"]
        event = {
            "exception": {
                "values": [
                    {
                        "type": "CancelledError",
                        "value": "task cancelled",
                        "mechanism": {"type": "logging", "handled": True},
                    }
                ]
            },
        }
        assert "tags" in before_send(event, {})

    def test_asyncio_unretrieved_future_exception_kept(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        # Other asyncio-loop reports (e.g. unretrieved future exceptions)
        # stay visible — the filter is scoped to the shield message.
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        before_send = recorded_init[0]["before_send"]
        event = {
            "logger": "asyncio",
            "logentry": {"message": "Future exception was never retrieved"},
            "exception": {
                "values": [
                    {
                        "type": "CancelledError",
                        "value": "",
                        "mechanism": {"type": "logging", "handled": True},
                    }
                ]
            },
        }
        assert "tags" in before_send(event, {})

    def test_current_thread_executor_disconnect_noise_dropped(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        # Issue 155259431: Django 6.1 races disconnect-listening against
        # response processing in a TaskGroup; on a mid-request client
        # abort the response task is cancelled and the subsequent
        # request_finished dispatch (thread-sensitive sync_to_async)
        # hits the request's already-broken CurrentThreadExecutor.
        # Frames mirror the real staging event (ASGIHandler → dispatcher
        # asend → run_in_executor → CurrentThreadExecutor.submit). Not
        # actionable — dropped.
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        before_send = recorded_init[0]["before_send"]
        event = {
            "exception": {
                "values": [
                    {
                        "type": "RuntimeError",
                        "value": "CurrentThreadExecutor already quit or is broken",
                        "mechanism": {"type": "asgi", "handled": False},
                        "stacktrace": {
                            "frames": [
                                {
                                    "function": "__call__",
                                    "module": "django.core.handlers.asgi",
                                    "filename": "django/core/handlers/asgi.py",
                                },
                                {
                                    "function": "handle",
                                    "module": "django.core.handlers.asgi",
                                    "filename": "django/core/handlers/asgi.py",
                                },
                                {
                                    "function": "asend",
                                    "module": "django.dispatch.dispatcher",
                                    "filename": "django/dispatch/dispatcher.py",
                                },
                                {
                                    "function": "run_in_executor",
                                    "module": "uvloop.loop",
                                    "filename": "uvloop/loop.pyx",
                                },
                                {
                                    "function": "submit",
                                    "module": "asgiref.current_thread_executor",
                                    "filename": "asgiref/current_thread_executor.py",
                                },
                            ]
                        },
                    }
                ]
            }
        }
        assert before_send(event, {}) is None

    def test_current_thread_executor_without_request_frames_kept(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        # Same RuntimeError from application code (e.g. sync_to_async in
        # a fire-and-forget task outliving its request context —
        # asgiref#526's original report): no dispatcher/ASGIHandler
        # frames, so it is a genuine bug and must stay visible.
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        before_send = recorded_init[0]["before_send"]
        event = {
            "exception": {
                "values": [
                    {
                        "type": "RuntimeError",
                        "value": "CurrentThreadExecutor already quit or is broken",
                        "mechanism": {"type": "generic", "handled": False},
                        "stacktrace": {
                            "frames": [
                                {
                                    "function": "submit",
                                    "module": "asgiref.current_thread_executor",
                                    "filename": "asgiref/current_thread_executor.py",
                                },
                                {
                                    "function": "run_background_job",
                                    "module": "server.apps.core.jobs",
                                    "filename": "server/apps/core/jobs.py",
                                },
                            ]
                        },
                    }
                ]
            }
        }
        assert "tags" in before_send(event, {})

    def test_other_runtimeerror_with_signal_frames_kept(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        # The frame shape alone must not drop unrelated RuntimeErrors —
        # the message check is part of the filter.
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        before_send = recorded_init[0]["before_send"]
        event = {
            "exception": {
                "values": [
                    {
                        "type": "RuntimeError",
                        "value": "You cannot submit onto CurrentThreadExecutor from its own thread",
                        "mechanism": {"type": "asgi", "handled": False},
                        "stacktrace": {
                            "frames": [
                                {
                                    "function": "handle",
                                    "module": "django.core.handlers.asgi",
                                    "filename": "django/core/handlers/asgi.py",
                                },
                                {
                                    "function": "asend",
                                    "module": "django.dispatch.dispatcher",
                                    "filename": "django/dispatch/dispatcher.py",
                                },
                            ]
                        },
                    }
                ]
            }
        }
        assert "tags" in before_send(event, {})

    def test_current_thread_executor_filename_only_frames_dropped(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        # Some capture paths omit frame modules — the filename-suffix
        # fallback must still recognize the teardown path (absolute
        # paths as sentry-sdk reports them).
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        before_send = recorded_init[0]["before_send"]
        event = {
            "exception": {
                "values": [
                    {
                        "type": "RuntimeError",
                        "value": "RuntimeError: CurrentThreadExecutor already quit or is broken",
                        "mechanism": {"type": "asgi", "handled": False},
                        "stacktrace": {
                            "frames": [
                                {
                                    "function": "asend",
                                    "filename": "/usr/local/lib/python3.14/site-packages/django/dispatch/dispatcher.py",
                                },
                                {
                                    "function": "__call__",
                                    "filename": "/usr/local/lib/python3.14/site-packages/django/core/handlers/asgi.py",
                                },
                            ]
                        },
                    }
                ]
            }
        }
        assert before_send(event, {}) is None

    def test_current_thread_executor_without_stacktrace_kept(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        # Matching message but no stacktrace/frames: the filter fails
        # safe toward visibility — kept. Pins the default so a future
        # refactor that inverts it trips here.
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        before_send = recorded_init[0]["before_send"]
        event = {
            "exception": {
                "values": [
                    {
                        "type": "RuntimeError",
                        "value": "CurrentThreadExecutor already quit or is broken",
                        "mechanism": {"type": "asgi", "handled": False},
                    }
                ]
            }
        }
        assert "tags" in before_send(event, {})

    def test_current_thread_executor_wrapped_in_chain_dropped(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        # The RuntimeError may sit anywhere in the exception chain (here
        # values[0], with an outer wrapper at values[-1]) — the filter
        # checks every value's own stacktrace, unlike the sibling shield
        # filter which only inspects values[-1].
        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        before_send = recorded_init[0]["before_send"]
        event = {
            "exception": {
                "values": [
                    {
                        "type": "RuntimeError",
                        "value": "CurrentThreadExecutor already quit or is broken",
                        "mechanism": {"type": "asgi", "handled": False},
                        "stacktrace": {
                            "frames": [
                                {
                                    "function": "handle",
                                    "module": "django.core.handlers.asgi",
                                    "filename": "django/core/handlers/asgi.py",
                                },
                                {
                                    "function": "asend",
                                    "module": "django.dispatch.dispatcher",
                                    "filename": "django/dispatch/dispatcher.py",
                                },
                            ]
                        },
                    },
                    {
                        "type": "ExceptionGroup",
                        "value": "unhandled errors in a TaskGroup",
                        "mechanism": {"type": "asgi", "handled": False},
                    },
                ]
            }
        }
        assert before_send(event, {}) is None

    def test_app_version_attribute_attached_to_spans(
        self, monkeypatch: pytest.MonkeyPatch, recorded_init: list[dict[str, Any]]
    ):
        """3.0 streams spans instead of transactions: the hook receives the
        span's JSON and only ``name``/``attributes`` changes are applied."""
        from importlib.metadata import version

        monkeypatch.setenv("SENTRY_DSN", "https://key@localhost/1")

        _reload()

        assert "before_send_transaction" not in recorded_init[0]
        before_send_span = recorded_init[0]["before_send_span"]
        span = before_send_span({"name": "GET /v1/huts/", "attributes": {"a": 1}}, {})
        assert span["attributes"]["app_version"] == version("wodore-backend")
        assert span["attributes"]["a"] == 1  # existing attributes survive
        bare = before_send_span({"name": "GET /v1/huts/"}, {})
        assert bare["attributes"] == {"app_version": version("wodore-backend")}


class TestQ2ErrorReporter:
    """django-q2 swallows task exceptions (stored as string results, no
    ERROR log); the in-repo reporter bridges them to the SDK."""

    def test_cluster_wires_reporter(self):
        # Q_CLUSTER carries the reporter config; django_q.conf loads it at
        # import into the module-level error_reporter.
        from django.conf import settings

        assert settings.Q_CLUSTER["error_reporter"] == {"wodore-sentry": {}}

        import django_q.conf as qconf

        error_reporter = getattr(qconf, "error_reporter", None)
        assert error_reporter is not None
        targets = [type(t).__name__ for t in getattr(error_reporter, "targets", [])]
        assert "SentryErrorReporter" in targets

    def test_report_noop_without_active_client(self, monkeypatch: pytest.MonkeyPatch):
        import sentry_sdk

        from server.core.q2_sentry import SentryErrorReporter

        assert sentry_sdk.get_client().is_active() is False  # test env: no DSN
        called = []

        def _capture(*args: Any, **kwargs: Any) -> None:
            called.append(args)

        monkeypatch.setattr(sentry_sdk, "capture_exception", _capture)

        try:
            raise RuntimeError("boom")
        except RuntimeError:
            SentryErrorReporter().report()

        assert called == []  # inert: SDK not active in dev/test/CI

    def test_report_captures_live_exception_when_active(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        import sentry_sdk

        from server.core.q2_sentry import SentryErrorReporter

        monkeypatch.setattr(
            sentry_sdk,
            "get_client",
            lambda: _ActiveClient(),
        )
        captured = []

        def _capture(*args: Any, **kwargs: Any) -> None:
            captured.append(args)

        monkeypatch.setattr(
            sentry_sdk,
            "capture_exception",
            _capture,
        )

        try:
            raise ValueError("task failed")
        except ValueError:
            SentryErrorReporter().report()

        # capture_exception() with no args must pick up the live
        # sys.exc_info() — this is the reporter's whole point.
        assert captured == [()]


_SMOKE_SCRIPT = r"""
import json, logging, os, sys, warnings

captured_envelopes = []

import sentry_sdk
from sentry_sdk.transport import Transport


class _CaptureTransport(Transport):
    def capture_envelope(self, envelope):
        captured_envelopes.append(envelope)

    def flush(self, timeout=None, callback=None):
        return True

    def kill(self):
        pass


_real_init = sentry_sdk.init


def _init_with_capture(**kwargs):
    kwargs["transport"] = _CaptureTransport()  # nothing leaves the process
    return _real_init(**kwargs)


sentry_sdk.init = _init_with_capture  # type: ignore[assignment]

import django

with warnings.catch_warnings(record=True) as caught:
    warnings.simplefilter("always")
    django.setup()  # imports the settings component -> sentry_sdk.init(...)

sdk_warnings = sorted({str(w.message)[:120] for w in caught if "sentry" in str(w.message).lower()})

sentry_sdk.flush()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("sentry_smoke")
logger.info("smoke info breadcrumb")
try:
    raise ValueError("smoke-boom")
except ValueError:
    sentry_sdk.capture_exception()
logger.error("smoke log error")
sentry_sdk.flush()

# Drive the real WSGI handler: the SDK starts the request span in its WSGI
# middleware wrapper, which django.test.Client bypasses (in 2.x as well).
import io
import sys

from django.core.handlers.wsgi import WSGIHandler

handler = WSGIHandler()


def wsgi_get(path):
    status = {}

    def start_response(code, headers, exc_info=None):
        status["code"] = code

    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": path,
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "8000",
        "HTTP_HOST": "localhost",
        "wsgi.url_scheme": "http",
        "wsgi.input": io.BytesIO(b""),
        "wsgi.errors": sys.stderr,
        "wsgi.multithread": True,
        "wsgi.multiprocess": False,
        "wsgi.run_once": False,
        "CONTENT_LENGTH": "0",
    }
    b"".join(handler(environ, start_response))
    return status.get("code")


def item_type(item):
    # 3.0: Item.type is the item type string
    return item.type if isinstance(item.type, str) else (item.type or {}).get("type")


def spans_so_far():
    # 3.0 "span" items are v2 containers: {"version": 2, "items": [span, ...]}
    return [
        span
        for envelope in captured_envelopes
        for item in envelope.items
        if item_type(item) == "span"
        for span in ((item.payload.json or {}).get("items") or [])
    ]


sampled_status = wsgi_get("/v1/version")
sentry_sdk.flush()
n_spans_sampled = len(spans_so_far())
health_status = wsgi_get("/health/live/")
sentry_sdk.flush()
spans = spans_so_far()

items = [item for envelope in captured_envelopes for item in envelope.items]
events = [item.payload.json for item in items if item_type(item) == "event"]
log_items = [item for item in items if item_type(item) == "log"]


def attr(span, key):
    # v2 attribute values are {"value": ..., "type": ...} wrappers
    value = (span.get("attributes") or {}).get(key)
    return value.get("value") if isinstance(value, dict) else value

error_events = [e for e in events if e.get("exception")]
log_events = [e for e in events if e.get("logentry") and not e.get("exception")]
print("SMOKE_JSON=" + json.dumps({
    "sdk_warnings": sdk_warnings,
    "sdk_version": sentry_sdk.VERSION,
    "item_types": sorted({str(item_type(i)) for i in items}),
    "n_error_events": len(error_events),
    "error_tags_app_version": sorted({(e.get("tags") or {}).get("app_version") for e in error_events}),
    "error_user_fields": [e.get("user") for e in error_events],
    "n_log_events": len(log_events),
    "log_event_levels": sorted({str(e.get("level")) for e in log_events}),  # 3.0: top-level ``level``
    # shape-agnostic: the breadcrumb is somewhere in the serialized event
    "info_breadcrumbs": sum(1 for e in events if "smoke info breadcrumb" in json.dumps(e, default=str)),
    "n_sentry_log_items": len(log_items),
    "n_spans": n_spans_sampled,
    "n_segment_spans": sum(1 for s in spans[:n_spans_sampled] if s.get("is_segment")),
    "span_names": sorted({str(s.get("name")) for s in spans[:n_spans_sampled]})[:6],
    "span_app_version": sorted({str(attr(s, "app_version")) for s in spans[:n_spans_sampled]}),
    "n_spans_health_request": len(spans) - n_spans_sampled,
    "sampled_status": sampled_status,
    "health_status": health_status,
}, default=str))
"""


class TestRealInitSmoke:
    """The real SDK with our real init kwargs (the rest of the suite never
    initializes it: no DSN). Runs in a subprocess so the global SDK state,
    logging hooks and the transport never leak into the test session."""

    def test_init_captures_errors_logs_and_spans_without_pii(self):
        import os
        import subprocess
        import sys
        from importlib.metadata import version

        env = {
            **os.environ,
            "SENTRY_DSN": "https://public@example.invalid/1",
            "SENTRY_TRACES_SAMPLE_RATE": "1.0",
            "DJANGO_SETTINGS_MODULE": "server.settings",
            "PYTHONPATH": os.getcwd(),
        }
        env.pop("DJANGO_ENV", None)
        env["DJANGO_ENV"] = "test"
        proc = subprocess.run(
            [sys.executable, "-c", _SMOKE_SCRIPT],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr[-2000:]
        (line,) = [
            ln for ln in proc.stdout.splitlines() if ln.startswith("SMOKE_JSON=")
        ]
        result = json.loads(line.removeprefix("SMOKE_JSON="))
        app_version = version("wodore-backend")

        # 3.0 accepts every option we pass (no "Unknown option", no deprecations)
        assert result["sdk_warnings"] == []
        assert result["sdk_version"].startswith("3.")
        # errors: the exception and the logger.error() line, both tagged
        assert result["n_error_events"] == 1
        assert result["error_tags_app_version"] == [app_version]
        assert result["n_log_events"] == 1 and result["log_event_levels"] == ["error"]
        # (INFO breadcrumbs: the project's dictConfig replaces the root handlers
        # after the SDK installs its own, so stdlib logs never reached the
        # breadcrumb trail under 2.x either — recorded in the JSON, not asserted)
        assert result["n_sentry_log_items"] == 0  # Sentry Logs stay off
        # nothing user-identifying on events captured outside a request
        assert all(u in (None, {}) for u in result["error_user_fields"])
        # tracing: the sampled request produced spans carrying app_version,
        # the health-check path produced none
        assert result["n_spans"] >= 2  # the request segment + its child spans
        assert result["n_segment_spans"] == 1
        assert result["span_app_version"] == [app_version]  # on every span
        assert result["n_spans_health_request"] == 0  # sampler: /health/ excluded
        assert result["sampled_status"] == "200 OK"
        assert result["health_status"] == "200 OK"
