# MXM PySystemTrade — installation prerequisites and commissioning

**Status:** Commissioned and validated on 23 November 2026  
**Scope:** Machine, operating system, toolchain, OpenBao, MongoDB and Parquet  
**Out of scope:** Interactive Brokers (IBKR) Gateway/API, market data initialisation, production jobs, trading and strategy configuration

> This records the installation completed for `mxm-dev` during November 2026. It is a **commissioning runbook**, not a single-command installer. It distinguishes declarative provisioning from explicit, privileged operations. Follow the steps in dependency order on a fresh machine; on an existing machine, inspect the realised state before running operations that may change it.
>
> **Public-documentation rule:** No credentials, real Tailscale domains, recovery-host identity or private estate manifests are copied here. The private `mxm-estate` repository is authoritative for those values.

## 1. Architecture and ownership

| Layer / concern | Authoritative repository or service | Realised capability |
| --- | --- | --- |
| L1 — infrastructure | `mxm-estate/stacks/mxm-dev/l1/machine`; operated by `mxm-control` | Hetzner VM, network and Tailscale machine identity |
| L2 — host | `mxm-estate/stacks/mxm-dev/l2` | Ubuntu, kernel, Podman, local directories |
| L3 — services | `mxm-estate/stacks/mxm-dev/l3` | MongoDB Quadlet and OpenBao proxy |
| Security policy / migration | `mxm-infra/openbao/migrations` (currently local-only) | OpenBao `mxm-dev` AppRole and narrow KV permissions |
| Human commissioning | `mxm-control/scripts/` | MongoDB administrator, restricted user, application config |
| Application | `moneyexmachina/mxm-pysystemtrade`, branch `develop` | Unmodified PySystemTrade code, Poetry virtual environment |
| Secret authority | Proton Pass / OpenBao | Admin credential / runtime application credential |

The application intentionally uses **local MongoDB and host-mounted Parquet**, both under `/srv/mxm`. No separate database VM or cloud block volume was introduced for this deployment. `mxm-dev` is a long-lived, general-purpose Podman host, not a disposable application container.

### 1.1 What is declarative versus manually commissioned?

- **Declarative and repeatable:** L1 OpenTofu definitions, L2 Ansible, MongoDB L3 Ansible/Quadlet, OpenBao policy migrations.
- **Explicit operational commissioning:** OpenBao machine authorisation, MongoDB administrator and application-user creation, local `private_config.yaml` generation, and Raft snapshots.
- **Still partially manual:** initial workstation profile installation and its historical transfer procedure. Do not represent a bare-machine rebuild as fully automated until this is integrated into estate commissioning.

## 2. Preconditions on the operator workstation (`forge`)

Use the established MXM operator workstation with `mxm-control`, `mxm-estate` and `mxm-infra` checkouts, Tailscale SSH, Hetzner access, OpenBao CLI (`bao`), Proton Pass CLI (`pass-cli`), Git and Poetry.

- `mxm-control` is the reusable public control plane.
- `mxm-estate` contains private, concrete stack declarations and credential bindings.
- `mxm-infra` contains the already-applied OpenBao migration history and workstation bootstrap; it presently has **no remote**. Preserve and back up this local Git history separately.
- Administrative authority must be obtained through the established operator mechanisms rather than hard-coded passwords or temporary credentials in shell history.

Check the appropriate repository revisions before beginning. For an existing machine, prefer a non-destructive Ansible check over reprovisioning.

## 3. L1 — provision `mxm-dev`

**Observed deployment:** Hetzner CPX42, `nbg1`, Ubuntu 26.04; enrolled in Tailscale and accessed through Tailscale SSH. Machine type availability is dynamic: a proposed `cx43` was not available at the time, so `cpx42` was used.

The L1 authority is:

```text
mxm-estate/stacks/mxm-dev/l1/machine/
```

The established operator workflow has distinct plan, preflight and apply commands:

```bash
cd ~/mxm-control

# Choose a secure local directory for the saved plan.
mxm-control plan machine-bootstrap \
  --root ~/mxm-estate/stacks/mxm-dev/l1/machine \
  --environment-policy ~/mxm-estate/authority/environment.toml \
  --out /path/to/reviewed-mxm-dev.tfplan

mxm-control preflight machine-bootstrap \
  --root ~/mxm-estate/stacks/mxm-dev/l1/machine \
  --environment-policy ~/mxm-estate/authority/environment.toml \
  --plan /path/to/reviewed-mxm-dev.tfplan

mxm-control apply machine-bootstrap \
  --root ~/mxm-estate/stacks/mxm-dev/l1/machine \
  --environment-policy ~/mxm-estate/authority/environment.toml \
  --plan /path/to/reviewed-mxm-dev.tfplan
```

**Destructive-operation warning:** At the time of this installation, machine-bootstrap could retire/destroy the existing singleton before creating its replacement. **Do not run `apply machine-bootstrap` against the commissioned machine merely to test the runbook.** Review the full plan, data backups and replacement semantics first. Create-before-destroy has not yet been implemented.

Validate Tailscale connectivity after provisioning:

```bash
tailscale ssh mxm@mxm-dev 'echo SSH_OK'
```

## 4. L2 — host preparation, kernel and storage

Apply the host configuration:

```bash
mxm-control check ansible --root ~/mxm-estate/stacks/mxm-dev/l2
mxm-control apply ansible --root ~/mxm-estate/stacks/mxm-dev/l2
```

L2 installs and configures the host facilities needed for rootful Podman/Quadlet, systemd and Tailscale. It also ensures `linux-image-virtual` is current, compares the installed and running kernels, reboots when necessary, and verifies the resulting state.

**Why the kernel guard exists:** An initial Ubuntu host was running an older kernel than the newer one already installed; MongoDB startup encountered a kernel compatibility issue. The `fix/mxm-dev-linux-kernel-version` changes were committed and merged before proceeding.

Host-level verification:

```bash
tailscale ssh mxm@mxm-dev 'uname -r; podman --version'
```

L2 now also declares the Parquet directory (added via `feat/mxm-dev-parquet`, merged):

```yaml
- name: Ensure PySystemTrade Parquet storage directory
  ansible.builtin.file:
    path: /srv/mxm/pysystemtrade/parquet
    state: directory
    owner: mxm
    group: mxm
    mode: "0700"
  become: true
```

Check its realised permissions:

```bash
tailscale ssh mxm@mxm-dev \
  "stat -c '%U:%G %a %n' /srv/mxm/pysystemtrade/parquet"
# Expected: mxm:mxm 700 /srv/mxm/pysystemtrade/parquet
```

### 4.1 Workstation profile on `mxm-dev`

During initial commissioning, the MXM workstation profile was transferred and installed from the legacy `mxm-infra/stacks/mxm-dev/bootstrap.sh` materials, using an archive over Tailscale SSH and a root-side installation directory. Zsh, Starship, tmux and chezmoi were verified operational.

This step is a **documented manual prerequisite**, not yet an estate-managed, one-command L2 capability. On a rebuild, review the current bootstrap script and integrate it into the commissioning process rather than assuming an unchanged historical transfer command.

## 5. OpenBao runtime identity and proxy

`mxm-dev` uses its own OpenBao AppRole (`mxm-dev`) and the host-local proxy endpoint:

```text
http://127.0.0.1:8201
```

The OpenBao service itself is reached through the estate-registered Tailscale HTTPS address. Do not hard-code its real DNS name in this public guide.

### 5.1 Apply identity migration 008 (once per new OpenBao authority)

The existing migration is:

```text
mxm-infra/openbao/migrations/008-mxm-dev-identity/
  apply.sh
  mxm-dev.hcl
```

It creates the `mxm-dev` policy and AppRole with no default policy. The initial policy allows the constrained `github/token/mxm-engineering-agent` capability; it does not grant general secret access. It configures a 48-hour SecretID TTL, a one-hour token TTL and an eight-hour token maximum TTL. Follow the existing migration application and snapshot ceremony; do not reapply historical migrations onto an already advanced policy expecting exact predecessor contents.

### 5.2 Deploy the local proxy and authorise the machine

Deploy the OpenBao proxy from the relevant `mxm-estate/stacks/mxm-dev/l3` Ansible service declaration (see the estate's `authorization.toml` for the selected service, unit and runtime directory). Then, from `forge`:

```bash
mxm-control openbao login
mxm-control authorize mxm-dev
```

This sends response-wrapped AppRole bootstrap material over Tailscale SSH, restarts the local proxy and checks the resulting session. A healthy proxy responds to:

```bash
tailscale ssh mxm@mxm-dev \
  'curl -fsS -o /dev/null -w "OpenBao HTTP %{http_code}\n" \
  http://127.0.0.1:8201/v1/auth/token/lookup-self'
# Expected HTTP 200
```

**Operational note:** The operator login caches a `bao` token but does **not** export `BAO_ADDR` into the calling shell. For direct operator `bao` commands, set `BAO_ADDR` from the private estate service registry. Do not use a generic localhost HTTPS default.

**Observed reliability issue:** Following a later re-authorisation attempt, the proxy was running but initially returned HTTP 403 at AppRole login; its journal eventually showed successful authentication and token renewal several minutes later. Re-authorisation subsequently worked again. The underlying cause and unattended credential-renewal/recovery behaviour remain to be validated before production paper trading.

## 6. Install the MXM PySystemTrade fork and Python environment

On `mxm-dev` as `mxm`, first obtain the constrained GitHub token from the local OpenBao proxy **when private repository access is required**. Do not print or persist token values in this guide:

```bash
export BAO_ADDR=http://127.0.0.1:8201
# An optional short-lived GH_TOKEN may be resolved using the existing
# constrained github/token/mxm-engineering-agent capability.
```

Clone the **MXM fork**, not upstream `pst-group/pysystemtrade`:

```bash
cd ~
git clone https://github.com/moneyexmachina/mxm-pysystemtrade.git
cd ~/mxm-pysystemtrade
git switch develop
# Expected: develop tracks origin/develop; remote is origin only.
```

Use Python 3.12 and Poetry's in-project virtual environment:

```bash
poetry python install 3.12
poetry config virtualenvs.create true --local
poetry config virtualenvs.in-project true --local
poetry env use 3.12
poetry install -E parquet
```

Recorded successful environment on 20 November 2026: Python 3.12.15, PyMongo 4.20.0, PyArrow 25.0.1, with the virtual environment at `~/mxm-pysystemtrade/.venv/`. The exact package versions are observations, not a substitute for the repository's resolved lockfile.

Verify without displaying secrets:

```bash
.venv/bin/python --version
.venv/bin/python -c 'import pymongo, pyarrow; print("MongoDB/Parquet dependencies OK")'
```

### 6.1 Initial private configuration

Create an **untracked**, owner-only `~/mxm-pysystemtrade/private/private_config.yaml` before the credential-injection utility is run:

```yaml
mongo_db: mxm_pysystemtrade
mongo_host: 127.0.0.1
mongo_port: 27017
parquet_store: /srv/mxm/pysystemtrade/parquet
```

The configuration is local to the installation; do not commit the eventual authenticated MongoDB URI. This file must exist before running the configuration writer described below.

## 7. L3 — MongoDB service

The MongoDB deployment is declared under:

```text
mxm-estate/stacks/mxm-dev/l3/mongodb/
```

Apply its Ansible deployment from `forge`:

```bash
mxm-control check ansible --root ~/mxm-estate/stacks/mxm-dev/l3/mongodb
mxm-control apply ansible --root ~/mxm-estate/stacks/mxm-dev/l3/mongodb
```

Commissioned implementation:

- Rootful Podman container `mxm-mongodb`, controlled by a systemd Quadlet (`/etc/containers/systemd/mongodb.container`).
- MongoDB 8.0 image pinned by digest in the estate configuration.
- Host port mapping limited to `127.0.0.1:27017:27017`, with MongoDB authentication enabled.
- Persistent data under `/srv/mxm/pysystemtrade/mongodb` (container data ownership UID/GID 999; restrictive permissions).
- Container process configured with `User=999:999`; the recorded environment required this to avoid an AppArmor/`gosu` issue.

Verify locally:

```bash
tailscale ssh mxm@mxm-dev \
  'sudo -n podman ps --filter name=mxm-mongodb'
```

**Backup boundary:** An OpenBao Raft snapshot does not back up MongoDB data. The MongoDB data directory has independent persistence and will require its own backup/restore test before production use.

## 8. Commission the MongoDB administrator

`mxm-control` supplies two Python scripts:

```text
scripts/initialize_mongodb_admin.py
scripts/mongodb_admin_worker.py
```

A legacy `initialize_mongodb_admin.js` may also still be present in the repository; **the successful commissioning path is the Python/PyMongo worker**, not the abandoned JavaScript bootstrap attempts.

The administrator is `mxm-admin`, with its password held in Proton Pass under the estate's MongoDB L3 credential bindings. The operator-facing script uses `run_with_credentials`, Tailscale SSH and the remote Python 3.12 environment. First-user creation uses MongoDB's localhost exception inside the container network namespace, then independently verifies the `root` role via PyMongo. It never resets an existing password.

On `forge`:

```bash
cd ~/mxm-control
poetry run python scripts/initialize_mongodb_admin.py \
  --root ~/mxm-estate/stacks/mxm-dev/l3/mongodb
# Expected: OK: MongoDB administrator created and independently verified
# On rerun: OK: MongoDB administrator already present and verified
```

Do **not** reset the MongoDB data directory merely because administration verification fails; investigate authority and user state first.

## 9. OpenBao migration 009 — narrow application-secret authority

The second migration extends the same `mxm-dev` identity and the standing human `security-admin` policy:

```text
mxm-infra/openbao/migrations/009-mxm-dev-pysystemtrade-mongodb/
  apply.sh
  security-admin.hcl
  mxm-dev.hcl
```

Resulting KV-v2 secret path:

```text
kv/mxm-dev/pysystemtrade/mongodb
```

Effective ACL paths:

- `security-admin`: `create`, `read`, `update` on the exact `kv/data/mxm-dev/pysystemtrade/mongodb` path, plus exact metadata read.
- `mxm-dev`: **read only** on the exact same KV-v2 data path.
- No blanket `kv/` listing or full-store data access for either identity.

Migration 009 is **policy-only**. It does not provision the password. Its `apply.sh` checks that installed policies are compatible with the predecessor or desired state, while ignoring comments/blank lines, then updates and verifies both policies. The `mxm-dev` AppRole itself remains unchanged.

From the operator workstation, with `BAO_ADDR` set to the estate-resolved HTTPS origin:

```bash
mxm-control openbao login
cd ~/mxm-infra/openbao/migrations/009-mxm-dev-pysystemtrade-mongodb
bash -n apply.sh
./apply.sh

cmp security-admin.hcl <(bao policy read security-admin)  # May differ in comments
cmp mxm-dev.hcl <(bao policy read mxm-dev)
```

**Predecessor caveat:** The installed `security-admin` policy had a harmless comment-line difference from migration 002. The updated migration 009 preflight compares non-comment, nonblank policy lines rather than requiring exact historical file bytes. This is still intended to reject ACL drift. On a rebuild from scratch, apply migrations in their intended order; don't rerun migration 008 after migration 009 has expanded its policy.

## 10. Provision restricted MongoDB application credentials and user

The commissioning mechanism is in `mxm-control`:

```text
scripts/initialize_mongodb_pysystemtrade.py
scripts/mongodb_pysystemtrade_worker.py
```

From `forge` with an authenticated OpenBao `security-admin` operator session:

```bash
cd ~/mxm-control
mxm-control openbao login
poetry run python scripts/initialize_mongodb_pysystemtrade.py \
  --root ~/mxm-estate/stacks/mxm-dev/l3/mongodb
# Expected first run: OK: PySystemTrade MongoDB user created and verified
```

The script:

1. Resolves the MongoDB admin credential from Proton Pass and the OpenBao endpoint from the private estate registry.
2. Reads the KV-v2 application secret or generates a random password and stores it with **create-only CAS=0** semantics; it does not rotate an existing secret.
3. Streams both credentials through Tailscale SSH **stdin** to `mongodb_pysystemtrade_worker.py`.
4. Creates `pysystemtrade` in the `mxm_pysystemtrade` authentication database with only the `readWrite` role on that database, or verifies the existing account.
5. Independently authenticates as the restricted user and verifies the identity; mismatches fail without silent password or role changes.

Run it a second time to verify idempotency; expected outcome is `already present and verified`. If the KV secret exists but is inaccessible, investigate access rather than attempting manual overwrite.

## 11. Generate the authenticated MongoDB URI in PySystemTrade's config

We deliberately **did not modify PySystemTrade's MongoDB connection logic**. Its existing `sysdata/mongodb/mongo_connection.py` recognises a `mongodb://` URI in `mongo_host` and passes it to PyMongo.

The one-off configuration writer lives in `mxm-control`:

```text
scripts/configure_pysystemtrade_mongodb.py
```

It runs as `mxm` on `mxm-dev`, fetches the app credential through the host-local OpenBao proxy, URL-encodes the password, and atomically replaces **only** the `mongo_host` line of the existing `private_config.yaml`. The file remains mode `0600`. The password is never printed.

From `forge`:

```bash
cd ~/mxm-control
tailscale ssh mxm@mxm-dev 'python3 -' \
  < scripts/configure_pysystemtrade_mongodb.py
# Expected: OK: PySystemTrade MongoDB URI updated; config mode 0600
```

The resulting config has this **schematic** form (do not paste an actual password into documentation):

```yaml
mongo_db: mxm_pysystemtrade
mongo_host: "mongodb://pysystemtrade:<URL-ENCODED-SECRET>@127.0.0.1:27017/?authSource=mxm_pysystemtrade"
mongo_port: 27017
parquet_store: /srv/mxm/pysystemtrade/parquet
```

The runtime PySystemTrade process currently reads this static local file; **direct application integration with OpenBao is explicitly deferred** until later MXM adaptation work. Re-run the writer after intentional password rotation.

## 12. End-to-end storage verification

These checks were completed successfully on 23 November 2026. Run on `mxm-dev` in `~/mxm-pysystemtrade`.

### 12.1 MongoDB through the unmodified PySystemTrade connection factory

```bash
cd ~/mxm-pysystemtrade
.venv/bin/python - <<'PY'
from uuid import uuid4
from sysdata.mongodb.mongo_connection import mongoDb

mongo = mongoDb()
status = mongo.db.command("connectionStatus")
users = status["authInfo"]["authenticatedUsers"]
assert {"user": "pysystemtrade", "db": "mxm_pysystemtrade"} in users

collection = mongo.db["_mxm_commissioning_test"]
identifier = str(uuid4())
try:
    collection.insert_one({"_id": identifier, "test": "ok"})
    assert collection.find_one({"_id": identifier})["test"] == "ok"
finally:
    collection.delete_one({"_id": identifier})

print("OK: PySystemTrade MongoDB authentication and read/write verified")
PY
```

An incidental PyMongo heartbeat cancellation may be logged as the Python process exits; the successful authentication and read/write assertion is the relevant functional result.

### 12.2 PyArrow Parquet round-trip via configured storage directory

```bash
cd ~/mxm-pysystemtrade
.venv/bin/python - <<'PY'
from pathlib import Path
from tempfile import TemporaryDirectory

import pyarrow as pa
import pyarrow.parquet as pq
from sysdata.config.production_config import get_production_config

root = Path(get_production_config().parquet_store)
assert root.is_dir(), f"Parquet directory missing: {root}"

expected = pa.table({
    "instrument": ["AEX", "BUND", "SP500"],
    "price": [950.25, 132.48, 6100.75],
})
with TemporaryDirectory(prefix=".mxm-parquet-test-", dir=root) as temporary:
    path = Path(temporary) / "test.parquet"
    pq.write_table(expected, path)
    assert pq.read_table(path).equals(expected)

print("OK: PySystemTrade Parquet location and read/write verified")
PY
```

The first run initially failed because the Parquet directory was absent. It was then created manually, validated, and subsequently declared in the merged L2 Ansible playbook. The test verifies **PyArrow and the configured directory**, not yet PySystemTrade's higher-level Parquet data-access classes.

## 13. OpenBao Raft snapshots and off-machine recovery copy

Snapshots were made after the **policy migration 009** and again after the **application password was created**. Both were transported to the designated recovery machine and confirmed with matching SHA-256 hashes and restrictive permissions.

**Important:** A pre-credential snapshot contains the policies but **not** the later application password. Use the post-credential snapshot for recovery of the commissioned identity. All Raft snapshots contain sensitive OpenBao state and must be protected accordingly.

Snapshot on `forge` with authenticated OpenBao operator authority and `BAO_ADDR` set from the estate service registry:

```bash
umask 077
install -d -m 0700 "$HOME/mxm-recovery/openbao"
NAME="openbao-$(date -u +%Y%m%dT%H%M%SZ)-post-mongodb-commissioning.snap"
SNAPSHOT="$HOME/mxm-recovery/openbao/$NAME"
bao operator raft snapshot save "$SNAPSHOT"
chmod 0600 "$SNAPSHOT"
test -s "$SNAPSHOT"
sha256sum "$SNAPSHOT"
```

Transfer over SSH to the private recovery destination declared in the operator's environment:

```bash
# Set RECOVERY_TARGET locally; do not commit its private identity.
: "${RECOVERY_TARGET:?Set the configured recovery SSH target}"
ssh "$RECOVERY_TARGET" \
  "set -eu; umask 077; install -d -m 0700 \"\$HOME/mxm-recovery/openbao\"; \
   set -C; cat > \"\$HOME/mxm-recovery/openbao/$NAME\"" \
  < "$SNAPSHOT"

sha256sum "$SNAPSHOT"
ssh "$RECOVERY_TARGET" \
  "sha256sum \"\$HOME/mxm-recovery/openbao/$NAME\""
ssh "$RECOVERY_TARGET" \
  "stat -c '%a %n' \"\$HOME/mxm-recovery/openbao/$NAME\""
# Require matching SHA-256 and destination mode 600.
```

This is an OpenBao backup only. It **does not** include the MongoDB data volume, the PySystemTrade private config, or Parquet data.

## 14. State at completion and remaining prerequisites

**Validated as of 23 November 2026:**

- [x] `mxm-dev` running Ubuntu with the corrected kernel and host facilities.
- [x] MongoDB deployed under Podman with persistent host storage.
- [x] Administrator commissioned and verified through PyMongo.
- [x] OpenBao migrations 008 and 009 applied; restricted AppRole policy in place.
- [x] MongoDB application password stored in OpenBao KV-v2; snapshots archived off-machine.
- [x] Restricted `pysystemtrade` MongoDB account independently authenticated.
- [x] PySystemTrade fork installed under Python 3.12 with Parquet extra.
- [x] Authenticated MongoDB URI generated in `private_config.yaml` (mode `0600`).
- [x] MongoDB and Parquet round-trip tests passed.
- [x] L2 Parquet-directory provisioning and related control/estate changes merged; local-only `mxm-infra` migration history committed.

**Not yet covered by this runbook / not yet done:**

- [ ] IBKR Gateway/API installation, authorisation and account configuration.
- [ ] Futures reference data, historical prices, adjusted prices and system initialisation.
- [ ] PySystemTrade's own Parquet storage-class integration test.
- [ ] MongoDB and Parquet backup/restore procedures, separate from OpenBao snapshots.
- [ ] Confirmation that OpenBao proxy automatically recovers after token/SecretID lifecycle expiry without operator intervention.
- [ ] Fully automated workstation/bootstrap commissioning on a replacement `mxm-dev`.
- [ ] A create-before-destroy L1 replacement workflow that cannot retire the existing VM prematurely.

**Next chapter:** document the PySystemTrade initialisation scripts and their dependency order under a separate MXM guide. Do not add IBKR or strategy setup to these infrastructure prerequisites prematurely.
