import { z } from 'zod'
import type { K8sResource } from './k8sResources.js'
import { setupContainerName } from './runtimeData.js'

export const browserWorkerName = 'ai-dev-browser-worker'
export const browserSeccomp = 'mosswork/browser.json'
export const runtimeUser = 1000
export const browserUser = 10001

const roles = new Map([
  ['runtime', runtimeUser], [setupContainerName, runtimeUser], [browserWorkerName, browserUser],
])
const identity = z.object({
  runAsUser: z.number().optional(), runAsGroup: z.number().optional(), runAsNonRoot: z.boolean().optional(),
})
const processContext = identity.extend({
  privileged: z.literal(false).optional(), allowPrivilegeEscalation: z.literal(false),
  capabilities: z.object({
    add: z.array(z.string()).length(0).optional(), drop: z.array(z.string()).refine(drop => drop.includes('ALL')),
  }),
  readOnlyRootFilesystem: z.boolean().optional(),
  seccompProfile: z.object({ type: z.string(), localhostProfile: z.string().optional() }).optional(),
})
const reportedUsers = z.array(z.object({
  name: z.string(),
  user: z.object({ linux: z.object({ uid: z.number(), gid: z.number() }).optional() }).optional(),
}))

/** Kubernetes applies container overrides per field. fsGroup grants volume access and
 * can also appear in both processes' supplementary groups. It is not the primary GID. */
export function checkBrowserProcesses(podContext: unknown, containers: { name: string; securityContext?: unknown }[],
  status: K8sResource['status']): void {
  const invalid = () => { throw new Error('Unexpected browser process isolation') }
  const pod = identity.safeParse(podContext ?? {})
  if (!pod.success) return invalid()
  for (const container of containers) {
    const id = roles.get(container.name)
    if (id === undefined) continue
    const process = processContext.safeParse(container.securityContext)
    if (!process.success) return invalid()
    const ctx = process.data
    if ((ctx.runAsUser ?? pod.data.runAsUser) !== id || (ctx.runAsGroup ?? pod.data.runAsGroup) !== id ||
        !(ctx.runAsNonRoot ?? pod.data.runAsNonRoot)) invalid()
    if (container.name === browserWorkerName && (!ctx.readOnlyRootFilesystem ||
        ctx.seccompProfile?.type !== 'Localhost' || ctx.seccompProfile.localhostProfile !== browserSeccomp)) invalid()
  }
  // Newer kubelets can report the initial process identity. When present it
  // must agree with the admitted spec, including after a container restart.
  for (const group of [status?.containerStatuses, status?.initContainerStatuses]) {
    if (group === undefined) continue
    const reported = reportedUsers.safeParse(group)
    if (!reported.success) return invalid()
    for (const { name, user } of reported.data) {
      const id = roles.get(name)
      if (id !== undefined && user?.linux && (user.linux.uid !== id || user.linux.gid !== id)) invalid()
    }
  }
}
