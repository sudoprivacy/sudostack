# @sudo/user-runtime

Shared Kubernetes owner runtime lifecycle for SudoCloud, SudoPrivate and SudoEdge. This package owns retained volumes, Pod and Service discovery, release verification, credential delivery and controlled replacement. The control plane supplies authenticated readiness verification and resolves user model configuration.

Moss owns accounts, organizations, model authorization, Agent identity and Session binding. Nexus owns signed capabilities and its credential manifest. SudoCode owns execution and durable native Session data. This package imports the official Nexus client and does not define another credential format.

```ts
import { UserPodService } from '@sudo/user-runtime'

const runtime = new UserPodService(options, undefined, verifyAuthenticatedRuntime)
const connection = await runtime.resolve(authenticatedOwnerId, ownerModelConfiguration)
```

The readiness callback must establish an authenticated owner connection. A TCP probe alone cannot publish a usable runtime. Resource names and annotations remain stable so adopting the common package retains existing user volumes.

## Storage observations

`runtime.forAllocation(allocationId).inspectStorage(ownerId)` reads the existing PVC and Pod through the controller's Kubernetes identity. It checks owner, allocation, namespace, resource name and the Pod's data-volume claim. Each present object supplies its actual UID, resourceVersion and deletion timestamp; an absent object is returned as `null`. Browser-enabled allocations also return the separately observed browserPvc. No Secret reads are required.

The PVC UID identifies the retained storage incarnation. Pod replacement has its own UID, and a replacement PVC with the same name has a new storage identity. Consumers use these observations with the native issuer's enrolled storage authority and original operation. The issuer checks the current binding at credential publication; the Kubernetes reads are independent observations. Missing or terminating resources require lifecycle reconciliation before readiness.

Use `inspect` for release drift and `inspectStorage` for resource identity. `find` obtains an authenticated connection to an existing runtime and can renew credentials in its Secret. `resolve` also performs the existing provisioning lifecycle.

`MOSS_RUNTIME_LIVE=1 node --import tsx test/live/runtimeStorageInspection.ts` accepts `{ ownerId, options }` on standard input and checks an existing allocation through the actual Kubernetes reader. Its receipt contains the observed PVC and Pod identities and the resource reads. Package CI covers resource replacement, missing identity fields, owner/allocation boundaries, claim validation and refusal of mutation or credential calls.

Resolving a live Pod with a different runtime or model backend throws `UserRuntimeUpdateRequiredError`, with reason `runtime` or `model-backend`. Consumers can offer an explicit owner update using `upgrade`; retrying ordinary startup does not apply the change. The existing Pod and configuration remain intact when resolution reports this error. Cached connections and controller restarts use the same error contract.

An explicit upgrade can replace a Pod in Kubernetes phase `Succeeded` or `Failed`. Its stopped process cannot answer an authenticated readiness probe, so the control plane receives `drain(undefined)` and must still settle its own work. The operation verifies retained resource ownership, preserves the owner volume and requires authenticated readiness and release verification for the replacement.

`MOSS_RUNTIME_LIVE=1 node --import tsx test/live/runtimeUpdateRequired.ts` reads `{ ownerId, options }` from standard input and verifies both refusals against the owner's existing Kubernetes resources. Use the running deployment's exact options and an unused issuer endpoint: this check must stop before credential issuance, readiness or execution. It disables writes and compares Pod identity, Secret identity, resource version and data digest before and after; it sends no model prompt.

`retire(ownerId)` stops an owner's runtime without replacing it, for example after the owner is disabled. It takes the same upgrade lock, joins pending resolution, closes the controller connection and removes only the owner's Pod by its observed UID. The volume, Service and Secret remain. Discovery never recreates the Pod; a later `resolve` does, on the retained volume. It returns false when the owner has no Pod, refuses another owner's Pod and fails while an upgrade holds the lock.

`inspect(ownerId)` reports `upgradeLock` when an upgrade or retirement holds the owner's lock, including one an interrupted controller left behind. `runtimes()` lists every owner allocation that has a Pod in the namespace, by owner annotation and derived Pod name, for fleet views; it provisions nothing. `recoverUpgradeLock(ownerId, createdBefore)` removes a stale lock by its observed UID. It refuses a lock this process holds, a lock naming another owner and a lock created less than a second before `createdBefore`. The caller passes its own start time after draining peer controllers.

Use `runtime.forAllocation(allocationId)` for another placement of the same authenticated owner. Each allocation has its own Pod, PVC, Service, configuration, credential renewal and upgrade lock. The primary allocation preserves existing resource names and accepts resources created before allocation annotations existed. Other allocations require their exact allocation annotation and never mount the primary volume. Signed credentials remain bound to the user; an allocation is a storage placement, not a new user identity.

The control plane owns durable Agent-to-allocation assignment. It must resolve a Session through that assignment rather than choosing another allocation on a reconnect. This library caches only transports and active delivery work. Closing the root service joins all allocation services; upgrading one allocation retains its own volume and leaves sibling allocations running. This placement API does not provide concurrent access to one Agent's state from separate allocations. Two production gVisor sandboxes mounting one test PVC both acquired `flock` and `lockf` on 2026-10-16, while two processes inside one sandbox correctly excluded each other. Ordinary shared-volume file locks cannot fence native writers across those sandboxes.

`AgentRuntimeHomes` shares the assignment policy across control planes. Supply a durable `AgentRuntimeHomeStore` and an explicit Agent capacity per allocation, then use `homes.resolve(ownerId, agentId)` and `runtime.forAllocation(home.allocationId)` for every Session of that Agent. The store must serialize claims for an owner across controllers and commit the selected home before returning it. It must return an existing home without invoking the allocation chooser. Addresses, Pod UIDs, live process IDs and credentials do not belong in this store.

The shared policy packs only new Agents. A controller restart or a capacity change never reassigns an existing Agent. When adopting an Agent with existing native state, pass its original allocation as the third argument to `resolve`; this hint applies only to a first assignment. Controllers must import existing native Session bindings before assigning new homes. Allocation discovery always includes the original primary namespace and does not create missing Pods. The library provides placement and identity checks; the control plane supplies its SQL transaction and tenant authorization adapters. This source API is not evidence that a consuming deployment has enabled multi-Pod routing.

Kubernetes primitives are available from `@sudo/user-runtime/kubernetes`; release parsing and verification are available from `@sudo/user-runtime/release`. Those entry points do not load the owner runtime's credential issuer or controller lifecycle.

The controller caches addresses and credentials in memory. Resolution checks the actual owner Pod before reusing that cache; a missing Pod is recreated on the retained PVC, and a changed Pod UID requires authenticated readiness again. Concurrent requests share the same check and creation. Closing the controller cancels renewal and joins outstanding delivery while retaining user Pods and volumes. Replacement drains the owner, uses observed resource UIDs for deletion, retains the volume, verifies the actual image and executable, and rolls back on failure. The deployment must drain peer controllers before a runtime upgrade; the native runtime does not yet enforce a global admission barrier.

Keep the controller running for every live allocation. It renews the selected credential every 90 seconds using Nexus `renewSessionAgent`, so the cohost keeps its signed subject as certificates rotate. Discovery, configuration changes and upgrades use the same renewal path. A restarted controller can refresh a stale server leaf while the projected credential remains valid. If the projection is missing, invalid, expired or revoked, the controller must not mint a replacement for a running Pod. Confirm the cause and authorization, fence all writers and verify the allocation is idle before explicit retirement. Only a new Pod receives a newly minted identity on the retained storage.

Renewal preserves model configuration and the observed Secret version. The shared credential update path requests a UID and owner checked Pod annotation update so kubelet refreshes the projection during ordinary recovery, later configuration updates, periodic renewal and upgrades. Initial credentials precede fresh Pod creation; later updates use its observed UID. A busy upgrade keeps its original Pod and volume; a changed Pod identity stops the upgrade before drain or deletion.

Credential renewal uses JSON Patch with atomic tests for the observed Secret UID, resource version and owner. This needs the controller's existing `patch` permission, keeps credential history out of the apply annotation, and removes a legacy last-applied annotation. Only expired certificates signed by the current CA for that owner, and their unreferenced credential files, are retired. Current, referenced, foreign and unrecognized files remain intact. The patch body uses a private temporary file because `kubectl patch --patch-file -` does not read stdin; it is removed after success or failure.

Current Kubernetes delivery uses projected Secrets, including short-lived leaf keys and model configuration. Volatile delivery and its recovery path must be completed before treating this as the final storage design. The package has one source implementation; consumers must remove their copies when switching to the versioned package.

## Egress policy delivery

For a phased runtime rollout, `ownerRuntimeOverrides` maps selected owner IDs
to a verified `release` and optional analyzer or relay configuration. The default
release and analyzer configuration continue to serve other owners. Selected
owners retain their issuer, namespace, storage, resource limits and model
credentials. All allocations use the same owner selection, while each still
requires its own explicit `upgrade`. Ordinary execution continues to refuse
configuration drift, and replacement verifies the selected image and binary.
The trusted deployment supplies this snapshot; tenant content policy cannot
select a release or redirect the analyzer. Controller restarts must load the
same selection until the rollout is completed or explicitly rolled back.

Version 0.2.0 projects one complete `egress-policy.json` alongside the existing
model configuration. The native runtime reads its controller-owned file through
`NEXUS_EGRESS_GATE_CONFIG`; no agent policy-write RPC is exposed.
`configurePolicy` updates an existing owner's projected configuration without
creating a Pod, replacing its volume or changing model credentials. Subsequent
model updates, renewal, restart and rollback retain that policy.

Applications use `@sudo/egress-policy` for validation, scoped storage, revision
conflicts and comparison with the native service's actual status. Delivery does
not imply enforcement: read `egress_gate.get_policy_status_v1` over the existing
authenticated connection and compare its applied revision and mounts.

For a node-shared analyzer, pass `egressAnalyzerRelay: { image, secretName }`.
The optional `egressAnalyzer` image instead runs a dedicated analyzer in each
Pod; these choices are mutually exclusive. The relay's credential Secret is
mounted only in its separate container. Upstream address comes from the Pod's
actual node identity or, since 0.2.2, an administrator-fixed shared analyzer
address in that Secret. The infrastructure renderer's `upstreamAddress` option
accepts a specific IPv4 address and retains private TLS identity verification.
This option is absent from tenant policy and the Moss management API.
Transport templates and real Caddy
acceptance are shared here; node preparation lives in
`security/egress-gate/node-analyzer`.

`writeEgressPolicyFile` provides atomic local delivery for a host cohost or
Nexus-connected CLI. Only its trusted controller may write the destination;
agents require read-only access. `readEgressPolicyFile` loads bounded deployment
defaults and rejects invalid UTF-8 without repeating policy values in errors.
`buildCohostModelConfiguration` composes independent local and cloud model
routes and preserves their separate credentials and provider selection.

## Work admission

`WorkAdmission` is a process-local gate for control-plane work. Wrap each job's
claim and execution in `tryRun`, and wrap interactive starts in `run`. A pause
refuses fresh roots before their callbacks run. Operations already admitted can
finish their nested work. Register detached child work with `run` before its
parent returns so it remains part of the join. A callback that outlives its
completed scope cannot reuse that scope to bypass a later pause.

For an admitted job's authenticated loopback transport, `captureContinuation`
returns an opaque local grant. `tryRunContinuation` lets that operation dispatch
its nested work after a pause. The grant expires when its source scope settles
and is valid only in the issuing process. It never replaces peer authorization
and must not be accepted on public user-input routes or logged with credentials.

Keep the handle returned by `pause` until maintenance ends; holders release
independently. `waitForIdle` joins admitted operations within a time budget and
never cancels them. A timeout is an incomplete drain. The gate stores no durable
state and resets when its process exits.
Its `epochId` identifies this gate's lifetime; maintenance clients must check
it along with the controller identity so a reused instance name cannot hide a
restart or a different admission gate.

This is only the admission barrier. Controllers must also flush previously
forwarded transport input and inspect native executions and background tools.
They must fence every peer that can submit work, and verify the same controller
instances still hold their pauses before stopping compute. An idle join alone
does not prove that a Pod is safe to stop.

## Checks

Discovery authenticates the observed running Pod even if its release differs from the configured target. It renews only that Pod's owner-bound credential, preserves its model configuration and never creates missing placement or caches an older build for execution. Concurrent discovery shares the same authentication; Pod replacement, an upgrade lock or controller closure rejects the result. Starting sessions still uses `resolve`, which requires the configured release.

```sh
npm ci --ignore-scripts
npm run typecheck
npm test
npm pack
```

Lifecycle regressions use signed owner credentials with the SDK's production validation enabled. `test/upgradeExpiredIdentity.test.ts` exercises an expired server leaf with a valid projection over real mTLS. `test/userPodService.test.ts` covers invalid projections and refused renewals.

`USER_RUNTIME_LIVE=1 node --import tsx test/live/upgradeExpiredRuntime.ts config.private.json`
creates a disposable owner in an isolated Kubernetes namespace. Supply
`options`, a private evidence `output` path and, if the cohost requires a
model mount, `initialConfiguration` for the first start. The test reads
the Nexus marker with a fresh caller after both live certificate rotation
and a full revocation freshness window on the same Pod and volumes. It then stops renewal,
waits for expiry and checks that authentication and automatic replacement
fail. After explicit retirement and recovery, the fixture drains the Pod
and rejects one replacement after authenticating its native endpoint.
It verifies that rollback restores service on a distinct Pod with both
markers intact when the browser is enabled. It then repeats the drained
upgrade successfully and verifies the retained data again.

With `options.browser` enabled, watch the output for
`awaitingBrowserIdentity`. The site has 90 seconds to provision the
[browser identity](#browser-placement-and-ownership) for the generated
`owner` and `resourceName`. The test checks both volume UIDs and reads
a separate marker through the sidecar without opening any Chrome profile.
It removes its Pod and runtime Secret. Dispose of the test namespace
after reviewing the receipt, including the site-issued browser Secret,
Services and retained test storage. Check the storage class reclaim policy
before removing the namespace.

`MOSS_RUNTIME_LIVE=1 MOSS_LIVE_NAMESPACE=moss-sessions MOSS_LIVE_KUBECONFIG=/private/kubeconfig node --import tsx test/live/secretRenewalSize.ts evidence.json` creates one isolated Secret containing 400 KiB of history. It verifies the legacy apply annotation limit with a server dry run, rejects wrong UID/version/owner patches without mutation, renews through the restricted controller's patch permission, verifies retained bytes and UID, and removes the fixture with a UID precondition. This journey was run against the real production cluster using the Moss account with `update=no`; it changes no runtime Pod, model configuration or RBAC.

## Browser placement and ownership

Enterprise selects the Agent and its native Session. ACP carries the
conversation and approvals. Dotted lines show the controller's private
connection to the same browser the Agent operates locally.

```mermaid
flowchart TB
  accTitle: Agent and browser placement in the cloud and on a Mac mini
  accDescr: A cloud runtime and its browser sidecar share one gVisor Pod. A Mac mini runs both as native processes. Business accounts keep their own browsers.
  UI["Enterprise UI<br/>Chat, approvals, browser"]
  API["Enterprise Go backend<br/>Agents and Sessions"]
  UI <--> API

  subgraph POD["Cloud · one gVisor Pod"]
    CO["<b>Runtime container</b><br/>nexusd-cohost<br/>SudoCode Agents A and B"]
    SIDE["<b>Browser sidecar</b><br/>ai-dev-browser<br/>On-demand Chrome + Xvfb"]
    CO -->|Loopback MCP| SIDE
  end

  subgraph MAC["Mac mini"]
    HOST["<b>launchd → nexusd-cluster</b><br/>scode acp managed<br/>sg-mini-04-ops"]
    LOCAL["<b>Native browser service</b><br/>ai-dev-browser<br/>On-demand Chrome"]
    HOST -->|Loopback MCP| LOCAL
    LOCAL --- DISK[("Ops Agent profile")]
    HOST -->|Per-action approval| OPS["Ops service"]
    OPS --> ACCOUNT["sudoapi Cloud Browser<br/>Account profile<br/>Fixed egress"]
  end

  API <-->|ACP| CO
  API <-.->|View and control · mTLS| SIDE
  API <-->|ACP| HOST
  API <-.->|View and control · mTLS| LOCAL

  subgraph VOLUMES["Cloud · persistent storage"]
    DATA[("Nexus data<br/>Existing volume")]
    PROFILES[("Browser profiles<br/>Separate volume<br/>Agent A · Agent B")]
  end
  CO --- DATA
  SIDE --- PROFILES
```

The [Pod builder](src/userPodService.ts) asks the node's container runtime
to start the runtime and browser containers side by side in **one gVisor
sandbox per allocation**. The optional egress relay joins that same Pod.
The configuration init container exits before the long-running containers
start. No container engine runs inside the Pod.

One `nexusd-cohost` can host several Agents. They share one browser
service. With no open browser sessions, the cloud worker runs without
Chrome or Xvfb. When Agents A and B open their own browsers, the worker
starts two Chrome instances and two displays. An extra tab uses the
existing browser. Closing both sessions releases those processes and
leaves the Pod and sidecar running.

A Kubernetes PersistentVolumeClaim (PVC) requests persistent storage.
Each cloud environment already has one for Nexus data. A new environment
with the browser sidecar gets a second claim. Only the sidecar mounts
that volume, with separate profile directories for Agents A and B.
Replacing the Pod reuses both volumes.

When upgrading an existing environment, check where its profiles live.
[Moss 0.1.103](https://github.com/sudoprivacy/moss/blob/d0b84d4c8fd5905d9ec3f7c160f2ce633f535d0d/src/server/browser/browserWorkerRegistry.ts#L37-L94)
mounted a Docker volume at `/profile` per organization and user. The
sidecar cannot infer which Agent owns that profile. Enabling it does
not import existing logins. Verify ownership before migrating a profile.

SudoCloud and Kubernetes deployments of SudoPrivate share this builder
and its [sidecar isolation tests](test/browserSidecar.test.ts).
SudoPrivate on macOS uses the Mac mini layout. SudoEdge on Linux uses
systemd and starts Chrome with Xvfb on demand. In the Mac mini example,
the ops Agent uses its own browser for administration. The ops service
can attach to an existing sudoapi usage page with approval for each action.

The site profile selects the supported `placements` and pins a full
`sudostack` commit. Run [the staging tool](../../tools/deploy/owner_browser.py)
from that checkout. It verifies the staging source and, for Kubernetes,
the shared runtime source and package inputs against the pin. The release
receipt identifies both SudoStack and Enterprise. When staging a native
worker, test the staged entrypoint with its own venv and `--help` outside
the source checkout before changing any service.

For a Mac with managed SudoCode, verify the candidate hashes first.
Then, on the target Mac as the intended browser desktop user, run the
read-only check from the candidate directory. Use the system LaunchDaemon
label for the Agent that will control this browser.

```sh
python3 -IB verify_macos_browser.py --engine-label "$OPS_LABEL" < native.json
```

This compares the two staged accounts with the current console user and
the running managed job. It follows a launcher wrapper to its Nexus process
and ignores unrelated nodes on the same Mac. A job restart during the
check invalidates the result. The check neither loads the LaunchAgent nor
opens the managed profile, browser credentials, or network. Verify the
running browser and private controller path separately after installation.

Before enabling a Mac candidate, run its disposable browser check as the
desktop user. Use a venv with the pinned ai-dev-browser Git install or a
wheel whose local version is the first 10 or more characters of that commit.
Verify the release and the wheel against the approved build before running.

```sh
"$VENV/bin/python3" -IB qualify_macos_browser.py --chrome "$CHROME_EXECUTABLE"
```

The check creates a temporary Aqua job on a random loopback port. It uses
new test credentials and empty profiles. The worker inherits the Aqua account's
home directory so Chrome can use the system keychain, just as it does at login.
Only the probe clients override `HOME`. The job drops the private controller
listener even when the candidate enables it. The two checks come
from the same Enterprise revision as the adapter. They exercise browser input,
file transfer, handoff and revocation, then restart the worker and verify that
only the intended Agent profiles retained the test cookies. The job is unloaded
and the temporary directory is removed. A pass covers local browser behavior.
It does not verify the live managed engine, remote mTLS or business access.

For first activation on a managed Mac, provision the native installation
as described in “Stage a native browser” below. Use a dedicated venv with
one installed SDK distribution. Verify the candidate hashes before running
the bundled tools. As the active desktop user, from the candidate directory,
run

```sh
python3 -EsB activate_macos_browser.py --engine-label "$OPS_LABEL"
```

The command checks the installed adapter, SDK metadata and managed Nexus
identity. It publishes the new login item under the user's LaunchAgents
directory and starts the worker in that user's Aqua session. It checks
the listeners, health and identities again. A failed start rolls back
the login item and job created by this attempt. If the item was replaced
or the job belongs to another installation, inspect the reported conflict
before proceeding. A second activation refuses to replace an existing job
or login item. Keep the controller route closed until the storage and
identity checks pass. Provisioning, upgrades and issuing credentials are
separate operations.

For a running installation, run this read-only check **as the browser
desktop user** from the verified candidate directory.

```sh
python3 -IB qualify_macos_browser.py --installed
```

The check compares the adapter files and installed SDK revision with the
release. It requires one matching login item in the desktop user's or
system-wide LaunchAgents directory. It rejects a disabled item and checks
that the running job was loaded from that same file with the expected
arguments. This catches changes to the next login's profile path or startup
policy even while the current process is healthy.

The same process under the browser UID must own exactly the expected
listeners, including the private controller address if configured. The
check does not start a job, contact a listener, open credentials or inspect
profiles. Restart a worker after updating its code so it loads those
files. Verify automatic startup separately after an actual desktop login.

Then repeat the identity check **as the managed engine account** with its
normal groups and the browser desktop still active.
Use a verified, read-only copy of the same script and `native.json`.
Run the check before assigning browser work to the Agent.

```sh
python3 -IB verify_macos_browser.py --engine-label "$OPS_LABEL" --as-engine < native.json
```

Use a direct installation path without symlinks. The engine must be able
to inspect directory metadata but cannot own or replace any component of
that path, or write to the installation root. The probe checks the path
before and after testing access. The browser user must own two distinct
directories, `profiles` and `run`, each with mode 0700. The engine must
have no read, write, search or open access to either directory. A missing
directory, inaccessible parent, identity mismatch or job restart leaves
the check unverified. Keep private data closed and
inspect the installation as the browser user if that happens. The probe
never lists profiles, opens files in those directories or changes accounts.
Check live browser control and the private mTLS route separately.

Each cloud Pod serves one verified owner allocation. Set the trusted
placement from [owner_browser.py](../../tools/deploy/owner_browser.py)
on `UserPodOptions` before creating the service. The site supplies the
installed runsc RuntimeClass, a retained StorageClass with delayed binding,
a pinned browser image and one signed revocation source. The Nexus Service
publishes only port 8443. A worker restart drops all live leases.

| Authority | Storage and lifetime |
| --- | --- |
| Nexus | Only the runtime and its one-shot configuration container mount the full Nexus volume at `/data`. The mount must be writable, without a subpath or an overlapping mount. |
| Browser | Only the browser container mounts the retained ReadWriteOnce volume. Its claim uses the Nexus StorageClass and the name `browserResourceName(userPodName(ownerId, allocationId))`. |
| Agent | The browser service derives a profile within that volume from the verified tenant, owner, Agent and environment when the owner opts in. Session IDs never select saved profiles. |
| Session | One exclusive, revocable controller. Viewer state, temporary uploads, authorization, frames and pressed keys expire with the session. Closing a viewer keeps human control paused. |
| External account | The business service keeps the account profile, fixed egress and login. An authorized Agent operates its existing browser only for the life of the business grant. |

For each allocation the provisioning authority supplies a separate Secret
named like the browser claim with the same runtime-owner and
runtime-allocation annotations as the owner Pod. Use independent random
host-token and ai-token values of at least 32 ASCII characters. Only the
worker container receives those values. Deliver the matching host-token to
the Enterprise controller through its private credential store.

Choose one revocation source per deployment. Only the cohost consumes it.

- Use `--crl-endpoint "$ENROLLMENT_SOCKET"` (`revocationEndpoint`) when the
  Pod already has an approved encrypted path to the issuer's enrollment
  service. Supply its private IPv4 and port or bracketed IPv6 ULA and port.
  Obtain that address from the issuer operator independently of the mTLS
  Zone API endpoint. Nexus fetches the signed list through `GetCrl` over h2c.
  Every container in the Pod shares its network. If the enrollment service
  cannot be exposed to that boundary, use the file option.
- Use `--crl-config-map "$ISSUER_CRL"` (`revocationConfigMap`) when a trusted
  publisher already refreshes the ConfigMap's `revocation.pem`. Allow for
  kubelet projection delay. A one-time file will expire.

Nexus verifies the signature, freshness and sequence. Missing or stale
lists block admission. Staging never grants network access or publishes
lists. Change sources through the normal drained upgrade and retain both
claims. Before routing traffic, reconnect with a fresh caller after the
300-second freshness limit and confirm a revoked caller is denied. Verify
the same Pod and both claim UIDs throughout the reconnect test. Keep model
keys and Nexus identity out of Chrome.

The Kubernetes staging command enables `browser.controller`. The worker keeps
MCP on 127.0.0.1:8098. Startup and liveness checks use the browser
image's curl against the loopback health endpoint, with proxy settings
and user configuration disabled. Both requests time out after two seconds.
Kubelet allows four seconds for the startup command and ten for each
liveness command, including the time runsc takes to start curl while
Chrome is launching. Liveness runs every fifteen seconds. Neither check
starts Chrome.
The controller uses a separate ClusterIP Service
at `https://<browser-resource>.<namespace>.svc:8099`. Resolve that DNS name
from the controller and restrict ingress to the controller identity using
the site's network policy. Never add a browser port to the Nexus NodePort.
Omit `controller` in a tools-only deployment to keep the worker on loopback.

Include `server.pem` with this exact Service DNS SAN, its unencrypted
`server.key` and the dedicated `controller-ca.pem` in the allocation Secret.
Only the sidecar receives the read-only projection under
`/run/browser-controller` (root, Pod fsGroup 1000, mode 0440). The controller
keeps its own client key, client certificate and trust root for the server.
The allocator checks the certificate dates, DNS, matching key and Service
ownership before drain. It checks the Secret version, Service and claims
again before removing the Pod. Rotate certificates through a drained restart.
Verify TLS, host authorization and live ingress from the controller namespace
before enabling a placement. Staging issues no credentials and changes no ACLs.

Inspect the admitted Pod before sending work. The controller compares
the runtime class and both image references with the selected release.
It resolves the effective UID and primary GID from Pod and container
settings for cohost, configuration and the browser. It also checks the
initial process identities when the kubelet reports them. The browser
runs as 10001 and the two Nexus processes run as 1000. They may share
the volume group. All three must drop all capabilities and prohibit
privilege escalation. The browser requires a read-only root and its
assigned seccomp profile. A mismatch blocks admission and reuse.
It checks the two worker token references against this allocation’s Secret
and their assigned roles. Missing, duplicated, optional or swapped bindings
prevent discovery, reuse and upgrade. The Pod check reads references only.
Kubernetes can update an image without changing the Pod UID or the
release annotation. A mismatch requires an explicit drained upgrade.
A cached connection reuses the Pod read already made for admission.

Custom Kubernetes writers must return `{ uid }` from the Pod creation
response. The built-in writer requests only this field. The controller
checks the same UID through authenticated readiness. Rollback deletes a
failed candidate only by its confirmed UID. If creation was ambiguous
or another Pod took its name, inspect the live allocation before retrying.

Drain browser and model work together before changing a release. During
an upgrade the controller keeps both observed PVC UIDs in memory through
replacement and rollback. It checks them before removing a Pod, before
creating its replacement and after authenticated readiness. If a claim
changes, stop and reconcile storage before retrying. The controller cannot
detect a same-name swap that predates its first observation. Verify both
UIDs against the placement inventory before recovering a stopped environment.

When a Nexus claim is missing, check the browser claim even if the Pod,
runtime Secret and Service are gone or the next release disables browsing.
A bound profile needs its original Nexus volume. Restore the matching
claim and verify both identities before retrying. A first start interrupted
between claim creations can resume with a blank `Pending` browser claim
under `WaitForFirstConsumer`. A named volume, selector, data source or
unknown phase requires reconciliation. Local storage pins recovery to
its node. Never adopt unknown temporary Chrome directories.

The Pod network is shared. Enforce outbound
policy and block raw debugging access from untrusted tasks before admission.
Keep the worker's home, temporary directory and shared memory on dedicated
emptyDir volumes. Discovery rejects a second mount, host PID or IPC,
shared process namespaces and [debug containers targeting the worker](https://kubernetes.io/docs/tasks/debug/debug-application/debug-running-pod/#debugging-with-an-ephemeral-debug-container).
Restrict Pod mutation and debug access in cluster policy as well. Discovery
only verifies the observed Pod when the controller checks it.

### Qualify a disposable Kubernetes browser

Use a fresh, isolated test allocation with synthetic identities, two new
claims, denied external egress and no other work. Only this fixture sets
`AI_DEV_BROWSER_ALLOW_LOOPBACK_NAV=1` in the worker. Never add the flag to
a live allocation. Verify the candidate against the approved release before
running its code. The Kubernetes bundle includes the same Enterprise
control and profile probes as the native bundles.

With the controller's admission checks complete, run the bundled qualifier
from a trusted workstation with Python 3 and kubectl. It needs access to
get the test Pod and its claims and to exec in that Pod. Use a stable Pod
name. Save the first receipt outside the candidate directory.

```sh
python3 -IB "$CANDIDATE/qualify_kubernetes_browser.py" --context "$CONTEXT" \
  --namespace "$TEST_NAMESPACE" --pod "$POD" > first.json
```

After success, drain the test environment and replace its Pod through the
allocation controller, keeping both claims. Wait for readiness, then run

```sh
python3 -IB "$CANDIDATE/qualify_kubernetes_browser.py" --context "$CONTEXT" \
  --namespace "$TEST_NAMESPACE" --pod "$POD" --after first.json > recreated.json
```

The first pass checks display isolation, browser control, takeover,
handback and revocation, then seeds two synthetic profiles. Both passes
verify the mounts and compare Pod, container and claim identities before
and after each probe. Only the test probes start Chrome. The qualifier
never replaces resources or reads Secrets. Test controller ingress and
mTLS separately.

Keep the exact same `release.json`, context, namespace and Pod name for
both passes. The qualifier rejects a mismatch before contacting the
cluster, even if two releases use the same browser image. For a new
release, start with a fresh fixture and receipt. A claim binding mismatch
means a claim UID or bound volume name changed. Investigate storage
retention before retrying. Only a different Pod UID with the original
bindings qualifies for the profile recovery probe.

### Stage a native browser

For a native target the same staging command emits an auditable launchd
LaunchAgent for the browser user's Aqua session on macOS, or a systemd unit
for Linux. Set `--account` to the browser service user and `--engine-account`
to the OS user of the installed Agent service. Check the latter against
the actual service definition on that host. On startup the worker resolves
both names on the target and requires distinct non-root UIDs. Its effective
UID must match the browser user, including in an Aqua session. A mismatch
stops startup before any credentials or profiles are opened. Upgrade the
service definition and adapter together. A release with no account binding
cannot be used for a native installation.

On Linux, the unit sets a finite task limit for the browser service.
Each Chrome process and thread counts against that limit. Small hosts can
exhaust the systemd default during the first page load even when the worker
health check passes. The parent cgroup still limits the service. Before
admission, open two Agent profiles together, verify frames and change tabs
during takeover. Check the unit’s `TasksCurrent` and `TasksMax` and compare
the cgroup v2 `pids.events` max counter before and after. An increase means
the workload hit a limit. Size the service and parent for the intended
concurrency. Use a unit drop-in for a site-specific setting.

For a new native release, pin an Enterprise revision containing
`deploy/ai-dev-browser/runtime-files.txt`. Staging reads the adapter list, every module and the two
`checks/` probes from that same revision. The browser image uses that list too.
Install the adapter under the selected root, create its venv with
the pinned ai-dev-browser revision and remote dependencies, and install
Chrome (plus Xvfb on Linux). Reserve profiles and run for the private
browser identity with mode 0700. Provision credentials/host-token and
credentials/ai-token separately with owner-only permissions. Keep the
adapter and venv read-only to that account. The release manifest contains
file digests and no secrets. Staging never activates a service.

Native staging defaults to loopback. To qualify remote control on an
approved private network, pass `--controller-ip` with the literal private
address of this host and provision `controller-tls/` under the install
root following the Enterprise worker contract. Restrict TCP 8099 to the
registered controller. Staging neither opens the network nor issues a
certificate. Keep the MCP listener on loopback.

Enterprise owns Agent and Session selection, authorization and the viewer.
The execution environment hosts the browser and enforces control. During
takeover, all Agent operations including tabs and files must stop. A fresh
observation of the actual page precedes return. A stale grant never regains
control. Both HTTP actions and live frames must resolve to that same owner
allocation. No generic worker fallback is allowed on a binding failure.

### Verify a native Linux browser

Use a disposable, offline systemd host with loopback, two test users, empty
profiles and fresh test credentials. Stage the loopback unit with the default
port. Install the adapter, checks and pinned SDK under the selected root and
verify their release digests. Keep the production unit and profiles out of
this test. The checks create real browser sessions and set synthetic cookies.

Run the probes as the browser user in the unit's private temporary directory
so the display check sees its X11 socket. For example, use a runtime-only
drop-in under `/run/systemd/system/sudo-owner-browser.service.d/` in this
fixture. Give the test client a separate mode 0400 copy of the disposable
host token at `/run/test-reader/host-token`, readable only by the browser
user. The worker continues to use systemd credentials. Use one new lowercase
hex run ID of 8 to 32 characters for both starts.

```ini
[Service]
Environment=AI_DEV_BROWSER_ALLOW_LOOPBACK_NAV=1
Environment=PHASE=first RUN=0123456789abcdef
Restart=no
TimeoutStartSec=210
ExecStartPost=:/bin/sh -ec ' \
    AI_DEV_BROWSER_WORKER_HOST_TOKEN="$(cat /run/test-reader/host-token)"; \
    export AI_DEV_BROWSER_WORKER_HOST_TOKEN; \
    cd /opt/owner-browser; \
    venv/bin/python3 -IB checks/verify_profile.py "$PHASE" "$RUN" --native-profiles "$PWD/profiles"; \
    if test "$PHASE" = first; then \
        venv/bin/python3 -IB checks/verify_control.py --check-display; \
    fi'
```

Adjust the example install root if needed. Reload the unit definitions and
start the test service. The first probe waits for readiness, opens two
profiles, checks exclusive use and keeps B usable while A is under human
control. The second probe checks a private display, frames, tabs, keyboard,
files, return of control and revocation. Check the exit status and output.
Stop the unit. Its runtime directory should disappear and both profiles
should remain. Change only `PHASE` to `recreated`, reload and start again.
Expect both logins in reverse order, a clean temporary session and rejected
old handles. Stop the service and dispose of the test host. Keep loopback
navigation disabled in every live deployment.
