"""Match free-form keywords to a Lightroom keyword list.

Reads the text file written by Lightroom Classic's Metadata > Export Keywords:
one keyword per line, tab-indented under its parent, with synonyms in {braces}
and keywords that are left out of exported photos in [brackets].

Also reads the CSV form: a header row, then four Y/N columns (include on
export, export containing keywords, export synonyms, person) followed by the
same indented keyword.
"""
import itertools
import os
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Optional

SEP = "|"  # Lightroom's separator in lr:hierarchicalSubject
TOP_LEVEL = "(top level)"  # an Addition's target when it has no parent

# Different spellings of one word. A list rather than rules, because rules
# such as our -> or also turn "tour" into "tor".
_SPELLINGS = {
    "color": "colour", "gray": "grey", "harbor": "harbour",
    "center": "centre", "theater": "theatre", "fiber": "fibre",
    "neighborhood": "neighbourhood", "plow": "plough", "jewelry": "jewellery",
    "airplane": "aeroplane", "aluminum": "aluminium", "colorful": "colourful",
}
_IRREGULAR = {
    "children": "child", "men": "man", "women": "woman", "geese": "goose",
    "mice": "mouse", "feet": "foot", "teeth": "tooth",
}


_CSV_ROW = re.compile(r"([YN]?),[YN]?,[YN]?,[YN]?,(.*)")


def _csv_to_text(text):
    """The CSV form as the plain text form, or the text unchanged if it isn't
    one. Recognised by its rows, as the header's wording may vary."""
    lines = [line for line in text.splitlines() if line.strip()]
    rows = [_CSV_ROW.fullmatch(line) for line in lines[1:]]
    if not rows or not all(rows):
        return text
    out = []
    for row in rows:
        include, name = row.groups()  # a name may contain unquoted commas
        if len(name) > 1 and name[0] == name[-1] == '"':
            name = name[1:-1].replace('""', '"')
        word = name.strip()
        if include == "N" and not word.startswith("["):
            name = name.replace(word, f"[{word}]", 1)
        out.append(name)
    return "\n".join(out)


@dataclass(eq=False)
class Keyword:
    name: str
    parent: Optional["Keyword"] = None
    synonyms: list = field(default_factory=list)
    heading: bool = False  # [bracketed]: groups others, isn't a tag itself

    @property
    def path(self):
        above = self.parent.path + SEP if self.parent else ""
        return above + self.name


@dataclass
class Addition:
    """A word to add to the list."""
    word: str
    kind: str  # "under": a new keyword below target. "synonym": of target
    target: str  # a keyword's path, or TOP_LEVEL


@dataclass
class Match:
    keyword: Optional[Keyword] = None
    # Filled when the word fits several keywords, so none was chosen
    candidates: list = field(default_factory=list)


def _fold(text):
    return " ".join(str(text).casefold().split())


def _singulars(word):
    """The word plus what it could be the plural of. Wrong guesses such as
    "wav" for "waves" are harmless: they don't match anything."""
    out = {word}
    if word in _IRREGULAR:
        out.add(_IRREGULAR[word])
    elif len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        out.add(word[:-1])
        if word.endswith("ies"):
            out.add(word[:-3] + "y")
        elif word.endswith("ves"):
            out.update((word[:-3] + "f", word[:-3] + "fe"))
        if word.endswith(("ches", "shes", "ses", "xes", "zes", "oes")):
            out.add(word[:-2])
    return {_SPELLINGS.get(w, w) for w in out}


def _variants(text):
    """Forms of a phrase that ignore accents, punctuation, plurals and
    British/American spelling."""
    text = unicodedata.normalize("NFKD", str(text).casefold())
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"['’]", "", text).replace("&", " and ")
    words = re.sub(r"[\W_]+", " ", text).split()
    if not words or len(words) > 6:
        return set()
    return {" ".join(p) for p in itertools.product(*map(_singulars, words))}


class KeywordTree:
    def __init__(self, keywords):
        self.keywords = keywords
        self._paths, self._exact, self._loose = {}, {}, {}
        self._choices = {}
        self._groups = {id(kw.parent) for kw in keywords}  # have keywords below
        for kw in keywords:
            if kw.heading:
                continue
            self._paths.setdefault(_fold(kw.path), kw)
            for term in (kw.name, *kw.synonyms):
                self._add(self._exact, _fold(term), kw)
                for form in _variants(term):
                    self._add(self._loose, form, kw)

    @staticmethod
    def _add(index, key, kw):
        found = index.setdefault(key, [])
        if kw not in found:
            found.append(kw)

    def __len__(self):
        """Keywords that can be used as tags."""
        return sum(not kw.heading for kw in self.keywords)

    @classmethod
    def parse(cls, text):
        keywords, open_levels = [], []  # open_levels: [(indent, Keyword)]
        by_path = {}
        for line in _csv_to_text(text.lstrip("\ufeff")).splitlines():
            name = line.strip()
            if not name:
                continue
            indent = len(line) - len(line.lstrip())
            while open_levels and open_levels[-1][0] >= indent:
                open_levels.pop()
            parent = open_levels[-1][1] if open_levels else None
            if name.startswith("{") and name.endswith("}"):
                if parent and name[1:-1].strip():
                    parent.synonyms.append(name[1:-1].strip())
                continue
            heading = name.startswith("[") and name.endswith("]")
            if heading:
                name = name[1:-1].strip()
            if not name:
                continue
            kw = Keyword(name, parent, heading=heading)
            if kw.path in by_path:
                kw = by_path[kw.path]  # listed twice: one keyword
            else:
                by_path[kw.path] = kw
                keywords.append(kw)
            open_levels.append((indent, kw))
        return cls(keywords)

    @classmethod
    def load(cls, path):
        """Raises OSError or ValueError if it can't be read or is empty."""
        with open(path, encoding="utf-8-sig") as f:
            tree = cls.parse(f.read())
        if not len(tree):
            raise ValueError(f"no keywords in {os.path.basename(path)}")
        return tree

    def to_text(self):
        """The list in the text form that Lightroom imports."""
        below = {}
        for kw in self.keywords:
            below.setdefault(id(kw.parent) if kw.parent else None, []).append(kw)
        lines = []

        def write(kw, depth):
            tabs = "\t" * depth
            lines.append(tabs + (f"[{kw.name}]" if kw.heading else kw.name))
            lines.extend(f"{tabs}\t{{{s}}}" for s in kw.synonyms)
            for child in below.get(id(kw), []):
                write(child, depth + 1)
        for kw in below.get(None, []):
            write(kw, 0)
        return "\n".join(lines) + "\n"

    def find(self, text):
        """A keyword, headings included, by its path or unambiguous name."""
        wanted = SEP.join(_fold(p) for p in text.split(SEP))
        for kw in self.keywords:
            if _fold(kw.path) == wanted:
                return kw
        named = [kw for kw in self.keywords if _fold(kw.name) == wanted]
        return named[0] if len(named) == 1 else self.match(text).keyword

    def suggest_parent(self, word):
        """Path of the keyword a phrase probably belongs under, going by its
        last word: "fishing boat" under "boat". Otherwise empty."""
        parts = word.split()
        kw = self.match(parts[-1]).keyword if len(parts) > 1 else None
        return kw.path if kw else ""

    def check_addition(self, addition):
        """The addition with its target as a full path. Raises ValueError, with
        a message for the user, if it can't be added."""
        word, target = addition.word, addition.target.strip()
        # Lightroom calls the whole file corrupt if a name has a comma
        if not word or re.search(r"[,;|<>{}\[\]\t\r\n*]", word):
            raise ValueError(f"“{word}” can't be a Lightroom keyword. Remove "
                             "characters such as , ; | < > * and brackets.")
        found = self.match(word)
        if found.keyword or found.candidates:
            there = found.keyword or found.candidates[0]
            raise ValueError(f"“{word}” is already in your list: {there.path}")
        if target == TOP_LEVEL and addition.kind == "under":
            return addition
        kw = self.find(target) if target else None
        if not kw:
            raise ValueError(f"Choose a keyword from your list for “{word}”.")
        if addition.kind == "synonym" and kw.heading:
            raise ValueError(f"“{kw.name}” is only a group name, so “{word}” "
                             "can't be its synonym. Choose another keyword.")
        return Addition(word, addition.kind, kw.path)

    def label(self, kw):
        """How a keyword is shown: its name, or its full path if the name
        alone would mean something else or be ambiguous."""
        return kw.name if self.match(kw.name).keyword is kw else kw.path

    def set_choices(self, choices):
        """{word: path}: which keyword the user wants for a word that fits
        several. Covers the word's plural and other spellings too."""
        self._choices = {form: _fold(path) for word, path in choices.items()
                         for form in _variants(word)}
        self._choices.update(
            (_fold(word), _fold(path)) for word, path in choices.items())

    def _chosen(self, text, found):
        """The one of these keywords that the user chose for this word. A
        choice that no longer fits the list has no effect."""
        for form in (_fold(text), *_variants(text)):
            for kw in found:
                if _fold(kw.path) == self._choices.get(form):
                    return kw
        return None

    def _prefer_filed(self, found):
        """Drop keywords lying loose at the top level (nothing above or below
        them) when the same word is also filed under a parent."""
        filed = [k for k in found if k.parent or id(k) in self._groups]
        return filed or found

    def match(self, text):
        """Safest first: full path, exact name or synonym, then variants.
        Several hits at one step means ambiguous, never a guess, unless the
        user chose one. A keyword in the hierarchy wins over a loose one."""
        text = str(text)
        if SEP in text:
            parts = SEP.join(_fold(p) for p in text.split(SEP))
            return Match(self._paths.get(parts))
        found = self._exact.get(_fold(text))
        if not found:
            found = []
            for form in _variants(text):
                found += [k for k in self._loose.get(form, []) if k not in found]
        found = self._prefer_filed(found)
        if len(found) == 1:
            return Match(found[0])
        chosen = self._chosen(text, found)
        return Match(chosen) if chosen else Match(candidates=found)

    def apply(self, words, strict=False):
        """Translate words to this tree. Returns (labels, unmatched), where
        unmatched is [(word, [paths it could have meant])]. Unmatched words
        stay in the labels unless strict."""
        labels, unmatched, seen = [], [], set()
        for word in words:
            m = self.match(word)
            if m.keyword:
                label = self.label(m.keyword)
            else:
                unmatched.append((word, [k.path for k in m.candidates]))
                if strict:
                    continue
                label = word
            if _fold(label) not in seen:
                seen.add(_fold(label))
                labels.append(label)
        return labels, unmatched

    def pairs(self, words, strict=False):
        """[(plain name, hierarchical path)] to write for these words."""
        out = []
        for label in self.apply(words, strict)[0]:
            kw = self.match(label).keyword
            out.append((kw.name, kw.path) if kw else (label, label))
        return out


def add_to_text(text, additions):
    """The keyword file's text, in either form, with checked additions
    inserted. All other lines stay as they are. Raises ValueError if a target
    is no longer in it."""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = re.split(r"\r?\n", text)
    while lines and not lines[-1].strip():
        lines.pop()
    plain = text.lstrip("\ufeff")
    csv = _csv_to_text(plain) != plain
    where, open_levels = {}, []  # path -> [line for synonyms, for keywords, tabs]
    for n, line in enumerate(lines):
        if csv:
            row = _CSV_ROW.fullmatch(line)
            if n == 0 or not row:
                continue
            line = row.group(2)
            if len(line) > 1 and line[0] == line[-1] == '"':
                line = line[1:-1].replace('""', '"')
        elif n == 0:
            line = line.lstrip("\ufeff")
        name = line.strip()
        if not name:
            continue
        indent = line[:len(line) - len(line.lstrip())]
        while open_levels and len(open_levels[-1][0]) >= len(indent):
            open_levels.pop()
        above = open_levels[-1][1] if open_levels else None
        if name.startswith("{") and name.endswith("}"):
            if above in where and where[above][1] == n:
                where[above][1] = n + 1  # keywords go below the synonyms
            continue
        if name.startswith("[") and name.endswith("]"):
            name = name[1:-1].strip()
        path = above + SEP + name if above else name
        where.setdefault(path, [n + 1, n + 1, indent + "\t"])
        open_levels.append((indent, path))

    inserts = {}  # line number -> [synonym lines, keyword lines]
    for a in additions:
        if a.target == TOP_LEVEL:
            spot, tabs = (len(lines), len(lines)), ""
        elif a.target in where:
            *spot, tabs = where[a.target]
        else:
            raise ValueError(f"“{a.target}” is no longer in your keyword list.")
        synonym = a.kind == "synonym"
        new = tabs + (f"{{{a.word}}}" if synonym else a.word)
        if csv:
            new = (",,,," if synonym else "Y,Y,Y,N,") + new
        inserts.setdefault(spot[0 if synonym else 1], [[], []])[not synonym].append(new)
    out = []
    for n in range(len(lines) + 1):
        for group in inserts.get(n, ()):
            out.extend(group)
        out.extend(lines[n:n + 1])
    return newline.join(out) + newline


def additions_only(tree, additions, earlier=None):
    """A small tree to import into Lightroom: the additions with the keywords
    above them, on top of an earlier such tree."""
    merged = {}

    def include(kw):
        parent = include(kw.parent) if kw.parent else None
        copy = merged.get(kw.path)
        if copy is None:
            copy = merged[kw.path] = Keyword(kw.name, parent, [], kw.heading)
        copy.synonyms += [s for s in kw.synonyms if s not in copy.synonyms]
        return copy
    for kw in earlier.keywords if earlier else []:
        include(kw)
    for a in additions:
        target = include(tree.find(a.target)) if a.target != TOP_LEVEL else None
        if a.kind == "synonym":
            if a.word not in target.synonyms:
                target.synonyms.append(a.word)
        else:
            include(Keyword(a.word, target))
    return KeywordTree(list(merged.values()))


def save_additions(path, additions):
    """Add to the keyword list at path, keeping the previous version as .bak,
    and to the file for importing into Lightroom. Returns that file's path.
    Raises OSError or ValueError, in which case the list is unchanged."""
    with open(path, encoding="utf-8", newline="") as f:
        old = f.read()
    new = add_to_text(old, additions)
    import_path = os.path.splitext(path)[0] + " - new for Lightroom.txt"
    try:
        earlier = KeywordTree.load(import_path)
    except FileNotFoundError:
        earlier = None
    small = additions_only(KeywordTree.parse(old), additions, earlier).to_text()
    for target, text in ((path + ".bak", old), (import_path, small), (path, new)):
        # Replaced in one go: a crash can't leave half a file
        with open(target + ".tmp", "w", encoding="utf-8", newline="") as f:
            f.write(text)
        os.replace(target + ".tmp", target)
    return import_path
