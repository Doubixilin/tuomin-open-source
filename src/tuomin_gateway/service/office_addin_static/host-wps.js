/*
 * WPS 文字宿主：用 WPS 的 JS 接口（和 Word 的 VBA 对象模型同构）读写当前文档。
 *
 * 定位一律用"查找"，不用字符偏移：域、隐藏文字、脚注引用都会让偏移和读出来的
 * 文字对不上，查找不会。每一步先在没改动的文档上把要换的位置全部找齐，再从后
 * 往前逐个替换。
 *
 * 文档分成多个"故事"（正文、页眉、页脚、文本框、脚注、批注……），每个故事有
 * 自己的位置坐标，都要读、都要换。
 */
(function () {
  "use strict";

  var shared = window.TuominAddin;
  var DOC_PROPERTY = "TUOMIN_DOC_ID";
  var MAX_STORY_TYPE = 17;
  var MAX_LINKED_STORIES = 200;
  var MAX_MATCHES = 20000;
  var WD_COLLAPSE_END = 0;
  var WD_FIND_STOP = 0;
  var WD_REPLACE_NONE = 0;
  var MSO_PROPERTY_STRING = 4;

  function application() {
    try {
      if (typeof window.Application !== "undefined" && window.Application) {
        return window.Application;
      }
    } catch (e) {}
    try {
      if (typeof wps !== "undefined" && wps) {
        if (typeof wps.WpsApplication === "function") {
          return wps.WpsApplication();
        }
        if (wps.Application) {
          return wps.Application;
        }
      }
    } catch (e2) {}
    try {
      if (window.parent && window.parent !== window && window.parent.Application) {
        return window.parent.Application;
      }
    } catch (e3) {}
    return null;
  }

  function activeDocument() {
    var app = application();
    var doc = null;
    try {
      doc = app ? app.ActiveDocument : null;
    } catch (e) {}
    if (!doc) {
      throw new Error("没有打开的文档");
    }
    return doc;
  }

  function attempt(work) {
    return new Promise(function (resolve, reject) {
      try {
        resolve(work());
      } catch (error) {
        reject(error);
      }
    });
  }

  function stories(doc) {
    var list = [];
    for (var type = 1; type <= MAX_STORY_TYPE; type++) {
      var range = null;
      try {
        range = doc.StoryRanges.Item(type);
      } catch (e) {
        range = null;
      }
      var guard = 0;
      while (range && guard++ < MAX_LINKED_STORIES) {
        list.push(range);
        var next = null;
        try {
          next = range.NextStoryRange;
        } catch (e2) {
          next = null;
        }
        range = next;
      }
    }
    if (!list.length) {
      list.push(doc.Content);
    }
    return list;
  }

  /* 一个故事里所有匹配的位置，按出现顺序。 */
  function findAll(story, findText) {
    var matches = [];
    var range;
    try {
      range = story.Duplicate;
    } catch (e) {
      return matches;
    }
    var escaped = shared.escapeFind(findText);
    var lastEnd = -1;
    while (matches.length < MAX_MATCHES) {
      var hit = false;
      try {
        /* 每次都把参数传全，不依赖查找对象上残留的设置。
           参数依次是：文字、区分大小写、全字匹配、通配符、同音、所有词形、
           向后、到头停止、带格式、替换为、替换方式。 */
        hit = range.Find.Execute(escaped, true, false, false, false, false, true, WD_FIND_STOP, false, "", WD_REPLACE_NONE);
      } catch (e2) {
        hit = false;
      }
      if (!hit) {
        break;
      }
      var start = range.Start;
      var end = range.End;
      if (end <= start || start < lastEnd) {
        break;
      }
      matches.push({ start: start, end: end });
      lastEnd = end;
      range.Collapse(WD_COLLAPSE_END);
    }
    return matches;
  }

  function collect(list, findText) {
    var all = [];
    if (!shared.findable(findText)) {
      return all;
    }
    for (var s = 0; s < list.length; s++) {
      var found = findAll(list[s], findText);
      for (var i = 0; i < found.length; i++) {
        all.push({ story: s, start: found[i].start, end: found[i].end });
      }
    }
    return all;
  }

  function readProperty(doc) {
    try {
      var value = doc.CustomDocumentProperties.Item(DOC_PROPERTY).Value;
      if (value) {
        return String(value);
      }
    } catch (e) {}
    try {
      var variable = doc.Variables.Item(DOC_PROPERTY).Value;
      if (variable) {
        return String(variable);
      }
    } catch (e2) {}
    return "";
  }

  function writeProperty(doc, value) {
    try {
      doc.CustomDocumentProperties.Item(DOC_PROPERTY).Value = value;
      return;
    } catch (e) {}
    try {
      doc.CustomDocumentProperties.Add(DOC_PROPERTY, false, MSO_PROPERTY_STRING, value);
      return;
    } catch (e2) {}
    try {
      doc.Variables.Item(DOC_PROPERTY).Value = value;
      return;
    } catch (e3) {}
    doc.Variables.Add(DOC_PROPERTY, value);
  }

  window.TuominHosts.wps = {
    kind: "wps",

    detect: function () {
      return application() !== null;
    },

    init: function () {
      return attempt(function () {
        if (!application()) {
          throw new Error("没有连上 WPS");
        }
      });
    },

    readText: function () {
      return attempt(function () {
        var doc = activeDocument();
        var list = stories(doc);
        var parts = [];
        for (var i = 0; i < list.length; i++) {
          var text = "";
          try {
            text = list[i].Text;
          } catch (e) {}
          parts.push(shared.normalizeText(text));
        }
        var notes = [];
        try {
          if (doc.Revisions.Count > 0) {
            notes.push("文档里还有没处理的修订，修订里的旧文字不会被脱敏；外发前请先接受或拒绝全部修订");
          }
        } catch (e2) {}
        return { text: parts.join("\n"), notes: notes };
      });
    },

    getDocId: function () {
      return attempt(function () {
        return readProperty(activeDocument());
      });
    },

    setDocId: function (id) {
      return attempt(function () {
        writeProperty(activeDocument(), id);
      });
    },

    /* 切换、打开文档时立刻通知侧栏（监听 WindowActivate / DocumentOpen）。
       定时检查仍保留，事件接口不可用时兜底。 */
    watch: function (callback) {
      var root = null;
      try {
        root = (typeof wps !== "undefined" && wps && wps.ApiEvent) || (application() && application().ApiEvent);
      } catch (e) {
        root = null;
      }
      if (!root || typeof root.AddApiEventListener !== "function") {
        return false;
      }
      var timer = null;
      var handler = function () {
        if (timer) {
          window.clearTimeout(timer);
        }
        timer = window.setTimeout(callback, 200);
      };
      var bound = false;
      var names = ["WindowActivate", "DocumentOpen", "DocumentNew"];
      for (var i = 0; i < names.length; i++) {
        try {
          root.AddApiEventListener(names[i], handler);
          bound = true;
        } catch (e2) {}
      }
      return bound;
    },

    /* 文档身份：脱敏记录编号 + 完整路径（没保存过的新文档只有名字）。 */
    getDocKey: function () {
      return attempt(function () {
        var doc = activeDocument();
        var name = "";
        try {
          name = String(doc.FullName || doc.Name || "");
        } catch (e) {}
        return readProperty(doc) + "|" + name;
      });
    },

    applyOps: function (ops) {
      return attempt(function () {
        var app = application();
        var doc = activeDocument();
        var list = stories(doc);
        var edits = [];
        var results = [];
        var notes = [];
        var i;
        for (i = 0; i < ops.length; i++) {
          var all = collect(list, ops[i].find);
          var picked = shared.pickOccurrences(all.length, ops[i].nth, ops[i].total);
          for (var j = 0; j < picked.length; j++) {
            var hit = all[picked[j]];
            edits.push({ story: hit.story, start: hit.start, end: hit.end, op: i });
          }
          results.push({ found: all.length, replaced: picked.length });
        }
        var dropped = [];
        var plan = shared.planEdits(edits, dropped);
        for (i = 0; i < dropped.length; i++) {
          results[dropped[i].op].replaced--;
        }

        /* 开着修订时，替换会变成"删除原文 + 插入占位符"，原文仍留在文件里。
           替换期间先关掉，做完恢复。 */
        var tracking = false;
        try {
          tracking = doc.TrackRevisions === true;
          if (tracking) {
            doc.TrackRevisions = false;
          }
        } catch (e) {
          tracking = false;
        }
        try {
          app.ScreenUpdating = false;
        } catch (e2) {}

        var failed = 0;
        try {
          for (i = 0; i < plan.length; i++) {
            try {
              var target = list[plan[i].story].Duplicate;
              target.SetRange(plan[i].start, plan[i].end);
              target.Text = ops[plan[i].op].replace;
            } catch (e3) {
              failed++;
              results[plan[i].op].replaced--;
            }
          }
        } finally {
          try {
            app.ScreenUpdating = true;
          } catch (e4) {}
          if (tracking) {
            try {
              doc.TrackRevisions = true;
            } catch (e5) {}
          }
        }
        if (failed) {
          notes.push("有 " + failed + " 处没能改动（可能是受保护的区域）");
        }
        if (tracking) {
          notes.push("文档开着修订：这次替换没有记入修订");
        }
        return { results: results, notes: notes };
      });
    },

    jump: function (find, index) {
      return attempt(function () {
        var doc = activeDocument();
        var list = stories(doc);
        var all = collect(list, find);
        if (!all.length) {
          return { ok: false, total: 0 };
        }
        var hit = all[index % all.length];
        var target = list[hit.story].Duplicate;
        target.SetRange(hit.start, hit.end);
        target.Select();
        return { ok: true, total: all.length };
      });
    }
  };
})();
