"""Optional local bridge to the context-bridge-otari ResearchWorkflow for the unified UI."""
from concurrent.futures import ThreadPoolExecutor
from copy import copy
import json
import os
from pathlib import Path
import sys
import threading

from .errors import Conflict, InvalidRequest, Unavailable


class ResearchBridge:
    """Lazily connects to a sibling context-bridge-otari repo without modifying installed memory services."""

    def __init__(self, workspace_root, otari_dir=None, config_path=None, state_path=None):
        self.workspace_root = Path(workspace_root).resolve()
        self._explicit_dir = Path(otari_dir).resolve() if otari_dir else None
        self._explicit_config = Path(config_path).resolve() if config_path else None
        self._explicit_state = Path(state_path).resolve() if state_path else None
        self._lock = threading.RLock()
        self._queued = set()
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
        with self._lock:
            if task_id in self._queued:
                raise Conflict('任务已经入队。')
            self._queued.add(task_id)
            try:
                future = self._pool.submit(workflow.run, task_id)
            except Exception:
                self._queued.discard(task_id)
                raise
            def done(_):
                with self._lock:
                    self._queued.discard(task_id)
            future.add_done_callback(done)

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
        return workflow.list()

    def page_tasks(self, limit=30, cursor=None, status=None):
        workflow = self._require_workflow()
        try:
            if not 1 <= limit <= 100:
                raise ValueError
            return workflow.page(limit=limit, cursor=cursor, status=status)
        except (ValueError, TypeError):
            raise InvalidRequest('无效的任务筛选条件或分页参数。') from None

    def task_progress(self, task_id):
        workflow = self._require_workflow()
        try:
            return workflow.progress(task_id)
        except KeyError:
            raise InvalidRequest('研究任务不存在。') from None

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

    def resume_task(self, task_id, *, rebind=False):
        workflow = self._require_workflow()
        with self._lock:
            if task_id in self._queued:
                raise Conflict('任务已经入队。')
            task = self.get_task(task_id)
            if rebind:
                if task['status'] != 'paused' or task.get('resume_reason') != 'configuration':
                    raise Conflict('仅未派发且缺配置的暂停任务可重新绑定。')
                try:
                    path = self._explicit_config or self._resolved_dir / 'config.local.json'
                    bound = copy(workflow)
                    bound.config = json.loads(path.read_text(encoding='utf-8-sig'))
                    if not isinstance(bound.config, dict):
                        raise ValueError
                    task = bound.rebind(task_id)
                except (OSError, KeyError, TypeError, ValueError, AttributeError):
                    raise Conflict('无法重新绑定，请检查启动配置中的模型和 MCP 服务器。') from None
            if not task.get('can_resume'):
                raise Conflict('任务当前不可继续，请刷新并查看暂停原因。')
            self._submit(task_id)
            return {'id': task_id, 'status': 'pending'}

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
