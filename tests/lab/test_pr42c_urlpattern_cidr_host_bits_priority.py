from __future__ import annotations

import pytest

import httpx
from httpx._utils import URLPattern


@pytest.mark.anyio
async def test_pr42c_ipv4_mapped_cidr_priority_does_not_shadow_narrow_ipv4() -> None:
    p_broad_96 = URLPattern("all://[::ffff:0:0]/96")
    p_narrow_32 = URLPattern("all://10.1.2.3/32")
    p_narrow_24 = URLPattern("all://10.1.2.0/24")
    p_broad_104 = URLPattern("all://[::ffff:10.0.0.0]/104")
    p_narrow_120 = URLPattern("all://[::ffff:10.1.2.0]/120")
    p_broad_8 = URLPattern("all://10.0.0.0/8")
    p_super_80 = URLPattern("all://[::]/80")
    p_super_0 = URLPattern("all://[::]/0")

    # Narrower subnets must outrank broader subnets across IPv4 / mapped IPv6 / IPv6
    assert p_narrow_32 < p_broad_96
    assert p_narrow_24 < p_broad_104
    assert p_narrow_120 < p_broad_8
    assert p_broad_104 < p_broad_96
    assert p_broad_96 < p_super_80 < p_super_0

    # Equivalent host-bit ranges tie on specificity
    assert p_broad_96.priority == URLPattern("all://0.0.0.0/0").priority
    assert p_narrow_32.priority == URLPattern("all://[::ffff:10.1.2.3]/128").priority
    assert p_narrow_24.priority == p_narrow_120.priority

    # Tier ordering: exact host/IP < CIDR < wildcard < scheme-only < all://
    assert (
        URLPattern("all://10.1.2.3")
        < p_narrow_32
        < p_broad_96
        < URLPattern("all://*.3")
        < URLPattern("http://")
        < URLPattern("all://")
    )

    # End-to-end Sync Client mount routing
    mounts: dict[str, httpx.BaseTransport] = {
        "all://[::ffff:0:0]/96": httpx.MockTransport(
            lambda r: httpx.Response(200, text="BROAD_96")
        ),
        "all://[::]/80": httpx.MockTransport(
            lambda r: httpx.Response(200, text="SUPER_80")
        ),
        "all://10.1.2.3/32": httpx.MockTransport(
            lambda r: httpx.Response(200, text="NARROW_32")
        ),
        "all://[::ffff:10.0.0.0]/104": httpx.MockTransport(
            lambda r: httpx.Response(200, text="MAPPED_104")
        ),
    }
    with httpx.Client(mounts=mounts, trust_env=False) as client:
        assert client.get("http://10.1.2.3/").text == "NARROW_32"
        assert client.get("http://[::ffff:10.1.2.3]/").text == "NARROW_32"
        assert client.get("http://10.9.9.9/").text == "MAPPED_104"
        assert client.get("http://[::ffff:10.9.9.9]/").text == "MAPPED_104"
        assert client.get("http://192.0.2.1/").text == "BROAD_96"

    # End-to-end AsyncClient mount routing parity
    async_mounts: dict[str, httpx.AsyncBaseTransport] = {
        "all://[::ffff:0:0]/96": httpx.MockTransport(
            lambda r: httpx.Response(200, text="BROAD_96")
        ),
        "all://[::]/80": httpx.MockTransport(
            lambda r: httpx.Response(200, text="SUPER_80")
        ),
        "all://10.1.2.3/32": httpx.MockTransport(
            lambda r: httpx.Response(200, text="NARROW_32")
        ),
        "all://[::ffff:10.0.0.0]/104": httpx.MockTransport(
            lambda r: httpx.Response(200, text="MAPPED_104")
        ),
    }
    async with httpx.AsyncClient(mounts=async_mounts, trust_env=False) as aclient:
        assert (await aclient.get("http://10.1.2.3/")).text == "NARROW_32"
        assert (await aclient.get("http://[::ffff:10.1.2.3]/")).text == "NARROW_32"
        assert (await aclient.get("http://10.9.9.9/")).text == "MAPPED_104"
        assert (await aclient.get("http://[::ffff:10.9.9.9]/")).text == "MAPPED_104"
        assert (await aclient.get("http://192.0.2.1/")).text == "BROAD_96"
