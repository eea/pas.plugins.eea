"""Unit tests for the standalone sync_eea_entra script."""

import os
import socket
import tempfile
import unittest
from contextlib import ExitStack
from unittest import mock

import Zope2.App.startup

from pas.plugins.eea.scripts import sync


class OperationalError(Exception):
    """Fake database OperationalError matching psycopg2 class name."""


class TestSyncScriptStartup(unittest.TestCase):
    """Test DNS wait and transient database startup retries."""

    def test_parse_dsn_hosts_key_value(self):
        """Parse host and optional port from libpq key-value DSN."""
        dsn = "host='postgres' dbname='eea' user='zope' password='secret'"
        self.assertEqual(sync._parse_dsn_hosts(dsn), [("postgres", 5432)])

        dsn_with_port = "host=db1.internal,db2.internal port=6432 dbname=eea"
        self.assertEqual(
            sync._parse_dsn_hosts(dsn_with_port),
            [("db1.internal", 6432), ("db2.internal", 6432)],
        )

    def test_parse_dsn_hosts_uri_single_multi_and_unix_sockets(self):
        """Parse single/multi-host postgresql URIs and skip Unix sockets."""
        self.assertEqual(
            sync._parse_dsn_hosts("postgresql://zope:pw@db.local:5433/eea"),
            [("db.local", 5433)],
        )
        self.assertEqual(
            sync._parse_dsn_hosts(
                "postgresql://zope:pw@h1.local:5432,h2.local:5433/eea"
            ),
            [("h1.local", 5432), ("h2.local", 5433)],
        )
        self.assertEqual(
            sync._parse_dsn_hosts("postgresql://[::1]:5432/eea"),
            [("::1", 5432)],
        )
        self.assertEqual(
            sync._parse_dsn_hosts("host='/var/run/postgresql' dbname='eea'"),
            [],
        )

    def test_extract_db_hosts_from_env_and_conf_fallback(self):
        """Read hosts from RELSTORAGE_DSN, ZEO_ADDRESS, or zope.conf."""
        with mock.patch.dict(
            os.environ,
            {
                "RELSTORAGE_DSN": "host='postgres' dbname='eea'",
                "ZEO_ADDRESS": "zeo:8100",
            },
            clear=True,
        ):
            self.assertEqual(
                sync._extract_db_hosts(),
                [("postgres", 5432), ("zeo", 8100)],
            )

        with tempfile.NamedTemporaryFile("w", delete=False) as conf_file:
            conf_file.write(
                "<postgresql>\n  dsn host='conf-db' dbname='eea'\n</postgresql>\n"
            )
            conf_path = conf_file.name
        try:
            with mock.patch.dict(os.environ, {}, clear=True):
                self.assertEqual(
                    sync._extract_db_hosts(conf_path),
                    [("conf-db", 5432)],
                )
        finally:
            os.unlink(conf_path)

    def test_wait_for_dns_retries_transient_gaierror(self):
        """Retry socket.getaddrinfo until DNS resolves."""
        gai_err = socket.gaierror(
            -3,
            "Temporary failure in name resolution",
        )
        with ExitStack() as stack:
            mock_getaddrinfo = stack.enter_context(
                mock.patch.object(
                    sync.socket,
                    "getaddrinfo",
                    side_effect=[gai_err, gai_err, [("ok",)]],
                )
            )
            sleep = stack.enter_context(mock.patch.object(sync.time, "sleep"))
            sync.wait_for_dns([("postgres", 5432)], retries=4, delay=1)

        self.assertEqual(mock_getaddrinfo.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_wait_for_dns_raises_after_exhausting_retries(self):
        """Propagate gaierror once all retries are exhausted."""
        gai_err = socket.gaierror(
            -3,
            "Temporary failure in name resolution",
        )
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(
                    sync.socket,
                    "getaddrinfo",
                    side_effect=gai_err,
                )
            )
            sleep = stack.enter_context(mock.patch.object(sync.time, "sleep"))
            with self.assertRaises(socket.gaierror):
                sync.wait_for_dns([("postgres", 5432)], retries=3, delay=1)

        self.assertEqual(sleep.call_count, 2)

    def test_start_zope_reenters_startup_wsgi_on_transient_db_error(self):
        """Reset Zope2._began_startup so Zope2.startup_wsgi() re-runs startup."""
        calls = []

        def fake_startup():
            calls.append(1)
            if len(calls) == 1:
                raise OperationalError("Temporary failure in name resolution")
            sync.Zope2.bobo_application = object()

        def call_real_startup_wsgi(_cfg, _conf):
            sync.Zope2.startup_wsgi()

        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(
                    sync,
                    "make_wsgi_app",
                    side_effect=call_real_startup_wsgi,
                )
            )
            stack.enter_context(
                mock.patch.object(
                    Zope2.App.startup,
                    "startup",
                    side_effect=fake_startup,
                )
            )
            stack.enter_context(mock.patch.object(sync.Zope2, "_configure_wsgi"))
            stack.enter_context(mock.patch.object(sync.Zope2, "_began_startup", 0))
            stack.enter_context(mock.patch.object(sync.Zope2, "bobo_application", None))
            sleep = stack.enter_context(mock.patch.object(sync.time, "sleep"))
            sync._start_zope("/app/etc/relstorage.conf", retries=3, delay=1)
            self.assertEqual(len(calls), 2)
            self.assertEqual(sleep.call_count, 1)

    def test_start_zope_does_not_retry_non_transient_errors(self):
        """Fail immediately on non-transient and filesystem OSError exceptions."""
        for exc in (ValueError("bad config"), FileNotFoundError("no such conf")):
            with ExitStack() as stack:
                mock_make = stack.enter_context(
                    mock.patch.object(
                        sync,
                        "make_wsgi_app",
                        side_effect=exc,
                    )
                )
                stack.enter_context(
                    mock.patch.object(sync.Zope2, "bobo_application", None)
                )
                sleep = stack.enter_context(mock.patch.object(sync.time, "sleep"))
                with self.assertRaises(type(exc)):
                    sync._start_zope("/app/etc/relstorage.conf", retries=3, delay=1)

            self.assertEqual(mock_make.call_count, 1)
            self.assertEqual(sleep.call_count, 0)

    def test_start_zope_fails_when_retry_does_not_open_database(self):
        """Raise instead of running the sync if a retry leaves no Zope app."""
        with ExitStack() as stack:
            mock_make = stack.enter_context(
                mock.patch.object(
                    sync,
                    "make_wsgi_app",
                    side_effect=[OperationalError("DNS"), None],
                )
            )
            stack.enter_context(
                mock.patch.object(sync.Zope2, "_began_startup", 0)
            )
            stack.enter_context(
                mock.patch.object(sync.Zope2, "bobo_application", None)
            )
            stack.enter_context(mock.patch.object(sync.time, "sleep"))
            with self.assertRaises(RuntimeError):
                sync._start_zope(
                    "/app/etc/relstorage.conf",
                    retries=3,
                    delay=1,
                )

        self.assertEqual(mock_make.call_count, 2)

    def test_wait_for_db_dns_logs_instead_of_aborting_the_sync(self):
        """Log DNS parse errors and exhausted DNS retries without raising."""
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.dict(
                    os.environ,
                    {"RELSTORAGE_DSN": "host='' dbname='eea'"},
                    clear=True,
                )
            )
            logs = stack.enter_context(
                self.assertLogs(sync.logger, level="WARNING")
            )
            sync._wait_for_db_dns(None)

        self.assertIn("StopIteration", logs.output[-1])

        gai_err = socket.gaierror(
            -3,
            "Temporary failure in name resolution",
        )
        with ExitStack() as stack:
            stack.enter_context(
                mock.patch.dict(
                    os.environ,
                    {"RELSTORAGE_DSN": "host='postgres' dbname='eea'"},
                    clear=True,
                )
            )
            stack.enter_context(
                mock.patch.object(
                    sync.socket,
                    "getaddrinfo",
                    side_effect=gai_err,
                )
            )
            stack.enter_context(mock.patch.object(sync.time, "sleep"))
            logs = stack.enter_context(
                self.assertLogs(sync.logger, level="WARNING")
            )
            sync._wait_for_db_dns(None)

        self.assertIn("gaierror", logs.output[-1])
