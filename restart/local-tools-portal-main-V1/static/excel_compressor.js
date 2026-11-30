(() => {
  const form = document.querySelector("[data-excel-compressor-form]");
  if (!form) return;

  const fileInput = form.querySelector("[data-excel-file]");
  const targetInput = form.querySelector("[data-excel-target]");
  const submitButton = form.querySelector("[data-excel-submit]");
  const selectionNode = form.querySelector("[data-excel-selection]");
  const progressCard = document.querySelector("[data-excel-progress]");
  const progressTitle = progressCard?.querySelector("[data-excel-progress-title]");
  const progressPercent = progressCard?.querySelector("[data-excel-progress-percent]");
  const progressText = progressCard?.querySelector("[data-excel-progress-text]");
  const progressFill = progressCard?.querySelector("[data-excel-progress-fill]");
  const progressTrack = progressCard?.querySelector("[data-excel-progress-track]");
  const resultCard = document.querySelector("[data-excel-result]");
  const resultTitle = resultCard?.querySelector("[data-excel-result-title]");
  const targetStatus = resultCard?.querySelector("[data-excel-target-status]");
  const originalSizeNode = resultCard?.querySelector("[data-excel-original-size]");
  const compressedSizeNode = resultCard?.querySelector("[data-excel-compressed-size]");
  const savedPercentNode = resultCard?.querySelector("[data-excel-saved-percent]");
  const diagnosisNode = resultCard?.querySelector("[data-excel-diagnosis]");
  const downloadLink = resultCard?.querySelector("[data-excel-download]");
  const originalButtonHtml = submitButton?.innerHTML || "压缩并下载";
  let timer = 0;
  let visualPercent = 0;
  let downloadUrl = "";

  const formatBytes = (raw) => {
    let size = Number(raw || 0);
    if (!Number.isFinite(size) || size < 0) size = 0;
    const units = ["B", "KB", "MB", "GB"];
    let index = 0;
    while (size >= 1024 && index < units.length - 1) {
      size /= 1024;
      index += 1;
    }
    const decimals = index === 0 || size >= 100 ? 0 : 1;
    return `${size.toFixed(decimals)} ${units[index]}`;
  };

  const filenameFromDisposition = (value, fallback) => {
    const utf = String(value || "").match(/filename\*=UTF-8''([^;]+)/i);
    if (utf?.[1]) {
      try { return decodeURIComponent(utf[1]); } catch (_error) { return utf[1]; }
    }
    const plain = String(value || "").match(/filename="?([^";]+)"?/i);
    return plain?.[1] || fallback;
  };

  const setProgress = (percent, title, text, state = "processing") => {
    visualPercent = Math.max(0, Math.min(100, Number(percent || 0)));
    if (!progressCard) return;
    progressCard.hidden = false;
    progressCard.classList.toggle("is-processing", state === "processing");
    progressCard.classList.toggle("is-done", state === "done");
    progressCard.classList.toggle("is-error", state === "error");
    if (progressTitle) progressTitle.textContent = title;
    if (progressPercent) progressPercent.textContent = `${Math.round(visualPercent)}%`;
    if (progressText) progressText.textContent = text;
    if (progressFill) progressFill.style.width = `${visualPercent}%`;
    progressTrack?.setAttribute("aria-valuenow", String(Math.round(visualPercent)));
  };

  const clearTimer = () => {
    if (timer) window.clearInterval(timer);
    timer = 0;
  };

  const restoreSubmit = () => {
    if (!submitButton) return;
    submitButton.disabled = false;
    submitButton.innerHTML = originalButtonHtml;
    window.lucide?.createIcons?.();
  };

  const revokeDownload = () => {
    if (downloadUrl) window.URL.revokeObjectURL(downloadUrl);
    downloadUrl = "";
  };

  fileInput?.addEventListener("change", () => {
    const file = fileInput.files?.[0];
    if (selectionNode) selectionNode.textContent = file ? `已选择：${file.name}（${formatBytes(file.size)}）` : "尚未选择文件。";
  });

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (!form.checkValidity()) {
      form.reportValidity();
      return;
    }
    const file = fileInput?.files?.[0];
    if (!file) return;

    revokeDownload();
    if (resultCard) resultCard.hidden = true;
    if (downloadLink) downloadLink.hidden = true;
    if (submitButton) {
      submitButton.disabled = true;
      submitButton.innerHTML = "<span>正在压缩</span>";
    }
    setProgress(4, `正在上传 ${file.name}`, `原始大小 ${formatBytes(file.size)}，正在发送到服务器。`);

    const xhr = new XMLHttpRequest();
    xhr.responseType = "blob";
    xhr.timeout = 60 * 60 * 1000;
    xhr.open("POST", (globalThis.PortalMount?.url || (value => value))(form.action));
    xhr.setRequestHeader("X-Requested-With", "excel-compressor");

    xhr.upload.addEventListener("progress", (uploadEvent) => {
      if (!uploadEvent.lengthComputable) return;
      const ratio = uploadEvent.loaded / uploadEvent.total;
      setProgress(5 + ratio * 35, ratio > 0.995 ? "文件已上传" : `正在上传 ${file.name}`, ratio > 0.995 ? "正在识别 Excel 内占空间最大的内容。" : `${formatBytes(uploadEvent.loaded)} / ${formatBytes(uploadEvent.total)}`);
    });

    xhr.upload.addEventListener("load", () => {
      setProgress(43, "正在分析文件", "正在定位大图片，并选择尽量保真的压缩方案。");
      clearTimer();
      timer = window.setInterval(() => {
        setProgress(Math.min(94, visualPercent + (visualPercent < 75 ? 4 : 1)), "正在压缩 Excel", "正在优化大图片并校验压缩后的工作簿，请保持页面打开。");
      }, 700);
    });

    xhr.addEventListener("load", async () => {
      clearTimer();
      const disposition = xhr.getResponseHeader("Content-Disposition") || "";
      const blob = xhr.response instanceof Blob ? xhr.response : new Blob([xhr.response || ""]);
      if (xhr.status >= 200 && xhr.status < 300 && /attachment/i.test(disposition)) {
        const originalBytes = Number(xhr.getResponseHeader("X-Excel-Original-Bytes") || file.size);
        const compressedBytes = Number(xhr.getResponseHeader("X-Excel-Compressed-Bytes") || blob.size);
        const targetBytes = Number(xhr.getResponseHeader("X-Excel-Target-Bytes") || Number(targetInput?.value || 8) * 1024 * 1024);
        const savedPercent = Number(xhr.getResponseHeader("X-Excel-Saved-Percent") || 0);
        const targetReached = xhr.getResponseHeader("X-Excel-Target-Reached") === "1";
        const largeImageCount = Number(xhr.getResponseHeader("X-Excel-Large-Image-Count") || 0);
        const largeImageBytes = Number(xhr.getResponseHeader("X-Excel-Large-Image-Bytes") || 0);
        const compressedImageCount = Number(xhr.getResponseHeader("X-Excel-Compressed-Image-Count") || 0);
        const fallback = file.name.replace(/\.(xlsx|xlsm)$/i, "-邮件压缩版.$1");
        const filename = filenameFromDisposition(disposition, fallback);

        downloadUrl = window.URL.createObjectURL(blob);
        const anchor = document.createElement("a");
        anchor.href = (globalThis.PortalMount?.url || (value => value))(downloadUrl);
        anchor.download = filename;
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();

        if (downloadLink) {
          downloadLink.href = (globalThis.PortalMount?.url || (value => value))(downloadUrl);
          downloadLink.download = filename;
          downloadLink.hidden = false;
        }
        if (originalSizeNode) originalSizeNode.textContent = formatBytes(originalBytes);
        if (compressedSizeNode) compressedSizeNode.textContent = formatBytes(compressedBytes);
        if (savedPercentNode) savedPercentNode.textContent = `${savedPercent.toFixed(1)}%`;
        if (resultTitle) resultTitle.textContent = targetReached ? "压缩完成，已开始下载" : "已完成最大限度压缩";
        if (targetStatus) targetStatus.textContent = targetReached ? `已低于 ${formatBytes(targetBytes)} 目标` : `仍高于 ${formatBytes(targetBytes)} 目标`;
        resultCard?.classList.toggle("is-warning", !targetReached);
        if (diagnosisNode) {
          diagnosisNode.textContent = largeImageCount
            ? `识别到 ${largeImageCount} 张大图片（合计 ${formatBytes(largeImageBytes)}），本次优化了 ${compressedImageCount} 张。表格内容、公式和格式保持不变。`
            : targetReached
              ? "文件内没有需要降质的大图片，仅重新优化 Excel 压缩包就已达到目标。"
              : "文件体积主要不是来自可压缩图片，可能包含较大的宏、OLE 附件或其它嵌入内容，因此未能达到目标。";
        }
        if (resultCard) resultCard.hidden = false;
        restoreSubmit();
        setProgress(100, "压缩完成", `${filename} 已开始下载。`, "done");
        return;
      }

      const message = String(await blob.text()).replace(/<[^>]+>/g, " ").replace(/\s+/g, " ").trim();
      restoreSubmit();
      setProgress(100, "压缩失败", message || `服务器返回 HTTP ${xhr.status}，请检查文件后重试。`, "error");
    });

    xhr.addEventListener("error", () => {
      clearTimer();
      restoreSubmit();
      setProgress(100, "上传中断", "网络连接中断，请重新选择文件后再试。", "error");
    });
    xhr.addEventListener("timeout", () => {
      clearTimer();
      restoreSubmit();
      setProgress(100, "处理超时", "文件处理时间过长，请稍后重试；成功下载的文件仍会严格控制在 8 MB 以内。", "error");
    });

    xhr.send(new FormData(form));
  });

  window.addEventListener("beforeunload", revokeDownload);
})();
