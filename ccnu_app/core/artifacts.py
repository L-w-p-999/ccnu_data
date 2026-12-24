"""交付文件的公共约定。各阶段共用摘要算法和报告转义规则，避免同一份输入写出不同字节。"""

import hashlib
from pathlib import Path


def sha256_file(path: Path, *, chunk_size: int = 4 * 1024 * 1024) -> str:
    """按块计算文件摘要，大型数据包和压缩快照都无需整体读入内存。"""
    if chunk_size <= 0:
        raise ValueError("文件摘要的分块大小必须为正数")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(chunk_size), b""):
            digest.update(block)
    return digest.hexdigest()


def code_fingerprints(*sources: str | Path) -> dict[str, str]:
    """回放时也校验公共报告代码，防止只修改转义规则却遗漏源码变更。"""
    paths = [Path(source) for source in (*sources, __file__)]
    return {path.name: sha256_file(path) for path in paths}


def markdown_text(text: str) -> str:
    """将多行文本压成单行，避免左尖括号和竖线被解释为标签或表格分列。"""
    return " ".join(text.split()).replace("<", "&lt;").replace("|", "&#124;")


def markdown_label(text: str, *, limit: int | None = None) -> str:
    """链接文字还要转义方括号。先截断再转义，保持旧版主题报告的字符边界。"""
    label = markdown_text(text)
    if limit is not None:
        label = label[:limit]
    return label.replace("[", "&#91;").replace("]", "&#93;")


def csv_title(value: str) -> str:
    """筛选结果供电子表格复核。为可能被当成公式的标题加文本标记，不改变原始数据。"""
    return "'" + value if value.startswith(("=", "+", "-", "@")) else value
