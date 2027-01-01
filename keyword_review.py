"""Windows for the keywords: filing the AI's new words in the Lightroom
keyword list, the choices saved there, and editing several photos at once."""
from PySide6.QtCore import QStringListModel, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QCompleter, QDialog, QDialogButtonBox,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout
)

from keyword_tree import Addition, TOP_LEVEL

ACTIONS = [("", "Skip"), ("under", "New keyword under"),
           ("synonym", "Synonym of"), ("ignore", "Don't show again")]
# For a word that fits several keywords
CHOICE_ACTIONS = [("", "Skip"), ("choose", "Always use"),
                  ("ignore", "Don't show again")]


def _buttons(dialog, layout, kinds):
    """Dialog buttons that Enter doesn't press: it is needed in the fields."""
    box = QDialogButtonBox(kinds)
    box.accepted.connect(dialog.accept)
    box.rejected.connect(dialog.reject)
    for button in box.buttons():
        button.setAutoDefault(False)
        button.setDefault(False)
    layout.addWidget(box)


def _label(text):
    label = QLabel(text)
    label.setWordWrap(True)
    return label


class NewKeywordsDialog(QDialog):
    """Shows one row per word. After accept():
    additions: [(the AI's word, Addition)]
    choices: {word that fits several keywords: path of the one to use}
    ignored: [words not to show again]
    """

    def __init__(self, tree, words, parent=None, make_suggester=None):
        """words: [(word, number of photos)]. make_suggester(words) returns a
        GroupSuggester, or raises ValueError if it can't."""
        super().__init__(parent)
        self.tree = tree
        self.words = [word for word, _ in words]
        self.additions, self.choices, self.ignored = [], {}, []
        self._make_suggester = make_suggester
        self._suggester = None
        self.setWindowTitle("Review New Keywords")
        self.resize(940, 600)
        layout = QVBoxLayout(self)
        layout.addWidget(_label(
            "The AI used these words, but they aren't in your Lightroom keyword "
            "list, or they fit several of its keywords. Choose what to do with "
            "the useful ones. Type part of a keyword's name to find it. "
            "Double-click a new word to correct it, for example to make it "
            "singular."))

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
            meanings = [k.path for k in tree.match(word).candidates]
            item = QTableWidgetItem(word)
            if meanings:  # correcting it wouldn't help
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
            table.setItem(row, 0, item)
            photos = QTableWidgetItem(str(count))
            photos.setFlags(photos.flags() & ~Qt.ItemIsEditable)
            table.setItem(row, 1, photos)
            action = QComboBox()
            for value, text in CHOICE_ACTIONS if meanings else ACTIONS:
                action.addItem(text, value)
            table.setCellWidget(row, 2, action)
            if meanings:
                target = QComboBox()
                target.addItems(meanings)
            else:
                target = QLineEdit(tree.suggest_parent(word))
                target.setPlaceholderText("Type to search your keywords")
                completer = QCompleter(paths, target)
                completer.setCaseSensitivity(Qt.CaseInsensitive)
                completer.setFilterMode(Qt.MatchContains)
                target.setCompleter(completer)
            target.setEnabled(False)
            action.currentIndexChanged.connect(
                lambda _, a=action, t=target: t.setEnabled(
                    a.currentData() not in ("", "ignore")))
            table.setCellWidget(row, 3, target)
            table.setRowHeight(row, 50)
        layout.addWidget(table, 1)

        self.suggest_btn = QPushButton("Suggest Groups with AI")
        self.suggest_btn.setAutoDefault(False)
        self.suggest_btn.setToolTip(
            "Asks the AI model where the new words belong. Nothing is added\n"
            "until you choose an action for a word and save.")
        self.suggest_btn.clicked.connect(self._suggest)
        self.suggest_btn.setVisible(make_suggester is not None)
        self.suggest_label = QLabel()
        suggest_row = QHBoxLayout()
        suggest_row.addWidget(self.suggest_btn)
        suggest_row.addWidget(self.suggest_label, 1)
        layout.addLayout(suggest_row)

        self.error_label = _label("")
        self.error_label.setProperty("tone", "bad")
        layout.addWidget(self.error_label)
        _buttons(self, layout, QDialogButtonBox.Save | QDialogButtonBox.Cancel)

    def keyPressEvent(self, event):
        if event.key() not in (Qt.Key_Return, Qt.Key_Enter):
            super().keyPressEvent(event)

    def _empty_rows(self):
        """{word: its field} for the new words without a group yet."""
        out = {}
        for row in range(self.table.rowCount()):
            target = self.table.cellWidget(row, 3)
            if (isinstance(target, QLineEdit) and not target.text().strip()
                    and self.table.cellWidget(row, 2).currentData() != "ignore"):
                out[self.table.item(row, 0).text()] = target
        return out

    def _suggest(self):
        words = list(self._empty_rows())
        if not words:
            self.suggest_label.setText("Every new word already has a keyword beside it.")
            return
        self._suggested = 0
        self.error_label.clear()
        try:
            self._suggester = self._make_suggester(words)
        except ValueError as e:
            self.suggest_label.setText(str(e))
            return
        self._suggester.found.connect(self._on_found)
        self._suggester.failed.connect(self._on_failed)
        self._suggester.finished.connect(self._on_suggested)
        self.suggest_btn.setEnabled(False)
        self.suggest_label.setText(f"Asking the AI about {len(words)} words…")
        self._suggester.start()

    def _on_found(self, groups):
        rows = self._empty_rows()  # not over what was typed meanwhile
        for word, path in groups.items():
            if word in rows:
                rows[word].setText(path)
                rows[word].setCursorPosition(0)
                self._suggested += 1

    def _on_failed(self, message):
        self.error_label.setText(f"The AI couldn't suggest groups: {message}")

    def _on_suggested(self):
        self._suggester = None
        self.suggest_btn.setEnabled(True)
        self.suggest_label.setText(
            f"{self._suggested} suggested. Check them, then choose "
            "“New keyword under” for the ones you want."
            if self._suggested else "No suggestions")

    def done(self, result):
        if self._suggester is not None:
            self._suggester.cancel()
        super().done(result)

    def accept(self):
        additions, choices, ignored = [], {}, []
        for row, original in enumerate(self.words):
            kind = self.table.cellWidget(row, 2).currentData()
            target = self.table.cellWidget(row, 3)
            if kind == "ignore":
                ignored.append(original)
            elif kind == "choose":
                choices[original] = target.currentText()
            elif kind:
                word = " ".join(self.table.item(row, 0).text().split())
                try:
                    additions.append((original, self.tree.check_addition(
                        Addition(word, kind, target.text()))))
                except ValueError as e:
                    self.error_label.setText(str(e))
                    self.table.scrollToItem(self.table.item(row, 0))
                    return
        self.additions, self.choices, self.ignored = additions, choices, ignored
        super().accept()


class SavedChoicesDialog(QDialog):
    """Lists the saved choices and ignored words, to take some back. After
    accept(), `choices` and `ignored` hold what is left."""

    def __init__(self, choices, ignored, parent=None):
        super().__init__(parent)
        self.choices, self.ignored = dict(choices), list(ignored)
        self.setWindowTitle("Saved Keyword Choices")
        self.resize(620, 460)
        layout = QVBoxLayout(self)
        layout.addWidget(_label(
            "Words that always use one keyword, and words that aren't shown in "
            "the review. Remove one to be asked about it again."))
        self.list = QListWidget()
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        for word, path in sorted(self.choices.items()):
            self._add(f"{word}  →  {path}", ("choice", word))
        for word in sorted(self.ignored):
            self._add(f"{word}  (not shown)", ("ignored", word))
        layout.addWidget(self.list, 1)
        remove = QPushButton("Remove Selected")
        remove.setAutoDefault(False)
        remove.clicked.connect(self._remove)
        layout.addWidget(remove, 0, Qt.AlignLeft)
        _buttons(self, layout, QDialogButtonBox.Save | QDialogButtonBox.Cancel)

    def _add(self, text, data):
        item = QListWidgetItem(text)
        item.setData(Qt.UserRole, data)
        self.list.addItem(item)

    def _remove(self):
        for item in self.list.selectedItems():
            kind, word = item.data(Qt.UserRole)
            if kind == "choice":
                self.choices.pop(word, None)
            else:
                self.ignored.remove(word)
            self.list.takeItem(self.list.row(item))


class EditKeywordsDialog(QDialog):
    """Add and remove keywords on several photos. After accept(), `added` is a
    list of keywords and `removed` a set of them in lower case."""

    def __init__(self, photo_count, keywords, appending=False, parent=None):
        """keywords: [(keyword, number of photos)]"""
        super().__init__(parent)
        self.added, self.removed = [], set()
        self.setWindowTitle("Edit Keywords")
        self.resize(520, 560)
        layout = QVBoxLayout(self)
        layout.addWidget(_label(
            f"Changes the keywords of {photo_count} selected "
            f"photo{'s' if photo_count != 1 else ''} in Results. Nothing is "
            "written to the files until you press Write Metadata to Files."))
        layout.addWidget(QLabel("Add to all of them (separate with commas):"))
        self.add_edit = QLineEdit()
        layout.addWidget(self.add_edit)
        layout.addWidget(QLabel("Tick keywords to remove:"))
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("Filter")
        self.filter_edit.textChanged.connect(self._filter)
        layout.addWidget(self.filter_edit)
        self.list = QListWidget()
        for keyword, count in keywords:
            item = QListWidgetItem(f"{keyword}  ({count})")
            item.setData(Qt.UserRole, keyword)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked)
            self.list.addItem(item)
        layout.addWidget(self.list, 1)
        if appending:
            note = _label("“Append keywords” is on, so a keyword you remove "
                          "here stays in files that already have it.")
            note.setProperty("tone", "muted")
            layout.addWidget(note)
        _buttons(self, layout, QDialogButtonBox.Ok | QDialogButtonBox.Cancel)

    def _items(self):
        return [self.list.item(n) for n in range(self.list.count())]

    def _filter(self, text):
        for item in self._items():
            item.setHidden(text.lower() not in item.data(Qt.UserRole).lower())

    def accept(self):
        self.added = list(dict.fromkeys(
            k.strip() for k in self.add_edit.text().split(",") if k.strip()))
        self.removed = {item.data(Qt.UserRole).lower() for item in self._items()
                        if item.checkState() == Qt.Checked}
        super().accept()
