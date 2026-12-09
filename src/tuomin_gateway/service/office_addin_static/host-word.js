/*
 * Word 宿主：用 Office.js 读写当前文档（正文、各节的页眉页脚）。
 *
 * Office.js 的查找结果是"活的"范围对象，文档变了它们会跟着走，所以这里可以
 * 先排队所有查找、一次同步拿到结果，再排队所有替换。
 *
 * Office.js 不内置在仓库里：先找同目录 vendor/office-js/office.js（内网或离线
 * 分发时放进去），没有就从微软的官方地址加载。
 */
(function () {
  "use strict";

  var shared = window.TuominAddin;
  var DOC_PROPERTY = "TUOMIN_DOC_ID";
  var LOCAL_OFFICE_JS = "vendor/office-js/office.js";
  var CDN_OFFICE_JS = "https://appsforoffice.microsoft.com/lib/1/hosted/office.js";
  var HEADER_KINDS = ["Primary", "FirstPage", "EvenPages"];

  var withHeaders = false;

  function loadScript(src, done) {
    var script = document.createElement("script");
    script.src = src;
    script.onload = function () {
      done(true);
    };
    script.onerror = function () {
      done(false);
    };
    document.getElementsByTagName("head")[0].appendChild(script);
  }

  function failure(error) {
    return error && error.message ? error.message : String(error);
  }

  /* 取到要处理的各个部分：正文，加上（能取到时）每一节的页眉页脚。 */
  function bodies(context) {
    var list = [context.document.body];
    if (!withHeaders) {
      return Promise.resolve(list);
    }
    var sections = context.document.sections;
    sections.load("items");
    return context.sync().then(function () {
      for (var i = 0; i < sections.items.length; i++) {
        for (var k = 0; k < HEADER_KINDS.length; k++) {
          list.push(sections.items[i].getHeader(HEADER_KINDS[k]));
          list.push(sections.items[i].getFooter(HEADER_KINDS[k]));
        }
      }
      return list;
    });
  }

  function loadTexts(context, list) {
    for (var i = 0; i < list.length; i++) {
      list[i].load("text");
    }
    return context.sync().then(function () {
      var texts = [];
      for (var j = 0; j < list.length; j++) {
        texts.push(shared.normalizeText(list[j].text));
      }
      return texts;
    });
  }

  /* 页眉页脚接口在个别版本上不可用：启动时试一次，不行就只处理正文。 */
  function probeHeaders() {
    withHeaders = true;
    return Word.run(function (context) {
      return bodies(context).then(function (list) {
        return loadTexts(context, list);
      });
    }).then(
      function () {
        withHeaders = true;
      },
      function () {
        withHeaders = false;
      }
    );
  }

  function trackingSupported() {
    try {
      return Office.context.requirements.isSetSupported("WordApi", "1.4");
    } catch (e) {
      return false;
    }
  }

  function applyBatch(ops) {
    return Word.run(function (context) {
      var results = [];
      var notes = [];
      var savedMode = null;
      var list;
      var queued = [];
      return bodies(context)
        .then(function (found) {
          list = found;
          return loadTexts(context, list);
        })
        .then(function (texts) {
          if (trackingSupported()) {
            context.document.load("changeTrackingMode");
          }
          /* 只在确实含有这段文字的部分里查找，页眉页脚多的文档不会排上万次查找。 */
          for (var i = 0; i < ops.length; i++) {
            var perOp = [];
            if (shared.findable(ops[i].find)) {
              for (var b = 0; b < list.length; b++) {
                if (texts[b].indexOf(ops[i].find) !== -1) {
                  var hits = list[b].search(shared.escapeFind(ops[i].find), { matchCase: true });
                  hits.load("items");
                  perOp.push(hits);
                }
              }
            }
            queued.push(perOp);
          }
          return context.sync();
        })
        .then(function () {
          /* 开着修订时，替换会留下"删除的原文"。替换期间先关掉。 */
          if (trackingSupported() && context.document.changeTrackingMode !== "Off") {
            savedMode = context.document.changeTrackingMode;
            context.document.changeTrackingMode = "Off";
          }
          for (var i = 0; i < ops.length; i++) {
            var all = [];
            for (var c = 0; c < queued[i].length; c++) {
              all = all.concat(queued[i][c].items);
            }
            var picked = shared.pickOccurrences(all.length, ops[i].nth, ops[i].total);
            for (var p = 0; p < picked.length; p++) {
              all[picked[p]].insertText(ops[i].replace, "Replace");
            }
            results.push({ found: all.length, replaced: picked.length });
          }
          return context.sync();
        })
        .then(function () {
          if (savedMode !== null) {
            context.document.changeTrackingMode = savedMode;
            notes.push("文档开着修订：这次替换没有记入修订");
            return context.sync();
          }
          return null;
        })
        .then(function () {
          if (!trackingSupported()) {
            notes.push("如果文档开着修订，原文会留在修订记录里；外发前请先接受全部修订");
          }
          return { results: results, notes: notes };
        });
    });
  }

  window.TuominHosts.word = {
    kind: "word",

    detect: function () {
      return /[?&#]_host_Info=/.test(window.location.href);
    },

    /* 回调式：旧版 Word 里要等 Office.js 加载完才有 Promise。 */
    prepare: function (done) {
      function ready(loaded) {
        if (!loaded || !window.Office) {
          done(new Error("Office.js 没有加载成功：离线环境请把它放到插件目录的 vendor/office-js 下"));
          return;
        }
        if (!window.Promise && window.Office.Promise) {
          window.Promise = window.Office.Promise;
        }
        done(null);
      }
      if (window.Office) {
        ready(true);
        return;
      }
      loadScript(LOCAL_OFFICE_JS, function (local) {
        if (local) {
          ready(true);
        } else {
          loadScript(CDN_OFFICE_JS, ready);
        }
      });
    },

    init: function () {
      return new Promise(function (resolve, reject) {
        Office.onReady(function (info) {
          if (!info || info.host !== Office.HostType.Word) {
            reject(new Error("这个插件只能在 Word 里使用"));
            return;
          }
          probeHeaders().then(resolve, resolve);
        });
      });
    },

    readText: function () {
      return Word.run(function (context) {
        return bodies(context)
          .then(function (list) {
            return loadTexts(context, list);
          })
          .then(function (texts) {
            return { text: texts.join("\n"), notes: [] };
          });
      });
    },

    getDocId: function () {
      return new Promise(function (resolve) {
        var value = "";
        try {
          value = Office.context.document.settings.get(DOC_PROPERTY) || "";
        } catch (e) {}
        resolve(String(value));
      });
    },

    /* Word 的任务窗格本来就跟着各自的文档；身份仍带上路径，和 WPS 用法一致。 */
    getDocKey: function () {
      return this.getDocId().then(function (id) {
        var url = "";
        try {
          url = String(Office.context.document.url || "");
        } catch (e) {}
        return id + "|" + url;
      });
    },

    setDocId: function (id) {
      return new Promise(function (resolve, reject) {
        try {
          Office.context.document.settings.set(DOC_PROPERTY, id);
          Office.context.document.settings.saveAsync(function (result) {
            if (result.status === Office.AsyncResultStatus.Succeeded) {
              resolve();
            } else {
              reject(new Error("没能把脱敏记录编号存进文档"));
            }
          });
        } catch (e) {
          reject(e);
        }
      });
    },

    applyOps: function (ops) {
      return applyBatch(ops).then(null, function () {
        /* 一批里只要有一个查找出错（比如含 Word 不接受的字符），整批都会失败。
           退回逐项执行，出错的那一项记为没找到。 */
        var results = [];
        var notes = [];
        var chain = Promise.resolve();
        function step(op) {
          return applyBatch([op]).then(
            function (single) {
              results.push(single.results[0]);
              for (var n = 0; n < single.notes.length; n++) {
                if (notes.indexOf(single.notes[n]) === -1) {
                  notes.push(single.notes[n]);
                }
              }
            },
            function () {
              results.push({ found: 0, replaced: 0 });
            }
          );
        }
        for (var i = 0; i < ops.length; i++) {
          chain = chain.then(step.bind(null, ops[i]));
        }
        return chain.then(function () {
          return { results: results, notes: notes };
        });
      });
    },

    jump: function (find, index) {
      if (!shared.findable(find)) {
        return Promise.resolve({ ok: false, total: 0 });
      }
      return Word.run(function (context) {
        var queued = [];
        return bodies(context)
          .then(function (list) {
            for (var b = 0; b < list.length; b++) {
              var hits = list[b].search(shared.escapeFind(find), { matchCase: true });
              hits.load("items");
              queued.push(hits);
            }
            return context.sync();
          })
          .then(function () {
            var all = [];
            for (var c = 0; c < queued.length; c++) {
              all = all.concat(queued[c].items);
            }
            if (!all.length) {
              return { ok: false, total: 0 };
            }
            all[index % all.length].select();
            return context.sync().then(function () {
              return { ok: true, total: all.length };
            });
          });
      }).then(null, function (error) {
        return { ok: false, total: 0, reason: failure(error) };
      });
    }
  };
})();
