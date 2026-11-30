(() => {
  "use strict";

  const root = document.querySelector("[data-maintenance-storage-url]");
  if (!root) return;
  const card = root.querySelector("[data-maintenance-storage-card]");
  const status = root.querySelector("[data-maintenance-storage-status]");
  const retry = root.querySelector("[data-maintenance-storage-retry]");
  const fields = root.querySelectorAll("[data-maintenance-storage-field]");
  const folders = root.querySelectorAll("[data-maintenance-storage-folder]");
  const donut = root.querySelector("[data-maintenance-storage-donut]");
  let loading = false;

  const validSize = value => typeof value === "number" && Number.isFinite(value) && value >= 0;
  const label = value => typeof value === "string" && value.trim() ? value : "暂不可用";
  const availableRow = row => row && validSize(row.size_bytes)
    && (row.status === "ok" || (row.status === "partial" && row.size_bytes > 0));
  const sizeLabel = row => {
    if (!availableRow(row)) return "暂不可用";
    const value = label(row.size_label);
    return row.status === "partial" ? `${value}（部分统计）` : value;
  };

  function renderStorage(storage) {
    const components = new Map((Array.isArray(storage.runtime_components) ? storage.runtime_components : [])
      .filter(item => item && typeof item === "object").map(item => [item.key, item]));
    const complete = storage.scan_status === "ok";
    const aggregate = (prefix) => ({
      size_bytes: storage[`${prefix}_bytes`],
      size_label: storage[`${prefix}_label`],
      // Legacy aggregate fields carry no individual scan status. Treat them
      // conservatively when the shared snapshot is incomplete or unavailable.
      status: storage.scan_status,
      status_label: complete ? "已统计" : "部分统计，请查看存储空间",
    });
    const rows = {
      runtime: aggregate("runtime_total"),
      upload_archive: aggregate("upload_archive"),
      generated_archive: aggregate("generated_archive"),
      product_library: components.get("product_library") || aggregate("product_total"),
      business_mirror: components.get("business_mirror"),
      packaging_approval: components.get("packaging_approval"),
    };
    const fieldRows = {
      runtime_total_label: rows.runtime,
      upload_archive_label: rows.upload_archive,
      generated_archive_label: rows.generated_archive,
    };
    fields.forEach(field => {
      field.textContent = sizeLabel(fieldRows[field.dataset.maintenanceStorageField]);
    });
    const maximum = Math.max(1, ...Object.values(rows).map(row => availableRow(row) ? row.size_bytes : 0));
    folders.forEach(folder => {
      const row = rows[folder.dataset.maintenanceStorageFolder];
      const available = availableRow(row);
      folder.querySelector("[data-folder-size]").textContent = sizeLabel(row);
      folder.querySelector("[data-folder-status]").textContent = row?.status === "partial"
        ? "部分统计，请查看存储空间" : available ? label(row.status_label) : "未取得统计";
      folder.querySelector("[data-folder-meter]").style.width = `${available ? row.size_bytes / maximum * 100 : 0}%`;
    });
    const percent = validSize(storage.used_percent) ? Math.min(100, storage.used_percent) : 0;
    donut.style.setProperty("--ops-storage-used", `${percent}%`);
    status.textContent = `存储统计时间：${label(storage.checked_at_label)}（最多缓存 5 分钟）${complete ? "" : "；部分目录未完整统计。"}`;
  }

  async function loadStorage() {
    if (loading) return;
    loading = true;
    retry.hidden = true;
    card.setAttribute("aria-busy", "true");
    status.textContent = "正在单独加载存储统计，其余信息可正常查看。";
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 45000);
    try {
      // Reuse the administrator-only API and its cache. Never force a rescan
      // or poll on a timer just because the maintenance page is open.
      const response = await fetch((globalThis.PortalMount?.request || (value => value))(root.dataset.maintenanceStorageUrl), {
        credentials: "same-origin", cache: "no-store", signal: controller.signal,
        headers: {Accept: "application/json"},
      });
      if (!response.ok) throw new Error("storage_request_failed");
      const payload = await response.json();
      if (!payload.ok || !payload.storage || !validSize(payload.storage.runtime_total_bytes)) {
        throw new Error("invalid_storage_snapshot");
      }
      renderStorage(payload.storage);
    } catch (_error) {
      fields.forEach(field => { field.textContent = "暂不可用"; });
      folders.forEach(folder => {
        folder.querySelector("[data-folder-size]").textContent = "暂不可用";
        folder.querySelector("[data-folder-status]").textContent = "未取得统计";
      });
      status.textContent = "存储统计暂未完成，其余信息不受影响。可稍后重试或打开存储空间查看。";
      retry.hidden = false;
    } finally {
      clearTimeout(timeout);
      loading = false;
      card.setAttribute("aria-busy", "false");
    }
  }

  retry.addEventListener("click", loadStorage);
  loadStorage();
})();
