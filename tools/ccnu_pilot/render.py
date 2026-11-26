"""选择性使用无头 Chromium 解析已取得的公开网页 DOM。"""

import json
import subprocess
from pathlib import Path


def render_dom(url, html):
    """浏览器在独立进程中运行。超时或依赖缺失时把错误返回给采集队列。"""

    script = Path(__file__).with_name("render_dom.cjs")
    try:
        result = subprocess.run(
            ["node", str(script)], input=json.dumps({"url": url, "html": html}),
            encoding="utf-8", capture_output=True, timeout=20, check=True,
        )
        return json.loads(result.stdout)["html"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
        raise RuntimeError("无头浏览器渲染失败，请检查 Node.js、Playwright 和 Edge") from exc
