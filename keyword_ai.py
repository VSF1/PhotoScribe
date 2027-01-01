"""Asks the connected AI model where new words belong in the keyword list.

Only suggests: the user confirms every word in the review window."""
import json

from PySide6.QtCore import QThread, Signal

from keyword_tree import SEP

WORDS_PER_CALL = 30
MAX_GROUPS = 150  # shown to the model at once; more confuses small models

_SYSTEM = ("You file photo keywords into the groups of a keyword list. "
           "Output ONLY a valid JSON object.")
_SCHEMA = {
    "name": "keyword_groups",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {"choices": {"type": "array", "items": {
            "type": "object",
            "properties": {"word": {"type": "integer"}, "group": {"type": "integer"}},
            "required": ["word", "group"],
            "additionalProperties": False,
        }}},
        "required": ["choices"],
        "additionalProperties": False,
    },
}


def first_groups(tree):
    """Paths of the groups to choose from first: as many levels of the
    hierarchy as fit in one question."""
    groups = list(dict.fromkeys(k.parent.path for k in tree.keywords if k.parent))
    chosen = []
    for depth in range(max((g.count(SEP) for g in groups), default=-1) + 1):
        level = [g for g in groups if g.count(SEP) <= depth]
        if len(level) > MAX_GROUPS and chosen:
            break
        chosen = level
    return chosen[:MAX_GROUPS], groups


def deeper_groups(group, groups):
    """The group and those below it: all of them, or one level if that is too
    many."""
    below = [g for g in groups if g.startswith(group + SEP)]
    if len(below) >= MAX_GROUPS:
        below = [g for g in below if g.count(SEP) == group.count(SEP) + 1]
    return [group] + below[:MAX_GROUPS - 1]


def build_prompt(words, groups):
    def numbered(lines):
        return "\n".join(f"{n}. {line}" for n, line in enumerate(lines, 1))
    return (
        "These are groups in a photographer's keyword list:\n"
        f"{numbered(groups)}\n\nThese are new keywords:\n{numbered(words)}\n\n"
        "For each keyword, choose the group it belongs under: the most specific "
        "group whose meaning includes it. Use group 0 if none fits. Answer with "
        'JSON only: {"choices": [{"word": <keyword number>, "group": <group '
        "number>}, ...]}")


def parse_choices(text, words, groups):
    """{word: group} from the model's answer, leaving out anything invalid."""
    start, end = text.find("{"), text.rfind("}")
    try:
        choices = json.loads(text[start:end + 1])["choices"]
        pairs = [(int(c["word"]), int(c["group"])) for c in choices]
    except (ValueError, KeyError, TypeError):
        raise ValueError("The AI model's answer couldn't be read.") from None
    return {words[w - 1]: groups[g - 1] for w, g in pairs
            if 1 <= w <= len(words) and 1 <= g <= len(groups)}


class GroupSuggester(QThread):
    """ask(prompt, system, schema) sends one question and returns the text."""
    found = Signal(dict)  # {word: path of a group}, as they come in
    failed = Signal(str)

    def __init__(self, ask, tree, words):
        super().__init__()
        self._ask, self._tree, self._words = ask, tree, words
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def _choose(self, words, groups):
        out = {}
        for n in range(0, len(words), WORDS_PER_CALL):
            if self._cancelled:
                break
            part = words[n:n + WORDS_PER_CALL]
            out.update(parse_choices(
                self._ask(build_prompt(part, groups), _SYSTEM, _SCHEMA),
                part, groups))
        return out

    def run(self):
        try:
            first, groups = first_groups(self._tree)
            by_group = {}
            for word, group in self._choose(self._words, first).items():
                by_group.setdefault(group, []).append(word)
            for group, words in by_group.items():
                options = deeper_groups(group, groups)
                chosen = dict.fromkeys(words, group)
                # Look further down, unless every level was offered already
                if not set(options) <= set(first):
                    chosen.update(self._choose(words, options))
                if self._cancelled:
                    return
                self.found.emit(chosen)
        except Exception as e:
            if not self._cancelled:
                self.failed.emit(str(e))
