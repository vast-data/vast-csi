"""VMS TLS trust, endpoint path-separator checks, and pinned SSLContext behavior."""

import ssl
from unittest.mock import MagicMock, patch

import pytest
import requests

from vast_csi.csi_types import INVALID_ARGUMENT
from vast_csi.exceptions import Abort
from vast_csi.session import VmsSession
from vast_csi.session.base import (
    PinnedSSLContextAdapter,
    build_ssl_context,
    resolve_vms_ssl_trust,
)
from vast_csi.session.vms_session import validate_vms_endpoint


def test_build_ssl_context_without_verification():
    context = build_ssl_context(disabled=True)

    assert context.check_hostname is False
    assert context.verify_mode == ssl.CERT_NONE


def test_build_ssl_context_system_trust_store():
    context = build_ssl_context()

    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED


def test_build_ssl_context_with_cafile():
    with patch.object(ssl.SSLContext, "load_verify_locations") as load:
        context = build_ssl_context(cafile="/etc/ssl/certs/ca-certificates.crt")
        load.assert_called_once_with(cafile="/etc/ssl/certs/ca-certificates.crt")
    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED


def test_build_ssl_context_with_cadata():
    pem = "-----BEGIN CERTIFICATE-----\nX\n-----END CERTIFICATE-----\n"
    with patch.object(ssl.SSLContext, "load_verify_locations") as load:
        context = build_ssl_context(cadata=pem)
        load.assert_called_once_with(cadata=pem)
    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED


def test_build_ssl_context_rejects_disabled_with_material():
    with pytest.raises(ValueError):
        build_ssl_context(disabled=True, cadata="PEM")


@pytest.mark.parametrize("verify_mode", [ssl.CERT_NONE, ssl.CERT_REQUIRED])
def test_pinned_ssl_context_controls_pool_verification(verify_mode):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if verify_mode == ssl.CERT_NONE:
        context.check_hostname = False
        context.verify_mode = verify_mode

    adapter = PinnedSSLContextAdapter(context)
    request = requests.Request("GET", "https://vms.example.com").prepare()

    _, pool_kwargs = adapter.build_connection_pool_key_attributes(
        request, verify=False
    )

    assert pool_kwargs["ssl_context"] is context
    assert pool_kwargs["cert_reqs"] == verify_mode
    assert "ca_certs" not in pool_kwargs
    assert "ca_cert_dir" not in pool_kwargs


class TestValidateVmsEndpoint:
    """host[:port] with no path separators / parent refs — not full DNS grammar."""

    @pytest.mark.parametrize(
        "endpoint",
        [
            "vms.example.com",
            "vms.example.com:443",
            "10.1.2.3",
            "10.1.2.3:8443",
            "[::1]",
            "[2001:db8::1]:443",
            "test",
            "bad..host",
            "  vms.example.com  ",
        ],
    )
    def test_accepts_host_port(self, endpoint):
        assert validate_vms_endpoint(endpoint) == endpoint.strip()

    @pytest.mark.parametrize(
        "endpoint",
        [
            "../etc/passwd",
            "a/b",
            r"a\b",
            "https://vms.example.com",
            "vms.example.com/path",
            "",
            "   ",
            None,
        ],
    )
    def test_rejects_path_separators_and_empty(self, endpoint):
        with pytest.raises(Abort) as exc:
            validate_vms_endpoint(endpoint)
        assert exc.value.code == INVALID_ARGUMENT


class TestResolveVmsSslTrust:
    """TLS trust resolution (cadata SC cert; mounted CA; system trust store)."""

    def test_ssl_cert_ignored_when_verify_off(self):
        context = resolve_vms_ssl_trust("PEM", False)
        assert context.verify_mode == ssl.CERT_NONE

    def test_verify_off_without_cert(self):
        context = resolve_vms_ssl_trust(None, False)
        assert context.verify_mode == ssl.CERT_NONE

    def test_ssl_cert_uses_cadata_when_verify_on(self):
        with patch.object(ssl.SSLContext, "load_verify_locations") as load:
            context = resolve_vms_ssl_trust("PEM", True)
        load.assert_called_once_with(cadata="PEM")
        assert context.verify_mode == ssl.CERT_REQUIRED

    def test_mounted_ca_used_when_verify_on(self):
        with (
            patch("vast_csi.session.base.os.path.isfile", return_value=True),
            patch("vast_csi.session.base.os.access", return_value=True),
            patch.object(ssl.SSLContext, "load_verify_locations") as load,
        ):
            context = resolve_vms_ssl_trust(None, True)
        load.assert_called_once_with(cafile="/etc/ssl/certs/ca-certificates.crt")
        assert context.verify_mode == ssl.CERT_REQUIRED

    def test_verify_on_falls_back_to_system_trust(self):
        with patch("vast_csi.session.base.os.path.isfile", return_value=False):
            context = resolve_vms_ssl_trust(None, True)
        assert context.verify_mode == ssl.CERT_REQUIRED


class TestVmsSessionSslCertNoWrite:
    def test_create_with_ssl_cert_does_not_write_file(self, config):
        pem = "-----BEGIN CERTIFICATE-----\nX\n-----END CERTIFICATE-----\n"
        with (
            patch("builtins.open") as m_open,
            patch.object(ssl.SSLContext, "load_verify_locations") as load,
            patch("vast_csi.session.vms_session.VmsSession.refresh_auth_token", MagicMock()),
        ):
            session = VmsSession.create(
                config=config,
                username="u",
                password="p",
                token=None,
                tenant=None,
                endpoint="vms.example.com",
                ssl_cert=pem,
                cluster_name=None,
            )
        m_open.assert_not_called()
        load.assert_called_once_with(cadata=pem)
        assert session.ssl_verify is True
        assert session.ssl_cert == pem

    def test_create_ignores_ssl_cert_when_verify_off(self, config, monkeypatch, caplog):
        import logging

        monkeypatch.setattr(config, "ssl_verify", False)
        pem = "-----BEGIN CERTIFICATE-----\nX\n-----END CERTIFICATE-----\n"
        with (
            patch("vast_csi.session.vms_session.VmsSession.refresh_auth_token", MagicMock()),
            caplog.at_level(logging.WARNING),
        ):
            session = VmsSession.create(
                config=config,
                username="u",
                password="p",
                token=None,
                tenant=None,
                endpoint="vms.example.com",
                ssl_cert=pem,
                cluster_name=None,
            )
        assert session.ssl_verify is False
        assert session.ssl_cert == pem
        assert any(
            "ssl_cert is present but VMS SSL verification is disabled" in r.getMessage()
            for r in caplog.records
        )

    def test_create_no_warn_when_verify_off(self, config, monkeypatch, caplog):
        import logging

        monkeypatch.setattr(config, "ssl_verify", False)
        with (
            patch("vast_csi.session.vms_session.VmsSession.refresh_auth_token", MagicMock()),
            caplog.at_level(logging.INFO),
        ):
            for _ in range(5):
                VmsSession.create(
                    config=config,
                    username="u",
                    password="p",
                    token=None,
                    tenant=None,
                    endpoint="vms.example.com",
                    ssl_cert=None,
                    cluster_name=None,
                )
        warn_hits = [
            r
            for r in caplog.records
            if r.levelno >= logging.WARNING
            and "VMS SSL certificate verification is disabled" in r.getMessage()
        ]
        assert warn_hits == []
        info_hits = [
            r
            for r in caplog.records
            if "SSL verification disabled" in r.getMessage()
        ]
        assert len(info_hits) == 5

    def test_create_rejects_traversal_endpoint(self, config):
        with pytest.raises(Abort) as exc:
            VmsSession.create(
                config=config,
                username="u",
                password="p",
                token=None,
                tenant=None,
                endpoint="../etc/passwd",
                ssl_cert=None,
                cluster_name=None,
            )
        assert exc.value.code == INVALID_ARGUMENT
