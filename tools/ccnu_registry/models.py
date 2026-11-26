"""采集与解析阶段共享的数据模型。"""

from dataclasses import dataclass, field


@dataclass
class Anchor:
    """HTML 链接及其可见文本。"""

    href: str
    text: str
    attributes: dict[str, str] = field(default_factory=dict)


@dataclass
class ImageReference:
    """图片地址与可用于判定用途的属性。"""

    src: str
    alt: str = ""
    title: str = ""
    css_class: str = ""
    element_id: str = ""


@dataclass
class DirectoryEntry:
    """权威机构页面中一个带“◆”标记的完整列表项。

    一个列表项可能包含多个官网链接，例如组织部与机关党委各有独立入口，
    因此链接必须作为列表保存，不能只读取第一个 ``a`` 标签。
    """

    name: str
    anchors: list[Anchor]


@dataclass
class ParsedPage:
    """网页中与目标发现有关的结构化内容。"""

    title: str
    anchors: list[Anchor]
    images: list[ImageReference]
    visible_text: str


@dataclass
class FetchResult:
    """一次 HTTP 获取的完整、可审计结果。"""

    requested_url: str
    final_url: str
    status_code: int | None
    content_type: str
    body: bytes
    text: str
    truncated: bool
    error: str = ""

    @property
    def succeeded(self) -> bool:
        return self.status_code is not None and 200 <= self.status_code < 300

