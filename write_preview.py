"""Shows what writing will change in each file, before it is written."""
import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QDialogButtonBox, QHeaderView, QLabel,
    QTableWidget, QTableWidgetItem, QVBoxLayout
)


def changes(before, after):
    """[(field, text now, text after, True if something is lost)] for two
    (title, caption, keywords)."""
    out = []
    for name, old, new in zip(("Title", "Caption"), before, after):
        if old.strip() != new.strip():
            out.append((name, old, new, bool(old.strip()) and old.strip() not in new))
    old, new = before[2], after[2]
    had, has = {k.lower() for k in old}, {k.lower() for k in new}
    if had != has:
        gone = [k for k in old if k.lower() not in has]
        text = ", ".join(new)
        if gone:
            text += f"\nRemoved: {', '.join(gone)}"
        out.append(("Keywords", ", ".join(old), text, bool(gone)))
    return out


class WritePreviewDialog(QDialog):
    """After accept(), `skipped` holds the files the user unticked."""

    def __init__(self, results, parent=None):
        """results: {filepath: (before, after), or None if unreadable}"""
        super().__init__(parent)
        self.skipped = set()
        self.setWindowTitle("Check Changes")
        self.resize(1100, 680)
        rows, unreadable = [], []
        changed = lost = 0
        for path, result in results.items():
            if result is None:
                unreadable.append(path)
                continue
            found = changes(*result)
            changed += bool(found)
            lost += any(c[3] for c in found)
            rows += [(path, n == 0, *c) for n, c in enumerate(found)]
        text = (f"{changed} of {len(results)} photo"
                f"{'s' if len(results) != 1 else ''} will change. ")
        if lost:
            text += (f"In {lost}, text or keywords already in the file will be "
                     "replaced or removed (marked ⚠). ")
        text += ("Untick a photo to leave it out. GPS coordinates and the groups "
                 "above a keyword are written too, but aren't shown here.")
        if unreadable:
            text += ("\nCouldn't be read: "
                     + ", ".join(os.path.basename(p) for p in unreadable[:10])
                     + (f" and {len(unreadable) - 10} more"
                        if len(unreadable) > 10 else ""))
        layout = QVBoxLayout(self)
        self.summary = QLabel(text)
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)

        table = self.table = QTableWidget(len(rows), 4)
        table.setHorizontalHeaderLabels(["Photo", "Field", "In the file now", "After writing"])
        table.verticalHeader().setVisible(False)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.NoSelection)
        table.setWordWrap(True)
        header = table.horizontalHeader()
        for column, width in ((0, 210), (1, 110)):
            header.setSectionResizeMode(column, QHeaderView.Interactive)
            table.setColumnWidth(column, width)
        for column in (2, 3):
            header.setSectionResizeMode(column, QHeaderView.Stretch)
        for row, (path, first, field, old, new, loses) in enumerate(rows):
            name = QTableWidgetItem(os.path.basename(path) if first else "")
            if first:
                name.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
                name.setCheckState(Qt.Checked)
                name.setData(Qt.UserRole, path)
                name.setToolTip(path)
            table.setItem(row, 0, name)
            table.setItem(row, 1, QTableWidgetItem(("⚠ " if loses else "") + field))
            table.setItem(row, 2, QTableWidgetItem(old or "(empty)"))
            table.setItem(row, 3, QTableWidgetItem(new or "(empty)"))
        layout.addWidget(table, 1)
        box = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.write_btn = box.addButton("Write Metadata", QDialogButtonBox.AcceptRole)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        layout.addWidget(box)

    def showEvent(self, event):
        super().showEvent(event)
        self.table.resizeRowsToContents()  # needs the final column widths

    def accept(self):
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item.data(Qt.UserRole) and item.checkState() != Qt.Checked:
                self.skipped.add(item.data(Qt.UserRole))
        super().accept()
