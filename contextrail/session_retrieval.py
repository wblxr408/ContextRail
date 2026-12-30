"""In-memory ranking for a caller-supplied, already visible set of sessions.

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
_HAN = re.compile(r"[\u4e00-\u9fff]")
_ADVICE = re.compile(
    r"\b(?:recommend(?:ations?|ed)?|suggest(?:ions?|ed)?|advice|tips?|ideas?|prefer(?:ences?)?"
    r"|should (?:i|we)|do you think|help me (?:choose|pick)|looking for)\b", re.IGNORECASE,
)
# One record per distinct term in a turn. Avoid a nested mapping and a
# Python list for every (term, document) pair, most of which occur once.
_POSTING = Struct("<IiI")
# English conversational framing can overwhelm a short subject, particularly
# for questions seeking recommendations. Retain literal postings so a query
# consisting entirely of such words remains searchable.
_FILLER = frozenset("""
a about advice after again ago ahead also am an and another any are around as ask at be
been before better between both brand but by can choose compared could currently day
days did do does doing during each else every feeling few find first follow for from
gave get getting give good got great had happened happy has have help here how i idea if
in into is it just know last lately latest learn let like likely location long looking m
made making many may me mind month months more most much my name needed new not number
of on one or other our passed past planning possible previous really recent recently
recommend remember remind reminded resources s said since some someone something started
stuff such suggest suggested suggestion suggestions sure take tell than thank that the
them there these they thing thinking this time tips to total trying type up upcoming us
using ve very want wanted was way we were what when where which while who why will with
wondered wondering work working would year years yes you your yourself
""".split())


def _singular(term):
    if len(term) < 4 or term[-1] != "s" or not term.isalpha() or term in _FILLER:
        return term
    if len(term) >= 5 and term.endswith("ies"):
        return term[:-3] + "y"
    if len(term) >= 5 and term.endswith(("shes", "sses", "ches", "xes", "zes")):
        return term[:-2]
    return term if term.endswith(("ss", "us", "is")) else term[:-1]


class _PluralMap(dict):
    """Bounded to one request. Never retain user tokens in a global cache."""
    def __missing__(self, term):
        normalized = _singular(term)
        if len(self) < 2048:
            self[term] = normalized
        return normalized


def _tokens(text, *, normalize=False, plurals=None):
    if not isinstance(text, str):
        raise InvalidRequest("Session queries and turn content must be text.")
    words = _WORD.findall(text.casefold())
    if plurals is not None:
        words = [plurals[word] if word[-1] == "s" else word for word in words]
    elif normalize:
        words = [_singular(word) if word[-1] == "s" else word for word in words]
    if not text.isascii() and _HAN.search(text):
        return _bigrams(words)
    return words


def _bigrams(words):
    for word in words:
        if len(word) > 1 and "\u4e00" <= word[0] <= "\u9fff":
            for i in range(len(word) - 1):
                yield word[i:i + 2]
        else:
            yield word


def _penalties(lengths):
    average = max(1, sum(lengths) / max(1, len(lengths)))
    return [1.2 * (.25 + .75 * length / average) for length in lengths]


class SessionIndex:
    """BM25 with role weighting and a bonus for coverage within one turn.

    Returned positions reference the supplied sessions, in descending order
    of relevance. Metadata and model judgements are deliberately not indexed.
    """

    def __init__(self, sessions, *, strategy="fusion"):
        if strategy not in ("fusion", "topic", "role"):
            raise InvalidRequest("Unknown session ranking strategy.")
        self._fusion = strategy == "fusion"
        self._topic = strategy != "role"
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
                counts = Counter(_tokens(turn.get("content"), normalize=self._topic))
                for term, count in counts.items():
                    if not self._topic or term not in _FILLER:
                        length += count
                    self._postings[term].extend(_POSTING.pack(document, position, count))
            lengths.append(length)
        self._penalty = _penalties(lengths)
        # Terms with identical document sets have identical IDF and support.
        # A single mask per group avoids storing a second copy of the corpus.
        # Bound mask size on arbitrarily large views. In small views there
        # cannot be two supporting sessions below the frequency cutoff.
        self._groups = Counter()
        if self._topic and 12 <= len(lengths) <= 256:
            for term, postings in self._postings.items():
                if len(postings) <= _POSTING.size or term in _FILLER:
                    continue
                mask = 0
                for doc, _, _ in _POSTING.iter_unpack(postings):
                    mask |= 1 << doc
                if 2 <= mask.bit_count() < len(lengths) // 4:
                    self._groups[mask] += 1

    @classmethod
    def rank_once(cls, sessions, question: str, *, limit: int = 5) -> list[int]:
        """Rank one authorized view without retaining a reusable index."""
        integer(limit)
        raw = set(_tokens(question, normalize=True))
        index = cls(())
        plurals = _PluralMap()
        lengths = []
        # Keep exact speaker, turn and frequency for both the subject and
        # literal question. Other words need only session-level membership.
        masks = {} if not hasattr(sessions, "__len__") or 12 <= len(sessions) <= 256 else None
        for doc, turns in enumerate(sessions):
            counts = Counter()
            for i, turn in enumerate(turns):
                if not isinstance(turn, dict) or not isinstance(turn.get("role"), str):
                    raise InvalidRequest("Each turn needs a role and text content.")
                position = i + 1 if turn["role"] == "user" else -(i + 1)
                words = _tokens(turn.get("content"), plurals=plurals)
                if not isinstance(words, list):
                    words = list(words)
                counts.update(words)
                for term, n in Counter(word for word in words if word in raw).items():
                    index._postings[term].extend(_POSTING.pack(doc, position, n))
            if doc == 256:
                masks = None
            bit = 1 << doc if masks is not None else 0
            length = 0
            for term, n in counts.items():
                if term not in _FILLER:
                    length += n
                    if masks is not None:
                        masks[term] = masks.get(term, 0) | bit
            lengths.append(length)
        index._penalty = _penalties(lengths)
        if masks and 12 <= len(lengths) <= 256:
            index._groups.update(mask for mask in masks.values() if 2 <= mask.bit_count() < len(lengths) // 4)
        return index.search(question, limit=limit)

    def _support(self, scores, excluded):
        """Boost direct hits sharing distinctive terms with two or more top hits."""
        seeds = sorted(scores, key=lambda doc: (-scores[doc], doc))[:4]
        seed_mask = sum(1 << doc for doc in seeds)
        bonus = Counter()
        for mask, multiplicity in self._groups.items():
            support = (mask & seed_mask).bit_count()
            if support < 2 or multiplicity == excluded[mask]:
                continue
            idf = math.log((len(self._penalty) + 1) / (mask.bit_count() + .5))
            weight = support * idf * (multiplicity - excluded[mask])
            while mask:
                bit = mask & -mask
                bonus[bit.bit_length() - 1] += weight
                mask ^= bit
        if bonus:
            scale = .5 * scores[seeds[0]] / max(bonus.values())
            for doc in scores:
                scores[doc] += scale * bonus[doc]

    def search(self, question: str, *, limit: int = 5) -> list[int]:
        integer(limit)
        raw = set(_tokens(question, normalize=self._topic))
        terms = (raw - _FILLER or raw) if self._topic else raw
        scores, excluded = self._score(terms)
        if self._groups and len(scores) >= 2:
            self._support(scores, excluded)
        ranking = sorted(scores, key=lambda doc: (-scores[doc], doc))
        # For advice, apparent filler can be a constraint ("after work").
        # Fuse only direct subject matches. Never vary the order with page size.
        if self._fusion and len(ranking)>2 and len(terms)*2<=len(raw) and _ADVICE.search(question):
            literal, _ = self._score(raw)
            second = sorted(ranking, key=lambda d: (-literal[d], d))
            score = {d: 1/(60+i) for i,d in enumerate(second,1)}
            for i,d in enumerate(ranking,1):
                score[d] += 1/(60+i)
            ranking[1:] = sorted(ranking[1:], key=score.get, reverse=True)
        return ranking[:limit]

    def _score(self, terms):
        scores = defaultdict(float)
        coverage = defaultdict(Counter)
        excluded = Counter()
        for term in sorted(terms):
            postings = self._postings.get(term)
            if not postings:
                continue
            frequencies = defaultdict(int)
            for doc, position, count in _POSTING.iter_unpack(postings):
                frequencies[doc] += count * (3 if position > 0 else 1)
            idf = math.log((len(self._penalty) + 1) / (len(frequencies) + .5))
            if self._groups and term not in _FILLER:
                excluded[sum(1 << doc for doc in frequencies)] += 1
            for doc, position, _ in _POSTING.iter_unpack(postings):
                coverage[doc][position] += idf if position > 0 else .5 * idf
            for doc, frequency in frequencies.items():
                scores[doc] += idf * frequency * 2.2 / (frequency + self._penalty[doc])
        for doc in scores:
            scores[doc] += max(coverage[doc].values())
        return scores, excluded
