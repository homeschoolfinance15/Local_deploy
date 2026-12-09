# Open WebUI bundle inputs

`uv run build/bundle.py open-webui` builds `build/out/open-webui-<version>-<os>-<arch>.tar.gz`:
standalone Python 3.12 + Open WebUI with upstream's full locked package list, **without
PyTorch** (all AI runs in Ollama through boxd; SPEC §4, §13.1).

| File | What |
|---|---|
| `VERSION` | Pinned upstream version. Must match `OPEN_WEBUI_VERSION` in `boxd/chatgate/openwebui.py` (a test checks). |
| `open-webui.txt` | The `open-webui` wheel with its PyPI sha256. |
| `requirements.lock` | Upstream `backend/requirements.lock` for that tag, unchanged. The builder drops any torch / triton / nvidia-* entries (none in 0.14.0; upstream installs torch separately) and fails if torch ends up installed. |
| `licenses/` | The license files reviewed for this version. The build fails if the wheel's own copies differ, so a license change can't slip in with a version bump. |

## Bumping the version

1. **Re-check the license** (SPEC §13.1): read upstream's `LICENSE`, `LICENSE_HISTORY`, `LICENSE_NOTICE` for the new tag. Only continue if the terms are still acceptable; then copy them into `licenses/`.
2. Write the new version to `VERSION` and `OPEN_WEBUI_VERSION`.
3. Replace `requirements.lock` with `https://raw.githubusercontent.com/open-webui/open-webui/v<version>/backend/requirements.lock`.
4. Update the hash in `open-webui.txt` from `https://pypi.org/pypi/open-webui/<version>/json`.
5. Check the env variable names boxd writes (`boxd/chatgate/openwebui.py`) still exist in upstream's `config.py` / `env.py`, build, and run the e2e check (`dev/run-open-webui.sh`).
