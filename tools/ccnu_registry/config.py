"""目标发现任务的固定配置。

这里只保存经过设计确认的权威入口和发现关键词。运行期状态、抓取结果和人工
审核结论全部写入数据台账，避免把会变化的业务数据硬编码在程序中。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class DirectorySource:
    """学校官网中的一类权威组织名录。"""

    code: str
    organization_type: str
    name: str
    url: str
    expected_entries: int


DIRECTORY_SOURCES = (
    DirectorySource(
        code="office",
        organization_type="机关及直附属单位",
        name="机关及直附属单位",
        url="https://www.ccnu.edu.cn/jgsz/jgjzfsdw.htm",
        expected_entries=41,
    ),
    DirectorySource(
        code="academic",
        organization_type="学部学院（所、中心）",
        name="学部学院（所、中心）",
        url="https://www.ccnu.edu.cn/jgsz/xbxy_s_zx_.htm",
        expected_entries=31,
    ),
    DirectorySource(
        code="research",
        organization_type="科研机构",
        name="科研机构",
        url="https://www.ccnu.edu.cn/jgsz/kyjg1.htm",
        expected_entries=18,
    ),
)

SCHOOL_NAME = "华中师范大学"
SCHOOL_HOME_URL = "https://www.ccnu.edu.cn/"

# 这些词用于寻找可能承载公众号信息的校内页面。每个网站只跟进少量相关页，
# 防止目标发现阶段演变成无边界的整站采集。
WECHAT_PAGE_KEYWORDS = (
    "微信",
    "公众号",
    "新媒体",
    "联系我们",
    "关于我们",
    "关注我们",
)

WECHAT_SIGNAL_KEYWORDS = (
    "微信公众号",
    "微信公众",
    "官方微信",
    "公众号",
    "weixin",
    "wechat",
    "qrcode",
    "二维码",
)

