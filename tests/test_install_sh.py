import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "packaging" / "install.sh"
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX installer")


@pytest.fixture
def run(tmp_path):
    release = tmp_path / "release"
    (release / "coderag").mkdir(parents=True)
    shutil.copy(SCRIPT, release / "install.sh")
    tools = tmp_path / "tools"  # a stand-in, so the user's real systemd isn't reloaded
    tools.mkdir()
    (tools / "systemctl").write_text("#!/bin/sh\n")
    (tools / "systemctl").chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()

    def _run(version, *args, works=True):
        program = release / "coderag" / "coderag"
        program.write_text(f"#!/bin/sh\necho coderag {version}\nexit {0 if works else 1}\n")
        program.chmod(0o755)
        env = {"HOME": str(home), "PATH": f"{tools}:{os.environ['PATH']}"}
        return subprocess.run(
            ["sh", str(release / "install.sh"), *args], env=env, capture_output=True, text=True
        )

    _run.home = home
    return _run


def version(home):
    out = subprocess.run([home / ".local/bin/coderag"], capture_output=True, text=True)
    return out.stdout.strip()


def test_install_upgrade_uninstall(run):
    opt = run.home / ".local/opt/coderag"
    for v in ("1", "2"):
        assert run(v).returncode == 0
        assert version(run.home) == f"coderag {v}"
    assert not opt.is_symlink()
    assert run("2", "--uninstall").returncode == 0
    assert not opt.exists() and not (run.home / ".local/bin/coderag").is_symlink()


def test_symlinked_program_directory_stays_a_link(run):
    opt, real = run.home / ".local/opt/coderag", run.home / "apps/coderag"
    assert run("1").returncode == 0
    real.parent.mkdir()
    opt.rename(real)
    opt.symlink_to(real)
    assert version(run.home) == "coderag 1"

    assert run("2").returncode == 0
    assert opt.is_symlink() and version(run.home) == "coderag 2"
    assert run("3", works=False).returncode != 0
    assert opt.is_symlink() and version(run.home) == "coderag 2"
    assert sorted(p.name for p in real.parent.iterdir()) == ["coderag"]

    assert run("2", "--uninstall").returncode == 0
    assert not real.exists() and not opt.is_symlink()


def test_dangling_link_blocks_only_the_install(run):
    opt = run.home / ".local/opt/coderag"
    opt.parent.mkdir(parents=True)
    opt.symlink_to(run.home / "gone")
    got = run("1")
    assert got.returncode != 0 and "missing directory" in got.stderr
    assert opt.is_symlink()

    got = run("1", "--help")
    assert got.returncode == 0 and "--uninstall" in got.stdout
    assert opt.is_symlink()

    bin_link = run.home / ".local/bin/coderag"
    bin_link.parent.mkdir()
    bin_link.symlink_to(opt / "coderag")
    assert run("1", "--uninstall").returncode == 0
    assert not opt.is_symlink() and not bin_link.is_symlink()
    assert run("1").returncode == 0
    assert version(run.home) == "coderag 1"
