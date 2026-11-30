from __future__ import annotations

import codecs
import io
import pathlib
import typing

import pytest

import httpx
from httpx._content import encode_content
from httpx._utils import _is_text_mode_stream


class _FileAttrWrapper:
    def __init__(self, file_obj: typing.Any) -> None:
        self.file = file_obj


def _make_codecs_text_streams(
    bin_path: pathlib.Path,
) -> list[tuple[str, typing.Any]]:
    return [
        ("codecs_open_latin1", codecs.open(str(bin_path), "r", encoding="latin-1")),
        ("codecs_open_utf8", codecs.open(str(bin_path), "r", encoding="utf-8")),
        ("getreader_latin1", codecs.getreader("latin-1")(io.BytesIO(b"caf\xe9"))),
        ("getreader_utf8", codecs.getreader("utf-8")(io.BytesIO("café".encode()))),
        (
            "stream_reader_writer",
            codecs.StreamReaderWriter(
                io.BytesIO(b"caf\xe9"),
                codecs.getreader("latin-1"),
                codecs.getwriter("latin-1"),
            ),
        ),
    ]


def test_pr44i_codecs_stream_readers_rejected_in_utils_encode_and_request(
    tmp_path: pathlib.Path,
) -> None:
    bin_path = tmp_path / "sample.txt"
    bin_path.write_bytes("café".encode())

    streams = _make_codecs_text_streams(bin_path)
    try:
        for _name, stream in streams:
            assert _is_text_mode_stream(stream) is True

            with pytest.raises(TypeError, match="text-mode"):
                encode_content(stream)

            with pytest.raises(TypeError, match="text-mode"):
                httpx.Request("POST", "https://example.test/upload", content=stream)

            with pytest.raises(TypeError, match="binary mode"):
                httpx.Request(
                    "POST",
                    "https://example.test/upload",
                    files={"f": ("sample.txt", stream)},
                )

        # Wrapper exposing .file pointing to a codecs.StreamReader is also rejected
        wrapped = _FileAttrWrapper(codecs.getreader("utf-8")(io.BytesIO(b"hi")))
        assert _is_text_mode_stream(wrapped) is True
    finally:
        for _name, stream in streams:
            stream.close()


@pytest.mark.anyio
async def test_pr44i_sync_and_async_client_reject_codecs_text_and_accept_binary(
    tmp_path: pathlib.Path,
) -> None:
    bin_path = tmp_path / "payload.bin"
    payload = "café-payload".encode()
    bin_path.write_bytes(payload)

    def _echo(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"X-CL": request.headers.get("Content-Length", "")},
            content=request.content,
        )

    # 1. Sync Client rejects all codecs text streams for content= and files=
    with httpx.Client(transport=httpx.MockTransport(_echo), trust_env=False) as client:
        streams = _make_codecs_text_streams(bin_path)
        try:
            for _name, stream in streams:
                with pytest.raises(TypeError, match="text-mode"):
                    client.post("https://example.test/c", content=stream)
                with pytest.raises(TypeError, match="binary mode"):
                    client.post(
                        "https://example.test/f",
                        files={"f": ("payload.txt", stream)},
                    )
        finally:
            for _name, stream in streams:
                stream.close()

        # Binary codecs.open(..., "rb") and io.BytesIO remain accepted
        with codecs.open(str(bin_path), "rb") as bin_fh:
            assert _is_text_mode_stream(bin_fh) is False
            r_bin = client.post(
                "https://example.test/bin",
                content=typing.cast(typing.Any, bin_fh),
            )
        assert r_bin.status_code == 200
        assert r_bin.content == payload
        assert r_bin.headers["X-CL"] == str(len(payload))

        with codecs.open(str(bin_path), "rb") as bin_fh_mp:
            r_mp = client.post(
                "https://example.test/mp",
                files={"f": ("payload.bin", typing.cast(typing.IO[bytes], bin_fh_mp))},
            )
        assert r_mp.status_code == 200
        assert payload in r_mp.content

        bio = io.BytesIO(payload)
        assert _is_text_mode_stream(bio) is False
        r_bio = client.post("https://example.test/bio", content=bio)
        assert r_bio.status_code == 200
        assert r_bio.content == payload

    # 2. AsyncClient (asyncio & trio) parity: rejects codecs text, accepts binary
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_echo), trust_env=False
    ) as aclient:
        astreams = _make_codecs_text_streams(bin_path)
        try:
            for _name, stream in astreams:
                with pytest.raises(TypeError, match="text-mode"):
                    await aclient.post("https://example.test/c", content=stream)
                with pytest.raises(TypeError, match="binary mode"):
                    await aclient.post(
                        "https://example.test/f",
                        files={"f": ("payload.txt", stream)},
                    )
        finally:
            for _name, stream in astreams:
                stream.close()

        with codecs.open(str(bin_path), "rb") as abin_fh_mp:
            ar_mp = await aclient.post(
                "https://example.test/mp",
                files={"f": ("payload.bin", typing.cast(typing.IO[bytes], abin_fh_mp))},
            )
        assert ar_mp.status_code == 200
        assert payload in ar_mp.content

        abio_mp = io.BytesIO(payload)
        ar_bio_mp = await aclient.post(
            "https://example.test/bio-mp",
            files={"f": ("payload.bin", abio_mp)},
        )
        assert ar_bio_mp.status_code == 200
        assert payload in ar_bio_mp.content
