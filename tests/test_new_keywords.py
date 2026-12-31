"""Filing the AI's new words in the Lightroom keyword list."""
import json
import os

import pytest

import photoscribe
from keyword_review import NewKeywordsDialog
from keyword_tree import (
    Addition, KeywordTree, TOP_LEVEL, add_to_text, save_additions)
from photoscribe import OllamaWorker, PhotoItem, PhotoMetadata, PhotoScribe

TEXT = ("[~WHAT]\r\n\tboat\r\n\t\t{ship}\r\n\t\tferry\r\n\t[~Animal]\r\n"
        "\t\tdog\r\n[~WHERE]\r\n\tPaço\r\n")
CSV = ("Include On Export,Export Containing Keywords,Export Synonyms,Person Type Keyword,\n"
       "N,Y,Y,N,[~WHAT]\nY,Y,Y,N,\tboat\n,,,,\t\t{ship}\nY,Y,Y,N,\t\tferry\n")
UNDER = Addition("fishing boat", "under", "~WHAT|boat")
SYNONYM = Addition("vessel", "synonym", "~WHAT|boat")


@pytest.mark.parametrize("text", [TEXT, "\ufeff" + TEXT, CSV])
def test_only_adds_lines(text):
    out = add_to_text(text, [UNDER, SYNONYM, Addition("misc", "under", TOP_LEVEL)])
    old, new = text.splitlines(), out.splitlines()
    assert [line for line in new if line in old] == old and len(new) == len(old) + 3
    assert out.count("\r\n") == (out.count("\n") if "\r\n" in text else 0)
    tree = KeywordTree.parse(out)
    assert tree.match("fishing boats").keyword.path == "~WHAT|boat|fishing boat"
    assert tree.match("vessel").keyword.path == "~WHAT|boat"
    assert tree.match("ferry").keyword.path == "~WHAT|boat|ferry"
    assert tree.match("ship").keyword.path == "~WHAT|boat"
    assert tree.match("misc").keyword.path == "misc"


def test_import_file_holds_all_additions_so_far(tmp_path):
    path = tmp_path / "list.txt"
    path.write_bytes(TEXT.encode())
    save_additions(str(path), [UNDER])
    second = path.read_bytes()
    out = save_additions(str(path), [SYNONYM, Addition("puppy", "under", "~WHAT|~Animal|dog")])
    assert out == str(tmp_path / "list - new for Lightroom.txt")
    assert open(out, encoding="utf-8").read() == (
        "[~WHAT]\n\tboat\n\t\t{ship}\n\t\t{vessel}\n\t\tfishing boat\n"
        "\t[~Animal]\n\t\tdog\n\t\t\tpuppy\n")
    assert (tmp_path / "list.txt.bak").read_bytes() == second
    assert "Paço" in path.read_text(encoding="utf-8")
    assert not list(tmp_path.glob("*.tmp"))


def test_missing_target_changes_nothing(tmp_path):
    path = tmp_path / "list.txt"
    path.write_bytes(TEXT.encode())
    with pytest.raises(ValueError):
        save_additions(str(path), [Addition("x", "under", "gone")])
    assert path.read_bytes() == TEXT.encode() and len(os.listdir(tmp_path)) == 1


@pytest.mark.parametrize("addition", [
    Addition("Minolta, Dynax", "under", "~WHAT"), Addition("a|b", "under", "~WHAT"),
    Addition("", "under", "~WHAT"), Addition("dogs", "under", "~WHAT"),
    Addition("sail", "under", ""), Addition("sail", "under", "nowhere"),
    Addition("sail", "synonym", "~WHAT"), Addition("sail", "synonym", TOP_LEVEL)])
def test_refused(addition):
    with pytest.raises(ValueError):
        KeywordTree.parse(TEXT).check_addition(addition)


def test_target_by_name_and_suggestion():
    tree = KeywordTree.parse(TEXT)
    assert tree.check_addition(Addition("cat", "under", "~animal")).target == "~WHAT|~Animal"
    assert tree.suggest_parent("fishing boat") == "~WHAT|boat"
    assert tree.suggest_parent("sail") == ""


def test_dialog(qtbot):
    d = NewKeywordsDialog(KeywordTree.parse(TEXT), [("fishing boats", 3), ("cat", 1), ("x", 1)])
    qtbot.addWidget(d)
    d.table.item(0, 0).setText("fishing boat")
    d.table.cellWidget(0, 2).setCurrentIndex(1)  # keeps the suggested parent
    d.table.cellWidget(1, 2).setCurrentIndex(1)
    d.accept()
    assert "cat" in d.error_label.text() and not d.additions and not d.result()
    d.table.cellWidget(1, 3).setText("~WHAT|~Animal")
    d.accept()
    assert d.result() and d.additions == [
        ("fishing boats", UNDER), ("cat", Addition("cat", "under", "~WHAT|~Animal"))]


@pytest.fixture
def window(qtbot, tmp_path):
    w = PhotoScribe()
    qtbot.addWidget(w)
    path = tmp_path / "list.txt"
    path.write_bytes(TEXT.encode())
    w._set_keyword_tree(str(path))
    w.strict_keywords_check.setChecked(True)
    yield w
    w.photos = []
    w.strict_keywords_check.setChecked(False)
    w._set_keyword_tree("")


def test_strict_worker_remembers_new_words(window, qtbot, monkeypatch, tmp_path):
    from PIL import Image
    Image.new("RGB", (60, 40)).save(tmp_path / "a.jpg")
    monkeypatch.setattr(OllamaWorker, "_call_ollama", lambda *a: json.dumps(
        {"title": "T", "caption": "C", "keywords": ["dogs", "Trawler"]}))
    photo = PhotoItem(str(tmp_path / "a.jpg"), "a.jpg")
    settings = window._worker_settings([], photos=[photo])
    results = []
    worker = OllamaWorker(**{**settings, "backend": "ollama", "gps_lookup": False})
    worker.result.connect(lambda i, r: results.append(r))
    worker.run()
    assert results[0].keywords == ["dog"] and results[0].new_words == ["Trawler"]


def test_photos_get_the_added_keywords(window, tmp_path):
    def photo(name, keywords, new_words):
        return PhotoItem(str(tmp_path / name), name, status="done", metadata=PhotoMetadata(
            title="T", keywords=keywords, new_words=new_words))
    a = photo("a.jpg", ["dog"], ["Trawlers", "haze"])
    b = photo("b.jpg", ["trawlers"], [])  # typed in Results
    c = photo("c.jpg", ["dog"], ["haze"])
    window.photos = [a, b, c]
    window._refresh_results_table()
    assert window._new_keywords() == [("haze", 2), ("Trawlers", 2)]
    _, changed = window._add_new_keywords(
        [("Trawlers", Addition("trawler", "under", "~WHAT|boat"))])
    assert changed == [a, b]
    assert a.metadata.keywords == ["dog", "trawler"] and b.metadata.keywords == ["trawler"]
    assert window.detail_keywords.toPlainText() == "dog, trawler"
    assert window._new_keywords() == [("haze", 2)]
    # The words left are still there after a restart
    window.photos = [PhotoItem(a.filepath, "a.jpg")]
    window._load_progress([a.filepath])
    assert window.photos[0].metadata.new_words == ["haze"]


def test_review_button(window, monkeypatch, tmp_path):
    shown, written = [], []
    box = photoscribe.QMessageBox
    monkeypatch.setattr(box, "information", lambda *a: shown.append(a[2]))
    monkeypatch.setattr(box, "question", lambda *a: shown.append(a[2]) or box.Yes)
    monkeypatch.setattr(window, "_write_metadata", lambda photos: written.extend(photos))
    window._review_new_keywords()
    assert "no words" in shown.pop()
    p = PhotoItem(str(tmp_path / "a.jpg"), "a.jpg", status="done",
                  metadata=PhotoMetadata(new_words=["cat"]))
    window.photos = [p]

    def choose(dialog):
        dialog.additions = [("cat", Addition("cat", "under", "~WHAT|~Animal"))]
        return 1
    monkeypatch.setattr(NewKeywordsDialog, "exec", choose)
    window._review_new_keywords()
    assert "new for Lightroom.txt" in shown[0] and written == [p]
    assert p.metadata.keywords == ["cat"]
