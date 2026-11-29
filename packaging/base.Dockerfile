# Pin tlshd from upstream ktls-utils (no suitable CS10 1.5 RPM). Build in a
# CentOS Stream stage, then copy the binary into the UBI runtime image — keeps
# the final image UBI-based and avoids mixing Stream build deps into UBI.
ARG KTLS_UTILS_VERSION=1.5.0
ARG UBI_IMAGE=registry.access.redhat.com/ubi10/ubi-minimal:10.0
ARG KTLS_BUILDER_IMAGE=quay.io/centos/centos:stream10

FROM ${KTLS_BUILDER_IMAGE} AS ktls-builder
ARG KTLS_UTILS_VERSION
# libyaml-devel lives in CRB on Stream 10.
RUN dnf install -y dnf-plugins-core \
    && dnf config-manager --set-enabled crb \
    && dnf install -y \
         gcc make curl tar gzip \
         gnutls-devel keyutils-libs-devel glib2-devel libnl3-devel libyaml-devel \
         autoconf automake libtool pkgconf-pkg-config \
    && curl -fsSL -o /tmp/ktls-utils.tar.gz \
         "https://github.com/oracle/ktls-utils/releases/download/ktls-utils-${KTLS_UTILS_VERSION}/ktls-utils-${KTLS_UTILS_VERSION}.tar.gz" \
    && mkdir -p /tmp/ktls-utils-src \
    && tar -xzf /tmp/ktls-utils.tar.gz -C /tmp/ktls-utils-src --strip-components=1 \
    && cd /tmp/ktls-utils-src \
    && ./configure --prefix=/usr --sysconfdir=/etc --without-dane \
    && make -j"$(nproc)" \
    && make install \
    && /usr/sbin/tlshd --version \
    && dnf clean all

FROM ${UBI_IMAGE}

WORKDIR /root

# Security-related RPMs (keep in sync with Trivy reports on the built image)
# ca-certificates: force RH fix for distrusted eMudhra roots (CVE-2026-114406);
# pinned ubi10/ubi-minimal:10.0 alone may still ship the old bundle.
ARG SECURITY_RPMS=\
ca-certificates \
glib2 glibc glibc-common glibc-minimal-langpack \
krb5-libs \
libcap \
openssl openssl-libs \
p11-kit \
expat sqlite-libs \
curl curl-minimal libcurl-minimal \
gnutls \
libarchive \
libblkid libfdisk libmount libsmartcols libuuid util-linux util-linux-core \
python3 python3-libs \
libnghttp2

# UBI upgrade + build/runtime Python toolchain from UBI10 only.
RUN microdnf upgrade -y \
    && microdnf install -y python3 python3-devel python3-pip gcc gcc-c++ make findutils which \
    && ln -sf /usr/bin/python3.12 /usr/local/bin/python3 \
    && ln -sf /usr/bin/python3.12 /usr/local/bin/python \
    && ln -sf /usr/bin/pip3.12 /usr/local/bin/pip3 \
    && microdnf update -y ${SECURITY_RPMS} \
    && microdnf clean all

# nfs-utils / e2fsprogs / xfsprogs are not in default UBI10 repos — pull from
# CentOS Stream 10 only for those packages (repos disabled afterward).
# Do not install distro ktls-utils; pinned tlshd comes from ktls-builder.
COPY packaging/centos-stream10.repo /etc/yum.repos.d/centos-stream10.repo
RUN microdnf install -y nfs-utils rpcbind e2fsprogs xfsprogs \
         keyutils-libs libnl3 libyaml \
    && sed -i 's/^enabled=1/enabled=0/' /etc/yum.repos.d/centos-stream10.repo \
    && microdnf clean all

COPY --from=ktls-builder /usr/sbin/tlshd /usr/sbin/tlshd
# 1.5.0 installs /etc/tlshd/config; also seed legacy /etc/tlshd.conf (chart/hostPath).
COPY --from=ktls-builder /etc/tlshd/config /etc/tlshd/config
COPY --from=ktls-builder /etc/tlshd/config /etc/tlshd.conf

COPY pyproject.toml poetry.lock* ./
# Required Licenses
COPY LICENSE /licenses/LICENSE

# Install Poetry and python dependencies
# PIP_DEFAULT_TIMEOUT: arm64 QEMU emulation is slow — large wheels (grpcio) need more time to download
ENV PIP_DEFAULT_TIMEOUT=300
RUN curl -sSL https://install.python-poetry.org | python3.12 - --version 1.8.5 \
    && mv /root/.local/bin/poetry /usr/local/bin/poetry \
    && poetry config virtualenvs.create false \
    && poetry config virtualenvs.in-project true \
    && poetry config virtualenvs.options.no-pip true \
    && /usr/bin/python3.12 -m venv /root/.venv \
    && poetry install --only main,dev \
    && rm -f poetry.lock* \
    && /root/.venv/bin/python -m ensurepip --upgrade \
    && /root/.venv/bin/python -m pip install --upgrade setuptools jaraco.context wheel \
    && /root/.venv/bin/python -m pip uninstall pip -y \
    && rm -rf /root/.local /usr/local/bin/poetry /root/.config/poetry \
    && microdnf remove -y gcc gcc-c++ cpp make binutils binutils-gold \
         python3-devel kernel-headers glibc-devel glibc-headers libxcrypt-devel \
    && microdnf clean all


# Dynamically find the GCC directory and remove GCC files
RUN set -ex; \
    gcc_dirs=$(find /usr/libexec/gcc -mindepth 1 -maxdepth 1 -type d 2>/dev/null || true); \
    if [ -n "$gcc_dirs" ]; then \
        for gcc_dir in $gcc_dirs; do \
            echo "Found GCC directory: $gcc_dir"; \
            cd "$gcc_dir" && rm -fv cc1 cc1obj cc1plus lto1 || true; \
        done; \
    else \
        echo "No suitable GCC directories found."; \
    fi
