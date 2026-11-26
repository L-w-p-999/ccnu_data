"""目标发现工具的核心解析与判定测试。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path


# 测试直接从源码目录运行，不要求用户先把工具安装成 Python 包。
PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "tools"))

from ccnu_registry.html_extractors import (  # noqa: E402
    find_wechat_candidates,
    parse_directory,
    parse_page,
)
from ccnu_registry.utils import normalize_url, stable_id  # noqa: E402
from ccnu_registry.search_discovery import extract_official_result_urls  # noqa: E402
from ccnu_registry.account_confirmation import extract_account_name  # noqa: E402
from ccnu_registry.website_probe import _classify_access  # noqa: E402


class DirectoryParserTests(unittest.TestCase):
    def test_malformed_attachment_href_does_not_drop_the_page(self) -> None:
        # 真实扩采遇到过以双斜杠开头的附件文件名，解析器仍须保留正文和下一条链接。
        html = ('<title>站点通知</title><a href="//附件1：申报表.xlsx">附件下载</a>'
                '<img src="//[invalid"><a href="/next.htm">下一页</a>')
        page = parse_page(html, "https://www.ccnu.edu.cn/")
        self.assertEqual("站点通知", page.title)
        self.assertEqual(["https://www.ccnu.edu.cn/next.htm"], [a.href for a in page.anchors])
        self.assertEqual([], page.images)

    def test_keeps_all_links_in_one_official_entry(self) -> None:
        """同一机构条目中的第二个官网入口不能被漏掉。"""

        html = """
        <ul>
          <li><a href="/normal">普通导航</a></li>
          <li>
            <a href="http://zzb.ccnu.edu.cn/"><font>◆</font>党委组织部（党校）、</a>
            <a href="http://jgdw.ccnu.edu.cn/">机关党委</a>
          </li>
        </ul>
        """
        entries = parse_directory(html, "https://www.ccnu.edu.cn/jgsz/list.htm")
        self.assertEqual(1, len(entries))
        self.assertEqual("党委组织部（党校）、机关党委", entries[0].name)
        self.assertEqual(2, len(entries[0].anchors))
        self.assertEqual("http://jgdw.ccnu.edu.cn/", entries[0].anchors[1].href)


class WechatSignalTests(unittest.TestCase):
    def test_finds_article_qr_code_and_text_hint(self) -> None:
        """文章、二维码和页面文字应分别保留为可审核线索。"""

        html = """
        <html><head><title>示例学院</title></head><body>
          <a href="https://mp.weixin.qq.com/s/example">微信文章</a>
          <img src="/images/wechat-qrcode.png" alt="官方微信二维码">
          <p>微信公众号：示例学院发布</p>
        </body></html>
        """
        page = parse_page(html, "https://example.ccnu.edu.cn/")
        candidates = find_wechat_candidates(page, "https://example.ccnu.edu.cn/")
        types = {item["candidate_type"] for item in candidates}
        self.assertIn("公众号文章链接", types)
        self.assertIn("公众号二维码候选", types)
        self.assertIn("公众号文字线索", types)


class UtilityTests(unittest.TestCase):
    def test_url_normalization_and_stable_id(self) -> None:
        self.assertEqual(
            "https://example.ccnu.edu.cn/path?a=1",
            normalize_url("HTTPS://EXAMPLE.CCNU.EDU.CN:443/path?a=1#part"),
        )
        self.assertEqual(stable_id("ORG", "a", "b"), stable_id("ORG", "a", "b"))

    def test_captcha_is_not_marked_collectable(self) -> None:
        access, collection, current = _classify_access(
            200,
            "https://example.cn/captcha",
            "请输入验证码",
            "",
        )
        self.assertEqual("验证码", access)
        self.assertEqual("待授权", collection)
        self.assertEqual("活跃", current)

    def test_search_results_only_keep_registered_official_hosts(self) -> None:
        html = """
        <h3><a href="/link?id=1" data-mdurl="https://jwc.ccnu.edu.cn/lxwm.htm">联系我们</a></h3>
        <h3><a href="/link?id=2" data-mdurl="https://third-party.example/account">相似账号</a></h3>
        """
        urls = extract_official_result_urls(
            html,
            "https://www.so.com/s?q=test",
            {"jwc.ccnu.edu.cn"},
        )
        self.assertEqual(["https://jwc.ccnu.edu.cn/lxwm.htm"], urls)

    def test_only_explicit_account_names_are_confirmed(self) -> None:
        self.assertEqual("生科好故事", extract_account_name("微信公众号：生科好故事"))
        self.assertEqual(
            "华中师范大学校史馆",
            extract_account_name("“华中师范大学校史馆”微信公众号粉丝数量突破1万"),
        )
        self.assertEqual("", extract_account_name("点击查看官方微信二维码"))


if __name__ == "__main__":
    unittest.main()

