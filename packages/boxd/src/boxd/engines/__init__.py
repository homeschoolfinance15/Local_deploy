from boxd.engines.base import Engine, EngineError, InstalledModel, PullProgress, RunningModel
from boxd.engines.fake import FakeEngine
from boxd.engines.ollama import OllamaEngine
from boxd.settings import Settings


def make_engine(settings: Settings) -> Engine:
    if settings.engine == "fake":
        return FakeEngine()
    return OllamaEngine(settings.ollama_url)


__all__ = [
    "Engine",
    "EngineError",
    "FakeEngine",
    "InstalledModel",
    "OllamaEngine",
    "PullProgress",
    "RunningModel",
    "make_engine",
]
