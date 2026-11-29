# VAST Data CSI Driver

The source-code in this repository is for informational purposes only. It is not meant to be used directly.
If you wish to use our driver with your VAST storage system, please refer to our [official documentation](https://support.vastdata.com/s/topic/0TOV40000000TwTOAU/vast-csi-driver-23-administrators-guide).

Avoid opening issues in this within this project.
If you need support, please use VAST's Customer Support channels - https://support.vastdata.com/s/

## Dev tests (`./vcsi`)

One-shot helper for unit/e2e against a live kube context + VAST. Ensures Poetry `.venv`, checks (or prompt-installs) k3s on Linux, cleans prior CSI helm releases, then drives `tests/Makefile`.

```bash
./vcsi -R vastdata@l6011:vast-csi -t          # sync + full e2e (nfs+block+cosi)
./vcsi -R vastdata@l6011:vast-csi -t nfs      # NFS only
./vcsi -t --endpoint l6011                    # local full e2e
./vcsi -t unit                                # unit tests (no cluster)
./vcsi --clean-venv -t unit                   # recreate .venv then unit
./vcsi -t unit-cov                            # unit + coverage (htmlcov/, coverage.xml)
./vcsi -R vastdata@l6011:vast-csi -t unit-cov # same, remote
```

Suites: `e2e` (default) | `nfs` | `block` | `cosi` | `mtls` | `unit` | `unit-cov`.  
Flags: `--endpoint`, `--clean-venv`, `--skip-clean`, `--yes`. See `./vcsi --help`.
