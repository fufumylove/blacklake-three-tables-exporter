(() => {
  const form = document.querySelector('form[data-wecom-config]');
  if (!form) return;
  const picker = form.querySelector('[data-wecom-roster-file]');
  const status = form.querySelector('[data-wecom-roster-status]');
  let reading = false;
  let filled = false;
  const edited = new WeakSet();
  form.addEventListener('input', event => {
    if (event.target.matches('input[data-wecom-account-name]')) edited.add(event.target);
  });

  function validate(roster) {
    if (roster?.version !== 1 || !Array.isArray(roster.members) || !roster.members.length) {
      throw new Error('请选择 version 为 1 且含有 members 名单的 JSON 文件。');
    }
    for (const [index, row] of roster.members.entries()) {
      const name = row?.name;
      const id = row?.userid;
      if (typeof name !== 'string' || !name.trim() || name !== name.trim() || /[\u0000-\u001f\u007f]/u.test(name) ||
          typeof id !== 'string' || id !== id.trim() || !/^[A-Za-z0-9_.@-]{1,64}$/.test(id) || id.toLowerCase() === '@all') {
        throw new Error('名单第 ' + (index + 1) + ' 项姓名或 UserID 无效，请核对后再载入。');
      }
    }
  }

  function indexBy(rows, key) {
    const index = new Map();
    for (const row of rows) {
      const value = key(row);
      if (!index.has(value)) index.set(value, []);
      index.get(value).push(row);
    }
    return index;
  }

  function applyRoster(members) {
    const fields = Array.from(form.querySelectorAll('input[data-wecom-account-name]'));
    const accounts = indexBy(fields, f => f.dataset.wecomAccountName);
    const names = indexBy(members, m => m.name);
    const ids = indexBy(members, m => m.userid.toLowerCase());
    const owners = new Map();
    for (const field of fields) {
      // Respect both saved bindings and unsaved manual edits, including a pending removal.
      for (const value of [field.defaultValue, field.value]) {
        const key = value.trim().toLowerCase();
        if (!key) continue;
        if (!owners.has(key)) owners.set(key, new Set());
        owners.get(key).add(field);
      }
    }

    let added = 0, same = 0, missing = 0, conflicts = 0;
    const review = new Set();
    for (const member of members) {
      const key = member.userid.toLowerCase();
      const matches = accounts.get(member.name) || [];
      const field = matches[0];
      const reserved = owners.get(key);
      if (names.get(member.name).length !== 1 || ids.get(key).length !== 1 || matches.length > 1 ||
          (field && reserved && (reserved.size !== 1 || !reserved.has(field)))) {
        conflicts++;
        review.add(member.name);
      } else if (!field) {
        missing++;
        review.add(member.name);
      } else if (field.value.trim().toLowerCase() === key) {
        same++;
      } else if (field.value || field.defaultValue || edited.has(field)) {
        conflicts++;
        review.add(member.name);
      } else {
        field.value = member.userid;
        added++;
      }
    }
    filled = added > 0;
    const display = Array.from(review).slice(0, 10).join('、');
    status.textContent = '已填入 ' + added + ' 项，已一致 ' + same + ' 项，未匹配 ' + missing +
      ' 项，需核对 ' + conflicts + ' 项。' + (display ? '以下姓名未预填：' + display + (review.size > 10 ? '等。' : '。') : '') +
      (filled ? '预填尚未保存。如需更换名单，请先刷新页面。' : '本次未新增绑定。');
  }

  picker.addEventListener('change', async () => {
    const file = picker.files[0];
    if (!file || reading || filled) return;
    reading = true;
    picker.disabled = true;
    try {
      if (file.size > 1024 * 1024) {
        status.textContent = '名单不能超过 1 MB。';
        return;
      }
      let roster;
      try {
        roster = JSON.parse((await file.text()).replace(/^\uFEFF/, ''));
      } catch {
        status.textContent = '名单读取失败，请检查 JSON 文件后重试。';
        return;
      }
      validate(roster);
      applyRoster(roster.members);
    } catch (error) {
      status.textContent = error.message;
    } finally {
      reading = false;
      picker.value = '';
      picker.disabled = filled;
    }
  });
})();
