/*
 * 浏览器试用宿主（taskpane.html?host=mock）：页面左侧一份可编辑的示例文档，
 * 不连接 Word 或 WPS。用来在浏览器里看界面、跑通流程和做回归。
 */
(function () {
  "use strict";

  var shared = window.TuominAddin;
  var DOC_KEY = "tuomin_addin_mock_doc_id";
  var SAMPLE = [
    "设备采购合同",
    "",
    "合同编号：HT-2026-CG-0457",
    "",
    "甲方：示例重工集团有限公司",
    "乙方：星河精密设备有限公司",
    "",
    "一、甲方向乙方采购数控机床 2 台，合同总价人民币 3,860,000 元。",
    "二、单台设备毛重 12.5 吨，净重 11.8 吨，由乙方负责运输。",
    "三、乙方联系人张明远，电话 13800138000，邮箱 zhang.my@xinghe-example.com。",
    "四、货款支付至乙方账户，开户行示例银行城南支行，账号：6222021234567890123。",
    "五、乙方统一社会信用代码：91310000MA1FL5XX3N。",
    "六、本合同自 2026年12月1日 起生效，示例重工集团有限公司与星河精密设备有限公司各执一份。"
  ].join("\n");

  var body = null;

  function text() {
    /* innerText 会把 <div>/<br> 换成换行，和用户看到的一致。 */
    return shared.normalizeText(body.innerText || body.textContent || "");
  }

  function setText(value) {
    body.textContent = value;
  }

  function positions(haystack, needle) {
    var found = [];
    var at = haystack.indexOf(needle);
    while (at !== -1) {
      found.push(at);
      at = haystack.indexOf(needle, at + needle.length);
    }
    return found;
  }

  window.TuominHosts.mock = {
    kind: "mock",

    detect: function () {
      return false;
    },

    init: function () {
      document.body.className += " mock";
      document.getElementById("mockDoc").hidden = false;
      body = document.getElementById("mockDocBody");
      setText(SAMPLE);
      try {
        window.sessionStorage.removeItem(DOC_KEY);
      } catch (e) {}
      return Promise.resolve();
    },

    readText: function () {
      return Promise.resolve({ text: text(), notes: [] });
    },

    getDocId: function () {
      try {
        return Promise.resolve(window.sessionStorage.getItem(DOC_KEY) || "");
      } catch (e) {
        return Promise.resolve("");
      }
    },

    getDocKey: function () {
      return this.getDocId().then(function (id) {
        return id + "|mock";
      });
    },

    setDocId: function (id) {
      try {
        window.sessionStorage.setItem(DOC_KEY, id);
      } catch (e) {}
      return Promise.resolve();
    },

    applyOps: function (ops) {
      var current = text();
      var edits = [];
      var results = [];
      for (var i = 0; i < ops.length; i++) {
        var found = shared.findable(ops[i].find) ? positions(current, ops[i].find) : [];
        var picked = shared.pickOccurrences(found.length, ops[i].nth, ops[i].total);
        for (var j = 0; j < picked.length; j++) {
          var at = found[picked[j]];
          edits.push({ story: 0, start: at, end: at + ops[i].find.length, op: i });
        }
        results.push({ found: found.length, replaced: picked.length });
      }
      /* 先在没改动的文字上定好所有位置，再从后往前替换。 */
      var dropped = [];
      var plan = shared.planEdits(edits, dropped);
      for (var d = 0; d < dropped.length; d++) {
        results[dropped[d].op].replaced--;
      }
      for (var k = 0; k < plan.length; k++) {
        current = current.slice(0, plan[k].start) + ops[plan[k].op].replace + current.slice(plan[k].end);
      }
      setText(current);
      return Promise.resolve({ results: results, notes: [] });
    },

    jump: function (find, index) {
      var current = text();
      var found = positions(current, find);
      if (!found.length) {
        return Promise.resolve({ ok: false, total: 0 });
      }
      var at = found[index % found.length];
      body.innerHTML = "";
      body.appendChild(document.createTextNode(current.slice(0, at)));
      var mark = document.createElement("mark");
      mark.textContent = find;
      body.appendChild(mark);
      body.appendChild(document.createTextNode(current.slice(at + find.length)));
      if (mark.scrollIntoView) {
        mark.scrollIntoView({ block: "center" });
      }
      return Promise.resolve({ ok: true, total: found.length });
    }
  };
})();
