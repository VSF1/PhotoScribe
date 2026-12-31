"""Photos are prepared ahead, with one ExifTool start, and the time is logged."""
import json
import threading

import pytest

import photoscribe
from photoscribe import (MetadataWriter, MetadataWriteWorker, OllamaWorker, PhotoItem,
                         PhotoScribe, _run, read_exif_date, read_gps_coordinates,
                         read_location_fields, read_together)
from test_metadata import make_jpeg, make_worker, needs_exiftool

ALL = [photoscribe._KEYWORDS_ARGS, photoscribe._FACES_ARGS, photoscribe._PERSONS_ARGS,
       photoscribe._LOCATION_ARGS, photoscribe._GPS_ARGS, photoscribe._DATE_ARGS]


@pytest.fixture
def photo(tmp_path):
    path = make_jpeg(tmp_path / "Paço, 1.jpg")
    xmp = tmp_path / "Paço, 1.xmp"
    exiftool = MetadataWriter.find_exiftool()
    for args in (
            ["-overwrite_original", "-DateTimeOriginal=2020:01:02 18:04:05",
             "-XMP-dc:Subject=Paço de Arcos", "-XMP-dc:Subject=2020",
             "-XMP-iptcExt:PersonInImage=Zé", "-XMP-photoshop:City=Oeiras",
             "-RegionInfo={RegionList=[{Name=Zé,Type=Face},{Name=Ana,Type=Face}]}",
             str(path)],
            ["-XMP:GPSLatitude=-1.5", "-XMP:GPSLongitude=2",
             "-XMP-lr:HierarchicalSubject=Places|Setúbal", str(xmp)]):
        assert _run([exiftool, *args], capture_output=True, text=True).returncode == 0
    return str(path)


def read_all(path):
    return [MetadataWriter.read_keywords(path), MetadataWriter.read_face_tags(path),
            MetadataWriter.read_persons(path), read_location_fields(path),
            read_gps_coordinates(path), read_exif_date(path, with_time=True)]


@pytest.fixture
def starts(monkeypatch):
    calls = []
    real = photoscribe._run
    monkeypatch.setattr(photoscribe, "_run",
                        lambda cmd, **kw: calls.append(cmd) or real(cmd, **kw))
    return calls


@needs_exiftool
def test_one_start_finds_the_same(photo, starts):
    apart = read_all(photo)
    assert apart[0] == ["Paço de Arcos", "2020", "Setúbal"]
    assert apart[1] == apart[2] == ["Zé", "Ana"]
    assert apart[3] == "Oeiras" and apart[4] == (-1.5, 2.0) and "6:04 pm" in apart[5]
    assert len(starts) > 5
    starts.clear()
    with read_together(photo, ALL):
        assert read_all(photo) == apart
    assert len(starts) == 1
    read_all(photo)             # afterwards the file is read again
    assert len(starts) > 5


@needs_exiftool
def test_one_start_is_enough_when_nothing_is_found(tmp_path, starts):
    with read_together(str(tmp_path / "missing.jpg"), ALL):
        assert read_all(str(tmp_path / "missing.jpg")) == [[], [], [], None, None, None]
    assert len(starts) == 1


@needs_exiftool
def test_other_threads_read_for_themselves(photo, starts):
    with read_together(photo, ALL):
        t = threading.Thread(target=read_gps_coordinates, args=(photo,))
        t.start()
        t.join()
    assert len(starts) > 1


@needs_exiftool
@pytest.mark.parametrize("bad", ["raise", "cut"])
def test_readers_cope_when_reading_together_fails(photo, monkeypatch, bad):
    expected = read_all(photo)
    real = photoscribe._run

    def run(cmd, **kw):
        r = real(cmd, **kw)
        if "-execute" in cmd:
            if bad == "raise":
                raise OSError("no")
            r.stdout = r.stdout[:len(r.stdout) // 2]
        return r
    monkeypatch.setattr(photoscribe, "_run", run)
    with read_together(photo, ALL):
        assert read_all(photo) == expected


@needs_exiftool
def test_every_read_for_the_prompt_is_included(photo, starts):
    w = make_worker(gps_lookup=True, exif_date=True, describe_people=True)
    _, prompt, faces, _ = w._prepare(PhotoItem(photo, "p.jpg"))
    assert len(starts) == 1 and faces == ["Zé", "Ana"]
    assert all(x in prompt for x in ("Oeiras", "Setúbal", "2 January 2020", "Zé"))


@needs_exiftool
@pytest.mark.parametrize("on", [True, False])
def test_face_names_become_keywords_if_wanted(qapp, tmp_path, on):
    raw = tmp_path / "p.cr3"        # a RAW keeps them in its sidecar
    raw.write_bytes(b"x")
    assert _run([MetadataWriter.find_exiftool(),
                 "-RegionInfo={RegionList=[{Name=Zé,Type=Face},{Type=Face}]}",
                 str(tmp_path / "p.xmp")], capture_output=True).returncode == 0
    w = make_worker(photos=[PhotoItem(str(raw), "p.cr3")], use_face_tags=on)
    w._encode_image = lambda path: "img"
    w._call_ollama = lambda img, prompt: '{"title": "T", "caption": "C", "keywords": ["k"]}'
    results = []
    w.result.connect(lambda i, r: results.append(r))
    w.run()
    assert results[0].keywords == (["k", "Zé"] if on else ["k"])


def test_next_photo_is_prepared_while_the_model_works(qapp, monkeypatch):
    ready = {n: threading.Event() for n in "ab"}

    def prepare(self, photo):
        ready[photo.filename].set()
        return "img", "prompt", [], 1.5
    monkeypatch.setattr(OllamaWorker, "_prepare", prepare)
    w = make_worker(photos=[PhotoItem(f"/x/{n}", n) for n in "ab"])
    logs = []
    w.log_message.connect(logs.append)

    def model(img, prompt):
        assert ready["b"].wait(10)      # during the first photo's call
        return json.dumps({"title": "T", "caption": "C", "keywords": ["k"]})
    w._call_ollama = model
    w.run()
    assert w.batch_processed == 2
    done = [m for m in logs if m.startswith("Done: a")]
    assert "AI model" in done[0] and "prepared in 1.5s" in done[0]
    assert any(m.startswith("On average: AI model") for m in logs)


def test_the_time_a_write_took_is_logged(qtbot, monkeypatch):
    w = PhotoScribe()
    qtbot.addWidget(w)
    w._refresh_timer.stop()
    logs = []
    monkeypatch.setattr(w, "log", logs.append)
    monkeypatch.setattr(photoscribe.QMessageBox, "information", lambda *a: None)
    w._write_worker = MetadataWriteWorker([])
    w._write_worker.started_at = photoscribe.time.monotonic() - 2
    w._on_write_finished(3, 0)
    w._write_worker = None
    assert any(m.startswith("Writing 3 files took 2.") for m in logs)
