"""Tests for the repository setup script."""

import os
from pathlib import Path
import shutil
import subprocess


def _project(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    root = tmp_path / "project"
    script_dir = root / "script"
    fake_bin = tmp_path / "bin"
    script_dir.mkdir(parents=True)
    fake_bin.mkdir()
    shutil.copy2(Path(__file__).parents[1] / "script/setup.sh", script_dir)
    shutil.copy2(Path(__file__).parents[1] / "pyproject.toml", root)

    log = tmp_path / "uv.log"
    uv = fake_bin / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$UV_LOG"\n'
        'if [ "$1 $2" = "python find" ]; then printf "%s\\n" "$MANAGED_PYTHON"; fi\n',
        encoding="utf-8",
    )
    uv.chmod(0o755)
    env = dict(
        os.environ,
        HOME=str(tmp_path / "home"),
        PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        UV_LOG=str(log),
        MANAGED_PYTHON=str(tmp_path / "managed-python"),
    )
    Path(env["HOME"]).mkdir()
    return root, log, env


def test_setup_uses_managed_python_and_locked_dependencies(tmp_path: Path) -> None:
    """Install the managed interpreter and sync the lockfile with uv."""
    root, log, env = _project(tmp_path)

    subprocess.run(
        ["bash", "script/setup.sh"],
        cwd=root,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )

    calls = log.read_text(encoding="utf-8").splitlines()
    assert calls[0] == "python install --upgrade --no-bin 3.14"
    assert calls[1] == "python find --no-project --system --managed-python 3.14"
    assert calls[2].startswith(
        "sync --locked --all-extras --all-groups --inexact --python "
    )
    assert calls[3] == "run --locked --no-sync pre-commit install --install-hooks"


def test_setup_refuses_uv_python_symlink(tmp_path: Path) -> None:
    """Avoid modifying a user-controlled symlink at the managed Python path."""
    root, log, env = _project(tmp_path)
    target = tmp_path / "external"
    target.mkdir()
    (root / ".uv-python").symlink_to(target, target_is_directory=True)

    result = subprocess.run(
        ["bash", "script/setup.sh"],
        cwd=root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "is a symlink" in result.stderr
    assert not log.exists()
