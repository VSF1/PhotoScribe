"""Photos reach the model and Results upright, RAW files by a small preview."""
import base64
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

import photoscribe
from photoscribe import PhotoScribe, load_photo_image
from test_metadata import make_worker

rawpy = pytest.importorskip("rawpy")


def jpeg(width, height, colour="blue", orientation=None):
    """A JPEG with a red left edge, so its rotation can be checked."""
    img = Image.new("RGB", (width, height), colour)
    img.paste("red", (0, 0, width // 4, height))
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    out = BytesIO()
    img.save(out, "JPEG", quality=90, exif=exif)
    return out.getvalue()


@pytest.fixture
def raw(monkeypatch, tmp_path):
    """Make a RAW file from previews; LibRaw's part (the largest) is faked."""
    def make(*previews, largest, flip=0):
        path = tmp_path / "p.cr3"
        path.write_bytes(b"header" + b"gap".join(previews) + b"sensor" * 50)

        class Raw:
            sizes = SimpleNamespace(flip=flip)
            __enter__ = lambda self: self
            __exit__ = lambda self, *a: None

            def extract_thumb(self):
                if largest is None:
                    raise rawpy.LibRawNoThumbnailError()
                return SimpleNamespace(format=rawpy.ThumbFormat.JPEG, data=largest)

            def postprocess(self, **kw):
                import numpy
                return numpy.zeros((900, 1350, 3), "uint8")
        monkeypatch.setattr(photoscribe.rawpy, "imread", lambda p: Raw())
        return str(path)
    return make


def red_side(img):
    w, h = img.size
    points = {"left": (5, h // 2), "right": (w - 5, h // 2),
              "top": (w // 2, 5), "bottom": (w // 2, h - 5)}
    return [s for s, p in points.items() if img.getpixel(p)[0] > 150]


@pytest.mark.parametrize("size,expected", [(512, 600), (1024, 1500), (2048, 6000)])
def test_smallest_preview_close_to_the_size_sent(raw, size, expected):
    small, medium, large = jpeg(600, 400), jpeg(1500, 1000), jpeg(6000, 4000)
    img = load_photo_image(raw(small, large, medium, largest=large), size)
    # a full-size preview is decoded at a reduced size
    assert max(img.size) == (3000 if expected == 6000 else expected)


def test_slightly_smaller_is_close_enough(raw):
    small, large = jpeg(960, 640), jpeg(6000, 4000)
    assert load_photo_image(raw(small, large, largest=large), 1024).size == (960, 640)


def test_unusable_previews_are_passed_over(raw):
    large = jpeg(3000, 2000)
    padded = jpeg(1200, 900)                   # another shape
    broken = jpeg(1200, 800)[:900]             # cut off
    img = load_photo_image(raw(padded, large, broken, largest=large), 1024)
    assert img.size == (1500, 1000)


def test_developed_when_there_is_no_preview(raw):
    assert load_photo_image(raw(largest=None), 1024).size == (1350, 900)
    tiny = jpeg(160, 120)
    assert load_photo_image(raw(tiny, largest=tiny), 1024).size == (1350, 900)


# (tag in the largest preview, LibRaw's flip, side the red edge ends up on)
@pytest.mark.parametrize("tag,flip,side", [
    (None, 0, "left"), (6, 6, "top"), (8, 5, "bottom"), (3, 3, "right"),
    (None, 6, "top"), (1, 5, "bottom"), (None, 3, "right")])
@pytest.mark.parametrize("with_small", [True, False])
def test_raw_previews_are_upright(raw, tag, flip, side, with_small):
    large = jpeg(3000, 2000, orientation=tag)
    small = [jpeg(1200, 800)] if with_small else []
    img = load_photo_image(raw(*small, large, largest=large, flip=flip), 1024)
    assert red_side(img) == [side]


def test_a_preview_that_is_upright_already_is_left_alone(raw):
    large = jpeg(1000, 1500)
    assert red_side(load_photo_image(raw(large, largest=large, flip=6), 1024)) == ["left"]


@pytest.mark.parametrize("ext", ["jpg", "tif"])
def test_other_photos_are_upright_for_the_model(tmp_path, ext):
    path = tmp_path / f"p.{ext}"
    img = Image.open(BytesIO(jpeg(1500, 1000)))
    exif = Image.Exif()
    exif[0x0112] = 6
    img.save(path, exif=exif)
    sent = make_worker(image_size=1024)._encode_image(str(path))
    img = Image.open(BytesIO(base64.b64decode(sent)))
    assert img.size[0] < img.size[1] == 1024 and red_side(img) == ["top"]


def test_results_shows_the_picture_the_model_gets(qtbot, raw):
    w = PhotoScribe()
    qtbot.addWidget(w)
    w._refresh_timer.stop()
    large = jpeg(3000, 2000, orientation=6)
    w._load_preview(raw(jpeg(1200, 800), large, largest=large, flip=6))
    shown = w.detail_preview.pixmap()
    assert shown.height() > shown.width()
    assert shown.toImage().pixelColor(shown.width() // 2, 5).red() > 150
