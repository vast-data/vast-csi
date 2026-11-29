#!/usr/bin/env bash
# Shared helpers for ./vcsi (sourced, not executed).

: "${VCSI_REPO_ROOT:?VCSI_REPO_ROOT must be set before sourcing vcsi-lib.sh}"

VCSI_CSI_NAMESPACE="${VCSI_CSI_NAMESPACE:-default}"
VCSI_HELM_RELEASES=(vastcsi vastblock vastcosi)

# Progress goes to stderr so $(vcsi_ensure_poetry) and friends stay clean.
vcsi_info()  { echo -e "${VCSI_BLUE:-}$*${VCSI_NC:-}" >&2; }
vcsi_ok()    { echo -e "${VCSI_GREEN:-}$*${VCSI_NC:-}" >&2; }
vcsi_warn()  { echo -e "${VCSI_YELLOW:-}$*${VCSI_NC:-}" >&2; }
vcsi_err()   { echo -e "${VCSI_RED:-}$*${VCSI_NC:-}" >&2; }

vcsi_short_host() {
  # user@host.domain:dir or host -> short hostname without domain
  local spec="$1"
  local host="${spec%%:*}"
  host="${host##*@}"
  echo "${host%%.*}"
}

vcsi_load_dotenv() {
  local env_file="$VCSI_REPO_ROOT/.env"
  if [[ -f "$env_file" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "$env_file"
    set +a
  fi
}

vcsi_resolve_endpoint() {
  # Prefer explicit override, then env/.env, then remote host shortname.
  if [[ -n "${VCSI_ENDPOINT_OVERRIDE:-}" ]]; then
    echo "$VCSI_ENDPOINT_OVERRIDE"
    return 0
  fi
  if [[ -n "${VAST_ENDPOINT:-}" ]]; then
    echo "$VAST_ENDPOINT"
    return 0
  fi
  if [[ -n "${VCSI_REMOTE_SPEC:-}" ]]; then
    vcsi_short_host "$VCSI_REMOTE_SPEC"
    return 0
  fi
  return 1
}

vcsi_find_poetry() {
  # Official installer drops into ~/.local/bin; labs often lack that on PATH.
  export PATH="${HOME}/.local/bin:/usr/local/bin:${PATH}"
  if command -v poetry >/dev/null 2>&1; then
    command -v poetry
    return 0
  fi
  local candidate
  for candidate in \
    "${HOME}/.local/bin/poetry" \
    /usr/local/bin/poetry \
    /opt/homebrew/bin/poetry
  do
    if [[ -x "$candidate" ]]; then
      echo "$candidate"
      return 0
    fi
  done
  return 1
}

vcsi_install_poetry() {
  if ! command -v python3 >/dev/null 2>&1; then
    vcsi_err "python3 required to install Poetry"
    return 1
  fi
  export PATH="${HOME}/.local/bin:${PATH}"

  # Official installer often fails on older system Python (e.g. 3.9 + Poetry 2.5).
  if command -v curl >/dev/null 2>&1; then
    vcsi_info "Installing Poetry (official installer)..."
    if curl -sSL https://install.python-poetry.org | python3 -; then
      if vcsi_find_poetry >/dev/null; then
        vcsi_ok "Poetry installed: $(vcsi_find_poetry)"
        return 0
      fi
    fi
    vcsi_warn "Official Poetry installer failed; falling back to pip --user"
  fi

  vcsi_info "Installing Poetry via pip --user..."
  python3 -m pip install --user "poetry>=1.8,<2.2" || python3 -m pip install --user poetry
  export PATH="${HOME}/.local/bin:${PATH}"
  if ! vcsi_find_poetry >/dev/null; then
    vcsi_err "Poetry still not found after pip install"
    vcsi_err "Expected ~/.local/bin/poetry on PATH"
    return 1
  fi
  vcsi_ok "Poetry installed: $(vcsi_find_poetry)"
}

vcsi_ensure_poetry() {
  local poetry_bin
  if poetry_bin=$(vcsi_find_poetry); then
    echo "$poetry_bin"
    return 0
  fi

  # Hard dependency for ./vcsi -t — install without prompting (labs often lack it).
  vcsi_warn "poetry not found on PATH; installing..."
  vcsi_install_poetry || return 1
  vcsi_find_poetry
}

# pyproject requires python ^3.10; Rocky/RHEL9 default is 3.9.
vcsi_find_python310() {
  local candidate
  for candidate in python3.12 python3.11 python3.10; do
    if command -v "$candidate" >/dev/null 2>&1; then
      command -v "$candidate"
      return 0
    fi
  done
  return 1
}

vcsi_ensure_python310() {
  local py
  if py=$(vcsi_find_python310); then
    echo "$py"
    return 0
  fi

  vcsi_warn "No Python >= 3.10 on PATH (project requires ^3.10; system is often 3.9)."
  if ! command -v dnf >/dev/null 2>&1 && ! command -v yum >/dev/null 2>&1; then
    vcsi_err "Install Python 3.11+ manually, then re-run ./vcsi"
    return 1
  fi

  local pkg_mgr=dnf
  command -v dnf >/dev/null 2>&1 || pkg_mgr=yum
  vcsi_info "Installing python3.11 via $pkg_mgr (required for poetry env)..."
  # Keep only the interpreter path on stdout (callers use $(...)).
  if ! sudo "$pkg_mgr" install -y python3.11 >&2; then
    vcsi_err "Failed to install python3.11"
    return 1
  fi
  if ! py=$(vcsi_find_python310); then
    vcsi_err "python3.11 installed but not on PATH"
    return 1
  fi
  vcsi_ok "Using $py"
  echo "$py"
}

vcsi_ensure_venv() {
  local clean="${1:-0}"
  local poetry_bin
  local py_runtime
  local py

  poetry_bin=$(vcsi_ensure_poetry) || return 1
  py_runtime=$(vcsi_ensure_python310) || return 1

  cd "$VCSI_REPO_ROOT"

  if [[ "$clean" == "1" ]]; then
    vcsi_info "Removing .venv (--clean-venv)"
    rm -rf "$VCSI_REPO_ROOT/.venv"
  fi

  py="$VCSI_REPO_ROOT/.venv/bin/python"
  # Create venv with stdlib venv first — avoids broken poetry+virtualenv
  # combos from pip --user installs on lab images.
  if [[ ! -x "$py" ]]; then
    vcsi_info "Creating .venv with $py_runtime -m venv"
    "$py_runtime" -m venv "$VCSI_REPO_ROOT/.venv"
  fi

  "$poetry_bin" config virtualenvs.in-project true --local >/dev/null 2>&1 || true
  vcsi_info "poetry env use $py"
  "$poetry_bin" env use "$py" >/dev/null

  # Always install so a synced poetry.lock (new deps like pytest-cov) lands
  # in an existing .venv — not only when pytest is missing.
  vcsi_info "Ensuring in-project .venv via poetry install..."
  "$poetry_bin" install

  if ! "$py" -m pytest --version >/dev/null 2>&1; then
    vcsi_err "pytest still missing after poetry install ($py)"
    return 1
  fi
  vcsi_ok "Poetry .venv ready ($("$py" -m pytest --version 2>/dev/null | head -1))"
}

vcsi_kubectl() {
  if [[ -n "${E2E_KUBECTL:-}" ]]; then
    command "${E2E_KUBECTL}" "$@"
  elif command -v kubectl >/dev/null 2>&1; then
    kubectl "$@"
  elif command -v oc >/dev/null 2>&1; then
    oc "$@"
  else
    return 127
  fi
}

vcsi_try_k3s_kubeconfig() {
  local k3s_yaml="/etc/rancher/k3s/k3s.yaml"
  local dest="${HOME}/.kube/config"
  if [[ -n "${KUBECONFIG:-}" && -r "${KUBECONFIG}" ]]; then
    return 0
  fi
  if [[ -r "$k3s_yaml" ]]; then
    export KUBECONFIG="$k3s_yaml"
    return 0
  fi
  if [[ -f "$k3s_yaml" ]] && command -v sudo >/dev/null 2>&1; then
    mkdir -p "$(dirname "$dest")"
    sudo cp "$k3s_yaml" "$dest"
    sudo chown "$(id -u):$(id -g)" "$dest"
    chmod 600 "$dest"
    # Server is usually https://127.0.0.1:6443 — fine on the lab itself.
    export KUBECONFIG="$dest"
    return 0
  fi
  return 1
}

vcsi_cluster_reachable() {
  vcsi_try_k3s_kubeconfig || true
  vcsi_kubectl get nodes >/dev/null 2>&1
}

vcsi_prompt_yes() {
  local prompt="$1"
  if [[ "${VCSI_YES:-0}" == "1" ]]; then
    return 0
  fi
  if [[ ! -t 0 ]]; then
    vcsi_err "Non-interactive shell; pass --yes to auto-confirm: $prompt"
    return 1
  fi
  local answer
  read -r -p "$prompt [y/N] " answer
  [[ "$answer" == "y" || "$answer" == "Y" || "$answer" == "yes" ]]
}

vcsi_try_start_existing_k3s() {
  # Already installed but stopped (common on labs).
  if command -v systemctl >/dev/null 2>&1; then
    if systemctl list-unit-files k3s.service 2>/dev/null | grep -q k3s.service; then
      vcsi_info "Starting existing k3s.service..."
      sudo systemctl start k3s || return 1
      local i
      for i in $(seq 1 30); do
        vcsi_try_k3s_kubeconfig || true
        if vcsi_kubectl get nodes >/dev/null 2>&1; then
          vcsi_ok "k3s.service is up"
          return 0
        fi
        sleep 2
      done
    fi
  fi
  return 1
}

# Pin version so get.k3s.io skips update.k3s.io (blocked on many VAST labs).
VCSI_K3S_VERSION="${VCSI_K3S_VERSION:-v1.31.3+k3s1}"

vcsi_install_k3s() {
  if [[ "$(uname -s)" != "Linux" ]]; then
    vcsi_err "Auto k3s install only supported on Linux labs."
    vcsi_err "On macOS use: ./scripts/launch-multipass-k3s.sh or make start-minikube"
    return 1
  fi
  if vcsi_try_start_existing_k3s; then
    return 0
  fi
  if ! command -v curl >/dev/null 2>&1; then
    vcsi_err "curl required to install k3s"
    return 1
  fi

  # Labs often block update.k3s.io (channel lookup) but allow GitHub release assets.
  # Pin INSTALL_K3S_VERSION so the installer never hits update.k3s.io.
  # Disable traefik+servicelb: on VAST labs they steal the VMS VIP :80/:443.
  local k3s_exec="${INSTALL_K3S_EXEC:-server --disable=traefik --disable=servicelb}"
  vcsi_info "Installing k3s ${VCSI_K3S_VERSION} via get.k3s.io (pinned; no traefik/servicelb)..."
  if ! curl -sfL https://get.k3s.io \
      | INSTALL_K3S_VERSION="${VCSI_K3S_VERSION}" INSTALL_K3S_EXEC="${k3s_exec}" sh -; then
    vcsi_warn "get.k3s.io install failed; trying direct GitHub binary install..."
    if ! vcsi_install_k3s_from_github; then
      vcsi_err "k3s install failed."
      vcsi_err "Fix: export KUBECONFIG to a live cluster, or install/start k3s offline, then re-run."
      return 1
    fi
  fi
  local i
  for i in $(seq 1 60); do
    vcsi_try_k3s_kubeconfig || true
    if vcsi_kubectl get nodes >/dev/null 2>&1; then
      vcsi_ok "k3s is up"
      return 0
    fi
    sleep 2
  done
  vcsi_err "k3s install ran but cluster not reachable yet"
  return 1
}

vcsi_install_k3s_from_github() {
  # Manual fallback when get.k3s.io / channel lookup fails but GitHub assets work.
  local ver="${VCSI_K3S_VERSION}"
  local ver_enc bin dest
  ver_enc=$(printf '%s' "$ver" | sed 's/+/%2B/g')
  bin="/tmp/k3s-${ver//\//-}"
  dest="/usr/local/bin/k3s"

  vcsi_info "Downloading https://github.com/k3s-io/k3s/releases/download/${ver}/k3s"
  if ! curl -fL --retry 3 --retry-delay 2 \
      -o "$bin" \
      "https://github.com/k3s-io/k3s/releases/download/${ver_enc}/k3s"; then
    vcsi_err "Failed to download k3s binary from GitHub"
    return 1
  fi
  chmod +x "$bin"
  sudo mv "$bin" "$dest"
  local k3s_exec="${INSTALL_K3S_EXEC:-server --disable=traefik --disable=servicelb}"
  sudo mkdir -p /etc/rancher/k3s
  printf "%s\n" "disable:" "  - traefik" "  - servicelb" | sudo tee /etc/rancher/k3s/config.yaml >/dev/null
  if ! curl -sfL https://get.k3s.io \
      | INSTALL_K3S_SKIP_DOWNLOAD=true INSTALL_K3S_VERSION="$ver" INSTALL_K3S_EXEC="${k3s_exec}" sh -; then
    vcsi_warn "INSTALL_K3S_SKIP_DOWNLOAD path failed; writing minimal k3s.service"
    sudo tee /etc/systemd/system/k3s.service >/dev/null <<'EOF'
[Unit]
Description=Lightweight Kubernetes
Documentation=https://k3s.io
After=network-online.target
Wants=network-online.target

[Service]
Type=notify
ExecStart=/usr/local/bin/k3s server --disable=traefik --disable=servicelb
KillMode=process
Delegate=yes
LimitNOFILE=1048576
LimitNPROC=infinity
LimitCORE=infinity
TasksMax=infinity
TimeoutStartSec=0
Restart=always
RestartSec=5s

[Install]
WantedBy=multi-user.target
EOF
    sudo systemctl daemon-reload
    sudo systemctl enable --now k3s
  fi
}

vcsi_ensure_kube() {
  if vcsi_cluster_reachable; then
    local ctx
    ctx=$(vcsi_kubectl config current-context 2>/dev/null || echo unknown)
    vcsi_ok "Kubernetes reachable (context: $ctx)"
    return 0
  fi

  vcsi_warn "No reachable Kubernetes cluster (kubectl present but API down / no kubeconfig)."
  if [[ "$(uname -s)" != "Linux" ]]; then
    vcsi_err "Start a cluster first:"
    vcsi_err "  ./scripts/launch-multipass-k3s.sh"
    vcsi_err "  # or: MINIKUBE_DRIVER=qemu2 make start-minikube"
    return 1
  fi

  # Prefer restarting an existing install before downloading.
  if vcsi_try_start_existing_k3s; then
    return 0
  fi

  if [[ "${VCSI_YES:-0}" == "1" ]] || [[ ! -t 0 ]]; then
    vcsi_info "Attempting k3s install (--yes / non-interactive)..."
  elif ! vcsi_prompt_yes "Install k3s now?"; then
    vcsi_err "Aborted. Set KUBECONFIG to a live cluster, then re-run ./vcsi"
    return 1
  fi
  vcsi_install_k3s
}

vcsi_clean_csi() {
  if [[ "${VCSI_SKIP_CLEAN:-0}" == "1" ]]; then
    vcsi_info "Skipping CSI helm clean (--skip-clean)"
    return 0
  fi
  if ! command -v helm >/dev/null 2>&1; then
    vcsi_warn "helm not found; skip uninstall of prior CSI releases"
    return 0
  fi

  local release
  vcsi_info "Uninstalling prior CSI helm releases in $VCSI_CSI_NAMESPACE (if any)..."
  for release in "${VCSI_HELM_RELEASES[@]}"; do
    if helm status "$release" -n "$VCSI_CSI_NAMESPACE" >/dev/null 2>&1; then
      vcsi_info "  helm uninstall $release -n $VCSI_CSI_NAMESPACE"
      helm uninstall "$release" -n "$VCSI_CSI_NAMESPACE" || true
    fi
  done

  # Narrow leftover StorageClasses from prior runs.
  if vcsi_kubectl get sc >/dev/null 2>&1; then
    local sc
    while IFS= read -r sc; do
      [[ -z "$sc" ]] && continue
      vcsi_info "  kubectl delete sc $sc"
      vcsi_kubectl delete sc "$sc" --ignore-not-found >/dev/null 2>&1 || true
    done < <(vcsi_kubectl get sc -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null \
      | grep -E '^vastdata-' || true)
  fi
}

vcsi_need_snapshot_prereqs() {
  ! vcsi_kubectl get crd volumesnapshots.snapshot.storage.k8s.io >/dev/null 2>&1 \
    || ! vcsi_kubectl get deploy -A -o name 2>/dev/null | grep -q snapshot-controller
}

vcsi_need_cosi_prereqs() {
  ! vcsi_kubectl get crd bucketclaims.objectstorage.k8s.io >/dev/null 2>&1 \
    || ! vcsi_kubectl get deploy -A -o name 2>/dev/null | grep -q objectstorage-controller
}

vcsi_ensure_prereqs() {
  local suite="$1"
  cd "$VCSI_REPO_ROOT"

  case "$suite" in
    unit|unit-ci|unit-cov) return 0 ;;
  esac

  if [[ "$suite" == "e2e" || "$suite" == "nfs" || "$suite" == "block" || "$suite" == "mtls" ]]; then
    if vcsi_need_snapshot_prereqs; then
      vcsi_info "Installing snapshot CRDs / controller..."
      make install-snapshost-crds
    else
      vcsi_ok "Snapshot CRDs / controller present"
    fi
  fi

  if [[ "$suite" == "e2e" || "$suite" == "cosi" ]]; then
    if vcsi_need_cosi_prereqs; then
      vcsi_info "Installing COSI CRDs / controller..."
      make install-cosi-crds
    else
      vcsi_ok "COSI CRDs / controller present"
    fi
  fi
}

vcsi_make_target_for_suite() {
  case "$1" in
    e2e)      echo e2e ;;
    nfs)      echo e2e-nfs ;;
    block)    echo e2e-block ;;
    cosi)     echo e2e-cosi ;;
    mtls)     echo e2e-mtls ;;
    unit)     echo unit ;;
    unit-ci)  echo unit-ci ;;
    unit-cov) echo unit-cov ;;
    *)        return 1 ;;
  esac
}

vcsi_run_tests() {
  local suite="$1"
  shift
  local target endpoint
  target=$(vcsi_make_target_for_suite "$suite") || {
    vcsi_err "Unknown suite: $suite (want: e2e|nfs|block|cosi|mtls|unit|unit-ci|unit-cov)"
    return 1
  }

  cd "$VCSI_REPO_ROOT"

  # GNU make treats argv starting with '-' as make options. Put '--' so
  # pytest flags (--cov, -k, …) reach EXTRA_ARGS in tests/Makefile.
  if [[ "$suite" == "unit" || "$suite" == "unit-ci" || "$suite" == "unit-cov" ]]; then
    if [[ $# -gt 0 ]]; then
      vcsi_info "Running: make -C tests $target -- $*"
      make -C tests "$target" -- "$@"
    else
      vcsi_info "Running: make -C tests $target"
      make -C tests "$target"
    fi
    return $?
  fi

  if ! endpoint=$(vcsi_resolve_endpoint); then
    vcsi_err "VAST endpoint required for e2e."
    vcsi_err "Pass --endpoint HOST, set VAST_ENDPOINT, or use -R user@host:dir"
    return 1
  fi
  export VAST_ENDPOINT="$endpoint"
  vcsi_info "VAST_ENDPOINT=$VAST_ENDPOINT"
  if [[ $# -gt 0 ]]; then
    vcsi_info "Running: make -C tests $target $endpoint -- $*"
    make -C tests "$target" "$endpoint" -- "$@"
  else
    vcsi_info "Running: make -C tests $target $endpoint"
    make -C tests "$target" "$endpoint"
  fi
}
