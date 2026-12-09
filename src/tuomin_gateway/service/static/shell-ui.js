/* Native preferences and navigation only; business requests retain HTTP auth. */
const TuominShellHelpers = (() => {
  const escape = value => String(value == null ? '' : value).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const count = value => Number.isFinite(Number(value)) ? Math.max(0, Number(value)) : 0;
  function endpoints(origin, appId) {
    const base = origin + '/apps/' + encodeURIComponent(appId);
    return [['masked', base + '/v1/chat/completions'], ['demo', base + '/demo/v1/chat/completions'], ['auto', base + '/auto/v1/chat/completions']];
  }
  function sessionSummary(session = {}) {
    if (!session.started_at) return '剪贴板会话：未开始';
    return '剪贴板会话：' + new Date(session.started_at * 1000).toLocaleTimeString([], {hour:'2-digit', minute:'2-digit'}) + ' 开始 · ' + count(session.segment_count) + ' 段 · ' + count(session.entity_count) + ' 个实体';
  }
  function settingsPayload(values) {
    const idle = values.idle === 'never' ? null : Number(values.idle === 'custom' ? values.customIdle : values.idle);
    if (idle !== null && (!Number.isFinite(idle) || idle <= 0 || idle > 720)) throw new Error('空闲时长须大于 0 且不超过 720 小时，或选择永不');
    const hotkeys = {enabled:!!values.enabled, redact:values.redact.trim(), refill:values.refill.trim()};
    for (const [field, name] of [['redactSelection','redact_selection'],['redactPaste','redact_paste'],['refillPaste','refill_paste']])
      if (typeof values[field] === 'string') hotkeys[name] = values[field].trim();
    return {idle_hours:idle, dictionary_source:values.source, hotkeys, ...(values.autostartAvailable ? {autostart:!!values.autostart} : {})};
  }
  const CODE_KEYS = {Minus:'-',Equal:'=',BracketLeft:'[',BracketRight:']',Backslash:'\\',Semicolon:';',Quote:"'",Comma:',',Period:'.',Slash:'/',Backquote:'`',Space:'space'};
  // Physical key (event.code) like Carbon's virtual key codes, so the
  // recorded shortcut is the same whatever input method is active.
  function shortcutFromEvent(e, platform = 'darwin') {
    const code = e.code || '';
    let key = null;
    if (/^Key[A-Z]$/.test(code)) key = code.slice(3).toLowerCase();
    else if (/^Digit[0-9]$/.test(code)) key = code.slice(5);
    else if ((platform === 'win32' ? /^F([1-9]|1[0-9]|2[0-4])$/ : /^F([1-9]|1[0-9]|20)$/).test(code)) key = code.toLowerCase();
    else key = CODE_KEYS[code] || null;
    if (!key) return null;
    const mods = [];
    if (e.ctrlKey) mods.push('ctrl'); if (e.altKey) mods.push('alt'); if (e.shiftKey) mods.push('shift'); if (e.metaKey) mods.push(platform === 'win32' ? 'win' : 'cmd');
    return [...mods, key].join('+');
  }
  function shortcutProblem(value, platform = 'darwin') {
    if (!value) return '';
    const parts = value.split('+'), key = parts[parts.length - 1];
    if (platform === 'win32') {
      if (/^f(1[3-9]|2[0-4])$/.test(key)) return '';
      return parts.some(p => ['win','windows','alt','ctrl','control'].includes(p)) ? '' : '需要搭配 Ctrl、Alt 或 Win';
    }
    if (/^f(1[3-9]|20)$/.test(key)) return '';
    return parts.some(p => ['cmd','alt','ctrl'].includes(p)) ? '' : (/^f\d+$/.test(key) ? 'F1–F12 需要搭配 ⌘、⌥ 或 ⌃' : '需要搭配 ⌘、⌥ 或 ⌃');
  }
  function shortcutGlyphs(value, platform = 'darwin') {
    if (!value) return '';
    const parts = value.toLowerCase().split('+'), key = parts.pop();
    if (platform === 'win32') return [...parts.map(p => ({ctrl:'Ctrl',control:'Ctrl',alt:'Alt',shift:'Shift',win:'Win',windows:'Win'}[p] || p)), key === 'space' ? '空格' : key.toUpperCase()].join('+');
    const glyph = [['ctrl','⌃'],['control','⌃'],['alt','⌥'],['option','⌥'],['shift','⇧'],['cmd','⌘'],['command','⌘']];
    const order = ['⌃','⌥','⇧','⌘'];
    const mods = [...new Set(parts.map(p => (glyph.find(([n]) => n === p) || [null, ''])[1]).filter(Boolean))].sort((a, b) => order.indexOf(a) - order.indexOf(b));
    return mods.join('') + (key === 'space' ? '空格' : key.toUpperCase());
  }
  function ledger(calls) {
    if (!calls.length) return '<div class="empty">暂无调用记录。</div>';
    const rows = calls.map(c => '<tr><td>' + escape(new Date(count(c.ts) * 1000).toLocaleTimeString()) + '</td><td>' + escape(c.entry) + '</td><td>' + escape(c.app_id) + '</td><td>' + count(c.duration_ms) + 'ms</td><td>' + count(c.char_count) + '</td><td>' + Object.entries(c.label_counts_json || {}).map(([k,v]) => escape(k) + ':' + count(v)).join(' ') + '</td><td>' + (c.blocked ? '⛔' : '—') + '</td></tr>').join('');
    return '<table><thead><tr><th>时间</th><th>入口</th><th>应用</th><th>耗时</th><th>字符数</th><th>标签计数</th><th>阻断</th></tr></thead><tbody>' + rows + '</tbody></table>';
  }
  // --- 规则助手的纯函数：服务端给的标签名、提示、警告都可能被篡改，拼 HTML 时一律 escape。
  const RULE_DIMENSIONS = {entity:'主体', identifier:'能反查主体的标识', locked:'锁定', data:'业务数据', public:'公开信息', semantic:'内部判断'};
  const RULE_VERBS = {replace:'替换', keep:'保留明文', block:'替换并禁止外发', depends:'视风险而定'};
  const RULE_FIELDS = {use_ner:'本地识别模型', ner_required:'识别模型不可用时拒绝处理', refill_strict:'严格回填校验', scope:'占位符范围', roles:'交易角色占位',
    scan_injection:'检查提示注入', scan_input_secrets:'检查输入里的密钥', check_tool_results:'检查工具返回内容', scan_output_secrets:'检查回答里的密钥',
    scan_output_pii:'检查回答里的敏感信息', block_on_hallucinated_placeholder:'拦截虚构的占位符', alert_min_severity:'告警起点', block_min_severity:'拦截起点'};
  const has = (map, key) => typeof key === 'string' && Object.prototype.hasOwnProperty.call(map, key);
  function ruleDimensionName(key) { return has(RULE_DIMENSIONS, key) ? RULE_DIMENSIONS[key] : '自定义'; }
  function ruleVerbText(verb) {
    if (verb && typeof verb === 'object') { const text = ruleVerbText(verb.verb || verb.action); return verb.generalized ? text + '（泛化）' : text; }
    if (verb == null || verb === '') return '—';
    return has(RULE_VERBS, verb) ? RULE_VERBS[verb] : String(verb);
  }
  function ruleFieldName(field) {
    const name = String(field == null ? '' : field), short = name.split('.').pop();
    return has(RULE_FIELDS, short) ? RULE_FIELDS[short] : name;
  }
  function ruleFieldValue(value) {
    if (value === true) return '开';
    if (value === false) return '关';
    if (value == null || value === '') return '无';
    return typeof value === 'object' ? JSON.stringify(value) : String(value);
  }
  // Rows the user has to look at: every changed label/field, plus anything the
  // server lists as relaxed even if the row itself claims "same" (fail closed).
  function ruleDiffRows(diff) {
    const d = diff && typeof diff === 'object' ? diff : {};
    const relaxed = new Set(Array.isArray(d.relaxed) ? d.relaxed.map(String) : []);
    const rows = [];
    for (const item of Array.isArray(d.labels) ? d.labels : []) {
      if (!item || typeof item !== 'object') continue;
      const key = String(item.label == null ? '' : item.label);
      const isRelaxed = item.change === 'relaxed' || relaxed.has(key);
      if (item.change === 'same' && !isRelaxed) continue;
      const custom = !!item.custom || !has(RULE_DIMENSIONS, item.dimension);
      rows.push({kind:'label', key, label:key, name:item.name || key, dimension:item.dimension || '', dimensionName:custom ? '自定义' : ruleDimensionName(item.dimension),
        before:item.before, after:item.after, beforeText:ruleVerbText(item.before), afterText:ruleVerbText(item.after),
        change:isRelaxed ? 'relaxed' : (item.change || 'changed'), relaxed:isRelaxed, custom, warning:item.warning ? String(item.warning) : ''});
    }
    for (const item of Array.isArray(d.fields) ? d.fields : []) {
      if (!item || typeof item !== 'object') continue;
      const key = 'field:' + String(item.field == null ? '' : item.field);
      const isRelaxed = item.change === 'relaxed' || relaxed.has(key);
      if (item.change === 'same' && !isRelaxed) continue;
      rows.push({kind:'field', key, label:String(item.field || ''), name:ruleFieldName(item.field), dimension:'', dimensionName:'检测与防护',
        before:item.before, after:item.after, beforeText:ruleFieldValue(item.before), afterText:ruleFieldValue(item.after),
        change:isRelaxed ? 'relaxed' : (item.change || 'changed'), relaxed:isRelaxed, custom:false, warning:item.warning ? String(item.warning) : ''});
    }
    // Relaxed first so the rows that need a tick are at the top; sort is stable.
    return rows.sort((a, b) => Number(b.relaxed) - Number(a.relaxed));
  }
  function ruleRelaxedConfirmed(relaxed, checked) {
    if (!Array.isArray(relaxed)) return false;
    const set = checked && typeof checked.has === 'function' ? checked : new Set(Array.isArray(checked) ? checked.map(String) : []);
    return relaxed.every(item => set.has(String(item)));
  }
  const RULE_CHANGE = {relaxed:'放宽', tightened:'收紧', changed:'调整'};
  function ruleDiffHtml(rows) {
    if (!rows.length) return '<div class="empty">与现在的规则相比没有变化。</div>';
    const body = rows.map(r => '<tr class="rule-' + escape(r.relaxed ? 'relaxed' : r.change) + '"><td>' + (r.relaxed ? '<label class="ck"><input type="checkbox" data-rule-confirm="' + escape(r.key) + '" /> 确认</label>' : '') + '</td><td><b>' + escape(r.name) + '</b>' + (r.custom ? ' <span class="meta">自定义标签</span>' : '') + (r.name !== r.label && r.label ? ' <span class="meta">' + escape(r.label) + '</span>' : '') + (r.warning ? '<div class="rule-warning">' + escape(r.warning) + '</div>' : '') + '</td><td>' + escape(r.dimensionName) + '</td><td>' + escape(r.beforeText) + '</td><td>' + escape(r.afterText) + '</td><td>' + escape(RULE_CHANGE[r.change] || r.change) + '</td></tr>').join('');
    return '<table class="rule-diff"><thead><tr><th></th><th>项目</th><th>维度</th><th>改前</th><th>改后</th><th>变化</th></tr></thead><tbody>' + body + '</tbody></table>';
  }
  // --- 跨格式还原（AI 新做的文件）的纯函数：返回纯文本，拼 HTML 时由调用方 escape。
  const DERIVED_FORMATS = {docx:'office', xlsx:'office', pptx:'office',
    md:'text', markdown:'text', txt:'text', csv:'text', tsv:'text', json:'text', yaml:'text', yml:'text', xml:'text',
    html:'html', htm:'html', doc:'legacy', xls:'legacy', ppt:'legacy'};
  const DERIVED_NO_LAYOUT = ['pdf','png','jpg','jpeg','gif','webp','bmp','tif','tiff','heic'];
  const DERIVED_KINDS = [['entity','HTML 实体'], ['escaped','转义符'], ['fullwidth','全角括号'], ['zero_width','零宽字符'], ['spacing','空格'],
    ['case','大小写'], ['separator','分隔符'], ['bracket','括号'], ['bare','缺尖括号']];
  function derivedExtOf(fileName) {
    const m = /\.([^./\\]+)$/.exec(String(fileName == null ? '' : fileName));
    return m ? m[1].toLowerCase() : '';
  }
  // office / text / html 可以还原；legacy 要先另存；其余（含 PDF、图片）都不支持。
  function derivedFormatOf(fileName) {
    const ext = derivedExtOf(fileName);
    return has(DERIVED_FORMATS, ext) ? DERIVED_FORMATS[ext] : 'unsupported';
  }
  function derivedFormatProblem(fileName) {
    const format = derivedFormatOf(fileName), ext = derivedExtOf(fileName);
    if (format === 'legacy') return '这是旧版 Office 文件，请先另存为 docx / xlsx / pptx 再导入。';
    if (format !== 'unsupported') return '';
    if (DERIVED_NO_LAYOUT.includes(ext)) return 'PDF 和图片里的文字没法按原版式还原，请让 AI 输出 Word、PPT、Excel 或 Markdown 再导入。';
    return '暂不支持这种文件。可以还原 Word、PPT、Excel（docx / pptx / xlsx）以及 Markdown、TXT、CSV、TSV、JSON、YAML、XML、HTML。';
  }
  // {fullwidth:2, escaped:1} → “转义符 1 处、全角括号 2 处”。不认识的写法也要计入，绝不悄悄略过。
  function derivedKindText(normalized) {
    if (!normalized || typeof normalized !== 'object' || Array.isArray(normalized)) return '';
    const parts = [];
    for (const [kind, name] of DERIVED_KINDS) { const n = count(normalized[kind]); if (n > 0) parts.push(name + ' ' + n + ' 处'); }
    const known = new Set(DERIVED_KINDS.map(([kind]) => kind).concat(['exact']));
    const other = Object.keys(normalized).filter(kind => !known.has(kind)).reduce((sum, kind) => sum + count(normalized[kind]), 0);
    if (other > 0) parts.push('其他写法 ' + other + ' 处');
    return parts.join('、');
  }
  function derivedWhen(ts) {
    const n = Number(ts);
    if (!Number.isFinite(n) || n <= 0) return '';
    try { return new Date(n * 1000).toLocaleString(); } catch { return ''; }
  }
  function derivedCandidateLabel(c) {
    const item = c && typeof c === 'object' ? c : {};
    const name = item.kind === 'agent' ? '智能体会话' : String(item.label || item.task || '未命名任务');
    const when = derivedWhen(item.created_at), unknown = count(item.unknown);
    return name + (when ? ' · ' + when : '') + ' · 命中 ' + count(item.matched) + ' 个占位符' + (unknown ? ' · 另有 ' + unknown + ' 个不属于这次脱敏' : '');
  }
  // 返回逐条警告文字（数组）；text_grew 合并成一条列出页码。
  function derivedWarningsText(warnings, residual) {
    const slides = [], lines = [], left = count(residual);
    let residualSeen = false;
    for (const w of Array.isArray(warnings) ? warnings : []) {
      if (!w || typeof w !== 'object') continue;
      if (w.code === 'text_grew') {
        const slide = Number(w.slide);
        if (Number.isInteger(slide) && slide > 0) { if (!slides.includes(slide)) slides.push(slide); }
        else lines.push('部分页面文字变长较多，可能超出文本框，请打开检查');
      } else if (w.code === 'residual_placeholder') {
        if (residualSeen) continue;
        residualSeen = true;
        lines.push(left > 0 ? '还原后仍有 ' + left + ' 处像占位符的文字，请检查' : String(w.message || '还原后仍有像占位符的文字，请检查'));
      } else if (w.message || w.code) lines.push(String(w.message || w.code));
    }
    if (slides.length) lines.unshift('第 ' + slides.sort((a, b) => a - b).join('、') + ' 页文字变长较多，可能超出文本框，请打开检查');
    if (!residualSeen && left > 0) lines.push('还原后仍有 ' + left + ' 处像占位符的文字，请检查');
    return lines;
  }
  // needs_confirmation 要确认什么：只认得 normalized / empty；原因不明时不给确认（fail closed）。
  // 兼容旧的回答回填响应 {reason:"no_placeholder_hit"}。
  function derivedConfirmPlan(data, noun) {
    const d = data && typeof data === 'object' ? data : {}, what = noun || '文件';
    let reasons = Array.isArray(d.reasons) ? d.reasons.map(String)
      : (d.reason === 'no_placeholder_hit' ? ['empty'] : (typeof d.reason === 'string' && d.reason ? [d.reason] : []));
    reasons = [...new Set(reasons)];
    const flags = {normalized:reasons.includes('normalized'), empty:reasons.includes('empty')};
    const ok = reasons.length > 0 && reasons.every(r => r === 'normalized' || r === 'empty');
    const lines = [], confirms = [];
    if (flags.normalized) {
      const kinds = derivedKindText(d.normalized);
      lines.push('AI 改动了部分占位符的写法' + (kinds ? '（' + kinds + '）' : '') + '。这些写法能确定对应哪个占位符，但请先确认任务没选错，选错会还原成错误的原值。');
      confirms.push('按规范写法还原这些占位符');
    }
    if (flags.empty) {
      lines.push(what + '里没有引用任何占位符：可能选错了任务，或 AI 确实没有用到。');
      confirms.push(what + '没有引用任何占位符，按原样输出');
    }
    if (!ok) lines.push('需要确认的原因无法识别，为安全起见不能继续。请更新 Tuomin 后重试。');
    return {ok, flags:ok ? flags : {normalized:false, empty:false}, lines, confirmText:ok ? '我已核对：' + confirms.join('；') : ''};
  }
  const DERIVED_BLOCKED = {
    unknown_placeholder:'文件里有不属于所选任务的占位符，可能选错了任务，或文件混用了多次脱敏的结果。',
    altered_placeholder:'文件里有像占位符、却认不出对应哪一个的写法（可能被 AI 改坏了）。请在文件里改回 <ORG_001> 这样的原样后重试。',
    readonly_placeholder:'占位符位于只读结构中（如公式或数据透视表），无法还原。请改成普通文字后重试。',
    placeholder_crosses_revision:'有占位符横跨 Word 的修订记录（一部分被删除、一部分是插入的），无法确定原本是哪一个。请在 Word 里接受或拒绝这些修订后重试。',
  };
  function derivedBlockedText(types) {
    const list = Array.isArray(types) ? [...new Set(types.map(String))] : [];
    const known = list.filter(t => has(DERIVED_BLOCKED, t)).map(t => DERIVED_BLOCKED[t]);
    const other = list.filter(t => !has(DERIVED_BLOCKED, t));
    return known.concat(other.length ? ['还原被阻断：' + other.join('、')] : []).join(' ') || '还原被阻断。';
  }
  // 拦截时的位置信息：只有占位符形态与位置计数，不含原值。
  function derivedDiffLines(diff) {
    const d = diff && typeof diff === 'object' && !Array.isArray(diff) ? diff : {};
    const names = {unknown:'不属于所选任务的占位符', altered:'认不出的占位符写法', readonly:'只读位置的占位符', revision:'横跨修订记录的占位符'};
    const item = v => {
      if (v == null) return '';
      if (typeof v !== 'object') return String(v);
      const parts = [];
      if (v.placeholder) parts.push(String(v.placeholder));
      if (v.part) parts.push(String(v.part));
      if (v.slide != null) parts.push('第 ' + count(v.slide) + ' 页');
      if (v.paragraph != null) parts.push('段落 ' + count(v.paragraph));
      if (v.count != null) parts.push(count(v.count) + ' 处');
      return parts.join(' ');
    };
    return Object.keys(d).filter(key => Array.isArray(d[key]) && d[key].length)
      .map(key => (has(names, key) ? names[key] : key) + '：' + d[key].map(item).filter(Boolean).join('、'));
  }
  // 保存用的文件名：服务端给的名字须是同扩展名的纯文件名，否则按原名生成（还原）。
  function derivedOutputName(inputName, serverName) {
    const input = String(inputName == null ? '' : inputName), ext = derivedExtOf(input);
    const base = ext ? input.slice(0, -(ext.length + 1)) : input;
    const fallback = (base || 'document') + '（还原）' + (ext ? '.' + ext : '');
    if (typeof serverName !== 'string') return fallback;
    const name = serverName.trim();
    if (!name || /[\/\\\u0000-\u001f]/.test(name) || name.startsWith('.') || derivedExtOf(name) !== ext) return fallback;
    return name;
  }
  return {escape, endpoints, sessionSummary, settingsPayload, ledger, shortcutFromEvent, shortcutProblem, shortcutGlyphs,
    ruleVerbText, ruleDiffRows, ruleRelaxedConfirmed, ruleDimensionName, ruleFieldName, ruleFieldValue, ruleDiffHtml,
    derivedFormatOf, derivedFormatProblem, derivedKindText, derivedCandidateLabel, derivedWarningsText, derivedConfirmPlan,
    derivedBlockedText, derivedDiffLines, derivedOutputName};
})();

const HOTKEY_FIELDS = [['#shellRedactKey','redact'],['#shellRefillKey','refill'],['#shellRedactSelectionKey','redact_selection'],['#shellRedactPasteKey','redact_paste'],['#shellRefillPasteKey','refill_paste']];
function initTuominShellUI() {
  const H = TuominShellHelpers;
  let snapshot = null, settingsDirty = false, onboardingShown = false, shellLoading = false, lastDictionaryError = '';
  let callsLoading = false, mappingNamespace = null, demoInitialized = false, demoAppInitialized = false;
  const bridge = () => window.__tuominShell && window.pywebview && window.pywebview.api;
  function showTab(tab) {
    const button = document.querySelector('#tabs button[data-tab="' + tab + '"]');
    if (!button) return;
    button.closest('details').open = true;
    button.click();
  }
  function selectDemoApp() {
    const select = $('#f_app');
    if (!window.__tuominDemo || demoAppInitialized || !select || !select.options) return;
    if (Array.from(select.options).some(option => option.value === 'demo_contract')) {
      select.value = 'demo_contract';
      demoAppInitialized = true;
    }
  }
  function renderApps(apps) {
    selectDemoApp();
    $('#integrationEndpoints').innerHTML = apps.length ? apps.map(a => '<div class="endpoint-app"><h3>' + H.escape(a.app_id) + '</h3>' + H.endpoints(location.origin, a.app_id).map(([mode, url]) => '<div class="endpoint-row"><span class="meta">' + mode + '</span><code>' + H.escape(url) + '</code><button class="btn ghost sm" data-copy-endpoint="' + H.escape(url) + '">复制</button></div>').join('') + '</div>').join('') : '<div class="empty">尚未注册应用，请先在管理中添加。</div>';
    $$('#integrationEndpoints [data-copy-endpoint]').forEach(b => b.onclick = () => copyText(b.dataset.copyEndpoint));
  }
  async function copyText(text) {
    try { await navigator.clipboard.writeText(text); toast('已复制'); }
    catch { toast('复制失败，请选中内容手动复制'); }
  }
  async function refreshCalls() {
    if (callsLoading || document.hidden || !$('#tab-onboard').classList.contains('active')) return;
    callsLoading = true;
    try {
      const data = await api('GET', '/api/v1/documents/calls?limit=100');
      $('#integrationCalls').innerHTML = H.ledger(data.calls || []);
      $('#integrationCallStatus').textContent = '已更新 · ' + new Date().toLocaleTimeString();
    } catch { $('#integrationCallStatus').textContent = '账本读取失败，请检查网关状态与管理凭证。'; }
    finally { callsLoading = false; }
  }
  function fillSources(selector, selected) {
    const select = $(selector);
    select.innerHTML = '';
    const sources = snapshot.dictionary_sources || [];
    for (const item of sources) select.appendChild(new Option(item.label, item.app_id));
    if (selected && !sources.some(item => item.app_id === selected)) {
      const missing = new Option('原词典来源不可用，请重新选择', selected);
      missing.disabled = true;
      select.appendChild(missing);
    }
    select.value = selected || '';
  }
  function fillNativeForm() {
    fillSources('#shellSource', snapshot.dictionary_source);
    const idle = snapshot.idle_hours === null ? 'never' : String(snapshot.idle_hours);
    $('#shellIdle').value = ['8','24','never'].includes(idle) ? idle : 'custom';
    $('#shellIdleCustom').value = snapshot.idle_hours || 8;
    $('#shellIdleCustom').hidden = $('#shellIdle').value !== 'custom';
    $('#shellHotkeys').checked = !!snapshot.hotkeys.enabled;
    for (const [id, name] of HOTKEY_FIELDS) { const input = $(id); if (input) input.value = snapshot.hotkeys[name] || ''; }
    refreshHotkeyGlyphs();
    $('#shellAutostart').checked = !!snapshot.autostart.enabled;
    $('#shellAutostart').disabled = !snapshot.autostart.available;
    $('#shellAutostartHint').textContent = snapshot.autostart.available ? '' : '仅已安装的正式 App 可启用';
  }
  function refreshHotkeyGlyphs() {
    for (const [id, name] of HOTKEY_FIELDS) {
      const input = $(id), badge = document.querySelector && document.querySelector('[data-hotkey-display="' + name + '"]');
      if (input && badge) { const problem = H.shortcutProblem(input.value.trim(), snapshot.platform); badge.textContent = problem || H.shortcutGlyphs(input.value.trim(), snapshot.platform); badge.classList && badge.classList.toggle('bad', !!problem); }
    }
  }
  function renderKeys() {
    const display = snapshot.hotkey_display || {}, on = snapshot.hotkeys && snapshot.hotkeys.enabled;
    for (const [id, name] of [['#homeRedactKey','redact'],['#homeRefillKey','refill'],['#onboardRedactKey','redact'],['#onboardRefillKey','refill']]) {
      const el = $(id); if (el) el.textContent = on && display[name] ? display[name] : '未设置';
    }
    const access = snapshot.accessibility || {}, row = $('#shellAccessRow');
    if (row) {
      row.hidden = !access.available || snapshot.platform === 'win32';
      $('#shellAccessState').textContent = access.trusted ? '辅助功能：已授权，「选中文字」三项可用。' : '辅助功能：未授权。「选中文字」三项需要它，其他快捷键不受影响。';
      $('#shellAccessGrant').hidden = !!access.trusted;
    }
  }
  function renderSnapshot(data) {
    snapshot = data;
    const redactKey = $('#introRedactKey'), refillKey = $('#introRefillKey'), keyHint = $('#shellHotkeyHint');
    if (redactKey) redactKey.textContent = snapshot.hotkeys.redact || '已关闭快捷键';
    if (refillKey) refillKey.textContent = snapshot.hotkeys.refill || '已关闭快捷键';
    if (keyHint) keyHint.textContent = '快捷键写法示例：' + (snapshot.platform === 'win32' ? 'ctrl+alt+d' : 'alt+cmd+d（⌥⌘D）') + '。留空即关闭该项；托盘／菜单栏动作始终可用。';
    renderKeys();
    if (typeof snapshot.mcp_command === 'string') $('#mcpCommand').textContent = snapshot.mcp_command;
    $('#clipboardSummary').hidden = false;
    $('#clipboardSummary').textContent = H.sessionSummary(snapshot.session);
    $('#shellSettings').hidden = false;
    const dictionaryError = snapshot.dictionary_error || '';
    if (dictionaryError) {
      $('#shellSettingsMessage').textContent = dictionaryError;
      if (dictionaryError !== lastDictionaryError) toast(dictionaryError);
    } else if (lastDictionaryError && $('#shellSettingsMessage').textContent === lastDictionaryError) $('#shellSettingsMessage').textContent = '';
    lastDictionaryError = dictionaryError;
    if (!settingsDirty) fillNativeForm();
    $('#shellHotkeyErrors').textContent = Object.entries(snapshot.hotkey_errors || {}).map(([name, message]) => (name === 'redact' ? '脱敏：' : '回填：') + message).join('；');
    if (!snapshot.onboarding_complete && !onboardingShown) openOnboarding();
  }
  function applyShellMode() {
    const native = !!window.__tuominShell, demo = !!window.__tuominDemo;
    $('#adminTokenBar').hidden = native;
    $('#modeBadge').textContent = demo ? '演示模式' : window.__tuominPublicLite ? 'Lite · 无 NER 模型' : '正式模式';
    if (window.__tuominPublicLite) {
      $('#t_ner').checked = false;
      $('#t_ner').disabled = true;
      $('#liteNotice').hidden = false;
      $('#liteNotice').textContent = window.__tuominRulesWorkbench
        ? '本机工作台使用规则与本机词典。未列入词典的人名、组织可能漏检，请核对后再外发。'
        : 'Lite 未包含 NER 模型。需要 NER 的既有或严格配置将报告检测器未就绪。';
    }
    $('#demoBanner').hidden = !demo;
    document.body.classList.toggle('tuomin-demo', demo);
    $('#dictReadonly').hidden = !demo;
    $('#workbuddyDemoHint').hidden = !demo;
    for (const id of ['#w_apply','#w_verify']) $(id).disabled = demo;
    for (const id of ['#f_canonical','#f_label','#f_aliases','#f_risk','#addBtn','#reloadBtn','#di_commit','#dl_add']) $(id).disabled = demo;
    $$('#dictArea [data-del]').forEach(button => { button.disabled = demo; });
    // 规则写入在演示模式一律禁用；正式模式下是否可点由规则助手按预览与放宽确认决定。
    for (const id of ['#rule_apply','#rule_rb_confirm']) { const el = $(id); if (el && demo) el.disabled = true; }
    $$('#rule_history [data-rule-rollback]').forEach(button => { button.disabled = demo; });
    if (window.TuominRuleAssistant && window.TuominRuleAssistant.refreshApplyState) window.TuominRuleAssistant.refreshApplyState();
    if (demo && !demoInitialized) { demoInitialized = true; showTab('files'); }
    selectDemoApp();
  }
  async function refreshNative() {
    applyShellMode();
    const native = bridge();
    if (!native || !native.get_shell_settings || shellLoading || document.hidden) return;
    shellLoading = true;
    try { renderSnapshot(await native.get_shell_settings()); }
    catch { $('#shellSettingsMessage').textContent = '无法读取原生设置，请重新打开工作台。'; }
    finally { shellLoading = false; }
  }
  async function openOnboarding() {
    if (!snapshot) return;
    onboardingShown = true;
    fillSources('#onboardSource', snapshot.dictionary_source);
    $('#onboardAutostart').checked = !!snapshot.autostart.enabled;
    $('#onboardAutostart').disabled = !snapshot.autostart.available;
    $('#onboardAutostartHint').textContent = snapshot.autostart.available ? '' : '仅已安装的正式 App 可启用';
    if (!$('#shellOnboarding').open) $('#shellOnboarding').showModal();
  }
  async function saveNative(onboarding) {
    const native = bridge();
    if (!native || !snapshot) return;
    const message = $(onboarding ? '#onboardMessage' : '#shellSettingsMessage');
    const button = $(onboarding ? '#finishShellOnboarding' : '#saveShellSettings');
    let payload;
    try {
      const optional = id => ($(id) && typeof $(id).value === 'string') ? $(id).value : undefined;
      payload = onboarding ? {dictionary_source:$('#onboardSource').value, onboarding_complete:true, ...(snapshot.autostart.available ? {autostart:$('#onboardAutostart').checked} : {})} : H.settingsPayload({idle:$('#shellIdle').value,customIdle:$('#shellIdleCustom').value,source:$('#shellSource').value,enabled:$('#shellHotkeys').checked,redact:$('#shellRedactKey').value,refill:$('#shellRefillKey').value,redactSelection:optional('#shellRedactSelectionKey'),redactPaste:optional('#shellRedactPasteKey'),refillPaste:optional('#shellRefillPasteKey'),autostartAvailable:snapshot.autostart.available,autostart:$('#shellAutostart').checked});
    } catch (e) { message.textContent = e.message; return; }
    if (!onboarding) {
      const bad = HOTKEY_FIELDS.map(([id, name]) => [name, H.shortcutProblem(($(id) || {value:''}).value.trim(), snapshot.platform)]).find(([, problem]) => problem);
      if (bad) { message.textContent = '快捷键「' + (snapshot.hotkey_actions || {})[bad[0]] + '」' + bad[1]; return; }
    }
    if (payload.dictionary_source !== snapshot.dictionary_source && !confirm('切换剪贴板词典来源？新词典从下一段脱敏开始生效，已建立的占位符保持不变。')) return;
    button.disabled = true;
    message.textContent = '保存中…';
    try {
      const updated = await native.save_shell_settings(payload);
      settingsDirty = false;
      renderSnapshot(updated);
      message.textContent = Object.keys(updated.hotkey_errors || {}).length ? '设置已保存，快捷键冲突请按提示调整。' : '设置已保存';
      if (onboarding) $('#shellOnboarding').close();
    } catch { message.textContent = '设置未能保存，请检查词典来源、快捷键格式与登录项状态。'; }
    finally { button.disabled = false; }
  }
  function receiveShellOpen(event) {
    if (!window.__tuominShell) return;
    const detail = event.detail || {}, tab = detail.tab === 'original' ? 'preview' : detail.tab;
    if (!['preview','answer','records'].includes(tab)) return;
    showTab(tab);
    if (detail.clipboard_mapping) {
      mappingNamespace = typeof detail.namespace_id === 'string' ? detail.namespace_id : null;
      $('#clipboardMapping').hidden = false;
      $('#clipboardMapMessage').textContent = mappingNamespace ? '点「显示剪贴板对照表」查看当前会话的占位符与原值。' : '尚无剪贴板会话，请先执行一次脱敏。';
      $('#clipboardMapUnlock').disabled = !mappingNamespace;
      $('#clipboardMapping').scrollIntoView({block:'center'});
    }
    if (tab === 'preview' && typeof detail.redacted_text === 'string') {
      renderPreview(detail.redacted_text, '#pv_red_out', '#pv_red_counts');
      $('#pv_msg').textContent = (detail.blocked_labels || []).length ? '含不可外发内容：' + detail.blocked_labels.join('、') + '。剪贴板保持原样。' : '剪贴板脱敏结果，仅保留在本页。';
    }
    if (tab === 'answer') {
      // Error notifications deliberately carry no answer text or original values.
      const residuals = [...new Set([...(detail.unknown_placeholders || []), ...(detail.altered_placeholders || [])])];
      $('#an_diff').textContent = '剪贴板回答未还原：' + (detail.error_types || []).join('、') + (detail.error_count ? '（' + Number(detail.error_count) + ' 处）' : '') + (residuals.length ? '；未匹配或被改写的占位符：' + residuals.join('、') : '') + '。请在上方粘贴回答并选择对应恢复包，按现有流程检查；也可更正占位符后从菜单栏重试。';
    }
  }
  async function unlockClipboardMapping() {
    // The mapping already lives in the protected local store; the trusted
    // window reads it over the authenticated admin route and auto-locks.
    const namespace = mappingNamespace;
    if (!namespace) { $('#clipboardMapMessage').textContent = '尚无剪贴板会话，请先执行一次脱敏。'; return; }
    $('#clipboardMapUnlock').disabled = true;
    $('#clipboardMapMessage').textContent = '正在读取…';
    lockMapping('正在读取剪贴板会话的原值');
    const epoch = PV.lockEpoch;
    $('#pv_lock').disabled = false;
    try {
      const data = await api('POST', '/admin/clipboard/namespaces/' + encodeURIComponent(namespace) + '/mapping', {});
      if (epoch !== PV.lockEpoch || document.hidden || !$('#tab-preview').classList.contains('active')) return;
      showUnlockedMapping(data);
      $('#clipboardMapMessage').textContent = '当前剪贴板对照表已显示，90 秒后自动锁定。';
    } catch { if (epoch === PV.lockEpoch) { lockMapping('读取失败'); $('#clipboardMapMessage').textContent = '无法读取，会话可能已过期或被清除。'; } }
    finally { $('#clipboardMapUnlock').disabled = !mappingNamespace; }
  }
  window.TuominShellUI = {renderApps, showTab};
  function recordHotkey(event) {
    const input = event.currentTarget || event.target;
    if (event.key === 'Tab') return;
    event.preventDefault();
    if (event.key === 'Escape') { input.blur(); return; }
    if ((event.key === 'Backspace' || event.key === 'Delete') && !event.metaKey && !event.ctrlKey && !event.altKey) input.value = '';
    else { const value = H.shortcutFromEvent(event, snapshot && snapshot.platform); if (!value) return; input.value = value; }
    settingsDirty = true; refreshHotkeyGlyphs();
  }
  for (const [id] of HOTKEY_FIELDS) {
    const input = $(id); if (!input || !input.addEventListener) continue;
    input.addEventListener('keydown', recordHotkey);
    input.addEventListener('input', refreshHotkeyGlyphs);
  }
  $$('[data-hotkey-clear]').forEach(button => button.onclick = () => { const input = $('#' + button.dataset.hotkeyClear); input.value = ''; settingsDirty = true; refreshHotkeyGlyphs(); });
  async function accessibility(action) {
    const native = bridge(); if (!native || !native.accessibility_action) return;
    try { snapshot.accessibility = await native.accessibility_action(action); renderKeys(); } catch { toast('无法读取辅助功能权限状态'); }
  }
  if ($('#shellAccessGrant')) $('#shellAccessGrant').onclick = () => accessibility('prompt');
  if ($('#shellAccessOpen')) $('#shellAccessOpen').onclick = () => accessibility('settings');
  $$('[data-onboard-go]').forEach(button => button.onclick = async () => { const tab = button.dataset.onboardGo; await saveNative(true); if ($('#shellOnboarding').open) $('#shellOnboarding').close(); showTab(tab); });
  renderApps(window.__tuominRegisteredApps || []);
  $('#copyMcp').onclick = () => copyText($('#mcpCommand').textContent);
  $$('#tabs button').forEach(button => button.addEventListener('click', () => {
    button.closest('details').open = true;
    if (button.dataset.tab !== 'preview') { mappingNamespace = null; $('#clipboardMapping').hidden = true; }
    if (button.dataset.tab === 'onboard') refreshCalls();
    if (button.dataset.tab === 'settings') refreshNative();
  }));
  $$('#shellSettings input, #shellSettings select').forEach(input => input.addEventListener('input', () => { settingsDirty = true; }));
  $('#shellIdle').onchange = () => { $('#shellIdleCustom').hidden = $('#shellIdle').value !== 'custom'; settingsDirty = true; };
  $('#saveShellSettings').onclick = () => saveNative(false);
  $('#finishShellOnboarding').onclick = () => saveNative(true);
  $('#showShellOnboarding').onclick = openOnboarding;
  $('#laterShellOnboarding').onclick = () => $('#shellOnboarding').close();
  $('#clipboardMapUnlock').onclick = unlockClipboardMapping;
  window.addEventListener('tuomin-shell-ready', refreshNative);
  window.addEventListener('pywebviewready', refreshNative);
  window.addEventListener('tuomin-shell-open', receiveShellOpen);
  window.addEventListener('blur', () => { lockMapping('已随窗口离开锁定'); });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) { lockMapping('已随窗口隐藏锁定'); }
    else { refreshNative(); refreshCalls(); }
  });
  setInterval(refreshCalls, 3000);
  setInterval(refreshNative, 5000);
  refreshNative();
  // External browsers and --headless have no native bootstrap.
  if (typeof fetch === 'function') fetch('/api/v1/runtime-mode').then(r => r.json()).then(mode => {
    if (mode.demo) window.__tuominDemo = true;
    window.__tuominPublicLite = !!mode.public_lite;
    window.__tuominRulesWorkbench = !!mode.rules_workbench;
    if (mode.demo || mode.public_lite) applyShellMode();
  }).catch(() => {});
}

if (typeof module !== 'undefined' && module.exports) module.exports = TuominShellHelpers;
else initTuominShellUI();
