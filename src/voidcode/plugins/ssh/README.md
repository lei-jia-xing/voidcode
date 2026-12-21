# SSH Plugin (`ssh`)

Optional plugin providing an allowlisted OpenSSH `ssh://` read-only resource reader and `ssh_exec` tool.

## Surface

- Tool `ssh_exec`: Execute commands on explicitly configured host aliases (rejects unconfigured hosts).
- Resource `ssh://<alias>/<path>`: Read remote files via configured OpenSSH host entries.
- Static `ContextContribution`: Advertises configured host aliases (marking `:ro` hosts) without exposing secrets.

## Configuration

Disabled by default. Configure hosts explicitly under `[plugins.ssh.config.hosts.<alias>]` (aliases match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`):

```toml
[plugins.ssh]
enabled = true

[plugins.ssh.config]
ssh_binary = "ssh"
default_timeout = 30   # 1..300 seconds
control_persist = 60   # 0..3600 seconds

[plugins.ssh.config.hosts.prod]
host = "example.com"
user = "deploy"
port = 22
connect_timeout = 10   # 1..120 seconds
read_only = true
# optional: identity_file, known_hosts_file, default_cwd
```
