"""网页质量判定规则和正文规范化。该模块不读写原始库，可供清洗与评测复用。"""

from __future__ import annotations

import html as html_lib
import re
import unicodedata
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


def _is_bib_citation_card(raw_body: str) -> bool:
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
