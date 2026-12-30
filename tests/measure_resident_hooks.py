"""Direct Windows Hook process comparison and real retry/receipt lifecycle."""
import argparse
import json
from math import ceil
from pathlib import Path
import random
import socket
from statistics import median, mean
import sys
import tempfile

from measure_resident import broker, seed

PROMPT = dict(hook_event_name="UserPromptSubmit", prompt="发票校验需要哪些凭据？", transcript_path=None)
START = dict(hook_event_name="SessionStart", source="startup", transcript_path=None)
PRE = dict(hook_event_name="PreToolUse", tool_name="Bash", tool_input={"command": "cat invoice.py"})
POST = dict(hook_event_name="PostToolUse", tool_name="Bash", tool_input={"command": "pytest"},
            tool_response={"exit_code": 1, "stderr": "E128", "stdout": "内部备注" * 20000})
CASES = [
    ("codex", "start", START, None),
    ("codex", "submit", PROMPT, "main/billing"),
    ("claude", "pre", PRE, "main/rule"),
    ("codex", "post_large", POST, "main/io"),
    ("claude", "failure", dict(hook_event_name="PostToolUseFailure", tool_name="Bash",
                             tool_input={"command": "pytest"}, error="E128"), "main/io"),
    ("codex", "pre_empty", {**PRE, "tool_input": {"command": "git status --porcelain"}}, None),
]


def invoke(opts, home, client, payload, expected, *, arm="resident", split=False, fallback=False):
    from test_windows_hook_processes import WindowsHookProcesses, citations
    case = WindowsHookProcesses()
    python = [sys.executable, "-X", "utf8", opts.bridge / "app/memory_cli.py",
              "hook", "--kind", client, "--home", home]
    command = python if arm == "python" else [opts.launcher, "--client", client, "--home", home]
    if fallback:
        command += ["--", *python]
    event = json.dumps(payload, ensure_ascii=False).encode()
    output, metrics = case.measure(command, event, split=split)
    if expected:
        case.assertEqual(citations({"output": output}), [expected], (arm, client, output))
        case.assertEqual(output["hookSpecificOutput"]["hookEventName"], payload["hook_event_name"])
    else:
        case.assertEqual(output, {})
    if arm == "resident" and not fallback:
        # CREATE_NO_WINDOW still allocates a conhost.exe on the test host.
        case.assertIn(metrics["processes"], (1, 2), "Unexpected hot-path process tree")
    return dict(metrics, input_bytes=len(event), delivered=expected)


def interrupted(home, client, payload):
    from resource_client import MAX_REQUEST, MAX_RESPONSE, receive, send
    from test_windows_hook_processes import citations
    endpoint = json.loads((home / "resource-endpoint.json").read_bytes())
    with socket.create_connection(("127.0.0.1", endpoint["port"]), timeout=2) as stream:
        message = dict(method="engineering/native_hook", params=dict(client=client, payload=payload))
        send(stream, {"token": endpoint["token"], "message": message}, MAX_REQUEST)
        response = receive(stream, MAX_RESPONSE)
        if not response["ack"] or citations(response) != ["main/billing"]:
            raise AssertionError("Interrupted request did not prepare the expected evidence")
        # Close without reporting stdout completion. The real command must be able to retry.


def lifecycle(opts, home, workspace):
    checks = {}
    for kind in ("codex", "claude"):
        base = dict(cwd=str(workspace), session_id="shared-id")
        def call(name, fields, expected=None, **options):
            checks[kind + "_" + name] = invoke(opts, home, kind, {**base, **fields}, expected, **options)
        call("open", START)
        interrupted(home, kind, {**base, **PROMPT})
        call("retry", PROMPT, "main/billing")
        call("dedup", PROMPT)
        call("resume", dict(START, source="resume"))
        call("resume_dedup", PROMPT)
        call("second_open", dict(START, session_id="other-session"))
        call("second_delivery", dict(PROMPT, session_id="other-session"), "main/billing")
        call("first_still_dedup", PROMPT)
        call("compact", dict(START, source="compact"))
        call("redelivery", PROMPT, "main/billing")
        call("foreign_workspace", dict(PROMPT, cwd=str(home / "unrelated")))
        call("split", dict(PRE, _context_hint=["E128", "debug"]), "main/rule", split=True)
        oversized = dict(POST, tool_response=dict(POST["tool_response"], stdout="x" * (1 << 20)))
        call("oversize_fallback", oversized, "main/io", fallback=True)
    return checks


def stats(rows):
    result = {}
    for key in ("wall_ms", "cpu_ms", "peak_commit_mib", "processes", "input_bytes",
                "output_bytes", "broker_cpu_ms", "combined_cpu_ms"):
        values = sorted(row[key] for row in rows)
        result[key] = dict(p50=median(values), p95=values[ceil(len(values) * .95)-1], mean=mean(values))
    return result


def run(opts):
    rng = random.Random(643)
    with tempfile.TemporaryDirectory(dir=opts.temp) as root:
        home, workspace = Path(root) / "service", Path(root) / "用户 workspace"
        workspace.mkdir()
        seed(home, [("rule", "数据层", workspace, "invoice.py 修改前必须保留旧格式。"),
                    ("io", "I/O 故障", workspace, "遇到 E128 错误先排查磁盘。"),
                    ("billing", "凭据", workspace, "发票校验需要两个独立凭据，编号 QV721。"),
                    ("foreign", "其他项目", home / "other", "发票校验 invoice.py E128 均未批准。")], {})
        rows = []
        with broker(opts, home) as (snapshot, initial):
            checks = lifecycle(opts, home, workspace)
            print("lifecycle passed", len(checks), flush=True)
            arms = ["python", "resident"]
            for i in range(-1, opts.rounds):
                for client, name, event, expected in rng.sample(CASES, len(CASES)):
                    for arm in rng.sample(arms, len(arms)):
                        payload = dict(event, session_id=f"round-{arm}-{i}", cwd=str(workspace))
                        before = snapshot()
                        row = invoke(opts, home, client, payload, expected, arm=arm)
                        delta = snapshot()["cpu_ms"] - before["cpu_ms"]
                        if i >= 0:
                            rows.append(dict(pair=i, arm=arm, client=client, case=name,
                                             broker_cpu_ms=delta, combined_cpu_ms=delta + row["cpu_ms"], **row))
                print("round", i + 1, flush=True)
            last = snapshot()
    summary = {name: {arm: stats([r for r in rows if r["case"] == name and r["arm"] == arm])
                      for arm in arms} for _, name, _, _ in CASES}
    output = dict(rounds=opts.rounds, broker_initial=initial, broker_end=last,
                  summary=summary, lifecycle=checks)
    opts.output.parent.mkdir(parents=True, exist_ok=True)
    with opts.output.open("w", encoding="utf8") as f:
        f.write(json.dumps(output, indent=2)[:-2] + ',\n  "rows": [\n')
        f.write(",\n".join("    " + json.dumps(row) for row in rows) + "\n  ]\n}\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bridge", type=Path, required=True)
    parser.add_argument("--launcher", type=Path, required=True)
    parser.add_argument("--temp", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--output", type=Path, required=True)
    opts = parser.parse_args()
    if opts.rounds < 1:
        parser.error("Use at least one round")
    opts.bridge = opts.bridge.resolve()
    opts.launcher = opts.launcher.resolve()
    sys.path[:0] = [str(opts.bridge / "app"), str(opts.bridge / "tests")]
    run(opts)
