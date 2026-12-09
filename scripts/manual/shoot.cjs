// Drive headless Edge over CDP to capture the real Tuomin workbench UI.
//   node scripts/manual/shoot.cjs <temp dir> [name prefix ...]
// Standard batch (default): 01–12 plus 05b, 06c, 11b–11d on the standard instance.
// Name prefixes (e.g. `09 11b`) limit the run to matching shots.
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const args = process.argv.slice(2);
const N = args[0];
const ONLY = args.slice(1).filter(a => !a.startsWith('--'));
const ROOT = path.resolve(__dirname, '..', '..');
const data = path.join(N, 'manual-data');
const base = fs.readFileSync(path.join(data, 'instance.url'), 'utf8').trim().replace(/\/ui\/$/, '');
const token = fs.readFileSync(path.join(data, 'admin-token'), 'utf8').trim();
const seedFile = path.join(N, 'manual-seed.json');
const seed = fs.existsSync(seedFile) ? JSON.parse(fs.readFileSync(seedFile, 'utf8')) : {};
const OUT = path.join(N, 'shots');
fs.mkdirSync(OUT, { recursive: true });
const HOME = path.join(N, 'manual-home');
const sleep = ms => new Promise(r => setTimeout(r, ms));
const port = 9339;
const edge = spawn('/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge', [
  '--headless=new', `--remote-debugging-port=${port}`, `--user-data-dir=${path.join(N, 'edge-profile')}`,
  '--no-first-run', '--no-default-browser-check', '--hide-scrollbars', '--lang=zh-CN', '--window-size=1280,860', 'about:blank'], { stdio: 'ignore' });

let ws, nextId = 0; const pending = new Map();
function send(method, params = {}) {
  return new Promise((resolve, reject) => { const id = ++nextId; pending.set(id, { resolve, reject }); ws.send(JSON.stringify({ id, method, params })); });
}
async function evaluate(expr) {
  const r = await send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true });
  if (r.exceptionDetails) throw new Error('eval failed: ' + (r.exceptionDetails.exception && r.exceptionDetails.exception.description || expr.slice(0, 80)));
  return r.result.value;
}
async function waitFor(expr, timeout = 30000) {
  const end = Date.now() + timeout;
  while (Date.now() < end) { try { if (await evaluate(expr)) return true; } catch {} await sleep(150); }
  throw new Error('timeout waiting for ' + expr);
}
const now = Math.floor(Date.now() / 1000);
function snapshot(extra = {}) {
  return { idle_hours: 8, hotkeys: { enabled: true, redact: 'alt+cmd+d', refill: 'alt+cmd+r', redact_selection: 'ctrl+alt+d', redact_paste: 'f13', refill_paste: 'f14' },
    dictionary_source: 'workbench', onboarding_complete: true,
    session: { namespace_id: 'ns_demo', started_at: now - 3700, updated_at: now - 60, segment_count: 4, entity_count: 9 },
    dictionary_sources: [{ app_id: '', label: '不使用词典（仅规则识别）' }, { app_id: 'workbench', label: '本机工作台' }, { app_id: 'contract_review', label: '合同评审助手' }],
    hotkey_actions: { redact: '脱敏剪贴板', refill: '回填剪贴板', redact_selection: '脱敏选中文字', redact_paste: '选中脱敏并替换', refill_paste: '选中回填并替换' },
    hotkey_display: { redact: '⌥⌘D', refill: '⌥⌘R', redact_selection: '⌃⌥D', redact_paste: 'F13', refill_paste: 'F14' },
    accessibility: { available: true, trusted: false }, autostart: { available: true, enabled: true },
    hotkey_errors: {}, demo: false, dictionary_error: null,
    mcp_command: '/Applications/Tuomin.app/Contents/MacOS/tuomin-workbench --mcp-stdio', ...extra };
}
function bootstrap(native, extra) {
  // Same state the native window's bootstrap creates; the bridge is a stand-in.
  return `localStorage.setItem('tuomin_admin_token', ${JSON.stringify(token)});
  ${native ? `window.__tuominShell = true; const __snap = ${JSON.stringify(snapshot(extra))};
  window.pywebview = { api: { get_shell_settings: async () => __snap, save_shell_settings: async () => __snap,
    clipboard_action: async () => true, save_file: async () => ({cancelled: true}), reveal_file: async () => true,
    accessibility_action: async () => __snap.accessibility } };` : ''}`;
}
let scriptId = null;
async function open(native = true, extra = {}) {
  if (scriptId) await send('Page.removeScriptToEvaluateOnNewDocument', { identifier: scriptId });
  scriptId = (await send('Page.addScriptToEvaluateOnNewDocument', { source: bootstrap(native, extra) })).identifier;
  await setSize(1280, 860);
  await send('Page.navigate', { url: base + '/ui/' });
  await waitFor(`document.readyState === 'complete' && !!document.querySelector('#tabs')`);
  await sleep(900);
}
async function setSize(width, height) {
  await send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 2, mobile: false });
}
async function tab(name) { await evaluate(`document.querySelector('#tabs button[data-tab="${name}"]').click(), true`); await sleep(700); }
const HOME_RE = HOME.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
async function tidy() {
  // Show the paths an installed copy shows (temp home → ~, dev command → app bundle).
  await evaluate(`(() => {
    const fixes = [[new RegExp(${JSON.stringify(HOME_RE)}, 'g'), '~'],
      [/\\/(?:Users|Volumes)\\/[^\\s"]*\\/\\.venv\\/bin\\/python \\/(?:Users|Volumes)\\/[^\\s"]*\\/packaging\\/launcher\\.py/g, '/Applications/Tuomin.app/Contents/MacOS/tuomin-workbench'],
      [/127\\.0\\.0\\.1:\\d{4,5}/g, '127.0.0.1:8765']];
    const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    for (let n; (n = walk.nextNode());) { let t = n.nodeValue; for (const [re, to] of fixes) t = t.replace(re, to); if (t !== n.nodeValue) n.nodeValue = t; }
    // A dev checkout on an external volume trips the "running from a disk image" hint; an installed copy does not.
    for (const el of document.querySelectorAll('body *')) if (el.children.length === 0 && el.textContent.startsWith('Tuomin 当前从磁盘映像或系统临时位置运行')) el.style.display = 'none';
    return true; })()`);
}
const wanted = name => !ONLY.length || ONLY.some(p => name.startsWith(p));
// shot(name, selector) clips one element; `to` extends the clip down to another element's bottom edge.
async function shot(name, selector, { pad = 16, full = false, height, to } = {}) {
  if (!wanted(name)) return;
  await tidy();
  if (full) {
    await setSize(1280, height || 860); await sleep(300);
    const { data } = await send('Page.captureScreenshot', { format: 'webp', quality: 92 });
    fs.writeFileSync(path.join(OUT, name + '.webp'), Buffer.from(data, 'base64'));
  } else {
    await setSize(1280, 3200); await sleep(350);
    const r = await evaluate(`(() => {
      const box = s => { const el = document.querySelector(s); if (!el) return null; const b = el.getBoundingClientRect(); return { x: b.left, y: b.top, r: b.right, b: b.bottom }; };
      const a = box(${JSON.stringify(selector)}); if (!a) return null;
      const z = ${JSON.stringify(to || null)} ? box(${JSON.stringify(to || '')}) : a; if (!z) return null;
      const x = Math.min(a.x, z.x), y = Math.min(a.y, z.y);
      return { x, y, w: Math.max(a.r, z.r) - x, h: Math.max(a.b, z.b) - y }; })()`);
    if (!r) throw new Error('missing ' + selector + (to ? ' / ' + to : ''));
    const clip = { x: Math.max(0, r.x - pad), y: Math.max(0, r.y - pad), width: r.w + pad * 2, height: Math.min(r.h + pad * 2, 3150), scale: 1 };
    const { data } = await send('Page.captureScreenshot', { format: 'webp', quality: 92, clip });
    fs.writeFileSync(path.join(OUT, name + '.webp'), Buffer.from(data, 'base64'));
    await setSize(1280, 860);
  }
  console.log('shot', name);
}
// Chromium fires input/change itself when files are set over CDP.
async function setFile(selector, file) {
  const { root } = await send('DOM.getDocument', { depth: -1 });
  const { nodeId } = await send('DOM.querySelector', { nodeId: root.nodeId, selector });
  await send('DOM.setFileInputFiles', { nodeId, files: [file] });
}
// group(g): run a step when any requested prefix overlaps its name prefix.
const group = g => !ONLY.length || ONLY.some(p => p.startsWith(g) || g.startsWith(p));
const anyWanted = (...names) => names.some(wanted);
async function setValue(selector, value, event = 'input') {
  await evaluate(`(() => { const el = document.querySelector(${JSON.stringify(selector)}); el.value = ${JSON.stringify(value)}; el.dispatchEvent(new Event(${JSON.stringify(event)})); return true; })()`);
}
async function click(selector) { await evaluate(`document.querySelector(${JSON.stringify(selector)}).click(), true`); }

async function standard() {
  // 1 home + 2 onboarding
  await open(true); await shot('01-home', null, { full: true });
  if (wanted('02-onboarding')) {
    await open(true, { onboarding_complete: false }); await waitFor(`document.querySelector('#shellOnboarding').open`); await sleep(400);
    await shot('02-onboarding', '#shellOnboarding', { pad: 0 });
  }

  await open(true);
  // 3 text redaction
  if (wanted('03-try')) {
    await tab('try');
    await click('[data-sample="contract"]'); await sleep(300);
    await click('#t_run');
    await waitFor(`/<[A-Z_]+_\\d{3}>/.test(document.querySelector('#t_after').textContent)`);
    await sleep(500); await shot('03-try', '#tab-try');
  }

  // 4 file redaction (parse + egress panel)
  if (wanted('04-files')) {
    await tab('files');
    await setFile('#f_file', path.resolve(ROOT, 'demo/samples/synthetic-contract.docx'));
    await setValue('#f_app', 'workbench', 'change');
    await click('#f_run');
    await waitFor(`/<[A-Z_]+_\\d{3}>/.test(document.querySelector('#f_out').textContent)`, 60000);
    await sleep(600); await shot('04-files', '#tab-files .card');
  }

  // 5 file refill; 5b an AI-made PPT from the xlsx task: candidates (推荐) + variant spelling to confirm
  if (group('05')) {
    await tab('refill'); await sleep(500); await shot('05-refill', '#tab-refill .card');
    if (wanted('05b-refill-derived')) {
      await setFile('#r_derived', seed.derived_file);
      await waitFor(`!!document.querySelector('#r_derived_candidates .derived-tag')`);
      await sleep(300);
      await click('#r_derived_run');
      await waitFor(`!document.querySelector('#r_derived_confirm_row').hidden`);
      await sleep(400); await shot('05b-refill-derived', '#r_derived_card');
    }
  }

  // 6 answer refill (document task), 6b (agent session), 6c (placeholders the AI rewrote)
  const contract = seed.tasks['synthetic-contract.docx'];
  if (group('06')) {
    await tab('answer');
    await waitFor(`Array.from(document.querySelector('#an_task').options).some(o => o.value === ${JSON.stringify(contract)})`);
    if (anyWanted('06-answer', '06b-answer-agent')) {
      const answer = '审阅结论：<ORG_001> 与 <ORG_002> 签订的合同 <CONTRACT_ID_001>（金额 <AMOUNT_001>）付款条款基本完整。建议由 <PERSON_001> 在签署前补充验收标准，并与 <PERSON_002> 确认违约责任。';
      await evaluate(`(document.querySelector('#an_task').value = ${JSON.stringify(contract)}, document.querySelector('#an_text').value = ${JSON.stringify(answer)}, document.querySelector('#an_text').dispatchEvent(new Event('input')), true)`);
      await click('#an_run');
      await waitFor(`document.querySelector('#an_out').textContent.includes('虚构星橙工程有限公司')`);
      await sleep(400); await shot('06-answer', '#tab-answer .card');
      const agentAnswer = '要点：' + seed.agent_masked[0].replace('请审阅：', '') + ' 需要在 30 日内由 <PERSON_002> 书面确认付款节点。';
      await evaluate(`(document.querySelector('#an_task').value = 'agent:' + ${JSON.stringify(seed.session)}, document.querySelector('#an_text').value = ${JSON.stringify(agentAnswer)}, true)`);
      await click('#an_run');
      await waitFor(`document.querySelector('#an_out').textContent.includes('许星舟')`);
      await sleep(400); await shot('06b-answer-agent', '#tab-answer .card');
    }
    if (wanted('06c-answer-normalized')) {
      await open(true); await tab('answer');
      await waitFor(`Array.from(document.querySelector('#an_task').options).some(o => o.value === ${JSON.stringify(contract)})`);
      const broken = '审阅结论：＜ORG_001＞ 与 <org_002> 签订的合同 <CONTRACT_ID_001>（金额 <AMOUNT_001>）付款条款基本完整。建议由 【PERSON_001】 在签署前补充验收标准。';
      await evaluate(`(document.querySelector('#an_task').value = ${JSON.stringify(contract)}, document.querySelector('#an_text').value = ${JSON.stringify(broken)}, document.querySelector('#an_text').dispatchEvent(new Event('input')), true)`);
      await click('#an_run');
      await waitFor(`document.querySelector('#an_confirm_row').style.display !== 'none' && document.querySelector('#an_diff').textContent.includes('写法')`);
      await sleep(400); await shot('06c-answer-normalized', '#tab-answer .card');
    }
  }

  // 7 preview with unlocked mapping
  if (wanted('07-preview')) {
    await tab('preview');
    await waitFor(`Array.from(document.querySelector('#pv_task').options).some(o => o.value === ${JSON.stringify(contract)})`);
    await evaluate(`(document.querySelector('#pv_task').value = ${JSON.stringify(contract)}, document.querySelector('#pv_task_unlock').click(), true)`);
    await sleep(1500); await shot('07-preview', '#tab-preview');
  }

  // 8 records
  if (wanted('08-records')) { await tab('records'); await sleep(900); await shot('08-records', '#tab-records .card'); }

  // 9 tools: agent card + self-test, endpoints, WorkBuddy
  if (group('09')) {
    await tab('onboard');
    await waitFor(`document.querySelectorAll('#agentClients .agent-client').length >= 5`);
    await click('#agentSelftest');
    await waitFor(`document.querySelector('#agentSelftestOut').textContent.includes('自检通过') || document.querySelector('#agentSelftestOut').textContent.includes('未通过')`, 90000);
    await sleep(500); await shot('09-agents', '#agentCard');
    await shot('09b-endpoints', '#integrationEndpoints');
    await evaluate(`(document.querySelector('#w_app').closest('.card').id = 'wbCard', true)`);
    await evaluate(`(() => { const s = document.querySelector('#w_app'); if (Array.from(s.options).some(o => o.value === 'wb_project')) s.value = 'wb_project'; return true; })()`);
    await click('#w_status');
    await waitFor(`document.querySelector('#w_result table') !== null || document.querySelector('#w_gateway').textContent.includes('未找到')`);
    await sleep(400);
    await shot('09c-workbuddy', '#wbCard');
  }

  // 10 dictionary: entries, import preview, learn
  if (group('10')) {
    await tab('dict');
    await setValue('#dictApp', 'workbench', 'change');
    await waitFor(`document.querySelector('#dictArea table') !== null`);
    await evaluate(`(document.querySelector('#di_text').value = ${JSON.stringify('虚构北辰物流有限公司,供应商,北辰物流\n周若川,人名\n滨江示范园区改造项目,项目,滨江一期\n市,单位\n海岳,ORG')}, true)`);
    await click('#di_preview');
    await waitFor(`document.querySelector('#di_rows table') !== null`);
    await sleep(300); await shot('10-dict-import', '#dictImportCard');
    const memo = seed.tasks['采购备忘.txt'];
    await waitFor(`Array.from(document.querySelector('#dl_task').options).some(o => o.value === ${JSON.stringify(memo)})`);
    await evaluate(`(document.querySelector('#dl_task').value = ${JSON.stringify(memo)}, document.querySelector('#dl_find').click(), true)`);
    await waitFor(`document.querySelector('#dl_rows table') !== null || document.querySelector('#dl_msg').textContent.includes('没有')`);
    await sleep(300); await shot('10b-dict-learn', '#dictLearnCard');
    await evaluate(`(document.querySelector('#dictArea').closest('.card').id = 'dictEntriesCard', true)`);
    await shot('10c-dict-entries', '#dictEntriesCard');
  }

  // 11 apps + rule assistant
  if (group('11')) {
    await tab('apps');
    await waitFor(`!!document.querySelector('#rule_keep input') && !!document.querySelector('#rule_current table')`);
    await sleep(800); await shot('11-apps', '#tab-apps');
    if (anyWanted('11b-rules-template', '11c-rules-try')) {
      // Template: also keep 职务, then preview the change.
      await evaluate(`(() => { const b = document.querySelector('#rule_keep [data-rule-keep="ROLE_TITLE"]'); if (b && !b.checked) b.click(); return true; })()`);
      await click('#rule_tpl_preview');
      await waitFor(`!document.querySelector('#rule_preview').hidden && !!document.querySelector('#rule_diff table')`);
      await evaluate(`(() => { const t = document.querySelector('#rule_try_text'); t.previousElementSibling.previousElementSibling.id = 'ruleTryHead'; return true; })()`);
      await sleep(400); await shot('11b-rules-template', '.rule-ways', { to: '#rule_warnings' });
      const sample = '星橙项目周报：虚构星橙工程有限公司与虚构云帆技术有限公司于2026年3月15日签订合同 DEMO-2026-001，金额人民币128000元。项目经理许星舟，电话13800138000。';
      await setValue('#rule_try_text', sample);
      await click('#rule_try');
      await waitFor(`!document.querySelector('#rule_try_out').hidden && document.querySelector('#rule_try_candidate').textContent.length > 0`);
      // Tick every relaxed item so 「确认生效」 shows its ready state.
      await evaluate(`(document.querySelectorAll('#rule_diff [data-rule-confirm]').forEach(b => { if (!b.checked) b.click(); }), true)`);
      await sleep(400); await shot('11c-rules-try', '#ruleTryHead', { to: '.rule-apply-row' });
    }
    if (wanted('11d-rules-ai')) {
      await open(true); await tab('apps');
      await waitFor(`!!document.querySelector('#rule_keep input') && !document.querySelector('#rule_copy_prompt').disabled`);
      await waitFor(`document.querySelector('#rule_prompt_state').textContent.includes('就绪')`);
      // Keep the real clipboard untouched: the page's copy path reports success without writing it.
      await evaluate(`(document.execCommand = () => true, true)`);
      await click('#rule_copy_prompt');
      await waitFor(`document.querySelector('#rule_prompt_state').textContent.includes('已复制')`);
      const catalog = await (await fetch(base + '/admin/rules/catalog', { headers: { 'x-tuomin-admin-token': token } })).json();
      const files = catalog.targets.find(t => t.key === 'files');
      const draft = '好的，根据你的回答，草案如下：\n\n```json\n' + JSON.stringify({
        format: 'tuomin-rule-draft-v1', target: 'files', base_version: files.base_version,
        actions: { AMOUNT: 'keep', DATE: 'keep', ROLE_TITLE: 'keep', INTERNAL_OPINION: 'block' },
        note: '按你的回答：金额、日期和职务保留明文给 AI 分析；单位、人名、编号和联系方式仍然替换；内部意见替换并禁止外发。' }, null, 2) + '\n```';
      await setValue('#rule_draft', draft);
      await click('#rule_draft_preview');
      await waitFor(`!document.querySelector('#rule_preview').hidden && !!document.querySelector('#rule_diff table')`);
      await sleep(400); await shot('11d-rules-ai', '.rule-ways', { to: '#rule_note' });
    }
  }
  if (wanted('12-settings')) { await tab('settings'); await sleep(900); await shot('12-settings', '#shellSettings'); }
}

async function main() {
  let target;
  for (let i = 0; i < 100; i++) { try { target = (await (await fetch(`http://127.0.0.1:${port}/json/list`)).json()).find(t => t.type === 'page'); if (target) break; } catch {} await sleep(150); }
  ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise(r => ws.addEventListener('open', r));
  ws.addEventListener('message', e => { const m = JSON.parse(e.data); if (m.id && pending.has(m.id)) { const p = pending.get(m.id); pending.delete(m.id); m.error ? p.reject(new Error(m.error.message)) : p.resolve(m.result); } });
  await send('Page.enable'); await send('Runtime.enable'); await send('DOM.enable');
  await send('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-color-scheme', value: 'light' }] });
  await send('Page.setDownloadBehavior', { behavior: 'deny' }).catch(() => {});
  // Dialogs (confirm/alert) never block the run: dismiss them.
  ws.addEventListener('message', e => { const m = JSON.parse(e.data); if (m.method === 'Page.javascriptDialogOpening') send('Page.handleJavaScriptDialog', { accept: false }).catch(() => {}); });
  await standard();
  console.log('done');
}
main().catch(e => { console.error(e); process.exitCode = 1; }).finally(() => { try { ws && ws.close(); } catch {} edge.kill(); });
