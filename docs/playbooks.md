# Playbooks Reference

This document covers the maintained playbooks only. Legacy playbooks are preserved on the separate branch described in [archive.md](archive.md).

---

## `vm1.yml`

**Target:** `vm1`

**Roles (in order):** `standard_ssh` → `standard_qemu_guest_agent` → `standard_update_packages` → `configure_timezone` → `standard_cron` → `dynamic_dns` → `standard_firewalld` → `standard_podman` → `standard_rclone` → `standard_selinux` → `data_disk` → `backup` → `ansible` → `reverse_proxy` → `vaultwarden` → `playbook_runner` → `music_server` → `homedrive` → `standard_cleanup` → `container_network_migration`

**Usage:** Configures VM1, the single maintained Rocky Linux 10 service host. Runtime-affecting changes are staged during the play and become live after `reboot_vms.yml`.

**Notes:** `vm1.yml` resolves maintained service images from `artifacts/containers.lock.yml` and pre-pulls them through `standard_podman`. `standard_update_packages` applies every available Rocky Linux package update during normal convergence. `standard_rclone` must run before `standard_selinux`. All service roles finish before `standard_cleanup`; the final `container_network_migration` coordinator then schedules any queued disruptive migration after every configuration file and unit has been rendered.

---

## `homelab_vms.yml`

**Imports:** `vm1.yml`

**Usage:** Active orchestrator playbook for the homelab.

---

## `update_homelab_vms.yml`

**Imports:** `homelab_vms.yml` → `reboot_vms.yml`

**Usage:** Preferred end-to-end workflow and the weekly OS patch run. Reconfigures and fully patches the maintained VMs, then reboots them so staged runtime changes and new kernel and library packages take effect. Schedule it once a week in playbook-runner.

---

## `reboot_vms.yml`

**Target:** `homelab`

**Usage:** Schedules a reboot of the maintained homelab VMs one minute out, so the current playbook-runner run can finish and record its result before VM1 goes down. A run that succeeds means the reboot was scheduled, not that the host came back: run `show_logs.yml` afterwards to see that it did.

---

## `show_logs.yml`

**Target:** `vm1`

**Usage:** Shows VM1's health and service logs in the run log, so playbook-runner covers what would otherwise need SSH. It changes nothing, and is safe to run or schedule at any time.

**Choosing what to show:** the runner has no argument field, so a template uses tags. No tags shows the overview and then every service. `overview` shows only services, disk, memory, and failed units. `backups` shows the backup jobs: the schedule in root's crontab, which backup, Borg and rclone processes are running now and for how long, whether each Borg repository is locked and by whom (a job waits up to an hour for a lock, which looks like a hang), and the end of each backup log; run it twice a few minutes apart to tell a long backup from a stuck one. `photos` shows whether an iPhone's photo Shortcut reaches VM1: the homedrive image running, when Traefik started and the read timeout in its config, and the photo requests Traefik logged in the last `show_logs_photo_hours` (24): a count by method, path, and status (with `have` split into `yes` and `no` answers), the last `show_logs_photo_failed_lines` (200) that did not succeed, and the last `show_logs_photo_lines` (20) of any status. It also shows homedrive's reason and the photo's name for each failure, from homedrive 0.1.19. No line at all means the phone never reached Traefik, while a line that took long or has an error status means it reached VM1 and stalled; the Photos page's own requests are counted for comparison. `network` adds whether VM1 and Traefik can resolve Let's Encrypt, through each of Traefik's nameservers, with the firewall zones and Podman's network versions; use it when certificates fail with a lookup timeout. A service tag (`traefik`, `vaultwarden`, `playbook_runner`, `music_server`, `homedrive`) shows the overview and that service. Make one template per service you check often.

**For each service:** the unit's state, the lines that look like errors from the last 24 hours, the unit's journal, and the end of the container's log. Container lines come from the journal, so they are still there after a failed container has been removed. A service that is not deployed shows `LoadState=not-found`. `show_logs_lines` (60) and `show_logs_since` (24h) can be set in the inventory.

**Privacy:** the run log holds these lines, including client addresses and paths from Traefik's access log, and the names of photos that failed to upload. Only the runner's administrator can read it, and it is sealed at rest.

---

## `homedrive_import.yml`

**Target:** `vm1`

**Usage:** One-shot bulk load of the previous file service's files tree (`<nextcloud_path>/data/<homedrive_main_user>/files`) into a homedrive drive, followed by the checks the migration needs. It needs homedrive 0.1.4 or later. Run it after `vm1.yml` has deployed homedrive. It is not part of `update_homelab_vms.yml`. Re-running is safe. See [guides/homedrive.md](guides/homedrive.md#importing-the-previous-file-service).

**Keep the source's files as they are between full checks.** Starting the Nextcloud container relabels its whole data tree, which changes every file's change time, and a hash is reused only while the file's inode, size, modification time and change time are all unchanged. `vm1.yml` leaves the Nextcloud stack stopped (`nextcloud_stack_deploy`), so a later run does not invalidate the hash cache. The `cache:` line in the full check's output says how many cached entries loaded and which field had moved for those that missed.

**A run with no tags** reads only what the drive lacks, so it takes minutes, not hours. `verify-tree --quick` lists every source path the drive lacks, by size and without reading files, and the play stops before writing anything if more than `homedrive_import_max_missing` (100) are missing. That means the wrong user or source, or a sync client that has not finished uploading. `import-tree --only-missing` then adds the missing files, without old versions, and leaves every path the drive has unread. A second quick check must find nothing missing.

**The `full` tag** (a template of its own, with a long timeout) runs the slow checks that must pass before the source is retired: `verify-tree` compares every source file byte for byte, `fsck --deep` reads every version back, and `gc --dry-run` shows what collection would free. The play fails unless `verify-tree` and `fsck` are both clean. The source's hashes are kept in `homedrive_import_cache_dir` (`/var/lib/homedrive_import`), so a later run, or one that was cut off, reads only files that changed since. `-e homedrive_import_fresh=true` reads everything afresh.

Both slow checks read with several threads (homedrive 0.1.10 or later). `fsck --deep` reads each chunk once however many versions share it and recomputes the file hash of the current versions; the older and trashed versions have every chunk verified against its own ID. It logs its progress on the server (`podman logs homedrive`) every half minute. `homedrive_import_jobs` sets the threads `verify-tree` hashes with (up to 4 by default), and `homedrive_import_fsck_args` (default `--deep`) can add `--all-files`, to recompute the file hash of every old and trashed version too (this can read far more than the store holds), and `--jobs=N`.

**Inventory:** `homedrive_import_user` defaults to `homedrive_main_user` (or `nextcloud_homelab_user` in an older inventory) and must be one of `homedrive_users`. `homedrive_import_src`, `homedrive_import_dest` (the drive's root by default), `homedrive_import_max_missing`, `homedrive_import_cache_dir`, and `homedrive_import_timeout_s` (24 hours per step) can be overridden; the cache may not be inside, or contain, the source or the store. The full output, file names included, goes to `/var/log/homedrive_import.log`; the run log shows summaries and at most 50 file lines per step.

**Reviewed differences:** a full check can find differences that have been looked into and are harmless, such as files you have edited in the drive since the copy, or files re-saved in the source with their metadata rewritten. List them in `homedrive_import_accepted`, in the inventory and never in this repository, because it names files: lines of `<sha256>  <path>`, the path under the source and the SHA-256 of the source content that was reviewed. A missing or different file is accepted only while its source still has exactly that content, so an edit after the review is reported again, marked "reviewed, but changed since", and a file not listed is never accepted. The summary counts what was accepted. The play checks the format, writes the list to a root-only file in the cache folder (never to the run log), removes it again when the variable is empty, and refuses to run with a list on a homedrive older than 0.1.8, which would ignore it.

**Isolation:** the import runs in a one-off container from the running server's image with no network, the source and the store both mounted read-only, the cache directory its only writable mount, and SELinux separation off for that container only, so neither tree is relabeled. It reads the Nextcloud files through their group, and writes to the drive only through the server's admin socket.

---

## `run_backups.yml`

**Target:** `vm1`

**Usage:** Takes a fresh backup now, the same way the nightly jobs do: before a change, or to check that backups work, without SSH. It runs each backup script that root's crontab schedules on VM1, so a backup that is not set up there is passed over, and each one goes where the nightly one goes (homedrive). It is not part of `update_homelab_vms.yml`.

**Choosing what to run:** no tags runs them all, in this order, with the homedrive store last so it holds the others: `vaultwarden`, `playbook_runner`, `music_server`, `homedrive`. A tag runs one. `homedrive` (a Borg run of the whole store) can take a long time, so give a template that runs it a long timeout.

**The restore drills:** nothing runs homedrive's restore drill on a schedule; these tags are how to start it. `drill_light` restores a random sample of files (`homedrive_drill_sample`, 20) from the newest store archive and checks each against the drive, extracting only the store's metadata and what those files need: minutes, and little scratch space. `drill_full` restores and checks every file: hours of disk and CPU and about twice the store's size of scratch space, so give its template a long timeout and run it when VM1 is quiet. A run without tags never starts either. They run where `homedrive_drill_path` is set, which homedrive's backup does by default, and their results also show on homedrive's Admin page.

**Output:** each backup's own output and the end of its log, then a summary. The run fails if any backup that ran failed. A lock keeps two manual runs of one backup apart.

**Naming:** the daily backups are named by the date, so a manual run on a day that already has one stores a new version of that day's file in homedrive. The earlier one stays in its history.

