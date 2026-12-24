"""Plugin build of the credentials seam (SH-109188). Generated into plugin/ only.

The Claude plugin never reads a credential from the user's machine. The Notion
token arrives as the sensitive userConfig setting `notion_token`, exported as
the plugin option variable below. The admin token and the web UI token do not
exist in this build, and nothing here touches the OS keychain.
"""

import os

SETTING_ENV = "CLAUDE_PLUGIN_OPTION_NOTION_TOKEN"
_NO_KEYCHAIN = "The OS keychain is not used by the plugin build; set the Notion token in the plugin settings."


def admin_token():
    """No admin token in the plugin build: the admin tool is never registered."""
    return ""


def ui_token():
    """No web UI token in the plugin build (the UI is a separate CLI command)."""
    return None


def notion_token_from_env():
    """The Notion setting; '' when unset or still the literal ${user_config...} text."""
    value = os.environ.get(SETTING_ENV, "").strip()
    return "" if value.startswith("${") else value


def keychain_notion_token():
    return ""


def keychain_set_notion_token(token):
    raise RuntimeError(_NO_KEYCHAIN)


def keychain_clear_notion_token():
    raise RuntimeError(_NO_KEYCHAIN)


def notion_setting_hint():
    """What to do when the Notion setting is empty (import stays off); None when it is set."""
    if notion_token_from_env():
        return None
    return "Fill in the Notion integration token in the plugin settings, then restart Claude Code."


def notion_required_modules():
    return (("notion-client", "notion_client"),)
