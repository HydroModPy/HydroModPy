"""The image tag and digest of the process, read from two variables."""

from __future__ import annotations

import pytest

from hydromodpy.core.runtime.image import image_of

DIGEST = "sha256:" + "ab12" * 16


@pytest.mark.parametrize(
    "digest",
    [
        "abc",
        "sha256:" + "ab" * 31,
        "sha256:" + "AB12" * 16,
        "sha512:" + "ab12" * 16,
        "sha256:" + "zz12" * 16,
        "sha256:" + "ab12" * 17,
    ],
)
def test_a_malformed_digest_is_sealed_apart(monkeypatch, digest) -> None:
    monkeypatch.setenv("HMP_IMAGE_TAG", "3.0.0")
    monkeypatch.setenv("HMP_IMAGE_DIGEST", digest)

    assert image_of() == {"tag": "3.0.0", "digest_refused": digest.strip()}
