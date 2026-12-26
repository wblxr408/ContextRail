'use strict';
const byId = id => document.getElementById(id);
let library = [], selected = null, selectedId = null, detailGeneration = 0, sourceGeneration = 0, refreshGeneration = 0;
function say(id, text) { byId(id).textContent = text; byId(id).hidden = !text; }
async function read(path, options) {
  const response = await fetch(path + (options ? '?' + new URLSearchParams(options) : ''), {cache:'no-store'});
  const data = await response.json(); if (!response.ok) throw new Error(data.error || '资料暂不可读'); return data;
}
async function post(path, body) {
  const response = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    cache: 'no-store'
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || '核验请求失败');
  return data;
}
function element(tag, text, className) { const node = document.createElement(tag); node.textContent = text; if (className) node.className = className; return node; }
function formatTimestamp(value) {
  if (typeof value === 'number' && Number.isFinite(value)) {
    const ms = value > 1e12 ? value : value * 1000;
    return new Date(ms).toISOString().replace('T', ' ').slice(0, 19) + 'Z';
  }
  return String(value);
}
function versionLabel(item) {
  const revision = /^revision-(\d+)$/.exec(item.snapshot_id.split('/').pop());
  return revision ? '版本 ' + revision[1] : '交接版本';
}
function clearVersion() {
  byId('version-details').hidden = true;
  byId('version-details').open = false;
  byId('detail-title').textContent = '已保存目标';
  byId('source-title').textContent = '原文查看';
  for (const id of ['version-label', 'selection-meta', 'source-meta', 'copy-status']) byId(id).textContent = '';
}
function choices() {
  const text = byId('filter').value.trim().toLocaleLowerCase();
  const items = library.filter(item => [item.task_id, item.snapshot_id, item.goal].join(' ').toLocaleLowerCase().includes(text));
  byId('bundles').replaceChildren(...items.map(item => {
    const button = element('button', '', 'bundle-choice'); button.type = 'button'; button.setAttribute('aria-pressed', String(item.id === selectedId));
    button.append(element('strong', item.goal || '此版本未记录有效目标'),
      element('p', versionLabel(item) + ' · ' + item.active_count + ' 项有效要求'));
    button.onclick = () => loadBundle(item.id); return button;
  }));
  if (!items.length) byId('bundles').append(element('p', library.length ? '没有匹配的交接版本。' : '本项目还没有保存 Bridge 交接包。', 'panel-caption'));
}
function requirements() {
  const target = byId('requirements'); target.replaceChildren(); if (!selected) return;
  const kinds = {goal:'目标',constraint:'约束',deliverable:'交付物'}, progress = {pending:'待处理',in_progress:'进行中',done:'记录为完成'};
  for (const row of selected.requirements.filter(row => byId('show-history').checked || row.status === 'active')) {
    const card = element('article', '', 'requirement' + (row.status === 'active' ? '' : ' superseded'));
    const heading = element('div', '', 'requirement-header');
    heading.append(element('strong', kinds[row.kind] || row.kind),
      element('span', row.status === 'active' ? progress[row.progress] || '状态未知' : '已替代'));
    card.append(heading);
    const info = element('details', '', 'source-details');
    info.append(element('summary', '要求详情'), element('p', row.id + ' · 修订 ' + row.revision +
      (row.superseded_by ? ' · 替代项 ' + row.superseded_by : '')));
    const hasBt = row.valid_from !== undefined && row.valid_from !== null
      || row.valid_to !== undefined && row.valid_to !== null
      || (typeof row.invalidated_by === 'string' && row.invalidated_by);
    if (hasBt) {
      const btBar = element('div', '', 'bitemporal-badges');
      if (row.valid_from !== undefined && row.valid_from !== null) btBar.append(element('span', 'valid_from: ' + formatTimestamp(row.valid_from), 'bt-pill'));
      if (row.valid_to !== undefined && row.valid_to !== null) btBar.append(element('span', 'valid_to: ' + formatTimestamp(row.valid_to), 'bt-pill invalidated'));
      else if (row.valid_from !== undefined && row.valid_from !== null) btBar.append(element('span', 'valid_to: 当前有效', 'bt-pill'));
      if (typeof row.invalidated_by === 'string' && row.invalidated_by) btBar.append(element('span', 'invalidated_by: ' + row.invalidated_by, 'bt-pill invalidated'));
      info.append(btBar);
    }
    card.append(element('h3', row.statement));
    if (row.acceptance) card.append(element('p', '验收约定：' + row.acceptance));
    if (row.source.quote) info.append(element('p', row.source.quote, 'quote'));
    if (row.source.path) {
      const source = element('button', '查看来源 · ' + row.source.path);
      source.onclick = () => loadSource(row.source.path);
      info.append(source);
    }
    card.append(info);
    target.append(card);
  }
  if (!target.childElementCount) target.append(element('p','此版本没有有效要求。','panel-caption'));
}
function setHmacBadge(label, tone, detailText, rawObj) {
  const badge = byId('hmac-badge');
  badge.textContent = label;
  badge.className = 'verify-pill ' + tone;
  byId('hmac-detail').textContent = detailText;
  const details = byId('hmac-raw-details');
  if (rawObj) {
    details.hidden = false;
    byId('hmac-raw').textContent = JSON.stringify(rawObj, null, 2);
  } else {
    details.hidden = true;
    byId('hmac-raw').textContent = '';
  }
}
// Receipt and signature checks may run concurrently. Invalidate both on
// every selection, even if the user returns to the same bundle ID.
let verifySeq = 0, hmacSeq = 0;
function resetVerifyPanel(enabled) {
  ++verifySeq;
  ++hmacSeq;
  byId('verify-hmac-btn').disabled = !enabled;
  byId('verify-receipt-btn').disabled = !enabled;
  byId('receipt-nli-notice').hidden = true;
  byId('receipt-verify-summary').hidden = true;
  byId('receipt-verify-summary').replaceChildren();
  byId('receipt-verify-list').replaceChildren();
  if (!enabled) setHmacBadge('待选择版本', 'neutral', '选中交接版本后可核验 S7 HMAC-SHA256 签名。', null);
}
async function verifyHmac(selectedBundleId, expectedGen = detailGeneration) {
  if (!selected || selectedBundleId !== selectedId || expectedGen !== detailGeneration) return;
  const seq = ++hmacSeq;
  const current = () => seq === hmacSeq && selectedBundleId === selectedId;
  const body = { bundle: selectedBundleId };
  const epoch = selected.expected_epoch ?? selected.epoch;
  if (epoch != null) body.expected_epoch = epoch;
  const btn = byId('verify-hmac-btn');
  btn.disabled = true;
  setHmacBadge('核验中…', 'neutral', '正在检查 S7 HMAC-SHA256 签名…', null);
  try {
    const res = await post('/api/bridge/verify-hmac', body);
    if (!current()) return;
    if (!res.signed) {
      setHmacBadge('未签名（历史包）', 'neutral', '未发现 bundle.hmac.json 签名文件；保留历史交接包只读兼容。', res);
    } else if (res.verified === true) {
      setHmacBadge('已签并验真', 'verified', `HMAC-SHA256 验签通过 · ${res.signature_file} · epoch ${res.epoch ?? '未知'}`, res);
    } else if (res.status === 'key_unavailable') {
      setHmacBadge('缺少本地密钥', 'unsupported', res.error || '发现签名文件，但工作区缺少本地 HMAC 密钥。', res);
    } else {
      setHmacBadge('验签失败', 'contradicted', res.error || 'HMAC-SHA256 签名不匹配或交接包已被篡改。', res);
    }
  } catch (error) {
    if (current()) {
      setHmacBadge('核验出错', 'contradicted', String(error), null);
      say('error', String(error));
    }
  } finally {
    if (current()) btn.disabled = false;
  }
}
async function verifyReceipt() {
  if (!selected || !selectedId) return;
  say('error', '');
  const raw = byId('receipt-input').value.trim();
  if (!raw) { say('error', '请先粘贴接收方 receipt.json 内容再执行 E1 机检。'); return; }
  let receipt;
  try { receipt = JSON.parse(raw); }
  catch (err) { say('error', 'receipt.json 格式无效：' + String(err)); return; }
  const selectedBundleId = selectedId, seq = ++verifySeq;
  const current = () => seq === verifySeq && selectedBundleId === selectedId;
  const btn = byId('verify-receipt-btn');
  btn.disabled = true;
  try {
    const res = await post('/api/bridge/verify-receipt', { bundle: selectedBundleId, receipt });
    if (!current()) return;
    const nliPill = byId('receipt-nli-notice');
    nliPill.hidden = false;
    if (res.nli_available) {
      nliPill.textContent = '双向 NLI 已启用';
      nliPill.className = 'verify-pill verified';
    } else {
      nliPill.textContent = '本地 NLI 未启用（仅确定性守卫；无法自动判定为 machine_verified）';
      nliPill.className = 'verify-pill unsupported';
    }
    const statusMap = {
      machine_verified: ['machine_verified · 机检通过', 'verified'],
      machine_unsupported: ['machine_unsupported · 证据不足/待核', 'unsupported'],
      machine_contradicted: ['machine_contradicted · 发现矛盾', 'contradicted']
    };
    const [statusLabel, statusTone] = statusMap[res.status] || [String(res.status || '未知'), 'neutral'];
    const summary = byId('receipt-verify-summary');
    summary.hidden = false;
    summary.replaceChildren(
      element('span', statusLabel, 'verify-pill ' + statusTone),
      element('span', `通过 ${res.counts?.verified ?? 0} · 待核 ${res.counts?.unsupported ?? 0} · 矛盾 ${res.counts?.contradicted ?? 0}`),
      element('span', '机检结果独立于 receiver_attested 自述 · auto_activate=' + String(Boolean(res.auto_activate_allowed)))
    );
    const list = byId('receipt-verify-list');
    list.replaceChildren();
    for (const item of res.requirements || []) {
      const card = element('article', '', 'verify-req-card');
      const head = element('div', '', 'verify-req-head');
      const vTone = item.verdict === 'verified' ? 'verified' : item.verdict === 'contradicted' ? 'contradicted' : 'unsupported';
      head.append(
        element('strong', item.id),
        element('span', 'rev ' + item.revision),
        element('span', item.verdict, 'verify-pill ' + vTone),
        element('span', item.reason || '')
      );
      card.append(head);
      if (item.guards && item.guards.length) {
        const gList = element('div', '', 'guard-list');
        for (const guard of item.guards) {
          const chip = element('div', '', 'guard-chip');
          chip.append(element('strong', guard.kind), document.createTextNode(guard.detail || ''));
          if (guard.expected !== null && guard.expected !== undefined || guard.observed !== null && guard.observed !== undefined) {
            const cmp = ` (期望: ${guard.expected ?? '—'} · 观测: ${guard.observed ?? '—'})`;
            chip.append(document.createTextNode(cmp));
          }
          gList.append(chip);
        }
        card.append(gList);
      }
      list.append(card);
    }
    if (!list.childElementCount) list.append(element('p', '当前作用域下没有可机检的有效要求。', 'panel-caption'));
  } catch (error) {
    if (current()) say('error', String(error));
  } finally {
    if (current()) btn.disabled = false;
  }
}
async function loadSource(name) {
  if (!selected) return; const generation = ++sourceGeneration, bundle = selectedId;
  say('error',''); byId('source-title').textContent = name; byId('source-content').textContent = '正在读取原文…'; byId('source-meta').textContent = '';
  try {
    const value = await read('/api/bridge/source',{bundle,file:name});
    if (generation !== sourceGeneration || bundle !== selectedId) return;
    byId('source-content').textContent = value.text;
    byId('source-meta').textContent = value.truncated ? '仅展示前 64 KiB 的脱敏原文；完整材料位于交接包路径。' : '按本次读取展示脱敏原文；历史资料需结合当前要求使用。';
    for (const button of byId('files').children) button.setAttribute('aria-pressed',String(button.textContent === name));
  } catch (error) { if (generation === sourceGeneration) { byId('source-content').textContent = '此材料当前不可读。'; say('error',String(error)); } }
}
async function loadBundle(id) {
  const generation = ++detailGeneration; ++sourceGeneration; selectedId = id; selected = null; clearVersion(); choices();
  byId('copy-resume').disabled = byId('copy-path').disabled = true;
  resetVerifyPanel(false);
  byId('goal').textContent = '正在读取选中的交接版本…'; byId('requirements').replaceChildren(); byId('files').replaceChildren(); byId('source-content').textContent = '选择材料查看脱敏原文。'; say('error','');
  try {
    const data = await read('/api/bridge/bundle',{bundle:id}); if (generation !== detailGeneration) return; selected = data;
    byId('detail-title').textContent = '已保存目标 · ' + versionLabel(data);
    byId('version-label').textContent = [data.task_id, data.snapshot_id, data.bundle_path].join(' · ');
    byId('version-details').hidden = false;
    byId('goal').textContent = data.goals.join('\n') || '此版本没有有效目标。';
    byId('selection-meta').textContent = `${data.active_count} 项有效要求 · ${data.superseded_count} 项历史要求`;
    byId('copy-resume').disabled = byId('copy-path').disabled = false; requirements();
    resetVerifyPanel(true);
    byId('files').replaceChildren(...data.files.map(name => { const button = element('button',name); button.onclick = () => loadSource(name); return button; }));
    verifyHmac(id, generation);
    const initial = ['START.md','STATE.md','state.md'].find(name => data.files.includes(name)); if (initial) await loadSource(initial);
  } catch (error) { if (generation === detailGeneration) { byId('goal').textContent = '所选版本当前不可读，请刷新档案。'; say('error',String(error)); } }
}
async function refresh() {
  const generation = ++refreshGeneration; byId('refresh').disabled = true; say('error','');
  try {
    const data = await read('/api/bridge/bundles'); if (generation !== refreshGeneration) return; library = data.items;
    byId('workspace').textContent = data.workspace.split(/[\\/]/).pop(); byId('bundle-count').textContent = library.length; choices();
    say('notice',[data.errors.length ? `${data.errors.length} 个交接账本暂不可读，其他版本仍可查看。` : '',data.truncated ? '目录已达到查看上限，当前列表有省略。' : ''].filter(Boolean).join(' '));
    if (selectedId && library.some(item => item.id === selectedId)) await loadBundle(selectedId);
    else if (!selectedId && library.length) await loadBundle(library[0].id);
    else if (selectedId) { ++detailGeneration; ++sourceGeneration; selected = null; selectedId = null; clearVersion(); byId('goal').textContent = '此前选择的版本已不可读。请重新选择。'; byId('requirements').replaceChildren(); byId('files').replaceChildren(); byId('source-content').textContent = ''; byId('copy-resume').disabled = byId('copy-path').disabled = true; resetVerifyPanel(false); }
  } catch (error) { say('error',String(error) + '。此前显示内容来自上次读取。'); }
  finally { if (generation === refreshGeneration) byId('refresh').disabled = false; }
}
async function copy(text) {
  try { await navigator.clipboard.writeText(text); byId('copy-status').textContent = '已复制到剪贴板。'; }
  catch { byId('copy-status').textContent = '浏览器未允许复制，请手动复制：' + text; }
}
byId('copy-resume').onclick = () => selected && copy('$context-bridge resume ' + JSON.stringify(selected.bundle_path));
byId('copy-path').onclick = () => selected && copy(selected.bundle_path);
byId('verify-hmac-btn').onclick = () => selectedId && verifyHmac(selectedId);
byId('verify-receipt-btn').onclick = verifyReceipt;
byId('show-history').onchange = requirements; byId('filter').oninput = choices; byId('refresh').onclick = refresh;
const keepAlive = setInterval(() => { if (document.visibilityState === 'visible') read('/api/bridge/bundles').catch(() => {}); },60000);
window.addEventListener('pagehide',() => clearInterval(keepAlive));
refresh();
