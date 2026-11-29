# Copyright 2026 VAST Data Inc.
# All Rights Reserved.
"""Empty account_id revoke must be success no-op (no owner key wipe)."""
from unittest.mock import MagicMock

from vast_csi.cosi_credentials import revoke_bucket_access


def test_revoke_empty_account_id_noop_does_not_list_or_delete_keys():
    vms = MagicMock()
    vms.views.one.return_value = None
    user = MagicMock(id=42)
    vms.users.one.return_value = user

    resp = revoke_bucket_access(
        vms, bucket_name="bucket-a", account_id=None, tenant_id="1"
    )

    assert resp is not None
    vms.views.one.assert_not_called()
    vms.users.one.assert_not_called()
    vms.users.list_access_keys.assert_not_called()
    vms.users.delete_access_key.assert_not_called()


def test_revoke_empty_string_account_id_noop():
    vms = MagicMock()
    resp = revoke_bucket_access(
        vms, bucket_name="bucket-a", account_id="", tenant_id="1"
    )
    assert resp is not None
    vms.users.delete_access_key.assert_not_called()


def test_revoke_with_account_id_deletes_that_key():
    vms = MagicMock()
    vms.views.one.return_value = None
    user = MagicMock(id=7)
    vms.users.one.return_value = user

    revoke_bucket_access(
        vms, bucket_name="bucket-a", account_id="AKIAEXAMPLEKEY12345", tenant_id="1"
    )

    vms.users.delete_access_key.assert_called_once_with(
        7, "AKIAEXAMPLEKEY12345", tenant_id="1"
    )
