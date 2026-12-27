"""New local UI consumer contract over actual HTTP and original task stores."""
import http.client,json,threading,unittest,sqlite3,time
from pathlib import Path
from dataclasses import asdict
from unittest.mock import patch
from contextrail import Store,Lease
from tests import test_claude_mem_compact as compact_fixture

class LocalUI(unittest.TestCase):
    def setUp(self):
        self.f=compact_fixture.CompactAssistance();self.f.setUp();self.addCleanup(self.f.doCleanups);self.f.prepare()
        self.vault=self.f.root/'main';self.vault.mkdir();(self.vault/'lesson.md').write_text('# 已有工程记忆\n\n保留原服务。',encoding='utf-8')
        self.product=self.f.workspace/'report.md';self.product.write_text('真实交付物',encoding='utf-8')
        from contextrail.deliverables import register
        with Store(self.f.database) as store:
            source=store.put(self.f.scope,Lease('owner',0),'ui-real-source',b'Explicit host output',expected_revision=0)
            register(store,self.f.scope,Lease('owner',0),self.f.workspace,{'registration_id':'ui-real-report','source':asdict(source),
                'fields':{'deliverables':[{'kind':'document','path':str(self.product),'title':'真实结果'}]}})
            self.before=store.task(self.f.scope)
        from contextrail.ui_server import make_server
        self.server=make_server(self.f.registry,port=0,memory_root=self.vault)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.addCleanup(self.close)
        self.origin='http://127.0.0.1:'+str(self.server.server_port)
    def close(self):
        self.server.shutdown();self.server.server_close();self.thread.join(3)
    def request(self,path,body=None,origin=None,host=None):
        c=http.client.HTTPConnection('127.0.0.1',self.server.server_port,timeout=8)
        h={'Host':host or '127.0.0.1:'+str(self.server.server_port)}
        if body is not None:h.update({'Content-Type':'application/json','Origin':origin or self.origin})
        c.request('POST' if body is not None else 'GET',path,json.dumps(body).encode() if body is not None else None,h)
        r=c.getresponse();raw=r.read();status=r.status;c.close()
        return status,json.loads(raw) if r.getheader('Content-Type','').startswith('application/json') else raw
    def test_real_task_memory_and_product_projection_do_not_change_task_authority(self):
        status,view=self.request('/api/work-view');self.assertEqual(status,200,view)
        self.assertEqual(view['humanRequests'][0]['original']['text'],self.before['objective'])
        self.assertEqual(view['humanRequests'][0]['workProduct'][0]['title'],'真实结果')
        status,notes=self.request('/api/observations?limit=20');self.assertEqual(status,200,notes)
        self.assertTrue(any('已有工程记忆' in row['title'] for row in notes['items']))
        from urllib.parse import quote
        _,products=self.request('/api/rail/products')
        status,body=self.request('/api/rail/product?ref='+quote(json.dumps(products['items'][0]['ref'])));self.assertEqual(status,200,body)
        self.assertEqual(body.decode(),'真实交付物')
        with Store(self.f.database) as s:self.assertEqual(s.task(self.f.scope),self.before)
    def test_archive_metadata_does_not_block_or_poison_other_views(self):
        from contextrail.query_sources import SourceFailure
        audit = {'records': [{'path': 'lesson.md', 'state': 'superseded', 'usable_as_current': False}]}
        backend = self.server.backend
        calls = []

        def lookup(name, args, kwargs, deadline):
            calls.append(name)
            if deadline - time.monotonic() < 6 or len(calls) == 1:
                raise SourceFailure('deadline_exceeded')
            return audit

        with patch('contextrail.query_sources.ExistingMemory.invoke', side_effect=lookup):
            _, page = self.request('/api/observations?preview=1')
            note = page['items'][0]
            self.assertIn('保留原服务。', note['narrative'])
            self.assertFalse(note['usable_as_current'])
            self.assertEqual(calls, [], 'Reading the archive must not wait for a full catalog audit')
            url = '/api/rail/note-status?id=' + str(note['id'])
            self.assertEqual(self.request(url)[0], 503)
            self.assertEqual(backend.source_summary()['source_errors'], [])
            self.assertEqual(self.request('/api/observations?platformSource=codex')[1]['source_errors'], [])
            status, info = self.request(url)
            self.assertEqual(status, 200)
            self.assertEqual(info[str(note['id'])]['state'], 'superseded')
            self.assertFalse(info[str(note['id'])]['usable_as_current'])
            self.assertEqual(self.request(url)[1], info)
            self.assertEqual(calls, ['governance', 'governance'])

    def test_archive_groups_by_applicability_before_pagination_without_promoting_history(self):
        import os
        notes = {
            'engineering/security/a2abreak/solutions/method.md': '---\nscope: global\n---\n# 跨项目参考',
            'unmarked.md': '# 通用约定\n\nscope: global',
            'preferences/verified.md': '---\nscope: project:old\n---\n# 已核定为通用',
            'projects/news/decision.md': '# 新闻项目选择',
            'engineering/security/a2abreak/local.md': '# 项目特例',
            'misc/local.md': '---\ncwd: "D:/Mori Desk"\n---\n# 本地桌面约定',
        }
        for index, (name, text) in enumerate(notes.items()):
            path = self.vault/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
            stamp = time.time() + index + 1
            os.utime(path, (stamp, stamp))
        audit = {'records': [
            {'path': 'preferences/verified.md', 'scope': 'global', 'state': 'accepted', 'usable_as_current': True},
            {'path': 'engineering/security/a2abreak/local.md', 'scope': 'project:client', 'state': 'candidate'},
            {'path': 'engineering/security/a2abreak/solutions/method.md', 'scope': 'global', 'state': 'history'},
        ]}
        with patch('contextrail.query_sources.ExistingMemory.invoke', return_value=audit) as lookup:
            url = '/api/observations?preview=1&platformSource=basic-memory'
            _, preview = self.request(url)
            self.assertEqual(lookup.call_count, 0)
            view = {row['title']: row for row in preview['items']}
            self.assertEqual(view['跨项目参考'].get('memory_scope'), 'global')
            self.assertEqual(view['本地桌面约定']['scope_label'], 'Mori Desk')
            _, first = self.request(url+'&memoryScope=global&limit=1')
            self.assertEqual([n['title'] for n in first['items']], ['已核定为通用'])
            self.assertTrue(first['hasMore'])
            _, last = self.request(url+'&memoryScope=global&limit=1&offset=1')
            self.assertFalse(last['hasMore'])
            self.assertEqual([n['title'] for n in last['items']], ['跨项目参考'])
            self.assertFalse(last['items'][0]['usable_as_current'])
            _, project = self.request(url+'&memoryScope=project')
            self.assertEqual([(n['title'], n['scope_label']) for n in project['items']], [
                ('本地桌面约定', 'Mori Desk'), ('项目特例', 'client'), ('新闻项目选择', 'news')])
            _, unknown = self.request(url+'&memoryScope=unknown')
            self.assertEqual({n['title'] for n in unknown['items']}, {'通用约定', '已有工程记忆'})
            params = '&'.join('id='+str(n['id']) for n in preview['items'])
            _, enriched = self.request('/api/rail/note-status?'+params)
            for group, rows in (('global', first['items'] + last['items']), ('project', project['items']), ('unknown', unknown['items'])):
                for row in rows:
                    status = enriched[str(row['id'])]
                    self.assertEqual((row['memory_scope'], status['memory_scope']), (group, group))
                    self.assertEqual(status['scope_label'], row['scope_label'])
            self.assertEqual(lookup.call_count, 1)
            self.assertEqual(self.request(url+'&memoryScope=unrecognized')[0], 400)
            self.assertEqual(self.request(url+'&memoryScope=global&memoryScope=project')[0], 400)

    def test_scoped_archive_finds_older_lessons_even_after_many_recent_project_records(self):
        (self.vault/'lesson.md').write_text('# 通用经验', encoding='utf-8')
        audit = {'records': [{'path': 'lesson.md', 'scope': 'global'}]}
        for i in range(301):
            path = self.vault/f'project-{i}.md'
            path.write_text('# 项目记录', encoding='utf-8')
            audit['records'].append({'path': path.name, 'scope': 'project:design'})
        with patch('contextrail.query_sources.ExistingMemory.invoke', return_value=audit):
            _, page = self.request('/api/observations?preview=1&memoryScope=global&limit=1')
            self.assertEqual([n['title'] for n in page['items']], ['通用经验'])
            self.assertFalse(page['hasMore'])

    def test_scoped_archive_falls_back_to_bounded_metadata_when_audit_unavailable(self):
        from contextrail.query_sources import SourceFailure
        (self.vault/'shared.md').write_text('---\nscope: global\n---\n# 通用参考', encoding='utf-8')
        (self.vault/'specific.md').write_text("---\nproject_scope: 'project:editor'\nscope: global\n---\n# 编辑器约定", encoding='utf-8')
        with patch('contextrail.query_sources.ExistingMemory.invoke', side_effect=SourceFailure('unavailable')):
            url = '/api/observations?preview=1&memoryScope='
            status, shared = self.request(url+'global')
            self.assertEqual(status, 200)
            self.assertEqual([n['title'] for n in shared['items']], ['通用参考'])
            self.assertFalse(shared['items'][0]['usable_as_current'])
            self.assertTrue(shared['source_errors'])
            _, projects = self.request(url+'project')
            self.assertEqual([n['scope_label'] for n in projects['items']], ['editor'])

    def test_projects_and_folders_are_scoped_before_paging_and_match_card_status(self):
        from urllib.parse import urlencode
        notes = {
            'projects/atlas/docs/指南.md': '# 指南',
            'projects/atlas/docs/入门.md': '# 入门',
            'projects/atlas/release/回滚.md': '# 回滚',
            'projects/web/docs/指南.md': '# 前台指南',
            'common/method.md': '---\nscope: global\n---\n# 通用指南',
            'pending/draft.md': '# 归属待核实',
        }
        for name, text in notes.items():
            path = self.vault/name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding='utf-8')
        with patch('contextrail.query_sources.ExistingMemory.invoke', return_value={'records': []}):
            status, catalog = self.request('/api/rail/memory-folders?platformSource=basic-memory')
            self.assertEqual(status, 200)
            self.assertEqual([(p['label'], p['count']) for p in catalog['projects']], [('atlas', 3), ('web', 1)])
            atlas, web = catalog['projects']
            docs, release = atlas['folders']
            self.assertEqual([(f['label'], f['count']) for f in atlas['folders']],
                             [('projects/atlas/docs', 2), ('projects/atlas/release', 1)])
            params = dict(memoryScope='project', memoryProject=atlas['id'], memoryFolder=docs['id'], preview=1)
            def page(**options):
                return self.request('/api/observations?' + urlencode({**params, **options}))[1]
            first, second = page(limit=1), page(limit=1, offset=1)
            self.assertTrue(first['hasMore'])
            self.assertFalse(second['hasMore'])
            self.assertEqual({r['title'] for r in first['items']+second['items']}, {'指南', '入门'})
            self.assertEqual([r['title'] for r in page(memoryFolder=release['id'])['items']], ['回滚'])
            self.assertEqual(len(page(memoryFolder='')['items']), 3)
            self.assertEqual(page(memoryProject=web['id'])['items'], [])
            self.assertEqual(page(project=self.f.workspace.name)['items'], [])
            card = first['items'][0]
            _, details = self.request('/api/rail/note-status?id='+str(card['id']))
            for item in (card, details[str(card['id'])]):
                self.assertEqual((item['memory_project'], item['memory_folder']), (atlas['id'], docs['id']))
                self.assertEqual(item['folder_label'], docs['label'])
            self.assertEqual(self.request('/api/observations?memoryFolder=other')[0], 400)
            self.assertEqual(self.request('/api/observations?memoryScope=global&memoryProject=x')[0], 400)
            self.assertEqual(self.request('/api/observations?memoryScope=project&memoryProject=x&memoryProject=y')[0], 400)

    def test_project_roots_use_bound_aliases_and_isolate_same_basename_workspaces(self):
        with sqlite3.connect(self.f.home/'state.sqlite') as db:
            db.execute('CREATE TABLE admission_scope_aliases(alias TEXT, identity TEXT)')
            db.execute('INSERT INTO admission_scope_aliases VALUES(?,?)', ('D:/dev/Atlas','project:atlas'))
        for title, value in [('供应商', 'D:/client/Studio'), ('内部', 'D:/team/Studio'),
                             ('核心', 'd:/DEV/atlas/src/billing'), ('工具', 'project:atlas')]:
            (self.vault/(title+'.md')).write_text(f'---\ncwd: {value}\n---\n# {title}', encoding='utf-8')
        with patch('contextrail.query_sources.ExistingMemory.invoke', return_value={'records': []}):
            _, response = self.request('/api/observations?memoryScope=project&preview=1')
            by_title = {row['title']: row for row in response['items']}
            self.assertEqual(by_title['核心']['scope_label'], 'atlas')
            self.assertEqual(by_title['核心']['memory_project'], by_title['工具']['memory_project'])
            self.assertNotEqual(by_title['供应商']['memory_project'], by_title['内部']['memory_project'])
            _, catalog = self.request('/api/rail/memory-folders')
            self.assertEqual(len({p['label'] for p in catalog['projects']}), 3)
            key = by_title['供应商']['memory_project']
            _, page = self.request('/api/observations?memoryScope=project&memoryProject='+key)
            self.assertEqual([row['title'] for row in page['items']], ['供应商'])

    def test_project_folder_page_can_reach_records_older_than_300_in_same_folder(self):
        folder = self.vault/'projects'/'landing'/'copy'
        folder.mkdir(parents=True)
        for index in range(302):
            (folder/f'note-{index}.md').write_text('# 页面 '+str(index), encoding='utf-8')
        with patch('contextrail.query_sources.ExistingMemory.invoke', return_value={'records': []}):
            _, page = self.request('/api/observations?memoryScope=project&preview=1&limit=5&offset=300')
            self.assertEqual(len(page['items']), 2)
            self.assertFalse(page['hasMore'])
            one = page['items'][0]
            url = '/api/observations?memoryScope=project&preview=1&limit=5&offset=300'
            _, selected = self.request(url+'&memoryProject='+one['memory_project']+'&memoryFolder='+one['memory_folder'])
            self.assertEqual([r['id'] for r in selected['items']], [r['id'] for r in page['items']])

    def test_project_close_and_reopen_update_the_archive_without_hiding_another_workspace(self):
        for name,root in [('closed','D:/same'),('active','E:/same'),('missing','F:/same')]:
            (self.vault/(name+'.md')).write_text('---\ncwd: '+root+'\n---\n# 同名工程',encoding='utf8')
        db=sqlite3.connect(self.f.home/'state.sqlite')
        self.addCleanup(db.close)
        with db:
            db.execute('CREATE TABLE IF NOT EXISTS project_lifecycle_registry(project_id TEXT PRIMARY KEY,state TEXT)')
            db.executemany('INSERT INTO project_lifecycle_registry VALUES(?,?)',
                           [('d:/same','retired'),('e:/same','active'),('f:/same','retired_candidate')])
        with patch('contextrail.query_sources.ExistingMemory.invoke',return_value={'records':[]}):
            url='/api/observations?preview=1&platformSource=basic-memory&memoryScope='
            def names(scope):
                code,page=self.request(url+scope)
                self.assertEqual(code,200)
                return {r['note_path'] for r in page['items']}
            self.assertEqual(names('archived'),{'closed.md'})
            self.assertEqual(names('project'),{'active.md','missing.md'})
            with db:
                db.execute("UPDATE project_lifecycle_registry SET state='active' WHERE project_id='d:/same'")
            self.assertEqual(names('archived'),set())
            self.assertIn('closed.md',names('project'))

    def test_combined_methods_are_one_card_and_revert_when_any_source_changes(self):
        rows={}
        for name in ('a.md','b.md','c.md'):
            f=self.vault/name
            f.write_text('# 原文 '+name,encoding='utf8')
            rows[name]=dict(memory_scope='global',display_content='原有摘要 '+name,
                            size=f.stat().st_size,mtime_ns=f.stat().st_mtime_ns)
        rows['a.md'].update(merge_sources=['b.md','c.md'],merged_display='导出课件时，同时核对页码与备注。')
        for key in ('b.md','c.md'):
            rows[key]['merged_into']='a.md'
        (self.f.home/'archive-classification.json').write_text(json.dumps(dict(version=1,vault=str(self.vault),
                                                                                entries=rows)),encoding='utf8')
        with patch('contextrail.query_sources.ExistingMemory.invoke',return_value={'records':[]}):
            def page(scope):
                return self.request('/api/observations?preview=1&platformSource=basic-memory&memoryScope='+scope)[1]['items']
            self.assertEqual([r['note_path'] for r in page('global')],['a.md'])
            main,=page('global')
            self.assertEqual((main['merged_count'],main['narrative']),(3,'导出课件时，同时核对页码与备注。'))
            self.assertEqual({r['note_path'] for r in page('archived')},{'b.md','c.md'})
            for row in page('archived'):
                self.assertEqual(row['archive_kind'],'merged')
                self.assertEqual(row['narrative'],'原有摘要 '+row['note_path'])
                self.assertFalse(row['usable_as_current'])
                self.assertEqual(self.request('/api/rail/note-status?id='+str(row['id']))[1][str(row['id'])]['archive_kind'],'merged')
            folder,=self.request('/api/rail/memory-folders?memoryScope=archived')[1]['projects']
            self.assertEqual((folder['label'],folder['count']),('跨项目 · 合并来源',2))
            (self.vault/'c.md').write_text('# 仅在某个项目适用的新版',encoding='utf8')
            self.assertFalse(page('archived'))
            self.assertEqual({r['narrative'] for r in page('global')},{'原有摘要 a.md','原有摘要 b.md'})

    def test_archived_stage_and_snapshot_have_own_folders_and_no_authority(self):
        entries={}
        for i,kind in enumerate(('stage','snapshot','project','stage','stage')):
            f=self.vault/('part'+str(i))/'result.md'
            f.parent.mkdir()
            f.write_text('---\nscope: project:art\n---\n# 记录',encoding='utf8')
            entries[f.relative_to(self.vault).as_posix()]=dict(memory_scope='project',project_key='project:art',
                scope_label='艺术',mtime_ns=f.stat().st_mtime_ns,size=f.stat().st_size+int(i==4),
                archived=True if i!=3 else 'true',archive_kind=kind)
        (self.f.home/'archive-classification.json').write_text(json.dumps(dict(version=1,vault=str(self.vault),
                                                                                entries=entries)),encoding='utf8')
        with patch('contextrail.query_sources.ExistingMemory.invoke',return_value={'records':[]}):
            url='/api/rail/memory-folders?platformSource=basic-memory'
            code,folders=self.request(url+'&memoryScope=archived')
            self.assertEqual(code,200)
            group,=folders['projects']
            self.assertEqual((group['count'],len(group['folders'])),(3,3))
            self.assertEqual(sum(p['count'] for p in self.request(url)[1]['projects']),2)
            selected=group['folders'][0]
            code,page=self.request('/api/observations?preview=1&memoryScope=archived&memoryProject='+group['id']+
                                   '&memoryFolder='+selected['id'])
            self.assertEqual(code,200)
            row,=page['items']
            self.assertEqual((row['archive_kind'],row['folder_label']),('stage','part0'))
            check=self.request('/api/rail/note-status?id='+str(row['id']))[1][str(row['id'])]
            self.assertEqual(check['memory_scope'],'archived')
            self.assertFalse(check['usable_as_current'])
            self.assertEqual(self.request(url+'&memoryScope=unknown')[0],400)

    def test_archive_classification_is_local_to_one_vault_and_revision_only(self):
        import os
        path = self.vault/'lesson.md'
        other = self.vault/'plain.md'
        other.write_text('# 已归类通用资料', encoding='utf-8')
        manifest = self.f.home/'archive-classification.json'
        def entry(file, scope):
            stat = file.stat()
            return dict(mtime_ns=stat.st_mtime_ns, size=stat.st_size, memory_scope=scope,
                        project_key='project:atlas' if scope=='project' else '',
                        scope_label='Atlas 工程' if scope=='project' else '')
        data = dict(version=1, vault=str(self.vault),
                    entries={path.name: entry(path, 'project'), other.name: entry(other, 'global')})
        manifest.write_text(json.dumps(data), encoding='utf-8')
        audit = {'records': [{'path': 'lesson.md', 'scope': 'unknown', 'state': 'candidate', 'usable_as_current': False}]}
        with patch('contextrail.query_sources.ExistingMemory.invoke', return_value=audit):
            url = '/api/observations?preview=1&platformSource=basic-memory'
            _, page = self.request(url)
            preview = {r['note_path']: r['memory_scope'] for r in page['items']}
            self.assertEqual(preview, {'lesson.md':'project', 'plain.md':'global'})
            _, scoped = self.request(url+'&memoryScope=project')
            shown, = scoped['items']
            self.assertEqual((shown['scope_label'], shown['knowledge_scope']), ('Atlas 工程', 'unknown'))
            _, states = self.request('/api/rail/note-status?id='+str(shown['id']))
            detail = states[str(shown['id'])]
            self.assertEqual(detail['memory_project'], shown['memory_project'])
            self.assertFalse(detail['usable_as_current'])
            self.assertEqual(detail['state'], 'candidate')
            # Both size and time must match, even when the other is unchanged.
            path.write_text('# 已有更新，旧清单不再适用。', encoding='utf-8')
            ns = data['entries'][path.name]['mtime_ns']
            os.utime(path, ns=(ns, ns))
            ns = data['entries'][other.name]['mtime_ns']+1_000_000_000
            os.utime(other, ns=(ns, ns))
            self.assertEqual(len(self.request(url+'&memoryScope=unknown')[1]['items']), 2)
            data.update(vault=str(self.f.workspace), entries={path.name:entry(path,'project')})
            manifest.write_text(json.dumps(data), encoding='utf-8')
            self.assertEqual(self.request(url+'&memoryScope=project')[1]['items'], [])
            data['vault'] = str(self.vault)
            manifest.write_text(json.dumps(data), encoding='utf-8')
            self.assertEqual(len(self.request(url+'&memoryScope=project')[1]['items']), 1)

    def test_archive_preview_of_new_notes_excludes_frontmatter_before_truncation(self):
        clean = '# 选型规则\n\n只在临时目录使用镜像。'
        notes = {
            'bom.md': '\ufeff---\ntitle: 选型规则\nmemory_payload: |\n  旧方案甲\n  ---\n  旧方案乙\n'
                      'source_event: opaque-id\nscope: global\n---\n'+clean,
            'plain.md': '\ufeff'+clean,
            'large.md': '---\ntitle: 选型规则\nmemory_payload: '+('对话证据'*3000)+'\n...\n'+clean,
            'unclosed.md': '---\ntitle: 标头未写完\nsource_event: sensitive',
            'truncated.md': '---\ntitle: 超长标头\nmemory_payload: '+('对话证据'*15000)+'\n---\n'+clean,
            'divider.md': '---\n正文里的水平线。\n---\n保留这一段。',
        }
        for name, content in notes.items():
            (self.vault/name).write_text(content, encoding='utf-8')
        url = '/api/observations?platformSource=basic-memory'
        with patch('contextrail.query_sources.ExistingMemory.invoke', return_value={'records':[]}):
            _, page = self.request(url+'&preview=1')
            rows = {row['note_path']:row for row in page['items']}
            self.assertEqual(rows['bom.md']['narrative'].splitlines(), clean.splitlines())
            for field in ('memory_payload', 'source_event', '旧方案', 'opaque-id', 'sensitive', '对话证据'):
                self.assertNotIn(field, json.dumps(rows, ensure_ascii=False))
            for name in ('bom.md', 'plain.md', 'large.md'):
                self.assertEqual(rows[name]['title'], '选型规则')
                self.assertEqual(rows[name]['narrative'].splitlines(), clean.splitlines())
            self.assertEqual(rows['bom.md']['memory_scope'], 'global')
            for name in ('unclosed.md', 'truncated.md'):
                self.assertIn('打开原文', rows[name]['narrative'])
            self.assertEqual(rows['divider.md']['narrative'].splitlines(), notes['divider.md'].splitlines())
            _, full = self.request(url)
            old = next(row for row in full['items'] if row['note_path']=='bom.md')
            self.assertEqual(old['narrative'].splitlines(), notes['bom.md'].splitlines())
            _, raw = self.request('/api/rail/note?id='+str(old['id']))
            self.assertEqual(raw.decode().splitlines(), notes['bom.md'].splitlines())

    def test_archive_conclusion_keeps_audit_and_original_separate(self):
        path = self.vault/'lesson.md'
        raw = '# 数据源选择\n\n最初选择镜像，后来更正。\n\n- [source] 在会议上明确了主数据源。'
        path.write_text(raw, encoding='utf-8')
        stat = path.stat()
        conclusion = '处理日结报表时，优先使用主数据源。'
        item = dict(mtime_ns=stat.st_mtime_ns, size=stat.st_size, memory_scope='project',
                    project_key='project:atlas', scope_label='Atlas', display_content=conclusion)
        data = dict(version=1, vault=str(self.vault), entries={path.name:item})
        (self.f.home/'archive-classification.json').write_text(json.dumps(data), encoding='utf-8')
        audit = {'records':[dict(path=path.name, scope='unknown', state='candidate', usable_as_current=False)]}
        with patch('contextrail.query_sources.ExistingMemory.invoke', return_value=audit):
            for suffix in ('&preview=1', '&memoryScope=project&preview=1', ''):
                status, page = self.request('/api/observations?platformSource=basic-memory'+suffix)
                self.assertEqual(status, 200)
                row, = page['items']
                self.assertEqual(row['narrative'], conclusion)
                self.assertNotIn('镜像', json.dumps(row, ensure_ascii=False))
                self.assertNotIn('会议', json.dumps(row, ensure_ascii=False))
                self.assertEqual((row['title'], row['scope_label']), ('数据源选择', 'Atlas'))
                self.assertFalse(row['usable_as_current'])
            self.assertEqual((row['knowledge_scope'], row['knowledge_state']), ('unknown', 'candidate'))
            status, original = self.request('/api/rail/note?id='+str(row['id']))
            self.assertEqual(status, 200)
            self.assertEqual(original.decode().splitlines(), raw.splitlines())

    def test_invalid_conclusion_never_supplies_stale_or_unreviewed_body(self):
        path = self.vault/'lesson.md'
        stat = path.stat()
        item = dict(mtime_ns=stat.st_mtime_ns, size=stat.st_size, memory_scope='global',
                    display_content='旧的结论。')
        manifest = self.f.home/'archive-classification.json'
        url = '/api/observations?platformSource=basic-memory&preview=1'
        def publish(**change):
            data = dict(version=1, vault=str(self.vault), entries={path.name:{**item, **change}})
            manifest.write_text(json.dumps(data), encoding='utf-8')
            status, page = self.request(url)
            self.assertEqual(status, 200)
            row, = page['items']
            return row
        for change in [dict(size=stat.st_size+1), dict(mtime_ns=stat.st_mtime_ns+1),
                       dict(display_content=['无效']), dict(display_content='  '),
                       dict(display_content='\ud800')]:
            with self.subTest(change=change):
                shown = publish(**change)
                self.assertEqual(shown['title'], '已有工程记忆')
                self.assertNotIn('保留原服务', shown['narrative'])
                self.assertNotIn('旧的结论', shown['narrative'])
                self.assertIn('打开原文', shown['narrative'])
                self.assertIn('保留原服务', self.request('/api/rail/note?id='+str(shown['id']))[1].decode())
        self.assertEqual(publish(display_content='新结论。')['narrative'], '新结论。')
        manifest.write_text('{"version":1,"entries":', encoding='utf-8')
        self.assertIn('打开原文', self.request(url)[1]['items'][0]['narrative'])
        self.assertEqual(publish(display_content='恢复后的结论。')['narrative'], '恢复后的结论。')
        item.pop('display_content')
        self.assertIn('保留原服务', publish()['narrative'])
        item['display_content'] = '旧的结论。'
        other = dict(version=1, vault=str(self.f.workspace), entries={path.name:item})
        manifest.write_text(json.dumps(other), encoding='utf-8')
        self.assertNotIn('旧的结论', self.request(url)[1]['items'][0]['narrative'])

    def test_removing_one_old_record_does_not_hide_other_folders_during_cache_window(self):
        old = self.vault/'old.md'
        old.write_text('# 单次验收', encoding='utf-8')
        audit = {'records':[{'path':'old.md','scope':'project:retired'},
                            {'path':'lesson.md','scope':'project:kept'}]}
        with patch('contextrail.query_sources.ExistingMemory.invoke', return_value=audit):
            url = '/api/rail/memory-folders?platformSource=basic-memory'
            self.assertEqual(len(self.request(url)[1]['projects']), 2)
            old.unlink()
            self.assertEqual([row['label'] for row in self.request(url)[1]['projects']], ['kept'])
            page = self.request('/api/observations?memoryScope=project&preview=1')[1]
            self.assertEqual([r['title'] for r in page['items']], ['已有工程记忆'])

    def test_completed_filters_are_not_waiting_jobs(self):
        with sqlite3.connect(self.f.home/'state.sqlite') as db:
            db.executescript("""
                CREATE TABLE jobs(id INTEGER, payload TEXT, state TEXT);
                CREATE TABLE job_control(job_id INTEGER,reason TEXT,next_retry REAL,stage TEXT,updated REAL);
                CREATE TABLE meta(key TEXT,value TEXT);
                CREATE TABLE source_event_conflicts(id INTEGER,event_id TEXT,reason TEXT,changed_fields TEXT,first_seen REAL,incoming TEXT);
            """)
            for i, state in enumerate(['filtered', 'skipped', 'saved', 'retry', 'retry']):
                db.execute('INSERT INTO jobs VALUES(?,?,?)', (i,json.dumps({'cwd':str(self.f.workspace)}),state))
                db.execute('INSERT INTO job_control VALUES(?,?,?,?,?)', (i,'quota_guard' if state=='retry' else None,1,'waiting',1))
        _, view = self.request('/api/rail/status')
        self.assertEqual(view['learning']['pending_jobs'], 2)
        self.assertEqual([(d['code'],d.get('jobs')) for d in view['diagnostics']], [('quota_deferred',2)])
        with sqlite3.connect(self.f.home/'state.sqlite') as db:
            db.execute("UPDATE jobs SET state='filtered' WHERE state='retry'")
        _, view = self.request('/api/rail/status')
        self.assertEqual(view['learning']['pending_jobs'], 0)
        self.assertEqual(view['diagnostics'], [])

    def test_checked_version_persists_and_new_task_version_reopens_review(self):
        _,v=self.request('/api/work-view');r=v['humanRequests'][0]
        status,v=self.request('/api/work-view/review',{'requestId':r['id'],'expectedFingerprint':r['contentFingerprint'],'checked':True})
        self.assertEqual(status,200,v);self.assertIn('humanRequests',v,'Upstream review reader consumes a snapshot directly');self.assertTrue(v['humanRequests'][0]['review']['checked'])
        _,v=self.request('/api/work-view');self.assertTrue(v['humanRequests'][0]['review']['checked'])
        with Store(self.f.database) as s:s.put(self.f.scope,Lease('owner',0),'new-user-evidence',b'New correction',expected_revision=0)
        status,_=self.request('/api/work-view/review',{'requestId':r['id'],'expectedFingerprint':r['contentFingerprint'],'checked':True})
        self.assertEqual(status,409)
        _,v=self.request('/api/work-view');self.assertFalse(v['humanRequests'][0]['review']['checked'])
    def test_project_toggle_is_version_guarded_and_other_config_is_preserved(self):
        before=json.loads(self.f.registry.read_bytes());_,cfg=self.request('/api/rail/config')
        status,saved=self.request('/api/rail/config',{'client':'codex','enabled':False,'expectedRevision':cfg['revision']})
        self.assertEqual(status,200,saved)
        after=json.loads(self.f.registry.read_bytes());self.assertFalse(after['bindings'][0]['enabled'])
        self.assertEqual(after['bindings'][1],before['bindings'][1]);self.assertEqual(after['memory'],before['memory'])
        self.assertEqual(self.request('/api/rail/config',{'client':'codex','enabled':True,'expectedRevision':cfg['revision']})[0],409)

    def test_open_product_keeps_its_exact_registration_when_list_order_changes(self):
        from urllib.parse import quote
        _,products=self.request('/api/rail/products');ref=products['items'][0]['ref']
        other=self.f.workspace/'other.md';other.write_text('另一份交付物',encoding='utf-8')
        from contextrail.deliverables import register
        with Store(self.f.database) as store:
            source=store.put(self.f.scope,Lease('owner',0),'ui-other-source',b'Another explicit result',expected_revision=0)
            register(store,self.f.scope,Lease('owner',0),self.f.workspace,{'registration_id':'ui-other-report','source':asdict(source),'fields':{'deliverables':[{'kind':'document','path':str(other),'title':'另一份结果'}]}})
        status,body=self.request('/api/rail/product?ref='+quote(json.dumps(ref)))
        self.assertEqual(status,200,body)
        self.assertEqual(body.decode(),'真实交付物')
    def test_foreign_origin_host_and_unregistered_path_are_rejected(self):
        _,cfg=self.request('/api/rail/config')
        self.assertEqual(self.request('/api/rail/config',{'client':'codex','enabled':False,'expectedRevision':cfg['revision']},origin='https://foreign.example')[0],403)
        self.assertEqual(self.request('/api/work-view',host='foreign.example')[0],403)
        self.assertEqual(self.request('/api/rail/product?path=C:/private.txt')[0],400)
        self.assertEqual(self.request('/api/rail/config',{'client':'codex','enabled':False,'expectedRevision':cfg['revision'],'model':'unrequested'})[0],400)

    def test_original_native_evidence_is_projected_without_rewriting_it(self):
        from contextrail.source_events import workspace_key
        meta={'observed_at':time.time(),'event_type':'assistant.final'}
        with sqlite3.connect(self.f.home/'state.sqlite') as db:
            db.execute('CREATE TABLE source_events(id TEXT PRIMARY KEY,content TEXT)')
            db.execute('INSERT INTO source_events VALUES(?,?)',('event-ui-1',json.dumps({'final':{'text':'原生已记录结果'}})))
            db.execute('INSERT INTO normalized_events(event_id,workspace,client,native_session,role,event_type,metadata) VALUES(?,?,?,?,?,?,?)',('event-ui-1',workspace_key(self.f.workspace),'codex','codex-native','assistant','assistant.final',json.dumps(meta)))
            db.execute('INSERT INTO source_events VALUES(?,?)',('event-ui-2',json.dumps({'final':{'text':'原生已记录结果'}})))
            db.execute('INSERT INTO normalized_events(event_id,workspace,client,native_session,role,event_type,metadata) VALUES(?,?,?,?,?,?,?)',('event-ui-2',workspace_key(self.f.workspace),'codex','codex-native','assistant','assistant.final',json.dumps(meta)))
        status,data=self.request('/api/observations?platformSource=codex&contentSessionId=codex-native')
        self.assertEqual(status,200,data)
        self.assertEqual(data['items'][0]['narrative'],'原生已记录结果')
        self.assertEqual(data['items'][0]['platform_source'],'codex')
        scoped = '/api/observations?preview=1&platformSource=codex&memoryScope='
        self.assertEqual(self.request(scoped+'global')[1]['items'], [])
        self.assertEqual(self.request(scoped+'unknown')[1]['items'], [])
        self.assertEqual([(n['memory_scope'], n['scope_label']) for n in self.request(scoped+'project')[1]['items']],
                         [('project', self.f.workspace.name)] * 2)
        status, folders = self.request('/api/rail/memory-folders?platformSource=codex')
        self.assertEqual(status, 200)
        project, = folders['projects']
        self.assertEqual((project['label'], project['count']), (self.f.workspace.name, 2))
        folder, = project['folders']
        self.assertEqual(folder['count'], 2)
        selected = scoped+'project&memoryProject='+project['id']+'&memoryFolder='+folder['id']
        self.assertEqual([r['narrative'] for r in self.request(selected)[1]['items']], ['原生已记录结果'] * 2)
        self.assertEqual(self.request(scoped+'project&memoryProject=unrelated')[1]['items'], [])
        self.assertEqual(self.request('/api/rail/memory-folders?platformSource=claude')[1]['projects'], [])
        from urllib.parse import quote
        _,catalog=self.request('/api/sessions?project='+quote(self.f.workspace.name))
        selected=next(row for row in catalog['sessions'] if row['content_session_id']=='codex-native')
        self.assertEqual(selected['item_count'],2,'Catalog counts must come from original captured events')
        self.assertTrue(all(row['project']==self.f.workspace.name for row in catalog['sessions']))
        with sqlite3.connect(self.f.home/'state.sqlite') as db:
            db.execute('UPDATE source_events SET content=? WHERE id=?',(json.dumps({'final':{'text':'X'*350000}}),'event-ui-2'))
        status,data=self.request('/api/observations?platformSource=codex&contentSessionId=codex-native')
        self.assertEqual(status,200,data)
        self.assertIn('界面正文上限',data['items'][0]['narrative'])
        self.assertEqual(data['items'][1]['narrative'],'原生已记录结果')

    def test_timeline_focuses_on_replies_and_session_preserves_tools(self):
        from contextrail.source_events import workspace_key
        with sqlite3.connect(self.f.home/'state.sqlite') as db:
            db.execute('CREATE TABLE source_events(id TEXT PRIMARY KEY,content TEXT)')
            for event in ['assistant.final','tool.call','tool.result']:
                db.execute('INSERT INTO source_events VALUES(?,?)',(event,json.dumps({'final':{'text':event}})))
                db.execute('INSERT INTO normalized_events(event_id,workspace,client,native_session,role,event_type,metadata) VALUES(?,?,?,?,?,?,?)',
                           (event,workspace_key(self.f.workspace),'codex','codex-native','assistant',event,json.dumps({'event_type':event,'observed_at':time.time()})))
        url = '/api/observations?preview=1&platformSource=codex'
        self.assertEqual([r['narrative'] for r in self.request(url)[1]['items']], ['assistant.final'])
        self.assertEqual(len(self.request(url+'&contentSessionId=codex-native')[1]['items']), 3)

if __name__=='__main__':unittest.main()
