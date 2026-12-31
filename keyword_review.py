"""Window for filing the AI's new words in the Lightroom keyword list."""
from PySide6.QtCore import QStringListModel, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QCompleter, QDialog, QDialogButtonBox,
    QHeaderView, QLabel, QLineEdit, QTableWidget, QTableWidgetItem, QVBoxLayout
)

from keyword_tree import Addition, TOP_LEVEL

ACTIONS = [("", "Skip"), ("under", "New keyword under"), ("synonym", "Synonym of")]


class NewKeywordsDialog(QDialog):
    """Shows one row per word. After accept(), `additions` holds
    [(the AI's word, Addition)] for the rows that aren't skipped."""

    def __init__(self, tree, words, parent=None):
        """words: [(word, number of photos)]"""
        super().__init__(parent)
        self.tree = tree
        self.words = [word for word, _ in words]
        self.additions = []
        self.setWindowTitle("Review New Keywords")
        self.resize(900, 560)
        layout = QVBoxLayout(self)
        intro = QLabel(
            "The AI used these words, but they aren't in your Lightroom keyword "
            "list. Choose what to do with the useful ones. Type part of a "
            "keyword's name to find it. Double-click a word to correct it, for "
            "example to make it singular.")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        table = self.table = QTableWidget(len(words), 4)
        table.setHorizontalHeaderLabels(["Word", "Photos", "Action", "Keyword in your list"])
        table.verticalHeader().setVisible(False)
        table.setSelectionMode(QAbstractItemView.NoSelection)
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setSectionResizeMode(3, QHeaderView.Stretch)
        for column, width in enumerate((200, 75, 220)):
            table.setColumnWidth(column, width)
        paths = QStringListModel([TOP_LEVEL] + [k.path for k in tree.keywords], self)
        for row, (word, count) in enumerate(words):
            table.setItem(row, 0, QTableWidgetItem(word))
            photos = QTableWidgetItem(str(count))
            photos.setFlags(photos.flags() & ~Qt.ItemIsEditable)
            table.setItem(row, 1, photos)
            action = QComboBox()
            for value, text in ACTIONS:
                action.addItem(text, value)
            table.setCellWidget(row, 2, action)
            target = QLineEdit(tree.suggest_parent(word))
            target.setPlaceholderText("Type to search your keywords")
            completer = QCompleter(paths, target)
            completer.setCaseSensitivity(Qt.CaseInsensitive)
            completer.setFilterMode(Qt.MatchContains)
            target.setCompleter(completer)
            target.setEnabled(False)
            action.currentIndexChanged.connect(target.setEnabled)
            table.setCellWidget(row, 3, target)
            table.setRowHeight(row, 38)
        layout.addWidget(table, 1)

        self.error_label = QLabel()
        self.error_label.setWordWrap(True)
        self.error_label.setProperty("tone", "bad")
        layout.addWidget(self.error_label)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        for button in buttons.buttons():  # Enter picks a suggestion instead
            button.setAutoDefault(False)
            button.setDefault(False)
        layout.addWidget(buttons)

    def keyPressEvent(self, event):
        if event.key() not in (Qt.Key_Return, Qt.Key_Enter):
            super().keyPressEvent(event)

    def accept(self):
        chosen = []
        for row, original in enumerate(self.words):
            kind = self.table.cellWidget(row, 2).currentData()
            if not kind:
                continue
            word = " ".join(self.table.item(row, 0).text().split())
            try:
                chosen.append((original, self.tree.check_addition(
                    Addition(word, kind, self.table.cellWidget(row, 3).text()))))
            except ValueError as e:
                self.error_label.setText(str(e))
                self.table.scrollToItem(self.table.item(row, 0))
                return
        self.additions = chosen
        super().accept()
