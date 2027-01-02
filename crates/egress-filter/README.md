# Local text inspection for account workers

The filter is an optional consumer of the same egress-core library as the Nexus mount hook. It has no daemon, open port, credential store or dependency on the Nexus kernel. The existing mount retains its policy and actions. Local administrators choose the detector profile at worker startup. The host decides which text is mutable, applies redactions or refuses delivery, and isolates any cache.

Build in sibling checkouts named `sudostack` and `nexus-vfs`. Pin the latter to [nexus-revision](nexus-revision). Verify both the revision and a clean tracked tree before packaging. A build against another checkout is not qualified.

```sh
test "$(git -C ../nexus-vfs rev-parse HEAD)" = "$(cat crates/egress-filter/nexus-revision)"
test -z "$(git -C ../nexus-vfs status --porcelain)"
cargo test --locked --manifest-path crates/egress-filter/Cargo.toml
cargo build --locked --release --manifest-path crates/egress-filter/Cargo.toml
```

## Pipe contract v1

Start one process per worker and pass the profile as the first argument. Use private pipes. The initial line contains protocol, version, core revision and profile. Each subsequent UTF-8 line contains `{"blocks":[{"text":"synthetic prose","context":true}]}`. The response contains `edits`, one list per submitted block. Each edit is a sorted, non-overlapping triple of inclusive start byte, exclusive end byte, and a fixed tag. The caller must reject invalid boundaries, unknown tags, errors, a closed pipe and timeouts. No input, analyzer message or matched string is returned. Limit each request to 256 blocks and 4 MiB including the newline. More than 4,096 edits per block or 16,384 edits per batch fails the batch.

| Profile | Deterministic checks | Optional local analyzer |
| --- | --- | --- |
| light | All selected fields | Never |
| balanced | All selected fields | Every context field |
| strict | All selected fields | Every selected field |

For the two semantic profiles, supply `PRESIDIO_URL` with a literal loopback socket such as `http://127.0.0.1:59080`, and `PRESIDIO_LANGUAGE=en` or `zh`. Use a trusted local analyzer with request body logging disabled, in the same network namespace. No implicit service discovery or remote analyzer fallback. A classification failure fails the batch. Detection is heuristic. Prompts, metadata, binary attachments and telemetry outside the selected fields require separate controls.
