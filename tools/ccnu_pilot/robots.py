"""读取 robots.txt 中对本采集器适用的路径和频率规则。"""

import re
from urllib.parse import quote, unquote


def _normalize(value: str) -> str:
    # ASCII 保留字符中的百分号编码与原路径有不同语义，只解码非保留字符。
    def unreserved(match):
        char = unquote(match[0])
        return char if re.fullmatch(r"[a-zA-Z0-9._~-]", char) else match[0].upper()

    return quote(re.sub(r"%[0-9a-fA-F]{2}", unreserved, value), safe="/?&=:$*%+;@!,()~'-")


class Robots:
    """合并匹配的用户组，并用最具体的路径规则决定是否允许访问。"""

    def __init__(self, text):
        groups = []
        names, rules = [], []
        self.sitemaps = []
        for line in text.lstrip("\ufeff").splitlines():
            key, _, value = line.split("#", 1)[0].partition(":")
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                if rules:
                    groups.append((names, rules))
                    names, rules = [], []
                names.append(value.lower())
            elif names and key in {"allow", "disallow", "crawl-delay", "request-rate"}:
                rules.append((key, value))
            elif key == "sitemap" and value:
                self.sitemaps.append(value)
        groups.append((names, rules))

        preferred = [rules for names, rules in groups if "ccnu-knowledge-pilot" in names]
        selected = preferred or [rules for names, rules in groups if "*" in names]
        self.paths = []
        self.delay = 0.0
        for group in selected:
            for key, value in group:
                if key in {"allow", "disallow"} and value:
                    raw = _normalize(value)
                    ending = raw.endswith("$")
                    raw = raw.removesuffix("$")
                    pattern = re.escape(raw).replace(r"\*", ".*") + ("$" if ending else "")
                    self.paths.append((len(raw.replace("*", "")), key == "allow", re.compile(pattern)))
                elif key == "crawl-delay" and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
                    self.delay = max(self.delay, float(value))
                elif key == "request-rate" and re.fullmatch(r"[1-9][0-9]*/[0-9]+", value):
                    requests, seconds = map(int, value.split("/"))
                    self.delay = max(self.delay, seconds / requests)

    def allows(self, path):
        matching = [(length, allow) for length, allow, rule in self.paths if rule.match(_normalize(path))]
        return max(matching, default=(0, True))[1]
