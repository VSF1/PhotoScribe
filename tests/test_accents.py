"""Accents in metadata, file names and folders must survive every ExifTool
call. On Windows they were damaged in command-line arguments and in output."""
import json

import pytest

import photoscribe
from photoscribe import (MetadataWriter, MetadataWriteWorker, PhotoMetadata,
                         read_location_fields)
from test_metadata import make_jpeg, needs_exiftool

pytestmark = needs_exiftool

PLACE = "Paço de Arcos"
TITLE = "Pôr do sol – 日本"
CAPTION = 'Linha 1\nPraia & "ção" <b>'


@pytest.fixture(params=["São Jorge & cia", "日本"])
def folder(request, tmp_path):
    d = tmp_path / request.param
    d.mkdir()
    return d


def write(path, keywords, **kw):
    w = MetadataWriteWorker(
        items=[(str(path), PhotoMetadata(title=TITLE, caption=CAPTION,
                                         keywords=keywords))],
        backup=False, append_keywords=True, use_sidecar=True,
        adobe_naming=True, **kw)
    results = []
    w.file_done.connect(lambda name, ok, note: results.append((ok, note)))
    w.run()
    assert results == [(True, "")]


def tags(path):
    """Read without the app's own wrapper."""
    out = photoscribe._real_run(
        [MetadataWriter.find_exiftool(), "-charset", "filename=utf8", "-@", "-"],
        input=f"-j\n-G\n-IPTC:all\n-XMP:all\n{path}\n".encode(),
        capture_output=True).stdout
    return json.loads(out.decode("utf-8"))[0]


def test_appending_to_a_photo(folder):
    f = make_jpeg(folder / "é.jpg")
    for word in (PLACE, "praia"):
        write(f, [word])
    t = tags(f)
    assert t["IPTC:Keywords"] == t["XMP:Subject"] == [PLACE, "praia"]
    assert t["XMP:Title"] == TITLE and t["XMP:Description"] == CAPTION
    assert MetadataWriter.read_existing_metadata(str(f)) == (
        TITLE, CAPTION, [PLACE, "praia"])


def test_appending_to_a_sidecar(folder):
    raw = folder / "é.cr2"
    raw.write_bytes(b"not a real raw")
    for word in (PLACE, "praia"):
        write(raw, [word])
    assert sorted(p.name for p in folder.iterdir()) == ["é.cr2", "é.xmp"]
    t = tags(folder / "é.xmp")
    assert t["XMP:Subject"] == t["XMP:HierarchicalSubject"] == [PLACE, "praia"]
    assert t["XMP:Title"] == TITLE and t["XMP:Description"] == CAPTION


def test_single_write(folder):
    f = make_jpeg(folder / "é.jpg")
    MetadataWriter.write_metadata(
        str(f), PhotoMetadata(title=TITLE, caption=CAPTION, keywords=[PLACE]),
        backup=False)
    t = tags(f)
    assert t["IPTC:Keywords"] == PLACE and t["XMP:Description"] == CAPTION


def test_reading(folder):
    f = make_jpeg(folder / "é.jpg")
    photoscribe._run([MetadataWriter.find_exiftool(), "-overwrite_original",
                      "-XMP-photoshop:City=Setúbal", "-XMP:Subject=" + PLACE,
                      "-XMP:Subject=2025", "-DateTimeOriginal=2026:05:04 10:00:00",
                      str(f)], capture_output=True, text=True)
    assert read_location_fields(str(f)) == "Setúbal"
    assert MetadataWriter.read_keywords(str(f)) == [PLACE, "2025"]
    times = photoscribe.read_capture_times([str(f)])
    assert times[photoscribe._path_key(str(f))][0] == "2026:05:04 10:00:00"


def test_bytes_and_text_output(tmp_path):
    f = make_jpeg(tmp_path / "a.jpg")
    exiftool = MetadataWriter.find_exiftool()
    assert isinstance(photoscribe._run([exiftool, "-ver"], capture_output=True).stdout, bytes)
    r = photoscribe._run([exiftool, "-j", str(f), str(tmp_path / "no.jpg")],
                         capture_output=True, text=True)
    assert r.returncode == 1 and "no.jpg" in r.stderr and json.loads(r.stdout)
