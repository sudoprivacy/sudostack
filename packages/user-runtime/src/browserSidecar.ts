import { isDeepStrictEqual } from 'node:util'
import { checkRuntimeData, runtimeDataMount, storageReferences } from './runtimeData.js'
import { controllerMount, controllerVolume, podAddress } from './browserController.js'
import { z } from 'zod'
import type { K8sResource } from './k8sResources.js'
import { browserWorkerName, browserUser, browserSeccomp, checkBrowserProcesses } from './runtimeIsolation.js'

const workerTokens = new Map([
  ['AI_DEV_BROWSER_WORKER_HOST_TOKEN', 'host-token'],
  ['AI_DEV_BROWSER_WORKER_AI_TOKEN', 'ai-token'],
])

export function checkBrowserTokens(data: K8sResource['data']): void {
  const values = new Set<string>()
  for (const key of workerTokens.values()) {
    const value = Buffer.from(data?.[key] ?? '', 'base64').toString().trim()
    if (value.length < 32 || values.has(value)) throw new Error('Browser requires distinct owner credentials')
    values.add(value)
  }
}

const profiles = 'browser-profiles'
const privateMounts = new Map([
  [profiles, '/var/lib/adb-profiles'],
  ['browser-home', '/home/browser'],
  ['browser-tmp', '/tmp'],
  ['browser-shm', '/dev/shm'],
])

/** Placement is selected by the operator. The owner, paths and identity never come from a prompt. */
export const BrowserSidecarSchema = z.object({
  image: z.string().regex(/^[a-z0-9][a-z0-9.-]*(?::[0-9]+)?(?:\/[a-z0-9][a-z0-9._-]*)*\/ai-dev-browser-worker@sha256:[0-9a-f]{64}$/),
  controller: z.boolean().optional(),
  proxy: z.string().refine(value => {
    try {
      const url = new URL(value)
      return ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password &&
        url.pathname === '/' && !url.search && !url.hash && url.origin === value
    } catch { return false }
  }).optional(),
}).strict()
export type BrowserSidecar = z.infer<typeof BrowserSidecarSchema>

export function browserResourceName(name: string) { return name + '-browser' }

/** No NodePort, no host filesystem, and no runtime identity or model credentials in the worker. */
export function browserSidecar(name: string, options: BrowserSidecar, imagePullPolicy: string) {
  const resource = browserResourceName(name)
  // The health listener is Pod-local. Keep probes independent of browser
  // egress settings and avoid starting a Python interpreter on every check.
  const check = {
    exec: { command: ['curl', '-q', '--noproxy', '*', '-fsS', '--max-time', '2',
      '-o', '/dev/null', 'http://127.0.0.1:8098/healthz'] },
    timeoutSeconds: 4,
  }
  return {
    container: {
      name: browserWorkerName, image: options.image, imagePullPolicy,
      securityContext: {
        runAsNonRoot: true, runAsUser: browserUser, runAsGroup: browserUser, allowPrivilegeEscalation: false,
        readOnlyRootFilesystem: true, capabilities: { drop: ['ALL'] },
        seccompProfile: { type: 'Localhost', localhostProfile: browserSeccomp },
      },
      env: [
        ...Array.from(workerTokens, ([name, key]) => ({ name, valueFrom: { secretKeyRef: { name: resource, key } } })),
        { name: 'AI_DEV_BROWSER_CHROME', value: '/usr/local/bin/browser-chrome' },
        options.controller ? { name: podAddress, valueFrom: { fieldRef: { fieldPath: 'status.podIP' } } }
          : { name: 'AI_DEV_BROWSER_LOCAL_ONLY', value: '1' },
        { name: 'AI_DEV_BROWSER_MAX_CONCURRENT_SESSIONS', value: '4' },
        { name: 'AI_DEV_BROWSER_MAX_SESSIONS_PER_USER', value: '4' },
        ...(options.proxy ? [{ name: 'AI_DEV_BROWSER_PROXY_SERVER', value: options.proxy }] : []),
      ],
      resources: { requests: { cpu: '25m', memory: '128Mi' }, limits: { cpu: '2', memory: '4Gi' } },
      volumeMounts: [...Array.from(privateMounts, ([name, mountPath]) => ({ name, mountPath })),
        ...(options.controller ? [controllerMount] : [])],
      startupProbe: { ...check, periodSeconds: 2, failureThreshold: 20 },
      // runsc may spend several seconds scheduling ExecSync during a cold
      // Chrome launch. Keep curl bounded even when the runtime is busy.
      livenessProbe: { ...check, timeoutSeconds: 10, periodSeconds: 15 },
    },
    volumes: [
      ...(options.controller ? [controllerVolume(resource)] : []),
      { name: profiles, persistentVolumeClaim: { claimName: resource } },
      { name: 'browser-home', emptyDir: {} },
      { name: 'browser-tmp', emptyDir: {} },
      { name: 'browser-shm', emptyDir: { medium: 'Memory', sizeLimit: '2Gi' } },
    ],
  }
}

const attachments = z.array(z.object({
  name: z.string(),
  emptyDir: z.object({}).optional(),
  secret: z.object({ secretName: z.string() }).passthrough().optional(),
  projected: z.object({ sources: z.array(z.object({ secret: z.object({ name: z.string() }).optional() })) }).optional(),
  persistentVolumeClaim: z.object({ claimName: z.string(), readOnly: z.boolean().optional() }).optional(),
}))
const containers = z.array(z.object({
  name: z.string(), targetContainerName: z.string().optional(),
  securityContext: z.unknown().optional(),
  env: z.array(z.object({ name: z.string(), value: z.string().optional(), valueFrom: z.object({
    secretKeyRef: z.object({ name: z.string(), key: z.string(), optional: z.boolean().optional() }).optional(),
    fieldRef: z.object({ fieldPath: z.string() }).optional(),
  }).optional() })).optional(),
  envFrom: z.array(z.object({ secretRef: z.object({ name: z.string() }).optional() })).optional(),
  ...storageReferences,
}))

// The admitted Pod can differ from the submitted manifest. Inspect references
// only. Checking a Secret's contents does not prove which worker consumes it.
function checkWorkerTokens(resource: string, worker: z.infer<typeof containers>[number]): void {
  const missing = new Map(workerTokens)
  for (const env of worker.env ?? []) {
    const ref = env.valueFrom?.secretKeyRef
    if (!ref && !workerTokens.has(env.name)) continue
    if (!ref || env.value || ref.optional || ref.name !== resource || ref.key !== missing.get(env.name)) {
      throw new Error('Unexpected browser credential binding')
    }
    missing.delete(env.name)
  }
  if (missing.size || worker.envFrom?.some(src => src.secretRef)) throw new Error('Unexpected browser credential binding')
}

/** Discovery and rollback also see previous releases. Validate observed mounts, independently of desired options. */
export function checkPodStorage(name: string, spec: NonNullable<K8sResource['spec']>,
  status?: K8sResource['status']): false | 'local' | 'controller' {
  const volumes = attachments.parse(spec.volumes)
  const claims = volumes.filter(v => v.persistentVolumeClaim)
  const data = claims.find(v => v.name === runtimeDataMount.name)?.persistentVolumeClaim
  const browser = claims.find(v => v.name === profiles)?.persistentVolumeClaim
  if (data?.claimName !== name || data.readOnly || claims.length !== (browser ? 2 : 1)) {
    throw new Error('User runtime data volume does not belong to this allocation')
  }
  const regular = containers.parse(spec.containers ?? [])
  const init = containers.parse(spec.initContainers ?? [])
  const ephemeral = containers.parse(spec.ephemeralContainers ?? [])
  checkRuntimeData(regular, init, ephemeral)
  const all = [...regular, ...init, ...ephemeral]
  const sidecar = regular.find(c => c.name === browserWorkerName)
  const resource = browserResourceName(name)
  const tls = volumes.filter(v => v.name === controllerMount.name)
  const secretShared = volumes.some(v => (v.name !== controllerMount.name && v.secret?.secretName === resource) ||
      v.projected?.sources.some(s => s.secret?.name === resource)) ||
    all.some(c => c !== sidecar && (c.envFrom?.some(src => src.secretRef?.name === resource) ||
      c.env?.some(e => e.valueFrom?.secretKeyRef?.name === resource)))
  if (secretShared) throw new Error('Unexpected browser credential sharing')
  if (!browser) {
    if (tls.length || all.some(c => c.name === browserWorkerName || c.volumeMounts?.some(m => m.name === profiles))) throw new Error('Missing browser profile claim')
    return false
  }
  if (browser.claimName !== browserResourceName(name) || browser.readOnly) {
    throw new Error('Browser volume does not belong to this allocation')
  }
  // Chrome uses inherited pipes and Xvfb a filesystem socket. A second
  // mount or a shared process namespace defeats that isolation even when
  // the profile claim itself belongs to the right Agent environment.
  if (!sidecar) throw new Error('Unexpected browser storage or namespace sharing')
  checkBrowserProcesses(spec.securityContext, all, status)
  checkWorkerTokens(resource, sidecar)
  const env = sidecar.env ?? []
  const ips = env.filter(e => e.name === podAddress)
  const loopback = env.filter(e => e.name === 'AI_DEV_BROWSER_LOCAL_ONLY')
  const controller = ips.length > 0
  const tlsMounts = sidecar.volumeMounts?.filter(m => m.name === controllerMount.name) ?? []
  if (controller ? (ips.length !== 1 || ips[0]?.value || ips[0]?.valueFrom?.fieldRef?.fieldPath !== 'status.podIP' ||
      loopback.length || !isDeepStrictEqual(tlsMounts, [controllerMount]) ||
      !isDeepStrictEqual(tls, [controllerVolume(resource)]))
    : (tls.length || tlsMounts.length || loopback.length !== 1 || loopback[0]?.value !== '1')) {
    throw new Error('Unexpected browser controller configuration')
  }
  const mounts = sidecar.volumeMounts?.filter(m => m.name !== controllerMount.name) ?? []
  const shared = all.some(c => c.targetContainerName === browserWorkerName ||
    (c !== sidecar && c.volumeMounts?.some(m => privateMounts.has(m.name) || m.name === controllerMount.name)))
  if (shared || spec.hostNetwork || spec.hostPID || spec.hostIPC || spec.shareProcessNamespace ||
      mounts.length !== privateMounts.size || new Set(mounts.map(m => m.name)).size !== privateMounts.size ||
      mounts.some(m => privateMounts.get(m.name) !== m.mountPath || m.readOnly || m.subPath || m.subPathExpr ||
        (m.name !== profiles && !volumes.some(v => v.name === m.name && v.emptyDir)))) {
    throw new Error('Unexpected browser storage or namespace sharing')
  }
  return controller ? 'controller' : 'local'
}
