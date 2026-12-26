// Unified navigation shell with reference-style Morandi frosted glass Views Switcher
// and synchronized Light/Dark theme across ContextRail, Bridge, Research, My Work, and Memory.
(() => {
  const THEME_KEY = 'contextrail-theme';
  const VIEWS = [
    {
      id: 'rail',
      label: '工作台',
      sub: 'Daily Console',
      href: '/rail',
      key: '1',
      icon: '<rect x="3" y="3" width="7" height="9" rx="2"/><rect x="14" y="3" width="7" height="5" rx="2"/><rect x="14" y="12" width="7" height="9" rx="2"/><rect x="3" y="16" width="7" height="5" rx="2"/>'
    },
    {
      id: 'bridge',
      label: '交接档案',
      sub: 'Bridge',
      href: '/bridge',
      key: '2',
      icon: '<path d="M4 19V11a8 8 0 0 1 16 0v8"/><path d="M8 19v-6a4 4 0 0 1 8 0v6"/><path d="M2 19h20"/>'
    },
    {
      id: 'research',
      label: '记忆研究',
      sub: 'Research',
      href: '/research',
      key: '3',
      icon: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/><path d="M11 8v6M8 11h6"/>'
    },
    {
      id: 'work',
      label: 'My Work',
      sub: 'Tasks',
      href: '/',
      key: '4',
      icon: '<path d="M9 11l3 3L22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/>'
    },
    {
      id: 'memory',
      label: '记忆档案',
      sub: 'Vault',
      href: '/viewer',
      key: '5',
      icon: '<path d="M4 5a2 2 0 0 1 2-2h5a3 3 0 0 1 3 3v14a2 2 0 0 0-2-2H6a2 2 0 0 1-2-2z"/><path d="M20 5a2 2 0 0 0-2-2h-5a3 3 0 0 0-3 3v14a2 2 0 0 1 2-2h6a2 2 0 0 0 2-2z"/>'
    }
  ];

  const systemDark = matchMedia('(prefers-color-scheme: dark)');
  const html = document.documentElement;

  function applyTheme(mode, save = false) {
    if (!['light', 'dark', 'system'].includes(mode)) return;
    const dark = mode === 'system' ? systemDark.matches : mode === 'dark';
    html.dataset.themePreference = mode;
    html.dataset.theme = dark ? 'dark' : 'light';
    html.classList.toggle('dark', dark);
    if (save) {
      try { localStorage.setItem(THEME_KEY, mode); } catch {}
    }
    window.dispatchEvent(new Event('rail-theme-change'));
  }

  function initialTheme() {
    try {
      const saved = localStorage.getItem(THEME_KEY);
      if (saved === 'dark' || saved === 'light' || saved === 'system') return saved;
    } catch {}
    return 'light';
  }

  // Run in the head. Neither React app should repaint the workspace on mount.
  const override = new URLSearchParams(location.search).get('theme');
  applyTheme(override === 'dark' || override === 'light' ? override : initialTheme());
  window.addEventListener('rail-theme-request', e => applyTheme(e.detail, true));
  systemDark.addEventListener('change', () => {
    if (html.dataset.themePreference === 'system') applyTheme('system');
  });

  function bindSelection(nav) {
    const pill = nav.querySelector('.rail-selection');
    const current = nav.querySelector('[aria-current]');
    const reduced = matchMedia('(prefers-reduced-motion: reduce)');
    const key = 'contextrail-nav-position';
    let motion;

    function align() {
      motion?.cancel();
      pill.style.width = current.offsetWidth + 'px';
      pill.style.left = current.offsetLeft + 'px';
    }

    // Keep native navigation, including history. When interrupted, continue
    // from the actual stretched rectangle, not the previous link's target.
    window.addEventListener('pagehide', () => {
      const { x, width } = pill.getBoundingClientRect();
      try {
        sessionStorage.setItem(key, JSON.stringify({ x, width, at: Date.now(), viewport: innerWidth }));
      } catch {}
    });

    function enter() {
      align();
      let from;
      try {
        from = JSON.parse(sessionStorage.getItem(key));
        sessionStorage.removeItem(key);
      } catch {}
      const to = pill.getBoundingClientRect();
      if (!from?.width || !to.width || from.viewport !== innerWidth ||
          Date.now() - from.at > 5000 || reduced.matches) return;
      const dx = from.x + from.width / 2 - to.x - to.width / 2;
      if (Math.abs(dx) < 1) return;
      const stretch = Math.min(42, Math.abs(dx) * .27, to.width * .5);
      // The leading edge moves first. Let the trailing edge catch up and
      // settle with a small compression, without stretching the labels.
      const pose = (offset, x, width, height, easing) => ({
        offset, transform: `translateX(${x}px) scale(${width / to.width}, ${height})`, easing
      });
      motion = pill.animate([
        pose(0, dx, from.width, 1, 'cubic-bezier(.32,0,.72,.58)'),
        pose(.38, dx * .49, to.width + stretch, .92, 'cubic-bezier(.22,.62,.36,1)'),
        pose(.82, -Math.sign(dx) * 2, to.width - 3, 1.025, 'ease-out'),
        pose(1, 0, to.width, 1, 'linear')
      ], { duration: 320 + Math.min(Math.abs(dx) * .25, 115) });
    }

    enter();
    window.addEventListener('resize', align);
    reduced.addEventListener('change', align);
    window.addEventListener('pageshow', e => {
      if (e.persisted) {
        applyTheme(initialTheme());
        enter();
      }
    });
    current.addEventListener('click', e => {
      if (!e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey && current.href === location.href) {
        e.preventDefault();
      }
    });
  }

  class ContextRailShell extends HTMLElement {
    connectedCallback() {
      if (this.shadowRoot) return;
      const active = this.getAttribute('active') || 'rail';
      const currentView = VIEWS.find(v => v.id === active) || VIEWS[0];
      const root = this.attachShadow({ mode: 'open' });

      const navLinks = VIEWS.map(v => `
        <a href="${v.href}" data-page="${v.id}" aria-label="${v.label}" ${v.id === active ? 'aria-current="page"' : ''}>
          <svg viewBox="0 0 24 24" aria-hidden="true">${v.icon}</svg>
          <span class="nav-label">${v.label}</span>
        </a>
      `).join('');

      const viewTiles = VIEWS.map(v => `
        <a href="${v.href}" class="view-tile" data-page="${v.id}" ${v.id === active ? 'aria-current="page"' : ''}>
          <span class="view-tile-check" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="M5 12.5l4.2 4.2L19 7"/></svg></span>
          <svg viewBox="0 0 24 24" aria-hidden="true">${v.icon}</svg>
          <span>${v.label}</span>
          <small>${v.sub}</small>
        </a>
      `).join('');

      root.innerHTML = `
        <style>
          :host{display:block;height:var(--rail-shell-height);flex:0 0 var(--rail-shell-height);font-family:var(--font-sans)}
        </style>
        <header class="rail-topbar">
          <a href="/rail" class="rail-brand" aria-label="ContextRail">
            <span class="rail-logo-box"><img src="/contextrail-logo.png" alt="" width="36" height="36"></span>
            <span>ContextRail<small>CONTEXT · BRIDGE · MEMORY</small></span>
          </a>
          <div class="rail-center-nav">
            <nav class="rail-topnav" aria-label="主导航">
              <span class="rail-selection" aria-hidden="true"></span>${navLinks}
            </nav>
            <button type="button" class="views-trigger" id="views-trigger" aria-label="Views" aria-haspopup="dialog" aria-expanded="false" title="打开视图切换面板 (Alt+V)">
              <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="1.8"/><rect x="14" y="3" width="7" height="7" rx="1.8"/><rect x="3" y="14" width="7" height="7" rx="1.8"/><rect x="14" y="14" width="7" height="7" rx="1.8"/></svg>
              <span>Views</span>
            </button>
          </div>
          <div class="rail-shell-right">
            <slot name="tools"></slot>
            <button type="button" class="rail-theme-btn" id="theme-toggle" aria-label="切换浅色或深色莫兰迪主题" title="切换莫兰迪浅色 / 深色模式"></button>
            <span class="rail-local"><i></i><span class="local-label">本机融合工作区</span></span>
          </div>
        </header>
        <div class="views-backdrop" id="views-backdrop" hidden></div>
        <section class="views-popover" id="views-popover" role="dialog" aria-label="视图切换器" hidden>
          <div class="views-head">
            <div>
              <strong>Views</strong>
              <p>选择浏览“${currentView.label}”及融合工作区的方式。</p>
            </div>
            <a class="views-head-action" href="/rail">回到工作台</a>
          </div>
          <div class="views-grid">${viewTiles}</div>
          <div class="views-foot">
            <span>ContextRail 与 Context Bridge 统一本地工作区 · 原来源只读边界保留</span>
            <span><kbd>Alt</kbd> + <kbd>V</kbd> 切换</span>
          </div>
        </section>
      `;

      // Shadow-root stylesheet links do not block paint. Reuse the already
      // loaded same-origin sheet so the header is styled on its first frame.
      const theme = document.querySelector('link[href="/context-theme.css"]').sheet;
      const styles = new CSSStyleSheet();
      styles.replaceSync(Array.from(theme.cssRules, rule => rule.cssText).join('\n'));
      root.adoptedStyleSheets = [styles];
      bindSelection(root.querySelector('nav'));

      const trigger = root.getElementById('views-trigger');
      const popover = root.getElementById('views-popover');
      const backdrop = root.getElementById('views-backdrop');
      const themeBtn = root.getElementById('theme-toggle');

      const sunSvg = '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>';
      const moonSvg = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>';

      const syncThemeIcon = () => {
        const dark = document.documentElement.dataset.theme === 'dark';
        themeBtn.innerHTML = dark ? sunSvg : moonSvg;
        themeBtn.setAttribute('aria-pressed', String(dark));
      };
      syncThemeIcon();

      window.addEventListener('rail-theme-change', syncThemeIcon);
      themeBtn.addEventListener('click', () => {
        const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
        applyTheme(next, true);
      });

      const setOpen = (open) => {
        popover.hidden = !open;
        backdrop.hidden = !open;
        trigger.setAttribute('aria-expanded', String(open));
      };

      trigger.addEventListener('click', () => setOpen(popover.hidden));
      backdrop.addEventListener('click', () => setOpen(false));

      window.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && !popover.hidden) {
          setOpen(false);
          trigger.focus();
        } else if (e.altKey && (e.key === 'v' || e.key === 'V')) {
          e.preventDefault();
          setOpen(popover.hidden);
        }
      });
    }
  }

  if (!customElements.get('context-rail-shell')) {
    customElements.define('context-rail-shell', ContextRailShell);
  }
})();
