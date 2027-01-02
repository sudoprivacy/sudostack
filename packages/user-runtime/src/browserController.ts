import { createPrivateKey, X509Certificate } from 'node:crypto'
import { isDeepStrictEqual } from 'node:util'
import { z } from 'zod'
import type { K8sResource } from './k8sResources.js'

const port = 8099
const server = 'server.pem'
const key = 'server.key'
const ca = 'controller-ca.pem'
const files = [server, key, ca]
export const controllerMount = { name: 'browser-controller', mountPath: '/run/browser-controller', readOnly: true }
export const podAddress = 'AI_DEV_BROWSER_CONTROLLER_POD_IP'

export function controllerVolume(name: string) {
  return { name: controllerMount.name, secret: { secretName: name, defaultMode: 0o440,
    items: files.map(key => ({ key, path: key })) } }
}

/** Verify the exact internal DNS name before draining a previous release. Never log PEM or parser errors. */
export function checkControllerIdentity(name: string, namespace: string, data: K8sResource['data']) {
  const pem = (file: string) => Buffer.from(data?.[file] ?? '', 'base64')
  try {
    const leaf = new X509Certificate(pem(server))
    const issuer = new X509Certificate(pem(ca))
    const dns = name + '.' + namespace + '.svc'
    const now = Date.now()
    if (!leaf.ca && issuer.ca && leaf.checkHost(dns, { subject: 'never', wildcards: false }) === dns &&
        leaf.checkPrivateKey(createPrivateKey(pem(key))) &&
        [leaf, issuer].every(cert => Date.parse(cert.validFrom) <= now && now < Date.parse(cert.validTo))) return
  } catch { /* Report configuration failure without exposing Secret contents. */ }
  throw new Error('Invalid browser controller identity for allocation')
}

export function controllerService(metadata: K8sResource['metadata'], name: string) {
  return { apiVersion: 'v1', kind: 'Service', metadata: { ...metadata, name },
    spec: { type: 'ClusterIP', selector: metadata.labels,
      ports: [{ name: 'controller', port, targetPort: port, protocol: 'TCP' }] } }
}

const service = z.object({
  type: z.literal('ClusterIP'), selector: z.record(z.string(), z.string()),
  clusterIP: z.string().refine(value => value !== 'None' && value !== '').optional(),
  externalName: z.never().optional(), externalIPs: z.array(z.string()).max(0).optional(),
  loadBalancerIP: z.never().optional(), publishNotReadyAddresses: z.literal(false).optional(),
  ports: z.array(z.object({ name: z.string(), port: z.number(), targetPort: z.number(),
    protocol: z.string(), nodePort: z.never().optional() })),
})

export function checkControllerService(expected: ReturnType<typeof controllerService>, actual?: K8sResource) {
  const result = service.safeParse(actual?.spec)
  if (!result.success || !isDeepStrictEqual(result.data.selector, expected.spec.selector) ||
      !isDeepStrictEqual(result.data.ports, expected.spec.ports)) {
    throw new Error('Unexpected browser controller Service')
  }
}
