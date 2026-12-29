"""Photos show in Results as they finish, without disturbing the user."""
import json
import os
import threading
from types import SimpleNamespace

import pytest

from photoscribe import (OllamaWorker, PhotoItem, PhotoMetadata, PhotoScribe,
                         format_duration, format_seconds)


@pytest.fixture
def window(qtbot):
    w = PhotoScribe()
    qtbot.addWidget(w)
    w.auto_write_check.setChecked(False)  # may be saved by another test
    w.photos = [PhotoItem(f"/x/{n}.jpg", f"{n}.jpg") for n in "abcd"]
    w._refresh_photo_table()
    yield w
    w.photos = []


def finish(w, index, title):
    w._on_result(index, PhotoMetadata(title=title, keywords=["k"]))


def names(w):
    t = w.results_table
    return "".join(t.item(r, 1).text()[0] for r in range(t.rowCount()))


def test_first_photo_shows_at_once(window):
    finish(window, 0, "A")
    assert names(window) == "a"
    assert window.detail_title.text() == "A"
    assert window.results_pos_label.text() == "1 / 1"
    window._on_result(1, "Error: no")
    assert names(window) == "a"


def test_edits_stay_with_their_photo(window):
    """A photo finishing above the open one moves its row."""
    finish(window, 2, "C")
    window.detail_title.setText("C edited")
    window.detail_title.setCursorPosition(1)
    finish(window, 0, "A")
    finish(window, 3, "D")
    assert names(window) == "acd"
    assert window.results_table.currentRow() == 1
    assert window.results_pos_label.text() == "2 / 3"
    assert window.detail_title.text() == "C edited"
    assert window.detail_title.cursorPosition() == 1
    window.detail_caption.setPlainText("still C")
    assert window.photos[2].metadata.caption == "still C"
    assert window.photos[0].metadata.title == "A"
    assert window.photos[0].metadata.caption == ""


def test_regenerated_photo_comes_back_with_new_text(window, monkeypatch):
    monkeypatch.setattr(window, "_start_processing", lambda: None)
    for i, t in enumerate("ABC"):
        finish(window, i, t)
    window.results_table.selectRow(1)
    window._regenerate_photos([1])
    assert names(window) == "ac"
    finish(window, 1, "B new")
    assert names(window) == "abc"
    assert window.detail_title.text() == "B new"


def test_editing_a_neighbour_keeps_it_open(window, monkeypatch):
    monkeypatch.setattr(window, "_start_processing", lambda: None)
    for i, t in enumerate("ABC"):
        finish(window, i, t)
    window.results_table.selectRow(1)
    window._regenerate_photos([1])
    window.detail_title.setText("C edited")
    finish(window, 1, "B new")
    assert window.detail_title.text() == "C edited"
    assert window.photos[2].metadata.title == "C edited"
    assert window.photos[1].metadata.title == "B new"


def test_regenerating_everything_empties_the_panel(window, monkeypatch):
    monkeypatch.setattr(window, "_start_processing", lambda: None)
    finish(window, 0, "A")
    window._regenerate_photos([0])
    assert names(window) == "" and window.detail_title.text() == ""
    finish(window, 0, "A2")
    assert window.detail_title.text() == "A2"


def test_scroll_position_is_kept(window, qapp):
    window.photos = [PhotoItem(f"/x/{n}.jpg", f"{n}.jpg") for n in range(80)]
    window._refresh_photo_table()
    window.show()
    window.tabs.setCurrentIndex(window._results_tab_index)
    for i in range(79):
        finish(window, i, str(i))
    qapp.processEvents()
    bar = window.results_table.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    before = bar.value()
    assert before > 0
    finish(window, 79, "79")
    assert bar.value() == before


def test_clear_all_drops_results_of_the_running_batch(window, qtbot, monkeypatch):
    """A late result went to whichever photo then had the same position."""
    started, release = threading.Event(), threading.Event()
    calls = []

    def slow(self, img, prompt):
        calls.append(1)
        started.set()
        release.wait(10)
        return '{"title": "Old", "caption": "Old", "keywords": ["old"]}'
    monkeypatch.setattr(OllamaWorker, "_call_ollama", slow)
    monkeypatch.setattr(OllamaWorker, "_encode_image", lambda self, path: "x")
    written = []
    monkeypatch.setattr(window, "_write_metadata", lambda **kw: written.append(1))
    window._refresh_timer.stop()
    window.backend_combo.setCurrentIndex(0)
    window._refresh_timer.stop()
    window.model_combo.addItem("m")
    window.auto_write_check.setChecked(True)

    window._start_processing()
    assert started.wait(5)
    window._clear_all()
    new = PhotoItem("/y/new.jpg", "new.jpg", status="done",
                    metadata=PhotoMetadata(title="New"))
    window._on_file_load_finished([new, PhotoItem("/y/2.jpg", "2.jpg")])
    assert "Stopping" in window.status_label.text()
    assert window.generate_btn.isHidden()  # one batch at a time
    release.set()
    qtbot.waitUntil(lambda: window.worker is None, timeout=5000)

    assert new.metadata.title == "New"
    assert [p.status for p in window.photos] == ["done", "pending"]
    assert len(calls) == 1 and not written
    assert not window.generate_btn.isHidden() and window.stop_btn.isEnabled()

    # and the next batch works as usual
    window._start_processing()
    qtbot.waitUntil(lambda: window.worker is None, timeout=5000)
    assert window.photos[1].metadata.title == "Old"
    assert written


def test_clear_all_drops_posts_being_written(window):
    finish(window, 0, "A")
    window._posts_photo = window.photos[0]
    window._clear_all()
    window._on_posts_result(0, PhotoMetadata(posts={"instagram": "x"}))
    assert window.photos == [] and window.results_table.rowCount() == 0


@pytest.mark.parametrize("seconds,readable,full", [
    (8.24, "8s", "8.2s"),
    (60, "1m 0s", "60.0s (1m 0s)"),
    (90.4, "1m 30s", "90.4s (1m 30s)"),
    (3599.7, "1h 0m 0s", "3599.7s (1h 0m 0s)"),
    (5410, "1h 30m 10s", "5410.0s (1h 30m 10s)"),
])
def test_durations(seconds, readable, full):
    assert format_duration(seconds) == readable
    assert format_seconds(seconds) == full


def test_batch_time_is_shown_both_ways(window):
    finish(window, 0, "A")
    window.worker = SimpleNamespace(
        batch_processed=1, batch_total_time=5410.0, batch_avg_time=8.24)
    window._on_finished()
    assert window.photo_count_label.text().endswith(
        "in 5410.0s (1h 30m 10s), average 8.2s per photo")


# ── Which photos are processed, and remembering them ──

@pytest.fixture
def folder(window, qtbot, monkeypatch, tmp_path):
    """The window with four photos in a real folder and an instant model."""
    monkeypatch.setattr(OllamaWorker, "_call_ollama", lambda self, img, prompt:
                        '{"title": "T", "caption": "C", "keywords": ["k"]}')
    monkeypatch.setattr(OllamaWorker, "_encode_image", lambda self, path: "x")
    window._refresh_timer.stop()
    window.backend_combo.setCurrentIndex(0)
    window._refresh_timer.stop()
    window.model_combo.addItem("m")
    window.photos = items(tmp_path)
    window._refresh_photo_table()
    window.written = []
    monkeypatch.setattr(window, "_write_metadata", lambda auto=False, photos=None:
                        window.written.append([p.filename for p in photos]))
    window.wait = lambda: qtbot.waitUntil(lambda: window.worker is None, timeout=5000)
    return tmp_path


def items(path, names="abcd"):
    return [PhotoItem(str(path / f"{n}.jpg"), f"{n}.jpg") for n in names]


def statuses(w):
    return [p.status for p in w.photos]


def test_one_photo_is_processed_and_written_alone(window, folder):
    window.auto_write_check.setChecked(True)
    window._regenerate_photos([2])
    assert window._gen_total == 1
    window.wait()
    assert statuses(window) == ["pending", "pending", "done", "pending"]
    window._regenerate_photos([0])
    window.wait()
    assert statuses(window) == ["done", "pending", "done", "pending"]
    assert window.written == [["c.jpg"], ["a.jpg"]]

    # Generate takes the rest, and writes only those
    window._start_processing()
    window.wait()
    assert statuses(window) == ["done"] * 4
    assert window.written[-1] == ["b.jpg", "d.jpg"]


def test_processed_photos_are_remembered_after_writing(window, folder, monkeypatch):
    monkeypatch.setattr("photoscribe.QMessageBox.information", lambda *a: None)
    window._regenerate_photos([1])
    window.wait()
    window.photos[1].metadata.title_written = "T"
    window._on_write_finished(1, 0)
    window._clear_all()
    window._on_file_load_finished(items(folder))
    assert statuses(window) == ["pending", "done", "pending", "pending"]
    assert window.photos[1].metadata.title_written == "T"


def test_each_photo_is_recorded_as_it_finishes(window, folder):
    finish(window, 0, "A")
    window.photos = items(folder)  # as after a crash
    assert window._load_progress([p.filepath for p in window.photos]) == 1


def test_photos_not_loaded_stay_on_record(window, folder):
    finish(window, 0, "A")
    window.photos = items(folder, "b")
    finish(window, 0, "B")
    window.photos = items(folder)
    window._load_progress([p.filepath for p in window.photos])
    assert statuses(window) == ["done", "done", "pending", "pending"]


def test_every_folder_has_its_own_record(window, folder):
    sub = folder / "sub"
    sub.mkdir()
    window.photos = items(folder, "a") + items(sub, "b")
    finish(window, 1, "B")
    window._save_progress()
    window.photos = items(sub, "b")
    assert window._load_progress([window.photos[0].filepath]) == 1


def test_a_record_covering_subfolders_is_still_read(window, folder):
    """Up to 1.8.5.7 the first photo's folder held them all."""
    window.photos = items(folder, "a") + items(folder / "sub", "b")
    window.photos[1].metadata = PhotoMetadata(title="B")
    window.photos[1].status = "done"
    (folder / window._PROGRESS_FILENAME).write_text(json.dumps(
        {"version": 1, "photos": [window._progress_entry(p) for p in window.photos]}))
    window.photos = items(folder, "a") + items(folder / "sub", "b")
    window._load_progress([p.filepath for p in window.photos])
    assert statuses(window) == ["pending", "done"]


def test_adding_photos_keeps_edits_made_since(window, folder):
    finish(window, 0, "A")
    window.photos[0].metadata.title = "edited"
    new = items(folder, "e")
    window._on_file_load_finished(new)
    assert window.photos[0].metadata.title == "edited"


@pytest.mark.skipif(os.name != "nt", reason="Windows paths")
def test_slashes_and_case_dont_matter(window, folder):
    finish(window, 0, "A")
    path = window.photos[0].filepath.replace("\\", "/").upper()
    window.photos = [PhotoItem(path, "a.jpg")]
    assert window._load_progress([path]) == 1


def test_a_damaged_record_is_ignored(window, folder):
    for text in ("{", "[]", '{"version": 1, "photos": [1]}'):
        (folder / window._PROGRESS_FILENAME).write_text(text)
        assert window._load_progress([p.filepath for p in window.photos]) == 0


def test_nothing_is_recorded_for_unprocessed_folders(window, folder):
    window._save_progress()
    assert list(folder.iterdir()) == []
