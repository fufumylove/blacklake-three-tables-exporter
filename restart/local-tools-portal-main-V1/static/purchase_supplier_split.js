(() => {
  const mode = document.querySelector("[data-supplier-date-filter]");
  const field = document.querySelector("[data-supplier-date-field]");
  if (!mode || !field) return;
  const input = field.querySelector("input");
  const update = () => {
    const enabled = mode.value !== "all";
    field.hidden = !enabled;
    input.disabled = !enabled;
    input.required = enabled;
  };
  mode.addEventListener("change", update);
  window.addEventListener("pageshow", update);
  update();
})();
