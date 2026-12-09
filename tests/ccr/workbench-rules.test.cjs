const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const staticDir = path.join(__dirname, '../../src/tuomin_gateway/service/static');
const html = fs.readFileSync(path.join(staticDir, 'index.html'), 'utf8');
const shellScript = fs.readFileSync(path.join(staticDir, 'shell-ui.js'), 'utf8');
const helpers = require(path.join(staticDir, 'shell-ui.js'));

function extract(name) {
  const start = html.indexOf('function ' + name + '(');
  assert.ok(start >= 0, name);
  let depth = 0, i = html.indexOf('{', start);
  for (; i < html.length; i++) { if (html[i] === '{') depth++; else if (html[i] === '}' && --depth === 0) break; }
  return html.slice(start, i + 1);
}
const ruleSection = html.slice(html.indexOf('// --- rule assistant: 规则助手 ---'), html.indexOf('// --- 词典：批量导入'));
const unescape = s => s.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
const camel = s => s.replace(/-([a-z])/g, (_, c) => c.toUpperCase());

// Minimal DOM: innerHTML keeps the string and exposes elements carrying data-rule-* attributes as children.
function harness({demo = false, routes = {}, execCopy = true, clipboard = 'ok'} = {}) {
  const elements = new Map(), requests = [], toasts = [], copies = [];
  let refreshes = 0;
  function element() {
    const handlers = {};
    let markup = '';
    return {value:'', textContent:'', hidden:false, disabled:false, checked:false, dataset:{}, style:{}, options:[], children:[],
      get innerHTML() { return markup; },
      set innerHTML(v) {
        markup = String(v); this.options = []; this.children = [];
        for (const m of markup.matchAll(/<(input|button)\b([^>]*)>/g)) {
          const child = element(), attrs = m[2];
          for (const a of attrs.matchAll(/data-([a-z-]+)="([^"]*)"/g)) child.dataset[camel(a[1])] = unescape(a[2]);
          child.checked = /\bchecked\b/.test(attrs); child.disabled = /\bdisabled\b/.test(attrs); child.attrs = attrs;
          this.children.push(child);
        }
      },
      appendChild(o) { this.options.push(o); if (this.options.length === 1) this.value = o.value; },
      addEventListener(type, fn) { (handlers[type] ||= []).push(fn); },
      fire(type) { for (const fn of handlers[type] || []) fn(); },
      setAttribute() {}, remove() {}, focus() { this.focused = true; }, select() { this.selected = true; }, scrollIntoView() {}};
  }
  const $ = sel => { if (!elements.has(sel)) elements.set(sel, element()); return elements.get(sel); };
  const $$ = sel => {
    const m = sel.match(/^(#[\w-]+) \[data-([a-z-]+)\]$/);
    if (!m) return [];
    return $(m[1]).children.filter(c => Object.hasOwn(c.dataset, camel(m[2])));
  };
  const api = async (method, route, body) => {
    requests.push({method, route, body});
    const key = method + ' ' + route.split('?')[0];
    const handler = routes[key];
    if (!handler) throw Object.assign(new Error('未模拟的接口 ' + key), {status:404, code:''});
    return typeof handler === 'function' ? handler(body, route) : handler;
  };
  const window = {__tuominDemo: demo};
  const document = {body:{appendChild() {}}, createElement: () => element(),
    execCommand: cmd => { copies.push(['exec', cmd]); return execCopy; }};
  const navigator = {clipboard:{writeText: text => { copies.push(['clipboard', text]); return clipboard === 'ok' ? Promise.resolve() : Promise.reject(new Error('denied')); }}};
  const context = vm.createContext({window, document, navigator, $, $$, api, TuominShellHelpers: helpers, TextEncoder,
    toast: msg => toasts.push(msg), refreshAll: () => { refreshes++; },
    Option: function (label, value) { this.textContent = label; this.value = value; }, console});
  vm.runInContext(extract('esc') + '\n' + extract('highlightPH') + '\n' + ruleSection, context);
  return {$, $$, context, window, requests, toasts, copies, run: code => vm.runInContext(code, context), get refreshes() { return refreshes; }};
}
const plain = v => JSON.parse(JSON.stringify(v));
async function settle() { for (let n = 0; n < 10; n++) await new Promise(r => setImmediate(r)); }

const EVIL = '<img src=x onerror=alert(1)>';
function catalog() {
  return {
    catalog: [
      {label:'ORG', name:'单位名称', dimension:'entity', sources:['ner','dictionary'], keep_allowed:true, hint:'主体'},
      {label:'AMOUNT', name:'金额', dimension:'data', sources:['rules'], keep_allowed:true},
      {label:'DATE', name:'日期', dimension:'data', sources:['rules'], keep_allowed:true},
      {label:'COURT', name:EVIL, dimension:'public', sources:['dictionary'], keep_allowed:true, hint:'"><b>x</b>'},
      {label:'CREDENTIAL', name:'密钥口令', dimension:'locked', sources:['rules'], keep_allowed:false},
    ],
    templates: [{key:'entity_link', name:'只断开单位关联', keep_options:['AMOUNT','DATE','COURT'], default_keep:['AMOUNT','COURT']}],
    targets: [
      {key:'files', label:'文件工作台与剪贴板', apps:['workbench','clipboard'], base_version:'base000000a1', current:{ORG:'replace', AMOUNT:'replace', DATE:'replace', COURT:'keep', CREDENTIAL:'block', CUSTOM_X:'replace'}},
      {key:'agent', label:'AI 工具（MCP 智能体）', apps:['agent'], base_version:'base000000b2', current:{ORG:'replace'}},
    ],
  };
}
function preview(relaxed = ['AMOUNT', 'field:use_ner'], note = '保留金额。' + EVIL) {
  const diff = {labels:[
      {label:'AMOUNT', name:'金额', dimension:'data', before:'replace', after:'keep', change:'relaxed', custom:false},
      {label:'ORG', name:'单位名称', dimension:'entity', before:'replace', after:'replace', change:'same', custom:false},
      {label:'DATE', name:'日期', dimension:'data', before:'keep', after:'replace', change:'tightened', custom:false}],
    fields:[{field:'use_ner', before:true, after:false, change:'relaxed'}], relaxed, tightened:['DATE'], changed_count:3};
  return {draft_hash:'hash00000000abcd', base_version:'base000000a1', source:'template',
    apps:[{app_id:'workbench', diff}, {app_id:'clipboard', diff}], relaxed, warnings:[{code:'w', message:'组合反查' + EVIL}], note};
}
function tightenOnly() {
  const diff = {labels:[{label:'DATE', name:'日期', dimension:'data', before:'keep', after:'replace', change:'tightened'}], fields:[], relaxed:[], tightened:['DATE'], changed_count:1};
  return {draft_hash:'hash00000000beef', base_version:'base000000a1', source:'draft', apps:[{app_id:'workbench', diff}], relaxed:[], warnings:[], note:''};
}
function standardRoutes(extra = {}) {
  return {'GET /admin/rules/catalog': catalog(), 'GET /admin/rules/prompt': {prompt:'提示词正文', base_version:'base000000a1', self_check:{hits:0}},
    'GET /admin/rules/history': [], 'POST /admin/rules/preview': preview(), ...extra};
}

test('rule verbs and dimensions are translated, unknown values fall back safely', () => {
  assert.equal(helpers.ruleVerbText('replace'), '替换');
  assert.equal(helpers.ruleVerbText('keep'), '保留明文');
  assert.match(helpers.ruleVerbText('block'), /禁止外发/);
  assert.equal(helpers.ruleVerbText('depends'), '视风险而定');
  assert.equal(helpers.ruleVerbText(null), '—');
  assert.equal(helpers.ruleVerbText({verb:'replace', generalized:true}), '替换（泛化）');
  assert.equal(helpers.ruleVerbText('toString'), 'toString');
  assert.equal(helpers.ruleDimensionName('entity'), '主体');
  assert.equal(helpers.ruleDimensionName('identifier'), '能反查主体的标识');
  assert.equal(helpers.ruleDimensionName('locked'), '锁定');
  assert.equal(helpers.ruleDimensionName('data'), '业务数据');
  assert.equal(helpers.ruleDimensionName('public'), '公开信息');
  assert.equal(helpers.ruleDimensionName('semantic'), '内部判断');
  assert.equal(helpers.ruleDimensionName('constructor'), '自定义');
  assert.equal(helpers.ruleDimensionName(undefined), '自定义');
});

test('relaxed confirmation requires every relaxed item and fails closed on bad input', () => {
  assert.equal(helpers.ruleRelaxedConfirmed([], new Set()), true);
  assert.equal(helpers.ruleRelaxedConfirmed(['AMOUNT', 'field:use_ner'], new Set(['AMOUNT'])), false);
  assert.equal(helpers.ruleRelaxedConfirmed(['AMOUNT', 'field:use_ner'], new Set(['AMOUNT', 'field:use_ner', 'X'])), true);
  assert.equal(helpers.ruleRelaxedConfirmed(['AMOUNT'], ['AMOUNT']), true);
  assert.equal(helpers.ruleRelaxedConfirmed(['AMOUNT'], null), false);
  assert.equal(helpers.ruleRelaxedConfirmed(undefined, new Set(['AMOUNT'])), false);
  assert.equal(helpers.ruleRelaxedConfirmed('AMOUNT', new Set(['AMOUNT'])), false);
});

test('diff rows keep changed labels and fields, relaxed first, server relaxed list wins', () => {
  const rows = helpers.ruleDiffRows({labels:[
      {label:'DATE', name:'日期', dimension:'data', before:'keep', after:'replace', change:'tightened'},
      {label:'ORG', name:'单位名称', dimension:'entity', before:'replace', after:'replace', change:'same'},
      {label:'PERSON', name:'人名', dimension:'entity', before:'replace', after:'replace', change:'same'},
      {label:'DEPARTMENT_X', dimension:'', before:'replace', after:'keep', change:'relaxed', custom:true, warning:'强警告'},
      {label:'AMOUNT', name:'金额', dimension:'data', before:'replace', after:'keep', change:'relaxed'}],
    fields:[{field:'use_ner', before:true, after:false, change:'relaxed'}, {field:'scope', before:'document', after:'document', change:'same'}],
    relaxed:['AMOUNT', 'DEPARTMENT_X', 'field:use_ner', 'PERSON']});
  assert.deepEqual(rows.map(r => r.key), ['PERSON', 'DEPARTMENT_X', 'AMOUNT', 'field:use_ner', 'DATE']);
  const by = Object.fromEntries(rows.map(r => [r.key, r]));
  assert.equal(by.PERSON.relaxed, true, 'a row the server lists as relaxed must be confirmed even if marked same');
  assert.equal(by.AMOUNT.dimensionName, '业务数据');
  assert.equal(by.AMOUNT.beforeText, '替换'); assert.equal(by.AMOUNT.afterText, '保留明文');
  assert.equal(by.DEPARTMENT_X.custom, true); assert.equal(by.DEPARTMENT_X.dimensionName, '自定义'); assert.equal(by.DEPARTMENT_X.warning, '强警告');
  assert.equal(by['field:use_ner'].kind, 'field'); assert.equal(by['field:use_ner'].relaxed, true);
  assert.equal(by['field:use_ner'].beforeText, '开'); assert.equal(by['field:use_ner'].afterText, '关');
  assert.equal(by.DATE.relaxed, false); assert.equal(by.DATE.change, 'tightened');
  assert.deepEqual(helpers.ruleDiffRows(null), []);
  assert.deepEqual(helpers.ruleDiffRows({labels:'x', fields:[null, 3]}), []);
});

test('diff table escapes server text and gives each relaxed row a confirmation box', () => {
  const rows = helpers.ruleDiffRows({labels:[{label:'X_"Y', name:EVIL, dimension:'data', before:'replace', after:'keep', change:'relaxed', warning:'<script>w</script>'}], fields:[], relaxed:[]});
  const out = helpers.ruleDiffHtml(rows);
  assert.ok(!out.includes('<img') && !out.includes('<script>'));
  assert.match(out, /&lt;img src=x onerror=alert\(1\)&gt;/);
  assert.match(out, /data-rule-confirm="X_&quot;Y"/);
  assert.match(out, /class="rule-relaxed"/);
  assert.match(helpers.ruleDiffHtml([]), /没有变化/);
});

test('page structure: rule assistant card sits at the top of apps tab, apply starts disabled and demo disables it', () => {
  const apps = html.slice(html.indexOf('<section class="tab" id="tab-apps">'), html.indexOf('</section>', html.indexOf('id="tab-apps"')));
  assert.ok(apps.indexOf('id="ruleCard"') >= 0 && apps.indexOf('id="ruleCard"') < apps.indexOf('新建或更新应用'));
  for (const id of ['rule_target', 'rule_current', 'rule_keep', 'rule_tpl_preview', 'rule_copy_prompt', 'rule_prompt_text', 'rule_draft', 'rule_draft_preview',
    'rule_preview', 'rule_diff', 'rule_note', 'rule_warnings', 'rule_try_text', 'rule_try', 'rule_try_current', 'rule_try_candidate', 'rule_apply', 'rule_history', 'rule_rb_confirm'])
    assert.match(apps, new RegExp('id="' + id + '"'), id);
  assert.match(apps, /<button class="btn" id="rule_apply" disabled>确认生效<\/button>/);
  assert.match(apps, /<button class="btn danger sm" id="rule_rb_confirm" disabled>/);
  assert.match(apps, /<textarea id="rule_prompt_text" readonly hidden/);
  const mode = shellScript.slice(shellScript.indexOf('function applyShellMode()'), shellScript.indexOf('async function refreshNative()'));
  assert.match(mode, /'#rule_apply'/); assert.match(mode, /'#rule_rb_confirm'/); assert.match(mode, /data-rule-rollback/);
  assert.match(html, /refreshAll\(\) \{[\s\S]*?ruleLoad\(\);/);
});

test('loading renders the current rules escaped and prefetches the prompt for the selected target', async () => {
  const h = harness({routes:standardRoutes()});
  await h.run('ruleLoad()'); await settle();
  assert.equal(h.$('#rule_target').value, 'files');
  const current = h.$('#rule_current').innerHTML;
  assert.ok(!current.includes('<img') && !current.includes('<b>x</b>'));
  assert.match(current, /单位名称：替换/); assert.match(current, /密钥口令：替换并禁止外发/); assert.match(current, /CUSTOM_X：替换/); assert.match(current, /自定义/);
  assert.match(h.$('#rule_target_apps').textContent, /workbench、clipboard/);
  assert.deepEqual(h.$$('#rule_keep [data-rule-keep]').map(b => [b.dataset.ruleKeep, b.checked]), [['AMOUNT', true], ['DATE', false], ['COURT', true]]);
  assert.ok(!h.$('#rule_keep').innerHTML.includes('<img'));
  const prompt = h.requests.find(r => r.route.startsWith('/admin/rules/prompt'));
  assert.equal(prompt.route, '/admin/rules/prompt?target=files');
  assert.ok(h.requests.some(r => r.route === '/admin/rules/history?target=files&limit=20'));
  assert.match(h.$('#rule_prompt_state').textContent, /已就绪/);
  assert.equal(h.$('#rule_apply').disabled, true);
});

test('copy prompt writes synchronously and falls back to a selected read-only box', async () => {
  const ok = harness({routes:standardRoutes()});
  await ok.run('ruleLoad()'); await settle();
  ok.run('ruleCopyPrompt()');
  assert.deepEqual(ok.copies, [['exec', 'copy']]);
  assert.match(ok.$('#rule_prompt_state').textContent, /已复制/);

  const fail = harness({routes:standardRoutes(), execCopy:false, clipboard:'deny'});
  await fail.run('ruleLoad()'); await settle();
  fail.run('ruleCopyPrompt()');
  assert.deepEqual(fail.copies.map(c => c[0]), ['exec', 'clipboard'], 'both writes start inside the click');
  await settle();
  const box = fail.$('#rule_prompt_text');
  assert.equal(box.hidden, false); assert.equal(box.value, '提示词正文'); assert.equal(box.selected, true);
  assert.match(fail.$('#rule_prompt_state').textContent, /手动复制/);

  const pending = harness({routes:{...standardRoutes(), 'GET /admin/rules/prompt': () => new Promise(() => {})}});
  await pending.run('ruleLoad()'); await settle();
  pending.run('ruleCopyPrompt()');
  assert.equal(pending.copies.length, 0); assert.match(pending.toasts.at(-1), /还在准备/);
});

test('template preview requires every relaxed item to be ticked before apply, then sends the confirmation', async () => {
  let applied = null;
  const h = harness({routes:standardRoutes({'POST /admin/rules/apply': body => { applied = body; return {status:'ok', history_id:'h1', base_version:'new', note:'已打开的代理会话仍用旧规则，新建会话后生效'}; }})});
  await h.run('ruleLoad()'); await settle();
  await h.run('rulePreview("template")');
  const sent = plain(h.requests.find(r => r.route === '/admin/rules/preview').body);
  assert.deepEqual(sent, {target:'files', template:{keep:['AMOUNT', 'COURT']}});
  assert.equal(h.$('#rule_preview').hidden, false);
  const diff = h.$('#rule_diff').innerHTML, note = h.$('#rule_note').innerHTML, warn = h.$('#rule_warnings').innerHTML;
  for (const out of [diff, note, warn]) assert.ok(!out.includes('<img'), out);
  assert.match(note, /仅供参考/); assert.match(note, /保留金额。&lt;img/);
  assert.match(diff, /有 2 项放宽/); assert.match(diff, /应用：workbench/); assert.match(diff, /应用：clipboard/);
  assert.equal(h.$('#rule_apply').disabled, true);
  const boxes = h.$$('#rule_diff [data-rule-confirm]');
  assert.deepEqual([...new Set(boxes.map(b => b.dataset.ruleConfirm))].sort(), ['AMOUNT', 'field:use_ner']);
  const amount = boxes.find(b => b.dataset.ruleConfirm === 'AMOUNT');
  amount.checked = true; amount.onchange();
  assert.equal(boxes.filter(b => b.dataset.ruleConfirm === 'AMOUNT').every(b => b.checked), true, 'same item in both app tables stays in sync');
  assert.equal(h.$('#rule_apply').disabled, true);
  assert.match(h.$('#rule_apply_hint').textContent, /1 项放宽/);
  await h.run('ruleApply()');
  assert.equal(applied, null, 'apply must not be sent with unconfirmed relaxations');
  const ner = boxes.find(b => b.dataset.ruleConfirm === 'field:use_ner');
  ner.checked = true; ner.onchange();
  assert.equal(h.$('#rule_apply').disabled, false);
  await h.run('ruleApply()');
  assert.deepEqual(plain(applied), {target:'files', template:{keep:['AMOUNT', 'COURT']}, draft_hash:'hash00000000abcd', base_version:'base000000a1', confirm_relaxed:['AMOUNT', 'field:use_ner']});
  assert.match(h.$('#rule_msg').textContent, /新建会话后生效/);
  assert.match(h.toasts.at(-1), /新建会话后生效/);
  assert.equal(h.refreshes, 1);
  assert.equal(h.$('#rule_preview').hidden, true); assert.equal(h.$('#rule_apply').disabled, true);
});

test('draft preview, edits after preview and target switches invalidate the confirmation', async () => {
  const h = harness({routes:standardRoutes({'POST /admin/rules/preview': tightenOnly()})});
  await h.run('ruleLoad()'); await settle();
  await h.run('rulePreview("draft")');
  assert.match(h.toasts.at(-1), /粘贴/);
  h.$('#rule_draft').value = '```json\n{"format":"tuomin-rule-draft-v1"}\n```';
  await h.run('rulePreview("draft")');
  assert.deepEqual(plain(h.requests.filter(r => r.route === '/admin/rules/preview').at(-1).body), {target:'files', draft:'```json\n{"format":"tuomin-rule-draft-v1"}\n```'});
  assert.equal(h.$('#rule_apply').disabled, false, 'no relaxations means nothing to tick');
  assert.equal(h.$('#rule_note').innerHTML, '');
  h.$('#rule_draft').value += ' '; h.$('#rule_draft').fire('input');
  assert.equal(h.$('#rule_apply').disabled, true);
  await h.run('rulePreview("draft")');
  assert.equal(h.$('#rule_apply').disabled, false);
  h.$('#rule_target').value = 'agent'; h.$('#rule_target').onchange(); await settle();
  assert.equal(h.$('#rule_apply').disabled, true);
  assert.ok(h.requests.some(r => r.route === '/admin/rules/prompt?target=agent'));
  h.$('#rule_draft').value = 'x'.repeat(33 * 1024);
  const before = h.requests.length;
  await h.run('rulePreview("draft")');
  assert.equal(h.requests.length, before); assert.match(h.toasts.at(-1), /32 KB/);
});

test('demo mode keeps apply disabled even after every relaxation is confirmed', async () => {
  const h = harness({demo:true, routes:standardRoutes()});
  await h.run('ruleLoad()'); await settle();
  await h.run('rulePreview("template")');
  for (const b of h.$$('#rule_diff [data-rule-confirm]')) { b.checked = true; b.onchange(); }
  assert.equal(h.$('#rule_apply').disabled, true);
  assert.match(h.$('#rule_apply_hint').textContent, /演示模式/);
  await h.run('ruleApply()');
  assert.ok(!h.requests.some(r => r.route === '/admin/rules/apply'));
});

test('stale base on apply drops the preview and reloads the catalog', async () => {
  const h = harness({routes:standardRoutes({'POST /admin/rules/preview': tightenOnly(), 'POST /admin/rules/apply': () => { throw Object.assign(new Error('规则在预览之后被改过'), {status:409, code:'stale_base'}); }})});
  await h.run('ruleLoad()'); await settle();
  await h.run('rulePreview("template")');
  const loads = h.requests.filter(r => r.route === '/admin/rules/catalog').length;
  await h.run('ruleApply()'); await settle();
  assert.match(h.$('#rule_msg').textContent, /未生效/);
  assert.equal(h.$('#rule_preview').hidden, true);
  assert.equal(h.requests.filter(r => r.route === '/admin/rules/catalog').length, loads + 1);
});

test('try run shows both sides escaped and sends the previewed rule', async () => {
  const h = harness({routes:standardRoutes({'POST /admin/rules/try': {current:{redacted_text:'<ORG_001> 付款 <AMOUNT_001>', label_counts:{ORG:1, AMOUNT:1}}, candidate:{redacted_text:'<ORG_001> 付款 100 元' + EVIL, label_counts:{ORG:1}}}})});
  await h.run('ruleLoad()'); await settle();
  await h.run('ruleTry()'); assert.match(h.toasts.at(-1), /先预览/);
  await h.run('rulePreview("template")');
  h.$('#rule_try_text').value = '合成文本';
  await h.run('ruleTry()');
  assert.deepEqual(plain(h.requests.find(r => r.route === '/admin/rules/try').body), {target:'files', template:{keep:['AMOUNT', 'COURT']}, text:'合成文本'});
  assert.equal(h.$('#rule_try_out').hidden, false);
  assert.ok(!h.$('#rule_try_candidate').innerHTML.includes('<img'));
  assert.match(h.$('#rule_try_current').innerHTML, /&lt;AMOUNT_001&gt;/);
  assert.match(h.$('#rule_try_current_counts').innerHTML, /金额 <b>1<\/b>/);
  h.$('#rule_try_text').value = 'x'.repeat(20001);
  const before = h.requests.length; await h.run('ruleTry()'); assert.equal(h.requests.length, before);
});

test('history rollback previews with dry_run and needs confirmation of relaxed items', async () => {
  const bodies = [];
  const h = harness({routes:standardRoutes({
    'GET /admin/rules/history': [{history_id:'h_"1', ts:1764633600, target:'files', apps:['workbench'], source:'template', relaxed:['AMOUNT', 'field:use_ner'], tightened:[]}],
    'POST /admin/rules/rollback': body => { bodies.push(body); return body.dry_run ? preview(['AMOUNT']) : {status:'ok', history_id:'h2'}; }})});
  await h.run('ruleLoad()'); await settle();
  const hist = h.$('#rule_history').innerHTML;
  assert.match(hist, /模板/); assert.match(hist, /金额、本地识别模型/);
  const button = h.$$('#rule_history [data-rule-rollback]')[0];
  assert.equal(button.dataset.ruleRollback, 'h_"1');
  await button.onclick(); await settle();
  assert.deepEqual(plain(bodies[0]), {history_id:'h_"1', dry_run:true, confirm_relaxed:[]});
  assert.equal(h.$('#rule_rb_preview').hidden, false);
  assert.equal(h.$('#rule_rb_confirm').disabled, true);
  // The server lists only AMOUNT, but the use_ner row is relaxed too: both must be ticked.
  for (const b of h.$$('#rule_rb_diff [data-rule-confirm]').filter(b => b.dataset.ruleConfirm === 'AMOUNT')) { b.checked = true; b.onchange(); }
  assert.equal(h.$('#rule_rb_confirm').disabled, true);
  for (const b of h.$$('#rule_rb_diff [data-rule-confirm]')) { b.checked = true; b.onchange(); }
  assert.equal(h.$('#rule_rb_confirm').disabled, false);
  await h.run('ruleRollbackConfirm()');
  assert.deepEqual(plain(bodies[1]), {history_id:'h_"1', dry_run:false, confirm_relaxed:['AMOUNT', 'field:use_ner']});
  assert.equal(h.$('#rule_rb_preview').hidden, true);
  assert.equal(h.refreshes, 1);

  const demo = harness({demo:true, routes:standardRoutes({'GET /admin/rules/history': [{history_id:'h1', ts:1, apps:[], source:'draft'}]})});
  await demo.run('ruleLoad()'); await settle();
  assert.equal(demo.$$('#rule_history [data-rule-rollback]')[0].disabled, true);
});

test('saveApp patches existing apps and confirms before replacing a custom rule', async () => {
  function appHarness(entry, confirmAnswer) {
    const requests = [], confirms = [], el = new Map();
    const $ = id => { if (!el.has(id)) el.set(id, {value:''}); return el.get(id); };
    const api = async (method, route, body) => {
      requests.push({method, route, body});
      if (method === 'GET') { if (!entry) throw Object.assign(new Error('app 不存在'), {status:404, code:''}); return {app_id:'a', entry}; }
      return {};
    };
    const ctx = vm.createContext({$, api, toast() {}, refreshAll() {}, confirm: msg => { confirms.push(msg); return confirmAnswer; }});
    vm.runInContext('async ' + extract('saveApp'), ctx);
    $('#a_id').value = 'my app'; $('#a_sens').value = 'strict';
    return {requests, confirms, $, save: () => vm.runInContext('saveApp()', ctx)};
  }
  const inline = appHarness({profile:{name:'rule_assistant', action:{}}, dictionary:'dictionaries/x.json', name:'旧名'}, true);
  inline.$('#a_name').value = '新名';
  await inline.save();
  assert.equal(inline.confirms[0], '该应用使用自定义规则，改敏感级会替换它，继续？');
  assert.deepEqual(plain(inline.requests.at(-1)), {method:'PATCH', route:'/admin/apps/my%20app', body:{sensitivity:'strict', name:'新名', profile:null}});

  const cancelled = appHarness({profile:{name:'rule_assistant'}}, false);
  await cancelled.save();
  assert.ok(!cancelled.requests.some(r => r.method !== 'GET'));

  const plainApp = appHarness({sensitivity:'standard', dictionary:'dictionaries/x.json'}, true);
  await plainApp.save();
  assert.equal(plainApp.confirms.length, 0);
  assert.deepEqual(plain(plainApp.requests.at(-1)), {method:'PATCH', route:'/admin/apps/my%20app', body:{sensitivity:'strict'}});

  const fresh = appHarness(null, true);
  await fresh.save();
  assert.deepEqual(plain(fresh.requests.at(-1)), {method:'PUT', route:'/admin/apps/my%20app', body:{sensitivity:'strict', dictionary:'dictionaries/my app.json'}});
});

test('API errors carry the server code from string or object details', () => {
  const ctx = vm.createContext({});
  vm.runInContext(html.slice(html.indexOf('const ERROR_GUIDE = {'), html.indexOf('// Parser notices arrive')), ctx);
  assert.equal(vm.runInContext('errorCode({detail:{code:"stale_base", message:"规则已变化"}})', ctx), 'stale_base');
  assert.equal(vm.runInContext('errorCode({detail:"draft_changed: 草案变了"})', ctx), 'draft_changed');
  assert.match(vm.runInContext('explainError({detail:{code:"stale_base", message:"x"}}, 409)', ctx), /重新预览/);
  assert.match(vm.runInContext('explainError({detail:{code:"bad_draft", message:"草案格式不对"}}, 400)', ctx), /草案格式不对/);
  assert.ok(!vm.runInContext('explainError({detail:[{loc:["body"], msg:"x"}]}, 422)', ctx).includes('[object Object]'));
});

// --- 修复阶段回归 ---

test('a draft built on an old base keeps apply disabled and points at re-copying the prompt', async () => {
  const stale = {...tightenOnly(), warnings:[{code:'stale_base', message:'AI 拿到的是旧规则'}]};
  const h = harness({routes:standardRoutes({'POST /admin/rules/preview': stale})});
  await h.run('ruleLoad()'); await settle();
  h.$('#rule_draft').value = '```json\n{"format":"tuomin-rule-draft-v1"}\n```';
  await h.run('rulePreview("draft")');
  assert.equal(h.$('#rule_preview').hidden, false);
  assert.equal(h.$('#rule_apply').disabled, true);
  assert.match(h.$('#rule_apply_hint').textContent, /复制提示词/);
  // 同一份预览去掉警告后按钮可用：禁用确实来自 stale_base。
  const fresh = harness({routes:standardRoutes({'POST /admin/rules/preview': tightenOnly()})});
  await fresh.run('ruleLoad()'); await settle();
  fresh.$('#rule_draft').value = 'x';
  await fresh.run('rulePreview("draft")');
  assert.equal(fresh.$('#rule_apply').disabled, false);
});

test('5xx errors with a server message show that message; new codes have guides', () => {
  const ctx = vm.createContext({});
  vm.runInContext(html.slice(html.indexOf('const ERROR_GUIDE = {'), html.indexOf('// Parser notices arrive')), ctx);
  const written = vm.runInContext('explainError({detail:{code:"history_write_failed", message:"变更记录写入失败，规则未生效"}}, 500)', ctx);
  assert.match(written, /规则未生效/); assert.match(written, /HTTP 500/);
  assert.match(vm.runInContext('explainError({detail:{code:"config_unavailable", message:"没有配置文件，无法保存规则"}}, 503)', ctx), /没有配置文件/);
  assert.match(vm.runInContext('explainError({error:{code:"required_detector_unavailable", message:"x"}}, 503)', ctx), /识别模型/);
  assert.match(vm.runInContext('explainError({detail:{code:"draft_base_stale", message:"x"}}, 409)', ctx), /复制提示词/);
  assert.match(vm.runInContext('explainError({}, 500)', ctx), /内部出错/);
});

test('current rules show generalized and mixed labels; a broken target disables preview and prompt', async () => {
  const data = catalog();
  data.targets[0].generalized = ['ORG'];
  data.targets[0].mixed = ['DATE'];
  data.targets.push({key:'app:0123456789ab', label:'应用：坏掉的', apps:['broken'], error:'profile_unavailable'});
  const h = harness({routes:standardRoutes({'GET /admin/rules/catalog': data})});
  await h.run('ruleLoad()'); await settle();
  const current = h.$('#rule_current').innerHTML;
  assert.match(current, /单位名称：替换（泛化）/);
  assert.match(current, /日期：替换（各应用不一致）/);
  assert.equal(h.$('#rule_tpl_preview').disabled, false);
  assert.equal(h.$('#rule_copy_prompt').disabled, false);

  h.$('#rule_target').value = 'app:0123456789ab'; h.$('#rule_target').onchange(); await settle();
  assert.match(h.$('#rule_current').innerHTML, /规则配置无效/);
  assert.equal(h.$('#rule_tpl_preview').disabled, true);
  assert.equal(h.$('#rule_draft_preview').disabled, true);
  assert.equal(h.$('#rule_copy_prompt').disabled, true);
  assert.ok(!h.requests.some(r => r.route.includes('/admin/rules/prompt?target=app')));
  const before = h.requests.length;
  await h.run('rulePreview("template")');
  assert.equal(h.requests.length, before);
  assert.match(h.toasts.at(-1), /配置无效/);

  h.$('#rule_target').value = 'files'; h.$('#rule_target').onchange(); await settle();
  assert.equal(h.$('#rule_tpl_preview').disabled, false);
});

test('rollback preview shows the changed_since warning escaped', async () => {
  const dry = {...preview(['AMOUNT']), warnings:[{code:'changed_since', message:'之后又被改过' + EVIL}]};
  const h = harness({routes:standardRoutes({
    'GET /admin/rules/history': [{history_id:'h1', ts:1, target:'files', apps:['workbench'], source:'template', relaxed:[], tightened:[]}],
    'POST /admin/rules/rollback': dry})});
  await h.run('ruleLoad()'); await settle();
  await h.$$('#rule_history [data-rule-rollback]')[0].onclick(); await settle();
  const warn = h.$('#rule_rb_warnings').innerHTML;
  assert.match(warn, /之后又被改过/); assert.ok(!warn.includes('<img'));
  assert.match(h.$('#rule_rb_msg').textContent, /一并撤销/);
  h.run('ruleRollbackReset()');
  assert.equal(h.$('#rule_rb_warnings').innerHTML, '');
});
