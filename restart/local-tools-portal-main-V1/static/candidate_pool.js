(() => {
  "use strict";

  const pageSizeSelect = document.querySelector("[data-candidate-page-size]");
  if (!(pageSizeSelect instanceof HTMLSelectElement)) {
    return;
  }

  pageSizeSelect.addEventListener("change", () => {
    const form = pageSizeSelect.form;
    if (!form) {
      return;
    }
    if (typeof form.requestSubmit === "function") {
      form.requestSubmit();
      return;
    }
    form.submit();
  });
})();
