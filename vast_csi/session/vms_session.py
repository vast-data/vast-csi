"""
VMS Session implementation for VAST CSI.

This module contains the main VmsSession class that manages
communication with VAST VMS API clusters.
"""

import hashlib
import threading
from requests.exceptions import ConnectionError

from vast_csi.common.bunch import Bunch

from ..csi_types import INVALID_ARGUMENT
from ..logging import logger
from ..exceptions import Abort, ApiError, LookupFieldError
from ..serialization_utils import SerializationMixin
from .base import RESTSession, get_vms_session, resolve_vms_ssl_trust
from .wait import wait_task as _wait_task

# Import resources to register them
from .resources import (
    Version, Plugin, ViewPolicy, View, QosPolicy, Tenant,
    S3LifecycleRule, Folder, VipPool, Quota, Snapshot, GlobalSnapshotStream,
    User, Volume, BlockHost, BlockHostMapping,
    ProtectionPolicy, ProtectedPath, Cluster
)


def validate_vms_endpoint(endpoint):
    """Return stripped host[:port]; reject empty values, path separators, and parent refs.

    Credentials ``endpoint`` must not contain ``/`` or ``\\`` (blocks schemes like
    ``https://…``, paths, and ``../`` traversal). Not a full DNS/IP grammar check.
    """
    if not isinstance(endpoint, str) or not (endpoint := endpoint.strip()):
        raise Abort(
            INVALID_ARGUMENT,
            "endpoint must be a non-empty host[:port] (no path separators)",
        )
    if any(sep in endpoint for sep in ("/", "\\")):
        raise Abort(
            INVALID_ARGUMENT,
            f"invalid endpoint {endpoint!r}: must be host[:port] "
            "(no path separators or parent references)",
        )
    return endpoint


class VmsSession(RESTSession, SerializationMixin):
    """
    Communication with vms cluster.
    Operations over vip pools, quotas, snapshots etc.
    """
    def __init__(self, config, username, password, token, tenant, endpoint, ssl_cert, cluster_name):
        super().__init__(config)
        self.username = username
        self.password = password
        self.token = token
        self.tenant = tenant
        self.endpoint = endpoint
        self.ssl_cert = ssl_cert
        self.cluster_name = cluster_name  # for serialization
        # True when credentials came from chart-mounted /opt/vms-auth (not volume secrets).
        self.from_global_secret = False
        self.base_url = f"https://{endpoint}/api"

        # Thread-safe locks for shared operations across gRPC workers
        self._token_refresh_lock = threading.RLock()
        self._token_refresh_cond = threading.Condition(self._token_refresh_lock)
        self._authorizing = False

        context = resolve_vms_ssl_trust(ssl_cert, config.ssl_verify)
        self.ssl_verify = config.ssl_verify
        self.pin_ssl_context(context)

        if self.token:
            self.headers["Authorization"] = f"Api-Token {self.token}"
        if self.tenant:
            self.headers["X-Tenant-Name"] = self.tenant
        if config.max_cache_control_seconds:
            self.headers["Cache-Control"] = f"max-age={config.max_cache_control_seconds}"

        # Sub resources
        self.versions = Version(self)
        self.plugins = Plugin(self)
        self.viewpolicies = ViewPolicy(self)
        self.views = View(self)
        self.quospolicies = QosPolicy(self)
        self.tenants = Tenant(self)
        self.s3lifecyclerules = S3LifecycleRule(self)
        self.folders = Folder(self)
        self.vippools = VipPool(self)
        self.quotas = Quota(self)
        self.snapshots = Snapshot(self)
        self.globalsnapstreams = GlobalSnapshotStream(self)
        self.users = User(self)
        self.volumes = Volume(self)
        self.blockhosts = BlockHost(self)
        self.blockhostmappings = BlockHostMapping(self)
        self.protectionpolicies = ProtectionPolicy(self)
        self.protectedpaths = ProtectedPath(self)
        self.clusters = Cluster(self)

    def __hash__(self):
        if self.token:
            key = f"{self.token}{self.endpoint}"
        else:
            key = f"{self.username}{self.password}{self.endpoint}"
        return int.from_bytes(hashlib.sha256(key.encode()).digest(), "big") % (2 ** 61 - 1)

    def __eq__(self, other):
        if not isinstance(other, VmsSession):
            return NotImplemented
        return hash(self) == hash(other)

    def __str__(self):
        return f"{self.__class__.__name__}[{self.endpoint}]"

    __repr__ = __str__

    def dump_data(self) -> object:
        return {
            "username": self.username,
            "password": self.password,
            "token": self.token,
            "tenant": self.tenant,
            "endpoint": self.endpoint,
            "ssl_cert": self.ssl_cert,
            "cluster_name": self.cluster_name,
            "from_global_secret": self.from_global_secret,
        }

    @staticmethod
    def load_data(data_fields: dict) -> "VmsSession":
        """
        Reconstruct an object from deserialized data fields.
        Args:
            data_fields: The result of unpickling the stored internal state.
        Returns:
            An instance of the VmsSession class.
        """
        data = dict(data_fields)
        # Legacy meta omit the flag; create() then infers from kwargs (username → not global).
        from_global_secret = data.pop("from_global_secret", None)
        session = get_vms_session(**data)
        if from_global_secret is not None:
            session.from_global_secret = bool(from_global_secret)
        return session

    @classmethod
    def create(cls, config, username, password, token, tenant, endpoint, ssl_cert, cluster_name):
        """
        Creates an instance of the session, initializing credentials based on provided arguments or configuration context.

        :param config: The configuration object containing credentials and settings.
        :param username: Optional; the username for authentication. If not provided, it will be sourced from the secret.
        :param password: Optional; the password for authentication. If not provided, it will be sourced from the secret.
        :param token: Optional; the token for authentication.
        :param tenant: Optional; the tenant name for tenant scoped authentication (tenant admin).
        :param endpoint: Optional; the endpoint URL. If not provided, it will be sourced from the secret or environment.
        :param ssl_cert: SSL certificate for secure connections.
        :param cluster_name: Optional; specifies the cluster name for multi-cluster authentication.

        The following behaviors apply:
        1. StorageClass Secret (Recommended): If `cluster_name` is not provided
           but username, password, and endpoint are passed as arguments,
           these are used as StorageClass-level credentials.

        2. Multi-Cluster Secret: If `cluster_name` is specified,
           credentials are pulled from a multi-cluster YAML configuration in the secret,
            where each top-level key represents a cluster.
            This secret should be mounted at `/opt/vms-auth/clusters`
            Example:
                ```
                cluster1:
                  username: user1
                  password: 111111
                  endpoint: clstr1.example.com
                cluster2:
                  token: xxxxxxxxxxxxxxxxxxxx
                  endpoint: clstr2.example.com
                  tenant: csi-tenant
                ```

        3. Global Secret (Deprecated): If neither `cluster_name` nor username/password arguments are provided,
         credentials are sourced from a global secret mounted at `/opt/vms-auth`.
          This global secret should contain `username` and `password` fields,
           with the `endpoint` provided via environment variables.
           Note: Using a global secret is deprecated; it is recommended to use StorageClass secrets.

        Returns:
            An initialized session object with SSL verification status logged.
        """
        from_global_secret = False
        if cluster_name:
            if not (cluster_auth_config := config.cluster_credentials.get(cluster_name)):
                raise LookupFieldError(field="cluster_name", tip="Make sure cluster name is present in secret.")
            username = cluster_auth_config.get("username")
            password = cluster_auth_config.get("password")
            token = cluster_auth_config.get("token")
            tenant = cluster_auth_config.get("tenant")
            endpoint = cluster_auth_config.endpoint
            # Creds always come from chart-mounted clusters file (/opt/vms-auth/clusters).
            from_global_secret = True
            config_source = f"multi-cluster auth configuration ({cluster_name=})"
        else:
            # The presence of the name ot token in the arguments already indicates
            # that we have a StorageClass scope secret at this point.
            # In other words, it's not a globally mounted secret. Other secret fields will be validated below.
            is_global = not (username or token)
            from_global_secret = is_global
            config_source = "mounted credentials (global secret)" if is_global else "StorageClass secret"
            if config.vms_credentials_store.exists() and is_global:
                username = config.vms_user
                password = config.vms_password
                token = config.vms_token
                tenant = config.vms_tenant
                endpoint = config.vms_host

        if not token:
            if not username:
                raise LookupFieldError(field="username", tip=f"Make sure username is present in {config_source}.")
            if not password:
                raise LookupFieldError(field="password", tip=f"Make sure password is present in {config_source}.")
        elif username or password:
            raise Exception("Provide either both 'username' and 'password', or a 'token', but not both.")
        if not endpoint:
            raise LookupFieldError(field="endpoint", tip=f"Make sure endpoint is present in {config_source}.")
        endpoint = validate_vms_endpoint(endpoint)
        session = cls(
            config=config,
            username=username,
            password=password,
            token=token,
            tenant=tenant,
            endpoint=endpoint,
            ssl_cert=ssl_cert,
            cluster_name=cluster_name,
        )
        session.from_global_secret = from_global_secret
        ssl_verification = "enabled" if session.ssl_verify else "disabled"
        tenant_scope = f" with tenant scope {tenant=}" if tenant else ""
        if not session.ssl_verify and session.ssl_cert:
            logger.warning(
                "ssl_cert is present but VMS SSL verification is disabled "
                "(verifySsl / X_CSI_ENABLE_VMS_SSL_VERIFICATION); "
                "certificate will be ignored"
            )
        logger.info(f"{session} has been instantiated from {config_source}{tenant_scope}. SSL verification {ssl_verification}.")
        return session

    def refresh_auth_token(self, stale=""):
        """
        Refreshes the authentication token.

        Thread-safe single-flight refresh: one HTTP call at a time. Callers pass
        ``stale`` as the Authorization value they observed when deciding to refresh
        (``""`` for empty-auth ensure). Under the lock, reuse only if a peer installed
        a non-empty header different from that value. Empty after a peer failure means
        take over and refresh — do not treat cleared header as success.
        """
        expected = stale or ""
        with self._token_refresh_lock:
            while self._authorizing:
                logger.info("Token refresh already in progress by another worker, waiting...")
                self._token_refresh_cond.wait()  # Releases lock and waits, re-acquires when signaled

            # Peer installed a real new token (not "" left by a failed refresh)
            current = self.headers.get("authorization") or ""
            if current and current != expected:
                logger.info("Token refresh completed by another worker, using existing token")
                return

            self._authorizing = True
            logger.info("Starting token refresh request to VMS")

            # Clear before refresh so waiters do not reuse a stale token if we fail
            self.headers["authorization"] = ""

        # Now make HTTP call without holding the lock
        try:
            resp = super(RESTSession, self).request(
                "POST", f"{self.base_url}/v1/token/", verify=self.ssl_verify, timeout=30,
                json={"username": self.username, "password": self.password}
            )
            resp.raise_for_status()
            token = resp.json()["access"]

            with self._token_refresh_lock:
                self.headers["authorization"] = f"Bearer {token}"
                logger.info("Successfully refreshed auth token from VMS")
        except ConnectionError as e:
            raise ApiError(
                response=Bunch(
                    status_code=None,
                    text=f"The vms on the designated host {self.config.vms_host!r} "
                         f"cannot be accessed. Please verify the specified endpoint. "
                         f"origin error: {e}"
                ))
        finally:
            # Clear authorizing flag and notify waiting workers
            with self._token_refresh_lock:
                self._authorizing = False
                self._token_refresh_cond.notify_all()  # Wake up all waiting workers

    def wait_task(
        self, task, latest=False, start_timeout=0, verbose=True, sleep=None, retry_key=None,
    ):
        return _wait_task(
            self, task,
            latest=latest,
            start_timeout=start_timeout,
            verbose=verbose,
            sleep=sleep,
            retry_key=retry_key,
        )
