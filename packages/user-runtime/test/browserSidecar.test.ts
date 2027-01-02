import assert from 'node:assert/strict'
import { randomUUID } from 'node:crypto'
import { test, type TestContext } from 'node:test'
import { NexusZoneApiClient } from '@nexus-ai-fs/vfs-client'
import { browserResourceName, browserSidecar, checkPodStorage } from '../src/browserSidecar.js'
import type { K8sResource } from '../src/k8sResources.js'
import { UserPodService, userPodName, UserRuntimeUpdateRequiredError, type UserPodOptions } from '../src/userPodService.js'
import { runtimeCredential, runtimeIssuer } from './runtimeCredential.js'
import { userPodPlatform } from './userPodPlatform.js'

const image = (hex: string) => 'registry.example/runtime/ai-dev-browser-worker@sha256:' + hex.repeat(64)
const options: UserPodOptions = {
  nodeHost: 'compute.internal', image: 'cohost:verified', namespace: 'test-owners', storageClass: 'retained',
  issuer: { endpoint: 'https://test', tls: { ca: '/ca', cert: '/cert', key: '/key' } },
  revocationConfigMap: 'runtime-issuer-crl', browser: { image: image('a') },
}
function setup(t: TestContext) {
  const kube = userPodPlatform(true)
  t.mock.method(NexusZoneApiClient, 'withMtls', () => runtimeIssuer())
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

void test('a private revocation endpoint is exclusive to cohost and changes require a drained upgrade', async t => {
  const { kube, controller, issue } = setup(t)
  const endpoint = '100.100.0.5:7801'
  const direct = { ...options, revocationConfigMap: undefined, revocationEndpoint: endpoint }
  await issue('alice')
  const service = controller(direct)
  await service.resolve('alice')
  const pod = kube.objects.get('pod:' + userPodName('alice'))!
  const [runtime, worker] = pod.spec!.containers as Array<{ args: string[] }>
  assert.deepEqual(runtime!.args.slice(-2), ['--crl-endpoint', endpoint])
  assert(!JSON.stringify(worker).includes(endpoint))
  assert(!JSON.stringify(pod.spec).includes('revocation'))
  const before = await service.inspectStorage('alice')
  await service.close()
  for (const replacement of [options, { ...direct, revocationEndpoint: '[fd00::1]:7801' }]) {
    const next = controller(replacement)
    await assert.rejects(next.resolve('alice'), UserRuntimeUpdateRequiredError)
    assert.deepEqual(await next.inspectStorage('alice'), before)
  }
})

void test('switching from a projected list to native refresh retains both volumes and removes the mount', async t => {
  const { kube, controller, issue } = setup(t)
  await issue('alice')
  const old = controller()
  await old.resolve('alice')
  const before = await old.inspectStorage('alice')
  await old.close()
  const endpoint = '10.42.0.5:8101'
  const next = controller({ ...options, revocationConfigMap: undefined, revocationEndpoint: endpoint })
  let drains = 0
  await next.upgrade('alice', async previous => {
    assert(previous)
    drains++
  })
  assert.equal(drains, 1)
  const after = await next.inspectStorage('alice')
  assert.deepEqual(after.browserPvc, before.browserPvc)
  assert.deepEqual(after.pvc, before.pvc)
  assert.notEqual(after.pod!.uid, before.pod!.uid)
  const spec = kube.objects.get('pod:' + userPodName('alice'))!.spec!
  assert(JSON.stringify(spec).includes(endpoint))
  assert(!JSON.stringify(spec).includes('revocation'))
})

void test('rejects ambiguous or unsafe revocation sources before provisioning', t => {
  const { kube, controller } = setup(t)
  assert.throws(() => controller({ ...options, revocationEndpoint: '10.0.0.1:7801' }), /revocation/)
  assert.throws(() => controller({ ...options, revocationConfigMap: 'issuer..crl' }), /revocation/)
  for (const revocationEndpoint of ['', 'issuer:7801', 'https://10.0.0.1:7801', '127.0.0.1:1', '169.254.169.254:80',
    '1.1.1.1:443', '100.128.0.1:1', '[::1]:7801', '[::ffff:a00:1]:7801', '[fc::1]:7801', '[fe80::1%en0]:1', '[fc00::1]:0', '10.1.2.3:65536',
    '[10.1.2.3]:80', '10.1.2.3:01', '10.1.2.3:1\n', '192.168.1.999:1', '172.32.0.1:1']) {
    assert.throws(() => controller({ ...options, revocationConfigMap: undefined, revocationEndpoint }), /revocation/)
  }
  assert.equal(kube.writes.length, 0)
})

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

void test('sidecar health uses the private listener without launching Python or consulting a proxy', () => {
  for (const controller of [false, true]) {
    const { container } = browserSidecar('alice', { image: image('a'), controller }, 'Never')
    for (const probe of [container.startupProbe, container.livenessProbe]) {
      const cmd = probe.exec.command
      assert.equal(cmd[0], 'curl')
      assert.equal(cmd[1], '-q')
      assert.equal(cmd.at(-1), 'http://127.0.0.1:8098/healthz')
      assert.equal(cmd[cmd.indexOf('--noproxy') + 1], '*')
      assert.equal(cmd[cmd.indexOf('--max-time') + 1], '2')
    }
    assert.equal(container.startupProbe.timeoutSeconds, 4)
    // Allow a delayed exec and the entire loopback request within one period.
    const live = container.livenessProbe
    assert.ok(live.timeoutSeconds >= 5 + Number(live.exec.command[live.exec.command.indexOf('--max-time') + 1]))
    assert.ok(live.timeoutSeconds < live.periodSeconds)
    assert.equal(live.periodSeconds, 15)
  }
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

void test('the retained Nexus volume is writable only at the cohost and setup roots', async t => {
  const { kube, controller, issue } = setup(t)
  await issue('alice')
  await controller().resolve('alice')
  const name = userPodName('alice')
  const spec = kube.objects.get('pod:' + name)!.spec!
  const expected = { name: 'data', mountPath: '/data' }
  const mounted = (mounts: object[], group = 'containers') => {
    const current = spec[group] as Array<{ name: string }>
    return { ...spec, [group]: [{ ...current[0], volumeMounts: mounts }, ...current.slice(1)] }
  }
  const unrelated = { name: 'home', mountPath: '/data-backup' }
  assert.equal(checkPodStorage(name, mounted([{ ...expected, readOnly: false }, unrelated])), 'local')
  for (const group of ['containers', 'initContainers']) {
    for (const mounts of [[], [{ ...expected, readOnly: true }], [{ ...expected, mountPath: '/other' }],
      [{ ...expected, subPath: 'other' }], [{ ...expected, subPathExpr: '$(OTHER)' }],
      [expected, { ...expected, mountPath: '/copy' }], [expected, { name: 'home', mountPath: '/data//nexus' }]]) {
      assert.throws(() => checkPodStorage(name, mounted(mounts, group)), /Nexus data mount/)
    }
  }
  for (const group of ['containers', 'initContainers', 'ephemeralContainers']) {
    const others = (spec[group] as object[] | undefined) ?? []
    const reader = { name: 'unrelated', volumeMounts: [{ ...expected, readOnly: true }] }
    assert.throws(() => checkPodStorage(name, { ...spec, [group]: [...others, reader] }), /Nexus data mount/)
  }
  const init = spec.initContainers as object[]
  assert.throws(() => checkPodStorage(name, { ...spec, initContainers: [{ ...init[0], restartPolicy: 'Always' }] }),
    /Nexus data mount/)
})

void test('mount drift blocks cached and cold connections and upgrade before drain', async t => {
  const { kube, controller, issue } = setup(t)
  await issue('alice')
  const service = controller()
  await service.resolve('alice')
  const pod = kube.objects.get('pod:' + userPodName('alice'))!
  const runtime = (pod.spec!.containers as Array<{ volumeMounts: object[] }>)[0]!
  runtime.volumeMounts.push({ name: 'home', mountPath: '/data/files' })
  const writes = kube.writes.length
  for (const client of [service, controller()]) {
    await assert.rejects(client.resolve('alice'), /Nexus data mount/)
    await assert.rejects(client.inspectStorage('alice'), /Nexus data mount/)
  }
  assert.equal(kube.writes.length, writes)
  await assert.rejects(service.upgrade('alice', async () => assert.fail('cannot drain this Pod')), /Nexus data mount/)
  assert.equal(kube.objects.get('pod:' + userPodName('alice')), pod)
})

void test('a mount lost before the authenticated readiness check returns cannot be published', async t => {
  const { kube, issue } = setup(t)
  await issue('alice')
  const service = new UserPodService(options, kube.resources, async () => {
    const pod = kube.objects.get('pod:' + userPodName('alice'))!
    const containers = pod.spec!.containers as Array<{ volumeMounts: object[] }>
    containers[0]!.volumeMounts = []
  })
  t.after(() => service.close())
  await assert.rejects(service.resolve('alice'), /Nexus data mount/)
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
  assert.equal(checkPodStorage(name, debug('runtime')), 'local')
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

function replaceWorker(pod: K8sResource, next: string) {
  const spec = structuredClone(pod.spec!)
  const containers = spec.containers as Array<{ name: string; image: string }>
  containers.find(c => c.name === 'ai-dev-browser-worker')!.image = next
  return { ...pod, spec }
}

void test('browser image drift under an unchanged Pod UID and spec annotation blocks cached and cold resolution', async t => {
  const { kube, controller, issue } = setup(t)
  await issue('alice')
  const service = controller()
  await service.resolve('alice')
  const name = 'pod:' + userPodName('alice')
  const original = kube.objects.get(name)!
  kube.objects.set(name, replaceWorker(original, image('b')))
  const writes = kube.writes.length
  assert.equal((await service.inspect('alice')).isDrifted, true)
  for (const client of [service, controller()]) {
    await assert.rejects(client.resolve('alice'), UserRuntimeUpdateRequiredError)
  }
  assert.equal(kube.writes.length, writes)
  assert.equal(kube.objects.get(name)!.metadata.uid, original.metadata.uid)
  await service.upgrade('alice', async previous => { assert(previous) })
  assert.equal((await service.inspect('alice')).isDrifted, false)
})

void test('an admitted worker inheriting the cohost identity never reaches authenticated readiness', async t => {
  const { kube, issue } = setup(t)
  await issue('alice')
  const write = kube.resources.write
  kube.resources.write = async (...args) => {
    const receipt = await write(...args)
    if (args[0].kind === 'Pod') {
      const stored = structuredClone(kube.objects.get('pod:' + userPodName('alice'))!)
      const worker = (stored.spec!.containers as { securityContext: Record<string, unknown> }[])[1]!
      delete worker.securityContext.runAsUser
      kube.objects.set('pod:' + userPodName('alice'), stored)
    }
    return receipt
  }
  let checks = 0
  const service = new UserPodService(options, kube.resources, async () => { checks++ })
  t.after(() => service.close())
  await assert.rejects(service.resolve('alice'), /browser process isolation/)
  assert.equal(checks, 0)
})

void test('both observed browser roles stay isolated across discovery, cache reuse and upgrade', async t => {
  const { kube, controller, issue } = setup(t)
  await issue('alice')
  const service = controller()
  await service.resolve('alice')
  const name = userPodName('alice')
  const pod = kube.objects.get('pod:' + name)!
  const spec = pod.spec!
  const [runtime, worker] = spec.containers as { securityContext: Record<string, unknown> }[]
  const setupContainer = (spec.initContainers as { securityContext: Record<string, unknown> }[])[0]!
  const base = spec.securityContext as { runAsUser: number; runAsGroup: number }
  const browser = worker!.securityContext
  const isolated = /browser process isolation/
  for (const [container, change] of [
    [runtime!, { runAsUser: browser.runAsUser }], [setupContainer, { runAsGroup: browser.runAsGroup }],
    [worker!, { runAsGroup: base.runAsGroup }], [worker!, { runAsNonRoot: false }],
    [worker!, { privileged: true }], [runtime!, { allowPrivilegeEscalation: true }],
    [runtime!, { capabilities: { drop: [] } }], [worker!, { readOnlyRootFilesystem: false }],
    [worker!, { seccompProfile: { type: 'Unconfined' } }],
    [worker!, { capabilities: { drop: ['ALL'], add: ['SETUID'] } }],
  ] as const) {
    const context = container.securityContext
    container.securityContext = { ...context, ...change }
    assert.throws(() => checkPodStorage(name, spec), isolated)
    container.securityContext = context
  }
  runtime!.securityContext = { ...runtime!.securityContext, runAsUser: base.runAsUser, privileged: false }
  assert.equal(checkPodStorage(name, spec), 'local')
  const identity = (uid: number, gid: number) => ({ linux: { uid, gid, supplementalGroups: [base.runAsGroup] } })
  const user = identity(Number(browser.runAsUser), Number(browser.runAsGroup))
  const entry = { name: 'ai-dev-browser-worker', imageID: 'runtime-id', user }
  pod.status!.containerStatuses = [entry]
  for (const [field, name] of [['containerStatuses', 'runtime'], ['initContainerStatuses', 'configuration']] as const) {
    assert.throws(() => checkPodStorage(pod.metadata.name, spec, { [field]: [{ name, user }] }), isolated)
  }
  assert.equal(await service.resolve('alice'), await service.find('alice'))
  entry.user = identity(base.runAsUser, base.runAsGroup)
  const writes = kube.writes.length
  for (const client of [service, controller()]) {
    await assert.rejects(client.find('alice'), isolated)
    await assert.rejects(client.resolve('alice'), isolated)
    await assert.rejects(client.inspectStorage('alice'), isolated)
  }
  await assert.rejects(service.upgrade('alice', async () => assert.fail('must not drain')), isolated)
  assert.equal(kube.writes.slice(writes).filter(w => w.kind === 'pod').length, 0)
})

void test('a worker image changed at admission cannot pass readiness', async t => {
  const { kube, controller, issue } = setup(t)
  await issue('alice')
  const name = 'pod:' + userPodName('alice')
  const write = kube.resources.write
  kube.resources.write = async (...args) => {
    const receipt = await write(...args)
    if (args[0].kind === 'Pod') kube.objects.set(name, replaceWorker(kube.objects.get(name)!, image('b')))
    return receipt
  }
  await assert.rejects(controller().resolve('alice'), UserRuntimeUpdateRequiredError)
})

for (const change of ['image', 'cohost', 'class', 'uid', 'deleting', 'unready', 'browser-user']) {
  void test(`readiness must not publish a changed Pod (${change})`, async t => {
    const { kube, issue } = setup(t)
    await issue('alice')
    const key = 'pod:' + userPodName('alice')
    let checks = 0
    const service = new UserPodService(options, kube.resources, async () => {
      checks++
      const current = structuredClone(kube.objects.get(key)!)
      if (change === 'uid') current.metadata.uid = randomUUID()
      if (change === 'deleting') current.metadata.deletionTimestamp = new Date().toISOString()
      if (change === 'unready') current.status!.conditions = []
      if (change === 'browser-user') current.status!.containerStatuses = [
        { name: 'ai-dev-browser-worker', imageID: 'worker-id', user: { linux: { uid: 1000, gid: 1000 } } },
      ]
      if (change === 'class') current.spec!.runtimeClassName = 'other'
      if (change === 'cohost') (current.spec!.containers as { image: string }[])[0]!.image = 'cohost:different'
      kube.objects.set(key, change === 'image' ? replaceWorker(current, image('b')) : current)
    })
    t.after(() => service.close())
    await assert.rejects(service.resolve('alice'), change === 'browser-user' ? /browser process isolation/ :
      /identity changed|explicit runtime upgrade|no longer ready/)
    assert.equal(checks, 1)
  })
}

for (const race of ['admission', 'readiness', 'collision', 'unconfirmed']) {
  void test(`rollback removes only the Pod identified by this create response (${race})`, async t => {
    const { kube, issue } = setup(t)
    const key = 'pod:' + userPodName('alice')
    await issue('alice')
    let drained = false
    let survivor: string | undefined
    function replacePod() {
      const current = structuredClone(kube.objects.get(key)!)
      survivor = randomUUID()
      current.metadata.uid = survivor
      kube.objects.set(key, current)
    }
    const service = new UserPodService(options, kube.resources, async () => {
      if (drained && race === 'readiness') {
        replacePod()
        throw new Error('candidate unavailable')
      }
    })
    t.after(() => service.close())
    await service.resolve('alice')
    const before = await service.inspectStorage('alice')
    const write = kube.resources.write
    kube.resources.write = async (...args) => {
      const receipt = await write(...args)
      if (args[0].kind !== 'Pod' || race === 'readiness') return receipt
      if (race === 'unconfirmed') {
        survivor = receipt?.uid
        return
      }
      replacePod()
      if (race === 'collision') throw new Error('AlreadyExists')
      return receipt
    }
    await assert.rejects(service.upgrade('alice', async () => { drained = true }), (error: unknown) => {
      assert(error instanceof AggregateError)
      assert.match(error.errors[1].message, /another identity/)
      return true
    })
    assert.ok(survivor)
    assert.equal(kube.objects.get(key)?.metadata.uid, survivor)
    assert.equal(kube.writes.filter(w => w.kind === 'pod').length, 2)
    const after = await service.inspectStorage('alice')
    assert.deepEqual(after.browserPvc, before.browserPvc)
    assert.deepEqual(after.pvc, before.pvc)
  })
}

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
    const receipt = await write(manifest, verb)
    if (manifest.kind === 'Pod' && JSON.stringify(manifest).includes(image('b'))) kube.objects.get('pod:' + name)!.status = { phase: 'Failed' }
    return receipt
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

void test('a stopped browser allocation cannot pair a retained profile with a new Nexus volume', async t => {
  const { kube, controller, issue } = setup(t)
  const name = userPodName('alice')
  await issue('alice')
  const runtime = controller()
  await runtime.resolve('alice')
  await runtime.retire('alice')
  const dataKey = 'pvc:' + name
  const browserKey = 'pvc:' + browserResourceName(name)
  const browser = kube.objects.get(browserKey)
  const data = kube.objects.get(dataKey)!
  kube.objects.delete(dataKey)
  const resumed = controller()
  await assert.rejects(resumed.resolve('alice'), /lost its retained volume/)
  await assert.rejects(resumed.upgrade('alice', async () => assert.fail('must not drain')), /lost its retained volume/)
  assert(!kube.objects.has(dataKey))
  assert(!kube.objects.has('pod:' + name))
  assert.equal(kube.objects.get(browserKey), browser)
  kube.objects.set(dataKey, data)
  await resumed.resolve('alice')
  assert.equal((await resumed.inspectStorage('alice')).pvc?.uid, data.metadata.uid)
})

for (const start of ['resolve', 'upgrade'] as const) {
  for (const withBrowser of [true, false]) {
    void test(`${start} refuses an orphaned browser volume even with browser enabled=${withBrowser}`, async t => {
      const { kube, controller, issue } = setup(t)
      const name = userPodName('alice')
      await issue('alice')
      const first = controller()
      await first.resolve('alice')
      await first.retire('alice')
      const browser = kube.objects.get('pvc:' + browserResourceName(name))!
      browser.status = { phase: 'Bound' }
      browser.spec!.volumeName = 'saved-chrome'
      const data = kube.objects.get('pvc:' + name)!
      for (const kind of ['secret', 'service', 'pvc']) kube.objects.delete(kind + ':' + name)
      const resumed = controller(withBrowser ? options : { ...options, browser: undefined })
      const before = kube.writes.length
      const invoke = () => start === 'resolve' ? resumed.resolve('alice')
        : resumed.upgrade('alice', async () => assert.fail('must not drain an orphan'))
      await assert.rejects(invoke, /Nexus allocation has lost its retained volume/)
      assert.equal(kube.objects.get('pvc:' + browserResourceName(name)), browser)
      assert(!kube.objects.has('pvc:' + name))
      assert(!kube.objects.has('pod:' + name))
      assert(kube.writes.slice(before).every(w => (w.manifest.metadata as { name: string }).name === name + '-upgrade'))
      kube.objects.set('pvc:' + name, data)
      await resumed.resolve('alice')
      assert.equal((await resumed.inspectStorage('alice')).pvc?.uid, data.metadata.uid)
    })
  }
}

void test('a retained browser claim restored during configuration cannot join a new runtime', async t => {
  const { kube, controller, issue } = setup(t)
  const name = userPodName('alice')
  await issue('alice')
  const seed = controller()
  await seed.resolve('alice')
  await seed.retire('alice')
  const key = 'pvc:' + browserResourceName(name)
  const browser = kube.objects.get(key)!
  browser.status = { phase: 'Bound' }
  kube.objects.delete(key)
  for (const kind of ['secret', 'service', 'pvc']) kube.objects.delete(kind + ':' + name)
  const next = controller({ ...options, configuration: async () => {
    kube.objects.set(key, browser)
    return {}
  } })
  await assert.rejects(next.resolve('alice'), /lost its retained volume/)
  assert(!kube.objects.has('pvc:' + name))
})

void test('first upgrade can start on the two claims it prepares', async t => {
  const { kube, controller, issue } = setup(t)
  await issue('alice')
  const service = controller()
  await service.upgrade('alice', async previous => assert.equal(previous, undefined))
  assert.equal(kube.writes.filter(w => w.kind === 'pvc').length, 2)
  assert((await service.inspectStorage('alice')).pod?.uid)
})

void test('a profile bound during the first upgrade stops provisioning before the Nexus claim', async t => {
  const { kube, controller, issue } = setup(t)
  const name = userPodName('alice')
  await issue('alice')
  const service = controller()
  await assert.rejects(service.upgrade('alice', async () => {
    const claim = kube.objects.get('pvc:' + browserResourceName(name))!
    claim.status = { phase: 'Bound' }
  }), /lost its retained volume/)
  assert(!kube.objects.has('pvc:' + name))
  assert(!kube.objects.has('pod:' + name))
})

void test('only a blank unbound profile can resume an interrupted first start', async t => {
  const { kube, controller, issue } = setup(t)
  const name = userPodName('alice')
  await issue('alice')
  const write = kube.resources.write
  kube.resources.write = async (manifest, verb) => {
    if (manifest.kind === 'PersistentVolumeClaim' && (manifest.metadata as { name: string }).name === name) {
      throw new Error('interrupted before Nexus claim creation')
    }
    return write(manifest, verb)
  }
  await assert.rejects(controller().resolve('alice'), /interrupted before Nexus/)
  kube.resources.write = write
  const browser = kube.objects.get('pvc:' + browserResourceName(name))!
  const spec = browser.spec!
  delete browser.status
  const next = controller()
  await assert.rejects(next.resolve('alice'), /lost its retained volume/)
  browser.status = { phase: 'Pending' }
  for (const source of [{ volumeName: 'retained' }, { selector: { matchLabels: { restored: 'true' } } },
    { dataSource: { name: 'snapshot' } }, { dataSourceRef: { name: 'clone' } }]) {
    browser.spec = { ...spec, ...source }
    await assert.rejects(next.resolve('alice'), /lost its retained volume/)
    assert(!kube.objects.has('pvc:' + name))
  }
  browser.spec = spec
  await next.resolve('alice')
  assert.equal((await next.inspectStorage('alice')).browserPvc?.uid, browser.metadata.uid)
  assert.equal(kube.writes.filter(w => w.kind === 'pvc').length, 2)
})

void test('a browser upgrade refuses to discard the live Pod if the Nexus PVC changes during drain', async t => {
  const { kube, controller, issue } = setup(t)
  const name = userPodName('alice')
  await issue('alice')
  const runtime = controller()
  await runtime.resolve('alice')
  const data = kube.objects.get('pvc:' + name)!
  const pod = kube.objects.get('pod:' + name)!
  await assert.rejects(runtime.upgrade('alice', async () => { data.metadata.uid = randomUUID() }), /identity changed/)
  assert.equal(kube.objects.get('pod:' + name), pod)
})

void test('a replaced claim blocks both candidate and rollback before either reattaches', async t => {
  const { kube, controller, issue } = setup(t)
  const name = userPodName('alice')
  await issue('alice')
  const service = controller()
  await service.resolve('alice')
  const remove = kube.resources.remove
  assert(remove)
  kube.resources.remove = async (kind, resource, uid) => {
    await remove(kind, resource, uid)
    if (kind === 'pods') kube.objects.get('pvc:' + name)!.metadata.uid = randomUUID()
  }
  await assert.rejects(service.upgrade('alice', async () => {}), (error: unknown) => {
    assert(error instanceof AggregateError)
    assert.equal(error.errors.length, 2)
    for (const failure of error.errors) assert.match(failure.message, /identity changed/)
    return true
  })
  assert(!kube.objects.has('pod:' + name))
  assert.equal(kube.writes.filter(w => w.kind === 'pod').length, 1)
})

void test('a claim changed during readiness prevents publication and destructive rollback', async t => {
  const { kube, issue } = setup(t)
  const name = userPodName('alice')
  await issue('alice')
  let candidate: string | undefined
  let drained = false
  const service = new UserPodService(options, kube.resources, async () => {
    if (drained) {
      candidate = kube.objects.get('pod:' + name)!.metadata.uid
      kube.objects.get('pvc:' + browserResourceName(name))!.metadata.uid = randomUUID()
    }
  })
  t.after(() => service.close())
  await service.resolve('alice')
  await assert.rejects(service.upgrade('alice', async () => { drained = true }), (error: unknown) => {
    assert(error instanceof AggregateError)
    assert.equal(error.errors.length, 2)
    for (const failure of error.errors) assert.match(failure.message, /identity changed/)
    return true
  })
  assert(candidate)
  assert.equal(kube.objects.get('pod:' + name)?.metadata.uid, candidate)
  assert.equal(kube.writes.filter(w => w.kind === 'pod').length, 2)
})

void test('a runtime without a browser also refuses unusable retained Nexus storage', async t => {
  const { kube, controller } = setup(t)
  const { browser: _browser, ...plain } = options
  const name = userPodName('alice')
  const service = controller(plain)
  await service.resolve('alice')
  await service.retire('alice')
  const key = 'pvc:' + name
  const good = kube.objects.get(key)!
  for (const bad of [
    { ...good, status: { phase: 'Lost' } },
    { ...good, metadata: { ...good.metadata, deletionTimestamp: new Date().toISOString() } },
    { ...good, spec: { ...good.spec, volumeMode: 'Block' } },
    { ...good, spec: { ...good.spec, storageClassName: 'other' } },
    { ...good, spec: { ...good.spec, accessModes: ['ReadWriteMany'] } },
  ]) {
    kube.objects.set(key, bad)
    await assert.rejects(service.resolve('alice'), /volume/)
    assert(!kube.objects.has('pod:' + name))
  }
  kube.objects.set(key, good)
  await service.resolve('alice')
  assert.equal((await service.inspectStorage('alice')).pvc?.uid, good.metadata.uid)
})

const routed = { ...options, browser: { ...options.browser!, controller: true } }

function controllerData(service: string, expired = false) {
  const { caPem, certPem, keyPem } = runtimeCredential('alice', expired, service + '.' + options.namespace + '.svc')
  return { 'server.pem': certPem.toString('base64'), 'server.key': keyPem.toString('base64'),
    'controller-ca.pem': caPem.toString('base64') }
}

void test('the private controller selects its owner while the cohost retains its single NodePort', async t => {
  const { kube, controller, issue } = setup(t)
  const name = userPodName('alice')
  const resource = browserResourceName(name)
  const secret = await issue('alice')
  Object.assign(secret.data!, controllerData(resource))
  await controller(routed).resolve('alice')
  const service = kube.objects.get('service:' + resource)!
  assert.deepEqual(service.spec, {
    type: 'ClusterIP', selector: { app: 'moss-user-runtime', runtime: name },
    ports: [{ name: 'controller', port: 8099, targetPort: 8099, protocol: 'TCP' }],
  })
  assert.equal((kube.objects.get('service:' + name)!.spec!.ports as unknown[]).length, 1)
  const spec = kube.objects.get('pod:' + name)!.spec!
  assert.equal(checkPodStorage(name, spec), 'controller')
  const containers = spec.containers as Array<{ name: string; env: Array<{ name: string }> }>
  const volumes = spec.volumes as Array<{ name: string }>
  const [runtime, sidecar] = containers
  const controllerEnv = 'AI_DEV_BROWSER_CONTROLLER_POD_IP'
  assert(!JSON.stringify(runtime).includes(resource))
  assert(!JSON.stringify(sidecar).includes('server.key'))
  assert.throws(() => checkPodStorage(name, { ...spec, hostNetwork: true }), /Unexpected browser/)
  assert.throws(() => checkPodStorage(name, { ...spec, volumes: volumes.filter(v => v.name !== 'browser-controller') }), /controller/)
  for (const fieldPath of ['status.hostIP', 'metadata.name']) {
    const env = sidecar!.env.map(e => e.name === controllerEnv ? { name: controllerEnv, valueFrom: { fieldRef: { fieldPath } } } : e)
    assert.throws(() => checkPodStorage(name, { ...spec, containers: [runtime, { ...sidecar, env }] }), /controller/)
  }
  for (const alias of [{ secret: { secretName: resource } }, { projected: { sources: [{ secret: { name: resource } }] } }]) {
    assert.throws(() => checkPodStorage(name, { ...spec, volumes: [...volumes, { name: 'alias', ...alias }] }), /credential/)
  }
  for (const extra of [{ volumeMounts: [{ name: 'browser-controller', mountPath: '/private' }] },
    { envFrom: [{ secretRef: { name: resource } }] },
    { env: [{ name: 'TLS', valueFrom: { secretKeyRef: { name: resource, key: 'server.key' } } }] }]) {
    assert.throws(() => checkPodStorage(name, { ...spec, ephemeralContainers: [{ name: 'reader', ...extra }] }), /Unexpected browser/)
  }
  const good = structuredClone(service.spec!)
  for (const bad of [{ type: 'NodePort' }, { externalIPs: ['192.0.2.1'] }, { selector: { runtime: 'bob' } },
    { ports: [{ name: 'controller', port: 8099, targetPort: 8098, protocol: 'TCP' }] }]) {
    service.spec = { ...good, ...bad }
    await assert.rejects(controller(routed).resolve('alice'), /controller Service/)
  }
  service.spec = good
  service.metadata.annotations!['moss.sudo.dev/runtime-owner'] = 'bob'
  await assert.rejects(controller(routed).resolve('alice'), /another owner/)
})

void test('admission binds both browser token roles exclusively to their allocation', async t => {
  const { kube, controller, issue } = setup(t)
  const name = userPodName('alice')
  const resource = browserResourceName(name)
  await issue('alice')
  const service = controller()
  await service.resolve('alice')
  const pod = kube.objects.get('pod:' + name)!
  const spec = pod.spec!
  const containers = spec.containers as Array<{ name: string; env: object[] }>
  const worker = containers.find(c => c.name === 'ai-dev-browser-worker')!
  const original = worker.env
  const host = 'AI_DEV_BROWSER_WORKER_HOST_TOKEN'
  const ai = 'AI_DEV_BROWSER_WORKER_AI_TOKEN'
  const ref = (name: string, key: string, source = resource, optional = false) =>
    ({ name, valueFrom: { secretKeyRef: { name: source, key, optional } } })
  const rest = original.filter(v => ![host, ai].includes((v as { name: string }).name))
  const hostRef = ref(host, 'host-token'), aiRef = ref(ai, 'ai-token')
  worker.env = [aiRef, ...rest, hostRef]
  assert.equal(checkPodStorage(name, spec), 'local')
  for (const invalid of [
    [ref(host, 'ai-token'), ref(ai, 'host-token')],
    [ref(host, 'host-token', browserResourceName(userPodName('alice', 'second'))), aiRef],
    [hostRef, ref(ai, 'ai-token', browserResourceName(userPodName('bob')))],
    [hostRef], [aiRef], [hostRef, aiRef, hostRef],
    [hostRef, ref(ai, 'ai-token', resource, true)],
    [hostRef, aiRef, ref('EXTRA', 'host-token')],
    [hostRef, aiRef, ref('EXTRA', 'runtime-key', name)],
    [{ name: host, value: 'synthetic' }, aiRef],
  ]) {
    worker.env = [...rest, ...invalid]
    assert.throws(() => checkPodStorage(name, spec), /browser credential/)
  }
  worker.env = original
  assert.throws(() => checkPodStorage(name, { ...spec, containers: containers.map(c => c !== worker ? c :
    { ...worker, envFrom: [{ secretRef: { name } }] }) }), /browser credential/)
})

void test('a worker using the wrong owner Secret cannot be adopted on a cached connection or upgrade', async t => {
  const { kube, controller, issue } = setup(t)
  const name = userPodName('alice')
  const secret = await issue('alice')
  Object.assign(secret.data!, controllerData(browserResourceName(name)))
  const service = controller(routed)
  await service.resolve('alice')
  const pod = kube.objects.get('pod:' + name)!
  const spec = pod.spec!
  const containers = spec.containers as Array<{ name: string; env: Array<{ name: string; valueFrom?: { secretKeyRef: { name: string } } }> }>
  const worker = containers.find(c => c.name === 'ai-dev-browser-worker')!
  const source = worker.env.find(e => e.name === 'AI_DEV_BROWSER_WORKER_HOST_TOKEN')!.valueFrom!.secretKeyRef
  source.name = browserResourceName(userPodName('bob'))
  await assert.rejects(service.find('alice'), /browser credential/)
  await assert.rejects(service.resolve('alice'), /browser credential/)
  await assert.rejects(controller(routed).find('alice'), /browser credential/)
  await assert.rejects(service.upgrade('alice', async () => assert.fail('must not drain')), /browser credential/)
  assert.equal(kube.objects.get('pod:' + name), pod)
  source.name = browserResourceName(name)
  assert(await service.find('alice'))
})

void test('an invalid controller identity never drains a working loopback release', async t => {
  const { kube, controller, issue } = setup(t)
  const name = userPodName('alice')
  const resource = browserResourceName(name)
  const secret = await issue('alice')
  await controller().resolve('alice')
  const original = kube.objects.get('pod:' + name)
  const next = controller(routed)
  const valid = controllerData(resource)
  for (const wrong of [{}, controllerData('other'), controllerData(resource, true),
    { ...valid, 'controller-ca.pem': valid['server.pem'] }, { ...valid, 'server.key': valid['server.pem'] }]) {
    Object.assign(secret.data!, wrong)
    await assert.rejects(next.upgrade('alice', async () => assert.fail('must not drain')), /controller identity/)
    assert.equal(kube.objects.get('pod:' + name), original)
    assert(!kube.objects.has('service:' + resource))
  }
  Object.assign(secret.data!, valid)
  const uid = kube.objects.get('pvc:' + resource)!.metadata.uid
  await next.upgrade('alice', async () => {})
  assert.equal(checkPodStorage(name, kube.objects.get('pod:' + name)!.spec!), 'controller')
  assert.equal(kube.objects.get('pvc:' + resource)!.metadata.uid, uid)
})

void test('controller replacement or Secret rotation during drain leaves the live Pod intact', async t => {
  const { kube, controller, issue } = setup(t)
  const name = userPodName('alice')
  const resource = browserResourceName(name)
  const secret = await issue('alice')
  Object.assign(secret.data!, controllerData(resource))
  const current = controller(routed)
  await current.resolve('alice')
  const original = kube.objects.get('pod:' + name)
  const service = kube.objects.get('service:' + resource)!
  await assert.rejects(current.upgrade('alice', async () => { service.metadata.uid = randomUUID() }), /Service identity/)
  assert.equal(kube.objects.get('pod:' + name), original)
  await assert.rejects(current.upgrade('alice', async () => { secret.metadata.resourceVersion = '2' }), /credentials changed/)
  assert.equal(kube.objects.get('pod:' + name), original)
})
