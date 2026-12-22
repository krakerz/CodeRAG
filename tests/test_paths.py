from pathlib import Path

from coderag import paths

WIN = {"APPDATA": "C:/Users/u/AppData/Roaming", "LOCALAPPDATA": "C:/Users/u/AppData/Local"}


def test_linux_paths_unchanged():
    assert paths.config_file("linux") == Path("~/.config/coderag/config.toml").expanduser()
    assert paths.data_dir("linux") == Path("~/.local/share/coderag").expanduser()
    assert paths.install_root("linux") == Path("~/.local/opt/coderag").expanduser()
    assert paths.bin_dir("linux") == Path("~/.local/bin").expanduser()
    assert paths.llama_prefix("linux") == Path("~/.local/opt/llama.cpp").expanduser()
    assert paths.log_dir("linux") == Path("~/.local/share/coderag/logs").expanduser()


def test_windows_paths():
    root = Path("C:/Users/u/AppData/Local")
    assert paths.config_file("win32", WIN) == Path("C:/Users/u/AppData/Roaming/coderag/config.toml")
    assert paths.data_dir("win32", WIN) == root / "coderag" / "data"
    assert paths.install_root("win32", WIN) == root / "Programs" / "coderag"
    assert paths.bin_dir("win32", WIN) == paths.install_root("win32", WIN)
    assert paths.llama_prefix("win32", WIN) == root / "coderag" / "llama.cpp"
    assert paths.log_dir("win32", WIN) == root / "coderag" / "logs"


def test_windows_fallbacks_when_env_unset():
    assert paths.appdata({}) == Path("~/AppData/Roaming").expanduser()
    assert paths.localappdata({}) == Path("~/AppData/Local").expanduser()


def test_darwin_log_dir():
    assert paths.log_dir("darwin") == Path("~/Library/Logs/coderag").expanduser()
    assert paths.config_file("darwin") == paths.config_file("linux")


def test_exe_name():
    assert paths.exe_name("coderag", "linux") == "coderag"
    assert paths.exe_name("coderag", "win32") == "coderag.exe"
