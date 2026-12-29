"""With auto-write on, photos are written while the next ones are generated."""
import json
import threading

import pytest

import photoscribe
from photoscribe import (MetadataWriter, MetadataWriteWorker, OllamaWorker,
                         PhotoItem, PhotoMetadata, PhotoScribe)
from test_metadata import make_jpeg, needs_exiftool


@pytest.fixture
def window(qtbot, monkeypatch, tmp_path):
    """Four photos, a model that waits at `hold` and a recorded writer."""
    w = PhotoScribe()
    qtbot.addWidget(w)
    w._refresh_timer.stop()
    w.backend_combo.setCurrentIndex(0)
    w._refresh_timer.stop()
    w.model_combo.addItem("m")
    w._set_keyword_tree("")
    w.auto_write_check.setChecked(True)
    w.photos = [PhotoItem(str(tmp_path / f"{n}.jpg"), f"{n}.jpg") for n in "abcd"]
    w._refresh_photo_table()

    w.calls, w.hold = 0, {}        # hold: {call number: Event to wait for}

    def model(self, img, prompt):
        w.calls += 1
        n = w.calls
        if n in w.hold:
            assert w.hold[n].wait(20)
        return json.dumps({"title": f"T{n}", "caption": "C", "keywords": ["k"]})
    monkeypatch.setattr(OllamaWorker, "_call_ollama", model)
    monkeypatch.setattr(OllamaWorker, "_encode_image", lambda self, path: "x")
    w.shown = []
    monkeypatch.setattr(photoscribe.QMessageBox, "information",
                        lambda *a: w.shown.append(a[2]))
    w.idle = lambda: qtbot.waitUntil(
        lambda: w.worker is None and w._write_worker is None
        and not w._auto_writing, timeout=20000)
    yield w
    for e in w.hold.values():
        e.set()
    w.idle()
    w.photos = []


@pytest.fixture
def writer(window, monkeypatch):
    """Records writes instead of running ExifTool."""
    class Log(list):
        gate = None        # Event that a write waits for
        fail = ()          # names whose first write fails
        active = most = 0  # writes running at once
    log = Log()

    def run(self):
        log.active += 1
        log.most = max(log.most, log.active)
        if log.gate:
            assert log.gate.wait(20)
        ok = 0
        for path, meta in self.items:
            name = path[-5]
            log.append((name, meta.title))
            if name in log.fail and [n for n, _ in log].count(name) == 1:
                continue
            self.written.append(path)
            ok += 1
        log.active -= 1
        self.finished_writing.emit(ok, len(self.items) - ok)
    monkeypatch.setattr(MetadataWriteWorker, "run", run)
    monkeypatch.setattr(MetadataWriter, "check_exiftool", lambda: True)
    return log


def test_photo_is_written_while_the_next_is_generated(window, writer, qtbot):
    window.hold[2] = threading.Event()
    window._start_processing()
    qtbot.waitUntil(lambda: writer == [("a", "T1")], timeout=10000)
    qtbot.waitUntil(lambda: window._write_worker is None, timeout=10000)
    assert window.worker is not None and window.photos[1].status == "processing"
    assert "Processing" in window.status_label.text()   # not the write's text
    assert not window.write_btn.isEnabled() and not window.shown
    window.hold[2].set()
    window.idle()
    assert [n for n, _ in writer] == list("abcd")
    assert writer.most == 1
    assert len(window.shown) == 1 and "written to 4 file(s)" in window.shown[0]
    assert window.write_btn.isEnabled()


def test_generation_doesnt_wait_for_a_slow_write(window, writer, qtbot):
    writer.gate = threading.Event()
    window._start_processing()
    qtbot.waitUntil(lambda: window.worker is None, timeout=10000)
    assert [p.status for p in window.photos] == ["done"] * 4 and not writer
    assert not window.write_btn.isEnabled()
    window._write_metadata()                 # must not start a second writer
    assert "Wait" in window.status_label.text()
    writer.gate.set()
    window.idle()
    assert sorted(n for n, _ in writer) == list("abcd") and writer.most == 1
    assert len(window.shown) == 1


def test_an_edit_during_the_run_is_written_at_the_end(window, writer, qtbot):
    window.hold[4] = threading.Event()
    window._start_processing()
    qtbot.waitUntil(lambda: len(writer) == 3 and window._write_worker is None,
                    timeout=10000)
    window.photos[0].metadata.title = "edited"
    window.hold[4].set()
    window.idle()
    assert writer[-1] == ("a", "edited") and len(writer) == 5
    assert "written to 4 file(s)" in window.shown[0]


@pytest.mark.parametrize("fail,errors", [("b", 0), ("", 0)])
def test_a_failed_write_is_tried_once_more(window, writer, fail, errors):
    writer.fail = fail
    window._start_processing()
    window.idle()
    assert len(writer) == 4 + len(fail)
    assert "written to 4 file(s)" in window.shown[0]
    assert f"Errors: {errors}" in window.shown[0]


def test_only_this_runs_photos_are_written(window, writer):
    window.photos[0].status = "done"
    window.photos[0].metadata = PhotoMetadata(title="before")
    window._regenerate_photos([2])
    window.idle()
    assert [n for n, _ in writer] == ["c"]


def test_nothing_is_written_when_off(window, writer):
    window.auto_write_check.setChecked(False)
    window._start_processing()
    window.idle()
    assert writer == [] and window.shown == [] and window.write_btn.isEnabled()


def test_stopping_still_writes_what_is_finished(window, writer, qtbot):
    window.hold[2] = threading.Event()
    window._start_processing()
    qtbot.waitUntil(lambda: window.photos[0].status == "done", timeout=10000)
    window._stop_processing()
    window.hold[2].set()
    window.idle()
    done = [p.filename[0] for p in window.photos if p.status == "done"]
    assert [n for n, _ in writer] == done and "a" in done


def test_clear_all_finishes_queued_writes_quietly(window, writer, qtbot):
    writer.gate = threading.Event()
    window.hold[3] = threading.Event()
    window._start_processing()
    qtbot.waitUntil(lambda: window.photos[1].status == "done", timeout=10000)
    window._clear_all()
    writer.gate.set()
    window.hold[3].set()
    window.idle()
    assert [n for n, _ in writer] == ["a", "b"] and not window.shown


def test_closing_starts_no_more_writes(window, writer, qtbot, monkeypatch):
    writer.gate = threading.Event()
    window.hold[3] = threading.Event()
    window._start_processing()
    qtbot.waitUntil(lambda: window.photos[1].status == "done", timeout=10000)
    asked = []
    monkeypatch.setattr(photoscribe.QMessageBox, "question", lambda *a, **k:
                        asked.append(1) or photoscribe.QMessageBox.Yes)
    writer.gate.set()
    window.hold[3].set()
    window.close()
    window.idle()
    assert asked and [n for n, _ in writer] == ["a"]


@needs_exiftool
def test_real_files(window, tmp_path):
    for p in window.photos:
        make_jpeg(p.filepath)
    window.sidecar_check.setChecked(False)
    window._start_processing()
    window.idle()
    assert "written to 4 file(s).\nErrors: 0" in window.shown[0]
    for n, p in enumerate(window.photos, 1):
        assert MetadataWriter.read_existing_metadata(p.filepath) == (f"T{n}", "C", ["k"])


def test_writing_by_hand_works_as_before_when_off(window, writer, monkeypatch, qtbot):
    """One question, one write of all finished photos, one summary."""
    window.auto_write_check.setChecked(False)
    window._start_processing()
    window.idle()
    asked = []
    monkeypatch.setattr(photoscribe.QMessageBox, "question", lambda *a, **k:
                        asked.append(1) or photoscribe.QMessageBox.Yes)
    window.write_btn.click()
    qtbot.waitUntil(lambda: len(window.shown) == 1, timeout=10000)
    window.idle()
    assert [n for n, _ in writer] == list("abcd")
    assert len(asked) == 1 and len(window.shown) == 1


def test_photos_generated_in_parallel_are_written_one_at_a_time(window, writer):
    window.parallel_spinbox.setValue(3)
    window._start_processing()
    window.idle()
    assert sorted(n for n, _ in writer) == list("abcd")
    assert writer.most == 1 and len(window.shown) == 1
    assert {(p.filename[0], p.metadata.title) for p in window.photos} == set(writer)
