"""Reproducible local SQLite reader benchmark. No models or live stores.

Run python tests/measure_large_window_reads.py [--root OTHER_CHECKOUT].
Each workload has a fresh reader process and a warm filesystem cache.
P95 uses nearest rank. Process peaks exclude database creation. Python
allocation peaks come from one additional untimed iteration after timing.
"""

import argparse
from dataclasses import asdict
import json
import math
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc


MARKER = "ticket9012 已确认\r\n".encode()
SMALL = 64 << 10
MEDIUM = 2 << 20
LARGE = (8 << 20) + 1


def peak_rss():
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        class Counters(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("faults", wintypes.DWORD),
                        ("peak", ctypes.c_size_t), ("rest", ctypes.c_size_t * 7)]
        mem = Counters()
        proc = ctypes.windll.kernel32.GetCurrentProcess
        proc.restype = wintypes.HANDLE
        query = ctypes.windll.psapi.GetProcessMemoryInfo
        query.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        if not query(proc(), ctypes.byref(mem), ctypes.sizeof(mem)):
            raise ctypes.WinError()
        return mem.peak
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)


def prepare(store, scope, target):
    lease = store.create_task(scope, target, "Trace incident", allowed_providers=(target.provider,))
    for size in (SMALL, MEDIUM, LARGE):
        # A binary header keeps unrelated optional text indexing out of setup.
        payload = b"\xff" + b"x" * (size - 3 - len(MARKER)) + b"\r\n" + MARKER
        store.put(scope, lease, str(size), payload, expected_revision=0)


def measure(store, tools, scope, ref, mode, size, iterations):
    end = size - len(MARKER) - 2
    windows = [ref(str(size), 1, start, start + 256)
               for start in (1, size // 4, size // 2, end - 256)]
    focus = dict(asdict(ref(str(size), 1, end + 2, size)), focus="ticket9012", context_lines=0)

    def read():
        if mode == "whole":
            return store.get(scope, ref(str(size), 1)).content
        if mode == "focus":
            return tools.call("context.get", focus)["excerpts"]
        if mode == "single":
            return [store.get(scope, windows[-1]).content]
        if mode == "independent4":
            return [store.get(scope, window).content for window in windows]
        with store.read_transaction():
            return [store.get(scope, window).content for window in windows]

    def check(result):
        if mode == "whole":
            valid = (len(result) == size and result[0] == 255 and result.count(b"x", 1, end) == end - 1
                     and result[end:] == b"\r\n" + MARKER)
        elif mode == "focus":
            item, = result
            valid = (item["text"].encode() == MARKER and item["line_start"] == item["line_end"] == 2
                     and item["ref"]["start"] == end + 2 and item["ref"]["end"] == size)
        else:
            valid = result == [b"x" * 256] * (1 if mode == "single" else 4)
        if not valid:
            raise AssertionError((size, mode))

    check(read())
    samples = []
    cpu = 0
    for _ in range(iterations):
        cpu_start = time.process_time_ns()
        start = time.perf_counter_ns()
        result = read()
        samples.append((time.perf_counter_ns() - start) / 1e6)
        cpu += time.process_time_ns() - cpu_start
        check(result)
        del result
    rss = peak_rss()
    tracemalloc.start()
    result = read()
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    check(result)
    return dict(size=size, mode=mode, iterations=iterations, peak_rss_bytes=rss,
                peak_python_bytes=peak, mean_cpu_ms=round(cpu / iterations / 1e6, 4),
                p50_ms=round(statistics.median(samples), 4),
                p95_ms=round(sorted(samples)[math.ceil(iterations * .95) - 1], 4),
                elapsed_ms=[round(t, 4) for t in samples])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--iterations", type=int, default=30)
    parser.add_argument("--worker", nargs=3, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.iterations < 1:
        parser.error("iterations must be positive")
    sys.path.insert(0, str(args.root.resolve()))
    from contextrail import ContextTools, Ref, Scope, Store, Target
    scope = Scope("tenant", "project", "branch", "reader")
    target = Target("session", "provider", "model")
    if args.worker:
        db, mode, size = args.worker
        with Store.open_readonly(db) as reader:
            tools = ContextTools(reader, scope, target.session)
            print(json.dumps(measure(reader, tools, scope, Ref, mode, int(size), args.iterations)))
        return

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reader.sqlite3"
        with Store(path) as store:
            prepare(store, scope, target)
        results = []
        for size in (SMALL, MEDIUM, LARGE):
            for mode in ("single", "shared4", "independent4", "focus", "whole"):
                command = [sys.executable, "-X", "utf8", __file__, "--root", str(args.root),
                           "--iterations", str(args.iterations), "--worker", str(path), mode, str(size)]
                results.append(json.loads(subprocess.check_output(command)))
        print(json.dumps(dict(python=sys.version.split()[0], sqlite=sqlite3.sqlite_version, results=results)))


if __name__ == "__main__":
    main()
