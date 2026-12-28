"""Tests for matching keywords to a Lightroom keyword list, on the sample
list in samples/."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import photoscribe
from keyword_tree import KeywordTree
from photoscribe import MetadataWriter, PhotoItem, PhotoMetadata
from test_metadata import (_app_write, _isolated_settings, _seed_jpeg, _tags,  # noqa: F401
                           make_worker, needs_exiftool, qapp)

SAMPLE = Path(__file__).parent.parent / "samples" / "lightroom_keywords_sample.txt"


@pytest.fixture
def tree():
    return KeywordTree.load(SAMPLE)


def path_of(tree, word):
    m = tree.match(word)
    return m.keyword.path if m.keyword else None


class TestParse:
    def test_hierarchy_and_synonyms(self, tree):
        gull = tree.match("Gull").keyword
        assert gull.path == "Animals|Birds|Gull"
        assert gull.synonyms == ["seagull", "sea gull"]

    def test_headings_are_in_paths_but_are_not_tags(self, tree):
        assert path_of(tree, "Sunset") == "Light|Sunset"
        assert path_of(tree, "Light") is None

    def test_bom_and_windows_line_endings(self, tmp_path):
        f = tmp_path / "k.txt"
        f.write_bytes("\ufeffA\r\n\tB\r\n\t\t{c}\r\nD\r\n".encode("utf-8"))
        t = KeywordTree.load(f)
        assert len(t) == 3
        assert path_of(t, "c") == "A|B" and path_of(t, "D") == "D"

    def test_empty_file_is_an_error(self, tmp_path):
        f = tmp_path / "k.txt"
        f.write_text("\n")
        with pytest.raises(ValueError):
            KeywordTree.load(f)


class TestMatch:
    @pytest.mark.parametrize("word,path", [
        ("gull", "Animals|Birds|Gull"),                 # case
        ("Seagulls", "Animals|Birds|Gull"),             # plural synonym
        ("bird", "Animals|Birds"),                      # singular
        ("horses", "Animals|Horse"),
        ("beaches", "Landscape|Beach"),
        ("children", "People|Child"),
        ("golden-hour", "Light|Golden Hour"),           # punctuation
        ("harbor", "Landscape|Harbour"),                # US spelling
        ("gray", "Colours|Grey"),
        ("NSW", "Places|Australia|New South Wales"),
        ("B&W", "Colours|Black and White"),
        ("black & white", "Colours|Black and White"),
        ("food | fruit | orange", "Food|Fruit|Orange"),  # full path
        ("mandarin", "Food|Fruit|Orange"),
    ])
    def test_matches(self, tree, word, path):
        assert path_of(tree, word) == path

    @pytest.mark.parametrize("word", ["heron", "bluebird", "beach house", "", "x|y"])
    def test_no_match(self, tree, word):
        m = tree.match(word)
        assert m.keyword is None and m.candidates == []

    def test_ambiguous_names_are_not_guessed(self, tree):
        m = tree.match("orange")
        assert m.keyword is None
        assert [k.path for k in m.candidates] == ["Colours|Orange", "Food|Fruit|Orange"]

    def test_label_is_the_path_when_names_repeat(self, tree):
        assert tree.apply(["mandarin", "seagull"])[0] == ["Food|Fruit|Orange", "Gull"]
        assert tree.pairs(["Food|Fruit|Orange"]) == [("Orange", "Food|Fruit|Orange")]

    def test_strict_drops_unmatched_and_merges_synonyms(self, tree):
        words = ["seagull", "gulls", "heron", "orange"]
        assert tree.apply(words, strict=True)[0] == ["Gull"]
        labels, unmatched = tree.apply(words)
        assert labels == ["Gull", "heron", "orange"]
        assert [w for w, _ in unmatched] == ["heron", "orange"]


class TestGeneration:
    def _run(self, monkeypatch, tree, reply, **kw):
        w = make_worker(photos=[PhotoItem(filepath="x.jpg", filename="x.jpg")],
                        keyword_tree=tree, use_face_tags=False, **kw)
        monkeypatch.setattr(w, "_encode_image", lambda f: "img")
        monkeypatch.setattr(w, "_call_ollama", lambda i, p: (
            '{"title": "T", "caption": "C", "keywords": %s}' % reply))
        got, logs = [], []
        w.result.connect(lambda i, m: got.append(m))
        w.log_message.connect(logs.append)
        w.run()
        return got[0], "\n".join(logs)

    def test_strict(self, qapp, monkeypatch, tree):
        meta, log = self._run(monkeypatch, tree, '["seagull", "heron", "orange"]',
                              strict_keywords=True)
        assert meta.keywords == ["Gull"]
        assert "left out" in log and "heron × 1" in log
        assert "orange (could be Colours|Orange or Food|Fruit|Orange)" in log

    def test_not_strict_keeps_new_words(self, qapp, monkeypatch, tree):
        meta, log = self._run(monkeypatch, tree, '["seagull", "heron"]')
        assert meta.keywords == ["Gull", "heron"]
        assert "kept as new" in log

    def test_nothing_matched_keeps_the_files_keywords(self, qapp, monkeypatch, tree):
        meta, _ = self._run(monkeypatch, tree, '["heron"]', strict_keywords=True)
        assert meta.keywords == [] and meta.leaves_alone("keywords")


def as_list(v):
    return v if isinstance(v, list) else [v]


@needs_exiftool
class TestWrite:
    def _meta(self, tree, words, strict=True):
        return PhotoMetadata(title="T", caption="C", keywords=words,
                             keyword_pairs=tree.pairs(words, strict))

    def _read(self, f):
        t = _tags(f, "-IPTC:Keywords", "-XMP-dc:Subject", "-XMP-lr:HierarchicalSubject")
        return tuple(as_list(t.get(k, [])) for k in (
            "IPTC:Keywords", "XMP:Subject", "XMP:HierarchicalSubject"))

    def test_replace(self, tmp_path, tree):
        f = _seed_jpeg(tmp_path / "a.jpg", "-XMP:Subject=old", "-IPTC:Keywords=old")
        _app_write(f, self._meta(tree, ["seagull", "Food|Fruit|Orange", "heron"]))
        plain = ["Gull", "Orange"]
        assert self._read(f) == (plain, plain, ["Animals|Birds|Gull", "Food|Fruit|Orange"])

    def test_same_name_twice_is_one_plain_keyword(self, tmp_path, tree):
        f = _seed_jpeg(tmp_path / "a.jpg")
        _app_write(f, self._meta(tree, ["Food|Fruit|Orange", "Colours|Orange"]))
        assert self._read(f) == (["Orange"], ["Orange"],
                                 ["Food|Fruit|Orange", "Colours|Orange"])

    def test_append_twice_upgrades_flat_and_adds_no_duplicates(self, tmp_path, tree):
        f = _seed_jpeg(tmp_path / "a.jpg", "-XMP:Subject=Gull", "-XMP:Subject=mine",
                       "-IPTC:Keywords=Gull", "-IPTC:Keywords=mine",
                       "-XMP-lr:HierarchicalSubject=Gull",
                       "-XMP-lr:HierarchicalSubject=mine")
        for _ in range(2):
            _app_write(f, self._meta(tree, ["Gull", "Beach"]), append_keywords=True)
            iptc, subject, hier = self._read(f)
            assert iptc == subject == ["Gull", "mine", "Beach"]
            assert sorted(hier) == ["Animals|Birds|Gull", "Landscape|Beach", "mine"]

    @pytest.mark.parametrize("append", [False, True])
    def test_sidecar(self, tmp_path, tree, append):
        raw = tmp_path / "a.cr2"
        raw.write_bytes(b"not a real raw")
        for _ in range(2):
            MetadataWriter._write_sidecar(raw, self._meta(tree, ["seagull", "Beach"]),
                                          append_keywords=append)
        _, subject, hier = self._read(tmp_path / "a.cr2.xmp")
        assert subject == ["Gull", "Beach"]
        assert sorted(hier) == ["Animals|Birds|Gull", "Landscape|Beach"]

    def test_all_words_rejected_leaves_file_keywords(self, tmp_path, tree):
        f = _seed_jpeg(tmp_path / "a.jpg", "-XMP:Subject=old", "-IPTC:Keywords=old",
                       "-XMP-lr:HierarchicalSubject=old")
        _app_write(f, self._meta(tree, ["heron"]))
        assert self._read(f) == (["old"], ["old"], ["old"])


class TestWindow:
    @pytest.fixture
    def win(self, qapp):
        w = photoscribe.PhotoScribe()
        yield w
        w._set_keyword_tree("")
        w.strict_keywords_check.setChecked(False)
        w._save_settings()

    def test_choice_is_remembered(self, win):
        win._set_keyword_tree(str(SAMPLE))
        win.strict_keywords_check.setChecked(True)
        win._save_settings()
        again = photoscribe.PhotoScribe()
        assert len(again._keyword_tree) == len(KeywordTree.load(SAMPLE))
        settings = again._worker_settings(post_targets=[])
        assert settings["strict_keywords"] and settings["keyword_tree"]

    def test_new_export_is_picked_up(self, win, tmp_path):
        f = tmp_path / "k.txt"
        f.write_text("A\n")
        win._set_keyword_tree(str(f))
        f.write_text("A\nB\n")
        os.utime(f, (1, 1))
        assert win._keyword_tree_ready() and len(win._keyword_tree) == 2

    def test_strict_without_a_list_stops(self, win, tmp_path):
        win._set_keyword_tree(str(tmp_path / "missing.txt"))
        assert win._keyword_tree_ready()
        win.strict_keywords_check.setChecked(True)
        assert not win._keyword_tree_ready()

    def test_write_translates_typed_keywords(self, win, monkeypatch):
        seen = {}

        class FakeWriter:
            def __init__(self, **kw):
                seen.update(kw)
                raise RuntimeError("stop here")
        monkeypatch.setattr(photoscribe, "MetadataWriteWorker", FakeWriter)
        monkeypatch.setattr(MetadataWriter, "check_exiftool", lambda: True)
        win._set_keyword_tree(str(SAMPLE))
        win.strict_keywords_check.setChecked(True)
        win.photos = [PhotoItem("x.jpg", "x.jpg", status="done", metadata=PhotoMetadata(
            keywords=["seagull", "heron"]))]
        with pytest.raises(RuntimeError):
            win._write_metadata(auto=True)
        assert seen["items"][0][1].keyword_pairs == [("Gull", "Animals|Birds|Gull")]
        assert "not written: heron" in win.log_text.toPlainText()
        win.photos = []
