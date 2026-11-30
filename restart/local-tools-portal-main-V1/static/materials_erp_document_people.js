/* Department suggestions never discard an explicitly chosen salesperson. */
(() => {
  'use strict';
  document.querySelectorAll('form').forEach(form => {
    const department = form.querySelector('[data-document-department]');
    const employee = form.querySelector('[data-document-employee]');
    if (!department || !employee) return;
    const hint = form.querySelector('[data-people-feedback]');
    const employeeLabel = employee.dataset.personLabel || '业务员';
    const departmentLabel = department.dataset.personLabel || '业务部门';
    function reconcile() {
      const selected = employee.selectedOptions[0];
      const assigned = selected?.dataset.departmentId || '';
      const conflict = assigned && assigned !== department.value;
      employee.setCustomValidity(conflict ? `${employeeLabel}不属于所选${departmentLabel}，请重新选择部门或人员。` : '');
      for (const option of employee.options) {
        const belongs = option.dataset.departmentId;
        option.hidden = !!(department.value && belongs && belongs !== department.value && !option.selected);
      }
      if (hint) hint.textContent = conflict
        ? `${employeeLabel}与${departmentLabel}不匹配，请重新选择。当前选择已保留。`
        : `选择${employeeLabel}可带入所属部门；已保存单据保留当时的部门和人员名称。`;
    }
    employee.addEventListener('change', () => {
      const assigned = employee.selectedOptions[0]?.dataset.departmentId;
      if (!department.value && assigned && Array.from(department.options).some(option => option.value === assigned)) {
        department.value = assigned;
        department.dispatchEvent(new Event('change', { bubbles: true }));
      }
      reconcile();
    });
    department.addEventListener('change', reconcile);
    reconcile();
  });
})();
