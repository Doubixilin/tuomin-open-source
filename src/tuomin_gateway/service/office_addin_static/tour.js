/*
 * 首次使用的分步指引：把界面其余部分压暗，圈出当前要讲的控件，旁边一张说明卡。
 * 可随时跳过；看完或跳过后不再自动出现，页脚的"使用指引"可以重看。
 *
 * 用法：TuominAddin.tour.start(steps, onClose)
 *   steps: [{ target: 元素或返回元素的函数（可为空）, title, text, sample: 可选的示意元素 }]
 */
(function () {
  "use strict";

  var shared = window.TuominAddin;
  var PAD = 6;
  var active = null;

  function resolveTarget(step) {
    var target = typeof step.target === "function" ? step.target() : step.target;
    if (!target || target.hidden || !target.getBoundingClientRect) {
      return null;
    }
    var rect = target.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 ? target : null;
  }

  function close(finished) {
    if (!active) {
      return;
    }
    var done = active.onClose;
    document.removeEventListener("keydown", active.onKey, true);
    window.removeEventListener("resize", active.onResize);
    active.layer.parentNode.removeChild(active.layer);
    if (active.previousFocus && active.previousFocus.focus) {
      try {
        active.previousFocus.focus();
      } catch (e) {}
    }
    active = null;
    if (done) {
      done(finished);
    }
  }

  function place() {
    var step = active.steps[active.index];
    var target = resolveTarget(step);
    var spot = active.spot;
    var card = active.card;
    var viewWidth = document.documentElement.clientWidth;
    var viewHeight = document.documentElement.clientHeight;
    /* 说明卡限制在侧栏范围内（浏览器试用时侧栏只占窗口右边一块）。
       先定宽度，再量高度。 */
    var pane = document.getElementById("pane");
    var frame = pane ? pane.getBoundingClientRect() : { left: 0, right: viewWidth };
    var width = Math.min(320, frame.right - frame.left - 24);
    card.style.width = width + "px";

    var left;
    if (target) {
      if (target.scrollIntoView) {
        target.scrollIntoView({ block: "nearest" });
      }
      var rect = target.getBoundingClientRect();
      spot.style.display = "block";
      spot.style.left = rect.left - PAD + "px";
      spot.style.top = rect.top - PAD + "px";
      spot.style.width = rect.width + PAD * 2 + "px";
      spot.style.height = rect.height + PAD * 2 + "px";
      active.layer.className = "tour-layer";
      /* 说明卡放在目标下方；放不下就放上方。 */
      var cardHeight = card.offsetHeight;
      var below = rect.bottom + PAD + 10;
      var top = below + cardHeight <= viewHeight - 8 ? below : Math.max(8, rect.top - PAD - 10 - cardHeight);
      card.style.top = top + "px";
      left = rect.left;
    } else {
      spot.style.display = "none";
      active.layer.className = "tour-layer tour-dim";
      card.style.top = Math.max(8, (viewHeight - card.offsetHeight) / 2) + "px";
      left = frame.left + (frame.right - frame.left - width) / 2;
    }
    card.style.left = Math.max(frame.left + 12, Math.min(left, frame.right - width - 12)) + "px";
  }

  function show(index) {
    active.index = index;
    var step = active.steps[index];
    var last = index === active.steps.length - 1;
    active.title.textContent = step.title;
    active.text.textContent = step.text;
    active.sample.innerHTML = "";
    active.sample.hidden = !step.sample;
    if (step.sample) {
      active.sample.appendChild(step.sample());
    }
    active.count.textContent = index + 1 + " / " + active.steps.length;
    active.back.hidden = index === 0;
    active.next.textContent = last ? "开始使用" : "下一步";
    active.skip.hidden = last;
    place();
    active.next.focus();
  }

  function button(label, className) {
    var node = document.createElement("button");
    node.type = "button";
    node.className = className;
    node.textContent = label;
    return node;
  }

  shared.tour = {
    isOpen: function () {
      return active !== null;
    },

    start: function (steps, onClose) {
      if (active || !steps.length) {
        return;
      }
      var layer = document.createElement("div");
      layer.className = "tour-layer";
      var spot = document.createElement("div");
      spot.className = "tour-spot";
      var card = document.createElement("div");
      card.className = "tour-card";
      card.setAttribute("role", "dialog");
      card.setAttribute("aria-modal", "true");
      card.setAttribute("aria-labelledby", "tourTitle");
      card.setAttribute("aria-describedby", "tourText");

      var title = document.createElement("h2");
      title.id = "tourTitle";
      var text = document.createElement("p");
      text.id = "tourText";
      var sample = document.createElement("div");
      sample.className = "tour-sample";
      sample.setAttribute("aria-hidden", "true");
      var foot = document.createElement("div");
      foot.className = "tour-foot";
      var count = document.createElement("span");
      count.className = "tour-count";
      var skip = button("跳过", "tour-link");
      var back = button("上一步", "tour-btn");
      var next = button("下一步", "tour-btn tour-primary");

      foot.appendChild(count);
      foot.appendChild(skip);
      foot.appendChild(back);
      foot.appendChild(next);
      card.appendChild(title);
      card.appendChild(text);
      card.appendChild(sample);
      card.appendChild(foot);
      layer.appendChild(spot);
      layer.appendChild(card);
      document.body.appendChild(layer);

      active = {
        steps: steps,
        index: 0,
        layer: layer,
        spot: spot,
        card: card,
        title: title,
        text: text,
        sample: sample,
        count: count,
        skip: skip,
        back: back,
        next: next,
        onClose: onClose,
        previousFocus: document.activeElement,
        onResize: function () {
          if (active) {
            place();
          }
        },
        onKey: function (event) {
          if (!active) {
            return;
          }
          if (event.keyCode === 27) {
            event.preventDefault();
            close(false);
          } else if (event.keyCode === 9) {
            /* 焦点留在说明卡里。 */
            var order = [];
            if (!skip.hidden) {
              order.push(skip);
            }
            if (!back.hidden) {
              order.push(back);
            }
            order.push(next);
            var at = order.indexOf(document.activeElement);
            var to = event.shiftKey ? at - 1 : at + 1;
            if (to < 0) {
              to = order.length - 1;
            }
            if (to >= order.length) {
              to = 0;
            }
            event.preventDefault();
            order[to].focus();
          }
        }
      };

      skip.onclick = function () {
        close(false);
      };
      back.onclick = function () {
        if (active.index > 0) {
          show(active.index - 1);
        }
      };
      next.onclick = function () {
        if (active.index === active.steps.length - 1) {
          close(true);
        } else {
          show(active.index + 1);
        }
      };
      /* 点暗处不关闭：误点一下就丢掉指引太可惜，跳过要明确点"跳过"。 */
      document.addEventListener("keydown", active.onKey, true);
      window.addEventListener("resize", active.onResize);
      show(0);
    }
  };
})();
