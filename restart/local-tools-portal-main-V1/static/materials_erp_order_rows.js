/* Stable new-row keys keep edits and error feedback attached to the same row. */
(() => {
  const editor = document.querySelector('[data-order-row-editor]');
  if (!editor) return;
  const body = editor.querySelector('[data-order-lines]');
  const add = editor.querySelector('[data-add-order-row]');
  const template = editor.querySelector('[data-order-row-template]');
  if (!body || !add || !template) return;
  const limit = Number(editor.dataset.maxLines);
  let sequence = Math.max(0, ...Array.from(body.querySelectorAll('[data-new-order-row]'), row =>
    Number(row.dataset.newOrderRow.slice(3))));
  function update() {
    const saved = body.querySelectorAll('[data-saved-order-row]').length;
    const removed = body.querySelectorAll('[name="remove"]:checked').length;
    const added = body.querySelectorAll('[data-new-order-row]').length;
    const remaining = saved - removed + added;
    add.disabled = remaining >= limit;
    editor.querySelector('[data-order-row-count]').textContent =
      `已保存 ${saved} 行 · 待删除 ${removed} 行 · 新增输入 ${added} 行（空白行不保存） · 最多 ${limit} 行`;
  }
  add.addEventListener('click', () => {
    if (add.disabled) return;
    const fragment = template.content.cloneNode(true);
    const key = `new${++sequence}`;
    const row = fragment.querySelector('tr');
    row.dataset.newOrderRow = key;
    row.querySelectorAll('[name], [aria-label]').forEach(field => {
      for (const name of ['name', 'aria-label']) {
        if (field.hasAttribute(name)) field.setAttribute(name, field.getAttribute(name)
          .replaceAll('__KEY__', key).replaceAll('__ROW__', String(sequence)));
      }
    });
    body.append(fragment);
    update();
    editor.dispatchEvent(new Event('change', {bubbles: true}));
    row.querySelector('select, input:not([type="hidden"])').focus();
  });
  body.addEventListener('click', event => {
    const remove = event.target.closest('[data-remove-order-row]');
    if (!remove) return;
    remove.closest('[data-new-order-row]').remove();
    update();
    editor.dispatchEvent(new Event('change', {bubbles: true}));
    add.focus();
  });
  body.addEventListener('change', update);
  update();
})();
