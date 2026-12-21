"""Live package façade forwarding reads/writes to qdrant_proxy_final.legacy."""
import sys
import types
from . import legacy as _legacy


class _FacadeModule(types.ModuleType):
    def __getattr__(self, name: str):
        if name == "DashboardHandler":
            from .dashboard_handler import DashboardHandler
            return DashboardHandler
        return getattr(_legacy, name)

    def __setattr__(self, name: str, value):
        if name.startswith("__") and name.endswith("__"):
            super().__setattr__(name, value)
        else:
            setattr(_legacy, name, value)

    def __delattr__(self, name: str):
        if name.startswith("__") and name.endswith("__"):
            super().__delattr__(name)
        else:
            delattr(_legacy, name)

    def __dir__(self):
        return sorted(set(super().__dir__()) | set(dir(_legacy)))


sys.modules[__name__].__class__ = _FacadeModule
