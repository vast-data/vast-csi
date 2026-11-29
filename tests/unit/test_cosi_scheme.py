import grpc
import pytest
from unittest.mock import MagicMock, patch

from vast_csi.common.bunch import Bunch

from vast_csi.builders.cosi import (
    CreateBucketParams,
    build_bucket_endpoint_id,
    parse_create_bucket_params,
)
from vast_csi.exceptions import Abort


def _base_params(**overrides):
    params = {
        "root_export": "/buckets",
        "vip_pool_name": "vippool-1",
    }
    params.update(overrides)
    return params


class TestCreateBucketScheme:
    def test_defaults_to_https_when_omitted(self):
        params = parse_create_bucket_params("bucket", _base_params())
        assert params.scheme == "https"

    def test_empty_string_defaults_to_https(self):
        params = parse_create_bucket_params("bucket", _base_params(scheme=""))
        assert params.scheme == "https"

    def test_dataclass_default_is_https(self):
        assert CreateBucketParams(root_export="/buckets").scheme == "https"

    def test_normalizes_case_and_whitespace(self):
        params = parse_create_bucket_params("bucket", _base_params(scheme=" HTTPS "))
        assert params.scheme == "https"

    def test_rejects_invalid_scheme(self):
        with pytest.raises(Abort) as ctx:
            parse_create_bucket_params("bucket", _base_params(scheme="ftp"))
        assert ctx.value.code == grpc.StatusCode.INVALID_ARGUMENT
        assert "scheme" in ctx.value.message

    def test_warns_when_http_chosen(self):
        with patch("vast_csi.builders.cosi.logger.warning") as warn:
            params = parse_create_bucket_params(
                "bucket", _base_params(scheme="http")
            )
        assert params.scheme == "http"
        warn.assert_called_once()
        assert "cleartext" in warn.call_args.args[0]

    def test_no_warning_for_https(self):
        with patch("vast_csi.builders.cosi.logger.warning") as warn:
            params = parse_create_bucket_params(
                "bucket", _base_params(scheme="https")
            )
        assert params.scheme == "https"
        warn.assert_not_called()

    def test_endpoint_id_uses_https_port(self):
        session = MagicMock()
        session.vippools.get_vip.return_value = "10.1.2.3"
        view = Bunch(tenant_id=7)
        params = CreateBucketParams(
            root_export="/buckets", vip_pool_name="vippool-1", scheme="https"
        )
        assert (
            build_bucket_endpoint_id(session, "bkt", view, params)
            == "bkt@7@https://10.1.2.3:443"
        )

    def test_endpoint_id_uses_http_port(self):
        session = MagicMock()
        session.vippools.get_vip.return_value = "10.1.2.3"
        view = Bunch(tenant_id=7)
        params = CreateBucketParams(
            root_export="/buckets", vip_pool_name="vippool-1", scheme="http"
        )
        assert (
            build_bucket_endpoint_id(session, "bkt", view, params)
            == "bkt@7@http://10.1.2.3:80"
        )
