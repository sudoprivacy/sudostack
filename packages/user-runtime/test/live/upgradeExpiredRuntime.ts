/** Opt-in acceptance against an owned native cohost Pod and the real mTLS issuer. */
import assert from 'node:assert/strict'
import { randomUUID, X509Certificate } from 'node:crypto'
import { execFile } from 'node:child_process'
import { readFile, writeFile } from 'node:fs/promises'
import { setTimeout as delay } from 'node:timers/promises'
import { promisify } from 'node:util'
import { NexusVfsClient, NexusZoneApiClient, userRuntimeServerName } from '@nexus-ai-fs/vfs-client'
import { projectedRuntimeCredential } from '../../src/runtimeSecret.js'
import { browserResourceName } from '../../src/browserSidecar.js'
import { UserPodService, userPodName, type UserPodOptions, type UserRuntimeConnectionConfig } from '../../src/userPodService.js'
import { buildKubectlBaseArgs, readK8sResource, deleteK8sResource } from '../../src/k8sResources.js'

assert.equal(process.env.USER_RUNTIME_LIVE, '1', 'Set USER_RUNTIME_LIVE=1 for real cluster acceptance')
const settings = JSON.parse(await readFile(process.argv[2]!, 'utf8')) as {
  options: UserPodOptions
  output: string
  initialConfiguration?: Record<string, string>
  captureRuntimeLogs?: boolean
}
const owner = `pc3-runtime-credential-live-${randomUUID()}`
const options = settings.options
const base = buildKubectlBaseArgs(options.namespace, options.kubeconfig)
const name = userPodName(owner, options.allocationId)
const browser = browserResourceName(name)
const issuer = NexusZoneApiClient.withMtls(options.issuer.endpoint, options.issuer.tls)
const evidence: Record<string, unknown> = { owner, resourceName: name, startedAt: new Date().toISOString(), passed: false }
const publish = () => writeFile(settings.output, JSON.stringify(evidence, null, 2), { mode: 0o600 })
const execute = promisify(execFile)
const marker = randomUUID()
const checkBrowser = async (action: 'create' | 'read') => {
  if (!options.browser) return
  const volume = await readK8sResource(base, 'pvc', browser)
  assert.equal(volume?.metadata.annotations?.['moss.sudo.dev/runtime-owner'], owner)
  assert(volume?.metadata.uid)
  if (action === 'create') {
    assert.notEqual(volume.metadata.uid, evidence.originalVolumeUid)
    evidence.browserVolumeUid = volume.metadata.uid
  } else assert.equal(volume.metadata.uid, evidence.browserVolumeUid)
  // Touch only the fixture marker, never inspect Chrome state or other files.
  const script = `
from pathlib import Path
import sys
if any(Path(p).exists() for p in ("/data/nexus", "/runtime-identity", "/runtime-config")):
    sys.exit("runtime data visible to browser")
path = Path("/var/lib/adb-profiles") / (".storage-test-" + sys.argv[1])
if sys.argv[2] == "create":
    with path.open("x") as f:
        f.write(sys.argv[1])
if path.read_text() != sys.argv[1]:
    sys.exit("browser storage marker mismatch")
`
  await execute('kubectl', [...base, 'exec', name, '-c', 'ai-dev-browser-worker', '--',
    'python3', '-c', script, marker, action], { timeout: 20_000 })
}
let first: UserPodService | undefined
let upgraded: UserPodService | undefined
const runtimeClient = async (config: UserRuntimeConnectionConfig) => {
  const delegated = await issuer.mintSessionAgent(owner, { validitySecs: 300 })
  return NexusVfsClient.withMtls(config.runtimeEndpoint,
    { ca: delegated.caPem, cert: delegated.certPem, key: delegated.keyPem, serverName: userRuntimeServerName(owner) }, { connectTimeoutMs: 2000 })
}
const ready = async (config: UserRuntimeConnectionConfig, _owner: string, signal: AbortSignal) => {
  const client = await runtimeClient(config)
  const deadline = Date.now() + 90_000
  try {
    while (true) {
      signal.throwIfAborted()
      try { await client.stat('/', ''); return } catch (error) {
        if (Date.now() >= deadline) throw error
        await delay(1000, undefined, { signal })
      }
    }
  } finally { client.close() }
}
try {
  for (const kind of ['pod', 'secret', 'service', 'pvc']) {
    assert.equal(await readK8sResource(base, kind, name), undefined, 'The live fixture must own newly created resources')
  }
  if (options.browser) {
    for (const kind of ['secret', 'service', 'pvc']) {
      assert.equal(await readK8sResource(base, kind, browser), undefined, 'Browser fixture already exists')
    }
    // Let the site provision a distinct identity for this random owner.
    evidence.awaitingBrowserIdentity = true
    await publish()
    const deadline = Date.now() + 90_000
    while (!await readK8sResource(base, 'secret', browser)) {
      if (Date.now() >= deadline) throw new Error('Timed out waiting for site browser credentials')
      await delay(1000)
    }
    delete evidence.awaitingBrowserIdentity
    await publish()
  }
  first = new UserPodService(options, undefined, ready)
  const connection = await first.resolve(owner, settings.initialConfiguration)
  const initialPod = (await readK8sResource(base, 'pod', name))!
  const initialVolume = (await readK8sResource(base, 'pvc', name))!
  const initialSecret = (await readK8sResource(base, 'secret', name))!
  const initial = projectedRuntimeCredential(owner, initialSecret.data)
  const certificate = new X509Certificate(initial.certPem)
  const nonce = randomUUID()
  const client = await runtimeClient(connection)
  try {
    await client.write('/credential-live-nonce.txt', Buffer.from(nonce), '')
    assert.equal((await client.read('/credential-live-nonce.txt', '')).toString(), nonce)
  } finally { client.close() }
  evidence.oldCertificateExpiresAt = certificate.validTo
  evidence.originalPodUid = initialPod.metadata.uid
  evidence.originalVolumeUid = initialVolume.metadata.uid
  await checkBrowser('create')
  await publish()
  // A projected list may be newer than the initial leaf. Cross both freshness
  // windows before probing with a new caller on the original Pod.
  const connectedAt = Date.now()
  const reconnectAfter = Math.max(Date.parse(certificate.validTo), connectedAt + 300_000)
  await delay(Math.max(0, reconnectAfter + 3000 - Date.now()))
  const readNonce = async (config: UserRuntimeConnectionConfig) => {
    const reader = await runtimeClient(config)
    try { assert.equal((await reader.read('/credential-live-nonce.txt', '')).toString(), nonce) }
    finally { reader.close() }
  }
  await readNonce(connection)
  await checkBrowser('read')
  await first.close()
  const activeSecret = (await readK8sResource(base, 'secret', name))!
  const rotated = projectedRuntimeCredential(owner, activeSecret.data)
  assert.equal(rotated.subjectId, initial.subjectId)
  assert(!rotated.certPem.equals(initial.certPem))
  assert.equal((await readK8sResource(base, 'pod', name))!.metadata.uid, initialPod.metadata.uid)
  assert.equal((await readK8sResource(base, 'pvc', name))!.metadata.uid, initialVolume.metadata.uid)
  evidence.reconnectAfterMs = Date.now() - connectedAt
  if (options.revocationEndpoint || options.revocationConfigMap) {
    evidence.revocationSource = options.revocationEndpoint ? 'enrollment' : 'projection'
  }
  evidence.liveRotationPreservedPodAndSubject = true
  await publish()

  // With the fixture controller stopped, let the last selected leaf expire too.
  const expiresAt = Date.parse(new X509Certificate(rotated.certPem).validTo)
  await delay(Math.max(0, expiresAt + 3000 - Date.now()))
  const probe = await runtimeClient(connection)
  try { await assert.rejects(probe.stat('/', ''), /DEADLINE_EXCEEDED|UNAVAILABLE|expired/) }
  finally { probe.close() }
  evidence.expiredServerRejectedFreshClient = true
  // Fail one candidate after its native endpoint has actually authenticated.
  // Readiness is also called on the old Pod before drain and again on rollback.
  const rejected = new Error('Fixture rejected candidate readiness')
  let rejectCandidate = false
  upgraded = new UserPodService(options, undefined, async (config, subject, signal) => {
    await ready(config, subject, signal)
    if (!rejectCandidate) return
    rejectCandidate = false
    const candidate = await readK8sResource(base, 'pod', name)
    assert(candidate?.metadata.uid)
    evidence.rejectedPodUid = candidate.metadata.uid
    await readNonce(config)
    await checkBrowser('read')
    throw rejected
  })
  await assert.rejects(upgraded.resolve(owner), /valid projected identity/)
  await assert.rejects(upgraded.upgrade(owner, async () => assert.fail('unexpected drain')), /valid projected identity/)
  const unchanged = (await readK8sResource(base, 'secret', name))!
  assert.equal(unchanged.metadata.uid, activeSecret.metadata.uid)
  assert.equal(unchanged.metadata.resourceVersion, activeSecret.metadata.resourceVersion)
  assert.equal((await readK8sResource(base, 'pod', name))!.metadata.uid, initialPod.metadata.uid)
  evidence.expiredProjectionPreservedPodAndSecret = true
  await publish()

  // This unique fixture has no other clients or running work. Explicit retirement
  // is the only step here that permits a new Pod to get a new subject.
  assert.equal(await upgraded.retire(owner), true)
  await readNonce(await upgraded.resolve(owner))
  const recovered = (await readK8sResource(base, 'pod', name))!
  assert.notEqual(recovered.metadata.uid, initialPod.metadata.uid)
  assert.equal((await readK8sResource(base, 'pvc', name))!.metadata.uid, initialVolume.metadata.uid)
  const restored = projectedRuntimeCredential(owner, (await readK8sResource(base, 'secret', name))!.data)
  assert.notEqual(restored.subjectId, rotated.subjectId)
  evidence.explicitRecoveryRetainedBytes = true
  await checkBrowser('read')
  const drain = async (previous?: UserRuntimeConnectionConfig) => {
    assert(previous)
    await readNonce(previous)
    await checkBrowser('read')
  }
  const checkReplacement = async (config: UserRuntimeConnectionConfig) => {
    const pod = await readK8sResource(base, 'pod', name)
    assert(pod?.metadata.uid)
    assert.equal((await readK8sResource(base, 'pvc', name))!.metadata.uid, initialVolume.metadata.uid)
    await readNonce(config)
    await checkBrowser('read')
    return pod.metadata.uid
  }
  await assert.rejects(upgraded.upgrade(owner, async previous => {
    await drain(previous)
    assert.equal((await readK8sResource(base, 'pod', name))!.metadata.uid, recovered.metadata.uid)
    rejectCandidate = true
  }), error => error === rejected)
  assert(evidence.rejectedPodUid)
  // Discovery cannot silently create a new Pod when rollback did not restore one.
  const rolledBack = await upgraded.find(owner)
  assert(rolledBack)
  const restoredUid = await checkReplacement(rolledBack)
  assert.equal(new Set([recovered.metadata.uid, evidence.rejectedPodUid, restoredUid]).size, 3)
  evidence.rollbackPodUid = restoredUid
  let drained = false
  const replacement = await upgraded.upgrade(owner, async previous => {
    assert.equal((await readK8sResource(base, 'pod', name))!.metadata.uid, restoredUid)
    await drain(previous)
    drained = true
  })
  assert(drained)
  const replacementUid = await checkReplacement(replacement)
  assert.notEqual(replacementUid, restoredUid)
  evidence.upgradedPodUid = replacementUid
  if (options.browser) evidence.retainedBrowserVolumeAndBytes = true
  evidence.passed = true
  evidence.retainedVolumeAndBytes = true
  evidence.completedAt = new Date().toISOString()
} catch (error) {
  evidence.error = error instanceof Error ? error.message : String(error)
  throw error
} finally {
  await first?.close()
  await upgraded?.close()
  issuer.close()
  // Preserve the selected server certificate dates and native reload errors
  // before deleting the fixture. Never record Secret data or private keys.
  try {
    const secret = await readK8sResource(base, 'secret', name)
    if (secret?.data?.['credential.json']) {
      const selection = JSON.parse(Buffer.from(secret.data['credential.json'], 'base64').toString()) as { cert: string }
      const certificate = new X509Certificate(Buffer.from(secret.data[selection.cert]!, 'base64'))
      evidence.finalSelectedCertificate = { validFrom: certificate.validFrom, validTo: certificate.validTo,
        fingerprint: certificate.fingerprint256 }
    }
    if (settings.captureRuntimeLogs) {
      const { stdout } = await execute('kubectl', [...base, 'logs', name, '-c', 'runtime', '--tail=30'],
        { timeout: 20_000, maxBuffer: 32_768 })
      evidence.nativeRuntimeLogs = stdout
    }
  } catch (error) { evidence.diagnosticsError = error instanceof Error ? error.message : String(error) }
  // Remove only the fixture Pod and identity. Retain its small volume and
  // placement metadata until the operator reviews the recorded evidence.
  const cleanup: string[] = []
  for (const [kind, plural] of [['pod', 'pods'], ['secret', 'secrets']] as const) {
    const resource = await readK8sResource(base, kind, name)
    if (resource) {
      assert.equal(resource.metadata.annotations?.['moss.sudo.dev/runtime-owner'], owner)
      assert(resource.metadata.uid)
      await deleteK8sResource(base, options.namespace, plural, name, resource.metadata.uid)
      cleanup.push(kind)
    }
  }
  evidence.cleanup = cleanup
  await publish()
}
console.log(JSON.stringify(evidence))
