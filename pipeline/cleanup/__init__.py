"""统一清理引擎：plan / apply / report。

所有删除逻辑只在 engine.py；各入口（Console / watcher / 手工 CLI）只负责
选 target + scopes，不再各自写 rmtree。两条链路（串流 / UI）各提供一个
discover 适配器，登记产物优先走 cleanup_manifest.json，无清单时回退启发式。
"""
from . import scopes
from . import manifest
from . import engine
from .engine import Artifact, plan, apply, report

__all__ = ["scopes", "manifest", "engine", "Artifact", "plan", "apply", "report"]
