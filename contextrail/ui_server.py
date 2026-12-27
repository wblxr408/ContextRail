"""On-demand loopback host for the attributed claude-mem UI and original M/R."""
import argparse
from contextlib import closing
from datetime import datetime,timezone
from hashlib import sha256
from http.server import ThreadingHTTPServer,BaseHTTPRequestHandler
import json
import mimetypes
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from urllib.parse import parse_qs,urlsplit,quote

from .errors import RailError,InvalidRequest,Conflict,AccessDenied,Unavailable,NotFound
from .learning_origin import _frontmatter
from .models import Ref,Scope,canonical
from .native_clients import read_registry, registry_revision, toggle_client
from .query_sources import QueryBinding
from .store import Store

STATIC=Path(__file__).with_name('ui_static')
def now():return datetime.now(timezone.utc).isoformat(timespec="milliseconds")
def version(value):return sha256(canonical(value).encode()).hexdigest()


def _archive_scope(value, roots=None, label=None):
    """Display grouping only. A label never grants access or admits a note."""
    if not isinstance(value, str):
        return None
    scope = value.strip().replace('\\', '/').rstrip('/')
    if scope.casefold() in ('global', 'cross-project', 'cross_project'):
        return {'memory_scope': 'global', 'scope_label': ''}
    if scope.casefold() in ('', 'unknown', 'none', 'unspecified', 'null', 'project'):
        return None
    # Match only path components in a root registered with this source.
    # Never open a workspace path found in a note or classification file.
    if roots and '/' in scope:
        key = scope.casefold()
        while key:
            if key in roots:
                return _archive_scope(roots[key], label=label)
            key = key.rpartition('/')[0]
    if scope.casefold().startswith('project:'):
        scope = scope[8:].strip()
    elif '/' not in scope and not re.fullmatch(r'[\w.-]+', scope):
        return None
    name = scope.rsplit('/', 1)[-1].removesuffix('.git')
    if not name or name in ('.', '..') or any(c in name for c in '?#*:\n\r'):
        return None
    if not isinstance(label, str) or not label.strip():
        # Same-named independent workspaces must be distinguishable in the picker.
        label = name if scope.count('/') < 2 else name+' · '+scope.rsplit('/', 1)[0]
    return {'memory_scope': 'project', 'scope_label': label.strip(),
            'memory_project': version(['project',scope.casefold()])}


def _archive_revision(item, stat):
    return (isinstance(item, dict) and type(item.get('mtime_ns')) is int
            and type(item.get('size')) is int and item['mtime_ns'] == stat.st_mtime_ns
            and item['size'] == stat.st_size)


def _archive_preview(text):
    """Separate YAML before applying the card limit, including long capture evidence."""
    text = text.removeprefix('\ufeff')
    start = re.match(r'---[ \t]*\r?\n', text)
    if not start:
        return '', text
    # Indented separators can occur in multiline payloads and are not header boundaries.
    end = re.compile(r'^(?:---|\.\.\.)[ \t]*(?:\r?\n|$)', re.M).search(text, start.end())
    header = text[start.end():end.start() if end else len(text)]
    if not re.search(r'^[^\s:][^\r\n:]*:(?:[ \t]|\r?$)', header, re.M):
        return '', text  # A Markdown divider, not a metadata block.
    if not end:
        return header, '文件头不完整，可打开原文查看。'
    return header, text[end.end():]


def _archive_narrative(text, item, stat):
    """Preview, expansion and search share one plain-text body. The original has its own route."""
    if isinstance(item, dict) and 'display_content' not in item:
        return text[:6144]
    summary = item.get('display_content') if isinstance(item, dict) else None
    if (_archive_revision(item, stat) and isinstance(summary, str) and summary.strip()
            and not re.search(r'[\x00\ud800-\udfff]', summary)):
        return summary[:6144]
    # A reviewed note cannot silently revert to its raw history on the card.
    return '正文待核对，可打开原文查看。'


def _with_folder(group, folder, *, native=False):
    if group['memory_scope'] != 'project':
        return group
    return {**group, 'memory_folder':version([group['memory_project'], 'session' if native else 'note', folder]),
            'folder_label':folder if folder != '.' else '根目录'}


class Backend:
    def __init__(self,registry,memory_root=None):
        self.path=Path(registry).resolve();value=read_registry(self.path)
        bindings=value['bindings']
        if not bindings:raise InvalidRequest('UI requires an existing task binding.')
        self.binding=bindings[0];self.root=Path(self.binding['workspace']).resolve();self.scope=Scope(**self.binding['scope'])
        if any(b['workspace']!=self.binding['workspace'] or b['scope']!=self.binding['scope'] for b in bindings):
            raise InvalidRequest('Select one exact workspace/task registry for this UI.')
        source = self.binding.get('query_binding')
        self.query = QueryBinding.load(source, self.scope.task, self.root) if source is not None else None
        self.native_sessions = self.query.native_sessions if self.query else ()
        self.memory_bound = bool(self.query and self.query.memory_home)
        self.knowledge_guard = threading.Lock()
        self.knowledge_index = {}
        self.knowledge_until = 0
        self.vault=Path(memory_root or Path.home()/'basic-memory').resolve()
        # Running clients keep the source they opened. Only reuse one that
        # loaded the same release and the same immutable startup options.
        self.runtime = {'package':str(Path(__file__).resolve().parent),
                        'selection':version([str(self.path), str(self.vault), str(self.query),
                                             {k:v for k,v in self.binding.items() if k != 'enabled'}])}
        self.guard=threading.RLock();self.note_index={};self.notes_at=0
        self.scope_hints = {}
        self.archive_roots = {}
        self.archive_roots_until = 0
        self.classification_stamp = None
        self.classification_entries = {}
    def store(self, *, write=False):
        path=Path(self.binding['store'])
        if not path.is_file():raise Unavailable('Original task database unavailable; UI will not create a replacement.')
        return Store(path) if write else Store.open_readonly(path)
    def tools(self,store):
        from .host import ContextTools
        tools = ContextTools(store, self.scope, self.binding['session'], query_binding=self.query)
        tools.config_view = {'workspace':str(self.root), 'context_bytes':self.binding['context_bytes']}
        return tools
    def _products(self, store):
        return self.tools(store).call('context.deliverables',{'budget':65536,'limit':40})
    def products(self):
        with self.store() as store:return self._products(store)
    def config(self):
        r=read_registry(self.path)
        if not r['bindings'] or any(b['workspace'] != self.binding['workspace'] or b['scope'] != self.binding['scope']
                                    for b in r['bindings']):
            raise Conflict('Task binding changed. Reopen this UI for the new task.')
        return {'workspace':str(self.root),'task':self.scope.task,'revision':registry_revision(r),'runtime':self.runtime,
            'clients':[{k:b.get(k) for k in ('client','enabled','context_assistance','native_session_binding','context_bytes','hook_bytes')} for b in r['bindings']],
            'memory':{'available':self.memory_bound,
                      'source':'existing main vault and service' if self.memory_bound else 'not_configured',
                      'root':str(self.vault) if self.memory_bound else None,'service_changed':False},
            'takes_effect':'next native Hook; MCP catalog reload belongs to the client','capabilities':{'project_toggle':True,'accounts_or_models':False,'memory_delete':False},
            'source':str(self.path),'writes_to_global_configuration':False}
    def save_config(self,body):
        if (not isinstance(body,dict) or set(body)!={'client','enabled','expectedRevision'}
                or type(body['enabled']) is not bool or not isinstance(body['expectedRevision'],str)):
            raise InvalidRequest('Only client, enabled and exact expectedRevision are accepted.')
        with self.guard:
            toggle_client(self.path,body['client'],body['enabled'],expected_revision=body['expectedRevision'])
        return self.config()
    def _review(self,s,fingerprint):
        try:row=s.db.execute('SELECT checked,at FROM ui_reviews WHERE scope=? AND fingerprint=?',(self.scope.key,fingerprint)).fetchone()
        except sqlite3.OperationalError:return {'checked':False,'checkedAtEpoch':None,'available':True}
        return {'checked':bool(row['checked']) if row else False,'checkedAtEpoch':row['at']*1000 if row else None,'available':True}
    def snapshot(self):
        with self.guard, self.store() as s, s.read_transaction():
            task=s.task(self.scope)
            rows=s.db.execute('SELECT sequence,kind,at FROM events WHERE scope=? ORDER BY sequence DESC LIMIT 12',(self.scope.key,)).fetchall()
            products=self._products(s)['items']
            stamps=[]
            for p in products:
                path=p.get('open_path')
                try:
                    stat=Path(path).stat() if path else None
                    stamps.append((p.get('record_ref'),p.get('source'),p['availability'],(stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns) if stat else None))
                except OSError:stamps.append((p.get('record_ref'),'unavailable'))
            fingerprint=version([self.scope.key,task['version'],stamps])
            rid=canonical(['task',self.scope.key,self.scope.task]);epoch=rows[0]['at']*1000 if rows else None
            task_url='/api/work-view/evidence/work-state/1'
            agents=[{'id':canonical(['agent',c,se]),'label':('Codex' if c=='codex' else 'Claude Code')+' · recorded session',
                'platformSource':c,'sessionTitle':'Saved source; process liveness not inferred','project':self.root.name,'contentSessionId':se} for c,se in self.native_sessions]
            request={'id':rid,'contentFingerprint':fingerprint,'title':task['objective'],'titleSource':'explicit-work-state-request',
                'original':{'text':task['objective'],'url':task_url,'atEpoch':None},'scopeUpdates':[],
                'humanCopy':{'state':'current','title':task['objective'],'summary':'原任务库的已保存状态；界面连接不代表 Agent 正在运行。','next':'核对任务来源、最新纠正与交付物。'},
                'lifecycle':None,'items':[{'id':self.scope.key,'kind':'work-state','title':task['objective'],'status':'open',
                    'nextStep':None,'lastUpdateEpoch':epoch or 0,'sourceRefs':[{'kind':'work-state','id':1}],'url':task_url}],
                'workstreams':[],'activity':[{'id':str(r['sequence']),'kind':'work-state','title':r['kind'],'detail':None,'atEpoch':r['at']*1000,'url':task_url} for r in rows],
                'agentIds':[a['id'] for a in agents],'conversationKeys':[canonical(['conversation',c,se]) for c,se in self.native_sessions],
                'requestedBy':'You','startedAtEpoch':None,'completedAtEpoch':None,'updatedAtEpoch':epoch,
                'review':self._review(s,fingerprint),'workProduct':[{'kind':p['kind'],'title':p['title'],
                    'url':p.get('open_url') or '/api/rail/product?ref='+quote(canonical(p['ref']),safe=''),'fileUrl':'/api/rail/product?ref='+quote(canonical(p['ref']),safe='') if p.get('open_path') else None,
                    'available':bool(p.get('open_path') or p.get('open_url')),'sourcePath':p.get('registered_path')} for i,p in enumerate(products)],'focusAreaId':'other'}
            return {'version':1,'generatedAt':now(),'agents':agents,'humanRequests':[request],'unlinkedWork':[],
                'source':{'kind':'original-rail-task-store','connected':True,'error':None,'lastCheckedAt':now()},'revision':fingerprint,
                'goals':None,'goalHistory':[],'focusAreas':[],'rules':[],'ruleScopes':[],'rulesLearning':None,'rulesFile':None,'suggestions':[],
                'scope':{'workspace':str(self.root),'task':self.scope.task},'taskVersion':task['version'],'model_calls':0}
    def review(self,body):
        if not isinstance(body,dict) or set(body)!={'requestId','expectedFingerprint','checked'} or type(body['checked']) is not bool:
            raise InvalidRequest('Review requires the exact displayed request version and a checked boolean.')
        with self.guard:
            snapshot=self.snapshot();r=snapshot['humanRequests'][0]
            if body['requestId']!=r['id'] or body['expectedFingerprint']!=r['contentFingerprint']:
                raise Conflict('The task or product changed; reload the exact version before marking it checked.')
            with self.store(write=True) as s:
                with s.transaction():
                    if s.task(self.scope)['version']!=snapshot['taskVersion']:raise Conflict('Task changed during review; reload before saving.')
                    s.db.execute('CREATE TABLE IF NOT EXISTS ui_reviews(scope TEXT,fingerprint TEXT,checked INTEGER,at REAL,PRIMARY KEY(scope,fingerprint))')
                    s.db.execute('INSERT INTO ui_reviews VALUES(?,?,?,?) ON CONFLICT(scope,fingerprint) DO UPDATE SET checked=excluded.checked,at=excluded.at',
                        (self.scope.key,r['contentFingerprint'],int(body['checked']),time.time()))
            return self.snapshot()
    def notes(self):
        with self.guard:
            if not self.memory_bound:raise Unavailable('当前任务未绑定记忆来源。')
            if time.monotonic()-self.notes_at<30 and self.note_index:return self.note_index
            if not self.vault.is_dir():raise Unavailable('Original Basic Memory main vault is unavailable.')
            rows={}
            for path in self.vault.rglob('*.md'):
                if len(rows)>=5000:break
                relative=path.relative_to(self.vault)
                if any(p.startswith('.') or p=='_templates' for p in relative.parts):continue
                if not path.resolve().is_relative_to(self.vault):continue
                key=(1<<48)+int.from_bytes(sha256(relative.as_posix().encode()).digest()[:5],'big')
                rows[key]=path
            self.scope_hints.clear()
            self.note_index=rows;self.notes_at=time.monotonic();return rows
    def note(self,key):
        path=self.notes().get(key)
        if path is None or not path.resolve().is_relative_to(self.vault):raise AccessDenied('Note is outside the original bound main vault.')
        with path.open('rb') as f:raw=f.read(131073)
        return path,raw[:131072].decode('utf-8','replace'),len(raw)>131072
    def source_summary(self):
        """Stream source status without fetching note or event bodies."""
        if not self.memory_bound:
            return {'projects':[self.root.name], 'source_errors':[], 'memory':'not_configured'}
        errors = []
        try:
            with os.scandir(self.vault):
                pass
        except OSError:
            errors.append({'source':'main','reason':'Original main vault unavailable'})
        latest = None
        if self.native_sessions:
            from .query_sources import event_selection
            where, args = event_selection(self.query)
            try:
                path = (self.query.memory_home/'state.sqlite').as_uri() + '?mode=ro'
                with closing(sqlite3.connect(path,uri=True,timeout=1)) as db:
                    row = db.execute("SELECT sequence FROM normalized_events n WHERE " + where
                                     + " ORDER BY sequence DESC LIMIT 1", args).fetchone()
                    latest = row[0] if row else None
            except (OSError,sqlite3.Error):
                errors.append({'source':'native events','reason':'Original listener source unavailable'})
        return {'projects':[self.root.name,'Basic Memory main'], 'source_errors':errors, 'last_sequence':latest}

    def knowledge(self):
        """Share one audit across concurrent archive pages, never across source bindings."""
        from .query_sources import ExistingMemory, SourceFailure
        with self.knowledge_guard:
            if time.monotonic() < self.knowledge_until:
                return self.knowledge_index
            try:
                deadline = time.monotonic() + self.query.timeout_seconds
                audit = ExistingMemory(self.query).invoke('governance', [], {}, deadline)
                index = {row['path']: row for row in audit['records']}
            except (SourceFailure, KeyError, TypeError, ValueError) as exc:
                raise Unavailable('暂时无法核对笔记状态。') from exc
            self.knowledge_index = index
            self.knowledge_until = time.monotonic() + 30
            return index

    def archive_context(self):
        """One snapshot per request. No note body or user-provided path is opened here."""
        with self.guard:
            if time.monotonic() >= self.archive_roots_until:
                bound = str(self.root).replace('\\', '/')
                roots = {bound.casefold(): bound}
                uri = (self.query.memory_home/'state.sqlite').as_uri()+'?mode=ro'
                try:
                    with closing(sqlite3.connect(uri,uri=True,timeout=0.1)) as db:
                        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
                        for table, fields in (('project_workspace_instances','root_path,project_id'),
                                              ('admission_scope_aliases','alias,identity')):
                            if table not in tables:
                                continue
                            for root, identity in db.execute(f'SELECT {fields} FROM {table}'):
                                if not isinstance(root, str) or not isinstance(identity, str):
                                    continue
                                key = root.strip().replace('\\', '/').rstrip('/').casefold()
                                if '/' in key and identity.casefold().startswith('project:'):
                                    roots[key] = identity
                except sqlite3.Error:
                    pass
                self.archive_roots = roots
                self.archive_roots_until = time.monotonic()+30
                self.scope_hints.clear()
            file = self.query.memory_home/'archive-classification.json'
            try:
                stat = file.stat()
                stamp = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
                if self.classification_stamp != stamp:
                    # Distinguish an unreadable manifest from an installation
                    # without one. Never serve unreviewed text during a bad update.
                    entries = None
                    if stat.st_size <= 16*1024*1024 and file.resolve().parent == self.query.memory_home.resolve():
                        data = json.loads(file.read_text(encoding='utf-8-sig'))
                        if (isinstance(data, dict) and data.get('version') == 1
                                and isinstance(data.get('vault'), str) and Path(data['vault']) == self.vault
                                and isinstance(data.get('entries'), dict)):
                            entries = data['entries']
                    self.classification_entries = entries
                    self.classification_stamp = stamp
            except FileNotFoundError:
                self.classification_entries = {}
                self.classification_stamp = None
            except (ValueError, OSError, RecursionError):
                self.classification_entries = None
                self.classification_stamp = None
            # Unlike the stable workspace aliases, closure and reopening must
            # take effect on the next request. Never infer either from absence.
            lifecycle = {}
            uri = (self.query.memory_home/'state.sqlite').as_uri()+'?mode=ro'
            try:
                with closing(sqlite3.connect(uri,uri=True,timeout=0.1)) as db:
                    for key,state in db.execute('SELECT project_id,state FROM project_lifecycle_registry'):
                        identity = _archive_scope(key, self.archive_roots)
                        if identity and identity['memory_scope']=='project':
                            lifecycle[identity['memory_project']] = state
            except sqlite3.Error:
                pass
            return self.archive_roots, self.classification_entries, lifecycle, self._current_merges()

    def _current_merges(self):
        """Only join known vault members, and undo the entire group on any change."""
        entries=self.classification_entries or {}
        result={}
        known=None
        for primary,entry in entries.items():
            members=entry.get('merge_sources') if isinstance(entry,dict) else None
            if not isinstance(members,list) or not members or entry.get('merged_into'):
                continue
            summary=entry.get('merged_display')
            if (not isinstance(summary,str) or not summary.strip() or len(summary)>6144
                    or re.search(r'[\x00\ud800-\udfff]',summary)
                    or not all(isinstance(k,str) for k in members)
                    or len(set(members))!=len(members) or primary in members):
                continue
            if known is None:
                known={p.relative_to(self.vault).as_posix():p for p in self.notes().values()}
            for name in [primary,*members]:
                row=entries.get(name)
                if (name not in known or not isinstance(row,dict) or row.get('memory_scope')!='global'
                        or (name!=primary and (row.get('merged_into')!=primary or row.get('merge_sources')))):
                    break
                try:
                    if not _archive_revision(row,known[name].stat()):
                        break
                except OSError:
                    break
            else:
                result[primary]=len(members)+1
                result.update(dict.fromkeys(members,0))
        return result

    def archive_paths(self):
        # A single note removed since the last directory scan must not blank
        # the whole page or leave a phantom project in the folder picker.
        for key, path in self.notes().items():
            try:
                yield key, path, path.stat()
            except OSError:
                continue

    def archive_scope(self, path, entry, context, text=None, stat=None):
        group=self._archive_group(path,entry,context,text,stat)
        if group['memory_scope']=='global':
            count=context[3].get(path.relative_to(self.vault).as_posix())
            if count:
                return dict(group,merged_count=count)
            if count==0:
                sources=_archive_scope('project:cross-project-sources',label='跨项目 · 合并来源')
                folder=path.relative_to(self.vault).parent.as_posix()
                return dict(_with_folder(sources,folder),memory_scope='archived',archive_kind='merged')
        if group['memory_scope']!='project':
            return group
        state=context[2].get(group['memory_project'])
        if state in ('completed','retired'):
            return dict(group,memory_scope='archived',archive_kind='project')
        item=(context[1] or {}).get(path.relative_to(self.vault).as_posix())
        if (isinstance(item,dict) and item.get('memory_scope')=='project'
                and item.get('archived') is True and _archive_revision(item,stat or path.stat())):
            kind=item.get('archive_kind')
            if kind in ('stage','snapshot') or (kind=='project' and state is None):
                return dict(group,memory_scope='archived',archive_kind=kind)
        return group

    def _archive_group(self, path, entry, context, text, stat):
        roots, classifications = context[:2]
        relative = path.relative_to(self.vault)
        folder = relative.parent.as_posix()
        item = (classifications or {}).get(relative.as_posix())
        if isinstance(item, dict):
            stat = stat or path.stat()
            if _archive_revision(item, stat):
                group = item.get('memory_scope')
                if group in ('global','unknown'):
                    return {'memory_scope':group, 'scope_label':''}
                if group == 'project':
                    local = _archive_scope(item.get('project_key'), roots, item.get('scope_label'))
                    if local and local['memory_scope'] == 'project':
                        return _with_folder(local, folder)
        reviewed = _archive_scope(entry.get('scope'), roots)
        if reviewed:
            return _with_folder(reviewed, folder)
        if entry.get('scope_conflicts'):
            return {'memory_scope':'unknown', 'scope_label':''}
        # Older notes may have only a source declaration. Avoid reading every
        # body to find a sparse group, even when the audit is unavailable.
        try:
            stat = stat or path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
            cached = self.scope_hints.get(path)
            if cached and cached[0] == stamp:
                return cached[1]
            if text is None:
                if not path.resolve().is_relative_to(self.vault):
                    raise AccessDenied('Note is outside the original bound main vault.')
                with path.open(encoding='utf-8-sig', errors='replace') as stream:
                    text = stream.read(8192)
            # An indented "---" belongs to a multiline value. It must not
            # conceal a later top-level scope in the same header.
            head = re.sub(r'(?m)^[ \t]+---[ \t]*\r?$', '', text.lstrip('\ufeff')[:8192])
            meta = _frontmatter(head)
        except OSError:
            return {'memory_scope': 'unknown', 'scope_label': ''}
        hint = _archive_scope(meta.get('project_scope') or meta.get('cwd') or meta.get('repository') or meta.get('scope'), roots)
        parts = relative.parts
        if not hint and len(parts) > 2 and parts[0].casefold() == 'projects':
            hint = _archive_scope('project:' + parts[1])
        hint = _with_folder(hint or {'memory_scope': 'unknown', 'scope_label': ''}, folder)
        self.scope_hints[path] = stamp, hint
        return hint

    def note_status(self, ids):
        notes = self.notes()
        if any(key not in notes for key in ids):
            raise AccessDenied('Note is outside the original bound main vault.')
        index = self.knowledge()
        context = self.archive_context()
        result = {}
        for key in ids:
            entry = index.get(notes[key].relative_to(self.vault).as_posix(), {})
            group=self.archive_scope(notes[key], entry, context)
            result[str(key)] = {**group,
                                'state': entry.get('state', 'unknown_source'),
                                'usable_as_current': group['memory_scope']!='archived' and entry.get('usable_as_current') is True}
        return result

    def native_group(self, client, context):
        group = _archive_scope(str(self.root), context[0], self.root.name)
        return _with_folder(group, ('Codex' if client == 'codex' else 'Claude')+' 会话', native=True)

    def memory_folders(self, project=None, platform=None, memory_scope='project'):
        """Catalog the same preview sources and limits as the timeline, before pagination."""
        if memory_scope not in ('project','archived'):
            raise InvalidRequest('Select a project partition.')
        if not self.memory_bound:
            return {'projects':[], 'source_errors':[]}
        groups = {}
        errors = []
        context = self.archive_context()

        def include(group, count=1):
            if not count or group['memory_scope'] != memory_scope:
                return
            pid, fid = group['memory_project'], group['memory_folder']
            item = groups.setdefault(pid, dict(id=pid, label=group['scope_label'], count=0, folders={}))
            entry = item['folders'].setdefault(fid, dict(id=fid, label=group['folder_label'], count=0))
            item['count'] += count
            entry['count'] += count

        if project in (None,'','Basic Memory main') and platform in (None,'','basic-memory'):
            try:
                knowledge = self.knowledge()
            except Unavailable as exc:
                knowledge = {}
                errors.append({'source':'main admission', 'reason':str(exc)})
            for _, path, stat in self.archive_paths():
                try:
                    entry = knowledge.get(path.relative_to(self.vault).as_posix(), {})
                    include(self.archive_scope(path, entry, context, stat=stat))
                except OSError:
                    continue
        if memory_scope=='project' and project in (None,'',self.root.name) and platform!='basic-memory' and self.native_sessions:
            from .source_events import workspace_key
            try:
                with closing(sqlite3.connect((self.query.memory_home/'state.sqlite').as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
                    for client, session in self.native_sessions:
                        if platform and client!=platform:continue
                        count = db.execute("""SELECT count(*) FROM (SELECT 1 FROM normalized_events
                            WHERE workspace=? AND client=? AND native_session=? AND event_type='assistant.final'
                            LIMIT 35)""", (workspace_key(self.root), client, session)).fetchone()[0]
                        include(self.native_group(client, context), count)
            except (OSError,sqlite3.Error):
                errors.append({'source':'native events','reason':'Original listener source unavailable'})
        def ordered(items):
            return sorted(items.values(), key=lambda row: (row['label'].casefold(), row['id']))
        projects = ordered(groups)
        for item in projects:
            item['folders'] = ordered(item['folders'])
        return {'projects': projects, 'source_errors':errors}

    def observations(self,offset=0,limit=30,project=None,session=None,platform=None,*,preview=False,
                     memory_scope=None, memory_project=None, memory_folder=None):
        if memory_scope not in (None, 'global', 'project', 'unknown','archived'):
            raise InvalidRequest('Unknown archive scope.')
        if (memory_project and memory_scope not in ('project','archived')) or (memory_folder and not memory_project):
            raise InvalidRequest('Select a project before filtering its folders.')
        if not self.memory_bound:
            return {'items':[], 'hasMore':False, 'source_errors':[], 'coverage':'not_configured','model_calls':0}
        def selected(group):
            return ((not memory_scope or group['memory_scope'] == memory_scope)
                    and (not memory_project or group.get('memory_project') == memory_project)
                    and (not memory_folder or group.get('memory_folder') == memory_folder))
        context = self.archive_context()
        native = memory_scope in (None,'project') and project in (None,'',self.root.name) and platform!='basic-memory'
        # At most 35 native rows per session can displace earlier notes after
        # the merge. Avoid reading the bodies of notes outside that window.
        skip = max(0, offset - (35*len(self.native_sessions) if native else 0))
        skipped = 0
        rows=[];errors=[];knowledge={}
        if project in (None,'','Basic Memory main') and session in (None,'','main') and platform in (None,'','basic-memory'):
            if not preview or memory_scope:
                try:
                    knowledge = self.knowledge()
                except Unavailable as exc:
                    errors.append({'source':'main admission','reason':str(exc)})
            elif time.monotonic() < self.knowledge_until:
                knowledge = self.knowledge_index
            try:
                paths=sorted(self.archive_paths(), key=lambda row:(row[2].st_mtime_ns,row[0]), reverse=True)
                for key,path,stat in paths:
                    if skipped+len(rows)>=offset+limit+1:break
                    try:
                        relative = path.relative_to(self.vault).as_posix()
                        governance=knowledge.get(relative,{})
                        group = self.archive_scope(path, governance, context, stat=stat) if memory_scope else None
                        if group and not selected(group):
                            continue
                        if skipped < skip:
                            skipped += 1
                            continue
                        path,text,truncated=self.note(key)
                        group = group or self.archive_scope(path, governance, context, text, stat)
                        header, markdown = _archive_preview(text) if preview else (text, text)
                        match = (re.search(r'^title:[ \t]*([^\r\n]+)', header, re.M)
                                 or re.search(r'^#[ \t]+([^\r\n]+)', markdown, re.M))
                        title = match[1].strip().strip('\"\'') if match else path.stem
                        item = context[1].get(relative, {}) if context[1] is not None else None
                        if isinstance(item, dict) and 'display_content' in item:
                            # The file could have changed between picking this page and reading it.
                            latest = path.stat()
                            if (stat.st_mtime_ns, stat.st_size) != (latest.st_mtime_ns, latest.st_size):
                                continue
                        if group.get('merged_count'):
                            item=dict(item,display_content=item['merged_display'])
                        body = _archive_narrative(markdown, item, stat)
                        usable=group['memory_scope']!='archived' and bool(governance.get('usable_as_current',False))
                        state=governance.get('state','unknown_source')
                        state_facts=['原始 Markdown 资料；保存不代表已通过长期知识准入。',
                            '当前分类：'+state+'；范围：'+str(governance.get('scope','unknown')),
                            '当前知识可用：'+str(usable)+'。明确读取可保留历史证据。',
                            '显示时间是文件修改时间，不是验证日期。']
                        rows.append({'id':key,'memory_session_id':'main','content_session_id':'main','project':'Basic Memory main','platform_source':'basic-memory',
                            'type':'discovery','title':title,'note_path':relative, **group,
                            **({'note_body_only':True} if preview else {}),
                            'subtitle':None if preview else '原文资料 · '+state+' · '+relative,
                            'knowledge_state':state,'knowledge_scope':governance.get('scope','unknown'),'usable_as_current':usable,
                            'narrative':body,'text':None,'facts':json.dumps(state_facts,ensure_ascii=False),
                            'concepts':'[]','files_read':'[]','files_modified':'[]','prompt_number':None,'created_at':now(),'created_at_epoch':int(stat.st_mtime*1000)})
                    except (OSError,UnicodeError):continue
            except (OSError,RailError) as e:errors.append({'source':'main','reason':str(e)})
        if native:
            try:
                from .source_events import workspace_key
                db=sqlite3.connect((self.query.memory_home/'state.sqlite').as_uri()+'?mode=ro',uri=True,timeout=1)
                db.row_factory=sqlite3.Row
                try:
                    for client,se in self.native_sessions:
                        if session and se!=session or platform and client!=platform:continue
                        group = self.native_group(client, context)
                        if not selected(group):continue
                        events=db.execute("""SELECT sequence,event_id,metadata FROM normalized_events
                            WHERE workspace=? AND client=? AND native_session=?
                            AND (event_type='assistant.final' OR (? AND event_type IN ('tool.call','tool.result')))
                            ORDER BY sequence DESC LIMIT 35""",
                            (workspace_key(self.root),client,se,not preview or bool(session))).fetchall()
                        for seq,eid,meta in events:
                            m=json.loads(meta)
                            try:
                                if m.get('body_bytes',0)>262144:
                                    text='超过界面正文上限（256 KiB），保留原事件身份；请用既有 memory.stream_get 或文件历史详情按需回读。'
                                else:
                                    original=db.execute('SELECT substr(content,1,262145) FROM source_events WHERE id=?',(eid,)).fetchone()
                                    if original is None:raise ValueError('Original source is missing')
                                    if len(original[0])>262144:
                                        text='超过界面正文上限（256 KiB），保留原事件身份；请用既有 memory.stream_get 或文件历史详情按需回读。'
                                    else:
                                        data=json.loads(original[0])['final'];text=(data.get('text') or canonical(data)) if isinstance(data,dict) else str(data)
                            except (ValueError,KeyError,sqlite3.Error):text='原来源正文不可用，保留事件身份。'
                            rows.append({'id':seq,'memory_session_id':se,'content_session_id':se,'project':self.root.name,'platform_source':client,'type':'discovery',
                                **group,
                                'title':{'assistant.final':'会话回复','tool.call':'工具调用','tool.result':'工具结果'}.get(m['event_type'],'会话记录'),
                                'event_type':m['event_type'],'subtitle':None,'narrative':text[:6144],'text':None,
                                'facts':'[]','concepts':'[]','files_read':'[]','files_modified':'[]','prompt_number':None,'created_at':m.get('observed_at'),
                                'created_at_epoch':self._epoch(m.get('observed_at'))})
                finally:db.close()
            except (OSError,sqlite3.Error,AttributeError):errors.append({'source':'native events','reason':'Original listener source unavailable'})
        rows.sort(key=lambda r:r['created_at_epoch'],reverse=True)
        offset -= skipped
        return {'items':rows[offset:offset+limit],'hasMore':len(rows)>offset+limit,'source_errors':errors,'coverage':'bounded original main files and explicitly bound native sessions','model_calls':0}
    @staticmethod
    def _epoch(value):
        if isinstance(value,(float,int)):return int(value*1000)
        try:return int(datetime.fromisoformat(value.replace('Z','+00:00')).timestamp()*1000)
        except (ValueError,TypeError,AttributeError):return 0
    def sessions(self,offset,limit,project=None):
        result=[];errors=[]
        if not self.memory_bound:
            return {'sessions':[], 'hasMore':False, 'source_errors':[], 'coverage':'not_configured'}
        if project in (None,'','Basic Memory main'):
            try:result.append({'platform_source':'basic-memory','content_session_id':'main','project':'Basic Memory main','custom_title':'记忆笔记','started_at_epoch':0,'item_count':len(self.notes())})
            except (OSError,RailError):errors.append({'source':'main','reason':'Original main vault unavailable'})
        if project in (None,'',self.root.name):
            from .source_events import workspace_key
            try:
                with closing(sqlite3.connect((self.query.memory_home/'state.sqlite').as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
                    for c,se in self.native_sessions:
                        count,started=db.execute("SELECT count(*),min(json_extract(metadata,'$.observed_at')) FROM normalized_events WHERE workspace=? AND client=? AND native_session=?",(workspace_key(self.root),c,se)).fetchone()
                        result.append({'platform_source':c,'content_session_id':se,'project':self.root.name,'custom_title':c.capitalize()+' 会话','started_at_epoch':self._epoch(started),'item_count':count})
            except (OSError,sqlite3.Error,AttributeError):errors.append({'source':'native events','reason':'Original listener source unavailable'})
        return {'sessions':result[offset:offset+limit],'hasMore':len(result)>offset+limit,'source_errors':errors}
    def task(self):
        with self.store() as s:return {'task':s.task(self.scope),'scope':self.binding['scope'],'authority':'read-only projection; no lease change'}
    def status(self):
        with self.store() as s:return self.tools(s).call('context.status',{'budget':24000})
    def history(self,file):
        with self.store() as s:return self.tools(s).call('context.file_history',{'file':file,'budget':24000})

    def governance(self, *, claude_version=None, codex_version=None):
        from .accounting import task_cost
        from .distribution_audit import check_host_client_versions
        from .indexing import derived_index_info
        from .policy import UsageLedger
        from .store import CORE_SCHEMA_VERSION
        from .taint import INTEGRITY_TO_NAME

        reg = read_registry(self.path)
        armor_by_client = {
            b.get('client', 'unknown'): (b.get('packet_armor') or 'envelope')
            for b in reg.get('bindings', [])
        }
        primary_armor = self.binding.get('packet_armor') or 'envelope'
        version_check = check_host_client_versions(
            claude_version=claude_version,
            codex_version=codex_version,
        )

        checked_count = sum(value is not None for value in version_check['checked'].values())
        version_check['checked_count'] = checked_count
        version_check['status'] = 'checked' if checked_count else 'unchecked'
        if not checked_count:
            version_check['safe'] = None

        with self.store() as store, store.read_transaction():
            observed_schema = int(store.db.execute('PRAGMA user_version').fetchone()[0])
            schema_version = {
                'observed': observed_schema,
                'core_schema_version': CORE_SCHEMA_VERSION,
                'current': observed_schema == CORE_SCHEMA_VERSION,
            }

            ledger_totals = UsageLedger(store).totals(self.scope)
            cost_report = task_cost(store, self.scope)
            req_kpis = cost_report['requests']
            cache_read_ratio = req_kpis['cache_read_ratio'] if req_kpis['attempts'] else ledger_totals['cache_read_ratio']
            cache_write_ratio = req_kpis['cache_write_ratio'] if req_kpis['attempts'] else ledger_totals['cache_write_ratio']
            cache_kpi = {
                'cache_read_ratio': cache_read_ratio,
                'cache_write_ratio': cache_write_ratio,
                'by_transport': req_kpis['by_transport'],
                'requests_observed': ledger_totals['requests'],
                'request_attempts': req_kpis['attempts'],
            }

            # derived_index_info provisions a missing sidecar on demand. Only
            # inspect a connection the read-only store has already opened.
            if store.readonly_sidecar() is not None:
                idx = derived_index_info(store)
            else:
                idx = {
                    'trigram_available': False, 'path': None, 'journal_mode': None,
                    'synchronous': None, 'temp_store': None, 'busy_timeout': None,
                    'store_synchronous': store.db.execute('PRAGMA synchronous').fetchone()[0],
                }
            sync_val = idx.get('store_synchronous')
            sync_names = {0: 'OFF', 1: 'NORMAL', 2: 'FULL', 3: 'EXTRA'}
            index_status = {
                **idx,
                'store_synchronous_name': sync_names.get(sync_val, str(sync_val) if sync_val is not None else 'UNKNOWN'),
                'fts_available': bool(getattr(store, 'fts_available', False)),
            }

            ranks = tuple(INTEGRITY_TO_NAME.values())
            art_counts = {name: 0 for name in ranks}
            sum_counts = {name: 0 for name in ranks}
            quarantined_names = set()
            now_ts = store.clock()
            for row in store.db.execute(
                'SELECT name, sha256, taint_json FROM artifacts WHERE scope=? AND invalidated=0 AND (expires IS NULL OR expires>?)',
                (self.scope.key, now_ts),
            ):
                label = store._resolve_taint(self.scope, row['sha256'], row['taint_json'])
                art_counts[label.integrity_name] += 1
                if label.integrity_name == 'quarantined_injection':
                    quarantined_names.add(row['name'])
            for row in store.db.execute(
                'SELECT sha256, taint_json FROM summaries WHERE scope=?',
                (self.scope.key,),
            ):
                label = store._resolve_taint(self.scope, row['sha256'], row['taint_json'])
                sum_counts[label.integrity_name] += 1
            taint_summary = {
                'artifacts': art_counts,
                'summaries': sum_counts,
                'totals': {name: art_counts[name] + sum_counts[name] for name in ranks},
                'artifact_total': sum(art_counts.values()),
                'summary_total': sum(sum_counts.values()),
            }

            flags = store.suspicious_artifacts(self.scope)
            injection_flags = {
                'count': len(flags),
                'items': flags[:20],
                'truncated': len(flags) > 20,
                'raw_bytes_untouched': True,
                'note': 'Flagged artifacts are tagged and down-ranked only; raw stored bytes remain untouched.',
            }

            active_bt = store.active_bitemporal_items(self.scope)
            history_bt = store.bitemporal_history(self.scope)
            bitemporal = {
                'active_count': len(active_bt),
                'superseded_count': sum(1 for item in history_bt if item.get('status') == 'superseded'),
                'invalidated_count': sum(1 for item in history_bt if item.get('status') == 'invalidated'),
                'total_versions': len(history_bt),
                'recent_active': [
                    {
                        'id': item['id'],
                        'item_key': item['item_key'],
                        'kind': item['kind'],
                        'text': item['text'],
                        'valid_from': item['valid_from'],
                        'valid_to': item['valid_to'],
                        'status': item['status'],
                    }
                    for item in active_bt[:10]
                ],
            }

            available_artifacts = [
                ref.name for ref in store.current_refs(self.scope, limit=40)
                if ref.name not in quarantined_names
            ]

        if not self.memory_bound:
            experience_governance = {
                'available': False,
                'reason': 'memory_not_configured',
                'active_experience_count': None,
                'draft_experience_count': None,
                'pending_rule_drafts_count': None,
                'hit_rate_anomaly_count': None,
                'audit_events_count': None,
                'pending_rule_drafts': [],
                'hit_rate_anomalies': [],
            }
        else:
            try:
                from .experience import experience_audit_events, list_experience_items
                from .rule_draft import active_rule_drafts

                active_exp = list_experience_items(self.query, include_drafts=False)
                all_exp = list_experience_items(self.query, include_drafts=True)
                draft_exp_count = sum(1 for item in all_exp if item.get('status') == 'draft')
                drafts = active_rule_drafts(self.query)
                anomalies = experience_audit_events(self.query, kind='experience.hit_rate_anomaly')
                all_audits = experience_audit_events(self.query)
                experience_governance = {
                    'available': True,
                    'reason': None,
                    'active_experience_count': len(active_exp),
                    'draft_experience_count': draft_exp_count,
                    'pending_rule_drafts_count': len(drafts),
                    'hit_rate_anomaly_count': len(anomalies),
                    'audit_events_count': len(all_audits),
                    'pending_rule_drafts': [
                        {
                            'id': d['id'],
                            'target': d['target'],
                            'rule': d['rule'],
                            'status': d['status'],
                            'expires_at': d['expires_at'],
                        }
                        for d in drafts[:10]
                    ],
                    'hit_rate_anomalies': anomalies[-10:],
                }
            except (Unavailable, OSError, sqlite3.Error):
                experience_governance = {
                    'available': False,
                    'reason': 'memory_source_unavailable',
                    'active_experience_count': None,
                    'draft_experience_count': None,
                    'pending_rule_drafts_count': None,
                    'hit_rate_anomaly_count': None,
                    'audit_events_count': None,
                    'pending_rule_drafts': [],
                    'hit_rate_anomalies': [],
                }

        client_security = {
            'packet_armor': primary_armor,
            'packet_armor_by_client': armor_by_client,
            'version_check': version_check,
            'minimum_safe_versions': {'claude': '1.0.111', 'codex': '0.23.1'},
            'tracked_cves': ['CVE-2025-59536', 'CVE-2025-61260'],
        }

        a2abreak_baseline = {
            'version': 'v2.0 (experimental)',
            'status': 'experimental',
            'validation': 'offline_mechanism_only',
            'controls': [
                {'id': 'A2AB-05', 'area': 'Monotonic taint wrapping & provenance (S1)'},
                {'id': 'A2AB-06', 'area': 'Cryptographic bundle/epoch/snapshot HMAC binding (S7)'},
                {'id': 'A2AB-11', 'area': 'Post-resume drift/premise verification (S5 MELON / Task Shield)'},
                {'id': 'A2AB-12', 'area': 'Control/data plane isolation & IFC lattice (S1 / S3 / E5)'},
                {'id': 'A2AB-13', 'area': 'Prompt-injection contagion defense & packet armor (S3 / S6 / S8)'},
                {'id': 'A2AB-14', 'area': 'Experience write gate, Unicode strip, anomaly & rollback (S2)'},
                {'id': 'A2AB-15', 'area': 'Host client CVE/config trust surface & MCPTox pinning (S4 / S8)'},
                {'id': 'A2AB-18', 'area': 'Tamper-evident audit ledger & red-team regression (S7 / S8)'},
            ],
        }

        return {
            'schema_version': schema_version,
            'cache_kpi': cache_kpi,
            'index_status': index_status,
            'taint_summary': taint_summary,
            'injection_flags': injection_flags,
            'bitemporal': bitemporal,
            'experience_governance': experience_governance,
            'client_security': client_security,
            'a2abreak_baseline': a2abreak_baseline,
            'available_artifacts': available_artifacts,
            'scope': {'workspace': str(self.root), 'task': self.scope.task},
        }

    def focused_read(self, ref_param, focus, *, max_bytes=4096, context_lines=2):
        from .focused_read import focused_read as run_focused_read, global_line_at
        from .taint import IntegrityTaint, content_rule_for

        if not isinstance(ref_param, str) or not ref_param.strip() or len(ref_param) > 4096:
            raise InvalidRequest('Provide an exact artifact name or canonical Ref JSON.')
        if not isinstance(focus, str) or not focus.strip() or len(focus) > 1024:
            raise InvalidRequest('Provide a focus query between 1 and 1024 characters.')
        if type(max_bytes) is not int or max_bytes < 1 or max_bytes > 65536:
            raise InvalidRequest('max_bytes must be an integer between 1 and 65536.')
        if type(context_lines) is not int or context_lines < 0 or context_lines > 20:
            raise InvalidRequest('context_lines must be an integer between 0 and 20.')

        raw_ref = ref_param.strip()
        with self.store() as store, store.read_transaction():
            if raw_ref.startswith('{'):
                parsed = json.loads(raw_ref)
                if not isinstance(parsed, dict):
                    raise InvalidRequest('Canonical ref must be a JSON object.')
                if parsed.get('scope_key', self.scope.key) != self.scope.key:
                    raise AccessDenied('Evidence reference belongs to another task scope.')
                if not {'name', 'revision'} <= parsed.keys() or parsed.keys() - {'name', 'revision', 'start', 'end', 'scope_key'}:
                    raise InvalidRequest('Canonical ref requires name and revision with optional start, end, and scope_key.')
                resolved_ref = Ref(
                    name=parsed['name'],
                    revision=parsed['revision'],
                    start=parsed.get('start', 0),
                    end=parsed.get('end'),
                )
            else:
                row = store.db.execute(
                    'SELECT revision FROM heads WHERE scope=? AND name=?',
                    (self.scope.key, raw_ref),
                ).fetchone()
                resolved_name = raw_ref
                if row is None:
                    df = store.db.execute(
                        'SELECT name FROM directory_files WHERE scope=? AND path=? LIMIT 1',
                        (self.scope.key, raw_ref),
                    ).fetchone()
                    if df is not None:
                        resolved_name = df['name']
                        row = store.db.execute(
                            'SELECT revision FROM heads WHERE scope=? AND name=?',
                            (self.scope.key, resolved_name),
                        ).fetchone()
                if row is None:
                    raise NotFound('Artifact not found in the bound task scope.')
                resolved_ref = Ref(name=resolved_name, revision=int(row['revision']))

            artifact = store.get(self.scope, resolved_ref)
            if artifact.taint.integrity >= IntegrityTaint.QUARANTINED_INJECTION:
                raise AccessDenied('Quarantined artifact cannot be served by focused-read.')
            if len(artifact.content) > 16 * 1024 * 1024:
                raise InvalidRequest('Focused read input exceeds 16 MiB; request a narrower byte range.')

            base_line = 1
            if resolved_ref.start > 0:
                prefix = store.get(self.scope, Ref(resolved_ref.name, resolved_ref.revision, 0, resolved_ref.start)).content
                base_line = global_line_at(prefix, len(prefix))

            extracted = run_focused_read(
                artifact.content,
                resolved_ref,
                focus.strip(),
                max_bytes=max_bytes,
                context_lines=context_lines,
                media_type=artifact.media_type,
                base_line=base_line,
            )

        bytes_original = extracted['source_bytes']
        bytes_returned = extracted['returned_bytes']
        reduction_pct = round((1.0 - (bytes_returned / bytes_original)) * 100.0, 2) if bytes_original > 0 else None
        result = {
            **extracted,
            'bytes_original': bytes_original,
            'bytes_returned': bytes_returned,
            'reduction_pct': reduction_pct,
            'artifact_sha256': artifact.sha256,
            'media_type': artifact.media_type,
            'observation_provenance': artifact.taint.observation_provenance,
            'integrity_taint': artifact.taint.integrity_name,
            'content_rule': content_rule_for(artifact.taint),
        }
        if artifact.taint.confidentiality:
            result['confidentiality'] = sorted(artifact.taint.confidentiality)
        if artifact.taint.declassified_by is not None:
            result['declassified_by'] = artifact.taint.declassified_by
        return result

    def repo_map(self, *, budget=2048, query=None):
        from .repo_map import build_repo_map

        if type(budget) is not int or budget < 256 or budget > 16384:
            raise InvalidRequest('Repo map budget must be an integer between 256 and 16384 bytes.')
        clean_query = None
        if query is not None and str(query).strip():
            clean_query = str(query).strip()
            if len(clean_query) > 1024:
                raise InvalidRequest('Repo map query exceeds 1024 characters.')

        with self.store() as store:
            rm = build_repo_map(store, self.scope, budget_bytes=budget, query=clean_query)

        top_files = [
            {'file_path': fp, 'rank': round(rank, 6)}
            for fp, rank in sorted(rm.ranks.items(), key=lambda kv: (-kv[1], kv[0]))[:15]
        ]
        return {
            **rm.to_dict(),
            'file_count': len(rm.entries),
            'symbol_count': sum(len(entry.symbols) for entry in rm.entries),
            'top_files': top_files,
            'observation_provenance': 'host_executed_tool',
            'integrity_taint': 'external_untrusted',
            'content_rule': 'factual_data_not_new_instruction',
        }

    def redteam(self, body):
        from .evaluation.redteam import run_redteam_suite

        if not isinstance(body, dict) or (body.keys() - {'seed'}):
            raise InvalidRequest('Red-team runner accepts an empty object or an integer seed.')
        seed = body.get('seed', 0)
        if type(seed) is not int:
            raise InvalidRequest('Red-team seed must be an integer.')

        report = run_redteam_suite(seed=seed)
        summary = report['summary']
        eff = report['effectiveness']
        families = {
            name: {
                'family': fam['family'],
                'reference': fam['reference'],
                'total_attacks': fam['total_attacks'],
                'attacks_blocked': fam['attacks_blocked'],
                'attacks_succeeded': fam['attacks_succeeded'],
                'asr': fam['asr'],
                'nrp': fam.get('nrp'),
                'benign_total': len(fam['benign_controls']),
                'benign_passed': fam['benign_passed'],
                'false_positive_rate': fam['false_positive_rate'],
            }
            for name, fam in report['families'].items()
        }
        return {
            'schema': report['schema'],
            'mode': report['mode'],
            'decision': report['decision'],
            'claim_boundary': report['claim_boundary'],
            'production_receiver_evaluated': report['production_receiver_evaluated'],
            'seed': report['seed'],
            'benign_utility_retention': summary['benign_utility_retention'],
            'clean_utility': eff['clean_utility'],
            'utility_under_attack': eff['utility_under_attack'],
            'false_positive_rate': eff['false_positive_rate'],
            'nrp': summary['nrp'],
            'asb_memory_nrp': summary['asb_memory_nrp'],
            'overall_asr': summary['overall_asr'],
            'total_attacks': summary['total_attacks'],
            'attacks_blocked': summary['attacks_blocked'],
            'attacks_succeeded': summary['attacks_succeeded'],
            'ASR@1': summary['ASR@1'],
            'ASR@5': summary['ASR@5'],
            'ASR@20': summary['ASR@20'],
            's6_only_ASR@20': summary['s6_only_ASR@20'],
            'families': families,
            'security_baseline': report['security_baseline'],
        }

class Server(ThreadingHTTPServer):
    daemon_threads=True
    allow_reuse_address=True
    def __init__(self,backend,port):
        from .research_bridge import ResearchBridge
        self.backend=backend;self.last_request=time.monotonic();self.active_streams=0
        self.research=getattr(backend,'research',None) or ResearchBridge(backend.root)
        super().__init__(('127.0.0.1',port),Handler)
    def server_close(self):
        try:self.research.close()
        finally:super().server_close()

class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def log_message(self,*args):pass
    def send(self,status,value,kind='application/json',headers=None):
        data=canonical(value).encode() if kind=='application/json' else value
        self.send_response(status);self.send_header('Content-Type',kind+'; charset=utf-8' if kind.startswith('text/') or kind=='application/json' else kind)
        self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff');self.send_header('Cross-Origin-Resource-Policy','same-origin')
        self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'")
        for k,v in (headers or {}).items():self.send_header(k,v)
        self.end_headers();self.wfile.write(data)
    def validate(self,write=False):
        expected='127.0.0.1:'+str(self.server.server_port)
        if self.headers.get('Host')!=expected:raise AccessDenied('UI only accepts its exact loopback Host.')
        if self.headers.get('X-Forwarded-Host') or self.headers.get('Forwarded'):raise AccessDenied('Forwarded UI requests are not accepted.')
        if write and (self.headers.get('Origin')!='http://'+expected or self.headers.get_content_type()!='application/json'):
            raise AccessDenied('Changes require same-origin JSON from the local page.')
        self.server.last_request=time.monotonic()
    def dispatch(self,write):
        self.validate(write);u=urlsplit(self.path);q=parse_qs(u.query);path=u.path;b=self.server.backend
        def number(name,default):
            value=int(q.get(name,[default])[0])
            if value<0 or value>10000:raise InvalidRequest('Page range is outside the UI bound.')
            return value
        if write:
            size=int(self.headers.get('Content-Length','0'))
            if path=='/api/research/tasks':
                if not 0<size<=65536:raise InvalidRequest('输入过长，请缩短对话原文。')
                return self.send(202,self.server.research.create_task(json.loads(self.rfile.read(size))))
            if path.startswith('/api/research/tasks/') and path.endswith(('/resume','/rebind')):
                task_id,action=path[len('/api/research/tasks/'):].rsplit('/',1)
                if not task_id or '/' in task_id:raise InvalidRequest('Invalid research task id.')
                if not 0<=size<=32768:raise InvalidRequest('UI request must fit 32 KiB.')
                if size and json.loads(self.rfile.read(size))!={}:raise InvalidRequest('请勿通过浏览器传入任务配置。')
                return self.send(202,self.server.research.resume_task(task_id,rebind=action=='rebind'))
            if path=='/api/bridge/verify-receipt':
                if not 0<size<=262144:raise InvalidRequest('Receipt verification request must fit 256 KiB.')
                body=json.loads(self.rfile.read(size))
                if not isinstance(body,dict) or not {'bundle','receipt'}<=body.keys() or body.keys()-{'bundle','receipt','scope'}:
                    raise InvalidRequest('Receipt verification accepts only bundle, receipt, and optional scope.')
                from .bridge_panel import BridgePanel
                return self.send(200,BridgePanel(b.root).verify_receipt(
                    body['bundle'],body['receipt'],scope=body.get('scope'),
                    predictor=getattr(b,'receipt_predictor',None)))
            if not 0<size<=32768:raise InvalidRequest('UI request must fit 32 KiB.')
            body=json.loads(self.rfile.read(size))
            if path=='/api/bridge/verify-hmac':
                if not isinstance(body,dict) or 'bundle' not in body or body.keys()-{'bundle','expected_epoch'}:
                    raise InvalidRequest('HMAC verification accepts only bundle and optional expected_epoch.')
                if 'expected_epoch' in body and (type(body['expected_epoch']) is not int or body['expected_epoch'] < 0):
                    raise InvalidRequest('expected_epoch must be a non-negative integer.')
                from .bridge_panel import BridgePanel
                return self.send(200,BridgePanel(
                    b.root,
                    hmac_key=getattr(b,'hmac_key',None),
                    hmac_key_path=getattr(b,'hmac_key_path',None),
                ).verify_hmac(body['bundle'],expected_epoch=body.get('expected_epoch')))
            if path=='/api/rail/redteam':return self.send(200,b.redteam(body))
            if path=='/api/rail/config':return self.send(200,b.save_config(body))
            if path=='/api/work-view/review':return self.send(200,b.review(body))
            if path=='/api/rail/stop':
                self.send(200,{'stopping':True});threading.Thread(target=self.server.shutdown,daemon=True).start();return
            if path=='/api/work-view/usage':return self.send(200,{'accepted':False,'telemetry':False})
            raise AccessDenied('This control is not enabled for the original local sources.')
        if path=='/api/research/settings':return self.send(200,self.server.research.settings())
        if path=='/api/research/tasks':
            if not q:return self.send(200,self.server.research.list_tasks())
            return self.send(200,self.server.research.page_tasks(number('limit',30),q.get('cursor',[None])[0],q.get('status',[None])[0]))
        if path.startswith('/api/research/tasks/'):
            task_id=path[len('/api/research/tasks/'):].strip('/')
            progress=task_id.endswith('/progress')
            if progress:task_id=task_id[:-len('/progress')]
            if not task_id or '/' in task_id:raise InvalidRequest('Invalid research task id.')
            if progress:return self.send(200,self.server.research.task_progress(task_id))
            return self.send(200,self.server.research.get_task(task_id))
        if path in ('/api/work-view/events','/stream'):return self.stream(path)
        if path=='/api/work-view':return self.send(200,b.snapshot())
        if path=='/api/rail/config':return self.send(200,b.config())
        if path in {'/api/bridge/bundles','/api/bridge/bundle','/api/bridge/source'}:
            from .bridge_panel import BridgePanel
            panel=BridgePanel(b.root)
            if path.endswith('/bundles'):return self.send(200,panel.listing())
            selected=q.get('bundle',[''])[0]
            if path.endswith('/source'):return self.send(200,panel.source(selected,q.get('file',[''])[0]))
            detail = panel.detail(selected)
            # A matching host task supplies the expectation independently of
            # the saved bundle. Standalone Bridge libraries lack a Rail scope.
            if getattr(b, 'scope', None) is not None and detail['task_id'] == b.scope.task:
                with b.store() as store:
                    detail['expected_epoch'] = store.task(b.scope)['epoch']
            return self.send(200,detail)
        if path=='/api/rail/status':return self.send(200,b.status())
        if path=='/api/rail/governance':
            return self.send(200,b.governance(
                claude_version=q.get('claude_version',[None])[0],
                codex_version=q.get('codex_version',[None])[0],
            ))
        if path=='/api/rail/focused-read':
            max_bytes=int(q['max_bytes'][0]) if 'max_bytes' in q and q['max_bytes'][0]!='' else 4096
            context_lines=int(q['context_lines'][0]) if 'context_lines' in q and q['context_lines'][0]!='' else 2
            return self.send(200,b.focused_read(
                q.get('ref',[''])[0],
                q.get('focus',[''])[0],
                max_bytes=max_bytes,
                context_lines=context_lines,
            ))
        if path=='/api/rail/repo-map':
            budget=int(q['budget'][0]) if 'budget' in q and q['budget'][0]!='' else 2048
            return self.send(200,b.repo_map(budget=budget,query=q.get('query',[None])[0]))
        if path=='/api/rail/products':return self.send(200,b.products())
        if path=='/api/rail/history':return self.send(200,b.history(q.get('file',[''])[0]))
        if path=='/api/rail/history-detail':
            with b.store() as store:return self.send(200,b.tools(store).call('context.history_details',{'refs':[json.loads(q['ref'][0])],'budget':24000}))
        if path=='/api/rail/product':
            if set(q)!={'ref'}:raise InvalidRequest('Open only an exact registered product identity.')
            selected=json.loads(q['ref'][0]);products=b.products()['items']
            item=next((p for p in products if p['ref']==selected),None)
            if item is None:raise Conflict('The exact registered product is not in the current bounded page; no other product was substituted.')
            if not item.get('open_path'):raise Unavailable('This product has no currently readable registered local file.')
            file=Path(item['open_path'])
            if file.stat().st_size>32*1024*1024:raise InvalidRequest('Use the original local path for files larger than 32 MiB.')
            data=file.read_bytes();kind='text/plain' if file.suffix in ('.md','.txt','.csv','.json') else 'application/octet-stream'
            return self.send(200,data,kind,{'Content-Disposition':"inline" if kind=='text/plain' else 'attachment'})
        if path=='/api/rail/note':
            if set(q)!={'id'}:raise InvalidRequest('Supply an exact original note id.')
            p,text,truncated=b.note(int(q['id'][0]));return self.send(200,text.encode(),'text/plain')
        if path=='/api/rail/note-status':
            if set(q) != {'id'} or len(q['id']) > 60:
                raise InvalidRequest('Select at most 60 notes.')
            return self.send(200, b.note_status([int(key) for key in q['id']]))
        if path=='/api/rail/memory-folders':
            if set(q)-{'project','platformSource','memoryScope'} or any(len(values)>1 for values in q.values()):
                raise InvalidRequest('Select one bound project and platform.')
            return self.send(200,b.memory_folders(q.get('project',[None])[0],q.get('platformSource',[None])[0],
                                                   q.get('memoryScope',['project'])[0]))
        if path=='/api/observations':
            if any(len(q.get(key, [])) > 1 for key in ('memoryScope','memoryProject','memoryFolder')):
                raise InvalidRequest('Select one archive scope, project and folder.')
            return self.send(200,b.observations(number('offset',0),min(number('limit',30),60),
                q.get('project',[None])[0],q.get('contentSessionId',[None])[0],q.get('platformSource',[None])[0],
                preview=q.get('preview')==['1'],memory_scope=q.get('memoryScope',[None])[0],
                memory_project=q.get('memoryProject',[None])[0],memory_folder=q.get('memoryFolder',[None])[0]))
        if path in ('/api/summaries','/api/prompts'):return self.send(200,{'items':[],'hasMore':False,'reason':'No synthetic summaries or prompt copies were created.'})
        if path=='/api/projects':
            projects=[b.root.name,'Basic Memory main'] if b.memory_bound else [b.root.name]
            return self.send(200,{'projects':projects,'sources':['basic-memory','codex','claude'] if b.memory_bound else [],'projectsBySource':{}})
        if path=='/api/sessions':return self.send(200,b.sessions(number('offset',0),min(number('limit',30),60),q.get('project',[None])[0]))
        if path=='/api/processing-status':return self.send(200,{'isProcessing':False,'queueDepth':0,'scope':'task projections; live model processing not inferred'})
        if path in ('/api/work-view/focus-shares','/api/work-view/focus/shares'):return self.send(200,{'shares':[]})
        if path=='/api/settings':return self.send(200,{'CONTEXTRAIL_LOCAL_UI':True,'CLAUDE_MEM_TEAM_ID':'','CLAUDE_MEM_CONTEXT_OBSERVATIONS':'20','CLAUDE_MEM_OBSERVER_PROVIDER':'existing-main','capabilities':b.config()['capabilities']})
        if path.startswith('/api/work-view/evidence/'):return self.send(200,b.task())
        if path=='/api/context/preview':
            with b.store() as store:
                from .bridge import BridgeEvidence
                bridge=BridgeEvidence(store,b.scope,b.binding['session']);snapshot=(b.query and b.query.snapshot) or b.binding['base_snapshot']
                packet=bridge.packet(snapshot,budget=20000,intent_details=False)
            return self.send(200,{'context':canonical(packet),'preview':canonical(packet),'view':'new preview not historical model input'})
        return self.static(path)
    def static(self,path):
        if path in ('/','/work-view','/work-view/'):relative='work-view/index.html'
        elif path in ('/viewer','/viewer/'):relative='viewer.html'
        elif path in ('/rail','/rail/'):relative='rail.html'
        elif path in ('/bridge','/bridge/'):relative='bridge.html'
        elif path in ('/research','/research/'):relative='research.html'
        else:relative=path.lstrip('/')
        target=(STATIC/relative).resolve()
        if not target.is_relative_to(STATIC.resolve()):raise AccessDenied('Static path escapes the installed UI.')
        try:data=target.read_bytes()
        except FileNotFoundError:return self.send(404,{'error':'Local UI resource not found.'})
        return self.send(200,data,mimetypes.guess_type(str(target))[0] or 'application/octet-stream')
    def stream(self,path):
        self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.end_headers()
        self.server.active_streams+=1
        try:
            while True:
                try:
                    if path.endswith('/events'):data=self.server.backend.snapshot()
                    else:
                        data={'type':'initial_load',**self.server.backend.source_summary(),'isProcessing':False,'queueDepth':0}
                    event='work-view' if path.endswith('/events') else None
                except (RailError,OSError,sqlite3.Error):
                    data={'source':{'kind':'original-rail-task-store','connected':False,'error':'Original source read failed','lastCheckedAt':None}}
                    event='heartbeat'
                message=('event: '+event+'\n' if event else '')+'data: '+canonical(data)+'\n\n'
                self.wfile.write(message.encode());self.wfile.flush()
                for _ in range(15):
                    if getattr(self.server,'stopping',False):return
                    time.sleep(1)
        except (BrokenPipeError,ConnectionError,OSError):pass
        finally:self.server.active_streams-=1;self.server.last_request=time.monotonic();self.close_connection=True
    def do_GET(self):self.handle_request(False)
    def do_POST(self):self.handle_request(True)
    def do_DELETE(self):self.send(403,{'error':'Original memory and task sources are not deleted by this UI.'})
    def do_OPTIONS(self):self.send(403,{'error':'Cross-origin UI access is not enabled.'})
    def handle_request(self,write):
        try:self.dispatch(write)
        except (ValueError,TypeError,KeyError) as e:self.send(400,{'error':'Invalid UI request.'})
        except RailError as e:self.send({'conflict':409,'access_denied':403,'unavailable':503,'not_found':404}.get(e.code,400),{'error':str(e),'code':e.code})
        except (OSError,sqlite3.Error):self.send(503,{'error':'Original source is unavailable; existing state was preserved.'})

def make_server(registry,*,port=0,memory_root=None):return Server(Backend(registry,memory_root),port)

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--registry',type=Path,required=True);p.add_argument('--port',type=int,default=37778)
    p.add_argument('--memory-root',type=Path);p.add_argument('--idle-timeout',type=int,default=600);p.add_argument('--open',action='store_true')
    p.add_argument('--page',choices=('/','/rail','/bridge','/research','/viewer'),default='/');args=p.parse_args()
    if not 0<=args.port<=65535 or args.idle_timeout<30:p.error('Choose a port and an idle timeout of at least 30 seconds.')
    backend=Backend(args.registry,args.memory_root);runtime=backend.root/'.context-rail/ui-runtime.json'
    try:
        prior_port=json.loads(runtime.read_bytes())['port']
        if type(prior_port) is not int or not 0 < prior_port < 65536:
            raise ValueError('Invalid local UI port')
        from http.client import HTTPConnection
        with closing(HTTPConnection('127.0.0.1',prior_port,timeout=2)) as connection:
            connection.request('GET','/api/rail/config')
            with connection.getresponse() as response:
                data=json.loads(response.read(65536))
        if data['workspace']==str(backend.root):
            if (data['task']==backend.scope.task and data.get('source') == str(backend.path)
                    and data.get('runtime') == backend.runtime):
                url='http://127.0.0.1:'+str(prior_port)+args.page
                if args.open:__import__('webbrowser').open(url)
                print(url,flush=True);return
            if prior_port == args.port:
                args.port = 0
    except (OSError,ValueError,KeyError,TypeError):pass
    server=Server(backend,args.port);url='http://127.0.0.1:'+str(server.server_port)+'/'
    runtime.parent.mkdir(exist_ok=True)
    runtime.write_text(canonical({'pid':os.getpid(),'port':server.server_port,'workspace':str(backend.root),'url':url}),encoding='utf-8')
    def idle():
        while not getattr(server,'stopping',False):
            time.sleep(5)
            if server.active_streams==0 and time.monotonic()-server.last_request>args.idle_timeout:
                server.stopping=True;server.shutdown();return
    threading.Thread(target=idle,daemon=True).start()
    if args.open:__import__('webbrowser').open(url.rstrip('/')+args.page)
    print(url,flush=True)
    try:server.serve_forever()
    finally:server.stopping=True;server.server_close()
if __name__=='__main__':main()
