"""Optional local bridge to the context-bridge-otari ResearchWorkflow for the unified UI."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import threading
import time

from .errors import Conflict, InvalidRequest, Unavailable


class ResearchBridge:
    """Lazily connects to a sibling context-bridge-otari repo without modifying installed memory services."""

    def __init__(self, workspace_root, otari_dir=None, config_path=None, state_path=None):
        self.workspace_root = Path(workspace_root).resolve()
        self._explicit_dir = Path(otari_dir).resolve() if otari_dir else None
        self._explicit_config = Path(config_path).resolve() if config_path else None
        self._explicit_state = Path(state_path).resolve() if state_path else None
        self._lock = threading.RLock()
        self._workflow = None
        self._memory = None
        self._pool = None
        self._load_error = None
        self._resolved_dir = None

    def _discover_dir(self):
        if self._explicit_dir and self._explicit_dir.is_dir():
            return self._explicit_dir
        env_dir = os.environ.get('CONTEXTRAIL_OTARI_DIR', '').strip()
        if env_dir and Path(env_dir).is_dir():
            return Path(env_dir).resolve()
        sibling = self.workspace_root.parent / 'context-bridge-otari'
        if sibling.is_dir() and (sibling / 'config.local.json').is_file():
            return sibling.resolve()
        return None

    def _ensure_workflow(self):
        with self._lock:
            if self._workflow is not None:
                return self._workflow
            otari_dir = self._discover_dir()
            if otari_dir is None:
                self._load_error = '未检测到 context-bridge-otari 目录；可设置 CONTEXTRAIL_OTARI_DIR 指定路径。'
                return None
            config_file = self._explicit_config or (otari_dir / 'config.local.json')
            if not config_file.is_file():
                self._load_error = f'缺少配置文件：{config_file}'
                return None
            app_dir = otari_dir / 'app'
            if not app_dir.is_dir():
                self._load_error = f'缺少研究台应用目录：{app_dir}'
                return None
            try:
                config = json.loads(config_file.read_text(encoding='utf-8-sig'))
                vault_raw = Path(config['vault'])
                vault = (vault_raw if vault_raw.is_absolute() else (otari_dir / vault_raw)).resolve()
                vault.mkdir(parents=True, exist_ok=True)
                state = self._explicit_state or (otari_dir / 'local-state/otari.sqlite')
                state.parent.mkdir(parents=True, exist_ok=True)
                if str(app_dir) not in sys.path:
                    sys.path.insert(0, str(app_dir))
                from memory_runtime import MemoryRuntime
                from otari_workflow import ResearchWorkflow
                self._memory = MemoryRuntime(vault, state, use_models=config.get('memory_models', False))
                self._workflow = ResearchWorkflow(self._memory, config)
                self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='rail-research')
                self._resolved_dir = otari_dir
                self._load_error = None
                return self._workflow
            except Exception as exc:
                self._load_error = f'研究台初始化失败：{exc}'
                return None

    def _require_workflow(self):
        workflow = self._ensure_workflow()
        if workflow is None:
            raise Unavailable(self._load_error or '记忆研究台当前不可用。')
        return workflow

    def _submit(self, task_id):
        workflow = self._require_workflow()
        self._pool.submit(workflow.run, task_id)

    def settings(self):
        workflow = self._ensure_workflow()
        if workflow is None:
            return {
                'available': False,
                'error': self._load_error,
                'credential_ready': False,
                'models': {},
                'official_domains': [],
                'mcp_ready': False,
            }
        otari = workflow.config.get('otari', {})
        return {
            'available': True,
            'otari_dir': str(self._resolved_dir),
            'credential_ready': bool(os.environ.get(otari.get('api_key_env', 'OTARI_API_KEY'))),
            'models': otari.get('models', {}),
            'official_domains': workflow.config.get('research', {}).get('official_domains', []),
            'mcp_ready': bool(workflow.config.get('research', {}).get('mcp_server_ids')),
        }

    def list_tasks(self):
        workflow = self._ensure_workflow()
        if workflow is None:
            return []
        return [{k: t[k] for k in ('id', 'query', 'created_at', 'status')} for t in workflow.list()]

    def get_task(self, task_id):
        workflow = self._require_workflow()
        try:
            return workflow.get(task_id)
        except KeyError:
            raise InvalidRequest('研究任务不存在。')

    def create_task(self, body):
        workflow = self._require_workflow()
        allowed = {'query', 'scope', 'web', 'analyze', 'event', 'mcp', 'source_policy', 'evidence_task_id'}
        if not isinstance(body, dict) or set(body) - allowed:
            raise InvalidRequest('请填写问题，并检查输入格式。')
        try:
            task = workflow.create(**body)
        except (ValueError, TypeError) as exc:
            raise InvalidRequest(str(exc) or '请填写问题，并检查输入格式。')
        self._submit(task['id'])
        return {'id': task['id'], 'status': task['status']}

    def resume_task(self, task_id):
        workflow = self._require_workflow()
        try:
            task = workflow.get(task_id)
        except KeyError:
            raise InvalidRequest('研究任务不存在。')
        if task['status'] not in {'paused', 'pending', 'running'}:
            raise Conflict('该任务已结束；刷新来源请创建新任务。')
        if task['status'] == 'running':
            with workflow.memory.lock:
                row = workflow.memory.db.execute(
                    'SELECT lease_until FROM otari_tasks WHERE id=?', (task['id'],)
                ).fetchone()
                if row and row[0] > time.time():
                    raise Conflict('任务正在运行。')
        self._submit(task['id'])
        return {'id': task['id'], 'status': 'pending'}

    def close(self):
        with self._lock:
            if self._pool is not None:
                self._pool.shutdown(wait=False)
                self._pool = None
            if self._memory is not None:
                try:
                    self._memory.close()
                except Exception:
                    pass
                self._memory = None
            self._workflow = None
