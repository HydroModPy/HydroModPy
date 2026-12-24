"""A delivery that fails stops nothing else: the other exports and the figures are written, then
the run says which delivery failed."""

from __future__ import annotations

import json

import pytest

from hydromodpy.api import verbs
from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, DataError, NotFoundError, UsageError
from hydromodpy.pipeline.run import run
from hydromodpy.runs import deliver as delivery
from hydromodpy.runs.deliver import check_destination, deliver, delivered
from tests.ftp_server import FakeFTPServer, credentials_file
from tests.small_project import TEXT, small, small_file

EXPORTS = """
[[export]]
variable = "head"
time = "last"
file = "head.tif"
deliver_to = ["blocked"]

[[export]]
variable = "discharge"
deliver_to = ["~/outbox"]

[figures.draw]
series = { variable = "discharge" }
"""


def test_a_failed_delivery_is_reported_after_the_rest_is_written(scratch, monkeypatch):
    home = scratch / "home"
    monkeypatch.setenv("HOME", str(home))
    project = scratch / "project"
    small_file(project, TEXT + EXPORTS)
    (project / "blocked" / "head.tif").mkdir(parents=True)  # no file can take this name

    with pytest.raises(DataError, match="HMPY.E205.*head.tif"):
        run(small(project))

    done = project / "runs" / "small"
    assert (done / "manifest.json").is_file()
    assert list((done / "exports").glob("*discharge*"))
    assert list((done / "figures").glob("*.png"))
    assert list((home / "outbox").iterdir()), "a ~ in deliver_to is the home folder"
    assert not (project / "~").exists()


def test_deliver_to_a_folder_gives_the_address(scratch):
    file = scratch / "a.csv"
    file.write_text("1")
    assert deliver(file, scratch / "out") == [str(scratch / "out" / "a.csv")]


# -- before the solve ---------------------------------------------------------------------------


@pytest.fixture
def server(scratch, monkeypatch):
    """An FTP server with one folder, whose password is where HydroModPy looks for it."""
    monkeypatch.setenv("HOME", str(scratch / "home"))
    monkeypatch.setattr(delivery.time, "sleep", lambda seconds: None)
    started = FakeFTPServer(scratch / "ftp_root")
    (scratch / "ftp_root" / "depot").mkdir(parents=True)
    kept = scratch / "home" / ".config" / "hydromodpy"
    kept.mkdir(parents=True)
    credentials_file(kept, started.port)
    started.url = f"ftp://127.0.0.1:{started.port}/depot"
    return started


@pytest.mark.parametrize(
    ("target", "error", "said"),
    [
        ("{url}/results", DataError, "E205.*does not take it.*no such folder"),
        ("ftp://127.0.0.1:1/depot", ConfigError, r"E108.*no \[\[host\]\] block"),
        ("/proc/nowhere", ConfigError, "E108.*cannot be written"),
        ("/etc/hostname/results", ConfigError, "E108.*cannot be written"),
    ],
    ids=["folder", "credentials", "read_only", "under_a_file"],
)
def test_a_wrong_destination_is_refused_before_anything_runs(scratch, server, target, error, said):
    target = target.format(url=server.url)
    request = f'export=[{{variable="head", deliver_to=["{target}"]}}]'
    project = small(scratch / "p", request)
    with pytest.raises(error, match=said):
        run(project)
    assert not (scratch / "p" / "runs").exists()
    with pytest.raises(error, match=said):
        verbs.check(str(scratch / "p"), set=[request])


def test_a_host_the_call_does_not_name_is_refused(scratch, server):
    with pytest.raises(ConfigError, match="E107.*not allowed"):
        check_destination(server.url, call=Call.bounded(scratch, hosts=()))


def test_the_check_writes_nothing(scratch, server):
    check_destination(server.url)
    check_destination(scratch / "not" / "yet")
    assert server.received == {} and not (scratch / "not").exists()


# -- a second delivery ----------------------------------------------------------------------------


def test_what_did_not_arrive_is_sent_again(scratch, server):
    text = TEXT + "".join(
        f'\n[[export]]\nvariable = "{name}"\nfile = "{name}.csv"\ndeliver_to = ["{server.url}"]\n'
        for name in ("discharge", "budgets")
    )
    small_file(scratch / "p", text)
    server.refused = ["budgets"]
    with pytest.raises(DataError, match="E205.*budgets.csv"):
        run(small(scratch / "p"))
    done = scratch / "p" / "runs" / "small"
    states = [json.loads(line)["state"] for line in (done / "published.jsonl").open()]
    assert states == ["delivered", "failed"]

    with pytest.raises(DataError, match="1 of 2 files are not delivered. exports/budgets.csv"):
        verbs.export(str(done), deliver=True)
    server.refused = []
    assert verbs.export(str(done), deliver=True)["state"].tolist() == ["already there", "sent"]
    assert set(server.received) == {"depot/discharge.csv", "depot/budgets.csv"}
    assert verbs.export(str(done), deliver=True)["state"].tolist() == ["already there"] * 2

    (done / "exports" / "budgets.csv").write_text("changed since")
    assert verbs.export(str(done), deliver=True)["state"].tolist() == ["already there", "sent"]
    assert server.received["depot/budgets.csv"] == b"changed since"
    assert len(delivered(done)) == 2


def test_two_files_of_one_name_are_not_both_delivered(scratch, server):
    done = run(small(scratch / "p"))
    for folder in ("a", "b"):
        done.export("discharge", folder=folder, file="q.csv", deliver_to=[server.url])
    with pytest.raises(DataError, match="exports/b/q.csv has the same name there"):
        verbs.export(str(done.path), deliver=True)


def test_a_file_address_is_read_whatever_its_case(scratch):
    (scratch / "a.csv").write_text("a")
    deliver(scratch / "a.csv", f"FILE://{scratch}/out")
    assert (scratch / "out" / "a.csv").read_text() == "a"


def test_a_campaign_asks_the_server_once(scratch, server, monkeypatch):
    asked = []
    enter = delivery.SCHEMES["ftp"].enter
    door = delivery.SCHEMES["ftp"]._replace(enter=lambda *a: asked.append(a) or enter(*a))
    monkeypatch.setitem(delivery.SCHEMES, "ftp", door)
    (scratch / "p").mkdir()
    (scratch / "p" / "sites.csv").write_text("site,model.K\na,1e-4 m/s\nb,2e-4 m/s\n")
    small_file(
        scratch / "p", TEXT + f'\n[[export]]\nvariable = "budgets"\ndeliver_to = ["{server.url}"]\n'
    )
    verbs.campaign(str(scratch / "p"), set=['sites.table="sites.csv"'])
    assert len(asked) == 1


def test_the_files_after_a_failure_have_their_line(scratch, server):
    files = [scratch / f"{name}.csv" for name in "abc"]
    for file in files:
        file.write_text(file.stem)
    server.refused = ["b.csv"]
    with pytest.raises(DataError, match="b.csv"):
        deliver(files, server.url)
    lines = [json.loads(line) for line in (scratch / "published.jsonl").open()]
    assert [(one["file"], one["state"], one["attempts"]) for one in lines] == [
        ("a.csv", "delivered", 1),
        ("b.csv", "failed", 3),
        ("c.csv", "failed", 0),
    ]


def test_deliver_takes_no_other_option_and_needs_a_destination(scratch):
    done = run(small(scratch))
    with pytest.raises(UsageError, match="alone"):
        verbs.export(str(done.path), ["head"], deliver=True)
    done.export("head", time="last")
    with pytest.raises(NotFoundError, match="names a destination"):
        verbs.export(str(done.path), deliver=True)
