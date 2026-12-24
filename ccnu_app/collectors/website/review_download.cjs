// 用户在官方页面完成验证，程序接收此次会话实际下载的文件。
const { chromium } = require("playwright");
const { stat } = require("node:fs/promises");

async function downloadAfterReview(browser, url, destination, timeout = 180000) {
  const origin = new URL(url).origin;
  const context = await browser.newContext({ acceptDownloads: true, serviceWorkers: "block" });
  try {
    // 页面及验证码资源只限同源，浏览器完成正常表单提交。每次会话只接收一个文件。
    await context.route("**/*", route => {
      if (new URL(route.request().url()).origin === origin) {
        return route.continue();
      }
      return route.abort();
    });
    const page = await context.newPage();
    const received = page.waitForEvent("download", { timeout });
    const failedNavigation = page.goto(url, { waitUntil: "domcontentloaded", timeout: 15000 }).catch(error => {
      // 若服务器直接返回文件，Chromium 将导航交给下载管理器。
      if (!/download is starting/i.test(error.message)) throw error;
    });
    const [download] = await Promise.all([received, failedNavigation]);
    if (new URL(download.url()).origin !== origin) {
      await download.cancel();
      throw new Error("下载来源与官网附件地址不一致");
    }
    const staged = await download.path();
    if (!staged || (await stat(staged)).size > 32 * 1024 * 1024) {
      throw new Error("下载文件超出 32 MiB 上限或未保存成功");
    }
    await download.saveAs(destination);
  } finally {
    await context.close();
  }
}

async function main() {
  const [url, destination] = process.argv.slice(2);
  const browser = await chromium.launch({
    channel: process.env.CCNU_BROWSER_CHANNEL || "msedge",
    headless: false,
    timeout: 12000,
  });
  try {
    await downloadAfterReview(browser, url, destination);
  } finally {
    await browser.close();
  }
}

if (require.main === module) {
  main().catch(error => {
    process.stderr.write(error.name === "TimeoutError" ? "官网会话未在规定时间内完成下载" : error.message);
    process.exitCode = 1;
  });
}
module.exports = { downloadAfterReview };
