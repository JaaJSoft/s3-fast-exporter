import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from unittest import mock

import pytest
from botocore.session import Session
from hypothesis import given, settings
from hypothesis import strategies as st

from exporter.s3.presigner import AWS_ENDPOINT, URL_TTL_SECONDS, Endpoint, Presigner, s3_client

MOMENT = datetime(2026, 12, 15, 21, 30, 5, tzinfo=UTC)
# Region, S3 and bucket: virtual-hosted and path-style, the latter chosen by botocore for a dotted
# name on AWS, and an S3 service of its own under a base path.
TARGETS = {
    "aws": ("eu-west-1", AWS_ENDPOINT, "my-bucket"),
    "aws-dotted": ("us-east-1", AWS_ENDPOINT, "my.dotted.bucket"),
    "path-style": (
        "us-east-1",
        Endpoint("http://127.0.0.1:9000", path_style=True, use_ssl=False),
        "bucket",
    ),
    "base-path": ("eu-west-3", Endpoint("https://s3.example.com:8443/base"), "bucket"),
}
text = st.text(st.characters(codec="utf-8"), max_size=20)


@pytest.fixture(scope="module")
def loop() -> Iterator[asyncio.Runner]:
    # One event loop for all examples: on Windows, each new one opens a TCP connection to itself,
    # and thousands of them in a row exhaust the ephemeral ports.
    with asyncio.Runner() as runner:
        yield runner


@pytest.fixture(scope="module", params=[None, "session-token"], ids=["keys", "temporary"])
def signers(
    request: pytest.FixtureRequest, aws_session: Session
) -> dict[str, tuple[Presigner, Any]]:
    """Each target's presigner, with the botocore client it must give the URLs of."""
    session = aws_session
    if request.param is not None:
        session = Session()
        session.set_credentials("ASIAFAKES3", "fakes3-secret", request.param)
    return {
        name: (
            Presigner(session, region=region, endpoint=endpoint),
            s3_client(session, region, endpoint),
        )
        for name, (region, endpoint, _) in TARGETS.items()
    }


@pytest.mark.parametrize("target", TARGETS)
@settings(max_examples=50, deadline=None)
@given(
    prefix=text,
    delimiter=st.sampled_from(["", "/", "+", " ", "é"]),
    start_after=text,
    token=st.none() | text,
)
def test_urls_are_the_ones_botocore_presigns(
    loop: asyncio.Runner,
    signers: dict[str, tuple[Presigner, Any]],
    target: str,
    prefix: str,
    delimiter: str,
    start_after: str,
    token: str | None,
) -> None:
    presigner, client = signers[target]
    bucket = TARGETS[target][2]
    params = {"Bucket": bucket, "Prefix": prefix, "EncodingType": "url"}
    if delimiter:
        params["Delimiter"] = delimiter
    if start_after:
        params["StartAfter"] = start_after
    if token is not None:
        params["ContinuationToken"] = token
    with mock.patch("botocore.auth.get_current_datetime", return_value=MOMENT):
        ours = loop.run(
            presigner.list_objects_v2(
                bucket,
                prefix=prefix,
                delimiter=delimiter,
                start_after=start_after,
                continuation_token=token,
            )
        )
        theirs = client.generate_presigned_url(
            "list_objects_v2", Params=params, ExpiresIn=URL_TTL_SECONDS
        )
    assert ours == theirs
