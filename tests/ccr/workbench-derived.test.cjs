const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const staticDir = path.join(__dirname, '../../src/tuomin_gateway/service/static');
const html = fs.readFileSync(path.join(staticDir, 'index.html'), 'utf8');
const helpers = require(path.join(staticDir, 'shell-ui.js'));

function functionSource(name) {
  const start = html.indexOf('function ' + name + '(');
  assert.ok(start >= 0, 'missing function ' + name);
  let depth = 0, i = html.indexOf('{', start);
  for (; i < html.length; i++) { if (html[i] === '{') depth++; else if (html[i] === '}' && --depth === 0) break; }
  return html.slice(start, i + 1);
}
const derivedSection = html.slice(html.indexOf('// --- derived refill: AI 新做的文件 ---'), html.indexOf('// --- answer refill tab ---'));
const answerSection = html.slice(html.indexOf('// --- answer refill tab ---'), html.indexOf('// --- trusted preview tab ---'));
const refillTab = html.slice(html.indexOf('<section class="tab" id="tab-refill">'), html.indexOf('</section>', html.indexOf('id="tab-refill"')));
const answerTab = html.slice(html.indexOf('<section class="tab" id="tab-answer">'), html.indexOf('</section>', html.indexOf('id="tab-answer"')));
const encoded = value => Buffer.from(value).toString('base64');
const flush = async () => { for (let n = 0; n < 10; n++) await Promise.resolve(); };

function file(name, contents = 'AI 做的 <ORG_001>') {
  const bytes = new TextEncoder().encode(contents);
  return { name, arrayBuffer: async () => bytes.buffer, text: async () => contents };
}
function element() {
  return { value: '', files: [], disabled: false, hidden: false, checked: false, textContent: '', innerHTML: '', style: {}, dataset: {} };
}
function harness({ candidates, pkgOnchange } = {}) {
  const elements = new Map(), requests = [], apiRequests = [], downloads = [], toasts = [], responses = [];
  const $ = selector => { if (!elements.has(selector)) elements.set(selector, element()); return elements.get(selector); };
  for (const match of html.matchAll(/\bid="([^"]+)"/g)) $('#' + match[1]);
  // Markup defaults matter for the confirm/download buttons.
  for (const id of ['#r_derived_run', '#r_derived_confirm_btn', '#r_dl_derived', '#an_confirm_btn']) $(id).disabled = true;
  $('#r_derived_confirm_row').hidden = true; $('#r_dl_derived').hidden = true;
  const RF = { md: '', pkg: null, restored: '', base: 'document' };
  $('#r_pkg').onchange = pkgOnchange || (async () => {});
  const context = vm.createContext({
    $, RF, TuominShellHelpers: helpers, Uint8Array,
    btoa: value => Buffer.from(value, 'binary').toString('base64'),
    getToken: () => 'test-token', toast: message => toasts.push(message),
    explainError: (data, status) => (data && data.error && data.error.message) || ('HTTP ' + status),
    downloadB64: (name, b64, type) => downloads.push({ name, b64, type }),
    download: (name, content, type) => downloads.push({ name, content, type }),
    renderDiffLists: () => '',
    selectedTask: id => $(id).value,
    api: async (method, route, body) => {
      apiRequests.push({ method, route, body });
      if (candidates instanceof Error) throw candidates;
      return typeof candidates === 'function' ? candidates(body) : candidates;
    },
    fetch: async (url, options) => {
      requests.push({ url, ...options, json: JSON.parse(options.body) });
      assert.ok(responses.length, 'unexpected fetch: ' + url);
      const response = responses.shift();
      return { ok: response.status < 400, status: response.status, json: async () => response.body };
    },
  });
  vm.runInContext(functionSource('esc') + '\n' + functionSource('taskRoute'), context);
  vm.runInContext(derivedSection, context);
  vm.runInContext(answerSection, context);
  return { $, RF, requests, apiRequests, downloads, toasts, context,
    respond(body, status = 200) { responses.push({ body, status }); },
    async choose(name, contents) { $('#r_derived').files = [file(name, contents)]; await $('#r_derived').onchange(); await flush(); },
    async run() { await $('#r_derived_run').onclick(); await flush(); },
    async confirm() { $('#r_derived_confirm').checked = true; $('#r_derived_confirm').onchange(); await $('#r_derived_confirm_btn').onclick(); await flush(); },
  };
}
const job = (task, extra = {}) => ({ task, kind: 'job', label: task + '.xlsx', file_format: 'xlsx', created_at: 1764633600, matched: 3, unknown: 0, mapping_size: 5, ...extra });
const okResult = extra => ({ status: 'ok', file_name: '汇报（还原）.pptx', content_b64: encoded('restored pptx'),
  mime: 'application/vnd.openxmlformats-officedocument.presentationml.presentation', restored_count: 4, normalized: {}, warnings: [], residual: 0, ...extra });

// --- 纯函数 ---

test('derivedFormatOf sorts every extension into office / text / html / legacy / unsupported', () => {
  for (const ext of ['docx', 'XLSX', 'pptx']) assert.equal(helpers.derivedFormatOf('报告.' + ext), 'office');
  for (const ext of ['md', 'markdown', 'txt', 'csv', 'tsv', 'json', 'yaml', 'yml', 'XML']) assert.equal(helpers.derivedFormatOf('a.b.' + ext), 'text');
  for (const ext of ['html', 'HTM']) assert.equal(helpers.derivedFormatOf('page.' + ext), 'html');
  for (const ext of ['doc', 'xls', 'PPT']) assert.equal(helpers.derivedFormatOf('old.' + ext), 'legacy');
  for (const name of ['scan.pdf', 'shot.PNG', 'x.heic', 'macro.xlsm', 'noext', '', null, undefined, 'dir.docx/file', '.docx.zip'])
    assert.equal(helpers.derivedFormatOf(name), 'unsupported', String(name));
  assert.match(helpers.derivedFormatProblem('scan.pdf'), /PDF 和图片/);
  assert.match(helpers.derivedFormatProblem('photo.jpeg'), /PDF 和图片/);
  assert.match(helpers.derivedFormatProblem('old.ppt'), /另存为 docx \/ xlsx \/ pptx/);
  assert.match(helpers.derivedFormatProblem('macro.xlsm'), /暂不支持/);
  assert.equal(helpers.derivedFormatProblem('ok.pptx'), '');
});

test('derivedKindText summarizes every variant kind in Chinese and never drops unknown kinds', () => {
  assert.equal(helpers.derivedKindText({ fullwidth: 2, escaped: 1 }), '转义符 1 处、全角括号 2 处');
  assert.equal(helpers.derivedKindText({ zero_width: 1, spacing: 2, case: 3, separator: 1, bracket: 1, bare: 4, entity: 1 }),
    'HTML 实体 1 处、零宽字符 1 处、空格 2 处、大小写 3 处、分隔符 1 处、括号 1 处、缺尖括号 4 处');
  assert.equal(helpers.derivedKindText({ exact: 5, fullwidth: 0 }), '');
  assert.equal(helpers.derivedKindText({ weird: 2, '<img>': 1 }), '其他写法 3 处');
  for (const value of [null, undefined, [], 'x', 3]) assert.equal(helpers.derivedKindText(value), '');
});

test('derivedCandidateLabel shows file or session, time, hits and unknown count', () => {
  const label = helpers.derivedCandidateLabel(job('报告', { matched: 5, unknown: 0 }));
  assert.match(label, /^报告\.xlsx · .+ · 命中 5 个占位符$/);
  assert.match(helpers.derivedCandidateLabel({ task: 'agent:ns_1', kind: 'agent', label: '智能体会话', matched: 2, unknown: 1 }),
    /^智能体会话 · 命中 2 个占位符 · 另有 1 个不属于这次脱敏$/);
  assert.equal(helpers.derivedCandidateLabel({ task: 'job-x', matched: 'x' }), 'job-x · 命中 0 个占位符');
  assert.equal(helpers.derivedCandidateLabel(null), '未命名任务 · 命中 0 个占位符');
});

test('derivedWarningsText lists grown slides once, residual count, and passes other messages through', () => {
  assert.deepEqual(helpers.derivedWarningsText([
    { code: 'text_grew', slide: 5, message: 'x' }, { code: 'text_grew', slide: 2 }, { code: 'text_grew', slide: 5 },
    { code: 'residual_placeholder', message: '还原后仍有 2 处像占位符的文字，请检查' }, { code: 'other', message: '自定义提示' }, null,
  ], 2), ['第 2、5 页文字变长较多，可能超出文本框，请打开检查', '还原后仍有 2 处像占位符的文字，请检查', '自定义提示']);
  assert.deepEqual(helpers.derivedWarningsText([], 3), ['还原后仍有 3 处像占位符的文字，请检查']);
  assert.deepEqual(helpers.derivedWarningsText(undefined, 0), []);
  assert.deepEqual(helpers.derivedWarningsText([{ code: 'text_grew' }]), ['部分页面文字变长较多，可能超出文本框，请打开检查']);
});

test('derivedConfirmPlan confirms only reasons it understands', () => {
  const both = helpers.derivedConfirmPlan({ reasons: ['normalized', 'empty'], normalized: { fullwidth: 1 } }, '文件');
  assert.equal(both.ok, true);
  assert.deepEqual(both.flags, { normalized: true, empty: true });
  assert.match(both.lines.join('\n'), /全角括号 1 处/);
  assert.match(both.lines.join('\n'), /文件里没有引用任何占位符/);
  assert.match(both.confirmText, /按规范写法还原/);
  const legacy = helpers.derivedConfirmPlan({ status: 'needs_confirmation', reason: 'no_placeholder_hit' }, '回答');
  assert.deepEqual(legacy.flags, { normalized: false, empty: true });
  assert.match(legacy.confirmText, /回答没有引用任何占位符/);
  for (const data of [{ reasons: ['normalized', 'mystery'] }, { reasons: [] }, {}, null]) {
    const plan = helpers.derivedConfirmPlan(data);
    assert.equal(plan.ok, false);
    assert.deepEqual(plan.flags, { normalized: false, empty: false });
    assert.match(plan.lines.join(''), /无法识别/);
  }
});

test('blocked text, diff lines and output name stay safe', () => {
  assert.match(helpers.derivedBlockedText(['unknown_placeholder', 'altered_placeholder']), /不属于所选任务.*认不出/);
  assert.equal(helpers.derivedBlockedText(['zzz']), '还原被阻断：zzz');
  assert.deepEqual(helpers.derivedDiffLines({ unknown: ['<ORG_009>'], altered: [{ part: 'word/document.xml', paragraph: 3, count: 2 }], missing: [] }),
    ['不属于所选任务的占位符：<ORG_009>', '认不出的占位符写法：word/document.xml 段落 3 2 处']);
  assert.deepEqual(helpers.derivedDiffLines(null), []);
  assert.equal(helpers.derivedOutputName('汇报.pptx', '汇报（还原）.pptx'), '汇报（还原）.pptx');
  for (const bad of ['../x.pptx', 'a/b.pptx', 'x.exe', '', '.pptx', 7, undefined])
    assert.equal(helpers.derivedOutputName('汇报.pptx', bad), '汇报（还原）.pptx', String(bad));
  assert.equal(helpers.derivedOutputName('notes.MD', 'notes（还原）.md'), 'notes（还原）.md');
});

// --- 页面结构 ---

test('refill tab carries the derived block with the spec ids, accept list and disabled confirm', () => {
  for (const id of ['r_derived', 'r_derived_candidates', 'r_derived_run', 'r_derived_confirm', 'r_derived_confirm_btn', 'r_dl_derived', 'r_derived_msg', 'r_derived_status'])
    assert.match(refillTab, new RegExp('id="' + id + '"'), id);
  assert.match(refillTab, /AI 新做的文件（Word \/ PPT \/ Excel \/ Markdown 等）/);
  const accept = refillTab.match(/id="r_derived" accept="([^"]+)"/)[1].split(',');
  for (const ext of accept) assert.notEqual(helpers.derivedFormatOf('x' + ext), 'unsupported', ext);
  for (const ext of ['docx', 'pptx', 'xlsx', 'md', 'markdown', 'txt', 'csv', 'tsv', 'json', 'yaml', 'yml', 'xml', 'html', 'htm'])
    assert.ok(accept.includes('.' + ext), ext);
  assert.match(refillTab, /id="r_derived_run" disabled>还原</);
  assert.match(refillTab, /id="r_derived_confirm_btn" disabled/);
  assert.match(refillTab, /id="r_dl_derived" disabled hidden>保存还原文件…</);
  assert.match(answerTab, /id="an_confirm_btn" disabled/);
  // shell-ui.js loads after the inline script, so the page reads helpers lazily.
  assert.ok(html.indexOf('<script src="./shell-ui.js">') > html.indexOf('function derivedHelpers()'));
});

// --- 文件回填页：AI 新做的文件 ---

test('choosing a file looks up candidates, preselects the recommended task and restores by task route', async () => {
  const h = harness({ candidates: { status: 'ok', placeholders: 3, ambiguous: false, recommended: 'job-new',
    candidates: [job('job-new'), job('job-old', { label: '<img src=x onerror=alert(1)>.xlsx' }), job('job-part', { unknown: 2 })] } });
  await h.choose('汇报.pptx', 'slides <ORG_001>');
  assert.deepEqual(JSON.parse(JSON.stringify(h.apiRequests)), [{ method: 'POST', route: '/api/v1/documents/refill-candidates', body: { file_name: '汇报.pptx', content_b64: encoded('slides <ORG_001>') } }]);
  const box = h.$('#r_derived_candidates').innerHTML;
  assert.match(box, /data-derived-index="0" checked/);
  assert.match(box, /推荐/);
  assert.doesNotMatch(box, /<img/);
  assert.match(box, /&lt;img src=x/);
  assert.match(box, /data-derived-index="2" disabled/);
  assert.match(h.$('#r_derived_status').textContent, /3 个占位符.*推荐/);
  assert.equal(h.$('#r_derived_run').disabled, false);

  h.respond(okResult({ normalized: { fullwidth: 1 }, warnings: [{ code: 'text_grew', slide: 3, message: '第 3 页' }], residual: 0 }));
  await h.run();
  assert.equal(h.requests[0].url, '/api/v1/documents/job-new/refill-derived');
  assert.equal(h.requests[0].headers['x-tuomin-admin-token'], 'test-token');
  assert.equal(h.requests[0].headers['X-Requested-With'], 'tuomin-ui');
  assert.deepEqual(h.requests[0].json, { file_name: '汇报.pptx', content_b64: encoded('slides <ORG_001>'), confirm_normalized: false, confirm_empty: false });
  assert.equal(h.downloads.length, 0, 'no save until the user clicks the save button');
  const msg = h.$('#r_derived_msg').innerHTML;
  assert.match(msg, /恢复条数 <b>4<\/b>/);
  assert.match(msg, /全角括号 1 处/);
  assert.match(msg, /第 3 页文字变长较多/);
  assert.equal(h.$('#r_dl_derived').hidden, false);
  assert.equal(h.$('#r_dl_derived').disabled, false);
  h.$('#r_dl_derived').onclick();
  assert.deepEqual(h.downloads[0], { name: '汇报（还原）.pptx', b64: encoded('restored pptx'), type: 'application/vnd.openxmlformats-officedocument.presentationml.presentation' });

  // Choosing another candidate clears the previous result; a partial one cannot be chosen.
  h.$('#r_derived_candidates').onchange({ target: { dataset: { derivedIndex: '2' } } });
  assert.equal(h.$('#r_dl_derived').disabled, true);
  assert.equal(h.$('#r_derived_run').disabled, true);
  h.$('#r_derived_candidates').onchange({ target: { dataset: { derivedIndex: '1' } } });
  assert.equal(h.$('#r_derived_run').disabled, false);
});

test('agent-session candidates use the agent route', async () => {
  const h = harness({ candidates: { placeholders: 2, ambiguous: false, recommended: 'agent:ns_abc',
    candidates: [{ task: 'agent:ns_abc', kind: 'agent', label: '智能体会话', created_at: 1764633600, matched: 2, unknown: 0, mapping_size: 9 }] } });
  await h.choose('notes.md');
  assert.match(h.$('#r_derived_candidates').innerHTML, /智能体会话/);
  h.respond(okResult({ file_name: 'notes（还原）.md', mime: 'text/markdown' }));
  await h.run();
  assert.equal(h.requests[0].url, '/api/v1/documents/agent-sessions/ns_abc/refill-derived');
});

test('ambiguous candidates are not preselected and say a wrong pick restores wrong values', async () => {
  const h = harness({ candidates: { placeholders: 3, ambiguous: true, recommended: 'job-a', candidates: [job('job-a'), job('job-b')] } });
  await h.choose('汇报.docx');
  const box = h.$('#r_derived_candidates').innerHTML;
  assert.doesNotMatch(box, /checked/);
  assert.doesNotMatch(box, /推荐/);
  assert.match(box, /有多个任务都含这些占位符且原值不同，选错会还原成错误的原值，请确认是哪一次脱敏/);
  assert.equal(h.$('#r_derived_run').disabled, true);
  await h.$('#r_derived_run').onclick();
  assert.equal(h.requests.length, 0);
  h.$('#r_derived_candidates').onchange({ target: { dataset: { derivedIndex: '1' } } });
  h.respond(okResult({ file_name: '汇报（还原）.docx' }));
  await h.run();
  assert.equal(h.requests[0].url, '/api/v1/documents/job-b/refill-derived');
});

test('no placeholders, no tasks, and only partial matches each explain why nothing can be restored', async () => {
  const none = harness({ candidates: { status: 'ok', placeholders: 0, candidates: [], recommended: null, ambiguous: false } });
  await none.choose('plain.txt');
  assert.match(none.$('#r_derived_status').textContent, /文件里没有找到占位符/);
  assert.equal(none.$('#r_derived_run').disabled, true);

  const missing = harness({ candidates: { placeholders: 4, candidates: [], recommended: null, ambiguous: false } });
  await missing.choose('plain.csv');
  assert.match(missing.$('#r_derived_status').textContent, /4 个占位符.*没有找到对应的脱敏任务.*恢复包/);

  const partial = harness({ candidates: { placeholders: 5, recommended: null, ambiguous: false, candidates: [job('job-a', { unknown: 2 }), job('job-b', { unknown: 3 })] } });
  await partial.choose('mixed.xlsx');
  const box = partial.$('#r_derived_candidates').innerHTML;
  assert.match(box, /混用了多次脱敏的结果.*不支持把多次脱敏合并还原/);
  assert.equal((box.match(/ disabled/g) || []).length, 2);
  assert.equal(partial.$('#r_derived_run').disabled, true);
});

test('unsupported and legacy files are refused locally without uploading anything', async () => {
  for (const [name, pattern] of [['scan.pdf', /PDF 和图片/], ['photo.png', /PDF 和图片/], ['old.doc', /另存为 docx/], ['macro.xlsm', /暂不支持/]]) {
    const h = harness({ candidates: { placeholders: 1, candidates: [] } });
    await h.choose(name);
    assert.equal(h.apiRequests.length, 0, name);
    assert.match(h.$('#r_derived_msg').innerHTML, pattern);
    assert.equal(h.$('#r_derived_run').disabled, true);
  }
});

test('candidate lookup errors are shown escaped and keep restore disabled', async () => {
  const h = harness({ candidates: new Error('<b>坏了</b>') });
  await h.choose('a.md');
  assert.match(h.$('#r_derived_msg').innerHTML, /&lt;b&gt;坏了/);
  assert.equal(h.$('#r_derived_run').disabled, true);
});

test('needs_confirmation shows the variant summary, needs the tick, and resends with the confirmed flags', async () => {
  const h = harness({ candidates: { placeholders: 2, ambiguous: false, recommended: 'job-a', candidates: [job('job-a')] } });
  await h.choose('汇报.md');
  h.respond({ status: 'needs_confirmation', reasons: ['normalized'], normalized: { escaped: 2, zero_width: 1 }, message: '有变体写法' });
  await h.run();
  assert.match(h.$('#r_derived_msg').innerHTML, /转义符 2 处、零宽字符 1 处/);
  assert.equal(h.$('#r_derived_confirm_row').hidden, false);
  assert.equal(h.$('#r_derived_confirm_btn').disabled, true);
  assert.match(h.$('#r_derived_confirm_text').textContent, /按规范写法还原/);
  assert.equal(h.downloads.length, 0);
  // Clicking without the tick does nothing.
  await h.$('#r_derived_confirm_btn').onclick();
  assert.equal(h.requests.length, 1);
  h.respond(okResult({ file_name: '汇报（还原）.md', normalized: { escaped: 2, zero_width: 1 } }));
  await h.confirm();
  assert.equal(h.requests.length, 2);
  assert.deepEqual([h.requests[1].json.confirm_normalized, h.requests[1].json.confirm_empty], [true, false]);
  assert.equal(h.$('#r_dl_derived').disabled, false);
});

test('a changed file or task voids the confirmation', async () => {
  const h = harness({ candidates: { placeholders: 2, ambiguous: false, recommended: 'job-a', candidates: [job('job-a'), job('job-b')] } });
  await h.choose('汇报.md');
  h.respond({ status: 'needs_confirmation', reasons: ['empty'], normalized: {} });
  await h.run();
  assert.equal(h.$('#r_derived_confirm_row').hidden, false);
  // Swap the task behind the user's back: the old tick must not carry over.
  vm.runInContext('DV.task = "job-b"', h.context);
  await h.confirm();
  assert.equal(h.requests.length, 1);
  assert.match(h.$('#r_derived_msg').textContent, /文件或任务已更换，请重新点击「还原」校验/);
  assert.equal(h.$('#r_derived_confirm_row').hidden, true);

  h.respond({ status: 'needs_confirmation', reasons: ['empty'] });
  await h.run();
  // A file swapped without a change event is still caught at confirm time.
  h.$('#r_derived').files = [file('另一个.md')];
  await h.confirm();
  assert.equal(h.requests.length, 2);
  assert.match(h.$('#r_derived_msg').textContent, /文件或任务已更换/);
  h.respond({ status: 'needs_confirmation', reasons: ['empty'] });
  await h.choose('另一个.md');
  await h.run();
  await h.choose('第三个.md');
  assert.equal(h.$('#r_derived_confirm_row').hidden, true, 'choosing a new file clears the pending confirmation');
  await h.$('#r_derived_confirm_btn').onclick();
  assert.equal(h.requests.length, 3);
});

test('unrecognised confirmation reasons offer no confirm button', async () => {
  const h = harness({ candidates: { placeholders: 1, ambiguous: false, recommended: 'job-a', candidates: [job('job-a')] } });
  await h.choose('a.md');
  h.respond({ status: 'needs_confirmation', reasons: ['something_new'] });
  await h.run();
  assert.equal(h.$('#r_derived_confirm_row').hidden, true);
  assert.match(h.$('#r_derived_msg').innerHTML, /无法识别/);
});

test('blocked and error responses never offer a download and show only escaped placeholder forms', async () => {
  const h = harness({ candidates: { placeholders: 1, ambiguous: false, recommended: 'job-a', candidates: [job('job-a')] } });
  await h.choose('a.docx');
  h.respond({ status: 'blocked', error_types: ['unknown_placeholder'], diff: { unknown: ['<ORG_404>'], altered: [] } }, 422);
  await h.run();
  assert.match(h.$('#r_derived_msg').innerHTML, /不属于所选任务/);
  assert.match(h.$('#r_derived_msg').innerHTML, /&lt;ORG_404&gt;/);
  assert.equal(h.$('#r_dl_derived').disabled, true);
  h.respond({ error: { code: 'mapping_unavailable', message: '映射不在本机' } }, 404);
  await h.run();
  assert.match(h.$('#r_derived_msg').innerHTML, /映射不在本机/);
  h.respond({ status: 'ok', file_name: 'a（还原）.docx' });
  await h.run();
  assert.match(h.$('#r_derived_msg').innerHTML, /未收到可用的还原文件/);
  assert.equal(h.downloads.length, 0);
  assert.equal(h.$('#r_dl_derived').disabled, true);
  assert.equal(h.$('#r_derived_run').disabled, false);
});

test('a recovery package hides the candidate list and uses the package route', async () => {
  let h;
  h = harness({ candidates: { placeholders: 1, ambiguous: false, recommended: 'job-a', candidates: [job('job-a')] },
    pkgOnchange: async () => { h.RF.pkg = { binding: { job_id: 'job-a' } }; } });
  await h.choose('汇报.xlsx');
  assert.equal(h.apiRequests.length, 1);
  await h.$('#r_pkg').onchange();
  await flush();
  assert.equal(h.apiRequests.length, 1, 'no candidate lookup with a recovery package');
  assert.equal(h.$('#r_derived_candidates').hidden, true);
  assert.match(h.$('#r_derived_status').textContent, /恢复包/);
  await h.$('#r_derived_run').onclick();
  assert.equal(h.requests.length, 0);
  assert.match(h.toasts.at(-1), /恢复包口令/);
  h.$('#r_pass').value = 'restore-pass';
  h.respond(okResult({ file_name: '汇报（还原）.xlsx' }));
  await h.run();
  assert.equal(h.requests[0].url, '/api/v1/documents/refill-derived');
  assert.deepEqual(h.requests[0].json.package, { binding: { job_id: 'job-a' } });
  assert.equal(h.requests[0].json.passphrase, 'restore-pass');
});

// --- 回答回填页 ---

function answerHarness() {
  const h = harness();
  h.$('#an_text').value = '回答 ＜ORG_001＞';
  h.$('#an_task').value = 'job-a';
  return h;
}

test('answer page confirms normalized placeholders with confirm_normalized', async () => {
  const h = answerHarness();
  h.respond({ status: 'needs_confirmation', reasons: ['normalized'], normalized: { fullwidth: 1 }, summary: { restored_count: 1, matched: [], unused: [] } });
  await h.$('#an_run').onclick(); await flush();
  assert.equal(h.requests[0].url, '/api/v1/documents/job-a/refill-answer');
  assert.deepEqual([h.requests[0].json.confirm_empty, h.requests[0].json.confirm_normalized], [false, false]);
  assert.match(h.$('#an_diff').innerHTML, /全角括号 1 处/);
  assert.equal(h.$('#an_confirm_row').style.display, '');
  assert.equal(h.$('#an_confirm_btn').disabled, true);
  h.$('#an_confirm').checked = true; h.$('#an_confirm').onchange();
  assert.equal(h.$('#an_confirm_btn').disabled, false);
  h.respond({ status: 'ok', restored_markdown: '回答 甲公司', summary: { restored_count: 1, matched: [], unused: [] } });
  await h.$('#an_confirm_btn').onclick(); await flush();
  assert.deepEqual([h.requests[1].json.confirm_empty, h.requests[1].json.confirm_normalized], [false, true]);
  assert.equal(h.$('#an_out').textContent, '回答 甲公司');
});

test('answer page keeps the zero-hit confirmation and voids it when the answer changes', async () => {
  const h = answerHarness();
  h.respond({ status: 'needs_confirmation', mode: 'answer', reason: 'no_placeholder_hit', summary: { restored_count: 0, matched: [], unused: [] } });
  await h.$('#an_run').onclick(); await flush();
  assert.match(h.$('#an_diff').innerHTML, /回答里没有引用任何占位符/);
  h.$('#an_confirm').checked = true; h.$('#an_confirm').onchange();
  h.$('#an_text').value = '换了一段回答';
  await h.$('#an_confirm_btn').onclick(); await flush();
  assert.equal(h.requests.length, 1);
  assert.match(h.$('#an_diff').textContent, /回答或任务已更换/);

  const ok = answerHarness();
  ok.respond({ status: 'needs_confirmation', reason: 'no_placeholder_hit', summary: null });
  await ok.$('#an_run').onclick(); await flush();
  ok.$('#an_confirm').checked = true; ok.$('#an_confirm').onchange();
  ok.respond({ status: 'ok', restored_markdown: '回答', summary: null });
  await ok.$('#an_confirm_btn').onclick(); await flush();
  assert.deepEqual([ok.requests[1].json.confirm_empty, ok.requests[1].json.confirm_normalized], [true, false]);
});

test('Word placeholders that cross tracked changes get a Chinese explanation and location', () => {
  assert.match(helpers.derivedBlockedText(['placeholder_crosses_revision']), /修订记录.*接受或拒绝/);
  assert.deepEqual(helpers.derivedDiffLines({ revision: [{ part: 'word/document.xml', paragraph: 0, count: 1 }] }),
    ['横跨修订记录的占位符：word/document.xml 段落 0 1 处']);
  assert.match(html, /placeholder_crosses_revision: "[^"]*修订记录/);
});
