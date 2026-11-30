"""Layered configuration loader (.codectx.toml, pyproject.toml, user config, env vars)."""

import os
import tomllib
from dataclasses import asdict, dataclass, replace
from pathlib import Path

DEFAULT_MODEL_NAME = "minishlab/blink-code-16M-int8"


@dataclass(frozen=True, slots=True)
class CodectxConfig:
    model_name: str = DEFAULT_MODEL_NAME
    chunk_chars: int = 2000
    parent_chars: int = 6000
    context_chars: int = 512
    token_budget: int = 8000
    graph_depth: int = 1
    max_snippet_lines: int = 60
    rrf_k: int = 60
    symbol_rrf_weights: tuple[float, float] = (0.7, 0.3)
    nl_rrf_weights: tuple[float, float] = (0.5, 0.5)
    test_path_penalty: float = 0.45
    reexport_path_penalty: float = 0.65
    file_saturation_decay: float = 0.5
    bm25_k1: float = 1.5
    bm25_b: float = 0.75
    rerank_enabled: bool = True
    rerank_pool: int = 25
    skip_dirs: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()

    def to_dict(self):
        data = asdict(self)
        for key in ("symbol_rrf_weights", "nl_rrf_weights", "skip_dirs", "sources"):
            data[key] = list(data[key])
        return data


def _user_config_path():
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "codectx" / "config.toml"


def _read_toml_section(path, *, pyproject=False):
    if not path or not path.is_file():
        return {}
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RuntimeError(f"Invalid config TOML at {path}: {exc}") from exc
    section = raw.get("tool", {}).get("codectx", {}) if pyproject else raw.get("codectx", raw)
    return section if isinstance(section, dict) else {}


def _apply_mapping(cfg, data, source_label):
    if not data:
        return cfg
    updates = {}
    int_fields = {
        "chunk_chars",
        "parent_chars",
        "context_chars",
        "token_budget",
        "graph_depth",
        "max_snippet_lines",
        "rrf_k",
        "rerank_pool",
    }
    float_fields = {
        "test_path_penalty",
        "reexport_path_penalty",
        "file_saturation_decay",
        "bm25_k1",
        "bm25_b",
    }
    for key, val in data.items():
        if key == "rerank_enabled" and isinstance(val, bool):
            updates[key] = val
        elif key == "model_name" and isinstance(val, str) and val.strip():
            updates[key] = val.strip()
        elif key in int_fields and isinstance(val, int) and not isinstance(val, bool):
            updates[key] = val
        elif key in float_fields and isinstance(val, (int, float)) and not isinstance(val, bool):
            updates[key] = float(val)
        elif (
            key in {"symbol_rrf_weights", "nl_rrf_weights"}
            and isinstance(val, (list, tuple))
            and len(val) == 2
        ):
            updates[key] = (float(val[0]), float(val[1]))
        elif key == "skip_dirs" and isinstance(val, (list, tuple)):
            updates[key] = tuple(str(x) for x in val if str(x))
    if not updates:
        return cfg
    return replace(cfg, **updates, sources=(*cfg.sources, source_label))


def load_config(root=None, index_dir=None, *, model_name=None):
    """Load config from user config -> pyproject.toml -> .codectx.toml -> index config -> env -> CLI."""
    cfg = CodectxConfig()
    candidates = [(_user_config_path(), False)]
    if root:
        root_path = Path(root).resolve()
        candidates.append((root_path / "pyproject.toml", True))
        candidates.append((root_path / ".codectx.toml", False))
    if index_dir:
        idx_path = Path(index_dir).resolve()
        candidates.append((idx_path / "config.toml", False))
    seen = set()
    for path, is_pyproj in candidates:
        resolved = path.resolve()
        key = (resolved, is_pyproj)
        if key in seen:
            continue
        seen.add(key)
        cfg = _apply_mapping(cfg, _read_toml_section(resolved, pyproject=is_pyproj), str(resolved))

    env_overrides = {}
    if env_model := os.environ.get("CODECTX_MODEL_NAME", "").strip():
        env_overrides["model_name"] = env_model
    for env_key, attr in (
        ("CODECTX_TOKEN_BUDGET", "token_budget"),
        ("CODECTX_CHUNK_CHARS", "chunk_chars"),
        ("CODECTX_PARENT_CHARS", "parent_chars"),
        ("CODECTX_CONTEXT_CHARS", "context_chars"),
        ("CODECTX_GRAPH_DEPTH", "graph_depth"),
        ("CODECTX_MAX_SNIPPET_LINES", "max_snippet_lines"),
    ):
        if raw := os.environ.get(env_key, "").strip():
            try:
                env_overrides[attr] = int(raw)
            except ValueError as exc:
                raise ValueError(f"{env_key} must be an integer: {raw!r}") from exc
    if env_overrides:
        cfg = replace(cfg, **env_overrides, sources=(*cfg.sources, "env"))
    if model_name:
        cfg = replace(cfg, model_name=model_name, sources=(*cfg.sources, "cli"))
    return cfg
