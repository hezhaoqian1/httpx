from __future__ import annotations

import os
import pathlib
import typing

import pytest

import httpx


class _StrSub(str):
    pass


class _BytesPath(os.PathLike[bytes]):
    def __init__(self, value: bytes) -> None:
        self._value = value

    def __fspath__(self) -> bytes:
        return self._value


class _BadPath(os.PathLike[typing.Any]):
    def __fspath__(self) -> typing.Any:
        return 3


def test_netrc_auth_rejects_live_fd_without_closing_it() -> None:
    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, b"machine example.com login alice password secret\n")
        os.close(w_fd)
        w_fd = -1

        with pytest.raises(TypeError, match="Invalid type for 'file'"):
            httpx.NetRCAuth(file=r_fd)  # type: ignore[arg-type]

        # Ensure NetRCAuth did not open or close the caller's OS file descriptor.
        assert os.fstat(r_fd).st_size >= 0
    finally:
        if w_fd != -1:  # pragma: no cover
            os.close(w_fd)
        os.close(r_fd)


@pytest.mark.parametrize(
    "bad_file",
    [
        False,
        True,
        0,
        1,
        -1,
        99999,
        b"/tmp/netrc",
        bytearray(b"/tmp/netrc"),
        memoryview(b"/tmp/netrc"),
        1.5,
        ["/tmp/netrc"],
        _BytesPath(b"/tmp/netrc"),
        _BadPath(),
    ],
)
def test_netrc_auth_rejects_non_str_pathlike_file_types(
    bad_file: typing.Any,
) -> None:
    with pytest.raises(TypeError):
        httpx.NetRCAuth(file=bad_file)


@pytest.mark.parametrize("kind", ["str", "str_subclass", "pathlib", "none_env"])
def test_netrc_auth_accepts_str_pathlike_and_none_sync(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    netrc_file = tmp_path / "netrc"
    netrc_file.write_text(
        "machine example.com login alice password secret\n", encoding="utf-8"
    )
    if kind == "str":
        auth = httpx.NetRCAuth(file=str(netrc_file))
    elif kind == "str_subclass":
        auth = httpx.NetRCAuth(file=_StrSub(str(netrc_file)))
    elif kind == "pathlib":
        auth = httpx.NetRCAuth(file=netrc_file)
    else:
        default_netrc = tmp_path / ".netrc"
        default_netrc.write_text(
            "machine example.com login alice password secret\n", encoding="utf-8"
        )
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        auth = httpx.NetRCAuth(file=None)

    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization"))
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        response = client.get("https://example.com/", auth=auth)

    assert response.status_code == 200
    assert seen_auth == ["Basic YWxpY2U6c2VjcmV0"]


@pytest.mark.anyio
async def test_netrc_auth_accepts_pathlib_async(tmp_path: pathlib.Path) -> None:
    netrc_file = tmp_path / "netrc"
    netrc_file.write_text(
        "machine example.com login alice password secret\n", encoding="utf-8"
    )
    auth = httpx.NetRCAuth(file=netrc_file)
    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization"))
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        response = await client.get("https://example.com/", auth=auth)

    assert response.status_code == 200
    assert seen_auth == ["Basic YWxpY2U6c2VjcmV0"]
