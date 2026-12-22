"""Refusals of the publish step, one input per row, with its error class, code and sentence."""

from __future__ import annotations

import hashlib
import json
import os
import socket
from pathlib import Path

import pytest

from hydromodpy.call import Call
from hydromodpy.errors import ConfigError, DataError, NotFoundError, StoreError, UsageError
from hydromodpy.io import atomic_write_text
from hydromodpy.pipeline.replay import check_inputs
from hydromodpy.platform import host_name
from hydromodpy.runs import folder, identity
from hydromodpy.runs.deliver import HostBlock, check_host_key, credential_for, deliver
from hydromodpy.runs.privacy import clean, privacy
from hydromodpy.runs.publish import publish, verify
from hydromodpy.runs.run import open
from tests.scenarios.test_publish import FakeFTPServer, credentials_file, make_project


def broken_seal(scratch: Path):
    """A sealed run whose config.toml changed after the seal."""
    run, _ = make_project(scratch)
    with (run.path / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write("# touched after the seal\n")
    return run


def failed_run(scratch: Path):
    """A run that failed: an outcome, no manifest."""
    root = scratch / "project"
    root.mkdir(parents=True, exist_ok=True)
    run_folder = folder.open_run(root, "demo")
    atomic_write_text(run_folder.path / "config.toml", '[run]\nname = "demo"\n')
    identity.write_provenance(run_folder.path, {"origin": "project", "inputs": [], "chain": None})
    folder.fail(run_folder, RuntimeError("the solver did not converge"))
    return open(run_folder.path)


def running_run(scratch: Path):
    """A run whose outcome still says running."""
    root = scratch / "project"
    root.mkdir(parents=True, exist_ok=True)
    run_folder = folder.open_run(root, "demo")
    atomic_write_text(run_folder.path / "config.toml", '[run]\nname = "demo"\n')
    return open(run_folder.path)


def test_a_run_with_a_broken_seal_is_refused_with_the_list(scratch):
    run = broken_seal(scratch)
    with pytest.raises(StoreError) as caught:
        publish(run, scratch / "out")
    assert caught.value.code == "E800"
    assert "broken seal" in str(caught.value) and "config.toml" in str(caught.value)
    assert not (scratch / "out").exists()


def test_a_failed_run_is_refused_unless_forced(scratch):
    run = failed_run(scratch)
    with pytest.raises(StoreError) as caught:
        publish(run, scratch / "out")
    assert caught.value.code == "E800" and "failed" in str(caught.value)
    target = publish(run, scratch / "out", force=True)
    crate = json.loads((target / "ro-crate-metadata.json").read_text(encoding="utf-8"))
    entity = next(e for e in crate["@graph"] if e["@id"] == "runs/demo/")
    assert entity["hydromodpy:status"] == "failed"


def test_a_running_run_is_refused_even_forced(scratch):
    run = running_run(scratch)
    with pytest.raises(StoreError) as caught:
        publish(run, scratch / "out", force=True)
    assert caught.value.code == "E800" and "running" in str(caught.value)


def test_a_path_that_is_no_run_is_refused(scratch):
    with pytest.raises(NotFoundError) as caught:
        publish(scratch / "nowhere", scratch / "out")
    assert caught.value.code == "E002"


@pytest.mark.parametrize("archive", ["rar", "tar.gz", ""])
def test_an_archive_name_that_is_neither_tar_nor_zip_is_refused(scratch, archive):
    run, _ = make_project(scratch)
    with pytest.raises(UsageError) as caught:
        publish(run, scratch / "out", archive=archive)
    assert caught.value.code == "E001"


def test_a_target_that_holds_files_is_refused(scratch):
    run, _ = make_project(scratch)
    target = scratch / "out"
    target.mkdir()
    (target / "something").write_text("there already", encoding="utf-8")
    with pytest.raises(StoreError) as caught:
        publish(run, target)
    assert caught.value.code == "E804"
    (scratch / "out.zip").write_bytes(b"an archive already there")
    with pytest.raises(StoreError) as caught:
        publish(run, scratch / "out.zip", archive="zip")
    assert caught.value.code == "E804"


def test_a_sealed_document_that_names_an_outside_path_is_refused(scratch):
    # the README of the run is sealed content, so publish cannot rewrite it
    run, _ = make_project(scratch, readme=f"Read the data at {scratch}\n")
    with pytest.raises(StoreError) as caught:
        publish(run, scratch / "out")
    assert caught.value.code == "E800" and "outside path" in str(caught.value)
    assert not (scratch / "out").exists(), "a refused copy may hold a secret"


def test_verify_on_a_folder_that_is_no_publication(scratch):
    assert verify(scratch) == [
        f"{scratch} holds no ro-crate-metadata.json, it is no published folder"
    ]


def test_deliver_to_an_unknown_scheme_is_refused(scratch):
    run, _ = make_project(scratch)
    with pytest.raises(UsageError) as caught:
        deliver([run.path / "config.toml"], "gopher://host/x", None)
    assert caught.value.code == "E001"


def test_deliver_to_a_remote_address_needs_the_credentials_file(scratch):
    run, _ = make_project(scratch)
    server = FakeFTPServer(scratch / "ftp_root")
    url = f"ftp://127.0.0.1:{server.port}/depot/"
    with pytest.raises(ConfigError) as caught:
        deliver([run.path / "config.toml"], url, scratch / "absent.toml")
    assert caught.value.code == "E108"


def test_a_credentials_file_under_the_project_or_readable_by_others_is_refused(scratch):
    run, root = make_project(scratch)
    server = FakeFTPServer(scratch / "ftp_root")
    url = f"ftp://127.0.0.1:{server.port}/depot/"
    inside = root / "credentials.toml"
    inside.write_text(
        '[[host]]\nprefix = "ftp://x/"\nuser = "u"\npassword = "p"\n', encoding="utf-8"
    )
    inside.chmod(0o600)
    with pytest.raises(ConfigError) as caught:
        deliver([run.path / "config.toml"], url, inside, call=Call.local(root))
    assert caught.value.code == "E108" and "outside every project" in str(caught.value)
    outside = credentials_file(scratch, server.port)
    outside.chmod(0o644)
    with pytest.raises(ConfigError) as caught:
        deliver([run.path / "config.toml"], url, outside, call=Call.local(root))
    assert caught.value.code == "E108" and "chmod 600" in str(caught.value)


def test_a_credentials_file_with_a_bad_block_is_refused(scratch):
    run, root = make_project(scratch)
    server = FakeFTPServer(scratch / "ftp_root")
    url = f"ftp://127.0.0.1:{server.port}/depot/"
    path = scratch / "credentials.toml"
    path.write_text(
        '[[host]]\nprefix = "ftp://x/"\nuser = "u"\npassword = "p"\npassword_file = "f"\n',
        encoding="utf-8",
    )
    path.chmod(0o600)
    with pytest.raises(ConfigError) as caught:
        deliver([run.path / "config.toml"], url, path, call=Call.local(root))
    assert caught.value.code == "E108" and "password and password_file" in str(caught.value)
    path.write_text('[[host]]\nprefix = "gopher://x/"\n', encoding="utf-8")
    with pytest.raises(ConfigError) as caught:
        deliver([run.path / "config.toml"], url, path, call=Call.local(root))
    assert caught.value.code == "E108" and "scheme" in str(caught.value)


def test_no_block_answering_the_address_is_refused(scratch):
    run, root = make_project(scratch)
    server = FakeFTPServer(scratch / "ftp_root")
    path = scratch / "credentials.toml"
    path.write_text(
        '[[host]]\nprefix = "ftp://other.example/"\nuser = "u"\npassword = "p"\n', encoding="utf-8"
    )
    path.chmod(0o600)
    with pytest.raises(ConfigError) as caught:
        deliver(
            [run.path / "config.toml"],
            f"ftp://127.0.0.1:{server.port}/depot/",
            path,
            call=Call.local(root),
        )
    assert caught.value.code == "E108" and "no [[host]] block" in str(caught.value)


def test_a_longer_prefix_that_does_not_match_is_passed_over(scratch):
    path = scratch / "credentials.toml"
    path.write_text(
        '[[host]]\nprefix = "ftp://host.example/long/depot"\nuser = "a"\n'
        '[[host]]\nprefix = "ftp://host.example/"\nuser = "b"\n'
    )
    path.chmod(0o600)
    server = "ftp://host.example"
    assert credential_for(f"{server}/x", path, None).user == "b"
    assert credential_for(f"{server}/long/depot/x", path, None).user == "a"
    assert credential_for(f"{server}/long/depots", path, None).user == "b"


def test_a_server_whose_key_is_not_known_is_refused_before_the_password_leaves():
    key = b"the public key"
    print_of = hashlib.sha256(key).hexdigest()
    known = HostBlock(prefix="sftp://host/", host_fingerprint=f"sha256:{print_of}")
    check_host_key(known, "host", key)
    with pytest.raises(ConfigError, match="is not the one"):
        check_host_key(known, "host", b"another key")
    with pytest.raises(ConfigError, match=print_of):
        check_host_key(HostBlock(prefix="sftp://host/"), "host", key)


def test_a_password_in_an_address_is_found_and_redacted(scratch):
    (scratch / "notes.json").write_text('{"to": "ftp://bob:hunter2@localhost/x"}\n')
    assert privacy(scratch) == ["notes.json:1: a secret"]
    clean(scratch)
    assert "hunter2" not in (scratch / "notes.json").read_text()
    assert privacy(scratch) == []


def test_the_call_bounds_the_host_of_a_delivery(scratch):
    run, root = make_project(scratch)
    server = FakeFTPServer(scratch / "ftp_root")
    url = f"ftp://127.0.0.1:{server.port}/depot/"
    credentials = credentials_file(scratch, server.port)
    call = Call.bounded(root, hosts={"ftp.example.org"})
    with pytest.raises(ConfigError) as caught:
        deliver([run.path / "config.toml"], url, credentials, call=call)
    assert caught.value.code == "E107" and "not allowed" in str(caught.value)


def test_deliver_of_a_path_that_is_not_there_is_refused(scratch):
    with pytest.raises(NotFoundError) as caught:
        deliver([scratch / "ghost.txt"], scratch / "depot", None)
    assert caught.value.code == "E002"


def test_privacy_lists_what_a_run_still_holds(scratch):
    run, _ = make_project(scratch)
    found = privacy(run.path)
    assert any("host" in f for f in found)
    assert any("secret" in f for f in found)
    assert any("absolute path" in f for f in found)  # the outside input of the provenance
    assert any("e-mail" in f for f in found)  # the contact of the study


def test_a_delivery_that_never_answers_is_refused_after_its_retries(scratch):
    run, _ = make_project(scratch)
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()  # nothing listens there any more
    path = scratch / "credentials.toml"
    path.write_text(
        f'[[host]]\nprefix = "ftp://127.0.0.1:{port}/"\nuser = "u"\npassword = "p"\n',
        encoding="utf-8",
    )
    path.chmod(0o600)
    with pytest.raises(DataError) as caught:
        deliver([run.path / "config.toml"], f"ftp://127.0.0.1:{port}/depot/", path)
    assert caught.value.code == "E205" and "after 3 attempts" in str(caught.value)


def test_a_withheld_input_is_refused_with_where_to_get_it(scratch):
    run, _ = make_project(scratch)
    target = scratch / "published"
    publish(run, target)
    rows = identity.provenance_of(target / "runs" / "demo")["inputs"]
    withheld = [row for row in rows if row["path"] is None]
    assert withheld and all(row["get"] for row in withheld)
    with pytest.raises(DataError) as caught:
        check_inputs(withheld, target)
    assert caught.value.code == "E206" and "get it from" in str(caught.value)
    assert all(row["get"] in str(caught.value) for row in withheld)
