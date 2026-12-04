"""Repository hygiene: workflows are least-privilege and pinned, secrets never reach PR code, state merges."""

import json
import pathlib
import re
import subprocess
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
WF = ROOT / ".github" / "workflows"


def workflows():
    return {p.name: yaml.safe_load(p.read_text()) for p in WF.glob("*.yml")}


def test_actions_pinned_to_full_sha():
    for name, text in ((p.name, p.read_text()) for p in WF.glob("*.yml")):
        for ref in re.findall(r"uses:\s*(\S+)", text):
            assert re.search(r"@[0-9a-f]{40}$", ref), f"{name}: {ref} is not pinned to a commit SHA"


def test_default_permissions_are_minimal():
    for name, wf in workflows().items():
        top = wf.get("permissions")
        assert top in ({}, {"contents": "read"}), f"{name}: top-level permissions {top}"


def test_checkout_does_not_persist_credentials():
    for name, wf in workflows().items():
        for job in wf["jobs"].values():
            for step in job.get("steps", []):
                if "actions/checkout" in str(step.get("uses", "")):
                    assert step.get("with", {}).get("persist-credentials") is False, name


def test_write_token_only_in_steps_that_need_it():
    for name, wf in workflows().items():
        for job in wf["jobs"].values():
            assert "GH_TOKEN" not in (job.get("env") or {}), f"{name}: job-level GH_TOKEN"
            for step in job.get("steps", []):
                run = step.get("run", "")
                if any(k in run for k in ("pip install", "npm ci", "fetch_models", "produce")):
                    assert "GH_TOKEN" not in (step.get("env") or {}), f"{name}: token next to third-party code in '{step.get('name')}'"


def test_pull_request_ci_has_no_secrets_and_no_soft_failures():
    text = (WF / "ci.yml").read_text()
    assert "secrets." not in text
    assert "continue-on-error" not in text
    ci = yaml.safe_load(text)
    assert ci["permissions"] == {"contents": "read"}


def test_publishing_workflows_never_run_on_pull_requests():
    for name in ("make-video.yml", "post-video.yml", "pin-freellmapi.yml"):
        on = workflows()[name][True]  # yaml parses `on:` as True
        assert "pull_request" not in on and "pull_request_target" not in on


def test_no_force_flag_reaches_youtube():
    src = (ROOT / "flatframe" / "publish.py").read_text()
    assert "--force" not in src
    yt = re.search(r"def youtube_step.*?\n(?=def )", src, re.DOTALL).group(0)
    assert "force" not in yt


def test_lockfiles_are_hashed_and_engine_locked():
    lock = (ROOT / "requirements.lock").read_text()
    assert "--hash=sha256:" in lock
    pkg = json.loads((ROOT / "engine" / "package.json").read_text())
    for dep, ver in {**pkg["dependencies"], **pkg["devDependencies"], **pkg.get("overrides", {})}.items():
        assert re.fullmatch(r"\d+\.\d+\.\d+", ver), f"{dep} is not pinned exactly ({ver})"
    assert (ROOT / "engine" / "package-lock.json").exists()


def test_no_claude_or_paid_ai_in_production_code():
    for p in (ROOT / "flatframe").glob("*.py"):
        text = p.read_text().lower()
        for bad in ("api.anthropic.com", "anthropic import", "import anthropic", "api.openai.com", "import openai"):
            assert bad not in text, f"{p.name} mentions {bad}"


def test_merge_driver_adds_counters_and_keeps_both_sides(tmp_path):
    base = {"videos": [{"id": "a", "status": "queued"}], "n": 1}
    ours = {"videos": [{"id": "a", "status": "published"}], "n": 3}
    theirs = {"videos": [{"id": "a", "status": "queued"}, {"id": "b", "status": "queued"}], "n": 2}
    paths = []
    for k, obj in (("o", base), ("a", ours), ("b", theirs)):
        p = tmp_path / f"{k}.json"
        p.write_text(json.dumps(obj))
        paths.append(str(p))
    subprocess.run([sys.executable, str(ROOT / "tools" / "merge_state.py"), *paths], check=True)
    out = json.loads(pathlib.Path(paths[1]).read_text())
    assert [v["id"] for v in out["videos"]] == ["a", "b"] and out["videos"][0]["status"] == "published" and out["n"] == 4


def test_token_adder_covers_every_workflow_secret():
    import importlib.util

    spec = importlib.util.spec_from_file_location("add_tokens", ROOT / "tools" / "add_tokens.py")
    add_tokens = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(add_tokens)
    used = set()
    for f in (ROOT / ".github" / "workflows").glob("*.yml"):
        used |= set(re.findall(r"secrets\.([A-Z_]+)", f.read_text(encoding="utf-8")))
    used.discard("GITHUB_TOKEN")
    assert used == set(add_tokens.NAMES)


def test_make_chains_itself_only_while_slots_need_videos():
    """GitHub's cron fires hours late: a real Make that queued a NEW video starts the next one while the gate still wants
    one. A chained run is never a test and still passes the gate. The chain is its own job, so actions: write never
    shares a runner with third-party code."""
    wf = workflows()["make-video.yml"]
    assert wf[True]["workflow_dispatch"]["inputs"]["chain"]["default"] is False
    assert wf["jobs"]["make"]["permissions"] == {"contents": "write"}
    gate = wf["jobs"]["gate"]
    assert "!inputs.chain" in gate["outputs"]["make"] and "inputs.chain" in next(s for s in gate["steps"] if s.get("id") == "gate")["if"]
    assert "!inputs.chain" in wf["jobs"]["make"]["env"]["TEST"]
    names = [s.get("name", "") for s in wf["jobs"]["make"]["steps"]]
    assert names.index("Count the ready videos before making") < names.index("Make the documentary")
    chain = wf["jobs"]["chain"]
    assert chain["needs"] == "make" and chain["permissions"] == {"contents": "read", "actions": "write"}
    assert "needs.make.result == 'success'" in chain["if"] and "needs.make.outputs.test != 'true'" in chain["if"]
    assert chain["steps"][0]["with"]["persist-credentials"] is False
    run = chain["steps"][-1]["run"]
    assert chain["steps"][-1]["env"]["BEFORE"] == "${{ needs.make.outputs.before }}" and "not in b" in run
    assert "-f chain=true -f test=false" in run and "::warning::" in run and "pip install" not in run


def test_post_has_a_timer_like_dispatch_and_make_nudges_it():
    """`scheduled=true` = behave like the cron (post only if flatframe.gate says due, no --now): Claude covers a stalled
    GitHub timer with it, and a Make that queued a NEW video nudges it. The plain button still posts now."""
    wf = workflows()["post-video.yml"]
    assert wf[True]["workflow_dispatch"]["inputs"]["scheduled"]["default"] is False
    steps = wf["jobs"]["post"]["steps"]
    gate = next(s for s in steps if s.get("id") == "gate")["run"]
    assert 'inputs.scheduled }}" != "true"' in gate and "python -m flatframe.gate post" in gate
    post = next(s for s in steps if s.get("name", "").startswith("Post"))["run"]
    assert "!inputs.scheduled && '--now'" in post
    run = workflows()["make-video.yml"]["jobs"]["chain"]["steps"][-1]["run"]
    assert "gh workflow run post-video.yml" in run and "-f scheduled=true" in run


def test_niche_lives_in_the_english_channel_skill():
    """the repo config has no niche: languages.en.niche points at the channel skill's NICHE.md (same key as the other bots)"""
    from flatframe import config_check, ideas
    from flatframe.common import load_config

    cfg = load_config()
    assert "categories" not in cfg["ideas"]
    cats = ideas.categories(cfg)
    assert cats[0] == "strange but documented historical events" and len(cats) == 15
    assert cfg["languages"]["en"]["niche"].startswith(".claude/skills/")
    import copy

    import pytest

    bad = copy.deepcopy(cfg)
    bad["languages"]["en"]["niche"] = "nope/NICHE.md"
    with pytest.raises(config_check.ConfigError):
        config_check.validate(bad)
