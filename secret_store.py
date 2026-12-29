"""Keeps the API key in the system keyring: Keychain on macOS, Credential
Manager on Windows, Secret Service (GNOME Keyring, KWallet) on Linux."""

_SERVICE = "PhotoScribe"
_USER = "api_key"


class SecretStoreError(Exception):
    """The keyring is missing, locked or refused the request."""


def _call(name, *args):
    # Imported on use: nobody without a saved key should wait for a keyring,
    # or be asked to unlock one.
    try:
        import keyring
        return getattr(keyring, name)(_SERVICE, _USER, *args)
    except ImportError as e:
        raise SecretStoreError(
            "the keyring package is missing. Run install.bat or install.sh, "
            "or: pip install keyring") from e
    except Exception as e:  # backends raise many types of their own
        raise SecretStoreError(str(e) or type(e).__name__) from e


def load_api_key():
    return _call("get_password") or ""


def save_api_key(key):
    """Store the key, or remove the stored one if key is empty."""
    if key:
        _call("set_password", key)
    elif load_api_key():
        _call("delete_password")
