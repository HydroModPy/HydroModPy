"""Publishing a run makes a folder that stands alone, and delivering it records each file.

The project of the test holds two input files inside it and one outside, with three
licences: one that allows redistribution, one undetermined, one private. The run names them
in its `provenance.json`, and its unsealed `notes.json` names the host, the user and a
secret. Publishing copies the run under `runs/`, the redistributable input under `inputs/`,
writes the RO-Crate, the citation and the README, and leaves nothing of the machine behind.
"""

from __future__ import annotations

import ftplib
import getpass
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from hydromodpy.call import Call
from hydromodpy.errors import DataError, StoreError, UsageError
from hydromodpy.io import atomic_write_text, sha256_file
from hydromodpy.pipeline.replay import replay
from hydromodpy.pipeline.run import run
from hydromodpy.platform import host_name
from hydromodpy.runs import folder, identity
from hydromodpy.runs.deliver import PUBLISHED, deliver
from hydromodpy.runs.label import label
from hydromodpy.runs.privacy import clean, privacy
from hydromodpy.runs.publish import CRATE, INPUTS, RUNS, publish, verify
from hydromodpy.runs.run import Run, open
from hydromodpy.runs.zarr_store import FolderStore
from tests.small_project import small


def make_project(scratch: Path, name: str = "demo", readme: str | None = None) -> tuple[Run, Path]:
    """A project whose sealed run names three inputs, one of them outside the project."""
    root = scratch / "project"
    (root / "data").mkdir(parents=True)
    dem = root / "data" / "dem.tif"
    dem.write_bytes(b"DEM bytes of the test")
    recharge = root / "data" / "recharge.csv"
    recharge.write_text("date,value\n2002-01-01,1.0\n", encoding="utf-8")
    outside = (scratch / "elsewhere" / "k_map.tif").resolve()
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"K map bytes of the test")
    run_folder = folder.open_run(root, name)
    path = run_folder.path
    config = (
        '[run]\nname = "demo"\nstart = 2002-01-01\nend = 2002-12-31\nstep = "1 month"\n\n'
        "[study]\n"
        'title = "A published test study"\n'
        'objective = "Show that a run can leave the machine."\n'
        'creators = ["Doe, Jane", "Roe, John"]\n'
        'license = "CC-BY-4.0"\n'
        'doi = "10.5281/zenodo.0000000"\n'
        'contact = "jane.doe@example.org"\n\n'
        "[data]\n"
        'dem = "data/dem.tif"\n'
        'recharge = { path = "data/recharge.csv" }\n'
        "[data.maps]\n"
        f'k_map = "{outside.as_posix()}"\n'
    )
    atomic_write_text(path / "config.toml", config)
    store = FolderStore(path, run_folder.run_id, n_cells=4, n_layers=1, precision="exact")
    store.write_field("cell_area", np.full(4, 100.0))
    store.write_field("ground_altitude", np.full(4, 60.0))
    store.write_table(
        "stations",
        pd.DataFrame(
            {
                "station_id": ["NANCON"],
                "kind": ["gauge"],
                "name": ["Nancon outlet"],
                "x": [5.0],
                "y": [45.0],
                "layer": [0],
                "face": [0],
            }
        ),
    )
    if readme is not None:
        atomic_write_text(path / "README.md", readme)
    atomic_write_text(
        path / "notes.json",
        json.dumps({"note": f"ran on {host_name()} by {getpass.getuser()}, api_key = 's3cr3t'"}),
    )
    rows = identity.input_rows([dem, recharge, outside], root)
    by_path = {row["path"]: row for row in rows}
    by_path["data/dem.tif"] |= {"source": "dem_bdalti", "license": "etalab-2.0"}
    by_path["data/recharge.csv"] |= {"source": "file"}
    by_path[outside.as_posix()] |= {"source": "file", "license": "LicenseRef-proprietary"}
    identity.write_provenance(
        path,
        {
            "origin": "project",
            "replayable": {"ok": True, "why": None},
            "inputs": rows,
            "chain": None,
        },
    )
    folder.seal(run_folder)
    return open(path), root


def test_publish_makes_a_standalone_folder(scratch):
    run, root = make_project(scratch)
    target = scratch / "published"
    assert publish(run, target) == target
    copy = target / RUNS / "demo"
    assert (copy / "manifest.json").is_file()
    assert folder.seal_problems(copy) == []
    dem = target / INPUTS / "data" / "dem.tif"
    assert dem.is_file() and sha256_file(dem) == sha256_file(root / "data" / "dem.tif")
    assert not (target / INPUTS / "data" / "recharge.csv").exists()
    assert not (target / INPUTS / "k_map.tif").exists()
    config = (copy / "config.toml").read_text(encoding="utf-8")
    assert 'dem = "inputs/data/dem.tif"' in config
    assert str(scratch) not in config
    rows = identity.provenance_of(copy)["inputs"]
    paths = {row["path"] for row in rows}
    assert "inputs/data/dem.tif" in paths
    assert all(p is None or not p.startswith("/") for p in paths)
    assert len([row for row in rows if row["path"] is None]) == 2
    assert all(row["get"] for row in rows if row["path"] is None)
    assert verify(target) == []


def test_the_crate_citation_and_readme_describe_the_run(scratch):
    run, _ = make_project(scratch)
    target = scratch / "published"
    publish(run, target)
    crate = json.loads((target / CRATE).read_text(encoding="utf-8"))
    graph = {entity["@id"]: entity for entity in crate["@graph"]}
    assert crate["@context"] == "https://w3id.org/ro/crate/1.1/context"
    assert graph["ro-crate-metadata.json"]["conformsTo"] == {"@id": "https://w3id.org/ro/crate/1.1"}
    study = graph["./"]
    assert study["license"] == "CC-BY-4.0"
    assert study["identifier"] == "10.5281/zenodo.0000000"
    assert study["author"] == [{"@id": "#author-0"}, {"@id": "#author-1"}]
    assert graph["#author-0"]["familyName"] == "Doe"
    assert graph["#author-0"]["givenName"] == "Jane"
    software = graph["#software-hydromodpy"]
    assert software["@type"] == "SoftwareApplication" and software["softwareVersion"]
    stamped = label(run)
    run_entity = graph["runs/demo/"]
    assert run_entity["hydromodpy:label"] == stamped.name
    assert run_entity["hydromodpy:labelReason"] == stamped.reason
    files = {entity["@id"]: entity for entity in crate["@graph"] if entity.get("@type") == "File"}
    assert files["runs/demo/config.toml"]["encodingFormat"] == "application/toml"
    assert (
        files["runs/demo/tables/stations.parquet"]["encodingFormat"]
        == "application/vnd.apache.parquet"
    )
    assert "runs/demo/fields.zarr/cell_area" in files
    assert files["inputs/data/dem.tif"]["sha256"] == sha256_file(
        target / INPUTS / "data" / "dem.tif"
    )
    withheld = study["hydromodpy:withheldInputs"]
    assert {item["name"] for item in withheld} == {"recharge.csv", "k_map.tif"}
    citation = (target / "CITATION.cff").read_text(encoding="utf-8")
    assert "cff-version: 1.2.0" in citation
    assert "Doe" in citation and "CC-BY-4.0" in citation and "10.5281/zenodo.0000000" in citation
    readme = (target / "README.md").read_text(encoding="utf-8")
    assert stamped.name in readme and stamped.reason in readme
    assert "k_map.tif" in readme and "recharge.csv" in readme


def test_no_path_host_user_or_secret_leaves_in_any_text_file(scratch):
    run, root = make_project(scratch)
    assert privacy(run.path)  # the source run still says where it ran
    target = scratch / "published"
    publish(run, target)
    host, user = host_name(), getpass.getuser()
    for path in sorted(target.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in {
            ".json",
            ".jsonl",
            ".toml",
            ".md",
            ".txt",
            ".cff",
            ".csv",
            ".log",
            ".html",
            ".yaml",
            ".yml",
            ".tsv",
        }:
            continue
        text = path.read_text(encoding="utf-8")
        rel = path.relative_to(target).as_posix()
        # a host name shorter than four characters cannot be searched for in a text
        if len(host) >= 4:
            assert host not in text, rel
        assert f"/home/{user}/" not in text, rel
        assert str(root) not in text and str(scratch) not in text, rel
        assert "s3cr3t" not in text, rel
        mails = re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", text)
        assert all(mail == "jane.doe@example.org" for mail in mails), rel
    outcome = json.loads((target / RUNS / "demo" / "outcome.json").read_text(encoding="utf-8"))
    assert "host" not in outcome["heartbeat"] and "pid" not in outcome["heartbeat"]
    notes = json.loads((target / RUNS / "demo" / "notes.json").read_text(encoding="utf-8"))
    assert "s3cr3t" not in json.dumps(notes)
    # the only thing the scan still finds is the contact the study declares on purpose
    found = privacy(target)
    assert [f for f in found if "e-mail" not in f] == []
    assert all("jane.doe@example.org" in f for f in found if "e-mail" in f)


def test_verify_finds_a_file_that_changed(scratch):
    run, _ = make_project(scratch)
    target = scratch / "published"
    publish(run, target)
    assert verify(target) == []
    dem = target / INPUTS / "data" / "dem.tif"
    dem.write_bytes(b"tampered")
    problems = verify(target)
    assert any("dem.tif" in p for p in problems)
    (target / RUNS / "demo" / "config.toml").write_text("# gone\n", encoding="utf-8")
    assert any("config.toml" in p for p in verify(target))


def test_publish_packs_an_archive_and_the_copy_still_verifies(scratch):
    run, _ = make_project(scratch)
    archive = publish(run, scratch / "zenodo" / "nancon", archive="zip")
    assert archive == scratch / "zenodo" / "nancon.zip" and archive.is_file()
    with zipfile.ZipFile(archive) as zipped:
        names = zipped.namelist()
    assert "nancon/README.md" in names
    assert "nancon/runs/demo/manifest.json" in names
    assert "nancon/ro-crate-metadata.json" in names
    extracted = scratch / "extracted"
    with zipfile.ZipFile(archive) as zipped:
        zipped.extractall(extracted)
    assert verify(extracted / "nancon") == []
    tar = publish(run, scratch / "zenodo" / "nancon_tar", archive="tar")
    assert tar.suffix == ".tar" and tar.is_file()


def test_publish_several_runs_in_one_folder(scratch):
    run, root = make_project(scratch, "demo")
    second = folder.open_run(root, "other")
    atomic_write_text(second.path / "config.toml", '[run]\nname = "other"\n')
    identity.write_provenance(second.path, {"origin": "project", "inputs": [], "chain": None})
    folder.seal(second)
    target = scratch / "published"
    publish([run, open(second.path)], target)
    assert (target / RUNS / "demo" / "manifest.json").is_file()
    assert (target / RUNS / "other" / "manifest.json").is_file()
    crate = json.loads((target / CRATE).read_text(encoding="utf-8"))
    ids = {entity["@id"] for entity in crate["@graph"]}
    assert {"runs/demo/", "runs/other/"} <= ids
    assert verify(target) == []


def test_clean_rewrites_only_the_unsealed_documents(scratch):
    run, _ = make_project(scratch)
    config_before = (run.path / "config.toml").read_text(encoding="utf-8")
    rewritten = clean(run.path)
    assert "notes.json" in rewritten
    assert (run.path / "config.toml").read_text(encoding="utf-8") == config_before
    assert folder.seal_problems(run.path) == []
    # the sealed config keeps what it says (the contact, the outside path); the unsealed do not
    found = privacy(run.path)
    assert not any("notes.json" in f for f in found)
    assert not any("host" in f or "secret" in f for f in found)


class FakeFTPServer:
    """A minimal FTP server in this process, enough for `ftplib` to push and rename a file."""

    def __init__(self, root: Path):
        self.root = root
        self.received: dict[str, bytes] = {}
        self.control = socket.socket()
        self.control.bind(("127.0.0.1", 0))
        self.control.listen(1)
        self.port = self.control.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while True:
            conn, _ = self.control.accept()
            self._session(conn)

    def _session(self, conn: socket.socket) -> None:
        conn.sendall(b"220 fake ftp ready\r\n")
        data: socket.socket | None = None
        pending = ""
        buffer = b""
        cwd = "home/uploader"  # the login folder is not the root
        (self.root / cwd).mkdir(parents=True, exist_ok=True)

        def place(argument: str) -> str:
            if argument.startswith("/") or not cwd:
                return argument.lstrip("/")
            return f"{cwd}/{argument}"

        while True:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buffer += chunk
            while b"\r\n" in buffer:
                line, buffer = buffer.split(b"\r\n", 1)
                command, _, argument = line.decode().partition(" ")
                command = command.upper()
                if command == "USER":
                    conn.sendall(b"331 password please\r\n")
                elif command == "PASS":
                    conn.sendall(b"230 logged in\r\n")
                elif command in ("SYST", "TYPE"):
                    conn.sendall(
                        b"215 UNIX Type: L8\r\n" if command == "SYST" else b"200 type set\r\n"
                    )
                elif command == "PWD":
                    conn.sendall(b'257 "/" is the cwd\r\n')
                elif command == "CWD":
                    cwd = place(argument).rstrip("/")
                    conn.sendall(b"250 ok\r\n")
                elif command == "MKD":
                    (self.root / place(argument)).mkdir(exist_ok=True)
                    conn.sendall(b"257 made\r\n")
                elif command == "PASV":
                    data = socket.socket()
                    data.bind(("127.0.0.1", 0))
                    data.listen(1)
                    port = data.getsockname()[1]
                    conn.sendall(
                        f"227 Entering Passive Mode (127,0,0,1,{port // 256},{port % 256})\r\n".encode()
                    )
                elif command == "STOR":
                    argument = place(argument)
                    if not (self.root / argument).parent.is_dir():
                        conn.sendall(b"550 no such folder\r\n")
                        continue
                    conn.sendall(b"150 opening data connection\r\n")
                    transfer, _ = data.accept()
                    payload = b""
                    while True:
                        part = transfer.recv(65536)
                        if not part:
                            break
                        payload += part
                    transfer.close()
                    data.close()
                    data = None
                    (self.root / argument).write_bytes(payload)
                    self.received[argument] = payload
                    conn.sendall(b"226 stored\r\n")
                elif command == "SIZE":
                    path = self.root / place(argument)
                    size = path.stat().st_size if path.is_file() else 0
                    conn.sendall(f"213 {size}\r\n".encode())
                elif command == "RNFR":
                    pending = place(argument)
                    conn.sendall(b"350 ready for RNTO\r\n")
                elif command == "RNTO":
                    argument = place(argument)
                    os.replace(self.root / pending, self.root / argument)
                    self.received[argument] = self.received.pop(pending, b"")
                    conn.sendall(b"250 renamed\r\n")
                elif command == "QUIT":
                    conn.sendall(b"221 bye\r\n")
                    conn.close()
                    return
                else:
                    conn.sendall(b"502 not implemented\r\n")
        conn.close()


def credentials_file(scratch: Path, port: int) -> Path:
    """A private credentials file outside the project, one `[[host]]` block for the test server."""
    path = scratch / "credentials.toml"
    path.write_text(
        f'[[host]]\nprefix = "ftp://127.0.0.1:{port}/depot/"\nuser = "uploader"\npassword = "pw"\n',
        encoding="utf-8",
    )
    path.chmod(0o600)
    return path


def test_deliver_pushes_a_file_over_ftp_and_records_it(scratch):
    run, _ = make_project(scratch)
    target = scratch / "published"
    publish(run, target)
    copy = target / RUNS / "demo"
    server = FakeFTPServer(scratch / "ftp_root")
    url = f"ftp://127.0.0.1:{server.port}/depot/"
    credentials = credentials_file(scratch, server.port)
    call = Call.local(scratch / "project")
    sent = deliver([copy], url, credentials, call=call)
    assert sent and all(address.startswith(url) for address in sent)
    pushed = server.received.get("depot/manifest.json")
    assert pushed == (copy / "manifest.json").read_bytes()
    assert server.received["depot/config.toml"] == (copy / "config.toml").read_bytes()
    assert not any(name.endswith(".part") for name in server.received)
    lines = [
        json.loads(line) for line in (copy / PUBLISHED).read_text(encoding="utf-8").splitlines()
    ]
    assert lines and all(
        line["kind"] == "delivery" and line["state"] == "delivered" for line in lines
    )
    assert {line["file"] for line in lines} >= {"manifest.json", "config.toml"}
    assert all(line["to"] == url and line["attempts"] == 1 for line in lines)


def test_deliver_to_a_local_folder_needs_no_credentials(scratch):
    run, _ = make_project(scratch)
    target = scratch / "published"
    publish(run, target)
    depot = scratch / "depot"
    sent = deliver([target / "README.md", target / CRATE], depot, None)
    assert sent == [str(depot / "README.md"), str(depot / CRATE)]
    assert (depot / "README.md").read_bytes() == (target / "README.md").read_bytes()
    assert (depot / CRATE).stat().st_size == (target / CRATE).stat().st_size
    assert (target / PUBLISHED).is_file()


def test_an_sftp_delivery_without_paramiko_says_what_to_install(scratch, monkeypatch):
    monkeypatch.setitem(sys.modules, "paramiko", None)
    (scratch / "map.tif").write_bytes(b"map")
    credentials = credentials_file(scratch, 21)
    credentials.write_text('[[host]]\nprefix = "sftp://127.0.0.1/"\nuser = "u"\npassword = "p"\n')
    with pytest.raises(UsageError, match="install the sftp extra"):
        deliver([scratch / "map.tif"], "sftp://127.0.0.1/depot", credentials)


def test_the_whole_chain_on_a_real_small_run(scratch):
    """A real run: play it, publish it, verify it is whole, replay it in its new folder."""
    done = run(small(scratch / "project"))
    target = scratch / "published"
    assert publish(done, target) == target
    assert verify(target) == []
    again, gaps = replay(open(target / RUNS / "small"), Call.local(target))
    np.testing.assert_array_equal(again.dataset()["head"].values, done.dataset()["head"].values)
    assert max(gaps.values()) == 0.0


def test_ftps_without_a_port_is_explicit_tls_on_port_21(scratch, monkeypatch):
    asked: list[int] = []

    def connect(client, host, port, timeout):
        asked.append(port)
        raise OSError("no server here")

    monkeypatch.setattr(ftplib.FTP_TLS, "connect", connect)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    file = scratch / "head.csv"
    file.write_text("1")
    credentials = scratch / "credentials.toml"
    credentials.write_text('[[host]]\nprefix = "ftps://127.0.0.1/"\nuser = "u"\npassword = "p"\n')
    credentials.chmod(0o600)
    with pytest.raises(DataError, match="HMPY.E205"):
        deliver(file, "ftps://127.0.0.1/depot/", credentials)
    assert asked == [21, 21, 21]


@pytest.mark.parametrize("live", [False, True])
def test_privacy_clean_of_a_run_that_never_completed(scratch, live):
    started = folder.open_run(scratch, "cut")  # its outcome says running, by this process
    if not live:
        outcome = folder.outcome_of(started.path)
        gone = subprocess.Popen(["true"])
        gone.wait()
        outcome["heartbeat"]["pid"] = gone.pid
        (started.path / "outcome.json").write_text(json.dumps(outcome))
        clean(started.path)
        assert folder.status_of(started.path) == "dead"
        assert "heartbeat" in folder.outcome_of(started.path)
    else:
        with pytest.raises(StoreError, match="HMPY.E804"):
            clean(started.path)
        assert folder.status_of(started.path) == "running"
