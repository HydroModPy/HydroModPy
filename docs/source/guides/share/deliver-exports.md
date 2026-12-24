# Deliver exports

An `[[export]]` block that names `deliver_to` sends its files to a folder or a server once the
run is written. I use it to hand a partner the files of a run without copying them by hand, and
to keep a remote copy on an FTP server.

## Name the destination

`deliver_to` takes a list. Each entry is a local folder, a UNC folder on Windows, or an
`ftp://`, `ftps://` or `sftp://` address.

```toml
[[export]]
variable = "head"
time = "last"
file = "head_last.tif"
deliver_to = ["deliveries"]
```

The files of the block go into the destination under their names. A relative local path is read
from the project folder, and a local folder that does not exist is created. The folder of a server
must exist. A run cut in windows with {toml}`run.chunk` delivers each window in a
folder of its own.

The same from a terminal, on a run that is done:

```bash
hmp export runs/demo head --time last --file head_last.tif --deliver-to deliveries
```

Each delivery is a line of `published.jsonl` in the run folder, with the file, the destination,
its state, its digest, its size and the number of attempts.

## The check before the run

Every destination is checked before the first step, so a wrong one costs a second and not a night.
A local folder must be one you can write in. A server must be allowed by `--allow-host` when the
command names hosts, have its password in the credentials file, answer, accept the login and enter
the folder. Nothing is written there. `hmp check project.toml` does the same check alone, and
`hmp calibrate` and `hmp campaign` do it before their first run.

## Passwords

A remote address takes its identity from `~/.config/hydromodpy/credentials.toml`. It must sit
outside the project, and on Linux it must not be readable by the group or others (`chmod 600`).
Never write a password in an address, it is refused.

```toml other-file
[[host]]
prefix = "ftps://gis.example.org/"
user = "partner"
password = "the-password"

[[host]]
prefix = "sftp://data.example.org/"
user = "me"
key_file = "~/.ssh/id_ed25519"
```

The longest prefix that matches the address gives the identity. A password is written in clear or
named by `password_file`. An `sftp://` address needs the `sftp` extra,
`pip install "hydromodpy[sftp]"`. It reads the keys your `ssh` already knows. For a server that
is not there, the refusal prints the fingerprint to check and to write as `host_fingerprint` in
its block. `ftps://` is explicit TLS on port 21, unless the address names a port. Plain `ftp://` sends the password in clear, so use `ftps://` when the server has it.

## When it fails

Each file is pushed under a `.part` name, renamed once whole, and its size checked. A failed
attempt is retried twice. After the third one the delivery has failed. The other exports and the
figures are still written, then `hmp run` stops with `HMPY.E205` and a non zero exit. The run
itself is completed and stays so.

Send again what did not arrive:

```bash
hmp export runs/demo --deliver
```

The command writes no export. It reads which files the run had to send, sends the ones whose last
line is not `delivered` and the ones that changed since, and leaves the others. It prints one line
per file and destination, and ends with an error while one is missing. Two exports with one file name
and one destination overwrite each other there, so give each its own {toml}`export.file`.
