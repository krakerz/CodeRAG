import tomllib
from pathlib import Path

import pytest
from conftest import git_init

from coderag import cli
from coderag.config import load_config
from coderag.init_cmd import set_projects_root


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    for var in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(h))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(h / ".config"))
    monkeypatch.setenv("APPDATA", str(h / "AppData" / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(h / "AppData" / "Local"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: h))
    return h


@pytest.fixture
def conf(tmp_path, monkeypatch):
    p = tmp_path / "cfg" / "config.toml"
    monkeypatch.setenv("CODERAG_CONFIG", str(p))
    return p


def _root(tmp_path, name="code"):
    root = tmp_path / name
    git_init(root / "app")
    return root


def test_fresh_config_written(home, conf, tmp_path):
    root = _root(tmp_path)
    assert cli.main(["init", "--projects-root", str(root)]) == 0
    # stored with forward slashes (fine for TOML); compare as paths
    stored = tomllib.loads(conf.read_text(encoding="utf-8"))["projects_root"]
    assert Path(stored).expanduser() == root
    cfg = load_config()
    assert cfg.projects_root == root
    assert cfg.ignore_file == root / ".coderagignore"


def test_path_under_home_is_stored_with_tilde(home, conf):
    root = home / "code"
    git_init(root / "app")
    assert cli.main(["init", "--projects-root", str(root)]) == 0
    assert tomllib.loads(conf.read_text(encoding="utf-8"))["projects_root"] == "~/code"
    assert load_config().projects_root == root


def test_existing_config_keeps_everything_else(home, conf, tmp_path):
    root = _root(tmp_path)
    conf.parent.mkdir(parents=True)
    old = (
        '# my notes\nmax_file_bytes = 5 # inline\nprojects_root = "~/old"\n\n'
        "[embed]\nbatch_size = 4\n"
    )
    conf.write_text(old, encoding="utf-8", newline="")
    assert cli.main(["init", "--projects-root", str(root)]) == 0
    new = conf.read_text(encoding="utf-8")
    assert new == old.replace('"~/old"', f'"{root.as_posix()}"')
    assert load_config().embed.batch_size == 4


def test_key_added_before_first_table(tmp_path):
    out = set_projects_root("# c\n[embed]\nbatch_size = 4\n", tmp_path)
    data = tomllib.loads(out)
    # tmp_path sits under the home dir on Windows, so it may be stored as `~/...`
    assert Path(data["projects_root"]).expanduser() == tmp_path
    assert data["embed"] == {"batch_size": 4}
    assert out.startswith("# c\nprojects_root")


def test_key_in_table_is_not_touched(tmp_path):
    text = '[embed.server]\nprojects_root = "x"\n'
    out = set_projects_root(text, tmp_path)
    assert tomllib.loads(out)["embed"]["server"]["projects_root"] == "x"
    assert Path(tomllib.loads(out)["projects_root"]).expanduser() == tmp_path


def test_windows_style_path_round_trips():
    raw = "C:\\Users\\me\\Pro'jects"
    out = set_projects_root("", Path(raw))
    assert Path(tomllib.loads(out)["projects_root"]) == Path(raw)


def test_missing_directory_is_an_error(home, conf, tmp_path, capsys):
    assert cli.main(["init", "--projects-root", str(tmp_path / "nope")]) == 2
    assert "coderag init:" in capsys.readouterr().err
    assert not conf.exists()


def test_force_creates_the_directory(home, conf, tmp_path):
    target = tmp_path / "made"
    assert cli.main(["init", "--projects-root", str(target), "--force"]) == 0
    assert target.is_dir()
    assert load_config().projects_root == target


def test_no_repos_warns_but_writes(home, conf, tmp_path, capsys):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert cli.main(["init", "--projects-root", str(empty)]) == 0
    assert "no project folders" in capsys.readouterr().err
    assert load_config().projects_root == empty


def test_prompt_uses_answer_and_enter_keeps_default(home, conf, tmp_path, monkeypatch):
    root = _root(tmp_path)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt="": str(root))
    assert cli.main(["init"]) == 0
    assert load_config().projects_root == root
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    assert cli.main(["init"]) == 0
    assert load_config().projects_root == root


def test_non_tty_without_flag_keeps_default(home, conf, monkeypatch):
    (home / "Projects").mkdir()
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)

    def boom(prompt=""):
        raise AssertionError("must not prompt")

    monkeypatch.setattr("builtins.input", boom)
    assert cli.main(["init"]) == 0
    assert load_config().projects_root == home / "Projects"
