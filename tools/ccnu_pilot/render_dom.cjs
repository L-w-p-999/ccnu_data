// 在无头浏览器中渲染已取得的 HTML，网络仍由 Python 采集器统一管理。
const { chromium } = require("playwright");
const { readFileSync } = require("node:fs");

async function main() {
  const { url, html } = JSON.parse(readFileSync(0, "utf8"));
  const browser = await chromium.launch({
    channel: process.env.CCNU_BROWSER_CHANNEL || "msedge",
    headless: true,
    args: ["--disable-background-networking", "--dns-prefetch-disable"],
    timeout: 10000,
  });
  try {
    const context = await browser.newContext({ serviceWorkers: "block", acceptDownloads: false });
    await context.routeWebSocket("**/*", socket => socket.close());
    let served = false;
    // 以页面原地址提供离线 HTML，保证相对链接语义正确。其它请求在浏览器内取消。
    await context.route("**/*", route => {
      if (!served && route.request().isNavigationRequest() && route.request().url() === url) {
        served = true;
        return route.fulfill({ body: html, contentType: "text/html; charset=utf-8" });
      }
      return route.abort();
    });
    const page = await context.newPage();
    await page.goto(url, { waitUntil: "domcontentloaded", timeout: 6000 });
    process.stdout.write(JSON.stringify({ html: await page.content() }));
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  process.stderr.write(error.message);
  process.exitCode = 1;
});
