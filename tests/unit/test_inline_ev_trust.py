import grpc
import pytest
from contextlib import ExitStack
from vast_csi.common.bunch import Bunch
from unittest.mock import MagicMock

import vast_csi.csi_types as types
from vast_csi.ev_trust import (
    EV_REQUIRES_NODE_PUBLISH_SECRET,
    assert_inline_ev_attach_forbidden,
    enforce_inline_ev_trust,
    require_ev_vms_session,
)
import vast_csi.plugins.base as base_plugin
from vast_csi.exceptions import Abort
from vast_csi.plugins.nfs import CsiController, CsiNode


class TestInlineEvTrustHelper:
    def test_rejects_bucket_name(self):
        with pytest.raises(Abort) as exc:
            assert_inline_ev_attach_forbidden({"bucket_name": "other-team"})
        assert exc.value.code == grpc.StatusCode.INVALID_ARGUMENT
        assert "bucket_name" in exc.value.message
        assert "StorageClass" in exc.value.message

    def test_rejects_schema_and_export_path(self):
        with pytest.raises(Abort) as exc:
            assert_inline_ev_attach_forbidden({"schema": "2", "export_path": "/x"})
        assert "schema" in exc.value.message
        assert "export_path" in exc.value.message

    def test_allows_create_attrs(self):
        assert_inline_ev_attach_forbidden(
            {
                "csi.storage.k8s.io/ephemeral": "true",
                "csi.storage.k8s.io/pod.name": "p",
                "csi.storage.k8s.io/pod.namespace": "ns",
                "csi.storage.k8s.io/pod.uid": "uid",
                "root_export": "/k8s",
                "view_policy": "default",
                "vip_pool_name": "vippool-1",
                "size": "1Gi",
                "mount_options": "vers=4.1",
                "eph_volume_name_fmt": "{namespace}-{name}-{id}",
            }
        )

    def test_allows_empty(self):
        assert_inline_ev_attach_forbidden(None)
        assert_inline_ev_attach_forbidden({})

    def test_require_session_rejects_none(self):
        with pytest.raises(Abort) as exc:
            require_ev_vms_session(None)
        assert exc.value.code == grpc.StatusCode.PERMISSION_DENIED
        assert exc.value.message == EV_REQUIRES_NODE_PUBLISH_SECRET
        assert "global" in exc.value.message.lower()
        assert "nodePublishSecretRef" in exc.value.message

    def test_require_session_rejects_global_secret_session(self):
        """Hard req: chart /opt/vms-auth must not satisfy EV (empty Pod secrets → global)."""
        session = Bunch(from_global_secret=True)
        with pytest.raises(Abort) as exc:
            require_ev_vms_session(session)
        assert exc.value.code == grpc.StatusCode.PERMISSION_DENIED
        assert exc.value.message == EV_REQUIRES_NODE_PUBLISH_SECRET

    def test_require_session_allows_volume_secret_session(self):
        require_ev_vms_session(Bunch(from_global_secret=False))

    def test_require_session_rejects_missing_from_global_secret_flag(self):
        """Unknown origin must not pass — getattr default is fail-closed."""
        with pytest.raises(Abort) as exc:
            require_ev_vms_session(Bunch())  # no from_global_secret
        assert exc.value.code == grpc.StatusCode.PERMISSION_DENIED
        assert exc.value.message == EV_REQUIRES_NODE_PUBLISH_SECRET

    def test_global_mounted_session_rejected_for_ev(self, vms_session):
        """Empty CSI secrets load /opt/vms-auth; that session must not satisfy EV."""
        assert vms_session.from_global_secret is True
        with pytest.raises(Abort) as exc:
            require_ev_vms_session(vms_session)
        assert exc.value.code == grpc.StatusCode.PERMISSION_DENIED
        assert "nodePublishSecretRef" in exc.value.message

    def test_volume_secret_session_allowed_for_ev(
        self, config, mock_credentials, monkeypatch
    ):
        from unittest.mock import MagicMock, patch

        from vast_csi.configuration import Config
        from vast_csi.session import get_vms_session

        monkeypatch.setattr(Config, "vms_credentials_store", mock_credentials)
        with patch("vast_csi.session.VmsSession.refresh_auth_token", MagicMock()):
            get_vms_session.cache_clear()
            session = get_vms_session(
                username="user",
                password="pass",
                endpoint="vms.example.com",
            )
        assert session.from_global_secret is False
        require_ev_vms_session(session)

    def test_multi_cluster_mount_session_rejected_for_ev(self, config, tmpdir):
        """cluster_name loads /opt/vms-auth/clusters — still chart global for EV trust."""
        import yaml
        from plumbum import local

        from vast_csi.session import VmsSession

        tmpdir.join("clusters").write(
            yaml.dump(
                {
                    "cluster1": {
                        "username": "user1",
                        "password": "111111",
                        "endpoint": "clstr1.example.com",
                    }
                }
            )
        )
        config.vms_credentials_store = local.path(tmpdir)
        session = VmsSession.create(
            config=config,
            username=None,
            password=None,
            token=None,
            tenant=None,
            endpoint=None,
            ssl_cert=None,
            cluster_name="cluster1",
        )
        assert session.from_global_secret is True
        with pytest.raises(Abort) as exc:
            require_ev_vms_session(session)
        assert exc.value.code == grpc.StatusCode.PERMISSION_DENIED
        assert exc.value.message == EV_REQUIRES_NODE_PUBLISH_SECRET


class TestEvPublishTrustChoke:
    """EV trust lives in NodeBase._get_publish_context_for_ev_volumes only."""

    def test_nfs_ev_rejects_bucket_name(self, volume_capabilities):
        node = CsiNode()
        caps = volume_capabilities(
            fs_type="ext4",
            mount_flags="",
            mode=types.AccessModeType.SINGLE_NODE_WRITER,
        )
        with pytest.raises(Abort) as exc:
            with ExitStack() as stack:
                node._get_publish_context_for_ev_volumes(
                    volume_context={"bucket_name": "b", "vip_pool_name": "vippool-1"},
                    volume_id="ev-vol",
                    volume_capability=caps[0],
                    vms_session=Bunch(from_global_secret=False),
                    exit_stack=stack,
                )
        assert "bucket_name" in exc.value.message
        assert "StorageClass" in exc.value.message
        assert exc.value.code == grpc.StatusCode.INVALID_ARGUMENT

    def test_nfs_ev_rejects_schema(self, volume_capabilities):
        node = CsiNode()
        caps = volume_capabilities(
            fs_type="ext4",
            mount_flags="",
            mode=types.AccessModeType.SINGLE_NODE_WRITER,
        )
        with pytest.raises(Abort) as exc:
            with ExitStack() as stack:
                node._get_publish_context_for_ev_volumes(
                    volume_context={"schema": "2", "export_path": "/x", "size": "1Gi"},
                    volume_id="ev-vol",
                    volume_capability=caps[0],
                    vms_session=Bunch(from_global_secret=False),
                    exit_stack=stack,
                )
        assert "schema" in exc.value.message or "export_path" in exc.value.message
        assert exc.value.code == grpc.StatusCode.INVALID_ARGUMENT

    def test_ev_rejects_global_session(self, volume_capabilities):
        node = CsiNode()
        caps = volume_capabilities(
            fs_type="ext4",
            mount_flags="",
            mode=types.AccessModeType.SINGLE_NODE_WRITER,
        )
        with pytest.raises(Abort) as exc:
            with ExitStack() as stack:
                node._get_publish_context_for_ev_volumes(
                    volume_context={"size": "1Gi"},
                    volume_id="ev-vol",
                    volume_capability=caps[0],
                    vms_session=Bunch(from_global_secret=True),
                    exit_stack=stack,
                )
        assert exc.value.code == grpc.StatusCode.PERMISSION_DENIED
        assert exc.value.message == EV_REQUIRES_NODE_PUBLISH_SECRET

    def test_legacy_skips_both_gates(self, volume_capabilities, monkeypatch):
        """inlineEphemeralStrictTrust=false skips secret + attach bans (legacy)."""
        monkeypatch.setattr(base_plugin.CONF, "inline_ephemeral_strict_trust", False)
        create = MagicMock(
            return_value=Bunch(
                volume=Bunch(volume_context={"root_export": "/k8s"}, capacity_bytes=0)
            )
        )
        publish = MagicMock(return_value=Bunch(publish_context={"export_path": "/k8s/x"}))
        node = CsiNode()
        node.controller = MagicMock()
        node.controller.CreateVolume = MagicMock()
        node.controller.CreateVolume.__wrapped__ = create
        node.controller.ControllerPublishVolume = MagicMock()
        node.controller.ControllerPublishVolume.__wrapped__ = publish
        caps = volume_capabilities(
            fs_type="ext4",
            mount_flags="",
            mode=types.AccessModeType.SINGLE_NODE_WRITER,
        )
        with ExitStack() as stack:
            ctx = node._get_publish_context_for_ev_volumes(
                volume_context={"bucket_name": "other", "schema": "2", "export_path": "/x"},
                volume_id="ev-vol",
                volume_capability=caps[0],
                vms_session=Bunch(from_global_secret=True),
                exit_stack=stack,
            )
        assert ctx["export_path"] == "/k8s/x"
        create.assert_called_once()
        publish.assert_called_once()


class TestEnforceInlineEvTrust:
    def test_strict_applies_gates(self):
        with pytest.raises(Abort):
            enforce_inline_ev_trust(
                Bunch(from_global_secret=True), {"size": "1Gi"}, strict=True
            )
        with pytest.raises(Abort):
            enforce_inline_ev_trust(
                Bunch(from_global_secret=False),
                {"bucket_name": "b"},
                strict=True,
            )

    def test_non_strict_skips_gates(self):
        enforce_inline_ev_trust(
            Bunch(from_global_secret=True),
            {"bucket_name": "b", "schema": "2"},
            strict=False,
        )


class TestBucketNamePersistentPath:
    def test_bucket_name_allowed_on_persistent_path(
        self, volume_capabilities, vms_session, monkeypatch
    ):
        cont = CsiController()
        caps = volume_capabilities(
            fs_type="ext4",
            mount_flags="",
            mode=types.AccessModeType.SINGLE_NODE_WRITER,
        )
        view = Bunch(
            id=1,
            path="/buckets/my-bucket",
            protocols=["S3"],
            tenant_id=7,
            policy_id=1,
            bucket="my-bucket",
        )
        monkeypatch.setattr(vms_session.views, "one", MagicMock(return_value=view))
        monkeypatch.setattr(vms_session.views, "update", MagicMock())

        resp = cont.CreateVolume(
            vms_session=vms_session,
            name="pvc-vol",
            volume_capabilities=caps,
            parameters={"bucket_name": "my-bucket", "vip_pool_name": "vippool-1"},
        )
        assert resp.volume.volume_context["bucket_name"] == "my-bucket"
        assert resp.volume.volume_context["export_path"] == "/buckets/my-bucket"
        vms_session.views.one.assert_called()
        vms_session.views.update.assert_called()


class TestFromGlobalSecretRoundTrip:
    def test_dump_load_preserves_from_global_secret(
        self, config, mock_credentials, monkeypatch
    ):
        from unittest.mock import MagicMock, patch

        from vast_csi.configuration import Config
        from vast_csi.session import VmsSession, get_vms_session

        monkeypatch.setattr(Config, "vms_credentials_store", mock_credentials)
        with patch("vast_csi.session.VmsSession.refresh_auth_token", MagicMock()):
            get_vms_session.cache_clear()
            session = get_vms_session(
                username="user",
                password="pass",
                endpoint="vms.example.com",
            )
        session.from_global_secret = True
        payload = session.dump_data()
        assert payload["from_global_secret"] is True

        with patch("vast_csi.session.VmsSession.refresh_auth_token", MagicMock()):
            get_vms_session.cache_clear()
            restored = VmsSession.load_data(payload)
        assert restored.from_global_secret is True
