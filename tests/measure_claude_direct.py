"""Compare Claude Code's direct .exe and shell forms against an isolated listener.

The same argv and event selections exercise real native hooks, no installed
settings or external model calls. Run on Windows under the Bridge Python.
"""
import argparse
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import random
import shlex
import statistics
import subprocess
import sys
import tempfile
import threading
import time

from measure_resident import account, broker, process, seed, summary
from measure_resident_pairs import estimate


def settings(launcher, home, direct):
    from memory_integration import append_hook_config
    args = [launcher.as_posix(), "--home", home.as_posix(), "--client", "claude"]
    config = append_hook_config({}, shlex.join(args), client="claude")
    if direct:
        for entries in config["hooks"].values():
            for group in entries:
                for hook in group["hooks"]:
                    hook.update(command=args[0], args=args[1:])
    return config


def measure(opts, server, projects, config, arm, case):
    import measure_claude_native as claude
    cwd = projects["other" if case == "other" else "scoped"]
    with tempfile.TemporaryDirectory(dir=cwd.parent) as tmp:
        profile = Path(tmp)
        env = claude.client_env(profile, f"http://127.0.0.1:{server.server_port}", opts.git)
        path = profile / "settings.json"
        path.write_bytes(claude.compact(config))
        prompt = claude.QUESTIONS[case]
        argv = [opts.claude, "-p", prompt, "--setting-sources", "project", "--settings", path,
                "--strict-mcp-config", "--tools", "Read", "--allowedTools", "Read", "--max-turns", "3",
                "--model", "claude-sonnet-4-6", "--no-session-persistence", "--output-format", "json"]
        job = server.job = dict(calls=[], prompt=prompt, start=time.perf_counter(),
                                file=cwd / claude.READ[case] if case in claude.READ else None)
        with process(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                     stderr=subprocess.PIPE) as (p, budget):
            stdout, _ = p.communicate(timeout=30)
            wall = (time.perf_counter() - job["start"]) * 1000
            if p.returncode:
                raise RuntimeError((arm, case, p.returncode))
            stats = account(budget)
        calls, reply = job["calls"], json.loads(stdout)
        target = claude.TARGET.get(case, [])
        read = case in claude.READ
        if (len(calls) != 1 + int(read) or reply["is_error"] or
                any(call["foreign"] for call in calls) or calls[0]["notes"] != ([] if read else target) or
                calls[-1]["notes"] != target or calls[-1]["read_result"] != read or
                json.loads(reply["result"]) != {"evidence": target, "read_result": read}):
            raise AssertionError((arm, case, calls, target))
        return dict(arm=arm, case=case, passed=True, client=job.get("client"), wall_ms=wall, **stats,
                    calls=calls, request_ms=calls[0]["at_ms"], request_bytes=sum(c["input_bytes"] for c in calls),
                    needed=len(target), relevant=len(target), irrelevant=0)


def run(opts):
    import measure_claude_native as claude
    rng = random.Random(1921)
    cases = list(claude.QUESTIONS)
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="direct 中文 ", dir=opts.temp)))
        home = root / "local service"
        projects = {key: root / key for key in ("scoped", "other", "third")}
        for cwd in projects.values():
            cwd.mkdir()
            for filename in claude.READ.values():
                (cwd / filename).write_text(claude.CODE, encoding="utf8")
        seed(home, [(k, k, projects["scoped"], v) for k, v in claude.NOTES.items()] +
             [("other", "other", projects["third"], claude.OTHER)], {})
        server = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), claude.Messages))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        stack.callback(server.shutdown)
        snapshot, initial = stack.enter_context(broker(opts, home))
        configs = {arm: settings(opts.launcher, home, arm == "direct") for arm in ("shell", "direct")}

        def attempt(arm, case, pair):
            before = snapshot()
            result = measure(opts, server, projects, configs[arm], arm, case)
            after = snapshot()
            extra = after["cpu_ms"] - before["cpu_ms"]
            return dict(pair=pair, **result, broker_cpu_ms=extra, combined_cpu_ms=extra + result["cpu_ms"],
                        broker_private_mib=after["private_mib"], broker_rss_mib=after["rss_mib"])

        warm = [attempt(arm, "query", -1) for arm in configs]
        print("warm", [(r["arm"], r["client"], r["processes"], r["relevant"]) for r in warm], flush=True)
        rows = []
        for i in range(opts.rounds):
            for case in rng.sample(cases, len(cases)):
                for arm in rng.sample(list(configs), len(configs)):
                    rows.append(attempt(arm, case, i))
            print("completed", i + 1, [(arm, summary([r for r in rows if r["arm"] == arm])["request_ms"]["p50"])
                                       for arm in configs], flush=True)
        last = snapshot()
    pairs = {(r["pair"], r["case"], r["arm"]): r for r in rows}
    savings = {field: estimate([statistics.fmean(pairs[i, case, "shell"][field] - pairs[i, case, "direct"][field]
                                                for case in cases) for i in range(opts.rounds)])
               for field in ("wall_ms", "request_ms", "combined_cpu_ms", "peak_commit_mib", "processes")}
    result = dict(client="claude", rounds=opts.rounds, broker_initial=initial, warm=warm, broker_end=last,
                  summary={arm: summary([r for r in rows if r["arm"] == arm]) for arm in configs},
                  by_case={case: {arm: summary([r for r in rows if r["arm"] == arm and r["case"] == case])
                                  for arm in configs} for case in cases},
                  savings_per_round=savings, rows=rows)
    opts.output.parent.mkdir(exist_ok=True, parents=True)
    opts.output.write_text(json.dumps(result, indent=2), encoding="utf8")
    print(json.dumps(savings))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude", type=Path, default=Path(os.environ["APPDATA"]) /
                        "npm/node_modules/@anthropic-ai/claude-code/node_modules/@anthropic-ai/claude-code-win32-x64/claude.exe")
    parser.add_argument("--git", type=Path, default=Path(os.environ["PROGRAMFILES"]) / "Git")
    parser.add_argument("--bridge", type=Path, required=True)
    parser.add_argument("--launcher", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=10)
    parser.add_argument("--temp", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    opts = parser.parse_args()
    opts.bridge, opts.launcher, opts.temp = opts.bridge.resolve(), opts.launcher.resolve(), opts.temp.resolve()
    if opts.rounds < 1:
        parser.error("Use at least one round")
    for folder in (opts.temp, *opts.temp.parents):
        if any((folder / name).exists() for name in ("CLAUDE.md", "CLAUDE.local.md", ".claude")):
            parser.error("Choose --temp outside Claude settings")
    sys.path[:0] = [str(opts.bridge / "app"), str(opts.bridge / "tests")]
    run(opts)
