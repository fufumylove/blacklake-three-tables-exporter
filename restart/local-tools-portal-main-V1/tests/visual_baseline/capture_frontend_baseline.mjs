import { spawnSync } from "node:child_process";
import fs from "node:fs/promises";
import fsSync from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(scriptDir, "../..");
const baseUrl = (process.env.FRONTEND_BASE_URL || "http://127.0.0.1:8765").replace(/\/+$/, "");
const outputRoot = path.resolve(repoRoot, process.env.FRONTEND_BASELINE_OUT || "output/playwright/frontend-baseline");
const outputRootDisplay = displayPath(outputRoot);
const adminUser = process.env.FRONTEND_ADMIN_USER || "baseline_admin";
const adminPassword = process.env.FRONTEND_ADMIN_PASSWORD || "baseline-password-20260616";
const sessionName = process.env.PLAYWRIGHT_CLI_SESSION || `frontend-baseline-${Date.now()}`;
const codeHome = process.env.CODEX_HOME || path.join(os.homedir(), ".codex");
const pwcli = process.env.PWCLI || path.join(codeHome, "skills/playwright/scripts/playwright_cli.sh");

const pages = [
  { name: "home", path: "/" },
  { name: "purchase_department", path: "/departments/purchase" },
  { name: "customs_tool", path: "/tools/customs" },
  { name: "ecosurety_components", path: "/tools/ecosurety_components" },
  { name: "design_brainstorm", path: "/design-brainstorm" },
];

const viewports = [
  { name: "desktop", width: 1440, height: 1000 },
  { name: "mobile", width: 390, height: 844 },
];

function displayPath(targetPath) {
  const relativePath = path.relative(repoRoot, targetPath);
  if (!relativePath.startsWith("..") && !path.isAbsolute(relativePath)) {
    return relativePath || ".";
  }
  return targetPath;
}

async function ensureDir(dir) {
  await fs.mkdir(dir, { recursive: true });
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

function runPwcli(args, { raw = false, allowFailure = false } = {}) {
  const finalArgs = raw ? ["--raw", ...args] : args;
  const result = spawnSync(pwcli, finalArgs, {
    cwd: outputRoot,
    env: {
      ...process.env,
      PLAYWRIGHT_CLI_SESSION: sessionName,
    },
    encoding: "utf8",
    maxBuffer: 10 * 1024 * 1024,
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

function buildTargets() {
  const targets = [];
  for (const viewport of viewports) {
    for (const item of pages) {
      const screenshotName = `${item.name}-${viewport.name}.png`;
      const screenshotPath = path.join(outputRoot, screenshotName);
      targets.push({
        name: item.name,
        path: item.path,
        viewport: viewport.name,
        size: { width: viewport.width, height: viewport.height },
        screenshotPath,
        screenshot: displayPath(screenshotPath),
      });
    }
  }
  return targets;
}

function buildRunnerSource(targets) {
  return `async page => {
  const baseUrl = ${JSON.stringify(baseUrl)};
  const adminUser = ${JSON.stringify(adminUser)};
  const adminPassword = ${JSON.stringify(adminPassword)};
  const outputRoot = ${JSON.stringify(outputRootDisplay)};
  const targets = ${JSON.stringify(targets, null, 2)};
  const consoleErrors = [];
  const consoleWarnings = [];
  const requestFailures = [];
  const externalRequests = [];
  const schemeEnd = baseUrl.indexOf("://");
  const firstPathSlash = schemeEnd >= 0 ? baseUrl.indexOf("/", schemeEnd + 3) : -1;
  const baseOrigin = firstPathSlash >= 0 ? baseUrl.slice(0, firstPathSlash) : baseUrl;

  function isSameOrigin(requestUrl) {
    return requestUrl === baseOrigin || requestUrl.startsWith(baseOrigin + "/");
  }

  await page.route("**/*", async (route) => {
    const requestUrl = route.request().url();
    if ((requestUrl.startsWith("http://") || requestUrl.startsWith("https://")) && !isSameOrigin(requestUrl)) {
      externalRequests.push(requestUrl);
      await route.abort("blockedbyclient");
      return;
    }
    await route.continue();
  });

  page.on("console", (message) => {
    if (message.type() === "error") {
      consoleErrors.push(message.text());
    } else if (message.type() === "warning") {
      consoleWarnings.push(message.text());
    }
  });
  page.on("pageerror", (error) => {
    consoleErrors.push(error.message);
  });
  page.on("requestfailed", (request) => {
    if (isSameOrigin(request.url())) {
      requestFailures.push(request.url() + ": " + (request.failure()?.errorText || "unknown error"));
    }
  });

  async function settle() {
    await page.waitForLoadState("networkidle", { timeout: 8000 }).catch(() => {});
    await page.waitForTimeout(500);
  }

  async function gotoPath(targetPath) {
    const url = targetPath.startsWith("/") ? baseUrl + targetPath : baseUrl + "/" + targetPath;
    const response = await page.goto(url, { waitUntil: "domcontentloaded" });
    await settle();
    return response;
  }

  async function submitForm() {
    await Promise.all([
      page.waitForNavigation({ waitUntil: "domcontentloaded", timeout: 8000 }).catch(() => {}),
      page.click('button[type="submit"]'),
    ]);
    await settle();
  }

  async function setupOrLogin() {
    await gotoPath("/setup-admin");
    if (page.url().includes("/setup-admin")) {
      await page.fill('input[name="username"]', adminUser);
      await page.fill('input[name="display_name"]', "Frontend Baseline Admin").catch(() => {});
      await page.fill('input[name="job_title"]', "Visual baseline").catch(() => {});
      await page.fill('input[name="password"]', adminPassword);
      await page.fill('input[name="password_confirm"]', adminPassword);
      await submitForm();
      return;
    }

    await gotoPath("/login");
    if (page.url().includes("/login")) {
      await page.fill('input[name="username"]', adminUser);
      await page.fill('input[name="password"]', adminPassword);
      await submitForm();
    }
  }

  await setupOrLogin();

  const results = [];
  for (const target of targets) {
    await page.setViewportSize(target.size);
    const response = await gotoPath(target.path);
    const bodyText = await page.locator("body").innerText({ timeout: 2000 }).catch(() => "");
    const iconAudit = await page.evaluate(() => ({
      lucideReady: typeof window.lucide?.createIcons === "function",
      renderedIconCount: document.querySelectorAll("svg.lucide").length,
      unrenderedPlaceholderCount: document.querySelectorAll("[data-lucide]:not(svg)").length,
    }));
    await page.screenshot({ path: target.screenshotPath, fullPage: true });
    results.push({
      name: target.name,
      path: target.path,
      viewport: target.viewport,
      size: target.size,
      status: response ? response.status() : null,
      finalUrl: page.url(),
      title: await page.title(),
      bodyTextLength: bodyText.trim().length,
      iconAudit,
      screenshot: target.screenshot,
    });
  }

  return {
    generatedAt: new Date().toISOString(),
    baseUrl,
    outputRoot,
    sessionName: ${JSON.stringify(sessionName)},
    pages: results,
    consoleErrors,
    consoleWarnings,
    requestFailures,
    externalRequests,
  };
}`;
}

async function main() {
  assertPrerequisites();
  await ensureDir(outputRoot);
  const targets = buildTargets();
  const runnerPath = path.join(outputRoot, ".frontend-baseline-runner.js");
  await fs.writeFile(runnerPath, buildRunnerSource(targets), "utf8");

  try {
    runPwcli(["open", "about:blank"]);
    const result = runPwcli(["run-code", `--filename=${runnerPath}`], { raw: true });
    let manifest;
    try {
      manifest = JSON.parse(result.stdout);
    } catch (error) {
      throw new Error(`Playwright runner did not return a manifest:\n${result.stdout || result.stderr}`, { cause: error });
    }
    await fs.writeFile(path.join(outputRoot, "manifest.json"), JSON.stringify(manifest, null, 2), "utf8");

    const failures = [];
    if (manifest.consoleErrors.length) {
      failures.push(`Captured ${manifest.consoleErrors.length} console/page errors.`);
    }
    if (manifest.consoleWarnings.length) failures.push(`Captured ${manifest.consoleWarnings.length} console warnings.`);
    if (manifest.requestFailures.length) failures.push(`Captured ${manifest.requestFailures.length} same-origin request failures.`);
    if (manifest.externalRequests.length) failures.push(`Blocked ${manifest.externalRequests.length} external runtime requests.`);
    for (const page of manifest.pages) {
      if (!page.status || page.status >= 400) failures.push(`${page.name}/${page.viewport}: HTTP ${page.status}`);
      if (page.finalUrl.includes("/login")) failures.push(`${page.name}/${page.viewport}: redirected to login`);
      if (page.bodyTextLength < 20) failures.push(`${page.name}/${page.viewport}: empty or incomplete body`);
      if (!page.iconAudit.lucideReady) failures.push(`${page.name}/${page.viewport}: local Lucide runtime unavailable`);
      if (page.iconAudit.renderedIconCount < 1) failures.push(`${page.name}/${page.viewport}: no rendered Lucide icons`);
      if (page.iconAudit.unrenderedPlaceholderCount > 0) failures.push(`${page.name}/${page.viewport}: ${page.iconAudit.unrenderedPlaceholderCount} unrendered Lucide placeholders`);
    }
    if (failures.length) {
      for (const failure of failures) console.error(`- ${failure}`);
      for (const detail of [...manifest.consoleErrors, ...manifest.consoleWarnings, ...manifest.requestFailures, ...manifest.externalRequests].slice(0, 10)) {
        console.error(`  ${detail}`);
      }
      process.exitCode = 1;
    }
    console.log(`Wrote ${manifest.pages.length} screenshots to ${outputRootDisplay}`);
  } finally {
    runPwcli(["close"], { allowFailure: true });
  }
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
