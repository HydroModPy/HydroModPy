"""The four environment options on the commands that compute, and what they build.

``--credentials``, ``--allow-host``, ``--allow-root`` and ``--max-download-bytes`` are
registered by ``run``, ``replay``, ``calibrate``, ``spinup``, ``export``
and ``campaign array`` alone. The command builds one
:class:`~hydromodpy.project.environment.Environment` from them and hands it
to the verb it wraps; the launcher serializes the same Environment onto the
command line of a case, the worker of the case being ``hmp run`` again.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from hydromodpy.cli.environment import environment_flags_of, environment_from_args
from hydromodpy.core.runtime.bounds import Bounds
from hydromodpy.project.environment import Environment
from tests.unit.cli._hmp import run_hmp
from tests.unit.cli._tree import leaves

ENVIRONMENT_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("run",),
    ("replay",),
    ("calibrate",),
    ("spinup",),
    ("export",),
    ("campaign", "array"),
)


def _arguments(**values: object) -> SimpleNamespace:
    space = SimpleNamespace(credentials=None, allow_host=[], allow_root=[], max_download_bytes=None)
    for key, value in values.items():
        setattr(space, key, value)
    return space


@pytest.mark.parametrize("words", ENVIRONMENT_COMMANDS)
def test_the_commands_that_compute_carry_the_four_options(words: tuple[str, ...]) -> None:
    parser = dict(leaves()).get(words)
    assert parser is not None, f"{words} is not a command of the tree"
    names = {action.dest for action in parser._actions}
    assert {"credentials", "allow_host", "allow_root", "max_download_bytes"} <= names


def test_no_other_command_carries_the_options() -> None:
    computing = set(ENVIRONMENT_COMMANDS)
    for words, parser in leaves():
        names = {action.dest for action in parser._actions}
        has = {"credentials", "allow_host", "allow_root", "max_download_bytes"} <= names
        if words in computing:
            assert has, f"{words} does not register the environment options"
        else:
            assert not has, f"{words} registers options the lot did not announce"


def test_a_named_credentials_file_and_a_ceiling_read_through() -> None:
    environment = environment_from_args(
        _arguments(credentials="/srv/keys/fuel.toml", max_download_bytes=1024)
    )

    assert str(environment.credentials) == "/srv/keys/fuel.toml"
    assert environment.bounds.max_download_bytes == 1024


@pytest.mark.parametrize(
    ("hosts", "stored"),
    [
        (["Data.GEOPF.fr:443"], {"data.geopf.fr"}),
        (["a.org", "b.org", "a.org"], {"a.org", "b.org"}),
        ([], None),
    ],
)
def test_allow_host_repeats_and_the_port_is_dropped(
    hosts: list[str], stored: set[str] | None
) -> None:
    environment = environment_from_args(_arguments(allow_host=hosts))

    assert environment.bounds.allowed_hosts == (None if stored is None else frozenset(stored))


def test_allow_root_repeats_and_each_folder_is_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    environment = environment_from_args(
        _arguments(allow_root=[Path("projects"), tmp_path / "data" / ".." / "data"])
    )

    assert environment.bounds.allowed_roots == (tmp_path / "projects", tmp_path / "data")
    assert environment_from_args(_arguments()).bounds.allowed_roots is None


def test_a_project_outside_the_named_root_is_refused_before_any_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "project.toml").write_text("[simulation]\nname = 'x'\n", encoding="utf-8")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    code = run_hmp(
        monkeypatch,
        "run",
        str(project / "project.toml"),
        "--allow-root",
        str(elsewhere),
    )

    said = capsys.readouterr().err
    assert code == 14, said
    assert "HMPY.E107" in said
    assert "outside the roots this call allows" in said and str(elsewhere) in said
    assert "--allow-root" in said
    assert not (project / "runs").exists()


@pytest.mark.parametrize("ceiling", [0, -1])
def test_a_ceiling_of_zero_or_less_refuses_in_code_2(
    ceiling: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = run_hmp(monkeypatch, "run", "no-such-file.toml", "--max-download-bytes", str(ceiling))

    assert code == 2


def test_a_negative_ceiling_refuses_the_command_outside_a_parser() -> None:
    with pytest.raises(SystemExit) as raised:
        environment_from_args(_arguments(max_download_bytes=-5))

    assert raised.value.code == 2


def test_the_flags_of_the_named_options() -> None:
    flags = environment_flags_of(
        _arguments(
            credentials="/srv/keys/fuel.toml",
            allow_host=["a.org"],
            allow_root=[Path("/srv/hmp")],
            max_download_bytes=2048,
        )
    )

    assert flags == (
        "--credentials",
        "/srv/keys/fuel.toml",
        "--allow-host",
        "a.org",
        "--allow-root",
        "/srv/hmp",
        "--max-download-bytes",
        "2048",
    )


def test_the_flags_rebuild_the_named_environment() -> None:
    flags = environment_flags_of(
        _arguments(
            credentials="/srv/keys/fuel.toml",
            allow_host=["a.org"],
            allow_root=[Path("/srv/hmp")],
            max_download_bytes=2048,
        )
    )
    namespace = _arguments()
    for position in range(0, len(flags), 2):
        option, value = flags[position], flags[position + 1]
        if option == "--credentials":
            namespace.credentials = value
        elif option == "--allow-host":
            namespace.allow_host = [*namespace.allow_host, value]
        elif option == "--allow-root":
            namespace.allow_root = [*namespace.allow_root, Path(value)]
        else:
            namespace.max_download_bytes = int(value)

    environment = environment_from_args(namespace)

    assert str(environment.credentials) == "/srv/keys/fuel.toml"
    assert environment.bounds.allowed_hosts == frozenset({"a.org"})
    assert environment.bounds.allowed_roots == (Path("/srv/hmp"),)
    assert environment.bounds.max_download_bytes == 2048


def test_an_environment_with_roots_hands_them_to_its_cases(tmp_path: Path) -> None:
    environment = Environment(
        credentials=None,
        bounds=Bounds(allowed_hosts=frozenset({"a.org"}), allowed_roots=(tmp_path,)),
    )

    assert environment.flags() == ("--allow-host", "a.org", "--allow-root", str(tmp_path))
