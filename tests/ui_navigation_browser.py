"""Run with python -m unittest tests.ui_navigation_browser (Playwright Chromium and Pillow)."""
import base64
import io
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
        server = make_server(f.registry, port=0, memory_root=vault)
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
