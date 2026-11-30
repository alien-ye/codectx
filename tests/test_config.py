import json
import sqlite3

from codectx.cli import main
from codectx.config import DEFAULT_MODEL_NAME, load_config


def test_config_layering_and_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("CODECTX_MODEL_NAME", raising=False)
    monkeypatch.delenv("CODECTX_TOKEN_BUDGET", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    index_dir = repo / ".codectx"
    index_dir.mkdir()

    user_cfg = tmp_path / "xdg" / "codectx" / "config.toml"
    user_cfg.parent.mkdir(parents=True)
    user_cfg.write_text('model_name = "user-model"\ntoken_budget = 1111\n')

    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n\n[tool.codectx]\ntoken_budget = 2222\ngraph_depth = 2\n'
    )
    (repo / ".codectx.toml").write_text(
        'token_budget = 3333\nchunk_chars = 900\nskip_dirs = ["generated"]\n'
    )
    (index_dir / "config.toml").write_text("max_snippet_lines = 12\n")

    cfg = load_config(repo, index_dir)
    assert cfg.model_name == "user-model"
    assert cfg.token_budget == 3333
    assert cfg.graph_depth == 2
    assert cfg.chunk_chars == 900
    assert cfg.max_snippet_lines == 12
    assert cfg.skip_dirs == ("generated",)

    monkeypatch.setenv("CODECTX_MODEL_NAME", "env-model")
    cfg_env = load_config(repo, index_dir)
    assert cfg_env.model_name == "env-model"

    cfg_cli = load_config(repo, index_dir, model_name="cli-model")
    assert cfg_cli.model_name == "cli-model"

    capsys.readouterr()
    assert main(["config", str(repo), "--model", "flag-model", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["model_name"] == "flag-model"
    assert payload["token_budget"] == 3333
    assert payload["chunk_chars"] == 900
    assert payload["skip_dirs"] == ["generated"]


def test_default_model_is_blink_int8(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("CODECTX_MODEL_NAME", raising=False)
    cfg = load_config(tmp_path)
    assert cfg.model_name == DEFAULT_MODEL_NAME == "minishlab/blink-code-16M-int8"


def test_config_controls_indexing_chunking_and_context(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "ignored_dir").mkdir()
    (repo / "ignored_dir" / "noise.py").write_text("def should_be_skipped():\n    return 1\n")
    (repo / "pkg" / "mod.py").write_text(
        "def compute_value(x):\n"
        + "".join(f"    step_{i} = x + {i}\n" for i in range(12))
        + "    return step_11\n"
    )
    (repo / ".codectx.toml").write_text(
        'skip_dirs = ["ignored_dir"]\nchunk_chars = 80\nmax_snippet_lines = 4\ntoken_budget = 600\n'
    )

    assert main(["index", str(repo), "--bodies"]) == 0
    with sqlite3.connect(repo / ".codectx" / "bodies.sqlite3") as db:
        files = {row[0] for row in db.execute("SELECT path FROM files")}
        chunk_count = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    assert "pkg/mod.py" in files
    assert "ignored_dir/noise.py" not in files
    assert chunk_count >= 2

    capsys.readouterr()
    assert main(["context", "compute_value", str(repo)]) == 0
    out = capsys.readouterr().out
    assert "more lines truncated" in out


def test_config_model_used_in_embed(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("CODECTX_MODEL_NAME", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text('def alpha():\n    """Alpha helper."""\n    return 1\n')
    (repo / ".codectx.toml").write_text('model_name = "minishlab/blink-code-16M"\n')

    assert main(["index", str(repo), "--bodies"]) == 0
    capsys.readouterr()
    assert main(["embed", str(repo), "--bodies"]) == 0
    out = capsys.readouterr().out
    assert "minishlab/blink-code-16M" in out
    meta = json.loads((repo / ".codectx" / "vectors" / "chunks.meta.json").read_text())
    assert meta["model_id"] == "minishlab/blink-code-16M"

    assert main(["embed", str(repo), "--bodies", "--model", "minishlab/blink-code-16M-int8"]) == 0
    out2 = capsys.readouterr().out
    assert "minishlab/blink-code-16M-int8" in out2
    meta2 = json.loads((repo / ".codectx" / "vectors" / "chunks.meta.json").read_text())
    assert meta2["model_id"] == "minishlab/blink-code-16M-int8"

    assert (
        main(
            [
                "search",
                "Alpha helper",
                str(repo),
                "--mode",
                "body-hybrid",
                "--model",
                "minishlab/blink-code-16M-int8",
            ]
        )
        == 0
    )
    assert (
        main(
            [
                "search",
                "Alpha helper",
                str(repo),
                "--mode",
                "semantic",
                "--model",
                "minishlab/blink-code-16M-int8",
            ]
        )
        == 0
    )
