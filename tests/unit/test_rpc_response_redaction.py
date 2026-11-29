# Copyright 2026 VAST Data Inc.
# All Rights Reserved.
import logging
from pprint import pformat
from unittest.mock import MagicMock, patch

import vast_csi.plugins.base as base_mod
from vast_csi.cosi_credentials import (
    SECRET_KEY_FIELD,
    credential_response,
)
from vast_csi.plugins.base import Instrumented, format_rpc_response_for_log
from vast_csi.plugins.cosi import CosiProvisioner
from vast_csi.proto import cosi_pb2

ACCESS_KEY = "ABCDEFGHIJKLMNOPQRST"
SECRET_KEY = "abcdefghijklmnopqrstuvwxyz0123456789ABCD"
ENDPOINT = "https://s3.example.com"
GRANT = "DriverGrantBucketAccess"


def test_format_grant_response_logs_only_account_id():
    resp = credential_response(ACCESS_KEY, SECRET_KEY, ENDPOINT)
    text = format_rpc_response_for_log(resp, GRANT)
    assert ACCESS_KEY in text
    assert "account_id" in text
    assert SECRET_KEY not in text
    assert SECRET_KEY_FIELD not in text
    assert "credentials" not in text
    assert ENDPOINT not in text
    assert resp.credentials["s3"].secrets[SECRET_KEY_FIELD] == SECRET_KEY


def test_format_other_methods_unchanged():
    resp = credential_response(ACCESS_KEY, SECRET_KEY, ENDPOINT)
    assert format_rpc_response_for_log(resp, "DriverCreateBucket") == pformat(resp)
    assert format_rpc_response_for_log(resp) == pformat(resp)


def test_driver_grant_bucket_access_log_omits_secret_key(caplog):
    """Instrumented wrapper must not INFO-log S3 secret keys from grant responses."""
    secret = SECRET_KEY
    resp = credential_response(ACCESS_KEY, secret, ENDPOINT)
    provisioner = CosiProvisioner()
    wrapped = Instrumented.logged(CosiProvisioner.DriverGrantBucketAccess)
    request = cosi_pb2.DriverGrantBucketAccessRequest(
        bucket_id=f"bucket@1@{ENDPOINT}",
        name="ba-1",
    )
    context = MagicMock()
    context.peer.return_value = "ipv4:127.0.0.1:1"

    with patch.object(base_mod, "CONF", MagicMock(static_provisioning=False, metrics_enabled=False)), \
         patch.object(provisioner, "resolve_secrets", return_value={"endpoint": "vms"}), \
         patch.object(base_mod, "instantiate_session_from_secret", return_value=MagicMock()), \
         patch(
             "vast_csi.plugins.cosi.grant_bucket_access",
             return_value=resp,
         ):
        with caplog.at_level(logging.INFO, logger="vast-csi"):
            out = wrapped(provisioner, request, context)

    assert out.credentials["s3"].secrets[SECRET_KEY_FIELD] == secret
    assert secret not in caplog.text
    assert ACCESS_KEY in caplog.text
    assert "DriverGrantBucketAccess" in caplog.text
    assert "credentials" not in caplog.text
