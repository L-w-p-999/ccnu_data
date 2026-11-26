"""验证深度优先顺序、域名过滤和断点续跑。"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from ccnu_pilot.access import Access, Response
from ccnu_pilot.dfs import walk
from ccnu_pilot.storage import Store


class DfsTests(unittest.TestCase):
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

        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "dfs.db")
            try:
                walk(store, [seed], {"www.ccnu.edu.cn"}, Access(store, send, interval=0, total=3))
                walk(store, [seed], {"www.ccnu.edu.cn"}, Access(store, send, interval=0, total=5))
                self.assertEqual([seed, origin + "/a.htm", origin + "/a1.htm", origin + "/b.htm"],
                                 [url for url in calls if not url.endswith("/robots.txt")])
            finally:
                store.close()
