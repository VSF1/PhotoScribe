"""Photos show in Results as they finish, without disturbing the user."""
import pytest

from photoscribe import PhotoItem, PhotoMetadata, PhotoScribe


@pytest.fixture
def window(qtbot):
    w = PhotoScribe()
    qtbot.addWidget(w)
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
