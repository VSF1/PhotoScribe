"""Looking for models mustn't freeze the window or apply stale results."""
import threading
import time

import pytest

import photoscribe

LOCAL = "http://localhost:11434"


@pytest.fixture
def window(qtbot, monkeypatch):
    monkeypatch.setattr(photoscribe, "find_models", lambda url, key="": ([], "", url))
    w = photoscribe.PhotoScribe()
    qtbot.addWidget(w)
    w._refresh_timer.stop()
    w.backend_combo.setCurrentIndex(0)
    w._refresh_timer.stop()
    w.ollama_url.setText(LOCAL)
    return w


def _models(w):
    return [w.model_combo.itemText(i) for i in range(w.model_combo.count())]


def test_switching_backend_doesnt_block(window, qtbot, monkeypatch):
    release = threading.Event()

    def slow(url, key=""):
        release.wait(10)
        return ["gemma4:12b"], "LM Studio", url
    monkeypatch.setattr(photoscribe, "find_models", slow)
    start = time.monotonic()
    window.backend_combo.setCurrentIndex(1)
    qtbot.waitUntil(lambda: "Looking" in window.ollama_status.text(), timeout=3000)
    assert time.monotonic() - start < 2
    assert not window.refresh_btn.isEnabled()
    release.set()
    qtbot.waitUntil(lambda: _models(window) == ["gemma4:12b"], timeout=3000)
    assert window.refresh_btn.isEnabled()
    assert "1 model" in window.ollama_status.text()


def test_result_for_the_previous_backend_is_ignored(window):
    window._refresh_models()
    old = window._model_check
    window.backend_combo.setCurrentIndex(2)
    window._apply_models(old, LOCAL, (["old-model"], "Ollama", LOCAL))
    assert "old-model" not in _models(window)
    assert "OpenAI" in window.ollama_status.text()


def test_an_address_being_edited_is_left_alone(window):
    window._refresh_models()
    window.ollama_url.setText("http://192.168.1.5")
    window._apply_models(window._model_check, LOCAL,
                         (["m"], "LM Studio", "http://localhost:1234"))
    assert window.ollama_url.text() == "http://192.168.1.5"
    assert _models(window) == [] and window.refresh_btn.isEnabled()


def test_falls_back_to_a_local_server(monkeypatch):
    asked = []

    class Reply:
        def raise_for_status(self):
            pass

        def json(self):
            return {"data": [{"id": "gemma-4-12b"}, {"id": "text-embed"}]}

    def get(url, **kw):
        asked.append(url)
        if url != "http://localhost:1234/v1/models":
            raise photoscribe.requests.exceptions.ConnectionError
        return Reply()
    monkeypatch.setattr(photoscribe.requests, "get", get)
    assert photoscribe.find_models("http://far:1") == (
        ["gemma-4-12b"], "LM Studio", "http://localhost:1234")
    assert asked[0] == "http://far:1/api/tags"


@pytest.mark.parametrize("start,label,address,index,backend", [
    (0, "LM Studio", "http://localhost:1234", 1, "openai"),
    (1, "Ollama", LOCAL, 0, "ollama"),
])
def test_menu_matches_the_server_found(window, start, label, address, index, backend):
    window.backend_combo.setCurrentIndex(start)
    window._refresh_timer.stop()
    window._refresh_models()
    url = window.ollama_url.text()
    window._apply_models(window._model_check, url, (["m"], label, address))
    assert window.backend_combo.currentIndex() == index
    assert window.backend == backend == window.settings.value("backend")
    assert window.ollama_url.text() == address
    assert _models(window) == ["m"]
    assert not window._refresh_timer.isActive()  # no second search
    assert label in window.status_label.text()


def test_menu_is_kept_when_nothing_answers(window):
    window.backend_combo.setCurrentIndex(1)
    window._refresh_timer.stop()
    window._refresh_models()
    url = window.ollama_url.text()
    window._apply_models(window._model_check, url, ([], "", url))
    assert window.backend_combo.currentIndex() == 1
    assert window.backend == "openai"


def _check(w, address, answered):
    """Look for models at address, with the server at answered replying."""
    w.ollama_url.setText(address)
    w._refresh_models()
    w._apply_models(w._model_check, address, (["m"], "Ollama", answered))


def _saved(w):
    return w.settings.value("ollama_url")


def test_server_is_saved_on_connecting(window):
    _check(window, "http://192.168.1.5:11434", "http://192.168.1.5:11434")
    assert _saved(window) == "http://192.168.1.5:11434"
    again = photoscribe.PhotoScribe()
    again._refresh_timer.stop()
    assert again.ollama_url.text() == "http://192.168.1.5:11434"


def test_a_stand_in_doesnt_replace_the_users_server(window):
    _check(window, "http://192.168.1.5:11434", LOCAL)
    assert window.ollama_url.text() == LOCAL
    window._save_settings()
    assert _saved(window) == "http://192.168.1.5:11434"
    assert "kept for the next start" in window.log_text.toPlainText()


def test_choosing_another_server_drops_the_old_one(window, qtbot):
    _check(window, "http://192.168.1.5:11434", LOCAL)
    window.ollama_url.clear()
    qtbot.keyClicks(window.ollama_url, "http://10.0.0.2")
    window._save_settings()
    assert _saved(window) == "http://10.0.0.2"

    _check(window, "http://192.168.1.5:11434", LOCAL)
    window.backend_combo.setCurrentIndex(1)
    window._refresh_timer.stop()
    window._save_settings()
    assert _saved(window) == "http://localhost:1234"


def test_between_local_servers_the_one_found_is_saved(window):
    _check(window, LOCAL, "http://localhost:1234")
    assert _saved(window) == "http://localhost:1234"
