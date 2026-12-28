"""
UI tests for the PhotoScribe main window.
Requires pytest-qt.
"""
import sys
from pathlib import Path
import pytest
from PySide6.QtCore import Qt

sys.path.insert(0, str(Path(__file__).parent.parent))
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QLabel
from photoscribe import (DropZone, PhotoItem, PhotoMetadata, PhotoScribe,
                         StatusDot, set_tone)


def test_app_instantiation(qapp):
    """Test that the main window can be created without crashing."""
    window = PhotoScribe()
    assert window.windowTitle() == "PhotoScribe"
    window.close()

def test_clear_all_button(qtbot):
    """Test that the 'Clear All' button removes all photos from the list."""
    window = PhotoScribe()
    qtbot.addWidget(window)

    window._on_files_dropped(["/fake/path1.jpg", "/fake/path2.jpg"])
    # Files load on a background thread
    qtbot.waitUntil(lambda: window.photo_table.rowCount() == 2, timeout=5000)

    qtbot.mouseClick(window.clear_btn, Qt.LeftButton)

    assert window.photo_table.rowCount() == 0
    assert len(window.photos) == 0
    window.close()


def test_large_areas_follow_the_theme(qapp):
    """These had dark colours set in code, so they stayed dark in light."""
    window = PhotoScribe()
    window.resize(1200, 900)
    window.show()
    window.tabs.setCurrentIndex(3)
    window.photos = [PhotoItem(f"/x/{n}.jpg", f"{n}.jpg", status="done",
                               metadata=PhotoMetadata(title="T", keywords=["k"]))
                     for n in range(4)]
    window._refresh_photo_table()
    window._refresh_results_table()
    row = window.results_table.visualItemRect(window.results_table.item(3, 1))

    def lightness():
        qapp.processEvents()
        spots = [(window.detail_preview, 20, 20),
                 (window.findChild(DropZone), 20, 20),
                 (window.results_table.viewport(), row.right() - 3, row.center().y())]
        return [w.grab().toImage().pixelColor(x, y).lightness() for w, x, y in spots]

    if window.current_theme != "light":
        window._toggle_theme()
    assert min(lightness()) > 200
    window._toggle_theme()
    assert max(lightness()) < 80
    window.photos = []
    window.close()


def _contrast(a, b):
    """WCAG contrast ratio of two colours. 4.5 is the minimum for text."""
    def luminance(c):
        rgb = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
               for v in (c.redF(), c.greenF(), c.blueF())]
        return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]
    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def test_text_is_readable_in_both_themes(qapp):
    window = PhotoScribe()
    tones = ["muted", "hint", "accent", "good", "bad"]
    samples = [QLabel(t, window) for t in tones]
    for label, tone in zip(samples, tones):
        set_tone(label, tone)
    for _ in range(2):
        background = window.palette().color(QPalette.Window)
        for label in window.findChildren(QLabel):
            if not label.isEnabled() or label.objectName() in ("statusDot", "statusPill"):
                continue
            label.ensurePolished()
            text = label.palette().color(QPalette.WindowText)
            # Large text needs less
            minimum = 3 if label.objectName() == "titleLabel" else 4.5
            assert _contrast(text, background) >= minimum, (
                window.current_theme, label.objectName(), label.text(), text.name())
        for colour in StatusDot.COLOURS[window.current_theme].values():
            assert _contrast(QColor(colour), background) >= 4.5, colour
        window._toggle_theme()
    window.close()


def test_status_colours_change_with_the_theme(qapp):
    window = PhotoScribe()
    window.photos = [PhotoItem("/x/a.jpg", "a.jpg", status="error")]
    window._refresh_photo_table()
    for _ in range(2):
        expected = StatusDot.COLOURS[window.current_theme]["error"]
        for column in (1, 2):
            assert window.photo_table.item(0, column).foreground().color().name() == expected
        window._toggle_theme()
    window.photos = []
    window.close()
