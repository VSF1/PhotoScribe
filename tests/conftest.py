"""Keeps every test away from the developer's real settings and keyring."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import photoscribe


@pytest.fixture(scope="session", autouse=True)
def _isolated_settings(tmp_path_factory):
    """Keep the test run away from the developer's real PhotoScribe settings.

    The window loads its preferences on construction via
    QSettings("PhotoScribe", "PhotoScribe"), and that constructor always opens
    the native store (Qt ignores setDefaultFormat for it). So tests read, and
    some once wrote, the live settings: they failed as soon as real posts were
    ticked, and a GPS setting leaked into live prefs. Swap in a QSettings that
    sends those named settings to a throwaway .ini instead."""
    from PySide6.QtCore import QSettings
    folder = str(tmp_path_factory.mktemp("qsettings"))

    class _ThrowawaySettings(QSettings):
        def __init__(self, *args, **kwargs):
            if len(args) == 2 and all(isinstance(a, str) for a in args):
                super().__init__(os.path.join(folder, f"{args[0]}-{args[1]}.ini"),
                                 QSettings.IniFormat)
            else:
                super().__init__(*args, **kwargs)

    patch = pytest.MonkeyPatch()
    patch.setattr(photoscribe, "QSettings", _ThrowawaySettings)
    yield
    patch.undo()


@pytest.fixture(autouse=True)
def fake_keyring(monkeypatch):
    """An in-memory keyring. Returns its contents: {(service, user): secret}."""
    import keyring
    store = {}
    monkeypatch.setattr(keyring, "get_password", lambda s, u: store.get((s, u)))
    monkeypatch.setattr(keyring, "set_password",
                        lambda s, u, p: store.__setitem__((s, u), p))
    monkeypatch.setattr(keyring, "delete_password", lambda s, u: store.pop((s, u)))
    return store
