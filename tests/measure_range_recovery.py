"""Paired consumer workload for R04; bytes are not provider token usage.

Run this exact source via ``python -c`` from each source checkout so each run
uses that checkout's implementation. No model or external service is called.
"""

from dataclasses import asdict
import json
from pathlib import Path
import statistics
import tempfile
import time

from contextrail import Compiler, ContextController, ContextTools, Ref, RequestBudget, Scope, Selection, Store, Target
from contextrail.errors import BudgetExceeded


with tempfile.TemporaryDirectory() as directory:
    store = Store(Path(directory) / "state.sqlite3")
    try:
        scope = Scope("tenant", "project", "branch", "paired-recovery")
        target = Target("session", "provider", "model")
        lease = store.create_task(scope, target, "Read diagnostic answer", constraints=("Never charge twice.",),
                                  allowed_providers=(target.provider,))
        contract = store.put(scope, lease, "contract", b"Never charge twice.", expected_revision=0)
        source = store.put(scope, lease, "diagnostic", b"answer=42\n" + b"irrelevant detail\n" * 1000, expected_revision=0)
        snapshot = store.snapshot(scope, lease, (Selection(contract, required=True), Selection(source)))
        window = Ref(source.name, source.revision, 0, 10)
        reader = ContextTools(store, scope, target.session)
        compiler = Compiler(store)
        samples = []
        for _ in range(60):
            started = time.perf_counter()
            controller = ContextController(compiler, scope, snapshot, target.session, budget=RequestBudget(50_000))
            result = reader.call("context.get", asdict(window))
            controller.observe_tool_result("context.get", result)
            first = controller.compile("modify")
            controller.compile("verify")
            third = controller.compile("verify")
            samples.append(1000 * (time.perf_counter() - started))
        controller = ContextController(compiler, scope, snapshot, target.session, budget=RequestBudget(4000))
        controller.observe_tool_result("context.get", reader.call("context.get", asdict(window)))
        try:
            tight = controller.compile("modify")
            tight_result = {"success": True, "packet_bytes": tight.packet.units}
        except BudgetExceeded:
            tight_result = {"success": False, "reason": "BudgetExceeded"}
        print(json.dumps({
            "scenario": "10-byte recovery plus mandatory constraint, three turns",
            "source_bytes": result["artifact_bytes"],
            "measurement": "UTF-8 packet bytes; provider tokens unknown",
            "iterations": len(samples), "first_packet_bytes": first.packet.units,
            "third_packet_bytes": third.packet.units,
            "three_turn_median_ms": statistics.median(samples),
            "three_turn_p95_ms": sorted(samples)[56], "4000_byte_budget": tight_result,
        }, indent=2))
    finally:
        store.close()
