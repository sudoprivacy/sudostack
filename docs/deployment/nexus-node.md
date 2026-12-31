# Run a Nexus node on a Linux host

`tools/deploy/nexus_node.py` runs one Nexus node as the system service
`nexus-node`. The node joins an existing cluster and follows its shared zones
as a learner. It holds a full copy of those zones and of the control zone, so
place it only on a host whose administrators may read them.

The host needs systemd, Python 3.11+, bash and an address on the cluster's
private overlay network. The node listens on that address alone.

The release must be v0.8.29-rc.24 or later: earlier ones ask for a vote in every
zone they discover, and `apply` refuses them.

## Node file

One JSON file describes one host. Keep it in the repository of the deployment
that owns the host.

```json
{
  "schemaVersion": 1,
  "archive": "https://github.com/nexi-lab/nexus-vfs/releases/download/TAG/nexusd-cluster-linux-x86_64.tar.gz",
  "sha256": "ARCHIVE_SHA256",
  "advertise": "OVERLAY_IPV4:2126",
  "peers": ["MEMBER_OVERLAY_IPV4:2126"]
}
```

`sha256` comes from the release's `SHA256SUMS.txt`. The first peer issues the
node's certificate, so name the cluster's founder first. The founder must be
accepting enrollments.

## Install, upgrade, inspect

Copy `nexus_node.py` and `cohost.py` to the host. Put the cluster's join token
in a file only root can read, and delete that file after the first run.

```sh
sudo python3 nexus_node.py apply node.json --join-token-file token
sudo python3 nexus_node.py status
```

`apply` makes the host match the node file and returns once the node's live
audit is healthy. It is also the upgrade and the way back to an earlier
release: change `archive` and `sha256`, then apply again. A file that is
already in effect leaves the process running. `status` prints the audit and
exits 1 when the node is unhealthy.

| Path | Holds |
| --- | --- |
| `/opt/nexus-node/<archive sha256>/` | Verified releases |
| `/var/lib/nexus-node/` | The node's identity, certificate and replicas |
| `/etc/systemd/system/nexus-node.service` | The service |

The advertised address is part of the cluster's membership records; `apply`
refuses to change it.

## Vote and leave

Membership belongs to the cluster. Its
[architecture guide](https://github.com/nexi-lab/nexus-vfs/blob/main/docs/federation-architecture.md)
describes the voter and learner roles and how a zone changes them. Before
retiring a host, take the node out of every zone's membership, then run:

```sh
sudo python3 nexus_node.py remove
```

`remove` keeps `/var/lib/nexus-node`. Two running nodes must never share a copy
of that directory.

## Acceptance

`tools/deploy/e2e_nexus_node.sh` installs published releases on disposable
systemd hosts and checks enrollment, learner membership, refused changes,
upgrade, reboot, crash recovery, return to the earlier release and removal.
The Shared host deploy workflow runs it on AMD64 and ARM64.
