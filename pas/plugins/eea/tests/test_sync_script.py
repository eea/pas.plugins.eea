"""Unit tests for the standalone sync_eea_entra script."""

import os
import socket
import tempfile
import unittest
from unittest import mock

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

    def test_parse_dsn_hosts_uri_and_skips_unix_sockets(self):
        """Parse postgresql URI and ignore Unix socket paths."""
        self.assertEqual(
            sync._parse_dsn_hosts("postgresql://zope:pw@db.local:5433/eea"),
            [("db.local", 5433)],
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
                "<postgresql>\n"
                "  dsn host='conf-db' dbname='eea'\n"
                "</postgresql>\n"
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
        with (
            mock.patch.object(
                sync.socket,
                "getaddrinfo",
                side_effect=[gai_err, gai_err, [("ok",)]],
            ) as mock_getaddrinfo,
            mock.patch.object(sync.time, "sleep") as sleep,
        ):
            sync.wait_for_dns([("postgres", 5432)], retries=4, delay=1)

        self.assertEqual(mock_getaddrinfo.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_wait_for_dns_raises_after_exhausting_retries(self):
        """Propagate gaierror once all retries are exhausted."""
        gai_err = socket.gaierror(
            -3,
            "Temporary failure in name resolution",
        )
        with (
            mock.patch.object(
                sync.socket,
                "getaddrinfo",
                side_effect=gai_err,
            ),
            mock.patch.object(sync.time, "sleep") as sleep,
        ):
            with self.assertRaises(socket.gaierror):
                sync.wait_for_dns([("postgres", 5432)], retries=3, delay=1)

        self.assertEqual(sleep.call_count, 2)

    def test_start_zope_resets_startup_flag_on_transient_db_error(self):
        """Reset Zope2._began_startup and retry OperationalError."""

        def fake_make_wsgi_app(_cfg, _conf):
            sync.Zope2._began_startup = 1
            if fake_make_wsgi_app.calls == 0:
                fake_make_wsgi_app.calls += 1
                raise OperationalError("Temporary failure in name resolution")
            fake_make_wsgi_app.calls += 1
            sync.Zope2.bobo_application = object()

        fake_make_wsgi_app.calls = 0

        with (
            mock.patch.object(
                sync,
                "make_wsgi_app",
                side_effect=fake_make_wsgi_app,
            ),
            mock.patch.object(sync.Zope2, "_began_startup", 0),
            mock.patch.object(
                sync.Zope2,
                "bobo_application",
                None,
            ),
            mock.patch.object(sync.time, "sleep") as sleep,
        ):
            sync._start_zope("/app/etc/relstorage.conf", retries=3, delay=1)
            self.assertEqual(fake_make_wsgi_app.calls, 2)
            self.assertEqual(sleep.call_count, 1)

    def test_start_zope_does_not_retry_non_transient_errors(self):
        """Fail immediately on non-transient startup exceptions."""
        with (
            mock.patch.object(
                sync,
                "make_wsgi_app",
                side_effect=ValueError("bad config"),
            ) as mock_make,
            mock.patch.object(
                sync.Zope2,
                "bobo_application",
                None,
            ),
            mock.patch.object(sync.time, "sleep") as sleep,
        ):
            with self.assertRaises(ValueError):
                sync._start_zope(
                    "/app/etc/relstorage.conf", retries=3, delay=1
                )

        self.assertEqual(mock_make.call_count, 1)
        self.assertEqual(sleep.call_count, 0)
