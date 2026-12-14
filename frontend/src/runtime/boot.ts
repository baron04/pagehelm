/**
 * The one owner of the assistant's life on a page, from the first attempt to the last.
 *
 * A Runtime lives for one session. Sessions end for reasons the page can simply undo -- they
 * expire, the agent restarts, a quiet tab is reaped, the page comes back from the back-forward
 * cache -- and for one it must not: the assistant was taken over by another page, and
 * reconnecting here would have the two pages taking it from each other in turn. Deciding
 * which is which, starting the next session, renewing the identity behind the current one,
 * and saying so whenever there is no assistant to show: that is this file, and only it.
 *
 * Two invariants hold throughout. Nothing here reaches the host page's error handlers (I1):
 * every callback goes through `contain.ts`. And the assistant is never silently absent (I2):
 * the panel (`shell.ts`) is up from the moment this script runs, before and between sessions,
 * and says what is happening when one is being made or could not be.
 */
import {DEFAULT_CONFIGURATION} from '../contract/panel'
import {detach, later, listen, report, type Cancel} from './contain'
import {engagementRecord} from './engagement'
import {examplesFromPage, watchForExamples} from './examples'
import {startEmbeddedRuntime} from './runtime'
import {tabId, whenTabIdRotated} from './tabid'
import {IdleHandshakeClosed, TransportError} from './transport'
import {createShell} from './shell'
import {START_TEXT, panelStartStatus, type StartStatus} from './startStatus'
import {forgetStored} from './storage'
import type {RuntimeConfig} from './types'

/** A capped ladder: connection faults retry for the life of the page without request storms. */
export const RETRY_MS: readonly number[] = [1000, 3000, 8000]
/**
 * How long a session with nothing to do is kept before it is let go. The next thing the
 * person sends makes a new one; the conversation is the server's and comes back with it.
 */
const KEEP_ALIVE_MS = 5 * 60_000
/** How soon to ask again when a renewal could not happen yet. */
export const RENEW_RETRY_MS = 5000
/**
 * A session that ends sooner than this after it started did not really start. Reconnecting
 * at once would turn a session that is refused every time into a request storm against the
 * server, so it climbs the same capped retry ladder as a failed start.
 */
export const STABLE_MS = 10_000

/**
 * Keys a duplicated tab clones that it must not keep. `woa.runtime.instance.v1` was an
 * older page identity; it is dropped so no code path can still read it.
 */
const INSTANCE_KEY = 'woa.runtime.instance.v1'
/**
 * Which conversation this tab is on, as a counter on the page's own identity
 * (`tabid.ts`): the bootstrap instance it sends is `tabId.epoch`. A same-tab reload keeps
 * both and rejoins its conversation; a "new conversation" click bumps the epoch so the
 * page's next session is a new one while the old keeps its history on the server.
 */
const EPOCH_KEY = 'woa.assistant.epoch.v1'

/** What a bootstrap endpoint answers: a Runtime configuration, and when to renew it. */
export interface Bootstrap {
  config: RuntimeConfig
  renew_at?: number
}

/** A start that did not produce an assistant. `status` is the server's, when it answered. */
export class BootFailure extends Error {
  constructor(message: string, readonly status: number | null) {
    super(message)
    this.name = 'BootFailure'
  }

  static from(error: unknown): BootFailure {
    if (error instanceof BootFailure) return error
    const status = (error as {status?: unknown} | null)?.status
    return new BootFailure(String((error as Error)?.message ?? error),
      typeof status === 'number' && status > 0 ? status : null)
  }

  /** Another attempt cannot fix it: the person has to sign in again or be granted access. */
  get final(): boolean {
    return this.status !== null && START_TEXT.final_statuses.includes(this.status)
  }
}

/** Where sessions come from. Only a renewable source can be asked for the next one. */
export interface SessionSource {
  readonly renewable: boolean
  obtain(): Promise<Bootstrap>
}

function isBootstrap(value: unknown): value is Bootstrap {
  const config = (value as {config?: unknown} | null)?.config
  return Boolean(config && typeof config === 'object'
    && typeof (config as RuntimeConfig).endpoint === 'string')
}

/**
 * Sessions from the host application's own endpoints, which turn the person's application
 * sign-in into an agent session. With `identity`, the application first issues a signed
 * assertion and the agent's bootstrap consumes it (Odoo); without, one endpoint does both.
 */
export function endpointSource({bootstrap, identity = null, instanceId,
                                fetchImpl = (...args) => globalThis.fetch(...args)}: {
  bootstrap: string
  identity?: string | null
  /** The page's identity, or what resolves it once the tab's own claim settles. */
  instanceId: string | (() => string | Promise<string>)
  fetchImpl?: typeof fetch
}): SessionSource {
  const post = async (url: string, body: unknown): Promise<unknown> => {
    let response: Response
    try {
      response = await fetchImpl(url, {
        method: 'POST', credentials: 'same-origin', cache: 'no-store',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
      })
    } catch (error) {
      throw new BootFailure(`${url} did not answer: ${String(error)}`, null)
    }
    if (!response.ok) throw new BootFailure(`${url} answered ${response.status}`, response.status)
    try {
      return await response.json()
    } catch {
      throw new BootFailure(`${url} answered something that is not JSON`, null)
    }
  }
  return {
    renewable: true,
    async obtain() {
      const request = {runtime_instance_id: typeof instanceId === 'function'
        ? await instanceId() : instanceId}
      const payload = await post(bootstrap, identity ? await post(identity, request) : request)
      if (!isBootstrap(payload)) {
        throw new BootFailure('the bootstrap carried no Runtime configuration', null)
      }
      return payload
    },
  }
}

/** A session handed to the page whole, as a demo harness does; it cannot be renewed. */
export function inlineSource(config: RuntimeConfig): SessionSource {
  return {renewable: false, obtain: async () => ({config})}
}

/** The part of a Runtime the supervisor drives. `EmbeddedWebRuntime` is one. */
export interface Supervised {
  beforeSubmit?: () => Promise<void>
  readonly stopped: boolean
  readonly endState: string
  canRenewSession(): boolean
  renewSession(config: RuntimeConfig): unknown
  stop(): void
  onStopped(listener: () => void): Cancel
}

type BootState =
  | {kind: 'idle'}
  | {kind: 'starting'; attempt: number}
  | {kind: 'running'; runtime: Supervised}
  | {kind: 'retrying'; attempt: number; failure: BootFailure}
  | {kind: 'unavailable'; failure: BootFailure}
  /** Over, with the panel left as the Runtime left it; it is the one that says why. */
  | {kind: 'settled'; reason: 'replaced' | 'not_renewable' | 'destroyed'}

interface SupervisorDeps {
  source: SessionSource
  start(config: RuntimeConfig): Promise<Supervised | null>
  status: StartStatus
  /**
   * Whether to make or keep a session without the person asking: while a turn is under way,
   * or for a session handed to the page whole. Otherwise a failed start waits for Retry and
   * a session that ends is not replaced until the person next sends something.
   */
  eager?(): boolean
  /** Told of every Runtime that comes up, with the session it came up on. */
  onRunning?(runtime: Supervised, config: RuntimeConfig): void
  /**
   * Forget which conversation this tab was on -- the session pointer, the panel's
   * timeline and the conversation counter -- so `newConversation` leaves a clean page.
   */
  resetConversation?(): void
  /** Tear down the host shell, listeners and optional per-tab session state on destroy. */
  onDestroy?(options?: {clearSession?: boolean}): void
}

export class Supervisor {
  private current: BootState = {kind: 'idle'}
  private pending: Cancel | null = null
  private renewal: Cancel | null = null
  private unwatch: Cancel | null = null
  private runningSince = 0
  /** Consecutive sessions that ended before they were stable: the rung of the ladder. */
  private flaps = 0
  private renewals = new WeakMap<Supervised, Promise<void>>()

  constructor(private readonly deps: SupervisorDeps) {}

  get state(): BootState { return this.current }

  /** Begin, or begin again after a failure. Ignored while starting, running or settled. */
  start(attempt = 0): void {
    const kind = this.current.kind
    if (kind === 'starting' || kind === 'running' || kind === 'settled') return
    this.cancel('pending')
    // The panel decides what to show while this takes: nothing at first, then a skeleton.
    if (kind === 'idle') this.deps.status.connecting()
    this.current = {kind: 'starting', attempt}
    detach('start', this.attempt(attempt, this.current))
  }

  /** The person asked: start over from the bottom of the ladder. */
  retry(): void {
    this.flaps = 0
    this.start(0)
  }

  /** Something needs a session -- a message sent, a conversation opened: make one if none is up. */
  connect(): void {
    const kind = this.current.kind
    if (kind === 'idle' || kind === 'retrying' || kind === 'unavailable') this.retry()
  }

  /**
   * Let an idle session go. The Runtime stops without its session ending on the server, and
   * the panel stays as it is, ready for the next message to make a new one.
   */
  rest(): void {
    if (this.current.kind !== 'running') return
    const {runtime} = this.current
    if (!runtime.canRenewSession()) return
    this.current = {kind: 'idle'}
    this.cancel('renewal')
    this.cancel('unwatch')
    try { runtime.stop() } catch (error) { report('rest', error) }
    this.deps.status.rested()
  }

  private get eager(): boolean { return this.deps.eager?.() ?? true }

  /**
   * The person asked for a fresh conversation: this tab forgets the session it held and
   * lets the next message open a new one, leaving the old session's history on the
   * server. A turn under way refuses -- it is stopped explicitly first -- so the
   * panel's action can fall back to the session's own refusal.
   */
  newConversation(): boolean {
    if (this.current.kind === 'settled' && this.current.reason === 'destroyed') return false
    const runtime = this.current.kind === 'running' ? this.current.runtime : null
    if (runtime && !runtime.canRenewSession()) return false
    this.current = {kind: 'idle'}
    this.cancel('pending')
    this.cancel('renewal')
    this.cancel('unwatch')
    if (runtime) {
      try { runtime.stop() } catch (error) { report('new conversation', error) }
    }
    this.deps.resetConversation?.()
    this.deps.status.rested()
    return true
  }

  /**
   * Permanently tear down this supervisor, any running Runtime and the host panel shell.
   * Used when an SPA leaves the authenticated application (e.g. sign-out without reload).
   */
  destroy(options?: {clearSession?: boolean}): void {
    if (this.current.kind === 'settled' && this.current.reason === 'destroyed') return
    const runtime = this.current.kind === 'running' ? this.current.runtime : null
    this.current = {kind: 'settled', reason: 'destroyed'}
    this.cancel('pending')
    this.cancel('renewal')
    this.cancel('unwatch')
    if (runtime) {
      try { runtime.stop() } catch (error) { report('destroy', error) }
    }
    try { this.deps.onDestroy?.(options) } catch (error) { report('destroy', error) }
  }

  private async attempt(attempt: number, mine: BootState): Promise<void> {
    let runtime: Supervised | null
    let bootstrap: Bootstrap
    try {
      bootstrap = await this.deps.source.obtain()
      try {
        runtime = await this.deps.start(bootstrap.config)
      } catch (error) {
        if (!(error instanceof IdleHandshakeClosed) || !this.deps.source.renewable) throw error
        // The server may close its bounded runtime registry at hello. The failed
        // Runtime has been torn down; obtain a fresh capability once, without
        // sending or replaying a message, approval, action, or cached result.
        bootstrap = await this.deps.source.obtain()
        runtime = await this.deps.start(bootstrap.config)
      }
    } catch (error) {
      // A stale attempt answers for nothing: a newer start or a new conversation owns
      // the state now, and this one's failure must not rewrite it.
      if (this.current !== mine) return
      this.failed(BootFailure.from(error), attempt)
      return
    }
    // `null` means another Runtime holds the page. It is not one to watch or renew, and it
    // is not a reason to show nothing either: it is a failed start like any other.
    if (!runtime) {
      if (this.current !== mine) return
      this.failed(new BootFailure('the assistant Runtime did not start', null), attempt)
      return
    }
    // A start that resolved after the page moved on -- a new conversation was asked for
    // while it was in flight, or another start already ran -- belongs to nobody: let it
    // go rather than present the session it was made for.
    if (this.current !== mine) {
      try { runtime.stop() } catch (error) { report('start', error) }
      return
    }
    this.running(runtime, bootstrap)
  }

  private running(runtime: Supervised, bootstrap: Bootstrap): void {
    this.deps.status.started()
    this.current = {kind: 'running', runtime}
    this.runningSince = Date.now()
    this.unwatch = runtime.onStopped(() => this.stopped(runtime))
    // Only application-bound sessions have an identity to refresh. A bootstrap may
    // also issue a standalone capability; obtaining it again creates another session.
    if (this.deps.source.renewable && bootstrap.config.applicationId && bootstrap.config.principalBinding) {
      runtime.beforeSubmit = async () => {
        try {
          await this.renew(runtime)
        } catch (error) {
          const failure = BootFailure.from(error)
          throw new TransportError('session identity could not be refreshed',
            failure.status === 401 ? 'business_authentication'
              : failure.status === 403 ? 'unauthorized' : 'submit_failed',
            failure.status ?? 0)
        }
      }
    }
    this.scheduleRenewal(runtime, bootstrap)
    this.deps.onRunning?.(runtime, bootstrap.config)
  }

  private failed(failure: BootFailure, attempt: number): void {
    report('start', failure)
    // Authentication and authorization refusals need a new sign-in or grant. Everything
    // else keeps trying while a turn depends on it; a transient outage must not strand a turn
    // the person is not watching. With nothing under way, the person is the one who asked,
    // and Retry beside the reason is theirs to press.
    const retrying = !failure.final && this.eager
    this.current = retrying
      ? {kind: 'retrying', attempt: attempt + 1, failure}
      : {kind: 'unavailable', failure}
    this.deps.status.unavailable({status: failure.status, retrying}, () => this.retry())
    const delay = RETRY_MS[Math.min(attempt, RETRY_MS.length - 1)] ?? 1000
    if (retrying) {
      this.pending = later('retry', delay, () => this.start(attempt + 1))
    }
  }

  private stopped(runtime: Supervised): void {
    if (this.current.kind !== 'running' || this.current.runtime !== runtime) return
    this.cancel('renewal')
    this.cancel('unwatch')
    if (runtime.endState === 'replaced') {
      this.current = {kind: 'settled', reason: 'replaced'}
      return
    }
    // An inline session cannot be asked for again; only a page restored from the
    // back-forward cache may reuse it, because the session itself never ended.
    if (!this.deps.source.renewable && runtime.endState !== 'suspended') {
      this.current = {kind: 'settled', reason: 'not_renewable'}
      return
    }
    try { runtime.stop() } catch (error) { report('stop', error) }
    const early = runtime.endState !== 'suspended'
      && Date.now() - this.runningSince < STABLE_MS
    if (early) {
      const rung = this.flaps
      this.flaps += 1
      this.failed(new BootFailure(
        `the assistant session ended (${runtime.endState || 'stopped'}) as soon as it started`,
        null), rung)
      return
    }
    this.flaps = 0
    this.current = {kind: 'idle'}
    // With a turn under way the page reconnects on its own; otherwise the next message does.
    if (this.eager) this.start(0)
    else this.deps.status.rested()
  }

  private scheduleRenewal(runtime: Supervised, bootstrap: Bootstrap, delay?: number): void {
    this.cancel('renewal')
    if (!this.deps.source.renewable) return
    if (delay === undefined && !bootstrap.renew_at) return
    const wait = delay ?? Math.max(1000, Number(bootstrap.renew_at) - Date.now())
    this.renewal = later('renewal', wait, async () => {
      const live = () => this.current.kind === 'running' && this.current.runtime === runtime
        && !runtime.stopped
      if (!live()) return
      if (!runtime.canRenewSession()) {
        this.scheduleRenewal(runtime, bootstrap, RENEW_RETRY_MS)
        return
      }
      try {
        await this.renew(runtime)
      } catch (error) {
        // The Runtime keeps its own expiry and ends when its identity does; a renewal that
        // failed is tried again rather than turned into anything the host would hear.
        report('renewal', error)
        if (live()) this.scheduleRenewal(runtime, bootstrap, RENEW_RETRY_MS)
      }
    })
  }

  /** Reauthenticate before a new turn as well as on the timer. Never replay a turn. */
  private renew(runtime: Supervised): Promise<void> {
    const pending = this.renewals.get(runtime)
    if (pending) return pending
    const renewal = (async () => {
      if (this.current.kind !== 'running' || this.current.runtime !== runtime
          || runtime.stopped || !runtime.canRenewSession()) {
        throw new Error('session renewal requires the current idle runtime')
      }
      const renewed = await this.deps.source.obtain()
      if (this.current.kind !== 'running' || this.current.runtime !== runtime || runtime.stopped) {
        throw new Error('runtime changed during identity renewal')
      }
      runtime.renewSession(renewed.config)
      this.scheduleRenewal(runtime, renewed)
    })().finally(() => { this.renewals.delete(runtime) })
    this.renewals.set(runtime, renewal)
    return renewal
  }

  private cancel(which: 'pending' | 'renewal' | 'unwatch'): void {
    this[which]?.()
    this[which] = null
  }
}

/** The epoch when storage refuses to keep it: memory still outlasts nothing but this document. */
let epochMemory = 0
/** Set once a storage write or remove failed: reads then prefer memory over a stale store. */
let epochStorage = true

/** The conversation counter this tab is on; 0 before its first "new conversation". */
function conversationEpoch(): number {
  if (!epochStorage) return epochMemory
  try {
    return Math.max(0, Math.floor(Number(sessionStorage.getItem(EPOCH_KEY) || 0)) || 0)
  } catch {
    epochStorage = false
    return epochMemory
  }
}

/**
 * The identity this page asks sessions for: the tab's own, qualified by which
 * conversation it is on. It is what lets one person's two pages, browsers or devices
 * each hold their own session, and a reload rejoin its own.
 */
async function pageInstanceId(): Promise<string> {
  return `${await tabId()}.${conversationEpoch()}`
}

/** The next conversation this tab is on, persisted so a reload rejoins that new one. */
function nextConversationEpoch(): void {
  epochMemory = conversationEpoch() + 1
  try { sessionStorage.setItem(EPOCH_KEY, String(epochMemory)) }
  catch { epochStorage = false /* memory only */ }
}

/** Every `woa.remote.*` session residue and stale identity keys a fresh start must drop. */
function clearPageStorage(): void {
  forgetStored()
  try {
    for (const key of Object.keys(sessionStorage)) {
      if (key.startsWith('woa.remote.') || key === INSTANCE_KEY) sessionStorage.removeItem(key)
    }
  } catch { /* storage denied: the page still boots on its fresh identity */ }
}

/** A URL the page declared, accepted only on the page's own origin. */
function sameOrigin(value: string | undefined): string | null {
  if (!value) return null
  const url = new URL(value, location.href)
  if (url.origin !== location.origin) {
    report('boot', new Error(`refusing a bootstrap endpoint on another origin: ${url.origin}`))
    return null
  }
  return url.href
}

/**
 * How this page asked for the assistant. A whole configuration a harness placed in
 * `window.__WOA_EMBED_CONFIG__` wins: it is a deliberate override, and the application page
 * underneath may well carry its own tag. Otherwise a `<script data-woa-bootstrap>` tag names
 * the application's endpoints, which must be on the page's own origin.
 */
function sourceFromPage(doc: Document = document, win: Window = window): SessionSource | null {
  if (win.__WOA_EMBED_CONFIG__) return inlineSource(win.__WOA_EMBED_CONFIG__)
  const tag = doc.querySelector<HTMLScriptElement>('script[data-woa-bootstrap]')
  if (!tag) return null
  const bootstrap = sameOrigin(tag.dataset.woaBootstrap)
  const declaredIdentity = tag.dataset.woaIdentity
  const identity = declaredIdentity === undefined ? null : sameOrigin(declaredIdentity)
  if (!bootstrap || (declaredIdentity !== undefined && !identity)) return null
  return endpointSource({bootstrap, identity, instanceId: pageInstanceId})
}

/**
 * Boot the assistant this page asked for, once per page. `window.__WOA_RUNTIME_READY__`
 * resolves with the first Runtime that comes up and is never rejected, so no outage of the
 * assistant can reach the host's `unhandledrejection` handler.
 *
 * The panel goes up at once; a session does not. One is made when the person sends
 * something, or opens a conversation this tab already has, or -- without anyone asking --
 * when a turn is under way (`engagement.ts`). A session handed to the page whole, as a demo
 * or a test does, is made at once and kept: whoever handed it over is driving it. A session
 * with nothing to do is let go after `KEEP_ALIVE_MS`.
 */
export function autoBoot(win: Window = window): Supervisor | null {
  if (win.top !== win || win.__WOA_ASSISTANT__) return win.__WOA_ASSISTANT__ ?? null
  const source = sourceFromPage(win.document, win)
  if (!source) return null
  let settle: (runtime: unknown) => void = () => {}
  win.__WOA_RUNTIME_READY__ = new Promise(resolve => { settle = resolve })
  const handedOver = !source.renewable
  const engagement = engagementRecord()
  const eager = () => handedOver || engagement.read() === 'active'
  // What the person sent while no session could take it: it goes to the first one that does.
  let waiting = ''
  let destroyed = false
  let resting: Cancel | null = null
  let unlistenDomReady: Cancel | null = null
  // The panel's verbs while no Runtime is bound. Sending makes a session, and opening the
  // panel on a conversation this tab has makes one to show it; the rest wait for one.
  const shell = createShell({
    submit(text) {
      waiting = text
      shell.host.setConnection({busy: true, stopping: false, state: 'observing'})
      shell.host.setOptimistic({turnId: '', text, failed: false})
      supervisor.connect()
    },
    panelVisibility(open) {
      if (open && engagement.read() !== 'none') supervisor.connect()
    },
    cancel() {
      waiting = ''
      shell.host.setOptimistic(null)
      shell.host.setConnection({state: 'ready', busy: false, stopping: false})
    },
    decide() {},
    // With no Runtime bound, a new conversation is just this tab forgetting the one it had.
    newConversation() { supervisor.newConversation() },
    loadOlder() {},
  }, DEFAULT_CONFIGURATION,
  examplesFromPage(win.document, DEFAULT_CONFIGURATION.limits.goal_max_chars))
  // Loaded ahead of the page -- as a harness injects it -- the tag that declares the examples
  // is not parsed yet; watch for it instead of guessing when it is likely there.
  const unwatchExamples = watchForExamples(win.document, DEFAULT_CONFIGURATION.limits.goal_max_chars,
    examples => { if (!destroyed) shell.host.offerExamples(examples) })
  const baseStatus = panelStartStatus(shell.host)
  const startStatus: StartStatus = {
    ...baseStatus,
    unavailable(failure, retry) {
      waiting = ''
      baseStatus.unavailable(failure, () => {
        if (shell.host.snapshot().optimistic?.failed) {
          shell.host.retrySubmit()
          return
        }
        retry()
      })
    },
  }
  let unsubscribeRotated: Cancel = () => {}
  let unsubscribeHost: Cancel = () => {}
  let unlistenOnline: Cancel = () => {}
  const supervisor: Supervisor = new Supervisor({
    source,
    start: async config => await startEmbeddedRuntime(config, shell, {
        windowToken: pageInstanceId,
        onNewConversation: () => supervisor.newConversation(),
      }),
    status: startStatus,
    eager,
    onRunning: (runtime, config) => {
      // Only a start the Supervisor accepted reaches here: remembering the session in
      // `start` would write it back even for one a new conversation already abandoned.
      engagement.remember(config.sessionId)
      settle(runtime)
      if (!waiting) return
      const text = waiting
      waiting = ''
      shell.host.submit(text)
    },
    resetConversation: () => {
      // The next session is a new conversation: another epoch on this tab's identity,
      // so the old session keeps its history under its own id rather than being resumed.
      // `waiting` goes with it: a message no conversation took belongs to the old one.
      waiting = ''
      shell.host.setConnection({busy: false, stopping: false})
      engagement.clear()
      // Storage is freed before the epoch write it may be too full to take: under
      // quota pressure the stale epoch would silently rejoin the old conversation.
      clearPageStorage()
      nextConversationEpoch()
      shell.host.clearTimeline()
      shell.host.clearNotice()
    },
    onDestroy: options => {
      if (destroyed) return
      destroyed = true
      waiting = ''
      resting?.()
      resting = null
      unlistenDomReady?.()
      unlistenDomReady = null
      unlistenOnline()
      unwatchExamples()
      unsubscribeHost()
      unsubscribeRotated()
      if (options?.clearSession) {
        engagement.clear()
        clearPageStorage()
        epochMemory = 0
        try { sessionStorage.removeItem(EPOCH_KEY) } catch { epochStorage = false }
      }
      shell.destroy?.()
      if (win.__WOA_ASSISTANT__ === supervisor) {
        delete win.__WOA_ASSISTANT__
        delete win.__WOA_RUNTIME_READY__
      }
    },
  })
  win.__WOA_ASSISTANT__ = supervisor
  // A tab duplicated by the browser holds this tab's identity and session pointer. The
  // lock `tabId` claims settles which tab keeps it; the duplicate's cloned state drops,
  // and the panel -- cloned session and all -- goes back to its resting page.
  unsubscribeRotated = whenTabIdRotated(() => {
    if (destroyed) return
    engagement.clear()
    clearPageStorage()
    epochMemory = 0
    try { sessionStorage.removeItem(EPOCH_KEY) } catch { epochStorage = false }
    shell.host.clearTimeline()
    shell.host.clearNotice()
    shell.host.rest()
  })
  // Keep the tab's record current, and let a session go once it has had nothing to do for a
  // while: every change the panel shows while it is idle starts the wait again.
  unsubscribeHost = shell.host.subscribe(snapshot => {
    if (destroyed) return
    // Only a live session speaks for the turn. One that is ending says it is no longer busy,
    // which is not the same as the turn being over: the next session may have to resume it.
    const state = supervisor.state
    const running = state.kind === 'running' && !state.runtime.stopped
    engagement.note(snapshot, running)
    resting?.()
    resting = null
    if (!running || handedOver || engagement.read() === 'active') return
    resting = later('keep alive', KEEP_ALIVE_MS, () => {
      resting = null
      supervisor.rest()
    })
  })
  // The network coming back is the moment a failed start is worth trying again.
  unlistenOnline = listen('boot online', win, 'online', () => {
    if (destroyed) return
    const kind = supervisor.state.kind
    if (eager() && (kind === 'retrying' || kind === 'unavailable')) supervisor.retry()
  })
  // A same-tab reload finds its lock free and keeps its identity -- and its session. A
  // duplicated tab does not; what it does next must wait for that decision, which is why
  // everything that depends on which tab this is starts inside the resolution.
  detach('boot', tabId().then(() => {
    if (destroyed) return
    if (!eager()) {
      // This identifier hints at history; the server still authenticates the current actor.
      // Keep the greeting hidden until that actor's timeline has arrived. A start the
      // person already asked for keeps its connecting state.
      if (!engagement.sessionId() && supervisor.state.kind !== 'starting') shell.host.rest()
      return
    }
    if (win.document.readyState === 'loading') {
      unlistenDomReady = listen('boot', win.document, 'DOMContentLoaded', () => {
        unlistenDomReady = null
        if (!destroyed) supervisor.start()
      }, {once: true})
    } else {
      supervisor.start()
    }
  }))
  return supervisor
}
