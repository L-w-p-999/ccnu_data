"""离线验证广度优先调度、范围校验及目标截停。"""

import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from ccnu_pilot.access import Response
from ccnu_pilot.bfs import QUEUE, _frontier, expand, select_seeds
from ccnu_pilot.storage import Store


class BreadthTests(unittest.TestCase):
    def test_short_notices_with_identical_body_reach_the_quality_stage(self):
        root = "https://example.ccnu.edu.cn/"
        paths = ("info/1001/1001.htm", "info/1001/1002.htm")

        def send(address):
            if address.endswith("/robots.txt"):
                return Response(404, "text/plain", b"")
            if address == root:
                html = "".join(f'<a href="/{path}">通知</a>' for path in paths)
            else:
                html = f"<title>临时通知 {address[-8:]}</title><article><p>周五临时闭馆。</p></article>"
            return Response(200, "text/html", html.encode())

        # 即使两篇正文相同且小于 40 字，父通知仍各自保留供质量初筛处理。
        with tempfile.TemporaryDirectory() as directory, closing(Store(Path(directory) / "kb.db")) as store:
            expand(store, [(root, "官网")], 2, workers=1, interval=0, send=send)
            self.assertEqual([root + path for path in paths],
                             [row[0] for row in store.db.execute("SELECT url FROM documents ORDER BY url")])

    def test_each_site_keeps_its_own_shallowest_frontier(self):
        # 大站同层积压时，小站的下一层仍可访问，大站自身的下一层继续等待。
        hosts = ("large.ccnu.edu.cn", "small.ccnu.edu.cn")
        entries = [(hosts[0], 1, i) for i in range(20)] + [
            (hosts[0], 2, 20), (hosts[1], 2, 21), (hosts[1], 3, 22),
        ]
        with tempfile.TemporaryDirectory() as directory, closing(Store(Path(directory) / "kb.db")) as store:
            store.db.executescript(QUEUE)
            with store.db:
                store.db.executemany("INSERT INTO bfs_jobs(host,depth,url,source,kind) VALUES (?,?,?,?,?)",
                                     [(host, depth, f"https://{host}/{i}", host, "list")
                                      for host, depth, i in entries])
            rows = _frontier(store, hosts, 2, True)
            self.assertEqual([(hosts[0], 1)] * 16 + [(hosts[1], 2)],
                             [(row["host"], row["depth"]) for row in rows])
            self.assertEqual([(hosts[0], 1)] * 20,
                             [(row["host"], row["depth"]) for row in _frontier(store, hosts, 2, False)])

    def test_breadth_resume_and_exact_target(self):
        origin = "https://example.ccnu.edu.cn"
        root = origin + "/"
        shallow = origin + "/info/1/1.htm"
        sibling = origin + "/tzgg.htm"
        deep = origin + "/info/2/2.htm"
        requested = []
        pages = {
            root: '<a href="/info/1/1.htm">浅层</a><a href="/tzgg.htm">通知公告</a>'
                  '<a href="https://example.ccnu.edu.cn.bad.test/info/3/3.htm">域外</a>',
            shallow: "<title>浅层正文</title><article>" + "这是浅层网页的完整通知。" * 12 + "</article>",
            sibling: '<a href="/info/2/2.htm">深层</a>',
            deep: "<title>深层正文</title><article>" + "这是另一个层级的完整公告。" * 12 + "</article>",
        }

        def send(address):
            requested.append(address)
            if address.endswith("/robots.txt"):
                return Response(404, "text/plain", b"")
            return Response(200, "text/html", pages[address].encode())

        with tempfile.TemporaryDirectory() as directory, closing(Store(Path(directory) / "kb.db")) as store:
            seeds = [(root, "官方站点")]
            expand(store, seeds, 1, workers=1, interval=0, send=send)
            self.assertEqual(1, store.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
            expand(store, seeds, 2, workers=1, interval=0, send=send)
            self.assertEqual([root, shallow, sibling, deep],
                             [address for address in requested if not address.endswith("/robots.txt")])
            self.assertEqual(2, store.db.execute("SELECT COUNT(*) FROM documents").fetchone()[0])

    def test_registry_supplies_explicit_seed_hosts(self):
        rows = [
            {"suggested_url": "https://jwc.ccnu.edu.cn/", "use": "公开内容入口", "name": "本科生院"},
            {"suggested_url": "https://one.ccnu.edu.cn/", "use": "业务入口备查", "name": "门户"},
        ]
        self.assertEqual([("https://jwc.ccnu.edu.cn/", "本科生院")], select_seeds(rows))

    def test_challenge_pauses_only_its_host(self):
        blocked = "https://one.ccnu.edu.cn"
        open_site = "https://two.ccnu.edu.cn"
        seeds = [(blocked + "/", "受限站"), (open_site + "/", "公开站")]
        calls = []

        def send(url):
            calls.append(url)
            if url.endswith("/robots.txt"):
                return Response(404, "text/plain", b"")
            if url.startswith(blocked):
                return Response(200, "text/html", "<title>安全验证</title>".encode())
            if url == open_site + "/":
                return Response(200, "text/html", '<a href="/info/1/2.htm">通知</a>'.encode())
            return Response(200, "text/html", ("<title>公开通知</title><article>"
                            + "此份正文来自开放站点。" * 10 + "</article>").encode())

        with tempfile.TemporaryDirectory() as directory, closing(Store(Path(directory) / "kb.db")) as store:
            self.assertEqual(1, expand(store, seeds, 1, workers=2, interval=0, send=send)["records"])
            self.assertEqual([(blocked[8:], "验证码")],
                             [(item["host"], item["status"]) for item in store.pauses()])
            expand(store, seeds, 2, workers=2, interval=0, send=send)
            self.assertEqual(2, sum(url.startswith(blocked) for url in calls))

    def test_initial_discovery_reads_only_declared_same_host_pages(self):
        origin = "https://fixture.ccnu.edu.cn"
        root, index, article = (origin + path for path in ("/", "/map.xml", "/about.htm"))
        calls = []
        responses = {
            origin + "/robots.txt": Response(200, "text/plain", f"User-agent: *\nSitemap: {index}".encode()),
            root: Response(302, "text/html", b"", location="/catalog/"),
            origin + "/catalog/": Response(200, "text/html", b'<a rel="next" href="/archive.htm">more</a>'),
            origin + "/archive.htm": Response(200, "text/html", b"<title>Archive</title>"),
            index: Response(200, "application/xml", (
                f"<urlset><url><loc>{article}</loc></url>"
                "<url><loc>https://other.ccnu.edu.cn/info/1/2.htm</loc></url></urlset>"
            ).encode()),
            article: Response(200, "text/html", ("<title>官网介绍</title><article>"
                              + "站点地图中的正文可以进入资料库。" * 10 + "</article>").encode()),
        }

        def send(url):
            calls.append(url)
            return responses[url]

        # 验证重定向、地图、下一页都经过队列，域外地图项不触发请求。
        with tempfile.TemporaryDirectory() as directory, closing(Store(Path(directory) / "kb.db")) as store:
            result = expand(store, [(root, "学校官网")], 100, workers=1, interval=0,
                            max_depth=None, send=send)
            self.assertEqual(set(responses), set(calls))
            self.assertEqual(1, result["records"])
            self.assertEqual(article, store.search("站点地图")[0]["url"])

    def test_initial_discovery_checks_query_routes_against_robots(self):
        """研究院的公开正文带文章 ID。参数必须符合已核实格式，并通过完整路径的 robots 规则。"""

        origin = "https://ipng.ccnu.edu.cn"
        root = origin + "/"
        article = origin + "/home/details?id=12563"
        robots = origin + "/robots.txt"
        responses = {
            robots: Response(200, "text/plain", b"User-agent: *\nDisallow: /home/details?id=3$"),
            root: Response(200, "text/html", (
                '<a href="/home/details?id=12563">研究动态</a>'
                '<a href="/home/details?id=3">另一篇文章</a>'
                '<a href="/home/details?id=2&amp;redirect=elsewhere">额外参数</a>'
                '<a href="/home/manage?id=8">业务入口</a>'
            ).encode()),
            article: Response(200, "text/html", ("<title>研究院公开动态</title><div class='article'>"
                              + "研究院公开动态的正文须可完整读取。" * 10 + "</div>").encode()),
        }
        with tempfile.TemporaryDirectory() as directory, closing(Store(Path(directory) / "kb.db")) as store:
            result = expand(store, [(root, "研究院官网")], 100, workers=1, interval=0,
                            max_depth=None, send=responses.__getitem__)
            self.assertEqual(1, result["records"])
            self.assertEqual(article, store.search("研究院公开动态")[0]["url"])
            self.assertEqual("robots 禁止", store.db.execute(
                "SELECT status FROM bfs_jobs WHERE url=?", (origin + "/home/details?id=3",)
            ).fetchone()[0])


if __name__ == "__main__":
    unittest.main()
