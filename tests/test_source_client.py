"""A source whose server omits an intermediate certificate gets its own verifying client."""

import ssl
from pathlib import Path

import httpx

from job_hunter.adapters.base import source_client
from job_hunter.config import CompanyConfig

CERT = Path(__file__).parent.parent / "config" / "certs" / "sectigo_ov_r36.pem"


def _company(**config):
    return CompanyConfig(key="acme", company="Acme", adapter="html_paginated", config=config)


def _subjects(client):
    context = client._transport._pool._ssl_context
    return context.verify_mode, {str(c["subject"]) for c in context.get_ca_certs()}


async def test_shared_client_is_used_without_an_extra_certificate():
    async with (
        httpx.AsyncClient() as shared,
        source_client(_company(), shared) as client,
    ):
        assert client is shared


async def test_extra_certificate_gets_a_dedicated_verifying_client():
    company = _company(extra_ca_file=str(CERT))
    async with httpx.AsyncClient() as shared:
        async with source_client(company, shared, headers={"User-Agent": "x"}) as client:
            assert client is not shared
            assert client.headers["User-Agent"] == "x"
            mode, subjects = _subjects(client)
            assert mode == ssl.CERT_REQUIRED
            assert any("OV R36" in subject for subject in subjects)
        assert client.is_closed and not shared.is_closed


async def test_unreadable_certificate_falls_back_to_the_shared_client(tmp_path):
    # Never abort the run or drop verification; that one source then fails on its own.
    async with (
        httpx.AsyncClient() as shared,
        source_client(_company(extra_ca_file=str(tmp_path / "no.pem")), shared) as client,
    ):
        assert client is shared
