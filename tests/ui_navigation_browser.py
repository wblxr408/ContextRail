"""Run with python -m unittest tests.ui_navigation_browser (Playwright Chromium and Pillow)."""
import base64
import io
import json
import os
import threading
import unittest

from PIL import Image
from playwright.sync_api import sync_playwright

from contextrail.ui_server import make_server
from tests import test_claude_mem_compact as fixture


# Record the visible filled rectangle, including transforms, from the first
# frame. This also works with the former individual link backgrounds.
SAMPLE = """
window.samples = [];
function sample(t) {
  const nav = document.querySelector('context-rail-shell')?.shadowRoot?.querySelector('nav');
  if (nav && nav.offsetHeight) {
    const pills = Array.from(nav.children).filter(node => {
      const style = getComputedStyle(node);
      return node.offsetWidth && style.visibility !== 'hidden' &&
        +style.opacity > .5 && style.backgroundColor !== 'rgba(0, 0, 0, 0)';
    }).map(node => {
      const {x, width} = node.getBoundingClientRect();
      return [x + width / 2, width];
    });
    samples.push({t, pills, x:nav.getBoundingClientRect().x,
      color:getComputedStyle(document.body).color});
  }
  requestAnimationFrame(sample);
}
requestAnimationFrame(sample);
"""


class Navigation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        f = fixture.CompactAssistance()
        f.setUp()
        cls.addClassCleanup(f.doCleanups)
        f.prepare()
        vault = f.root / 'main'
        vault.mkdir()
        for revision in (1, 2):
            bundle = f.workspace / '.context-rail' / 'bridge' / 'draft' / f'revision-{revision}'
            bundle.mkdir(parents=True)
            goal = f'归档第 {revision} 份报告'
            (bundle / 'user.md').write_text(goal, encoding='utf-8')
            (bundle / 'requirements.json').write_text(json.dumps({
                'schema': 1, 'task_id': 'draft-031705', 'snapshot_id': f'draft-031705/revision-{revision}',
                'requirements': [{'id': 'R1', 'revision': 1, 'kind': 'goal', 'scope': 'global',
                                  'status': 'active', 'statement': goal, 'progress': 'pending',
                                  'source': {'path': 'user.md', 'quote': goal}, 'evidence': []}]
            }), encoding='utf-8')
        (vault/'lesson.md').write_text(
            '---\ntitle: 文件归档\npermalink: main/internal-2026\n---\n# 文件归档\n\n项目说明保存在文档目录。', encoding='utf-8')
        server = make_server(f.registry, port=0, memory_root=vault)
        cls.backend = server.backend
        cls.addClassCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join, 5)
        cls.addClassCleanup(server.shutdown)
        cls.url = f'http://127.0.0.1:{server.server_port}'
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch(executable_path=os.getenv('RAIL_CHROME'))
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = p = self.browser.new_page(
            viewport={'width': 1644, 'height': 880}, color_scheme='dark')
        self.addCleanup(p.close)
        p.add_init_script(SAMPLE)
        p.goto(self.url + '/rail')
        self.nav = p.get_by_role('navigation', name='主导航')
        self.nav.locator('a[aria-current]').wait_for()
        self.settle()

    def settle(self):
        self.page.evaluate("""async () => {
          await document.fonts.ready;
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          const root = document.querySelector('context-rail-shell').shadowRoot;
          await Promise.allSettled(root.querySelector('nav').getAnimations({subtree:true}).filter(a =>
            Number.isFinite(a.effect.getComputedTiming().endTime)).map(a => a.finished));
          await new Promise(requestAnimationFrame);
        }""")

    def frame(self):
        return self.page.evaluate("samples.at(-1)")

    def test_no_blank_or_dark_frames_on_switch(self):
        # The compositor can show a blank canvas even when the DOM has
        # the correct theme and the highlight is already moving.
        session = self.page.context.new_cdp_session(self.page)
        self.addCleanup(session.detach)
        frames = []

        def capture(event):
            session.send('Page.screencastFrameAck', {'sessionId': event['sessionId']})
            frames.append(event['data'])

        session.on('Page.screencastFrame', capture)
        session.send('Page.startScreencast', {'format': 'png', 'everyNthFrame': 1})
        self.addCleanup(session.send, 'Page.stopScreencast')
        for path in ('/research', '/rail', '/bridge', '/viewer', '/'):
            frames.clear()
            self.nav.locator(f'a[href="{path}"]').click()
            self.page.wait_for_url(self.url + path)
            self.settle()
            self.assertTrue(frames, path)
            for i, data in enumerate(frames):
                with Image.open(io.BytesIO(base64.b64decode(data))) as frame:
                    header = frame.crop((0, 0, frame.width, 84)).convert('L')
                    low, high = header.getextrema()
                    self.assertGreater(high - low, 50, (path, i, 'blank header'))
                    self.assertGreater(header.getpixel((10, 40)), 160, (path, i, 'dark flash'))

    def test_workspace_theme_survives_late_tools(self):
        start = self.frame()
        for path in ('/', '/viewer'):
            with self.subTest(path=path):
                self.nav.locator(f'a[href="{path}"]').click()
                self.page.locator('.rail-shell-tools').wait_for()
                self.settle()
                frames = self.page.evaluate('samples')
                self.assertEqual({f['color'] for f in frames}, {start['color']})
                self.assertLess(max(abs(f['x'] - start['x']) for f in frames), 2)

    def test_one_stretching_highlight_in_both_directions(self):
        for path in ('/viewer', '/bridge'):
            start = self.frame()['pills'][0]
            link = self.nav.locator(f'a[href="{path}"]')
            link.focus()
            self.page.keyboard.press('Enter')
            self.page.wait_for_url(self.url + path)
            self.settle()
            end = link.bounding_box()
            target = end['x'] + end['width'] / 2
            frames = self.page.evaluate('samples')
            positions = [f['pills'][0] for f in frames if f['pills']]
            self.assertTrue(any(.1 < (x-start[0])/(target-start[0]) < .9
                                for x, width in positions), positions)
            self.assertTrue(all(len(f['pills']) == 1 for f in frames), frames[:4])
            self.assertGreater(max(w for x, w in positions), max(start[1], end['width']) + 6)
            self.assertAlmostEqual(positions[-1][0], target, delta=1)
            self.assertAlmostEqual(positions[-1][1], end['width'], delta=1)

    def test_reverse_while_in_motion(self):
        # Activate the second link as soon as the moving highlight crosses it.
        # Waiting for the whole page to load first can miss the interruption.
        self.page.add_init_script("""
            if (location.pathname === '/viewer') {
              requestAnimationFrame(function reverse() {
                const link = document.querySelector('context-rail-shell')?.shadowRoot
                  ?.querySelector('nav a[href="/bridge"]');
                if (link && window.samples?.at(-1)?.pills[0]?.[0] > link.getBoundingClientRect().right) {
                  link.click();
                } else requestAnimationFrame(reverse);
              });
            }
        """)
        self.nav.locator('a[href="/viewer"]').click()
        self.page.wait_for_url(self.url + '/bridge')
        self.settle()
        frames = self.page.evaluate('samples')
        start = frames[0]['pills'][0][0]
        end = frames[-1]['pills'][0][0]
        last = self.nav.locator('a[href="/viewer"]').bounding_box()
        self.assertLess(start, last['x'] + last['width']/2 - 1)
        self.assertGreater(start, end)
        self.assertEqual(self.nav.locator('a[aria-current]').get_attribute('href'), '/bridge')

    def test_reduced_motion_history_and_dark_mode(self):
        p = self.page
        p.emulate_media(reduced_motion='reduce')
        p.locator('#theme-toggle').click()
        dark = p.evaluate('getComputedStyle(document.body).color')
        for path in ('/', '/viewer'):
            self.nav.locator(f'a[href="{path}"]').click()
            p.locator('.rail-shell-tools').wait_for()
            self.settle()
            frames = p.evaluate('samples')
            self.assertEqual({f['color'] for f in frames}, {dark})
            self.assertEqual(len({f['pills'][0][0] for f in frames}), 1)
        p.go_back()
        self.settle()
        self.assertEqual(self.nav.locator('a[aria-current]').get_attribute('href'), '/')
        p.locator('#dark-mode').click()
        self.assertNotEqual(p.evaluate('getComputedStyle(document.body).color'), dark)
        p.go_forward()
        self.settle()
        self.assertNotEqual(self.frame()['color'], dark)

    def test_archive_separates_scope_and_keeps_project_search_on_small_screens(self):
        from unittest.mock import patch
        from playwright.sync_api import expect
        from tempfile import TemporaryDirectory
        from pathlib import Path

        p = self.page
        with TemporaryDirectory() as folder:
            vault = Path(folder)
            (vault / 'reference.md').write_text('---\nscope: global\n---\n# 共享安全方案\n\n跨项目参考资料。', encoding='utf-8')
            (vault / 'billing.md').write_text('---\nscope: project:Atlas\n---\n# 重试边界\n\n订单号决定幂等键。', encoding='utf-8')
            (vault / 'unknown.md').write_text('# 未分类资料\n\n原始资料暂未指定范围。', encoding='utf-8')
            backend = self.backend
            with patch.multiple(backend, vault=vault, note_index={}, notes_at=0, scope_hints={}), \
                    patch.object(backend, 'knowledge', return_value={
                        'reference.md': {'scope': 'global', 'state': 'historical', 'usable_as_current': False},
                        'billing.md': {'scope': 'project:Atlas', 'state': 'current', 'usable_as_current': True},
                    }):
                self.nav.locator('a[href="/viewer"]').click()
                group = p.get_by_role('group', name='记忆适用范围')
                titles = p.locator('.rail-memory-grid .archive-entry .card-title')
                headings = p.locator('.archive-scope-heading')
                expect(titles).to_have_text(['共享安全方案', '重试边界', '未分类资料'])
                expect(headings).to_contain_text(['跨项目经验', '项目内记忆', '范围待确认'])
                group.get_by_role('button', name='跨项目').press('Enter')
                expect(titles).to_have_text(['共享安全方案'])
                p.locator('.archive-entry summary').click()
                expect(p.locator('.archive-entry')).to_contain_text('仅供参考')
                p.set_viewport_size({'width': 390, 'height': 810})
                group.get_by_role('button', name='项目内').click()
                expect(titles).to_have_text(['重试边界'])
                expect(p.locator('.archive-entry')).to_contain_text('Atlas')
                search = p.get_by_role('searchbox', name='搜索记忆档案')
                search.fill('atlas')
                expect(titles).to_have_text(['重试边界'])
                search.clear()
                group.get_by_role('button', name='待确认').click()
                expect(titles).to_have_text(['未分类资料'])
                p.get_by_role('button', name='清除筛选').click()
                expect(titles).to_have_text(['共享安全方案', '重试边界', '未分类资料'])
                self.assertTrue(p.evaluate('document.documentElement.scrollWidth <= window.innerWidth'))

    def test_project_folder_selection_and_search_on_mobile(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from playwright.sync_api import expect

        p = self.page
        shared = 'engineering/platform/release-management/deployment-guides'
        with TemporaryDirectory() as folder:
            vault = Path(folder)
            knowledge = {}
            for project, directory, title in (
                ('Atlas', shared, '部署入口'), ('Atlas', shared, '故障转移'),
                ('Atlas', 'docs', '文档入口'), ('Nova', shared, '发布入口'),
                ('Nova', 'docs', '手册入口'),
            ):
                path = vault / directory / f'{title}.md'
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f'# {title}\n\n所属项目为 {project}。', encoding='utf-8')
                knowledge[path.relative_to(vault).as_posix()] = {
                    'scope': f'project:{project}', 'state': 'current', 'usable_as_current': True,
                }
            backend = self.backend
            with patch.multiple(backend, vault=vault, note_index={}, notes_at=0, scope_hints={}), \
                    patch.object(backend, 'knowledge', return_value=knowledge):
                self.nav.locator('a[href="/viewer"]').click()
                p.get_by_role('button', name='项目内').press('Enter')
                project = p.get_by_role('combobox', name='筛选记忆项目')
                directory = p.get_by_role('combobox', name='筛选笔记文件夹')
                titles = p.locator('.archive-entry .card-title')
                expect(p.locator('.archive-project-heading')).to_have_count(2)
                expect(directory).to_be_disabled()
                project.select_option(label='Atlas')
                expect(titles).to_have_count(3)
                expect(p.locator('.archive-folder-heading')).to_have_count(2)

                p.set_viewport_size({'width': 390, 'height': 810})
                directory.select_option(label=shared)
                expect(titles).to_have_count(2)
                search = p.get_by_role('searchbox', name='搜索记忆档案')
                search.fill('入口')
                expect(titles).to_have_text(['部署入口'])
                expect(p.locator('.archive-folder-label')).to_have_text([shared])
                self.assertTrue(p.evaluate('document.documentElement.scrollWidth <= window.innerWidth'))
                for picker in (project, directory):
                    expect(picker).to_be_in_viewport(ratio=1)

                project.select_option(label='Nova')
                expect(directory).to_have_value('')
                expect(search).to_have_value('入口')
                expect(p.locator('.archive-project-heading')).to_have_text(['Nova'])
                expect(titles).to_have_count(2)
                directory.select_option(label=shared)
                expect(titles).to_have_text(['发布入口'])
                directory.select_option(label='docs')
                expect(titles).to_have_text(['手册入口'])
                project.select_option(label='全部项目')
                expect(directory).to_be_disabled()
                expect(titles).to_have_count(4)
                search.clear()
                expect(titles).to_have_count(5)

    def test_archived_notes_keep_projects_folders_search_and_originals(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from playwright.sync_api import expect

        p = self.page
        with TemporaryDirectory() as folder:
            vault = Path(folder)
            entries = {}
            for project, directory, title, kind in (
                ('Atlas', 'docs', '现行指南', None), ('Atlas', 'docs', '一期指南', 'stage'),
                ('Atlas', 'reports', '旧版报告', 'snapshot'), ('Nova', 'reports', '交付记录', 'project'),
            ):
                path = vault / directory / f'{title}.md'
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f'# {title}\n\n{title}的原始依据。', encoding='utf-8')
                stat = path.stat()
                entries[path.relative_to(vault).as_posix()] = dict(
                    memory_scope='project', project_key=f'project:{project}', scope_label=project,
                    archived=bool(kind), archive_kind=kind, display_content=f'{title}的结论。',
                    mtime_ns=stat.st_mtime_ns, size=stat.st_size)
            manifest = self.backend.query.memory_home / 'archive-classification.json'
            manifest.write_text(json.dumps(dict(version=1, vault=str(vault), entries=entries)), encoding='utf-8')
            self.addCleanup(manifest.unlink)
            with patch.multiple(self.backend, vault=vault, note_index={}, notes_at=0, scope_hints={}), \
                    patch.object(self.backend, 'knowledge', return_value={}):
                self.nav.locator('a[href="/viewer"]').click()
                groups = p.get_by_role('group', name='记忆适用范围')
                headings = p.locator('.archive-scope-heading')
                titles = p.locator('.archive-entry .card-title')
                expect(headings).to_contain_text(['项目内记忆', '已归档'])
                expect(p.locator('.archive-project-heading')).to_have_count(3)
                groups.get_by_role('button', name='项目内').click()
                expect(titles).to_have_text(['现行指南'])
                project = p.get_by_role('combobox', name='筛选记忆项目')
                directory = p.get_by_role('combobox', name='筛选笔记文件夹')
                project.select_option(label='Atlas')
                directory.select_option(label='docs')
                p.set_viewport_size({'width': 390, 'height': 810})
                groups.get_by_role('button', name='已归档').press('Enter')
                expect(project).to_have_value('')
                expect(directory).to_be_disabled()
                expect(titles).to_have_count(3)
                expect(p.locator('.archive-project-heading')).to_have_count(2)
                self.assertEqual(len(set(groups.get_by_role('button').evaluate_all(
                    '(buttons) => buttons.map(b => b.offsetTop)'))), 1)
                self.assertTrue(p.evaluate('document.documentElement.scrollWidth <= window.innerWidth'))
                search = p.get_by_role('searchbox', name='搜索记忆档案')
                for label, title in (('项目已归档', '交付记录'), ('阶段已归档', '一期指南'), ('历史快照', '旧版报告')):
                    search.fill(label)
                    expect(titles).to_have_text([title])
                    expect(p.locator('.archive-byline')).to_contain_text(label)
                search.clear()
                project.select_option(label='Atlas')
                expect(titles).to_have_count(2)
                expect(p.locator('.archive-folder-heading')).to_have_count(2)
                directory.select_option(label='reports')
                expect(titles).to_have_text(['旧版报告'])
                expect(p.locator('.archive-body')).to_have_text('旧版报告的结论。')
                with p.expect_popup() as opened:
                    p.get_by_role('link', name='打开原文').click()
                expect(opened.value.locator('body')).to_contain_text('旧版报告的原始依据。')
                opened.value.close()
                groups.get_by_role('button', name='项目内').click()
                expect(project).to_have_value('')
                expect(titles).to_have_text(['现行指南'])
                p.get_by_role('button', name='清除筛选').click()
                expect(titles).to_have_count(4)

    def test_merged_notes_show_total_and_keep_archived_sources_readable_on_mobile(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from playwright.sync_api import expect

        p = self.page
        with TemporaryDirectory() as folder:
            vault = Path(folder)
            entries = {}
            for title in ('部署指南', '部署补充', '备份建议'):
                path = vault / f'{title}.md'
                path.write_text(f'# {title}\n\n{title}的原始记录。', encoding='utf-8')
                stat = path.stat()
                entries[path.name] = dict(memory_scope='global', display_content=f'{title}的摘要。',
                                          mtime_ns=stat.st_mtime_ns, size=stat.st_size)
            entries['部署指南.md'].update(merged_display='先灰度发布，再核对指标。', merge_sources=['部署补充.md'])
            entries['部署补充.md'].update(merged_into='部署指南.md')
            manifest = self.backend.query.memory_home / 'archive-classification.json'
            manifest.write_text(json.dumps(dict(version=1, vault=str(vault), entries=entries)), encoding='utf-8')
            self.addCleanup(manifest.unlink)
            with patch.multiple(self.backend, vault=vault, note_index={}, notes_at=0, scope_hints={}), \
                    patch.object(self.backend, 'knowledge', return_value={}):
                self.nav.locator('a[href="/viewer"]').click()
                p.set_viewport_size({'width': 320, 'height': 810})
                groups = p.get_by_role('group', name='记忆适用范围')
                groups.get_by_role('button', name='跨项目').click()
                cards = p.locator('.archive-entry')
                expect(cards).to_have_count(2)
                main = cards.filter(has_text='部署指南')
                expect(main.locator('.archive-byline')).to_contain_text('合并 2 条')
                expect(main.locator('.archive-body')).to_have_text('先灰度发布，再核对指标。')
                expect(cards.filter(has_text='备份建议').locator('.archive-byline')).not_to_contain_text('合并')
                self.assertTrue(p.evaluate('document.documentElement.scrollWidth <= window.innerWidth'))
                groups.get_by_role('button', name='已归档').press('Enter')
                search = p.get_by_role('searchbox', name='搜索记忆档案')
                search.fill('已合并原文')
                expect(cards.locator('.card-title')).to_have_text(['部署补充'])
                source_label = cards.locator('.archive-byline').get_by_text('已合并原文', exact=True)
                expect(source_label).to_be_visible()
                self.assertEqual(source_label.evaluate("""label => {
                    const range = document.createRange();
                    range.selectNodeContents(label);
                    return range.getClientRects().length;
                }"""), 1)
                expect(p.locator('.archive-project-heading')).to_have_text(['跨项目 · 合并来源'])
                self.assertTrue(p.evaluate('document.documentElement.scrollWidth <= window.innerWidth'))
                with p.expect_popup() as opened:
                    cards.get_by_role('link', name='打开原文').click()
                expect(opened.value.locator('body')).to_contain_text('部署补充的原始记录。')
                opened.value.close()

    def test_archive_shows_readable_content_and_keeps_original(self):
        p = self.page
        self.nav.locator('a[href="/viewer"]').click()
        card = p.locator('.rail-memory-grid .card').first
        card.wait_for(timeout=8000)
        self.assertIn('项目说明保存在文档目录。', card.inner_text())
        self.assertNotIn('main/internal-2026', card.inner_text())
        link = card.locator('a[href*="/api/rail/note"]')
        note_id = link.get_attribute('href').split('id=')[1]
        self.assertNotIn(note_id, card.inner_text())
        with p.expect_popup() as opened:
            link.click()
        original = opened.value
        self.assertIn('main/internal-2026', original.locator('body').inner_text())
        original.close()
        search = p.get_by_role('searchbox', name='搜索记忆档案')
        search.fill('missing-file.md')
        card.wait_for(state='hidden')
        search.fill('lesson.md')
        card.wait_for(timeout=4000)
        card.locator('.archive-source summary').click()
        self.assertIn('lesson.md', card.inner_text())
        search.clear()
        p.locator('.view-tab').last.click()
        p.locator('.session-card').first.wait_for()
        self.assertNotIn('codex-native', p.locator('body').inner_text())

    def test_unclassified_note_search_ignores_yaml_but_preserves_markdown_dividers(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from playwright.sync_api import expect

        p = self.page
        with TemporaryDirectory() as folder:
            vault = Path(folder)
            body = '---\n重试只适用于幂等请求。\n---\n发送前检查幂等键。\n对账失败则中止。'
            (vault/'fresh.md').write_text('\ufeff---\ntitle: 重试条件\nsource_event: send-456\n'
                                          'memory_payload: 旧的发送配置\n---\n'+body, encoding='utf-8')
            with patch.multiple(self.backend, vault=vault, note_index={}, notes_at=0, scope_hints={}), \
                    patch.object(self.backend, 'knowledge', return_value={}):
                self.nav.locator('a[href="/viewer"]').click()
                card = p.locator('.archive-entry').filter(has_text='重试条件')
                expect(card.locator('.archive-body')).to_have_text(body)
                card.get_by_role('button', name='展开正文').click()
                expect(card.locator('.archive-body')).to_have_text(body)
                search = p.get_by_role('searchbox', name='搜索记忆档案')
                search.fill('send-456')
                expect(card).to_have_count(0)
                search.fill('幂等请求')
                expect(card).to_have_count(1)
                search.fill('旧的发送配置')
                expect(card).to_have_count(0)
                search.fill('对账失败')
                expect(card).to_have_count(1)
                with p.expect_popup() as opened:
                    card.get_by_role('link', name='打开原文').click()
                original = opened.value
                expect(original.locator('body')).to_contain_text('旧的发送配置')
                original.close()

    def test_archive_search_and_expansion_use_conclusion_but_original_is_verbatim(self):
        from playwright.sync_api import expect
        from unittest.mock import patch

        p = self.page
        path = self.backend.vault/'lesson.md'
        stat = path.stat()
        conclusion = '文档放在资料区。\n按主题分组。\n保留 <strong>引用</strong> 关系。\n财务资料仅限授权查看。'
        manifest = self.backend.query.memory_home/'archive-classification.json'
        data = dict(version=1, vault=str(self.backend.vault), entries={path.name:dict(
            size=stat.st_size, mtime_ns=stat.st_mtime_ns, memory_scope='global', display_content=conclusion)})
        manifest.write_text(json.dumps(data), encoding='utf-8')
        self.addCleanup(manifest.unlink)
        with patch.object(self.backend, 'knowledge', return_value={}):
            self.nav.locator('a[href="/viewer"]').click()
            card = p.locator('.archive-entry').filter(has_text='文件归档')
            expect(card.locator('.archive-body')).to_have_text(conclusion)
            card.get_by_role('button', name='展开正文').click()
            expect(card.locator('.archive-body')).to_have_text(conclusion)
            expect(card.locator('.archive-body strong')).to_have_count(0)
            search = p.get_by_role('searchbox', name='搜索记忆档案')
            search.fill('项目说明保存在文档目录')
            expect(card).to_have_count(0)
            search.fill('财务资料')
            expect(card).to_have_count(1)
            with p.expect_popup() as opened:
                card.get_by_role('link', name='打开原文').click()
            original = opened.value
            expect(original.locator('body')).to_contain_text('项目说明保存在文档目录。')
            original.close()

    def test_archive_recovers_after_temporary_status_failure(self):
        p = self.page
        calls = []

        def status(route):
            from urllib.parse import parse_qs, urlsplit
            ids = parse_qs(urlsplit(route.request.url).query)['id']
            calls.append(ids)
            if len(calls) == 1:
                route.fulfill(status=503, json={'error': '暂时无法核对笔记状态。'})
            else:
                route.fulfill(json={key: {'state': 'superseded', 'usable_as_current': False} for key in ids})

        p.route('**/api/rail/note-status?*', status)
        self.nav.locator('a[href="/viewer"]').click()
        card = p.locator('.archive-entry').first
        card.wait_for()
        self.assertIn('项目说明保存在文档目录。', card.inner_text())
        self.assertEqual(p.get_by_role('alert').count(), 0)
        card.locator('.archive-caution').filter(has_text='已有更新版本').wait_for(timeout=6000)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertEqual(p.get_by_role('alert').count(), 0)

    def test_workbench_prioritizes_files_and_keeps_diagnostics_available(self):
        p = self.page
        self.assertTrue(p.locator('#history-form').is_visible())
        self.assertTrue(p.locator('#products').is_visible())
        self.assertFalse(p.locator('#metric-schema').is_visible())
        self.assertFalse(p.locator('#governance').is_visible())
        self.assertNotIn('compact-task', p.locator('main').inner_text())
        p.locator('details:has(#governance) > summary').first.click()
        self.assertTrue(p.locator('#governance').is_visible())
        self.assertTrue(p.locator('#metric-schema').is_visible())
        p.locator('#gov-kpi-grid .gov-kpi-tile').first.wait_for()

    def test_handoffs_show_goals_and_reveal_id_only_on_request(self):
        p = self.page
        self.nav.locator('a[href="/bridge"]').click()
        choice = p.locator('.bundle-choice').filter(has_text='归档第 2 份报告')
        choice.click(timeout=6000)
        p.locator('#goal').filter(has_text='归档第 2 份报告').wait_for()
        self.assertNotIn('draft-031705', p.locator('main').inner_text())
        p.locator('#version-details summary').click()
        self.assertIn('draft-031705/revision-2', p.locator('#version-details').inner_text())
        p.locator('#files button').first.click()
        p.locator('#source-content').filter(has_text='归档第 2 份报告').wait_for()

    def test_views_and_compact_navigation(self):
        p = self.page
        p.set_viewport_size({'width': 390, 'height': 810})
        p.get_by_role('button', name='Views').click()
        p.get_by_role('dialog').locator('a[href="/viewer"]').click()
        p.locator('.rail-shell-tools').wait_for()
        self.settle()
        tools = p.locator('.theme-toggle-btn').bounding_box()
        self.assertLessEqual(tools['x'] + tools['width'], p.locator('#theme-toggle').bounding_box()['x'])
        p.set_viewport_size({'width': 1024, 'height': 800})
        link = self.nav.get_by_role('link', name='记忆研究')
        link.click()
        p.wait_for_url(self.url + '/research')
        self.settle()
        box = link.bounding_box()
        center, width = self.frame()['pills'][0]
        self.assertAlmostEqual(center, box['x'] + box['width']/2, delta=1)
        self.assertAlmostEqual(width, box['width'], delta=1)
