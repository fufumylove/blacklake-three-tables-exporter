(() => {
  const root = document.querySelector("[data-admin-storage-page]");
  if (!root) {
    return;
  }

  const endpoint = root.dataset.storageUrl || "";
  const refreshButton = root.querySelector("[data-storage-refresh]");
  const message = root.querySelector("[data-storage-message]");

  const clampPercent = (value) => {
    const parsed = Number(value);
    if (!Number.isFinite(parsed)) {
      return 0;
    }
    return Math.max(0, Math.min(100, parsed));
  };

  const setText = (selector, value) => {
    root.querySelectorAll(selector).forEach((node) => {
      node.textContent = String(value ?? "");
    });
  };

  const setTone = (node, tone) => {
    if (!node) {
      return;
    }
    Array.from(node.classList)
      .filter((name) => name.startsWith("is-"))
      .forEach((name) => node.classList.remove(name));
    node.classList.add(`is-${String(tone || "neutral")}`);
  };

  const renderComponents = (kind, components) => {
    if (!Array.isArray(components)) {
      return;
    }
    components.forEach((component) => {
      const key = String(component?.key || "");
      if (!key) {
        return;
      }
      let card = root.querySelector(`[data-storage-${kind}-component="${CSS.escape(key)}"]`);
      if (!card) {
        const list = root.querySelector(`[data-storage-${kind}-components]`);
        if (!list) return;
        card = document.createElement("article");
        card.setAttribute(`data-storage-${kind}-component`, key);
        card.className = kind === "system" ? "storage-component-card" : "storage-runtime-row";
        // Only fixed markup is parsed; all server-provided values use textContent.
        card.innerHTML = kind === "system"
          ? '<div class="storage-component-head"><span data-component-label></span><strong data-component-size></strong></div><div class="storage-component-meter"><span data-component-meter></span></div><div class="storage-component-meta"><b data-component-percent></b><span>占系统盘已用空间</span></div><span class="storage-component-status" data-component-status></span><p data-component-description></p><span class="storage-component-counts" data-component-counts></span><details class="storage-path-detail"><summary>查看位置</summary><code data-component-path></code></details>'
          : '<div class="storage-runtime-copy"><strong data-component-label></strong><span data-component-description></span><span class="storage-component-status" data-component-status></span><span class="storage-component-counts" data-component-counts></span></div><div class="storage-runtime-value"><strong data-component-size></strong><span data-component-percent></span></div><div class="storage-runtime-meter"><span data-component-meter></span></div><code data-component-path></code>';
        card.querySelector("[data-component-label]").textContent = component.label || "";
        card.querySelector("[data-component-description]").textContent = component.description || "";
        list.append(card);
      }
      const size = card.querySelector("[data-component-size]");
      const percent = card.querySelector("[data-component-percent]");
      const meter = card.querySelector("[data-component-meter]");
      const path = card.querySelector("[data-component-path]");
      const status = card.querySelector("[data-component-status]");
      const counts = card.querySelector("[data-component-counts]");
      if (size) {
        size.textContent = String(component.size_label || "0 B");
      }
      if (percent) {
        percent.textContent = `${clampPercent(component.percent)}%`;
      }
      if (meter) {
        meter.style.setProperty("--storage-share", `${clampPercent(component.percent)}%`);
      }
      if (path && component.path_hint) {
        path.textContent = String(component.path_hint);
      }
      if (status) {
        status.textContent = String(component.status_label || "状态未知");
        status.hidden = String(component.status || "unavailable") === "ok";
        setTone(status, component.tone);
      }
      if (counts) {
        counts.textContent = `${Number(component.file_count || 0)} 个文件 · ${Number(component.directory_count || 0)} 个目录`;
      }
      if (kind === "system") {
        setTone(card, component.tone);
      }
    });
  };

  const element = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined) {
      node.textContent = String(text);
    }
    return node;
  };

  const renderBackupInventory = (storage) => {
    setText("[data-storage-backup-total]", storage.backup_total_label || "0 B");
    setText("[data-storage-backup-root-count]", Number(storage.backup_root_count || 0));
    setText("[data-storage-backup-entry-count]", Number(storage.backup_entry_count || 0));
    setText("[data-storage-backup-file-count]", Number(storage.backup_file_count || 0));

    const list = root.querySelector("[data-storage-backup-entries]");
    const entries = Array.isArray(storage.backup_entries) ? storage.backup_entries : [];
    if (list) {
      list.replaceChildren();
      if (!entries.length) {
        list.append(element("p", "storage-backup-empty", "当前没有扫描到历史备份。"));
      }
      entries.forEach((entry) => {
        const row = element("article", `storage-backup-row is-${String(entry.tone || "muted")}`);
        const copy = element("div", "storage-backup-copy");
        const title = element("div", "storage-backup-title");
        title.append(
          element("span", "storage-backup-kind", entry.kind_label || "历史备份"),
          element("strong", "", entry.name || "未命名备份"),
        );
        copy.append(title, element("p", "", entry.note || ""));

        const meta = element("div", "storage-backup-meta");
        meta.append(
          element("span", "", `${Number(entry.file_count || 0)} 个文件`),
          element("span", "", `${Number(entry.directory_count || 0)} 个目录`),
          element("span", "", `更新于 ${entry.modified_at_label || "时间未知"}`),
          element("code", "", entry.path_hint || ""),
        );
        copy.append(meta);

        const size = element("div", "storage-backup-size");
        size.append(
          element("span", "", "实际占用"),
          element("strong", "", entry.size_label || "0 B"),
        );
        if (entry.uses_hardlinks) {
          size.append(
            element("small", "", `逻辑大小 ${entry.logical_size_label || "0 B"}`),
            element("small", "", `共享 ${entry.shared_label || "0 B"}`),
          );
        }
        row.append(copy, size);
        list.append(row);
      });
    }

    const roots = root.querySelector("[data-storage-backup-roots]");
    const rootItems = Array.isArray(storage.backup_roots) ? storage.backup_roots : [];
    if (roots) {
      roots.replaceChildren();
      rootItems.forEach((item) => {
        const row = element("div", "storage-backup-root-row");
        row.append(
          element("code", "", item.path_hint || item.name || ""),
          element(
            "span",
            "",
            `${Number(item.child_count || 0)} 项 · ${Number(item.file_count || 0)} 个文件`,
          ),
          element("strong", "", item.size_label || "0 B"),
        );
        roots.append(row);
      });
    }
  };

  const renderCapacity = (kind, storage) => {
    const prefix = kind === "system" ? "system" : "data";
    const usedPercent = clampPercent(storage[`${prefix}_used_percent`]);
    const freePercent = clampPercent(storage[`${prefix}_free_percent`]);
    setText(`[data-storage-${kind}-total]`, storage[`${prefix}_total_label`] || "0 B");
    setText(`[data-storage-${kind}-free]`, storage[`${prefix}_free_label`] || "0 B");
    setText(`[data-storage-${kind}-used]`, storage[`${prefix}_used_label`] || "0 B");
    setText(`[data-storage-${kind}-reserved]`, storage[`${prefix}_reserved_label`] || "0 B");
    setText(`[data-storage-${kind}-free-percent]`, `${freePercent}%`);
    setText(
      `[data-storage-${kind}-capacity-status]`,
      storage[`${prefix}_capacity_status_label`] || "容量状态",
    );

    const status = root.querySelector(`[data-storage-${kind}-capacity-status]`);
    const capacityMeter = root.querySelector(`[data-storage-${kind}-capacity-meter]`);
    const meter = root.querySelector(`[data-storage-${kind}-meter]`);
    setTone(status, storage[`${prefix}_capacity_status_tone`]);
    setTone(capacityMeter, storage[`${prefix}_capacity_status_tone`]);
    if (capacityMeter) {
      capacityMeter.setAttribute("aria-valuenow", String(usedPercent));
    }
    if (meter) {
      meter.style.setProperty("--storage-used", `${usedPercent}%`);
    }

    const warningNode = root.querySelector(`[data-storage-${kind}-warning]`);
    if (warningNode) {
      const warning = String(storage[`${prefix}_warning`] || "");
      warningNode.textContent = warning;
      warningNode.hidden = !warning;
    }
  };

  const renderSnapshot = (storage) => {
    if (!storage || typeof storage !== "object") {
      throw new Error("storage payload is missing");
    }
    setText("[data-storage-runtime]", storage.runtime_total_label || "0 B");
    setText("[data-storage-checked]", `扫描于 ${storage.checked_at_label || "--"}`);
    setText("[data-storage-scan-status]", storage.scan_status_label || "扫描完成");
    setText(
      "[data-storage-overall-capacity-status]",
      storage.overall_capacity_status_label || "容量状态",
    );
    setTone(
      root.querySelector("[data-storage-overall-capacity-status]"),
      storage.overall_capacity_status_tone,
    );

    renderCapacity("system", storage);
    renderCapacity("data", storage);
    if (storage.has_snapshot) root.querySelectorAll("[data-storage-pending]").forEach((node) => node.remove());
    renderComponents("system", storage.system_components);
    renderComponents("runtime", storage.runtime_components);
    if (storage.has_snapshot !== false) renderBackupInventory(storage);
  };

  let pending = false;
  let pollTimer;
  const refreshStorage = async ({ force = false, announce = false } = {}) => {
    if (!endpoint || pending) return;
    pending = true;
    window.clearTimeout(pollTimer);
    let nextDelay = 60000;
    let scanning = false;
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 15000);
    if (refreshButton) {
      refreshButton.disabled = true;
      refreshButton.setAttribute("aria-busy", "true");
    }
    if (announce && message) {
      message.textContent = "正在重新扫描存储空间…";
    }
    try {
      const url = new (globalThis.PortalMount?.URL || URL)(endpoint, window.location.href);
      if (force) {
        url.searchParams.set("refresh", "1");
      }
      const response = await fetch((globalThis.PortalMount?.request || (value => value))(url), {
        headers: { Accept: "application/json" },
        credentials: "same-origin",
        cache: "no-store",
        signal: controller.signal,
      });
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }
      const payload = await response.json();
      if (!payload?.ok) {
        throw new Error("storage API returned an invalid response");
      }
      renderSnapshot(payload.storage);
      scanning = Boolean(payload.storage.refreshing);
      nextDelay = scanning ? 3000 : 60000;
      if (message) {
        message.textContent = payload.storage.refresh_error
          ? "统计暂时失败，已保留上次结果，可稍后重试。"
          : scanning ? "正在后台统计，完成后会自动更新；可以继续使用其他页面。" : "存储数据已更新。";
      }
    } catch (_error) {
      if (message) {
        message.textContent = "刷新失败，页面暂时保留上一次成功扫描的数据。";
      }
    } finally {
      window.clearTimeout(timeout);
      pending = false;
      if (refreshButton) {
        refreshButton.disabled = scanning;
        refreshButton.setAttribute("aria-busy", String(scanning));
      }
      pollTimer = window.setTimeout(() => refreshStorage(), nextDelay);
    }
  };

  refreshButton?.addEventListener("click", () => refreshStorage({ force: true, announce: true }));
  refreshStorage();
})();
