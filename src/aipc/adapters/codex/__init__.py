"""First real provider; importing this package never imports or launches the SDK."""

from .adapter import CodexAdapter
from .config import CodexAdapterConfig
from .errors import CodexAdapterError
from .events import CodexRawResult
from .normalizer import CodexNormalizer
from .telemetry import CodexTelemetryExtractor
from .transport import RUNTIME_VERSIONS, SDK_VERSION


def probe_sdk_capabilities() -> tuple[bool, str | None, str | None]:
    """Lazily inspect openai-codex SDK capabilities and bundled binary path."""
    import importlib
    import importlib.metadata
    import importlib.util
    from pathlib import Path

    from .transport import _verify_codex_sdk_surface

    sdk_installed = False
    sdk_ver: str | None = None
    cli_path: str | None = None
    try:
        sdk_ver = importlib.metadata.version("openai-codex")
        spec = importlib.util.find_spec("openai_codex")
        if spec is not None:
            sdk_mod = importlib.import_module("openai_codex")
            _verify_codex_sdk_surface(sdk_mod)
            sdk_installed = True
        if spec and spec.origin:
            pkg_dir = Path(spec.origin).resolve().parent
            for candidate in (
                pkg_dir / "bin" / "codex.exe",
                pkg_dir / "bin" / "codex",
                pkg_dir / "codex.exe",
                pkg_dir / "codex",
            ):
                if candidate.is_file():
                    cli_path = str(candidate)
                    break
    except (
        ImportError,
        ValueError,
        OSError,
        CodexAdapterError,
    ):
        sdk_installed = False
    return sdk_installed, sdk_ver, cli_path


__all__ = [
    "CodexAdapter",
    "CodexAdapterConfig",
    "CodexAdapterError",
    "CodexNormalizer",
    "CodexRawResult",
    "CodexTelemetryExtractor",
    "RUNTIME_VERSIONS",
    "SDK_VERSION",
    "probe_sdk_capabilities",
]
