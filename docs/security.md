# Security Posture

This repo targets pragmatic homelab hardening for the maintained VM1 deployment. VM1 is a single Rocky Linux 10 host running rootful Podman services behind Traefik, with SELinux enforcing and firewalld limiting direct host ingress.

## Threat Model

Primary risks:

- Public HTTP(S) service compromise through an exposed application.
- Credential leakage from inventory, rendered env files, logs, or backup scripts.
- Accidental supply-chain drift from mutable container tags or unreviewed image pulls.
- Lateral movement from Traefik or an application container into the database/cache network or outbound internet.
- Backup damage or data exposure from permissive filesystem modes.

Out of scope for the current low-disruption design:

- Splitting services across multiple hosts.
- Replacing root-only rendered env files with an external secret manager.
- Encrypting the existing local backup repository by default.

## Baseline Controls

- SSH disables password auth, root login, X11 forwarding, and TCP forwarding by default. `standard_ssh_allow_users` can add an explicit login allowlist after inventory users are standardized.
- Firewalld keeps a drop-by-default model and rejects `0.0.0.0/0` for management and Ansible source CIDRs.
- SELinux remains enforcing on maintained VMs. Host-specific SELinux exceptions should be explicit variables, not ad hoc permissive mode.
- SSH is allowlisted to `user_name`, disables agent and stream-local forwarding, and defaults to no TCP forwarding.
- Every VM1 service route (`network/vm1.yml`) is management-only: Traefik answers only clients inside `management_network`, the user LAN and the VPN. A guard in `tests/test_ansible_regressions.py` fails the build if a route drops it.
- Traefik is the only intended public ingress on ports `80` and `443`. Dashboard/admin routes require management-source allowlisting and BasicAuth.
- Container images are resolved from `artifacts/containers.lock.yml`, deployed as immutable digest refs, pre-pulled by `standard_podman`, and launched with `--pull=never`.
- Containers use explicit network placement, internal app/backend networks for deny-by-default egress, memory/PID limits, `no-new-privileges`, reduced capabilities, and read-only root filesystems where compatible.
- Runtime secrets are rendered under `secret_env_dir` as root-owned `0600` env files. Secret-writing tasks use `no_log: true`.
- playbook-runner, the Ansible control plane once enabled, holds every automation secret. Its vault passwords, SSH keys, and inventories are sealed with AES-256-GCM under a master key that reaches the container only as a Podman secret (never an env var or a file in its data directory or backups). Runs decrypt into a noexec tmpfs, vault passwords reach `ansible-playbook` on inherited pipes, keys load into a per-run `ssh-agent`, memory is capped without swap, and SSH host keys are checked strictly. Its egress network exists because it must reach the git server and every managed host over SSH.
- music-server holds every listener's password in memory, because Subsonic's token scheme needs the plain password on the server. The passwords reach it only in the users file, a Podman secret; its data directory and backups hold only sealed playlists and play history. Its route sets `proxy_access_log: false`, because Subsonic apps put credentials in the query string. ffmpeg is the one program it runs, supervised, with a fixed argument vector. The music is mounted read-only, and the container has no egress.
- Backups use root-owned scripts and restrictive file modes. Temporary backup handling uses private permissions and cleanup traps; remote retention filters must be scoped to files owned by the backup workflow.

## Change Rules

- Do not add a public host port unless it is intentional ingress through Traefik.
- Keep port 443 unreachable from the internet while `traefik_read_timeout` is long (30m by default, for large uploads): the limit holds a slow client's connection that long, and the management allowlist runs only after the request is read. If 443 is ever exposed, lower the timeout first.
- Do not put Traefik on the backend database/cache network.
- Do not add container egress by placing apps on non-internal networks unless the operational need is documented.
- Do not use mutable image references in maintained deployment paths.
- Do not promote a newer container image until its recorded creation time is at least 24 hours old. The one exception is an image this project builds itself, marked `first_party: true` in the lock and confined to `ghcr.io/matthewdavidmiller/`; see [guides/container-image-updates.md](guides/container-image-updates.md#first-party-images).
- Do not hold an image back because it still has fix-available findings. The review tool promotes the newest release of the pinned major line; only a Critical the candidate introduces, or a major version boundary, stops it. See [guides/container-vulnerability-policy.md](guides/container-vulnerability-policy.md).
- Do not cross a major version by editing the lock file alone. A major may change the configuration these roles render, so run the runtime container tests before it reaches VM1.
- Do not remove `no_log` from secret rendering tasks.
- Do not create service paths without explicit owner, group, and mode.
- Document any container that cannot use `--read-only` or `--cap-drop=ALL` with the reason and a test.

## Verification

Before merging security-sensitive changes, run:

```bash
bash scripts/test_supply_chain_policy.sh
bash scripts/test_shell_secret_env.sh
ANSIBLE_LOCAL_TEMP=/tmp/.ansible-local ANSIBLE_REMOTE_TEMP=/tmp/.ansible-remote XDG_CACHE_HOME=/tmp/.cache ansible-lint
ANSIBLE_LOCAL_TEMP=/tmp/.ansible-local ANSIBLE_REMOTE_TEMP=/tmp/.ansible-remote XDG_CACHE_HOME=/tmp/.cache ansible-playbook --syntax-check -i vm1,homelab, vm1.yml
```

For container runtime changes, also run:

```bash
bash scripts/test_container_security.sh static
```

After deploying to VM1, check firewalld zones, service status, container inspect output, and recent SELinux AVC denials.
