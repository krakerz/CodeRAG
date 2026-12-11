from pathlib import Path

import pytest

from coderag.config import Config, ConfigError, config_path, embed_api_key, load_config


def test_defaults_when_missing(tmp_path):
    cfg = load_config(tmp_path / "nope.toml")
    assert cfg == Config()
    assert cfg.embed.urls == ["http://127.0.0.1:8080/v1"]
    assert cfg.embed.batch_size == 16
    assert cfg.embed.concurrency == 4
    assert cfg.embed.server.binary == "llama-server"
    assert cfg.embed.server.port == 8080
    assert cfg.max_file_bytes == 1024 * 1024
    assert cfg.projects_root == Path("~/Projects").expanduser()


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
    assert load_config(example) == Config()


def test_api_key_env_then_file(tmp_path, monkeypatch):
    env = tmp_path / "k.env"
    env.write_text("# c\nexport OTHER=1\nMY_KEY='from-file'\n")
    p = tmp_path / "c.toml"
    p.write_text(f'[embed]\napi_key_env = "MY_KEY"\nenv_file = "{env}"\n')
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
