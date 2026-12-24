// 通过通知页的原始链接触发标准浏览器下载。
const { chromium } = require("playwright");
const { readFileSync } = require("node:fs");
const { stat } = require("node:fs/promises");
const { join } = require("node:path");
const { setTimeout: wait } = require("node:timers/promises");
const { watchStaging } = require("./staging_space.cjs");

const maxBytes = 32 * 1024 * 1024;
const docExtPattern = /\.(?:pdf|docx?|wps|xlsx?|pptx?)(?:$|\s|（|\()/i;
const captchaTitle = /请输入(?:图形)?验证码|人机验证|安全验证|wappoc_appmsgcaptcha/i;
const captchaBody = /请输入(?:图形)?验证码(?:下载附件|后继续)?|图形验证码|人机验证|安全验证/i;
const loginTitle = /^(?:统一身份认证(?:服务|平台|系统|登录)?(?:\s*[-|_（(]|$)|用户登录|请登录|登录系统|登录[- _]|sign in|log in)/i;
const loginPath = /(?:^|\/)(?:authserver\/login|cas\/login|sso\/login|login(?:\.jsp|\.do|\.action|\.html?)?$)/i;
const accessLimitTitle = /^(?:403\b|访问受限|访问被拒绝|请求被拦截|Access Denied)/i;
const accessLimitBody = /(?:^|\s)(?:访问被拒绝|访问受限|请求被拦截|Access Denied|403 Forbidden)(?:\s|$|[!！。.,，])/i;
const fileMissingBody = /获取文件错误|文件不存在|附件不存在|Whitelabel Error Page|404\s*Not\s*Found/i;
const articleSelectors = [
  ".vsb_content", "#vsb_content", ".vsb_content_2", "#vsb_content_2",
  ".v_news_content", "#v_news_content", ".vsbcontent-table-container",
  "article", ".article", ".right_article_body", ".share-details",
  ".tx-gray-600", ".index_intro_con_r", ".introbox", ".home3",
].join(", ");

function bounded(promise, timeout, fallback) {
  let timer;
  const limit = new Promise(resolve => { timer = setTimeout(() => resolve(fallback), timeout); });
  return Promise.race([Promise.resolve(promise).catch(() => fallback), limit]).finally(() => clearTimeout(timer));
}

function normalizeUrl(raw) {
  try {
    const parsed = new URL(raw);
    parsed.hash = "";
    return parsed.href;
  } catch {
    return String(raw || "");
  }
}

function isCcnuHost(hostname) {
  const lowered = String(hostname || "").toLowerCase().replace(/\.$/, "");
  return lowered === "ccnu.edu.cn" || lowered.endsWith(".ccnu.edu.cn");
}

function upgradeSameHostHttps(raw, origin) {
  try {
    const parsed = new URL(raw);
    const base = new URL(origin);
    parsed.hash = "";
    const sameHost = parsed.host === base.host;
    const crossDownloadJsp = (
      isCcnuHost(base.hostname)
      && isCcnuHost(parsed.hostname)
      && /\/system\/_content\/download\.jsp$/i.test(parsed.pathname)
    );
    if (parsed.protocol === "http:" && base.protocol === "https:" && (sameHost || crossDownloadJsp)) {
      parsed.protocol = "https:";
    }
    return parsed.href;
  } catch {
    return normalizeUrl(raw);
  }
}

function sameDownloadTarget(receivedUrl, targetUrl, origin) {
  let rec, tgt, base;
  try {
    rec = new URL(receivedUrl);
    tgt = new URL(targetUrl);
    base = new URL(origin);
  } catch {
    return false;
  }
  const sameScope = rec.origin === origin || (
    rec.hostname === tgt.hostname && isCcnuHost(base.hostname) && isCcnuHost(tgt.hostname)
  );
  if (!sameScope || rec.hostname !== tgt.hostname) return false;
  const recId = rec.searchParams.get("wbfileid");
  const tgtId = tgt.searchParams.get("wbfileid");
  if (tgtId && recId && recId !== tgtId) return false;
  return true;
}

function classifyChallenge(snapshot) {
  if (!snapshot) return "";
  const title = String(snapshot.title || "").trim();
  const text = String(snapshot.text || "").trim().slice(0, 3000);
  const hasArticle = Boolean(snapshot.hasArticle);
  const hasPasswordInput = Boolean(snapshot.hasPasswordInput);
  const hasCaptchaControl = Boolean(snapshot.hasCaptchaControl);
  let pathname = "";
  try {
    pathname = new URL(snapshot.url || "").pathname;
  } catch {
    pathname = "";
  }
  if (captchaTitle.test(title)) return "需要官网验证码";
  if (hasCaptchaControl && captchaBody.test(text)) return "需要官网验证码";
  if (!hasArticle && captchaBody.test(text)) return "需要官网验证码";
  if (!hasArticle && (hasPasswordInput || loginPath.test(pathname) || loginTitle.test(title))) {
    return "官网限制访问";
  }
  if (!hasArticle && (accessLimitTitle.test(title) || (text.length < 1000 && accessLimitBody.test(text)))) {
    return "官网限制访问";
  }
  return "";
}

function classifyHtmlResponse(url, html) {
  const sample = String(html || "").slice(0, 30000);
  const titleMatch = sample.match(/<title\b[^>]*>([\s\S]*?)<\/title>/i);
  const title = titleMatch ? titleMatch[1].replace(/<[^>]+>/g, "").trim() : "";
  const hasArticle = /\b(?:vsb_content|vsb_content_2|v_news_content|vsbcontent-table-container)\b/i.test(sample);
  const hasPasswordInput = /<input\b[^>]*\btype\s*=\s*["']?password\b/i.test(sample);
  const hasCaptchaControl = /<(?:input|img)\b[^>]*(?:captcha|vcode|validatecode|验证码)/i.test(sample);
  const text = sample
    .replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, " ")
    .replace(/<style\b[^>]*>[\s\S]*?<\/style>/gi, " ")
    .replace(/<[^>]+>/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  const challenge = classifyChallenge({ url, title, text, hasArticle, hasPasswordInput, hasCaptchaControl });
  if (challenge) return { status: challenge, stop: true };
  if (fileMissingBody.test(text)) return { status: "官网文件不存在或获取错误" };
  return null;
}

async function challengeIn(context) {
  for (const tab of context.pages()) {
    const url = tab.url();
    if (!/^https?:/.test(url)) continue;
    // 刚弹出的标签页可能仍在下载导航中。检查页面提示和表单控件，同时限定超时。
    const snapshot = await bounded(tab.evaluate(selectors => {
      const hasArticle = Boolean(document.querySelector(selectors));
      const hasPasswordInput = Boolean(document.querySelector("input[type='password']:not([hidden])"));
      const hasCaptchaControl = Boolean(document.querySelector(
        "input[name*='captcha' i], input[id*='captcha' i], input[name*='vcode' i], input[id*='vcode' i]," +
        "input[placeholder*='验证码'], img[src*='captcha' i], img[src*='verify' i], img[src*='validatecode' i]"
      ));
      const text = (document.body?.innerText || "").slice(0, 3000);
      return { url: location.href, title: document.title || "", text, hasArticle, hasPasswordInput, hasCaptchaControl };
    }, articleSelectors), 700, null);
    const reason = classifyChallenge(snapshot);
    if (reason) return reason;
  }
  return "";
}

async function inspectAndClickAnchor(page, targetRaw, targetHttps) {
  return bounded(page.evaluate(({ raw, upgraded }) => {
    function norm(href) {
      try {
        const u = new URL(href);
        u.hash = "";
        return u.href;
      } catch {
        return href;
      }
    }
    const anchors = Array.from(document.querySelectorAll("a[href]"));
    const match = anchors.find(link => {
      const href = norm(link.href);
      return href === raw || href === upgraded || href.replace(/^http:/, "https:") === upgraded;
    });
    if (!match) return { found: false };
    // 禁用样式表时，坐标点击可能被导航浮层拦截或落到换行链接之外。
    // 移除 target="_blank" 可避免无头浏览器弹窗拦截，并直接触发同页标准 DOM 点击。
    if (norm(match.href) !== upgraded && upgraded.startsWith("https:")) {
      match.setAttribute("href", upgraded);
    }
    if (match.hasAttribute("target")) {
      match.removeAttribute("target");
    }
    try {
      const targetUrl = new URL(match.href);
      if (
        !targetUrl.search
        && /\.(?:pdf|jpe?g|png)$/i.test(targetUrl.pathname)
        && !match.hasAttribute("download")
      ) {
        match.setAttribute("download", "");
      }
    } catch {
      // 保留原始链接属性。
    }
    match.click();
    return { found: true };
  }, { raw: targetRaw, upgraded: targetHttps }), 5000, { found: false, timedOut: true });
}

function sizeLimitForTask(task, suggestedName, maxDocBytes) {
  const candidates = [suggestedName || "", task?.name || "", task?.url || ""];
  if (candidates.some(text => docExtPattern.test(String(text)))) {
    return maxDocBytes;
  }
  return maxBytes;
}

async function clickForDownload(context, page, task, origin, blocked, maxDocBytes = maxBytes) {
  const targetRaw = normalizeUrl(task.url);
  const targetHttps = upgradeSameHostHttps(task.url, origin);
  let baseHost = "";
  let expectedHost = "";
  try {
    baseHost = new URL(origin).hostname;
    expectedHost = new URL(targetHttps).hostname;
  } catch {
    baseHost = "";
    expectedHost = "";
  }
  let received = null;
  let wrongOrigin = false;
  let nonFileOutcome = null;
  let nonFileAt = 0;
  const seen = [];
  const onDownload = file => {
    if (received) return;
    let fileOrigin = "";
    let fileHost = "";
    try {
      const parsedFile = new URL(file.url());
      fileOrigin = parsedFile.origin;
      fileHost = parsedFile.hostname;
    } catch {
      fileOrigin = "";
      fileHost = "";
    }
    const allowedOrigin = fileOrigin === origin || (
      fileHost === expectedHost && isCcnuHost(baseHost) && isCcnuHost(expectedHost)
    );
    if (!allowedOrigin) {
      wrongOrigin = true;
      void file.cancel().catch(() => undefined);
      return;
    }
    if (!sameDownloadTarget(file.url(), targetHttps, origin)) {
      // 丢弃来自其他附件的延迟下载，避免串文件或误报格式不符。
      void file.cancel().catch(() => undefined);
      return;
    }
    received = file;
  };
  const onResponse = async response => {
    const resUrl = normalizeUrl(response.url());
    if (resUrl !== targetRaw && resUrl !== targetHttps) return;
    const code = response.status();
    if ([401, 403, 429].includes(code)) {
      nonFileOutcome = { status: "HTTP " + code, stop: true };
      nonFileAt = Date.now();
      return;
    }
    if ([400, 404, 410].includes(code)) {
      nonFileOutcome = { status: "官网文件不存在（HTTP " + code + "）" };
      nonFileAt = Date.now();
      return;
    }
    if (code >= 500) {
      nonFileOutcome = { status: "官网文件响应异常（HTTP " + code + "）", retryable: true };
      nonFileAt = Date.now();
      return;
    }
    const ct = response.headers()["content-type"] || "";
    const cd = response.headers()["content-disposition"] || "";
    if (code === 200 && /(?:html|text\/plain)/i.test(ct) && !/attachment/i.test(cd)) {
      const body = await bounded(response.text(), 1500, "");
      const classified = classifyHtmlResponse(resUrl, body);
      if (classified) {
        nonFileOutcome = classified;
        nonFileAt = Date.now();
      }
    }
  };
  const listen = tab => {
    seen.push(tab);
    tab.on("download", onDownload);
  };
  for (const tab of context.pages()) listen(tab);
  context.on("page", listen);
  context.on("response", onResponse);
  try {
    const clicked = await inspectAndClickAnchor(page, targetRaw, targetHttps);
    if (!clicked.found) {
      return { status: "通知中找不到原附件链接", missingAnchor: true };
    }
    const deadline = Date.now() + 12000;
    let lastChallengeCheck = 0;
    while (Date.now() < deadline) {
      const hardBlock = blocked();
      if (hardBlock) return { status: hardBlock, stop: true };
      if (received) {
        if (nonFileOutcome) {
          await received.cancel().catch(() => undefined);
          return nonFileOutcome;
        }
        const sizeLimit = sizeLimitForTask(task, received.suggestedFilename(), maxDocBytes);
        const pathTimeout = sizeLimit > maxBytes ? 90000 : 30000;
        const staged = await bounded(received.path(), pathTimeout, null);
        if (!staged) {
          const failReason = await bounded(received.failure(), 500, null);
          await received.cancel().catch(() => undefined);
          if (nonFileOutcome) return nonFileOutcome;
          if (failReason && !/^net::ERR_/i.test(failReason) && !blocked()) {
            return { status: "官网文件不存在或获取错误" };
          }
          return { status: "原件下载超时", retryable: true };
        }
        if (nonFileOutcome) {
          await received.delete().catch(() => undefined);
          return nonFileOutcome;
        }
        const info = await stat(staged).catch(() => null);
        if (!info) {
          await received.cancel().catch(() => undefined);
          if (nonFileOutcome) return nonFileOutcome;
          return { status: "原件下载超时", retryable: true };
        }
        if (info.size === 0) {
          await received.delete().catch(() => undefined);
          return { status: "官网返回空文件" };
        }
        if (info.size > sizeLimit) {
          await received.cancel().catch(() => undefined);
          return { status: `原件超过 ${Math.round(sizeLimit / (1024 * 1024))} MiB 上限` };
        }
        return { status: "已下载", file: received };
      }
      if (wrongOrigin) {
        return { status: "下载来源超出同站范围" };
      }
      if (nonFileOutcome && (nonFileOutcome.stop || Date.now() - nonFileAt >= 200)) {
        return nonFileOutcome;
      }
      const now = Date.now();
      if (now - lastChallengeCheck >= 400) {
        lastChallengeCheck = now;
        const challenge = await challengeIn(context);
        if (challenge) return { status: challenge, stop: true };
      }
      await wait(100);
    }
    const finalChallenge = blocked() || await challengeIn(context);
    if (finalChallenge) return { status: finalChallenge, stop: true };
    if (nonFileOutcome) return nonFileOutcome;
    return { status: "点击后未收到文件" };
  } finally {
    context.off("page", listen);
    context.off("response", onResponse);
    for (const tab of seen) tab.off("download", onDownload);
  }
}

async function loadParentPage(context, page, parentUrl, origin, pace, blocked, guard) {
  for (let attempt = 0; attempt < 2; attempt++) {
    await pace();
    const navigation = await page.goto(parentUrl, { waitUntil: "domcontentloaded", timeout: 20000 })
      .catch(() => null);
    const challenge = blocked() || guard() || await challengeIn(context);
    if (challenge) return { ok: false, status: challenge, stop: true };
    if (navigation?.ok() && new URL(page.url()).origin === origin) {
      return { ok: true };
    }
    const status = navigation?.status();
    if (status === 404 || status === 410) {
      return { ok: false, status: "父通知不存在（HTTP " + status + "）" };
    }
    if (attempt === 0 && !guard()) {
      continue;
    }
    return { ok: false, status: "无法打开父通知" };
  }
  return { ok: false, status: "无法打开父通知" };
}

async function processOrigin(browser, origin, tasks, destination, interval, report, guard = () => "",
                             beforeAction = async () => {}, maxDocBytes = maxBytes,
                             isOriginStopped = () => false, onOriginStopped = () => {}) {
  const context = await browser.newContext({ acceptDownloads: true, serviceWorkers: "block" });
  const baseHost = (() => { try { return new URL(origin).hostname; } catch { return ""; } })();
  const allowedHosts = new Set([baseHost]);
  for (const task of tasks) {
    try {
      const h = new URL(task.url).hostname;
      if (isCcnuHost(baseHost) && isCcnuHost(h)) allowedHosts.add(h);
    } catch {
      // 忽略异常地址。
    }
  }
  const stoppedCrossTargets = new Map();
  try {
    await context.routeWebSocket("**/*", socket => socket.close());
    await context.route("**/*", route => {
      const req = route.request();
      let reqHost = "";
      try {
        reqHost = new URL(req.url()).hostname;
      } catch {
        reqHost = "";
      }
      if (!allowedHosts.has(reqHost)) {
        if (req.isNavigationRequest() && /(?:authserver|cas\/login|sso\/login|\/login(?:\.|\/|$))/i.test(req.url())) {
          blocked = "官网限制访问";
        }
        return route.abort();
      }
      if (["image", "font", "media", "stylesheet"].includes(req.resourceType())) {
        return route.abort();
      }
      if (guard() || isOriginStopped()) return route.abort();
      return route.continue();
    });
    let blocked = "";
    context.on("response", response => {
      if (response.request().isNavigationRequest() && [401, 403, 429].includes(response.status())) {
        blocked = "HTTP " + response.status();
      }
    });
    const page = await context.newPage();
    let parent = "";
    let lastAction = 0;
    async function pace() {
      await wait(Math.max(0, lastAction + interval - Date.now()));
      await beforeAction(origin, interval);
      lastAction = Date.now();
    }
    for (const task of tasks) {
      if (guard() || isOriginStopped()) break;
      const taskHost = (() => { try { return new URL(task.url).hostname; } catch { return ""; } })();
      const isCrossSubdomain = Boolean(taskHost && baseHost && taskHost !== baseHost);
      if (isCrossSubdomain && stoppedCrossTargets.has(taskHost)) {
        report(task, { status: stoppedCrossTargets.get(taskHost), stop: true });
        continue;
      }
      if (/[?&]wbfileid=-1(?:&|$)|[?&]owner=-99999(?:&|$)/i.test(task.url)) {
        report(task, { status: "官网无效附件链接", stop: false });
        continue;
      }
      let result = null;
      for (let attempt = 0; attempt < 2; attempt++) {
        if (guard() || isOriginStopped()) {
          result = null;
          break;
        }
        if (parent !== task.parent_url) {
          const loaded = await loadParentPage(context, page, task.parent_url, origin, pace, () => blocked, guard);
          if (isOriginStopped() && !blocked && !loaded.stop) {
            result = null;
            break;
          }
          if (!loaded.ok) {
            result = { status: loaded.status, stop: Boolean(loaded.stop) };
            parent = "";
            break;
          }
          parent = task.parent_url;
        }
        if (guard() || isOriginStopped()) {
          result = null;
          break;
        }
        await pace();
        if (guard() || isOriginStopped()) {
          result = null;
          break;
        }
        result = await clickForDownload(context, page, task, origin, () => blocked || guard(), maxDocBytes);
        for (const tab of context.pages()) if (tab !== page) await bounded(tab.close(), 1500, null);
        parent = page.url() === task.parent_url ? task.parent_url : "";
        if (isOriginStopped() && !result.file && !result.stop) {
          result = null;
          break;
        }
        if (result.file || result.stop) break;
        if (attempt === 0 && (result.retryable || result.missingAnchor) && !guard() && !isOriginStopped()) {
          // 首次找不到链接或下载超时时重新加载父通知再试一次，避免导航残留导致的误判。
          parent = "";
          continue;
        }
        break;
      }
      if (!result) break;
      if (result.file) {
        const saved = await bounded(result.file.saveAs(join(destination, task.attachment_id)).then(() => true), 30000, false);
        if (!saved) result.status = "原件保存超时";
        if (saved) {
          result.filename = result.file.suggestedFilename();
          await bounded(result.file.delete(), 1500, null);
        }
      }
      if (result.stop && isCrossSubdomain) {
        // 跨子域名目标遇到验证码/限制时，跳过同批指向该子域的其余附件并回写相同状态，不中断父站其余同源附件。
        stoppedCrossTargets.set(taskHost, result.status);
        blocked = "";
        report(task, { status: result.status, stop: true, filename: result.filename });
        continue;
      }
      if (result.stop) onOriginStopped();
      report(task, { status: result.status, stop: !!result.stop, filename: result.filename });
      if (result.stop) break;
    }
  } finally {
    await bounded(context.close(), 5000, null);
  }
}

async function main() {
  const {
    groups, destination, stagingBudget, reserveBytes = 0, workers = 1,
    maxDocBytes = maxBytes, headroomBytes,
  } = JSON.parse(readFileSync(0, "utf8"));
  const browsers = new Set();
  const count = Math.min(workers, groups.length);
  let spaceFailure;
  const stoppedOrigins = new Set();
  const closeBrowsers = () => Promise.allSettled([...browsers].map(browser => browser.close()));
  // 每个并行浏览器预留一份最大附件的空间。检查无法恢复或确认超限时取消在途下载。
  const effectiveHeadroom = typeof headroomBytes === "number" && headroomBytes > 0
    ? headroomBytes
    : Math.max(1, count) * maxDocBytes;
  const stopMonitor = stagingBudget && watchStaging(
    destination, stagingBudget, reserveBytes, effectiveHeadroom,
    failure => {
      spaceFailure = failure;
      void closeBrowsers();
    }
  );
  try {
    const report = (task, result) => process.stdout.write(JSON.stringify({
      attachment_id: task.attachment_id, ...result, stop: Boolean(result.stop),
    }) + "\n");
    let nextAction = 0;
    const nextOriginAction = new Map();
    let nextGroup = 0;
    async function beforeAction(origin, interval = 2000) {
      // 跨站与同站多分片并行时错开发起时刻，单站内保证至少 interval/3（>=600ms）平滑错峰，避免瞬时突发。
      const now = Date.now();
      const originGap = Math.max(600, Math.floor(interval / 3));
      const originSlot = Math.max(now, nextOriginAction.get(origin) || 0);
      const slot = Math.max(originSlot, nextAction);
      nextAction = slot + 500;
      nextOriginAction.set(origin, slot + originGap);
      if (slot > now) await wait(slot - now);
    }
    async function runWorker(number) {
      // 独立实例和暂存目录避免两个站点的页面焦点、下载事件和文件生命周期相互影响。
      const browser = await chromium.launch({
        channel: process.env.CCNU_BROWSER_CHANNEL || "msedge",
        headless: true,
        timeout: 12000,
        downloadsPath: stagingBudget ? join(destination, "incoming-" + number) : undefined,
      });
      browsers.add(browser);
      while (!spaceFailure && nextGroup < groups.length) {
        const group = groups[nextGroup++];
        if (stoppedOrigins.has(group.origin)) continue;
        await processOrigin(
          browser,
          group.origin,
          group.tasks,
          destination,
          group.interval,
          report,
          () => spaceFailure?.spaceStatus,
          count > 1 ? beforeAction : undefined,
          maxDocBytes,
          () => stoppedOrigins.has(group.origin),
          () => stoppedOrigins.add(group.origin),
        );
      }
    }
    const outcomes = await Promise.allSettled(Array.from({ length: count }, (_, number) => runWorker(number)));
    const failed = outcomes.find(outcome => outcome.status === "rejected");
    if (failed && !spaceFailure) throw failed.reason;
  } catch (error) {
    if (!spaceFailure) throw error;
  } finally {
    if (stopMonitor) stopMonitor();
    if (spaceFailure) process.stdout.write(JSON.stringify(spaceFailure) + "\n");
    await bounded(closeBrowsers(), 5000, null);
  }
}

if (require.main === module) {
  main().catch(error => { process.stderr.write(error.message); process.exitCode = 1; });
}
module.exports = { processOrigin, classifyChallenge, classifyHtmlResponse, sameDownloadTarget, sizeLimitForTask };
