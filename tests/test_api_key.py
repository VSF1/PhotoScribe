"""The API key goes in the system keyring, never in the settings file."""
import sys

import keyring
import pytest

import photoscribe
from test_metadata import qapp  # noqa: F401

SLOT = ("PhotoScribe", "api_key")


@pytest.fixture
def settings(qapp):
    s = photoscribe.QSettings("PhotoScribe", "PhotoScribe")

    def clear():
        s.remove("api_key")
        s.remove("api_key_in_keyring")
        s.sync()
    clear()
    yield s
    clear()


def _on_disk(settings):
    settings.sync()
    with open(settings.fileName(), encoding="utf-8") as f:
        return f.read()


def test_saved_and_loaded(settings, fake_keyring):
    w = photoscribe.PhotoScribe()
    w.api_key_edit.setText(" sk-secret ")
    w._save_settings()
    assert fake_keyring == {SLOT: "sk-secret"}
    assert "sk-secret" not in _on_disk(settings)
    assert photoscribe.PhotoScribe().api_key_edit.text() == "sk-secret"


def test_clearing_the_field_removes_it(settings, fake_keyring):
    w = photoscribe.PhotoScribe()
    w.api_key_edit.setText("k")
    w._save_settings()
    w.api_key_edit.clear()
    w._save_settings()
    assert fake_keyring == {}
    assert photoscribe.PhotoScribe().api_key_edit.text() == ""


def test_plain_text_key_is_moved(settings, fake_keyring):
    settings.setValue("api_key", "sk-old")
    settings.sync()
    w = photoscribe.PhotoScribe()
    assert w.api_key_edit.text() == "sk-old"
    assert fake_keyring == {SLOT: "sk-old"}
    assert "sk-old" not in _on_disk(settings)


def _broken(*a):
    raise RuntimeError("no keyring here")


def test_old_key_is_kept_if_it_cant_be_moved(settings, monkeypatch):
    settings.setValue("api_key", "sk-old")
    settings.sync()
    monkeypatch.setattr(keyring, "set_password", _broken)
    w = photoscribe.PhotoScribe()
    w._save_settings()
    assert w.api_key_edit.text() == "sk-old"
    assert "sk-old" in _on_disk(settings)
    assert "no keyring here" in w.log_text.toPlainText()


def test_new_key_isnt_written_to_disk_without_a_keyring(settings, monkeypatch):
    monkeypatch.setattr(keyring, "set_password", _broken)
    w = photoscribe.PhotoScribe()
    w.api_key_edit.setText("sk-new")
    w._save_settings()
    assert "sk-new" not in _on_disk(settings)
    assert w._worker_settings(post_targets=[])["api_key"] == "sk-new"


def test_keyring_is_left_alone_without_a_key(settings, monkeypatch):
    calls = []
    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(keyring, name, lambda *a: calls.append(a))
    photoscribe.PhotoScribe()._save_settings()
    assert calls == []


def test_missing_keyring_package_is_explained(settings, monkeypatch):
    monkeypatch.setitem(sys.modules, "keyring", None)
    w = photoscribe.PhotoScribe()
    w.api_key_edit.setText("sk-new")
    w._save_settings()
    assert "pip install keyring" in w.log_text.toPlainText()
    assert "not saved" in w.status_label.text()
