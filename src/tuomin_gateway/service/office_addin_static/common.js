/*
 * 宿主适配脚本共用的小工具。写成 ES5：旧版 Word 的任务窗格是 IE11 内核。
 */
(function () {
  "use strict";

  var shared = (window.TuominAddin = window.TuominAddin || {});
  window.TuominHosts = window.TuominHosts || {};

  /* Word 和 WPS 的查找一次最多 255 个字符，也找不到跨段落的文字。 */
  shared.MAX_FIND_CHARS = 255;

  shared.findable = function (text) {
    return (
      typeof text === "string" &&
      text.length > 0 &&
      text.length <= shared.MAX_FIND_CHARS &&
      !/[\r\n\u0007\u000b\u000c]/.test(text)
    );
  };

  /* 查找框里 ^ 是转义前缀（^p 段落、^t 制表符），字面量要写成 ^^。 */
  shared.escapeFind = function (text) {
    return String(text).replace(/\^/g, "^^");
  };

  /*
   * 服务端说"这个词在全文出现 total 次，其中第 nth 个要换"。found 是宿主实际
   * 找到的次数：两边对得上就照做；对不上说明文档和提取的文字有出入，这时宁可
   * 多换也不漏换，全部替换。
   */
  shared.pickOccurrences = function (found, nth, total) {
    var all = [];
    var i;
    for (i = 0; i < found; i++) {
      all.push(i);
    }
    if (!nth || found !== total) {
      return all;
    }
    var picked = [];
    for (i = 0; i < nth.length; i++) {
      if (nth[i] >= 0 && nth[i] < found) {
        picked.push(nth[i]);
      }
    }
    return picked;
  };

  /* 把宿主返回的文字里的段落、单元格、换页标记统一成换行，其他控制符变空格。 */
  shared.normalizeText = function (text) {
    return String(text == null ? "" : text)
      .replace(/[\r\u0007\u000b\u000c]/g, "\n")
      .replace(/[\u0000-\u0008\u000e-\u001f]/g, " ");
  };

  /*
   * edits: [{story, start, end, op}]。同一处文字不能换两次：按位置排好后，
   * 和前一处重叠的丢掉（先到的、较长的留下）。返回留下的，按"从后往前"排，
   * 这样逐个替换时前面的位置不会跑。dropped 收到被丢掉的。
   */
  shared.planEdits = function (edits, dropped) {
    var sorted = edits.slice().sort(function (a, b) {
      if (a.story !== b.story) {
        return a.story - b.story;
      }
      if (a.start !== b.start) {
        return a.start - b.start;
      }
      return b.end - a.end;
    });
    var kept = [];
    var story = -1;
    var lastEnd = -1;
    for (var i = 0; i < sorted.length; i++) {
      if (sorted[i].story !== story) {
        story = sorted[i].story;
        lastEnd = -1;
      }
      if (sorted[i].start < lastEnd) {
        if (dropped) {
          dropped.push(sorted[i]);
        }
        continue;
      }
      kept.push(sorted[i]);
      lastEnd = sorted[i].end;
    }
    kept.reverse();
    return kept;
  };

  shared.countOccurrences = function (text, needle) {
    if (!needle) {
      return 0;
    }
    var count = 0;
    var position = text.indexOf(needle);
    while (position !== -1) {
      count++;
      position = text.indexOf(needle, position + needle.length);
    }
    return count;
  };
})();
