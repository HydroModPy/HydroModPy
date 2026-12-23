# Run in Docker

The `Dockerfile` of the repository builds an image whose entry point is `hmp`, with the package,
the extras `calibration`, `mesh` and `sftp`, and the solver executables under `/opt/hmp/bin`. A
container runs the same commands as your terminal. Each version tag publishes the image on the
GitHub container registry, tagged with the name of the tag, and `latest` when the version is not
a pre-release.

```bash
docker pull ghcr.io/hydromodpy/hydromodpy:latest
```

You can also build it from a clone:

```bash
docker build -t hydromodpy .
```

## Run a project

The working folder of the container is `/project`. Mount your project folder there and give the
command after the image name:

```bash
mkdir project
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD/project:/project" hydromodpy init .
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD/project:/project" hydromodpy run project.toml
```

The runs are written in `project/runs/`. Without `--user` the container runs as root and the files
it writes belong to root. Any user can run it. With Podman and no root, `--userns=keep-id` plays
the role of `--user`:

```bash
podman run --rm --userns=keep-id -v "$PWD/project:/project" hydromodpy run project.toml
```

A file that the project reads must be inside the mounted folder, or in a second mount. A data
source that downloads needs the network, and fills the data root, which is the project folder
unless you give `--data-root`.

## Which image made a run

A run writes the tag and the digest of the image in its `provenance.json`. The tag is set at the
build with `--build-arg HMP_IMAGE_TAG=<tag>`. An image cannot hold its own digest, so you pass it
when you start the container:

```bash
docker run --rm -e HMP_IMAGE_DIGEST="$(docker inspect --format '{{.Id}}' hydromodpy)" \
  --user "$(id -u):$(id -g)" -v "$PWD/project:/project" hydromodpy run project.toml --force
```

To get the same numbers to the last bit, replay in the same image, on the same family of
processor, with a fixed number of threads, for instance `-e OMP_NUM_THREADS=1
-e OPENBLAS_NUM_THREADS=1`.

To drive HydroModPy from a server, see {doc}`../../contribute/serve-hydromodpy`.
