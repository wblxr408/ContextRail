"""Host-bound model-assisted retrieval over existing ContextRail evidence."""

from copy import deepcopy
import os
import time

from .errors import BudgetExceeded, InvalidRequest, Unavailable
from .evaluation.models import OpenAICompatibleModel
from .federation import SOURCES, bound_sources, confirm_memory_revision, query_steps, run_query, validate
from .project_lifecycle import INACTIVE, lifecycle_cache_token
from .inquiry_index import build_steps, lookup_steps
from .inquiry_runtime import ConfiguredModel, InquiryBusy, InquiryRun
from .models import canonical
from .query_sources import SourceFailure
from .timeline_index import occurrence


PROMPTS = {
    "excerpt": "Select one verbatim contiguous quote supporting this search, at most 300 characters. If none, use an empty string. Return JSON {quote:string}.",
    "answer": "Answer the historical question using only supplied evidence. Return JSON {answer:string}.",
    "grade": "Apply the supplied benchmark grading rubric; encode yes as true and no as false. Return JSON {correct:boolean}.",
    "expand": "Index the given source for retrieval. Return JSON with facts (list of factual statements), phrases (list of search keys including named entities), summary (short string), events (list of {date,description}). Extract only facts from the text. Use ISO dates only when supported.",
    "plan": "Plan a search for evidence to answer the original question. Initially explore named entities and alternate wording in parallel. Later target missing evidence with a focused query. Return JSON {queries:[strings],since:null,until:null}. If the question supplies an unambiguous time window, set since and until to zoned ISO bounds (half-open). Do not answer.",
    "reflect": "Select evidence useful to the original question. Consider provenance, historical versus current intent, coverage, and redundancy. Return JSON {keep:[zero-based indices],gap:string}. Do not answer.",
    "judge": "Determine whether the given evidence alone supports a complete answer to the exact question. Relevant background is insufficient if the requested relation, person, decision, or time is missing. Return JSON {sufficient:boolean,gap:string}.",
}


def configured_model():
    prefix = "CONTEXT_RAIL_INQUIRY_"
    try:
        client = OpenAICompatibleModel(
            base_url=os.environ[prefix + "BASE_URL"],
            api_key=os.environ[prefix + "API_KEY"],
            model=os.environ[prefix + "MODEL"],
            timeout_seconds=30,
        )
    except (KeyError, ValueError):
        raise Unavailable(
            "Configure the host inquiry model before searching historical decisions."
        ) from None

    return ConfiguredModel(client, PROMPTS)


def current(tools, hit):
    if hit["origin"] != "task":
        return True
    ref = hit["ref"]
    return (
        tools.store.db.execute(
            """
        SELECT 1 FROM heads JOIN artifacts USING(scope,name,revision)
        WHERE scope=? AND name=? AND revision=? AND invalidated=0
        AND (expires IS NULL OR expires>?)
    """,
            (tools.scope.key, ref["name"], ref["revision"], tools.store.clock()),
        ).fetchone()
        is not None
    )


def combined_bound(explicit, suggested, choose):
    values = [
        v
        for v in (explicit, suggested)
        if isinstance(v, str) and occurrence(v)[2] == "provided"
    ]
    return choose(values, key=lambda v: occurrence(v)[1]) if values else None


def _bounded_response(response, budget):
    # JSON escapes can make the model's 256-character gap much larger than
    # its display length. Keep the reviewed sources before the optional gap.
    if len(canonical(response).encode()) <= budget:
        return response
    response["gap_truncated"] = True
    while response["gap"] and len(canonical(response).encode()) > budget:
        response["gap"] = response["gap"][:len(response["gap"]) // 2]
    if len(canonical(response).encode()) > budget:
        raise BudgetExceeded("Reviewed inquiry evidence exceeds the response budget.")
    return response


def search_batch(tools, queries, budget, since, until, sources, run):
    # Federation runs its source workers in parallel. Split only if the bounded
    # envelope cannot accommodate the metadata of all requested searches.
    try:
        result = yield from query_steps(
            tools,
            queries=queries,
            sources=sources,
            deadline_ms=max(1, min(4000, int(run.remaining()*1000))),
            budget=budget,
            source_bytes=min(8192, budget),
            since=since,
            until=until,
            refresh=True,
            _full_memory=True,
        )
        return result["queries"]
    except BudgetExceeded:
        if len(queries) == 1:
            raise
        mid = len(queries) // 2
        left = yield from search_batch(tools, queries[:mid], budget, since, until, sources, run)
        right = yield from search_batch(tools, queries[mid:], budget, since, until, sources, run)
        return left + right


def merge_provenance(prior, hit):
    if 'source_windows' in hit:
        windows = prior.setdefault('source_windows', [])
        index = {(w['start'], w['end'], w['shape']):w for w in windows}
        for item in hit['source_windows']:
            earlier = index.get((item['start'], item['end'], item['shape']))
            if earlier is None:
                windows.append(item)
            else:
                earlier['dates'] = sorted(set(earlier['dates']) | set(item['dates']))
    incoming = hit.get('time') or {}
    previous = prior.setdefault('time', {})
    if incoming.get('basis') == 'model_extracted':
        dates = sorted(set(previous.get('dates', previous.get('model_dates', ()))) | set(incoming['dates']))
        if previous.get('basis') == 'model_extracted':
            previous.update(dates=dates, occurred_at=dates[0] if len(dates)==1 else None,
                            state='extracted' if dates else 'missing')
        elif dates:
            previous['model_dates'] = dates
    elif incoming.get('occurred_at') and previous.get('basis') == 'model_extracted':
        prior['time'] = {**incoming, 'model_dates':previous['dates']}


def _memory_revision(found, prior):
    source = found["sources"].get("memory")
    if source is None or source.get("error", {}).get("code") == "not_configured":
        return prior
    if source["status"] != "ok":
        raise SourceFailure(source["error"]["code"])
    rows = [hit for hit in found["hits"] if hit["origin"] == "memory"]
    if source.get("retry_with_more_budget") or any(hit.get("preview_truncated") for hit in rows):
        raise SourceFailure("memory_evidence_exceeds_budget")
    if not rows:
        return prior
    current = source["revision"]["value"]
    if not current or (prior is not None and current != prior):
        raise SourceFailure("memory_revision_changed")
    return current


def inquire(tools, question, budget, rounds=4, since=None, until=None, **options):
    return run_query(inquiry_steps(tools, question, budget, rounds, since, until, **options))


def inquiry_steps(tools, question, budget, rounds=4, since=None, until=None, *,
                  deadline_ms=24000, sources=None, async_model=False):
    validate([question], "relevance", None, None, budget, 8192, False, since, until)
    if type(rounds) is not int or not 1 <= rounds <= 8:
        raise InvalidRequest("Supply 1-8 inquiry rounds")
    if type(deadline_ms) is not int or not 1 <= deadline_ms <= 24000:
        raise InvalidRequest("Deadline must be 1-24000 milliseconds.")
    if sources is not None and (not isinstance(sources, list) or not sources
            or any(type(s) is not str or s not in SOURCES for s in sources)
            or len(set(sources)) != len(sources)):
        raise InvalidRequest("Select unique bound sources.")
    deadline = time.monotonic() + deadline_ms / 1000
    response = {
        "schema": "contextrail.inquiry.v1",
        "status": "insufficient",
        "rounds": 0,
        "gap": "historical evidence required",
        "evidence": [],
        "unavailable_sources": [],
        "model_calls": 0,
    }
    # Inquiry can index task text before its first federated search. A model's
    # suggested date bounds cannot turn a current request into a historical one.
    binding = bound_sources(tools)
    lifecycle = None
    if binding and binding.memory_home and (sources is None or {'task', 'memory'}.intersection(sources)):
        lifecycle = lifecycle_cache_token(binding.memory_home, binding.workspace)
        if lifecycle[1] in INACTIVE and since is None and until is None:
            return {**response, "project_lifecycle_state": lifecycle[1]}
    decide = getattr(tools, "inquiry_model", None) or configured_model()
    run = InquiryRun(tools, decide, deadline=deadline, async_model=async_model)
    pool, seen = [], set()
    memory_revision = None

    try:
        include_task = sources is None or 'task' in sources
        if include_task:
            response["index"] = yield from build_steps(tools, run, 8)
        for step in range(rounds):
            if run.calls + 3 > run.limit:
                break
            with run.database():
                pool = [hit for hit in pool if current(tools, hit)]
            context = {
                "question": question,
                "round": step,
                "gap": response["gap"],
                "previous_queries": [list(key) for key in sorted(seen)],
                "evidence": pool,
            }
            plan = yield from run.model("plan", context)
            candidates = plan["queries"]
            low = combined_bound(since, plan.get("since"), max)
            high = combined_bound(until, plan.get("until"), min)
            if low and high and occurrence(low)[1] >= occurrence(high)[1]:
                low, high = since, until
            fresh = list(
                dict.fromkeys(
                    q.strip()
                    for q in candidates[:8]
                    if isinstance(q, str)
                    and 0 < len(q.strip()) <= 1024
                    and (q.strip(), low or "", high or "") not in seen
                )
            )
            if not fresh:
                break
            seen.update((term, low or "", high or "") for term in fresh)
            response["rounds"] += 1
            refs = {canonical(hit["ref"]):hit for hit in pool}
            batches = yield from search_batch(tools, fresh, budget, low, high, sources, run)
            for found in batches:
                memory_revision = _memory_revision(found, memory_revision)
                term = found["query"]
                missing = {
                    s for s, v in found["sources"].items() if v["status"] != "ok"
                }
                response["unavailable_sources"] = sorted(
                    set(response["unavailable_sources"]) | missing
                )
                indexed = (yield from lookup_steps(tools, term, low, high, run)) if include_task else []
                for hit in indexed + found["hits"]:
                    ref = canonical(hit["ref"])
                    if ref in refs:
                        if hit["origin"] == "memory" and hit.get("preview") and hit["preview"] != refs[ref]["preview"]:
                            raise SourceFailure("memory_revision_changed")
                        merge_provenance(refs[ref], hit)
                        continue
                    if not hit.get("preview"):
                        continue
                    pool.append(
                        {
                            k: hit[k]
                            for k in (
                                "origin",
                                "preview",
                                "ref",
                                "evidence_role",
                                "time",
                                "source_windows",
                            )
                            if k in hit
                        }
                    )
                    refs[ref] = pool[-1]
            with run.database():
                pool = [hit for hit in pool if current(tools, hit)]
            if memory_revision and len(canonical(pool).encode()) > budget:
                raise SourceFailure("memory_evidence_exceeds_budget")
            reflected = yield from run.model("reflect", {"question": question, "evidence": pool})
            keep = reflected["keep"]
            with run.database():
                pool = [pool[i] for i in dict.fromkeys(keep) if current(tools, pool[i])]
            response["gap"] = str(reflected.get("gap", ""))[:256]
            if any(hit["origin"] == "memory" for hit in pool):
                # The verdict must fit with every chosen source. A long optional
                # gap can be shortened separately by _bounded_response.
                if len(canonical(dict(response, evidence=pool, gap="")).encode()) + 128 > budget:
                    raise SourceFailure("memory_evidence_exceeds_budget")
                yield from confirm_memory_revision(tools, memory_revision, deadline)
            else:
                response["evidence"] = pool
                while pool and len(canonical(response).encode()) + 1100 > budget:
                    pool.pop()
            # A later round can merge dates into nested evidence structures.
            # It must not mutate the last reviewed result if that round fails.
            response["evidence"] = deepcopy(pool)
            verdict = yield from run.model("judge", {"question": question, "evidence": pool})
            if any(hit["origin"] == "memory" for hit in pool):
                yield from confirm_memory_revision(tools, memory_revision, deadline)
            with run.database():
                live = [hit for hit in pool if current(tools, hit)]
            run.remaining()
            if len(live) != len(pool):
                pool = live
                response.update(
                    evidence=deepcopy(live), gap="A cited source changed during review."
                )
                continue
            if pool and verdict.get("sufficient") is True:
                response.update(status="sufficient", gap="")
                break
            response["gap"] = str(verdict.get("gap") or response["gap"])[:256]
    except SourceFailure as exc:
        response.update(status="insufficient", evidence=[], gap="Complete authorized memory evidence required.",
                        memory_error=exc.code,
                        unavailable_sources=sorted(set(response["unavailable_sources"]) | {"memory"}))
        if time.monotonic() >= deadline:
            response["deadline_exceeded"] = True
    except InquiryBusy:
        response.update(status="insufficient", gap="Task storage busy.", storage_busy=True)
        if time.monotonic() >= deadline:
            response["deadline_exceeded"] = True
    except TimeoutError:
        response.update(status="insufficient", gap="Inquiry deadline exceeded.", deadline_exceeded=True)
    except BudgetExceeded:
        response.update(status="insufficient", gap="Retrieval budget exhausted.")
    except (RuntimeError, ValueError, TypeError, KeyError):
        response.update(
            status="insufficient",
            gap="Inquiry model unavailable or invalid structured output.",
        )
    finally:
        response["model_calls"] = run.calls
        if run.unrecorded:
            response["unrecorded_model_calls"] = run.unrecorded
    if response["status"] != "sufficient" and response["evidence"]:
        try:
            with run.database(settle=True):
                response["evidence"] = [hit for hit in response["evidence"] if current(tools, hit)]
        except InquiryBusy:
            response.update(evidence=[], storage_busy=True)
    if lifecycle is not None:
        latest = lifecycle_cache_token(binding.memory_home, binding.workspace)
        if latest != lifecycle:
            response.update(status="insufficient", evidence=[], gap="Bridge revision changed during review.",
                            project_lifecycle_state=latest[1])
    return _bounded_response(response, budget)
