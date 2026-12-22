import dataclasses
from pathlib import Path

import pytest

from coderag.config import (
    Config,
    ConfigError,
    backend_api_key,
    config_path,
    embed_api_key,
    load_config,
    parse_config,
)


def test_defaults_when_missing(tmp_path):
    cfg = load_config(tmp_path / "nope.toml")
    assert cfg == Config()
    assert [b.name for b in cfg.embed.backends] == ["llama-server", "lmstudio", "ollama"]
    assert cfg.embed.batch_size == 16
    assert cfg.embed.concurrency == 4
    assert cfg.embed.server.binary == "llama-server"
    assert cfg.embed.server.port == "auto"
    assert cfg.max_file_bytes == 1024 * 1024
    assert cfg.projects_root == Path("~/Projects").expanduser()


def test_ignore_file_follows_projects_root(tmp_path):
    p = tmp_path / "c.toml"
    root = tmp_path / "code"
    p.write_text(f'projects_root = "{root.as_posix()}"\n')
    assert load_config(p).ignore_file == root / ".coderagignore"
    other = tmp_path / "ign"
    p.write_text(f'projects_root = "{root.as_posix()}"\nignore_file = "{other.as_posix()}"\n')
    assert load_config(p).ignore_file == other


def test_env_var_selects_file(tmp_path, monkeypatch):
    p = tmp_path / "c.toml"
    p.write_text(
        'data_dir = "~/x"\n[embed]\nurls = ["http://a/v1", "http://b/v1"]\nbatch_size = 8\n'
    )
    monkeypatch.setenv("CODERAG_CONFIG", str(p))
    assert config_path() == p
    cfg = load_config()
    assert cfg.data_dir == Path("~/x").expanduser()
    assert cfg.embed.urls == ["http://a/v1", "http://b/v1"]
    assert cfg.embed.batch_size == 8
    assert cfg.embed.model == Config().embed.model


@pytest.mark.parametrize(
    ("toml", "key"),
    [
        ("max_file_bytes = 'big'", "max_file_bytes"),
        ("max_file_bytes = true", "max_file_bytes"),
        ("data_dir = 3", "data_dir"),
        ("[embed]\nbatch_size = 0", "embed.batch_size"),
        ("[embed]\nurls = []", "embed.urls"),
        ("[embed]\nurls = 'http://x'", "embed.urls"),
        ("[embed]\ntimeout_s = 'soon'", "embed.timeout_s"),
        ("[embed]\nconcurrency = 0", "embed.concurrency"),
        ("[embed]\nserver = 1", "embed.server"),
        ("[embed.server]\nport = 'x'", "embed.server.port"),
        ("[embed.server]\nport = 0", "embed.server.port"),
        ("[embed.server]\nbinary = ''", "embed.server.binary"),
        ("[embed.server]\nextra_args = 'x'", "embed.server.extra_args"),
        ("[embed.server]\nextra_args = [1]", "embed.server.extra_args"),
        ("[embed.server]\nbogus = 1", "embed.server.bogus"),
        ("embed = 1", "embed"),
        ("bogus = 1", "bogus"),
        ("[embed]\nbogus = 1", "embed.bogus"),
    ],
)
def test_bad_values_name_the_key(tmp_path, toml, key):
    p = tmp_path / "c.toml"
    p.write_text(toml)
    with pytest.raises(ConfigError, match=key):
        load_config(p)


def test_invalid_toml(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("= nope")
    with pytest.raises(ConfigError, match="invalid TOML"):
        load_config(p)


def test_example_config_loads_and_matches_defaults():
    example = Path(__file__).parent.parent / "contrib" / "config.example.toml"
    # the example documents the Linux/macOS layout; Windows' default data_dir is under LOCALAPPDATA
    linux_data = Path("~/.local/share/coderag").expanduser()
    assert load_config(example) == dataclasses.replace(Config(), data_dir=linux_data)


def test_api_key_env_then_file(tmp_path, monkeypatch):
    env = tmp_path / "k.env"
    env.write_text("# c\nexport OTHER=1\nMY_KEY='from-file'\n")
    p = tmp_path / "c.toml"
    p.write_text(f'[embed]\napi_key_env = "MY_KEY"\nenv_file = "{env.as_posix()}"\n')
    cfg = load_config(p).embed
    monkeypatch.delenv("MY_KEY", raising=False)
    assert embed_api_key(cfg) == "from-file"
    monkeypatch.setenv("MY_KEY", "from-env")
    assert embed_api_key(cfg) == "from-env"


def test_server_table_overrides(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[embed.server]\nbinary = "~/x/llama-server"\nport = 18080\nextra_args = ["-fa"]\n'
    )
    sv = load_config(p).embed.server
    assert (sv.binary, sv.port, sv.extra_args) == ("~/x/llama-server", 18080, ["-fa"])
    assert sv.parallel == 4


def test_prefix_and_max_chars(tmp_path):
    cfg = load_config(tmp_path / "nope.toml").embed
    assert (cfg.document_prefix, cfg.query_prefix) == ("search_document: ", "search_query: ")
    assert cfg.max_chars == 6000
    p = tmp_path / "c.toml"
    p.write_text('[embed]\ndocument_prefix = ""\nquery_prefix = "q: "\nmax_chars = 100\n')
    cfg = load_config(p).embed
    assert (cfg.document_prefix, cfg.query_prefix, cfg.max_chars) == ("", "q: ", 100)


@pytest.mark.parametrize(
    ("toml", "key"),
    [
        ("[embed]\nquery_prefix = 3", "embed.query_prefix"),
        ("[embed]\ndocument_prefix = false", "embed.document_prefix"),
        ("[embed]\nmax_chars = 0", "embed.max_chars"),
    ],
)
def test_bad_prefix_values(tmp_path, toml, key):
    p = tmp_path / "c.toml"
    p.write_text(toml)
    with pytest.raises(ConfigError, match=key):
        load_config(p)


def test_backends_parse(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(
        '[[embed.backends]]\nname = "a"\nurl = "http://a/v1"\nmodel = "m-a"\n'
        '[[embed.backends]]\nname = "b"\nurl = "http://b/v1"\nmodel = "m-b"\n'
        'api_key_env = "B_KEY"\nenv_file = "~/b.env"\n'
    )
    a, b = load_config(p).embed.resolved_backends(tmp_path)
    assert (a.name, a.model, a.api_key_env) == ("a", "m-a", "")
    assert (b.url, b.api_key_env, b.env_file) == (
        "http://b/v1",
        "B_KEY",
        Path("~/b.env").expanduser(),
    )


def test_urls_become_backends_with_the_canonical_model(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[embed]\nurls = ["http://a/v1"]\nmodel = "m"\napi_key_env = "K"\n')
    (b,) = load_config(p).embed.resolved_backends(tmp_path)
    assert (b.url, b.model, b.api_key_env) == ("http://a/v1", "m", "K")


@pytest.mark.parametrize(
    ("toml", "key"),
    [
        (
            '[embed]\nurls = ["http://a"]\n[[embed.backends]]\nname="a"\nurl="u"\nmodel="m"',
            "mutually",
        ),
        ("[[embed.backends]]\nname = 'a'\nurl = 'u'", r"backends\[0\]\.model"),
        ("[[embed.backends]]\nname='a'\nurl='u'\nmodel='m'\nbogus=1", "backends\\[0\\]\\.bogus"),
        (
            "[[embed.backends]]\nname='a'\nurl='u'\nmodel='m'\n[[embed.backends]]\nname='a'\nurl='v'\nmodel='m'",
            "unique",
        ),
        ("[embed]\nbackends = 'x'", "embed.backends"),
    ],
)
def test_bad_backends(tmp_path, toml, key):
    p = tmp_path / "c.toml"
    p.write_text(toml)
    with pytest.raises(ConfigError, match=key):
        load_config(p)


def test_backend_key_from_its_own_env_file(tmp_path, monkeypatch):
    env = tmp_path / "e.env"
    env.write_text("LM_KEY=secret\n")
    p = tmp_path / "c.toml"
    p.write_text(
        f'[[embed.backends]]\nname="a"\nurl="u"\nmodel="m"\napi_key_env="LM_KEY"\nenv_file="{env.as_posix()}"\n'
        '[[embed.backends]]\nname="b"\nurl="v"\nmodel="m"\n'
    )
    monkeypatch.delenv("LM_KEY", raising=False)
    cfg = load_config(p).embed
    a, b = cfg.resolved_backends(tmp_path)
    assert backend_api_key(cfg, a) == "secret"
    assert backend_api_key(cfg, b) is None


def test_sleep_idle_seconds(tmp_path):
    assert load_config(tmp_path / "nope.toml").embed.server.sleep_idle_seconds == 300
    p = tmp_path / "c.toml"
    p.write_text("[embed.server]\nsleep_idle_seconds = 0\n")
    assert load_config(p).embed.server.sleep_idle_seconds == 0
    p.write_text("[embed.server]\nsleep_idle_seconds = 60\n")
    assert load_config(p).embed.server.sleep_idle_seconds == 60
    for bad in ("-1", "false", '"300"'):
        p.write_text(f"[embed.server]\nsleep_idle_seconds = {bad}\n")
        with pytest.raises(ConfigError, match="embed.server.sleep_idle_seconds"):
            load_config(p)


def test_query_log_switch():
    assert parse_config({}).query_log is True
    assert parse_config({"query_log": False}).query_log is False
    with pytest.raises(ConfigError, match="query_log"):
        parse_config({"query_log": "no"})
