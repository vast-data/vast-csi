"""
Base session classes and utilities for VAST CSI VMS communication.

This module contains the core RESTSession implementation, decorators,
and helper functions for session management.
"""

import os
import re
import json
import inspect
import logging
import ssl
import requests
from types import FunctionType
from functools import wraps
from pprint import pformat
from requests import cookies
from requests.adapters import HTTPAdapter
from requests.utils import default_user_agent
import tenacity

from vast_csi.common.bunch import Bunch
from vast_csi.common.semver import SemVer
from vast_csi.common.caching import locking_cache
from vast_csi.common.resilience import Retry

from ..logging import logger
from ..configuration import Config
from ..exceptions import ApiError, OperationNotSupported, LookupFieldError
from ..serialization_utils import SerializationMixin

# Chart CA Secret mounts here as ca-certificates.crt (read-only /etc/ssl/certs).
_MOUNTED_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"


class ApiVersion:
    """Decorator factory for API version specification."""
    
    VALID_VERSION_PATTERN = re.compile(r"^v\d+$")  # Matches "v" followed by one or more digits

    def __getattr__(self, ver):
        if not self.VALID_VERSION_PATTERN.match(ver):
            raise ValueError(
                f"Invalid API version: {ver}. Must match pattern '{self.VALID_VERSION_PATTERN.pattern}'"
            )

        def dec(target):
            if isinstance(target, FunctionType):
                return self._decorate_function(target, ver)
            elif isinstance(target, type):
                return self._decorate_class(target, ver)
            else:
                raise TypeError(f"Unsupported target type: {type(target).__name__}")

        return dec

    def _decorate_function(self, func, ver):
        """Decorate a function by injecting the `api_ver` argument."""
        @wraps(func)
        def wrapper(*args, **kwargs):
            sig = inspect.signature(func)
            if "api_ver" in sig.parameters:
                kwargs["api_ver"] = ver  # Add `api_ver` to kwargs if it exists in parameters
            elif any(param.kind == inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()):
                kwargs["api_ver"] = ver  # Inject `api_ver` into `**kwargs` if available

            return func(*args, **kwargs)
        return wrapper

    def _decorate_class(self, cls, ver):
        """Decorate all methods of a class, including inherited ones."""
        for attr_name, attr_val in inspect.getmembers(cls, predicate=callable):
            if attr_name.startswith("_"):
                continue
            if isinstance(attr_val, FunctionType):
                decorated_method = self._decorate_function(attr_val, ver)
                setattr(cls, attr_name, decorated_method)
        return cls


# Global API version decorator instance
apiver = ApiVersion()


def requisite(semver: str, operation: str = None, ignore: bool = False):
    """
    Use this decorator to indicate the minimum required version of the VAST cluster
     for invoking the API that is being decorated.
    Decorator works in two modes:
    1. When ignore == False and version mismatch detected then `OperationNotSupported` exception will be thrown
    2. When ignore == True and version mismatch detected then method decorated method execution never happened
    """
    required_version = SemVer.loads_fuzzy(semver)

    def dec(fn):

        def _args_wrapper(self, *args, **kwargs):

            sw_version = self.session.versions.get_sw_version()
            if sw_version < required_version:
                if ignore:
                    return
                raise OperationNotSupported(
                    op=operation or fn.__name__,
                    required_version=required_version.dumps(),
                    current_version=sw_version.dumps(),
                    tip="Upgrade VAST cluster or adjust CSI driver settings to avoid unsupported operations"
                )
            return fn(self, *args, **kwargs)

        return _args_wrapper

    return dec


class CannotUseTrashAPI(OperationNotSupported):
    """Exception raised when trash API cannot be used."""
    template = "Cannot delete folder via VMS: {reason}"


def instantiate_session_from_secret(secret_kwargs: dict, key_prefix: tuple = ("",)):
    """
    Instantiate a VMS session from secret parameters with prefix fallback support.

    Args:
        secret_kwargs: Dictionary of secret parameters
        key_prefix: Tuple of prefixes to try in order. For example:
                    ("src_", "") will try "src_username" first, then "username"
                    ("secondary_",) will only try "secondary_username"
                    ("",) (default) will only try "username"

    Returns:
        VmsSession instance

    Raises:
        LookupFieldError: If session cannot be instantiated with any of the prefixes
    """
    vms_session_args = inspect.signature(get_vms_session).parameters.keys()

    # Try each prefix in order
    last_error = None
    for prefix in key_prefix:
        try:
            session_kwargs = {k: secret_kwargs.get(prefix + k) for k in vms_session_args}
            return get_vms_session(**session_kwargs)
        except LookupFieldError as e:
            last_error = e
            # Continue to try next prefix
            continue

    # All prefixes failed, raise the last error
    if last_error:
        raise last_error
    else:
        raise LookupFieldError(field="session from secret prefixes")


@locking_cache
def get_vms_session(username=None, password=None, token=None, tenant=None, endpoint=None, ssl_cert=None, cluster_name=None):
    """
    Factory function to create and cache VMS sessions.
    
    Returns either a real VmsSession or TestVmsSession based on configuration.
    """
    # Import here to avoid circular dependency
    from .vms_session import VmsSession
    from .test_session import TestVmsSession
    
    config = Config()
    session_cls = TestVmsSession if config.mock_vast else VmsSession
    return session_cls.create(
        config=config, username=username, password=password, token=token,
        tenant=tenant, endpoint=endpoint, ssl_cert=ssl_cert, cluster_name=cluster_name,
    )


class PinnedSSLContextAdapter(HTTPAdapter):
    """Reuse a single SSLContext for every connection in the pool."""

    def __init__(self, ssl_context, **kwargs):
        self._ssl_context = ssl_context
        super().__init__(**kwargs)

    def init_poolmanager(self, *args, **kwargs):
        kwargs["ssl_context"] = self._ssl_context
        return super().init_poolmanager(*args, **kwargs)

    def proxy_manager_for(self, *args, **kwargs):
        kwargs["ssl_context"] = self._ssl_context
        return super().proxy_manager_for(*args, **kwargs)

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host_params, pool_kwargs = super().build_connection_pool_key_attributes(
            request, verify, cert
        )
        pool_kwargs["ssl_context"] = self._ssl_context
        pool_kwargs["cert_reqs"] = self._ssl_context.verify_mode
        pool_kwargs.pop("ca_certs", None)
        pool_kwargs.pop("ca_cert_dir", None)
        return host_params, pool_kwargs

    def cert_verify(self, conn, url, verify, cert):
        """Keep server verification in the pinned context.

        Requests normally translates ``verify`` back into CA paths on every
        request. Only let it process an optional client certificate, then restore
        the server-verification policy already encoded in the shared context.
        """
        if cert:
            super().cert_verify(conn, url, False, cert)
        conn.cert_reqs = self._ssl_context.verify_mode
        conn.ca_certs = None
        conn.ca_cert_dir = None


def build_ssl_context(*, disabled=False, cafile=None, cadata=None):
    """Build one SSLContext. At most one of disabled/cafile/cadata; none → system trust."""
    if disabled:
        if cafile is not None or cadata is not None:
            raise ValueError("disabled cannot combine with cafile/cadata")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    if cafile is not None and cadata is not None:
        raise ValueError("cafile and cadata are mutually exclusive")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if cadata is not None:
        context.load_verify_locations(cadata=cadata)
    elif cafile is not None:
        context.load_verify_locations(cafile=cafile)
    else:
        context.load_default_certs()
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = True
    return context


def resolve_vms_ssl_trust(ssl_cert, ssl_verify_enabled):
    """Return an SSLContext for VMS HTTPS without writing CA material to disk.

    ``ssl_verify_enabled`` is the master switch. When off, return a disabled
    context (any ``ssl_cert`` is ignored — caller may warn). When on, prefer
    StorageClass ``ssl_cert`` as cadata, else the mounted chart CA if present,
    else the OS default trust store. The pin owns trust; requests ``verify=``
    is a bool from config, not this context's paths.
    """
    if not ssl_verify_enabled:
        return build_ssl_context(disabled=True)
    if ssl_cert:
        return build_ssl_context(cadata=ssl_cert)
    if os.path.isfile(_MOUNTED_CA_BUNDLE) and os.access(_MOUNTED_CA_BUNDLE, os.R_OK):
        return build_ssl_context(cafile=_MOUNTED_CA_BUNDLE)
    return build_ssl_context()


class NoCookiesJar(cookies.RequestsCookieJar):
    """Cookie jar that doesn't actually store cookies."""
    
    def set(self, name, value, **kwargs):
        return None

    def set_cookie(self, cookie, *args, **kwargs):
        return


class RESTSession(requests.Session):
    """
    Base REST session for HTTP communication with VAST VMS API.
    
    This class extends requests.Session with:
    - Automatic token refresh
    - Request logging
    - Error handling
    - Usage reporting
    """
    
    def __init__(self, config):
        super().__init__()
        self.config = config
        self.cookies = NoCookiesJar()
        self.headers["Accept"] = "application/json"
        self.headers["Content-Type"] = "application/json"
        self.headers["User-Agent"] = f"VastCSI/{config.plugin_version}.{config.ci_pipe}.{config.git_commit[:10]} ({config._mode.capitalize()}) {default_user_agent()}"
        self.headers['authorization'] = ""  # will be set on first request

    def pin_ssl_context(self, context):
        """Serve every HTTPS connection from the given SSLContext."""
        self.mount("https://", PinnedSSLContextAdapter(context))

    @tenacity.retry(
        retry=tenacity.retry_if_exception_type(Retry),
        stop=tenacity.stop_after_attempt(4),
        wait=tenacity.wait_fixed(1),
        before_sleep=tenacity.before_sleep_log(logger, logging.WARNING),
        reraise=True,
    )
    def request(self, verb, api_method, *args, params=None, log_result=True, api_ver=None, **kwargs):
        auth = self.headers.get("authorization") or ""
        if not auth:
            # Ensure auth: reuse if a peer filled the header after our empty check
            self.refresh_auth_token(stale=auth)

        verb = verb.upper()
        api_method = api_method.strip("/")
        api_ver = api_ver or "v1"
        # If api_method already starts with the api version (e.g. "v1/snapshots/..."),
        # don't prepend it again — this happens with pagination URLs.
        if api_method.startswith(f"{api_ver}/"):
            api_method = api_method[len(api_ver) + 1:]  # strip "vN/"
        base_url = f"{self.base_url}/{api_ver}"
        url = [base_url, api_method]
        url.extend(args)
        url += [""]  # ensures a '/' at the end
        url = "/".join(str(p) for p in url)
        if "data" in kwargs:
            kwargs["data"] = json.dumps(kwargs["data"])

        request_lines = [f">>> [{verb}] {url}"]
        if params or kwargs:
            if log_result:
                request_lines.extend(pformat(dict(kwargs, params=params)).splitlines())
            else:
                request_lines.append("*** request payload is hidden ***")
        logger.info("\n    ".join(request_lines))

        kwargs.setdefault("timeout", self.config.timeout)

        # Snapshot before send: on 403, compare against what *this* call used — not a
        # peer-updated header (reading after 403 would set stale==current and re-refresh).
        auth_sent = self.headers.get("authorization") or ""
        ret = super().request(
            verb, url, verify=self.ssl_verify, params=params, **kwargs
        )
        if not self.token and ret.status_code == 403:
            self.refresh_auth_token(stale=auth_sent)
            raise Retry("refresh token")

        if ret.status_code in (400, 503):
            raise ApiError(response=ret)
        ret.raise_for_status()

        response_lines = [f"<<< [{verb}] {url}"]
        if ret.content:
            ret = Bunch.from_dict(ret.json())
            if log_result:
                response_lines.extend(pformat(ret).splitlines())
            else:
                size = len(ret) if isinstance(ret, (dict, tuple, list, str)) else '-'
                response_lines.append(f"{type(ret).__name__}[{size}]")
        else:
            ret = None
        logger.info("\n    ".join(response_lines))
        logger.info(f"--- [{verb}] {url}: Done")
        
        # Opportunistically send usage stats after successful requests
        if not self.config.disable_usage_stats and not url.endswith('/plugins/usage/'):
            self.plugins.usage_report()
        
        return ret

    def __getattr__(self, attr):
        if attr.startswith("_"):
            raise AttributeError(attr)

        def func(*args, log_result=True, **params):
            return self.request("get", attr, *args, params=params, log_result=log_result)

        func.__name__ = attr
        func.__qualname__ = f"{self.__class__.__qualname__}.{attr}"
        setattr(self, attr, func)
        return func
