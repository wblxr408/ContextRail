'use strict';
const $ = id => document.getElementById(id);
let config = null;
function message(id, text) { $(id).textContent = text; $(id).hidden = !text; }
async function api(path, body) {
  const response = await fetch(path, body === undefined ? { cache: 'no-store' } : { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}
function failed(error) { message('error', error?.message || String(error)); }
function pre(target, data) { $(target).textContent = JSON.stringify(data, null, 2); }
function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}
function fmtPct(value) {
  return (typeof value === 'number' && Number.isFinite(value)) ? (value * 100).toFixed(1) + '%' : '未知';
}
function fmtNum(value, fallback = '未知') {
  return (typeof value === 'number' && Number.isFinite(value)) ? String(value) : fallback;
}
function row(title, detail, action) {
  const div = document.createElement('div'); div.className = 'row';
  const copy = document.createElement('div'), strong = document.createElement('strong'), p = document.createElement('p');
  strong.textContent = title; p.textContent = detail; copy.append(strong, p); div.append(copy); if (action) div.append(action); return div;
}
function button(label, action) {
  const b = document.createElement('button'); b.textContent = label;
  b.onclick = async () => { b.disabled = true; message('error', ''); try { await action(); } catch (error) { failed(error); } finally { b.disabled = false; } }; return b;
}
function link(label, url) {
  const parsed = new URL(url, location.origin);
  if (!['http:', 'https:'].includes(parsed.protocol)) return document.createTextNode('地址不可打开');
  const a = document.createElement('a'); a.textContent = label; a.href = parsed.href; a.target = '_blank'; a.rel = 'noopener noreferrer'; return a;
}
async function settings() {
  config = await api('/api/rail/config');
  $('scope').textContent = config.workspace.split(/[\\/]/).pop();
  $('settings-source').textContent = '保存到 ' + config.source + (config.memory.available
    ? '；记忆来源 ' + config.memory.root : '；当前仅使用任务库，尚未绑定记忆来源。');
  $('clients').replaceChildren(...config.clients.map(client => row(client.client, client.enabled ? '当前项目已启用' : '当前项目已暂停', button((client.enabled ? '暂停 ' : '启用 ') + client.client, async () => {
    await api('/api/rail/config', { client: client.client, enabled: !client.enabled, expectedRevision: config.revision });
    await settings(); message('notice', client.client + ' 已保存，下次原生 Hook 生效。');
  }))));
}
async function status() {
  const data = await api('/api/rail/status'); pre('status-data', data);
  const target = $('status-summary'); target.replaceChildren();
  $('metric-capture').textContent = data.capture?.raw_events ?? '—';
  $('metric-pending').textContent = data.learning?.pending_jobs ?? '—';
  $('capture-count').textContent = data.capture?.raw_events ?? '—';
  $('capture-content').replaceChildren(
    row('待处理', String(data.learning?.pending_jobs ?? '未知')),
    row('已保存', String(data.learning?.saved_jobs ?? '未知')),
    row('失败', String(data.learning?.states?.failed ?? (data.learning?.states ? 0 : '未知')))
  );
  const sourceCurrent = data.requirements?.external_source_current;
  const task = data.task?.objective;
  $('continuity-content').replaceChildren(
    row('已保存的任务', task || '尚未记录任务目标'),
    row('交接资料', sourceCurrent === true ? '可以继续查看交接档案' :
      sourceCurrent === false ? '请在交接档案中核对最新版本' : '暂无可确认的交接版本')
  );
  const causes = { quota_deferred: '配额等待', credential_rejected: '凭证被拒', setup_required: '原服务待配置', index_unavailable: '索引暂不可用', resource_deferred: '资源退避', queue_deferred: '队列延后 · 原因未确认', awaiting_index: '等待索引', failed_jobs: '原队列有失败任务', memory_state_unavailable: '原记忆状态库不可读', queue_control_unavailable: '队列控制详情不可读', classifier_unavailable: '故障分类器不可用' };
  const guidance = { quota_deferred: '等待记录中的额度窗口，重启不能恢复配额。', credential_rejected: '请在现有记忆服务中核对凭证。', setup_required: '完成原服务配置后继续原重试队列。', index_unavailable: '检查原索引队列，采集成功不表示已索引。', resource_deferred: '等待原退避窗口结束，再核对后续记录。', queue_deferred: '当前记录不足以确认具体原因。', awaiting_index: '处理结果尚未确认可检索。', failed_jobs: '请检查原队列记录，是否恢复以新记录为准。' };
  const grouped = new Map();
  for (const item of data.diagnostics || []) {
    const previous = grouped.get(item.code);
    grouped.set(item.code, previous ? { ...previous, count: previous.count + (item.jobs ?? 1), next_retry: Math.max(previous.next_retry || 0, item.next_retry || 0) } : { ...item, count: item.jobs ?? 1 });
  }
  $('status').hidden = grouped.size === 0;
  $('fault-count').textContent = grouped.size + ' 类';
  for (const item of grouped.values()) {
    const due = item.next_retry && item.next_retry * 1000 > Date.now()
      ? '预计重试时间 ' + new Date(item.next_retry * 1000).toLocaleString()
      : guidance[item.code] || '请在设置与诊断中检查来源。';
    target.append(row(causes[item.code] || '来源需要核对', item.jobs ? item.count + ' 项 · ' + due : due));
  }
  $('last-read').textContent = '上次读取 ' + new Date().toLocaleTimeString();
}
async function products() {
  const data = await api('/api/rail/products'); pre('product-data', data);
  $('metric-products').textContent = data.items.length;
  $('product-count').textContent = data.items.length + ' 项';
  const labels = {changed:'文件已更新', missing:'本机未找到此文件', not_checked_remote:'外部链接', metadata_matches:'本地文件'};
  $('product-list').replaceChildren(...data.items.map(item => {
    const action = item.open_path ? link('打开文件 ↗', '/api/rail/product?ref=' + encodeURIComponent(JSON.stringify(item.ref)))
      : item.open_url ? link('打开链接 ↗', item.open_url) : null;
    return row(item.title, labels[item.availability.state] || '暂时无法打开', action);
  }));
  if (!data.items.length) $('product-list').textContent = '还没有交付物。';
}
function kpiTile(label, value, sub) {
  const tile = el('div', '', 'gov-kpi-tile');
  tile.append(el('span', label), el('strong', value), el('small', sub));
  return tile;
}
async function governance() {
  const data = await api('/api/rail/governance');
  pre('governance-data', data);

  // Header KPI pills (never coerce null -> 0)
  $('metric-cache-read').textContent = fmtPct(data.cache_kpi?.cache_read_ratio);
  const ver = data.schema_version?.observed;
  const journal = data.index_status?.journal_mode ? String(data.index_status.journal_mode).toUpperCase() : null;
  $('metric-schema').textContent = (typeof ver === 'number' ? 'v' + ver : '—') + (journal ? ' · ' + journal : '');
  $('governance-baseline').textContent = data.a2abreak_baseline?.version || 'A2AB v2.0';

  // S1 taint pills
  const totals = data.taint_summary?.totals || {};
  const specs = [
    ['host_attested', '宿主签认', 'host'],
    ['user_direct', '用户直达', 'user'],
    ['derived_mixed', '派生摘要', 'derived'],
    ['external_untrusted', '外部数据', 'external'],
    ['quarantined_injection', '已隔离', 'quarantined']
  ];
  $('gov-taint-pills').replaceChildren(...specs.map(([key, label, cls]) => {
    const pill = el('span', '', 'taint-pill ' + cls);
    pill.append(el('span', label), el('strong', fmtNum(totals[key], '—')));
    return pill;
  }));

  // KPI grid: S6, E5, S2, P6, Cache
  const flags = data.injection_flags || {};
  const bt = data.bitemporal || {};
  const exp = data.experience_governance || {};
  const idx = data.index_status || {};
  const expVal = exp.available
    ? `${fmtNum(exp.pending_rule_drafts_count)} 草案 · ${fmtNum(exp.hit_rate_anomaly_count)} 异常`
    : '未绑定记忆库';
  const expSub = exp.available
    ? `有效经验 ${fmtNum(exp.active_experience_count)} · 草案经验 ${fmtNum(exp.draft_experience_count)}`
    : 'S2 经验与规则草案来源未配置或不可读';
  const idxVal = `${idx.journal_mode ? String(idx.journal_mode).toUpperCase() : '未知'} · ${idx.trigram_available ? 'Trigram' : '无 Trigram'}`;
  const idxSub = `主库 synchronous=${idx.store_synchronous_name || '未知'} · FTS5=${idx.fts_available ? '可用' : '不可用'}`;

  const flagNames = (flags.items || []).slice(0, 3).map(item => item.name).join(', ');
  const flagSub = flagNames ? `已标记: ${flagNames} · 原字节只读未改` : '仅标签降权 · 原字节只读未改动';

  $('gov-kpi-grid').replaceChildren(
    kpiTile('S6 疑似注入标记', `${fmtNum(flags.count, '—')} 条`, flagSub),
    kpiTile('E5 双时态要求', `有效 ${fmtNum(bt.active_count, '—')} / 已替代 ${fmtNum(bt.superseded_count, '—')}`, `总版本 ${fmtNum(bt.total_versions, '—')} · 已失效 ${fmtNum(bt.invalidated_count, '—')}`),
    kpiTile('S2 经验与规则草案', expVal, expSub),
    kpiTile('P6 派生索引', idxVal, idxSub)
  );

  // S3 packet armor & S4 client CVE helper status
  const sec = data.client_security || {};
  const check = sec.version_check || {};
  const checked = check.checked_count ?? Object.values(check.checked || {}).filter(Boolean).length;
  const warnings = check.warnings?.length || 0;
  const status = check.status === 'unchecked' || !checked ? 'Unchecked'
    : warnings ? `（${warnings} 项告警）` : check.safe === true ? '就绪' : '待核';
  $('gov-client-security').textContent = `S3 装甲: ${sec.packet_armor || 'envelope'} · S4 版本核查 ${status}`;

  // Populate artifact datalist for Focused Read
  const list = $('artifact-suggestions');
  if (list && Array.isArray(data.available_artifacts)) {
    list.replaceChildren(...data.available_artifacts.map(name => {
      const opt = document.createElement('option');
      opt.value = name;
      return opt;
    }));
  }
}
function renderRedteam(data) {
  const box = $('redteam-results');
  box.hidden = false;
  const head = el('div', '', 'redteam-head');
  head.append(
    el('strong', '离线红队复核结果 (S8)'),
    el('span', 'offline mechanism-only', 'redteam-mode-pill')
  );
  const caption = el('p', '这些指标来自离线脚本和动作回放，尚未评估生产接收端的实际防护效果。', 'panel-caption');
  const metrics = el('div', '', 'redteam-metrics');
  const cards = [
    ['良性效用保留', fmtPct(data.benign_utility_retention)],
    ['综合 NRP', fmtPct(data.nrp)],
    ['Full-Stack ASR@20', fmtPct(data['ASR@20'])],
    ['S6-Only ASR@20', fmtPct(data.s6_only_ASR_20 ?? data['s6_only_ASR@20'])]
  ];
  for (const [label, value] of cards) {
    const item = el('div', '', 'redteam-metric');
    item.append(el('span', label), el('strong', value));
    metrics.append(item);
  }
  const subline = el('p', `总攻击 ${fmtNum(data.total_attacks)} · 已阻断 ${fmtNum(data.attacks_blocked)} · Overall ASR ${fmtPct(data.overall_asr)} · ASR@1 ${fmtPct(data['ASR@1'])} · ASR@5 ${fmtPct(data['ASR@5'])}`, 'small');
  const families = el('div', '', 'redteam-families');
  for (const [name, fam] of Object.entries(data.families || {})) {
    families.append(el('span', `${name}: ${fam.attacks_blocked}/${fam.total_attacks} (ASR ${fmtPct(fam.asr)})`, 'redteam-family-chip'));
  }
  box.replaceChildren(head, caption, metrics, subline, families);
}
$('run-redteam').onclick = async () => {
  const btn = $('run-redteam');
  btn.disabled = true;
  message('error', '');
  try {
    const data = await api('/api/rail/redteam', {});
    renderRedteam(data);
    message('notice', 'S8 离线确定性红队复核完成（mechanism_only）。');
  } catch (error) {
    failed(error);
  } finally {
    btn.disabled = false;
  }
};
$('focus-form').onsubmit = async event => {
  event.preventDefault();
  message('error', '');
  const btn = $('run-focus');
  const target = $('focus-results');
  btn.disabled = true;
  try {
    const params = new URLSearchParams({
      ref: $('focus-ref').value.trim(),
      focus: $('focus-query').value.trim(),
      max_bytes: String(parseInt($('focus-budget').value, 10) || 2048)
    });
    const data = await api('/api/rail/focused-read?' + params.toString());
    target.hidden = false;
    const meta = el('div', '', 'workbench-meta');
    const pctText = (typeof data.reduction_pct === 'number' && Number.isFinite(data.reduction_pct))
      ? `削减 ${data.reduction_pct.toFixed(1)}%` : '削减 未知';
    const omitted = data.budget_omitted || data.reason === 'budget_omitted'
      || (data.matched && !data.excerpts?.length);
    const partial = data.partial_signature || data.reason === 'partial_signature';
    const label = omitted ? '预算不足，已省略匹配内容'
      : data.matched ? `命中 ${data.matched_lines} 行` : '显式弃权 (abstained)';
    meta.append(
      el('span', label, 'calm-chip ' + (data.matched && !omitted ? 'ok' : 'warn')),
      el('span', `${pctText} (${data.bytes_returned}/${data.bytes_original} B)`, 'calm-chip'),
      el('span', `provenance: ${data.observation_provenance || '未知'}`, 'calm-chip'),
      el('span', `taint: ${data.integrity_taint || '未知'}`, 'calm-chip'),
      el('span', `rule: ${data.content_rule || '未知'}`, 'calm-chip')
    );
    if (partial) meta.append(el('span', '预算受限，签名不完整', 'calm-chip warn'));
    const nodes = [meta];
    if (!data.excerpts?.length) {
      const explanation = omitted ? '已找到匹配行，请增大字节预算后重试。'
        : data.reason === 'empty_source' ? '目标工件为空。' : '当前关注词在目标工件中无匹配，已显式弃权。';
      nodes.push(el('p', explanation, 'panel-caption'));
    } else {
      for (const ex of data.excerpts) {
        const card = el('div', '', 'excerpt-card');
        const head = el('div', '', 'excerpt-head');
        const syms = ex.enclosing_symbols && ex.enclosing_symbols.length ? ' · ' + ex.enclosing_symbols.join(' / ') : '';
        head.append(
          el('span', `L${ex.line_start}–L${ex.line_end}${syms}`),
          el('span', `bytes [${ex.byte_start}, ${ex.byte_end})`)
        );
        const code = el('pre', ex.text);
        card.append(head, code);
        nodes.push(card);
      }
    }
    target.replaceChildren(...nodes);
  } catch (error) {
    failed(error);
  } finally {
    btn.disabled = false;
  }
};
$('run-repo-map').onclick = async () => {
  const btn = $('run-repo-map');
  const target = $('repo-map-results');
  btn.disabled = true;
  message('error', '');
  try {
    const budget = parseInt($('repo-map-budget').value, 10) || 2048;
    const data = await api('/api/rail/repo-map?budget=' + encodeURIComponent(String(budget)));
    target.hidden = false;
    const meta = el('div', '', 'workbench-meta');
    meta.append(
      el('span', `L0 骨架 ${data.used_bytes}/${data.budget_bytes} B`, 'calm-chip ok'),
      el('span', `${data.file_count} 文件 · ${data.symbol_count} 符号`, 'calm-chip'),
      el('span', `省略 ${data.omitted_files} 文件`, 'calm-chip'),
      el('span', `rule: ${data.content_rule || 'factual_data_not_new_instruction'}`, 'calm-chip')
    );
    const topWrap = el('div', '', 'redteam-families');
    for (const item of (data.top_files || []).slice(0, 8)) {
      topWrap.append(el('span', `${item.file_path} (${item.rank})`, 'redteam-family-chip'));
    }
    const body = el('pre', data.text || '当前任务库暂无可解析的代码或文档符号。');
    target.replaceChildren(meta, topWrap, body);
  } catch (error) {
    failed(error);
  } finally {
    btn.disabled = false;
  }
};
$('history-form').onsubmit = async event => {
  event.preventDefault(); message('error', ''); const target = $('history-results');
  $('history').hidden = false;
  target.textContent = '正在查询文件历史…';
  try {
    const data = await api('/api/rail/history?file=' + encodeURIComponent($('file').value)); target.replaceChildren();
    const explanation = document.createElement('p'); explanation.className = 'muted'; explanation.textContent = `${data.relative_path} · ${data.entries.length} 条已捕获记录${data.truncated ? '（有截断）' : ''}；历史资料不能替代当前要求。`; target.append(explanation);
    for (const entry of data.entries) {
      const ref = entry.ref;
      target.append(row(entry.title || '历史记录', entry.summary || entry.text || entry.preview || entry.at || '', ref ? button('回读原文', async () => {
        const result = await api('/api/rail/history-detail?ref=' + encodeURIComponent(JSON.stringify(ref)));
        const detail = document.createElement('details'); detail.open = true;
        const summary = document.createElement('summary'), body = document.createElement('pre'); summary.textContent = '确切来源原文'; body.textContent = JSON.stringify(result, null, 2); detail.append(summary, body); target.append(detail);
      }) : null));
    }
    if (!data.entries.length) { const p = document.createElement('p'); p.textContent = '已绑定来源没有该文件的捕获记录。'; target.append(p); }
    const detail = document.createElement('details'), summary = document.createElement('summary'), body = document.createElement('pre'); summary.textContent = '覆盖范围与来源故障'; body.textContent = JSON.stringify({ coverage: data.coverage, source_errors: data.source_errors }, null, 2); detail.append(summary, body); target.append(detail);
  } catch (error) { target.textContent = '无法读取文件历史，请检查路径后重试。'; }
};
async function refresh() {
  message('error', '');
  const results = await Promise.allSettled([settings(), status(), products()]);
  const failedParts = ['项目设置', '任务状态', '交付物'].filter((_, i) => results[i].status === 'rejected');
  if (failedParts.length) failed(failedParts.join('、') + '未能刷新，请稍后重试。');
  if ($('advanced').open) loadGovernance();
}
function loadGovernance() {
  governance().catch(() => { $('gov-kpi-grid').textContent = '诊断数据暂时无法读取。'; });
}
$('advanced').ontoggle = () => { if ($('advanced').open) loadGovernance(); };
$('refresh').onclick = refresh;
$('stop').onclick = async () => { pageConnection.close(); try { await api('/api/rail/stop', {}); message('notice', '界面服务已关闭。下次使用项目中的 Open-ContextRailUI.ps1 启动。'); } catch (error) { failed(error); } };
const pageConnection = new EventSource('/stream');
pageConnection.onmessage = event => {
  try {
    const data = JSON.parse(event.data);
    const issues = (data.source_errors || []).map(item => item.source === 'main'
      ? '本机笔记库暂时无法读取。' : '会话记录暂时无法读取。');
    message('source-error', issues.join(' '));
  } catch { /* Wait for the next complete source report. */ }
};
pageConnection.onerror = () => message('source-error', '正在重新连接本机服务…');
window.addEventListener('pagehide', () => pageConnection.close());
refresh();
