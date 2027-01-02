import { posix } from 'node:path'
import { z } from 'zod'

export const runtimeDataMount = { name: 'data', mountPath: '/data' } as const
export const setupContainerName = 'configuration'
export const storageReferences = {
  restartPolicy: z.string().optional(),
  volumeMounts: z.array(z.object({ name: z.string(), mountPath: z.string(), readOnly: z.boolean().optional(),
    subPath: z.string().optional(), subPathExpr: z.string().optional() })).optional(),
}

type Container = { name: string } & z.infer<z.ZodObject<typeof storageReferences>>

// A bound volume alone says nothing about which filesystem serves /data.
// Check the admitted Pod, including late debug containers, on every adoption.
export function checkRuntimeData(regular: Container[], init: Container[], ephemeral: Container[]): void {
  const { name, mountPath } = runtimeDataMount
  const runtime = regular.find(c => c.name === 'runtime')
  const setup = init.find(c => c.name === setupContainerName)
  const invalid = () => { throw new Error('Unexpected Nexus data mount') }
  if (!runtime || setup?.restartPolicy === 'Always') invalid()
  for (const group of [regular, init, ephemeral]) {
    for (const container of group) {
      const permitted = container === runtime || container === setup
      let mounted = false
      for (const mount of container.volumeMounts ?? []) {
        if (mount.name === name) {
          if (!permitted || mounted || mount.mountPath !== mountPath || mount.readOnly ||
              mount.subPath || mount.subPathExpr) invalid()
          mounted = true
        } else if (permitted) {
          const path = posix.resolve('/', mount.mountPath)
          if (path === '/' || path === mountPath || path.startsWith(mountPath + '/')) invalid()
        }
      }
      if (permitted && !mounted) invalid()
    }
  }
}
