"""Task-scoped, persisted CoEvo interactions with source rechecks and frozen reads."""

import hashlib
import json

import os
import random
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from urllib import error, request

from . import coevo
from .errors import BudgetExceeded, InvalidRequest
from .models import Lease, Ref, canonical

STATE = (
    "CREATE TABLE IF NOT EXISTS coevo_states(scope TEXT PRIMARY KEY, doc TEXT NOT NULL)"
)
EVENT = """CREATE TABLE IF NOT EXISTS coevo_events(scope TEXT,event TEXT,pending INTEGER,doc TEXT,
PRIMARY KEY(scope,event))"""


_inference = ContextVar("coevo_inference", default=None)


@contextmanager
def inference_backend(model_call, embed_call):
    token = _inference.set((model_call, embed_call))
    try:
        yield
    finally:
        _inference.reset(token)


def model(role, prompt, data):
    if backend := _inference.get():
        return backend[0](role,prompt,data)
    url = os.getenv("CONTEXTRAIL_COEVO_MODEL_URL", "").rstrip("/")
    name = os.getenv("CONTEXTRAIL_COEVO_" + role + "_MODEL") or os.getenv(
        "CONTEXTRAIL_COEVO_MODEL"
    )
    if not url or not name:
        return None
    return invoke(
        url + "/chat/completions",
        {
            "model": name,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": prompt},
                {"role": "user", "content": canonical(data)},
            ],
            "response_format": {"type": "json_object"},
        },
        chat=True,
    )


def invoke(url, data, chat=False):
    headers = {"Content-Type": "application/json"}
    token = os.environ.get("CONTEXTRAIL_COEVO_KEY")
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        with request.urlopen(
            request.Request(url, data=canonical(data).encode(), headers=headers),
            timeout=50,
        ) as r:
            result = json.loads(r.read(1024 * 1024))
        return (
            json.loads(result["choices"][0]["message"]["content"]) if chat else result
        )
    except (OSError, ValueError, KeyError, IndexError, TypeError, error.URLError):
        return None


def embed(text):
    if backend := _inference.get():
        return backend[1](text)
    name = os.getenv("CONTEXTRAIL_COEVO_EMBEDDING_MODEL")
    url = os.getenv("CONTEXTRAIL_COEVO_MODEL_URL", "").rstrip("/")
    if name:
        result = invoke(url + "/embeddings", {"model": name, "input": text})
        try:
            v = result["data"][0]["embedding"]
        except (KeyError, IndexError, TypeError):
            v = None
        if not coevo.finite_vector(v):
            raise InvalidRequest("Embedding service returned an invalid vector.")
        return v
    return offline_embed(text)


def offline_embed(text):
    # Offline feature hashing is deterministic across OSes and process restarts.
    v = [0.0] * 128
    for w in coevo.words(text):
        digest = hashlib.blake2s(w.encode(), digest_size=4).digest()
        v[int.from_bytes(digest, "big") % 128] += 1 if digest[0] & 1 else -1
    return v


def route_for(query, provided=None):
    obj = (
        provided
        if provided is not None
        else model(
            "ROUTE",
            "Return exactly route_prior (two weights), dense_queries and sparse_queries (one to three each), keywords (up to eight), confidence (0 to 1). Rewrite the user query for dense and keyword retrieval.",
            query,
        )
    )
    route = coevo.plan(query, obj)
    return route, [embed(s) for s in route["dense_queries"]]


def current(db, scope):
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coevo_states'"
    ).fetchone():
        row = db.execute(
            "SELECT doc FROM coevo_states WHERE scope=?", (scope.key,)
        ).fetchone()
        if row:
            return json.loads(row[0])
    return coevo.empty()


def bounded_str(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise InvalidRequest("Missing or overlong CoEvo field.")
    return value


def active_ids(graph, eligible):
    # Derived procedures depend on the evidence visible when they were written.
    live = set(graph["nodes"]).intersection(eligible)
    while True:
        kept = {
            i
            for i in live
            if set(graph["nodes"][i].get("trajectory", {}).get("exposed", [])) <= live
        }
        if kept == live:
            return live
        live = kept


def packet(store, scope, session, query, budget, form, source_task):
    from . import evidence_memory as em, outcome_retrieval

    # Authorize the requesting reader before any configured model sees its query.
    with store.read_transaction():
        outcome_retrieval.read_scope(store, scope, session, source_task)
    route, vectors = route_for(query)
    feature = vectors[0] if query == route["dense_queries"][0] else embed(query)
    with store.read_transaction():
        origin = outcome_retrieval.read_scope(store, scope, session, source_task)
        state, eligible = em._eligible(store, origin)
        graph = current(store.db, origin)
        hits, _ = coevo.retrieve(
            graph,
            route,
            vectors,
            k=10,
            allowed=active_ids(graph, eligible),
            query_vector=feature,
        )
        out = {
            "schema": "contextrail.memory-preload.v1",
            "trust": "historical_evidence",
            "build_state": state,
            "candidate_count": len(hits),
            "entries": [],
        }
        if source_task is not None:
            out["source_task"] = source_task

        def size():
            return em._cost(em.compact_packet(out) if form == "compact" else out)

        if size() > budget:
            raise BudgetExceeded("Memory envelope exceeds budget.")
        for hit in hits:
            entry = {
                **eligible[hit["id"]],
                "memory": graph["nodes"][hit["id"]]["content"],
                "channels": hit["channels"],
            }
            em._recheck(store, origin, entry)
            out["entries"].append(entry)
            if size() > budget:
                out["entries"].pop()
        return em.compact_packet(out) if form == "compact" else out


def make_meta(text, trajectory, t, provided=None):
    generated = provided
    if generated is None:
        generated = model(
            "MEMORY",
            "Distill the supplied interaction, including failures, into a reusable procedural memory. Return content, description and keywords. The cited source stays immutable.",
            trajectory,
        )
    if generated is None:
        generated = {
            "content": text,
            "description": text,
            "keywords": coevo.words(text)[:32],
        }
    if not isinstance(generated, dict):
        raise ValueError("Invalid memory construction")
    description = bounded_str(generated.get("description"), 8192)
    d = coevo.metadata(
        {
            "description": description,
            "keywords": generated.get("keywords"),
            "vector": generated.get("vector") or embed(description),
            "time": t,
        }
    )
    return d, bounded_str(generated.get("content", text), 16000)


def time_links(graph, i, provided=None):
    candidates = sorted({b for a, b, typ in graph["edges"] if a == i and typ != "time"})
    if not candidates:
        return []
    result = provided
    if result is None:
        result = model(
            "MEMORY",
            "Return previous as an array of candidate ids only when they describe a continuation or revision of the same event/state. Topical similarity alone is insufficient.",
            {
                "memory": graph["nodes"][i]["description"],
                "candidates": {j: graph["nodes"][j]["description"] for j in candidates},
            },
        )
        result = result.get("previous") if isinstance(result, dict) else []
    if not isinstance(result, list) or any(
        not isinstance(j, str) or j not in candidates for j in result
    ):
        return []
    return sorted(set(result))


def refresh(graph, provided=None):
    policy = graph.get("repair_policy", {"minimum": 20, "threshold": 0.1, "budget": 1})
    for i, n in graph["nodes"].items():
        eligible = [
            c
            for c, (total, ok) in n["stats"].items()
            if total >= policy["minimum"] and ok / total < policy["threshold"]
        ]
        if not eligible or n["repairs"] >= policy["budget"]:
            continue
        incident = [e for e in graph["edges"] if i in e[:2]]
        obj = (provided or {}).get(i) if isinstance(provided, dict) else None
        if obj is None:
            obj = model(
                "MEMORY",
                "Diagnose weak retrieval channels. Return channels, description, keywords and previous (same-event temporal neighbors). Change only eligible channels.",
                {
                    "channels": eligible,
                    "node": n,
                    "incident": [
                        (
                            edge,
                            graph["nodes"][edge[0] if edge[1] == i else edge[1]][
                                "description"
                            ],
                        )
                        for edge in incident
                    ],
                },
            )
        if not isinstance(obj, dict):
            continue
        channels = obj.get("channels")
        if (
            not isinstance(channels, list)
            or not channels
            or any(c not in eligible for c in channels)
        ):
            continue
        try:
            desc = (
                bounded_str(obj["description"], 8192)
                if "dense" in channels
                else n["description"]
            )
            d = coevo.metadata(
                {
                    **n,
                    "description": desc,
                    "vector": embed(desc) if "dense" in channels else n["vector"],
                    "keywords": obj["keywords"]
                    if "sparse" in channels
                    else n["keywords"],
                }
            )
            previous = obj.get("previous", [])
            if not isinstance(previous, list) or any(
                j not in {e[0] for e in incident} | {e[1] for e in incident}
                for j in previous
            ):
                continue
            coevo.repair(graph, i, d, previous, channels)
        except (KeyError, ValueError, InvalidRequest, TypeError):
            continue


def run(store, scope, session, op, data, epoch):
    from . import evidence_memory as em

    if not isinstance(data, dict) or type(epoch) is not int:
        raise InvalidRequest("Use a task owner epoch and a JSON object.")
    # Compute outside the store transaction. Before committing, check lease, receipts,
    # source versions and graph snapshot again. Failed model calls leave no partial writes.
    with store.transaction():
        store._lease(scope, Lease(session, epoch))
        store.db.execute(STATE)
        store.db.execute(EVENT)
        graph = current(store.db, scope)
        version = graph.get("version", 0)
        _, eligible = em._eligible(store, scope)
        visible = active_ids(graph, eligible)
        graph["nodes"] = {i: n for i, n in graph["nodes"].items() if i in visible}
        graph["edges"] = [
            e
            for e in graph["edges"]
            if e[0] in graph["nodes"] and e[1] in graph["nodes"]
        ]
        for i in graph["nodes"]:
            em._recheck(store, scope, eligible[i])
        if op == "status":
            return {
                "phase": graph["phase"],
                "fixed": graph["fixed"],
                "nodes": len(graph["nodes"]),
                "edges": graph["edges"],
                "version": version,
                "router_steps": graph["router"]["step"],
            }
        event = (
            bounded_str(data.get("event"), 256) if op in ("begin", "finish") else None
        )
        key = (scope.key, event)
        old = (
            store.db.execute(
                "SELECT pending,doc FROM coevo_events WHERE scope=? AND event=?", key
            ).fetchone()
            if event
            else None
        )
        previous = json.loads(old[1]) if old else None
        if old and op == "begin":
            if not old[0] or previous["input"] != data:
                raise InvalidRequest("Event identifier already used.")
            if previous["version"] != version:
                raise InvalidRequest("Stale interaction.")
            if any(h["id"] not in visible for h in previous["hits"]):
                raise InvalidRequest("Exposure withdrawn.")
            return previous["response"]
        if old and not old[0] and op == "finish":
            if previous["input"] != data:
                raise InvalidRequest("Conflicting terminal observation.")
            return previous["response"]
        if (
            op == "begin"
            and store.db.execute(
                "SELECT 1 FROM coevo_events WHERE scope=? AND pending=1", (scope.key,)
            ).fetchone()
        ):
            raise InvalidRequest("Finish or cancel the active interaction first.")
        if (
            op in ("advance", "history")
            and store.db.execute(
                "SELECT 1 FROM coevo_events WHERE scope=? AND pending=1", (scope.key,)
            ).fetchone()
        ):
            raise InvalidRequest(
                "Complete the current interaction before changing phase."
            )
        if op == "cancel":
            store.db.execute(
                "DELETE FROM coevo_events WHERE scope=? AND event=? AND pending=1",
                (scope.key, bounded_str(data.get("event"), 256)),
            )
            return {
                "cancelled": store.db.execute("SELECT changes()").fetchone()[0] == 1
            }
    nodes = graph["nodes"]
    phase = graph["phase"]
    touched = set(nodes)
    captures = []

    def capture(answer):
        item = uuid.uuid4().hex
        first = next((line.strip() for line in answer.splitlines() if line.strip()), "")
        quote = first.encode()[:4096].decode("utf-8", "ignore")
        if not quote:
            raise InvalidRequest("An observation needs a nonempty answer.")
        ref = Ref("coevo-" + item, 1, 0, len(quote.encode()))
        return item, quote, ref

    if op == "begin":
        query = bounded_str(data.get("query"), 4096)
        route, vectors = route_for(query, data.get("route"))
        feature = vectors[0] if query == route["dense_queries"][0] else embed(query)
        mean = coevo.route_weight(graph, route, feature)
        sample = (
            random.betavariate(20 * mean, 20 * (1 - mean))
            if phase == "router"
            else mean
        )
        k = data.get("k", 5)
        if type(k) is not int or not 1 <= k <= 32:
            raise InvalidRequest("Invalid exposure depth")
        hits, info = coevo.retrieve(
            graph, route, vectors, k, weight=sample, query_vector=feature
        )
        response = {
            "event": event,
            "phase": phase,
            "route": info,
            "fallback": route["fallback"],
            "entries": [
                {
                    **eligible[h["id"]],
                    "memory": nodes[h["id"]]["content"],
                    "channels": h["channels"],
                }
                for h in hits
            ],
        }
        receipt = {
            "input": data,
            "response": response,
            "version": version,
            "route": route,
            "v": feature,
            "sample": sample,
            "hits": hits,
        }
    elif op == "finish":
        if not old or not old[0] or previous["version"] != version:
            raise InvalidRequest("Begin this interaction on the current graph first.")
        reward = data.get("reward")
        success = data.get("success")
        answer = bounded_str(data.get("answer"), 32000)
        if (
            not coevo.numeric(reward)
            or not 0 <= reward <= 1
            or type(success) is not bool
        ):
            raise InvalidRequest("Invalid reward or terminal success.")
        hits = previous["hits"]
        used = [h["id"] for h in hits]
        if any(i not in nodes for i in used):
            raise InvalidRequest(
                "An exposed source was withdrawn; cancel the interaction."
            )
        response = {"event": event, "phase": phase}
        if phase == "router":
            coevo.learn(
                graph, previous["route"], previous["v"], previous["sample"], reward
            )
        else:
            i = data.get("item_id")
            if i is None:
                i, source_text, ref = capture(answer)
                source = asdict(ref)
            else:
                if i not in eligible or i in nodes:
                    raise InvalidRequest(
                        "Choose a new admitted source note for this trajectory."
                    )
                touched.add(i)
                source_text = eligible[i]["text"]
                source = eligible[i]["source"]
            trajectory = {
                "query": previous["input"]["query"],
                "exposed": used,
                "answer": answer,
                "reward": reward,
                "turns": data.get("turns", []),
                "source": source,
            }
            if data.get("item_id") is None:
                captures.append((i, source_text, ref, trajectory))
            response["item_id"] = i
            new_q = sum(nodes[j]["q"] for j in used) / len(used) if used else 0.0
            d, content = make_meta(
                source_text, trajectory, data.get("time", version), data.get("metadata")
            )
            utilities = data.get("utilities")
            if used and utilities is None:
                response_ = model(
                    "MEMORY",
                    "Return utilities as an object mapping every exposed id to a number from 0 to 1 estimating how it helped this interaction.",
                    {
                        "trajectory": trajectory,
                        "memories": {j: nodes[j]["content"] for j in used},
                    },
                )
                utilities = (
                    response_.get("utilities") if isinstance(response_, dict) else None
                )
            response["td_updated"] = coevo.credit(
                graph, hits, utilities if used else {}, reward, new_q, success
            )
            coevo.insert(graph, i, d, q=new_q, trajectory=trajectory, content=content)
            coevo.link(graph, i, time_links(graph, i, data.get("previous")), {"time"})
            refresh(graph, data.get("repairs"))
        receipt = {"input": data, "response": response}
    elif op == "history":
        pairs = data.get("pairs")
        if (
            nodes
            or version
            or not isinstance(pairs, list)
            or not 1 <= len(pairs) <= 128
        ):
            raise InvalidRequest(
                "Initialize an empty scope with chronological user/assistant pairs."
            )
        for t, p in enumerate(pairs):
            if not isinstance(p, dict):
                raise InvalidRequest("History requires user/assistant pairs.")
            trajectory = {
                "user": bounded_str(p.get("user"), 16000),
                "assistant": bounded_str(p.get("assistant"), 16000),
            }
            i = p.get("item_id")
            if i is None:
                i, source_text, ref = capture(trajectory["assistant"])
                trajectory["source"] = asdict(ref)
                captures.append((i, source_text, ref, trajectory))
            else:
                if i not in eligible:
                    raise InvalidRequest("History source is not admitted.")
                touched.add(i)
                source_text = eligible[i]["text"]
                trajectory["source"] = eligible[i]["source"]
            d, content = make_meta(source_text, trajectory, t, p.get("metadata"))
            coevo.insert(graph, i, d, trajectory=trajectory, content=content)
            coevo.link(graph, i, time_links(graph, i, p.get("previous")), {"time"})
        graph["fixed"] = data.get("fixed") is True
        graph["phase"] = "router"
        response = {"phase": "router", "inserted": len(nodes), "fixed": graph["fixed"]}
    elif op == "configure":
        minimum = data.get("minimum", 20)
        threshold = data.get("threshold", 0.1)
        budget = data.get("budget", 1)
        if (
            type(minimum) is not int
            or minimum < 1
            or type(budget) is not int
            or not 0 <= budget <= 100
            or not coevo.numeric(threshold)
            or not 0 <= threshold <= 1
        ):
            raise InvalidRequest("Invalid repair policy.")
        response = graph["repair_policy"] = {
            "minimum": minimum,
            "threshold": threshold,
            "budget": budget,
        }
    elif op == "advance":
        coevo.flush(graph)
        graph["phase"] = "router" if phase == "memory" or graph["fixed"] else "memory"
        response = {"phase": graph["phase"]}
    else:
        raise InvalidRequest("Unknown CoEvo operation.")
    with store.transaction():
        store._lease(scope, Lease(session, epoch))
        if current(store.db, scope).get("version", 0) != version:
            raise InvalidRequest("Memory changed; retry the operation.")
        _, live = em._eligible(store, scope)
        if touched - live.keys():
            raise InvalidRequest("Source changed during the interaction.")
        for i in touched:
            em._recheck(store, scope, live[i])
        active = store.db.execute(
            "SELECT event,doc FROM coevo_events WHERE scope=? AND pending=1",
            (scope.key,),
        ).fetchone()
        if op != "finish" and active:
            raise InvalidRequest("A concurrent interaction was opened.")
        for i, quote, ref, trace in captures:
            store._put(
                scope,
                ref.name,
                (quote + "\n" + canonical(trace)).encode(),
                expected_revision=0,
            )
            store._insert_state(scope, i, "observation", quote, (ref,), False, ())
        if captures:
            em._consolidate_locked(store, scope)
        if op == "begin":
            store.db.execute(
                "INSERT INTO coevo_events VALUES(?,?,1,?)", (*key, canonical(receipt))
            )
        else:
            if op == "finish":
                if not active or active[0] != event or active[1] != old[1]:
                    raise InvalidRequest("Interaction was cancelled or replaced.")
                store.db.execute(
                    "UPDATE coevo_events SET pending=0,doc=? WHERE scope=? AND event=?",
                    (canonical(receipt), *key),
                )
            graph["version"] = version + 1
            store.db.execute(
                "INSERT OR REPLACE INTO coevo_states VALUES(?,?)",
                (scope.key, canonical(graph)),
            )
    return response
