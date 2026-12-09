/*
 * Tuomin Word / WPS 任务窗格：流程和界面。
 *
 * 读当前文档文字 → 本机网关识别 → 把占位符写回文档 → 列出每一项供复核。
 * 和文档打交道的部分都在宿主适配脚本里（host-wps.js / host-word.js /
 * host-mock.js），这里只调它们的统一接口：
 *   init() readText() getDocId() setDocId(id) applyOps(ops) jump(find, index)
 *
 * 写成 ES5：旧版 Word 的任务窗格是 IE11 内核。
 */
(function () {
  "use strict";

  var shared = window.TuominAddin;
  var hosts = window.TuominHosts;
  var tokenMatch = /\/office-addin\/t\/([^\/]+)\//.exec(window.location.pathname);
  var TOKEN = tokenMatch ? tokenMatch[1] : "";
  var API = window.location.protocol + "//" + window.location.host + "/office-addin/api/";
  var APP_KEY = "tuomin_addin_app";
  var TOUR_KEY = "tuomin_addin_tour_done";
  var SOURCE_NAMES = {
    rule: "规则",
    public_context_rule: "规则",
    dictionary: "词典",
    model: "模型",
    manual: "手动",
    declared_value: "指定",
    session_mapping: "已有",
    alias: "简称"
  };

  var host = null;
  var state = {
    busy: false,
    ready: false,
    docKey: null,
    docId: "",
    items: [],
    query: "",
    placeholderRe: null,
    cursor: {},
    currentKey: ""
  };

  var el = {};

  /* ---------------------------------------------------------------- */
  /* 小工具                                                            */
  /* ---------------------------------------------------------------- */
  function byId(id) {
    return document.getElementById(id);
  }

  function queryParam(name) {
    var match = new RegExp("[?&]" + name + "=([^&#]*)").exec(window.location.search);
    return match ? decodeURIComponent(match[1]) : "";
  }

  function remember(key, value) {
    try {
      window.localStorage.setItem(key, value);
    } catch (e) {}
  }

  function recall(key) {
    try {
      return window.localStorage.getItem(key) || "";
    } catch (e) {
      return "";
    }
  }

  function api(method, path, body) {
    return new Promise(function (resolve) {
      var xhr = new XMLHttpRequest();
      xhr.open(method, API + path, true);
      xhr.setRequestHeader("x-tuomin-addin-token", TOKEN);
      if (body !== undefined) {
        xhr.setRequestHeader("Content-Type", "application/json");
      }
      xhr.onreadystatechange = function () {
        if (xhr.readyState !== 4) {
          return;
        }
        var data = null;
        try {
          data = JSON.parse(xhr.responseText);
        } catch (e) {}
        resolve({ status: xhr.status, data: data || {} });
      };
      xhr.send(body === undefined ? null : JSON.stringify(body));
    });
  }

  function errorMessage(response, fallback) {
    if (response.status === 0) {
      return "连不上 Tuomin：请确认 Tuomin 正在运行";
    }
    var error = response.data && response.data.error;
    if (error && error.message && /[一-鿿]/.test(error.message)) {
      return error.message;
    }
    if (response.status === 503) {
      return "识别组件还没准备好，请稍后再试";
    }
    return fallback;
  }

  function setStatus(text, kind) {
    el.status.textContent = text;
    el.status.className = "status" + (kind ? " " + kind : "");
  }

  function setWarnings(lines) {
    el.warnings.innerHTML = "";
    for (var i = 0; i < lines.length; i++) {
      var li = document.createElement("li");
      li.textContent = lines[i];
      el.warnings.appendChild(li);
    }
    el.warnings.hidden = lines.length === 0;
  }

  function setBusy(busy) {
    state.busy = busy;
    el.redact.disabled = busy || !state.ready;
    el.restore.disabled = busy || !state.ready;
    el.app.disabled = busy;
    var switches = el.listBody.getElementsByTagName("button");
    for (var i = 0; i < switches.length; i++) {
      switches[i].disabled = busy;
    }
  }

  function itemKey(original, placeholder) {
    return original + "\u0000" + placeholder;
  }

  function findItem(key) {
    for (var i = 0; i < state.items.length; i++) {
      if (state.items[i].key === key) {
        return state.items[i];
      }
    }
    return null;
  }

  function preview(values, limit) {
    var shown = values.slice(0, limit).join("、");
    return values.length > limit ? shown + " 等 " + values.length + " 项" : shown;
  }

  /* ---------------------------------------------------------------- */
  /* 列表                                                              */
  /* ---------------------------------------------------------------- */
  function visibleItems() {
    var query = state.query.toLowerCase();
    var result = [];
    for (var i = 0; i < state.items.length; i++) {
      var item = state.items[i];
      if (
        !query ||
        item.original.toLowerCase().indexOf(query) !== -1 ||
        item.placeholder.toLowerCase().indexOf(query) !== -1 ||
        item.labelName.toLowerCase().indexOf(query) !== -1
      ) {
        result.push(item);
      }
    }
    return result;
  }

  function renderList() {
    var items = visibleItems();
    var enabled = 0;
    var places = 0;
    var i;
    for (i = 0; i < state.items.length; i++) {
      if (state.items[i].enabled) {
        enabled++;
        places += state.items[i].count;
      }
    }
    el.listSection.hidden = state.items.length === 0;
    el.listSummary.textContent = enabled + " 项 · " + places + " 处";
    el.listBody.innerHTML = "";
    if (!items.length) {
      var empty = document.createElement("div");
      empty.className = "empty";
      empty.textContent = "没有匹配的项";
      el.listBody.appendChild(empty);
      return;
    }
    var groups = {};
    var order = [];
    for (i = 0; i < items.length; i++) {
      var name = items[i].labelName;
      if (!groups[name]) {
        groups[name] = [];
        order.push(name);
      }
      groups[name].push(items[i]);
    }
    for (i = 0; i < order.length; i++) {
      var title = document.createElement("div");
      title.className = "group-title";
      title.textContent = order[i] + "（" + groups[order[i]].length + "）";
      el.listBody.appendChild(title);
      for (var j = 0; j < groups[order[i]].length; j++) {
        el.listBody.appendChild(renderRow(groups[order[i]][j]));
      }
    }
  }

  function renderRow(item) {
    var row = document.createElement("div");
    row.className = "row" + (item.enabled ? "" : " off") + (item.key === state.currentKey ? " current" : "");
    row.setAttribute("data-key", item.key);
    row.setAttribute("tabindex", "0");
    row.title = "点击跳到文档里的位置";

    var main = document.createElement("div");
    main.className = "row-main";
    var original = document.createElement("span");
    original.className = "row-original";
    original.textContent = item.original;
    var placeholder = document.createElement("span");
    placeholder.className = "row-placeholder";
    placeholder.textContent = item.placeholder;
    main.appendChild(original);
    main.appendChild(placeholder);

    var meta = document.createElement("div");
    meta.className = "row-meta";
    meta.appendChild(document.createTextNode(item.count + " 处"));
    if (SOURCE_NAMES[item.source]) {
      var tag = document.createElement("span");
      tag.className = "tag";
      tag.textContent = SOURCE_NAMES[item.source];
      meta.appendChild(tag);
    }

    var toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "switch" + (item.enabled ? " on" : "");
    toggle.setAttribute("data-toggle", item.key);
    toggle.setAttribute("role", "switch");
    toggle.setAttribute("aria-checked", item.enabled ? "true" : "false");
    toggle.setAttribute("aria-label", (item.enabled ? "不脱敏：" : "脱敏：") + item.original);
    toggle.title = item.enabled ? "关掉后这一项恢复成原文" : "打开后这一项重新脱敏";
    toggle.disabled = state.busy;

    row.appendChild(main);
    row.appendChild(meta);
    row.appendChild(toggle);
    return row;
  }

  /* ---------------------------------------------------------------- */
  /* 流程：打开时恢复列表                                               */
  /* ---------------------------------------------------------------- */
  function reloadList() {
    return host.getDocId().then(function (docId) {
      state.docId = docId || "";
      if (!state.docId) {
        state.items = [];
        renderList();
        return;
      }
      return Promise.all([api("POST", "doc", { doc_id: state.docId }), host.readText()]).then(function (results) {
        var response = results[0];
        var text = results[1].text;
        state.items = [];
        if (response.status !== 200) {
          renderList();
          return;
        }
        var excluded = {};
        var i;
        for (i = 0; i < response.data.excluded.length; i++) {
          excluded[response.data.excluded[i]] = true;
        }
        for (i = 0; i < response.data.entries.length; i++) {
          var entry = response.data.entries[i];
          var off = excluded[entry.original] === true;
          var count = shared.countOccurrences(text, off ? entry.original : entry.placeholder);
          if (count > 0) {
            state.items.push({
              key: itemKey(entry.original, entry.placeholder),
              original: entry.original,
              placeholder: entry.placeholder,
              label: entry.label,
              labelName: entry.label_name || entry.label,
              source: "",
              enabled: !off,
              count: count
            });
          }
        }
        renderList();
      });
    });
  }

  /*
   * WPS 整个程序只有一个侧栏，切换文档时页面不会重新加载。每次操作前、以及
   * 定时检查一下当前是不是还是同一份文档：换了就丢掉旧列表，按新文档重新加载。
   * 否则会拿上一份文档的记录去脱敏、还原这一份。
   */
  function documentKey() {
    return typeof host.getDocKey === "function" ? host.getDocKey() : host.getDocId();
  }

  function syncDocument() {
    return documentKey().then(function (key) {
      if (key === state.docKey) {
        return false;
      }
      state.docKey = key;
      state.docId = "";
      state.items = [];
      state.cursor = {};
      state.currentKey = "";
      setWarnings([]);
      return reloadList().then(function () {
        return true;
      });
    });
  }

  function watchDocument() {
    function check() {
      if (state.busy || !state.ready || (shared.tour && shared.tour.isOpen())) {
        return;
      }
      syncDocument().then(
        function (changed) {
          if (changed) {
            setStatus(state.items.length ? "已切换到另一份文档，下面是它的脱敏项" : "已切换到另一份文档");
          }
        },
        function () {}
      );
    }
    if (typeof host.watch === "function") {
      host.watch(check);
    }
    window.setInterval(check, 1500);
    window.addEventListener("focus", check);
  }

  /* 列表里的次数按文档当前的文字重新数，不在旧次数上累加（撤销、还原以后旧列表会过期）。 */
  function recount(text) {
    var kept = [];
    for (var i = 0; i < state.items.length; i++) {
      var item = state.items[i];
      item.count = shared.countOccurrences(text, item.enabled ? item.placeholder : item.original);
      if (item.count > 0) {
        kept.push(item);
      }
    }
    state.items = kept;
  }

  /* ---------------------------------------------------------------- */
  /* 流程：脱敏                                                        */
  /* ---------------------------------------------------------------- */
  function redact() {
    if (state.busy) {
      return;
    }
    setBusy(true);
    setWarnings([]);
    setStatus("正在读取文档…");
    var notes = [];
    syncDocument()
      .then(function () {
        return host.readText();
      })
      .then(function (doc) {
        notes = doc.notes || [];
        if (!doc.text || !doc.text.replace(/\s/g, "")) {
          setStatus("文档里没有可脱敏的文字", "error");
          return null;
        }
        setStatus("正在识别敏感信息…");
        return api("POST", "redact", { doc_id: state.docId, text: doc.text, app_id: el.app.value });
      })
      .then(function (response) {
        if (!response) {
          return null;
        }
        if (response.status !== 200) {
          setStatus(errorMessage(response, "脱敏没有完成"), "error");
          return null;
        }
        var data = response.data;
        var saveId = data.doc_id !== state.docId ? host.setDocId(data.doc_id) : Promise.resolve();
        state.docId = data.doc_id;
        var active = [];
        var ops = [];
        for (var i = 0; i < data.ops.length; i++) {
          var op = data.ops[i];
          if (!op.excluded) {
            active.push(op);
            ops.push({ find: op.original, replace: op.replacement, nth: op.nth, total: op.total });
          }
        }
        setStatus("正在写回文档…");
        return saveId
          .then(function () {
            /* 写进文档的编号也是文档身份的一部分，记下新身份，免得被当成换了文档。 */
            return documentKey().then(function (key) {
              state.docKey = key;
            });
          })
          .then(function () {
            return ops.length ? host.applyOps(ops) : { results: [], notes: [] };
          })
          .then(function (applied) {
            return host.readText().then(function (after) {
              finishRedact(data, active, applied, notes, after.text);
            });
          });
      })
      .then(null, function (error) {
        setStatus("出错了：" + (error && error.message ? error.message : error), "error");
      })
      .then(function () {
        setBusy(false);
      });
  }

  function finishRedact(data, active, applied, notes, textAfter) {
    var warnings = notes.concat(applied.notes || []);
    var missed = [];
    var places = 0;
    var itemCount = 0;
    var seen = {};
    var kept = [];
    var i;

    /* 之前已经换成占位符的旧项目这次不会再被识别到，继续留在列表里。 */
    for (i = 0; i < state.items.length; i++) {
      kept.push(state.items[i]);
    }
    state.items = [];

    for (i = 0; i < active.length; i++) {
      var op = active[i];
      var result = applied.results[i] || { found: 0, replaced: 0 };
      if (result.replaced > 0) {
        places += result.replaced;
        itemCount++;
        state.items.push({
          key: itemKey(op.original, op.replacement),
          original: op.original,
          placeholder: op.replacement,
          label: op.label,
          labelName: op.label_name || op.label,
          source: op.source,
          enabled: true,
          count: result.replaced
        });
        seen[itemKey(op.original, op.replacement)] = true;
      } else {
        missed.push(op.original);
      }
    }
    for (i = 0; i < data.ops.length; i++) {
      var off = data.ops[i];
      if (off.excluded && !seen[itemKey(off.original, off.replacement)]) {
        seen[itemKey(off.original, off.replacement)] = true;
        state.items.push({
          key: itemKey(off.original, off.replacement),
          original: off.original,
          placeholder: off.replacement,
          label: off.label,
          labelName: off.label_name || off.label,
          source: off.source,
          enabled: false,
          count: off.total
        });
      }
    }
    for (i = 0; i < kept.length; i++) {
      if (!seen[kept[i].key]) {
        state.items.push(kept[i]);
      }
    }
    recount(textAfter);

    if (missed.length) {
      warnings.push("有 " + missed.length + " 项没能在文档里定位，仍是原文：" + preview(missed, 3));
    }
    if (data.blocked_label_names && data.blocked_label_names.length) {
      warnings.push("文档里有按规则禁止外发的内容：" + data.blocked_label_names.join("、"));
    }
    if (data.foreign_placeholders && data.foreign_placeholders.length) {
      warnings.push("文档里有不属于这份文档的占位符，没有改动：" + preview(data.foreign_placeholders, 3));
    }
    if (data.detectors && data.detectors.degraded) {
      warnings.push("识别模型没有启用，这次只用了规则和词典，人名、单位名可能漏掉");
    }
    for (i = 0; i < (data.warnings || []).length; i++) {
      if (data.warnings[i] && data.warnings[i].message) {
        warnings.push(data.warnings[i].message);
      }
    }
    setWarnings(warnings);
    renderList();
    if (places > 0) {
      setStatus("已脱敏 " + places + " 处，共 " + itemCount + " 项", "ok");
    } else if (missed.length) {
      setStatus("识别到 " + missed.length + " 项，但没能写回文档", "error");
    } else {
      setStatus("没有发现新的敏感信息", "ok");
    }
  }

  /* ---------------------------------------------------------------- */
  /* 流程：还原                                                        */
  /* ---------------------------------------------------------------- */
  function restore() {
    if (state.busy) {
      return;
    }
    setBusy(true);
    setWarnings([]);
    setStatus("正在读取文档…");
    syncDocument()
      .then(function () {
        return host.readText();
      })
      .then(function (doc) {
        var found = doc.text.match(state.placeholderRe) || [];
        if (!found.length) {
          setStatus("文档里没有占位符，不需要还原");
          return null;
        }
        if (!state.docId) {
          setStatus("这份文档没有本机的脱敏记录：请到 Tuomin 工作台用「回填」还原", "error");
          return null;
        }
        return api("POST", "restore", { doc_id: state.docId, placeholders: found });
      })
      .then(function (response) {
        if (!response) {
          return null;
        }
        if (response.status !== 200) {
          setStatus(errorMessage(response, "还原没有完成"), "error");
          return null;
        }
        var pairs = response.data.pairs;
        var ops = [];
        for (var i = 0; i < pairs.length; i++) {
          ops.push({ find: pairs[i].placeholder, replace: pairs[i].original, nth: null, total: 0 });
        }
        if (!ops.length) {
          setStatus("这些占位符不属于这份文档的脱敏记录", "error");
          return null;
        }
        setStatus("正在写回文档…");
        return host.applyOps(ops).then(function (applied) {
          var places = 0;
          for (var j = 0; j < applied.results.length; j++) {
            places += applied.results[j].replaced;
          }
          var warnings = applied.notes || [];
          if (response.data.unknown.length) {
            warnings.push("有占位符对不上记录，没有还原：" + preview(response.data.unknown, 3));
          }
          setWarnings(warnings);
          /* 关掉的项目本来就是原文，还原后列表清空。 */
          state.items = [];
          state.currentKey = "";
          renderList();
          setStatus("已还原 " + places + " 处", "ok");
        });
      })
      .then(null, function (error) {
        setStatus("出错了：" + (error && error.message ? error.message : error), "error");
      })
      .then(function () {
        setBusy(false);
      });
  }

  /* ---------------------------------------------------------------- */
  /* 流程：单项开关与定位                                               */
  /* ---------------------------------------------------------------- */
  function toggle(key) {
    var item = findItem(key);
    if (!item || state.busy) {
      return;
    }
    setBusy(true);
    var turnOff = item.enabled;
    var op = turnOff
      ? { find: item.placeholder, replace: item.original, nth: null, total: 0 }
      : { find: item.original, replace: item.placeholder, nth: null, total: 0 };
    syncDocument()
      .then(function (changed) {
        if (changed) {
          setStatus("已切换到另一份文档，列表已更新，请重新选择", "error");
          return null;
        }
        return host.applyOps([op]);
      })
      .then(function (applied) {
        if (!applied) {
          return null;
        }
        var replaced = applied.results[0] ? applied.results[0].replaced : 0;
        if (replaced === 0) {
          setStatus("没能在文档里找到这一项，可能已被改动", "error");
          return null;
        }
        item.enabled = !turnOff;
        item.count = replaced;
        delete state.cursor[key];
        renderList();
        setStatus(turnOff ? "已恢复原文：" + item.original : "已重新脱敏：" + item.original, "ok");
        return api("POST", "exclude", { doc_id: state.docId, original: item.original, excluded: turnOff });
      })
      .then(function (response) {
        if (response && response.status !== 200) {
          setWarnings(["这一项的选择没能记住，下次脱敏可能会再次处理它"]);
        }
      })
      .then(null, function (error) {
        setStatus("出错了：" + (error && error.message ? error.message : error), "error");
      })
      .then(function () {
        setBusy(false);
      });
  }

  function jump(key) {
    var item = findItem(key);
    if (!item || state.busy) {
      return;
    }
    var index = state.cursor[key] === undefined ? 0 : state.cursor[key];
    syncDocument()
      .then(function (changed) {
        if (changed) {
          setStatus("已切换到另一份文档，列表已更新");
          return null;
        }
        return host.jump(item.enabled ? item.placeholder : item.original, index);
      })
      .then(function (result) {
        if (!result) {
          return;
        }
        if (!result.ok) {
          setStatus("没能在文档里找到这一项，可能已被改动", "error");
          return;
        }
        state.cursor[key] = result.total > 0 ? (index + 1) % result.total : 0;
        state.currentKey = key;
        var rows = el.listBody.children;
        for (var i = 0; i < rows.length; i++) {
          if (rows[i].getAttribute("data-key")) {
            rows[i].className = rows[i].className.replace(/ current/g, "") +
              (rows[i].getAttribute("data-key") === key ? " current" : "");
          }
        }
        if (result.total > 1) {
          setStatus("第 " + (index + 1) + " / " + result.total + " 处，再点一次看下一处");
        }
      })
      .then(null, function () {
        setStatus("定位失败", "error");
      });
  }

  /* ---------------------------------------------------------------- */
  /* 首次使用指引                                                       */
  /* ---------------------------------------------------------------- */
  function sampleRow(enabled) {
    return function () {
      return renderRow({
        key: "",
        original: "星河精密设备有限公司",
        placeholder: "<ORG_001>",
        labelName: "单位名称",
        source: "model",
        enabled: enabled,
        count: 3
      });
    };
  }

  function tourSteps() {
    var listVisible = function () {
      return el.listSection.hidden ? null : el.listBody;
    };
    return [
      {
        target: null,
        title: "在文档里直接脱敏",
        text: "把合同、报告交给 AI 之前，先在这里把单位名、人名、账号这些换成占位符。识别和映射都只在这台电脑上完成。"
      },
      {
        target: el.app.parentNode,
        title: "先选词典",
        text: "词典里是你维护的单位、项目等名称，选中的词典和它的规则会用在这次脱敏上。不确定就用默认的。"
      },
      {
        target: el.redact,
        title: "一键脱敏当前文档",
        text: "读取文档里的文字，把识别到的敏感信息换成 <ORG_001> 这样的占位符，直接写回文档。建议先另存一份再操作。"
      },
      {
        target: listVisible,
        title: "逐项复核",
        text: "脱敏后这里列出每一项：原文、换成了什么、出现几处、是规则还是模型认出来的。点一行，文档会跳到对应位置。",
        sample: sampleRow(true)
      },
      {
        target: listVisible,
        title: "认错了就关掉",
        text: "比如把“毛重”当成了人名：关掉这一项的开关，文档里立刻恢复原文，这份文档以后再脱敏也不会动它。",
        sample: sampleRow(false)
      },
      {
        target: el.restore,
        title: "AI 改完后还原",
        text: "把 AI 处理过的内容放回这份文档，点还原，占位符会换回原文。还原靠本机保存的记录，文档发给别人后对方还原不了。"
      }
    ];
  }

  function startTour() {
    if (shared.tour.isOpen()) {
      return;
    }
    shared.tour.start(tourSteps(), function () {
      remember(TOUR_KEY, "1");
    });
  }

  /* ---------------------------------------------------------------- */
  /* 启动                                                              */
  /* ---------------------------------------------------------------- */
  function pickHost() {
    var asked = queryParam("host");
    if (asked && hosts[asked]) {
      return hosts[asked];
    }
    if (hosts.wps && hosts.wps.detect()) {
      return hosts.wps;
    }
    if (hosts.word && hosts.word.detect()) {
      return hosts.word;
    }
    return null;
  }

  function fillApps(data) {
    el.app.innerHTML = "";
    var options = [];
    var hasDefault = false;
    var i;
    for (i = 0; i < data.apps.length; i++) {
      options.push(data.apps[i]);
      if (data.apps[i].app_id === data.default_app) {
        hasDefault = true;
      }
    }
    if (!hasDefault) {
      /* 空值交给网关决定：有默认应用就用它，没有就只用规则。 */
      options.unshift({ app_id: "", name: data.default_app ? "默认" : "不使用词典（只用规则）" });
    }
    for (i = 0; i < options.length; i++) {
      var option = document.createElement("option");
      option.value = options[i].app_id;
      option.textContent = options[i].name;
      el.app.appendChild(option);
    }
    var wanted = recall(APP_KEY) || (hasDefault ? data.default_app : "");
    for (i = 0; i < el.app.options.length; i++) {
      if (el.app.options[i].value === wanted) {
        el.app.selectedIndex = i;
      }
    }
  }

  function bind() {
    el.redact.onclick = redact;
    el.restore.onclick = restore;
    byId("btnTour").onclick = startTour;
    el.app.onchange = function () {
      remember(APP_KEY, el.app.value);
    };
    el.search.oninput = function () {
      state.query = el.search.value.replace(/^\s+|\s+$/g, "");
      renderList();
    };
    el.listBody.onclick = function (event) {
      var node = event.target;
      while (node && node !== el.listBody) {
        if (node.getAttribute && node.getAttribute("data-toggle")) {
          toggle(node.getAttribute("data-toggle"));
          return;
        }
        if (node.getAttribute && node.getAttribute("data-key")) {
          jump(node.getAttribute("data-key"));
          return;
        }
        node = node.parentNode;
      }
    };
    el.listBody.onkeydown = function (event) {
      var key = event.target && event.target.getAttribute && event.target.getAttribute("data-key");
      if (key && (event.keyCode === 13 || event.keyCode === 32)) {
        event.preventDefault();
        jump(key);
      }
    };
  }

  function start() {
    el.status = byId("statusLine");
    el.warnings = byId("warnings");
    el.redact = byId("btnRedact");
    el.restore = byId("btnRestore");
    el.app = byId("appSelect");
    el.listSection = byId("listSection");
    el.listSummary = byId("listSummary");
    el.listBody = byId("listBody");
    el.search = byId("listSearch");
    bind();

    host = pickHost();
    if (!host) {
      setStatus("请从 WPS 或 Word 里打开这个侧栏", "error");
      return;
    }
    if (!TOKEN) {
      setStatus("插件地址不完整，请在 Tuomin 里重新安装插件", "error");
      return;
    }
    if (typeof host.prepare === "function") {
      host.prepare(function (error) {
        if (error) {
          setStatus(error.message, "error");
          return;
        }
        launch();
      });
    } else {
      launch();
    }
  }

  function launch() {
    host
      .init()
      .then(function () {
        return api("GET", "status");
      })
      .then(function (response) {
        if (response.status !== 200) {
          setStatus(errorMessage(response, "连不上 Tuomin"), "error");
          return null;
        }
        byId("versionText").textContent = "Tuomin " + response.data.version;
        state.placeholderRe = new RegExp(response.data.placeholder_pattern, "g");
        fillApps(response.data);
        state.ready = true;
        return syncDocument().then(function () {
          setBusy(false);
          watchDocument();
          setStatus(state.items.length ? "这份文档之前脱敏过，下面是当前的脱敏项" : "准备好了");
          if (!recall(TOUR_KEY)) {
            startTour();
          }
        });
      })
      .then(null, function (error) {
        setStatus("启动失败：" + (error && error.message ? error.message : error), "error");
      });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
