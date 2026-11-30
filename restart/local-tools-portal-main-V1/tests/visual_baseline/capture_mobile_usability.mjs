import { spawnSync } from "node:child_process";
import fs from "node:fs/promises";
import fsSync from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(scriptDir, "../..");
const baseUrl = (process.env.MOBILE_UI_BASE_URL || "http://127.0.0.1:8878").replace(/\/+$/, "");
const outputRoot = path.resolve(
  repoRoot,
  process.env.MOBILE_UI_OUT || "output/playwright/mobile-usability",
);
const adminUser = process.env.MOBILE_UI_ADMIN_USER || "mobile_ui_admin";
const adminPassword = process.env.MOBILE_UI_ADMIN_PASSWORD || "mobile-ui-test-password";
const sessionName = process.env.PLAYWRIGHT_CLI_SESSION || `mobile-usability-${Date.now()}`;
const codeHome = process.env.CODEX_HOME || path.join(os.homedir(), ".codex");
const pwcli = process.env.PWCLI || path.join(codeHome, "skills/playwright/scripts/playwright_cli.sh");
const viewport = {
  width: Math.min(Math.max(Number.parseInt(process.env.MOBILE_UI_VIEWPORT_WIDTH || "390", 10) || 390, 320), 2560),
  height: Math.min(Math.max(Number.parseInt(process.env.MOBILE_UI_VIEWPORT_HEIGHT || "844", 10) || 844, 480), 1600),
};

const excludedFamilies = new Set(
  (process.env.MOBILE_UI_EXCLUDE_FAMILIES || "")
    .split(",")
    .map((value) => value.trim())
    .filter(Boolean),
);
const allStaticTargets = [
  { family: "首页", name: "home", path: "/" },
  { family: "部门", name: "department_purchase", path: "/departments/purchase" },
  { family: "账户", name: "account_workbench", path: "/account/workbench" },
  { family: "账户", name: "account_history", path: "/account/history" },
  { family: "账户", name: "account_password", path: "/account/password" },
  { family: "AI", name: "assistant", path: "/tools/assistant" },
  { family: "AI", name: "sales_email_agent", path: "/tools/sales_email_agent" },
  {
    family: "AI",
    name: "quality_checklist_spec_agent",
    path: "/tools/quality_checklist_spec_agent",
  },
  {
    family: "AI",
    name: "quality_translation_agent",
    path: "/tools/quality_translation_agent",
    requirePrimaryAboveFold: true,
  },
  {
    family: "标准工具",
    name: "standard_customs",
    path: "/tools/customs",
    requirePrimaryAboveFold: true,
  },
  { family: "产品库", name: "product_library", path: "/product-library" },
  { family: "ERP", name: "materials_erp", path: "/materials-erp" },
  { family: "Brainstorm", name: "design_brainstorm", path: "/design-brainstorm" },
  { family: "包装", name: "packaging_approval", path: "/packaging-approval" },
  { family: "畅想", name: "changxiang", path: "/changxiang" },
  { family: "专用工具", name: "purchase_inbound", path: "/tools/purchase_inbound" },
  { family: "专用工具", name: "purchase_supplier_map", path: "/tools/purchase_supplier_map" },
  { family: "专用工具", name: "label_splitter", path: "/tools/label_splitter" },
  { family: "专用工具", name: "inspection_spot_report", path: "/tools/inspection_spot_report" },
  { family: "专用工具", name: "inspection_spot_auditors", path: "/tools/inspection_spot_auditors" },
  { family: "专用工具", name: "ecosurety_components", path: "/tools/ecosurety-components" },
];
const staticTargets = allStaticTargets.filter((target) => !excludedFamilies.has(target.family));

function displayPath(targetPath) {
  const relativePath = path.relative(repoRoot, targetPath);
  if (!relativePath.startsWith("..") && !path.isAbsolute(relativePath)) {
    return relativePath || ".";
  }
  return targetPath;
}

function runPwcli(args, { raw = false, allowFailure = false } = {}) {
  const finalArgs = raw ? ["--raw", ...args] : args;
  const result = spawnSync(pwcli, finalArgs, {
    cwd: outputRoot,
    env: {
      ...process.env,
      PLAYWRIGHT_CLI_SESSION: sessionName,
    },
    encoding: "utf8",
    maxBuffer: 20 * 1024 * 1024,
  });
  if (result.status !== 0 && !allowFailure) {
    const details = [result.stdout, result.stderr].filter(Boolean).join("\n").trim();
    throw new Error(`playwright-cli ${finalArgs.join(" ")} failed\n${details}`);
  }
  return {
    status: result.status,
    stdout: result.stdout.trim(),
    stderr: result.stderr.trim(),
  };
}

function assertPrerequisites() {
  if (!fsSync.existsSync(pwcli)) {
    throw new Error(`Playwright CLI wrapper not found: ${pwcli}`);
  }
  const npxCheck = spawnSync("npx", ["--version"], { encoding: "utf8" });
  if (npxCheck.status !== 0) {
    throw new Error("npx is required for the bundled Playwright CLI wrapper.");
  }
}

function buildRunnerSource() {
  return `async page => {
  const baseUrl = ${JSON.stringify(baseUrl)};
  const outputRoot = ${JSON.stringify(outputRoot)};
  const outputRootDisplay = ${JSON.stringify(displayPath(outputRoot))};
  const adminUser = ${JSON.stringify(adminUser)};
  const adminPassword = ${JSON.stringify(adminPassword)};
  const targets = ${JSON.stringify(staticTargets, null, 2)};
  const viewport = ${JSON.stringify(viewport)};
  const currentErrors = [];

  page.on("console", (message) => {
    if (message.type() === "error") currentErrors.push(message.text());
  });
  page.on("pageerror", (error) => currentErrors.push(error.message));

  async function settle() {
    await page.waitForLoadState("networkidle", { timeout: 6000 }).catch(() => {});
    await page.waitForTimeout(450);
  }

  async function gotoPath(targetPath) {
    const response = await page.goto(baseUrl + targetPath, { waitUntil: "domcontentloaded" });
    await settle();
    return response;
  }

  async function submitVisibleForm() {
    await Promise.all([
      page.waitForNavigation({ waitUntil: "domcontentloaded", timeout: 8000 }).catch(() => {}),
      page.locator('button[type="submit"]:visible').first().click(),
    ]);
    await settle();
  }

  async function ensureAdmin() {
    await gotoPath("/setup-admin");
    if (page.url().includes("/setup-admin")) {
      await page.fill('input[name="username"]', adminUser);
      await page.fill('input[name="display_name"]', "Mobile UI Admin").catch(() => {});
      await page.fill('input[name="job_title"]', "UI smoke test").catch(() => {});
      await page.fill('input[name="password"]', adminPassword);
      await page.fill('input[name="password_confirm"]', adminPassword);
      await submitVisibleForm();
      return;
    }
    await gotoPath("/login");
    if (page.url().includes("/login")) {
      await page.fill('input[name="username"]', adminUser);
      await page.fill('input[name="password"]', adminPassword);
      await submitVisibleForm();
    }
  }

  async function captureLogin() {
    await gotoPath("/logout");
    const response = await gotoPath("/login");
    const screenshotPath = outputRoot + "/login.png";
    const screenshot = outputRootDisplay + "/login.png";
    await page.screenshot({ path: screenshotPath, fullPage: false });
    const audit = await auditViewport();
    const result = {
      family: "登录",
      name: "login",
      path: "/login",
      finalUrl: page.url(),
      status: response ? response.status() : null,
      title: await page.title(),
      screenshot,
      ...audit,
      consoleErrors: currentErrors.splice(0),
    };
    await page.fill('input[name="username"]', adminUser);
    await page.fill('input[name="password"]', adminPassword);
    await submitVisibleForm();
    return result;
  }

  async function discoverTargets() {
    await gotoPath("/");
    const links = await page.locator("a[href]").evaluateAll((nodes) => nodes.map((node) => ({
      href: node.getAttribute("href") || "",
      text: (node.textContent || "").replace(/\\s+/g, " ").trim(),
    })));
    const adminLink = links.find((item) => /^\\/portal-admin-[^/]+(?:\\/users)?\\/?$/.test(item.href));
    const salaryLink = links.find((item) => item.href.startsWith("/script-tools/") && item.text.includes("工资核算"));
    const scriptLink = links.find((item) => item.href.startsWith("/script-tools/") && item.href !== salaryLink?.href);
    if (salaryLink) {
      targets.push({ family: "工资", name: "salary_reconcile", path: salaryLink.href });
    }
    if (scriptLink) {
      targets.push({ family: "标准工具", name: "script_tool", path: scriptLink.href });
    }
    if (adminLink) {
      const adminBase = adminLink.href.match(/^(\\/portal-admin-[^/]+)/)?.[1] || "";
      for (const suffix of ["", "/maintenance", "/users", "/uploads", "/ai", "/usage", "/storage", "/packaging-approval", "/tools", "/usage/dingtalk-dashboard"]) {
        targets.push({
          family: "后台",
          name: "admin" + (suffix ? suffix.replaceAll("/", "_").replaceAll("-", "_") : "_home"),
          path: adminBase + suffix,
        });
      }
    }
    return { adminBase: adminLink?.href || "", salaryPath: salaryLink?.href || "", scriptPath: scriptLink?.href || "" };
  }

  async function auditViewport() {
    return page.evaluate(() => {
      const viewportWidth = window.innerWidth;
      const viewportHeight = window.innerHeight;
      const docWidth = Math.max(document.documentElement.scrollWidth, document.body?.scrollWidth || 0);
      const actionableSelector = 'a[href], button:not([disabled]), input:not([type="hidden"]):not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [role="button"]:not([aria-disabled="true"])';
      const nodes = [...document.querySelectorAll(actionableSelector)];

      function isRendered(node) {
        const closedDetails = node.closest("details:not([open])");
        if (closedDetails && !node.matches("summary") && !node.closest("summary")) return false;
        const style = getComputedStyle(node);
        const rect = node.getBoundingClientRect();
        return style.display !== "none" && style.visibility !== "hidden" && style.pointerEvents !== "none" && rect.width > 0 && rect.height > 0;
      }

      function isInFirstViewport(node) {
        const rect = node.getBoundingClientRect();
        return rect.bottom > 0 && rect.top < viewportHeight && rect.right > 0 && rect.left < viewportWidth;
      }

      function hasHorizontalScroller(node) {
        let parent = node.parentElement;
        while (parent && parent !== document.body) {
          const style = getComputedStyle(parent);
          if (["auto", "scroll"].includes(style.overflowX) && parent.scrollWidth > parent.clientWidth + 1) return true;
          parent = parent.parentElement;
        }
        return false;
      }

      const rendered = nodes.filter(isRendered);
      const firstViewport = rendered.filter(isInFirstViewport);
      const usable = firstViewport.filter((node) => {
        const rect = node.getBoundingClientRect();
        return rect.width >= 32 && rect.height >= 32;
      });
      const clipped = firstViewport.filter((node) => {
        const rect = node.getBoundingClientRect();
        return (rect.left < -1 || rect.right > viewportWidth + 1) && !hasHorizontalScroller(node);
      });
      const primarySelectors = [
        ".standard-tool-form .tool-button",
        ".tool-zone .tool-button[type=submit]",
        ".primary-action",
        "main button[type=submit]",
        "main input[type=submit]",
        "button[type=submit]",
        "input[type=submit]",
      ];
      const primary = primarySelectors.map((selector) => document.querySelector(selector)).find((node) => node && isRendered(node)) || null;
      const primaryRect = primary && isRendered(primary) ? primary.getBoundingClientRect() : null;
      const primaryOcclusions = primaryRect ? [
        [primaryRect.left + 8, primaryRect.top + 8],
        [primaryRect.right - 8, primaryRect.top + 8],
        [primaryRect.left + 8, primaryRect.bottom - 8],
        [primaryRect.right - 8, primaryRect.bottom - 8],
        [primaryRect.left + primaryRect.width / 2, primaryRect.top + primaryRect.height / 2],
      ].flatMap(([x, y]) => {
        const topNode = document.elementFromPoint(x, y);
        if (!topNode || topNode === primary || primary.contains(topNode)) return [];
        return [{
          x: Math.round(x),
          y: Math.round(y),
          tag: topNode.tagName.toLowerCase(),
          className: typeof topNode.className === "string" ? topNode.className.slice(0, 120) : "",
        }];
      }) : [];
      const bodyText = (document.body?.innerText || "").replace(/\\s+/g, " ").trim();

      return {
        viewportWidth,
        viewportHeight,
        scrollY: Math.round(window.scrollY),
        documentScrollWidth: docWidth,
        overflowPx: Math.max(0, docWidth - viewportWidth),
        bodyTextLength: bodyText.length,
        firstViewportActionCount: firstViewport.length,
        usableFirstViewportActionCount: usable.length,
        clippedActionCount: clipped.length,
        clippedActions: clipped.slice(0, 5).map((node) => {
          const rect = node.getBoundingClientRect();
          return {
            tag: node.tagName.toLowerCase(),
            text: (node.textContent || node.value || node.getAttribute("aria-label") || "").replace(/\\s+/g, " ").trim().slice(0, 80),
            className: typeof node.className === "string" ? node.className.slice(0, 120) : "",
            left: Math.round(rect.left),
            right: Math.round(rect.right),
            width: Math.round(rect.width),
          };
        }),
        primaryAction: primaryRect ? {
          text: (primary.textContent || primary.value || "").replace(/\\s+/g, " ").trim().slice(0, 80),
          top: Math.round(primaryRect.top),
          bottom: Math.round(primaryRect.bottom),
          width: Math.round(primaryRect.width),
          height: Math.round(primaryRect.height),
          startsInFirstViewport: primaryRect.top < viewportHeight && primaryRect.bottom > 0,
          fullyInFirstViewport: primaryRect.top >= 0 && primaryRect.bottom <= viewportHeight,
          unobscured: primaryOcclusions.length === 0,
          occlusions: primaryOcclusions,
        } : null,
      };
    });
  }

  async function safeInteractionProbe() {
    const summary = page.locator("details > summary:visible").first();
    if (await summary.count()) {
      const details = summary.locator("xpath=..");
      const before = await details.evaluate((node) => node.open);
      await summary.click();
      const after = await details.evaluate((node) => node.open);
      await summary.click();
      return { type: "details-toggle", passed: before !== after };
    }
    const focusable = page.locator('a[href]:visible, button:not([disabled]):visible, input:not([type="hidden"]):not([disabled]):visible').first();
    if (await focusable.count()) {
      await focusable.focus();
      const focused = await focusable.evaluate((node) => document.activeElement === node);
      return { type: "focus", passed: focused };
    }
    return { type: "none", passed: false };
  }

  await page.setViewportSize(viewport);
  await ensureAdmin();
  const loginResult = await captureLogin();
  const discovered = await discoverTargets();
  const results = [loginResult];

  for (const target of targets) {
    currentErrors.splice(0);
    const response = await gotoPath(target.path);
    const audit = await auditViewport();
    const screenshotPath = outputRoot + "/" + target.name + ".png";
    const screenshot = outputRootDisplay + "/" + target.name + ".png";
    await page.screenshot({ path: screenshotPath, fullPage: false });
    const interaction = await safeInteractionProbe();
    results.push({
      ...target,
      finalUrl: page.url(),
      status: response ? response.status() : null,
      title: await page.title(),
      screenshot,
      ...audit,
      interaction,
      consoleErrors: currentErrors.splice(0),
    });
  }

  const failures = [];
  for (const result of results) {
    if (!result.status || result.status >= 400) failures.push(result.name + ": HTTP " + result.status);
    if (result.finalUrl.includes("/login") && result.name !== "login") failures.push(result.name + ": redirected to login");
    if (result.overflowPx > 1) failures.push(result.name + ": document overflow " + result.overflowPx + "px");
    if (result.bodyTextLength < 20) failures.push(result.name + ": empty or incomplete body");
    if (result.usableFirstViewportActionCount < 1) failures.push(result.name + ": no usable first-viewport action");
    if (result.clippedActionCount > 0) failures.push(result.name + ": " + result.clippedActionCount + " clipped action(s)");
    if (result.consoleErrors.length > 0) failures.push(result.name + ": " + result.consoleErrors.length + " console error(s)");
    if (result.interaction && !result.interaction.passed) failures.push(result.name + ": interaction probe failed");
    if (result.requirePrimaryAboveFold && !result.primaryAction?.fullyInFirstViewport) failures.push(result.name + ": primary CTA not fully visible in first viewport");
    if (result.requirePrimaryAboveFold && !result.primaryAction?.unobscured) failures.push(result.name + ": primary CTA is obscured by another element");
  }

  return {
    generatedAt: new Date().toISOString(),
    baseUrl,
    outputRoot: outputRootDisplay,
    viewport,
    sessionName: ${JSON.stringify(sessionName)},
    discovered,
    pages: results,
    failures,
  };
}`;
}

async function main() {
  assertPrerequisites();
  await fs.mkdir(outputRoot, { recursive: true });
  const runnerPath = path.join(outputRoot, ".mobile-usability-runner.js");
  await fs.writeFile(runnerPath, buildRunnerSource(), "utf8");

  try {
    runPwcli(["open", "about:blank"]);
    const result = runPwcli(["run-code", `--filename=${runnerPath}`], { raw: true });
    const manifest = JSON.parse(result.stdout);
    await fs.writeFile(path.join(outputRoot, "manifest.json"), JSON.stringify(manifest, null, 2), "utf8");
    console.log(`Audited ${manifest.pages.length} mobile routes at ${manifest.viewport.width}x${manifest.viewport.height}.`);
    console.log(`Manifest: ${displayPath(path.join(outputRoot, "manifest.json"))}`);
    if (manifest.failures.length) {
      for (const failure of manifest.failures) console.error(`- ${failure}`);
      process.exitCode = 1;
    }
  } finally {
    runPwcli(["close"], { allowFailure: true });
  }
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
