"""The Docker deployment files agree with the code (CI builds and runs the image itself)."""

from __future__ import annotations

import re
import shlex
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
import yaml

from trading.cli import COMMANDS, build_parser
from trading.config import BacktestConfig
from trading.live.alerts import WEBHOOK_ENV
from trading.live.alpaca import KEY_ENV, SECRET_ENV

ROOT = Path(__file__).resolve().parent.parent


def _trader_service() -> dict[str, Any]:
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    service: dict[str, Any] = compose["services"]["trader"]
    return service


def _host_path(container_path: str, volumes: list[str]) -> Path:
    """The repository file a bind mount puts at *container_path*."""
    for volume in volumes:
        source, target, *_ = volume.split(":")
        if source.startswith(".") and PurePosixPath(container_path).is_relative_to(target):
            return ROOT / source / PurePosixPath(container_path).relative_to(target)
    raise AssertionError(f"nothing in the repository is mounted at {container_path}")


def test_the_service_command_and_health_check_parse() -> None:
    service = _trader_service()
    command, (cmd, *check) = service["command"], service["healthcheck"]["test"]
    paper = build_parser("paper").parse_args(command[1:])
    assert command[0] == "paper"
    assert cmd == "CMD"
    assert check[0] == "trading"
    health = build_parser("health").parse_args(check[2:])
    assert check[1] == "health"
    assert health.config == paper.config  # it checks the heartbeat the trader writes


def test_the_service_runs_a_paper_config_in_the_repository() -> None:
    service = _trader_service()
    path = _host_path(service["command"][service["command"].index("--config") + 1],
                      service["volumes"])  # fmt: skip
    config = BacktestConfig.from_yaml(path)
    paper = config.paper
    assert paper.resume  # a restarted container carries on
    data = "data:/data"
    assert data in service["volumes"]
    for kept in (config.persistence.db_path, paper.kill_switch, paper.heartbeat_file):
        assert kept is not None
        assert PurePosixPath(kept).is_relative_to("/data")  # in the volume, not the container
    assert paper.heartbeat_max_age is not None


def test_secrets_come_from_an_env_file_that_names_every_one() -> None:
    service = _trader_service()
    assert service["env_file"] == ".env"
    example = (ROOT / ".env.example").read_text().splitlines()
    names = [line.split("=")[0] for line in example if line and not line.startswith("#")]
    assert sorted(names) == sorted([KEY_ENV, SECRET_ENV, WEBHOOK_ENV])
    assert all(line.endswith("=") for line in example if "=" in line)  # no values in git
    assert not any(name in str(service.get("environment", {})) for name in names)


def test_the_image_leaves_secrets_out_and_runs_unprivileged() -> None:
    ignored = (ROOT / ".dockerignore").read_text().splitlines()
    assert ".env" in ignored
    dockerfile = (ROOT / "Dockerfile").read_text()
    users = [line.split()[1] for line in dockerfile.splitlines() if line.startswith("USER ")]
    assert users
    assert users[-1] not in ("root", "0")
    assert all(name not in dockerfile for name in (KEY_ENV, SECRET_ENV, WEBHOOK_ENV))
    assert 'ENTRYPOINT ["trading"]' in dockerfile


# --------------------------------------------------------------------------- documented commands

_SHELL_OPERATORS = set("();<>|&$")


def _documented_commands(path: Path) -> list[list[str]]:
    """The arguments of every ``trading`` command in *path*'s code blocks.

    That is ``trading ...``, ``docker compose exec trader trading ...`` and
    ``docker compose run trader ...`` (the image's entrypoint is ``trading``).
    """
    found: list[list[str]] = []
    for block in re.findall(r"```[a-z]*\n(.*?)```", path.read_text(), re.DOTALL):
        for line in block.replace("\\\n", " ").splitlines():
            lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            segment: list[str] = []
            for word in [*lexer, ";"]:
                if set(word) <= _SHELL_OPERATORS:  # &&, |, >, $( ... ) and so on
                    args = _trading_args(segment)
                    if args is not None:
                        found.append(args)
                    segment = []
                else:
                    segment.append(word)
    return found


def _trading_args(words: list[str]) -> list[str] | None:
    if words[:1] == ["trading"]:
        return words[1:]
    if words[:2] != ["docker", "compose"] or "trader" not in words:
        return None
    at = words.index("trader")
    options, rest = words[2:at], words[at + 1 :]
    if options[:1] == ["exec"] and rest[:1] == ["trading"]:
        return rest[1:]
    if options[:1] == ["run"] and "--entrypoint" not in options:
        return rest
    return None


@pytest.mark.parametrize("doc", ["docs/deployment.md", "README.md"])
def test_documented_commands_are_valid(doc: str) -> None:
    commands = _documented_commands(ROOT / doc)
    assert len(commands) >= 5
    for args in commands:
        named = bool(args) and args[0] in COMMANDS  # else the default command, run
        try:
            build_parser(args[0] if named else "run").parse_args(args[1:] if named else args)
        except SystemExit:
            pytest.fail(f"{doc}: invalid command: trading {shlex.join(args)}")
