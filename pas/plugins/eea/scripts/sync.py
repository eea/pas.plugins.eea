"""Sync users."""

import argparse
import logging
import os
import re
import socket
import time
from datetime import datetime
from urllib.parse import urlparse

import transaction
import Zope2
from AccessControl.SecurityManagement import newSecurityManager
from AccessControl.users import system as system_user
from Testing.makerequest import makerequest
from Zope2.Startup.run import make_wsgi_app

from zope.component.hooks import setSite
from zope.globalrequest import setRequest

from pas.plugins.eea.sync import SyncEntra

logger = logging.getLogger(__name__)

DEFAULT_DNS_RETRIES = 15
DEFAULT_START_RETRIES = 3
DEFAULT_RETRY_DELAY = 2

_DSN_HOST_RE = re.compile(r"\bhost\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|(\S+))")
_DSN_PORT_RE = re.compile(r"\bport\s*=\s*(?:'(\d+)'|\"(\d+)\"|(\d+))")

parser = argparse.ArgumentParser(
    prog="EEAEntraSync",
    description="Sync users and groups from EEA Entra ID",
    epilog="Always runs a full sync.",
)

parser.add_argument(
    "--portal",
    dest="portal_id",
    required=True,
    help="Portal ID",
)


def _parse_uri_hosts(dsn):
    """Extract (host, port) pairs from a single- or multi-host libpq URI."""
    parsed = urlparse(dsn)
    host_section = parsed.netloc.rsplit("@", 1)[-1]
    hosts = []
    for entry in host_section.split(","):
        entry = entry.strip()
        if not entry or entry.startswith("/") or "$(" in entry:
            continue
        if entry.startswith("["):
            host, _, rest = entry[1:].partition("]")
            raw_port = rest[1:] if rest.startswith(":") else ""
        elif ":" in entry:
            host, raw_port = entry.rsplit(":", 1)
        else:
            host, raw_port = entry, ""
        port = int(raw_port) if raw_port.isdigit() else 5432
        if host:
            hosts.append((host, port))
    return hosts


def _parse_dsn_hosts(dsn):
    """Extract (host, port) pairs from a libpq URI or key-value DSN."""
    if not dsn:
        return []
    stripped = dsn.strip()
    if stripped.startswith(("postgresql://", "postgres://")):
        return _parse_uri_hosts(stripped)

    host_match = _DSN_HOST_RE.search(stripped)
    if not host_match:
        return []
    raw_hosts = next(group for group in host_match.groups() if group)
    port_match = _DSN_PORT_RE.search(stripped)
    port = (
        int(next(group for group in port_match.groups() if group))
        if port_match
        else 5432
    )
    hosts = []
    for host in raw_hosts.split(","):
        host = host.strip()
        if host and not host.startswith("/") and "$(" not in host:
            hosts.append((host, port))
    return hosts


def _extract_db_hosts(zope_conf=None):
    """Collect database (host, port) targets from env vars or zope.conf."""
    hosts = []
    hosts.extend(_parse_dsn_hosts(os.environ.get("RELSTORAGE_DSN")))

    zeo_address = os.environ.get("ZEO_ADDRESS", "").strip()
    if zeo_address and not zeo_address.startswith("/"):
        if ":" in zeo_address:
            host, raw_port = zeo_address.rsplit(":", 1)
            port = int(raw_port) if raw_port.isdigit() else 8080
        else:
            host, port = zeo_address, 8080
        if host:
            hosts.append((host, port))

    if not hosts and zope_conf and os.path.isfile(zope_conf):
        with open(zope_conf, encoding="utf-8", errors="ignore") as conf_file:
            for line in conf_file:
                if "dsn" in line.lower():
                    hosts.extend(_parse_dsn_hosts(line))

    return list(dict.fromkeys(hosts))


def wait_for_dns(
    hosts,
    retries=DEFAULT_DNS_RETRIES,
    delay=DEFAULT_RETRY_DELAY,
):
    """Wait until each database host resolves via system DNS."""
    for host, port in hosts:
        for attempt in range(1, retries + 1):
            try:
                socket.getaddrinfo(host, port)
                break
            except OSError as exc:
                if attempt == retries:
                    raise
                logger.warning(
                    "DNS lookup failed for %s (%s/%s): %s. Retrying in %ss...",
                    host,
                    attempt,
                    retries,
                    exc,
                    delay,
                )
                time.sleep(delay)


def _wait_for_db_dns(zope_conf):
    """Wait for database DNS before Zope starts, without failing the sync."""
    try:
        wait_for_dns(_extract_db_hosts(zope_conf))
    except Exception as exc:
        logger.warning(
            "Database DNS check failed (%s: %s). Starting Zope anyway.",
            type(exc).__name__,
            exc,
        )


def _is_transient_db_error(exc):
    """Return True for transient network or database operational errors."""
    return (
        isinstance(
            exc,
            (socket.gaierror, socket.herror, ConnectionError, TimeoutError),
        )
        or type(exc).__name__ == "OperationalError"
    )


def _start_zope(
    zope_conf,
    retries=DEFAULT_START_RETRIES,
    delay=DEFAULT_RETRY_DELAY,
):
    """Start the Zope WSGI app, retrying transient database startup errors."""
    for attempt in range(1, retries + 1):
        try:
            make_wsgi_app({}, zope_conf)
            break
        except Exception as exc:
            if (
                Zope2.bobo_application is not None
                or not _is_transient_db_error(exc)
                or attempt == retries
            ):
                raise
            logger.warning(
                "Zope database startup failed (%s/%s): %s. Retrying in %ss...",
                attempt,
                retries,
                exc,
                delay,
            )
            Zope2._began_startup = 0
            time.sleep(delay)
    if Zope2.bobo_application is None:
        raise RuntimeError("Zope started without opening the database")


def run_standalone():
    """Run the sync script standalone.

    Initialization copied from zconsole run.
    """
    parser.add_argument(
        "--zope-conf",
        dest="zope_conf",
        required=True,
        help="Path to zope.conf",
    )
    args = parser.parse_args()
    _wait_for_db_dns(args.zope_conf)
    _start_zope(args.zope_conf)
    app = Zope2.app()
    app = makerequest(app)
    app.REQUEST["PARENTS"] = [app]
    setRequest(app.REQUEST)
    newSecurityManager(None, system_user)
    run(app)


def run(app):
    """Run the sync script.

    Normally this would be called from zconsole run, but that command does not
    pass on script arguments, so there is no way to specify the portal id.
    """
    args = parser.parse_args()
    portal = app[args.portal_id]
    setSite(portal)

    syncer = SyncEntra()

    logger.info("Syncing users and groups...")
    t0 = datetime.now()
    syncer.sync_all()
    seconds = (datetime.now() - t0).total_seconds()
    logger.info("Transaction commit...")
    transaction.commit()
    logger.info("...sync complete after %s seconds.", seconds)


if __name__ == "__main__":
    logger.warning(
        "This will fail when called with zconsole run, as that "
        "command doesn't pass the arguments to this script, so there "
        "is no way to provide the portal id."
    )
    run(Zope2.app())
