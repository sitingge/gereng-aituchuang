/**
 * AI Studio PG · Cookie 同步扩展（v2.1.0 - 多浏览器/多配置文件版）
 *
 * 1. 每个浏览器/配置文件独立生成一个持久化 instanceId，并支持自定义别名（browserLabel），
 *    从而支持同一台电脑开多个 Chrome / Edge 配置文件各自登录 10 个 Google 账号（突破单浏览器 10 号上限）。
 * 2. 严格按网关设定的 extension_interval_minutes 定时同步，修复以往 delayInMinutes=1 导致每分钟刷屏的问题。
 * 3. 支持网关下发 config_updated 指令立即重建定时器，以及关闭自动续期时暂停定时推送。
 */

const TARGET_PG_URL = 'https://aistudio.google.com/prompts/new_chat'
const TARGET_PG_REFRESH_URL = 'https://aistudio.google.com/prompts/new_chat?temporary=true'
const DEFAULT_BASE_URL = 'http://127.0.0.1:8080'
const ALARM_SYNC = 'aistudio-pg-periodic-sync'
const ALARM_KEEPALIVE = 'aistudio-pg-bridge-keepalive'
const DEFAULT_INTERVAL_MINUTES = 5
const EXTENSION_VERSION = '2.1.0'

let pollLoopRunning = false
let changeTimer = null
let tabCompleteTimer = null
let refreshingNow = false

function detectBrowserHint() {
  const ua = (navigator.userAgent || '').toLowerCase()
  if (ua.includes('edg/')) return 'edge'
  if (ua.includes('chrome/')) return 'chrome'
  return 'chromium'
}

function defaultBrowserLabel() {
  const hint = detectBrowserHint()
  if (hint === 'edge') return 'Microsoft Edge'
  if (hint === 'chrome') return 'Google Chrome'
  return 'Chromium'
}

async function ensureIdentity() {
  const stored = await chrome.storage.local.get(['instanceId', 'browserLabel'])
  let instanceId = stored.instanceId
  if (!instanceId) {
    const rnd = crypto.randomUUID ? crypto.randomUUID().replace(/-/g, '').slice(0, 12) : `${Date.now().toString(36)}`
    instanceId = `br_${rnd}`
    await chrome.storage.local.set({ instanceId })
  }
  const browserLabel = stored.browserLabel ? String(stored.browserLabel).trim() : defaultBrowserLabel()
  return {
    instanceId: String(instanceId),
    browserHint: detectBrowserHint(),
    browserLabel: browserLabel || defaultBrowserLabel(),
  }
}

async function getSettings() {
  const stored = await chrome.storage.local.get([
    'baseUrl',
    'endpoint',
    'webPassword',
    'intervalMinutes',
    'autoEnabled',
  ])
  let baseUrl = stored.baseUrl
  if (!baseUrl && stored.endpoint) {
    baseUrl = String(stored.endpoint).replace(/\/pool\/.*$/, '')
  }
  baseUrl = (baseUrl || DEFAULT_BASE_URL).replace(/\/+$/, '')
  const interval = Number(stored.intervalMinutes)
  return {
    baseUrl,
    webPassword: stored.webPassword ? String(stored.webPassword) : '',
    intervalMinutes: interval >= 1 && interval <= 240 ? interval : DEFAULT_INTERVAL_MINUTES,
    autoEnabled: stored.autoEnabled !== false,
  }
}

function buildAuthHeaders(webPassword, extra = {}) {
  const headers = { ...extra }
  if (webPassword) {
    headers.Authorization = `Bearer ${webPassword}`
  }
  return headers
}

function serializeCookieEditorItem(c) {
  const out = {
    domain: c.domain,
    hostOnly: Boolean(c.hostOnly),
    httpOnly: Boolean(c.httpOnly),
    name: c.name,
    path: c.path || '/',
    sameSite: c.sameSite || null,
    secure: Boolean(c.secure),
    session: Boolean(c.session),
    storeId: c.storeId || '0',
    value: c.value,
  }
  if (typeof c.expirationDate === 'number') {
    out.expirationDate = c.expirationDate
  }
  if (c.partitionKey !== undefined && c.partitionKey !== null) {
    out.partitionKey = c.partitionKey
  }
  return out
}

function hasCoreLoginCookies(items) {
  return items.some(
    (c) =>
      c &&
      c.value &&
      (c.name === 'SAPISID' ||
        c.name === '__Secure-3PAPISID' ||
        c.name === '__Secure-1PAPISID' ||
        c.name === 'SID'),
  )
}

async function collectGooglePgCookies({ allStores = false } = {}) {
  const storeIds = new Set(['0'])
  try {
    const stores = await chrome.cookies.getAllCookieStores()
    for (const s of stores || []) {
      if (s && s.id) storeIds.add(String(s.id))
    }
  } catch (err) {
    console.warn('[pg-cookie-sync] 获取 cookieStore 失败', err)
  }

  let preferredStoreIds = [...storeIds]
  const extraPgUrls = new Set([TARGET_PG_URL])
  try {
    const pgTabs = await chrome.tabs.query({ url: 'https://aistudio.google.com/*' })
    const tabStores = pgTabs
      .map((t) => (t.cookieStoreId ? String(t.cookieStoreId) : null))
      .filter(Boolean)
    for (const t of pgTabs) {
      if (t?.url && t.url.startsWith('https://aistudio.google.com/')) {
        extraPgUrls.add(t.url)
      }
    }
    if (tabStores.length) {
      preferredStoreIds = [...new Set([...tabStores, ...storeIds])]
    }
  } catch {
    // 忽略
  }

  const perStoreResults = []
  for (const storeId of preferredStoreIds) {
    const deduped = new Map()
    const rawLists = []
    for (const pgUrl of extraPgUrls) {
      try {
        rawLists.push(
          await chrome.cookies.getAll({
            url: pgUrl,
            storeId,
            partitionKey: {},
          }),
        )
      } catch {
        // 忽略低版本参数异常
      }
      try {
        rawLists.push(
          await chrome.cookies.getAll({
            url: pgUrl,
            storeId,
          }),
        )
      } catch (err) {
        console.warn('[pg-cookie-sync] getAll 失败', storeId, pgUrl, err)
      }
    }

    const preliminary = rawLists.flat()
    if (!hasCoreLoginCookies(preliminary)) {
      try {
        const domainCookies = await chrome.cookies.getAll({ domain: 'google.com', storeId })
        rawLists.push(
          (domainCookies || []).filter((c) => {
            const d = (c?.domain || '').toLowerCase()
            return (
              d === '.google.com' ||
              d === 'google.com' ||
              d === 'aistudio.google.com' ||
              d === '.aistudio.google.com'
            )
          }),
        )
      } catch (err) {
        console.warn('[pg-cookie-sync] domain fallback 失败', storeId, err)
      }
    }

    for (const list of rawLists) {
      for (const c of list || []) {
        if (!c || !c.name || !c.value) continue
        const pk = c.partitionKey ? JSON.stringify(c.partitionKey) : ''
        const key = `${c.storeId || '0'}|${c.domain}|${c.path || '/'}|${c.name}|${pk}`
        if (!deduped.has(key)) {
          deduped.set(key, serializeCookieEditorItem(c))
        }
      }
    }
    const items = [...deduped.values()]
    if (hasCoreLoginCookies(items)) {
      perStoreResults.push(items)
      if (!allStores) {
        return items
      }
    }
  }

  if (allStores) {
    return perStoreResults
  }
  return []
}

async function updateBadge(text, color) {
  try {
    await chrome.action.setBadgeText({ text: text || '' })
    if (text && color) {
      await chrome.action.setBadgeBackgroundColor({ color })
    }
  } catch {
    // 忽略图标更新异常
  }
}

async function pushCookiesToGateway(reason = 'manual', requestId = null) {
  const [{ baseUrl, webPassword }, identity, items] = await Promise.all([
    getSettings(),
    ensureIdentity(),
    collectGooglePgCookies(),
  ])
  const loggedIn = hasCoreLoginCookies(items)

  if (!loggedIn) {
    const info = {
      ok: false,
      loggedIn: false,
      at: Date.now(),
      message: `当前浏览器尚未登录 Google AI Studio (PG)（已读取 ${items.length} 项，缺 SAPISID/SID）`,
      updatedCount: 0,
    }
    await chrome.storage.local.set({ lastResult: info })
    await updateBadge('!', '#d97706')
    if (requestId) {
      await reportRefreshResult(requestId, false, false, '浏览器未登录 Google AI Studio')
    }
    return { ok: false, loggedIn: false, skipped: true }
  }

  try {
    const resp = await fetch(`${baseUrl}/pool/extension/sync`, {
      method: 'POST',
      headers: buildAuthHeaders(webPassword, { 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        cookies: items,
        source_url: TARGET_PG_URL,
        reason,
        request_id: requestId,
        extension_version: EXTENSION_VERSION,
        browser_hint: identity.browserHint,
        instance_id: identity.instanceId,
        browser_label: identity.browserLabel,
      }),
    })
    if (!resp.ok) {
      const errText = await resp.text().catch(() => `HTTP ${resp.status}`)
      await chrome.storage.local.set({
        lastResult: {
          ok: false,
          loggedIn: true,
          at: Date.now(),
          message: `网关返回 ${resp.status}: ${errText.slice(0, 120)}`,
        },
      })
      await updateBadge('!', '#dc2626')
      return { ok: false, status: resp.status, error: errText }
    }

    const data = await resp.json()
    const updatedCount = Number(data.updated_count || 0)
    const msg =
      updatedCount > 0
        ? `已同步更新 ${updatedCount} 个号池账号`
        : data.skipped_unmatched
          ? '已读取 PG Cookie，但该浏览器账号尚未入池（可点「一键导入全部」加入）'
          : data.message || '同步完成'

    await chrome.storage.local.set({
      lastResult: {
        ok: true,
        loggedIn: true,
        at: Date.now(),
        message: msg,
        updatedCount,
        matchedAccounts: data.matched_accounts || [],
        cookieCount: items.length,
      },
      gatewayReachable: true,
    })
    await updateBadge(updatedCount > 0 ? 'OK' : '', updatedCount > 0 ? '#0d9488' : '#64748b')
    return { ok: true, data }
  } catch (err) {
    await chrome.storage.local.set({
      gatewayReachable: false,
      lastResult: {
        ok: false,
        loggedIn: true,
        at: Date.now(),
        message: '本地网关未启动或端口不可达',
        error: String(err),
      },
    })
    await updateBadge('', '#64748b')
    return { ok: false, offline: true, error: String(err) }
  }
}

async function importAllCookiesToGateway({
  reason = 'import_all',
  requestId = null,
  namePrefix = 'Google Account',
  group = 'default',
} = {}) {
  const [{ baseUrl, webPassword }, identity] = await Promise.all([getSettings(), ensureIdentity()])
  try {
    await fetch(TARGET_PG_REFRESH_URL, {
      method: 'GET',
      credentials: 'include',
      cache: 'no-store',
      redirect: 'follow',
    })
    await sleep(400)
  } catch {
    // 忽略网络异常，仍读取现有 Cookie
  }
  const stores = await collectGooglePgCookies({ allStores: true })
  if (!stores.length) {
    const info = {
      ok: false,
      loggedIn: false,
      at: Date.now(),
      message: '当前浏览器尚未登录 Google AI Studio (PG)',
      updatedCount: 0,
    }
    await chrome.storage.local.set({ lastResult: info })
    await updateBadge('!', '#d97706')
    if (requestId) {
      await reportRefreshResult(requestId, false, false, '浏览器未登录 Google AI Studio')
    }
    return { ok: false, loggedIn: false, skipped: true }
  }

  try {
    const resp = await fetch(`${baseUrl}/pool/extension/import-all`, {
      method: 'POST',
      headers: buildAuthHeaders(webPassword, { 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        stores,
        name_prefix: namePrefix,
        group,
        reason,
        request_id: requestId,
        extension_version: EXTENSION_VERSION,
        browser_hint: identity.browserHint,
        instance_id: identity.instanceId,
        browser_label: identity.browserLabel,
      }),
    })
    if (!resp.ok) {
      const errText = await resp.text().catch(() => `HTTP ${resp.status}`)
      await updateBadge('!', '#dc2626')
      return { ok: false, status: resp.status, error: errText }
    }
    const data = await resp.json()
    await chrome.storage.local.set({
      lastResult: {
        ok: Boolean(data.ok),
        loggedIn: true,
        at: Date.now(),
        message: data.message || '一键导入完成',
        updatedCount: Number(data.imported_count || 0) + Number(data.updated_count || 0),
        matchedAccounts: data.accounts || [],
      },
      gatewayReachable: true,
    })
    await updateBadge('OK', '#0d9488')
    return { ok: true, data }
  } catch (err) {
    await chrome.storage.local.set({ gatewayReachable: false })
    await updateBadge('', '#64748b')
    return { ok: false, offline: true, error: String(err) }
  }
}

async function reportRefreshResult(requestId, ok, loggedIn, message) {
  if (!requestId) return
  try {
    const [{ baseUrl, webPassword }, identity] = await Promise.all([getSettings(), ensureIdentity()])
    await fetch(`${baseUrl}/pool/extension/report`, {
      method: 'POST',
      headers: buildAuthHeaders(webPassword, { 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        request_id: requestId,
        ok,
        logged_in: loggedIn,
        message,
        extension_version: EXTENSION_VERSION,
        browser_hint: identity.browserHint,
        instance_id: identity.instanceId,
        browser_label: identity.browserLabel,
      }),
    })
  } catch {
    // 忽略上报失败
  }
}

function waitForTabComplete(tabId, timeoutMs = 18000) {
  return new Promise((resolve) => {
    let settled = false
    const finish = (timedOut) => {
      if (settled) return
      settled = true
      chrome.tabs.onUpdated.removeListener(onUpdated)
      clearTimeout(timer)
      resolve({ timedOut })
    }
    const onUpdated = (id, info) => {
      if (id === tabId && info.status === 'complete') {
        finish(false)
      }
    }
    const timer = setTimeout(() => finish(true), timeoutMs)
    chrome.tabs.onUpdated.addListener(onUpdated)
    chrome.tabs
      .get(tabId)
      .then((t) => {
        if (t && t.status === 'complete') finish(false)
      })
      .catch(() => finish(true))
  })
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

async function performSilentPgRefresh({ forceTab = false, reason = 'refresh', requestId = null } = {}) {
  if (refreshingNow) {
    return pushCookiesToGateway(reason, requestId)
  }
  refreshingNow = true
  try {
    const beforeItems = await collectGooglePgCookies()
    const beforePsidts = (beforeItems.find((c) => c.name === '__Secure-1PSIDTS') || {}).value || ''

    let fetchLooksLoggedOut = false
    try {
      const resp = await fetch(TARGET_PG_REFRESH_URL, {
        method: 'GET',
        credentials: 'include',
        cache: 'no-store',
        redirect: 'follow',
      })
      if (resp.url && resp.url.includes('accounts.google.com')) {
        fetchLooksLoggedOut = true
      }
    } catch (err) {
      console.warn('[pg-cookie-sync] 后台 fetch PG 异常', err)
    }

    await sleep(600)
    const afterFetchItems = await collectGooglePgCookies()
    const afterFetchPsidts =
      (afterFetchItems.find((c) => c.name === '__Secure-1PSIDTS') || {}).value || ''

    const psidtsRotated = Boolean(afterFetchPsidts && afterFetchPsidts !== beforePsidts)
    const needTabRefresh = !fetchLooksLoggedOut && (forceTab || !psidtsRotated)

    if (needTabRefresh) {
      let tempTabId = null
      try {
        const existingTabs = await chrome.tabs.query({ url: 'https://aistudio.google.com/*' })
        if (existingTabs && existingTabs.length > 0) {
          const targetTab = existingTabs[0]
          await chrome.tabs.reload(targetTab.id)
          await waitForTabComplete(targetTab.id, 18000)
        } else {
          const created = await chrome.tabs.create({
            url: TARGET_PG_REFRESH_URL,
            active: false,
          })
          tempTabId = created.id
          await waitForTabComplete(tempTabId, 18000)
        }
        await sleep(2200)
      } catch (err) {
        console.warn('[pg-cookie-sync] 标签页刷新异常', err)
      } finally {
        if (tempTabId !== null) {
          chrome.tabs.remove(tempTabId).catch(() => {})
        }
      }
    }

    return await pushCookiesToGateway(reason, requestId)
  } finally {
    refreshingNow = false
  }
}

async function resolveIntervalAndEnsureAlarm(forceReset = false) {
  const settings = await getSettings()
  const { baseUrl, webPassword } = settings
  let effectiveMinutes = settings.intervalMinutes
  let autoEnabled = settings.autoEnabled

  try {
    const resp = await fetch(`${baseUrl}/pool/cookies`, {
      method: 'GET',
      headers: buildAuthHeaders(webPassword),
    })
    if (resp.ok) {
      const data = await resp.json()
      const mins = Number(data?.config?.extension_interval_minutes)
      const enabled = data?.config?.enabled !== false
      autoEnabled = enabled
      if (mins >= 1 && mins <= 240) {
        effectiveMinutes = mins
      }
      await chrome.storage.local.set({
        intervalMinutes: effectiveMinutes,
        autoEnabled,
        gatewayReachable: true,
      })
    }
  } catch {
    // 网关离线时保留本地配置
  }

  if (!autoEnabled) {
    await chrome.alarms.clear(ALARM_SYNC)
  } else {
    const existing = await chrome.alarms.get(ALARM_SYNC)
    const changed = !existing || Math.abs((existing.periodInMinutes || 0) - effectiveMinutes) > 0.01
    if (forceReset || changed) {
      // 关键：delayInMinutes 必须等于 effectiveMinutes，不能写 1，否则每次触发后会变成 1 分钟无限续期
      await chrome.alarms.create(ALARM_SYNC, {
        periodInMinutes: effectiveMinutes,
        delayInMinutes: effectiveMinutes,
      })
    }
  }

  const keepaliveExisting = await chrome.alarms.get(ALARM_KEEPALIVE)
  if (!keepaliveExisting) {
    await chrome.alarms.create(ALARM_KEEPALIVE, { periodInMinutes: 0.5 })
  }
  return effectiveMinutes
}

async function startLongPollLoop() {
  if (pollLoopRunning) return
  pollLoopRunning = true
  try {
    while (pollLoopRunning) {
      const [{ baseUrl, webPassword }, identity] = await Promise.all([
        getSettings(),
        ensureIdentity(),
      ])
      try {
        const qs = new URLSearchParams({
          timeout: '25',
          version: EXTENSION_VERSION,
          browser: identity.browserHint,
          instance_id: identity.instanceId,
          browser_label: identity.browserLabel,
        })
        const resp = await fetch(`${baseUrl}/pool/extension/wait?${qs.toString()}`, {
          method: 'GET',
          headers: buildAuthHeaders(webPassword),
          cache: 'no-store',
        })
        if (!resp.ok) {
          await sleep(5000)
          continue
        }
        await chrome.storage.local.set({ gatewayReachable: true })
        const cmd = await resp.json()
        if (cmd && cmd.config_updated) {
          await resolveIntervalAndEnsureAlarm(true)
        }
        if (cmd && cmd.refresh_requested) {
          if (cmd.mode === 'import_all') {
            await importAllCookiesToGateway({
              reason: cmd.reason || 'console_import_all',
              requestId: cmd.request_id || null,
              namePrefix: cmd.name_prefix || 'Google Account',
              group: cmd.group || 'default',
            })
          } else {
            await performSilentPgRefresh({
              forceTab: Boolean(cmd.force_tab),
              reason: cmd.reason || 'gateway-command',
              requestId: cmd.request_id || null,
            })
          }
        }
      } catch {
        await chrome.storage.local.set({ gatewayReachable: false })
        await sleep(5000)
      }
    }
  } finally {
    pollLoopRunning = false
  }
}

if (chrome.cookies?.onChanged) {
  chrome.cookies.onChanged.addListener((changeInfo) => {
    const c = changeInfo.cookie
    if (!c || changeInfo.removed) return
    const dom = (c.domain || '').toLowerCase()
    if (!dom.endsWith('google.com')) return
    // 仅针对核心登录或会话轮转凭据变更才防抖同步，避免常规浏览时的 *PSIDCC / 遥测 Cookie 频繁刷屏
    const important = new Set([
      'SID',
      'HSID',
      'SSID',
      'APISID',
      'SAPISID',
      '__Secure-1PSID',
      '__Secure-3PSID',
      '__Secure-1PAPISID',
      '__Secure-3PAPISID',
      '__Secure-1PSIDTS',
      '__Secure-3PSIDTS',
    ])
    if (!important.has(c.name)) return
    if (changeTimer) clearTimeout(changeTimer)
    changeTimer = setTimeout(() => {
      changeTimer = null
      pushCookiesToGateway('cookie-changed')
    }, 2500)
  })
}

if (chrome.tabs?.onUpdated) {
  chrome.tabs.onUpdated.addListener((_tabId, changeInfo, tab) => {
    if (changeInfo.status !== 'complete') return
    const url = tab?.url || ''
    if (!url.startsWith('https://aistudio.google.com/')) return
    if (url.includes('/welcome')) return
    if (tabCompleteTimer) clearTimeout(tabCompleteTimer)
    tabCompleteTimer = setTimeout(() => {
      tabCompleteTimer = null
      pushCookiesToGateway('pg-tab-loaded')
    }, 1500)
  })
}

chrome.runtime.onInstalled.addListener(async () => {
  await ensureIdentity()
  await resolveIntervalAndEnsureAlarm(true)
  await pushCookiesToGateway('installed')
  startLongPollLoop()
})

chrome.runtime.onStartup.addListener(async () => {
  await ensureIdentity()
  await resolveIntervalAndEnsureAlarm(true)
  await pushCookiesToGateway('browser-startup')
  startLongPollLoop()
})

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === ALARM_KEEPALIVE) {
    startLongPollLoop()
    return
  }
  if (alarm.name === ALARM_SYNC) {
    const { autoEnabled } = await getSettings()
    if (!autoEnabled) return
    await pushCookiesToGateway('alarm')
  }
})

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg?.type === 'push-now') {
    pushCookiesToGateway('popup-manual').then(sendResponse)
    return true
  }
  if (msg?.type === 'refresh-now') {
    performSilentPgRefresh({ forceTab: true, reason: 'popup-refresh' }).then(sendResponse)
    return true
  }
  if (msg?.type === 'import-all') {
    importAllCookiesToGateway({ reason: 'popup-import-all' }).then(sendResponse)
    return true
  }
  if (msg?.type === 'status') {
    Promise.all([
      getSettings(),
      ensureIdentity(),
      chrome.storage.local.get(['lastResult', 'gatewayReachable']),
      collectGooglePgCookies(),
    ]).then(([settings, identity, state, cookies]) => {
      sendResponse({
        settings,
        identity,
        lastResult: state.lastResult || null,
        gatewayReachable: Boolean(state.gatewayReachable),
        cookieCount: cookies.length,
        hasLogin: hasCoreLoginCookies(cookies),
        browser: identity.browserHint,
        version: EXTENSION_VERSION,
      })
    })
    return true
  }
  if (msg?.type === 'save-settings') {
    const baseUrl = String(msg.baseUrl || DEFAULT_BASE_URL).replace(/\/+$/, '')
    const webPassword = String(msg.webPassword || '')
    const browserLabel = String(msg.browserLabel || '').trim() || defaultBrowserLabel()
    chrome.storage.local
      .set({ baseUrl, webPassword, browserLabel })
      .then(() => resolveIntervalAndEnsureAlarm(true))
      .then(() => pushCookiesToGateway('settings-updated'))
      .then((res) => sendResponse({ ok: true, res }))
    return true
  }
  return false
})

ensureIdentity()
  .then(() => resolveIntervalAndEnsureAlarm(false))
  .catch(() => {})
startLongPollLoop()
