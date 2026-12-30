# Server Setup

Ansible setup for some servers. Each server is named after a star.

Connection info is in [inventory.ini](inventory.ini).

## Commands

Common commands are in the [justfile](justfile) and run with [just](https://github.com/casey/just).

```sh
# Run on the machine controlling the server (not the server itself).

# List all commands.
just

# Deploy one or more machines, or all of them.
just deploy polaris
just deploy sirius vega
just deploy-all

# Edit the vault of a machine, or the one shared by all machines.
just vault polaris
just vault all

# Check the Python scripts and Ansible files. Ansible-lint also runs before deploying.
just check

# Format the Python scripts.
just fmt
```

## Polaris

* System: Ubuntu Server (mini computer)
* Variables: [vars.yml](host_vars/polaris/vars.yml)
* Vault: [vault.yml](host_vars/polaris/vault.yml) and [vault_schema.yml](host_vars/polaris/vault_schema.yml)

## Sirius

* System: Raspberry Pi 5 with Raspberry Pi OS
* Variables: [vars.yml](host_vars/sirius/vars.yml)
* Vault: [vault.yml](host_vars/sirius/vault.yml) and [vault_schema.yml](host_vars/sirius/vault_schema.yml)

## Vega

* System: Hetzner Cloud with Ubuntu Server 26.04
* SSH only works over tailscale. If tailscale breaks, use the console in the Hetzner Cloud web UI.
* Variables: [vars.yml](host_vars/vega/vars.yml)
* Vault: [vault.yml](host_vars/vega/vault.yml) and [vault_schema.yml](host_vars/vega/vault_schema.yml)

## Atlas

* System: Ubuntu Server (old tower PC)
* Variables: [vars.yml](host_vars/atlas/vars.yml)
* Vault: [vault.yml](host_vars/atlas/vault.yml) and [vault_schema.yml](host_vars/atlas/vault_schema.yml)

## Initial Setup

Besides running the playbook, some services require additional manual setup.

### Vega

Tailscale is not running on a new server yet, so the first run connects over the public IP and keeps SSH open.

```sh
uv run ansible-playbook vega/setup.yml --ask-vault-pass -e ansible_host=<ip> -e firewall_public_ssh=true
```

### Tailscale

Run the following command on the server which triggers a tailscale login.
This is necessary before being able to connect to the server with tailscale.

```sh
# Log-in for polaris, sirius and atlas.
sudo tailscale up
# Log-in for vega.
sudo tailscale up --advertise-tags=tag:vega
```

### Ente

One has to log into Ente to be able to use the CLI to e.g. do backups.

```sh
sudo -u ente ente-cli-wrapper account login --account personal --app photos
```

### Beszel

Each machine needs to connect its beszel agent to the hub. On polaris, the agent runs next to the hub and connects to it over a socket. For that one has to create an access key and token in the beszel hub UI and store it in the vault. On the other machines, the hub connects to the agent on the `beszel_agent_port`.

Then run the playbook again.

### Forgejo

The install page is disabled, so the admin user has to be created on the command line.

```sh
docker exec -it forgejo forgejo admin user create --admin --username jacques --email <email> --random-password
```

Repositories can then be cloned with `git clone ssh://git@polaris:2222/<user>/<repo>.git` after adding an SSH key in the web UI.

Automations like the upstream sync use a bot user. Put its token into the vault as `vault_forgejo_bot_token` and add the bot as collaborator with write access to the repositories it should write to.

```sh
docker exec forgejo forgejo admin user create --username bot --email bot@noreply.localhost --random-password --must-change-password=false
docker exec forgejo forgejo admin user generate-access-token --username bot --token-name main --scopes write:repository --raw
```

### Restic

Polaris backs up to sirius and to a bucket in Hetzner Object Storage. To configure the bucket, create temporary S3 credentials in its project in the Hetzner Console, run `just backup-bucket` and delete them again.

The restic repositories have to be initialized once before polaris can back up to them.

```sh
sudo restic-sirius init
sudo restic-hetzner init
# Test the backup.
sudo systemctl start backup.service
sudo restic-sirius snapshots
# See progress.
journalctl -fu backup.service
```

To check the backups or test a restore, the latest snapshot of each tag can be inspected or restored on the controlling machine.

```sh
uv run scripts/restore-tools.py status
uv run scripts/restore-tools.py restore <target-dir>
# Only a single folder of one tag, relative to the backed up directory.
uv run scripts/restore-tools.py restore <target-dir> --tag <tag> --subfolder <path>
```

Both commands use sirius by default. Add `--repo hetzner` to use the bucket instead.

### Snapraid

Running snapraid the first time can take a long time, so better do it manually.

```sh
sudo systemctl start --no-block snapraid-maintenance.service
# See progress.
journalctl -fu snapraid-maintenance.service
```

## Updates

1. Update packages and reboot if needed.
    ```sh
    sudo apt update
    sudo apt full-upgrade
    sudo apt autoremove
    # Reboot if necessary.
    [ -f /var/run/reboot-required ] && sudo reboot
    ```
2. Merge the update PRs from [Renovate](renovate.json) and deploy.

## SSH Setup

These are the steps to prepare a new (rented) server that does not have a user and ssh yet. On Hetzner this has to be done over the web console after logging in with the root password. Remaining configuration including ssh hardening etc should be done via ansible.

```sh
# Create a new non-root user. This also asks for a password.
adduser jacques
# Add the new user to the sudo group so that it can use sudo.
usermod -aG sudo jacques
# Import public ssh keys from GitHub. That seems to be the simplest approach currently.
sudo -iu jacques ssh-import-id gh:JacquesLucke
```
