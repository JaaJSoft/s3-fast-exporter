"""botocore owns credentials, endpoints and signing; the listing itself never uses its HTTP stack.

A presigned URL carries the whole SigV4 authentication in its query string, so any HTTP
client can send it as long as it does not re-encode it.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import parse_qs, urlsplit, urlunsplit

from botocore.auth import S3SigV4QueryAuth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.credentials import RefreshableCredentials
from botocore.exceptions import NoCredentialsError
from botocore.session import Session

URL_TTL_SECONDS = 900
# Probes name any bucket: what is kept per bucket is kept for the buckets probed last.
REMEMBERED_BUCKETS = 4096


@dataclass(frozen=True, slots=True)
class Endpoint:
    """Where S3 is: None means AWS, any other URL an S3 service of its own."""

    url: str | None = None
    path_style: bool = False
    use_ssl: bool = True
    verify_tls: bool = True


AWS_ENDPOINT = Endpoint()


@dataclass(frozen=True, slots=True)
class _Target:
    """Where the listings of a bucket go, and the region and service they are signed for."""

    url: str
    region: str
    service: str


def s3_client(session: Session, region: str, endpoint: Endpoint) -> Any:
    # signature_version is explicit: botocore otherwise still presigns with SigV2.
    return session.create_client(
        "s3",
        region_name=region,
        endpoint_url=endpoint.url,
        use_ssl=endpoint.use_ssl,
        # None keeps the CA bundle of the AWS configuration; True would drop it.
        verify=None if endpoint.verify_tls else False,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path" if endpoint.path_style else "virtual"},
        ),
    )


class Presigner:
    """Build it in a worker thread: resolving credentials may query IMDS or STS."""

    def __init__(
        self,
        session: Session,
        *,
        region: str,
        endpoint: Endpoint = AWS_ENDPOINT,
        remembered: int = REMEMBERED_BUCKETS,
    ) -> None:
        self._credentials = session.get_credentials()
        if self._credentials is None:
            raise NoCredentialsError
        self._client = s3_client(session, region, endpoint)
        self._refresh = asyncio.Lock()
        self._target: Callable[[str], _Target] = lru_cache(maxsize=remembered)(self._resolve)

    async def list_objects_v2(
        self,
        bucket: str,
        *,
        prefix: str = "",
        delimiter: str = "",
        start_after: str = "",
        continuation_token: str | None = None,
    ) -> str:
        await self._refresh_credentials()
        target = self._target(bucket)
        params = {"list-type": "2", "prefix": prefix, "encoding-type": "url"}
        if delimiter:
            params["delimiter"] = delimiter
        if start_after:
            params["start-after"] = start_after
        if continuation_token is not None:
            params["continuation-token"] = continuation_token
        request = AWSRequest("GET", target.url, params=params)
        S3SigV4QueryAuth(
            self._credentials.get_frozen_credentials(),
            target.service,
            target.region,
            expires=URL_TTL_SECONDS,
        ).add_auth(request)
        url: str = request.url
        return url

    def _resolve(self, bucket: str) -> _Target:
        # The client's request pipeline (parameters, endpoint rules) costs more than the signature,
        # and its outcome depends on the bucket only: a URL it presigns once names the bucket's
        # endpoint, and the credential scope of its listings.
        presigned = urlsplit(
            self._client.generate_presigned_url("list_objects_v2", Params={"Bucket": bucket})
        )
        _, _, region, service, _ = parse_qs(presigned.query)["X-Amz-Credential"][0].rsplit("/", 4)
        url = urlunsplit((presigned.scheme, presigned.netloc, presigned.path, "", ""))
        return _Target(url, region, service)

    async def _refresh_credentials(self) -> None:
        # botocore refreshes expiring credentials synchronously, over the network.
        credentials = self._credentials
        if isinstance(credentials, RefreshableCredentials) and credentials.refresh_needed():
            async with self._refresh:
                if credentials.refresh_needed():
                    await asyncio.to_thread(credentials.get_frozen_credentials)
