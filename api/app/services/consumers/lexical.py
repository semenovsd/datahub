"""Text retrieval adapted for DataHub to search live, permission-scoped sources.

Original copyright and attribution: archive/lexical/NOTICE.
Apache-2.0 license: archive/lexical/LICENSE.
The transient FTS index contains directory labels only. Message fields stay in Python.
"""

import re
import sqlite3
import unicodedata
from bisect import bisect_left, bisect_right
from contextlib import closing
from dataclasses import dataclass
from functools import cached_property

from api.app.models.errors import HubError

WORD = re.compile(r"[^\W_]+")
PHRASE = re.compile(r'"([^"]+)"')


def folded(text: str) -> str:
    """Normalize search keys while keeping the original text for display."""
    return unicodedata.normalize("NFKC", text).casefold().replace("i\u0307", "i")


@dataclass(frozen=True)
class Keywords:
    """All words may occur in any order. Each quoted phrase must fit one field."""

    text: str

    @cached_property
    def literal(self) -> str:
        return folded(self.text).replace('"', "")

    @cached_property
    def phrases(self) -> tuple[str, ...]:
        return tuple(PHRASE.findall(folded(self.text)))

    @cached_property
    def words(self) -> frozenset[str]:
        return frozenset(WORD.findall(folded(self.text)))

    @cached_property
    def anchors(self) -> tuple[str, ...]:
        words = sorted(self.words, key=lambda word: (-len(word), word))
        return tuple(dict.fromkeys((self.literal, *self.phrases, *words)))

    def matches(self, *fields: str) -> bool:
        normalized = [folded(field) for field in fields]
        if not all(
            any(phrase in field for field in normalized) for phrase in self.phrases
        ):
            return False
        if not self.words:
            return bool(self.literal) and any(
                self.literal in field for field in normalized
            )
        return self.words.issubset(
            word for field in normalized for word in WORD.findall(field)
        )

    def anchor(self, text: str) -> range | None:
        """Locate a phrase or the most distinctive matching word in source coordinates."""
        normalized = folded(text)
        for token in self.anchors:
            start = normalized.find(token)
            if token and start >= 0:
                break
        else:
            return None
        stop = start + len(token)
        if folded(text[start:stop]) == token:
            return range(start, stop)

        # NFKC and case folding can change the length of the prefix.
        def prefix_length(end: int) -> int:
            return len(folded(text[:end]))

        offsets = range(len(text) + 1)
        return range(
            bisect_right(offsets, start, key=prefix_length) - 1,
            bisect_left(offsets, stop, key=prefix_length),
        )

    def excerpt(self, text: str, limit: int) -> str:
        """Keep the matched source text visible even under a small MCP byte budget."""
        if len(text) <= limit:
            return text
        if not self.text:
            return text[:limit]
        match = self.anchor(text)
        if not match:
            return text[:limit]
        context = max(0, limit - len(match))
        start = min(len(text) - limit, max(0, match.start - context // 2))
        return text[start : start + limit]


def rank_labels(labels: dict[str, str], query: Keywords) -> list[str]:
    """Prefer full names, then literal matches, then words ranked by FTS5 BM25."""
    if not labels or not query.literal:
        return []
    normalized = {key: folded(label) for key, label in labels.items()}
    literal = {key for key, label in normalized.items() if query.literal in label}
    scores: dict[str, float] = {}
    if query.words:
        # Only word tokens enter the FTS expression, never raw user syntax.
        expression = " AND ".join(f'"{word}"*' for word in sorted(query.words))
        try:
            with closing(sqlite3.connect(":memory:")) as index:
                index.execute(
                    "CREATE VIRTUAL TABLE names USING fts5(id UNINDEXED, label)"
                )
                index.executemany("INSERT INTO names VALUES (?,?)", normalized.items())
                scores = dict(
                    index.execute(
                        "SELECT id, bm25(names) FROM names WHERE names MATCH ?",
                        (expression,),
                    )
                )
        except sqlite3.Error as exc:
            raise HubError(
                "FTS5 search failed in the available chats and folders.", 500
            ) from exc

    def priority(key: str) -> tuple[bool, bool, bool, float, str, str]:
        label = normalized[key]
        return (
            label != query.literal,
            not query.matches(label),
            key not in literal,
            scores.get(key, 0.0),
            label,
            key,
        )

    candidates = [
        key
        for key in literal | scores.keys()
        if all(phrase in normalized[key] for phrase in query.phrases)
    ]
    return sorted(candidates, key=priority)
