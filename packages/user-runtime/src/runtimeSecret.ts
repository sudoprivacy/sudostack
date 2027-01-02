import { X509Certificate } from 'node:crypto'
import { isDeepStrictEqual } from 'node:util'
import { createUserRuntimeCredentialBundle, userRuntimeServerName, type SessionCredential } from '@nexus-ai-fs/vfs-client'

/** Recover exactly the generation projected to this owner. The SDK validates
 * its signed identity, lifetime, key pair and capabilities before renewal. */
export function projectedRuntimeCredential(ownerId: string, data?: Record<string, string>): SessionCredential {
  try {
    const read = (name: string) => {
      const encoded = data?.[name]
      if (!encoded) throw new Error('Missing projected credential file')
      return Buffer.from(encoded, 'base64')
    }
    const manifest = JSON.parse(read('credential.json').toString('utf8'))
    const current = { subjectId: manifest.agent, certPem: read(manifest.cert),
      keyPem: read(manifest.key), caPem: read(manifest.ca) }
    const canonical = createUserRuntimeCredentialBundle(ownerId, current)
    const expected = JSON.parse(canonical.manifest.toString('utf8'))
    if (isDeepStrictEqual(manifest, expected)) return current
  } catch { /* Decoding and TLS errors can contain credential material. */ }
  throw new Error('Running user Pod needs a valid projected identity before renewal')
}

/** Retire only expired owner certificates issued by the current trusted CA. */
export function renewRuntimeSecretData(ownerId: string, previous: Record<string, string>, next: Record<string, string>, ca: Buffer): Record<string, string> {
  const data = { ...previous }
  const authority = new X509Certificate(ca)
  const configuration = Object.entries(previous).filter(([key]) =>
    key !== 'credential.json' && !/^[a-f0-9]{64}\.(?:ca|cert|key)\.pem$/.test(key))
    .map(([key, value]) => next[key] ?? Buffer.from(value, 'base64').toString('utf8'))
    .concat(Object.values(next)).join('\n')
  for (const [name, encoded] of Object.entries(previous)) {
    const match = /^([a-f0-9]{64})\.cert\.pem$/.exec(name)
    if (!match) continue
    const files = ['ca', 'cert', 'key'].map(suffix => `${match[1]}.${suffix}.pem`)
    if (files.some(file => configuration.includes(file) || Object.hasOwn(next, file))) continue
    try {
      const certificate = new X509Certificate(Buffer.from(encoded, 'base64'))
      if (Date.parse(certificate.validTo) >= Date.now() ||
        certificate.checkHost(userRuntimeServerName(ownerId)) !== userRuntimeServerName(ownerId) ||
        !certificate.verify(authority.publicKey)) continue
      for (const file of files) delete data[file]
    } catch { /* Unknown or malformed data belongs to its original writer. */ }
  }
  for (const [key, value] of Object.entries(next)) data[key] = Buffer.from(value).toString('base64')
  return data
}
