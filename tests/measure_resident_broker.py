"""Child owned by measure_resident.py. Starts just the actual shared catalog and broker."""
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import sys

sys.path[:0] = [str(Path(sys.argv[1]) / "app"), str(Path(__file__).resolve().parents[1])]
from memory_runtime import MemoryRuntime
from resource_broker import ResourceBroker


class Counters(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("faults", wintypes.DWORD)] + [
        (name, ctypes.c_size_t) for name in (
            "peak_working", "working", "peak_paged", "paged", "peak_nonpaged",
            "nonpaged", "peak_commit", "commit", "private")]


def snapshot(broker):
    usage = Counters()
    usage.cb = ctypes.sizeof(usage)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    api = ctypes.WinDLL("psapi", use_last_error=True)
    api.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    if not api.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(usage), usage.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return dict(starts=broker.starts, private_mib=usage.private / 2**20, rss_mib=usage.working / 2**20,
                peak_rss_mib=usage.peak_working / 2**20)


def main():
    home = Path(sys.argv[2])
    config = json.loads((home / "config.json").read_bytes())
    runtime = MemoryRuntime(Path(config["vault"]), home / "state.sqlite", use_models=False,
                            catalog_events=True)
    broker = ResourceBroker(home, config)
    try:
        runtime.catalog_reconcile()
        broker.attach_context(runtime)
        broker.start()
        print(json.dumps(snapshot(broker)), flush=True)
        for _ in sys.stdin:
            broker.flush_context()
            print(json.dumps(snapshot(broker)), flush=True)
    finally:
        broker.close()
        runtime.close()


if __name__ == "__main__":
    main()
