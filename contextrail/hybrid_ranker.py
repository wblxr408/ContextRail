"""Opt-in local retrieval over candidates already authorized by the caller."""
from __future__ import annotations

import math
import os
from pathlib import Path

from .errors import InvalidRequest, Unavailable
from .semantic import RankedCandidate, RankingResult, _terms

EMBEDDING = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
RERANKER = "BAAI/bge-reranker-base"
_HOST_SETTING = object()


class LocalHybridRanker:
    """Retrieve by lexical and multilingual similarity, then cross-encode the shortlist.

    One instance reuses model sessions. Candidate bodies and vectors are not cached.
    Identifiers always originate in the given mapping. Scores exposed to the planner
    encode rank order only. The planner retains responsibility for mandatory material.
    """

    def __init__(self, cache_dir, *, min_rerank_score=_HOST_SETTING):
        self.cache_dir = str(Path(cache_dir).expanduser())
        self.encoder = self.cross = None
        # This is the deployed cross-encoder's raw score, not a probability.
        # An explicit None disables even an inherited host threshold.
        if min_rerank_score is _HOST_SETTING:
            min_rerank_score = os.environ.get("RAIL_MIN_RERANK_SCORE", "").strip() or None
        self.min_rerank_score = None
        if min_rerank_score is not None:
            if isinstance(min_rerank_score, bool):
                raise InvalidRequest("The minimum rerank score must be a finite number.")
            try:
                value = float(min_rerank_score)
            except (TypeError, ValueError, OverflowError):
                raise InvalidRequest("The minimum rerank score must be a finite number.") from None
            if not math.isfinite(value):
                raise InvalidRequest("The minimum rerank score must be a finite number.")
            self.min_rerank_score = value

    def _load(self):
        if self.cross is not None:
            return
        try:
            from fastembed import TextEmbedding
            from fastembed.rerank.cross_encoder import TextCrossEncoder
        except ImportError as exc:
            raise Unavailable("Install fastembed==0.8.1 in the Rail interpreter to use local semantic ranking.") from exc
        options = dict(cache_dir=self.cache_dir, threads=2, providers=["CPUExecutionProvider"],
                       local_files_only=True, enable_cpu_mem_arena=False)
        try:
            self.encoder = TextEmbedding(EMBEDDING, specific_model_path=os.environ.get("RAIL_DENSE_PATH"), **options)
            self.cross = TextCrossEncoder(RERANKER, specific_model_path=os.environ.get("RAIL_CROSS_PATH"), **options)
        except (ValueError, OSError, RuntimeError) as exc:
            raise Unavailable("Cannot load the local multilingual encoder and reranker. Check the selected model cache.") from exc

    def rank_passages(self, query, passages, *, limit=8):
        if not isinstance(query, str) or len(query)>4096 or not isinstance(passages,dict):
            raise InvalidRequest("Provide a bounded query and a mapping of scoped passages.")
        if type(limit) is not int or limit < 1 or len(passages)>512:
            raise InvalidRequest("Ranking requires a positive limit and at most 512 eligible passages.")
        if any(not isinstance(k,str) or not isinstance(v,str) for k,v in passages.items()):
            raise InvalidRequest("Passage IDs and content must be strings.")
        query=query.strip()
        if not query or not passages:
            return []
        # A model sees a bounded preview. References in the returned packet still point
        # to the complete original range. Do not score an empty body as semantic evidence.
        ids=sorted(k for k in passages if passages[k].strip())
        if not ids:
            return []
        previews={k:passages[k][:4000] for k in ids}
        terms=set(_terms(query))
        lex={}
        for term in terms:
            matching=[k for k in ids if term in previews[k].casefold()]
            if not matching:
                continue
            idf=math.log1p((len(ids)-len(matching)+.5)/(len(matching)+.5))
            for k in matching:
                lex[k]=lex.get(k,0.)+idf
        self._load()
        import numpy as np
        v=np.asarray(list(self.encoder.embed([query]+[previews[k] for k in ids],batch_size=8)))
        if v.ndim!=2 or len(v)!=len(ids)+1 or not np.isfinite(v).all():
            raise Unavailable("Encoder returned incomplete or non-finite vectors.")
        norm=np.linalg.norm(v,axis=1)
        cos=(v[1:]@v[0])/np.maximum(norm[1:]*norm[0],1e-12)
        dense=sorted((k for k,s in zip(ids,cos) if s>=.20),
                     key=dict(zip(ids,-cos)).__getitem__)
        sparse=sorted(lex,key=lambda k:(-lex[k],k))
        limit=min(limit,32)
        # Reciprocal rank fusion bounds the expensive cross-encoder calls. The
        # exact lexical path can nominate symbols even if the encoder missed them.
        shortlist_size=min(32,max(8,2*limit))
        fused={}
        for ordered in (sparse,dense):
            for rank,key in enumerate(ordered[:shortlist_size],1):
                fused[key]=fused.get(key,0.)+1/(60+rank)
        pool=sorted(fused,key=lambda k:(-fused[k],k))[:shortlist_size]
        if not pool:
            return []
        scores=[float(s) for s in self.cross.rerank(query,[previews[k] for k in pool],batch_size=2)]
        if len(scores)!=len(pool) or not all(map(math.isfinite,scores)):
            raise Unavailable("Reranker returned incomplete or non-finite scores.")
        eligible_scores = ((k, s) for k, s in zip(pool, scores)
                           if self.min_rerank_score is None or s >= self.min_rerank_score)
        return [k for k,_ in sorted(eligible_scores,key=lambda x:(-x[1],-fused[x[0]],x[0]))[:limit]]

    def rank(self, query, index, texts, *, config=None):
        # Use only index membership. Host-supplied extra texts must never join a pool.
        eligible={n.id:f"{n.label}\n{texts[n.id]}" for n in index.nodes if texts.get(n.id)}
        ordered=self.rank_passages(query,eligible,limit=(config or {}).get("limit",8))
        words=_terms(query)
        ranked=tuple(RankedCandidate(k,float(len(ordered)-i),tuple(t for t in words if t in eligible[k].casefold()))
                     for i,k in enumerate(ordered))
        seen={t for c in ranked for t in c.matched_terms}
        return RankingResult(ranked,tuple(t for t in words if t not in seen))
