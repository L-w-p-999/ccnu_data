"""微信响应判型：有真实正文容器时忽略平台脚本中的验证 URL。"""
import re
from ccnu_pilot.access import Access, classify as generic_classify


def classify(response, *, max_bytes=5 * 1024 * 1024):
    state = generic_classify(response, max_bytes=max_bytes)
    if state == "验证码" and response.code == 200:
        raw = response.text
        title = re.search(r"<title\b[^>]*>(.*?)</title>", raw, re.I | re.S)
        heading = title.group(1) if title else ""
        if re.search(r'''\bid\s*=\s*["']js_content["']''', raw, re.I) and not re.search(r"验证码|人机验证|安全验证", heading):
            return "正常"
    return state


class WechatAccess(Access):
    def __init__(self, store, send=None, **kwargs):
        super().__init__(store, send=send, response_classifier=classify, **kwargs)
