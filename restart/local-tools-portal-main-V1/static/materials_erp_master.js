(() => {
  'use strict';
  const editor = document.getElementById('master-edit');
  const action = document.querySelector('#master-state button');
  if (!editor || !action) return;
  const changed = () => {
    action.disabled = true;
    document.getElementById('master-unsaved').hidden = false;
  };
  editor.addEventListener('input', changed);
  editor.addEventListener('change', changed);
})();
