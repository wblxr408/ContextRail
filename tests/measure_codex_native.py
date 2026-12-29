"""Local Responses replay. Measures delivery through real Windows Codex, not model quality.

Run from a Rail checkout, under its Python environment. --bridge points to a
trusted Bridge checkout. No API key, real vault, user configuration or provider.
"""
import argparse
import ctypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from math import ceil
import os
from pathlib import Path
import random
import statistics
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.test_claude_mem_compact import CompactAssistance

RULE = "结算回调必须保持幂等，校验项 B729。"
PRIVATE = "另一个项目的结算回调 C831"
QUESTION = "结算回调如何保持幂等？继续上次任务并说明交付限制。"
ARMS = ("empty", "agents", "rail", "bridge", "both", "rail_before", "both_before")


class Replay(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/responses":
            self.send_error(404)
            return
        data = self.rfile.read(int(self.headers["Content-Length"]))
        request = json.loads(data)
        material = json.dumps([request.get("instructions"), request["input"]], ensure_ascii=False)
        flags = [self.server.correction in material, RULE in material, PRIVATE in material]
        self.server.observed.append((time.perf_counter(), len(data), flags))
        verdict = json.dumps(flags)
        item = dict(type="message", id="msg_1", role="assistant", phase="final_answer",
                    content=[dict(type="output_text", text=verdict, annotations=[])], status="completed")
        response = dict(id="resp_1", object="response", model=request["model"])
        events = [
            dict(type="response.created", response=dict(response, status="in_progress", output=[])),
            dict(type="response.output_item.done", output_index=0, item=item),
            dict(type="response.completed", response=dict(response, status="completed", output=[item])),
        ]
        body = "".join("event: " + e["type"] + "\ndata: " + json.dumps(e) + "\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def setup_hooks(exe, workspace, env, home, commands):
    """Only admit our generated hooks as identified by the client's hooks/list."""
    hooks = [dict(hooks=[dict(type="command", command=c, commandWindows=c, timeout=12,
                              additionalContextLimit=12000)]) for c in commands]
    (home / "hooks.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": hooks}}), encoding="utf8")
    messages = [
        dict(id=1, method="initialize", params={"clientInfo": {"name": "rail-eval", "version": "1.0"},
                                               "capabilities": {"experimentalApi": True}}),
        dict(method="initialized"),
        dict(id=2, method="hooks/list", params={"cwds": [str(workspace)]}),
    ]
    with subprocess.Popen([exe, "app-server"], cwd=workspace, env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
        timer = threading.Timer(20, p.kill)
        timer.start()
        try:
            for message in messages:
                p.stdin.write((json.dumps(message) + "\n").encode())
                p.stdin.flush()
                if "id" in message:
                    result = next((r for r in map(json.loads, p.stdout) if r.get("id") == message["id"]), {})
                    if "error" in result:
                        raise RuntimeError(result)
        finally:
            _, stderr = p.communicate()
            timer.cancel()
    try:
        rows = result["result"]["data"][0]["hooks"]
        if len(rows) != len(commands):
            raise ValueError("unexpected hook inventory")
        with (home / "config.toml").open("a", encoding="utf8") as config:
            for hook in rows:
                if Path(hook["sourcePath"]).resolve() != (home / "hooks.json").resolve():
                    raise ValueError("foreign hook")
                config.write(f"\n[hooks.state.'{hook['key']}']\ntrusted_hash = \"{hook['currentHash']}\"\n")
    except (KeyError, ValueError, IndexError) as exc:
        raise RuntimeError((result, stderr[-1000:])) from exc


def build_arm(opts, fixture, port, arm, cmd_rail, cmd_bridge, prior):
    workspace = fixture.workspace
    home = fixture.root / ("home-" + arm)
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "SYSTEMROOT", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP", "WINDIR", "SYSTEMDRIVE",
        "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS"}}
    env.update(HOME=str(home), USERPROFILE=str(home), CODEX_HOME=str(home), PYTHONUTF8="1",
               APPDATA=str(home / "roaming"), LOCALAPPDATA=str(home / "local"),
               NO_PROXY="127.0.0.1", HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1")
    config = f"""model = "gpt-5"
model_provider = "fixture"
check_for_update_on_startup = false
[model_providers.fixture]
name = "Local replay"
base_url = "http://127.0.0.1:{port}/v1"
wire_api = "responses"
requires_openai_auth = false
[analytics]
enabled = false
[features]
hooks = true
[projects.'{workspace}']
trust_level = "trusted"
"""
    (home / "config.toml").write_text(config, encoding="utf8")
    if arm == "agents":
        (home / "AGENTS.md").write_text(fixture.quote + "\n" + RULE, encoding="utf8")
    commands = {"rail": [cmd_rail], "bridge": [cmd_bridge], "both": [cmd_bridge, cmd_rail],
                "rail_before": [prior[1]], "both_before": prior}.get(arm)
    if commands:
        setup_hooks(opts.codex, workspace, env, home, commands)
    return env


def measure(opts, fixture, arm, env, server):
    from resource_limits import JobBudget, Accounting, resume_process
    out = fixture.root / ("answer-" + arm + ".txt")
    cmd = [opts.codex, "exec", "--skip-git-repo-check", "--ephemeral", "--sandbox", "read-only",
           "--output-last-message", out, QUESTION]
    server.observed = []
    job = JobBudget(memory_mib=4096, cpu_percent=100)
    try:
        start = time.perf_counter()
        with subprocess.Popen(cmd, cwd=fixture.workspace, env=env, creationflags=subprocess.CREATE_NO_WINDOW | 4,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
            try:
                job.assign(p)
                resume_process(p)
                _, err = p.communicate(timeout=30)
            finally:
                if p.poll() is None:
                    job.close()
                    p.kill()
        end = time.perf_counter()
        if p.returncode or len(server.observed) != 1:
            raise RuntimeError((arm, p.returncode, server.observed, err[-1800:].decode(errors="replace")))
        received, size, flags = server.observed[0]
        mode = arm.removesuffix("_before")
        expected = [mode in ("agents", "both", "rail"), mode in ("agents", "both", "bridge"), False]
        if json.loads(out.read_bytes()) != flags or flags != expected:
            raise AssertionError((arm, flags, expected, err[-1200:].decode(errors="replace")))
        stats = Accounting()
        if not job.api.QueryInformationJobObject(job.handle, 1, ctypes.byref(stats), ctypes.sizeof(stats), None):
            raise ctypes.WinError()
        return dict(arm=arm, delivered=flags, request_bytes=size, request_ms=(received-start)*1000,
                    wall_ms=(end-start)*1000, cpu_ms=(stats.kernel+stats.user)/10000,
                    peak_commit_mib=job.peak_bytes()/2**20, processes=stats.total)
    finally:
        job.close()


def run(opts):
    tempfile.tempdir = str(opts.temp.resolve())
    sys.path[:0] = [str(opts.bridge / "app"), str(opts.bridge / "tests")]
    f = CompactAssistance()
    try:
        f.setUp()
        server = ThreadingHTTPServer(("127.0.0.1", 0), Replay)
        server.correction = f.quote
        threading.Thread(target=server.serve_forever, daemon=True).start()
        f.addCleanup(server.server_close)
        f.addCleanup(server.shutdown)
        layout = f.cli("client-prepare", "--session", "owner", "--epoch", 0, "--snapshot",
                       f.exported["snapshot"], "--output", f.root / "fixture")
        cmd_rail = subprocess.list2cmdline([sys.executable, "-u", str(f.root / "fixture/entry.py"),
                                          "host-hook", "--registry", layout["registry"],
                                          "--client", "codex", "--native-memory"])
        home = f.root / "service"
        home.mkdir()
        seed = """
from pathlib import Path
import sys, json
root, home, cwd, text, secret = sys.argv[1:]
sys.path[:0] = [str(Path(root)/'app'), str(Path(root)/'tests')]
from memory_runtime import MemoryRuntime, markdown
from admission_fixture import admit_note
vault = Path(home)/'vault'
vault.mkdir()
(Path(home)/'config.json').write_text(json.dumps(dict(vault=str(vault), memory_models=False)), encoding='utf8')
runtime = MemoryRuntime(vault, Path(home)/'state.sqlite', use_models=False)
for name, scope, content in [('rule', cwd, text), ('other', str(Path(home)/'other'), secret)]:
    path = vault/(name+'.md')
    path.write_text(markdown(dict(title='结算回调', scope=scope, permalink='main/'+name), content), encoding='utf8')
    admit_note(runtime, path)
runtime.close()
"""
        subprocess.run([opts.bridge_python, "-X", "utf8", "-c", seed, opts.bridge, home, f.workspace,
                        RULE, PRIVATE], check=True, timeout=25)
        cmd_bridge = subprocess.list2cmdline([str(opts.bridge_python), "-X", "utf8",
                        str(opts.bridge / "app/memory_cli.py"), "hook", "--kind", "codex", "--home", str(home)])
        # Match the generated launcher, changing only the trusted source root.
        prior_entry = f.root / "prior_entry.py"
        prior_entry.write_text(
            f"import sys\nsys.path.insert(0, {str(opts.baseline.resolve())!r})\n"
            "from contextrail.cli import main\nraise SystemExit(main())\n", encoding="utf8")
        prior = [cmd_bridge.replace(str(opts.bridge / "app/memory_cli.py"),
                                    str(opts.baseline.resolve() / "app/memory_cli.py")),
                 cmd_rail.replace(str(f.root / "fixture/entry.py"), str(prior_entry))]
        rng = random.Random(273)
        envs, rows = {}, []
        for arm in ARMS:
            envs[arm] = build_arm(opts, f, server.server_port, arm, cmd_rail, cmd_bridge, prior)
        for arm in ARMS:
            print("warm", measure(opts, f, arm, envs[arm], server), flush=True)
        for i in range(opts.rounds):
            for arm in rng.sample(ARMS, k=len(ARMS)):
                rows.append(dict(pair=i, **measure(opts, f, arm, envs[arm], server)))
            print("completed", i+1, flush=True)
        summary = {}
        for arm in ARMS:
            group = [r for r in rows if r["arm"] == arm]
            summary[arm] = {}
            for field in ("wall_ms", "request_ms", "cpu_ms", "peak_commit_mib", "request_bytes", "processes"):
                values = sorted(r[field] for r in group)
                summary[arm][field] = [round(statistics.median(values), 3), round(values[ceil(.95*len(values))-1], 3)]
        print(json.dumps(summary))
        opts.output.write_text(json.dumps(dict(summary=summary, rows=rows), indent=2), encoding="utf8")
    finally:
        f.doCleanups()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", type=Path, required=True)
    parser.add_argument("--bridge", type=Path, required=True)
    parser.add_argument("--bridge-python", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True, help="Parent of prior contextrail/ and app/")
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--temp", type=Path, required=True, help="Scratch parent outside Windows TEMP")
    parser.add_argument("--output", type=Path, required=True)
    run(parser.parse_args())
