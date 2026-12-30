import json
from pathlib import Path
import shutil
import socketserver
import struct
import tempfile
import threading
import time
import unittest
import asyncio
import sys

from contextrail import Scope, Store, Target
from contextrail.errors import RailError
from contextrail.host import ContextTools
from contextrail.models import canonical


class QueryDelivery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "rail.db")
        self.addCleanup(self.store.close)
        self.scope = Scope("local", "demo", "branch", "mine")
        self.owner = Target("reader", "host", "external")
        self.lease = self.store.create_task(self.scope, self.owner, "review the repair", allowed_providers=("host",))
        self.original = "配置项 ORBIT 的处理时限是 15 分钟。🌍\r\n"
        self.put(self.original)
        self.binding = {"schema": 1, "workspace": str(self.root), "task": "mine"}
        self.reader = ContextTools(self.store, self.scope, "reader", query_binding=self.binding)

    def put(self, text, revision=0):
        self.store.put(self.scope, self.lease, "policy", text.encode(), expected_revision=revision)

    def ask(self, **options):
        try:
            return self.reader.call("context.query", {"queries": ["ORBIT"], **options})
        except RailError as exc:
            self.fail(f"Query could not deliver the requested evidence: {exc}")

    def test_default_compact_quote_and_recovery_are_scoped_to_exact_old_bytes(self):
        compact = self.ask()
        hit = compact["queries"][0]["hits"][0]
        self.assertEqual(hit.get("text_kind"), "original_utf8")
        self.assertIn("15 分钟", hit["preview"])
        exact = {k:v for k,v in hit["ref"].items() if k != "reader"}
        self.put("ORBIT changed to 60 minutes", 1)
        self.assertEqual(self.reader.call("context.get", exact)["content"], hit["preview"])
        other = Scope("different-tenant", "demo", "branch", "mine")
        lease = self.store.create_task(other, self.owner, "other", allowed_providers=("host",))
        self.store.put(other, lease, "policy", b"ORBIT private " * 10, expected_revision=0)
        outside = ContextTools(self.store, other, "reader")
        with self.assertRaises(RailError):
            outside.call("context.get", exact)
        detail = outside.call("context.history_details", {"refs":[hit["ref"]]})
        self.assertEqual(detail["items"][0]["status"], "unavailable")
        expanded = self.ask(explain=True, refresh=True)
        self.assertIn("ranking", expanded)
        self.assertNotIn("ranking", compact)
        self.assertLess(len(canonical(compact).encode()), len(canonical(expanded).encode()))

    def test_utf8_budget_across_batch_and_sources_only_selected(self):
        self.put("🌍" * 70 + " ORBIT " + "界" * 100, 1)
        response = self.ask(queries=["ORBIT", "界"], sources=["task"], text_bytes=29, budget=3500)
        size = 0
        for item in response["queries"]:
            self.assertEqual(set(item["sources"]), {"task"})
            for hit in item["hits"]:
                quote = hit["preview"]
                size += len(quote.encode())
                if quote:
                    ref = {k:v for k,v in hit["ref"].items() if k != "reader"}
                    self.assertEqual(self.reader.call("context.get", ref)["content"], quote)
        self.assertIn("ORBIT", response["queries"][0]["hits"][0]["preview"])
        self.assertLessEqual(size, 29)
        self.assertLessEqual(len(canonical(response).encode()), 3500)

    def test_known_small_file_uses_bound_bytes_and_falls_back_when_large(self):
        path = self.root / "rule.txt"
        path.write_bytes(self.original.encode())
        self.binding["known_files"] = [{"id":"rule", "path":"rule.txt"}]
        direct = self.ask(known_file="rule", text_bytes=200)
        self.assertEqual(direct["direct_file"]["content"], self.original)
        self.assertEqual(direct["route"], "direct_file")
        revision = direct["direct_file"]["revision"]
        path.write_bytes(("ORBIT " * 80).encode())
        with self.assertRaises(RailError):
            self.reader.call("context.query", {"queries":["ORBIT"], "known_file":"rule", "file_revision":revision})
        indexed = self.ask(known_file="rule", text_bytes=200, sources=["task"])
        self.assertEqual(indexed["route"], "federated")
        self.assertIn("15 分钟", indexed["queries"][0]["hits"][0]["preview"])
        secret = self.root / "unbound"
        secret.write_bytes(b"private")
        with self.assertRaises(RailError):
            self.reader.call("context.query", {"queries":["private"], "known_file":str(secret)})

    def slow_server(self):
        started, closed = threading.Event(), threading.Event()
        class Handler(socketserver.BaseRequestHandler):
            def handle(peer):
                with peer.request.makefile("rb") as stream:
                    size = struct.unpack("!I", stream.read(4))[0]
                    params = json.loads(stream.read(size))["message"]["params"]
                    if params["name"] == "query_revision":
                        result = {"revision":"first"}
                    elif params["args"] == ["ORBIT"]:
                        result = {"results":[{"permalink":"main/old","excerpt":"ORBIT history"}],
                                  "total":1,"catalog_revision":"first"}
                    else:
                        started.set()
                        peer.request.settimeout(3)
                        if stream.read(1) == b"":
                            closed.set()
                        return
                    body = json.dumps({"result":{"structuredContent":{"result":result}}}).encode()
                    peer.request.sendall(struct.pack("!I", len(body)) + body)
        server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        (self.root / "app").mkdir()
        shutil.copyfile(Path(__file__).resolve().parents[1] / "integrations/engineering_memory/resource_client.py",
                        self.root / "app/resource_client.py")
        (self.root / "resource-endpoint.json").write_text(json.dumps({"port":server.server_address[1], "token":"fixture"}))
        self.binding["memory_home"] = str(self.root)
        return started, closed

    def test_slow_memory_deadline_keeps_completed_queries_and_closes_transport(self):
        started, closed = self.slow_server()
        start = time.monotonic()
        result = self.ask(queries=["ORBIT","配置项"], sources=["task","memory"], deadline_ms=420)
        self.assertLess(time.monotonic() - start, 1.1)
        first, second = result["queries"]
        self.assertEqual({h["origin"] for h in first["hits"]}, {"task","memory"})
        self.assertIn("15 分钟", second["hits"][0]["preview"])
        self.assertEqual(second["sources"]["memory"]["error"]["code"], "deadline_exceeded")
        self.assertTrue(started.is_set())
        self.assertTrue(closed.wait(.5), "unfinished recall connection was retained after its deadline")

    def test_bound_memory_timeout_does_not_report_a_connection_failure(self):
        started, closed = self.slow_server()
        self.binding['timeout_seconds'] = .25
        result = self.ask(queries=['ORBIT', '配置项'], sources=['task', 'memory'], deadline_ms=2500)
        first, second = result['queries']
        self.assertEqual({h['origin'] for h in first['hits']}, {'task', 'memory'})
        self.assertTrue(started.is_set() and closed.wait(.5))
        self.assertEqual(second['sources']['memory']['error']['code'], 'deadline_exceeded')

    def test_task_quote_expiring_while_waiting_cannot_be_delivered_from_cache(self):
        self.slow_server()
        self.store.put(self.scope,self.lease,"expiring",b"ORBIT scheduled private repair",
                       expected_revision=0,expires_at=time.time()+.3)
        before=self.ask(queries=["ORBIT"],sources=["task","memory"])
        self.assertIn('expiring',{h['ref'].get('name') for h in before['queries'][0]['hits']})
        after=self.ask(queries=["ORBIT","second"],sources=["task","memory"],deadline_ms=550)
        self.assertNotIn('expiring',{h['ref'].get('name') for h in after['queries'][0]['hits']})
        self.assertTrue(after['queries'][0]['partial'])

    def test_stdio_cancel_releases_the_stalled_reader_and_serves_the_next_call(self):
        started,closed=self.slow_server()
        server_code = """import asyncio,json,sys
from contextrail import Store,Scope
from contextrail.host import ContextTools
from contextrail.mcp_server import run_stdio
with Store(sys.argv[1]) as store:
 asyncio.run(run_stdio(ContextTools(store,Scope('local','demo','branch','mine'),'reader',query_binding=json.loads(sys.argv[2]))))
"""
        async def consume():
            proc=await asyncio.create_subprocess_exec(sys.executable,'-X','utf8','-c',server_code,
                str(self.root/'rail.db'),json.dumps(self.binding),stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
            def send(message):
                proc.stdin.write((json.dumps({'jsonrpc':'2.0',**message})+'\n').encode())
            async def reply(identity):
                while line := await proc.stdout.readline():
                    response=json.loads(line)
                    if response.get('id')==identity:return response
                self.fail((await proc.stderr.read()).decode(errors='replace'))
            try:
                send({'method':'initialize','id':1,'params':{'protocolVersion':'2025-11-25','capabilities':{},
                     'clientInfo':{'name':'rail-test','version':'1'}}})
                await asyncio.wait_for(reply(1),10)
                send({'method':'notifications/initialized'})
                send({'method':'tools/call','id':2,'params':{'name':'context.query','arguments':{
                     'queries':['slow'],'sources':['memory'],'deadline_ms':10000}}})
                self.assertTrue(await asyncio.to_thread(started.wait,2))
                send({'method':'notifications/cancelled','params':{'requestId':2,'reason':'user cancelled'}})
                self.assertTrue(await asyncio.to_thread(closed.wait,.8))
                send({'method':'tools/call','id':3,'params':{'name':'context.query','arguments':{
                     'queries':['ORBIT'],'sources':['task']}}})
                response=await asyncio.wait_for(reply(3),2)
                result=json.loads(response['result']['content'][0]['text'])
                self.assertIn('15 分钟',result['queries'][0]['hits'][0]['preview'])
            finally:
                proc.stdin.close()
                if proc.returncode is None:
                    proc.terminate()
                await proc.wait()
        asyncio.run(consume())
        readings=[json.loads(row[0]) for row in self.store.db.execute(
            "SELECT metadata FROM events WHERE scope=? AND kind='telemetry.tool' ORDER BY sequence", (self.scope.key,))]
        self.assertEqual([(r['status'],r['error_code']) for r in readings],
                         [('failed','query_cancelled'),('succeeded',None)])
