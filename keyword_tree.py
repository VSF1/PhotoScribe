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

    def label(self, kw):
        """How a keyword is shown: its name, or its full path if the name
        alone would mean something else or be ambiguous."""
        return kw.name if self.match(kw.name).keyword is kw else kw.path

    def _prefer_filed(self, found):
        """Drop keywords lying loose at the top level (nothing above or below
        them) when the same word is also filed under a parent."""
        filed = [k for k in found if k.parent or id(k) in self._groups]
        return filed or found

    def match(self, text):
        """Safest first: full path, exact name or synonym, then variants.
        Several hits at one step means ambiguous, never a guess, except that
        a keyword in the hierarchy wins over a loose one."""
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
        return Match(candidates=found)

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
