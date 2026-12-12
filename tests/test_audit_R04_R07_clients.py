"""HTTP-level research bridge contracts without a real listener or model."""
import io
import json
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from contextrail.ui_server import Handler
from contextrail.research_bridge import ResearchBridge
from contextrail.errors import Conflict, InvalidRequest, AccessDenied


class Workflow(Mock):
    def rebind(self,task_id):
        if self.config['research']['mcp_server_ids']!=['new']:
            raise ValueError
        return dict(self.get(task_id),status='pending',can_resume=True,resume_reason=None)


class ResearchClient(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.path=self.root/'config.json'
        self.path.write_text(json.dumps({'research':{'mcp_server_ids':['new']}}))
        self.bridge=ResearchBridge(self.root,config_path=self.path)
        self.flow=self.bridge._workflow=Workflow(config={'research':{'mcp_server_ids':[]}})
        self.bridge._pool=Mock()
        self.task=dict(id='a',status='paused',query='q',created_at='2026-11-04',
                       version='1',resume_reason='configuration',can_resume=False)
        self.flow.get.return_value=self.task
        self.flow.progress.return_value=self.task
        self.flow.list.return_value=[self.task]

    def request(self,tail,write=False,body=None):
        req=Mock(path='/api/research/tasks'+tail)
        req.server=SimpleNamespace(backend=Mock(),research=self.bridge)
        raw=json.dumps(body or {}).encode()
        req.headers={'Content-Length':str(len(raw))}
        req.rfile=io.BytesIO(raw)
        req.send.side_effect=lambda status,data: (status,data)
        return Handler.dispatch(req,write)

    def test_r04_configured_source_only(self):
        with self.assertRaises((InvalidRequest,AccessDenied)):
            self.request('/a/rebind',True,{'api_key':'unused'})
        try:
            status,_=self.request('/a/rebind',True)
        except Exception as e:
            self.fail(type(e).__name__)
        self.assertEqual(status,202)
        self.assertEqual(self.bridge._pool.submit.call_count,1)

    def test_r05_no_unknown_delivery_submission(self):
        self.task.update(resume_reason='reconciliation_required')
        with self.assertRaises(Conflict):
            self.request('/a/resume',True)
        self.assertEqual(self.bridge._pool.submit.call_count,0)

    def test_r05_only_one_pending_receipt(self):
        self.task.update(status='pending',can_resume=True,resume_reason=None)
        self.assertEqual(self.request('/a/resume',True)[0],202)
        with self.assertRaises(Conflict):
            self.request('/a/resume',True)
        self.assertEqual(self.bridge._pool.submit.call_count,1)

    def test_r06_cursor_and_filter(self):
        self.flow.page.side_effect=lambda limit,cursor,status: dict(items=[self.task],total=2,next_cursor=None) if (limit,cursor,status)==(1,'earlier','paused') else None
        status,page=self.request('?limit=1&cursor=earlier&status=paused')
        self.assertEqual(page,dict(items=[self.task],total=2,next_cursor=None))

    def test_r07_poll(self):
        try:
            status,body=self.request('/a/progress')
        except InvalidRequest as e:
            self.fail(type(e).__name__)
        self.assertEqual((status,body),(200,self.task))
        self.assertEqual(self.flow.get.call_count,0)
