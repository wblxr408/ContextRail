"""Evaluate the same scoped inquiry tool used by CLI/MCP on LongMemEval JSON."""

import argparse
import json
import tempfile
from pathlib import Path

from contextrail._vendor.longmemeval_judge import get_anscheck_prompt
from contextrail import Scope, Store, Target
from contextrail.host import ContextTools
from contextrail.inquiry import configured_model
from contextrail.inquiry_index import build
from contextrail.models import canonical


def evaluate(case, db_path, decide, answer, grade):
    store = Store(db_path)
    try:
        scope = Scope("benchmark", "longmemeval", "case", "memory")
        lease = store.create_task(
            scope,
            Target("reader", "host", "external"),
            "Historical question",
            allowed_providers=("host",),
        )
        names = {}
        for i, (session, date, sid) in enumerate(
            zip(
                case["haystack_sessions"],
                case["haystack_dates"],
                case["haystack_session_ids"],
                strict=True,
            )
        ):
            name = f"session-{i}"
            names[name] = sid
            # Session identifiers and has_answer are evaluation labels on some splits.
            turns = [
                canonical(
                    {"date": date, "role": turn["role"], "content": turn["content"]}
                )
                for turn in session
            ]
            store.put(
                scope, lease, name, "\n".join(turns).encode(), expected_revision=0
            )
        tools = ContextTools(store, scope, "reader")
        tools.inquiry_model = decide
        while not build(tools, decide, 64)["complete"]:
            pass
        question = case["question"] + "\nQuestion date: " + case["question_date"]
        result = tools.call("context.query", {"question": question, "budget": 32768})
        hits = {
            names[h["ref"]["name"]] for h in result["evidence"] if h["origin"] == "task"
        }
        gold = (
            set()
            if case["question_id"].endswith("_abs")
            else set(case["answer_session_ids"])
        )
        hypothesis = (
            answer(question, result["evidence"])
            if result["status"] == "sufficient"
            else "Insufficient information."
        )
        correct = grade(case, hypothesis)
        return {
            "question_id": case["question_id"],
            "hypothesis": hypothesis,
            "correct": correct,
            "status": result["status"],
            "session_recall": len(hits & gold) / len(gold) if gold else None,
            "retrieved_sessions": sorted(hits),
            "rounds": result["rounds"],
        }
    finally:
        store.close()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("dataset", type=Path)
    p.add_argument("--start", type=int, default=0)
    p.add_argument("--limit", type=int)
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    cases = json.loads(args.dataset.read_text(encoding="utf8"))
    model = configured_model()

    def answer(question, evidence):
        return model("answer", {"question": question, "evidence": evidence})["answer"]

    def grade(case, hypothesis):
        prompt = get_anscheck_prompt(
            case["question_type"],
            case["question"],
            case["answer"],
            hypothesis,
            abstention=case["question_id"].endswith("_abs"),
        )
        verdict = model("grade", {"rubric": prompt})["correct"]
        if type(verdict) is not bool:
            raise ValueError("Expected a Boolean answer grade")
        return verdict

    with args.output.open("x", encoding="utf8") as out:
        for case in cases[
            args.start : None if args.limit is None else args.start + args.limit
        ]:
            with tempfile.TemporaryDirectory() as temp:
                row = evaluate(case, Path(temp) / "rail.sqlite", model, answer, grade)
                out.write(canonical(row) + "\n")
                out.flush()


if __name__ == "__main__":
    main()
