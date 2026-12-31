# List all available commands.
default:
    @just --list

# Deploy one or more hosts: `just deploy polaris`, `just deploy polaris vega`.
deploy +hosts:
    uv run ansible-playbook {{ append("/setup.yml", hosts) }} --ask-vault-pass

# Deploy all hosts.
deploy-all: (deploy "polaris" "sirius" "vega" "atlas")

# Configure the bucket for the backups of polaris.
backup-bucket:
    uv run ansible-playbook polaris/backup-bucket.yml --ask-vault-pass

# Edit a host's vault, or the shared one: `just vault polaris`, `just vault all`.
vault host:
    uv run ansible-vault edit {{ if host == "all" { "group_vars" } else { "host_vars" } }}/{{ host }}/vault.yml

# Lint, type-check and format-check everything.
check:
    uv run ruff check
    uv run ruff format --check
    uv run pyright
    # Ansible-lint loads every installed plugin, so it warns about unused ones.
    ANSIBLE_DEPRECATION_WARNINGS=False uv run ansible-lint

# Format the Python scripts.
fmt:
    uv run ruff format

# Run trailer gathering script.
trailers:
    uv run ./scripts/trailer-tools.py add --languages=de smb://polaris/storage/media/Movies

# Check the backup.
backup-status *args:
    uv run ./scripts/restore-tools.py status {{args}}

# Restore the backup.
restore *args:
    uv run ./scripts/restore-tools.py restore ./restore {{args}}

# Wake up atlas via polaris, which is on the same network.
wake-atlas:
    ssh polaris wakeonlan 04:D9:F5:F4:1A:87

# Shut down atlas.
shutdown-atlas:
    ssh -t atlas sudo systemctl poweroff
