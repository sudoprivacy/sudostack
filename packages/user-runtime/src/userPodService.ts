import { runtimeDataMount, setupContainerName } from './runtimeData.js'
import { checkControllerIdentity, checkControllerService, controllerService } from './browserController.js'
import { BrowserSidecarSchema, browserResourceName, browserSidecar, checkBrowserTokens, checkPodStorage, type BrowserSidecar } from './browserSidecar.js'
import { browserWorkerName, runtimeUser } from './runtimeIsolation.js'
import { createHash, randomUUID } from 'node:crypto'
import { BlockList, isIPv4, isIPv6 } from 'node:net'
import { setTimeout as delay } from 'node:timers/promises'
import { z } from 'zod'
import { createEgressPolicy, parseEgressPolicy, POLICY_FILENAME, POLICY_ENVIRONMENT, type EgressPolicy } from '@sudo/egress-policy'
import { NexusZoneApiClient, userRuntimeServerName, createUserRuntimeCredentialBundle, type SessionCredential, type NexusVfsTlsConfig } from '@nexus-ai-fs/vfs-client'
import { buildKubectlBaseArgs, kubectlApply, readK8sResource, listK8sResources, deleteK8sResource, observeK8sRuntime, refreshK8sPodProjection, type K8sResource, type PodCreation } from './k8sResources.js'
import { parseCohostBuild, RuntimeReleaseSchema, type RuntimeRelease } from './runtimeRelease.js'
import { projectedRuntimeCredential, renewRuntimeSecretData } from './runtimeSecret.js'
import { PRIMARY_RUNTIME_ALLOCATION as PRIMARY_ALLOCATION, runtimeAllocationId as allocationName } from './agentRuntimeHomes.js'
export interface UserRuntimeConnectionConfig {
  endpoint: string
  authToken: string
  tls: NexusVfsTlsConfig
  runtimeEndpoint: string
}

export type UserRuntimeReady = (config: UserRuntimeConnectionConfig, ownerId: string, signal: AbortSignal) => Promise<void>

/** A running owner's configuration can change only through the controlled upgrade path. */
export class UserRuntimeUpdateRequiredError extends Error {
  constructor(readonly reason: 'runtime' | 'model-backend') {
    super(reason === 'runtime'
      ? 'User Pod image or configuration requires an explicit runtime upgrade'
      : 'User Pod model backend changes require an explicit runtime restart')
    this.name = 'UserRuntimeUpdateRequiredError'
  }
}

const OWNER_ANNOTATION = 'moss.sudo.dev/runtime-owner'
const ALLOCATION_ANNOTATION = 'moss.sudo.dev/runtime-allocation'
const SPEC_ANNOTATION = 'moss.sudo.dev/runtime-spec'
const APP_LABEL = 'moss-user-runtime'
const DATA_ROOT = runtimeDataMount.mountPath
const RUNTIME_PORT = 8443
const CREDENTIAL_VALIDITY_SECS = 300

// Observed only during a single upgrade, including any rollback.
interface UpgradeAttempt {
  candidateUid?: string
  dataUid: string | undefined
  browser: BrowserResources | undefined
}
type BrowserStorage = 'initial' | 'attach' | 'retain'
interface BrowserResources {
  volumeUid: string
  secretVersion: string
  serviceUid?: string
}
/** Upgrade locks this process holds, by namespace and name, across every service instance. */
const heldUpgradeLocks = new Set<string>()

/** Trusted deployment selection; identity, storage and issuer stay on the root service. */
export interface UserPodRuntimeProfile {
  release: RuntimeRelease
  egressAnalyzer?: { image: string; memoryLimit?: string; cpuLimit?: string }
  egressAnalyzerRelay?: { image: string; secretName: string }
}

export interface UserPodOptions {
  allocationId?: string
  image: string
  nodeHost: string
  namespace: string
  kubeconfig?: string
  storageClass: string
  storageSize?: string
  revocationConfigMap?: string
  revocationEndpoint?: string
  browser?: BrowserSidecar
  runtimeClassName?: string
  cpuLimit?: string
  memoryLimit?: string
  issuer: { endpoint: string; tls: NexusVfsTlsConfig }
  configuration?: (ownerId: string) => Promise<Record<string, string>>
  imagePullPolicy?: string
  imagePullSecrets?: string[]
  release?: RuntimeRelease
  egressAnalyzer?: { image: string; memoryLimit?: string; cpuLimit?: string }
  egressAnalyzerRelay?: { image: string; secretName: string }
  ownerRuntimeOverrides?: Readonly<Record<string, UserPodRuntimeProfile>>
}

// Kubernetes allows image updates without replacing the Pod or changing
// our annotation. Compare the admitted references, not CRI configuration IDs.
function podRevision(pod: K8sResource) {
  const containers = pod.spec?.containers
  const image = (name: string): string | undefined =>
    Array.isArray(containers) ? containers.find(c => c.name === name)?.image : undefined
  return { annotation: pod.metadata.annotations?.[SPEC_ANNOTATION], runtimeClass: pod.spec?.runtimeClassName,
    cohost: image('runtime'), browser: image(browserWorkerName) }
}

function matchesRevision(pod: K8sResource, expected: ReturnType<typeof podRevision>): boolean {
  const actual = podRevision(pod)
  return actual.annotation === expected.annotation && actual.runtimeClass === expected.runtimeClass &&
    actual.cohost === expected.cohost && actual.browser === expected.browser
}

function isReady(pod: K8sResource): boolean {
  return !pod.metadata.deletionTimestamp && pod.status?.phase === 'Running' &&
    pod.status.conditions?.some(condition => condition.type === 'Ready' && condition.status === 'True') === true
}

class RuntimeBindingChangedError extends Error {}

interface UserPodConnection {
  readonly active: boolean
  revision: ReturnType<typeof podRevision>
  config: UserRuntimeConnectionConfig
  podUid: string
  close: () => Promise<void>
  configure: (configuration: Record<string, string>) => Promise<void>
  configurePolicy: (policy: EgressPolicy) => Promise<void>
}

export interface UserPodResources {
  read: (kind: string, name: string) => Promise<K8sResource | undefined>
  /** Return the API server UID on Pod creation. Upgrades require this receipt for safe rollback. */
  write: (manifest: Record<string, unknown>, verb?: 'create' | 'apply' | 'patch') => Promise<void | PodCreation>
  remove?: (kind: 'pods' | 'secrets', name: string, uid: string) => Promise<void>
  list?: (kind: 'pods', selector: string) => Promise<K8sResource[]>
  observe?: (name: string) => Promise<{ version: string; binaryDigest: string }>
  refreshProjection?: (name: string, uid: string, ownerId: string) => Promise<void>
}

export interface UserPodInspection {
  ownerId: string
  allocationId: string
  isPresent: boolean
  isDrifted: boolean
  phase: string
  expectedImage: string
  observedImageDigest: string | null
  releaseId: string | null
  /** An upgrade or retirement in progress, or one an interrupted controller left behind. */
  upgradeLock: { createdAt: string | null } | null
}

/** The API server's observed object identity and version. */
export interface UserRuntimeResourceObservation {
  name: string
  uid: string
  resourceVersion: string
  deletionTimestamp: string | null
}

/** Independently read resource observations for one durable allocation. */
export interface UserPodStorageInspection {
  ownerId: string
  allocationId: string
  namespace: string
  pvc: UserRuntimeResourceObservation | null
  pod: UserRuntimeResourceObservation | null
  browserPvc?: UserRuntimeResourceObservation | null
}

const StorageObservationMetadata = z.object({
  name: z.string().min(1), namespace: z.string().min(1), uid: z.string().min(1),
  resourceVersion: z.string().min(1), deletionTimestamp: z.string().min(1).nullish(),
})

/** One owner allocation that currently has a Pod. */
export interface UserRuntimePlacement {
  ownerId: string
  allocationId: string
  podName: string
  phase: string
  createdAt: string | null
}

function kubernetesResources(options: UserPodOptions): UserPodResources {
  const base = buildKubectlBaseArgs(options.namespace, options.kubeconfig)
  return {
    read: (kind, name) => readK8sResource(base, kind, name),
    write: (manifest, verb) => kubectlApply(base, manifest, verb),
    remove: (kind, name, uid) => deleteK8sResource(base, options.namespace, kind, name, uid),
    list: (kind, selector) => listK8sResources(base, kind, selector),
    observe: name => observeK8sRuntime(base, name),
    refreshProjection: (name, uid, ownerId) => refreshK8sPodProjection(base, name, uid, ownerId),
  }
}

const privateIPv4 = new BlockList()
privateIPv4.addSubnet('10.0.0.0', 8)
privateIPv4.addSubnet('172.16.0.0', 12)
privateIPv4.addSubnet('192.168.0.0', 16)
privateIPv4.addSubnet('100.64.0.0', 10)

// Enrollment is a separate service. Never derive its address from the mTLS issuer.
function privateEnrollmentSocket(value: string): boolean {
  const parts = typeof value === 'string' && /^(?:([0-9.]+)|\[([a-f0-9:]+)\]):([1-9][0-9]{0,4})$/i.exec(value)
  if (!parts || Number(parts[3]) > 65535) return false
  const [, v4, v6] = parts
  return v4 ? isIPv4(v4) && privateIPv4.check(v4)
    : !!v6 && isIPv6(v6) && /^f[cd][a-f0-9]{2}:/i.test(v6)
}

/** Stable Kubernetes resource names are placement; signed owner identity controls access. */
export function userPodName(ownerId: string, allocationId = PRIMARY_ALLOCATION): string {
  userRuntimeServerName(ownerId)
  const allocation = allocationName(allocationId)
  const digest = createHash('sha256').update(ownerId)
  if (allocation !== PRIMARY_ALLOCATION) digest.update('\0').update(allocation)
  return `moss-user-${digest.digest('hex').slice(0, 40)}`
}

function userRuntimeCredentialData(ownerId: string, credential: SessionCredential): Record<string, string> {
  const bundle = createUserRuntimeCredentialBundle(ownerId, credential)
  return { [bundle.manifestName]: bundle.manifest.toString('utf8'),
    ...Object.fromEntries(Object.entries(bundle.files).map(([name, bytes]) => [name, bytes.toString('utf8')])) }
}

// A running cohost pins its signed subject. Only a new Pod may start with
// a new identity. Never turn a refused renewal into a fresh grant.
async function runtimeIdentity(issuer: NexusZoneApiClient, ownerId: string, podUid?: string, secret?: K8sResource) {
  const options = { validitySecs: CREDENTIAL_VALIDITY_SECS }
  return podUid
    ? issuer.renewSessionAgent(projectedRuntimeCredential(ownerId, secret?.data), options)
    : issuer.mintUserRuntime(ownerId, options)
}

/** Compose one owner allocation with its own native cohost and durable Nexus volume. */
function userPodManifests(ownerId: string, options: UserPodOptions) {
  const name = userPodName(ownerId, options.allocationId)
  const metadata = { name, namespace: options.namespace, labels: { app: APP_LABEL, runtime: name },
    annotations: { [OWNER_ANNOTATION]: ownerId, [ALLOCATION_ANNOTATION]: options.allocationId ?? PRIMARY_ALLOCATION } }
  const browser = options.browser && browserSidecar(name, options.browser, options.imagePullPolicy ?? 'IfNotPresent')
  const container = {
    name: 'runtime', image: options.image, imagePullPolicy: options.imagePullPolicy ?? 'IfNotPresent',
    command: ['nexusd-cohost'],
    args: ['--data-dir', `${DATA_ROOT}/nexus`, '--root-path', `${DATA_ROOT}/files`,
      '--plugin-dir', '/opt/scode-plugins', '--bind-addr', `0.0.0.0:${RUNTIME_PORT}`,
      'serve-user', '--owner', ownerId, '--credential', '/runtime-identity',
      '--backend-config', '/runtime-config/backend-config.json',
      ...(options.revocationEndpoint ? ['--crl-endpoint', options.revocationEndpoint] : []),
      ...(options.revocationConfigMap ? ['--crl-file', '/runtime-revocation/revocation.pem'] : [])],
    env: [{ name: 'SCODE_GLOBAL_CONFIG_DIR', value: `${DATA_ROOT}/scode` },
      { name: 'SCODE_CHECK_UPDATES', value: '0' }, { name: 'HOME', value: '/home/agent' },
      { name: POLICY_ENVIRONMENT, value: `/runtime-config/${POLICY_FILENAME}` }],
    resources: { requests: { cpu: '100m', memory: '128Mi' },
      limits: { cpu: options.cpuLimit ?? '2', memory: options.memoryLimit ?? '4Gi' } },
    securityContext: { allowPrivilegeEscalation: false, capabilities: { drop: ['ALL'] } },
    volumeMounts: [{ ...runtimeDataMount }, { name: 'home', mountPath: '/home/agent' },
      { name: 'credentials', mountPath: '/runtime-identity', readOnly: true },
      { name: 'configuration', mountPath: '/runtime-config', readOnly: true },
      ...(options.revocationConfigMap ? [{ name: 'revocation', mountPath: '/runtime-revocation', readOnly: true }] : [])],
    readinessProbe: { tcpSocket: { port: RUNTIME_PORT }, initialDelaySeconds: 1, periodSeconds: 2 },
  }
  const spec = {
    automountServiceAccountToken: false, restartPolicy: 'Always',
    runtimeClassName: options.runtimeClassName ?? 'gvisor',
    securityContext: { runAsNonRoot: true, runAsUser: runtimeUser, runAsGroup: runtimeUser, fsGroup: runtimeUser },
    containers: [container, ...(browser ? [browser.container] : []), ...(options.egressAnalyzer ? [{
      name: 'egress-analyzer', image: options.egressAnalyzer.image,
      imagePullPolicy: options.imagePullPolicy ?? 'IfNotPresent',
      command: ['gunicorn', '--workers', '1', '--bind', '127.0.0.1:59080', '--timeout', '60', 'sudo_analyzer:create_app()'],
      securityContext: { ...container.securityContext, runAsUser: 1001, runAsGroup: 1001 },
      resources: { requests: { cpu: '100m', memory: '512Mi' },
        limits: { cpu: options.egressAnalyzer.cpuLimit ?? '2', memory: options.egressAnalyzer.memoryLimit ?? '4Gi' } },
    }] : []), ...(options.egressAnalyzerRelay ? [{
      name: 'egress-analyzer-relay', image: options.egressAnalyzerRelay.image,
      imagePullPolicy: options.imagePullPolicy ?? 'IfNotPresent',
      command: ['caddy', 'run', '--config', '/relay/Caddyfile', '--adapter', 'caddyfile'],
      env: [{ name: 'NEXUS_DLP_NODE_IP', valueFrom: { fieldRef: { fieldPath: 'status.hostIP' } } },
        { name: 'XDG_CONFIG_HOME', value: '/tmp/config' }, { name: 'XDG_DATA_HOME', value: '/tmp/data' }],
      securityContext: { ...container.securityContext, runAsUser: 1002, runAsGroup: 1002, readOnlyRootFilesystem: true },
      resources: { requests: { cpu: '10m', memory: '16Mi' }, limits: { cpu: '250m', memory: '128Mi' } },
      volumeMounts: [{ name: 'analyzer-relay', mountPath: '/relay', readOnly: true },
        { name: 'analyzer-relay-tmp', mountPath: '/tmp' }],
    }] : [])],
    initContainers: [{ name: setupContainerName, image: options.image,
      imagePullPolicy: options.imagePullPolicy ?? 'IfNotPresent',
      command: ['sh', '-ec',
        'mkdir -p /data/scode /data/files; if [ -e /data/scode/sudocode.json ] || [ -L /data/scode/sudocode.json ]; then test "$(readlink /data/scode/sudocode.json)" = /runtime-config/sudocode.json; else ln -s /runtime-config/sudocode.json /data/scode/sudocode.json; fi'],
      securityContext: container.securityContext,
      volumeMounts: [{ ...runtimeDataMount },
        { name: 'configuration', mountPath: '/runtime-config', readOnly: true }],
    }],
    imagePullSecrets: (options.imagePullSecrets ?? []).map(name => ({ name })),
    volumes: [{ name: runtimeDataMount.name, persistentVolumeClaim: { claimName: name } },
      ...(browser?.volumes ?? []),
      ...(options.revocationConfigMap ? [{ name: 'revocation', configMap: { name: options.revocationConfigMap,
        items: [{ key: 'revocation.pem', path: 'revocation.pem' }] } }] : []),
      { name: 'home', emptyDir: {} }, { name: 'credentials', secret: { secretName: name } },
      { name: 'configuration', secret: { secretName: name, items: [
        { key: 'sudocode.json', path: 'sudocode.json' },
        { key: 'backend-config.json', path: 'backend-config.json' },
        { key: POLICY_FILENAME, path: POLICY_FILENAME },
      ] } }, ...(options.egressAnalyzerRelay ? [
        { name: 'analyzer-relay', secret: { secretName: options.egressAnalyzerRelay.secretName,
          defaultMode: 0o440, items: [{ key: 'Caddyfile', path: 'Caddyfile' },
            { key: 'authorization.caddy', path: 'authorization.caddy' }, { key: 'analyzer-ca.pem', path: 'analyzer-ca.pem' }] } },
        { name: 'analyzer-relay-tmp', emptyDir: { medium: 'Memory', sizeLimit: '16Mi' } },
      ] : [])],
  }
  const digest = createHash('sha256').update(JSON.stringify({ spec, release: options.release })).digest('hex')
  return {
    pod: { apiVersion: 'v1', kind: 'Pod', metadata: { ...metadata,
      annotations: { ...metadata.annotations, [SPEC_ANNOTATION]: digest,
        ...(options.release ? { 'moss.sudo.dev/runtime-release': options.release.releaseId,
          'moss.sudo.dev/engine-commit': options.release.engine.commit,
          'moss.sudo.dev/cohost-digest': options.release.cohost.binaryDigest } : {}) } }, spec },
    claim: { apiVersion: 'v1', kind: 'PersistentVolumeClaim', metadata,
      spec: { accessModes: ['ReadWriteOnce'], storageClassName: options.storageClass,
        resources: { requests: { storage: options.storageSize ?? '10Gi' } } } },
    secret: { apiVersion: 'v1', kind: 'Secret', type: 'Opaque', metadata },
    service: { apiVersion: 'v1', kind: 'Service', metadata,
      spec: { type: 'NodePort', selector: metadata.labels,
        ports: [{ name: 'nexus', port: RUNTIME_PORT, targetPort: RUNTIME_PORT, protocol: 'TCP' }] } },
  }
}

/** Coordinates user boxes without storing addresses, credentials or PID presence in SQL. */
export class UserPodService {
  private allocationRoot?: UserPodService
  private readonly allocations = new Map<string, UserPodService>()
  private readonly ownerServices = new Map<string, UserPodService>()
  private readonly connections = new Map<string, Promise<UserPodConnection>>()
  private readonly pendingResolutions = new Map<string, Promise<UserPodConnection>>()
  private readonly pendingDiscoveries = new Map<string, Promise<UserRuntimeConnectionConfig | undefined>>()
  private readonly lifecycle = new AbortController()
  private readonly runtimeHost: string

  constructor(private readonly options: UserPodOptions, private readonly resources = kubernetesResources(options),
    private readonly ready: UserRuntimeReady) {
    this.options = { ...options, allocationId: allocationName(options.allocationId ?? PRIMARY_ALLOCATION) }
    if (options.browser !== undefined) this.options.browser = BrowserSidecarSchema.parse(options.browser)
    if (typeof ready !== 'function') throw new Error('User runtimes require authenticated readiness verification')
    if (options.revocationConfigMap !== undefined) {
      this.options.revocationConfigMap = z.string().max(253).refine(name =>
        name.split('.').every(label => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/.test(label)),
      'Invalid revocation ConfigMap name').parse(options.revocationConfigMap)
    }
    if (options.revocationEndpoint !== undefined) {
      if (options.revocationConfigMap !== undefined) throw new Error('Choose a single revocation source')
      if (!privateEnrollmentSocket(options.revocationEndpoint)) throw new Error('Expected a private revocation endpoint')
    }
    if (options.browser && !options.revocationConfigMap && !options.revocationEndpoint) {
      throw new Error('Browser placement requires the signed runtime revocation list')
    }
    if (!options.image || !options.storageClass) throw new Error('User Pods require an image and retained storage')
    if (options.egressAnalyzer && options.egressAnalyzerRelay) throw new Error('Choose a dedicated analyzer or a node analyzer relay')
    if (options.egressAnalyzerRelay && (!options.egressAnalyzerRelay.image ||
      typeof options.egressAnalyzerRelay.secretName !== 'string' || options.egressAnalyzerRelay.secretName.length > 253 ||
      !/^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$/.test(options.egressAnalyzerRelay.secretName))) {
      throw new Error('Analyzer relay requires an image and a valid Secret name')
    }
    if (!options.nodeHost) throw new Error('User Pods require a private compute node host')
    const host = new URL(`https://${options.nodeHost}`)
    if (host.username || host.password || host.port || host.pathname !== '/' || host.search || host.hash) {
      throw new Error('User Pod compute host must be a hostname or IP address')
    }
    this.runtimeHost = host.hostname
    if (options.release && options.release.image.reference !== options.image) throw new Error('User runtime image differs from the shared release manifest')
    if (options.ownerRuntimeOverrides) {
      const profiles: Record<string, UserPodRuntimeProfile> = Object.fromEntries(Object.entries(options.ownerRuntimeOverrides).map(([ownerId, profile]) => {
        userRuntimeServerName(ownerId)
        return [ownerId, { release: RuntimeReleaseSchema.parse(profile.release),
          ...(profile.egressAnalyzer ? { egressAnalyzer: { ...profile.egressAnalyzer } } : {}),
          ...(profile.egressAnalyzerRelay ? { egressAnalyzerRelay: { ...profile.egressAnalyzerRelay } } : {}) }]
      }))
      this.options = { ...this.options, ownerRuntimeOverrides: profiles }
      const { ownerRuntimeOverrides: _overrides, release: _release,
        egressAnalyzer: _analyzer, egressAnalyzerRelay: _relay, ...placement } = this.options
      for (const [ownerId, profile] of Object.entries(profiles)) {
        this.ownerServices.set(ownerId, new UserPodService({ ...placement, ...profile,
          image: profile.release.image.reference }, this.resources, this.ready))
      }
    }
  }

  private runtimeForOwner(ownerId: string): UserPodService | undefined {
    const selected = this.ownerServices.get(ownerId)
    if (selected && this.lifecycle.signal.aborted) throw new Error('User Pod service is closed')
    return selected
  }

  /** Scope placement and retained storage while preserving the signed user identity. */
  forAllocation(allocationId: string): UserPodService {
    const root = this.allocationRoot ?? this
    if (root.lifecycle.signal.aborted) throw new Error('User Pod service is closed')
    allocationName(allocationId)
    if (allocationId === (root.options.allocationId ?? PRIMARY_ALLOCATION)) return root
    let service = root.allocations.get(allocationId)
    if (!service || service.lifecycle.signal.aborted) {
      service = new UserPodService({ ...root.options, allocationId }, root.resources, root.ready)
      service.allocationRoot = root
      root.allocations.set(allocationId, service)
    }
    return service
  }

  private async readAllocationResource(kind: string, name: string): Promise<K8sResource | undefined> {
    const resource = await this.resources.read(kind, name)
    const allocation = resource?.metadata.annotations?.[ALLOCATION_ANNOTATION] ?? PRIMARY_ALLOCATION
    if (resource && allocation !== (this.options.allocationId ?? PRIMARY_ALLOCATION)) {
      throw new RuntimeBindingChangedError('User runtime resource belongs to another allocation')
    }
    if (kind === 'pod' && resource) {
      const owner = resource.metadata.annotations?.[OWNER_ANNOTATION]
      if (!owner || name !== userPodName(owner, allocation)) throw new RuntimeBindingChangedError('User Pod belongs to another owner')
      if (!resource.spec) throw new RuntimeBindingChangedError('User Pod data volume is unavailable')
      try {
        checkPodStorage(name, resource.spec, resource.status)
      } catch (cause) {
        // A different storage binding cannot be repaired by retrying credential issuance.
        throw new RuntimeBindingChangedError(cause instanceof Error ? cause.message : 'Invalid Pod storage', { cause })
      }
    }
    return resource
  }

  /** Report version drift without provisioning a missing runtime. */
  async inspect(ownerId: string): Promise<UserPodInspection> {
    const selected = this.runtimeForOwner(ownerId)
    if (selected) return selected.inspect(ownerId)
    const name = userPodName(ownerId, this.options.allocationId)
    const [pod, lock] = await Promise.all([this.readAllocationResource('pod', name), this.readAllocationResource('secret', `${name}-upgrade`)])
    if (pod && pod.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId) throw new Error('User Pod belongs to another owner')
    if (lock && lock.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId) throw new Error('Runtime upgrade lock belongs to another owner')
    const expected = userPodManifests(ownerId, this.options).pod
    return { ownerId, allocationId: this.options.allocationId ?? PRIMARY_ALLOCATION, isPresent: Boolean(pod), isDrifted: Boolean(pod && (!matchesRevision(pod, podRevision(expected)) ||
      (this.options.release && pod.status?.phase === 'Running' && !this.isReleaseImage(pod)))),
      phase: pod?.status?.phase ?? 'absent', expectedImage: this.options.image,
      observedImageDigest: pod?.status?.containerStatuses?.find(container => container.name === 'runtime')?.imageID ?? null,
      releaseId: this.options.release?.releaseId ?? null,
      upgradeLock: lock ? { createdAt: lock.metadata.creationTimestamp ?? null } : null }
  }

  /** Read owner PVC/Pod identities without connecting, minting credentials or provisioning. */
  async inspectStorage(ownerId: string): Promise<UserPodStorageInspection> {
    if (this.lifecycle.signal.aborted) throw new Error('User Pod service is closed')
    const selected = this.runtimeForOwner(ownerId)
    if (selected) return selected.inspectStorage(ownerId)
    const name = userPodName(ownerId, this.options.allocationId)
    const observe = async (kind: 'pvc' | 'pod', resourceName = name): Promise<UserRuntimeResourceObservation | null> => {
      const resource = await this.readAllocationResource(kind, resourceName)
      if (!resource) return null
      if (resource.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId) {
        throw new Error('User runtime storage resource belongs to another owner')
      }
      const metadata = StorageObservationMetadata.parse(resource.metadata)
      if (metadata.name !== resourceName || metadata.namespace !== this.options.namespace) {
        throw new Error('User runtime storage resource differs from the requested location')
      }
      return { name: metadata.name, uid: metadata.uid, resourceVersion: metadata.resourceVersion,
        deletionTimestamp: metadata.deletionTimestamp ?? null }
    }
    const [pvc, pod, browserPvc] = await Promise.all([observe('pvc'), observe('pod'),
      this.options.browser ? observe('pvc', browserResourceName(name)) : undefined])
    return { ownerId, allocationId: this.options.allocationId ?? PRIMARY_ALLOCATION,
      namespace: this.options.namespace, pvc, pod, ...(browserPvc !== undefined ? { browserPvc } : {}) }
  }

  /** Every owner allocation with a Pod in this namespace, for fleet views. It provisions nothing. */
  async runtimes(): Promise<UserRuntimePlacement[]> {
    if (!this.resources.list) throw new Error('Runtime listing is unavailable')
    const pods = await this.resources.list('pods', `app=${APP_LABEL}`)
    return pods.flatMap(pod => {
      const ownerId = pod.metadata.annotations?.[OWNER_ANNOTATION]
      const allocationId = pod.metadata.annotations?.[ALLOCATION_ANNOTATION] ?? PRIMARY_ALLOCATION
      // Pod names derive from owner and allocation; anything else is not an owner runtime.
      try { if (!ownerId || pod.metadata.name !== userPodName(ownerId, allocationId)) return [] }
      catch { return [] }
      return [{ ownerId, allocationId, podName: pod.metadata.name, phase: pod.status?.phase ?? 'Unknown',
        createdAt: pod.metadata.creationTimestamp ?? null }]
    })
  }

  /**
   * Remove an upgrade lock that an interrupted controller left behind. Only a
   * lock this process does not hold, naming this owner, and created at least a
   * second before `createdBefore` is removed, by its observed UID. The caller
   * passes its own start time after draining peer controllers. Returns false
   * when the owner has no lock.
   */
  async recoverUpgradeLock(ownerId: string, createdBefore: Date): Promise<boolean> {
    const selected = this.runtimeForOwner(ownerId)
    if (selected) return selected.recoverUpgradeLock(ownerId, createdBefore)
    if (!this.resources.remove) throw new Error('Runtime lock recovery is unavailable')
    const lockName = `${userPodName(ownerId, this.options.allocationId)}-upgrade`
    if (heldUpgradeLocks.has(`${this.options.namespace}/${lockName}`)) throw new Error('This controller holds the runtime upgrade lock')
    const lock = await this.readAllocationResource('secret', lockName)
    if (!lock) return false
    if (lock.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId || !lock.metadata.uid) throw new Error('Runtime upgrade lock belongs to another owner or lacks an identity')
    // Kubernetes records creation in whole seconds.
    const created = Date.parse(lock.metadata.creationTimestamp ?? '')
    if (!Number.isFinite(created) || created > createdBefore.getTime() - 1000) throw new Error('Runtime upgrade lock is not older than this controller')
    await this.resources.remove('secrets', lockName, lock.metadata.uid)
    return true
  }

  private isReleaseImage(pod: K8sResource): boolean {
    const imageId = pod.status?.containerStatuses?.find(container => container.name === 'runtime')?.imageID
    const release = this.options.release
    if (!release) return true
    // Config hashes from loaded image archives differ from registry manifest
    // hashes. Refuse an ambiguous report instead of comparing unlike digests.
    const observed = release.image.digestKind === 'oci-config'
      ? /^(?:docker:\/\/)?(sha256:[a-f0-9]{64})$/.exec(imageId ?? '')?.[1]
      : /@(sha256:[a-f0-9]{64})$/.exec(imageId ?? '')?.[1]
    return observed === release.image.digest
  }

  /** Serialize rollouts across controllers; only the Pod is replaced and the owner PVC is retained. */
  async upgrade(ownerId: string, drain: (previous?: UserRuntimeConnectionConfig) => Promise<void>, configuration?: Record<string, string>): Promise<UserRuntimeConnectionConfig> {
    const selected = this.runtimeForOwner(ownerId)
    if (selected) return selected.upgrade(ownerId, drain, configuration)
    if (this.lifecycle.signal.aborted) throw new Error('User Pod service is closed')
    if (!this.resources.remove) throw new Error('Runtime replacement is unavailable')
    const name = userPodName(ownerId, this.options.allocationId)
    const lock = await this.lockOwner(ownerId, name)
    try {
      await this.pendingResolutions.get(ownerId)
      const pending = this.connections.get(ownerId)
      if (pending) await pending
      const pod = await this.readAllocationResource('pod', name)
      if (pod && (pod.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId || !pod.metadata.uid)) throw new Error('User Pod belongs to another owner or lacks an identity')
      const dataUid = await this.volumeUid(ownerId, name)
      if (!dataUid && (pod || await this.readAllocationResource('secret', name) || await this.readAllocationResource('service', name))) {
        throw new Error('Nexus allocation has lost its retained volume')
      }
      // The server may still present an older leaf. Renew the current signed
      // projection before attempting an authenticated drain of the same Pod.
      let previous: UserRuntimeConnectionConfig | undefined
      if (pod) {
        const connection = await this.runtimeConnection(ownerId)
        if (pod.status?.phase === 'Succeeded' || pod.status?.phase === 'Failed') {
          // Terminal Pods cannot answer mTLS. Validate retained ownership before
          // letting the controller drain work and replace only this Pod.
          const secret = await this.readAllocationResource('secret', name)
          if (!secret?.metadata.uid || secret.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId) {
            throw new Error('User Pod Secret belongs to another owner or lacks an identity')
          }
        } else {
          previous = connection
          await this.refreshUpgradeIdentity(ownerId, pod)
          await this.ready(previous, ownerId, this.lifecycle.signal)
        }
        await this.assertUpgradePod(ownerId, pod)
      }
      // A stopped allocation cannot prove that it has never had a browser.
      // Only a fresh allocation or a verified live Pod without a browser may
      // provision a new claim. A missing retained claim needs reconciliation.
      const observed = pod?.spec ? checkPodStorage(name, pod.spec) : undefined
      const claim = userPodManifests(ownerId, this.options).claim
      const mode = this.options.browser?.controller || observed === 'controller' ? 'controller'
        : this.options.browser || observed ? 'local' : false
      const storage = !dataUid ? 'initial' : observed === false ? 'attach' : 'retain'
      const browserResources = await this.ensureBrowser(ownerId, claim, { mode, storage })
      const attempt: UpgradeAttempt = { dataUid, browser: browserResources }
      await drain(previous)
      if (pod) await this.assertUpgradePod(ownerId, pod)
      const connection = this.connections.get(ownerId)
      if (connection) await (await connection).close()
      this.connections.delete(ownerId)
      // Join configuration delivery and certificate renewal before capturing
      // rollback state or replacing the Secret with the next runtime's data.
      const savedSecret = await this.readAllocationResource('secret', name)
      if (savedSecret && savedSecret.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId) throw new Error('User Pod Secret belongs to another owner')
      const saved: Record<string, string> = {}
      for (const key of ['sudocode.json', 'backend-config.json', POLICY_FILENAME]) {
        if (savedSecret?.data?.[key]) saved[key] = Buffer.from(savedSecret.data[key], 'base64').toString('utf8')
      }
      const verifyStorage = () => Promise.all([
        this.volumeUid(ownerId, name, dataUid),
        browserResources && this.ensureBrowser(ownerId, claim, { mode, storage, expected: browserResources }),
      ])
      await verifyStorage()
      if (pod) {
        await this.resources.remove('pods', name, pod.metadata.uid!)
        await this.waitForPodRemoval(name)
      }
      const next = this.open(ownerId, configuration, undefined, attempt)
      this.connections.set(ownerId, next)
      try { return (await next).config }
      catch (error) {
        this.connections.delete(ownerId)
        if (pod?.spec) {
          try {
            const failed = await this.readAllocationResource('pod', name)
            if (failed) {
              const expected = userPodManifests(ownerId, this.options).pod
              if (failed.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId || !attempt.candidateUid ||
                  failed.metadata.uid !== attempt.candidateUid ||
                  failed.metadata.annotations?.[SPEC_ANNOTATION] !== expected.metadata.annotations[SPEC_ANNOTATION]) {
                throw new Error('Runtime rollback refused a replacement with another identity')
              }
              await verifyStorage()
              await this.resources.remove('pods', name, attempt.candidateUid)
              await this.waitForPodRemoval(name)
            }
            const restored = this.open(ownerId, saved, pod, attempt)
            this.connections.set(ownerId, restored)
            await restored
          } catch (rollbackError) {
            this.connections.delete(ownerId)
            throw new AggregateError([error, rollbackError], 'Runtime upgrade and rollback failed; the owner volume is retained')
          }
        }
        throw error
      }
    } finally {
      await this.unlockOwner(lock)
    }
  }

  /**
   * Stop an owner's runtime without replacing it, e.g. after the owner is
   * disabled. Under the upgrade lock this closes the controller connection and
   * removes only the owner's Pod by its observed UID; the volume, Service and
   * Secret remain. A later `resolve` recreates the Pod on the retained volume,
   * while discovery never does. Returns false when the owner has no Pod.
   */
  async retire(ownerId: string): Promise<boolean> {
    const selected = this.runtimeForOwner(ownerId)
    if (selected) return selected.retire(ownerId)
    if (this.lifecycle.signal.aborted) throw new Error('User Pod service is closed')
    if (!this.resources.remove) throw new Error('Runtime retirement is unavailable')
    const name = userPodName(ownerId, this.options.allocationId)
    const lock = await this.lockOwner(ownerId, name)
    try {
      await this.pendingResolutions.get(ownerId)
      const connection = this.connections.get(ownerId)
      this.connections.delete(ownerId)
      if (connection) await connection.then(open => open.close(), () => undefined)
      const pod = await this.readAllocationResource('pod', name)
      if (!pod) return false
      if (pod.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId || !pod.metadata.uid) throw new Error('User Pod belongs to another owner or lacks an identity')
      await this.resources.remove('pods', name, pod.metadata.uid)
      await this.waitForPodRemoval(name)
      return true
    } finally {
      await this.unlockOwner(lock)
    }
  }

  /** Create the owner's lock; Kubernetes refuses a second one while any controller holds it. */
  private async lockOwner(ownerId: string, name: string): Promise<K8sResource> {
    const lockName = `${name}-upgrade`
    const operation = randomUUID()
    await this.resources.write({ apiVersion: 'v1', kind: 'Secret', type: 'Opaque',
      metadata: { name: lockName, namespace: this.options.namespace,
        annotations: { [OWNER_ANNOTATION]: ownerId, [ALLOCATION_ANNOTATION]: this.options.allocationId ?? PRIMARY_ALLOCATION, 'moss.sudo.dev/upgrade-operation': operation } }, stringData: {} }, 'create')
    const lock = await this.readAllocationResource('secret', lockName)
    if (!lock?.metadata.uid || lock.metadata.annotations?.['moss.sudo.dev/upgrade-operation'] !== operation) throw new Error('Runtime upgrade lock was not acquired')
    heldUpgradeLocks.add(`${this.options.namespace}/${lockName}`)
    return lock
  }

  private async unlockOwner(lock: K8sResource): Promise<void> {
    try { await this.resources.remove!('secrets', lock.metadata.name, lock.metadata.uid!) }
    finally { heldUpgradeLocks.delete(`${this.options.namespace}/${lock.metadata.name}`) }
  }

  private async waitForPodRemoval(name: string): Promise<void> {
    const deadline = Date.now() + 90_000
    while (await this.readAllocationResource('pod', name)) {
      if (Date.now() >= deadline) throw new Error('User runtime did not finish draining within 90 seconds')
      await delay(1000)
    }
  }

  private async assertUpgradePod(ownerId: string, observed: K8sResource): Promise<void> {
    const current = await this.readAllocationResource('pod', userPodName(ownerId, this.options.allocationId))
    if (!current || !observed.metadata.uid || current.metadata.uid !== observed.metadata.uid || current.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId ||
        current.metadata.deletionTimestamp || !matchesRevision(current, podRevision(observed))) {
      throw new Error('User Pod identity changed during runtime upgrade')
    }
  }

  private async refreshUpgradeIdentity(ownerId: string, pod: K8sResource): Promise<void> {
    const name = userPodName(ownerId, this.options.allocationId)
    const secret = await this.readAllocationResource('secret', name)
    if (!secret?.metadata.uid || secret.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId) {
      throw new Error('User Pod Secret belongs to another owner or lacks an identity')
    }
    await this.assertUpgradePod(ownerId, pod)
    const issuer = NexusZoneApiClient.withMtls(this.options.issuer.endpoint, this.options.issuer.tls)
    try {
      const credential = await runtimeIdentity(issuer, ownerId, pod.metadata.uid, secret)
      await this.assertUpgradePod(ownerId, pod)
      // Keep projected model configuration and use the observed Secret version
      // so a concurrent replacement cannot receive another Pod's update.
      await this.updateCredentialSecret(ownerId, secret, userRuntimeCredentialData(ownerId, credential), credential.caPem, pod.metadata.uid!)
    } finally { issuer.close() }
  }

  private async updateCredentialSecret(ownerId: string, secret: K8sResource, values: Record<string, string>, ca: Buffer, podUid?: string): Promise<void> {
    if (!secret.metadata.uid || !secret.metadata.resourceVersion || secret.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId) throw new Error('Credential update requires the observed owner Secret identity and version')
    const annotations = { ...secret.metadata.annotations }
    // JSON Patch tests the identity/version/owner and updates data atomically,
    // without copying certificate history into the apply annotation.
    await this.resources.write({ apiVersion: 'v1', kind: 'Secret', type: 'Opaque',
      metadata: { name: secret.metadata.name, namespace: this.options.namespace,
        uid: secret.metadata.uid, resourceVersion: secret.metadata.resourceVersion,
        annotations, labels: secret.metadata.labels },
      data: renewRuntimeSecretData(ownerId, secret.data ?? {}, values, ca) }, 'patch')
    // A Pod update asks kubelet to project the new generation before readiness.
    if (podUid) await this.resources.refreshProjection?.(secret.metadata.name, podUid, ownerId)
  }

  private async runtimeConnection(ownerId: string): Promise<UserRuntimeConnectionConfig> {
    const name = userPodName(ownerId, this.options.allocationId)
    const service = await this.readAllocationResource('service', name)
    if (service?.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId) throw new Error('User Pod Service belongs to another owner')
    const serviceSpec = z.object({ type: z.literal('NodePort'), selector: z.record(z.string(), z.string()),
      ports: z.array(z.object({ name: z.literal('nexus'), port: z.literal(RUNTIME_PORT),
        targetPort: z.literal(RUNTIME_PORT), nodePort: z.number().int().min(1).max(65535) })).length(1),
    }).parse(service.spec)
    if (serviceSpec.selector.app !== APP_LABEL || serviceSpec.selector.runtime !== name) throw new Error('User Pod Service does not select its owned runtime')
    return { ...this.options.issuer, authToken: '', runtimeEndpoint: `https://${this.runtimeHost}:${serviceSpec.ports[0]!.nodePort}` }
  }

  /** Discover an existing owner box without creating a Pod or workspace for a list request. */
  async find(ownerId: string): Promise<UserRuntimeConnectionConfig | undefined> {
    const selected = this.runtimeForOwner(ownerId)
    if (selected) return selected.find(ownerId)
    if (this.lifecycle.signal.aborted) throw new Error('User Pod service is closed')
    let discovery = this.pendingDiscoveries.get(ownerId)
    if (!discovery) {
      discovery = this.findConnection(ownerId)
      this.pendingDiscoveries.set(ownerId, discovery)
    }
    try { return await discovery }
    finally {
      if (this.pendingDiscoveries.get(ownerId) === discovery) this.pendingDiscoveries.delete(ownerId)
    }
  }

  private async findConnection(ownerId: string): Promise<UserRuntimeConnectionConfig | undefined> {
    const name = userPodName(ownerId, this.options.allocationId)
    const [lock, pod] = await Promise.all([
      this.readAllocationResource('secret', `${name}-upgrade`),
      this.readAllocationResource('pod', name),
    ])
    if (lock) throw new Error('User runtime is draining for an upgrade')
    if (!pod) return undefined
    if (pod.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId) throw new Error('User Pod belongs to another owner')
    if (!pod.metadata.uid) throw new Error('Existing user Pod lacks an observed identity')
    if (pod.status?.phase !== 'Running') throw new Error('Existing user runtime is not running')
    const cached = this.connections.get(ownerId)
    if (cached) {
      const connection = await cached
      if (connection.active && connection.podUid === pod.metadata.uid && isReady(pod) && matchesRevision(pod, connection.revision)) {
        return connection.config
      }
    }
    // Discovery observes the existing release. It must not provision the desired
    // release or add this unverified build to resolve()'s execution cache.
    await this.refreshUpgradeIdentity(ownerId, pod)
    const config = await this.runtimeConnection(ownerId)
    await this.ready(config, ownerId, this.lifecycle.signal)
    await this.assertUpgradePod(ownerId, pod)
    if (await this.readAllocationResource('secret', `${name}-upgrade`)) throw new Error('User runtime is draining for an upgrade')
    if (this.lifecycle.signal.aborted) throw new Error('User Pod service is closed')
    return config
  }

  async resolve(ownerId: string, configuration?: Record<string, string>): Promise<UserRuntimeConnectionConfig> {
    const selected = this.runtimeForOwner(ownerId)
    if (selected) return selected.resolve(ownerId, configuration)
    if (this.lifecycle.signal.aborted) throw new Error('User Pod service is closed')
    userPodName(ownerId, this.options.allocationId)
    let resolution = this.pendingResolutions.get(ownerId)
    if (!resolution) {
      resolution = this.resolveConnection(ownerId, configuration)
      this.pendingResolutions.set(ownerId, resolution)
    }
    try {
      const connection = await resolution
      if (configuration) await connection.configure(configuration)
      return connection.config
    } finally {
      if (this.pendingResolutions.get(ownerId) === resolution) this.pendingResolutions.delete(ownerId)
    }
  }

  /** Deliver policy to an existing verified runtime without changing its model backend. */
  async configurePolicy(ownerId: string, input: EgressPolicy): Promise<UserRuntimeConnectionConfig | undefined> {
    const selected = this.runtimeForOwner(ownerId)
    if (selected) return selected.configurePolicy(ownerId, input)
    const policy = parseEgressPolicy(input)
    if (!(await this.find(ownerId))) return undefined
    await this.resolve(ownerId)
    const connection = await this.connections.get(ownerId)
    if (!connection) throw new Error('User runtime connection is unavailable')
    await connection.configurePolicy(policy)
    return connection.config
  }

  private async resolveConnection(ownerId: string, configuration?: Record<string, string>): Promise<UserPodConnection> {
    const name = userPodName(ownerId, this.options.allocationId)
    const [lock, pod] = await Promise.all([
      this.readAllocationResource('secret', `${name}-upgrade`),
      this.readAllocationResource('pod', name),
    ])
    if (lock) throw new Error('User runtime is draining for an upgrade')
    if (pod && pod.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId) throw new Error('User Pod belongs to another owner')
    let connection = this.connections.get(ownerId)
    if (connection) {
      const existing = await connection
      if (existing.active && pod?.metadata.uid === existing.podUid && isReady(pod) && matchesRevision(pod, existing.revision)) {
        return existing
      }
      await existing.close()
      this.connections.delete(ownerId)
    }
    connection = this.open(ownerId, configuration)
    this.connections.set(ownerId, connection)
    try { return await connection } catch (error) {
      if (this.connections.get(ownerId) === connection) this.connections.delete(ownerId)
      throw error
    }
  }

  /** Both claims must remain the observed filesystems, even when their names are reused. */
  private async volumeUid(ownerId: string, name: string, expected?: string, initial = false): Promise<string | undefined> {
    const pvc = await this.readAllocationResource('pvc', name)
    if (expected && pvc?.metadata.uid !== expected) throw new Error('Retained volume identity changed')
    if (!pvc) return undefined
    const { metadata, spec } = pvc
    if (metadata.name !== name || metadata.namespace !== this.options.namespace ||
        metadata.annotations?.[OWNER_ANNOTATION] !== ownerId || !metadata.uid || metadata.deletionTimestamp) {
      throw new Error('Runtime volume belongs to another owner or is terminating')
    }
    if (spec?.storageClassName !== this.options.storageClass || spec.volumeMode === 'Block' || pvc.status?.phase === 'Lost' ||
        !Array.isArray(spec.accessModes) || spec.accessModes.length !== 1 || spec.accessModes[0] !== 'ReadWriteOnce') {
      throw new Error('Runtime requires its retained filesystem volume')
    }
    // No Nexus claim exists on first start. Only a blank claim waiting for
    // its first consumer can be left over from an interrupted bootstrap.
    if (initial && (pvc.status?.phase !== 'Pending' || spec.volumeName || spec.selector ||
        spec.dataSource || spec.dataSourceRef)) {
      throw new Error('Nexus allocation has lost its retained volume')
    }
    return metadata.uid
  }

  /** Revalidate the same resources before drain, removal and attachment, including rollback. */
  private async ensureBrowser(ownerId: string, claim: ReturnType<typeof userPodManifests>['claim'],
    options: { mode: ReturnType<typeof checkPodStorage>; storage: BrowserStorage; expected?: BrowserResources }): Promise<BrowserResources | undefined> {
    const { mode, expected } = options
    const name = browserResourceName(claim.metadata.name)
    const initial = options.storage === 'initial'
    if (!mode) {
      // A browserless first start must not adopt old profiles on a later upgrade.
      if (initial) await this.volumeUid(ownerId, name, undefined, true)
      return undefined
    }
    const controller = mode === 'controller'
    const read = async (kind: 'secret' | 'service') => {
      const object = await this.readAllocationResource(kind, name)
      if (object && (object.metadata.name !== name || object.metadata.namespace !== this.options.namespace ||
          object.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId || !object.metadata.uid || object.metadata.deletionTimestamp)) {
        throw new Error('Browser resource belongs to another owner or is terminating')
      }
      return object
    }
    const [secret, storage, existing] = await Promise.all([
      read('secret'), this.volumeUid(ownerId, name, expected?.volumeUid, initial), controller ? read('service') : undefined,
    ])
    if (!secret?.metadata.resourceVersion || !secret.metadata.uid) throw new Error('Browser requires distinct owner credentials')
    const secretVersion = secret.metadata.uid + '/' + secret.metadata.resourceVersion
    if (expected && secretVersion !== expected.secretVersion) throw new Error('Browser credentials changed during upgrade')
    checkBrowserTokens(secret.data)
    let serviceUid: string | undefined
    if (controller) {
      if (expected && existing?.metadata.uid !== expected.serviceUid) throw new Error('Browser Service identity changed')
      checkControllerIdentity(name, this.options.namespace, secret?.data)
      const manifest = controllerService(claim.metadata, name)
      if (!existing) {
        try { await this.resources.write(manifest, 'create') } catch (error) {
          if (!(error instanceof Error) || !error.message.includes('AlreadyExists')) throw error
        }
      }
      const service = existing ?? await read('service')
      checkControllerService(manifest, service)
      serviceUid = service?.metadata.uid
    }
    if (!storage) {
      if (options.storage === 'retain') {
        throw new Error('Browser allocation has lost its retained volume')
      }
      try {
        await this.resources.write({ ...claim, metadata: { ...claim.metadata, name } }, 'create')
      } catch (error) {
        if (!(error instanceof Error) || !error.message.includes('AlreadyExists')) throw error
      }
    }
    const volumeUid = storage ?? await this.volumeUid(ownerId, name, undefined, initial)
    if (!volumeUid) throw new Error('Browser requires its retained filesystem volume')
    return { volumeUid, serviceUid, secretVersion }
  }

  private async open(ownerId: string, suppliedConfiguration?: Record<string, string>, previousPod?: K8sResource, attempt?: UpgradeAttempt): Promise<UserPodConnection> {
    const manifests = userPodManifests(ownerId, this.options)
    if (previousPod) {
      if (previousPod.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId || !previousPod.spec) throw new Error('Runtime rollback requires the observed owner Pod')
      manifests.pod = { ...manifests.pod, metadata: { ...manifests.pod.metadata,
        annotations: previousPod.metadata.annotations as typeof manifests.pod.metadata.annotations },
      spec: previousPod.spec as typeof manifests.pod.spec }
    }
    const name = manifests.pod.metadata.name
    const revision = podRevision(manifests.pod)
    const assertOwner = async (kind: string) => {
      const existing = await this.readAllocationResource(kind, name)
      if (existing && existing.metadata.annotations?.[OWNER_ANNOTATION] !== ownerId) {
        throw new RuntimeBindingChangedError(`User Pod ${kind} belongs to another owner`)
      }
      return existing
    }
    const ensureCreated = async (kind: string, manifest: Record<string, unknown>) => {
      if (await assertOwner(kind)) return
      try { return await this.resources.write(manifest, 'create') } catch (error) {
        if (!(error instanceof Error) || !error.message.includes('AlreadyExists')) throw error
        await assertOwner(kind)
      }
    }
    const existingPod = await assertOwner('pod')
    if (existingPod && (attempt || existingPod.metadata.deletionTimestamp)) throw new Error('User Pod identity changed during startup')
    if (existingPod && !existingPod.metadata.uid) throw new Error('Existing user Pod lacks an observed identity')
    let uid = existingPod?.metadata.uid
    const observedPod = async () => {
      const pod = await assertOwner('pod')
      if (!pod?.metadata.uid || (uid && pod.metadata.uid !== uid) || pod.metadata.deletionTimestamp) {
        throw new RuntimeBindingChangedError('User Pod identity changed during startup or renewal')
      }
      // An ordinary concurrent resolve can join a Pod created by its peer.
      // Pin its first observation through readiness and all later renewals.
      uid ??= pod.metadata.uid
      if (!matchesRevision(pod, revision)) throw new UserRuntimeUpdateRequiredError('runtime')
      return pod
    }
    if (existingPod && !matchesRevision(existingPod, revision)) {
      throw new UserRuntimeUpdateRequiredError('runtime')
    }
    const defaults = { 'sudocode.json': '{}', 'backend-config.json': '{"mounts":[]}',
      [POLICY_FILENAME]: JSON.stringify(createEgressPolicy()) }
    const savedSecret = await assertOwner('secret')
    const existingService = await assertOwner('service')
    const existingClaim = await this.volumeUid(ownerId, name, attempt?.dataUid)
    if (!existingClaim && (existingPod || previousPod || savedSecret || existingService)) {
      throw new Error('Nexus allocation has lost its retained volume')
    }
    const saved: Record<string, string> = {}
    for (const key of Object.keys(defaults)) {
      const encoded = savedSecret?.data?.[key]
      if (encoded !== undefined) saved[key] = Buffer.from(encoded, 'base64').toString('utf8')
      else if (existingPod) throw new Error('Existing User Pod configuration is incomplete')
    }
    const requested = suppliedConfiguration ?? await this.options.configuration?.(ownerId)
    let configuration: Record<string, string> = { ...defaults, ...saved, ...requested }
    if (existingPod && saved['backend-config.json'] !== configuration['backend-config.json']) {
      throw new UserRuntimeUpdateRequiredError('model-backend')
    }
    const browser = checkPodStorage(name, manifests.pod.spec)
    if (existingPod?.spec && browser !== checkPodStorage(name, existingPod.spec)) throw new UserRuntimeUpdateRequiredError('runtime')
    const browserResources = await this.ensureBrowser(ownerId, manifests.claim, {
      mode: browser, storage: existingClaim ? 'retain' : 'initial', expected: attempt?.browser,
    })
    if (!existingClaim) await ensureCreated('pvc', manifests.claim)
    const dataUid = existingClaim ?? await this.volumeUid(ownerId, name)
    if (!dataUid) throw new Error('Nexus requires its retained filesystem volume')
    let updates = Promise.resolve()
    const refresh = (replacement?: Record<string, string> | ((current: Record<string, string>) => Record<string, string>)) => {
      const update = updates.catch(() => {}).then(async () => {
        const [observed] = await Promise.all([assertOwner('secret'), uid && observedPod()])
        const next = typeof replacement === 'function' ? replacement(configuration) : replacement ?? configuration
        const issuer = NexusZoneApiClient.withMtls(this.options.issuer.endpoint, this.options.issuer.tls)
        try {
          const credential = await runtimeIdentity(issuer, ownerId, uid, observed)
          // Issuance can outlive the Pod. A same-name replacement may keep the same Secret.
          if (uid) await observedPod()
          const values = { ...next, ...userRuntimeCredentialData(ownerId, credential) }
          if (observed) await this.updateCredentialSecret(ownerId, observed, values, credential.caPem, uid)
          else await this.resources.write({ ...manifests.secret, stringData: values }, 'create')
          configuration = next
        } finally { issuer.close() }
      })
      updates = update
      return update
    }
    // Both credential delivery and readiness can outlive the original claims.
    const verifyVolumes = () => Promise.all([
      this.volumeUid(ownerId, name, dataUid),
      browserResources && this.volumeUid(ownerId, browserResourceName(name), browserResources.volumeUid),
    ])
    await refresh()
    await verifyVolumes()
    const created = existingPod ? undefined : await ensureCreated('pod', manifests.pod)
    if (attempt) {
      if (!created?.uid) throw new Error('Runtime replacement lacks a confirmed Pod creation')
      if (!previousPod) attempt.candidateUid = created.uid
    }
    uid ??= created?.uid
    const deadline = Date.now() + 90_000
    let readyPod: K8sResource
    while (true) {
      if (this.lifecycle.signal.aborted) throw new Error('User Pod service is closed')
      const current = await observedPod()
      if (isReady(current)) {
        readyPod = current
        break
      }
      if (current.status?.phase === 'Failed' || current.status?.phase === 'Succeeded') {
        throw new Error('User Pod exited before its service became ready')
      }
      if (Date.now() >= deadline) throw new Error('User Pod service did not become Ready within 90 seconds')
      await delay(1000)
    }
    await ensureCreated('service', manifests.service)
    const config = await this.runtimeConnection(ownerId)
    if (this.options.release && !previousPod) {
      const runningPod = await observedPod()
      if (!this.isReleaseImage(runningPod)) throw new Error('Running user runtime image differs from the verified release manifest')
      if (!this.resources.observe) throw new Error('Runtime build verification is unavailable')
      const observed = await this.resources.observe(name)
      const build = parseCohostBuild(observed.version)
      const expected = this.options.release
      if (build.commit !== expected.engine.commit || build.version !== expected.cohost.version ||
        build.nexusVersion !== expected.cohost.nexusVersion || build.pluginAbi !== expected.cohost.pluginAbi ||
        observed.binaryDigest !== expected.cohost.binaryDigest) throw new Error('Running user runtime differs from the verified release manifest')
    }
    await this.ready(config, ownerId, this.lifecycle.signal)
    const [published] = await Promise.all([observedPod(), verifyVolumes()])
    if (!isReady(published)) {
      throw new Error('User Pod is no longer ready after authentication')
    }
    let timer: ReturnType<typeof setTimeout> | undefined
    let isActive = true
    const renew = async () => {
      if (!isActive || this.lifecycle.signal.aborted) return
      let retryMs = 90_000
      try { await refresh() } catch (error) {
        if (error instanceof RuntimeBindingChangedError || error instanceof UserRuntimeUpdateRequiredError) {
          isActive = false
          return
        }
        retryMs = 5_000
        process.stderr.write('[UserPodService] runtime credential renewal failed; retrying in five seconds\n')
      }
      if (isActive) { timer = setTimeout(() => { void renew() }, retryMs); timer.unref() }
    }
    timer = setTimeout(() => { void renew() }, 90_000)
    timer.unref()
    return {
      get active() { return isActive },
      revision, podUid: readyPod.metadata.uid!,
      configure: async (next) => {
        if (!isActive || this.lifecycle.signal.aborted) throw new Error('User Pod connection is closed')
        const replacement = { ...defaults, ...next }
        if (configuration['backend-config.json'] !== replacement['backend-config.json']) {
          throw new UserRuntimeUpdateRequiredError('model-backend')
        }
        if (JSON.stringify(configuration) === JSON.stringify(replacement)) return
        await refresh(current => ({ ...replacement, [POLICY_FILENAME]: next[POLICY_FILENAME] ?? current[POLICY_FILENAME]! }))
      },
      configurePolicy: async policy => {
        if (!isActive || this.lifecycle.signal.aborted) throw new Error('User Pod connection is closed')
        await refresh(current => ({ ...current, [POLICY_FILENAME]: JSON.stringify(parseEgressPolicy(policy)) }))
      },
      config,
      close: async () => {
        isActive = false
        clearTimeout(timer)
        await updates.catch(() => {})
      },
    }
  }

  /** Disconnect controller transports while retaining owned Pods and user volumes. */
  async close(): Promise<void> {
    this.lifecycle.abort()
    await Promise.allSettled([...this.ownerServices.values()].map(service => service.close()))
    if (!this.allocationRoot) {
      await Promise.allSettled([...this.allocations.values()].map(service => service.close()))
      this.allocations.clear()
    }
    await Promise.allSettled([...this.pendingResolutions.values(), ...this.pendingDiscoveries.values()])
    await Promise.allSettled([...this.connections.values()].map(async connection => (await connection).close()))
    this.connections.clear()
  }
}
