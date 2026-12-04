import copy
import json
import os
import pathlib

import pytest

from flatframe import common

ROOT = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture
def cfg():
    return copy.deepcopy(common.load_config())


@pytest.fixture(autouse=True)
def tmp_data(tmp_path, monkeypatch):
    """Every test gets its own data/ and out/ (state files never touch the repo)."""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(common, "DATA", data)
    monkeypatch.setattr(common, "HISTORY", data / "history.json")
    monkeypatch.setattr(common, "OUT", tmp_path / "out")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)  # no test can reach Gemini TTS (or any provider)
    monkeypatch.delenv("FREELLMAPI_KEYS", raising=False)
    return data


@pytest.fixture
def sample():
    d = ROOT / "samples" / "emu-war"
    return {n: json.loads((d / f"{n}.json").read_text()) for n in ("research", "script", "board", "idea")}


@pytest.fixture(autouse=True)
def no_github(tmp_path, monkeypatch):
    """No test may reach GitHub: a stand-in `gh` that always fails comes first on PATH, and no repo is named."""
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text("#!/bin/sh\necho 'gh is disabled in tests' >&2\nexit 1\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    for name in ("GITHUB_REPOSITORY", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
