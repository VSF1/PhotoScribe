"""Lightroom keeps its edits in the same XMP as our title and keywords, and
they must survive every write. The sample sidecar includes settings that
ExifTool doesn't know, as a newer Lightroom would write."""
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

import photoscribe
from photoscribe import (MetadataWriter, MetadataWriteWorker, PhotoMetadata,
                         PhotoScribe)
from test_metadata import make_jpeg, needs_exiftool

SAMPLE = Path(__file__).parent.parent / "samples" / "lightroom_sidecar_sample.xmp"
RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
OURS = ("{http://purl.org/dc/", "{http://ns.adobe.com/lightroom/")


def values(xmp):
    """{path: value} of everything that isn't ours. Attributes and elements
    count as the same, since ExifTool rewrites one as the other."""
    found = {}

    def walk(node, path):
        for name, value in node.attrib.items():
            if name.startswith("{") and not name.startswith(RDF) \
                    and "XML/1998" not in name:
                found[path + (name,)] = value
        text = (node.text or "").strip()
        if not len(node) and text:
            found[path] = text
        for i, child in enumerate(node):
            if child.tag == RDF + "li":
                walk(child, path + (i,))
            elif child.tag.startswith(RDF):
                walk(child, path)
            else:
                walk(child, path + (child.tag,))
    for description in ET.fromstring(re.sub(r"<\?.*?\?>", "", xmp)).find(f".//{RDF}RDF"):
        walk(description, ())
    return {k: v for k, v in found.items() if not str(k[0]).startswith(OURS)}


EDITS = values(SAMPLE.read_text(encoding="utf-8"))


def write(path, **kw):
    w = MetadataWriteWorker(
        items=[(str(path), PhotoMetadata(title="T", caption="C", keywords=["new"]))],
        use_sidecar=True, adobe_naming=True, **kw)
    results = []
    w.file_done.connect(lambda name, ok, note: results.append(ok))
    w.run()
    assert results == [True]
    return w


@pytest.fixture
def raw(tmp_path):
    f = tmp_path / "a.cr2"
    f.write_bytes(b"not a real raw")
    return f


def test_sample_has_all_kinds_of_edits():
    text = str(EDITS)
    for name in ("Exposure2012", "MaskGroupBasedCorrections", "ToneCurvePV2012",
                 "CropTop", "History", "Rating", "NewFutureSetting"):
        assert name in text


@needs_exiftool
@pytest.mark.parametrize("append", [False, True])
@pytest.mark.parametrize("name", ["a.xmp", "a.cr2.xmp"])
def test_sidecar_keeps_edits(raw, name, append):
    side = raw.with_name(name)
    shutil.copy(SAMPLE, side)
    w = write(raw, append_keywords=append,
              gps_by_file={str(raw): (-34.7, 150.8)})
    after = side.read_text(encoding="utf-8")
    kept = values(after)
    assert {k: kept.get(k) for k in EDITS} == EDITS
    assert "<rdf:li>new</rdf:li>" in after
    assert w.without_edits == []


@needs_exiftool
@pytest.mark.parametrize("append", [False, True])
def test_photo_keeps_embedded_edits(tmp_path, append):
    img = make_jpeg(tmp_path / "a.jpg")
    exiftool = MetadataWriter.find_exiftool()

    def embedded():
        out = photoscribe._run([exiftool, "-b", "-XMP", str(img)], capture_output=True)
        return values(out.stdout.decode("utf-8"))
    photoscribe._run([exiftool, "-overwrite_original", f"-XMP<={SAMPLE}", str(img)],
                     capture_output=True)
    before = embedded()
    assert len(before) == len(EDITS)
    write(img, append_keywords=append)
    kept = embedded()
    assert {k: kept.get(k) for k in before} == before


@needs_exiftool
def test_sidecar_backup_is_the_file_before_the_first_write(raw):
    side = raw.with_name("a.xmp")
    backup = raw.with_name("a.xmp_original")
    shutil.copy(SAMPLE, side)
    write(raw, backup=False)
    assert not backup.exists()
    shutil.copy(SAMPLE, side)
    for _ in range(2):
        write(raw, backup=True)
        assert backup.read_bytes() == SAMPLE.read_bytes()


@needs_exiftool
def test_sidecar_without_edits_is_counted_and_not_backed_up(raw):
    assert write(raw, backup=True).without_edits == [str(raw)]
    assert sorted(f.name for f in raw.parent.iterdir()) == ["a.cr2", "a.xmp"]


@pytest.mark.parametrize("count", [0, 2])
def test_warning_about_missing_edits(qtbot, monkeypatch, count):
    shown = []
    monkeypatch.setattr(photoscribe.QMessageBox, "information",
                        lambda *a: shown.append(a[2]))
    w = PhotoScribe()
    qtbot.addWidget(w)
    w._write_worker = type("Worker", (), {"without_edits": ["x"] * count})()
    w._on_write_finished(2, 0)
    assert ("Save Metadata to File" in shown[0]) == bool(count)
    assert ("Save Metadata to File" in w.log_text.toPlainText()) == bool(count)
    w._write_worker = None
