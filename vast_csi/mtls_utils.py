"""mTLS credentials for NFS mount authentication using kernel keyring."""

import configparser
import subprocess
import re
from typing import Optional

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.backends import default_backend

from keyctl import KeyctlWrapper

from vast_csi.common.timing import wait
from vast_csi.common.exceptions import TimeoutException
from vast_csi.logging import logger
from vast_csi.exceptions import LookupFieldError, XprtsecValidationError
from vast_csi.serialization_utils import SerializationMixin
from vast_csi.configuration import Config
from vast_csi.utils import is_ver_nfs4_present


# Official NFS client keyring (kernel-created on newer kernels). /proc/keys shows
# "keyring   .nfs: <n|empty>" — the trailing ": …" is the key count, not part of the name.
# Userspace cannot create leading-dot keyrings (EPERM); use the VAST-owned fallback then.
# Host/non-override tlshd uses `.nfs`. ConfigMap/Secret overrides list keyrings=vastcsi.
NFS_KEYRING_NAME = ".nfs"
NFS_KEYRING_FALLBACK_NAME = "vastcsi"

# Per-volume key prefixes for mTLS credentials
MTLS_CERT_KEY_PREFIX = "vast-client-cert-"
MTLS_PRIVKEY_KEY_PREFIX = "vast-client-privkey-"

# Valid xprtsec values for NFS transport security
VALID_XPRTSEC_VALUES = ("", "tls", "mtls")

# tlshd config, mounted from the ConfigMap when overrides are configured.
TLSHD_CONF = "/etc/tlshd.conf"

# Seconds to wait for tlshd/sidecar to create the NFS keyring before creating it.
NFS_KEYRING_WAIT_TIMEOUT = 30


def get_xprtsec_from_mount_options(mount_options: str) -> str:
    """
    Extract and validate xprtsec value from mount options.
    
    Args:
        mount_options: Comma-separated mount options string or list
        
    Returns:
        xprtsec value ("tls", "mtls") or empty string if not specified
        
    Raises:
        XprtsecValidationError: If xprtsec value is not "", "tls", or "mtls"
    """
    if not mount_options:
        return ""
    # Handle both comma-separated string and list inputs
    if isinstance(mount_options, str):
        options = mount_options.split(",")
    else:
        options = list(mount_options) if not isinstance(mount_options, list) else mount_options
    for opt in options:
        name, _, value = opt.partition("=")
        if name == "xprtsec":
            if value not in VALID_XPRTSEC_VALUES:
                raise XprtsecValidationError(
                    f"Invalid xprtsec value: {value!r}. Must be one of {VALID_XPRTSEC_VALUES}"
                )
            return value
    return ""


def _link_keyring_to_session(keyring_id: int) -> None:
    """Link the keyring into our session so keys in it are reachable by name."""
    try:
        subprocess.run(
            ["keyctl", "link", hex(keyring_id), "@s"],
            capture_output=True,
            check=True,
            text=True,
        )
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"Failed to link NFS keyring {hex(keyring_id)} to the session "
            f"keyring: {(e.stderr or '').strip() or e}"
        )
    logger.debug(f"Linked NFS keyring {hex(keyring_id)} to session keyring")


def _create_nfs_keyring() -> int:
    """Create the userspace NFS keyring (leading-dot names are not allowed)."""
    # `keyctl newring` creates a keyring; `keyctl add keyring …` is invalid syntax.
    proc = subprocess.run(
        ["keyctl", "newring", NFS_KEYRING_FALLBACK_NAME, "@s"],
        capture_output=True,
        check=True,
        text=True,
    )
    keyring_id = int(proc.stdout.strip())
    logger.info(
        f"Created {NFS_KEYRING_FALLBACK_NAME} keyring: {hex(keyring_id)}"
    )
    # newring already links into @s; set perms so tlshd can use linked keys.
    try:
        subprocess.run(
            ["keyctl", "setperm", str(keyring_id), "0x3f3f0000"],
            capture_output=True,
            check=True,
            text=True,
        )
    except subprocess.CalledProcessError as e:
        raise RuntimeError(
            f"Failed to set permissions on NFS keyring {hex(keyring_id)}: "
            f"{(e.stderr or '').strip() or e}. tlshd could not read credentials "
            "from a keyring with default permissions"
        )
    return keyring_id


def ensure_nfs_keyring_id(
    wait_timeout: float = NFS_KEYRING_WAIT_TIMEOUT,
    *,
    create: bool = True,
) -> Optional[int]:
    """Return the keyring ID where NFS mTLS certs are stored.

    With node.nfsServices.tlshd ConfigMap/Secret overrides, use only
    ``vastcsi`` (matching ``keyrings=vastcsi`` in tlshd.conf). Otherwise prefer
    kernel ``.nfs`` so host/non-override setups keep working, then ``vastcsi``.

    Optionally waits, then creates userspace ``vastcsi`` if still missing and
    ``create`` is true.
    """
    names = (
        (NFS_KEYRING_FALLBACK_NAME,)
        if Config().tlshd_overrides
        else (NFS_KEYRING_NAME, NFS_KEYRING_FALLBACK_NAME)
    )

    def lookup() -> Optional[int]:
        try:
            with open("/proc/keys", "r") as f:
                keys_content = f.read()
        except IOError as e:
            raise RuntimeError(f"Failed to read /proc/keys: {e}")

        for name in names:
            pattern = rf"keyring\s+{re.escape(name)}:"
            for line in keys_content.splitlines():
                if "keyring" in line and re.search(pattern, line):
                    match = re.match(r"^([0-9a-f]+)\s+", line)
                    if match:
                        keyring_id = int(match.group(1), 16)
                        logger.debug(
                            f"Found NFS keyring {name!r}: {hex(keyring_id)}"
                        )
                        return keyring_id
        return None

    keyring_id = lookup()
    if keyring_id is None and wait_timeout > 0:
        try:
            wait(
                wait_timeout,
                lambda: lookup() is not None,
                sleep=0.5,
                message=f"waiting for NFS keyring ({'/'.join(names)})",
            )
            keyring_id = lookup()
        except TimeoutException:
            keyring_id = None

    if keyring_id is not None:
        _link_keyring_to_session(keyring_id)
        return keyring_id

    if not create:
        return None

    logger.warning(
        f"NFS keyring not found after {wait_timeout}s; "
        f"creating {NFS_KEYRING_FALLBACK_NAME} keyring"
    )
    return _create_nfs_keyring()


def validate_tlshd_keyrings(path: str = TLSHD_CONF) -> None:
    """Check that a mounted tlshd.conf points tlshd at the ring we load certs into.

    The driver loads client certs into one fixed ring, so a `keyrings=` list
    that omits it is a typo that would otherwise surface as a mount failure
    with nothing pointing back at the ConfigMap.

    Raises:
        RuntimeError: If the file is unreadable, or lists other keyrings only
    """
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    try:
        parsed = parser.read(path)
    except (configparser.Error, OSError) as e:
        raise RuntimeError(f"cannot parse {path}: {e}")
    if not parsed:
        raise RuntimeError(
            f"{path} is missing, but ConfigMap/Secret overrides are "
            "configured; check node.nfsServices.tlshd.configMap"
        )

    configured = parser.get("authenticate", "keyrings", fallback="")
    # ktls-utils accepts a list here; tolerate either separator.
    keyrings = [name.strip() for name in re.split(r"[;,]", configured) if name.strip()]
    if NFS_KEYRING_FALLBACK_NAME not in keyrings:
        raise RuntimeError(
            f"{path} has keyrings={configured!r}, which does not include "
            f"{NFS_KEYRING_FALLBACK_NAME!r}. The driver loads NFS client certs "
            f"into {NFS_KEYRING_FALLBACK_NAME!r}, so tlshd would not find them. "
            f"Set keyrings={NFS_KEYRING_FALLBACK_NAME} in the tlshd ConfigMap"
        )


def pem_to_der(pem_content: str) -> bytes:
    """Convert PEM format certificate/key to DER format."""

    pem_bytes = pem_content.encode()

    # Try to load as certificate
    if "BEGIN CERTIFICATE" in pem_content:
        cert = x509.load_pem_x509_certificate(pem_bytes, default_backend())
        return cert.public_bytes(serialization.Encoding.DER)

    # Try to load as private key
    elif "BEGIN PRIVATE KEY" in pem_content or "BEGIN RSA PRIVATE KEY" in pem_content:
        private_key = serialization.load_pem_private_key(
            pem_bytes, password=None, backend=default_backend()
        )
        return private_key.private_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )

    else:
        raise ValueError(
            "Invalid PEM content - must contain certificate or private key"
        )


def load_pem_to_keyring(pem_content: str, key_name: str) -> int:
    """
    Load PEM content (certificate or private key) into the .nfs: kernel keyring.
    
    This function loads credentials into the official NFS keyring (.nfs:) that is
    created by tlshd. The kernel NFS client looks for certs in this keyring when
    using cert_serial/privkey_serial mount options.
    
    Reuses existing key if already loaded.
    To refresh credentials, unstage and restage the volume (delete and recreate the pod).

    Args:
        pem_content: PEM formatted certificate or private key
        key_name: Name for the key in the keyring (e.g., "nfs-client-cert")

    Returns:
        int: Key serial ID for use in mount options
    """
    if key_serial := search_in_keyring(key_name):
        logger.debug(
            f"Reusing existing key '{key_name}' from keyring: serial={key_serial}"
        )
        return key_serial

    # Sidecar / wait_registered already waited for the keyring; create immediately if missing.
    keyring_id = ensure_nfs_keyring_id(wait_timeout=0)
    if keyring_id is None:
        raise RuntimeError("Could not obtain an NFS keyring for mTLS credentials")

    # Convert PEM to DER (binary format)
    der_content = pem_to_der(pem_content)

    # Add binary DER data to keyring by piping directly to keyctl padd
    #
    # NOTE: We cannot use KeyctlWrapper.add_key() directly because:
    # - DER certificates/keys are binary data (bytes)
    # - KeyctlWrapper._system() uses text=True in subprocess.Popen
    # - text=True tries to decode binary data as UTF-8, which fails
    proc = subprocess.Popen(
        ["keyctl", "padd", "user", key_name, hex(keyring_id)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout, stderr = proc.communicate(input=der_content)

    if proc.returncode != 0:
        raise RuntimeError(
            f"Failed to add key '{key_name}' to NFS keyring {hex(keyring_id)}: {stderr.decode('utf-8', errors='replace')}"
        )

    key_serial = int(stdout.decode().strip())

    # Set permissions to allow NFS client and tlshd to access (0x3f3f0000)
    keyctl = KeyctlWrapper(keyring=str(keyring_id))
    keyctl._system(["keyctl", "setperm", str(key_serial), "0x3f3f0000"])

    logger.info(
        f"Loaded '{key_name}' into NFS keyring {hex(keyring_id)}: serial={key_serial}"
    )
    return key_serial


def search_in_keyring(key_name: str) -> Optional[int]:
    """
    Search for a key in the .nfs: kernel keyring by name.

    Args:
        key_name: Name of the key to search for

    Returns:
        Key serial number if found, None otherwise
    """
    keyring_id = ensure_nfs_keyring_id(wait_timeout=0, create=False)
    if keyring_id is None:
        # NFS keyring doesn't exist
        return None

    try:
        # Search for key serial without reading its data
        proc = subprocess.run(
            ["keyctl", "search", hex(keyring_id), "user", key_name],
            capture_output=True,
            check=True,
            text=True,
        )
        key_serial = int(proc.stdout.strip())
        logger.debug(f"Found existing key '{key_name}' in NFS keyring {hex(keyring_id)}: serial={key_serial}")
        return key_serial
    except subprocess.CalledProcessError:
        # Key doesn't exist
        logger.debug(f"Key '{key_name}' not found in NFS keyring {hex(keyring_id)}")
        return None


def delete_from_keyring(key_name: str) -> None:
    """
    Delete a key from the .nfs: kernel keyring by name.
    Idempotent: succeeds silently if the key doesn't exist.

    Args:
        key_name: Name of the key to delete from the keyring
    """
    key_serial = search_in_keyring(key_name)

    if key_serial is None:
        logger.debug(f"Key '{key_name}' not found in keyring or already deleted")
        return

    try:
        subprocess.run(
            ["keyctl", "unlink", str(key_serial)],
            capture_output=True,
            check=True,
        )
        logger.info(f"Deleted '{key_name}' from NFS keyring")
    except subprocess.CalledProcessError as e:
        logger.debug(f"Key '{key_name}' was already deleted or unlink failed: {e}")


def load_mtls_credentials(cert_pem: str, privkey_pem: str, volume_id: str) -> tuple:
    """
    Load mTLS certificate and private key into the .nfs: kernel keyring.

    Args:
        cert_pem: PEM formatted client certificate
        privkey_pem: PEM formatted private key
        volume_id: Volume ID for unique key naming

    Returns:
        tuple: (cert_serial, privkey_serial) for use in mount options
    """
    cert_key_name = f"{MTLS_CERT_KEY_PREFIX}{volume_id}"
    privkey_key_name = f"{MTLS_PRIVKEY_KEY_PREFIX}{volume_id}"
    
    cert_serial = load_pem_to_keyring(cert_pem, cert_key_name)
    privkey_serial = load_pem_to_keyring(privkey_pem, privkey_key_name)
    return cert_serial, privkey_serial


def delete_mtls_credentials(volume_id: str) -> None:
    """
    Delete mTLS certificate and private key from the .nfs: kernel keyring.

    Args:
        volume_id: Volume ID for unique key naming
    """
    cert_key_name = f"{MTLS_CERT_KEY_PREFIX}{volume_id}"
    privkey_key_name = f"{MTLS_PRIVKEY_KEY_PREFIX}{volume_id}"
    
    delete_from_keyring(cert_key_name)
    delete_from_keyring(privkey_key_name)


def validate_xprtsec_view_policy(view_policy_obj, xprtsec: str, is_nfs4: bool = False) -> None:
    """
    Validate that view policy TLS settings are compatible with the requested xprtsec mode.

    Clients can provide more security than the server requires, but not less.

    Valid combinations:
    +---------------------+-------------+-----------------------------+--------------------------------+
    |                     | tls=allow   | tls=enforce, mtls=allow     | tls=enforce, mtls=enforce      |
    +---------------------+-------------+-----------------------------+--------------------------------+
    | no xprtsec          | Allow       | Deny                        | Deny                           |
    | xprtsec=tls         | Allow       | Allow                       | Deny                           |
    | xprtsec=mtls        | N/A*        | Allow                       | Allow                          |
    +---------------------+-------------+-----------------------------+--------------------------------+

    * N/A: Server is not configured for TLS. Mount will fail at runtime.

    Raises:
        XprtsecValidationError: If the client provides less security than the server requires
    """
    policy_name = getattr(view_policy_obj, 'name', 'unknown')
    enforce_tls = getattr(view_policy_obj, 'nfs_enforce_tls', False)
    enforce_tls_relaxed = getattr(view_policy_obj, 'nfs_enforce_tls_relaxed', False)
    enforce_mtls = getattr(view_policy_obj, 'nfs_enforce_mtls', False)

    if not xprtsec:
        if enforce_tls:
            raise XprtsecValidationError(
                f"View policy '{policy_name}' has nfs_enforce_tls=True, "
                f"but xprtsec is not set. Plain NFS is not allowed. "
                f"Set xprtsec='tls' or 'mtls' in StorageClass mountOptions."
            )
        if enforce_mtls:
            raise XprtsecValidationError(
                f"View policy '{policy_name}' has nfs_enforce_mtls=True, "
                f"but xprtsec is not set. Plain NFS is not allowed. "
                f"Set xprtsec='mtls' in StorageClass mountOptions."
            )
        return

    if xprtsec == "tls":
        if enforce_tls and not is_nfs4 and not enforce_tls_relaxed:
            raise XprtsecValidationError(
                f"View policy '{policy_name}' has nfs_enforce_tls_relaxed=False, "
                f"but xprtsec='tls' with NFSv3 requires nfs_enforce_tls_relaxed=True "
                f"to allow NLM/NSM/MOUNT protocols."
            )
        if enforce_mtls:
            raise XprtsecValidationError(
                f"View policy '{policy_name}' has nfs_enforce_mtls=True. "
                f"xprtsec='tls' is not sufficient; use xprtsec='mtls' instead."
            )
        return

    if xprtsec == "mtls":
        if enforce_tls and not is_nfs4 and not enforce_tls_relaxed:
            raise XprtsecValidationError(
                f"View policy '{policy_name}' has nfs_enforce_tls_relaxed=False, "
                f"but xprtsec='mtls' with NFSv3 requires nfs_enforce_tls_relaxed=True "
                f"to allow NLM/NSM/MOUNT protocols."
            )
        return


def validate_xprtsec_settings(mount_options: str, vms_session, view_policy: str) -> None:
    """
    Validate xprtsec settings against view policy.

    Extracts xprtsec and NFS version from mount_options and validates that the view policy
    TLS settings are compatible.
    """
    if not view_policy:
        return

    xprtsec = get_xprtsec_from_mount_options(mount_options)
    is_nfs4 = is_ver_nfs4_present(mount_options)
    view_policy_obj = vms_session.viewpolicies.one(name=view_policy, fail_if_missing=True)
    validate_xprtsec_view_policy(view_policy_obj, xprtsec or "", is_nfs4=is_nfs4)


def get_mtls_manager(
    mtls_client_cert: str = None,
    mtls_client_privkey: str = None,
    mount_flags: str = "",
    cluster_name: str = None,
) -> "MtlsManager":
    """
    Factory function to create an MtlsManager instance.
    """
    config = Config()
    xprtsec = get_xprtsec_from_mount_options(mount_flags)

    return MtlsManager.create(
        config=config,
        mtls_client_cert=mtls_client_cert,
        mtls_client_privkey=mtls_client_privkey,
        xprtsec=xprtsec,
        cluster_name=cluster_name,
    )


class MtlsManager(SerializationMixin):
    """Manages mTLS credentials and kernel keyring operations for NFS mount authentication."""

    def __init__(
        self,
        mtls_client_cert: str = None,
        mtls_client_privkey: str = None,
        xprtsec: str = "",
    ):
        self.mtls_client_cert = mtls_client_cert
        self.mtls_client_privkey = mtls_client_privkey
        self.xprtsec = xprtsec

    @classmethod
    def create(
        cls,
        config,
        mtls_client_cert,
        mtls_client_privkey,
        xprtsec,
        cluster_name,
    ):
        """
        Creates an MtlsManager instance, resolving mTLS credentials from
        arguments or secret-based configuration.

        If `cluster_name` is provided, credentials are loaded from a multi-cluster YAML config.
        If not, and no credentials are given, it falls back to the deprecated global secret.

        Args:
            config (Config): The configuration object containing secret paths and settings.
            mtls_client_cert (str, optional): PEM-formatted client certificate. If not provided,
                it will be resolved from secret configuration.
            mtls_client_privkey (str, optional): PEM-formatted client private key. If not provided,
                it will be resolved from secret configuration.
            xprtsec (str): NFS transport security mode ("", "tls", or "mtls").
            cluster_name (str, optional): The cluster name to use when resolving secrets
                from a multi-cluster configuration.

        Behavior:
            The credentials are resolved based on the following logic:

            1. **StorageClass Secret (Recommended)**:
                If `cluster_name` is not provided and `mtls_client_cert` and `mtls_client_privkey`
                are explicitly passed, they are used directly. This is the preferred method.

            2. **Multi-Cluster Secret**:
                If `cluster_name` is provided, the credentials are read from a YAML config mounted
                at `/opt/vms-auth/clusters`, where each top-level key is a cluster name. For example:

                ```yaml
                cluster1:
                  mtls_client_cert: |
                    -----BEGIN CERTIFICATE-----
                    ...
                    -----END CERTIFICATE-----
                  mtls_client_privkey: |
                    -----BEGIN RSA PRIVATE KEY-----
                    ...
                    -----END RSA PRIVATE KEY-----
                cluster2:
                  mtls_client_cert: ...
                  mtls_client_privkey: ...
                ```

            3. **Global Secret (Deprecated)**:
                If neither `cluster_name` nor direct credentials are provided,
                the credentials are loaded from the global secret (e.g., `/opt/vms-auth/mtls_client_cert`).
                This method is discouraged and retained for backward compatibility.

        Returns:
            MtlsManager: A configured instance with mTLS credentials for the specified volume.

        Raises:
            LookupFieldError: If a required value like the credentials is missing from the expected source.
        """
        if not xprtsec:
            # No transport security, return an empty manager
            return cls(
                mtls_client_cert=None,
                mtls_client_privkey=None,
                xprtsec="",
            )

        if xprtsec == "tls":
            # TLS-only mode: server authentication, no client credentials needed
            return cls(
                mtls_client_cert=None,
                mtls_client_privkey=None,
                xprtsec="tls",
            )

        # xprtsec == "mtls": mutual TLS, client credentials required
        if cluster_name:
            if not (
                cluster_auth_config := config.cluster_credentials.get(cluster_name)
            ):
                raise LookupFieldError(
                    field="cluster_name",
                    tip="Make sure cluster name is present in secret.",
                )
            mtls_client_cert = cluster_auth_config.get("mtls_client_cert")
            mtls_client_privkey = cluster_auth_config.get("mtls_client_privkey")
        else:
            # The presence of BOTH credentials in the arguments already indicates
            # that we have a StorageClass scope secret at this point.
            # In other words, it's not a globally mounted secret. Other secret fields will be validated below.
            is_global = not bool(mtls_client_cert and mtls_client_privkey)
            if config.vms_credentials_store.exists() and is_global:
                if config.vms_credentials_store["mtls_client_cert"].exists():
                    mtls_client_cert = (
                        config.vms_credentials_store["mtls_client_cert"].read().strip()
                    )
                if config.vms_credentials_store["mtls_client_privkey"].exists():
                    mtls_client_privkey = (
                        config.vms_credentials_store["mtls_client_privkey"]
                        .read()
                        .strip()
                    )

        return cls(
            mtls_client_cert=mtls_client_cert,
            mtls_client_privkey=mtls_client_privkey,
            xprtsec=xprtsec,
        )

    def dump_data(self) -> object:
        """Serialize mTLS credentials for storage."""
        return {
            "mtls_client_cert": self.mtls_client_cert,
            "mtls_client_privkey": self.mtls_client_privkey,
            "xprtsec": self.xprtsec,
        }

    @staticmethod
    def load_data(data_fields: dict) -> "MtlsManager":
        """
        Reconstruct an object from deserialized data fields.

        Args:
            data_fields: The result of unpickling the stored internal state.

        Returns:
            An instance of the MtlsManager class.
        """
        return MtlsManager(**data_fields)

    def requires_tls(self) -> bool:
        """Check if any transport security (TLS or mTLS) is enabled."""
        return self.xprtsec in ("tls", "mtls")

    def requires_mtls(self) -> bool:
        """Check if mTLS is enabled (xprtsec=mtls)."""
        return self.xprtsec == "mtls"

    def has_credentials(self) -> bool:
        """Check if mTLS credentials are present."""
        return bool(self.mtls_client_cert and self.mtls_client_privkey)

    def to_mount_flags(self, volume_id: str) -> list:
        """
        Convert transport security settings to mount flags for NFS.
        
        For mTLS, the mode is determined automatically by credential presence:
        - No credentials in secret → relies on /etc/tlshd.conf for client certs
        - With credentials in secret → loads certs to .nfs: keyring

        Args:
            volume_id: Volume ID (used for keyring operations)

        Returns:
            list: Mount flags for TLS/mTLS or empty list if not enabled
        """
        if not self.xprtsec:
            return []

        if self.xprtsec == "tls":
            # TLS-only: server authentication, no client cert
            # xprtsec=tls is already in mountOptions from StorageClass, nothing extra needed
            logger.info("TLS mount for volume %s: Server authentication only (no client certificate)", volume_id)
            return []

        if self.xprtsec == "mtls":
            if not self.has_credentials():
                # No credentials - rely on tlshd.conf for client certs
                # xprtsec=mtls is already in mountOptions from StorageClass
                logger.info(
                    "mTLS mount for volume %s: No credentials in secret, "
                    "using tlshd.conf for client authentication", volume_id
                )
                return []
            
            # Credentials provided - load to .nfs: keyring
            # xprtsec=mtls is already in mountOptions, we only add cert/privkey serials
            logger.info(
                "mTLS mount for volume %s: Loading client certificate and private key "
                "from secret to .nfs: kernel keyring", volume_id
            )
            cert_serial, privkey_serial = load_mtls_credentials(
                cert_pem=self.mtls_client_cert,
                privkey_pem=self.mtls_client_privkey,
                volume_id=volume_id,
            )
            logger.info(
                "mTLS mount for volume %s: Adding mount options cert_serial=0x%x, privkey_serial=0x%x",
                volume_id, cert_serial, privkey_serial
            )
            return [
                f"cert_serial=0x{cert_serial:x}",
                f"privkey_serial=0x{privkey_serial:x}",
            ]

        return []

    @staticmethod
    def delete_credentials(volume_id: str) -> None:
        """
        Delete mTLS credentials from the .nfs: kernel keyring for a specific volume.
        
        Args:
            volume_id: Volume ID to identify which keys to delete
        """
        delete_mtls_credentials(volume_id)
