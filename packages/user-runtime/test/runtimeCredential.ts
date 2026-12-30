import { generateKeyPairSync, randomUUID, X509Certificate } from 'node:crypto'
import forge from 'node-forge'
import { userRuntimeServerName, type SessionCredential } from '@nexus-ai-fs/vfs-client'

function keys() {
  const pair = generateKeyPairSync('rsa', { modulusLength: 2048 })
  return {
    publicKey: forge.pki.publicKeyFromPem(pair.publicKey.export({ type: 'spki', format: 'pem' }).toString()),
    privateKey: forge.pki.privateKeyFromPem(pair.privateKey.export({ type: 'pkcs1', format: 'pem' }).toString()),
  }
}

const authorityKeys = keys()
const leafKeys = keys()
const authority = forge.pki.createCertificate()
authority.publicKey = authorityKeys.publicKey
authority.serialNumber = '01'
authority.validity.notBefore = new Date(Date.now() - 1000)
authority.validity.notAfter = new Date(Date.now() + 3600_000)
authority.setSubject([{ name: 'commonName', value: 'runtime-test-ca' }])
authority.setIssuer(authority.subject.attributes)
authority.setExtensions([{ name: 'basicConstraints', cA: true }, { name: 'keyUsage', keyCertSign: true }])
authority.sign(authorityKeys.privateKey, forge.md.sha256.create())

/** Real signed owner capabilities keep the SDK's production validation active in lifecycle tests. */
export function runtimeCredential(ownerId: string, isExpired = false, dnsName = userRuntimeServerName(ownerId),
  subjectId: string = `session-${randomUUID()}`): SessionCredential {
  const certificate = forge.pki.createCertificate()
  certificate.publicKey = leafKeys.publicKey
  // A positive nonzero first byte keeps the DER INTEGER minimal for every UUID.
  certificate.serialNumber = '01' + randomUUID().replaceAll('-', '')
  certificate.validity.notBefore = new Date(Date.now() - (isExpired ? 600_000 : 1000))
  certificate.validity.notAfter = new Date(Date.now() + (isExpired ? -300_000 : 299_000))
  certificate.setSubject([{ name: 'commonName', value: subjectId }])
  certificate.setIssuer(authority.subject.attributes)
  certificate.setExtensions([
    { name: 'basicConstraints', cA: false },
    { name: 'keyUsage', digitalSignature: true, keyEncipherment: true },
    { name: 'extKeyUsage', clientAuth: true, serverAuth: true },
    { name: 'subjectAltName', altNames: [
      { type: 2, value: dnsName },
      { type: 6, value: `nexus://agent/${subjectId}` },
      { type: 6, value: `nexus://owner/${ownerId}` },
    ] },
  ])
  certificate.sign(authorityKeys.privateKey, forge.md.sha256.create())
  return { subjectId, caPem: Buffer.from(forge.pki.certificateToPem(authority)),
    certPem: Buffer.from(forge.pki.certificateToPem(certificate)),
    keyPem: Buffer.from(forge.pki.privateKeyToPem(leafKeys.privateKey)) }
}

/** The real issuer assigns a new subject only on mint. */
export function runtimeIssuer(onIssue?: (owner: string) => void | Promise<void>) {
  return {
    async mintUserRuntime(owner: string) {
      await onIssue?.(owner)
      return runtimeCredential(owner)
    },
    async renewSessionAgent(previous: SessionCredential) {
      const owner = new X509Certificate(previous.certPem).subjectAltName?.split('URI:nexus://owner/')[1]
      if (!owner) throw new Error('Missing fixture owner')
      await onIssue?.(owner)
      return runtimeCredential(owner, false, undefined, previous.subjectId)
    },
    close() {},
  }
}
