"""验证深度优先顺序、域名过滤和断点续跑。"""

from mysql_case import mysql
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ccnu_app.collectors.website.access import Access, Response
from ccnu_app.collectors.website.crawl import walk
from ccnu_app.collectors.website.storage import Store


class DfsTests(unittest.TestCase):
    @unittest.skipUnless((Path(__file__).resolve().parents[1] / "ccnu_app/collectors/website/node_modules/playwright").exists(),
                         "未安装官网浏览器依赖")
    def test_offline_browser_checks_dynamic_links_and_blocks_network(self):
        # 使用真实渲染器和内存页面。脚本生成链接，外部子资源必须在路由层被拦截。
        from ccnu_app.collectors.website import crawl
        script = Path(crawl.__file__).with_name("render_dom.cjs")
        html = """<main></main><script>
            const a=document.createElement("a"); a.href="/news"; a.textContent="dynamic";
            document.querySelector("main").appendChild(a);
            </script><script src="/blocked.js"></script>"""
        res = subprocess.run(["node", str(script)], input=json.dumps({"url": "https://test.invalid/", "html": html}),
                             capture_output=True, text=True, timeout=25, check=True)
        data = json.loads(res.stdout)
        self.assertIn('<a href="/news">dynamic</a>', data["html"])
        self.assertGreaterEqual(data["aborted"], 1)

    def test_public_seed_tree_filters_foreign_hosts_before_requesting(self):
        origin = "https://www.ccnu.edu.cn"
        seed = origin + "/"
        pages = {
            seed: '<a href="/a.htm">A</a><a href="/b.htm">B</a><a href="https://ccnu.edu.cn.bad.example/c.htm">C</a>',
            origin + "/a.htm": '<a href="/a1.htm">A1</a><a href="/">根</a>',
            origin + "/a1.htm": "<p>A1</p>",
            origin + "/b.htm": "<p>B</p>",
        }
        calls = []

        def send(url):
            calls.append(url)
            return Response(404, "", b"") if url.endswith("/robots.txt") else Response(
                200, "text/html", pages[url].encode())

        with tempfile.TemporaryDirectory():
            store = Store(mysql(self))
            try:
                walk(store, [seed], {"www.ccnu.edu.cn"}, Access(store, send, interval=0, total=3))
                walk(store, [seed], {"www.ccnu.edu.cn"}, Access(store, send, interval=0, total=5))
                self.assertEqual([seed, origin + "/a.htm", origin + "/a1.htm", origin + "/b.htm"],
                                 [url for url in calls if not url.endswith("/robots.txt")])
            finally:
                store.close()
