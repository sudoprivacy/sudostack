import assert from 'node:assert/strict'
import { randomUUID } from 'node:crypto'
import { test, type TestContext } from 'node:test'
import { NexusZoneApiClient } from '@nexus-ai-fs/vfs-client'
import { browserResourceName, checkPodStorage } from '../src/browserSidecar.js'
import { UserPodService, userPodName, UserRuntimeUpdateRequiredError, type UserPodOptions } from '../src/userPodService.js'
import { runtimeCredential } from './runtimeCredential.js'
import { userPodPlatform } from './userPodPlatform.js'

const image = (hex: string) => 'registry.example/runtime/ai-dev-browser-worker@sha256:' + hex.repeat(64)
const options: UserPodOptions = {
  nodeHost: 'compute.internal', image: 'cohost:verified', namespace: 'test-owners', storageClass: 'retained',
  issuer: { endpoint: 'https://test', tls: { ca: '/ca', cert: '/cert', key: '/key' } },
  revocationConfigMap: 'runtime-issuer-crl', browser: { image: image('a') },
}
function setup(t: TestContext) {
  const kube = userPodPlatform(true)
  t.mock.method(NexusZoneApiClient, 'withMtls', () => ({ mintUserRuntime: async (id: string) => runtimeCredential(id), close() {} }))
  function controller(config: UserPodOptions = options) {
    const service = new UserPodService(config, kube.resources, async () => {})
    t.after(() => service.close())
    return service
  }
  async function issue(owner: string, allocation = 'primary', token = randomUUID()) {
    const name = browserResourceName(userPodName(owner, allocation))
    await kube.resources.write({ kind: 'Secret', apiVersion: 'v1', metadata: { name, namespace: options.namespace, annotations: {
      'moss.sudo.dev/runtime-owner': owner, 'moss.sudo.dev/runtime-allocation': allocation,
    } }, stringData: { 'host-token': randomUUID(), 'ai-token': token } }, 'create')
    return kube.objects.get('secret:' + name)!
  }
  return { kube, controller, issue }
}

void test('allocation selects both claims and only its worker gets profiles and host authority', async t => {
  const { kube, controller, issue } = setup(t)
  const service = controller()
  const uids = new Set()
  for (const [owner, allocation] of [['alice', 'primary'], ['alice', 'office'], ['bob', 'primary']] as const) {
    const name = userPodName(owner, allocation)
    await issue(owner, allocation)
    const scoped = service.forAllocation(allocation)
    await scoped.resolve(owner)
    const pod = kube.objects.get('pod:' + name)!
    const storage = await scoped.inspectStorage(owner)
    assert.equal(storage.browserPvc?.name, browserResourceName(name))
    uids.add(storage.browserPvc?.uid)
    uids.add(storage.pvc?.uid)
    const [runtime, sidecar] = pod.spec!.containers as Array<{ name: string; args: string[]; image: string;
      volumeMounts: Array<{ name: string }>; env: Array<{ valueFrom?: { secretKeyRef: { name: string } } }> }>
    assert.equal(sidecar!.name, 'ai-dev-browser-worker')
    assert.equal(sidecar!.image, image('a'))
    assert.equal(runtime!.args.at(-1), '/runtime-revocation/revocation.pem')
    assert.equal(runtime!.args.at(-2), '--crl-file')
    assert.equal(sidecar!.env[0]!.valueFrom?.secretKeyRef.name, browserResourceName(name))
    assert(!JSON.stringify(runtime).includes('browser-profiles'))
    assert(!JSON.stringify(runtime).includes('host-token'))
    assert(!JSON.stringify(sidecar).includes('runtime-identity'))
    assert.equal(pod.spec!.automountServiceAccountToken, false)
    assert.equal(pod.spec!.runtimeClassName, 'gvisor')
    assert.deepEqual((kube.objects.get('service:' + name)!.spec!.ports as { name: string }[]).map(p => p.name), ['nexus'])
  }
  assert.equal(uids.size, 6)
})

void test('untrusted placement and malformed or misplaced grants fail before provisioning', async t => {
  const { kube, controller, issue } = setup(t)
  assert.throws(() => controller({ ...options, browser: { image: 'registry.example/ai-dev-browser-worker:latest' } }))
  assert.throws(() => controller({ ...options, browser: { image: image('b'), proxy: 'https://a:b@example.net' } }))
  assert.throws(() => controller({ ...options, revocationConfigMap: undefined }), /revocation/)
  const service = controller()
  await assert.rejects(service.resolve('alice'), /credentials/)
  const secret = await issue('alice')
  secret.data!['ai-token'] = secret.data!['host-token']!
  await assert.rejects(service.resolve('alice'), /credentials/)
  secret.metadata.annotations!['moss.sudo.dev/runtime-owner'] = 'bob'
  await assert.rejects(service.resolve('alice'), /another owner/)
  secret.metadata.annotations!['moss.sudo.dev/runtime-allocation'] = 'other'
  await assert.rejects(service.resolve('alice'), /another allocation/)
  assert.deepEqual(kube.writes.map(w => w.kind), ['secret'])
})

void test('discovery rejects relabeled, missing and multiply mounted browser volumes', async t => {
  const { kube, controller, issue } = setup(t)
  await issue('alice')
  const service = controller()
  await service.resolve('alice')
  const name = userPodName('alice')
  const spec = kube.objects.get('pod:' + name)!.spec!
  const volumes = spec.volumes as Array<{ name: string; persistentVolumeClaim?: { claimName: string } }>
  assert.throws(() => checkPodStorage(name, { ...spec, volumes: volumes.filter(v => v.name !== 'browser-profiles') }), /Missing browser/)
  for (const group of ['initContainers', 'ephemeralContainers', 'containers']) {
    const existing = (spec[group] as object[] | undefined) ?? []
    assert.throws(() => checkPodStorage(name, { ...spec, [group]: [...existing, {
      name: 'other', volumeMounts: [{ name: 'browser-profiles', mountPath: '/copy' }],
    }] }), /Unexpected browser/)
  }
  volumes.find(v => v.name === 'browser-profiles')!.persistentVolumeClaim!.claimName = 'bob'
  await assert.rejects(service.inspectStorage('alice'), /Browser volume/)
})

void test('discovery fences private display sockets, shared memory and process handles', async t => {
  const { kube, controller, issue } = setup(t)
  await issue('alice')
  const service = controller()
  await service.resolve('alice')
  const name = userPodName('alice')
  const spec = kube.objects.get('pod:' + name)!.spec!
  for (const flag of ['hostPID', 'hostIPC', 'shareProcessNamespace']) {
    assert.throws(() => checkPodStorage(name, { ...spec, [flag]: true }), /Unexpected browser/)
  }
  const debug = (targetContainerName: string) => ({ ...spec, ephemeralContainers: [{ name: 'debug', targetContainerName }] })
  assert.throws(() => checkPodStorage(name, debug('ai-dev-browser-worker')), /Unexpected browser/)
  assert.equal(checkPodStorage(name, debug('runtime')), true)
  for (const volume of ['browser-home', 'browser-tmp', 'browser-shm']) {
    const volumes = spec.volumes as Array<{ name: string }>
    const replaced = volumes.map(v => v.name === volume ? { name: volume, hostPath: { path: '/tmp' } } : v)
    assert.throws(() => checkPodStorage(name, { ...spec, volumes: replaced }), /Unexpected browser/)
    for (const group of ['initContainers', 'ephemeralContainers', 'containers']) {
      const existing = (spec[group] as object[] | undefined) ?? []
      const reader = { name: 'other', volumeMounts: [{ name: volume, mountPath: '/copy', readOnly: true }] }
      assert.throws(() => checkPodStorage(name, { ...spec, [group]: [...existing, reader] }), /Unexpected browser/)
    }
  }
  const sidecar = (spec.containers as Array<{ volumeMounts: Array<{ name: string; mountPath: string }> }>)[1]!
  sidecar.volumeMounts.find(v => v.name === 'browser-tmp')!.mountPath = '/other'
  await assert.rejects(service.inspectStorage('alice'), /Unexpected browser/)
})

void test('worker upgrades use normal drain, preserve both claims and restore the old sidecar on failure', async t => {
  const { kube, controller, issue } = setup(t)
  const name = userPodName('alice')
  await issue('alice')
  const old = controller()
  await old.resolve('alice')
  const before = await old.inspectStorage('alice')
  await old.close()
  const updated = controller({ ...options, browser: { image: image('b') } })
  await assert.rejects(updated.resolve('alice'), UserRuntimeUpdateRequiredError)
  const write = kube.resources.write
  t.mock.method(kube.resources, 'write', async (manifest: Record<string, unknown>, verb?: 'create' | 'apply') => {
    await write(manifest, verb)
    if (manifest.kind === 'Pod' && JSON.stringify(manifest).includes(image('b'))) kube.objects.get('pod:' + name)!.status = { phase: 'Failed' }
  })
  await assert.rejects(updated.upgrade('alice', async previous => { assert(previous) }), /exited before/)
  const after = await updated.inspectStorage('alice')
  assert.deepEqual(before.browserPvc, after.browserPvc)
  assert.deepEqual(before.pvc, after.pvc)
  assert.notEqual(before.pod!.uid, after.pod!.uid)
  assert(JSON.stringify(kube.objects.get('pod:' + name)).includes(image('a')))
  assert.equal(kube.writes.filter(w => w.kind === 'pvc').length, 2)
})

void test('loss before drain or replacement during drain never deletes the live Pod', async t => {
  const { kube, controller, issue } = setup(t)
  const runtime = controller()
  const name = userPodName('alice')
  await issue('alice')
  await runtime.resolve('alice')
  const pod = kube.objects.get('pod:' + name)
  const key = 'pvc:' + browserResourceName(name)
  const claim = kube.objects.get(key)!
  kube.objects.delete(key)
  await assert.rejects(runtime.upgrade('alice', async () => assert.fail('must not drain')), /lost/)
  kube.objects.set(key, claim)
  await assert.rejects(runtime.upgrade('alice', async () => { claim.metadata.uid = randomUUID() }), /identity changed/)
  assert.equal(kube.objects.get('pod:' + name), pod)
})

void test('a stopped allocation never replaces a missing retained browser volume', async t => {
  const { kube, controller, issue } = setup(t)
  const runtime = controller()
  const name = userPodName('alice')
  await issue('alice')
  await runtime.resolve('alice')
  await runtime.retire('alice')
  const key = 'pvc:' + browserResourceName(name)
  const claim = kube.objects.get(key)!
  kube.objects.delete(key)
  const resumed = controller()
  await assert.rejects(resumed.resolve('alice'), /lost its retained volume/)
  await assert.rejects(resumed.upgrade('alice', async () => assert.fail('must not drain')), /lost its retained volume/)
  assert(!kube.objects.has(key))
  assert(!kube.objects.has('pod:' + name))
  kube.objects.set(key, claim)
  await resumed.resolve('alice')
  assert.equal((await resumed.inspectStorage('alice')).browserPvc?.uid, claim.metadata.uid)
})
