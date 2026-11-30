(() => {
  const storageKey = "alashow-portal-theme";
  const root = document.documentElement;

  const refreshIcons = () => {
    if (window.lucide && typeof window.lucide.createIcons === "function") {
      window.lucide.createIcons();
    }
  };

  const getStoredTheme = () => {
    try {
      const value = window.localStorage.getItem(storageKey);
      return value === "dark" || value === "light" ? value : "";
    } catch (_error) {
      return "";
    }
  };

  const persistTheme = (theme) => {
    try {
      window.localStorage.setItem(storageKey, theme);
    } catch (_error) {
      // ignore storage failures
    }
  };

  const applyTheme = (theme) => {
    root.dataset.theme = theme;
    root.style.colorScheme = theme === "dark" ? "dark" : "light";
  };

  const initialTheme = getStoredTheme() || "light";
  applyTheme(initialTheme);

  const updateToggle = (button) => {
    if (!button) {
      return;
    }
    const current = root.dataset.theme === "dark" ? "dark" : "light";
    const nextLabel = current === "dark" ? "切到白天版" : "切到黑夜版";
    const modeLabel = current === "dark" ? "黑夜版" : "白天版";
    const icon = current === "dark" ? "☾" : "☀";

    button.setAttribute("aria-label", nextLabel);
    const iconNode = button.querySelector("[data-theme-icon]");
    const labelNode = button.querySelector("[data-theme-label]");
    const hintNode = button.querySelector("[data-theme-hint]");
    if (iconNode) {
      iconNode.textContent = icon;
    }
    if (labelNode) {
      labelNode.textContent = modeLabel;
    }
    if (hintNode) {
      hintNode.textContent = nextLabel;
    }
  };

  document.addEventListener("DOMContentLoaded", () => {
    if (document.body.classList.contains("proof-app")) {
      refreshIcons();
      return;
    }

    const button = document.createElement("button");
    button.type = "button";
    button.className = "theme-toggle";
    button.innerHTML = `
      <span class="theme-toggle-icon" data-theme-icon></span>
      <span class="theme-toggle-copy">
        <span class="theme-toggle-label" data-theme-label></span>
        <span class="theme-toggle-hint" data-theme-hint></span>
      </span>
    `;

    button.addEventListener("click", () => {
      const nextTheme = root.dataset.theme === "dark" ? "light" : "dark";
      applyTheme(nextTheme);
      persistTheme(nextTheme);
      updateToggle(button);
    });

    const standardToolThemeHost = (
      document.body.classList.contains("standard-tool-page")
      || document.body.classList.contains("translation-agent-page")
    )
      ? document.querySelector(".auth-bar__actions")
      : null;
    if (standardToolThemeHost) {
      standardToolThemeHost.prepend(button);
    } else {
      document.body.appendChild(button);
    }
    updateToggle(button);
    refreshIcons();
  });
})();

(() => {
  const revealActiveTool = () => {
    document.querySelectorAll(".tool-directory-sidebar, .tool-layout > .tool-sidebar").forEach((sidebar) => {
      const list = sidebar.querySelector(".sidebar-list");
      const active = list?.querySelector(".sidebar-item.is-active");
      if (!list || !active) {
        return;
      }
      const listRect = list.getBoundingClientRect();
      const activeRect = active.getBoundingClientRect();
      if (list.scrollWidth > list.clientWidth + 1) {
        list.scrollLeft += activeRect.left - listRect.left - ((listRect.width - activeRect.width) / 2);
      }
      if (list.scrollHeight > list.clientHeight + 1) {
        list.scrollTop += activeRect.top - listRect.top - ((listRect.height - activeRect.height) / 2);
      }
    });
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => requestAnimationFrame(revealActiveTool));
  } else {
    requestAnimationFrame(revealActiveTool);
  }
})();

(() => {
  const ready = (callback) => {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", callback);
    } else {
      callback();
    }
  };

  ready(() => {
    const builder = document.querySelector("[data-ecosurety-builder]");
    if (!builder) {
      return;
    }

    const rowsContainer = builder.querySelector("[data-ecosurety-rows]");
    const template = builder.querySelector("[data-ecosurety-row-template]");
    const refreshIcons = () => {
      if (window.lucide && typeof window.lucide.createIcons === "function") {
        window.lucide.createIcons();
      }
    };

    const rowControls = (row) => Array.from(row.querySelectorAll("input, select, textarea"));

    const choiceGroups = (scope = builder) => {
      const groups = [];
      if (scope?.matches?.("[data-ecosurety-choice-group]")) {
        groups.push(scope);
      }
      groups.push(...Array.from(scope?.querySelectorAll?.("[data-ecosurety-choice-group]") || []));
      return groups;
    };

    const syncChoiceGroup = (group) => {
      const input = group?.querySelector("[data-ecosurety-choice-value]");
      const value = input?.value || "";
      group?.querySelectorAll("[data-ecosurety-choice-option]").forEach((button) => {
        const selected = button.getAttribute("data-ecosurety-choice-option") === value;
        button.classList.toggle("is-selected", selected);
        button.setAttribute("aria-pressed", selected ? "true" : "false");
      });
    };

    const syncChoiceGroups = (scope = builder) => {
      choiceGroups(scope).forEach(syncChoiceGroup);
    };

    const updateRequiredState = (scope = builder) => {
      const requiredControls = [];
      if (scope?.matches?.("[data-ecosurety-required]")) {
        requiredControls.push(scope);
      }
      requiredControls.push(...Array.from(scope?.querySelectorAll?.("[data-ecosurety-required]") || []));
      requiredControls.forEach((control) => {
        if (control.type === "hidden") {
          return;
        }
        control.classList.toggle("table-input-error", !String(control.value || "").trim());
      });
      choiceGroups(scope).forEach((group) => {
        syncChoiceGroup(group);
        if (group.hasAttribute("data-ecosurety-required-group")) {
          const value = group.querySelector("[data-ecosurety-choice-value]")?.value || "";
          group.classList.toggle("is-missing", !String(value).trim());
        }
      });
    };

    const updateRowSummary = (row) => {
      const indexNode = row.querySelector("[data-ecosurety-row-index]");
      const titleNode = row.querySelector("[data-ecosurety-row-title]");
      const summaryNode = row.querySelector("[data-ecosurety-row-summary]");
      const productKey = row.querySelector("[name='product_key']")?.value.trim() || "未填写产品编号";
      const componentKey = row.querySelector("[name='component_key']")?.value.trim() || "未命名组件";
      const supplier = row.querySelector("[name='supplier_name']")?.value.trim() || "未填写供应商";
      if (titleNode) {
        titleNode.textContent = componentKey;
      }
      if (summaryNode) {
        summaryNode.textContent = `${productKey} · ${supplier}`;
      }
      if (indexNode) {
        const rows = Array.from(rowsContainer?.querySelectorAll("[data-ecosurety-row]") || []);
        indexNode.textContent = String(rows.indexOf(row) + 1).padStart(2, "0");
      }
    };

    const updateAllRows = () => {
      Array.from(rowsContainer?.querySelectorAll("[data-ecosurety-row]") || []).forEach((row) => {
        updateRowSummary(row);
      });
      syncChoiceGroups();
      updateRequiredState();
    };

    const resetControlValue = (control) => {
      const fixedValue = control.getAttribute("data-ecosurety-fixed-value");
      if (fixedValue !== null) {
        control.value = fixedValue;
        return;
      }
      if (control.type === "checkbox" || control.type === "radio") {
        control.checked = false;
        return;
      }
      control.value = "";
    };

    const copyControlValues = (sourceRow, targetRow, { clear = false } = {}) => {
      const sourceControls = rowControls(sourceRow);
      const targetControls = rowControls(targetRow);
      targetControls.forEach((control, index) => {
        const sourceControl = sourceControls[index];
        if (clear) {
          resetControlValue(control);
          return;
        }
        if (control.type === "checkbox" || control.type === "radio") {
          control.checked = Boolean(sourceControl?.checked);
          return;
        }
        control.value = sourceControl?.value || control.getAttribute("data-ecosurety-fixed-value") || "";
      });
      syncChoiceGroups(targetRow);
    };

    const rowFromTemplate = () => {
      if (!template) {
        return null;
      }
      const fragment = template.content.cloneNode(true);
      const row = fragment.querySelector("[data-ecosurety-row]");
      row?.removeAttribute("data-ecosurety-template-row");
      return { fragment, row };
    };

    const addBlankRow = () => {
      const next = rowFromTemplate();
      if (!next || !rowsContainer) {
        return;
      }
      rowsContainer.appendChild(next.fragment);
      if (next.row) {
        copyControlValues(next.row, next.row, { clear: true });
        updateRowSummary(next.row);
      }
      updateAllRows();
      refreshIcons();
    };

    const duplicateRow = (sourceRow) => {
      const next = rowFromTemplate();
      if (!next || !rowsContainer || !sourceRow) {
        return;
      }
      rowsContainer.insertBefore(next.fragment, sourceRow.nextSibling);
      if (next.row) {
        copyControlValues(sourceRow, next.row);
        updateRowSummary(next.row);
      }
      updateAllRows();
      refreshIcons();
    };

    const clearRow = (row) => {
      rowControls(row).forEach((control) => {
        resetControlValue(control);
      });
      syncChoiceGroups(row);
      updateRowSummary(row);
      updateRequiredState(row);
    };

    builder.addEventListener("click", (event) => {
      const target = event.target instanceof Element ? event.target : null;
      if (!target) {
        return;
      }
      const choiceOption = target.closest("[data-ecosurety-choice-option]");
      if (choiceOption) {
        event.preventDefault();
        const group = choiceOption.closest("[data-ecosurety-choice-group]");
        const input = group?.querySelector("[data-ecosurety-choice-value]");
        if (input) {
          const selectedValue = choiceOption.getAttribute("data-ecosurety-choice-option") || "";
          const canClear = !group?.hasAttribute("data-ecosurety-required-group");
          input.value = canClear && input.value === selectedValue ? "" : selectedValue;
        }
        syncChoiceGroup(group);
        updateRequiredState(group?.closest("[data-ecosurety-field]") || group || builder);
        return;
      }
      if (target.closest("[data-ecosurety-add-row]") || target.closest("[data-ecosurety-add-row-bottom]")) {
        event.preventDefault();
        addBlankRow();
        return;
      }
      const row = target.closest("[data-ecosurety-row]");
      if (!row) {
        return;
      }
      if (target.closest("[data-ecosurety-delete-row]")) {
        event.preventDefault();
        const rows = Array.from(rowsContainer?.querySelectorAll("[data-ecosurety-row]") || []);
        if (rows.length <= 1) {
          clearRow(row);
        } else {
          row.remove();
          updateAllRows();
        }
        return;
      }
      if (target.closest("[data-ecosurety-duplicate-row]")) {
        event.preventDefault();
        duplicateRow(row);
      }
    });

    builder.addEventListener("input", (event) => {
      const target = event.target instanceof Element ? event.target : null;
      const row = target?.closest("[data-ecosurety-row]");
      if (row) {
        updateRowSummary(row);
      }
      if (target?.matches("[data-ecosurety-required]")) {
        updateRequiredState(target.closest("[data-ecosurety-field]") || builder);
      }
    });

    builder.addEventListener("change", (event) => {
      const target = event.target instanceof Element ? event.target : null;
      if (target?.matches("[data-ecosurety-required]")) {
        updateRequiredState(target.closest("[data-ecosurety-field]") || builder);
      }
    });

    updateAllRows();
  });
})();

(() => {
  const ready = (callback) => {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", callback);
    } else {
      callback();
    }
  };

  ready(() => {
    const frame = document.querySelector("[data-proof-canvas-frame]");
    const markToolset = document.querySelector("[data-proof-mark-toolset]");
    const markButton = document.querySelector("[data-proof-mark-button]");
    const markToolButtons = document.querySelectorAll("[data-proof-mark-tool]");
    const markHelpButtons = document.querySelectorAll("[data-proof-help-title]");
    const generalCommentButtons = document.querySelectorAll("[data-proof-general-comment]");
    const markHelpTitle = document.querySelector("[data-proof-mark-help-title]");
    const markHelpLines = Array.from(document.querySelectorAll("[data-proof-mark-help-line]"));
    const zoomButton = document.querySelector("[data-proof-zoom-button]");
    const overlay = document.querySelector("[data-proof-mark-overlay]");
    const overlayMessage = overlay?.querySelector("span");
    const pageImage = document.querySelector("[data-proof-page-image]");
    const draftMarker = document.querySelector("[data-proof-marker-draft]");
    const aiAnchorMarker = document.querySelector("[data-proof-ai-anchor-marker]");
    const markerXInput = document.querySelector("[data-proof-marker-x]");
    const markerYInput = document.querySelector("[data-proof-marker-y]");
    const markerX2Input = document.querySelector("[data-proof-marker-x2]");
    const markerY2Input = document.querySelector("[data-proof-marker-y2]");
    const markerPageInput = document.querySelector("[data-proof-marker-page-input]");
    const markerToolInput = document.querySelector("[data-proof-marker-tool-input]");
    const markerHint = document.querySelector("[data-proof-marker-hint]");
    const commentBox = document.querySelector(".proof-comment-compose textarea[name='comment_text']");
    const bookmarkButton = document.querySelector("[data-proof-bookmark-button]");
    const zoomMenus = Array.from(document.querySelectorAll(".proof-zoom-menu"));
    const zoomRanges = Array.from(document.querySelectorAll("[data-proof-zoom-range]"));
    const infoButton = document.querySelector("[data-proof-info-button]");
    const infoPanel = document.querySelector("[data-proof-info-panel]");
    const infoCloseButton = document.querySelector("[data-proof-info-close]");
    const viewerShell = document.querySelector("[data-proof-viewer-shell]");
    const aiReviewForms = Array.from(document.querySelectorAll("[data-proof-ai-review-form]"));
    const aiReviewButtons = Array.from(document.querySelectorAll("[data-proof-ai-review-submit]"));
    const aiReviewCancelForms = Array.from(document.querySelectorAll("[data-proof-ai-review-cancel-form]"));
    const aiReviewCancelButtons = Array.from(document.querySelectorAll("[data-proof-ai-review-cancel-submit]"));
    const aiReviewPendingPanels = Array.from(document.querySelectorAll("[data-proof-ai-review-pending]"));
    const aiReviewStatusRoute = viewerShell?.getAttribute("data-proof-ai-review-status-route") || "";
    const drawerBackdrops = Array.from(document.querySelectorAll("[data-proof-drawer-backdrop]"));
    const drawers = Array.from(document.querySelectorAll("[data-proof-drawer]"));
    const drawerTriggers = Array.from(document.querySelectorAll("[data-proof-drawer-trigger]"));
    let markerArmed = false;
    let activeMarkTool = "pin";
    let zoomScale = 1;
    let panX = 0;
    let panY = 0;
    let panPointer = null;
    let frameBaseWidth = 0;
    let frameBaseHeight = 0;
    let aiReviewRunning = false;
    let aiReviewProgressTimer = null;
    let aiReviewProgressStartedAt = 0;
    let aiReviewPollTimer = null;
    let aiReviewPollInFlight = false;
    const minZoomScale = 1;
    const maxZoomScale = 8;
    const previewDpiTiers = [220, 320, 480, 640, 800];
    let previewDpiTimer = null;
    const defaultMarkerHint = "需要标位置时，先点左侧“标记修改位置”。";
    const defaultCommentPlaceholder = commentBox?.getAttribute("placeholder") || "写评论或修改点";
    const markToolPlaceholders = {
      pin: "写红笔修改意见",
      highlight: "写需要突出显示的文字修改意见",
      draw: "写绘图笔标出的修改意见",
    };
    const markToolGlyphs = {
      pin: "",
      highlight: "Aa",
      draw: "",
      text: "Aa",
      box: "",
      note: "",
    };
    const markToolClasses = ["is-pin", "is-highlight", "is-draw", "is-text", "is-box", "is-note"];
    const countdownNodes = Array.from(document.querySelectorAll("[data-proof-countdown]"));
    const secondsPerDay = 24 * 60 * 60;
    const chinaOffsetSeconds = 8 * 60 * 60;
    const chinaDayOfWeek = (seconds) => new Date((seconds + chinaOffsetSeconds) * 1000).getUTCDay();
    const isChinaWeekend = (seconds) => {
      const day = chinaDayOfWeek(seconds);
      return day === 0 || day === 6;
    };
    const chinaNextMidnightSeconds = (seconds) => {
      const shifted = seconds + chinaOffsetSeconds;
      return (Math.floor(shifted / secondsPerDay) + 1) * secondsPerDay - chinaOffsetSeconds;
    };
    const nextChinaWorkSecond = (seconds) => {
      let cursor = seconds;
      let guard = 0;
      while (isChinaWeekend(cursor) && guard < 10) {
        cursor = chinaNextMidnightSeconds(cursor);
        guard += 1;
      }
      return cursor;
    };
    const workdaySecondsBetween = (start, end) => {
      let cursor = start;
      let total = 0;
      let guard = 0;
      while (cursor < end && guard < 4000) {
        guard += 1;
        cursor = nextChinaWorkSecond(cursor);
        if (cursor >= end) {
          break;
        }
        const segmentEnd = Math.min(chinaNextMidnightSeconds(cursor), end);
        if (!isChinaWeekend(cursor)) {
          total += Math.max(0, segmentEnd - cursor);
        }
        cursor = segmentEnd;
      }
      return total;
    };
    const formatCountdown = (seconds) => {
      const remaining = Math.max(0, Math.floor(seconds));
      const totalMinutes = Math.max(0, Math.ceil(remaining / 60));
      const days = Math.floor(totalMinutes / (24 * 60));
      const hours = Math.floor((totalMinutes % (24 * 60)) / 60);
      const minutes = totalMinutes % 60;
      if (days > 0) {
        return `剩 ${days}天${hours}小时${minutes}分钟`;
      }
      if (hours > 0) {
        return `剩 ${hours}小时${minutes}分钟`;
      }
      return `剩 ${minutes}分钟`;
    };
    const updateCountdowns = () => {
      if (!countdownNodes.length) {
        return;
      }
      const nowSeconds = Date.now() / 1000;
      countdownNodes.forEach((node) => {
        if (
          node.getAttribute("data-proof-countdown-complete") === "1" ||
          node.getAttribute("data-proof-countdown-static") === "1"
        ) {
          return;
        }
        const dueAt = Number(node.getAttribute("data-proof-countdown") || 0);
        if (!Number.isFinite(dueAt) || dueAt <= 0) {
          return;
        }
        const rawRemaining = dueAt - nowSeconds;
        const isWorkdayMode = node.getAttribute("data-proof-countdown-mode") === "workday";
        const remaining = isWorkdayMode && rawRemaining > 0 ? workdaySecondsBetween(nowSeconds, dueAt) : rawRemaining;
        const status = rawRemaining < 0 ? "overdue" : remaining <= secondsPerDay ? "urgent" : "active";
        node.classList.remove("is-active", "is-urgent", "is-overdue", "is-complete");
        node.classList.add(`is-${status}`);
        const labelNode = node.querySelector("[data-proof-countdown-label]") || node;
        labelNode.textContent = rawRemaining < 0 ? "已超时" : formatCountdown(remaining);
      });
    };
    if (countdownNodes.length) {
      updateCountdowns();
      window.setInterval(updateCountdowns, 60000);
    }

    const refreshProofIcons = () => {
      if (window.lucide && typeof window.lucide.createIcons === "function") {
        window.lucide.createIcons();
      }
    };

    const escapeHtml = (value) =>
      String(value ?? "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#039;");

    const formatEventTime = (value) => {
      const numberValue = Number(value);
      if (!Number.isNaN(numberValue) && numberValue > 0) {
        return new Date(numberValue * 1000).toLocaleString("zh-CN", { hour12: false });
      }
      return String(value || "");
    };

    const getActiveMarkToolButton = () => (activeMarkTool === "pin" ? markButton : document.querySelector(`[data-proof-mark-tool="${activeMarkTool}"]`));

    const setMarkHelpFromButton = (button) => {
      if (!button || !markHelpTitle || !markHelpLines.length) {
        return;
      }
      markHelpTitle.textContent = button.dataset.proofHelpTitle || button.dataset.proofMarkLabel || "红笔";
      const lines = (button.dataset.proofHelpLines || "")
        .split("|")
        .map((line) => line.trim())
        .filter(Boolean);
      markHelpLines.forEach((lineNode, index) => {
        lineNode.textContent = lines[index] || "";
        lineNode.hidden = !lines[index];
      });
    };

    const clearMarkerDraft = () => {
      if (markerXInput) {
        markerXInput.value = "";
      }
      if (markerYInput) {
        markerYInput.value = "";
      }
      if (markerX2Input) {
        markerX2Input.value = "";
      }
      if (markerY2Input) {
        markerY2Input.value = "";
      }
      if (draftMarker) {
        draftMarker.hidden = true;
        draftMarker.classList.remove("is-rect");
        draftMarker.style.left = "";
        draftMarker.style.top = "";
        draftMarker.style.width = "";
        draftMarker.style.height = "";
      }
    };

    const syncDraftMarkerTool = () => {
      if (!draftMarker) {
        return;
      }
      draftMarker.classList.remove(...markToolClasses);
      draftMarker.classList.add(`is-${activeMarkTool}`);
      draftMarker.setAttribute("data-proof-marker-tool", activeMarkTool);
      const glyph = draftMarker.querySelector(".proof-marker-glyph");
      if (glyph) {
        glyph.textContent = markToolGlyphs[activeMarkTool] || "";
      }
    };

    const setMarkMenuOpen = (open) => {
      if (markButton) {
        markButton.setAttribute("aria-expanded", String(open));
      }
      markToolset?.classList.toggle("is-menu-open", open);
    };

    const setActiveMarkTool = (tool) => {
      activeMarkTool = tool || "pin";
      const activeToolButton = getActiveMarkToolButton();
      const activeLabel = activeToolButton?.dataset.proofMarkLabel || "红笔";
      markToolButtons.forEach((button) => {
        const isActive = button.getAttribute("data-proof-mark-tool") === activeMarkTool;
        button.classList.toggle("is-active", isActive);
        button.setAttribute("aria-pressed", String(isActive));
      });
      setMarkHelpFromButton(activeToolButton);
      if (markButton) {
        markButton.setAttribute("title", `${activeLabel}标记修改位置`);
      }
      if (commentBox) {
        commentBox.setAttribute("placeholder", markToolPlaceholders[activeMarkTool] || defaultCommentPlaceholder);
      }
      if (markerToolInput) {
        markerToolInput.value = activeMarkTool;
      }
      syncDraftMarkerTool();
      if (markerArmed && markerHint) {
        markerHint.textContent = activeToolButton?.dataset.proofMarkHint || "现在点击稿件位置，会把标记带进这条评论。";
      }
      if (markerArmed && overlayMessage) {
        overlayMessage.textContent = `${activeLabel}：点击稿件位置，然后在右侧填写评论`;
      }
    };

    const drawerMatches = (drawer, name) => {
      const drawerName = drawer.getAttribute("data-proof-drawer");
      const aliases = (drawer.getAttribute("data-proof-drawer-alias") || "")
        .split(/\s+/)
        .filter(Boolean);
      return drawerName === name || aliases.includes(name);
    };

    const getDrawer = (name) => drawers.find((drawer) => drawerMatches(drawer, name));

    const isDrawerOpen = (drawer) => {
      if (!drawer) {
        return false;
      }
      const hostDetails = drawer.closest("[data-proof-drawer-details]");
      return Boolean(hostDetails?.open || drawer.classList.contains("is-open")) && !drawer.hidden;
    };

    const syncDrawerBackdrop = () => {
      const anyOpen = drawers.some((drawer) => isDrawerOpen(drawer));
      drawerBackdrops.forEach((backdrop) => {
        backdrop.hidden = !anyOpen;
      });
      document.body.classList.toggle("proof-drawer-open", anyOpen);
    };

    const syncDrawerTriggers = () => {
      drawerTriggers.forEach((trigger) => {
        const drawer = getDrawer(trigger.getAttribute("data-proof-drawer-trigger") || "");
        trigger.classList.toggle("is-active", Boolean(drawer && isDrawerOpen(drawer)));
        trigger.setAttribute("aria-expanded", String(Boolean(drawer && isDrawerOpen(drawer))));
      });
    };

    const setDrawerOpen = (name, open) => {
      const drawer = getDrawer(name);
      if (!drawer) {
        return;
      }
      if (open) {
        drawers.forEach((other) => {
          if (other === drawer) {
            return;
          }
          other.classList.remove("is-open");
          if (other.hasAttribute("hidden")) {
            other.hidden = true;
          }
          const otherDetails = other.closest("[data-proof-drawer-details]");
          if (otherDetails) {
            otherDetails.open = false;
          }
        });
      }
      drawer.hidden = !open;
      drawer.classList.toggle("is-open", open);
      const hostDetails = drawer.closest("[data-proof-drawer-details]");
      if (hostDetails) {
        hostDetails.open = open;
        hostDetails.classList.toggle("is-open", open);
      }
      syncDrawerTriggers();
      syncDrawerBackdrop();
      if (open && (drawer.getAttribute("data-proof-drawer") === "notifications")) {
        loadNotifications(drawer);
      }
      if (open && (drawer.getAttribute("data-proof-drawer") === "activity")) {
        loadActivity(drawer);
      }
    };

    const closeDrawers = () => {
      drawers.forEach((drawer) => {
        drawer.classList.remove("is-open");
        drawer.hidden = true;
        const hostDetails = drawer.closest("[data-proof-drawer-details]");
        if (hostDetails) {
          hostDetails.open = false;
          hostDetails.classList.remove("is-open");
        }
      });
      syncDrawerTriggers();
      syncDrawerBackdrop();
    };

    const getFrameBaseSize = () => {
      if (!frame) {
        return { width: 0, height: 0 };
      }
      const rect = frame.getBoundingClientRect();
      const renderedWidth = rect.width || frame.offsetWidth || 0;
      const renderedHeight = rect.height || frame.offsetHeight || 0;
      const scale = Math.max(zoomScale, 1);
      if (!frameBaseWidth && renderedWidth > 0) {
        frameBaseWidth = renderedWidth / scale;
      }
      if (!frameBaseHeight && renderedHeight > 0) {
        frameBaseHeight = renderedHeight / scale;
      }
      return {
        width: frameBaseWidth || renderedWidth,
        height: frameBaseHeight || renderedHeight,
      };
    };

    const applyFrameZoomSize = () => {
      if (!frame) {
        return;
      }
      const baseSize = getFrameBaseSize();
      const baseWidth = baseSize.width;
      if (zoomScale <= minZoomScale || !baseWidth) {
        frame.style.width = "";
        frame.style.maxWidth = "";
        const rect = frame.getBoundingClientRect();
        frameBaseWidth = rect.width || frame.offsetWidth || frameBaseWidth;
        frameBaseHeight = rect.height || frame.offsetHeight || frameBaseHeight;
        return;
      }
      frame.style.width = `${Math.round(baseWidth * zoomScale)}px`;
      frame.style.maxWidth = "none";
    };

    const getFrameLayoutPlacement = (width, height) => {
      if (!frame || !width || !height) {
        return null;
      }
      const viewport = frame.closest(".proof-canvas") || frame.parentElement;
      const viewportRect = viewport?.getBoundingClientRect();
      if (!viewport || !viewportRect) {
        return null;
      }
      const viewportStyle = window.getComputedStyle(viewport);
      const paddingLeft = Number.parseFloat(viewportStyle.paddingLeft) || 0;
      const paddingRight = Number.parseFloat(viewportStyle.paddingRight) || 0;
      const paddingTop = Number.parseFloat(viewportStyle.paddingTop) || 0;
      const paddingBottom = Number.parseFloat(viewportStyle.paddingBottom) || 0;
      const contentWidth = Math.max(0, viewportRect.width - paddingLeft - paddingRight);
      const contentHeight = Math.max(0, viewportRect.height - paddingTop - paddingBottom);
      const left = viewportRect.left + paddingLeft + Math.max(0, (contentWidth - width) / 2);
      const top = viewportRect.top + paddingTop + Math.max(0, (contentHeight - height) / 2);
      return {
        viewportRect,
        left,
        top,
        right: left + width,
        bottom: top + height,
      };
    };

    const preserveZoomPoint = (nextScale, center) => {
      if (!frame || !center || nextScale <= 0) {
        return;
      }
      const currentRect = frame.getBoundingClientRect();
      const baseSize = getFrameBaseSize();
      if (!currentRect.width || !currentRect.height || !baseSize.width || !baseSize.height) {
        return;
      }
      const ratioX = Math.max(0, Math.min(1, (center.x - currentRect.left) / currentRect.width));
      const ratioY = Math.max(0, Math.min(1, (center.y - currentRect.top) / currentRect.height));
      const nextWidth = baseSize.width * nextScale;
      const nextHeight = baseSize.height * nextScale;
      const placement = getFrameLayoutPlacement(nextWidth, nextHeight);
      if (!placement) {
        return;
      }
      panX = center.x - ratioX * nextWidth - placement.left;
      panY = center.y - ratioY * nextHeight - placement.top;
    };

    const clampPan = () => {
      if (!frame || zoomScale <= minZoomScale) {
        panX = 0;
        panY = 0;
        return;
      }
      const renderedWidth = frame.offsetWidth || frame.getBoundingClientRect().width;
      const renderedHeight = frame.offsetHeight || frame.getBoundingClientRect().height;
      const placement = getFrameLayoutPlacement(renderedWidth, renderedHeight);
      if (!placement) {
        return;
      }
      const edgeSlack = 112;
      const minX = placement.viewportRect.right - edgeSlack - placement.right;
      const maxX = placement.viewportRect.left + edgeSlack - placement.left;
      const minY = placement.viewportRect.bottom - edgeSlack - placement.bottom;
      const maxY = placement.viewportRect.top + edgeSlack - placement.top;
      if (minX <= maxX) {
        panX = Math.max(minX, Math.min(maxX, panX));
      }
      if (minY <= maxY) {
        panY = Math.max(minY, Math.min(maxY, panY));
      }
    };

    const applyProofViewport = () => {
      if (!frame) {
        return;
      }
      applyFrameZoomSize();
      clampPan();
      frame.style.setProperty("--proof-zoom", zoomScale.toFixed(3));
      frame.style.setProperty("--proof-pan-x", `${panX.toFixed(1)}px`);
      frame.style.setProperty("--proof-pan-y", `${panY.toFixed(1)}px`);
      frame.style.transformOrigin = "center center";
      frame.style.transform =
        zoomScale === minZoomScale && panX === 0 && panY === 0
          ? ""
          : `translate3d(${panX.toFixed(1)}px, ${panY.toFixed(1)}px, 0)`;
      frame.classList.toggle("is-zoomed", zoomScale > minZoomScale);
      frame.classList.toggle("is-pannable", zoomScale > minZoomScale && !markerArmed);
    };

    const previewDpiForZoom = () => {
      if (!pageImage) {
        return 220;
      }
      const density = Math.min(Math.max(window.devicePixelRatio || 1, 1), 1.5);
      const targetDpi = zoomScale <= 1.15 ? 220 : Math.ceil(220 * zoomScale * density);
      for (const tier of previewDpiTiers) {
        if (targetDpi <= tier) {
          return tier;
        }
      }
      return previewDpiTiers[previewDpiTiers.length - 1];
    };

    const updateProofPageImageResolution = () => {
      if (!pageImage || !pageImage.src) {
        return;
      }
      let url;
      try {
        url = new (globalThis.PortalMount?.URL || URL)(pageImage.currentSrc || pageImage.src, window.location.href);
      } catch (error) {
        return;
      }
      const nextDpi = String(previewDpiForZoom());
      if ((pageImage.dataset.proofRequestedDpi || url.searchParams.get("dpi") || "") === nextDpi) {
        return;
      }
      pageImage.dataset.proofRequestedDpi = nextDpi;
      url.searchParams.set("dpi", nextDpi);
      pageImage.src = (globalThis.PortalMount?.url || (value => value))(url.toString());
    };

    const scheduleProofPageImageResolution = () => {
      if (!pageImage) {
        return;
      }
      window.clearTimeout(previewDpiTimer);
      previewDpiTimer = window.setTimeout(updateProofPageImageResolution, 180);
    };

    const setMarkerMode = (enabled) => {
      markerArmed = enabled;
      const activeToolButton = getActiveMarkToolButton();
      const activeLabel = activeToolButton?.dataset.proofMarkLabel || "红笔";
      if (markButton) {
        markButton.classList.toggle("is-active", enabled);
      }
      if (markToolset) {
        markToolset.classList.toggle("is-marker-armed", enabled);
      }
      if (overlay) {
        overlay.hidden = !enabled;
      }
      if (overlayMessage) {
        overlayMessage.textContent = enabled ? `${activeLabel}：点击稿件位置，然后在右侧填写评论` : "点击稿件位置，然后在右侧填写评论";
      }
      if (markerHint) {
        markerHint.classList.toggle("is-armed", enabled);
        markerHint.textContent = enabled ? (activeToolButton?.dataset.proofMarkHint || "现在点击稿件位置，会把标记带进这条评论。") : defaultMarkerHint;
      }
      if (enabled && commentBox) {
        commentBox.setAttribute("placeholder", markToolPlaceholders[activeMarkTool] || defaultCommentPlaceholder);
      }
      if (enabled) {
        closeDrawers();
      }
      applyProofViewport();
    };

    const renderEventItems = (items, { itemClass, itemDataAttr, mode = "activity", emptyText = "暂无流程动态。" }) => {
      if (!items.length) {
        return `<p class="proof-empty-note">${escapeHtml(emptyText)}</p>`;
      }
      return items
        .map((item) => {
          const status = item.status === "done" ? "done" : "todo";
          const href = item.detail_route || "#";
          const tag = href === "#" ? "article" : "a";
          const icon = status === "done" ? "check-circle-2" : "circle";
          const eventId = item.id ? String(item.id) : "";
          const eventIdAttr = eventId ? ` data-event-id="${escapeHtml(eventId)}"` : "";
          const title = escapeHtml(item.title || "Workflow update");
          const message = escapeHtml(item.message || item.project_title || "包装设计稿确认");
          const meta = escapeHtml(`${item.actor_name || "System"} · ${formatEventTime(item.created_at)}`);
          if (mode === "notification") {
            const readAction = status === "done" && eventId
              ? `<button class="proof-notification-read" type="button" data-proof-notification-read data-event-id="${escapeHtml(eventId)}" title="标记已读" aria-label="标记已读"><i data-lucide="check"></i><span>已读</span></button>`
              : "";
            return `
              <article class="${itemClass} is-${status}" ${itemDataAttr} data-proof-status="${status}"${eventIdAttr}>
                <a class="proof-notification-link" href="${escapeHtml(href)}">
                  <span class="proof-activity-icon ${status === "done" ? "is-done" : "is-todo"}"><i data-lucide="${icon}"></i></span>
                  <span class="proof-activity-copy">
                    <strong>${title}</strong>
                    <small>${message}</small>
                    <em>${meta}</em>
                  </span>
                </a>
                ${readAction}
              </article>
            `;
          }
          return `
            <${tag} class="${itemClass} is-${status}" ${tag === "a" ? `href="${escapeHtml(href)}"` : ""} ${itemDataAttr} data-proof-status="${status}"${eventIdAttr}>
              <span class="proof-activity-icon ${status === "done" ? "is-done" : "is-todo"}"><i data-lucide="${icon}"></i></span>
              <span class="proof-activity-copy">
                <strong>${title}</strong>
                <small>${message}</small>
                <em>${meta}</em>
              </span>
            </${tag}>
          `;
        })
        .join("");
    };

    const setNotificationCount = (count) => {
      const badge = document.querySelector("[data-proof-notification-count]");
      if (!badge) {
        return;
      }
      const numericCount = Number(count) || 0;
      badge.hidden = numericCount <= 0;
      badge.textContent = numericCount > 99 ? "99+" : String(numericCount);
    };

    const setNotificationDoneReadCount = (count) => {
      const numericCount = Number(count) || 0;
      document.querySelectorAll("[data-proof-notification-read-done]").forEach((button) => {
        button.dataset.doneCount = String(numericCount);
        if (button.dataset.loading === "1") {
          button.disabled = true;
          return;
        }
        button.disabled = numericCount <= 0;
      });
    };

    const applyNotificationCounts = (payload) => {
      const unreadCount = Number(payload?.notification_unread_count) || 0;
      setNotificationCount(unreadCount);
      if (payload && Object.prototype.hasOwnProperty.call(payload, "notification_done_unread_count")) {
        setNotificationDoneReadCount(payload.notification_done_unread_count);
      }
      return unreadCount;
    };

    const removeNotificationTeaser = (eventId, unreadCount) => {
      document.querySelectorAll("[data-proof-message-toast]").forEach((toast) => {
        const toastEventId = toast.getAttribute("data-event-id") || "";
        if ((eventId && toastEventId === String(eventId)) || Number(unreadCount) <= 0) {
          toast.remove();
        }
      });
    };

    const fetchJson = async (url) => {
      const response = await window.fetch((globalThis.PortalMount?.request || (value => value))(url), {
        headers: { Accept: "application/json" },
        credentials: "same-origin",
      });
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }
      return response.json();
    };

    const postJson = async (url, payload) => {
      const response = await window.fetch((globalThis.PortalMount?.request || (value => value))(url), {
        method: "POST",
        headers: {
          Accept: "application/json",
          "Content-Type": "application/json",
          "X-Requested-With": "fetch",
        },
        credentials: "same-origin",
        body: JSON.stringify(payload || {}),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok || data.ok === false) {
        throw new Error(data.error || `HTTP ${response.status}`);
      }
      return data;
    };

    const cleanAiReviewRoute = () => {
      const url = new (globalThis.PortalMount?.URL || URL)(window.location.href);
      url.searchParams.delete("ai_review");
      return `${url.pathname}${url.search}${url.hash}`;
    };

    const aiReviewProgressStages = [
      {
        after: 0,
        progress: 8,
        step: 0,
        title: "正在提交 AI 预审",
        message: "正在把当前版本交给审稿流程，页面可以继续翻页和批注。",
      },
      {
        after: 1200,
        progress: 18,
        step: 0,
        title: "正在读取稿件文字层",
        message: "优先读取 PDF / AI 文件内已有文字，速度通常最快。",
      },
      {
        after: 4500,
        progress: 38,
        step: 1,
        title: "正在补充 OCR 识别",
        message: "文字层不足时会尝试中英文 OCR，扫描图或大图可能需要更久。",
      },
      {
        after: 16000,
        progress: 58,
        step: 1,
        title: "正在整理可审文字",
        message: "系统会合并文字层和 OCR 结果，并记录无法识别的页面原因。",
      },
      {
        after: 26000,
        progress: 72,
        step: 2,
        title: "正在调用 AI 分析",
        message: "AI 正在检查中英文拼写、编号、单位和包装信息一致性。",
      },
      {
        after: 45000,
        progress: 84,
        step: 2,
        title: "正在等待 AI 返回结论",
        message: "复杂稿件会慢一点；你可以继续翻页、标注修改位置或填写审批备注。",
      },
      {
        after: 75000,
        progress: 92,
        step: 3,
        title: "正在整理审稿结果",
        message: "完成后页面会自动刷新到 AI Review 结果区。",
      },
    ];

    const updateAiReviewSteps = (panel, activeStep, state) => {
      const steps = Array.from(panel.querySelectorAll("[data-proof-ai-review-step]"));
      const finalStep = state === "done" ? steps.length - 1 : Number(activeStep || 0);
      steps.forEach((step, index) => {
        step.classList.toggle("is-done", state === "done" || index < finalStep);
        step.classList.toggle("is-active", state !== "done" && index === finalStep);
      });
    };

    const formatAiReviewElapsed = (elapsedMs = 0) => {
      const totalSeconds = Math.max(0, Math.floor((Number(elapsedMs) || 0) / 1000));
      const hours = Math.floor(totalSeconds / 3600);
      const minutes = Math.floor((totalSeconds % 3600) / 60);
      const seconds = totalSeconds % 60;
      const two = (value) => String(value).padStart(2, "0");
      return hours > 0 ? `${hours}:${two(minutes)}:${two(seconds)}` : `${two(minutes)}:${two(seconds)}`;
    };

    const setAiReviewPending = (state, message, options = {}) => {
      const progress = Number.isFinite(Number(options.progress)) ? Math.max(0, Math.min(100, Number(options.progress))) : null;
      const title = options.title || (state === "done" ? "AI 检查已完成" : state === "cancelled" ? "AI 预审已中断" : state === "error" ? "AI 检查没有启动成功" : "AI 正在检查这版设计稿");
      const activeStep = Number.isFinite(Number(options.step)) ? Number(options.step) : 0;
      const elapsedLabel = `已运行 ${formatAiReviewElapsed(options.elapsedMs)}`;
      aiReviewPendingPanels.forEach((panel) => {
        panel.hidden = false;
        panel.classList.toggle("is-running", state === "running");
        panel.classList.toggle("is-done", state === "done");
        panel.classList.toggle("is-error", state === "error");
        panel.classList.toggle("is-cancelled", state === "cancelled");
        const titleNode = panel.querySelector("[data-proof-ai-review-title]");
        const copy = panel.querySelector("[data-proof-ai-review-message]") || panel.querySelector("span");
        const bar = panel.querySelector("[data-proof-ai-review-progress-bar]");
        const elapsedNode = panel.querySelector("[data-proof-ai-review-elapsed]");
        if (titleNode) {
          titleNode.textContent = title;
        }
        if (copy && message) {
          copy.textContent = message;
        }
        if (elapsedNode) {
          elapsedNode.textContent = elapsedLabel;
        }
        if (bar && progress !== null) {
          bar.style.width = `${progress}%`;
        }
        updateAiReviewSteps(panel, activeStep, state);
      });
      aiReviewButtons.forEach((button) => {
        button.disabled = state === "running";
        const label = button.querySelector("span");
        if (label) {
          if (!button.dataset.defaultLabel) {
            button.dataset.defaultLabel = label.textContent || "AI审稿";
          }
          label.textContent = state === "running" ? "AI正在检查" : button.dataset.defaultLabel;
        }
      });
      aiReviewCancelButtons.forEach((button) => {
        const isRunning = state === "running";
        button.hidden = !isRunning;
        button.disabled = !isRunning || Boolean(options.cancelDisabled);
      });
    };

    const stopAiReviewProgress = () => {
      if (aiReviewProgressTimer) {
        window.clearInterval(aiReviewProgressTimer);
        aiReviewProgressTimer = null;
      }
    };

    const aiReviewElapsedFromPayload = (payload) => {
      const rawElapsed = payload?.running_elapsed_ms ?? payload?.elapsed_ms ?? 0;
      const elapsed = Number(rawElapsed);
      return Number.isFinite(elapsed) ? Math.max(0, elapsed) : 0;
    };

    const stopAiReviewPolling = () => {
      if (aiReviewPollTimer) {
        window.clearInterval(aiReviewPollTimer);
        aiReviewPollTimer = null;
      }
      aiReviewPollInFlight = false;
    };

    const syncAiReviewProgressElapsed = (elapsedMs = 0) => {
      const elapsed = Math.max(0, Number(elapsedMs) || 0);
      const impliedStartedAt = elapsed > 0 ? Date.now() - elapsed : 0;
      if (!aiReviewProgressStartedAt) {
        aiReviewProgressStartedAt = impliedStartedAt || Date.now();
      } else if (impliedStartedAt && impliedStartedAt < aiReviewProgressStartedAt) {
        aiReviewProgressStartedAt = impliedStartedAt;
      }
    };

    const renderAiReviewProgress = () => {
      const elapsed = Math.max(0, Date.now() - (aiReviewProgressStartedAt || Date.now()));
      let stageIndex = 0;
      aiReviewProgressStages.forEach((stage, index) => {
        if (elapsed >= stage.after) {
          stageIndex = index;
        }
      });
      const stage = aiReviewProgressStages[stageIndex];
      const nextStage = aiReviewProgressStages[stageIndex + 1];
      let progress = stage.progress;
      if (nextStage) {
        const span = Math.max(nextStage.after - stage.after, 1);
        const ratio = Math.max(0, Math.min(1, (elapsed - stage.after) / span));
        progress = stage.progress + (nextStage.progress - stage.progress) * ratio;
      } else {
        progress = Math.min(96, stage.progress + Math.floor((elapsed - stage.after) / 15000));
      }
      setAiReviewPending("running", stage.message, {
        title: stage.title,
        progress,
        step: stage.step,
        elapsedMs: elapsed,
      });
    };

    const startAiReviewProgress = (elapsedMs = 0, options = {}) => {
      if (options.reset) {
        aiReviewProgressStartedAt = 0;
      }
      syncAiReviewProgressElapsed(elapsedMs);
      renderAiReviewProgress();
      if (aiReviewProgressTimer) {
        return;
      }
      aiReviewProgressTimer = window.setInterval(renderAiReviewProgress, 1000);
    };

    const hasProofTextDraft = () =>
      Array.from(document.querySelectorAll(".proof-comment-panel textarea, .proof-manage-panel textarea"))
        .some((field) => String(field.value || "").trim());

    const finishAiReviewFromPayload = (payload) => {
      const status = String(payload?.status || "").toLowerCase();
      if (payload?.is_running || status === "running") {
        return false;
      }
      aiReviewRunning = false;
      stopAiReviewProgress();
      stopAiReviewPolling();
      const cancelled = status === "cancelled" || status === "canceled" || Boolean(payload?.cancelled);
      const failed = !cancelled && (status === "failed" || Boolean(payload?.error));
      const nextRoute = payload?.redirect_route || cleanAiReviewRoute();
      setAiReviewPending(
        cancelled ? "cancelled" : failed ? "error" : "done",
        cancelled
          ? "AI 预审已中断，可以重新预审。"
          : failed
          ? `AI 检查失败：${payload?.error || "请打开结果查看原因。"}`
          : "AI 检查已完成，正在刷新结果。",
        {
          title: cancelled ? "AI 预审已中断" : failed ? "AI 初审没有完成" : "AI 检查已完成",
          progress: 100,
          step: failed ? 0 : 3,
          elapsedMs: aiReviewElapsedFromPayload(payload) || Math.max(0, Date.now() - (aiReviewProgressStartedAt || Date.now())),
        }
      );
      if (hasProofTextDraft()) {
        setAiReviewPending(
          cancelled ? "cancelled" : failed ? "error" : "done",
          cancelled
            ? "AI 预审已中断；保存当前批注后刷新页面即可重新预审。"
            : failed
            ? `AI 检查失败：${payload?.error || "保存当前批注后刷新页面即可查看记录。"}`
            : "AI 检查已完成；保存当前批注或修改意见后，刷新页面即可查看结果。",
          {
            title: cancelled ? "AI 预审已中断" : failed ? "AI 初审没有完成" : "AI 检查已完成",
            progress: 100,
            step: failed ? 0 : 3,
            elapsedMs: aiReviewElapsedFromPayload(payload) || Math.max(0, Date.now() - (aiReviewProgressStartedAt || Date.now())),
          }
        );
        return true;
      }
      window.setTimeout(() => {
        window.location.assign((globalThis.PortalMount?.url || (value => value))(nextRoute));
      }, 350);
      return true;
    };

    const pollAiReviewStatus = async (statusRoute) => {
      if (!statusRoute || aiReviewPollInFlight) {
        return;
      }
      aiReviewPollInFlight = true;
      try {
        const payload = await fetchJson(statusRoute);
        if (payload.ok === false) {
          throw new Error(payload.error || "AI 预审状态读取失败。");
        }
        const status = String(payload.status || "").toLowerCase();
        if (payload.is_running || status === "running") {
          startAiReviewProgress(aiReviewElapsedFromPayload(payload));
          return;
        }
        if (status === "not_started") {
          setAiReviewPending("running", "正在等待 AI 预审任务开始。", {
            title: "AI 预审准备中",
            progress: 12,
            step: 0,
          });
          return;
        }
        finishAiReviewFromPayload(payload);
      } catch (error) {
        stopAiReviewProgress();
        stopAiReviewPolling();
        aiReviewRunning = false;
        const message = String(error?.message || "").trim();
        setAiReviewPending("error", message ? `AI 状态读取失败：${message}` : "AI 状态读取失败，请稍后刷新页面。", {
          title: "AI 初审状态异常",
          progress: 100,
          step: 0,
        });
      } finally {
        aiReviewPollInFlight = false;
      }
    };

    const cancelAiReviewForm = async (form) => {
      if (!form || !aiReviewRunning) {
        return;
      }
      aiReviewCancelButtons.forEach((button) => {
        button.disabled = true;
      });
      const elapsed = Math.max(0, Date.now() - (aiReviewProgressStartedAt || Date.now()));
      setAiReviewPending("running", "正在中断当前 AI 预审，稍后可以重新开始。", {
        title: "正在中断 AI 预审",
        progress: 100,
        step: 3,
        elapsedMs: elapsed,
        cancelDisabled: true,
      });
      try {
        const response = await window.fetch((globalThis.PortalMount?.request || (value => value))(form.action), {
          method: "POST",
          body: new FormData(form),
          headers: {
            Accept: "application/json",
            "X-Requested-With": "fetch",
          },
          credentials: "same-origin",
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok || payload.ok === false) {
          throw new Error(payload.error || `HTTP ${response.status}`);
        }
        finishAiReviewFromPayload({ ...payload, status: payload.status || "cancelled", cancelled: true });
      } catch (error) {
        aiReviewRunning = true;
        const message = String(error?.message || "").trim();
        setAiReviewPending("running", message ? `中断失败：${message}` : "中断失败，AI 预审仍在运行。", {
          title: "AI 预审仍在运行",
          progress: 96,
          step: 2,
          elapsedMs: Math.max(0, Date.now() - (aiReviewProgressStartedAt || Date.now())),
        });
      }
    };

    const startAiReviewPolling = (statusRoute, intervalMs = 2500) => {
      if (!statusRoute) {
        return;
      }
      aiReviewRunning = true;
      startAiReviewProgress();
      stopAiReviewPolling();
      aiReviewPollTimer = window.setInterval(() => pollAiReviewStatus(statusRoute), Math.max(Number(intervalMs) || 2500, 1500));
      pollAiReviewStatus(statusRoute);
    };

    const runAiReviewForm = async (form) => {
      if (!form || aiReviewRunning) {
        return;
      }
      aiReviewRunning = true;
      startAiReviewProgress(0, { reset: true });
      try {
        const response = await window.fetch((globalThis.PortalMount?.request || (value => value))(form.action), {
          method: "POST",
          body: new FormData(form),
          headers: {
            Accept: "application/json",
            "X-Requested-With": "fetch",
          },
          credentials: "same-origin",
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok || payload.ok === false) {
          throw new Error(payload.error || `HTTP ${response.status}`);
        }
        if (payload.is_running || String(payload.status || "").toLowerCase() === "running") {
          startAiReviewProgress(aiReviewElapsedFromPayload(payload));
          startAiReviewPolling(payload.status_route || aiReviewStatusRoute, payload.poll_interval_ms);
          return;
        }
        finishAiReviewFromPayload(payload);
      } catch (error) {
        aiReviewRunning = false;
        stopAiReviewProgress();
        stopAiReviewPolling();
        const message = String(error?.message || "").trim();
        setAiReviewPending("error", message ? `AI 检查失败：${message}` : "AI 检查没有启动成功，请稍后点击 AI审稿重试。", {
          title: "AI 初审没有完成",
          progress: 100,
          step: 0,
        });
      }
    };

    const filterItems = (root, selector, status) => {
      const targetStatus = status || "all";
      root.querySelectorAll(selector).forEach((item) => {
        item.hidden = targetStatus !== "all" && item.getAttribute("data-proof-status") !== targetStatus;
      });
    };

    const loadNotifications = async (drawer) => {
      const list = drawer.querySelector("[data-proof-notification-list]");
      const activeFilter = drawer.querySelector("[data-proof-notification-filter].is-active");
      const status = activeFilter?.getAttribute("data-proof-notification-filter") || "all";
      const route = drawer.getAttribute("data-proof-notifications-route") || document.body.getAttribute("data-proof-notifications-route");
      if (!list || !route || list.dataset.loadedStatus === status) {
        if (list) {
          filterItems(list, "[data-proof-notification-item]", status);
        }
        return;
      }
      list.dataset.loading = "1";
      try {
        const url = new (globalThis.PortalMount?.URL || URL)(route, window.location.origin);
        url.searchParams.set("status", status);
        const payload = await fetchJson(url.toString());
        const notifications = Array.isArray(payload.notifications) ? payload.notifications : [];
        list.innerHTML = renderEventItems(notifications, {
          itemClass: "proof-notification-item",
          itemDataAttr: "data-proof-notification-item",
          mode: "notification",
          emptyText: "暂无通知。",
        });
        applyNotificationCounts(payload);
        list.dataset.loadedStatus = status;
        refreshProofIcons();
      } catch (error) {
        list.dataset.error = "1";
      } finally {
        delete list.dataset.loading;
      }
    };

    const markNotificationRead = async (button) => {
      const eventId = button.getAttribute("data-event-id") || button.closest("[data-proof-notification-item]")?.getAttribute("data-event-id") || "";
      const drawer = button.closest("[data-proof-drawer]");
      const list = drawer?.querySelector("[data-proof-notification-list]");
      const route = drawer?.getAttribute("data-proof-notification-read-route") || document.body.getAttribute("data-proof-notification-read-route");
      if (!eventId || !route || button.disabled) {
        return;
      }
      button.disabled = true;
      try {
        const payload = await postJson(route, { event_ids: [eventId] });
        const item = button.closest("[data-proof-notification-item]");
        item?.remove();
        const unreadCount = applyNotificationCounts(payload);
        removeNotificationTeaser(eventId, unreadCount);
        if (list && !list.querySelector("[data-proof-notification-item]")) {
          list.innerHTML = '<p class="proof-empty-note" data-proof-notification-empty>暂无通知。</p>';
        }
        refreshProofIcons();
      } catch (error) {
        button.disabled = false;
        button.dataset.error = "1";
      }
    };

    const markDoneNotificationsRead = async (button) => {
      const drawer = button.closest("[data-proof-drawer]");
      const list = drawer?.querySelector("[data-proof-notification-list]");
      const route = drawer?.getAttribute("data-proof-notification-read-route") || document.body.getAttribute("data-proof-notification-read-route");
      if (!route || button.disabled || button.dataset.loading === "1") {
        return;
      }
      button.dataset.loading = "1";
      button.disabled = true;
      try {
        const payload = await postJson(route, { scope: "done" });
        const unreadCount = applyNotificationCounts(payload);
        const readIds = new Set((Array.isArray(payload.read_event_ids) ? payload.read_event_ids : []).map((eventId) => String(eventId)));
        if (list) {
          list.querySelectorAll('[data-proof-notification-item][data-proof-status="done"]').forEach((item) => {
            const eventId = item.getAttribute("data-event-id") || "";
            if (!readIds.size || readIds.has(eventId)) {
              item.remove();
            }
          });
          if (!list.querySelector("[data-proof-notification-item]")) {
            list.innerHTML = '<p class="proof-empty-note" data-proof-notification-empty>暂无通知。</p>';
          }
        }
        readIds.forEach((eventId) => removeNotificationTeaser(eventId, unreadCount));
        removeNotificationTeaser("", unreadCount);
        refreshProofIcons();
      } catch (error) {
        button.dataset.error = "1";
      } finally {
        delete button.dataset.loading;
        setNotificationDoneReadCount(button.dataset.doneCount || 0);
      }
    };

    const loadActivity = async (drawer) => {
      const list = drawer.querySelector("[data-proof-activity-list]");
      const route = drawer.getAttribute("data-proof-activity-route") || viewerShell?.getAttribute("data-proof-activity-route");
      if (!list || !route || list.dataset.loaded === "1") {
        return;
      }
      list.dataset.loading = "1";
      try {
        const payload = await fetchJson(route);
        const events = Array.isArray(payload.events) ? payload.events : [];
        list.innerHTML = renderEventItems(events, {
          itemClass: "proof-activity-item",
          itemDataAttr: "data-proof-activity-item",
          emptyText: "暂无流程动态。",
        });
        list.dataset.loaded = "1";
        refreshProofIcons();
      } catch (error) {
        list.dataset.error = "1";
      } finally {
        delete list.dataset.loading;
        const activeFilter = drawer.querySelector("[data-proof-activity-filter].is-active");
        filterItems(list, "[data-proof-activity-item]", activeFilter?.getAttribute("data-proof-activity-filter") || "all");
      }
    };

    aiReviewForms.forEach((form) => {
      form.addEventListener("submit", (event) => {
        event.preventDefault();
        runAiReviewForm(form);
      });
    });

    aiReviewCancelForms.forEach((form) => {
      form.addEventListener("submit", (event) => {
        event.preventDefault();
        cancelAiReviewForm(form);
      });
    });

    if (viewerShell?.getAttribute("data-proof-ai-review-running") === "1") {
      startAiReviewPolling(aiReviewStatusRoute);
    } else if (viewerShell?.getAttribute("data-proof-ai-review-autostart") === "1") {
      window.setTimeout(() => {
        const form = document.getElementById("proof-ai-review-form") || aiReviewForms[0];
        runAiReviewForm(form);
      }, 350);
    }

    const setAssigneeEditorPanelOpen = (open = true) => {
      const editor = document.querySelector("[data-proof-assignee-editor]");
      if (!editor || !(editor instanceof HTMLDetailsElement)) {
        return;
      }
      editor.open = Boolean(open);
      if (editor.open) {
        editor.scrollIntoView({ behavior: "smooth", block: "nearest" });
        const firstCheckbox = editor.querySelector("input[type='checkbox']");
        if (firstCheckbox) {
          firstCheckbox.focus({ preventScroll: true });
        }
      }
    };

    const toggleAssigneeEditorPanel = () => {
      const editor = document.querySelector("[data-proof-assignee-editor]");
      setAssigneeEditorPanelOpen(!(editor instanceof HTMLDetailsElement && editor.open));
    };

    drawerTriggers.forEach((trigger) => {
      trigger.addEventListener("click", (event) => {
        const name = trigger.getAttribute("data-proof-drawer-trigger") || "";
        const drawer = getDrawer(name);
        if (!drawer) {
          return;
        }
        event.preventDefault();
        setMarkerMode(false);
        setDrawerOpen(name, !isDrawerOpen(drawer));
        if (trigger.hasAttribute("data-proof-assignee-editor-trigger") && (trigger.getAttribute("data-proof-assignee-editor-trigger") || "").trim()) {
          window.setTimeout(() => setAssigneeEditorPanelOpen(true), 30);
        }
      });
    });

    document.querySelectorAll("[data-proof-assignee-editor-trigger]:not([data-proof-drawer-trigger])").forEach((trigger) => {
      trigger.addEventListener("click", (event) => {
        event.preventDefault();
        setMarkerMode(false);
        closeDrawers();
        toggleAssigneeEditorPanel();
      });
    });

    document.querySelectorAll("[data-proof-drawer-close]").forEach((button) => {
      button.addEventListener("click", () => {
        closeDrawers();
      });
    });

    drawerBackdrops.forEach((backdrop) => {
      backdrop.addEventListener("click", () => closeDrawers());
    });

    document.addEventListener("click", (event) => {
      const readDoneButton = event.target instanceof Element ? event.target.closest("[data-proof-notification-read-done]") : null;
      if (readDoneButton) {
        event.preventDefault();
        event.stopPropagation();
        markDoneNotificationsRead(readDoneButton);
        return;
      }
      const readButton = event.target instanceof Element ? event.target.closest("[data-proof-notification-read]") : null;
      if (!readButton) {
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      markNotificationRead(readButton);
    });

    document.querySelectorAll("[data-proof-notification-filter]").forEach((button) => {
      button.addEventListener("click", () => {
        const drawer = button.closest("[data-proof-drawer]");
        drawer?.querySelectorAll("[data-proof-notification-filter]").forEach((item) => item.classList.toggle("is-active", item === button));
        if (drawer) {
          const list = drawer.querySelector("[data-proof-notification-list]");
          if (list) {
            list.dataset.loadedStatus = "";
          }
          loadNotifications(drawer);
        }
      });
    });

    document.querySelectorAll("[data-proof-activity-filter]").forEach((button) => {
      button.addEventListener("click", () => {
        const drawer = button.closest("[data-proof-drawer]");
        drawer?.querySelectorAll("[data-proof-activity-filter]").forEach((item) => item.classList.toggle("is-active", item === button));
        const status = button.getAttribute("data-proof-activity-filter") || "all";
        if (drawer) {
          filterItems(drawer, "[data-proof-activity-item]", status);
        }
      });
    });

    markToolset?.addEventListener("mouseenter", () => setMarkMenuOpen(true));
    markToolset?.addEventListener("mouseleave", () => setMarkMenuOpen(false));
    markToolset?.addEventListener("focusin", () => setMarkMenuOpen(true));
    markToolset?.addEventListener("focusout", (event) => {
      if (!event.currentTarget.contains(event.relatedTarget)) {
        setMarkMenuOpen(false);
      }
    });

    markHelpButtons.forEach((button) => {
      button.addEventListener("mouseenter", () => setMarkHelpFromButton(button));
      button.addEventListener("focus", () => setMarkHelpFromButton(button));
    });

    markToolButtons.forEach((button) => {
      button.addEventListener("click", () => {
        setActiveMarkTool(button.getAttribute("data-proof-mark-tool"));
        setMarkerMode(true);
        setMarkMenuOpen(false);
      });
    });

    generalCommentButtons.forEach((button) => {
      button.addEventListener("click", () => {
        clearMarkerDraft();
        setMarkerMode(false);
        setMarkHelpFromButton(button);
        setMarkMenuOpen(false);
        if (commentBox) {
          commentBox.setAttribute("placeholder", "写一般评论");
          commentBox.focus();
        }
        if (markerHint) {
          markerHint.classList.remove("is-armed");
          markerHint.textContent = "一般评论不会在稿件上添加标记。";
        }
      });
    });

    markButton?.addEventListener("click", () => {
      if (markerArmed && activeMarkTool === "pin") {
        setMarkerMode(false);
        return;
      }
      setActiveMarkTool("pin");
      setMarkerMode(true);
      setMarkMenuOpen(false);
    });

    if (infoButton && !infoButton.hasAttribute("data-proof-drawer-trigger")) {
      infoButton.addEventListener("click", () => {
        setMarkerMode(false);
        setDrawerOpen("info", Boolean(infoPanel?.hidden));
      });
    }

    infoCloseButton?.addEventListener("click", () => {
      setDrawerOpen("info", false);
      infoButton?.focus();
    });

    let markerPointer = null;
    const markerDragThreshold = 8;
    const areaMarkerTools = new Set(["pin", "highlight"]);

    const eventToMarkerPoint = (event) => {
      if (!frame) {
        return { x: 0, y: 0 };
      }
      const rect = frame.getBoundingClientRect();
      return {
        x: Math.max(0, Math.min(100, ((event.clientX - rect.left) / rect.width) * 100)),
        y: Math.max(0, Math.min(100, ((event.clientY - rect.top) / rect.height) * 100)),
      };
    };

    const markerDistance = (start, end) => {
      if (!frame) {
        return 0;
      }
      const rect = frame.getBoundingClientRect();
      const dx = ((end.x - start.x) / 100) * rect.width;
      const dy = ((end.y - start.y) / 100) * rect.height;
      return Math.hypot(dx, dy);
    };

    const renderDraftMarker = (start, end, asRect) => {
      if (!draftMarker) {
        return;
      }
      draftMarker.hidden = false;
      syncDraftMarkerTool();
      draftMarker.classList.toggle("is-rect", asRect);
      if (asRect && end) {
        const left = Math.min(start.x, end.x);
        const top = Math.min(start.y, end.y);
        const width = Math.max(1, Math.abs(end.x - start.x));
        const height = Math.max(1, Math.abs(end.y - start.y));
        draftMarker.style.left = `${left}%`;
        draftMarker.style.top = `${top}%`;
        draftMarker.style.width = `${width}%`;
        draftMarker.style.height = `${height}%`;
      } else {
        draftMarker.style.left = `${start.x}%`;
        draftMarker.style.top = `${start.y}%`;
        draftMarker.style.width = "";
        draftMarker.style.height = "";
      }
    };

    const commitMarkerPosition = (start, end, asRect) => {
      if (!markerXInput || !markerYInput) {
        return;
      }
      const left = asRect && end ? Math.min(start.x, end.x) : start.x;
      const top = asRect && end ? Math.min(start.y, end.y) : start.y;
      markerXInput.value = left.toFixed(3);
      markerYInput.value = top.toFixed(3);
      if (markerX2Input) {
        markerX2Input.value = asRect && end ? Math.max(start.x, end.x).toFixed(3) : "";
      }
      if (markerY2Input) {
        markerY2Input.value = asRect && end ? Math.max(start.y, end.y).toFixed(3) : "";
      }
      if (markerPageInput && viewerShell) {
        markerPageInput.value = viewerShell.getAttribute("data-proof-current-page") || markerPageInput.value || "1";
      }
    };

    const finishMarkerPointer = (event) => {
      if (!markerPointer) {
        return;
      }
      const end = eventToMarkerPoint(event);
      const canMakeArea = areaMarkerTools.has(activeMarkTool);
      const asRect = canMakeArea && markerDistance(markerPointer.start, end) >= markerDragThreshold;
      commitMarkerPosition(markerPointer.start, end, asRect);
      renderDraftMarker(markerPointer.start, end, asRect);
      try {
        overlay?.releasePointerCapture(markerPointer.id);
      } catch (error) {
        // Pointer capture may already be released by the browser.
      }
      markerPointer = null;
      setMarkerMode(false);
      commentBox?.focus();
    };

    overlay?.addEventListener("pointerdown", (event) => {
      if (!frame || !markerXInput || !markerYInput) {
        return;
      }
      event.preventDefault();
      const start = eventToMarkerPoint(event);
      markerPointer = { id: event.pointerId, start };
      overlay.setPointerCapture?.(event.pointerId);
      renderDraftMarker(start, null, false);
    });

    overlay?.addEventListener("pointermove", (event) => {
      if (!markerPointer) {
        return;
      }
      event.preventDefault();
      const end = eventToMarkerPoint(event);
      const canMakeArea = areaMarkerTools.has(activeMarkTool);
      const asRect = canMakeArea && markerDistance(markerPointer.start, end) >= markerDragThreshold;
      renderDraftMarker(markerPointer.start, end, asRect);
      if (overlayMessage && asRect) {
        overlayMessage.textContent = "松开鼠标后，在右侧填写这片区域的评论";
      }
    });

    overlay?.addEventListener("pointerup", finishMarkerPointer);
    overlay?.addEventListener("pointercancel", () => {
      markerPointer = null;
      clearMarkerDraft();
      setMarkerMode(false);
    });

    const updateZoom = (nextScale, options = {}) => {
      const previousScale = zoomScale || 1;
      const safeNextScale = Math.max(minZoomScale, Math.min(maxZoomScale, Number(nextScale) || minZoomScale));
      if (frame && safeNextScale !== previousScale) {
        const viewport = frame.closest(".proof-canvas") || frame.parentElement;
        const viewportRect = viewport?.getBoundingClientRect();
        const center = options.center || (
          viewportRect
            ? { x: viewportRect.left + viewportRect.width / 2, y: viewportRect.top + viewportRect.height / 2 }
            : null
        );
        preserveZoomPoint(safeNextScale, center);
      }
      zoomScale = safeNextScale;
      applyProofViewport();
      const zoomPercent = Math.round(zoomScale * 100);
      document.querySelectorAll("[data-proof-zoom-value]").forEach((node) => {
        node.textContent = `${zoomPercent}%`;
      });
      zoomRanges.forEach((range) => {
        const min = Number(range.getAttribute("min")) || Math.round(minZoomScale * 100);
        const max = Number(range.getAttribute("max")) || Math.round(maxZoomScale * 100);
        const value = Math.max(min, Math.min(max, zoomPercent));
        range.value = String(value);
        range.style.setProperty("--proof-zoom-progress", `${((value - min) / Math.max(1, max - min)) * 100}%`);
      });
      document.querySelectorAll("[data-proof-zoom-button]").forEach((button) => {
        button.classList.toggle("is-active", zoomScale !== minZoomScale);
      });
      document.querySelectorAll("[data-proof-zoom-control]").forEach((control) => {
        const action = control.getAttribute("data-proof-zoom-control");
        control.classList.toggle("is-active", action === "reset" && zoomScale === minZoomScale);
      });
      scheduleProofPageImageResolution();
    };

    const canNavigateCanvas = (target) => {
      if (!frame || !(target instanceof Element) || markerArmed || !frame.contains(target)) {
        return false;
      }
      return !target.closest(
        ".proof-mark-overlay, [data-proof-marker-target], [data-proof-marker-draft], button, a, input, textarea, select, summary, details"
      );
    };

    const wheelDeltaMultiplier = (event) => {
      if (event.deltaMode === WheelEvent.DOM_DELTA_LINE) {
        return 16;
      }
      if (event.deltaMode === WheelEvent.DOM_DELTA_PAGE) {
        return 80;
      }
      return 1;
    };

    frame?.addEventListener(
      "wheel",
      (event) => {
        if (!canNavigateCanvas(event.target)) {
          return;
        }
        const multiplier = wheelDeltaMultiplier(event);
        if (event.ctrlKey || event.metaKey) {
          event.preventDefault();
          const zoomFactor = Math.exp(-event.deltaY * multiplier * 0.002);
          updateZoom(zoomScale * zoomFactor, { center: { x: event.clientX, y: event.clientY } });
          return;
        }
        if (zoomScale > minZoomScale) {
          event.preventDefault();
          panX -= event.deltaX * multiplier;
          panY -= event.deltaY * multiplier;
          applyProofViewport();
        }
      },
      { passive: false }
    );

    frame?.addEventListener("pointerdown", (event) => {
      if (event.button !== 0 || zoomScale <= minZoomScale || !canNavigateCanvas(event.target)) {
        return;
      }
      event.preventDefault();
      panPointer = {
        id: event.pointerId,
        x: event.clientX,
        y: event.clientY,
        panX,
        panY,
      };
      frame.setPointerCapture?.(event.pointerId);
      frame.classList.add("is-panning");
    });

    frame?.addEventListener("pointermove", (event) => {
      if (!panPointer || panPointer.id !== event.pointerId) {
        return;
      }
      event.preventDefault();
      panX = panPointer.panX + event.clientX - panPointer.x;
      panY = panPointer.panY + event.clientY - panPointer.y;
      applyProofViewport();
    });

    const finishPanPointer = (event) => {
      if (!panPointer || (event && event.pointerId !== panPointer.id)) {
        return;
      }
      try {
        frame?.releasePointerCapture?.(panPointer.id);
      } catch (error) {
        // Pointer capture may already be released by the browser.
      }
      panPointer = null;
      frame?.classList.remove("is-panning");
    };

    frame?.addEventListener("pointerup", finishPanPointer);
    frame?.addEventListener("pointercancel", finishPanPointer);
    frame?.addEventListener("lostpointercapture", finishPanPointer);

    window.addEventListener("resize", () => {
      if (zoomScale <= minZoomScale) {
        frameBaseWidth = 0;
        frameBaseHeight = 0;
      }
      applyProofViewport();
    });

    const closeZoomMenus = (exceptMenu) => {
      zoomMenus.forEach((menu) => {
        if (menu !== exceptMenu) {
          menu.open = false;
        }
      });
    };

    zoomButton?.addEventListener("click", () => {
      updateZoom(zoomScale === minZoomScale ? 1.25 : minZoomScale);
    });

    zoomRanges.forEach((range) => {
      range.addEventListener("input", () => {
        updateZoom((Number(range.value) || 100) / 100);
      });
    });

    zoomMenus.forEach((menu) => {
      menu.addEventListener("toggle", () => {
        if (menu.open) {
          closeZoomMenus(menu);
        }
      });
    });

    document.addEventListener("pointerdown", (event) => {
      zoomMenus.forEach((menu) => {
        if (menu.open && !menu.contains(event.target)) {
          menu.open = false;
        }
      });
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        closeZoomMenus();
      }
    });

    document.querySelectorAll("[data-proof-zoom-control]").forEach((control) => {
      control.addEventListener("click", () => {
        const action = control.getAttribute("data-proof-zoom-control");
        const zoomStep = zoomScale >= 4 ? 0.5 : 0.25;
        if (action === "in") {
          updateZoom(zoomScale + zoomStep);
        } else if (action === "out") {
          updateZoom(zoomScale - zoomStep);
        } else {
          updateZoom(1);
        }
      });
    });

    const setBookmarkButtonState = (bookmarked) => {
      if (!bookmarkButton) {
        return;
      }
      bookmarkButton.dataset.proofBookmarkState = bookmarked ? "1" : "0";
      bookmarkButton.classList.toggle("is-active", bookmarked);
      bookmarkButton.setAttribute("aria-pressed", String(bookmarked));
      const label = bookmarked ? "取消书签" : "添加书签";
      bookmarkButton.setAttribute("aria-label", label);
      bookmarkButton.setAttribute("data-tooltip", label);
      bookmarkButton.innerHTML = `<i data-lucide="${bookmarked ? "bookmark-check" : "bookmark"}"></i>`;
      refreshProofIcons();
    };

    bookmarkButton?.addEventListener("click", async () => {
      const route = bookmarkButton.dataset.proofBookmarkRoute || "";
      const versionId = bookmarkButton.dataset.proofBookmarkVersionId || "";
      const page = bookmarkButton.dataset.proofBookmarkPage || "";
      if (!route || !versionId || !page || bookmarkButton.disabled) {
        return;
      }
      const nextBookmarked = bookmarkButton.dataset.proofBookmarkState !== "1";
      bookmarkButton.disabled = true;
      try {
        const response = await window.fetch((globalThis.PortalMount?.request || (value => value))(route), {
          method: "POST",
          headers: {
            Accept: "application/json",
            "Content-Type": "application/json",
            "X-Requested-With": "fetch",
          },
          credentials: "same-origin",
          body: JSON.stringify({
            version_id: versionId,
            page,
            bookmarked: nextBookmarked,
          }),
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok || payload.ok === false) {
          throw new Error(payload.error || `HTTP ${response.status}`);
        }
        setBookmarkButtonState(Boolean(payload.bookmarked));
        const pageLink = document.querySelector(`[data-proof-page-link="${page}"]`);
        pageLink?.classList.toggle("is-bookmarked", Boolean(payload.bookmarked));
      } catch (error) {
        setBookmarkButtonState(bookmarkButton.dataset.proofBookmarkState === "1");
      } finally {
        bookmarkButton.disabled = false;
      }
    });

    document.querySelector("[data-proof-print]")?.addEventListener("click", () => {
      window.print();
    });

    document.querySelectorAll("[data-proof-page-nav][aria-disabled='true']").forEach((link) => {
      link.addEventListener("click", (event) => event.preventDefault());
    });

    document.querySelectorAll(".proof-upload-card input[type='file'], .proof-upload-version-menu input[type='file'], .proof-manage-menu input[type='file']").forEach((input) => {
      input.addEventListener("change", () => {
        const files = Array.from(input.files || []);
        const name = files[0]?.name || "";
        const host = input.closest("form");
        const title = host?.querySelector("input[name='title']");
        if (title && files.length > 1) {
          title.value = "";
          title.placeholder = `已选择 ${files.length} 个文件，将按文件名创建项目`;
        } else if (title && !title.value && name) {
          title.value = name.replace(/\.(pdf|ai)$/i, "");
        }
      });
    });

    const formatUploadBytes = (bytes) => {
      const value = Number(bytes || 0);
      if (value >= 1024 * 1024 * 1024) {
        return `${(value / 1024 / 1024 / 1024).toFixed(2)} GB`;
      }
      if (value >= 1024 * 1024) {
        return `${(value / 1024 / 1024).toFixed(1)} MB`;
      }
      if (value >= 1024) {
        return `${Math.round(value / 1024)} KB`;
      }
      return `${Math.max(0, Math.round(value))} B`;
    };

    const ensureProofUploadProgress = (form) => {
      const mount = form.closest(".proof-app") || document.body;
      let progress = mount.querySelector("[data-proof-upload-progress='global']");
      if (progress) {
        return progress;
      }
      progress = document.createElement("div");
      progress.className = "proof-upload-progress proof-upload-progress-floating";
      progress.setAttribute("data-proof-upload-progress", "global");
      progress.setAttribute("role", "status");
      progress.setAttribute("aria-live", "polite");
      progress.hidden = true;
      progress.innerHTML = `
        <div class="proof-upload-progress-head">
          <strong data-proof-upload-progress-title>准备上传</strong>
          <span data-proof-upload-progress-percent>0%</span>
        </div>
        <div class="proof-upload-progress-track" aria-hidden="true"><span data-proof-upload-progress-bar></span></div>
        <p data-proof-upload-progress-message>选择文件后开始上传。</p>
      `;
      mount.appendChild(progress);
      return progress;
    };

    const setProofUploadProgress = (form, { percent, title, message, state }) => {
      const progress = ensureProofUploadProgress(form);
      const normalized = Math.max(0, Math.min(100, Number(percent || 0)));
      progress.hidden = false;
      progress.classList.toggle("is-error", state === "error");
      progress.classList.toggle("is-done", state === "done");
      progress.classList.toggle("is-processing", state === "processing");
      const titleNode = progress.querySelector("[data-proof-upload-progress-title]");
      const percentNode = progress.querySelector("[data-proof-upload-progress-percent]");
      const messageNode = progress.querySelector("[data-proof-upload-progress-message]");
      const bar = progress.querySelector("[data-proof-upload-progress-bar]");
      if (titleNode) {
        titleNode.textContent = title || "正在上传";
      }
      if (percentNode) {
        percentNode.textContent = `${Math.round(normalized)}%`;
      }
      if (messageNode) {
        messageNode.textContent = message || "";
      }
      if (bar) {
        bar.style.width = `${normalized}%`;
      }
    };

    const getProofUploadErrorMessage = (status) => {
      if (status === 0) {
        return "没有收到服务器响应，可能是网络中断或服务正在重启，请稍后重新上传。";
      }
      if (status === 400) {
        return "服务器没有完整收到上传内容，请重新选择文件后再上传，上传完成前不要关闭页面。";
      }
      if (status === 408) {
        return "上传等待超时，通常是文件较大或网络不稳定导致，请保持页面打开后重试。";
      }
      if (status === 413) {
        return "文件超过服务器上传限制，请压缩文件或联系管理员调整限制。";
      }
      if ([502, 503, 504].includes(status)) {
        return "服务器刚才不可用或正在重启，请稍等一分钟后重新上传。";
      }
      return `上传失败，服务器返回 HTTP ${status}。请稍后重试。`;
    };

    document.querySelectorAll("[data-proof-upload-form]").forEach((form) => {
      form.addEventListener("submit", (event) => {
        if (form.dataset.proofUploadNative === "1") {
          return;
        }
        if (!form.checkValidity()) {
          return;
        }
        event.preventDefault();
        const button = event.submitter instanceof HTMLElement ? event.submitter : form.querySelector("button[type='submit']");
        const originalLabel = button?.textContent || "上传";
        const fileInput = form.querySelector("input[type='file']");
        const firstFile = fileInput?.files?.[0];
        const uploadFileCount = Array.from(form.querySelectorAll("input[type='file']")).reduce(
          (count, input) => count + Number(input.files?.length || 0),
          0
        );
        const totalSize = Array.from(form.querySelectorAll("input[type='file']")).reduce(
          (sum, input) => sum + Array.from(input.files || []).reduce((fileSum, file) => fileSum + Number(file.size || 0), 0),
          0
        );
        const xhr = new XMLHttpRequest();
        if (button) {
          button.disabled = true;
          button.textContent = "上传中";
        }
        form.classList.add("is-uploading");
        setProofUploadProgress(form, {
          percent: 0,
          title: uploadFileCount > 1 ? `正在上传 ${uploadFileCount} 个文件` : firstFile ? `正在上传 ${firstFile.name}` : "正在上传文件",
          message: totalSize
            ? `${uploadFileCount > 1 ? `共 ${uploadFileCount} 个文件，` : ""}总大小 ${formatUploadBytes(totalSize)}，正在连接服务器...`
            : "正在连接服务器...",
        });
        xhr.upload.addEventListener("progress", (progressEvent) => {
          if (!progressEvent.lengthComputable) {
            setProofUploadProgress(form, {
              percent: 12,
              title: "正在上传文件",
              message: "浏览器正在上传文件，当前网络没有返回总大小。",
            });
            return;
          }
          const percent = (progressEvent.loaded / progressEvent.total) * 100;
          const isSent = percent >= 99.5;
          setProofUploadProgress(form, {
            percent,
            title: isSent ? "文件已发出" : firstFile ? `正在上传 ${firstFile.name}` : "正在上传文件",
            message: isSent
              ? "服务器正在接收并保存文件，请不要关闭页面。"
              : `${formatUploadBytes(progressEvent.loaded)} / ${formatUploadBytes(progressEvent.total)}`,
          });
        });
        xhr.addEventListener("load", () => {
          if (xhr.status >= 200 && xhr.status < 400) {
            setProofUploadProgress(form, {
              percent: 100,
              title: "上传完成",
              message: "服务器已保存文件，正在刷新当前页面。",
              state: "processing",
            });
            window.location.assign((globalThis.PortalMount?.url || (value => value))(xhr.responseURL || window.location.href));
            return;
          }
          form.classList.remove("is-uploading");
          if (button) {
            button.disabled = false;
            button.textContent = originalLabel;
          }
          setProofUploadProgress(form, {
            percent: 100,
            title: "上传失败",
            message: getProofUploadErrorMessage(xhr.status),
            state: "error",
          });
        });
        xhr.addEventListener("timeout", () => {
          form.classList.remove("is-uploading");
          if (button) {
            button.disabled = false;
            button.textContent = originalLabel;
          }
          setProofUploadProgress(form, {
            percent: 100,
            title: "上传超时",
            message: "浏览器等待服务器响应超时，请保持网络稳定后重新上传。",
            state: "error",
          });
        });
        xhr.addEventListener("abort", () => {
          form.classList.remove("is-uploading");
          if (button) {
            button.disabled = false;
            button.textContent = originalLabel;
          }
          setProofUploadProgress(form, {
            percent: 100,
            title: "上传已取消",
            message: "上传请求已被取消，请重新选择文件上传。",
            state: "error",
          });
        });
        xhr.addEventListener("error", () => {
          form.classList.remove("is-uploading");
          if (button) {
            button.disabled = false;
            button.textContent = originalLabel;
          }
          setProofUploadProgress(form, {
            percent: 100,
            title: "上传中断",
            message: "网络连接中断，请确认网络后重新上传。",
            state: "error",
          });
        });
        xhr.timeout = 60 * 60 * 1000;
        xhr.open(form.method || "POST", (globalThis.PortalMount?.url || (value => value))(form.action));
        xhr.setRequestHeader("X-Requested-With", "upload-progress");
        xhr.send(new FormData(form));
      });
    });

    const commentPanel = document.querySelector(".proof-comment-panel");
    const commentToggles = document.querySelectorAll("[data-proof-comments-toggle]");
    const aiIssuePanelScrollKey = "packagingProofAiIssuePanelScroll";
    const setCommentsCollapsed = (collapsed) => {
      viewerShell?.classList.toggle("comments-collapsed", collapsed);
      commentToggles.forEach((toggle) => {
        toggle.setAttribute("aria-expanded", String(!collapsed));
      });
      if (commentPanel) {
        commentPanel.setAttribute("aria-hidden", String(collapsed));
      }
      try {
        window.localStorage.setItem("packagingProofCommentsCollapsed", collapsed ? "1" : "0");
      } catch (error) {
        // LocalStorage is optional.
      }
    };
    if (viewerShell && commentToggles.length) {
      commentToggles.forEach((toggle) => {
        toggle.addEventListener("click", () => {
          const action = toggle.getAttribute("data-proof-comments-action") || "";
          if (action === "close") {
            setCommentsCollapsed(true);
          } else if (action === "open") {
            setCommentsCollapsed(false);
          } else {
            setCommentsCollapsed(!viewerShell.classList.contains("comments-collapsed"));
          }
        });
      });
      try {
        setCommentsCollapsed(window.localStorage.getItem("packagingProofCommentsCollapsed") === "1");
      } catch (error) {
        setCommentsCollapsed(false);
      }
    }

    const focusProofComment = (target) => {
      if (!target) {
        return;
      }
      const wasCollapsed = Boolean(viewerShell?.classList.contains("comments-collapsed"));
      setCommentsCollapsed(false);
      target.hidden = false;
      const focusTarget = () => {
        target.scrollIntoView({ behavior: "smooth", block: "center" });
        target.setAttribute("tabindex", "-1");
        target.focus({ preventScroll: true });
        target.classList.add("is-focused");
        window.setTimeout(() => target.classList.remove("is-focused"), 1600);
      };
      window.setTimeout(focusTarget, wasCollapsed ? 220 : 40);
    };

    const commentMarkerFocusKey = "packagingProofCommentMarkerTarget";
    const markerSelectorForCommentTarget = (targetId) =>
      targetId ? `[data-proof-marker-target="${CSS.escape(targetId)}"]` : "";
    const findProofMarkerForCommentTarget = (targetId) => {
      const selector = markerSelectorForCommentTarget(targetId);
      return selector ? document.querySelector(selector) : null;
    };
    const commentMarkerTargetId = (card) => {
      const commentId = card?.getAttribute("data-proof-comment-id") || "";
      return card?.id || (commentId ? `proof-comment-${commentId}` : "");
    };
    const commentMarkerPage = (card) => Number.parseInt(card?.getAttribute("data-proof-comment-page") || "", 10);
    const currentProofPage = () => Number.parseInt(viewerShell?.getAttribute("data-proof-current-page") || "1", 10);
    const commentCardCanTargetMarker = (card) => {
      const markerFlag = card?.getAttribute("data-proof-comment-has-marker") || "";
      if (markerFlag === "1") {
        return true;
      }
      if (markerFlag === "0") {
        return false;
      }
      const targetId = commentMarkerTargetId(card);
      if (targetId && findProofMarkerForCommentTarget(targetId)) {
        return true;
      }
      const commentPage = commentMarkerPage(card);
      const currentPage = currentProofPage();
      return Number.isFinite(commentPage) && commentPage > 0 && commentPage !== currentPage;
    };
    const markerPercentFromStyle = (marker, propertyName, fallback) => {
      const rawValue = marker?.style?.getPropertyValue(propertyName) || "";
      const value = Number.parseFloat(rawValue);
      return Number.isFinite(value) ? value : fallback;
    };
    const proofMarkerCoordinates = (marker) => {
      if (!marker || !frame) {
        return null;
      }
      const frameRect = frame.getBoundingClientRect();
      const markerRect = marker.getBoundingClientRect();
      if (!frameRect.width || !frameRect.height) {
        return null;
      }
      const hasArea =
        marker.classList.contains("proof-marker-rect") ||
        Boolean(marker.style.getPropertyValue("width") && marker.style.getPropertyValue("height"));
      const fallbackX =
        (((hasArea ? markerRect.left : markerRect.left + markerRect.width / 2) - frameRect.left) / frameRect.width) * 100;
      const fallbackY =
        (((hasArea ? markerRect.top : markerRect.top + markerRect.height / 2) - frameRect.top) / frameRect.height) * 100;
      const x = markerPercentFromStyle(marker, "left", fallbackX);
      const y = markerPercentFromStyle(marker, "top", fallbackY);
      if (!hasArea) {
        return { x, y, x2: NaN, y2: NaN };
      }
      const fallbackX2 = ((markerRect.right - frameRect.left) / frameRect.width) * 100;
      const fallbackY2 = ((markerRect.bottom - frameRect.top) / frameRect.height) * 100;
      const width = markerPercentFromStyle(marker, "width", NaN);
      const height = markerPercentFromStyle(marker, "height", NaN);
      return {
        x,
        y,
        x2: Number.isFinite(width) ? x + width : fallbackX2,
        y2: Number.isFinite(height) ? y + height : fallbackY2,
      };
    };
    const setProofMarkerFocused = (marker) => {
      document.querySelectorAll("[data-proof-marker-target].is-focused").forEach((item) => {
        item.classList.remove("is-focused");
        item.removeAttribute("aria-current");
      });
      window.clearTimeout(setProofMarkerFocused.timer);
      if (!marker) {
        return;
      }
      marker.classList.add("is-focused");
      marker.setAttribute("aria-current", "true");
      setProofMarkerFocused.timer = window.setTimeout(() => {
        marker.classList.remove("is-focused");
        marker.removeAttribute("aria-current");
      }, 1800);
    };
    const focusProofMarker = (marker) => {
      const coords = proofMarkerCoordinates(marker);
      if (!marker || !coords) {
        return false;
      }
      clearAiAnchorMarker();
      const focusZoom = zoomScale > 4.25 ? 4 : Math.max(zoomScale, 1.8);
      if (Math.abs(focusZoom - zoomScale) > 0.01) {
        updateZoom(focusZoom);
      } else {
        applyProofViewport();
      }
      window.setTimeout(() => {
        centerFramePoint(coords);
        setProofMarkerFocused(marker);
      }, 40);
      return true;
    };
    const saveCommentMarkerTarget = (targetId) => {
      if (!targetId) {
        return;
      }
      try {
        window.sessionStorage.setItem(commentMarkerFocusKey, targetId);
      } catch (error) {
        // SessionStorage is optional.
      }
    };
    const focusCommentMarkerFromCard = (card) => {
      if (!card || !commentCardCanTargetMarker(card)) {
        return false;
      }
      const targetId = commentMarkerTargetId(card);
      if (!targetId) {
        return false;
      }
      const marker = findProofMarkerForCommentTarget(targetId);
      if (marker) {
        focusProofMarker(marker);
        card.classList.add("is-focused");
        window.setTimeout(() => card.classList.remove("is-focused"), 900);
        return true;
      }
      const commentPage = commentMarkerPage(card);
      const currentPage = currentProofPage();
      if (!Number.isFinite(commentPage) || commentPage <= 0 || commentPage === currentPage) {
        return false;
      }
      const pageLink = document.querySelector(`[data-proof-page-link="${commentPage}"]`);
      if (!pageLink?.href) {
        return false;
      }
      saveCommentMarkerTarget(targetId);
      const nextUrl = new (globalThis.PortalMount?.URL || URL)(pageLink.href, window.location.href);
      nextUrl.hash = targetId;
      window.location.assign((globalThis.PortalMount?.url || (value => value))(nextUrl.toString()));
      return true;
    };
    const isCommentCardInteractiveTarget = (target) =>
      Boolean(
        target instanceof Element &&
          target.closest("a, button, input, textarea, select, label, form, summary, details, [contenteditable='true']")
      );

    document.querySelectorAll("[data-proof-marker-target]").forEach((marker) => {
      marker.addEventListener("click", () => {
        const target = document.getElementById(marker.getAttribute("data-proof-marker-target") || "");
        focusProofComment(target);
      });
    });

    document.querySelectorAll("[data-proof-comment-card][data-proof-comment-id]").forEach((card) => {
      if (!commentCardCanTargetMarker(card)) {
        return;
      }
      card.classList.add("has-marker-target");
      card.setAttribute("tabindex", card.getAttribute("tabindex") || "0");
      card.setAttribute("title", card.getAttribute("title") || "点击定位到稿件位置");
      card.addEventListener("click", (event) => {
        if (isCommentCardInteractiveTarget(event.target)) {
          return;
        }
        focusCommentMarkerFromCard(card);
      });
      card.addEventListener("keydown", (event) => {
        if (event.target !== card || (event.key !== "Enter" && event.key !== " ")) {
          return;
        }
        event.preventDefault();
        focusCommentMarkerFromCard(card);
      });
    });

    let activeAiIssueKey = "";

    const saveAiIssuePanelScroll = () => {
      if (!commentPanel) {
        return;
      }
      try {
        window.sessionStorage.setItem(aiIssuePanelScrollKey, String(commentPanel.scrollTop || 0));
      } catch (error) {
        // SessionStorage is optional.
      }
    };

    const restoreAiIssuePanelScroll = () => {
      if (!commentPanel) {
        return;
      }
      try {
        const rawValue = window.sessionStorage.getItem(aiIssuePanelScrollKey);
        window.sessionStorage.removeItem(aiIssuePanelScrollKey);
        const scrollTop = Number.parseFloat(rawValue || "");
        if (Number.isFinite(scrollTop)) {
          commentPanel.scrollTop = Math.max(0, scrollTop);
        }
      } catch (error) {
        // SessionStorage is optional.
      }
    };

    const clearAiAnchorMarker = () => {
      window.clearTimeout(showAiAnchorMarker.timer);
      activeAiIssueKey = "";
      if (aiAnchorMarker) {
        aiAnchorMarker.hidden = true;
      }
      document.querySelectorAll("[data-proof-ai-issue].is-focused").forEach((item) => item.classList.remove("is-focused"));
    };

    const showAiAnchorMarker = ({ x, y, x2, y2 }) => {
      if (!aiAnchorMarker || !Number.isFinite(x) || !Number.isFinite(y)) {
        return;
      }
      const hasArea = Number.isFinite(x2) && Number.isFinite(y2) && Math.abs(x2 - x) > 1 && Math.abs(y2 - y) > 1;
      aiAnchorMarker.hidden = false;
      aiAnchorMarker.classList.toggle("is-point", !hasArea);
      aiAnchorMarker.style.left = `${hasArea ? Math.min(x, x2) : x}%`;
      aiAnchorMarker.style.top = `${hasArea ? Math.min(y, y2) : y}%`;
      aiAnchorMarker.style.width = hasArea ? `${Math.max(1, Math.abs(x2 - x))}%` : "";
      aiAnchorMarker.style.height = hasArea ? `${Math.max(1, Math.abs(y2 - y))}%` : "";
      window.clearTimeout(showAiAnchorMarker.timer);
    };

    const centerFramePoint = ({ x, y, x2, y2 }) => {
      if (!frame || !Number.isFinite(x) || !Number.isFinite(y)) {
        return;
      }
      const viewport = frame.closest(".proof-canvas") || frame.parentElement;
      const viewportRect = viewport?.getBoundingClientRect();
      const frameRect = frame.getBoundingClientRect();
      if (!viewportRect || !frameRect.width || !frameRect.height) {
        return;
      }
      const focusX = Number.isFinite(x2) ? x + Math.min(Math.abs(x2 - x) / 2, 18) : x;
      const focusY = Number.isFinite(y2) ? y + Math.min(Math.abs(y2 - y) / 2, 12) : y;
      const targetX = frameRect.left + (focusX / 100) * frameRect.width;
      const targetY = frameRect.top + (focusY / 100) * frameRect.height;
      panX += viewportRect.left + viewportRect.width / 2 - targetX;
      panY += viewportRect.top + viewportRect.height / 2 - targetY;
      applyProofViewport();
    };

    const restoreCommentMarkerFocus = () => {
      let targetId = "";
      try {
        targetId = window.sessionStorage.getItem(commentMarkerFocusKey) || "";
        window.sessionStorage.removeItem(commentMarkerFocusKey);
      } catch (error) {
        // SessionStorage is optional.
      }
      if (!targetId && window.location.hash.startsWith("#proof-comment-")) {
        targetId = decodeURIComponent(window.location.hash.slice(1));
      }
      const marker = findProofMarkerForCommentTarget(targetId);
      if (!marker) {
        return;
      }
      const card = document.getElementById(targetId);
      if (card) {
        focusProofComment(card);
      }
      focusProofMarker(marker);
    };

    restoreCommentMarkerFocus();

    const parseIssueNumber = (issue, name) => {
      const value = Number.parseFloat(issue.getAttribute(name) || "");
      return Number.isFinite(value) ? value : NaN;
    };

    const aiIssueKey = (issue) => [
      issue.getAttribute("data-proof-ai-key") || "",
      issue.getAttribute("data-proof-ai-index") || "",
      issue.getAttribute("data-proof-ai-page") || "",
      issue.getAttribute("data-proof-ai-x") || "",
      issue.getAttribute("data-proof-ai-y") || "",
      issue.getAttribute("data-proof-ai-x2") || "",
      issue.getAttribute("data-proof-ai-y2") || "",
    ].join(":");

    const setAiIssueFocused = (issue, focused) => {
      const issueKey = issue.getAttribute("data-proof-ai-key") || "";
      const index = issue.getAttribute("data-proof-ai-index") || "";
      const selector = issueKey
        ? `[data-proof-ai-issue][data-proof-ai-key="${CSS.escape(issueKey)}"]`
        : index
        ? `[data-proof-ai-issue][data-proof-ai-index="${CSS.escape(index)}"]`
        : "[data-proof-ai-issue]";
      document.querySelectorAll(selector).forEach((item) => {
        item.classList.toggle("is-focused", focused);
      });
    };

    const focusAiIssue = (issue) => {
      if (!issue || !frame) {
        return;
      }
      const key = aiIssueKey(issue);
      if (activeAiIssueKey === key && aiAnchorMarker && !aiAnchorMarker.hidden) {
        clearAiAnchorMarker();
        return;
      }
      const issuePage = Number.parseInt(issue.getAttribute("data-proof-ai-page") || "", 10);
      const currentPage = Number.parseInt(viewerShell?.getAttribute("data-proof-current-page") || "1", 10);
      if (Number.isFinite(issuePage) && issuePage > 0 && issuePage !== currentPage) {
        const pageLink = document.querySelector(`[data-proof-page-link="${issuePage}"]`);
        if (pageLink?.href) {
          const nextUrl = new (globalThis.PortalMount?.URL || URL)(pageLink.href, window.location.href);
          const issueKey = issue.getAttribute("data-proof-ai-key") || "";
          const issueIndex = issue.getAttribute("data-proof-ai-index") || "";
          if (issueKey || issueIndex) {
            nextUrl.searchParams.set("ai_issue", issueKey || issueIndex);
          }
          saveAiIssuePanelScroll();
          nextUrl.hash = "";
          window.location.assign((globalThis.PortalMount?.url || (value => value))(nextUrl.toString()));
          return;
        }
      }

      clearAiAnchorMarker();
      activeAiIssueKey = key;
      setAiIssueFocused(issue, true);
      const coords = {
        x: parseIssueNumber(issue, "data-proof-ai-x"),
        y: parseIssueNumber(issue, "data-proof-ai-y"),
        x2: parseIssueNumber(issue, "data-proof-ai-x2"),
        y2: parseIssueNumber(issue, "data-proof-ai-y2"),
      };
      if (!Number.isFinite(coords.x) || !Number.isFinite(coords.y)) {
        clearAiAnchorMarker();
        return;
      }
      const focusZoom = zoomScale > 4.25 ? 4 : Math.max(zoomScale, 2.5);
      if (Math.abs(focusZoom - zoomScale) > 0.01) {
        updateZoom(focusZoom);
      } else {
        applyProofViewport();
      }
      window.setTimeout(() => {
        centerFramePoint(coords);
        showAiAnchorMarker(coords);
      }, 40);
    };

    const hideAiIssueCards = (issueKey) => {
      if (!issueKey) {
        return;
      }
      const selector = `[data-proof-ai-issue][data-proof-ai-key="${CSS.escape(issueKey)}"]`;
      document.querySelectorAll(selector).forEach((issue) => {
        issue.classList.add("is-ignoring");
        window.setTimeout(() => {
          issue.hidden = true;
        }, 160);
      });
      clearAiAnchorMarker();
    };

    document.querySelectorAll("[data-proof-ai-issue]").forEach((issue) => {
      issue.addEventListener("click", () => focusAiIssue(issue));
      issue.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          focusAiIssue(issue);
        }
      });
    });

    document.querySelectorAll("[data-proof-ai-ignore]").forEach((button) => {
      button.addEventListener("click", async (event) => {
        event.preventDefault();
        event.stopPropagation();
        const issueKey = button.getAttribute("data-proof-ai-key") || "";
        const route = button.getAttribute("data-proof-ai-ignore-route") || "";
        if (!issueKey || !route || button.disabled) {
          return;
        }
        button.disabled = true;
        try {
          await postJson(route, { issue_key: issueKey, ignored: true });
          hideAiIssueCards(issueKey);
        } catch (error) {
          button.disabled = false;
          button.title = String(error?.message || "忽略失败，请稍后重试。");
        }
      });
    });

    const requestedAiIssue = new (globalThis.PortalMount?.URL || URL)(window.location.href).searchParams.get("ai_issue");
    if (requestedAiIssue) {
      const issue = document.querySelector(`[data-proof-ai-issue][data-proof-ai-key="${CSS.escape(requestedAiIssue)}"]`)
        || document.querySelector(`[data-proof-ai-issue][data-proof-ai-index="${CSS.escape(requestedAiIssue)}"]`);
      if (issue) {
        restoreAiIssuePanelScroll();
        window.setTimeout(() => {
          restoreAiIssuePanelScroll();
          focusAiIssue(issue);
        }, 320);
      }
    }

    const commentSearch = document.querySelector("[data-proof-comment-search]");
    const commentSearchInput = document.querySelector("[data-proof-comment-search-input]");
    const commentSearchToggle = document.querySelector("[data-proof-comment-search-toggle]");
    const commentPageFilterToggle = document.querySelector("[data-proof-comment-filter-toggle]");
    const commentVersionSelect = document.querySelector("[data-proof-comment-version-select]");
    const commentList = document.querySelector("[data-proof-comment-list]");
    const commentFilterStatus = document.querySelector("[data-proof-comment-filter-status]");
    const commentEmptyFilter = document.querySelector("[data-proof-comment-empty-filter]");
    const commentTopCards = Array.from(commentList?.querySelectorAll(":scope > [data-proof-comment-card]") || []);
    const commentCardReplies = (card) => Array.from(card.querySelectorAll(".proof-comment-reply[data-proof-comment-card]"));
    const commentCardMatchesFilters = (card, filters) => {
      if (!card) {
        return false;
      }
      const haystack = card.getAttribute("data-proof-comment-text") || card.textContent?.toLowerCase() || "";
      const cardPage = card.getAttribute("data-proof-comment-page") || "";
      const cardVersionId = card.getAttribute("data-proof-comment-version-id") || "";
      if (filters.query && !haystack.includes(filters.query)) {
        return false;
      }
      if (filters.pageOnly && filters.page && cardPage !== filters.page) {
        return false;
      }
      if (filters.version !== "all" && cardVersionId !== filters.version) {
        return false;
      }
      return true;
    };
    const applyCommentFilters = () => {
      if (!commentList) {
        return;
      }
      const filters = {
        query: (commentSearchInput?.value || "").trim().toLowerCase(),
        page: viewerShell?.getAttribute("data-proof-current-page") || "",
        pageOnly: commentList.getAttribute("data-proof-comment-page-filter") === "1",
        version: commentVersionSelect?.value || "all",
      };
      let visibleItems = 0;
      let visibleTopCards = 0;
      commentTopCards.forEach((card) => {
        const replies = commentCardReplies(card);
        const cardMatches = commentCardMatchesFilters(card, filters);
        let visibleReplies = 0;
        replies.forEach((reply) => {
          const replyMatches = commentCardMatchesFilters(reply, filters);
          reply.hidden = !replyMatches;
          if (replyMatches) {
            visibleReplies += 1;
          }
        });
        const isVisible = cardMatches || visibleReplies > 0;
        card.hidden = !isVisible;
        if (isVisible) {
          visibleTopCards += 1;
        }
        visibleItems += (cardMatches ? 1 : 0) + visibleReplies;
      });
      commentList.classList.toggle("is-filtering-page", filters.pageOnly);
      commentList.setAttribute("data-proof-comment-version-filter", filters.version);
      if (commentPageFilterToggle) {
        commentPageFilterToggle.classList.toggle("is-active", filters.pageOnly);
        commentPageFilterToggle.setAttribute("aria-pressed", String(filters.pageOnly));
      }
      if (commentEmptyFilter) {
        commentEmptyFilter.hidden = visibleTopCards > 0 || commentTopCards.length === 0;
      }
      if (commentFilterStatus) {
        const baseLabel = commentFilterStatus.getAttribute("data-proof-comment-base-label") || commentFilterStatus.textContent || "";
        const summaryParts = [];
        if (filters.pageOnly) {
          summaryParts.push("当前页");
        }
        if (filters.version !== "all") {
          const selectedOption = commentVersionSelect?.selectedOptions?.[0];
          summaryParts.push(selectedOption?.textContent?.trim() || filters.version);
        }
        if (filters.query) {
          summaryParts.push("搜索");
        }
        commentFilterStatus.textContent = summaryParts.length
          ? `${baseLabel} · ${summaryParts.join(" / ")} · 显示 ${visibleItems} 条`
          : baseLabel;
      }
    };
    commentSearchToggle?.addEventListener("click", () => {
      if (!commentSearch) {
        return;
      }
      commentSearch.hidden = !commentSearch.hidden;
      if (!commentSearch.hidden) {
        commentSearchInput?.focus();
      } else if (commentSearchInput) {
        commentSearchInput.value = "";
        applyCommentFilters();
      }
    });
    commentSearchInput?.addEventListener("input", applyCommentFilters);
    commentVersionSelect?.addEventListener("change", applyCommentFilters);

    commentPageFilterToggle?.addEventListener("click", () => {
      if (!commentList) {
        return;
      }
      const filtering = commentList.getAttribute("data-proof-comment-page-filter") !== "1";
      commentList.setAttribute("data-proof-comment-page-filter", filtering ? "1" : "0");
      applyCommentFilters();
    });
    applyCommentFilters();

    document.querySelector("[data-proof-attach-focus]")?.addEventListener("click", () => {
      const attachmentInput = document.querySelector(".proof-comment-compose [data-proof-attachment-input]");
      attachmentInput?.focus();
      attachmentInput?.click();
    });

    document.querySelectorAll("[data-proof-reply-details]").forEach((details) => {
      details.addEventListener("toggle", () => {
        if (!details.open) {
          return;
        }
        document.querySelectorAll("[data-proof-reply-details]").forEach((other) => {
          if (other !== details) {
            other.open = false;
          }
        });
        details.querySelector("textarea")?.focus();
      });
    });

    document.querySelectorAll("[data-proof-attachment-input]").forEach((input) => {
      input.addEventListener("change", () => {
        const label = input.closest("label");
        const copy = label?.querySelector("span");
        const count = input.files?.length || 0;
        if (copy) {
          copy.textContent = count ? `附件 ${count}` : "附件";
        }
      });
    });

    document.addEventListener("submit", (event) => {
      const submitter = event.submitter;
      const message = submitter instanceof HTMLElement ? submitter.getAttribute("data-proof-confirm") : "";
      if (message && !window.confirm(message)) {
        event.preventDefault();
        return;
      }
      const form = event.target instanceof HTMLFormElement ? event.target : null;
      if (!form?.hasAttribute("data-proof-single-submit")) {
        return;
      }
      if (form.dataset.proofSubmitting === "1") {
        event.preventDefault();
        return;
      }
      form.dataset.proofSubmitting = "1";
      const submitButtons = Array.from(form.querySelectorAll("button[type='submit'], input[type='submit']"));
      requestAnimationFrame(() => {
        submitButtons.forEach((button) => {
          button.disabled = true;
          if (button instanceof HTMLButtonElement) {
            const label = button.querySelector("span");
            if (label) {
              label.textContent = "正在提交";
            } else {
              button.textContent = "正在提交";
            }
          } else if (button instanceof HTMLInputElement) {
            button.value = "正在提交";
          }
        });
      });
    });

    document.querySelector("[data-proof-upload-local]")?.addEventListener("click", () => {
      const uploadCard = document.querySelector(".proof-upload-card:not(.proof-upload-card-disabled)");
      const fileInput = uploadCard?.querySelector("input[type='file']");
      uploadCard?.scrollIntoView({ behavior: "smooth", block: "center" });
      fileInput?.focus();
      fileInput?.click();
    });

    const proofMenus = Array.from(
      document.querySelectorAll(
        ".proof-filter-menu, .proof-workflow-menu, .proof-version-menu, .proof-page-menu, .proof-upload-version-menu, .proof-manage-menu, .proof-home-upload-menu, .proof-management-flyout, .proof-notify",
      ),
    );

    const closeProofMenus = (except = null) => {
      proofMenus.forEach((menu) => {
        if (menu !== except) {
          menu.open = false;
        }
      });
    };

    proofMenus.forEach((menu) => {
      menu.addEventListener("toggle", () => {
        if (menu.open) {
          closeProofMenus(menu);
        }
      });
    });

    document.addEventListener("click", (event) => {
      if (!proofMenus.length) {
        return;
      }
      const target = event.target;
      if (!(target instanceof Element)) {
        return;
      }
      if (!target.closest(".proof-filter-menu, .proof-workflow-menu, .proof-version-menu, .proof-page-menu, .proof-upload-version-menu, .proof-manage-menu, .proof-home-upload-menu, .proof-management-flyout, .proof-notify, .proof-message-hub")) {
        closeProofMenus();
      }
      if (!target.closest("[data-proof-drawer], [data-proof-drawer-trigger]")) {
        closeDrawers();
      }
      if (
        infoPanel &&
        infoButton &&
        !infoPanel.hidden &&
        !target.closest("[data-proof-info-panel]") &&
        !target.closest("[data-proof-info-button]")
      ) {
        setDrawerOpen("info", false);
      }
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        closeProofMenus();
        setMarkerMode(false);
        closeDrawers();
      }
    });

    document.querySelectorAll("[data-proof-recipient-select], [data-proof-recipient-group]").forEach((control) => {
      const updateSelectedState = () => {
        const count = control.matches("select")
          ? Array.from(control.selectedOptions || []).filter((option) => !option.disabled).length
          : Array.from(control.querySelectorAll("input[type='checkbox']:checked")).filter((input) => !input.disabled).length;
        control.classList.toggle("has-selection", count > 0);
        control.dataset.selectedCount = String(count);
        control.title = count > 0 ? `已选择 ${count} 人` : "可多选内部接收人";
        const countLabel = control.closest(".proof-reviewer-select, .proof-manage-reviewer-select, .proof-assignee-editor-role")?.querySelector("[data-proof-reviewer-count]");
        if (countLabel) {
          countLabel.textContent = count > 0 ? `${count} 人` : "未选择";
        }
      };
      control.addEventListener("change", updateSelectedState);
      updateSelectedState();
    });

    const projectGrid = document.querySelector("[data-proof-project-grid]");
    const setViewMode = (mode) => {
      if (!projectGrid) {
        return;
      }
      const isList = mode === "list";
      projectGrid.classList.toggle("is-list-view", isList);
      document.querySelectorAll("[data-proof-view-mode]").forEach((control) => {
        control.classList.toggle("is-active", control.getAttribute("data-proof-view-mode") === mode);
      });
      try {
        window.localStorage.setItem("packagingProofViewMode", mode);
      } catch (error) {
        // Ignore localStorage failures in restricted browsers.
      }
    };

    document.querySelectorAll("[data-proof-view-mode]").forEach((control) => {
      control.addEventListener("click", (event) => {
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
          return;
        }
        event.preventDefault();
        setViewMode(control.getAttribute("data-proof-view-mode") || "grid");
      });
    });

    if (projectGrid) {
      try {
        const savedMode = window.localStorage.getItem("packagingProofViewMode");
        if (savedMode === "grid" || savedMode === "list") {
          setViewMode(savedMode);
        }
      } catch (error) {
        // LocalStorage is optional; the server-side view parameter still works.
      }
    }

    syncDrawerTriggers();
    syncDrawerBackdrop();
    updateZoom(1);
  });
})();

function inferFolderName(file) {
  if (!file) {
    return "";
  }

  const relativePath = file.webkitRelativePath || "";
  if (relativePath.includes("/")) {
    return relativePath.split("/")[0];
  }

  const basename = file.name || "";
  const lastDot = basename.lastIndexOf(".");
  return lastDot > 0 ? basename.slice(0, lastDot) : basename;
}

function describeSelection(input) {
  const files = Array.from(input.files || []);
  if (!files.length) {
    return { count: 0, folderName: "" };
  }

  return {
    count: files.length,
    folderName: inferFolderName(files[0]),
  };
}

document.querySelectorAll("[data-tool-form]").forEach((form) => {
  const fileInput = form.querySelector("[data-file-input]");
  const filePicker = form.querySelector("[data-picker-files]");
  const folderPicker = form.querySelector("[data-picker-folder]");
  const folderField = form.querySelector("[data-folder-name]");
  const selectionNote = form.querySelector("[data-selection-note]");
  const pickFilesButton = form.querySelector("[data-pick-files]");
  const pickFolderButton = form.querySelector("[data-pick-folder]");
  const clearButton = form.querySelector("[data-clear-upload]");
  const dropZone = form.querySelector("[data-upload-drop-zone]");
  let selectedFiles = [];
  let skippedFiles = 0;

  if (!fileInput || !folderField || !selectionNote) {
    return;
  }

  const uploadKindLabel = form.dataset.uploadKindLabel || "PDF";
  const acceptedExtensions = (form.dataset.uploadExtensions || ".pdf")
    .split(",")
    .map((item) => item.trim().toLowerCase())
    .filter(Boolean);
  const acceptedMimes = (form.dataset.uploadMimes || "application/pdf")
    .split(",")
    .map((item) => item.trim().toLowerCase())
    .filter(Boolean);

  const isAcceptedFile = (file) => {
    const name = file?.name || "";
    const lowerName = name.toLowerCase();
    const type = String(file?.type || "").toLowerCase();
    return acceptedExtensions.some((suffix) => lowerName.endsWith(suffix)) || acceptedMimes.includes(type);
  };

  const fileKey = (file) => [file.webkitRelativePath || file.name || "", file.size || 0, file.lastModified || 0].join(":");

  const updateNote = () => {
    const { count, folderName } = describeSelection(fileInput);
    folderField.value = folderName;
    if (clearButton) {
      clearButton.hidden = count === 0;
    }
    const skippedText = skippedFiles ? ` 已忽略 ${skippedFiles} 个非 ${uploadKindLabel} 文件。` : "";

    if (!count) {
      selectionNote.textContent = `尚未选择文件。${skippedText}`;
      return;
    }

    if (folderName) {
      selectionNote.textContent = `已选择 ${count} 个 ${uploadKindLabel}，结果名会默认使用“${folderName}”。${skippedText}`;
      return;
    }

    selectionNote.textContent = `已选择 ${count} 个 ${uploadKindLabel}。${skippedText}`;
  };

  const writeFiles = () => {
    const dataTransfer = new DataTransfer();
    selectedFiles.forEach((file) => dataTransfer.items.add(file));
    fileInput.files = dataTransfer.files;
    fileInput.dispatchEvent(new Event("change", { bubbles: true }));
  };

  const addFiles = (files) => {
    const incoming = Array.from(files || []);
    const acceptedFiles = incoming.filter(isAcceptedFile);
    skippedFiles += incoming.length - acceptedFiles.length;
    const seen = new Set(selectedFiles.map(fileKey));
    acceptedFiles.forEach((file) => {
      const key = fileKey(file);
      if (!seen.has(key)) {
        selectedFiles.push(file);
        seen.add(key);
      }
    });
    writeFiles();
  };

  const clearFiles = () => {
    selectedFiles = [];
    skippedFiles = 0;
    if (filePicker) {
      filePicker.value = "";
    }
    if (folderPicker) {
      folderPicker.value = "";
    }
    writeFiles();
  };

  fileInput.addEventListener("change", updateNote);

  pickFilesButton?.addEventListener("click", () => filePicker?.click());
  pickFolderButton?.addEventListener("click", () => folderPicker?.click());
  dropZone?.addEventListener("click", () => filePicker?.click());
  dropZone?.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      filePicker?.click();
    }
  });
  clearButton?.addEventListener("click", clearFiles);
  filePicker?.addEventListener("change", () => {
    addFiles(filePicker.files);
    filePicker.value = "";
  });
  folderPicker?.addEventListener("change", () => {
    addFiles(folderPicker.files);
    folderPicker.value = "";
  });
  dropZone?.addEventListener("dragover", (event) => {
    event.preventDefault();
    dropZone.classList.add("is-dragging");
  });
  dropZone?.addEventListener("dragleave", () => {
    dropZone.classList.remove("is-dragging");
  });
  dropZone?.addEventListener("drop", (event) => {
    event.preventDefault();
    dropZone.classList.remove("is-dragging");
    addFiles(event.dataTransfer?.files);
  });
});

(() => {
  const formatDownloadBytes = (bytes) => {
    const size = Number(bytes || 0);
    if (!size) {
      return "";
    }
    const units = ["B", "KB", "MB", "GB"];
    let value = size;
    let unitIndex = 0;
    while (value >= 1024 && unitIndex < units.length - 1) {
      value /= 1024;
      unitIndex += 1;
    }
    return `${value.toFixed(value >= 10 || unitIndex === 0 ? 0 : 1)} ${units[unitIndex]}`;
  };

  const filenameFromDisposition = (contentDisposition, fallbackName) => {
    if (!contentDisposition) {
      return fallbackName;
    }
    const utfMatch = contentDisposition.match(/filename\*=UTF-8''([^;]+)/i);
    if (utfMatch && utfMatch[1]) {
      try {
        return decodeURIComponent(utfMatch[1]);
      } catch (_error) {
        return utfMatch[1];
      }
    }
    const plainMatch = contentDisposition.match(/filename="?([^";]+)"?/i);
    return plainMatch && plainMatch[1] ? plainMatch[1] : fallbackName;
  };

  const readBlobAsText = (blob) =>
    new Promise((resolve) => {
      const reader = new FileReader();
      reader.addEventListener("load", () => resolve(String(reader.result || "")));
      reader.addEventListener("error", () => resolve(""));
      reader.readAsText(blob);
    });

  const serverFeedback = (text, contentType) => {
    const raw = String(text || "").trim();
    if (/json/i.test(contentType)) {
      try {
        const payload = JSON.parse(raw);
        const error = typeof payload.error === "string" ? payload.error : payload.error?.message;
        const messages = Array.isArray(payload.messages) ? payload.messages.filter((item) => typeof item === "string") : [];
        return { ...payload, error: error || messages.join("\n") || payload.message || "" };
      } catch (_error) {
        return { error: "服务器返回的数据不完整，请重新提交。" };
      }
    }
    if (/html/i.test(contentType) || /^<!doctype html|^<html/i.test(raw)) {
      const page = new DOMParser().parseFromString(raw, "text/html");
      const messages = Array.from(page.querySelectorAll(".flash, [data-tool-feedback]"))
        .map((node) => node.textContent.trim()).filter(Boolean);
      if (messages.length && !page.querySelector("[data-progress-auto-download]")) {
        return { error: [...new Set(messages)].join("\n") };
      }
      if (page.querySelector('input[type="password"]')) {
        return { error: "登录已失效，请重新登录后再提交。" };
      }
      // Page titles, navigation and styles are never an error summary.
      return { error: "" };
    }
    return { error: raw };
  };

  const httpFailureText = (status) => ({
    401: "登录已失效，请重新登录后再提交。",
    403: "没有权限执行此操作，请联系管理员确认工具权限。",
    413: "上传文件超过服务器允许的大小，请压缩或分批上传。",
    502: "处理服务暂时不可用，请稍后重试。",
    503: "处理服务暂时不可用，请稍后重试。",
    504: "服务器处理超时，请减少文件数量后重试。",
  }[status] || (status >= 500 ? "服务器处理异常，请稍后重试或联系管理员查看失败记录。" : ""));

  const refreshDownloadIcons = () => {
    if (window.lucide && typeof window.lucide.createIcons === "function") {
      window.lucide.createIcons();
    }
  };

  const replacePageWithHtmlResponse = (html, responseUrl) => {
    const htmlDocument = new DOMParser().parseFromString(String(html || ""), "text/html");
    if (!htmlDocument.body || !htmlDocument.body.innerHTML.trim()) {
      return false;
    }

    const title = htmlDocument.querySelector("title")?.textContent?.trim();
    if (title) {
      document.title = title;
    }
    document.body.className = htmlDocument.body.className;
    document.body.innerHTML = htmlDocument.body.innerHTML;
    window.scrollTo({ top: 0, behavior: "auto" });
    refreshDownloadIcons();

    const autoDownloadLink = document.querySelector("[data-progress-auto-download]");
    const rawDownloadUrl = autoDownloadLink?.getAttribute("href") || "";
    if (autoDownloadLink && rawDownloadUrl) {
      try {
        const downloadUrl = new (globalThis.PortalMount?.URL || URL)(rawDownloadUrl, responseUrl || window.location.href);
        if (downloadUrl.origin === window.location.origin) {
          autoDownloadLink.href = (globalThis.PortalMount?.url || (value => value))(downloadUrl.href);
          window.setTimeout(() => autoDownloadLink.click(), 0);
        }
      } catch (_error) {
        // The result page remains usable and keeps its manual download link.
      }
    }
    return true;
  };

  document.querySelectorAll("[data-progress-auto-download]").forEach((link) => {
    const url = new (globalThis.PortalMount?.URL || URL)(link.getAttribute("href"), window.location.href);
    if (url.origin === window.location.origin) window.setTimeout(() => link.click(), 0);
  });

  document.querySelectorAll("[data-download-progress-form]").forEach((form) => {
    const progressCard =
      form.parentElement?.querySelector("[data-download-progress]") || document.querySelector("[data-download-progress]");
    const fileInput = form.querySelector("[data-progress-file-input]");
    const submitButton = form.querySelector("[data-progress-submit]") || form.querySelector("button[type='submit']");
    const titleNode = progressCard?.querySelector("[data-progress-title]");
    const percentNode = progressCard?.querySelector("[data-progress-percent]");
    const textNode = progressCard?.querySelector("[data-progress-text]");
    const fillNode = progressCard?.querySelector("[data-progress-fill]");
    const trackNode = progressCard?.querySelector(".download-progress-track");
    const downloadLink = progressCard?.querySelector("[data-progress-download]");
    const originalButtonHtml = submitButton?.innerHTML || "";
    let visualPercent = 0;
    let progressTimer = 0;
    let activeDownloadUrl = "";

    if (!progressCard) {
      return;
    }

    const clearTimer = () => {
      if (progressTimer) {
        window.clearInterval(progressTimer);
        progressTimer = 0;
      }
    };

    const progressCopy = (name, fallback) => {
      const value = form.dataset[name];
      return value ? value : fallback;
    };

    const setProgress = ({ percent, title, text, state }) => {
      visualPercent = Math.max(0, Math.min(100, Number(percent || 0)));
      progressCard.hidden = false;
      progressCard.classList.toggle("is-error", state === "error");
      progressCard.classList.toggle("is-done", state === "done");
      progressCard.classList.toggle("is-processing", state === "processing");
      progressCard.setAttribute("role", state === "error" ? "alert" : "status");
      if (titleNode) {
        titleNode.textContent = title || "正在处理";
      }
      if (percentNode) {
        percentNode.textContent = state === "error" ? "" : `${Math.round(visualPercent)}%`;
      }
      if (textNode) {
        textNode.textContent = text || "";
      }
      if (fillNode) {
        fillNode.style.width = `${visualPercent}%`;
      }
      if (trackNode) {
        trackNode.hidden = state === "error";
        trackNode.setAttribute("aria-valuenow", String(Math.round(visualPercent)));
      }
    };

    const restoreSubmit = () => {
      if (submitButton) {
        submitButton.disabled = false;
        submitButton.innerHTML = originalButtonHtml;
        refreshDownloadIcons();
      }
      form.classList.remove("is-uploading");
    };

    const startProcessingTicker = () => {
      clearTimer();
      progressTimer = window.setInterval(() => {
        const increment = visualPercent < 42 ? 5 : visualPercent < 78 ? 3 : 1;
        const next = Math.min(94, visualPercent + increment);
        if (next > visualPercent) {
          setProgress({
            percent: next,
            title: progressCopy("progressProcessingTitle", "正在拆分"),
            text: progressCopy("progressProcessingText", "服务器正在按供应商生成 Excel 压缩包，请保持页面打开。"),
            state: "processing",
          });
        }
      }, 650);
    };

    const resetDownloadLink = () => {
      if (downloadLink) {
        downloadLink.hidden = true;
        downloadLink.removeAttribute("download");
        downloadLink.removeAttribute("href");
      }
      if (activeDownloadUrl) {
        window.URL.revokeObjectURL(activeDownloadUrl);
        activeDownloadUrl = "";
      }
    };

    const showFailure = (title, message) => {
      clearTimer();
      restoreSubmit();
      setProgress({
        percent: 100,
        title,
        text: message,
        state: "error",
      });
    };

    form.addEventListener("submit", (event) => {
      if (!form.checkValidity()) {
        return;
      }
      event.preventDefault();
      resetDownloadLink();
      const selectedFile = fileInput?.files?.[0] || null;
      if (form.dataset.progressRequiresFile === "1" && !selectedFile) {
        const fileLabel = form.dataset.progressFileLabel || form.dataset.uploadKindLabel || "文件";
        showFailure("请先选择文件", `请先选择 ${fileLabel} 文件或文件夹，再点击生成。`);
        return;
      }
      const selectedSize = selectedFile ? formatDownloadBytes(selectedFile.size) : "";
      const xhr = new XMLHttpRequest();

      if (submitButton) {
        submitButton.disabled = true;
        submitButton.innerHTML = "<span>正在生成</span>";
      }
      form.classList.add("is-uploading");
      setProgress({
        percent: 4,
        title: selectedFile ? `正在上传 ${selectedFile.name}` : "正在上传",
        text: selectedSize ? `文件大小 ${selectedSize}，正在发送到服务器。` : "正在发送文件到服务器。",
        state: "processing",
      });
      startProcessingTicker();

      xhr.upload.addEventListener("progress", (progressEvent) => {
        if (!progressEvent.lengthComputable) {
          setProgress({
            percent: Math.max(visualPercent, 18),
            title: "正在上传",
            text: progressCopy("progressUploadWaitingText", "浏览器正在上传文件，服务器随后开始拆分。"),
            state: "processing",
          });
          return;
        }
        const uploadPercent = progressEvent.loaded / progressEvent.total;
        const mappedPercent = 6 + uploadPercent * 34;
        setProgress({
          percent: Math.max(visualPercent, mappedPercent),
          title: uploadPercent >= 0.995 ? "文件已上传" : selectedFile ? `正在上传 ${selectedFile.name}` : "正在上传",
          text:
            uploadPercent >= 0.995
              ? progressCopy("progressUploadCompleteText", "文件已发送，服务器正在读取完整表格。")
              : `${formatDownloadBytes(progressEvent.loaded)} / ${formatDownloadBytes(progressEvent.total)}`,
          state: "processing",
        });
      });

      xhr.addEventListener("load", async () => {
        clearTimer();
        const disposition = xhr.getResponseHeader("Content-Disposition") || "";
        const contentType = xhr.getResponseHeader("Content-Type") || "";
        const blob = xhr.response instanceof Blob ? xhr.response : new Blob([xhr.response || ""]);
        const isDownload = /attachment/i.test(disposition) || /application\/(zip|octet-stream|x-zip-compressed)/i.test(contentType);
        const isHtmlResponse = /text\/html/i.test(contentType);

        const attachmentName = filenameFromDisposition(disposition, "");
        if (isDownload && /(?:执行日志|错误原因|失败原因).*\.txt$/i.test(attachmentName)) {
          showFailure("生成失败", (await readBlobAsText(blob)).trim() || "没有生成结果文件，请检查上传内容。");
          return;
        }

        if (xhr.status >= 200 && xhr.status < 300 && isDownload) {
          const fallbackSuffix = progressCopy("progressFallbackSuffix", "-按供应商拆分.zip");
          const defaultFallbackName = progressCopy("progressDefaultFilename", "按供应商拆分.zip");
          const fallbackName = selectedFile
            ? selectedFile.name.replace(/\.(xlsx|xlsm|xls|xltx|xltm)$/i, fallbackSuffix)
            : defaultFallbackName;
          const filename = filenameFromDisposition(disposition, fallbackName);
          activeDownloadUrl = window.URL.createObjectURL(blob);
          const anchor = document.createElement("a");
          anchor.href = (globalThis.PortalMount?.url || (value => value))(activeDownloadUrl);
          anchor.download = filename;
          document.body.appendChild(anchor);
          anchor.click();
          anchor.remove();
          if (downloadLink) {
            downloadLink.href = (globalThis.PortalMount?.url || (value => value))(activeDownloadUrl);
            downloadLink.download = filename;
            downloadLink.hidden = false;
          }
          restoreSubmit();
          setProgress({
            percent: 100,
            title: "已生成",
            text: `${progressCopy("progressSuccessText", "压缩包已开始下载：")}${filename}`,
            state: "done",
          });
          return;
        }

        const serverText = await readBlobAsText(blob);
        const feedback = serverFeedback(serverText, contentType);
        if (xhr.status >= 200 && xhr.status < 300 && feedback.ok && feedback.download_url) {
          try {
            const downloadUrl = new (globalThis.PortalMount?.URL || URL)(feedback.download_url, window.location.href);
            if (downloadUrl.origin !== window.location.origin) throw new Error("下载地址无效。");
            if (downloadLink) {
              downloadLink.href = (globalThis.PortalMount?.url || (value => value))(downloadUrl.href);
              downloadLink.download = feedback.download_name || "结果文件";
              downloadLink.hidden = false;
              downloadLink.click();
            }
            restoreSubmit();
            setProgress({ percent: 100, title: feedback.title || "已生成，部分项目需处理",
              text: feedback.messages.join("\n"), state: "done" });
          } catch (_error) {
            showFailure("下载未开始", "文件已生成，但下载地址无效，请联系管理员。");
          }
          return;
        }
        if (feedback.error) {
          showFailure(feedback.title || "生成失败", feedback.error);
          return;
        }
        if (
          xhr.status >= 200 &&
          xhr.status < 300 &&
          isHtmlResponse &&
          (form.dataset.progressHtmlResponse === "1" || /data-progress-auto-download/.test(serverText)) &&
          replacePageWithHtmlResponse(serverText, xhr.responseURL)
        ) {
          return;
        }
        showFailure("生成失败", httpFailureText(xhr.status) ||
          (xhr.status
            ? progressCopy("progressNoDownloadText", `服务器返回 HTTP ${xhr.status}，没有生成结果文件。`)
            : progressCopy("progressEmptyResponseText", "没有收到服务器响应，请稍后重新上传。")));

      });

      xhr.addEventListener("timeout", () => {
        showFailure("处理超时", "服务器处理时间过长，请保持网络稳定后重新上传。");
      });

      xhr.addEventListener("abort", () => {
        showFailure("上传已取消", "上传请求已取消，请重新选择文件上传。");
      });

      xhr.addEventListener("error", () => {
        showFailure("上传中断", "网络连接中断，请确认网络后重新上传。");
      });

      xhr.timeout = 60 * 60 * 1000;
      xhr.responseType = "blob";
      xhr.open(form.method || "POST", (globalThis.PortalMount?.url || (value => value))(form.action));
      xhr.setRequestHeader("X-Requested-With", "download-progress");
      xhr.send(new FormData(form));
    });

    window.addEventListener("beforeunload", () => {
      if (activeDownloadUrl) window.URL.revokeObjectURL(activeDownloadUrl);
    });
  });
})();

const normalizeInlineSearchText = (value) =>
  String(value || "")
    .toLowerCase()
    .replace(/[^0-9a-z\u4e00-\u9fff]+/g, "");

const nodeSearchHaystack = (node) =>
  [
    node?.dataset?.search || "",
    node?.textContent || "",
    node?.getAttribute?.("title") || "",
    node?.getAttribute?.("aria-label") || "",
  ].join(" ");

const matchesInlineSearch = (haystack, keyword) => {
  const rawKeyword = String(keyword || "").trim().toLowerCase();
  if (!rawKeyword) {
    return true;
  }
  const rawHaystack = String(haystack || "").toLowerCase();
  if (rawHaystack.includes(rawKeyword)) {
    return true;
  }
  const normalizedKeyword = normalizeInlineSearchText(rawKeyword);
  if (!normalizedKeyword) {
    return true;
  }
  return normalizeInlineSearchText(rawHaystack).includes(normalizedKeyword);
};

const dashboardFilterValue = (root) => root?.dataset?.dashboardFilter || "all";

const matchesDashboardFilter = (node, filterValue) => {
  const value = filterValue || "all";
  if (value === "all") {
    return true;
  }
  const status = String(node?.dataset?.dashboardStatus || "");
  const department = String(node?.dataset?.dashboardDepartment || "").toLowerCase();
  const search = String(node?.dataset?.search || node?.textContent || "").toLowerCase();

  if (value === "online") {
    return status.includes("已上线") || status.toLowerCase().includes("online");
  }
  if (value === "recent") {
    return node?.dataset?.dashboardRecent === "1";
  }
  if (value === "ai") {
    return node?.dataset?.dashboardAi === "1" || search.includes("ai");
  }
  if (value === "purchase") {
    return department === "purchase" || search.includes("采购");
  }
  return true;
};

const refreshLucideIcons = () => {
  if (window.lucide && typeof window.lucide.createIcons === "function") {
    window.lucide.createIcons();
  }
};

(() => {
  const ready = (callback) => {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", callback);
    } else {
      callback();
    }
  };

  ready(() => {
    const shell = document.querySelector(".portal-dashboard-shell");
    if (!shell) {
      return;
    }

    const themeStorageKey = "alashow-portal-theme";
    const themeToggle = shell.querySelector("[data-dashboard-theme-toggle]");
    const syncThemeToggle = () => {
      if (!themeToggle) {
        return;
      }
      const isDark = document.documentElement.dataset.theme === "dark";
      const nextLabel = isDark ? "切到白天版" : "切到黑夜版";
      themeToggle.setAttribute("aria-label", nextLabel);
      themeToggle.setAttribute("title", nextLabel);
      themeToggle.innerHTML = `<i data-lucide="${isDark ? "sun" : "moon"}" data-dashboard-theme-icon></i>`;
      refreshLucideIcons();
    };

    if (themeToggle) {
      themeToggle.addEventListener("click", () => {
        const nextTheme = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
        document.documentElement.dataset.theme = nextTheme;
        document.documentElement.style.colorScheme = nextTheme === "dark" ? "dark" : "light";
        try {
          window.localStorage.setItem(themeStorageKey, nextTheme);
        } catch (_error) {
          // Ignore storage failures in restricted browsers.
        }
        syncThemeToggle();
      });
      syncThemeToggle();
    }

    const userMenu = shell.querySelector("[data-dashboard-user-menu]");
    const userToggle = userMenu?.querySelector("[data-dashboard-user-toggle]");
    const userDropdown = userMenu?.querySelector("[data-dashboard-user-dropdown]");
    const closeUserMenu = () => {
      if (!userToggle || !userDropdown) {
        return;
      }
      userDropdown.hidden = true;
      userToggle.setAttribute("aria-expanded", "false");
    };

    if (userToggle && userDropdown) {
      userToggle.addEventListener("click", (event) => {
        event.stopPropagation();
        const nextOpen = userDropdown.hidden;
        userDropdown.hidden = !nextOpen;
        userToggle.setAttribute("aria-expanded", nextOpen ? "true" : "false");
      });
      userDropdown.addEventListener("click", (event) => {
        event.stopPropagation();
      });
      document.addEventListener("click", closeUserMenu);
      document.addEventListener("keydown", (event) => {
        if (event.key === "Escape") {
          closeUserMenu();
        }
      });
    }

    const sidebarToggle = shell.querySelector("[data-dashboard-sidebar-toggle]");
    const sidebarLabel = shell.querySelector("[data-dashboard-sidebar-label]");
    const sidebarStorageKey = "alashow-portal-sidebar-collapsed";
    const setSidebarCollapsed = (collapsed) => {
      shell.classList.toggle("is-sidebar-collapsed", collapsed);
      sidebarToggle?.setAttribute("aria-expanded", collapsed ? "false" : "true");
      if (sidebarLabel) {
        sidebarLabel.textContent = collapsed ? "展开" : "收起";
      }
      const icon = sidebarToggle?.querySelector("i");
      if (icon) {
        icon.setAttribute("data-lucide", collapsed ? "chevrons-right" : "chevrons-left");
        refreshLucideIcons();
      }
      try {
        window.localStorage.setItem(sidebarStorageKey, collapsed ? "1" : "0");
      } catch (_error) {
        // Ignore storage failures in restricted browsers.
      }
    };

    if (sidebarToggle) {
      let initialCollapsed = false;
      try {
        initialCollapsed = window.localStorage.getItem(sidebarStorageKey) === "1";
      } catch (_error) {
        initialCollapsed = false;
      }
      setSidebarCollapsed(initialCollapsed);
      sidebarToggle.addEventListener("click", () => {
        setSidebarCollapsed(!shell.classList.contains("is-sidebar-collapsed"));
      });
    }

    const platformName = String(
      navigator.userAgentData?.platform || navigator.platform || navigator.userAgent || ""
    ).toLowerCase();
    const isApplePlatform = ["mac", "iphone", "ipad", "ipod"].some((token) => platformName.includes(token));
    const searchShortcutLabel = isApplePlatform ? "⌘ K" : "Ctrl K";
    const searchShortcutHint = isApplePlatform ? "Meta+K" : "Control+K";
    shell.querySelectorAll("[data-tool-search-shortcut]").forEach((shortcut) => {
      shortcut.textContent = searchShortcutLabel;
      shortcut.setAttribute("title", searchShortcutHint);
    });

    const searchInput = shell.querySelector("[data-tool-search]");
    if (searchInput) {
      searchInput.setAttribute("aria-keyshortcuts", searchShortcutHint);
      document.addEventListener("keydown", (event) => {
        const isSearchShortcut = (event.metaKey || event.ctrlKey) && String(event.key || "").toLowerCase() === "k";
        if (!isSearchShortcut) {
          return;
        }
        event.preventDefault();
        searchInput.focus();
        searchInput.select?.();
      });
      searchInput.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && searchInput.value) {
          searchInput.value = "";
          searchInput.dispatchEvent(new Event("input", { bubbles: true }));
        }
      });
    }

    const activateDashboardFilter = (filterValue) => {
      const nextValue = filterValue || "all";
      const filterButton = Array.from(shell.querySelectorAll("[data-dashboard-filter]")).find(
        (button) => (button.dataset.dashboardFilter || "all") === nextValue
      );
      if (filterButton) {
        filterButton.click();
        return;
      }
      shell.dataset.dashboardFilter = nextValue;
      searchInput?.dispatchEvent(new Event("input", { bubbles: true }));
    };

    const scrollToDashboardTarget = (selector) => {
      if (!selector) {
        return false;
      }
      const target = shell.querySelector(selector);
      if (!target) {
        return false;
      }
      target.hidden = false;
      target.setAttribute("tabindex", "-1");
      target.scrollIntoView({ behavior: "smooth", block: "start" });
      target.focus({ preventScroll: true });
      if (target.id && window.history?.replaceState) {
        window.history.replaceState(null, "", (globalThis.PortalMount?.url || (value => value))(`#${target.id}`));
      }
      return true;
    };

    const runPortalAction = (control, event) => {
      const action = control?.dataset?.portalAction || "";
      if (!action) {
        return;
      }

      if (action === "focus-search") {
        event?.preventDefault();
        searchInput?.focus();
        searchInput?.select?.();
        return;
      }

      if (action === "show-all-tools") {
        event?.preventDefault();
        if (control.dataset.portalClearSearch === "true" && searchInput) {
          searchInput.value = "";
        }
        activateDashboardFilter("all");
        scrollToDashboardTarget(control.dataset.portalTarget || control.getAttribute("href"));
        return;
      }

      if (action === "scroll-section") {
        event?.preventDefault();
        scrollToDashboardTarget(control.dataset.portalTarget || control.getAttribute("href"));
      }
    };

    shell.addEventListener("click", (event) => {
      const control = event.target.closest("[data-portal-action]");
      if (!control || !shell.contains(control)) {
        return;
      }
      runPortalAction(control, event);
    });

    shell.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") {
        return;
      }
      const control = event.target.closest("[data-portal-action]");
      if (!control || !shell.contains(control)) {
        return;
      }
      runPortalAction(control, event);
    });
  });
})();

document.querySelectorAll("[data-script-search]").forEach((input) => {
  const rows = Array.from(document.querySelectorAll("[data-script-row]"));
  const groups = Array.from(document.querySelectorAll("[data-script-group]"));
  const visibleCount = document.querySelector("[data-script-visible-count]");

  const applyFilter = () => {
    const keyword = input.value.trim();
    let count = 0;

    rows.forEach((row) => {
      const visible = matchesInlineSearch(nodeSearchHaystack(row), keyword);
      row.hidden = !visible;
      if (visible) {
        count += 1;
      }
    });

    groups.forEach((group) => {
      const hasVisibleRow = Array.from(group.querySelectorAll("[data-script-row]")).some((row) => !row.hidden);
      group.hidden = !hasVisibleRow;
    });

    if (visibleCount) {
      visibleCount.textContent = String(count);
    }
  };

  input.addEventListener("input", applyFilter);
  applyFilter();
});

document.querySelectorAll("[data-tool-search]").forEach((input) => {
  const root = input.closest(".page-shell") || document;
  const rows = Array.from(root.querySelectorAll("[data-catalog-tool]"));
  const visibleCount = root.querySelector("[data-tool-visible-count]");
  const emptyStates = Array.from(root.querySelectorAll("[data-tool-search-empty]"));
  const quickSections = Array.from(root.querySelectorAll(".quick-tool-section[data-tool-section]"));
  const resultPanel = root.querySelector("[data-tool-search-results]");
  const resultLinks = Array.from(root.querySelectorAll("[data-tool-search-result]"));
  const resultMoreCount = root.querySelector("[data-tool-search-more-count]");
  const dashboardFilterButtons = Array.from(root.querySelectorAll("[data-dashboard-filter]"));
  const maxQuickResults = 10;

  const syncDashboardFilterButtons = () => {
    const activeValue = dashboardFilterValue(root);
    dashboardFilterButtons.forEach((button) => {
      const selected = (button.dataset.dashboardFilter || "all") === activeValue;
      button.classList.toggle("is-active", selected);
      button.setAttribute("aria-pressed", selected ? "true" : "false");
    });
  };

  const applyFilter = () => {
    const keyword = input.value.trim();
    const hasKeyword = Boolean(keyword);
    const activeDashboardFilter = dashboardFilterValue(root);
    const hasDashboardFilter = activeDashboardFilter !== "all";
    const visibleKeys = new Set();
    let visibleTotal = 0;

    rows.forEach((row) => {
      const visible =
        matchesInlineSearch(nodeSearchHaystack(row), keyword) &&
        matchesDashboardFilter(row, activeDashboardFilter);
      row.hidden = !visible;
      if (visible) {
        visibleTotal += 1;
        if (row.dataset.catalogKey) {
          visibleKeys.add(row.dataset.catalogKey);
        }
      }
    });

    let resultTotal = 0;
    resultLinks.forEach((link) => {
      const visible =
        hasKeyword &&
        matchesInlineSearch(nodeSearchHaystack(link), keyword) &&
        matchesDashboardFilter(link, activeDashboardFilter);
      if (visible) {
        resultTotal += 1;
      }
      link.hidden = !visible || resultTotal > maxQuickResults;
    });

    if (resultPanel) {
      resultPanel.hidden = !hasKeyword || resultTotal <= 0;
    }
    if (resultMoreCount) {
      const hiddenCount = Math.max(0, resultTotal - maxQuickResults);
      resultMoreCount.hidden = hiddenCount <= 0;
      resultMoreCount.textContent = hiddenCount > 0 ? `还有 ${hiddenCount} 个匹配入口在下方列表` : "";
    }

    quickSections.forEach((section) => {
      const hasVisibleRow = Array.from(section.querySelectorAll("[data-catalog-tool]")).some((row) => !row.hidden);
      section.hidden = !hasVisibleRow && (hasKeyword || hasDashboardFilter);
    });

    const count = hasKeyword && resultLinks.length ? resultTotal : visibleKeys.size || visibleTotal;
    if (visibleCount) {
      visibleCount.textContent = String(count);
    }
    emptyStates.forEach((emptyState) => {
      emptyState.hidden = count > 0;
    });
  };

  if (dashboardFilterButtons.length) {
    const initiallyActive = dashboardFilterButtons.find((button) => button.classList.contains("is-active"));
    root.dataset.dashboardFilter = initiallyActive?.dataset?.dashboardFilter || root.dataset.dashboardFilter || "all";
    dashboardFilterButtons.forEach((button) => {
      button.addEventListener("click", () => {
        root.dataset.dashboardFilter = button.dataset.dashboardFilter || "all";
        syncDashboardFilterButtons();
        applyFilter();
      });
    });
    syncDashboardFilterButtons();
  }

  input.addEventListener("input", applyFilter);
  applyFilter();
});

document.querySelectorAll("[data-admin-user-search]").forEach((input) => {
  const root = input.closest(".admin-panel") || document;
  const cards = Array.from(root.querySelectorAll("[data-admin-user-card]"));
  const departmentFilter = root.querySelector("[data-admin-user-department-filter]");
  const visibleCount = root.querySelector("[data-admin-user-visible-count]");
  const totalCount = root.querySelector("[data-admin-user-total-count]");
  const emptyState = root.querySelector("[data-admin-user-search-empty]");

  const applyFilter = () => {
    const keyword = input.value.trim();
    const departmentValue = departmentFilter?.value || "";
    let count = 0;

    cards.forEach((card) => {
      const cardDepartment = card.dataset.adminUserDepartment || "";
      const visible = keyword
        ? matchesInlineSearch(card.dataset.search || "", keyword)
        : !departmentValue ||
          (departmentValue === "__empty__" ? !cardDepartment : cardDepartment === departmentValue);
      card.hidden = !visible;
      if (visible) {
        count += 1;
      }
    });

    if (visibleCount) {
      visibleCount.textContent = String(count);
    }
    if (totalCount) {
      totalCount.textContent = String(cards.length);
    }
    if (emptyState) {
      emptyState.hidden = count > 0;
    }
  };

  input.addEventListener("input", () => {
    if (input.value.trim() && departmentFilter) {
      departmentFilter.value = "";
    }
    applyFilter();
  });
  departmentFilter?.addEventListener("change", () => {
    if (departmentFilter.value) {
      input.value = "";
    }
    applyFilter();
  });
  applyFilter();
});

document.querySelectorAll("[data-admin-packaging-member-form]").forEach((root) => {
  const searchInput = root.querySelector("[data-admin-packaging-search]");
  const grid = root.querySelector("[data-admin-packaging-member-grid]");
  const countNode = root.querySelector("[data-admin-packaging-selected-count]");
  const emptyState = root.querySelector("[data-admin-packaging-empty]");
  const selectAllButton = root.querySelector("[data-admin-packaging-select-all]");
  const clearButton = root.querySelector("[data-admin-packaging-clear]");
  const getCards = () => Array.from(root.querySelectorAll("[data-admin-packaging-member]"));
  const getVisibleCards = () => getCards().filter((card) => !card.hidden);

  const updateCount = () => {
    if (!countNode) {
      return;
    }
    const count = getCards().filter((card) => card.querySelector('input[type="checkbox"]')?.checked).length;
    countNode.textContent = String(count);
  };

  const updateOrderLabels = () => {
    getCards().forEach((card, index) => {
      const sortInput = card.querySelector("[data-admin-packaging-order-input]");
      const orderLabel = card.querySelector("[data-admin-packaging-order]");
      if (sortInput) {
        sortInput.value = String(index + 1);
      }
      if (orderLabel) {
        orderLabel.textContent = String(index + 1);
      }
    });
  };

  const applySearch = () => {
    const keyword = searchInput?.value.trim() || "";
    let visibleCount = 0;
    getCards().forEach((card) => {
      const visible = !keyword || matchesInlineSearch(card.dataset.search || "", keyword);
      card.hidden = !visible;
      if (visible) {
        visibleCount += 1;
      }
    });
    if (emptyState) {
      emptyState.hidden = visibleCount > 0;
    }
  };

  searchInput?.addEventListener("input", applySearch);
  getCards().forEach((card) => {
    card.querySelector('input[type="checkbox"]')?.addEventListener("change", updateCount);
    card.querySelectorAll("[data-admin-packaging-move]").forEach((button) => {
      button.addEventListener("click", () => {
        if (!grid) {
          return;
        }
        const direction = button.dataset.adminPackagingMove || "";
        const visibleCards = getVisibleCards();
        const currentIndex = visibleCards.indexOf(card);
        if (direction === "up" && currentIndex > 0) {
          grid.insertBefore(card, visibleCards[currentIndex - 1]);
        }
        if (direction === "down" && currentIndex >= 0 && currentIndex < visibleCards.length - 1) {
          grid.insertBefore(visibleCards[currentIndex + 1], card);
        }
        updateOrderLabels();
      });
    });
  });
  selectAllButton?.addEventListener("click", () => {
    getCards().forEach((card) => {
      const checkbox = card.querySelector('input[type="checkbox"]');
      if (checkbox && !card.hidden) {
        checkbox.checked = true;
      }
    });
    updateCount();
  });
  clearButton?.addEventListener("click", () => {
    getCards().forEach((card) => {
      const checkbox = card.querySelector('input[type="checkbox"]');
      if (checkbox && !card.hidden) {
        checkbox.checked = false;
      }
    });
    updateCount();
  });

  applySearch();
  updateCount();
  updateOrderLabels();
});

const escapeAttributeValue = (value) => String(value).replace(/\\/g, "\\\\").replace(/"/g, '\\"');

const updatePinForms = (catalogKey, isPinned) => {
  document.querySelectorAll(`[data-pin-form][data-catalog-key="${escapeAttributeValue(catalogKey)}"]`).forEach((form) => {
    const button = form.querySelector(".pin-button");
    const nextInput = form.querySelector("[data-pin-next]");
    const label = form.querySelector("[data-pin-label]");
    const card = form.closest("[data-catalog-tool]");

    form.dataset.pinned = isPinned ? "1" : "0";
    if (nextInput) {
      nextInput.value = isPinned ? "0" : "1";
    }
    if (button) {
      button.classList.toggle("is-active", isPinned);
      button.setAttribute("aria-pressed", isPinned ? "true" : "false");
      button.setAttribute("title", isPinned ? "取消置顶" : "置顶工具");
    }
    if (label) {
      label.textContent = isPinned ? "已置顶" : "置顶";
    }
    if (card) {
      card.classList.toggle("is-pinned", isPinned);
    }
  });
};

document.querySelectorAll("[data-pin-form]").forEach((form) => {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const formData = new FormData(form);
    const catalogKey = String(formData.get("catalog_key") || "");
    if (!catalogKey) {
      return;
    }

    try {
      const response = await fetch((globalThis.PortalMount?.request || (value => value))(form.action), {
        method: "POST",
        body: formData,
        headers: {
          "X-Requested-With": "fetch",
        },
      });
      const payload = await response.json();
      if (!response.ok || !payload.ok) {
        throw new Error(payload.error || "置顶操作失败");
      }
      updatePinForms(catalogKey, Boolean(payload.is_pinned ?? payload.is_favorite));
    } catch (error) {
      form.submit();
    }
  });
});

(() => {
  const portal = window.AlashowPortal || {};
  window.AlashowPortal = portal;

  const adminFilterRoots = (scope = document) => {
    const roots = [];
    if (scope?.matches?.("[data-admin-filter-root]")) {
      roots.push(scope);
    }
    roots.push(...Array.from(scope?.querySelectorAll?.("[data-admin-filter-root]") || []));
    return roots;
  };

  const bindAdminFilters = (scope = document) => {
    adminFilterRoots(scope).forEach((root) => {
      if (root.dataset.adminFilterReady === "true") {
        return;
      }
      root.dataset.adminFilterReady = "true";
      const filters = Array.from(root.querySelectorAll("[data-admin-filter]"));
      const pageShell = root.closest(".page-shell") || document;
      const resetButton = root.querySelector("[data-admin-filter-reset]");

      const applyFilters = () => {
        const values = Object.fromEntries(
          filters.map((filter) => [filter.dataset.adminFilter, filter.value])
        );

        Array.from(pageShell.querySelectorAll("[data-admin-row]")).forEach((row) => {
          const matchesTool = !values.tool || row.dataset.filterTool === values.tool;
          const matchesUser = !values.user || row.dataset.filterUser === values.user;
          const matchesDepartment = !values.department || row.dataset.filterDepartment === values.department;
          const matchesStatus = !values.status || row.dataset.filterStatus === values.status;
          row.hidden = !(matchesTool && matchesUser && matchesDepartment && matchesStatus);
        });
      };

      filters.forEach((filter) => filter.addEventListener("change", applyFilters));
      if (resetButton) {
        resetButton.addEventListener("click", () => {
          filters.forEach((filter) => {
            filter.value = "";
          });
          applyFilters();
        });
      }
      applyFilters();
    });
  };

  portal.bindAdminFilters = bindAdminFilters;
  bindAdminFilters();

  const adminUsageCollapseStoragePrefix = "alashow-admin-usage-collapse-v1";

  const adminUsageCollapsibleRoots = (scope = document) => {
    const roots = [];
    if (scope?.matches?.("[data-admin-usage-collapsible]")) {
      roots.push(scope);
    }
    roots.push(...Array.from(scope?.querySelectorAll?.("[data-admin-usage-collapsible]") || []));
    return roots;
  };

  const adminUsageCollapseStorageKey = (root) => {
    const preferenceScope = document.body?.dataset.adminUsagePreferenceScope || "anonymous";
    const panelKey = root.dataset.adminUsageCollapseKey || "panel";
    return `${adminUsageCollapseStoragePrefix}:${preferenceScope}:${panelKey}`;
  };

  const storedAdminUsageCollapsed = (root) => {
    try {
      return window.localStorage.getItem(adminUsageCollapseStorageKey(root)) === "collapsed";
    } catch (_error) {
      return false;
    }
  };

  const persistAdminUsageCollapsed = (root, collapsed) => {
    try {
      window.localStorage.setItem(
        adminUsageCollapseStorageKey(root),
        collapsed ? "collapsed" : "expanded"
      );
    } catch (_error) {
      // The panel still works when browser storage is unavailable.
    }
  };

  const applyAdminUsageCollapsed = (root, collapsed) => {
    const button = root.querySelector("[data-admin-usage-collapse-toggle]");
    const content = root.querySelector("[data-admin-usage-collapse-content]");
    if (!button || !content) {
      return;
    }
    const panelName = root.dataset.adminUsageCollapseName || "模块";
    const label = button.querySelector("[data-admin-usage-collapse-label]");
    root.classList.toggle("is-collapsed", collapsed);
    root.dataset.adminUsageCollapsed = String(collapsed);
    button.setAttribute("aria-expanded", String(!collapsed));
    button.setAttribute("aria-label", `${collapsed ? "展开" : "折叠"}${panelName}`);
    button.setAttribute("title", `${collapsed ? "展开" : "折叠"}${panelName}`);
    content.hidden = collapsed;
    content.setAttribute("aria-hidden", String(collapsed));
    if (label) {
      label.textContent = collapsed ? "展开" : "折叠";
    }
  };

  const bindAdminUsageCollapsibles = (scope = document) => {
    adminUsageCollapsibleRoots(scope).forEach((root) => {
      if (root.dataset.adminUsageCollapseReady === "true") {
        return;
      }
      root.dataset.adminUsageCollapseReady = "true";
      const button = root.querySelector("[data-admin-usage-collapse-toggle]");
      const content = root.querySelector("[data-admin-usage-collapse-content]");
      if (!button || !content) {
        return;
      }
      applyAdminUsageCollapsed(root, storedAdminUsageCollapsed(root));
      button.addEventListener("click", () => {
        const collapsed = !content.hidden;
        applyAdminUsageCollapsed(root, collapsed);
        persistAdminUsageCollapsed(root, collapsed);
      });
    });
  };

  portal.bindAdminUsageCollapsibles = bindAdminUsageCollapsibles;
  bindAdminUsageCollapsibles();

  window.addEventListener("storage", (event) => {
    if (!event.key?.startsWith(`${adminUsageCollapseStoragePrefix}:`)) {
      return;
    }
    adminUsageCollapsibleRoots().forEach((root) => {
      if (adminUsageCollapseStorageKey(root) === event.key) {
        applyAdminUsageCollapsed(root, event.newValue === "collapsed");
      }
    });
  });
})();

(() => {
  const ready = (callback) => {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", callback);
    } else {
      callback();
    }
  };

  const currentRelativeUrl = () => `${(globalThis.PortalMount?.pathname ?? window.location.pathname)}${window.location.search}${window.location.hash}`;

  const refreshDynamicAdminUi = () => {
    window.AlashowPortal?.bindAdminFilters?.(document);
    window.AlashowPortal?.bindAdminUsageCollapsibles?.(document);
    if (window.lucide && typeof window.lucide.createIcons === "function") {
      window.lucide.createIcons();
    }
  };

  const paginatedAdminPanels = (scope = document) => Array.from(scope.querySelectorAll(".admin-panel")).filter((panel) => panel.querySelector(".admin-pagination"));

  const panelIndexForLink = (link) => {
    const panel = link.closest(".admin-panel");
    if (!panel) {
      return null;
    }
    const index = paginatedAdminPanels(document).indexOf(panel);
    return index >= 0 ? index : null;
  };

  const scopedPaginationUrl = (link) => {
    const linkUrl = new (globalThis.PortalMount?.URL || URL)(link.getAttribute("href") || "", window.location.href);
    const pagination = link.closest(".admin-pagination");
    if (!pagination) {
      return linkUrl;
    }
    const pageUrls = Array.from(pagination.querySelectorAll("a[href]"), (anchor) => new (globalThis.PortalMount?.URL || URL)(anchor.getAttribute("href") || "", window.location.href));
    const paramNames = new Set();
    pageUrls.forEach((url) => {
      url.searchParams.forEach((value, name) => {
        paramNames.add(name);
      });
    });
    const scopedParamNames = Array.from(paramNames).filter((name) => {
      const values = new Set(pageUrls.map((url) => (url.searchParams.has(name) ? url.searchParams.get(name) : "")));
      return values.size > 1;
    });
    if (!scopedParamNames.length) {
      return linkUrl;
    }
    const targetUrl = new (globalThis.PortalMount?.URL || URL)(window.location.href);
    targetUrl.pathname = linkUrl.pathname;
    targetUrl.hash = linkUrl.hash;
    scopedParamNames.forEach((name) => {
      if (linkUrl.searchParams.has(name)) {
        targetUrl.searchParams.set(name, linkUrl.searchParams.get(name));
      } else {
        targetUrl.searchParams.delete(name);
      }
    });
    return targetUrl;
  };

  const replaceAdminConsoleCard = async (targetUrl, { replace = false, panelIndex = null } = {}) => {
    const currentCard = document.querySelector(".admin-console-card");
    if (!currentCard) {
      throw new Error("missing admin console card");
    }
    const currentPanels = paginatedAdminPanels(document);
    const currentPanel = Number.isInteger(panelIndex) ? currentPanels[panelIndex] : null;
    const currentTarget = currentPanel || currentCard;
    const preservedScroll = { left: window.scrollX, top: window.scrollY };
    currentTarget.setAttribute("aria-busy", "true");
    document.documentElement.dataset.adminPaginationLoading = "true";
    try {
      const response = await fetch((globalThis.PortalMount?.request || (value => value))(`${targetUrl.pathname}${targetUrl.search}${targetUrl.hash}`), {
        credentials: "same-origin",
        headers: {
          Accept: "text/html",
          "X-Requested-With": "fetch",
        },
      });
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }
      const html = await response.text();
      const nextDocument = new DOMParser().parseFromString(html, "text/html");
      const nextCard = nextDocument.querySelector(".admin-console-card");
      if (!nextCard) {
        throw new Error("missing next admin console card");
      }
      const nextPanels = paginatedAdminPanels(nextDocument);
      const nextPanel = Number.isInteger(panelIndex) ? nextPanels[panelIndex] : null;
      if (currentPanel && nextPanel) {
        currentPanel.replaceWith(document.importNode(nextPanel, true));
      } else {
        currentCard.replaceWith(document.importNode(nextCard, true));
      }
      document.title = nextDocument.title || document.title;
      const state = { adminPagination: true, panelIndex };
      if (replace) {
        window.history.replaceState(state, "", (globalThis.PortalMount?.url || (value => value))(`${targetUrl.pathname}${targetUrl.search}${targetUrl.hash}`));
      } else {
        window.history.pushState(state, "", (globalThis.PortalMount?.url || (value => value))(`${targetUrl.pathname}${targetUrl.search}${targetUrl.hash}`));
      }
      refreshDynamicAdminUi();
      window.requestAnimationFrame(() => window.scrollTo(preservedScroll.left, preservedScroll.top));
    } finally {
      document.documentElement.dataset.adminPaginationLoading = "false";
      document.querySelector(".admin-console-card")?.removeAttribute("aria-busy");
      paginatedAdminPanels(document).forEach((panel) => panel.removeAttribute("aria-busy"));
    }
  };

  ready(() => {
    if (!document.body.classList.contains("admin-console-page") || !document.querySelector(".admin-pagination")) {
      return;
    }
    if (!window.fetch || !window.DOMParser || !window.history?.pushState) {
      return;
    }

    const managedPathname = (globalThis.PortalMount?.pathname ?? window.location.pathname);
    if ("scrollRestoration" in window.history) {
      window.history.scrollRestoration = "manual";
    }
    window.history.replaceState({ adminPagination: true }, "", (globalThis.PortalMount?.url || (value => value))(currentRelativeUrl()));

    document.addEventListener("click", (event) => {
      if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) {
        return;
      }
      const link = event.target.closest(".admin-pagination a[href]");
      if (!link || !document.contains(link)) {
        return;
      }
      if (link.target && link.target !== "_self") {
        return;
      }
      if (link.hasAttribute("download")) {
        return;
      }
      const targetUrl = scopedPaginationUrl(link);
      if (targetUrl.origin !== window.location.origin || targetUrl.pathname !== managedPathname) {
        return;
      }
      event.preventDefault();
      if (`${targetUrl.pathname}${targetUrl.search}${targetUrl.hash}` === currentRelativeUrl()) {
        return;
      }
      replaceAdminConsoleCard(targetUrl, { panelIndex: panelIndexForLink(link) }).catch(() => {
        window.location.assign((globalThis.PortalMount?.url || (value => value))(targetUrl.href));
      });
    });

    window.addEventListener("popstate", (event) => {
      const targetUrl = new (globalThis.PortalMount?.URL || URL)(window.location.href);
      if (targetUrl.pathname !== managedPathname) {
        window.location.assign((globalThis.PortalMount?.url || (value => value))(targetUrl.href));
        return;
      }
      const panelIndex = Number.isInteger(event.state?.panelIndex) ? event.state.panelIndex : null;
      replaceAdminConsoleCard(targetUrl, { replace: true, panelIndex }).catch(() => {
        window.location.reload();
      });
    });
  });
})();

document.querySelectorAll("[data-inspection-filter-root]").forEach((root) => {
  const filters = Array.from(root.querySelectorAll("[data-inspection-filter]"));
  const searchInput = root.querySelector("[data-inspection-search]");
  const resultPanel = root.closest(".inspection-result-panel") || document;
  const rows = Array.from(resultPanel.querySelectorAll("[data-inspection-row]"));
  const table = resultPanel.querySelector(".inspection-change-table");
  const emptyState = resultPanel.querySelector("[data-inspection-filter-empty]");
  const visibleCount = root.querySelector("[data-inspection-visible-count]");
  const totalCount = root.querySelector("[data-inspection-total-count]");
  const resetButton = root.querySelector("[data-inspection-filter-reset]");
  const normalize = (value) => String(value || "").trim().toLowerCase();
  const splitMultiValue = (value) => normalize(value).split("、").map((item) => item.trim()).filter(Boolean);

  const rowValue = (row, key) => {
    const fieldMap = {
      action: row.dataset.filterAction,
      delivery: row.dataset.filterDelivery,
      category: row.dataset.filterCategory,
      diff: row.dataset.filterDiff,
      vendor: row.dataset.filterVendor,
      purchaser: row.dataset.filterPurchaser,
    };
    return normalize(fieldMap[key]);
  };

  filters.forEach((filter) => {
    Array.from(filter.options).forEach((option) => {
      if (!option.dataset.optionLabel) {
        option.dataset.optionLabel = String(option.textContent || "").replace(/（\d+）$/, "").trim();
      }
    });
  });

  const matchesFilterValue = (row, filterKey, selected) => {
    if (!selected) {
      return true;
    }
    const value = rowValue(row, filterKey);
    if (filterKey === "diff" || filterKey === "category") {
      return splitMultiValue(value).includes(selected);
    }
    return value === selected;
  };

  const currentTerms = () => normalize(searchInput?.value || "").split(/\s+/).filter(Boolean);

  const matchesSearchTerms = (row, terms) => {
    const searchable = normalize(row.dataset.filterSearch);
    return terms.every((term) => searchable.includes(term));
  };

  const matchesFilters = (row, terms, skippedFilter = null) => (
    matchesSearchTerms(row, terms)
    && filters.every((filter) => {
      if (filter === skippedFilter) {
        return true;
      }
      return matchesFilterValue(row, filter.dataset.inspectionFilter, normalize(filter.value));
    })
  );

  const updateOptionCounts = (terms) => {
    filters.forEach((filter) => {
      const filterKey = filter.dataset.inspectionFilter;
      Array.from(filter.options).forEach((option) => {
        const selected = normalize(option.value);
        const count = rows.filter((row) => (
          matchesFilters(row, terms, filter) && matchesFilterValue(row, filterKey, selected)
        )).length;
        const label = option.dataset.optionLabel || String(option.textContent || "").trim();
        option.textContent = `${label}（${count}）`;
        option.disabled = Boolean(selected) && count === 0 && option.value !== filter.value;
      });
    });
  };

  const applyFilters = () => {
    const terms = currentTerms();
    let count = 0;

    rows.forEach((row) => {
      const isVisible = matchesFilters(row, terms);
      row.hidden = !isVisible;
      if (isVisible) {
        count += 1;
      }
    });

    if (visibleCount) {
      visibleCount.textContent = String(count);
    }
    if (totalCount) {
      totalCount.textContent = String(rows.length);
    }
    if (emptyState) {
      emptyState.hidden = count > 0;
    }
    if (table) {
      table.hidden = count === 0;
    }
    updateOptionCounts(terms);
  };

  filters.forEach((filter) => filter.addEventListener("change", applyFilters));
  searchInput?.addEventListener("input", applyFilters);
  resetButton?.addEventListener("click", () => {
    filters.forEach((filter) => {
      filter.value = "";
    });
    if (searchInput) {
      searchInput.value = "";
    }
    applyFilters();
  });
  applyFilters();
});

document.querySelectorAll("[data-fill-prompt]").forEach((button) => {
  button.addEventListener("click", () => {
    const promptScope =
      button.closest(".portal-rail-card-ai, .portal-ai-panel, .assistant-chat-panel, form, section") || document;
    const input = promptScope.querySelector("[data-assistant-input]") || document.querySelector("[data-assistant-input]");
    if (!input) {
      return;
    }
    input.value = button.dataset.fillPrompt || "";
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  });
});

(() => {
  const links = Array.from(document.querySelectorAll("[data-directory-link]"));
  const sections = Array.from(document.querySelectorAll("[data-directory-section]"));

  if (!links.length || !sections.length || typeof IntersectionObserver === "undefined") {
    return;
  }

  const activate = (id) => {
    links.forEach((link) => {
      link.classList.toggle("is-active", link.dataset.directoryLink === id);
    });
  };

  const observer = new IntersectionObserver(
    (entries) => {
      const visible = entries
        .filter((entry) => entry.isIntersecting)
        .sort((a, b) => b.intersectionRatio - a.intersectionRatio);

      if (!visible.length) {
        return;
      }

      activate(visible[0].target.dataset.directorySection || "");
    },
    {
      rootMargin: "-15% 0px -55% 0px",
      threshold: [0.2, 0.4, 0.6],
    }
  );

  sections.forEach((section) => observer.observe(section));
})();

(() => {
  const root = document.querySelector("[data-label-splitter]");
  if (!root) {
    return;
  }

  const indexForm = root.querySelector("[data-label-split-index-form]");
  const exportForm = root.querySelector("[data-label-split-export-form]");
  const indexButton = root.querySelector("[data-index-button]");
  const jobIdInput = root.querySelector("[data-label-job-id]");
  const selectedNote = root.querySelector("[data-selected-note]");
  const exportButton = root.querySelector("[data-export-button]");
  const exportAllButton = root.querySelector("[data-export-all-button]");
  const exportModeInput = root.querySelector("[data-export-mode]");
  const summaryPanel = root.querySelector("[data-index-summary]");
  const statusText = root.querySelector("[data-index-status]");
  const statsContainer = root.querySelector("[data-label-stats]");
  const sourceSummary = root.querySelector("[data-label-source-summary]");
  const poSummary = root.querySelector("[data-label-po-summary]");
  const rowsContainer = root.querySelector("[data-keycode-rows]");
  const rowTemplate = root.querySelector("[data-keycode-row-template]");
  const addRowButton = root.querySelector("[data-add-keycode-row]");

  if (
    !indexForm ||
    !exportForm ||
    !indexButton ||
    !jobIdInput ||
    !selectedNote ||
    !exportButton ||
    !exportAllButton ||
    !exportModeInput ||
    !summaryPanel ||
    !statusText ||
    !statsContainer ||
    !sourceSummary ||
    !poSummary ||
    !rowsContainer ||
    !rowTemplate ||
    !addRowButton
  ) {
    return;
  }

  let keycodeEntries = [];
  let activeRow = null;

  const normalize = (value) => (value || "").toUpperCase().replace(/[^0-9A-Z]+/g, "");

  const buildStatChip = (text) => {
    const chip = document.createElement("span");
    chip.textContent = text;
    return chip;
  };

  const labelRangeText = (entry) => {
    if (entry.label_no_min == null || entry.label_no_max == null) {
      return "Label No 未识别";
    }
    if (entry.label_no_min === entry.label_no_max) {
      return `Label ${entry.label_no_min}`;
    }
    return `Label ${entry.label_no_min}-${entry.label_no_max}`;
  };

  const packSizeText = (entry) => {
    const packSizes = Array.isArray(entry.pack_sizes) ? entry.pack_sizes.filter(Boolean) : [];
    return packSizes.length ? packSizes.join(" / ") : "Pack Size 未识别";
  };

  const setStatus = (text, isError = false) => {
    statusText.textContent = text;
    statusText.classList.toggle("label-split-status-error", Boolean(isError));
  };

  const getRows = () => Array.from(rowsContainer.querySelectorAll("[data-keycode-row]"));

  const getRowInput = (row) => row?.querySelector("[data-keycode-query]");
  const getRowSuggestions = (row) => row?.querySelector("[data-row-suggestions]");

  const collectQueryEntries = () =>
    getRows()
      .map((row) => {
        const input = getRowInput(row);
        const raw = (input?.value || "").trim();
        return {
          row,
          input,
          raw,
          normalized: normalize(raw),
        };
      })
      .filter((item) => item.raw);

  const duplicateQueryMap = () => {
    const counts = new Map();
    collectQueryEntries().forEach((item) => {
      if (!item.normalized) {
        return;
      }
      counts.set(item.normalized, (counts.get(item.normalized) || 0) + 1);
    });
    return counts;
  };

  const duplicateEntries = () => {
    const counts = duplicateQueryMap();
    return collectQueryEntries().filter((item) => item.normalized && (counts.get(item.normalized) || 0) > 1);
  };

  const nonEmptyQueries = () => collectQueryEntries().map((item) => item.raw);

  const applyDuplicateState = () => {
    const duplicateSet = new Set(duplicateEntries().map((item) => item.normalized));
    getRows().forEach((row) => {
      const input = getRowInput(row);
      const normalized = normalize(input?.value || "");
      const isDuplicate = Boolean(normalized && duplicateSet.has(normalized));
      row.classList.toggle("has-duplicate", isDuplicate);
      if (input) {
        input.setAttribute("aria-invalid", isDuplicate ? "true" : "false");
      }
    });
    return duplicateSet;
  };

  const updateExportState = () => {
    const hasDuplicates = applyDuplicateState().size > 0;
    const ready = Boolean(jobIdInput.value) && keycodeEntries.length > 0;
    exportAllButton.disabled = !ready;
    exportButton.disabled = !ready || collectQueryEntries().length === 0 || hasDuplicates;
  };

  const setRowDisabled = (row, disabled) => {
    const input = getRowInput(row);
    const deleteButton = row.querySelector("[data-delete-keycode-row]");
    if (input) {
      input.disabled = disabled;
    }
    if (deleteButton) {
      deleteButton.disabled = disabled;
    }
  };

  const setRowsDisabled = (disabled) => {
    getRows().forEach((row) => {
      setRowDisabled(row, disabled);
    });
    addRowButton.disabled = disabled;
    exportAllButton.disabled = disabled;
  };

  const renderEmptyState = (container, text) => {
    if (!container) {
      return;
    }
    container.innerHTML = "";
    const empty = document.createElement("div");
    empty.className = "label-split-empty";
    empty.textContent = text;
    container.appendChild(empty);
  };

  const scoreEntry = (query, entry) => {
    const normalizedQuery = normalize(query);
    if (!normalizedQuery) {
      return 1;
    }

    const keycode = normalize(entry.keycode);
    const searchText = normalize(`${entry.keycode} ${entry.po} ${packSizeText(entry)}`);
    if (!keycode) {
      return 0;
    }
    if (keycode === normalizedQuery) {
      return 1000 + normalizedQuery.length;
    }
    if (keycode.startsWith(normalizedQuery)) {
      return 700 + normalizedQuery.length;
    }
    if (keycode.includes(normalizedQuery)) {
      return 500 + normalizedQuery.length;
    }
    if (searchText.includes(normalizedQuery)) {
      return 320 + normalizedQuery.length;
    }

    let matched = 0;
    for (const char of keycode) {
      if (char === normalizedQuery[matched]) {
        matched += 1;
      }
      if (matched === normalizedQuery.length) {
        return 120 + normalizedQuery.length;
      }
    }
    return 0;
  };

  const rankedEntries = (query) =>
    keycodeEntries
      .map((entry) => ({ entry, score: scoreEntry(query, entry) }))
      .filter((item) => item.score > 0)
      .sort((left, right) => {
        if (right.score !== left.score) {
          return right.score - left.score;
        }
        if ((left.entry.first_page || 0) !== (right.entry.first_page || 0)) {
          return (left.entry.first_page || 0) - (right.entry.first_page || 0);
        }
        return String(left.entry.keycode || "").localeCompare(String(right.entry.keycode || ""));
      })
      .map((item) => item.entry);

  const renderSuggestionsForRow = (row) => {
    const container = getRowSuggestions(row);
    const input = getRowInput(row);
    if (!container || !input) {
      return;
    }

    if (!keycodeEntries.length) {
      renderEmptyState(container, "读取标贴文件后，这里会显示当前行的款号推荐。");
      return;
    }

    const query = (input.value || "").trim();
    const isActive = row === activeRow;
    if (!query) {
      if (isActive) {
        renderEmptyState(container, "输入几个字符后，这一行下面会自动推荐最接近的款号。");
      } else {
        container.innerHTML = "";
      }
      return;
    }

    const items = rankedEntries(query);
    if (!items.length) {
      renderEmptyState(container, "这一行当前输入没有匹配到可用款号，请换一个 keycode / CPID 试试。");
      return;
    }

    container.innerHTML = "";
    const activeQuery = normalize(input.value || "");
    items.slice(0, 8).forEach((entry) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "label-split-option";
      if (activeQuery && activeQuery === normalize(entry.keycode)) {
        button.classList.add("is-active");
      }

      const titleRow = document.createElement("div");
      titleRow.className = "label-split-option-title";

      const title = document.createElement("strong");
      title.textContent = entry.keycode || "";
      titleRow.appendChild(title);

      const badge = document.createElement("span");
      badge.textContent = `${entry.page_count || 0} 页`;
      titleRow.appendChild(badge);
      button.appendChild(titleRow);

      const meta = document.createElement("div");
      meta.className = "label-split-option-meta";

      const po = document.createElement("span");
      po.textContent = `PO ${entry.po || ""}`;
      meta.appendChild(po);

      const pack = document.createElement("span");
      pack.textContent = packSizeText(entry);
      meta.appendChild(pack);

      const labelRange = document.createElement("span");
      labelRange.textContent = labelRangeText(entry);
      meta.appendChild(labelRange);
      button.appendChild(meta);

      button.addEventListener("click", () => {
        setActiveRow(row);
        setSelectedEntry(entry);
      });

      container.appendChild(button);
    });
  };

  const renderAllSuggestions = () => {
    getRows().forEach((row) => renderSuggestionsForRow(row));
  };

  const setActiveRow = (row, focus = false) => {
    activeRow = row;
    getRows().forEach((item) => item.classList.toggle("is-active", item === row));
    if (focus) {
      const input = getRowInput(row);
      if (input) {
        input.focus();
        input.setSelectionRange(input.value.length, input.value.length);
      }
    }
    renderAllSuggestions();
  };

  const addRow = (value = "") => {
    const fragment = rowTemplate.content.cloneNode(true);
    const row = fragment.querySelector("[data-keycode-row]");
    if (!row) {
      return null;
    }
    const input = getRowInput(row);
    if (input) {
      input.value = value;
    }
    rowsContainer.appendChild(fragment);
    const appendedRow = rowsContainer.lastElementChild;
    if (!appendedRow) {
      return null;
    }
    bindRow(appendedRow);
    setRowDisabled(appendedRow, addRowButton.disabled || !jobIdInput.value);
    updateExportState();
    renderAllSuggestions();
    return appendedRow;
  };

  const ensureAtLeastOneRow = () => {
    if (getRows().length) {
      return getRows()[0];
    }
    return addRow("");
  };

  const resetRows = () => {
    rowsContainer.innerHTML = "";
    const row = addRow("");
    if (row) {
      setActiveRow(row);
    }
  };

  const setSelectedEntry = (entry) => {
    const row = activeRow || ensureAtLeastOneRow();
    const input = getRowInput(row);
    if (!input) {
      return;
    }
    input.value = entry.keycode || "";
    const duplicateSet = applyDuplicateState();
    selectedNote.textContent =
      duplicateSet.size > 0
        ? "当前有重复款号，请删除或修改重复项后再导出。"
        : `已将款号 ${entry.keycode} 填入当前行，共 ${entry.page_count} 页。`;
    updateExportState();
    renderAllSuggestions();
  };

  const updateSummary = (payload) => {
    const sourceFiles = Array.isArray(payload.source_files) ? payload.source_files : [];
    const skippedFiles = Array.isArray(payload.skipped_files) ? payload.skipped_files : [];
    const poNumbers = Array.isArray(payload.po_numbers) ? payload.po_numbers : [];
    const keycodeCount = Array.isArray(payload.keycodes) ? payload.keycodes.length : 0;
    const unmatchedPages = Number(payload.unmatched_pages || 0);

    statsContainer.innerHTML = "";
    statsContainer.appendChild(buildStatChip(`${payload.total_pages || 0} 页`));
    statsContainer.appendChild(buildStatChip(`${keycodeCount} 个款号`));
    statsContainer.appendChild(buildStatChip(`${payload.matched_pages || 0} 页已识别`));
    if (unmatchedPages) {
      statsContainer.appendChild(buildStatChip(`${unmatchedPages} 页未识别`));
    }
    if (skippedFiles.length) {
      statsContainer.appendChild(buildStatChip(`跳过 ${skippedFiles.length} 个损坏 PDF`));
    }

    sourceSummary.textContent = `本次已读取 ${sourceFiles.length} 个 PDF，默认结果名会沿用“${payload.upload_name || "标贴"}”。`;
    if (skippedFiles.length) {
      const skippedNames = skippedFiles.slice(0, 3).map((item) => item.name).filter(Boolean);
      const suffix = skippedFiles.length > 3 ? " 等" : "";
      sourceSummary.textContent += ` 已自动跳过 ${skippedFiles.length} 个无法读取的 PDF：${skippedNames.join("、")}${suffix}。`;
    }
    poSummary.textContent = poNumbers.length
      ? `识别到的 PO：${poNumbers.join("、")}。现在每一行下面都会按你输入的内容给出模糊推荐。`
      : "这批文件里还没有识别到明确的 PO 信息。";
  };

  const bindRow = (row) => {
    const input = getRowInput(row);
    const deleteButton = row.querySelector("[data-delete-keycode-row]");
    if (!input) {
      return;
    }

    const activate = () => {
      setActiveRow(row);
      const duplicateSet = applyDuplicateState();
      const normalizedValue = normalize(input.value || "");
      if (!jobIdInput.value) {
        selectedNote.textContent = "请先完成第一步，读取标贴文件。";
      } else if (normalizedValue && duplicateSet.has(normalizedValue)) {
        selectedNote.textContent = "这个款号已经填过一次了，不能重复。";
      } else if ((input.value || "").trim()) {
        selectedNote.textContent = "这一行下面会继续按当前输入做模糊推荐，你也可以直接点卡片回填。";
      } else {
        selectedNote.textContent = "请输入一个 keycode / CPID，这一行下面会自动推荐最接近的款号。";
      }
    };

    input.addEventListener("focus", activate);
    input.addEventListener("click", activate);
    input.addEventListener("input", () => {
      activate();
      updateExportState();
      renderAllSuggestions();
    });

    if (deleteButton) {
      deleteButton.addEventListener("click", () => {
        const rows = getRows();
        if (rows.length === 1) {
          input.value = "";
          setActiveRow(row, true);
          selectedNote.textContent = "请至少保留一行，继续输入 keycode / CPID。";
          updateExportState();
          renderAllSuggestions();
          return;
        }
        const nextRow = row.nextElementSibling || row.previousElementSibling || null;
        row.remove();
        updateExportState();
        setActiveRow(nextRow || ensureAtLeastOneRow(), true);
      });
    }
  };

  const resetExportUi = () => {
    exportButton.disabled = false;
    exportAllButton.disabled = false;
    exportButton.textContent = "导出标贴结果";
    exportAllButton.innerHTML = '<i class="button-icon" data-lucide="package-2"></i><span>一键拆分全部款号</span>';
    if (window.lucide && typeof window.lucide.createIcons === "function") {
      window.lucide.createIcons();
    }
  };

  const extractDownloadName = (contentDisposition) => {
    if (!contentDisposition) {
      return "label-result.bin";
    }
    const utfMatch = contentDisposition.match(/filename\\*=UTF-8''([^;]+)/i);
    if (utfMatch && utfMatch[1]) {
      try {
        return decodeURIComponent(utfMatch[1]);
      } catch (error) {
        return utfMatch[1];
      }
    }
    const plainMatch = contentDisposition.match(/filename=\"?([^\";]+)\"?/i);
    if (plainMatch && plainMatch[1]) {
      return plainMatch[1];
    }
    return "label-result.bin";
  };

  const triggerBlobDownload = async (response) => {
    const blob = await response.blob();
    const downloadUrl = window.URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = (globalThis.PortalMount?.url || (value => value))(downloadUrl);
    anchor.download = extractDownloadName(response.headers.get("Content-Disposition"));
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    window.URL.revokeObjectURL(downloadUrl);
  };

  const showUnmatchedWarning = (headerValue) => {
    if (!headerValue) {
      return;
    }
    try {
      const items = JSON.parse(headerValue);
      if (!Array.isArray(items) || !items.length) {
        return;
      }
      const previewLines = items.slice(0, 12).map((item) => `${item.po || ""} / ${item.keycode || ""}（${item.page_count || 0}页）`);
      const suffix = items.length > 12 ? `\\n其余 ${items.length - 12} 项请继续看下载文件名。` : "";
      window.alert(`以下款号没有匹配到中文品名，下载文件名会使用“未匹配品名”：\\n\\n${previewLines.join("\\n")}${suffix}`);
    } catch (error) {
      window.alert("有部分款号没有匹配到中文品名，下载文件名会使用“未匹配品名”。");
    }
  };

  addRowButton.addEventListener("click", () => {
    const row = addRow("");
    if (row) {
      setActiveRow(row, true);
      selectedNote.textContent = "新的一行已经加好，这一行下面会直接开始给你做模糊推荐。";
    }
  });

  exportButton.addEventListener("click", () => {
    exportModeInput.value = "selected";
  });

  exportAllButton.addEventListener("click", () => {
    exportModeInput.value = "all";
  });

  indexForm.addEventListener("submit", async (event) => {
    event.preventDefault();

    const formData = new FormData(indexForm);
    const selectedFiles = formData.getAll("files").filter((item) => item && item.name);
    if (!selectedFiles.length) {
      setStatus("请先选择客户标贴 PDF。", true);
      return;
    }

    indexButton.disabled = true;
    indexButton.textContent = "正在读取...";
    jobIdInput.value = "";
    keycodeEntries = [];
    summaryPanel.hidden = true;
    resetRows();
    setRowsDisabled(true);
    selectedNote.textContent = "正在读取 PDF，请稍等...";
    setStatus("正在读取 PDF 里的 keycode，请稍等...", false);

    try {
      const response = await fetch((globalThis.PortalMount?.request || (value => value))(indexForm.action), {
        method: "POST",
        body: formData,
      });
      const payload = await response.json();
      if (!response.ok || !payload.ok) {
        throw new Error(payload.error || "标贴读取失败。");
      }

      keycodeEntries = Array.isArray(payload.keycodes) ? payload.keycodes : [];
      jobIdInput.value = payload.job_id || "";
      setRowsDisabled(false);
      summaryPanel.hidden = false;
      updateSummary(payload);
      setStatus(`已识别 ${keycodeEntries.length} 个款号，现在可以按行输入 keycode / CPID 进行筛选。`, false);

      if (keycodeEntries.length === 1) {
        setSelectedEntry(keycodeEntries[0]);
      } else {
        selectedNote.textContent = "请输入一个 keycode / CPID，这一行下面会自动给出模糊推荐。";
        setActiveRow(ensureAtLeastOneRow(), true);
      }
      updateExportState();
      renderAllSuggestions();
    } catch (error) {
      keycodeEntries = [];
      setRowsDisabled(true);
      summaryPanel.hidden = true;
      selectedNote.textContent = "请先完成第一步，读取标贴文件。";
      setStatus(error instanceof Error ? error.message : "标贴读取失败。", true);
      renderAllSuggestions();
      updateExportState();
    } finally {
      indexButton.disabled = false;
      indexButton.textContent = "读取标贴文件";
    }
  });

  exportForm.addEventListener("submit", async (event) => {
    const exportMode = exportModeInput.value === "all" ? "all" : "selected";

    if (!jobIdInput.value) {
      event.preventDefault();
      selectedNote.textContent = "请先完成第一步，读取标贴文件。";
      return;
    }

    if (exportMode === "all") {
      if (!keycodeEntries.length) {
        event.preventDefault();
        selectedNote.textContent = "当前还没有可导出的款号，请先完成第一步读取。";
        return;
      }

      exportButton.disabled = true;
      exportAllButton.disabled = true;
      exportAllButton.innerHTML = '<i class="button-icon" data-lucide="package-2"></i><span>正在打包全部结果...</span>';
      if (window.lucide && typeof window.lucide.createIcons === "function") {
        window.lucide.createIcons();
      }
      selectedNote.textContent = `正在一键拆分全部 ${keycodeEntries.length} 个款号的标贴结果，请稍等...`;
      window.setTimeout(() => {
        exportButton.disabled = false;
        exportAllButton.disabled = false;
        exportAllButton.innerHTML = '<i class="button-icon" data-lucide="package-2"></i><span>一键拆分全部款号</span>';
        if (window.lucide && typeof window.lucide.createIcons === "function") {
          window.lucide.createIcons();
        }
      }, 4000);
      return;
    }

    const queries = nonEmptyQueries();
    if (!queries.length) {
      event.preventDefault();
      selectedNote.textContent = "请至少填写 1 个 keycode / CPID，再导出结果。";
      setActiveRow(ensureAtLeastOneRow(), true);
      renderAllSuggestions();
      return;
    }

    const duplicates = duplicateEntries();
    if (duplicates.length) {
      event.preventDefault();
      const firstDuplicate = duplicates[0];
      selectedNote.textContent = "款号里有重复项，请删除或修改重复项后再导出。";
      setActiveRow(firstDuplicate.row, true);
      renderAllSuggestions();
      return;
    }

    event.preventDefault();
    exportButton.disabled = true;
    exportAllButton.disabled = true;
    exportButton.textContent = queries.length > 1 ? "正在打包结果..." : "正在生成 PDF...";
    selectedNote.textContent =
      queries.length > 1
        ? `正在导出 ${queries.length} 个款号的标贴结果，请稍等...`
        : `正在导出 ${queries[0]} 的标贴 PDF，请稍等...`;

    try {
      const formData = new FormData(exportForm);
      const response = await fetch((globalThis.PortalMount?.request || (value => value))(exportForm.action), {
        method: "POST",
        body: formData,
        headers: {
          "X-Portal-Async": "1",
        },
      });

      const contentType = (response.headers.get("Content-Type") || "").toLowerCase();
      if (!response.ok) {
        if (contentType.includes("application/json")) {
          const payload = await response.json();
          throw new Error(payload.error || "标贴拆分失败。");
        }
        throw new Error("标贴拆分失败，请刷新后重试。");
      }

      if (contentType.includes("application/json")) {
        const payload = await response.json();
        throw new Error(payload.error || "标贴拆分失败。");
      }

      showUnmatchedWarning(response.headers.get("X-Label-Split-Unmatched"));
      await triggerBlobDownload(response);
      selectedNote.textContent =
        exportMode === "all"
          ? "已开始下载全部款号的拆分结果。"
          : `已开始下载 ${queries.length} 个款号的标贴结果。`;
    } catch (error) {
      selectedNote.textContent = error instanceof Error ? error.message : "标贴拆分失败。";
    } finally {
      resetExportUi();
    }
  });

  ensureAtLeastOneRow();
  setRowsDisabled(true);
  renderAllSuggestions();
})();

(() => {
  const root = document.querySelector("[data-translation-agent]");
  if (!root) {
    return;
  }

  const form = root.querySelector("[data-translation-agent-form]");
  const submitButton = root.querySelector("[data-translation-submit]");
  const progressCard = root.querySelector("[data-translation-progress]");
  const progressFill = root.querySelector("[data-progress-fill]");
  const progressPercent = root.querySelector("[data-progress-percent]");
  const progressTitle = root.querySelector("[data-progress-title]");
  const progressText = root.querySelector("[data-progress-text]");
  const downloadLink = root.querySelector("[data-translation-download]");
  const cancelButton = root.querySelector("[data-translation-cancel]");

  if (
    !form ||
    !submitButton ||
    !progressCard ||
    !progressFill ||
    !progressPercent ||
    !progressTitle ||
    !progressText ||
    !downloadLink ||
    !cancelButton
  ) {
    return;
  }

  const defaultButtonLabel = submitButton.textContent || "开始专业翻译";
  const pollIntervalMs = 2000;
  const maxNetworkRetries = 6;
  let pollTimer = 0;
  let lastDownloadUrl = "";
  let currentStatusUrl = "";
  let currentCancelUrl = "";
  let networkRetryCount = 0;

  const stopPolling = () => {
    if (!pollTimer) {
      return;
    }
    window.clearTimeout(pollTimer);
    pollTimer = 0;
  };

  const setBusy = (busy, label = "") => {
    submitButton.disabled = busy;
    submitButton.textContent = label || defaultButtonLabel;
  };

  const setCancelAvailable = (available) => {
    cancelButton.hidden = !available;
    cancelButton.disabled = !available;
    cancelButton.textContent = "取消任务";
  };

  const setProgressState = ({ progress = 0, title = "", text = "", isError = false, downloadUrl = "" }) => {
    const safeProgress = Math.max(0, Math.min(Math.round(Number(progress) || 0), 100));
    progressCard.hidden = false;
    progressCard.classList.toggle("is-error", Boolean(isError));
    progressFill.style.width = `${safeProgress}%`;
    progressPercent.textContent = `${safeProgress}%`;
    progressTitle.textContent = title || (isError ? "处理异常" : "正在处理中");
    progressText.textContent = text || "任务提交后，这里会显示当前处理阶段。";

    if (downloadUrl) {
      lastDownloadUrl = downloadUrl;
      downloadLink.href = (globalThis.PortalMount?.url || (value => value))(downloadUrl);
      downloadLink.hidden = false;
      return;
    }

    if (!lastDownloadUrl) {
      downloadLink.hidden = true;
      downloadLink.removeAttribute("href");
    }
  };

  const triggerDownload = (url) => {
    if (!url) {
      return;
    }
    const anchor = document.createElement("a");
    anchor.href = (globalThis.PortalMount?.url || (value => value))(url);
    anchor.style.display = "none";
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  };

  const pollStatus = async (statusUrl, fallbackDownloadUrl) => {
    try {
      const response = await fetch((globalThis.PortalMount?.request || (value => value))(statusUrl), {
        method: "GET",
        cache: "no-store",
      });
      const payload = await response.json();
      if (!response.ok || !payload.ok) {
        throw new Error(payload.error || "进度读取失败。");
      }
      networkRetryCount = 0;

      const stepText = payload.step_text || "正在处理中...";
      const progress = Number(payload.progress || 0);
      const finalDownloadUrl = payload.download_url || fallbackDownloadUrl || "";

      if (payload.status === "completed") {
        stopPolling();
        setBusy(false);
        setCancelAvailable(false);
        setProgressState({
          progress: progress || 100,
          title: "翻译完成",
          text: stepText,
          downloadUrl: finalDownloadUrl,
        });
        triggerDownload(finalDownloadUrl);
        return;
      }

      if (payload.status === "failed") {
        stopPolling();
        setBusy(false);
        setCancelAvailable(false);
        setProgressState({
          progress: progress || 100,
          title: "翻译失败",
          text: payload.error || stepText || "当前任务执行失败，请稍后重试。",
          isError: true,
        });
        return;
      }

      if (payload.status === "cancelled") {
        stopPolling();
        setBusy(false);
        setCancelAvailable(false);
        lastDownloadUrl = "";
        downloadLink.hidden = true;
        downloadLink.removeAttribute("href");
        setProgressState({
          progress: progress || 100,
          title: "翻译已取消",
          text: stepText || "任务已取消，可以重新提交。",
        });
        return;
      }

      setProgressState({
        progress,
        title: "正在翻译",
        text: stepText,
      });
      pollTimer = window.setTimeout(() => {
        pollStatus(statusUrl, finalDownloadUrl);
      }, pollIntervalMs);
    } catch (error) {
      if (networkRetryCount < maxNetworkRetries) {
        networkRetryCount += 1;
        const currentProgress = Number.parseInt(progressPercent.textContent || "0", 10) || 0;
        setProgressState({
          progress: currentProgress,
          title: "连接波动，正在重试",
          text:
            `进度读取暂时中断，系统正在自动重试（${networkRetryCount}/${maxNetworkRetries}）...` +
            (error instanceof Error && error.message ? ` ${error.message}` : ""),
        });
        pollTimer = window.setTimeout(() => {
          pollStatus(statusUrl, fallbackDownloadUrl || lastDownloadUrl);
        }, Math.min(2500 * networkRetryCount, 10000));
        return;
      }

      stopPolling();
      setBusy(false);
      setCancelAvailable(false);
      setProgressState({
        progress: Number.parseInt(progressPercent.textContent || "0", 10) || 0,
        title: "状态读取失败",
        text: error instanceof Error ? error.message : "当前无法读取任务进度。",
        isError: true,
      });
    }
  };

  cancelButton.addEventListener("click", async () => {
    if (!currentCancelUrl || cancelButton.disabled) {
      return;
    }
    cancelButton.disabled = true;
    cancelButton.textContent = "正在取消...";
    try {
      const response = await fetch((globalThis.PortalMount?.request || (value => value))(currentCancelUrl), { method: "POST", cache: "no-store" });
      const payload = await response.json();
      if (!response.ok || !payload.ok) {
        throw new Error(payload.error || "取消任务失败。");
      }
      setProgressState({
        progress: Number.parseInt(progressPercent.textContent || "0", 10) || 0,
        title: payload.status === "cancelled" ? "翻译已取消" : "正在取消翻译",
        text: payload.step_text || "取消请求已保存，正在等待当前处理步骤安全停止...",
      });
      if (payload.status === "cancelled") {
        stopPolling();
        setBusy(false);
        setCancelAvailable(false);
        return;
      }
      cancelButton.textContent = "取消中...";
      if (currentStatusUrl && !pollTimer) {
        pollStatus(currentStatusUrl, "");
      }
    } catch (error) {
      cancelButton.disabled = false;
      cancelButton.textContent = "重试取消";
      setProgressState({
        progress: Number.parseInt(progressPercent.textContent || "0", 10) || 0,
        title: "取消请求失败",
        text: error instanceof Error ? error.message : "当前无法取消任务。",
        isError: true,
      });
    }
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    stopPolling();
    lastDownloadUrl = "";
    currentStatusUrl = "";
    currentCancelUrl = "";
    networkRetryCount = 0;
    setCancelAvailable(false);
    downloadLink.hidden = true;
    downloadLink.removeAttribute("href");

    const formData = new FormData(form);
    const sourceFile = formData.get("source_file");
    if (!sourceFile || !sourceFile.name) {
      setProgressState({
        progress: 0,
        title: "请先选文件",
        text: "请先选择要翻译的英文 PDF，再开始处理。",
        isError: true,
      });
      return;
    }

    setBusy(true, "正在提交...");
    setProgressState({
      progress: 2,
      title: "正在创建任务",
      text: "文件已上传，马上开始进入翻译流程...",
    });

    try {
      const response = await fetch((globalThis.PortalMount?.request || (value => value))(form.dataset.startRoute || form.action), {
        method: "POST",
        body: formData,
      });
      const payload = await response.json();
      if (!response.ok || !payload.ok) {
        throw new Error(payload.error || "任务创建失败。");
      }

      setBusy(true, "正在翻译...");
      currentStatusUrl = payload.status_url || "";
      currentCancelUrl = payload.cancel_url || "";
      setCancelAvailable(Boolean(currentCancelUrl));
      setProgressState({
        progress: 4,
        title: "任务已开始",
        text: "系统已经开始处理文件，下面会持续更新当前进度。",
      });
      pollStatus(currentStatusUrl, payload.download_url || "");
    } catch (error) {
      stopPolling();
      setBusy(false);
      setCancelAvailable(false);
      setProgressState({
        progress: 0,
        title: "提交失败",
        text: error instanceof Error ? error.message : "当前无法提交翻译任务。",
        isError: true,
      });
    }
  });
})();

(() => {
  const root = document.querySelector("[data-checklist-spec-agent]");
  if (!root) {
    return;
  }

  const form = root.querySelector("[data-checklist-spec-form]");
  const submitButton = root.querySelector("[data-checklist-spec-submit]");
  const progressCard = root.querySelector("[data-checklist-spec-progress]");
  const progressFill = root.querySelector("[data-progress-fill]");
  const progressPercent = root.querySelector("[data-progress-percent]");
  const progressTitle = root.querySelector("[data-progress-title]");
  const progressText = root.querySelector("[data-progress-text]");
  const downloadLink = root.querySelector("[data-checklist-spec-download]");
  const cancelButton = root.querySelector("[data-checklist-spec-cancel]");

  if (
    !form ||
    !submitButton ||
    !progressCard ||
    !progressFill ||
    !progressPercent ||
    !progressTitle ||
    !progressText ||
    !downloadLink ||
    !cancelButton
  ) {
    return;
  }

  const defaultButtonLabel = submitButton.textContent || "生成 Checklist / 规格书";
  const pollIntervalMs = 2000;
  const maxNetworkRetries = 6;
  let pollTimer = 0;
  let lastDownloadUrl = "";
  let currentStatusUrl = "";
  let currentCancelUrl = "";
  let networkRetryCount = 0;

  const stopPolling = () => {
    if (!pollTimer) {
      return;
    }
    window.clearTimeout(pollTimer);
    pollTimer = 0;
  };

  const setBusy = (busy, label = "") => {
    submitButton.disabled = busy;
    submitButton.textContent = label || defaultButtonLabel;
  };

  const setCancelAvailable = (available) => {
    cancelButton.hidden = !available;
    cancelButton.disabled = !available;
    cancelButton.textContent = "取消任务";
  };

  const setProgressState = ({ progress = 0, title = "", text = "", isError = false, downloadUrl = "" }) => {
    const safeProgress = Math.max(0, Math.min(Math.round(Number(progress) || 0), 100));
    progressCard.hidden = false;
    progressCard.classList.toggle("is-error", Boolean(isError));
    progressFill.style.width = `${safeProgress}%`;
    progressPercent.textContent = `${safeProgress}%`;
    progressTitle.textContent = title || (isError ? "处理异常" : "正在生成");
    progressText.textContent = text || "任务提交后，这里会显示当前处理阶段。";

    if (downloadUrl) {
      lastDownloadUrl = downloadUrl;
      downloadLink.href = (globalThis.PortalMount?.url || (value => value))(downloadUrl);
      downloadLink.hidden = false;
      return;
    }

    if (!lastDownloadUrl) {
      downloadLink.hidden = true;
      downloadLink.removeAttribute("href");
    }
  };

  const triggerDownload = (url) => {
    if (!url) {
      return;
    }
    const anchor = document.createElement("a");
    anchor.href = (globalThis.PortalMount?.url || (value => value))(url);
    anchor.style.display = "none";
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  };

  const pollStatus = async (statusUrl, fallbackDownloadUrl) => {
    try {
      const response = await fetch((globalThis.PortalMount?.request || (value => value))(statusUrl), {
        method: "GET",
        cache: "no-store",
      });
      const payload = await response.json();
      if (!response.ok || !payload.ok) {
        throw new Error(payload.error || "进度读取失败。");
      }
      networkRetryCount = 0;

      const stepText = payload.step_text || "正在处理中...";
      const progress = Number(payload.progress || 0);
      const finalDownloadUrl = payload.download_url || fallbackDownloadUrl || "";

      if (payload.status === "completed") {
        stopPolling();
        setBusy(false);
        setCancelAvailable(false);
        setProgressState({
          progress: progress || 100,
          title: "文件生成完成",
          text: stepText,
          downloadUrl: finalDownloadUrl,
        });
        triggerDownload(finalDownloadUrl);
        return;
      }

      if (payload.status === "failed") {
        stopPolling();
        setBusy(false);
        setCancelAvailable(false);
        setProgressState({
          progress: progress || 100,
          title: "生成失败",
          text: payload.error || stepText || "当前任务执行失败，请检查资料后重试。",
          isError: true,
        });
        return;
      }

      if (payload.status === "cancelled") {
        stopPolling();
        setBusy(false);
        setCancelAvailable(false);
        lastDownloadUrl = "";
        downloadLink.hidden = true;
        downloadLink.removeAttribute("href");
        setProgressState({
          progress: progress || 100,
          title: "生成任务已取消",
          text: stepText || "任务已取消，可以重新提交。",
        });
        return;
      }

      setProgressState({
        progress,
        title: "AI 正在生成文件",
        text: stepText,
      });
      pollTimer = window.setTimeout(() => {
        pollStatus(statusUrl, finalDownloadUrl);
      }, pollIntervalMs);
    } catch (error) {
      if (networkRetryCount < maxNetworkRetries) {
        networkRetryCount += 1;
        const currentProgress = Number.parseInt(progressPercent.textContent || "0", 10) || 0;
        setProgressState({
          progress: currentProgress,
          title: "连接波动，正在重试",
          text:
            `进度读取暂时中断，系统正在自动重试（${networkRetryCount}/${maxNetworkRetries}）...` +
            (error instanceof Error && error.message ? ` ${error.message}` : ""),
        });
        pollTimer = window.setTimeout(() => {
          pollStatus(statusUrl, fallbackDownloadUrl || lastDownloadUrl);
        }, Math.min(2500 * networkRetryCount, 10000));
        return;
      }

      stopPolling();
      setBusy(false);
      setCancelAvailable(false);
      setProgressState({
        progress: Number.parseInt(progressPercent.textContent || "0", 10) || 0,
        title: "状态读取失败",
        text: error instanceof Error ? error.message : "当前无法读取任务进度。",
        isError: true,
      });
    }
  };

  cancelButton.addEventListener("click", async () => {
    if (!currentCancelUrl || cancelButton.disabled) {
      return;
    }
    cancelButton.disabled = true;
    cancelButton.textContent = "正在取消...";
    try {
      const response = await fetch((globalThis.PortalMount?.request || (value => value))(currentCancelUrl), { method: "POST", cache: "no-store" });
      const payload = await response.json();
      if (!response.ok || !payload.ok) {
        throw new Error(payload.error || "取消任务失败。");
      }
      setProgressState({
        progress: Number.parseInt(progressPercent.textContent || "0", 10) || 0,
        title: payload.status === "cancelled" ? "生成任务已取消" : "正在取消生成任务",
        text: payload.step_text || "取消请求已保存，正在等待当前处理步骤安全停止...",
      });
      if (payload.status === "cancelled") {
        stopPolling();
        setBusy(false);
        setCancelAvailable(false);
        return;
      }
      cancelButton.textContent = "取消中...";
      if (currentStatusUrl && !pollTimer) {
        pollStatus(currentStatusUrl, "");
      }
    } catch (error) {
      cancelButton.disabled = false;
      cancelButton.textContent = "重试取消";
      setProgressState({
        progress: Number.parseInt(progressPercent.textContent || "0", 10) || 0,
        title: "取消请求失败",
        text: error instanceof Error ? error.message : "当前无法取消任务。",
        isError: true,
      });
    }
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    stopPolling();
    lastDownloadUrl = "";
    currentStatusUrl = "";
    currentCancelUrl = "";
    networkRetryCount = 0;
    setCancelAvailable(false);
    downloadLink.hidden = true;
    downloadLink.removeAttribute("href");

    const formData = new FormData(form);
    const productInfo = String(formData.get("product_info") || "").trim();
    const sourceFiles = formData.getAll("source_files").filter((file) => file && file.name);
    if (!productInfo && !sourceFiles.length) {
      setProgressState({
        progress: 0,
        title: "请先补资料",
        text: "请先填写产品资料，或上传可读取的参考文件。",
        isError: true,
      });
      return;
    }

    setBusy(true, "正在提交...");
    setProgressState({
      progress: 2,
      title: "正在创建任务",
      text: "资料已上传，马上读取模板学习库并让 AI 模型整理字段...",
    });

    try {
      const response = await fetch((globalThis.PortalMount?.request || (value => value))(form.dataset.startRoute || form.action), {
        method: "POST",
        body: formData,
      });
      const payload = await response.json();
      if (!response.ok || !payload.ok) {
        throw new Error(payload.error || "任务创建失败。");
      }

      setBusy(true, "AI 正在生成...");
      currentStatusUrl = payload.status_url || "";
      currentCancelUrl = payload.cancel_url || "";
      setCancelAvailable(Boolean(currentCancelUrl));
      setProgressState({
        progress: 4,
        title: "任务已开始",
        text: "系统会持续更新：整理资料、读取学习库、调用 AI 模型、套模板、打包文件。",
      });
      pollStatus(currentStatusUrl, payload.download_url || "");
    } catch (error) {
      stopPolling();
      setBusy(false);
      setCancelAvailable(false);
      setProgressState({
        progress: 0,
        title: "提交失败",
        text: error instanceof Error ? error.message : "当前无法提交生成任务。",
        isError: true,
      });
    }
  });
})();

(() => {
  const body = document.querySelector("[data-supplier-map-body]");
  const addButton = document.querySelector("[data-add-supplier-row]");
  const template = document.querySelector("[data-supplier-row-template]");

  if (!body || !addButton || !template) {
    return;
  }

  const bookingCode = body.dataset.bookingCode || "MMDD";
  const form = body.closest("form") || document.querySelector("[data-supplier-map-form]");
  const conflictAlert = document.querySelector("[data-supplier-conflict-alert]");

  const renderConflictAlert = (conflicts) => {
    if (!conflictAlert) {
      return;
    }

    conflictAlert.replaceChildren();
    conflictAlert.hidden = conflicts.length === 0;
    conflicts.forEach((conflict) => {
      const message = document.createElement("p");
      message.textContent = `供应商简称“${conflict.short}”已被多个供应商使用：${conflict.names.join("、")}。这个简称不可用，请改成唯一简称后再保存。`;
      conflictAlert.appendChild(message);
    });
  };

  const updateShortConflicts = () => {
    const shortGroups = new Map();
    body.querySelectorAll("[data-supplier-short-input]").forEach((input) => {
      input.classList.remove("table-input-error");
      input.removeAttribute("aria-invalid");
    });

    body.querySelectorAll("tr").forEach((row) => {
      const nameInput = row.querySelector("[data-supplier-name-input]");
      const shortInput = row.querySelector("[data-supplier-short-input]");
      const supplierName = ((nameInput && nameInput.value) || "").trim();
      const supplierShort = ((shortInput && shortInput.value) || "").trim().toUpperCase();
      if (!supplierName || !supplierShort || !shortInput) {
        return;
      }

      if (!shortGroups.has(supplierShort)) {
        shortGroups.set(supplierShort, {
          names: new Set(),
          inputs: [],
        });
      }
      const group = shortGroups.get(supplierShort);
      group.names.add(supplierName);
      group.inputs.push(shortInput);
    });

    const conflicts = [];
    shortGroups.forEach((group, supplierShort) => {
      if (group.names.size <= 1) {
        return;
      }
      group.inputs.forEach((input) => {
        input.classList.add("table-input-error");
        input.setAttribute("aria-invalid", "true");
      });
      conflicts.push({
        short: supplierShort,
        names: Array.from(group.names).sort((left, right) => left.localeCompare(right, "zh-Hans-CN")),
      });
    });

    conflicts.sort((left, right) => left.short.localeCompare(right.short, "zh-Hans-CN"));
    renderConflictAlert(conflicts);
    return conflicts;
  };

  const updatePreviewForRow = (row) => {
    const shortInput = row.querySelector("[data-supplier-short-input]");
    const previewChip = row.querySelector("[data-preview-chip]");

    if (!shortInput || !previewChip) {
      return;
    }

    const supplierShort = (shortInput.value || "").trim();
    if (!supplierShort) {
      previewChip.textContent = "等待填写简称";
      previewChip.classList.add("preview-chip-empty");
      return;
    }

    previewChip.textContent = `ALX${bookingCode}${supplierShort}01`;
    previewChip.classList.remove("preview-chip-empty");
  };

  const bindRow = (row) => {
    const nameInput = row.querySelector("[data-supplier-name-input]");
    const shortInput = row.querySelector("[data-supplier-short-input]");
    const deleteButton = row.querySelector("[data-delete-supplier-row]");
    if (!shortInput) {
      return;
    }

    if (nameInput) {
      nameInput.addEventListener("input", () => updateShortConflicts());
    }
    shortInput.addEventListener("input", () => {
      updatePreviewForRow(row);
      updateShortConflicts();
    });
    if (deleteButton) {
      deleteButton.addEventListener("click", () => {
        row.remove();
        updateShortConflicts();
      });
    }
    updatePreviewForRow(row);
  };

  body.querySelectorAll("tr").forEach((row) => bindRow(row));
  updateShortConflicts();

  addButton.addEventListener("click", () => {
    const fragment = template.content.cloneNode(true);
    const row = fragment.querySelector("tr");
    if (!row) {
      return;
    }

    body.appendChild(fragment);
    const appendedRow = body.lastElementChild;
    if (appendedRow) {
      bindRow(appendedRow);
      const supplierNameInput = appendedRow.querySelector("[data-supplier-name-input]");
      if (supplierNameInput) {
        supplierNameInput.focus();
      }
    }
  });

  if (form) {
    form.addEventListener("submit", (event) => {
      const conflicts = updateShortConflicts();
      if (!conflicts.length) {
        return;
      }
      event.preventDefault();
      const firstInvalidInput = body.querySelector(".table-input-error");
      if (firstInvalidInput) {
        firstInvalidInput.focus();
      }
    });
  }
})();

(() => {
  const body = document.querySelector("[data-auditor-registry-body]");
  const addButton = document.querySelector("[data-add-auditor-row]");
  const template = document.querySelector("[data-auditor-row-template]");

  if (!body || !addButton || !template) {
    return;
  }

  const bindRow = (row) => {
    const deleteButton = row.querySelector("[data-delete-auditor-row]");
    if (!deleteButton) {
      return;
    }
    deleteButton.addEventListener("click", () => row.remove());
  };

  body.querySelectorAll("tr").forEach((row) => bindRow(row));

  addButton.addEventListener("click", () => {
    const fragment = template.content.cloneNode(true);
    const row = fragment.querySelector("tr");
    if (!row) {
      return;
    }

    body.appendChild(fragment);
    const appendedRow = body.lastElementChild;
    if (appendedRow) {
      bindRow(appendedRow);
      const firstInput = appendedRow.querySelector("input");
      if (firstInput) {
        firstInput.focus();
      }
    }
  });
})();

(() => {
  const root = document.querySelector("[data-salary-editor-root]");
  if (!root) {
    return;
  }

  const form = root.querySelector("[data-salary-editor-form]");
  const list = root.querySelector("[data-salary-employee-list]");
  const addRegularEmployeeButtons = Array.from(root.querySelectorAll("[data-add-regular-employee]"));
  const addTempEmployeeButtons = Array.from(root.querySelectorAll("[data-add-temp-employee]"));
  const employeeTemplate = root.querySelector("[data-salary-employee-template]");
  const processRowTemplate = root.querySelector("[data-salary-process-row-template]");
  const payloadInput = root.querySelector("[data-editor-payload]");
  const searchInput = root.querySelector("[data-employee-search]");
  const searchOptions = root.querySelector("#salary-employee-search-options");
  const clearSearchButton = root.querySelector("[data-clear-employee-search]");
  const scrollToEmployeeSearchButton = root.querySelector("[data-scroll-to-employee-search]");
  const searchStatus = root.querySelector("[data-employee-search-status]");
  const noMatchMessage = root.querySelector("[data-no-employee-match]");
  const bulkSubsidyLabelInput = root.querySelector("[data-bulk-subsidy-label]");
  const applySubsidyLabelButton = root.querySelector("[data-apply-subsidy-label]");
  const bulkSubsidyStatus = root.querySelector("[data-bulk-subsidy-status]");

  if (!form || !list || (!addRegularEmployeeButtons.length && !addTempEmployeeButtons.length) || !employeeTemplate || !processRowTemplate || !payloadInput) {
    return;
  }

  const parseNumber = (value) => {
    const number = Number.parseFloat(String(value || "").trim());
    return Number.isFinite(number) ? number : 0;
  };

  const formatNumber = (value) => {
    if (!Number.isFinite(value)) {
      return "0";
    }
    if (Math.abs(value - Math.round(value)) < 1e-9) {
      return String(Math.round(value));
    }
    return String(Number(value.toFixed(6)));
  };

  const updateProcessRowTotal = (row) => {
    const qty = parseNumber(row.querySelector("[data-process-qty]")?.value);
    const price = parseNumber(row.querySelector("[data-process-price]")?.value);
    const totalInput = row.querySelector("[data-process-total]");
    if (totalInput) {
      totalInput.value = formatNumber(qty * price);
    }
  };

  const updateIncomeTotals = (card) => {
    const attendanceQty = parseNumber(card.querySelector("[data-attendance-qty]")?.value);
    const attendancePrice = parseNumber(card.querySelector("[data-attendance-price]")?.value);
    const timeQty = parseNumber(card.querySelector("[data-time-qty]")?.value);
    const timePrice = parseNumber(card.querySelector("[data-time-price]")?.value);
    const subsidyQty = parseNumber(card.querySelector("[data-subsidy-qty]")?.value);
    const subsidyPrice = parseNumber(card.querySelector("[data-subsidy-price]")?.value);

    const attendanceTotal = attendanceQty * attendancePrice;
    const timeTotal = timeQty * timePrice;
    const subsidyTotal = subsidyQty * subsidyPrice;
    const extraTotal = attendanceTotal + timeTotal + subsidyTotal;

    const attendanceTotalInput = card.querySelector("[data-attendance-total]");
    const timeTotalInput = card.querySelector("[data-time-total]");
    const subsidyTotalInput = card.querySelector("[data-subsidy-total]");
    const extraTotalNode = card.querySelector("[data-extra-income-total]");

    if (attendanceTotalInput) {
      attendanceTotalInput.value = formatNumber(attendanceTotal);
    }
    if (timeTotalInput) {
      timeTotalInput.value = formatNumber(timeTotal);
    }
    if (subsidyTotalInput) {
      subsidyTotalInput.value = formatNumber(subsidyTotal);
    }
    if (extraTotalNode) {
      extraTotalNode.textContent = formatNumber(extraTotal);
    }
  };

  const bindProcessRow = (row) => {
    const deleteButton = row.querySelector("[data-delete-process-row]");
    const qtyInput = row.querySelector("[data-process-qty]");
    const priceInput = row.querySelector("[data-process-price]");
    if (deleteButton) {
      deleteButton.addEventListener("click", () => {
        row.remove();
      });
    }
    if (qtyInput) {
      qtyInput.addEventListener("input", () => updateProcessRowTotal(row));
    }
    if (priceInput) {
      priceInput.addEventListener("input", () => updateProcessRowTotal(row));
    }
    updateProcessRowTotal(row);
  };

  const addProcessRow = (card) => {
    const processBody = card.querySelector("[data-process-body]");
    if (!processBody) {
      return;
    }
    const fragment = processRowTemplate.content.cloneNode(true);
    processBody.appendChild(fragment);
    const appendedRow = processBody.lastElementChild;
    if (appendedRow) {
      bindProcessRow(appendedRow);
      const firstInput = appendedRow.querySelector("[data-process-product]");
      if (firstInput) {
        firstInput.focus();
      }
    }
  };

  const normalizeSearchText = (value) => String(value || "").trim().toLowerCase();

  const getEmployeeSearchName = (card) => {
    const inputName = card.querySelector("[data-employee-name]")?.value;
    const titleName = card.querySelector("h3")?.textContent;
    return normalizeSearchText(inputName || titleName);
  };

  const updateEmployeeSearchOptions = () => {
    if (!searchOptions) {
      return;
    }
    const names = Array.from(list.querySelectorAll("[data-employee-card]"))
      .map((card) => (card.querySelector("[data-employee-name]")?.value || "").trim())
      .filter(Boolean);
    const uniqueNames = Array.from(new Set(names));
    searchOptions.textContent = "";
    uniqueNames.forEach((name) => {
      const option = document.createElement("option");
      option.value = name;
      searchOptions.appendChild(option);
    });
  };

  const focusFirstVisibleEmployee = () => {
    const firstVisibleCard = Array.from(list.querySelectorAll("[data-employee-card]")).find((card) => !card.hidden);
    const firstInput = firstVisibleCard?.querySelector("[data-attendance-qty], [data-time-qty], [data-subsidy-qty]");
    if (firstInput) {
      firstInput.focus();
      firstInput.select?.();
    }
  };

  const applyEmployeeSearch = () => {
    const query = normalizeSearchText(searchInput?.value || "");
    const terms = query.split(/\s+/).filter(Boolean);
    const cards = Array.from(list.querySelectorAll("[data-employee-card]"));
    let visibleCount = 0;

    cards.forEach((card) => {
      const employeeName = getEmployeeSearchName(card);
      const isVisible = !terms.length || terms.every((term) => employeeName.includes(term));
      card.hidden = !isVisible;
      if (isVisible) {
        visibleCount += 1;
      }
    });

    if (searchStatus) {
      searchStatus.textContent = terms.length ? `显示 ${visibleCount} / ${cards.length} 人` : `全部员工 ${cards.length} 人`;
    }
    if (noMatchMessage) {
      noMatchMessage.hidden = !terms.length || visibleCount > 0;
    }
    if (clearSearchButton) {
      clearSearchButton.disabled = !terms.length;
    }
  };

  const clearEmployeeSearch = () => {
    if (searchInput) {
      searchInput.value = "";
    }
    applyEmployeeSearch();
  };

  const currentBulkSubsidyLabel = () => (bulkSubsidyLabelInput?.value || "").trim();

  const getEmployeeSource = (card) => {
    const selectedKind = (card.querySelector("[data-employee-kind]")?.value || "").trim();
    return selectedKind || card.dataset.source || "temporary";
  };

  const employeeKindMeta = (source) => {
    if (source === "existing") {
      return {
        label: "现有员工",
        helper: "",
        removeText: "离职",
      };
    }
    if (source === "regular") {
      return {
        label: "正式员工",
        helper: "这是正式员工，会进入员工档案，之后工资核算会继续保留。",
        removeText: "删除正式员工",
        processTitle: "正式员工工序明细",
        processHelper: "这里手动填写这位正式员工本月的计件工序和工价。",
      };
    }
    return {
      label: "临时工",
      helper: "这是临时工，只保留在本次工资核算里。",
      removeText: "删除临时工",
      processTitle: "临时工工序明细",
      processHelper: "这里手动填写这位临时工本月的计件工序和工价。",
    };
  };

  const refreshEmployeeKindView = (card) => {
    const source = getEmployeeSource(card);
    card.dataset.source = source;
    const meta = employeeKindMeta(source);
    const sourceLabel = card.querySelector("[data-employee-source-label]");
    const sourceHelper = card.querySelector("[data-employee-source-helper]");
    const removeButton = card.querySelector("[data-remove-employee]");
    const processTitle = card.querySelector("[data-manual-process-title]");
    const processHelper = card.querySelector("[data-manual-process-helper]");

    if (sourceLabel) {
      sourceLabel.textContent = meta.label;
    }
    if (sourceHelper && meta.helper) {
      sourceHelper.textContent = meta.helper;
    }
    if (removeButton && source !== "existing") {
      removeButton.textContent = meta.removeText;
      removeButton.dataset.removeEmployeeKind = source;
    }
    if (processTitle && meta.processTitle) {
      processTitle.textContent = meta.processTitle;
    }
    if (processHelper && meta.processHelper) {
      processHelper.textContent = meta.processHelper;
    }
  };

  const setCardSubsidyLabel = (card, label) => {
    const subsidyLabelInput = card.querySelector("[data-subsidy-label]");
    if (subsidyLabelInput) {
      subsidyLabelInput.value = label;
      subsidyLabelInput.dispatchEvent(new Event("input", { bubbles: true }));
    }
  };

  const applyBulkSubsidyLabel = () => {
    const label = currentBulkSubsidyLabel();
    if (!label) {
      window.alert("请先填写要批量应用的项目名称。");
      bulkSubsidyLabelInput?.focus();
      return;
    }

    const cards = Array.from(list.querySelectorAll("[data-employee-card]"));
    cards.forEach((card) => setCardSubsidyLabel(card, label));
    if (bulkSubsidyStatus) {
      bulkSubsidyStatus.textContent = `已应用 ${cards.length} 人`;
    }
  };

  const refreshCardTitle = (card) => {
    const title = card.querySelector("h3");
    const nameInput = card.querySelector("[data-employee-name]");
    if (!title || !nameInput) {
      return;
    }
    const rawName = (nameInput.value || "").trim();
    title.textContent = rawName || "新员工";
    updateEmployeeSearchOptions();
    applyEmployeeSearch();
  };

  const bindEmployeeCard = (card) => {
    const addProcessButton = card.querySelector("[data-add-process-row]");
    const removeEmployeeButton = card.querySelector("[data-remove-employee]");
    const nameInput = card.querySelector("[data-employee-name]");
    const kindSelect = card.querySelector("[data-employee-kind]");

    if (addProcessButton) {
      addProcessButton.addEventListener("click", () => addProcessRow(card));
    }
    if (removeEmployeeButton) {
      removeEmployeeButton.addEventListener("click", () => {
        const employeeName = (nameInput?.value || card.querySelector("h3")?.textContent || "这个员工").trim();
        const removeKind = removeEmployeeButton.dataset.removeEmployeeKind;
        if (removeKind === "resign" || removeKind === "regular") {
          const message = removeKind === "regular"
            ? `确认删除正式员工“${employeeName}”吗？临时保存或确认下载后，会从员工档案移除。`
            : `确认把“${employeeName}”标记为离职，并从本次工资编辑名单移除吗？`;
          const confirmed = window.confirm(message);
          if (!confirmed) {
            return;
          }
        }
        card.remove();
        updateEmployeeSearchOptions();
        applyEmployeeSearch();
      });
    }
    if (nameInput) {
      nameInput.addEventListener("input", () => refreshCardTitle(card));
    }
    if (kindSelect) {
      kindSelect.addEventListener("change", () => refreshEmployeeKindView(card));
    }

    [
      "[data-attendance-qty]",
      "[data-attendance-price]",
      "[data-time-qty]",
      "[data-time-price]",
      "[data-subsidy-qty]",
      "[data-subsidy-price]",
    ].forEach((selector) => {
      const input = card.querySelector(selector);
      if (input) {
        input.addEventListener("input", () => updateIncomeTotals(card));
      }
    });

    card.querySelectorAll("[data-process-row]").forEach((row) => bindProcessRow(row));
    refreshEmployeeKindView(card);
    refreshCardTitle(card);
    updateIncomeTotals(card);
  };

  const parseExistingProcessRows = (card) => {
    const holder = card.querySelector("[data-existing-process-json]");
    if (!holder) {
      return [];
    }
    try {
      const parsed = JSON.parse(holder.value || "[]");
      return Array.isArray(parsed) ? parsed : [];
    } catch (_error) {
      return [];
    }
  };

  const collectEditableProcessRows = (rootNode) =>
    Array.from(rootNode.querySelectorAll("[data-process-row]"))
      .map((row) => ({
        产品名称: (row.querySelector("[data-process-product]")?.value || "").trim(),
        工序顺序: (row.querySelector("[data-process-name]")?.value || "").trim(),
        工序名称: "",
        良品数: (row.querySelector("[data-process-qty]")?.value || "").trim(),
        工资单价: (row.querySelector("[data-process-price]")?.value || "").trim(),
      }))
      .filter((row) =>
        row.产品名称 || row.工序顺序 || row.工序名称 || row.良品数 || row.工资单价
      );

  const collectProcessRows = (card) => {
    const source = getEmployeeSource(card);
    if (source === "existing") {
      return parseExistingProcessRows(card);
    }

    return collectEditableProcessRows(card);
  };

  const collectSupplementalProcessRows = (card) => {
    const body = card.querySelector("[data-supplemental-process-body]");
    return body ? collectEditableProcessRows(body) : [];
  };

  const collectEmployees = () =>
    Array.from(list.querySelectorAll("[data-employee-card]"))
      .map((card) => ({
        employee: (card.querySelector("[data-employee-name]")?.value || "").trim(),
        source: getEmployeeSource(card),
        attendance_qty: (card.querySelector("[data-attendance-qty]")?.value || "").trim(),
        attendance_price: (card.querySelector("[data-attendance-price]")?.value || "").trim(),
        time_qty: (card.querySelector("[data-time-qty]")?.value || "").trim(),
        time_price: (card.querySelector("[data-time-price]")?.value || "").trim(),
        subsidy_label: (card.querySelector("[data-subsidy-label]")?.value || "补贴").trim() || "补贴",
        subsidy_qty: (card.querySelector("[data-subsidy-qty]")?.value || "").trim(),
        subsidy_price: (card.querySelector("[data-subsidy-price]")?.value || "").trim(),
        process_rows: collectProcessRows(card),
        supplemental_process_rows: collectSupplementalProcessRows(card),
      }))
      .filter((employee) => employee.employee);

  const findMissingNewHireTimePrice = () =>
    Array.from(list.querySelectorAll("[data-employee-card]")).find((card) => {
      const normalizedSource = getEmployeeSource(card);
      const employeeName = (card.querySelector("[data-employee-name]")?.value || "").trim();
      const timePrice = (card.querySelector("[data-time-price]")?.value || "").trim();
      return normalizedSource !== "existing" && employeeName && !timePrice;
    });

  list.querySelectorAll("[data-employee-card]").forEach((card) => bindEmployeeCard(card));
  updateEmployeeSearchOptions();
  applyEmployeeSearch();

  if (searchInput) {
    searchInput.addEventListener("input", () => applyEmployeeSearch());
    searchInput.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        focusFirstVisibleEmployee();
      }
    });
  }

  if (clearSearchButton) {
    clearSearchButton.addEventListener("click", () => {
      clearEmployeeSearch();
      searchInput?.focus();
    });
  }

  if (scrollToEmployeeSearchButton && searchInput) {
    scrollToEmployeeSearchButton.addEventListener("click", () => {
      const prefersReducedMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
      searchInput.scrollIntoView({
        behavior: prefersReducedMotion ? "auto" : "smooth",
        block: "center",
      });
      window.setTimeout(() => {
        searchInput.focus();
        searchInput.select?.();
      }, prefersReducedMotion ? 0 : 220);
    });
  }

  const addEmployeeCard = (source) => {
    clearEmployeeSearch();
    const fragment = employeeTemplate.content.cloneNode(true);
    list.appendChild(fragment);
    const card = list.lastElementChild;
    if (card) {
      card.dataset.source = source;
      const kindSelect = card.querySelector("[data-employee-kind]");
      if (kindSelect) {
        kindSelect.value = source;
      }
      bindEmployeeCard(card);
      addProcessRow(card);
      const bulkLabel = currentBulkSubsidyLabel();
      if (bulkLabel) {
        setCardSubsidyLabel(card, bulkLabel);
      }
      updateEmployeeSearchOptions();
      const nameInput = card.querySelector("[data-employee-name]");
      if (nameInput) {
        nameInput.focus();
      }
    }
  };

  addRegularEmployeeButtons.forEach((button) => {
    button.addEventListener("click", () => addEmployeeCard("regular"));
  });

  addTempEmployeeButtons.forEach((button) => {
    button.addEventListener("click", () => addEmployeeCard("temporary"));
  });

  if (applySubsidyLabelButton) {
    applySubsidyLabelButton.addEventListener("click", () => applyBulkSubsidyLabel());
  }

  form.addEventListener("submit", (event) => {
    const missingTimePriceCard = findMissingNewHireTimePrice();
    if (missingTimePriceCard) {
      event.preventDefault();
      clearEmployeeSearch();
      const employeeName = (missingTimePriceCard.querySelector("[data-employee-name]")?.value || "这位员工").trim();
      window.alert(`请先填写“${employeeName}”的计时单价。`);
      missingTimePriceCard.querySelector("[data-time-price]")?.focus();
      return;
    }
    payloadInput.value = JSON.stringify({
      employees: collectEmployees(),
    });
  });
})();

(() => {
  const ready = (callback) => {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", callback);
    } else {
      callback();
    }
  };

  ready(() => {
    const generateForm = document.querySelector("[data-brainstorm-generate-form]");
    const progressCard = document.querySelector("[data-brainstorm-progress]");
    if (generateForm && progressCard) {
      const titleNode = progressCard.querySelector("[data-brainstorm-progress-title]");
      const percentNode = progressCard.querySelector("[data-brainstorm-progress-percent]");
      const textNode = progressCard.querySelector("[data-brainstorm-progress-text]");
      const fillNode = progressCard.querySelector("[data-brainstorm-progress-fill]");
      const markerNode = progressCard.querySelector("[data-brainstorm-progress-marker]");
      const stepNodes = Array.from(progressCard.querySelectorAll("[data-brainstorm-progress-step]"));
      const submitButtons = Array.from(document.querySelectorAll("[data-brainstorm-generate-submit]"));
      let progressTimer = 0;

      const aiStages = [
        { after: 0, progress: 8, title: "正在读取大类", text: "把已勾选的大类和手动输入整理出来。", step: 0 },
        { after: 520, progress: 24, title: "手动输入已就位", text: "明确内容会保留，空白大类交给 AI 自由补全。", step: 1 },
        { after: 1350, progress: 42, title: "整理生成上下文", text: "正在把输入压成一条清晰的产品定义请求。", step: 2 },
        { after: 2600, progress: 66, title: "AI 正在生成", text: "直接根据手动输入生成文案，不走固定词条模板。", step: 3 },
        { after: 6200, progress: 90, title: "正在收口定义", text: "检查表达是否像设计定义，而不是营销长文。", step: 4 },
      ];

      const localStages = [
        { after: 0, progress: 10, title: "正在读取大类", text: "把已勾选的大类和手动输入整理出来。", step: 0 },
        { after: 420, progress: 34, title: "手动输入已就位", text: "正在保存这次输入的整理稿。", step: 1 },
        { after: 950, progress: 58, title: "生成上下文完成", text: "没有调用 AI 时，会先保留一份手动整理稿。", step: 2 },
        { after: 1550, progress: 78, title: "正在保存草稿", text: "整理稿会进入历史记录，后续可复制或收藏。", step: 3 },
        { after: 2300, progress: 92, title: "正在整理结果", text: "收紧句子，准备进入历史记录。", step: 4 },
      ];

      const setProgress = ({ progress = 0, title = "", text = "", step = 0 }) => {
        const safeProgress = Math.max(0, Math.min(97, Math.round(Number(progress) || 0)));
        progressCard.hidden = false;
        progressCard.style.setProperty("--brainstorm-progress", `${safeProgress}%`);
        if (titleNode) {
          titleNode.textContent = title;
        }
        if (percentNode) {
          percentNode.textContent = `${safeProgress}%`;
        }
        if (textNode) {
          textNode.textContent = text;
        }
        if (fillNode) {
          fillNode.style.width = `${safeProgress}%`;
        }
        if (markerNode) {
          markerNode.style.left = `${safeProgress}%`;
        }
        stepNodes.forEach((node, index) => {
          node.classList.toggle("is-active", index === step);
          node.classList.toggle("is-done", index < step);
        });
      };

      const stageForElapsed = (stages, elapsed) => {
        let stage = stages[0];
        let nextStage = null;
        for (let index = 0; index < stages.length; index += 1) {
          if (elapsed >= stages[index].after) {
            stage = stages[index];
            nextStage = stages[index + 1] || null;
          }
        }
        if (!nextStage) {
          const slowProgress = stage.progress + Math.min(5, Math.floor((elapsed - stage.after) / 4200));
          return { ...stage, progress: Math.min(96, slowProgress) };
        }
        const span = Math.max(1, nextStage.after - stage.after);
        const ratio = Math.max(0, Math.min(1, (elapsed - stage.after) / span));
        const progress = stage.progress + (nextStage.progress - stage.progress) * ratio;
        return { ...stage, progress };
      };

      const setGenerating = (busy) => {
        generateForm.classList.toggle("is-generating", busy);
        progressCard.classList.toggle("is-processing", busy);
        submitButtons.forEach((button) => {
          button.disabled = busy;
          const label = button.querySelector("span");
          if (label) {
            label.textContent = busy ? "生成中" : "生成文案";
          }
        });
      };

      const revealProgress = () => {
        const rect = progressCard.getBoundingClientRect();
        const needsReveal = rect.top < 72 || rect.bottom > window.innerHeight - 24;
        if (!needsReveal) {
          return;
        }
        const prefersReducedMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches;
        progressCard.scrollIntoView({
          behavior: prefersReducedMotion ? "auto" : "smooth",
          block: "center",
        });
      };

      generateForm.addEventListener("submit", () => {
        if (progressTimer) {
          window.clearInterval(progressTimer);
          progressTimer = 0;
        }
        const useAi = Boolean(generateForm.querySelector("input[name='use_ai']")?.checked);
        const stages = useAi ? aiStages : localStages;
        const startedAt = Date.now();
        setGenerating(true);
        setProgress(stages[0]);
        window.setTimeout(revealProgress, 40);
        progressTimer = window.setInterval(() => {
          setProgress(stageForElapsed(stages, Date.now() - startedAt));
        }, 140);
      });
    }

    document.querySelectorAll("[data-brainstorm-category-card]").forEach((card) => {
      const toggle = card.querySelector("[data-brainstorm-category-toggle]");
      const textarea = card.querySelector(".brainstorm-manual-textarea");
      const sync = () => {
        const enabled = Boolean(toggle?.checked);
        card.classList.toggle("is-disabled", !enabled);
        if (textarea) {
          textarea.disabled = !enabled;
        }
      };
      toggle?.addEventListener("change", sync);
      sync();
    });

    document.querySelectorAll("[data-brainstorm-snippet]").forEach((button) => {
      button.addEventListener("click", () => {
        const target = document.querySelector(button.getAttribute("data-target") || "");
        const snippet = button.getAttribute("data-snippet") || "";
        if (!target || !snippet) {
          return;
        }
        const current = target.value.trim();
        target.value = current ? `${current}\n${snippet}` : snippet;
        target.dispatchEvent(new Event("input", { bubbles: true }));
        target.focus();
      });
    });

    const imageForm = document.querySelector("[data-brainstorm-image-form]");
    if (imageForm) {
      const promptInput = imageForm.querySelector("[data-brainstorm-image-prompt]");
      const submitButton = imageForm.querySelector("[data-brainstorm-image-submit]");
      const useDefinitionButton = imageForm.querySelector("[data-brainstorm-image-use-definition]");
      const stage = document.querySelector("[data-brainstorm-image-stage]");
      const status = document.querySelector("[data-brainstorm-image-status]");

      const setImageStatus = (message, ready = false) => {
        if (status) {
          status.hidden = !message;
          status.textContent = message || "";
        }
        stage?.classList.toggle("is-ready", ready);
      };

      useDefinitionButton?.addEventListener("click", () => {
        const targetSelector = useDefinitionButton.getAttribute("data-copy-target") || "";
        const definitionText = (targetSelector ? document.querySelector(targetSelector)?.textContent : "") || "";
        if (!promptInput || !definitionText.trim()) {
          setImageStatus("当前还没有可用于图片生成的产品定义。");
          return;
        }
        promptInput.value = definitionText.trim();
        promptInput.focus();
        setImageStatus("已把当前产品定义放入图片提示词。", true);
      });

      imageForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const prompt = promptInput?.value.trim() || "";
        if (!prompt) {
          setImageStatus("请先输入图片提示词。");
          promptInput?.focus();
          return;
        }
        if (submitButton) {
          submitButton.disabled = true;
          const label = submitButton.querySelector("span");
          if (label) {
            label.textContent = "准备中";
          }
        }
        try {
          const response = await fetch((globalThis.PortalMount?.request || (value => value))(imageForm.action), {
            method: "POST",
            body: new FormData(imageForm),
            headers: { "X-Requested-With": "fetch" },
          });
          const payload = await response.json().catch(() => ({}));
          setImageStatus(payload.message || "图片生成接口暂未接入。", payload.status === "not_configured");
        } catch (_error) {
          setImageStatus("图片生成占位请求失败，请稍后再试。");
        } finally {
          if (submitButton) {
            submitButton.disabled = false;
            const label = submitButton.querySelector("span");
            if (label) {
              label.textContent = "生成图片";
            }
          }
        }
      });
    }

    document.querySelectorAll("[data-brainstorm-copy]").forEach((button) => {
      button.addEventListener("click", async () => {
        const targetSelector = button.getAttribute("data-copy-target") || "";
        const target = targetSelector ? document.querySelector(targetSelector) : null;
        const text = (target?.textContent || "").trim();
        if (!text) {
          return;
        }
        try {
          await navigator.clipboard.writeText(text);
          const label = button.querySelector("span");
          const original = label?.textContent || "";
          if (label) {
            label.textContent = "已复制";
            window.setTimeout(() => {
              label.textContent = original || "复制";
            }, 1400);
          }
        } catch (_error) {
          const textarea = document.createElement("textarea");
          textarea.value = text;
          textarea.style.position = "fixed";
          textarea.style.left = "-9999px";
          document.body.appendChild(textarea);
          textarea.select();
          document.execCommand("copy");
          textarea.remove();
        }
      });
    });
  });
})();

(() => {
  const refreshIcons = () => {
    if (window.lucide && typeof window.lucide.createIcons === "function") {
      window.lucide.createIcons();
    }
  };

  document.querySelectorAll("[data-bom-lines]").forEach((list) => {
    const sheet = list.closest(".erp-line-sheet");
    const addButton = sheet?.querySelector("[data-add-bom-line]");
    const template = sheet?.querySelector("[data-bom-line-template]");

    const getRows = () => Array.from(list.querySelectorAll("[data-bom-line-row]"));

    const updateLineMeta = (row) => {
      const select = row.querySelector("[data-bom-line-material]");
      const selected = select?.selectedOptions?.[0];
      const unitInput = row.querySelector("[data-bom-line-unit]");
      if (unitInput) {
        unitInput.value = selected?.dataset.unit || "";
      }
    };

    const clearRow = (row) => {
      row.querySelectorAll("input").forEach((input) => {
        input.value = "";
      });
      row.querySelectorAll("select").forEach((select) => {
        select.selectedIndex = 0;
      });
      updateLineMeta(row);
    };

    const bindRow = (row) => {
      if (row.dataset.bomLineBound === "1") {
        return;
      }
      row.dataset.bomLineBound = "1";

      const select = row.querySelector("[data-bom-line-material]");
      const removeButton = row.querySelector("[data-remove-bom-line]");

      if (select) {
        select.addEventListener("change", () => updateLineMeta(row));
      }

      if (removeButton) {
        removeButton.addEventListener("click", () => {
          if (getRows().length <= 1) {
            clearRow(row);
            row.querySelector("[data-bom-line-material]")?.focus();
            return;
          }
          row.remove();
        });
      }

      updateLineMeta(row);
    };

    getRows().forEach((row) => bindRow(row));

    if (addButton && template) {
      addButton.addEventListener("click", () => {
        const fragment = template.content.cloneNode(true);
        list.appendChild(fragment);
        const row = list.lastElementChild;
        if (row) {
          bindRow(row);
          row.querySelector("[data-bom-line-material]")?.focus();
        }
        refreshIcons();
      });
    }
  });
})();

const bindFuzzyDatalist = (datalistSelector, inputSelector) => {
  const datalist = document.querySelector(datalistSelector);
  const inputs = Array.from(document.querySelectorAll(inputSelector));
  if (!datalist || !inputs.length) {
    return;
  }

  const records = Array.from(datalist.querySelectorAll("option")).map((option) => ({
    value: option.value || "",
    label: option.getAttribute("label") || "",
    search: (option.dataset.search || option.value || "").toLowerCase(),
  }));

  const renderOptions = (query) => {
    const keyword = String(query || "").trim().toLowerCase();
    const matches = records
      .filter((record) => !keyword || record.search.includes(keyword))
      .slice(0, 80);

    datalist.replaceChildren(
      ...matches.map((record) => {
        const option = document.createElement("option");
        option.value = record.value;
        if (record.label) {
          option.setAttribute("label", record.label);
        }
        return option;
      })
    );
  };

  inputs.forEach((input) => {
    input.addEventListener("focus", () => renderOptions(input.value));
    input.addEventListener("input", () => renderOptions(input.value));
  });
};

(() => {
  bindFuzzyDatalist("#erp-supplier-options", "[data-supplier-picker]");
  bindFuzzyDatalist("#erp-unit-options", "[data-unit-picker]");
})();

(() => {
  document.querySelectorAll("[data-modal-open]").forEach((button) => {
    button.addEventListener("click", () => {
      const dialog = document.getElementById(button.dataset.modalOpen || "");
      if (!dialog) {
        return;
      }
      if (typeof dialog.showModal === "function") {
        dialog.showModal();
      } else {
        dialog.setAttribute("open", "");
      }
    });
  });

  document.querySelectorAll("[data-modal-close]").forEach((button) => {
    button.addEventListener("click", () => {
      const dialog = document.getElementById(button.dataset.modalClose || "");
      if (dialog && typeof dialog.close === "function") {
        dialog.close();
      } else if (dialog) {
        dialog.removeAttribute("open");
      }
    });
  });

  document.querySelectorAll("dialog.product-modal").forEach((dialog) => {
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog && typeof dialog.close === "function") {
        dialog.close();
      }
    });
  });
})();

(() => {
  document.querySelectorAll("[data-product-inbox-form]").forEach((form) => {
    form.addEventListener("submit", () => {
      form.querySelectorAll("[data-inbox-relpath-marker]").forEach((node) => node.remove());
      form.querySelectorAll("[data-product-inbox-input]").forEach((input) => {
        Array.from(input.files || []).forEach((file) => {
          const hidden = document.createElement("input");
          hidden.type = "hidden";
          hidden.name = "inbox_relpaths";
          hidden.value = file.webkitRelativePath || file.name || "";
          hidden.dataset.inboxRelpathMarker = "true";
          form.appendChild(hidden);
        });
      });
    });
  });
})();

(() => {
  const ready = (callback) => {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", callback);
    } else {
      callback();
    }
  };

  ready(() => {
    const opsPage = document.querySelector(".admin-ops-page");
    const opsModeToggle = document.querySelector("[data-ops-light-toggle]");
    if (opsPage && opsModeToggle) {
      const storageKey = "alashow-ops-mode";
      const label = opsModeToggle.querySelector("[data-ops-light-label]");
      const icon = opsModeToggle.querySelector("[data-lucide]");

      const renderIcons = () => {
        if (window.lucide && typeof window.lucide.createIcons === "function") {
          window.lucide.createIcons();
        }
      };

      const applyOpsMode = (mode, shouldStore = false) => {
        const nextMode = mode === "light" ? "light" : "dark";
        const isLight = nextMode === "light";
        opsPage.dataset.opsMode = nextMode;
        opsModeToggle.setAttribute("aria-pressed", String(isLight));
        opsModeToggle.setAttribute("title", isLight ? "切换深色模式" : "切换浅色模式");
        if (label) {
          label.textContent = isLight ? "Dark" : "Light";
        }
        if (icon) {
          icon.setAttribute("data-lucide", isLight ? "moon" : "sun");
        }
        if (shouldStore) {
          try {
            window.localStorage.setItem(storageKey, nextMode);
          } catch (_error) {
            // The visual mode can still switch when storage is unavailable.
          }
        }
        renderIcons();
      };

      let storedMode = "dark";
      try {
        storedMode = window.localStorage.getItem(storageKey) || "dark";
      } catch (_error) {
        storedMode = "dark";
      }

      applyOpsMode(storedMode);
      opsModeToggle.addEventListener("click", () => {
        applyOpsMode(opsPage.dataset.opsMode === "light" ? "dark" : "light", true);
      });
    }

    document.querySelectorAll("[data-ops-heatmap]").forEach((root) => {
      const buttons = Array.from(root.querySelectorAll("[data-ops-heatmap-mode]"));
      const bars = Array.from(root.querySelectorAll("[data-ops-heatmap-bar]"));
      const values = Array.from(root.querySelectorAll("[data-ops-heatmap-value]"));

      const applyMode = (mode) => {
        buttons.forEach((button) => {
          button.classList.toggle("is-active", button.dataset.opsHeatmapMode === mode);
        });
        bars.forEach((bar) => {
          const width = Number(bar.dataset[`${mode}Width`] || 0);
          bar.style.width = `${Math.max(0, Math.min(100, width))}%`;
        });
        values.forEach((value) => {
          value.textContent = value.dataset[`${mode}Value`] || "0";
        });
      };

      buttons.forEach((button) => {
        button.addEventListener("click", () => applyMode(button.dataset.opsHeatmapMode || "runs"));
      });

      applyMode("runs");
    });
  });
})();
