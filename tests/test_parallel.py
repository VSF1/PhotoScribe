"""Several photos can be at the model at once; the number is a setting."""
import json
import threading
import time

import pytest

import photoscribe
from photoscribe import MetadataWriter, OllamaWorker, PhotoItem, PhotoMetadata, PhotoScribe
from test_metadata import _Resp, make_worker


@pytest.fixture
def run(qapp, monkeypatch):
    """Run a batch; returns the worker with .results, .logs, .status and .most."""
    monkeypatch.setattr(OllamaWorker, "_encode_image", lambda self, path: path)
    monkeypatch.setattr(MetadataWriter, "read_face_tags", lambda path: [])

    def go(count, parallel, model=None, **kw):
        photos = [PhotoItem(f"/x/{n}.jpg", f"{n}.jpg") for n in range(count)]
        w = make_worker(photos=photos, parallel=parallel, use_face_tags=False, **kw)
        w.results, w.logs, w.status = {}, [], {}
        w.active = w.most = 0
        lock = threading.Lock()

        def call(img, prompt):
            with lock:
                w.active += 1
                w.most = max(w.most, w.active)
            try:
                time.sleep(0.05)
                return (model or answer)(w, img)
            finally:
                with lock:
                    w.active -= 1
        w._call_ollama = call
        direct = photoscribe.Qt.DirectConnection
        w.result.connect(lambda i, r: w.results.__setitem__(i, r), direct)
        w.progress.connect(lambda i, s: w.status.__setitem__(i, s), direct)
        w.log_message.connect(lambda m: w.logs.append(m), direct)
        w.run()
        return w
    return go


def answer(w, img):
    return json.dumps({"title": img, "caption": "C", "keywords": ["k"]})


@pytest.mark.parametrize("parallel", [1, 3])
def test_that_many_at_once_and_no_more(run, parallel):
    w = run(9, parallel)
    assert w.most == parallel
    # every photo got its own answer
    assert {i: r.title for i, r in w.results.items()} == {
        i: f"/x/{i}.jpg" for i in range(9)}
    assert w.batch_processed == 9


def test_one_at_a_time_keeps_the_order(run):
    assert list(run(5, 1).results) == [0, 1, 2, 3, 4]


def test_more_threads_than_photos(run):
    assert len(run(2, 8).results) == 2


def test_one_failure_does_not_stop_the_others(run):
    def model(w, img):
        if "2" in img:
            raise ValueError("broken")
        return answer(w, img)
    w = run(6, 3, model)
    assert isinstance(w.results.pop(2), str)
    assert len(w.results) == 5
    assert all(isinstance(r, PhotoMetadata) for r in w.results.values())


def test_a_retry_only_raises_its_own_budget(run):
    seen = []

    def model(w, img):
        seen.append((img, w._token_budget()))
        if "1" in img and w._token_budget() == 100:
            return "not json"
        return answer(w, img)
    w = run(6, 3, model, max_tokens=100)
    assert [b for i, b in seen if "1" in i] == [100, 200]
    assert {b for i, b in seen if "1" not in i} == {100}
    assert w.max_tokens == 100
    assert any(m.startswith("1.jpg: Empty") for m in w.logs)


def test_the_budget_is_sent_to_the_server(monkeypatch):
    sent = []
    monkeypatch.setattr(photoscribe.requests, "post", lambda url, json=None, timeout=None:
                        sent.append(json) or _Resp(payload={
                            "message": {"content": "{}"},
                            "choices": [{"message": {"content": "{}"}}]}))
    w = make_worker(max_tokens=100)
    w._local.budget_factor = 2
    w._call_ollama("x", "p")
    w._call_openai("x", "p")
    assert sent[0]["options"]["num_predict"] == sent[1]["max_tokens"] == 200


def test_stopping_sends_no_more_photos(run):
    def model(w, img):
        w.cancel()
        return answer(w, img)
    w = run(9, 2, model)
    assert 1 <= len(w.results) <= 2
    # and none is left looking busy
    assert all(s == "pending" for i, s in w.status.items() if i not in w.results)


def test_the_setting_is_saved_and_used(qtbot):
    w = PhotoScribe()
    qtbot.addWidget(w)
    w._refresh_timer.stop()
    try:
        w.parallel_spinbox.setValue(3)
        assert w._worker_settings([])["parallel"] == 3
        w._save_settings()
        other = PhotoScribe()
        qtbot.addWidget(other)
        other._refresh_timer.stop()
        assert other.parallel_spinbox.value() == 3
    finally:
        w.settings.remove("parallel")
