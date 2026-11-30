(() => {
  "use strict";
  let busy = false;
  const node = (tag, text, className) => {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  };
  function inline(parent, text) {
    const pattern = /\[([^\]\n]+)\]\(([^\s)]+)\)|\*\*([^*\n]+)\*\*/g;
    let cursor = 0;
    for (const match of text.matchAll(pattern)) {
      parent.append(document.createTextNode(text.slice(cursor, match.index)));
      if (match[3]) { const strong = node("strong"); inline(strong, match[3]); parent.append(strong); }
      else {
        let safe = false;
        try {
          const url = new (globalThis.PortalMount?.URL || URL)(match[2], location.origin);
          safe = ["https:", "http:"].includes(url.protocol) && !url.username && !url.password;
        } catch (_) { /* Invalid links remain ordinary text. */ }
        if (safe) {
          const link = node("a", match[1]);
          link.setAttribute("href", (globalThis.PortalMount?.url || (value => value))(match[2]));
          link.rel = "noopener noreferrer";
          parent.append(link);
        } else parent.append(document.createTextNode(match[0]));
      }
      cursor = match.index + match[0].length;
    }
    parent.append(document.createTextNode(text.slice(cursor)));
  }
  function render(element, text) {
    element.replaceChildren();
    const lines = text.split("\n");
    for (let index = 0; index < lines.length; index++) {
      const line = lines[index];
      if (line.trim().startsWith("```") ) {
        const code = [];
        while (++index < lines.length && !lines[index].trim().startsWith("```")) code.push(lines[index]);
        const pre = node("pre"); pre.append(node("code", code.join("\n"))); element.append(pre);
      } else if (line.includes("|") && /^\s*\|?\s*:?-{3,}/.test(lines[index + 1] || "")) {
        const table = node("table");
        const cells = value => value.trim().replace(/^\||\|$/g, "").split("|");
        const header = node("tr"); cells(line).forEach(value => { const cell = node("th"); inline(cell, value.trim()); header.append(cell); });
        const head = node("thead"); head.append(header); table.append(head);
        const body = node("tbody"); index++;
        while (index + 1 < lines.length && lines[index + 1].includes("|")) {
          const row = node("tr"); cells(lines[++index]).forEach(value => { const cell = node("td"); inline(cell, value.trim()); row.append(cell); }); body.append(row);
        }
        table.append(body); const wrap = node("div", undefined, "assistant-table-scroll"); wrap.append(table); element.append(wrap);
      } else {
        const heading = /^(#{1,6})\s+(.+)$/.exec(line);
        const block = node(heading ? "h4" : "div");
        inline(block, heading ? heading[2] : (line || "\u00a0")); element.append(block);
      }
    }
  }
  document.querySelectorAll("[data-chat-answer]").forEach(element => render(element, element.textContent));
  document.querySelectorAll("[data-chat-form]").forEach(form => {
    if (!(window.fetch && window.ReadableStream)) return;
    form.addEventListener("submit", async event => {
      event.preventDefault();
      const input = form.querySelector('[name="message"]');
      if (busy || !input.value.trim()) return;
      busy = true;
      const original = input.value;
      const formData = new FormData(form);
      const controls = [...document.querySelectorAll('[data-chat-form] button[type="submit"], [data-chat-reset] button, [data-fill-prompt], .assistant-file-guide-form button')];
      controls.forEach(button => button.disabled = true);
      form.setAttribute("aria-busy", "true"); input.readOnly = true;
      const transcript = document.querySelector(".employee-chat-transcript");
      const output = node("section", undefined, "assistant-live-answer");
      const status = node("div", "正在连接问答服务…", "assistant-live-status");
      status.setAttribute("role", "status"); status.setAttribute("aria-live", "polite");
      const answer = node("div", "", "employee-message-bubble assistant-answer-content");
      const question = node("div", original, "assistant-live-question");
      output.append(question, status, answer);
      if (transcript) { transcript.querySelector(".employee-empty-state")?.remove(); transcript.append(output); }
      else form.after(output);
      let text = "", completed = false, buffer = "";
      let reader;
      try {
        const response = await fetch((globalThis.PortalMount?.request || (value => value))(form.action), {
          method: "POST", body: formData, credentials: "same-origin",
          headers: {"Accept": "text/event-stream"},
        });
        if (!response.ok || !response.headers.get("Content-Type")?.includes("text/event-stream")) {
          let message = "页面或登录状态已变化，请刷新后重试。输入内容已保留。";
          if (response.headers.get("Content-Type")?.includes("application/json")) message = (await response.json()).error || message;
          throw new Error(message);
        }
        reader = response.body.getReader(); const decoder = new TextDecoder();
        while (true) {
          const chunk = await reader.read();
          if (chunk.done) break;
          buffer += decoder.decode(chunk.value, {stream: true});
          let boundary;
          while ((boundary = buffer.indexOf("\n\n")) >= 0) {
            const frame = buffer.slice(0, boundary); buffer = buffer.slice(boundary + 2);
            if (!frame.startsWith("data: ")) continue;
            const data = JSON.parse(frame.slice(6));
            if (data.event === "error") throw new Error(data.message);
            if (data.event === "status") status.textContent = data.message;
            if (data.event === "delta") { text += data.text; answer.textContent = text; status.textContent = "正在回答…"; }
            if (data.event === "done") {
              completed = true; text = data.answer; render(answer, text);
              status.textContent = "回答完成"; input.value = "";
              const copy = node("button", "复制回答", "employee-ghost-button"); copy.type = "button";
              copy.addEventListener("click", async () => {
                try { await navigator.clipboard.writeText(text); copy.textContent = "已复制"; }
                catch (_) { copy.textContent = "请选中文字复制"; }
              }); output.append(copy);
              // The server sends done only after saving the complete answer.
              // Transport cleanup cannot turn that committed result into a failure.
              return;
            }
          }
        }
        if (!completed) throw new Error("连接中断，当前片段尚未确认完成。输入内容已保留，可重试。 ");
      } catch (error) {
        status.textContent = error.message || "回答失败，请稍后重试。";
        status.classList.add("is-error"); if (!completed) input.value = original;
        output.setAttribute("data-incomplete", "true");
      } finally {
        if (reader) { try { await reader.cancel(); } catch (_) {} }
        busy = false; controls.forEach(button => button.disabled = false);
        form.removeAttribute("aria-busy"); input.readOnly = false; input.focus();
      }
    });
  });
})();
