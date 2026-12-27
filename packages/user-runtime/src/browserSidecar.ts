import { z } from 'zod'
import type { K8sResource } from './k8sResources.js'

const worker = 'ai-dev-browser-worker'
const profiles = 'browser-profiles'
const mount = '/var/lib/adb-profiles'

/** Placement is selected by the operator. The owner, paths and identity never come from a prompt. */
export const BrowserSidecarSchema = z.object({
  image: z.string().regex(/^[a-z0-9][a-z0-9.-]*(?::[0-9]+)?(?:\/[a-z0-9][a-z0-9._-]*)*\/ai-dev-browser-worker@sha256:[0-9a-f]{64}$/),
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
  const secret = (key: string) => ({ secretKeyRef: { name: resource, key } })
  const check = { exec: { command: ['python3', '-c',
    "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8098/healthz',timeout=2).close()"] },
    timeoutSeconds: 4, periodSeconds: 15 }
  return {
    container: {
      name: worker, image: options.image, imagePullPolicy,
      securityContext: {
        runAsNonRoot: true, runAsUser: 10001, runAsGroup: 10001, allowPrivilegeEscalation: false,
        readOnlyRootFilesystem: true, capabilities: { drop: ['ALL'] },
        seccompProfile: { type: 'Localhost', localhostProfile: 'mosswork/browser.json' },
      },
      env: [
        { name: 'AI_DEV_BROWSER_WORKER_HOST_TOKEN', valueFrom: secret('host-token') },
        { name: 'AI_DEV_BROWSER_WORKER_AI_TOKEN', valueFrom: secret('ai-token') },
        { name: 'AI_DEV_BROWSER_CHROME', value: '/usr/local/bin/browser-chrome' },
        { name: 'AI_DEV_BROWSER_LOCAL_ONLY', value: '1' },
        { name: 'AI_DEV_BROWSER_MAX_CONCURRENT_SESSIONS', value: '4' },
        { name: 'AI_DEV_BROWSER_MAX_SESSIONS_PER_USER', value: '4' },
        ...(options.proxy ? [{ name: 'AI_DEV_BROWSER_PROXY_SERVER', value: options.proxy }] : []),
      ],
      resources: { requests: { cpu: '25m', memory: '128Mi' }, limits: { cpu: '2', memory: '4Gi' } },
      volumeMounts: [
        { name: profiles, mountPath: mount },
        { name: 'browser-home', mountPath: '/home/browser' },
        { name: 'browser-tmp', mountPath: '/tmp' },
        { name: 'browser-shm', mountPath: '/dev/shm' },
      ],
      startupProbe: { ...check, periodSeconds: 2, failureThreshold: 20 },
      livenessProbe: check,
    },
    volumes: [
      { name: profiles, persistentVolumeClaim: { claimName: resource } },
      { name: 'browser-home', emptyDir: {} },
      { name: 'browser-tmp', emptyDir: {} },
      { name: 'browser-shm', emptyDir: { medium: 'Memory', sizeLimit: '2Gi' } },
    ],
  }
}

const attachments = z.array(z.object({
  name: z.string(),
  persistentVolumeClaim: z.object({ claimName: z.string(), readOnly: z.boolean().optional() }).optional(),
}))
const containers = z.array(z.object({
  name: z.string(),
  volumeMounts: z.array(z.object({ name: z.string(), mountPath: z.string(), readOnly: z.boolean().optional(),
    subPath: z.string().optional(), subPathExpr: z.string().optional() })).optional(),
}))

/** Discovery and rollback also see previous releases. Validate observed mounts, independently of desired options. */
export function checkPodStorage(name: string, spec: NonNullable<K8sResource['spec']>): boolean {
  const claims = attachments.parse(spec.volumes).filter(v => v.persistentVolumeClaim)
  const data = claims.find(v => v.name === 'data')?.persistentVolumeClaim
  const browser = claims.find(v => v.name === profiles)?.persistentVolumeClaim
  if (data?.claimName !== name || data.readOnly || claims.length !== (browser ? 2 : 1)) {
    throw new Error('User runtime data volume does not belong to this allocation')
  }
  const regular = containers.parse(spec.containers ?? [])
  const all = [...regular, ...containers.parse(spec.initContainers ?? []), ...containers.parse(spec.ephemeralContainers ?? [])]
  const readers = all.filter(c => c.volumeMounts?.some(m => m.name === profiles))
  const sidecar = regular.find(c => c.name === worker)
  if (!browser) {
    if (all.some(c => c.name === worker) || readers.length) throw new Error('Missing browser profile claim')
    return false
  }
  if (browser.claimName !== browserResourceName(name) || browser.readOnly) {
    throw new Error('Browser volume does not belong to this allocation')
  }
  const mounts = sidecar?.volumeMounts ?? []
  const attached = mounts.filter(m => m.name === profiles)
  const profile = attached[0]
  if (readers.length !== 1 || readers[0] !== sidecar || attached.length !== 1 || profile?.mountPath !== mount ||
      profile.readOnly || profile.subPath || profile.subPathExpr ||
      mounts.some(m => ![profiles, 'browser-tmp', 'browser-home', 'browser-shm'].includes(m.name))) {
    throw new Error('Unexpected browser storage or credential mount')
  }
  return true
}
