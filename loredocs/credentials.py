"""The one place LoreDocs reads the admin token, UI token and Notion token (SH-109188).

Source and PyPI builds read the environment and the OS keychain. The Claude
plugin build REPLACES this file with a variant (scripts/lib/plugin_overlays/
loredocs/) that reads only the plugin's sensitive userConfig Notion setting,
has no admin token, no UI token and no keychain access. Callers must go
through these functions; scripts/check_plugin_credentials.py reports any other
credential read in the shipped plugin tree.
"""

import os

KEYCHAIN_SERVICE = "loredocs"
KEYCHAIN_NOTION_USER = "notion_token"


def admin_token():
    """LOREDOCS_ADMIN_TOKEN, or '' when unset."""
    return os.environ.get("LOREDOCS_ADMIN_TOKEN", "")


def ui_token():
    """LOREDOCS_UI_TOKEN, or None when unset."""
    return os.environ.get("LOREDOCS_UI_TOKEN")


def notion_token_from_env():
    """NOTION_TOKEN from the environment, stripped; '' when unset."""
    return os.environ.get("NOTION_TOKEN", "").strip()


def keychain_notion_token():
    """The Notion token stored in the OS keychain, or '' (also when keyring is absent)."""
    try:
        import keyring
        return keyring.get_password(KEYCHAIN_SERVICE, KEYCHAIN_NOTION_USER) or ""
    except Exception:
        return ""


def keychain_set_notion_token(token):
    """Store the Notion token in the OS keychain. Raises ImportError without keyring."""
    import keyring
    keyring.set_password(KEYCHAIN_SERVICE, KEYCHAIN_NOTION_USER, token)


def keychain_clear_notion_token():
    """Remove the Notion token from the OS keychain. Raises ImportError without keyring."""
    import keyring
    keyring.delete_password(KEYCHAIN_SERVICE, KEYCHAIN_NOTION_USER)


def notion_setting_hint():
    """How to fill in a missing plugin setting; None here, because only the plugin has one."""
    return None


def notion_required_modules():
    """(distribution name, import name) pairs the Notion import needs."""
    return (("notion-client", "notion_client"), ("keyring", "keyring"))
