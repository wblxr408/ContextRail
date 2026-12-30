"""In-memory ranking for a caller-supplied, already visible set of sessions.

One index belongs to one immutable input view. It neither grants access to a
Store nor consults hidden metadata. Drop it on scope/revision changes. The
caller must still obtain any original evidence through the authorized reader.
"""
from collections import Counter, defaultdict
from itertools import chain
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


class _TurnTokenizer(_PluralMap):
    """Share repeated lines only within a bounded, materialized message view."""
    def __init__(self, sessions):
        super().__init__()
        self.lines = {}
        # Never pre-iterate streamed sessions or consume turn generators.
        if type(sessions) is not list or len(sessions) > 256:
            return
        room = 16 * 1024
        for turns in sessions:
            if type(turns) is not list or len(turns) != 1 or type(turns[0]) is not dict:
                self.lines.clear()
                return
            text = turns[0].get('content')
            if self._multiline(text):
                for line in text.splitlines():
                    item = self.lines.get(line)
                    if item is not None:
                        item[0] += 1
                    elif 16 <= len(line) <= room and len(self.lines) < 512:
                        self.lines[line] = [1, None]
                        room -= len(line)
        self.lines = {line:item for line,item in self.lines.items() if item[0] > 1}

    @staticmethod
    def _multiline(text):
        return isinstance(text, str) and 512 <= len(text) <= 131072 and '\n' in text

    def _line(self, line):
        item = self.lines.get(line)
        if item is None:
            return _tokens(line, plurals=self)
        if item[1] is None:
            item[1] = tuple(_tokens(line, plurals=self))
        item[0] -= 1
        if item[0] == 0:
            del self.lines[line]
        return item[1]

    def count(self, text):
        # Newlines separate every token class, including overlapping Han
        # bigrams. Replay all occurrences in order for frequency and ties.
        if self.lines and self._multiline(text):
            return Counter(chain.from_iterable(map(self._line, text.splitlines())))
        return Counter(_tokens(text, plurals=self))


def _penalties(lengths):
    average = max(1, sum(lengths) / max(1, len(lengths)))
    return [1.2 * (.25 + .75 * length / average) for length in lengths]


def _compounds(terms):
    """Possible splits only. The authorized view must attest both terms."""
    for word in terms:
        if not (8 <= len(word) <= 32 and word.isascii() and word.isalpha()):
            continue
        for mid in range(4, len(word) - 3):
            left, right = word[:mid], word[mid:]
            if left in _FILLER or right in _FILLER:
                continue
            yield word, left, right
            for ending in ("ing", "ed", "en", "n", "er", "ly"):
                if len(right) >= 4 + len(ending) and right.endswith(ending):
                    yield word, left, right[:-len(ending)]


class TurnCounts:
    """Frequency tables for one batch of overlapping, already visible turns.

    Text alone determines token counts. Speaker, document positions, support
    masks and scores must be recomputed for each separately filtered view.
    """
    def __init__(self):
        self._counts = {}
        self._terms = {}
        self._chars_left = 262144
        self._terms_left = 24576

    def count(self, text, plurals):
        if not isinstance(text, str):
            raise InvalidRequest("Session queries and turn content must be text.")
        if text in self._counts:
            return self._counts[text]
        counts = plurals.count(text) if isinstance(plurals, _TurnTokenizer) else Counter(_tokens(text, plurals=plurals))
        if len(text) <= self._chars_left and len(counts) <= self._terms_left and len(self._counts) < 256:
            # Intern only within the authorized batch, never at process scope.
            self._counts[text] = {self._terms.setdefault(word, word): count for word, count in counts.items()}
            self._chars_left -= len(text)
            self._terms_left -= len(counts)
        return counts


class SessionIndex:
    """BM25 with role weighting and a bonus for coverage within one turn.

    Returned positions reference the supplied sessions, in descending order
    of relevance. Metadata and model judgements are deliberately not indexed.
    """

    def __init__(self, sessions, *, strategy="personal"):
        if strategy not in ("personal", "fusion", "topic", "role"):
            raise InvalidRequest("Unknown session ranking strategy.")
        self._personal = strategy == "personal"
        self._multi_user = False
        self._fusion = self._personal or strategy == "fusion"
        self._topic = strategy != "role"
        lengths, user_lengths = [], []
        self._postings = defaultdict(bytearray)
        for document, turns in enumerate(sessions):
            length = user_length = 0
            for i, turn in enumerate(turns):
                if not isinstance(turn, dict) or not isinstance(turn.get("role"), str):
                    raise InvalidRequest("Each turn needs a role and text content.")
                # Signed, one-based positions preserve the speaker without
                # retaining copies of message text or per-posting role strings.
                position = i + 1 if turn["role"] == "user" else -(i + 1)
                counts = Counter(_tokens(turn.get("content"), normalize=self._topic))
                if self._personal and position > 0:
                    if user_length and counts:
                        self._multi_user = True
                    user_length += sum(counts.values())
                for term, count in counts.items():
                    if not self._topic or term not in _FILLER:
                        length += count
                    self._postings[term].extend(_POSTING.pack(document, position, count))
            lengths.append(length)
            if self._personal:
                user_lengths.append(user_length)
        self._penalty = _penalties(lengths)
        self._user_penalty = _penalties(user_lengths)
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
    def rank_once(cls, sessions, question: str, *, limit: int = 5, turn_counts=None,
                  strategy="personal") -> list[int]:
        """Rank one authorized view without retaining a reusable index."""
        integer(limit)
        if strategy == "role":
            # The legacy literal strategy predates normalized turn counts.
            return cls(sessions, strategy=strategy).search(question, limit=limit)
        index = cls((), strategy=strategy)
        raw = set(_tokens(question, normalize=True))
        terms = raw - _FILLER
        personal = bool(index._personal and terms and 2 * len(terms) <= len(raw) <= 64
                        and _ADVICE.search(question))
        wanted = raw
        if personal:
            wanted = raw | {part for _, left, right in _compounds(terms) for part in (left, right)}
        tokenizer = _TurnTokenizer(sessions)
        lengths, user_lengths = [], []
        # Keep exact speaker, turn and frequency for both the subject and
        # literal question. Other words need only session-level membership.
        masks = {} if not hasattr(sessions, "__len__") or 12 <= len(sessions) <= 256 else None
        for doc, turns in enumerate(sessions):
            counts = Counter()
            user_length = 0
            for i, turn in enumerate(turns):
                if not isinstance(turn, dict) or not isinstance(turn.get("role"), str):
                    raise InvalidRequest("Each turn needs a role and text content.")
                position = i + 1 if turn["role"] == "user" else -(i + 1)
                text = turn.get("content")
                current = turn_counts.count(text, tokenizer) if turn_counts is not None else tokenizer.count(text)
                if personal and position > 0:
                    if user_length and current:
                        index._multi_user = True
                    user_length += sum(current.values())
                # The common one-message view can use the frequency table as
                # is. A multi-turn document must never mutate a shared table.
                if i == 0:
                    counts = current
                else:
                    if i == 1 and turn_counts is not None:
                        counts = Counter(counts)
                    counts.update(current)
                for term in current.keys() & wanted:
                    index._postings[term].extend(_POSTING.pack(doc, position, current[term]))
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
            if personal:
                user_lengths.append(user_length)
        index._penalty = _penalties(lengths)
        index._user_penalty = _penalties(user_lengths)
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
        # Fuse direct subject matches. Never vary the order with page size.
        if self._fusion and len(ranking)>2 and len(terms)*2<=len(raw) and _ADVICE.search(question):
            personal = self._personal and len(ranking) >= 5 and len(raw) <= 64
            user_posts = {} if personal and self._multi_user else None
            literal, _ = self._score(raw, collect=user_posts)
            second = sorted(ranking, key=lambda d: (-literal[d], d))
            score = {d: 1/(60+i) for i,d in enumerate(second,1)}
            for i,d in enumerate(ranking,1):
                score[d] += 1/(60+i)
            ranking[1:] = sorted(ranking[1:], key=score.get, reverse=True)
            if personal:
                self._personal_evidence(ranking, terms, user_posts)
        return ranking[:limit]

    def _personal_evidence(self, ranking, terms, user_posts):
        """Reserve at most fifth place for an independently supported user cue."""
        present = self._postings
        stems = {right for word, left, right in _compounds(terms)
                 if word not in present and left in present and right in present}
        # A split can improve an existing topical result only. A generic
        # substring or an assistant response alone cannot add a new source.
        if stems:
            matches = {doc for stem in stems for doc, pos, _ in _POSTING.iter_unpack(present[stem]) if pos > 0}
            if len(matches) == 1 and next(iter(matches)) in ranking:
                doc = matches.pop()
                if doc not in ranking[:5]:
                    ranking.remove(doc)
                    ranking.insert(4, doc)
                return
        # Single messages cannot attest independent constraints across turns.
        if not user_posts:
            return
        # Repeating the same boilerplate must not count twice. At least two
        # rare words must occur, with no one turn containing all of them.
        shared = {}
        for term, posts in user_posts.items():
            if len(term) < 4:
                continue
            found = defaultdict(set)
            for doc, pos, _ in posts:
                found[doc].add(pos)
            if 4 * len(found) <= len(self._user_penalty):
                for doc, turns in found.items():
                    if doc in shared:
                        shared[doc].intersection_update(turns)
                    else:
                        shared[doc] = turns
        evidence = {d for d, turns in shared.items() if not turns}
        if not evidence:
            return
        scores, _ = self._score(user_posts, users=True)
        for doc in sorted(scores, key=lambda d: (-scores[d], d))[:2]:
            if doc in ranking[:4]:
                continue
            if doc not in evidence:
                continue
            if doc in ranking:
                ranking.remove(doc)
            ranking.insert(4, doc)
            return

    def _score(self, terms, *, collect=None, users=False):
        scores = defaultdict(float)
        coverage = defaultdict(dict)
        excluded = Counter()
        penalties = self._user_penalty if users else self._penalty
        for term in sorted(terms):
            postings = terms[term] if users else self._postings.get(term)
            if not postings:
                continue
            frequencies = defaultdict(int)
            if collect is not None:
                collect[term] = []
            for doc, position, count in postings if users else _POSTING.iter_unpack(postings):
                if collect is not None and position > 0:
                    collect[term].append((doc, position, count))
                frequencies[doc] += count * (3 if position > 0 else 1)
            idf = math.log((len(penalties) + 1) / (len(frequencies) + .5))
            if not users and self._groups and term not in _FILLER:
                excluded[sum(1 << doc for doc in frequencies)] += 1
            for doc, position, _ in postings if users else _POSTING.iter_unpack(postings):
                turns = coverage[doc]
                turns[position] = turns.get(position, 0) + (idf if position > 0 else .5 * idf)
            for doc, frequency in frequencies.items():
                scores[doc] += idf * frequency * 2.2 / (frequency + penalties[doc])
        for doc in scores:
            scores[doc] += max(coverage[doc].values())
        return scores, excluded
