"""CoEvo-Mem Appendix A. Pure graph transitions; the host owns source admission."""

from collections import Counter, defaultdict
from math import exp, isfinite, log, log1p, sqrt, tanh
import random
import re

DECAY = {"dense": 0.8, "sparse": 0.5, "time": 0.6}


def empty():
    rng = random.Random(17)
    # A trainable hidden encoder with a zero residual output head.
    params = [rng.uniform(-0.15, 0.15) for _ in range(8 * 20)] + [0.0] * 9
    return {
        "nodes": {},
        "edges": [],
        "phase": "memory",
        "fixed": False,
        "router": {
            "params": params,
            "m": [0.0] * len(params),
            "v": [0.0] * len(params),
            "buf": [],
            "step": 0,
            "baseline": 0.0,
        },
    }


def numeric(x):
    return type(x) in (int, float) and isfinite(x)


def words(text):
    return re.findall(r"[\u3400-\u9fff]|[^\W_]+", text.casefold())


def plan(query, obj):
    fallback = {
        "route_prior": [0.5, 0.5],
        "dense_queries": [query],
        "sparse_queries": [query],
        "keywords": [],
        "confidence": 0.0,
        "fallback": True,
    }
    if not isinstance(obj, dict) or set(obj) != set(fallback) - {"fallback"}:
        return fallback
    p = obj["route_prior"]
    if (
        not isinstance(p, list)
        or len(p) != 2
        or not all(numeric(x) and x >= 0 for x in p)
        or not 0 < sum(p) < float("inf")
        or not numeric(obj["confidence"])
    ):
        return fallback
    out = {
        "route_prior": [x / sum(p) for x in p],
        "confidence": max(0.0, min(1.0, obj["confidence"])),
        "fallback": False,
    }
    for key, limit in (("dense_queries", 3), ("sparse_queries", 3), ("keywords", 8)):
        entries = obj[key]
        if not isinstance(entries, list) or any(
            not isinstance(s, str) or len(s) > 4096 for s in entries
        ):
            return fallback
        out[key] = list(dict.fromkeys(s.strip() for s in entries if s.strip()))[:limit]
    if not out["dense_queries"] and not out["sparse_queries"]:
        return fallback
    for key in ("dense_queries", "sparse_queries"):
        out[key] = out[key] or [query]
    return out


def cosine(a, b):
    if len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b)) / (
        sqrt(sum(x * x for x in a) * sum(y * y for y in b)) or 1.0
    )


def finite_vector(v):
    return (
        isinstance(v, list)
        and 0 < len(v) <= 8192
        and all(numeric(x) and abs(x) < 1e12 for x in v)
    )


def metadata(d):
    if (
        not isinstance(d, dict)
        or not isinstance(d.get("description"), str)
        or not 0 < len(d["description"]) <= 8192
        or not finite_vector(d.get("vector"))
        or not numeric(d.get("time"))
        or not isinstance(d.get("keywords"), list)
        or len(d["keywords"]) > 128
        or any(not isinstance(k, str) or not 0 < len(k) <= 512 for k in d["keywords"])
    ):
        raise ValueError("Invalid graph metadata")
    return {k: d[k] for k in ("description", "keywords", "vector", "time")}


def link(g, i, previous, channels):
    nodes = g["nodes"]
    n = nodes[i]
    edges = {tuple(e) for e in g["edges"] if i not in e[:2] or e[2] not in channels}
    neighbors = {j for j in nodes if j != i}

    def reciprocal(ids, channel):
        for j in ids:
            edges.update([(i, j, channel), (j, i, channel)])

    if "dense" in channels:
        sim = {j: cosine(n["vector"], nodes[j]["vector"]) for j in neighbors}
        reciprocal(
            [
                j
                for j in sorted(neighbors, key=lambda j: (-sim[j], j))[:5]
                if sim[j] >= 0.6
            ],
            "dense",
        )
    if "sparse" in channels:
        keys = set(n["keywords"])
        reciprocal(
            [
                j
                for j in neighbors
                if len(keys.intersection(nodes[j]["keywords"]))
                / max(1, len(keys.union(nodes[j]["keywords"])))
                >= 0.3
            ],
            "sparse",
        )
    if "time" in channels:
        for j in previous:
            if j not in neighbors or nodes[j]["time"] == n["time"]:
                continue
            early, late = sorted([i, j], key=lambda v: nodes[v]["time"])
            edges.add((early, late, "time"))
    g["edges"] = [list(e) for e in sorted(edges)]


def insert(g, i, d, previous=(), q=0.0, **source):
    if i in g["nodes"]:
        raise ValueError("Memory already exists")
    g["nodes"][i] = {**metadata(d), "q": q, "stats": {}, "repairs": 0, **source}
    link(g, i, previous, set(DECAY))


def repair(g, i, d, previous, channels=None):
    updated = metadata(d)
    n = g["nodes"][i]
    channels = set(DECAY) if channels is None else set(channels)
    if not channels <= set(DECAY):
        raise ValueError("Invalid repair channel")
    if "dense" in channels:
        n.update({k: updated[k] for k in ("description", "vector")})
    if "sparse" in channels:
        n["keywords"] = updated["keywords"]
    link(g, i, previous, channels)
    n["repairs"] += 1


def features(route, v):
    x = [0.0] * 16
    for i, val in enumerate(v):
        x[i % 16] += val
    norm = sqrt(sum(z * z for z in x)) or 1.0
    return [z / norm for z in x] + [
        route["route_prior"][0],
        route["confidence"],
        len(route["keywords"]) / 8,
        1.0,
    ]


def forward(g, route, v):
    x = features(route, v)
    p = g["router"]["params"]
    h = [tanh(sum(a * b for a, b in zip(x, p[i : i + 20]))) for i in range(0, 160, 20)]
    base = (route["route_prior"][0] + 0.001) / 1.002
    logit = log(base / (1 - base)) + sum(a * b for a, b in zip(h, p[160:])) + p[-1]
    weight = 1 / (1 + exp(-min(20, max(-20, logit))))
    return x, h, base, weight


def route_weight(g, route, v):
    return forward(g, route, v)[-1]


def digamma(x):
    y = 0.0
    while x < 8:
        y -= 1 / x
        x += 1
    return y + log(x) - 0.5 / x - 1 / (12 * x * x) + 1 / (120 * x**4) - 1 / (252 * x**6)


def flush(g):
    r = g["router"]
    buf = r["buf"]
    if not buf:
        return
    grad = [sum(col) / len(buf) for col in zip(*buf)]
    norm = max(1.0, sqrt(sum(v * v for v in grad)))
    r["step"] += 1
    t = r["step"]
    for i, val in enumerate(grad):
        val /= norm
        m = r["m"][i] = 0.9 * r["m"][i] + 0.1 * val
        v = r["v"][i] = 0.999 * r["v"][i] + 0.001 * val * val
        r["params"][i] -= (
            0.0003
            * min(1, t / 5)
            * (m / (1 - 0.9**t))
            / (sqrt(v / (1 - 0.999**t)) + 0.00000001)
        )
    buf.clear()


def learn(g, route, v, sample, reward):
    x, h, p, w = forward(g, route, v)
    r = g["router"]
    adv = reward - r["baseline"]
    r["baseline"] += 0.1 * adv
    z = min(1 - 1e-12, max(1e-12, sample))
    dlog = 20 * (log(z / (1 - z)) - digamma(20 * w) + digamma(20 * (1 - w)))
    d = (-adv * dlog + 0.1 * log(w * (1 - p) / (p * (1 - w)))) * w * (1 - w)
    grad = [d * r["params"][160 + j] * (1 - h[j] ** 2) * f for j in range(8) for f in x]
    r["buf"].append(grad + [d * y for y in h] + [d])
    if len(r["buf"]) >= 10:
        flush(g)


def ranks(scores):
    ordered = sorted(scores, key=lambda j: (-scores[j], j))
    result = {}
    last = None
    for i, j in enumerate(ordered, 1):
        if last != scores[j]:
            rank = i
        result[j] = rank
        last = scores[j]
    return result


def retrieve(
    g, route, vectors, k=5, weight=None, allowed=None, cap=128, query_vector=None
):
    nodes = {i: n for i, n in g["nodes"].items() if allowed is None or i in allowed}
    feature = (
        query_vector if query_vector is not None else (vectors[0] if vectors else [])
    )
    mean = route_weight(g, route, feature)
    if not vectors or not nodes:
        return [], {"mean": mean, "dense_weight": mean if weight is None else weight}
    w = mean if weight is None else weight
    dense = [{i: cosine(v, n["vector"]) for i, n in nodes.items()} for v in vectors]
    docs = {i: Counter(words(" ".join(n["keywords"]))) for i, n in nodes.items()}
    avg = sum(sum(tokens.values()) for tokens in docs.values()) / len(docs) or 1.0
    df = Counter(term for doc in docs.values() for term in doc)
    sparse = []
    for rewrite in route["sparse_queries"]:
        tokens = words(" ".join(route["keywords"]) if route["keywords"] else rewrite)

        def bm25(doc):
            scale = 1.2 * (0.25 + 0.75 * sum(doc.values()) / avg)
            return sum(
                log1p((len(docs) - df[t] + 0.5) / (df[t] + 0.5))
                * doc[t]
                * 2.2
                / (doc[t] + scale)
                for t in tokens
                if doc[t]
            )

        scores = {i: bm25(doc) for i, doc in docs.items()}
        if any(scores.values()):
            sparse.append({i: s for i, s in scores.items() if s > 0})
    b = min(cap, max(3 * k, 10))
    initial = set()
    for scores in dense + sparse:
        initial.update(sorted(scores, key=lambda i: (-scores[i], i))[:b])

    def fuse(pool):
        q = ranks({i: nodes[i]["q"] for i in pool})
        result = {i: 0.15 / (60 + q[i]) for i in pool}
        channels = {i: set() for i in pool}
        for name, weight_, group in (("dense", w, dense), ("sparse", 1 - w, sparse)):
            for scores in group:
                positions = ranks({i: scores[i] for i in pool if i in scores})
                for i, pos in positions.items():
                    result[i] += weight_ / len(group) / (60 + pos)
                    if pos <= b:
                        channels[i].add(name)
        return sorted(pool, key=lambda i: (-result[i], i))[:k], result, channels

    seeds = set(fuse(initial)[0])
    time = set()
    for a, b_, typ in g["edges"]:
        if typ == "time":
            if a in seeds and b_ in nodes:
                time.add(b_)
            if b_ in seeds and a in nodes:
                time.add(a)
    ids, scores, channels = fuse(initial | time)
    return [
        {
            "id": i,
            "score": scores[i],
            "channels": sorted(channels[i] | ({"time"} if i in time else set())),
        }
        for i in ids
    ], {"mean": mean, "dense_weight": w}


def credit(g, hits, utilities, reward, new_q, success):
    nodes = g["nodes"]
    ids = {h["id"] for h in hits}
    for h in hits:
        for channel in h["channels"]:
            stat = nodes[h["id"]]["stats"].setdefault(channel, [0, 0])
            stat[0] += 1
            stat[1] += int(success)
    if (
        not isinstance(utilities, dict)
        or set(utilities) != ids
        or not all(numeric(v) and 0 <= v <= 1 for v in utilities.values())
    ):
        return False
    residual = {
        i: reward * u + 0.35 * new_q - nodes[i]["q"] for i, u in utilities.items()
    }
    incoming = defaultdict(list)
    for a, b, typ in g["edges"]:
        incoming[b].append((a, DECAY[typ]))
    propagated = defaultdict(list)
    for end, delta in residual.items():
        strongest = {}
        front = {end: 1.0}
        for _ in range(4):
            following = {}
            for j, coeff in front.items():
                for i, edge in incoming[j]:
                    if i != end and coeff * edge > strongest.get(i, 0):
                        strongest[i] = following[i] = coeff * edge
            front = following
        for i, coeff in strongest.items():
            propagated[i].append(coeff * delta)
    updates = {i: sum(v) / len(v) for i, v in propagated.items()}
    for i, delta in {**updates, **residual}.items():
        nodes[i]["q"] = max(-1.0, min(5.0, nodes[i]["q"] + 0.3 * delta))
    return True
