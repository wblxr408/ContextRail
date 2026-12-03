import json, os, subprocess, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path

class PinnedRule(unittest.TestCase):
    def test_host_bound_reader_honors_withdrawal_and_budget_without_mutating_bridge(self):
        journal=[];state={'status':'active'}
        class Authority(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                req=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                journal.append((req,self.headers['Authorization'],self.headers['Origin']))
                body=dict(schema='context-bridge.rule.v1',team='design',scope='changes',rule='shipping',version=3,**state)
                if state['status']=='active': body.update(text='签署同意',source='手册 §1',evidence='recorded')
                raw=json.dumps(body).encode()
                self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)
        with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(('127.0.0.1',0),Authority) as srv:
            endpoint='http://127.0.0.1:'+str(srv.server_port)
            threading.Thread(target=srv.serve_forever,daemon=True).start()
            self.addCleanup(srv.shutdown)
            env=dict(os.environ,RAIL_ORG_BRIDGE=json.dumps(dict(endpoint=endpoint,team='design',scope='changes',
                rail_scope=dict(tenant='acme',project='launch',branch='trunk',task='release'))),BRIDGE_MEMBER_TOKEN='operator-token')
            def cli(*args):
                return subprocess.run([sys.executable,'-m','contextrail.org_knowledge','--tenant','acme','--project','launch','--branch','trunk','--task','release',*args],env=env,capture_output=True,encoding='utf8')
            got=cli('shipping','3');self.assertEqual(got.returncode,0,got.stderr)
            self.assertEqual(json.loads(got.stdout)['text'],'签署同意')
            canonical=json.dumps(json.loads(got.stdout),ensure_ascii=False,sort_keys=True,separators=(',',':'))
            exact=cli('--budget',str(len(canonical.encode('utf8'))),'shipping','3')
            self.assertEqual(exact.stdout.rstrip('\r\n').encode('utf8'),canonical.encode('utf8'))
            state['status']='withdrawn';self.assertEqual(json.loads(cli('shipping','3').stdout)['status'],'withdrawn')
            self.assertNotIn('text',json.loads(cli('shipping','3').stdout))
            self.assertNotEqual(cli('--budget','12','shipping','3').returncode,0)
            count=len(journal)
            self.assertNotEqual(cli('--task','other','shipping','3').returncode,0)
            self.assertEqual(len(journal),count)
            self.assertTrue(all(p==({'action':'rule-read','data':{'scope':'changes','rule':'shipping','version':3}},'Bearer operator-token',endpoint) for p in journal))
            srv.shutdown()
