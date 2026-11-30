(() => {
  "use strict";

  const question = document.querySelector("#cx-ai-question");
  const form = document.querySelector("[data-cx-ai-form]");
  if (!(question instanceof HTMLTextAreaElement) || !(form instanceof HTMLFormElement)) return;

  const submitButton = form.querySelector("button[type='submit']");
  const page = document.body;
  const sidebarToggle = document.querySelector("[data-cx-ai-sidebar-toggle]");
  const sidebarClosers = document.querySelectorAll("[data-cx-ai-sidebar-close]");
  const chatScroll = document.querySelector("[data-cx-ai-chat-scroll]");
  const deleteDialog = document.querySelector("[data-cx-ai-delete-dialog]");
  const deleteDialogTitle = deleteDialog?.querySelector("[data-cx-ai-delete-title]");
  const deleteCancel = deleteDialog?.querySelector("[data-cx-ai-delete-cancel]");
  const deleteConfirm = deleteDialog?.querySelector("[data-cx-ai-delete-confirm]");
  let pendingDeleteForm = null;
  const maxHeight = 176;

  const fitQuestion = () => {
    question.style.height = "auto";
    question.style.height = `${Math.min(question.scrollHeight, maxHeight)}px`;
    question.style.overflowY = question.scrollHeight > maxHeight ? "auto" : "hidden";
  };

  const fillQuestion = (prompt) => {
    question.value = String(prompt || "").trim().slice(0, Number(question.maxLength) || 500);
    fitQuestion();
    question.focus({ preventScroll: true });
    question.setSelectionRange(question.value.length, question.value.length);
  };

  document.addEventListener("click", async (event) => {
    const source = event.target instanceof Element ? event.target : null;
    const promptButton = source?.closest("[data-cx-ai-prompt]");
    if (promptButton instanceof HTMLElement) {
      fillQuestion(promptButton.dataset.cxAiPrompt);
      return;
    }

    const copyButton = source?.closest("[data-cx-ai-copy-answer]");
    if (!(copyButton instanceof HTMLButtonElement)) return;
    const result = copyButton.closest("[data-cx-ai-result]");
    const body = result?.querySelector(".cx-ai-answer")?.textContent?.trim() || "";
    const sectionNodes = [...(result?.querySelectorAll("[data-cx-ai-report-section]") || [])];
    const notices = [...(result?.querySelectorAll(".cx-ai-history-notice, [data-cx-ai-answer-notice]") || [])]
      .filter((notice) => !sectionNodes.length || !notice.closest("[data-cx-ai-report-section]"))
      .map((notice) => notice.textContent?.trim() || "")
      .filter(Boolean);
    const sections = sectionNodes.map((section) => {
      const heading = section.querySelector("[data-cx-ai-section-title]")?.textContent?.trim() || "";
      const state = section.querySelector("[data-cx-ai-section-status]")?.textContent?.trim() || "";
      const paragraphs = [...section.querySelectorAll("[data-cx-ai-section-copy]")]
        .map((block) => block.textContent?.trim() || "").filter(Boolean);
      const boundaries = [...section.querySelectorAll(".cx-ai-history-notice, [data-cx-ai-answer-notice]")]
        .map((notice) => notice.textContent?.trim() || "").filter(Boolean);
      const tables = [...section.querySelectorAll("[data-cx-ai-section-table]")].map((table) =>
        [...table.rows].map((row) => [...row.cells].map((cell) => cell.textContent?.trim() || "").join("\t")).join("\n"));
      return [heading, state, ...new Set(boundaries), ...paragraphs, ...tables].filter(Boolean).join("\n\n");
    });
    const answer = [...new Set(notices), body, ...sections].filter(Boolean).join("\n\n");
    const status = copyButton.parentElement?.querySelector(".cx-ai-copy-status");
    if (!body) return;
    try {
      await navigator.clipboard.writeText(answer);
      if (status) status.textContent = "已复制";
    } catch (_error) {
      if (status) status.textContent = "复制失败，请手动选择文本";
    }
    window.setTimeout(() => {
      if (status) status.textContent = "";
    }, 2200);
  });

  const setSidebarOpen = (open) => {
    page.classList.toggle("cx-ai-sidebar-open", open);
    if (sidebarToggle instanceof HTMLButtonElement) {
      sidebarToggle.setAttribute("aria-expanded", open ? "true" : "false");
    }
  };

  sidebarToggle?.addEventListener("click", () => {
    setSidebarOpen(!page.classList.contains("cx-ai-sidebar-open"));
  });
  sidebarClosers.forEach((closer) => closer.addEventListener("click", () => setSidebarOpen(false)));

  document.querySelectorAll("[data-cx-ai-delete-form]").forEach((deleteForm) => {
    if (!(deleteForm instanceof HTMLFormElement)) return;
    deleteForm.addEventListener("submit", (event) => {
      const confirmation = deleteForm.elements.namedItem("confirm_delete");
      if (confirmation instanceof HTMLInputElement && confirmation.value === "1") return;
      event.preventDefault();
      pendingDeleteForm = deleteForm;
      if (deleteDialogTitle) {
        deleteDialogTitle.textContent = deleteForm.dataset.conversationTitle || "这条对话";
      }
      if (deleteDialog instanceof HTMLDialogElement && typeof deleteDialog.showModal === "function") {
        deleteDialog.showModal();
        if (deleteCancel instanceof HTMLButtonElement) deleteCancel.focus();
        return;
      }
      if (window.confirm("永久删除这条对话及其中的全部问答记录？")) {
        if (confirmation instanceof HTMLInputElement) confirmation.value = "1";
        deleteForm.requestSubmit();
      }
    });
  });

  deleteCancel?.addEventListener("click", () => {
    if (deleteDialog instanceof HTMLDialogElement) deleteDialog.close();
    pendingDeleteForm = null;
  });
  deleteConfirm?.addEventListener("click", () => {
    if (!(pendingDeleteForm instanceof HTMLFormElement)) return;
    const confirmation = pendingDeleteForm.elements.namedItem("confirm_delete");
    if (!(confirmation instanceof HTMLInputElement)) return;
    confirmation.value = "1";
    if (deleteConfirm instanceof HTMLButtonElement) {
      deleteConfirm.disabled = true;
      deleteConfirm.textContent = "正在删除…";
    }
    pendingDeleteForm.requestSubmit();
  });
  deleteDialog?.addEventListener("close", () => {
    pendingDeleteForm = null;
    if (deleteConfirm instanceof HTMLButtonElement) {
      deleteConfirm.disabled = false;
      deleteConfirm.textContent = "永久删除";
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") setSidebarOpen(false);
  });

  question.addEventListener("input", fitQuestion);
  question.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
    event.preventDefault();
    if (typeof form.requestSubmit === "function") form.requestSubmit();
  });

  form.addEventListener("submit", (event) => {
    if (!question.value.trim()) {
      event.preventDefault();
      question.focus();
      return;
    }
    if (form.classList.contains("is-submitting")) {
      event.preventDefault();
      return;
    }
    form.classList.add("is-submitting");
    form.setAttribute("aria-busy", "true");
    question.readOnly = true;
    if (submitButton instanceof HTMLButtonElement) {
      submitButton.disabled = true;
      submitButton.setAttribute("aria-label", "正在查询");
    }
  });

  fitQuestion();

  if (chatScroll instanceof HTMLElement && document.querySelector("[data-cx-ai-message]")) {
    window.requestAnimationFrame(() => {
      chatScroll.scrollTop = chatScroll.scrollHeight;
    });
  }
})();
