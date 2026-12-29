"""Opt-in, in-memory ranking for a caller-supplied, already visible set of sessions.

One index belongs to one immutable input view. It neither grants access to a
Store nor consults hidden metadata. Drop it on scope/revision changes. The
caller must still obtain any original evidence through the authorized reader.
"""
from collections import Counter, defaultdict
import math
import re
from struct import Struct

from .errors import InvalidRequest
from .models import integer

_WORD = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+")
# One record per distinct term in a turn. Avoid a nested mapping and a
# Python list for every (term, document) pair, most of which occur once.
_POSTING = Struct("<IiI")


def _tokens(text):
    if not isinstance(text, str):
        raise InvalidRequest("Session queries and turn content must be text.")
    for word in _WORD.findall(text.casefold()):
        if len(word) > 1 and "\u4e00" <= word[0] <= "\u9fff":
            for i in range(len(word) - 1):
                yield word[i:i + 2]
        else:
            yield word


class SessionIndex:
    """BM25 with role weighting and a bonus for coverage within one turn.

    Returned positions reference the supplied sessions, in descending order
    of relevance. Metadata and model judgements are deliberately not indexed.
    """

    def __init__(self, sessions):
        lengths = []
        self._postings = defaultdict(bytearray)
        for document, turns in enumerate(sessions):
            length = 0
            for i, turn in enumerate(turns):
                if not isinstance(turn, dict) or not isinstance(turn.get("role"), str):
                    raise InvalidRequest("Each turn needs a role and text content.")
                # Signed, one-based positions preserve the speaker without
                # retaining copies of message text or per-posting role strings.
                position = i + 1 if turn["role"] == "user" else -(i + 1)
                counts = Counter(_tokens(turn.get("content")))
                length += sum(counts.values())
                for term, count in counts.items():
                    self._postings[term].extend(_POSTING.pack(document, position, count))
            lengths.append(length)
        average = max(1, sum(lengths) / max(1, len(lengths)))
        self._penalty = [1.2 * (.25 + .75 * length / average) for length in lengths]

    def search(self, question: str, *, limit: int = 5) -> list[int]:
        integer(limit)
        scores = defaultdict(float)
        coverage = defaultdict(Counter)
        for term in sorted(set(_tokens(question))):
            postings = self._postings.get(term)
            if not postings:
                continue
            frequencies = defaultdict(int)
            for doc, position, count in _POSTING.iter_unpack(postings):
                frequencies[doc] += count * (3 if position > 0 else 1)
            idf = math.log((len(self._penalty) + 1) / (len(frequencies) + .5))
            for doc, position, _ in _POSTING.iter_unpack(postings):
                coverage[doc][position] += idf if position > 0 else .5 * idf
            for doc, frequency in frequencies.items():
                scores[doc] += idf * frequency * 2.2 / (frequency + self._penalty[doc])
        for doc in scores:
            scores[doc] += max(coverage[doc].values())
        return sorted(scores, key=lambda doc: (-scores[doc], doc))[:limit]
