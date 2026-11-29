"""Host vs sidecar tlshd ownership for csi-nfs-services."""

from unittest.mock import MagicMock, patch

import pytest

from vast_csi.nfs_services import _start_services


def _tlshd_service():
    from vast_csi.nfs_services import SERVICE_REGISTRY

    return SERVICE_REGISTRY["tlshd"]


@patch("vast_csi.nfs_services.ensure_nfs_keyring_id", return_value=0xABC)
@patch("vast_csi.nfs_services._ensure_state_dirs")
class TestTlshdHostVsSidecar:
    def test_host_only_skips_when_host_tlshd_running(self, _dirs, _keyring):
        """No overrides: host already provides tlshd → sidecar must not start another."""
        svc = _tlshd_service()
        with patch.object(svc, "running", return_value=True), patch.object(
            svc, "start"
        ) as start:
            procs = _start_services(["tlshd"], tlshd_overrides=False)
        assert procs == []
        start.assert_not_called()

    def test_sidecar_only_starts_when_host_absent(self, _dirs, _keyring):
        """Overrides + no host tlshd → sidecar starts with mounted conf/certs."""
        svc = _tlshd_service()
        proc = MagicMock()
        with patch("vast_csi.nfs_services.validate_tlshd_keyrings") as validate, patch.object(
            svc, "running", return_value=False
        ), patch.object(svc, "start", return_value=proc) as start, patch(
            "vast_csi.nfs_services._wait_ready", return_value=True
        ):
            procs = _start_services(["tlshd"], tlshd_overrides=True)
        validate.assert_called_once()
        start.assert_called_once()
        assert procs == [(svc, proc)]

    def test_both_fail_loud_when_overrides_and_host_running(self, _dirs, _keyring):
        """Overrides + host tlshd → refuse start (kernel agent is node-global)."""
        svc = _tlshd_service()
        with patch("vast_csi.nfs_services.validate_tlshd_keyrings"), patch.object(
            svc, "running", return_value=True
        ), patch.object(svc, "start") as start:
            with pytest.raises(SystemExit, match="host tlshd is running"):
                _start_services(["tlshd"], tlshd_overrides=True)
        start.assert_not_called()
