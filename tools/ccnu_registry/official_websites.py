"""使用权威名录和已审阅的校方链接构建官网台账。"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

from .directory_builder import build_directory_registry
from .utils import stable_id
from .website_access import WebsiteAccess, link_key, probe_website


# 旧入口必须继续可追溯。只有新页面可访问并且标题匹配机构时，才采用替代页。
REPLACEMENTS = {
    "http://qlpl.ccnu.edu.cn/sysgk/dwjj.htm": (
        "https://qlpl.ccnu.edu.cn/",
        "夸克与轻子物理教育部重点实验室",
        "独立官网",
        "原简介页失效，使用同域名的实验室首页。物理学院官网也链接到该首页。",
    ),
    "http://eisr.ccnu.edu.cn/csnew/hbjy.htm": (
        "https://nercel.ccnu.edu.cn/info/1261/7811.htm",
        "湖北教育信息化发展研究中心",
        "官网子栏目",
        "原简介页失效，使用国家数字化学习工程技术研究中心官网的中心介绍。",
    ),
    "http://career.ccnu.edu.cn/Home/Categorylist/61": (
        "https://career.ccnu.edu.cn/",
        "华中师范大学就业数智一体化服务平台",
        "长期业务网站",
        "就业工作处链接的旧课程页受限，使用同域名的就业数智服务平台首页。",
    ),
}

REFERENCE_PAGES = {
    "http://maths.ccnu.edu.cn/imp/index.htm": (
        "https://maths-old.ccnu.edu.cn/info/1046/36383.htm",
        "数学物理湖北省重点实验室",
        "学校名录中的专站链接已失效，学院旧站仍刊载实验室公告。",
    ),
    "http://it.ccnu.edu.cn/": (
        "https://xcb.ccnu.edu.cn/info/1092/2008.htm",
        "教育信息技术学院",
        "学院链接暂不可访问，学校宣传部保留学院介绍。",
    ),
    "http://hzbx.ccnu.edu.cn/": (
        "https://www.ccnu.edu.cn/info/1562/30772.htm",
        "中外合作办学情况",
        "合作办学网站暂不可访问，学校信息公开栏目仍有相关资料。",
    ),
    "https://xnxsg.ccnu.edu.cn/": (
        "https://news.ccnu.edu.cn/info/1002/3204.htm",
        "虚拟全景校史馆",
        "虚拟展馆入口暂不可访问，华大在线的上线公告可用于核对归属。",
    ),
}


def _probe_all(urls: list[str]) -> dict[str, WebsiteAccess]:
    """同一主机的多个入口串行查验，同时复用完全相同的请求地址。"""

    by_host: dict[str, list[str]] = defaultdict(list)
    for url in dict.fromkeys(urls):
        by_host[urlsplit(url).hostname or ""].append(url)

    def read_host(host_urls: list[str]) -> list[tuple[str, WebsiteAccess]]:
        return [(url, probe_website(url)) for url in host_urls]

    with ThreadPoolExecutor(max_workers=8) as executor:
        return dict(pair for group in executor.map(read_host, by_host.values()) for pair in group)


def _directory_rows(tables: dict) -> list[dict]:
    """保留名录的原链接和归属证据，供访问异常或入口迁移时回查。"""

    organizations = {row["organization_id"]: row for row in tables["organizations"]}
    relations: dict[str, list[dict]] = defaultdict(list)
    for row in tables["organization_websites"]:
        relations[row["website_id"]].append(row)
    rows = []
    for site in tables["websites"]:
        owners = [organizations[row["organization_id"]] for row in relations[site["website_id"]]]
        name = site["website_name"]
        # 仅剥掉标注中成对的最外层括号，保留机构名称本身的简称和括注。
        if (name[0:1], name[-1:]) in {("(", ")"), ("（", "）")}:
            name = name[1:-1]
        rows.append(
            {
                "id": site["website_id"],
                "name": name,
                "owner": "、".join(org["organization_name"] for org in owners),
                "organization_ids": [org["organization_id"] for org in owners],
                "category": "学校主站" if any(org["organization_id"] == "CCNU-ROOT" for org in owners)
                else site["website_type"],
                "directory_url": owners[0]["directory_url"],
                "source_url": owners[0]["directory_url"],
                "original_url": site["entry_url"],
                "origin": "学校机构名录" if owners[0]["organization_id"] != "CCNU-ROOT" else "学校主站",
                "note": "",
            }
        )
    return rows


def _supplement_rows(config: Path, known: set[tuple]) -> tuple[list[dict], list[dict]]:
    """每条补充记录都要在证据页上找到对应链接，再登记为官方入口。"""

    records = [
        tuple(line.split("|"))
        for line in config.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    sources = _probe_all([source for _, _, _, source, _, _ in records])
    rows, unmatched = [], []
    source_links = {
        source: {link_key(anchor.href) for anchor in access.page.anchors}
        if access.status == "入口可打开" else set()
        for source, access in sources.items()
    }
    for name, owner, category, source, url, note in records:
        key = link_key(url)
        if key in known:
            continue
        if key not in source_links[source]:
            unmatched.append({"name": name, "source_url": source, "original_url": url})
            continue
        known.add(key)
        rows.append(
            {
                "id": stable_id("WEB", url),
                "name": name,
                "owner": owner,
                "organization_ids": [],
                "category": category,
                "directory_url": "",
                "source_url": sources[source].final_url,
                "original_url": url,
                "origin": "校方网站链接",
                "note": note,
            }
        )
    return rows, unmatched


def _set_site_access(row: dict, results: dict[str, WebsiteAccess]) -> None:
    """区分站点首页、可替代介绍页和只能证明机构仍有活动的参考公告。"""

    original = row["original_url"]
    access = results[original]
    row["listed_access"] = access.status
    if original in REPLACEMENTS and access.status != "入口可打开":
        url, expected_title, category, note = REPLACEMENTS[original]
        replacement = results[url]
        if replacement.status == "入口可打开" and expected_title in replacement.page.title:
            row.update(category=category, reference_url=url, note=note)
            access = replacement
    if original in REFERENCE_PAGES and access.status != "入口可打开":
        url, expected_title, note = REFERENCE_PAGES[original]
        reference = results[url]
        if reference.status == "入口可打开" and expected_title in reference.page.title:
            row.update(reference_url=reference.final_url, note=note)

    entry_open = access.status in {"入口可打开", "需页面渲染", "需要登录", "访问验证"}
    row.update(
        # 从原业务链接启动授权流程，避免把多个平台的建议入口都替换成通用登录页。
        suggested_url=(original if access.status in {"需要登录", "访问验证"} else access.final_url)
        if entry_open else "",
        status=access.status,
        http_status=access.http_status,
        title=access.page.title,
    )
    # “页面能打开”只说明入口响应，交互平台另行标记其使用方式。
    if row["category"] == "校内或交互平台":
        row["use"] = "业务入口备查"
    elif access.status == "入口可打开":
        row["use"] = "公开内容入口"
    else:
        row["use"] = "入口待解决"


def build_website_inventory(checked_at: str) -> dict:
    """生成官网阶段的独立快照，包含来源、访问状态和未匹配线索。"""

    tables = build_directory_registry(checked_at)
    rows = _directory_rows(tables)
    directory_count = len(rows)
    sources = Path(__file__).with_name("website_sources.psv")
    new_rows, unmatched = _supplement_rows(sources, {link_key(row["original_url"]) for row in rows})
    rows.extend(new_rows)

    urls = [row["original_url"] for row in rows]
    urls.extend(entry[0] for entry in REPLACEMENTS.values())
    urls.extend(entry[0] for entry in REFERENCE_PAGES.values())
    results = _probe_all(urls)
    for row in rows:
        _set_site_access(row, results)
        if row["original_url"] == "http://nlp.ccnu.edu.cn/" and row["status"] == "入口可打开":
            row["note"] = "使用可访问的 HTTPS 首页。"
        if row["original_url"] == "http://cice.ccnu.edu.cn/" and row["status"] != "入口可打开":
            row["note"] = "校方名录仍指向此学院站。来华留学管理系统可在台账中另查。"
        if row["original_url"] == "http://maths.ccnu.edu.cn/imp/index.htm":
            row["category"] = "官网子栏目"

    return {
        "checked_at": checked_at,
        "directory_organizations": len(tables["organizations"]) - 1,
        "directory_entries": directory_count,
        "rows": rows,
        "unmatched": unmatched,
        "directory_warnings": tables["warnings"],
    }
