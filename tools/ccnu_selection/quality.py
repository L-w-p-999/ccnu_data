"""面向原始网页的数据质量初筛：过滤低质壳页并标注可修复缺陷。"""

from __future__ import annotations

import gzip
import hashlib
import html as html_lib
import json
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

# 判定状态常量：分为“过滤-*”（不可直接作为独立原始文本页）与“保留-*”（有效原始网页）。
DROP_INVALID_SHELL = "过滤-无效空壳"
DROP_LINK_ONLY = "过滤-纯链接跳转"
DROP_ATTACHMENT_STUB = "过滤-附件承载壳"
DROP_MEDIA_STUB = "过滤-纯图集或媒体壳"
DROP_INDEX_OR_BIB = "过滤-栏目或题录索引"
DROP_EXACT_DUPLICATE = "过滤-纯重复副本"

KEEP_CLEAN = "保留-可直接用"
KEEP_NEEDS_CLEANUP = "保留-需清洗修复"
KEEP_INDIVIDUAL_REVIEW = "保留-名单公示待隔离"

FILTERED_STATUSES = frozenset((
    DROP_INVALID_SHELL,
    DROP_LINK_ONLY,
    DROP_ATTACHMENT_STUB,
    DROP_MEDIA_STUB,
    DROP_INDEX_OR_BIB,
    DROP_EXACT_DUPLICATE,
))
KEPT_STATUSES = frozenset((
    KEEP_CLEAN,
    KEEP_NEEDS_CLEANUP,
    KEEP_INDIVIDUAL_REVIEW,
))

_WS = re.compile(r"\s+")
_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_URL = re.compile(r"https?://[^\s<>\"'）)】\]]+", re.I)
_HEX_BLOB = re.compile(r"[0-9a-f]{48,}", re.I)

# 页面控件、模板元数据与阅读器回退文案。
_PDF_VIEWER_FALLBACK = re.compile(
    r"(?:如果您无法在线浏览此\s*PDF\s*文件[，,]?\s*则可以\s*)?"
    r"(?:下载免费小巧的\s*福昕\(Foxit\)\s*PDF\s*阅读器[,，]?安装后即可在线浏览\s*(?:或\s*)?)?"
    r"(?:下载免费的\s*Adobe\s*Reader\s*PDF\s*阅读器[,，]?安装后即可在线浏览\s*(?:或\s*)?)?"
    r"(?:下载此\s*PDF\s*文件)?",
    re.I,
)
_PDF_VIEWER_DETECT = re.compile(
    r"如果您无法在线浏览此\s*PDF\s*文件|福昕\(Foxit\)\s*PDF\s*阅读器|Adobe\s*Reader\s*PDF\s*阅读器",
    re.I,
)
_BRACKET_CTRL = re.compile(r"\[(?:打印此页|关闭此页|打印本页|关闭窗口|打印|关闭|返回列表|返回顶部)\]")
_META_LINE = re.compile(
    r"^(?:上一篇|下一篇|上一条|下一条|发布时间|发布日期|发布人|发文时间|发布者|浏览次数|浏览量|阅读次数|点击次数|点击量|点击数|"
    r"打印本页|打印此页|打印|关闭窗口|关闭此页|关闭|返回列表|返回顶部|版权所有|分享至|分享到|收藏|字号|字体|大\s*中\s*小|"
    r"相关新闻|相关文章|相关链接|推荐阅读|热门文章|扫一扫|微信扫一扫|下载次数|当前位置|您当前的位置|您的位置|"
    r"(?:浏览|阅读|点击数|点击率)\s*[：:]|"
    r"(?:作者|来源)\s*[：:][^\n]{0,30}\s+(?:发布时间|发布日期|日期|时间|点击数|点击率|浏览|阅读)\s*[：:]|"
    r"来源\s*[：:]\s*才立方演示平台)",
    re.I,
)
_INLINE_NAV_HEADER = re.compile(
    r"(?:作者\s*[：:][^\n]{0,30}|新闻来源\s*[：:][^\n]{0,30})?\s*(?:发布时间|发布日期)\s*[：:]\s*\d{4}[-年/]\d{1,2}[-月/]\d{1,2}[^\n]{0,20}"
    r"(?:\s*(?:阅读|浏览|点击数|点击率|点击次数|浏览次数)\s*[：:]\s*\d*次?)?|"
    r"(?:作者\s*[：:][^\n]{0,30})\s+日期\s*[：:]\s*\d{4}[-年/]\d{1,2}[-月/]\d{1,2}[^\n]{0,20}(?:\s*(?:点击数|点击率|阅读|浏览)\s*[：:]\s*\d*次?)?"
)
_INLINE_PREV_NEXT = re.compile(r"(?:上一篇|下一篇|上一条|下一条)\s*[：:][^\n]{0,120}")
_INLINE_BOILERPLATE_DETECT = re.compile(
    r"上一篇\s*[：:]|下一篇\s*[：:]|上一条\s*[：:]|下一条\s*[：:]|\[(?:打印此页|关闭此页|打印本页|关闭窗口)\]|"
    r"发布时间\s*[：:].{0,40}(?:阅读|浏览|点击)|浏览\s*[：:]\s*\d+次\s*分享至|已下载\d*次|（\d*次下载）"
)
_VSB_ATT_LINE = re.compile(
    r"^(?:附件\s*\d*\s*[：:]?\s*【[^】]{1,180}】\s*(?:已下载\d*次|（\d*次下载）|\(\d*次下载\))?|"
    r"【[^】]{1,180}】\s*(?:已下载\d*次|（\d*次下载）|\(\d*次下载\))|"
    r"【[^】]{1,180}\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|wps|7z)】)$",
    re.I,
)
_VSB_ATT_INLINE = re.compile(
    r"(?:附件\s*\d*\s*[：:]?\s*)?【[^】]{1,180}\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|wps|jpg|jpeg|png|mp4|wmv)】\s*(?:已下载\d*次|（\d*次下载）)?",
    re.I,
)
_ATT_DOWNLOAD_COUNT = re.compile(r"(?:已下载\d*次|（\d*次下载）|\(\d*次下载\))")
_ATT_EXT = re.compile(r"[^\s/\\]{1,140}\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|wps|7z)\b(?:\.{0,3})", re.I)

# 无效壳页、验证码拦截、测试/灌水页、空主页、媒体署名与题录识别。
_DEMO_PLATFORM = re.compile(r"来源\s*[：:]\s*才立方演示平台")
_CAPTCHA_SHELL = re.compile(r"请输入四位验证码|再次下载请刷新页面|请输入验证码下载")
_TEST_TITLE = re.compile(r"^(?:测试|test|无标题|未命名|新建文档|demo|sample)[\d\s_-]*$", re.I)
_TEST_REPEAT = re.compile(r"(?:测试){4,}|(?:test){4,}|lorem\s+ipsum", re.I)
_NO_CONTENT = re.compile(r"Personal Profile\s+No Content|^\s*No Content\s*$", re.I)
_SOFTWARE_TOOL_TITLE = re.compile(r"^(?:PDF阅读器|Adobe\s*(?:Acrobat\s*)?Reader|福昕阅读器|CAJViewer|插件下载)", re.I)
_BIB_START = re.compile(r"^(?:篇名|论文|题名|书名)\s*[：:]")
_BIB_FIELD = re.compile(r"(?:篇名|论文|题名|书名|作者|来源|刊名|期刊|出处|发表时间|出版时间|年份|页码)\s*[：:][^\n]{0,120}")

_MEDIA_CREDIT_LINE = re.compile(
    r"^(?:CREATOR|WRITING|EDITOR|REVIEWER|PHOTO|DESIGN|LAYOUT|TEXT|PICTURE|VIDEO|"
    r"(?:文字|图片|摄影|编辑|审核|责编|责任|审读|美编|排版|撰稿|供稿|图文|制作|视频|剪辑|统筹|监制|策划|来源|作者|通讯员|记者|指导老师|出品|创作团队)\s*[：:|｜/]|"
    r"华大[\u4e00-\u9fff]{1,6}(?:融媒体|宣传中心|新闻中心))",
    re.I,
)
_MEDIA_CREDIT_INLINE = re.compile(
    r"(?:CREATOR|WRITING/文字|EDITOR/编辑|REVIEWER/审核|PHOTO/图片|DESIGN/设计|"
    r"(?:摄影|图文|文字|编辑|审核|责编|责任|审读|记者|通讯员|图片|视频|制图|排版|美编|创作团队|来源)\s*[：:|｜/]\s*[\u4e00-\u9fffA-Za-z·、，,\s]{1,45})",
    re.I,
)
_VIDEO_POINTER = re.compile(r"戳视频|点击观看视频|观看视频|宣传片展播")
_IMAGE_POINTER = re.compile(r"(?:详见|请见|见|请看|扫描)\s*(?:下图|附图|海报|图片|二维码)")

# 附件壳页残余清洗：只去除明确属于“附件指引/套话/落款”的片段，避免误删实质要求。
_ATT_WRAPPER_HINT = re.compile(
    r"(?:详见|参见|请见|见|请下载|下载查看|请查阅|附后|如下|已上传|点击下载|附件下载)[^\n。]{0,28}(?:附件|附表|文件|压缩包|名单|成绩|简章|通知|细则|方案|安排|清单|手册|表格|目录|pdf|doc|xls)|"
    r"附件\s*[：:【]|(?:附件\d*下载)|已下载\d*次|（\d*次下载）|\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|wps)\b",
    re.I,
)
_ATT_FILE_LINE = re.compile(
    r"^(?:附件\s*\d*\s*[：:]\s*)?[^\n]{1,180}\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|wps|7z)(?:\.{0,3}|\s*(?:下载次数\s*[：:]?\s*【?已下载\d*次】?|已下载\d*次|（\d*次下载）))?$",
    re.I,
)
_ATT_COLON_LINE = re.compile(r"^附件\s*\d*\s*[：:]\s*[^\n]{2,120}$")
_ATT_WRAPPER_BOILERPLATE = re.compile(
    r"(?:各(?:相关)?(?:学院|单位|部门|年级|老师|同学)|各位(?:老师|同学|考生|师生)|校内各(?:相关)?单位|全校师生|全体(?:老师|同学|师生)|"
    r"经(?:审核|复核|研究决定?|评定|初审|审查)(?:等程序)?|现将|予以公示|公布如下|公示如下|通知如下|有关事项|现予公布|"
    r"注意\s*[：:]?\s*此页面内容为\s*pdf\s*格式|如果内容无法显示|请您在电脑端查看|请在电脑端查看|"
    r"详情?|具体(?:事宜|内容|情况|安排|名单|要求|公示情况|说明)?|原文|完整版|表格|文件|通知|附件\s*\d*|附表\s*\d*|"
    r"请(?:点击)?下载(?:查看|查阅)?|请(?:自行)?查看|请查阅|如有需要请点击附件下载|已上传|已发布|已出|仅公布参加复试考生成绩|"
    r"详见附件\s*\d*|见附件\s*\d*|参见附件\s*\d*|附件见下|附后|欢迎师生参加答辩会|最终拟录取名单以学校公示为准|"
    r"华中师范大学[\u4e00-\u9fff()（）]{0,22}|(?:20\d{2}年\d{1,2}月\d{1,2}日|\d{4}[-/.]\d{1,2}[-/.]\d{1,2})|"
    r"已下载\d*次|（\d*次下载）|下载次数|点击下载|附件下载|相关附件|课表下载|统计表|"
    r"联系人\s*[：:][^。\n]{1,15}|联系电话\s*[：:][0-9\-\s()（）;；]{5,24}|联系方式\s*[：:][0-9\-\s()（）;；]{5,24}|"
    r"[\u4e00-\u9fff]{2,14}(?:学院|学部|中心|办公室|研究所|实验室|委员会|工作处|保障部))",
    re.I,
)
_LINK_POINTER_BOILERPLATE = re.compile(
    r"(?:原文链接|文章链接|网站链接|链接地址|跳转链接|具体点击链接|点击链接|报道链接|新闻链接|网页链接|查看原文|"
    r"视频来源于?[\u4e00-\u9fffA-Za-z]{0,12}|来源\s*[：:]?[\u4e00-\u9fffA-Za-z]{0,12}|"
    r"转[\u4e00-\u9fff]{2,12}(?:通知|公告|网页)|链接|网址|地址|详见|请点击|点击查看|进入|访问)"
)

# 质量标记检测正则（用于保留页的修复提示，不用于删除）。
_HTML_ENTITY = re.compile(r"&(?:nbsp|amp|lt|gt|quot|ldquo|rdquo|mdash|hellip|lsquo|rsquo|#\d+|#x[0-9a-f]+);", re.I)
_HTML_OR_MSO_LEAK = re.compile(
    r"mso-[a-z-]+:|font-family\s*:|Font Definitions|<!--\s*\[if|@font-face|v:shapes=|urn:schemas-microsoft-com|"
    r"<(?:span|div|font|style|script|o:p|w:\w+)\b[^>]{0,200}>",
    re.I,
)
_INDIVIDUAL_TITLE = re.compile(
    r"(?:录取|入围|录用|拟聘|拟录取|复试|初试|考核|调剂|推免|评选|获奖|资助|助学金|奖学金|评优|立项|推荐|面试|补录|营员|积极分子|先进个人|骨干|报名材料).{0,18}(?:名单|成绩|结果)|"
    r"(?:名单|成绩|拟录取|拟录用|复试结果|考核结果|评审结果|招聘结果|补录信息).{0,12}公示|"
    r"(?:处分|退学|警告|记过)决定.{0,8}(?:公告|送达|告知)|对.{1,20}(?:作出?|给予).{0,10}(?:处分|退学|记过)"
)
_INDIVIDUAL_BODY_HEADERS = re.compile(r"(?:考生编号|准考证号|身份证（?后四位）?|报名号|学号).{0,40}(?:姓名|考生姓名|复试|成绩|拟录取)")
_PAGINATED_URL = re.compile(r"_\d+\.htm$", re.I)
_TRAILING_DASH_TITLE = re.compile(r"[-—_]+$")

# 已知泛化站名标题及已知被推荐区日期污染的 (host, date) 组合。
_GENERIC_TITLES = frozenset((
    "华中师范大学",
    "华中师范大学教育发展基金会",
    "国家语言资源监测与研究网络媒体中心",
    "首页",
    "通知公告",
    "新闻动态",
))
_SUSPECT_HOST_DATES = frozenset((
    ("kjc.ccnu.edu.cn", "2026-09-01"),
))
_AUTHORITATIVE_HOSTS = frozenset((
    "www.ccnu.edu.cn",
    "jwc.ccnu.edu.cn",
    "gs.ccnu.edu.cn",
    "xgb.ccnu.edu.cn",
    "zizhu.ccnu.edu.cn",
    "cwc.ccnu.edu.cn",
    "hr.ccnu.edu.cn",
    "zs.ccnu.edu.cn",
    "archives.ccnu.edu.cn",
    "houqin.ccnu.edu.cn",
    "hosp.ccnu.edu.cn",
    "bwc.ccnu.edu.cn",
    "nisc.ccnu.edu.cn",
    "xxb.ccnu.edu.cn",
))
_PUNCT_ONLY = re.compile(r"^[\W\d_]+$")
_HTML_IMG = re.compile(r"<img\b", re.I)
_HTML_VIDEO = re.compile(r"<video\b|<embed\b|<object\b|\.mp4\b", re.I)
_HTML_IFRAME_PDF = re.compile(r"<iframe\b|showVsbpdfIframe", re.I)
_HTML_TABLE = re.compile(r"<table\b", re.I)
_HTML_CONTENT_DIV = re.compile(
    r'(?:id|class)\s*=\s*["\'][^"\']*(?:vsb_content|v_news_content|vsb_content_2|share-details|right_article_body)[^"\']*["\'][^>]*>(.*?)</div\s*>',
    re.I | re.S,
)


def compact(text: str) -> str:
    """去除控制字符与空白后统一 NFKC 小写，供长度与等价判定。"""
    text = _ZERO_WIDTH.sub("", unicodedata.normalize("NFKC", text))
    return _WS.sub("", text).casefold()


def base_title(title: str, source: str = "") -> str:
    """剥离末尾站点后缀，便于识别正文仅复读标题的情况。"""
    t = _ZERO_WIDTH.sub("", unicodedata.normalize("NFKC", title)).strip()
    t = _TRAILING_DASH_TITLE.sub("", t).strip()
    if source:
        src = unicodedata.normalize("NFKC", source).strip()
        if src and t.endswith("-" + src):
            t = t[: -(len(src) + 1)].strip()
    # 兼容常见 "-学院名" / "-中心名" 尾缀
    stripped = re.sub(r"-[\u4e00-\u9fffA-Za-z0-9()（）\s]{2,28}$", "", t).strip()
    return stripped if len(stripped) >= 4 else t


def clean_body(title: str, body: str, source: str = "") -> tuple[str, dict]:
    """清理正文中的模板控件、阅读器提示与零宽字符，返回纯净正文与统计。"""
    raw_text = unicodedata.normalize("NFKC", body)
    text = _ZERO_WIDTH.sub("", raw_text)
    has_zero_width = len(text) != len(raw_text)
    raw_chars = len(_WS.sub("", text))

    has_pdf_fallback = ("PDF" in text or "pdf" in text) and bool(_PDF_VIEWER_DETECT.search(text))
    has_boilerplate = bool(_INLINE_BOILERPLATE_DETECT.search(text))
    has_html_entity = ("&" in text and ";" in text) and len(_HTML_ENTITY.findall(text)) >= 2
    has_html_leak = (
        ("<" in text or "mso-" in text or "font-family" in text or "Font Definitions" in text or "urn:schemas" in text)
        and bool(_HTML_OR_MSO_LEAK.search(text))
    )
    has_replacement = "\ufffd" in text
    has_hex_blob = bool(_HEX_BLOB.search(text))

    if has_pdf_fallback:
        text = _PDF_VIEWER_FALLBACK.sub(" ", text)

    ct_full = compact(title)
    ct_base = compact(base_title(title, source))
    kept_lines: list[str] = []
    removed_boilerplate_lines = 0
    for raw_line in text.splitlines():
        line = _BRACKET_CTRL.sub("", raw_line).strip() if "[" in raw_line else raw_line.strip()
        if not line:
            continue
        if ("】" in line) and _VSB_ATT_LINE.match(line):
            removed_boilerplate_lines += 1
            continue
        if len(line) <= 140 and _META_LINE.match(line):
            removed_boilerplate_lines += 1
            continue
        # 仅在命中线索词时清理行内夹杂的站群元数据、上下条与下载计数
        line2 = line
        if "上一" in line2 or "下一" in line2:
            line2 = _INLINE_PREV_NEXT.sub("", line2)
        if "发布" in line2 or "日期" in line2:
            line2 = _INLINE_NAV_HEADER.sub("", line2)
        if "【" in line2 and "】" in line2:
            line2 = _VSB_ATT_INLINE.sub("", line2)
        if "下载" in line2:
            line2 = _ATT_DOWNLOAD_COUNT.sub("", line2)
        line2 = line2.strip()
        if line2 != line:
            removed_boilerplate_lines += 1
            line = line2
        if not line:
            continue
        cl = _WS.sub("", line).casefold()
        if not cl or cl == ct_full or (len(ct_base) >= 6 and cl == ct_base):
            continue
        if _PUNCT_ONLY.fullmatch(cl):
            continue
        kept_lines.append(line)

    cleaned = "\n".join(kept_lines)
    if has_html_entity:
        cleaned = html_lib.unescape(cleaned)
    cleaned_key = _WS.sub("", cleaned).casefold()
    stats = {
        "raw_chars": raw_chars,
        "cleaned_chars": len(cleaned_key),
        "cleaned_key": cleaned_key,
        "ct_base": ct_base,
        "has_zero_width": has_zero_width,
        "has_pdf_fallback": has_pdf_fallback,
        "has_boilerplate": has_boilerplate or removed_boilerplate_lines > 0,
        "has_html_entity": has_html_entity,
        "has_html_leak": has_html_leak,
        "has_replacement": has_replacement,
        "has_hex_blob": has_hex_blob,
    }
    return cleaned, stats


def _is_repetitive_spam(ct_base: str, raw_body: str, cleaned_key: str) -> bool:
    """识别整篇由单一短语/标题反复堆砌而成的灌水或测试页（避免误伤正常英文正文）。"""
    cb = cleaned_key[:2000] if cleaned_key else compact(raw_body[:2000])
    if len(cb) < 30:
        return False
    if ("测试测试" in cb or "testtest" in cb or "lorem" in cb) and _TEST_REPEAT.search(cb):
        return True
    if len(ct_base) >= 2:
        raw_cb = compact(raw_body[:2000]) if not cleaned_key else cb
        count = raw_cb.count(ct_base)
        if count >= 3 and (count * len(ct_base)) / max(len(raw_cb), 1) >= 0.70:
            return True
    # 检测无标点或标题变形的整段重复灌水（如开头短语连续重复 3 次以上且覆盖 >= 70%）
    for span in (12, 20, 32, 48, 64):
        if len(cb) >= span * 3:
            prefix = cb[:span]
            if cb.count(prefix) >= 3 and (cb.count(prefix) * span) / len(cb) >= 0.65:
                return True
    # 极少唯一字符（<= 10 个不同字符，正常英文字母通常在 20+）
    sample = cb[:300]
    if len(sample) >= 40 and len(set(sample)) <= 10:
        return True
    return False


def _is_empty_faculty_profile(url: str, body: str) -> bool:
    """识别 faculty.ccnu.edu.cn 上无个人简介的空模板主页。"""
    if urlsplit(url).hostname != "faculty.ccnu.edu.cn":
        return False
    if _NO_CONTENT.search(body):
        return True
    stripped = _HEX_BLOB.sub("", body)
    stripped = re.sub(
        r"个人信息|Personal Information|教师拼音名称|Name\s*\(Pinyin\)|电子邮箱|E-Mail|联系方式|Contact Information|"
        r"个人简介|Personal Profile|更多|more|职称|学历|学位|性别|Gender|Male|Female|男|女|"
        r"Recommended\s+(?:Ph\.?D\.?|MA)\s*Supervisor|硕士生导师|博士生导师|教授|副教授|讲师|助教|研究员|副研究员|"
        r"[\s：:|｜\-—_/.,()（）]+",
        "",
        stripped,
        flags=re.I,
    )
    return len(compact(stripped)) < 12


def _url_pointer_residual(title: str, body: str, source: str) -> tuple[bool, int, list[str]]:
    """判断正文是否仅为 URL 或“标题/极短导语 + 跳转链接”。"""
    urls = _URL.findall(body)
    if not urls:
        return False, 999, []
    b_strip = body.strip()
    if _URL.fullmatch(b_strip):
        return True, 0, urls
    rem = _URL.sub(" ", body)
    rem = _INLINE_PREV_NEXT.sub(" ", rem)
    rem = _INLINE_NAV_HEADER.sub(" ", rem)
    rem = _BRACKET_CTRL.sub(" ", rem)
    rem_c = compact(rem)
    for t in (compact(title), compact(base_title(title, source))):
        if len(t) >= 5:
            rem_c = rem_c.replace(t, "")
    rem_c = _LINK_POINTER_BOILERPLATE.sub("", rem_c)
    rem_c = re.sub(r"[\W\d_]+", "", rem_c)
    return len(rem_c) < 18, len(rem_c), urls


def _attachment_stub_residual(title: str, cleaned: str, source: str, att_names: list[str]) -> int:
    """去除标题、附件名与通用附件导语后，计算剩余实质正文字符数。"""
    kept: list[str] = []
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _ATT_FILE_LINE.match(line) or _ATT_COLON_LINE.match(line):
            continue
        kept.append(line)
    text = "\n".join(kept)
    text = _ATT_EXT.sub(" ", text)
    for name in att_names:
        n = name.strip()
        if len(n) >= 4:
            text = text.replace(n, " ")
            stem = re.sub(r"\.(?:pdf|docx?|xlsx?|pptx?|zip|rar|wps)$", "", n, flags=re.I).strip()
            if len(stem) >= 4:
                text = text.replace(stem, " ")
    c = compact(text)
    for t in (compact(title), compact(base_title(title, source))):
        if len(t) >= 5:
            c = c.replace(t, "")
    c = _ATT_WRAPPER_BOILERPLATE.sub("", c)
    c = re.sub(r"[\W\d_]+", "", c)
    return len(c)


def _media_credit_residual(title: str, cleaned: str, source: str) -> tuple[int, int]:
    """去除摄影/美编/文字/审核等署名行后，返回（剩余有效字符数，命中署名次数）。"""
    ct = compact(base_title(title, source))
    rem_parts: list[str] = []
    credit_hits = 0
    for line in cleaned.splitlines():
        s = line.strip()
        if not s:
            continue
        if len(s) <= 80 and _MEDIA_CREDIT_LINE.match(s):
            credit_hits += 1
            continue
        s2, n_sub = _MEDIA_CREDIT_INLINE.subn("", s)
        credit_hits += n_sub
        s2 = s2.strip()
        cs2 = compact(s2)
        if not cs2 or cs2 == ct:
            continue
        rem_parts.append(s2)
    rem = compact("".join(rem_parts))
    rem = re.sub(r"[\W\d_]+", "", rem)
    return len(rem), credit_hits


def _is_column_index_page(url: str, title: str, cleaned: str) -> bool:
    """识别误入正文表的栏目索引页（如 vlab.ccnu.edu.cn/hpzy/）。"""
    parts = urlsplit(url)
    if parts.hostname == "vlab.ccnu.edu.cn" and parts.path.endswith("/"):
        return True
    if parts.path.endswith("/") and title.strip() in _GENERIC_TITLES:
        lines = [l.strip() for l in cleaned.splitlines() if l.strip()]
        if len(lines) >= 3 and not re.search(r"[。！？]", cleaned):
            return True
    return False


def _is_bib_citation_card(title: str, raw_body: str) -> bool:
    """识别仅含“篇名/作者/来源”的外部论文题录卡（无摘要、无正文）。"""
    b = raw_body.strip()
    if len(compact(b)) >= 180 or not _BIB_START.match(b):
        return False
    rem = _BIB_FIELD.sub("", b)
    rem = re.sub(r"[\W\d_]+", "", compact(rem))
    return len(rem) < 15


def _title_echo_only(title: str, raw_body: str, cleaned: str, source: str) -> bool:
    """识别正文仅复读标题、未提供新信息的页面。"""
    if cleaned:
        cb = compact(cleaned)
    else:
        cb = compact(raw_body)
    if not cb:
        return True
    ct_full = compact(title)
    ct_base = compact(base_title(title, source))
    rem = cb
    if len(ct_full) >= 4:
        rem = rem.replace(ct_full, "")
    if len(ct_base) >= 4:
        rem = rem.replace(ct_base, "")
    rem = re.sub(r"[\W\d_]+", "", rem)
    return len(rem) < 10


_SHORT_NOTICE_FACT = re.compile(
    r"(?:周[一二三四五六日天]|[0-9]{1,2}月[0-9]{1,2}[日号]|[0-9]{1,2}[:：][0-9]{2}|"
    r"[0-9]{1,2}[点时]|今天|明天|即日起).{0,14}(?:闭馆|停课|停水|停电|恢复|开放|开始|截止|举行)|"
    r"(?:改至|调整至|改到|延期至|截止至|地点[:：]|时间[:：])[^。；，、]{2,}|"
    r"(?:咨询电话|值班电话|联系电话|电话)[:：]?(?:0[0-9]{2,3}[-－]?)?[0-9]{7,11}"
)


def _has_short_notice_fact(title: str, body: str, source: str, attachment_names: list[str]) -> bool:
    """识别短正文中新出现的时间、地点、服务状态或电话，排除标题和附件名本身。"""
    heading = compact(base_title(title, source))
    text = compact(body)
    if heading:
        text = text.replace(heading, "")
    for name in attachment_names:
        if name := compact(name):
            text = text.replace(name, "")
            stem = _ATT_EXT.sub("", name)
            if stem:
                text = text.replace(stem, "")
    # 独立事实必须来自正文，不能用字数或页面发布时间代替语义证据。
    return any(match.group().rstrip("。") not in heading for match in _SHORT_NOTICE_FACT.finditer(text))


def is_individual_publicity(title: str, body: str = "") -> bool:
    """复用名单类内容的权限判定，也供仅有父页元数据的文档使用。"""
    return bool(_INDIVIDUAL_TITLE.search(title) or _INDIVIDUAL_BODY_HEADERS.search(body[:1200]))


def _collect_html_signals(db: sqlite3.Connection, urls: list[str]) -> dict[str, dict]:
    """仅对少量疑似低质/空壳网址查存档 HTML，确认是否存在图片、视频、内嵌 PDF 或表格。"""
    signals: dict[str, dict] = {}
    batch_size = 400
    for start in range(0, len(urls), batch_size):
        batch = urls[start : start + batch_size]
        placeholders = ",".join("?" for _ in batch)
        for url, raw_blob in db.execute(f"SELECT url, html FROM pages WHERE url IN ({placeholders})", batch):
            raw_html = raw_blob.decode("utf-8", errors="replace") if isinstance(raw_blob, bytes) else str(raw_blob)
            match = _HTML_CONTENT_DIV.search(raw_html)
            zone = match.group(1) if match else raw_html
            signals[url] = {
                "html_img_count": len(_HTML_IMG.findall(zone)),
                "html_has_video": bool(_HTML_VIDEO.search(zone)),
                "html_has_iframe_pdf": bool(_HTML_IFRAME_PDF.search(raw_html)),
                "html_has_table": bool(_HTML_TABLE.search(zone)),
            }
    return signals


def load_db_context(database: Path, rows: list[dict]) -> dict[str, dict]:
    """从只读 SQLite 读取附件元信息，并对疑似短页/壳页核对存档 HTML 载体。"""
    context: dict[str, dict] = {}
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        archived_articles = set()
        if {"jobs", "documents"} <= tables:
            # 归档补入的网页可以参与初筛，但同文时优先保留已有正文页的稳定 ID。
            archived_articles = {r[0] for r in db.execute("""
                SELECT j.url FROM jobs j WHERE j.kind = 'article'
                AND NOT EXISTS (SELECT 1 FROM documents d WHERE d.url = j.url)
            """)}
        att_links: dict[str, list[dict]] = defaultdict(list)
        for r in db.execute("SELECT parent_url, url, name, status FROM attachment_links ORDER BY parent_url, url"):
            att_links[r["parent_url"]].append(dict(r))

        att_text_keys: dict[tuple[str, str], str] = {}
        for r in db.execute(
            "SELECT parent_url, url, parse_status, COALESCE(length(body), 0) AS blen FROM current_attachments"
        ):
            key = (r["parent_url"], r["url"])
            att_text_keys[key] = r["parse_status"] if r["blen"] > 0 else "无文本"
        for r in db.execute("SELECT parent_url, url, COALESCE(length(body), 0) AS blen FROM pdf_documents"):
            key = (r["parent_url"], r["url"])
            if key not in att_text_keys and r["blen"] > 0:
                att_text_keys[key] = "可读"

        # 先用低开销条件筛出需要核对存档 HTML 载体的短页/壳页（仅 ~2,000 页，几秒内完成）
        probe_urls: list[str] = []
        for row in rows:
            body = row["body"]
            if len(body) < 420 or "福昕" in body or "Adobe Reader" in body:
                cleaned, stats = clean_body(row["title"], body, row["source"])
                if stats["cleaned_chars"] < 60 or stats["has_pdf_fallback"] or _IMAGE_POINTER.search(body) or _VIDEO_POINTER.search(body):
                    probe_urls.append(row["url"])
        html_signals = _collect_html_signals(db, sorted(set(probe_urls)))

    for row in rows:
        url = row["url"]
        links = att_links.get(url, [])
        sig = html_signals.get(url)
        if not links and not sig and url not in archived_articles:
            continue
        readable = 0
        needs_ocr = 0
        missing = 0
        names: list[str] = []
        for lk in links:
            if lk["name"]:
                names.append(lk["name"])
            st = att_text_keys.get((url, lk["url"]))
            if st in {"可读", "部分可读"}:
                readable += 1
            elif st in {"待 OCR", "待转换", "待复核", "归档待解析"}:
                needs_ocr += 1
            else:
                missing += 1
        entry = {
            "url": url,
            "att_total": len(links),
            "att_readable": readable,
            "att_needs_ocr": needs_ocr,
            "att_missing": missing,
            "att_names": names[:12],
            "att_urls": sorted({lk["url"] for lk in links}),
        }
        if sig:
            entry.update(sig)
        if url in archived_articles:
            entry["archived_article"] = True
        context[url] = entry
    return context


def write_db_context(path: Path, context: dict[str, dict]) -> None:
    """以确定性顺序和固定 gzip 头写出辅助上下文，保证回放哈希一致。"""
    with path.open("wb") as raw_file, gzip.GzipFile(filename="", mode="wb", fileobj=raw_file, mtime=0) as packed:
        for url in sorted(context):
            line = json.dumps(context[url], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            packed.write(line.encode("utf-8") + b"\n")


def read_db_context(path: Path) -> dict[str, dict]:
    context: dict[str, dict] = {}
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        for line in handle:
            item = json.loads(line)
            context[item["url"]] = item
    return context


def _canonical_rank(item: dict) -> tuple:
    """重复正文组内选出最适合保留的代表页。"""
    host = urlsplit(item["url"]).hostname or ""
    flags = set(item["quality_flags"])
    return (
        item["_archived_article"],
        "GENERIC_OR_BAD_TITLE" in flags,
        "DATE_MISSING_OR_SUSPECT" in flags,
        "BOILERPLATE_IN_BODY" in flags,
        "CHAR_OR_HTML_RESIDUE" in flags,
        host not in _AUTHORITATIVE_HOSTS,
        len(item["url"]),
        item["url"],
    )


def _quality_flags(row: dict, stats: dict, att_total: int, as_of: str) -> list[str]:
    """为保留网页打上可修复的数据质量与治理标记。"""
    flags: list[str] = []
    url, title, published, body, source = row["url"], row["title"], row["published"], row["body"], row["source"]
    host = urlsplit(url).hostname or ""

    if stats["has_boilerplate"] or stats["has_pdf_fallback"]:
        flags.append("BOILERPLATE_IN_BODY")
    if stats["has_zero_width"] or stats["has_html_entity"] or stats["has_html_leak"] or stats["has_replacement"] or stats["has_hex_blob"]:
        flags.append("CHAR_OR_HTML_RESIDUE")
    t_strip = title.strip()
    if t_strip in _GENERIC_TITLES or compact(t_strip) == compact(source) or bool(_TRAILING_DASH_TITLE.search(t_strip)):
        flags.append("GENERIC_OR_BAD_TITLE")
    if not published or published > as_of or published < "1995-01-01" or (host, published) in _SUSPECT_HOST_DATES:
        flags.append("DATE_MISSING_OR_SUSPECT")
    if _PAGINATED_URL.search(urlsplit(url).path):
        flags.append("PAGINATED_PART")
    if att_total > 0 and _ATT_WRAPPER_HINT.search(body):
        flags.append("REFERS_TO_ATTACHMENT")
    if stats["cleaned_chars"] < 60:
        flags.append("SHORT_BODY_REVIEW")
    if is_individual_publicity(title, body):
        flags.append("INDIVIDUAL_PUBLICITY")
    return sorted(flags)


def assess_quality(
    rows: list[dict],
    db_context: dict[str, dict] | None = None,
    *,
    as_of: str = "2026-11-25",
) -> list[dict]:
    """对每篇网页给出唯一质量闸门判定、过滤/修复理由及去重代表映射。"""
    ctx_map = db_context or {}
    decisions: list[dict] = []

    for row in rows:
        url, title, body, source, published = row["url"], row["title"], row["body"], row["source"], row["published"]
        ctx = ctx_map.get(url, {})
        att_total = ctx.get("att_total", 0)
        att_readable = ctx.get("att_readable", 0)
        att_missing = ctx.get("att_missing", 0)
        att_needs_ocr = ctx.get("att_needs_ocr", 0)
        att_names = ctx.get("att_names", [])
        html_imgs = ctx.get("html_img_count", 0)
        html_video = ctx.get("html_has_video", False)
        html_iframe_pdf = ctx.get("html_has_iframe_pdf", False)
        html_table = ctx.get("html_has_table", False)

        cleaned, stats = clean_body(title, body, source)
        cleaned_chars = stats["cleaned_chars"]
        flags = _quality_flags(row, stats, att_total, as_of)
        short_fact = cleaned_chars < 60 and _has_short_notice_fact(title, cleaned, source, att_names)

        decision = ""
        reason_codes: list[str] = []
        reason = ""
        target_urls: list[str] = []

        # 1. 硬性无效空壳：演示平台、验证码拦截、测试灌水、空个人主页
        if cleaned_chars < 30 and _DEMO_PLATFORM.search(body):
            decision = DROP_INVALID_SHELL
            reason_codes = ["DEMO_PLATFORM_SHELL"]
            reason = "演示平台空壳页，去控件后无正文"
        elif cleaned_chars < 60 and _CAPTCHA_SHELL.search(body):
            decision = DROP_INVALID_SHELL
            reason_codes = ["CAPTCHA_OR_AUTH_SHELL"]
            reason = "下载验证码或访问拦截壳页"
        elif (_TEST_TITLE.match(title.strip()) and cleaned_chars < 200) or (
            not (stats["has_pdf_fallback"] and cleaned_chars < 30)
            and _is_repetitive_spam(stats["ct_base"], body, stats["cleaned_key"])
        ):
            decision = DROP_INVALID_SHELL
            reason_codes = ["TEST_OR_SPAM_REPEAT"]
            reason = "测试占位页或重复短语灌水页"
        elif _is_empty_faculty_profile(url, body):
            decision = DROP_INVALID_SHELL
            reason_codes = ["EMPTY_FACULTY_PROFILE"]
            reason = "教师主页无个人简介内容（空模板或仅加密邮箱）"

        # 2. 纯链接 / 外部跳转页（先于附件壳判断纯外链，若指向附件文件则结合附件数判断）
        if not decision and ("http://" in body or "https://" in body) and (cleaned_chars < 650 or body.count("http") >= 3):
            is_ptr, _, ptr_urls = _url_pointer_residual(title, body, source)
            if is_ptr:
                target_urls = ptr_urls[:3]
                if att_total > 0 and any(_ATT_EXT.search(u) or "downloadattachurl" in u.lower() for u in ptr_urls):
                    decision = DROP_ATTACHMENT_STUB
                    reason_codes = ["ATTACHMENT_LINK_ONLY"]
                    reason = "正文仅为附件下载地址，无独立网页正文"
                else:
                    decision = DROP_LINK_ONLY
                    reason_codes = ["URL_ONLY" if _URL.fullmatch(body.strip()) else "URL_POINTER_STUB"]
                    reason = "正文仅为跳转网址或简短外链导语，保留作来源线索"

        # 3. 附件 / 内嵌 PDF 承载壳（网页本身无独立正文，内容完全依赖附件）
        if not decision and cleaned_chars < 300:
            has_att_carrier = att_total > 0 or html_iframe_pdf
            has_att_hint = bool(_ATT_WRAPPER_HINT.search(body[:800]))
            if stats["has_pdf_fallback"] or has_att_carrier or has_att_hint:
                att_res = _attachment_stub_residual(title, cleaned, source, att_names)
                if stats["has_pdf_fallback"] and att_res < 25:
                    decision = DROP_ATTACHMENT_STUB
                    reason_codes = ["PDF_VIEWER_FALLBACK_ONLY"]
                    reason = "正文仅为在线 PDF 阅读器回退提示，实质内容在内嵌 PDF"
                elif has_att_carrier and att_res < 25 and not short_fact and not (html_table and att_res >= 10):
                    decision = DROP_ATTACHMENT_STUB
                    reason_codes = ["ATTACHMENT_WRAPPER_ONLY"]
                    if att_readable > 0 and att_missing == 0 and att_needs_ocr == 0:
                        reason = f"附件承载壳（无独立正文），关联 {att_total} 份附件已可读"
                    else:
                        reason = f"附件承载壳（无独立正文），关联 {att_total} 份附件（可读 {att_readable} / 缺原件 {att_missing} / 待OCR {att_needs_ocr}）"
                elif not has_att_carrier and has_att_hint and att_res < 18 and cleaned_chars < 150 and not short_fact and not (html_table and att_res >= 10):
                    decision = DROP_ATTACHMENT_STUB
                    reason_codes = ["ATTACHMENT_STUB_TEXT_ONLY"]
                    reason = "正文仅为附件名或“详见附件”占位提示，无独立正文"

        # 4. 栏目列表页 / 外部论文纯题录卡 / 软件下载壳
        if not decision:
            if _is_column_index_page(url, title, cleaned):
                decision = DROP_INDEX_OR_BIB
                reason_codes = ["COLUMN_INDEX_LIST"]
                reason = "栏目列表/索引页误入正文库，非单篇原始文档"
            elif cleaned_chars < 200 and _is_bib_citation_card(title, body) and att_total == 0:
                decision = DROP_INDEX_OR_BIB
                reason_codes = ["BIB_CITATION_CARD"]
                reason = "纯外部论文书目题录卡（仅篇名/作者/来源，无摘要与正文）"
            elif cleaned_chars < 120 and _SOFTWARE_TOOL_TITLE.match(title.strip()) and att_total == 0:
                decision = DROP_INDEX_OR_BIB
                reason_codes = ["SOFTWARE_TOOL_STUB"]
                reason = "通用阅读器/软件下载说明壳页"

        # 5. 纯图集 / 摄影署名 / 视频壳页 vs 纯空壳
        if not decision and cleaned_chars < 300:
            credit_res, credit_hits = _media_credit_residual(title, cleaned, source)
            is_title_echo = _title_echo_only(title, body, cleaned, source)
            if cleaned_chars < 15 and not short_fact and not (html_table and cleaned_chars > 0):
                if html_imgs > 0 or html_video or _VIDEO_POINTER.search(title + "\n" + body):
                    decision = DROP_MEDIA_STUB
                    reason_codes = ["IMAGE_OR_VIDEO_ONLY_SHELL"]
                    reason = f"去模板控件后无正文（HTML 含 {html_imgs} 张图/媒体），属纯图集或视频页"
                elif is_title_echo:
                    decision = DROP_INVALID_SHELL
                    reason_codes = ["TITLE_ECHO_ONLY"]
                    reason = "正文仅重复标题，未提供额外正文信息"
                else:
                    decision = DROP_INVALID_SHELL
                    reason_codes = ["EMPTY_AFTER_BOILERPLATE"]
                    reason = "去除标题与页面控件后无有效正文"
            elif credit_hits >= 1 and credit_res < 20 and att_total == 0 and not (html_table and credit_res >= 10):
                decision = DROP_MEDIA_STUB
                reason_codes = ["PHOTO_CREDIT_OR_GALLERY_ONLY"]
                reason = "正文仅含摄影/美编/文字/审核等署名或极短图注，无实质正文"
            elif is_title_echo and att_total == 0 and not short_fact and not (html_table and cleaned_chars > 0):
                decision = DROP_INVALID_SHELL
                reason_codes = ["TITLE_ECHO_ONLY"]
                reason = "正文仅重复标题，未提供额外正文信息"
            elif (html_video or _VIDEO_POINTER.search(body)) and cleaned_chars < 85 and att_total == 0 and not html_table and ("戳视频" in body or "观看视频" in body):
                decision = DROP_MEDIA_STUB
                reason_codes = ["VIDEO_WRAPPER_STUB"]
                reason = "视频导语壳页，正文无独立事实内容"

        # 6. 通过前置质量闸门 -> 暂标保留（下一步再做清洗后精确去重）
        if not decision:
            if "INDIVIDUAL_PUBLICITY" in flags:
                decision = KEEP_INDIVIDUAL_REVIEW
                reason_codes = ["INDIVIDUAL_PUBLICITY"]
                reason = "有效网页，但属名单/成绩/拟录取等个体公示，建议与通用问答原页隔离"
            elif flags:
                decision = KEEP_NEEDS_CLEANUP
                reason_codes = list(flags)
                reason = "有效原始网页，保留并标记可修复的质量瑕疵"
            else:
                decision = KEEP_CLEAN
                reason_codes = ["QUALITY_OK"]
                reason = "有效原始网页，无明显低质或模板污染问题"

        decisions.append({
            "url": url,
            "title": title,
            "source": source,
            "published": published,
            "decision": decision,
            "reason_codes": reason_codes,
            "reason": reason,
            "quality_flags": flags,
            "raw_chars": stats["raw_chars"],
            "cleaned_chars": cleaned_chars,
            "att_total": att_total,
            "att_readable": att_readable,
            "att_missing": att_missing,
            "att_needs_ocr": att_needs_ocr,
            "html_img_count": html_imgs,
            "canonical_url": "",
            "target_urls": target_urls,
            "_cleaned_key": stats["cleaned_key"],
            "_title_key": stats["ct_base"],
            "_att_sig": "|".join(sorted(ctx.get("att_urls", att_names))),
            "_archived_article": ctx.get("archived_article", False),
        })

    # 7. 对通过初筛的保留页做“去壳后精确正文去重”（区分差异化附件与超短文）
    groups: dict[bytes, list[dict]] = defaultdict(list)
    for item in decisions:
        if item["decision"] not in KEPT_STATUSES:
            continue
        ck = item["_cleaned_key"]
        if len(ck) < 20:
            continue
        if len(ck) < 40 or item["att_total"]:
            # 短文或带附件的网页不能仅按正文合并，日期、栏目站点或下载地址不同都保留原通知。
            identity = (urlsplit(item["url"]).hostname, item["_title_key"], item["published"])
            sig_str = f"S|{identity}|{ck}|{item['_att_sig']}"
        else:
            sig_str = f"L|{ck}|{item['_att_sig']}"
        digest = hashlib.sha256(sig_str.encode("utf-8")).digest()
        groups[digest].append(item)

    for members in groups.values():
        if len(members) <= 1:
            continue
        members.sort(key=_canonical_rank)
        canonical = members[0]
        for dup in members[1:]:
            dup["decision"] = DROP_EXACT_DUPLICATE
            dup["reason_codes"] = ["EXACT_DUPLICATE_AFTER_CLEANING"]
            dup["reason"] = f"清洗模板噪声后与代表页正文完全重复（保留 {canonical['url']}）"
            dup["canonical_url"] = canonical["url"]

    for item in decisions:
        del item["_cleaned_key"]
        del item["_title_key"]
        del item["_att_sig"]
        del item["_archived_article"]

    return decisions


def summarize(decisions: list[dict]) -> dict:
    """汇总判定分布、过滤原因分布、保留页质量标记分布及重点主机统计。"""
    decision_counts = Counter(item["decision"] for item in decisions)
    filtered_reasons = Counter()
    kept_flags = Counter()
    filtered_hosts = Counter()
    for item in decisions:
        if item["decision"] in FILTERED_STATUSES:
            for code in item["reason_codes"]:
                filtered_reasons[code] += 1
            filtered_hosts[urlsplit(item["url"]).hostname or ""] += 1
        else:
            for flag in item["quality_flags"]:
                kept_flags[flag] += 1

    total = len(decisions)
    filtered_total = sum(decision_counts[s] for s in FILTERED_STATUSES)
    kept_total = sum(decision_counts[s] for s in KEPT_STATUSES)
    general_kept = decision_counts[KEEP_CLEAN] + decision_counts[KEEP_NEEDS_CLEANUP]
    return {
        "total": total,
        "filtered_total": filtered_total,
        "kept_total": kept_total,
        "general_kept_total": general_kept,
        "decision_counts": dict(decision_counts.most_common()),
        "filtered_reason_counts": dict(filtered_reasons.most_common()),
        "kept_flag_counts": dict(kept_flags.most_common()),
        "top_filtered_hosts": dict(filtered_hosts.most_common(20)),
    }
