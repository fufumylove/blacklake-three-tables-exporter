(() => {
  const initializeProductImageCarousels = () => {
    document.querySelectorAll("[data-product-image-carousel]").forEach((carousel) => {
      const slides = Array.from(carousel.querySelectorAll("[data-product-image-slide]"));
      const previousButton = carousel.querySelector("[data-product-image-previous]");
      const nextButton = carousel.querySelector("[data-product-image-next]");
      const counter = carousel.querySelector("[data-product-image-count]");
      if (slides.length < 2 || !previousButton || !nextButton) return;

      let activeIndex = 0;
      let touchStartX = null;

      const showSlide = (requestedIndex) => {
        activeIndex = (requestedIndex + slides.length) % slides.length;
        slides.forEach((slide, index) => {
          const isActive = index === activeIndex;
          const image = slide.querySelector("img");
          if (isActive && image && !image.getAttribute("src") && image.dataset.src) {
            image.setAttribute("src", (globalThis.PortalMount?.url || (value => value))(image.dataset.src));
            delete image.dataset.src;
          }
          slide.hidden = !isActive;
          slide.classList.toggle("is-active", isActive);
          slide.setAttribute("aria-hidden", isActive ? "false" : "true");
        });
        if (counter) counter.textContent = `${activeIndex + 1} / ${slides.length}`;
      };

      previousButton.addEventListener("click", () => showSlide(activeIndex - 1));
      nextButton.addEventListener("click", () => showSlide(activeIndex + 1));
      carousel.addEventListener("keydown", (event) => {
        if (event.key === "ArrowLeft") {
          event.preventDefault();
          showSlide(activeIndex - 1);
        } else if (event.key === "ArrowRight") {
          event.preventDefault();
          showSlide(activeIndex + 1);
        }
      });
      carousel.addEventListener(
        "touchstart",
        (event) => {
          touchStartX = event.changedTouches[0]?.clientX ?? null;
        },
        { passive: true },
      );
      carousel.addEventListener(
        "touchend",
        (event) => {
          if (touchStartX === null) return;
          const touchEndX = event.changedTouches[0]?.clientX ?? touchStartX;
          const distance = touchEndX - touchStartX;
          touchStartX = null;
          if (Math.abs(distance) < 44) return;
          showSlide(activeIndex + (distance < 0 ? 1 : -1));
        },
        { passive: true },
      );
    });
  };

  const initializeProductEditors = () => {
    document.querySelectorAll("[data-product-editor]").forEach((editor) => {
      const content = editor.querySelector("[data-product-editor-content]");
      if (!content) return;

      const loadEditor = async () => {
        if (editor.dataset.loaded === "true" || editor.dataset.loading === "true") return;
        editor.dataset.loading = "true";
        content.innerHTML = '<p class="product-editor-loading">正在加载编辑表单…</p>';
        try {
          const response = await fetch((globalThis.PortalMount?.request || (value => value))(editor.dataset.editorUrl), {
            credentials: "same-origin",
            headers: { "X-Requested-With": "fetch" },
          });
          if (!response.ok || response.redirected) throw new Error("editor request failed");
          content.innerHTML = await response.text();
          editor.dataset.loaded = "true";
          if (window.lucide?.createIcons) window.lucide.createIcons();
        } catch (_error) {
          content.innerHTML = '<p class="product-editor-error">编辑表单加载失败，请检查网络后重试。</p><button class="tool-link ghost-link" type="button" data-product-editor-retry>重新加载</button>';
          content.querySelector("[data-product-editor-retry]")?.addEventListener("click", loadEditor, { once: true });
        } finally {
          delete editor.dataset.loading;
        }
      };

      editor.addEventListener("toggle", () => {
        if (editor.open) loadEditor();
      });
    });
  };

  const initializeProductLibrary = () => {
    initializeProductImageCarousels();
    initializeProductEditors();
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initializeProductLibrary, { once: true });
  } else {
    initializeProductLibrary();
  }
})();
