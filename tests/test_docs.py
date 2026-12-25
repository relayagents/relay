"""Docs that mirror code stay in sync."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from relayagents.cli import agent_setup
from relayagents.core.events import EVENT_TYPES
from relayagents.core.permissions import DEFAULT_POLICY
from relayagents.core.repo_policy import LOCKFILES
from relayagents.tools import TOOLS

DOCS = Path(__file__).resolve().parents[1] / "docs"
ROOT = DOCS.parent


def test_permissions_table_matches_code() -> None:
    text = (DOCS / "permissions.md").read_text()
    rows = dict(re.findall(r"^\| `([a-z_.]+)` \| (auto|approve|forbid) \|", text, flags=re.M))
    assert rows == DEFAULT_POLICY


def test_data_model_lists_every_event_type() -> None:
    text = (DOCS / "data-model.md").read_text()
    for t in EVENT_TYPES:
        assert f"| `{t}` |" in text, t


def test_watcher_guide_lists_every_default_lockfile() -> None:
    guide = (DOCS / "pr-watcher.md").read_text()
    listed = guide.split("leaves out lockfiles:", 1)[1].split("To keep these", 1)[0]
    assert set(re.findall(r"`([^`]+)`", listed)) == set(LOCKFILES)


def test_readme_lists_every_tool() -> None:
    text = (ROOT / "README.md").read_text()
    for spec in TOOLS:
        assert f"`{spec.name}" in text, spec.name


def test_adr_index_matches_files() -> None:
    index = (DOCS / "adr" / "README.md").read_text()
    for f in sorted((DOCS / "adr").glob("0*.md")):
        assert f.name in index, f.name


SKILL = ROOT / "src" / "relayagents" / "agent_plugin" / "skills" / "relay" / "SKILL.md"


def test_agent_skill_lists_every_tool() -> None:
    text = SKILL.read_text()
    table = set(re.findall(r"^\| `([a-z_]+)` \|", text, flags=re.M))
    assert table == {spec.name for spec in TOOLS}


def test_agent_skill_approval_keys_match_policy() -> None:
    approvals = SKILL.read_text().split("## Approvals", 1)[1]
    keys = set(re.findall(r"`([a-z_]+(?:\.[a-z_]+)+)`", approvals))
    assert keys == {k for k, v in DEFAULT_POLICY.items() if v == "approve"}


def test_agent_plugin_is_wired_to_the_marketplace() -> None:
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())
    (entry,) = market["plugins"]
    plugin_dir = (ROOT / entry["source"]).resolve()
    manifest = json.loads((plugin_dir / ".claude-plugin" / "plugin.json").read_text())
    assert manifest["name"] == entry["name"] == "relay"
    assert manifest["defaultEnabled"] is False  # opt-in per project (ADR-0010)
    assert f"{entry['name']}@{market['name']}" == agent_setup.PLUGIN_ID
    assert plugin_dir == ROOT / agent_setup.MARKETPLACE_SPARSE[1]
    assert all((ROOT / p).exists() for p in agent_setup.MARKETPLACE_SPARSE)
    assert Path(str(agent_setup.skill_source() / "SKILL.md")) == SKILL
    front = re.match(r"---\n(.*?)\n---\n", SKILL.read_text(), flags=re.S)
    assert front and "name: relay\n" in front.group(1) + "\n"
    assert len(front.group(1)) <= 1024


def test_connect_guide_matches_setup_agent() -> None:
    # docs/connect-your-agent.md is followed by agents, word for word; keep its table true.
    text = (DOCS / "connect-your-agent.md").read_text()
    rows = dict(re.findall(r"^\| [^|]+ \| `([a-z-]+)` \| (.+?) \|$", text, flags=re.M))
    assert set(rows) == set(agent_setup.PROJECT_AGENTS)
    for agent, cell in rows.items():
        env = agent_setup.TOKEN_ENV.get(agent)
        assert (f"`{env}`" in cell) if env else cell.startswith("none"), agent
    skill = SKILL.read_text()
    assert "docs/connect-your-agent.md" in skill
    assert f"<{'|'.join(agent_setup.PROJECT_AGENTS)}>" in skill


def test_the_skills_review_commands_read_the_base_branch(tmp_path: Path) -> None:
    # Agents run these as written. On a pull request that renames a file, the history has to be
    # looked up under the old name. GitHub takes CODEOWNERS from the base branch, and a change to
    # either file counts once it is merged.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

    def run(command: str) -> str:
        command = command.replace("<base>", "main")
        done = subprocess.run(
            ["bash", "-c", command], cwd=tmp_path, env=env, check=True, capture_output=True
        )
        return done.stdout.decode()

    def commit(who: str) -> None:
        run(f"git add -A && git -c user.name=x -c user.email={who}@example.com commit -q -m x")

    run("git init -q -b main .")
    (tmp_path / "old name.py").write_text("".join(f"line {n}\n" for n in range(50)))
    (tmp_path / "CODEOWNERS").write_text("* @grace-gh\n")
    (tmp_path / ".relay").mkdir()
    (tmp_path / ".relay" / "policy.toml").write_text('[review]\nmode = "off"\n')
    commit("grace")
    run("git checkout -q -b change && git mv 'old name.py' new.py")
    (tmp_path / "CODEOWNERS").write_text("* @mallory\n")
    (tmp_path / ".relay" / "policy.toml").unlink()
    commit("mallory")

    review = SKILL.read_text().split("## Suggest a reviewer", 1)[1].split("\n## ", 1)[0]
    commands = [" ".join(c.split()) for c in re.findall(r"`(git [^`]+)`", review)]
    (names,) = [c for c in commands if "--name-only" in c and "xargs" not in c]
    (history,) = [c for c in commands if "xargs" in c]
    (policy, owners) = [c for c in commands if c.startswith("git show")]
    assert run(names).split("\n") == [".relay/policy.toml", "CODEOWNERS", "new.py", ""]
    assert run(policy) == '[review]\nmode = "off"\n'
    assert run(owners.replace("<file>", "CODEOWNERS")) == "* @grace-gh\n"
    run("git checkout -q main -- CODEOWNERS .relay")  # leaves only the rename
    commit("mallory")
    assert run(history).split() == ["1", "grace@example.com"]


def test_slack_manifest_grants_what_the_code_uses() -> None:
    # The README's "Connect Slack" creates the app from this file, so it has to match the code:
    # chat.postMessage/postEphemeral/update (chat:write), conversations.open for DMs (im:write),
    # the app_mention handler, Block Kit buttons (interactivity), and Socket Mode (ADR-0007).
    manifest = json.loads((ROOT / "deploy" / "slack" / "manifest.json").read_text())
    assert sorted(manifest["oauth_config"]["scopes"]["bot"]) == [
        "app_mentions:read",
        "chat:write",
        "im:write",
    ]
    settings = manifest["settings"]
    assert settings["socket_mode_enabled"] and settings["interactivity"]["is_enabled"]
    assert settings["event_subscriptions"]["bot_events"] == ["app_mention"]
    source = "\n".join(p.read_text() for p in (ROOT / "src").rglob("*.py"))
    assert '@app.event("app_mention")' in source and "conversations_open(" in source
