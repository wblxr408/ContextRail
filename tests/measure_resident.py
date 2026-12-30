"""Real Windows client comparisons against local replay, including broker resource cost.

Run under the Bridge Python from the Rail checkout. Disk, models, profiles and
credentials are isolated synthetic fixtures. The broker has its own Windows Job
so it is counted outside each client tree, including the venv launcher if any.
"""
import argparse
from contextlib import contextmanager
import ctypes
from http.server import ThreadingHTTPServer
import json
from math import ceil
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

import measure_codex_native as codex


def account(job):
    from resource_limits import Accounting
    stats = Accounting()
    if not job.api.QueryInformationJobObject(job.handle, 1, ctypes.byref(stats), ctypes.sizeof(stats), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return dict(cpu_ms=(stats.kernel + stats.user) / 10000,
                peak_commit_mib=job.peak_bytes() / 2**20, processes=stats.total)


@contextmanager
def process(argv, **kwargs):
    from resource_limits import JobBudget, resume_process
    job = JobBudget(memory_mib=4096, cpu_percent=100)
    try:
        with subprocess.Popen(argv, stdout=subprocess.PIPE,
                              creationflags=subprocess.CREATE_NO_WINDOW | 4, **kwargs) as p:
            try:
                job.assign(p)
                resume_process(p)
                yield p, job
            finally:
                if p.poll() is None:
                    job.close()
                    p.kill()
    finally:
        job.close()


@contextmanager
def broker(opts, home):
    script = Path(__file__).with_name("measure_resident_broker.py")
    with process([sys.executable, "-I", "-B", "-X", "utf8", script, opts.bridge, home],
                 stdin=subprocess.PIPE, cwd=home) as (p, job):
        def snapshot(initial=False):
            if not initial:
                p.stdin.write(b"stats\n")
                p.stdin.flush()
            guard = threading.Timer(20, p.kill)
            guard.start()
            try:
                result = json.loads(p.stdout.readline())
            finally:
                guard.cancel()
            if result["starts"]:
                raise AssertionError("Unexpected model worker")
            return {**account(job), **result}
        baseline = snapshot(True)
        try:
            yield snapshot, baseline
        finally:
            p.stdin.close()
            if p.wait(timeout=15):
                raise RuntimeError("Broker did not shut down cleanly")


def seed(home, notes, bindings):
    from admission_fixture import admit_note
    from memory_runtime import MemoryRuntime, markdown
    vault = home / "vault"
    vault.mkdir(parents=True)
    config = dict(vault=str(vault), memory_models=False, native_bindings=bindings,
                  resource_manager={"enabled": True})
    (home / "config.json").write_text(json.dumps(config), encoding="utf8")
    runtime = MemoryRuntime(vault, home / "state.sqlite", use_models=False)
    try:
        for name, title, scope, text in notes:
            path = vault / (name + ".md")
            path.write_text(markdown(dict(title=title, scope=scope.as_posix(),
                                          permalink="main/" + name), text), encoding="utf8")
            admit_note(runtime, path)
    finally:
        runtime.close()


def commands(opts, home, kind):
    python = [sys.executable, "-X", "utf8", opts.bridge / "app/memory_cli.py",
              "hook", "--kind", kind, "--home", home]
    arms = {"python": python}
    if opts.launcher:
        arms["resident"] = [opts.launcher, "--home", home, "--client", kind]
        if kind == "codex":
            arms["resident"] += ["--binding", "test"]
    return arms


def codex_setup(opts, f, home, server):
    layout = f.cli("client-prepare", "--session", "owner", "--epoch", 0, "--snapshot",
                   f.exported["snapshot"], "--output", f.root / "fixture")
    registry = layout["registry"]
    seed(home, [("rule", "结算回调", f.workspace, codex.RULE),
                ("other", "结算回调", home / "other", codex.PRIVATE)],
         {"test": dict(registry=registry, workspace=str(f.workspace), client="codex", rail_only=False)})
    server.correction = f.quote
    legacy = subprocess.list2cmdline([opts.rail_python, "-u", f.root / "fixture/entry.py",
                                     "host-hook", "--registry", registry, "--client", "codex",
                                     "--native-memory"])
    envs = {"file": codex.build_arm(opts, f, server.server_port, "agents", None, None, [None, legacy])}
    for arm, cmd in commands(opts, home, "codex").items():
        env = codex.build_arm(opts, f, server.server_port, arm, None, None, [None, legacy])
        hooks = [subprocess.list2cmdline(cmd)] + ([legacy] if arm == "python" else [])
        codex.setup_hooks(opts.codex, f.workspace, env, Path(env["CODEX_HOME"]), hooks)
        envs[arm] = env

    def measure(arm, case):
        mode = "agents" if arm == "file" else "both"
        result = codex.measure(opts, f, mode, envs[arm], server)
        return {**result, "arm": arm, "case": case, "passed": True}
    return list(envs), ["query"], measure


def claude_setup(opts, root, home, server):
    import measure_claude_native as claude
    from memory_integration import append_hook_config
    projects = {}
    for name in ("file", "scoped", "other", "third"):
        cwd = projects[name] = root / name
        cwd.mkdir()
        for filename in claude.READ.values():
            (cwd / filename).write_text(claude.CODE, encoding="utf8")
    (projects["file"] / "CLAUDE.md").write_text("\n\n".join(claude.NOTES.values()), encoding="utf8")
    (projects["third"] / "CLAUDE.md").write_text(claude.OTHER, encoding="utf8")
    seed(home, [(k, k, projects["scoped"], v) for k, v in claude.NOTES.items()] +
         [("other", "other", projects["third"], claude.OTHER)], {})
    configs = {"file": {}}
    for arm, cmd in commands(opts, home, "claude").items():
        command = shlex.join([s.as_posix() if isinstance(s, Path) else s.replace("\\", "/") for s in cmd])
        configs[arm] = append_hook_config({}, command, client="claude")

    def measure(arm, case):
        cwd = projects["other" if case == "other" else "file" if arm == "file" else "scoped"]
        with tempfile.TemporaryDirectory(dir=root) as profile:
            profile = Path(profile)
            env = claude.client_env(profile, f"http://127.0.0.1:{server.server_port}", opts.git)
            settings = profile / "settings.json"
            settings.write_bytes(claude.compact(configs[arm]))
            prompt = claude.QUESTIONS[case]
            argv = [opts.claude, "-p", prompt, "--setting-sources", "project", "--settings", settings,
                    "--strict-mcp-config", "--tools", "Read", "--allowedTools", "Read", "--max-turns", "3",
                    "--model", "claude-sonnet-4-6", "--no-session-persistence", "--output-format", "json"]
            job = server.job = {"calls": [], "prompt": prompt, "start": time.perf_counter(),
                                "file": cwd / claude.READ[case] if case in claude.READ else None}
            with process(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                         stderr=subprocess.PIPE) as (p, budget):
                stdout, err = p.communicate(timeout=30)
                wall = (time.perf_counter() - job["start"]) * 1000
                if p.returncode:
                    raise RuntimeError(arm, case, job["calls"], err[-350:], stdout[:400])
                stats = account(budget)
            calls = job["calls"]
            reply = json.loads(stdout)
            target = claude.TARGET.get(case, [])
            expected = sorted(claude.NOTES) if arm == "file" and case != "other" else target
            first = [] if case in claude.READ and arm != "file" else expected
            good = (len(calls) == 1 + int(case in claude.READ) and not reply["is_error"]
                    and all(not call["foreign"] for call in calls) and calls[0]["notes"] == first
                    and calls[-1]["notes"] == expected and calls[-1]["read_result"] == (case in claude.READ)
                    and json.loads(reply["result"]) == {"evidence": expected, "read_result": case in claude.READ})
            if not good:
                raise AssertionError((arm, case, calls, expected, first))
            return dict(arm=arm, case=case, passed=good, client=job.get("client"), wall_ms=wall, **stats,
                        calls=calls, request_ms=calls[0]["at_ms"], request_bytes=sum(c["input_bytes"] for c in calls),
                        needed=len(target), relevant=len(set(target) & set(calls[-1]["notes"])),
                        irrelevant=len(set(calls[-1]["notes"]) - set(target)))
    return list(configs), list(claude.QUESTIONS), measure


def summary(rows):
    result = {"n": len(rows), "passed": sum(r["passed"] for r in rows)}
    for field in ("wall_ms", "request_ms", "cpu_ms", "peak_commit_mib", "request_bytes",
                  "processes", "broker_cpu_ms", "combined_cpu_ms", "broker_private_mib", "broker_rss_mib"):
        values = sorted(r[field] for r in rows)
        result[field] = dict(p50=statistics.median(values), p95=values[ceil(.95 * len(values)) - 1],
                             mean=statistics.mean(values))
    if "needed" in rows[0]:
        for field in ("needed", "relevant", "irrelevant"):
            result[field] = sum(r[field] for r in rows)
        result["foreign"] = sum(any(c["foreign"] for c in r["calls"]) for r in rows)
    return result


def run(opts):
    import measure_claude_native as claude
    tempfile.tempdir = str(opts.temp.resolve())
    rng = random.Random(391)
    use_codex = opts.client == "codex"
    fixture = codex.CompactAssistance()
    try:
        if use_codex:
            fixture.setUp()
        else:
            temp = tempfile.TemporaryDirectory(dir=opts.temp)
            fixture.addCleanup(temp.cleanup)
            fixture.root = Path(temp.name)
        home = fixture.root / "service"
        server = ThreadingHTTPServer(("127.0.0.1", 0), codex.Replay if use_codex else claude.Messages)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        fixture.addCleanup(server.server_close)
        fixture.addCleanup(server.shutdown)
        arms, cases, measure = (codex_setup(opts, fixture, home, server) if use_codex else
                                claude_setup(opts, fixture.root, home, server))
        rows = []
        with broker(opts, home) as (snapshot, baseline):
            def attempt(arm, case, pair):
                before = snapshot()
                row = measure(arm, case)
                after = snapshot()
                extra = after["cpu_ms"] - before["cpu_ms"]
                return dict(pair=pair, **row, broker_cpu_ms=extra, combined_cpu_ms=extra + row["cpu_ms"],
                            broker_private_mib=after["private_mib"], broker_rss_mib=after["rss_mib"])
            warm = [attempt(arm, cases[0], -1) for arm in arms]
            print("warm", json.dumps(warm), flush=True)
            for i in range(opts.rounds):
                for case in rng.sample(cases, len(cases)):
                    for arm in rng.sample(arms, len(arms)):
                        rows.append(attempt(arm, case, i))
                print("completed", i + 1, flush=True)
            last = snapshot()
        result = {"client": opts.client, "rounds": opts.rounds, "broker_initial": baseline,
                  "warm": warm, "broker_end": last,
                  "summary": {arm: summary([r for r in rows if r["arm"] == arm]) for arm in arms},
                  "by_case": {case: {arm: summary([r for r in rows if r["arm"] == arm and r["case"] == case])
                                     for arm in arms} for case in cases}}
        print(json.dumps(result["summary"]))
        opts.output.parent.mkdir(exist_ok=True, parents=True)
        with opts.output.open("w", encoding="utf8") as f:
            f.write(json.dumps(result, indent=2)[:-2] + ',\n  "rows": [\n')
            f.write(",\n".join("    " + json.dumps(row) for row in rows) + "\n  ]\n}\n")
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", choices=("claude", "codex"))
    parser.add_argument("--codex", type=Path)
    parser.add_argument("--claude", type=Path, default=Path(os.environ["APPDATA"]) /
                        "npm/node_modules/@anthropic-ai/claude-code/node_modules/@anthropic-ai/claude-code-win32-x64/claude.exe")
    parser.add_argument("--git", type=Path, default=Path(os.environ["PROGRAMFILES"]) / "Git")
    parser.add_argument("--bridge", type=Path, required=True)
    parser.add_argument("--rail-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--launcher", type=Path, help="Omit to validate only file and Python arms")
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--temp", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    opts = parser.parse_args()
    if opts.rounds < 1 or (opts.client == "codex" and not opts.codex):
        parser.error("Set --rounds >= 1 and supply --codex for Codex")
    opts.bridge = opts.bridge.resolve()
    opts.temp = opts.temp.resolve()
    if opts.launcher:
        opts.launcher = opts.launcher.resolve()
    if opts.client == "claude":
        for folder in (opts.temp, *opts.temp.parents):
            if any((folder / name).exists() for name in ("CLAUDE.md", "CLAUDE.local.md", ".claude")):
                parser.error("Choose --temp outside Claude settings")
    sys.path[:0] = [str(opts.bridge / "app"), str(opts.bridge / "tests")]
    run(opts)
