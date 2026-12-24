"""专项运维命令注册表。只在调用对应命令时加载模块，避免状态查询依赖可选 SDK。"""

from importlib import import_module

# 名称、模块与函数均来自固定的应用内清单。参数原样传给原有解析器，保留帮助和退出码。
COMMANDS = {
    "batch": ("ccnu_app.commands.enrichment", "batch"),
    "m1": ("ccnu_app.commands.build", "build_m1"),
    "m2": ("ccnu_app.commands.enrichment", "enrich"),
    "pipeline": ("ccnu_app.commands.build", "main"),
    "quality": ("ccnu_app.selection.filter", "main"),
    "screen": ("ccnu_app.selection.intake", "main"),
    "topics": ("ccnu_app.topics.analysis", "main"),
    "web": ("ccnu_app.commands.website", "main"),
}


def run_command(name: str, arguments: list[str], settings) -> int:
    module, entry = COMMANDS[name]
    # 仅查询原文或加工缓存时连接 MySQL。帮助、预演、纯文件回放和百炼进度查询无需连接。
    needs_db = (name in ("web", "m2") or (name == "topics" and "snapshot" in arguments)
                or (name == "batch" and {"prepare", "collect", "run-all"}.intersection(arguments))
                or (name == "pipeline" and "run" in arguments and "--dry-run" not in arguments)
                or (name in ("quality", "m1") and "--with-source" in arguments))
    if needs_db and not {"-h", "--help"}.intersection(arguments):
        from ccnu_app.storage.database import open_database
        settings.pipeline.engine = open_database(settings)
    try:
        result = getattr(import_module(module), entry)(arguments, settings=settings)
        return 0 if result is None else result
    finally:
        if settings.pipeline.engine is not None:
            settings.pipeline.engine.dispose()
