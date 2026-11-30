(function () {
  "use strict";

  function normalizeText(value) {
    return String(value || "")
      .normalize("NFKC")
      .trim()
      .toLocaleLowerCase("zh-CN");
  }

  function refreshIcons() {
    if (window.lucide && typeof window.lucide.createIcons === "function") {
      window.lucide.createIcons();
    }
  }

  function targetForFilter(key) {
    if (!key) {
      return null;
    }
    return document.querySelector('[data-ai-sales-filter-target="' + CSS.escape(key) + '"]');
  }

  function countForFilter(input) {
    var toolbar = input.closest(".asd-view-toolbar");
    if (toolbar) {
      return toolbar.querySelector("[data-ai-sales-filter-count]");
    }
    return document.querySelector("[data-ai-sales-filter-count]");
  }

  function applyFilter(input) {
    var key = input.getAttribute("data-ai-sales-filter");
    var target = targetForFilter(key);
    if (!target) {
      return;
    }

    var query = normalizeText(input.value);
    var items = Array.prototype.slice.call(
      target.querySelectorAll("[data-ai-sales-filter-item]")
    );
    var visibleCount = 0;

    items.forEach(function (item) {
      var haystack = normalizeText(item.getAttribute("data-search") || item.textContent);
      var visible = !query || haystack.indexOf(query) !== -1;
      item.hidden = !visible;
      item.setAttribute("aria-hidden", visible ? "false" : "true");
      if (visible) {
        visibleCount += 1;
      }
    });

    var count = countForFilter(input);
    if (count) {
      count.textContent = String(visibleCount);
    }
  }

  function bindFilters() {
    document.querySelectorAll("[data-ai-sales-filter]").forEach(function (input) {
      input.addEventListener("input", function () {
        applyFilter(input);
      });
    });
  }

  function openDisclosure(id) {
    if (!id) {
      return;
    }
    var disclosure = document.getElementById(id);
    if (!disclosure) {
      return;
    }
    if (disclosure.tagName === "DETAILS") {
      disclosure.open = true;
    }
    disclosure.scrollIntoView({ behavior: "smooth", block: "start" });
    var focusTarget = disclosure.querySelector("input:not([type='hidden']), select, textarea, button");
    if (focusTarget) {
      window.setTimeout(function () {
        focusTarget.focus({ preventScroll: true });
      }, 220);
    }
  }

  function bindDisclosures() {
    document
      .querySelectorAll("[data-ai-sales-dialog-open], [data-ai-sales-disclosure-toggle]")
      .forEach(function (button) {
        button.addEventListener("click", function () {
          openDisclosure(
            button.getAttribute("data-ai-sales-dialog-open") ||
              button.getAttribute("data-ai-sales-disclosure-toggle")
          );
        });
      });
  }

  function bindConfirmations() {
    document.querySelectorAll("form[data-confirm]").forEach(function (form) {
      form.addEventListener("submit", function (event) {
        var message = form.getAttribute("data-confirm") || "确定继续吗？";
        if (!window.confirm(message)) {
          event.preventDefault();
        }
      });
    });
  }

  function bindSubmissionGuards() {
    document
      .querySelectorAll('form[data-ai-sales-form="analyze-company"]')
      .forEach(function (form) {
        form.addEventListener("submit", function (event) {
          if (event.defaultPrevented || form.getAttribute("aria-busy") === "true") {
            if (form.getAttribute("aria-busy") === "true") {
              event.preventDefault();
            }
            return;
          }
          form.setAttribute("aria-busy", "true");
          var submit = form.querySelector('button[type="submit"]');
          if (submit) {
            submit.disabled = true;
            submit.textContent = "正在生成，请勿重复提交…";
          }
        });
      });
  }

  function clearEvidenceFocus() {
    document.querySelectorAll("[data-evidence-id].is-focused").forEach(function (item) {
      item.classList.remove("is-focused");
    });
  }

  function focusEvidence(id) {
    if (!id) {
      return;
    }
    var evidence = document.querySelector(
      '[data-evidence-id="' + CSS.escape(String(id)) + '"]'
    );
    if (!evidence) {
      return;
    }
    clearEvidenceFocus();
    evidence.classList.add("is-focused");
    evidence.setAttribute("tabindex", "-1");
    evidence.scrollIntoView({ behavior: "smooth", block: "center" });
    window.setTimeout(function () {
      evidence.focus({ preventScroll: true });
    }, 220);
  }

  function bindEvidenceLinks() {
    document.querySelectorAll("[data-ai-sales-evidence-focus]").forEach(function (button) {
      button.addEventListener("click", function () {
        focusEvidence(button.getAttribute("data-ai-sales-evidence-focus"));
      });
    });
  }

  function revealActiveNavigation() {
    if (!window.matchMedia("(max-width: 920px)").matches) {
      return;
    }
    var active = document.querySelector("[data-ai-sales-nav-item].is-active");
    if (active) {
      active.scrollIntoView({ block: "nearest", inline: "center" });
    }
  }

  function initialize() {
    refreshIcons();
    bindFilters();
    bindDisclosures();
    bindConfirmations();
    bindSubmissionGuards();
    bindEvidenceLinks();
    revealActiveNavigation();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initialize, { once: true });
  } else {
    initialize();
  }
})();
