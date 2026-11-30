/* URL boundary for a portal mounted below a company website. API payloads keep
   their canonical paths; browser requests and navigation add the prefix once. */
(() => {
  "use strict";
  const prefix = document.querySelector('meta[name="portal-path-prefix"]')?.content || "";
  if (!/^\/[a-z][a-z0-9_-]*$/.test(prefix)) return;
  const NativeURL = URL;
  const canonicalPaths = new Set(JSON.parse(document.querySelector('meta[name="portal-canonical-tool-paths"]')?.content || "[]"));
  const origin = window.location.origin;
  const strip = path => path === prefix ? "/" : path.startsWith(prefix + "/") ? path.slice(prefix.length) : path;
  const canonical = value => {
    const parsed = new NativeURL(value, window.location.href);
    if (parsed.origin === origin) parsed.pathname = strip(parsed.pathname);
    return parsed;
  };
  const url = value => {
    if (typeof value !== "string" && !(value instanceof NativeURL)) return value;
    const raw = String(value);
    if (!raw || raw.startsWith("#") || raw.startsWith("//")) return value;
    let parsed;
    try { parsed = new NativeURL(raw, window.location.href); } catch { return value; }
    if (parsed.origin !== origin || !["https:", "http:"].includes(parsed.protocol)) return value;
    if (canonicalPaths.has(parsed.pathname) || (parsed.pathname !== prefix && !parsed.pathname.startsWith(prefix + "/"))) {
      parsed.pathname = prefix + parsed.pathname;
    }
    return parsed.href;
  };
  const request = value => {
    if (typeof Request !== "undefined" && value instanceof Request) {
      const target = url(value.url);
      return target === value.url ? value : new Request(target, value);
    }
    return url(value);
  };
  class CanonicalURL extends NativeURL {
    constructor(value, base) {
      super(value, base);
      if (this.origin === origin && !canonicalPaths.has(this.pathname)) this.pathname = strip(this.pathname);
    }
  }
  globalThis.PortalMount = Object.freeze({
    url, request, canonical, URL: CanonicalURL,
    get pathname() { return strip(window.location.pathname); },
  });
  // Links inserted by legacy HTML fragments still need a browser-facing URL.
  // Keep the original click/submit action, modifiers, download and target behavior.
  for (const event of ["click", "auxclick"]) {
    document.addEventListener(event, e => {
      const anchor = e.target?.closest?.("a[href]");
      if (anchor) anchor.setAttribute("href", url(anchor.getAttribute("href")));
    }, true);
  }
  document.addEventListener("submit", e => {
    if (!(e.target instanceof HTMLFormElement)) return;
    // Named controls (for example name="action") shadow form DOM properties.
    const action = e.target.getAttribute("action") || window.location.href;
    e.target.setAttribute("action", url(action));
  }, true);
})();
