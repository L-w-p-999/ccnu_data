// 用内存页面验证 JavaScript 生成的链接和浏览器请求拦截，无需请求校方资源。
async page => {
  const observed = [];
  await page.context().route("**/*", async route => {
    observed.push(route.request().url());
    await route.abort();
  });
  await page.setContent('<main id="result"></main>');
  await page.evaluate(() => {
    const link = document.createElement("a");
    link.href = "https://www.ccnu.edu.cn/jgsz/jgjzfsdw.htm";
    link.textContent = "动态生成的机构入口";
    document.querySelector("main").append(link);
  });
  await page.evaluate(() => fetch("https://blocked.example/asset").catch(() => null));
  const links = await page.locator("main a").evaluateAll(items => items.map(item => ({
    text: item.innerText, url: item.href,
  })));
  if (links.length !== 1 || observed.length !== 1 || observed[0] !== "https://blocked.example/asset") {
    throw new Error("动态链接提取或出站拦截验证失败");
  }
  return { links, aborted: observed };
}
