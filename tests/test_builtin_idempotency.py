#!/usr/bin/env python3
"""Prove end-to-end idempotency for every task replaced with ansible.builtin.

Each test runs the real `ansible-playbook` binary against localhost using
stateful stub executables for host-level tools (timedatectl, getenforce,
setenforce, getsebool, setsebool, semanage, restorecon, mountpoint, mount,
firewall-cmd, firewall-offline-cmd) and verifies:
  1. Run 1 applies the desired configuration (changed > 0, failed == 0).
  2. Run 2 against the already-configured state makes zero changes (changed == 0).
  3. Drift (changed opts, removed CIDR, changed fcontext type) triggers an update
     and the following run returns to changed == 0.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


def _read_recap_changed(output: str) -> tuple[int, int, int]:
    """Return (changed, unreachable, failed) from ansible-playbook recap."""
    match = re.search(
        r"localhost\s*:\s*ok=\d+\s+changed=(\d+)\s+unreachable=(\d+)\s+failed=(\d+)",
        output,
    )
    if not match:
        raise AssertionError(f"Could not find PLAY RECAP in output:\n{output}")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _write_exec(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _rewrite_role_tasks(tasks: list[dict], replacements: dict[str, str]) -> list[dict]:
    """Rewrite absolute host binary paths to temp stub paths."""
    raw = yaml.safe_dump(tasks, sort_keys=False)
    for src, dst in replacements.items():
        raw = raw.replace(src, dst)
    return yaml.safe_load(raw)


def _run_tasks(
    workdir: Path,
    tasks: list[dict],
    extra_vars: dict | None = None,
) -> tuple[int, int, int, str]:
    playbook = workdir / "play.yml"
    play = [
        {
            "name": "Idempotency test",
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "vars": extra_vars or {},
            "tasks": tasks,
        }
    ]
    playbook.write_text(yaml.safe_dump(play, sort_keys=False), encoding="utf-8")

    env = os.environ.copy()
    env["HOME"] = str(workdir / "home")
    env["ANSIBLE_HOME"] = str(workdir / "home" / ".ansible")
    env["ANSIBLE_LOCAL_TEMP"] = str(workdir / "tmp")
    env["ANSIBLE_REMOTE_TEMP"] = str(workdir / "tmp")
    env["ANSIBLE_NOCOLOR"] = "1"
    env["PATH"] = f"{workdir / 'bin'}:{env.get('PATH', '')}"
    (workdir / "home").mkdir(exist_ok=True)
    (workdir / "tmp").mkdir(exist_ok=True)

    proc = subprocess.run(
        ["ansible-playbook", "-i", "localhost,", str(playbook)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    out = proc.stdout + "\n" + proc.stderr
    if proc.returncode != 0:
        raise AssertionError(f"ansible-playbook failed (rc={proc.returncode}):\n{out}")
    changed, unreachable, failed = _read_recap_changed(out)
    return changed, unreachable, failed, out


class BuiltinIdempotencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="ansible-idemp-"))
        self.bindir = self.tmpdir / "bin"
        self.bindir.mkdir()
        self.state_file = self.tmpdir / "state.json"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _save_state(self, data: dict) -> None:
        self.state_file.write_text(json.dumps(data), encoding="utf-8")

    def _load_state(self) -> dict:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def test_configure_timezone_is_idempotent(self) -> None:
        self._save_state({"timezone": "UTC"})
        stub = self.bindir / "timedatectl"
        _write_exec(
            stub,
            f"""#!/usr/bin/env python3
import json, sys
p = {str(self.state_file)!r}
s = json.load(open(p))
if sys.argv[1:4] == ["show", "--property=Timezone", "--value"]:
    print(s["timezone"])
elif sys.argv[1] == "set-timezone":
    s["timezone"] = sys.argv[2]
    json.dump(s, open(p, "w"))
else:
    sys.exit(2)
""",
        )
        raw = yaml.safe_load(
            (REPO_ROOT / "roles/configure_timezone/tasks/main.yml").read_text(encoding="utf-8")
        )
        tasks = _rewrite_role_tasks(raw, {"/usr/bin/timedatectl": str(stub)})

        changed1, unreach1, fail1, _ = _run_tasks(self.tmpdir, tasks)
        self.assertEqual((changed1, unreach1, fail1), (1, 0, 0))
        self.assertEqual(self._load_state()["timezone"], "US/Eastern")

        changed2, unreach2, fail2, _ = _run_tasks(self.tmpdir, tasks)
        self.assertEqual((changed2, unreach2, fail2), (0, 0, 0))

    def test_standard_selinux_is_idempotent_and_handles_fcontext_drift(self) -> None:
        selinux_cfg = self.tmpdir / "selinux_config"
        selinux_cfg.write_text("SELINUX=permissive\nSELINUXTYPE=minimum\n", encoding="utf-8")
        self._save_state(
            {
                "mode": "Permissive",
                "bools": {"container_manage_cgroup": "off", "httpd_can_network_connect": "off"},
                "fcontexts": {},
                "restored": [],
            }
        )
        getenforce = self.bindir / "getenforce"
        setenforce = self.bindir / "setenforce"
        getsebool = self.bindir / "getsebool"
        setsebool = self.bindir / "setsebool"
        semanage = self.bindir / "semanage"
        restorecon = self.bindir / "restorecon"

        _write_exec(
            getenforce,
            f"""#!/usr/bin/env python3
import json
print(json.load(open({str(self.state_file)!r}))["mode"])
""",
        )
        _write_exec(
            setenforce,
            f"""#!/usr/bin/env python3
import json, sys
p = {str(self.state_file)!r}
s = json.load(open(p))
s["mode"] = "Enforcing" if sys.argv[1] == "1" else "Permissive"
json.dump(s, open(p, "w"))
""",
        )
        _write_exec(
            getsebool,
            f"""#!/usr/bin/env python3
import json, sys
s = json.load(open({str(self.state_file)!r}))
print(f"{{sys.argv[1]}} --> {{s['bools'][sys.argv[1]]}}")
""",
        )
        _write_exec(
            setsebool,
            f"""#!/usr/bin/env python3
import json, sys
p = {str(self.state_file)!r}
args = [a for a in sys.argv[1:] if a != "-P"]
s = json.load(open(p))
s["bools"][args[0]] = args[1]
json.dump(s, open(p, "w"))
""",
        )
        _write_exec(
            semanage,
            f"""#!/usr/bin/env python3
import json, sys
p = {str(self.state_file)!r}
s = json.load(open(p))
args = sys.argv[1:]
if args == ["fcontext", "-l", "-C", "-n"]:
    for target, setype in s["fcontexts"].items():
        print(f"{{target:<48}} all files          system_u:object_r:{{setype}}:s0 ")
elif args[:2] == ["fcontext", "-a"]:
    t_idx = args.index("-t")
    s["fcontexts"][args[-1]] = args[t_idx + 1]
    json.dump(s, open(p, "w"))
elif args[:2] == ["fcontext", "-m"]:
    t_idx = args.index("-t")
    assert args[-1] in s["fcontexts"], f"cannot modify missing target {{args[-1]}}"
    s["fcontexts"][args[-1]] = args[t_idx + 1]
    json.dump(s, open(p, "w"))
elif args[:2] == ["fcontext", "-d"]:
    s["fcontexts"].pop(args[-1], None)
    json.dump(s, open(p, "w"))
else:
    sys.exit(2)
""",
        )
        _write_exec(
            restorecon,
            f"""#!/usr/bin/env python3
import json, sys
p = {str(self.state_file)!r}
s = json.load(open(p))
s["restored"].append(sys.argv[-1])
json.dump(s, open(p, "w"))
""",
        )

        raw = yaml.safe_load(
            (REPO_ROOT / "roles/standard_selinux/tasks/main.yml").read_text(encoding="utf-8")
        )
        # Keep everything between selinux config and semodule_list check
        subset = [
            t
            for t in raw
            if t["name"]
            not in (
                "Install SELinux management utilities",
                "Check installed SELinux modules",
                "Install Podman BPF SELinux policy from private temporary files",
            )
        ]
        tasks = _rewrite_role_tasks(
            subset,
            {
                "/etc/selinux/config": str(selinux_cfg),
                "/usr/sbin/getenforce": str(getenforce),
                "/usr/sbin/setenforce": str(setenforce),
                "/usr/sbin/getsebool": str(getsebool),
                "/usr/sbin/setsebool": str(setsebool),
                "/usr/sbin/semanage": str(semanage),
                "/usr/sbin/restorecon": str(restorecon),
            },
        )
        vars_v1 = {
            "standard_selinux_extra_booleans": [
                {"name": "httpd_can_network_connect", "state": True, "persistent": True}
            ],
            "standard_selinux_extra_fcontexts": [
                {"target": "/srv/data(/.*)?", "setype": "container_file_t"}
            ],
        }
        changed1, _, _, _ = _run_tasks(self.tmpdir, tasks, vars_v1)
        self.assertGreater(changed1, 0)
        state = self._load_state()
        self.assertEqual(state["mode"], "Enforcing")
        self.assertEqual(state["bools"]["container_manage_cgroup"], "on")
        self.assertEqual(state["bools"]["httpd_can_network_connect"], "on")
        self.assertEqual(state["fcontexts"]["/srv/data(/.*)?"], "container_file_t")
        self.assertEqual(state["restored"], ["/srv/data(/.*)?"])

        # Second run: strictly zero changes
        changed2, _, _, _ = _run_tasks(self.tmpdir, tasks, vars_v1)
        self.assertEqual(changed2, 0)

        # Drift: change fcontext type -> uses -m and runs restorecon
        vars_v2 = {
            "standard_selinux_extra_booleans": vars_v1["standard_selinux_extra_booleans"],
            "standard_selinux_extra_fcontexts": [
                {"target": "/srv/data(/.*)?", "setype": "svirt_sandbox_file_t"}
            ],
        }
        changed3, _, _, _ = _run_tasks(self.tmpdir, tasks, vars_v2)
        self.assertEqual(changed3, 2)  # semanage -m + restorecon
        self.assertEqual(
            self._load_state()["fcontexts"]["/srv/data(/.*)?"], "svirt_sandbox_file_t"
        )

        # Fourth run: strictly zero changes again
        changed4, _, _, _ = _run_tasks(self.tmpdir, tasks, vars_v2)
        self.assertEqual(changed4, 0)

    def test_mount_tasks_are_idempotent_and_remount_on_opts_change(self) -> None:
        fstab = self.tmpdir / "fstab"
        fstab.write_text("# header\n", encoding="utf-8")
        mount_dir = self.tmpdir / "data_drive"
        self._save_state({"mounted": [], "remounted": []})

        mountpoint = self.bindir / "mountpoint"
        mount = self.bindir / "mount"
        _write_exec(
            mountpoint,
            f"""#!/usr/bin/env python3
import json, sys
s = json.load(open({str(self.state_file)!r}))
sys.exit(0 if sys.argv[-1] in s["mounted"] else 1)
""",
        )
        _write_exec(
            mount,
            f"""#!/usr/bin/env python3
import json, sys
p = {str(self.state_file)!r}
s = json.load(open(p))
if sys.argv[1:3] == ["-o", "remount"]:
    s["remounted"].append(sys.argv[3])
else:
    if sys.argv[1] not in s["mounted"]:
        s["mounted"].append(sys.argv[1])
json.dump(s, open(p, "w"))
""",
        )

        raw = yaml.safe_load(
            (REPO_ROOT / "roles/data_disk/tasks/main.yml").read_text(encoding="utf-8")
        )
        subset = [
            t
            for t in raw
            if t["name"]
            not in (
                "Validate data disk inputs before changing the host",
                "Set data disk root ownership",
                "Check the data disk is mounted",
            )
        ]
        # Avoid chowning to root under unprivileged test user
        for t in subset:
            if "ansible.builtin.file" in t:
                t["ansible.builtin.file"].pop("owner", None)
                t["ansible.builtin.file"].pop("group", None)
        tasks = _rewrite_role_tasks(
            subset,
            {
                "/etc/fstab": str(fstab),
                "/usr/bin/mount": str(mount),
            },
        )
        vars_v1 = {
            "data_disk": "UUID=1111-2222",
            "data_disk_mount_path": str(mount_dir),
        }
        changed1, _, _, _ = _run_tasks(self.tmpdir, tasks, vars_v1)
        self.assertEqual(changed1, 3)  # mkdir + fstab + mount
        self.assertIn(str(mount_dir), self._load_state()["mounted"])
        self.assertIn(
            f"UUID=1111-2222 {mount_dir} ext4 rw,auto 0 0",
            fstab.read_text(encoding="utf-8"),
        )

        # Second run: strictly zero changes
        changed2, _, _, _ = _run_tasks(self.tmpdir, tasks, vars_v1)
        self.assertEqual(changed2, 0)

        # Simulate fstab drift (opts changed while mounted) -> triggers remount
        fstab.write_text(
            f"# header\nUUID=1111-2222 {mount_dir} ext4 rw,noauto 0 0\n",
            encoding="utf-8",
        )
        changed3, _, _, _ = _run_tasks(self.tmpdir, tasks, vars_v1)
        self.assertEqual(changed3, 2)  # fstab update + remount
        self.assertEqual(self._load_state()["remounted"], [str(mount_dir)])

        # Fourth run: strictly zero changes again
        changed4, _, _, _ = _run_tasks(self.tmpdir, tasks, vars_v1)
        self.assertEqual(changed4, 0)

    def _run_firewalld_mode(self, offline: bool) -> None:
        self._save_state(
            {
                "zones": {
                    "public": {
                        "target": "default",
                        "services": ["ssh", "cockpit", "dhcpv6-client", "mdns"],
                        "ports": ["22/tcp"],
                        "sources": [],
                        "icmp_blocks": [],
                        "icmp_block_inversion": False,
                        "interfaces": [],
                    }
                },
                "reloads": 0,
            }
        )
        stub_script = f"""#!/usr/bin/env python3
import json, sys
p = {str(self.state_file)!r}
s = json.load(open(p))
args = [a for a in sys.argv[1:] if a != "--permanent"]
if args == ["--reload"]:
    s["reloads"] += 1
    json.dump(s, open(p, "w"))
    sys.exit(0)
if args == ["--get-zones"]:
    print(" ".join(sorted(s["zones"].keys())))
    sys.exit(0)
for a in args:
    if a.startswith("--new-zone="):
        z = a.split("=", 1)[1]
        if z in s["zones"]:
            print(f"Error: NAME_CONFLICT: new_zone(): '{{z}}'", file=sys.stderr)
            sys.exit(26)
        s["zones"][z] = {{
            "target": "default",
            "services": [],
            "ports": [],
            "sources": [],
            "icmp_blocks": [],
            "icmp_block_inversion": False,
            "interfaces": [],
        }}
        json.dump(s, open(p, "w"))
        sys.exit(0)
zone = next((a.split("=", 1)[1] for a in args if a.startswith("--zone=")), None)
if not zone:
    sys.exit(2)
z = s["zones"][zone]
for a in args:
    if a == "--get-target":
        print(z["target"])
    elif a.startswith("--set-target="):
        z["target"] = a.split("=", 1)[1]
        json.dump(s, open(p, "w"))
    elif a == "--list-sources":
        print(" ".join(z["sources"]))
    elif a.startswith("--add-source="):
        v = a.split("=", 1)[1]
        if v in z["sources"]:
            print(f"Warning: ALREADY_ENABLED: {{v}}", file=sys.stderr)
        else:
            z["sources"].append(v)
            json.dump(s, open(p, "w"))
    elif a.startswith("--remove-source="):
        v = a.split("=", 1)[1]
        if v not in z["sources"]:
            print(f"Warning: NOT_ENABLED: {{v}}", file=sys.stderr)
        else:
            z["sources"].remove(v)
            json.dump(s, open(p, "w"))
    elif a == "--query-icmp-block-inversion":
        sys.exit(0 if z["icmp_block_inversion"] else 1)
    elif a == "--add-icmp-block-inversion":
        z["icmp_block_inversion"] = True
        json.dump(s, open(p, "w"))
    elif a.startswith("--add-service="):
        v = a.split("=", 1)[1]
        if v in z["services"]:
            print(f"Warning: ALREADY_ENABLED: {{v}}", file=sys.stderr)
        else:
            z["services"].append(v)
            json.dump(s, open(p, "w"))
    elif a.startswith("--remove-service=") or a.startswith("--remove-service-from-zone="):
        if {str(offline)!r} and a.startswith("--remove-service="):
            print("usage: see firewall-offline-cmd man page\\nCan't use lokkit options with other options.", file=sys.stderr)
            sys.exit(2)
        v = a.split("=", 1)[1]
        if v not in z["services"]:
            print(f"Warning: NOT_ENABLED: {{v}}", file=sys.stderr)
        else:
            z["services"].remove(v)
            json.dump(s, open(p, "w"))
    elif a.startswith("--remove-port="):
        v = a.split("=", 1)[1]
        if v not in z["ports"]:
            print(f"Warning: NOT_ENABLED: {{v}}", file=sys.stderr)
        else:
            z["ports"].remove(v)
            json.dump(s, open(p, "w"))
    elif a.startswith("--add-icmp-block="):
        v = a.split("=", 1)[1]
        if v in z["icmp_blocks"]:
            print(f"Warning: ALREADY_ENABLED: {{v}}", file=sys.stderr)
        else:
            z["icmp_blocks"].append(v)
            json.dump(s, open(p, "w"))
    elif a.startswith("--add-interface="):
        v = a.split("=", 1)[1]
        if v in z["interfaces"]:
            print(f"Warning: ALREADY_ENABLED: {{v}}", file=sys.stderr)
        else:
            z["interfaces"].append(v)
            json.dump(s, open(p, "w"))
"""
        fw_cmd = self.bindir / "firewall-cmd"
        fw_offline = self.bindir / "firewall-offline-cmd"
        _write_exec(fw_cmd, stub_script)
        _write_exec(fw_offline, stub_script)

        raw = yaml.safe_load(
            (REPO_ROOT / "roles/standard_firewalld/tasks/main.yml").read_text(encoding="utf-8")
        )
        subset = [
            t
            for t in raw
            if t["name"]
            not in (
                "Validate firewalld ingress inputs",
                "Validate management_network CIDRs",
                "Install firewalld",
                "Enable firewalld",
                "Start firewalld",
            )
        ]
        tasks = _rewrite_role_tasks(
            subset,
            {
                "/usr/bin/firewall-offline-cmd": str(fw_offline),
                "/usr/bin/firewall-cmd": str(fw_cmd),
            },
        )
        vars_v1 = {
            "apply_runtime_changes_on_reboot": offline,
            "default_interface": "eth0",
            "management_network": ["10.0.0.0/24", "10.0.1.0/24"],
            "ip_ansible": "10.0.0.5/32",
        }
        changed1, _, _, _ = _run_tasks(self.tmpdir, tasks, vars_v1)
        self.assertGreater(changed1, 0)
        state = self._load_state()
        self.assertEqual(state["zones"]["public"]["target"], "DROP")
        self.assertEqual(state["zones"]["public"]["services"], [])
        self.assertEqual(state["zones"]["public"]["ports"], [])
        self.assertEqual(state["zones"]["public"]["interfaces"], ["eth0"])
        self.assertEqual(state["zones"]["homelab"]["target"], "DROP")
        self.assertTrue(state["zones"]["homelab"]["icmp_block_inversion"])
        self.assertEqual(
            sorted(state["zones"]["homelab"]["sources"]),
            ["10.0.0.0/24", "10.0.0.5/32", "10.0.1.0/24"],
        )
        self.assertEqual(state["reloads"], 0 if offline else 1)

        # Second run: strictly zero changes!
        changed2, _, _, _ = _run_tasks(self.tmpdir, tasks, vars_v1)
        self.assertEqual(changed2, 0)

        # Drift: remove 10.0.1.0/24 and add 10.0.2.0/24
        vars_v2 = dict(vars_v1, management_network=["10.0.0.0/24", "10.0.2.0/24"])
        changed3, _, _, _ = _run_tasks(self.tmpdir, tasks, vars_v2)
        self.assertEqual(changed3, 2)  # remove stale + add new
        self.assertEqual(
            sorted(self._load_state()["zones"]["homelab"]["sources"]),
            ["10.0.0.0/24", "10.0.0.5/32", "10.0.2.0/24"],
        )

        # Fourth run: strictly zero changes again!
        changed4, _, _, _ = _run_tasks(self.tmpdir, tasks, vars_v2)
        self.assertEqual(changed4, 0)

    def test_standard_firewalld_online_is_idempotent(self) -> None:
        self._run_firewalld_mode(offline=False)

    def test_standard_firewalld_offline_is_idempotent(self) -> None:
        self._run_firewalld_mode(offline=True)


if __name__ == "__main__":
    unittest.main()
