"""Utils."""

import typing

try:
    from pas.plugins.authomatic.config import DEFAULT_ID as DEFAULT_AUTHOMATIC_ID
except ImportError:
    from pas.plugins.authomatic.interfaces import DEFAULT_ID as DEFAULT_AUTHOMATIC_ID

from plone import api

from .interfaces import DEFAULT_ID

if typing.TYPE_CHECKING:
    from pas.plugins.authomatic.plugin import AuthomaticPlugin

    from pas.plugins.eea.plugin import EEAEntraPlugin


def get_plugin() -> "EEAEntraPlugin":
    """Returns the EEAEntraPlugin."""
    return api.portal.get().acl_users.get(DEFAULT_ID)


def get_authomatic_plugin() -> "AuthomaticPlugin":
    """Returns the AuthomaticPlugin."""
    return api.portal.get().acl_users.get(DEFAULT_AUTHOMATIC_ID)


def get_provider_name(cfg, default="microsoft"):
    """Returns the configured provider name. Default is "microsoft"."""
    for name, settings in cfg.items():
        if settings.get("class_") == "authomatic.providers.oauth2.MicrosoftOnline":
            return name
    return default
