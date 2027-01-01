"""Saved keyword choices, AI group suggestions, editing several photos and
checking changes before writing."""
import json
import shutil
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QItemSelectionModel, Qt

import keyword_ai
import photoscribe
from keyword_ai import GroupSuggester, deeper_groups, first_groups, parse_choices
from keyword_review import EditKeywordsDialog, NewKeywordsDialog, SavedChoicesDialog
from keyword_tree import KeywordTree
from photoscribe import MetadataWriter, OllamaWorker, PhotoItem, PhotoMetadata, PhotoScribe
from write_preview import WritePreviewDialog, changes

TEXT = ("[~ATTRIBUTE]\n\t[~Colour]\n\t\tblue\n\t[~Emotion]\n\t\tsadness\n\t\t\t{blue}\n"
        "[~WHAT]\n\t[~Animal]\n\t\tdog\n\t[~Object]\n\t\tclothing\n\t\t\tshirt\n")
COLOUR, SAD = "~ATTRIBUTE|~Colour|blue", "~ATTRIBUTE|~Emotion|sadness"
SAMPLES = Path(__file__).parent.parent / "samples"


# ── Choices ──

def test_choice_settles_an_ambiguous_word():
    tree = KeywordTree.parse(TEXT)
    assert tree.match("blue").candidates
    tree.set_choices({"blue": COLOUR, "dog": "gone"})
    assert tree.match("Blue").keyword.path == tree.match("blues").keyword.path == COLOUR
    assert tree.pairs(["blue"], strict=True) == [("blue", COLOUR)]
    assert tree.match("dog").keyword.name == "dog"
    tree.set_choices({"blue": "~ATTRIBUTE|renamed"})
    assert tree.match("blue").candidates


def test_dialog_offers_the_meanings(qtbot):
    d = NewKeywordsDialog(KeywordTree.parse(TEXT), [("blue", 2), ("haze", 1), ("x", 1)])
    qtbot.addWidget(d)
    d.table.cellWidget(0, 2).setCurrentIndex(1)
    target = d.table.cellWidget(0, 3)
    assert target.isEnabled() and {target.itemText(n) for n in range(target.count())} == {COLOUR, SAD}
    target.setCurrentText(COLOUR)
    haze = d.table.cellWidget(1, 2)
    haze.setCurrentIndex(haze.findData("ignore"))
    assert not d.table.cellWidget(1, 3).isEnabled()
    d.accept()
    assert (d.choices, d.ignored, d.additions) == ({"blue": COLOUR}, ["haze"], [])


@pytest.fixture
def window(qtbot, tmp_path, monkeypatch):
    w = PhotoScribe()
    qtbot.addWidget(w)
    monkeypatch.setattr(w, "_keyword_choices", {})
    monkeypatch.setattr(w, "_ignored_keywords", [])
    w.auto_write_check.setChecked(False)
    w.append_keywords_check.setChecked(False)
    path = tmp_path / "list.txt"
    path.write_text(TEXT, encoding="utf-8")
    w._set_keyword_tree(str(path))
    w.strict_keywords_check.setChecked(True)
    yield w
    w.photos = []
    w.strict_keywords_check.setChecked(False)
    w._set_keyword_tree("")
    w.settings.remove("keyword_choices")


def add_photos(window, folder, **keywords):
    photos = []
    for name, words in keywords.items():
        path = folder / f"{name}.jpg"
        Image.new("RGB", (60, 40)).save(path)
        photos.append(PhotoItem(str(path), path.name, status="done", metadata=PhotoMetadata(
            title="T", caption="C", keywords=words)))
    window.photos = photos
    window._refresh_results_table()
    return photos


def test_choices_and_ignored_words_are_kept(window, qtbot, tmp_path, monkeypatch):
    a, b = add_photos(window, tmp_path, a=["dog"], b=["dog"])
    a.metadata.new_words = ["blue", "haze"]
    assert window._new_keywords() == [("blue", 1), ("haze", 1)]
    before = (tmp_path / "list.txt").read_bytes()

    def choose(dialog):
        dialog.choices, dialog.ignored = {"blue": COLOUR}, ["haze"]
        return 1
    asked = []
    box = photoscribe.QMessageBox
    monkeypatch.setattr(NewKeywordsDialog, "exec", choose)
    monkeypatch.setattr(box, "question", lambda *args: asked.append(args[2]) or box.No)
    window._review_new_keywords()
    assert a.metadata.keywords == ["dog", "blue"] and b.metadata.keywords == ["dog"]
    assert "1 processed photo now has" in asked[0] and "Lightroom's keyword list" not in asked[0]
    assert window._new_keywords() == []
    assert (tmp_path / "list.txt").read_bytes() == before
    # A new window, and the list exported again
    (tmp_path / "list.txt").write_text(TEXT + "other\n", encoding="utf-8")
    window.settings.setValue("keyword_tree_path", str(tmp_path / "list.txt"))
    again = PhotoScribe()
    qtbot.addWidget(again)
    assert again._keyword_tree.match("blue").keyword.path == COLOUR
    assert again._ignored_keywords == ["haze"]


def test_saved_choices_can_be_taken_back(window, qtbot):
    d = SavedChoicesDialog({"blue": COLOUR}, ["haze", "fog"])
    qtbot.addWidget(d)
    for row in (0, 2):
        d.list.item(row).setSelected(True)
    d._remove()
    assert d.choices == {} and d.ignored == ["fog"]
    window._save_keyword_choices({"blue": COLOUR}, [])
    assert window._keyword_tree.match("blue").keyword
    window._save_keyword_choices(d.choices, d.ignored)
    assert window._keyword_tree.match("blue").candidates


# ── AI suggestions ──

def test_groups_are_offered_a_few_levels_at_a_time(monkeypatch):
    tree = KeywordTree.parse(TEXT)
    monkeypatch.setattr(keyword_ai, "MAX_GROUPS", 6)
    first, groups = first_groups(tree)
    assert first == ["~ATTRIBUTE", "~ATTRIBUTE|~Colour", "~ATTRIBUTE|~Emotion",
                     "~WHAT", "~WHAT|~Animal", "~WHAT|~Object"]
    assert deeper_groups("~WHAT|~Object", groups) == ["~WHAT|~Object", "~WHAT|~Object|clothing"]
    assert first_groups(KeywordTree.parse("a\nb\n")) == ([], [])


@pytest.mark.parametrize("text, expected", [
    ('{"choices": [{"word": 1, "group": 2}, {"word": 2, "group": 0}]}', {"a": "y"}),
    ('Sure: {"choices": [{"word": 9, "group": 1}, {"word": 2, "group": 7}]}', {}),
])
def test_answer(text, expected):
    assert parse_choices(text, ["a", "b"], ["x", "y"]) == expected


@pytest.mark.parametrize("text", ["", "no", "[]", '{"choices": [1]}', '{"choices": null}'])
def test_unreadable_answer(text):
    with pytest.raises(ValueError):
        parse_choices(text, ["a"], ["x"])


def test_suggestions_fill_the_empty_fields(qtbot, monkeypatch):
    monkeypatch.setattr(keyword_ai, "MAX_GROUPS", 6)
    tree, asked = KeywordTree.parse(TEXT), []

    def ask(prompt, system, schema):
        asked.append(prompt)
        wanted = "~WHAT|~Object|clothing" if "clothing" in prompt else "~WHAT|~Object"
        number = next(line.split(".")[0] for line in prompt.splitlines()
                      if line.endswith(". " + wanted))
        return json.dumps({"choices": [{"word": 1, "group": int(number)}]})
    d = NewKeywordsDialog(tree, [("jacket", 1), ("red shirt", 1), ("blue", 1)], None,
                          lambda words: GroupSuggester(ask, tree, words))
    qtbot.addWidget(d)
    d._suggest()
    qtbot.waitUntil(lambda: d._suggester is None, timeout=5000)
    assert d.table.cellWidget(0, 3).text() == "~WHAT|~Object|clothing" and len(asked) == 2
    assert d.table.cellWidget(0, 2).currentData() == ""  # the user decides
    assert d.table.cellWidget(1, 3).text() == "~WHAT|~Object|clothing|shirt"
    assert "1. jacket" in asked[0] and "red shirt" not in asked[0] and "blue" not in asked[0]


def test_failed_suggestion_is_shown(qtbot):
    tree = KeywordTree.parse(TEXT)
    d = NewKeywordsDialog(tree, [("jacket", 1)], None,
                          lambda words: GroupSuggester(lambda *a: "sorry", tree, words))
    qtbot.addWidget(d)
    d._suggest()
    qtbot.waitUntil(lambda: d._suggester is None, timeout=5000)
    assert "couldn't be read" in d.error_label.text() and d.suggest_btn.isEnabled()


@pytest.mark.parametrize("backend", ["ollama", "openai"])
def test_question_has_no_photo(backend, monkeypatch):
    sent = []

    class Reply:
        status_code, text = 200, ""
        raise_for_status = staticmethod(lambda: None)
        json = staticmethod(lambda: {"message": {"content": "hi"},
                                     "choices": [{"message": {"content": "hi"}}]})
    monkeypatch.setattr(photoscribe.requests, "post",
                        lambda url, json, **kw: sent.append(json) or Reply)
    worker = OllamaWorker([], "m", "", "", "http://x", backend=backend)
    assert worker.ask("Q", "S", keyword_ai._SCHEMA) == "hi"
    system, user = sent[0]["messages"]
    assert system["content"] == "S" and user == {"role": "user", "content": "Q"}
    assert "choices" in json.dumps(sent[0].get("format") or sent[0]["response_format"])


# ── Several photos ──

def test_edit_keywords_dialog(qtbot):
    d = EditKeywordsDialog(2, [("dog", 2), ("Blue", 1)], appending=True)
    qtbot.addWidget(d)
    d.add_edit.setText(" cat, ,bird,cat ")
    d.list.item(1).setCheckState(Qt.Checked)
    d.filter_edit.setText("dog")  # a hidden tick still counts
    assert d.list.item(1).isHidden()
    d.accept()
    assert d.added == ["cat", "bird"] and d.removed == {"blue"}


def test_edit_selected_photos(window, tmp_path, monkeypatch):
    a, b, c = add_photos(window, tmp_path, a=["dog", "Rain"], b=["rain"], c=["rain"])
    seen = []

    def edit(dialog):
        seen.extend(dialog.list.item(n).text() for n in range(dialog.list.count()))
        dialog.added, dialog.removed = ["shirts", "kite"], {"rain"}
        return 1
    monkeypatch.setattr(EditKeywordsDialog, "exec", edit)
    window.results_table.clearSelection()
    window._edit_selected_keywords()
    assert not seen and "Select photos" in window.status_label.text()
    flags = QItemSelectionModel.SelectionFlag
    for row in (0, 1):
        window.results_table.selectionModel().select(
            window.results_table.model().index(row, 1), flags.Select | flags.Rows)
    window._edit_selected_keywords()
    assert seen == ["Rain  (2)", "dog  (1)"]
    assert a.metadata.keywords == ["dog", "shirt", "kite"]
    assert b.metadata.keywords == ["shirt", "kite"] and c.metadata.keywords == ["rain"]
    assert window.detail_keywords.toPlainText() == "dog, shirt, kite"
    assert "won't be written: kite" in window.status_label.text()


# ── Check changes ──

def test_changes():
    assert changes(("a", "b", ["x", "Y"]), ("a ", "b", ["y", "X"])) == []
    assert changes(("", "old", ["x"]), ("t", "old more", ["z"])) == [
        ("Title", "", "t", False), ("Caption", "old", "old more", False),
        ("Keywords", "x", "z\nRemoved: x", True)]


@pytest.mark.parametrize("kind", ["jpg", "raw", "sidecar"])
@pytest.mark.parametrize("mode, append", [("replace", False), ("keep", True), ("add", True),
                                          ("add", False)])
@pytest.mark.parametrize("skipped", [[], ["caption", "keywords"]])
def test_preview_matches_the_write(tmp_path, kind, mode, append, skipped):
    """What Check Changes promises is what the file then holds."""
    photo = tmp_path / ("a.jpg" if kind == "jpg" else "a.dng")
    Image.new("RGB", (60, 40)).save(photo, format="JPEG" if kind == "jpg" else "TIFF")
    MetadataWriter.write_metadata(str(photo), PhotoMetadata(
        title="Old title", caption="Paço antigo", keywords=["dog", "praia"]), backup=False)
    if kind == "sidecar":
        shutil.copy(SAMPLES / "lightroom_sidecar_sample.xmp", tmp_path / "a.xmp")
    meta = PhotoMetadata(title="New", keywords=[] if skipped else ["Dog", "cat"],
                         caption="" if skipped else "Novo", skipped_fields=skipped)
    options = dict(append_keywords=append, title_mode=mode, caption_mode=mode)
    place = dict(use_sidecar=kind != "jpg", adobe_naming=True)

    def read():
        (reads,) = MetadataWriter.read_many([str(photo)], **place).values()
        return reads
    before, after = MetadataWriter.preview(meta, read(), **options)
    assert before[0] and not meta.title_written
    MetadataWriter.write_metadata(str(photo), meta, backup=False, **options, **place)
    written = read()
    assert (*MetadataWriter._merge_text(written), written[0][2]) == after


def test_unreadable_file(tmp_path):
    bad = tmp_path / "bad.jpg"
    bad.touch()
    found = MetadataWriter.read_many([str(bad), str(tmp_path / "gone.jpg")])
    assert [MetadataWriter.preview(PhotoMetadata(title="x"), reads)
            for reads in found.values()] == [None, None]


def test_check_changes_button(window, qtbot, tmp_path, monkeypatch):
    a, b = add_photos(window, tmp_path, a=["dog", "kite"], b=["dog"])
    window._set_write_enabled(True)
    dialogs, writes = [], []

    def untick_b(dialog):
        dialogs.append(dialog)
        t = dialog.table
        for row in range(t.rowCount()):
            if t.item(row, 0).text() == "b.jpg":
                t.item(row, 0).setCheckState(Qt.Unchecked)
        dialog.accept()
        return 1
    monkeypatch.setattr(WritePreviewDialog, "exec", untick_b)
    monkeypatch.setattr(window, "_write_metadata", lambda **kw: writes.append(kw))
    window.preview_btn.click()
    assert not window.preview_btn.isEnabled()
    qtbot.waitUntil(lambda: bool(writes) and window._preview_worker is None, timeout=15000)
    assert writes == [{"confirmed": True, "photos": [a]}]
    assert "2 of 2 photos will change" in dialogs[0].summary.text()
    shown = [dialogs[0].table.item(r, 3).text() for r in range(dialogs[0].table.rowCount())]
    assert shown == ["T", "C", "dog"] * 2  # strict leaves "kite" out
    assert window.preview_btn.isEnabled()
