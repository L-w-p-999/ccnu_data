"""支持从仓库根目录执行 python -m ccnu_app。"""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
